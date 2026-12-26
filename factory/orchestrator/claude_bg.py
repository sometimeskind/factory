"""The runner's adapter for Claude Code as a background session, `claude --bg` (#3242). The same
two functions as `claude_code.py`, `argv` and `ending`, and the harness's name `claude-bg` for
the launcher's list (`ucore/factory/factory-run-unit.sh`), which maps it to the same binary.

Why: on this subscription a `claude -p` session uses the 5-hour window about twice as fast as a
`claude --bg` one for the same tokens (`entrypoint` `sdk-cli` against `cli`): 2.1 with caching
off (homelab#3240's comment), 2.4 with caching on and Opus (the spike on homelab#3242,
2026-12-11). Nothing documents either rate, so the gap can go away; a stage names its harness
in `stage.toml` (`harness = "claude-bg"`), and one without runs `claude -p`.

What differs from `claude -p`, all seen in the spike's units as `factory` (Claude Code 2.1.339):

- **The launcher waits.** `claude --bg` starts a supervisor (`claude daemon run`) in the unit
  and returns at once, printing the session's short ID. The launcher removes any session an
  earlier start left listed, writes the directory's trust into the run's `.claude.json`
  beforehand (`--bg` refuses a directory that is not trusted), polls
  `claude agents --json --all` for the session's `state`, stops it, and writes one `bg-end`
  line (`bg_end.py`, in the kit) to `harness.out`. The supervisor and the session die with
  the unit, at its end and at its cap.
- **The end is the launcher's line,** not a `result` event: `ending` reads it. The state alone
  is not enough (once it stayed `working` for 29 minutes after the turn had ended), so the
  launcher also ends the wait when a new `turn_duration` line is in the transcript and the
  transcript has been quiet for five minutes (`quiet`).
- **The session ID is Claude Code's,** not the runner's: `--bg` refuses `--session-id`. The
  launcher writes it to `harness.out` as soon as the session is listed (`bg-start`), so a run
  that hits its cap still names it, and `ending` reports it. A ticket keeps the one its run
  ended with (`SESSION_FROM_END`, runner.py); `--resume <session> --bg` keeps the ID.
- **Edits stay in the run's clones** only with `worktree.bgIsolation: "none"` in the role's
  settings; otherwise `--bg` moves a session's edits into `.claude/worktrees/`. `role_problem`
  is the runner's check at the start.
- **Tokens and cost:** the tokens from the transcript's assistant messages, the cost from the
  `cost-state` line Claude Code writes when the session stops (`bg_end.py`). The background
  supervisor's own requests (a Haiku row summary per session) are in neither.
- **Tool calls** are counted by `bg_end.py` too, from the whole transcript: `tools`, where a
  `-p` run's are counted from its stream (`claude_code.tools_in`).
- **A usage limit** is the last assistant message being an API error that names a limit. No
  `resetsAt` reaches the transcript, but the error's text names the reset in UTC ("You've hit
  your 5-hour limit · resets 7:10pm (UTC)", "… · resets Dec 2, 12am (UTC)", seen in pilot's
  transcripts), read against the message's timestamp. Without both, `resets_at` is None and
  the runner backs off for its default.

The flags are `claude_code.py`'s but for `-p`, the stream and `--session-id`; `--plugin-dir`
under `--bg` is documented and was not in the spike. The login is not this module's: the
launcher sets `CLAUDE_CODE_OAUTH_TOKEN` (for the start, the stop and the removal only) and
`CLAUDE_CONFIG_DIR` (the run's own `claude/`).
"""

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from .bg_end import TOOL_NAME
from .claude_code import _USAGE_WORDS, ROLE_SETTINGS, TOKENS, AgentEnd, AgentJob

NAME = "claude-bg"
# The runner can't pick the session: the end names it.
SESSION_FROM_END = True
# The name the launcher's session is listed under in `claude agents`.
LISTED_AS = "run"
# What the launcher passes to `--resume`, and what a ticket keeps: only a UUID, since the
# end that names it is the agent's to write.
SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# The launcher's states for a session whose turn ended. Claude Code sets `blocked` and `failed`
# from what the session's last message says (its markers include awaiting-user, cant-proceed,
# failed-marker and giving-up, in 2.1.345), not from how the process ended: the first `work` run
# on --bg wrote its decision item, closed its own item and said it was blocked, and was listed
# `blocked` (#3242, 2026-12-11). Under -p the same run ends with a result. An API error at the
# end is read from the last message all the same, and a run with no result is `no-result`.
_FINISHED = ("done", "quiet", "blocked", "failed")
_FAILED = ("not-started",)


def argv(job: AgentJob) -> list[str]:
    """The command line the launcher runs. argv[0] is the harness's name: the launcher maps it
    to factory's own `claude` and refuses any other."""
    if job.resume and not SESSION_ID.fullmatch(job.session_id):
        raise ValueError(f"not a session to resume: {job.session_id[:40]!r}")
    return [
        NAME,
        "--bg",
        "-n", LISTED_AS,
        *(("--resume", job.session_id) if job.resume else ()),
        "--setting-sources", "",
        "--plugin-dir", job.role_dir,
        "--settings", f"{job.role_dir}/{ROLE_SETTINGS}",
        *(("--model", job.model) if job.model else ()),
        "--append-system-prompt-file", job.system_prompt_file,
        "--permission-mode", "dontAsk",
        # Variadic: a flag must follow it, or the prompt would be read as a second config.
        *(("--mcp-config", job.mcp_config) if job.mcp_config else ()),
        "--strict-mcp-config",
        # The runner's own text, which never starts with a dash.
        job.prompt,
    ]


def role_problem(settings: Any) -> str | None:
    """Why a role's settings can't run on `--bg`, or None."""
    worktree = settings.get("worktree") if isinstance(settings, dict) else None
    if not isinstance(worktree, dict) or worktree.get("bgIsolation") != "none":
        return 'worktree.bgIsolation is not "none": --bg would move the run\'s edits out of its clones'
    return None


def _lines(tail: bytes) -> list[dict]:
    lines = []
    # The tail starts mid-line: the first line may be cut, and is skipped when it is.
    for line in tail.decode("utf-8", "replace").splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            lines.append(record)
    return lines


def _session(value: Any) -> str | None:
    return value if isinstance(value, str) and SESSION_ID.fullmatch(value) else None


def _tokens(usage: Any) -> dict[str, int]:
    if not isinstance(usage, dict):
        return {}
    counts = {}
    # bg_end.py sums the same `usage` keys a `-p` result names.
    for name, key in TOKENS.items():
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            counts[name] = value
    return counts


def _tools(value: Any) -> dict[str, list[int]] | None:
    """bg_end.py's `tools`, or None for a line that has none or is not that shape."""
    if not isinstance(value, dict) or not all(TOOL_NAME.fullmatch(name) for name in value):
        return None
    for counts in value.values():
        if not isinstance(counts, list) or len(counts) != 2 or not all(type(count) is int and count >= 0 for count in counts):
            return None
    return value


_RESETS = re.compile(
    r"resets (?:(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), )?(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?(?P<half>am|pm) \(UTC\)"
)
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
# A reset further off than this from the message is a misreading, not a reset.
_RESET_HORIZON = timedelta(days=8)


def _resets_at(text: str, at: str) -> datetime | None:
    """The reset a usage-limit error's text names, the next such time after the message."""
    found = _RESETS.search(text)
    try:
        said = datetime.fromisoformat(at)
    except ValueError:
        return None
    if found is None or said.tzinfo is None:
        return None
    said = said.astimezone(UTC)
    hour, minute = int(found["hour"]), int(found["minute"] or 0)
    if not (1 <= hour <= 12 and minute < 60):
        return None
    hour = hour % 12 + (12 if found["half"] == "pm" else 0)
    try:
        if found["month"]:
            if found["month"] not in _MONTHS:
                return None
            month, day = _MONTHS.index(found["month"]) + 1, int(found["day"])
            resets = datetime(said.year, month, day, hour, minute, tzinfo=UTC)
            if resets <= said:
                resets = resets.replace(year=said.year + 1)
        else:
            resets = said.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if resets <= said:
                resets += timedelta(days=1)
    except ValueError:
        return None
    return resets if resets - said <= _RESET_HORIZON else None


def ending(tail: bytes) -> AgentEnd:
    """What the launcher's last lines say about how the session ended."""
    lines = _lines(tail)
    end = next((line for line in reversed(lines) if line.get("type") == "bg-end"), None)
    if end is None:
        # Killed at the cap, or the launcher died: the session, if it was listed.
        start = next((line for line in reversed(lines) if line.get("type") == "bg-start"), None)
        return AgentEnd("unknown", session_id=_session((start or {}).get("session_id")))
    session = _session(end.get("session_id"))
    cost = end.get("cost_usd")
    cost = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0 else None
    said = {"cost_usd": cost, "session_id": session, "tools": _tools(end.get("tools")), **_tokens(end.get("usage"))}
    state = str(end.get("state") or "")
    last = end.get("last") if isinstance(end.get("last"), dict) else {}
    said_text = str(last.get("text") or "")
    text = said_text.lower()
    error = str(last.get("error") or "")
    if last.get("api_error") is True:
        if error == "rate_limit" or any(words in text for words in _USAGE_WORDS):
            return AgentEnd("usage-limit", resets_at=_resets_at(said_text, str(last.get("at") or "")), **said)
        if state in _FINISHED:
            # "Please run /login · API Error: 403 …", error `authentication_failed` (seen on pilot).
            login = error == "authentication_failed" or any(word in text for word in ("authenticat", "oauth", "/login"))
            detail = "login" if login else (error[:40] or "api")
            return AgentEnd("error", detail=detail, **said)
    if state in _FINISHED:
        return AgentEnd("finished", **said)
    if state in _FAILED:
        return AgentEnd("error", detail=state, **said)
    return AgentEnd("unknown", **said)

"""The runner's adapter for Antigravity CLI, `agy` (#3410): the harness of the Gemini shadow
reviewer, and of a review that starts in one of the `agy` pools (homelab#4814; none is switched
on yet). The same two functions as `claude_code.py`, `argv` and `ending`, and the harness's name
`agy` for the launcher's list (`ucore/factory/factory-run-unit.sh`).

Read from Google's docs on 2026-12-06 and 07 (antigravity.google/docs: `cli/reference`,
`cli/headless`, `permissions`, `rules`; the CLI's CHANGELOG.md to 1.5.25). Headless `-p` and
`stream-json`, `~/.gemini/AGENTS.md` loading, clone-context and MCP isolation, and `permissions`
Ask vs. explicit `deny` behaviour were verified live in `factory-run` units on 2026-12-08 (#3410
done-when 5):

- `-p`: one prompt, headless; the process exits when the turn ends, so "the agent finished" is
  "the process exited", as for `claude -p`.
- `--output-format stream-json`: `init`, `step_update` and one `result` event, written to
  `harness.out` by the launcher; `ending` reads the `result`.
- `--model`: always given. agy has no role settings file naming a model the way Claude Code's
  `settings.json` does, so a job without one runs on `DEFAULT_MODEL`.
- `--disable-slash-commands`: the prompt is the runner's text, never a slash command or a
  skill's name.
- No permission flag. In print mode (`toolPermission: "request-review"`), an action that
  falls through to Ask halts the turn with `status: "SUCCESS"`, an empty `response`, non-empty
  `denied_actions`, exit 0 and a note on stderr (`ending` reports that as `error`/`permission`);
  an action matched by an explicit `permissions.deny` rule returns a tool error with no
  `denied_actions` and lets the turn continue. `--dangerously-skip-permissions` (which approves
  everything) and `--mode` are never passed.
- No MCP server, ever (#3410, `CLAUDE.md` "Exception (#3410)"): `argv` refuses a job with an
  MCP config. agy has no `--strict-mcp-config`; the launcher's empty per-run HOME holds no
  `~/.gemini/config/mcp_config.json`, and a run directory holds no `.agents/`.
- No resume: agy assigns the conversation's ID itself (`--conversation` takes only an ID it
  printed), so the runner's `session_id` can't name it, and no run on it resumes. `argv`
  refuses a resumed job, and the run's end names its session (`SESSION_FROM_END`).
- No hook: agy runs none of the role's egress hooks, so a run on it writes nothing out itself.
  Its GitHub token only reads, and the runner checks the comment it wrote and posts it
  (`SystemdRunner._comment`).

What agy has no flag for, the launcher puts in the unit's per-run HOME before the start:

- The system prompt: agy has no `--append-system-prompt-file`. It reads standing
  instructions from AGENTS.md files: the workspace's and its parents', and the global
  `~/.gemini/AGENTS.md`. The launcher copies the kit's system prompt to `SYSTEM_PROMPT_PATH`
  under HOME, the global one, so a clone's own AGENTS.md (in `repos/`, below the workspace,
  which agy does not read) is never needed for it.
- The role's allowlist: agy reads `permissions` (`allow`, `ask`, `deny` lists of
  `action(target)`, Deny > Ask > Allow) from `SETTINGS_PATH` under HOME. The role keeps it
  as `ROLE_SETTINGS`, and the launcher copies it there.
- The login, and `AGY_CLI_DISABLE_AUTO_UPDATE=true` (the binary is read-only in a unit):
  the launcher's, after the login spike on #3410.
"""

import json
import re
from datetime import UTC, datetime, timedelta

from .claude_code import AgentEnd, AgentJob

NAME = "agy"
DEFAULT_MODEL = "gemini-4-neon-high"
# The role's agy settings (its permissions), beside its AGENTS.md.
ROLE_SETTINGS = "agy-settings.json"
# agy names its own conversation, and `ending` says which (the runner then keeps it).
SESSION_FROM_END = True
# Under the unit's HOME: where the launcher puts the system prompt and the role's settings.
SYSTEM_PROMPT_PATH = ".gemini/AGENTS.md"
SETTINGS_PATH = ".gemini/antigravity-cli/settings.json"


class UnsupportedJob(ValueError):
    """A job asks for something an agy run never gets."""


def argv(job: AgentJob) -> list[str]:
    """The command line the launcher runs. argv[0] is the harness's name: the launcher maps it
    to factory's own binary and refuses any other."""
    if job.mcp_config is not None:
        raise UnsupportedJob("an agy run gets no MCP server (#3410)")
    if job.resume:
        raise UnsupportedJob("an agy run is never resumed: agy names its own conversation")
    return [
        NAME,
        "--output-format", "stream-json",
        "--model", job.model or DEFAULT_MODEL,
        "--disable-slash-commands",
        # The runner's own text, which never starts with a dash.
        "-p", job.prompt,
    ]


# How agy says a quota or usage limit refused the turn: its changelog's error texts (1.2.x to
# 1.5.25), and "quota reached", seen live on 2026-12-10 (#3840) as "Individual quota reached.
# Please upgrade your subscription to increase your limits. Resets in 88h40m5s." A per-minute
# 429 is retried by agy itself and never ends a run.
_USAGE_WORDS = (
    "usage limit reached",
    "quota reached",
    "exhausted your quota",
    "credits balance is too low",
    "prepaid balance is insufficient",
)
_LOGIN_WORDS = ("authentication required", "not signed in", "sign in", "keyring", "oauth")
# The refusal's "Resets in 88h40m5s": a duration from when the turn was refused, any of its
# parts left out.
_RESETS_IN = re.compile(r"resets in ((?:\d+[dhms])+)")
_UNIT = {"d": "days", "h": "hours", "m": "minutes", "s": "seconds"}


def _resets_at(said: str, now: datetime) -> datetime | None:
    """When a refused quota resets, from the error's "Resets in …", counted from `now`. The
    shadow collects a run within a tick of its end, so the error is minutes old at most."""
    found = _RESETS_IN.search(said)
    if found is None:
        return None
    parts = {_UNIT[unit]: int(count) for count, unit in re.findall(r"(\d+)([dhms])", found.group(1))}
    return now + timedelta(**parts)


def _result(tail: bytes) -> dict | None:
    """The last `result` event's payload: `{"event": "result", "result": {...}}`."""
    found = None
    # The tail starts mid-line: the first line may be cut, and is skipped when it is.
    for line in tail.decode("utf-8", "replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("event") == "result" and isinstance(event.get("result"), dict):
            found = event["result"]
    return found


def ending(tail: bytes, now: datetime | None = None) -> AgentEnd:
    """What the run's last lines say about how it ended. agy reports tokens, not dollars, so
    `cost_usd` stays None. Its token counts stay None too (`-` on a line, #3692): the `usage`
    its docs show has no cache split, and was never read from a live run. `now` is when the
    tail is read, which a usage limit's relative reset counts from."""
    result = _result(tail)
    if result is None:
        return AgentEnd("unknown")
    session = result.get("conversation_id")
    session = session if isinstance(session, str) and session else None
    status = result.get("status")
    if status == "SUCCESS":
        if not str(result.get("response") or "").strip() and result.get("denied_actions"):
            return AgentEnd("error", detail="permission", session_id=session)
        return AgentEnd("finished", session_id=session)
    said = str(result.get("error") or "").lower()
    if any(words in said for words in _USAGE_WORDS):
        return AgentEnd("usage-limit", session_id=session, resets_at=_resets_at(said, now or datetime.now(UTC)))
    if any(words in said for words in _LOGIN_WORDS):
        detail = "login"
    elif "model" in said:
        detail = "model"
    elif isinstance(status, str) and status and status != "ERROR":
        # CANCELED, INTERRUPTED, INVALID, or a turn left WAITING or RUNNING.
        detail = status.lower()[:40]
    else:
        detail = "error"
    return AgentEnd("error", detail=detail, session_id=session)

"""The runner's one adapter for Claude Code (#3001, build step 4): everything only Claude Code
understands. The runner core says "start an agent in this run directory with this role, this
system prompt and this prompt"; this module turns that into a command line, and turns what
the session printed at its end into an `AgentEnd`. Another harness gets a module of its own
with the same two functions, `argv` and `ending`, and its own name in the launcher's list
(`ucore/factory/factory-run-unit.sh`).

The session is `claude -p` in the foreground of the run's unit, so "the agent finished" is
"the process exited", and the unit's exit status is the session's. The flags are the ones
phase 0 tested (homelab#3001; docs/README.md, "The runner"):

- `--setting-sources ''`: none of factory's own or a clone's CLAUDE.md, skills or settings.
- `--plugin-dir <role>`: the role's `skills/`, named `<role>:<skill>`.
- `--settings <role>/settings.json`: the role's allowlist, denies and model.
- `--append-system-prompt-file`: the role's AGENTS.md and the run's limits (`runner.limits`,
  and later its stage's notes), which the runner puts into one file.
- `--permission-mode dontAsk`: read-only commands inside the working directory run, anything
  else needs an allow rule; the run directory is the working directory, so its clones are in
  reach and nothing outside is.
- `--strict-mcp-config`: no MCP server but the run's own `--mcp-config`, so never the board.
  `kit/mcp.json` names the Grafana gate's socket for a stage with `grafana = true` (#3275,
  docs/README.md, "Grafana in a run") and the tool gateway's bridge for a run with
  `gateway` (homelab#3991, "The tool gateway in a run"); with neither there is no server.
- `--tools` and `--exclude-dynamic-system-prompt-sections`, for a stage whose `stage.toml` has
  `tools` or `static_system_prompt` (homelab#3890): only the built-in tools the role uses, on
  top of the role's denies. Without `ToolSearch` among them the MCP tools are loaded at the
  start, not searched for (seen with 2.1.358 on 2026-12-24).
- `--session-id`: the runner picks it, so the run's record names the trace
  (`claude/projects/…/<session id>.jsonl` in the run's directory, kept as
  `~/transcripts/<run>/projects/…` in factory's home when the run is removed), and the
  operator can `claude --resume` it. `--bg` would refuse it: `claude_bg.py` is the background
  session's adapter (#3242), whose session the end names.

The login is not this module's: the launcher sets `CLAUDE_CODE_OAUTH_TOKEN` and
`CLAUDE_CONFIG_DIR` (the run's own `claude/`) for the session.
- `--output-format stream-json --verbose`: the launcher writes it to `harness.out`; its last
  `result` event is what `ending` reads. `tools_in` counts the tool calls of the whole of it,
  which the runner reads once the run is over: a tail would judge a long run by its last calls.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime

from .bg_end import tool_counts

NAME = "claude"
ROLE_SETTINGS = "settings.json"
# The runner picks the session (`--session-id`); claude_bg.py's end names its own.
SESSION_FROM_END = False


@dataclass(frozen=True)
class AgentJob:
    """What the runner core asks of a harness. Paths are as the unit sees them."""

    run_dir: str
    role_dir: str
    system_prompt_file: str
    prompt: str
    session_id: str
    # True for a run that goes on in a parked run's directory: the session is resumed.
    resume: bool = False
    # A model in place of the role's (`--model`, which wins over the settings file's): the
    # stage's fallback while the role's model is past its usage limit (#3235). None: the role's.
    model: str | None = None
    # The run's MCP config (`kit/mcp.json`: the Grafana gate, #3275, and the tool gateway,
    # homelab#3991), or None for no server.
    mcp_config: str | None = None
    # The built-in tools the session has at all (`--tools`, homelab#3890). Empty: Claude Code's
    # default set. MCP tools are not built-ins: they come with `mcp_config` either way.
    tools: tuple[str, ...] = ()
    # `--exclude-dynamic-system-prompt-sections`: the per-machine sections (directory,
    # environment, git status) go into the first message, out of the system prompt.
    static_system_prompt: bool = False


@dataclass(frozen=True)
class AgentEnd:
    # "finished" (the session ended without an error), "usage-limit", "error" (with `detail`,
    # a short name), or "unknown" (no end was printed: killed, or crashed).
    outcome: str
    detail: str = ""
    cost_usd: float | None = None
    session_id: str | None = None
    # On a usage-limit end: when the refused limit resets, as the stream's rate_limit_event
    # says (`resetsAt`). None when it said nothing.
    resets_at: datetime | None = None
    # The session's tokens (#3692), from the result event's `usage`: fresh input, output, and
    # the input read from and written to the prompt cache. None when the end did not say.
    tokens_in: int | None = None
    tokens_out: int | None = None
    cache_read: int | None = None
    cache_write: int | None = None
    # The session's answered tool calls by tool, `[calls, failed]` (homelab#3483), when the end
    # itself says (claude_bg.py). None: it did not, and `tools_in` counts them from the stream.
    tools: dict[str, list[int]] | None = None


# The AgentEnd field each count is kept in, and the `usage` key Claude Code names it by (seen
# on 2026-12-10 in a 2.1.339 session's `harness.out`). `input_tokens` is the input that was
# neither read from nor written to the cache: the four add up to the session's whole input
# and output.
TOKENS = {
    "tokens_in": "input_tokens",
    "tokens_out": "output_tokens",
    "cache_read": "cache_read_input_tokens",
    "cache_write": "cache_creation_input_tokens",
}


def argv(job: AgentJob) -> list[str]:
    """The command line the launcher runs. argv[0] is the harness's name: the launcher maps it
    to factory's own binary and refuses any other."""
    return [
        NAME,
        "-p",
        "--output-format", "stream-json",
        "--verbose",
        # A new session under the runner's ID, or the ticket's own, resumed where it stopped.
        *(("--resume", job.session_id) if job.resume else ("--session-id", job.session_id)),
        "--setting-sources", "",
        "--plugin-dir", job.role_dir,
        "--settings", f"{job.role_dir}/{ROLE_SETTINGS}",
        *(("--model", job.model) if job.model else ()),
        "--append-system-prompt-file", job.system_prompt_file,
        "--permission-mode", "dontAsk",
        # Variadic, as --mcp-config is: one value, and a flag always follows it.
        *(("--tools", ",".join(job.tools)) if job.tools else ()),
        *(("--exclude-dynamic-system-prompt-sections",) if job.static_system_prompt else ()),
        # Variadic: a flag must follow it, or the prompt would be read as a second config.
        *(("--mcp-config", job.mcp_config) if job.mcp_config else ()),
        "--strict-mcp-config",
        # The runner's own text, which never starts with a dash.
        job.prompt,
    ]


# How Claude Code says the subscription's limit was reached. Read from 2.1.332's binary,
# never seen live: the spike in docs/README.md ("The runner") is to see one.
_USAGE_WORDS = ("usage limit reached", "hit your limit", "limit reached")


def _events(tail: bytes) -> list[dict]:
    events = []
    # The tail starts mid-line: the first line may be cut, and is skipped when it is.
    for line in tail.decode("utf-8", "replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _resets_at(info: dict) -> datetime | None:
    """`resetsAt` of a refused limit, seconds since the epoch (seen 2026-11-29 on the Fable
    limit: `rateLimitType` seven_day_overage_included, which names no model)."""
    value = info.get("resetsAt")
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _tokens(result: dict) -> dict[str, int]:
    """The result event's token counts, by AgentEnd field. A count that is missing or not a
    whole number is left out, as `total_cost_usd` is."""
    usage = result.get("usage")
    if not isinstance(usage, dict):
        return {}
    counts = {}
    for name, key in TOKENS.items():
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            counts[name] = value
    return counts


def tools_in(stream: bytes) -> dict[str, list[int]]:
    """The answered tool calls of the session's whole stream, by tool: `[calls, failed]`."""
    return tool_counts(_events(stream))


def ending(tail: bytes) -> AgentEnd:
    """What the session's last lines say about how it ended."""
    events = _events(tail)
    refusals = [
        event.get("rate_limit_info") or {}
        for event in events
        if event.get("type") == "rate_limit_event" and (event.get("rate_limit_info") or {}).get("status") == "rejected"
    ]
    rejected = bool(refusals)
    resets_at = _resets_at(refusals[-1]) if refusals else None
    result = next((event for event in reversed(events) if event.get("type") == "result"), None)
    if result is None:
        return AgentEnd("usage-limit", resets_at=resets_at) if rejected else AgentEnd("unknown")
    cost = result.get("total_cost_usd")
    cost = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
    session = result.get("session_id") if isinstance(result.get("session_id"), str) else None
    tokens = _tokens(result)
    if not result.get("is_error"):
        return AgentEnd("finished", cost_usd=cost, session_id=session, **tokens)
    said = str(result.get("result") or "").lower()
    if rejected or any(words in said for words in _USAGE_WORDS):
        return AgentEnd("usage-limit", cost_usd=cost, session_id=session, resets_at=resets_at, **tokens)
    # An error result can still carry subtype "success" (#1719): terminal_reason first.
    detail = str(result.get("terminal_reason") or result.get("subtype") or "error")[:40]
    if "authenticat" in said or "oauth" in said:
        detail = "login"
    return AgentEnd("error", detail=detail, cost_usd=cost, session_id=session, **tokens)

"""How a `claude --bg` session ended, in one line for the runner (#3242).

A background session prints no stream, so nothing like `claude -p`'s `result` event reaches
`harness.out`. The launcher (`ucore/factory/factory-run-unit.sh`) waits for the session to end,
stops it, and then runs this script, packed into every kit as `kit/check/bg_end.py`:

    python3 -I kit/check/bg_end.py <state> <session id> <transcript> <lines before>

It prints one JSON line, `{"type": "bg-end", …}`, which the launcher appends to `harness.out`
and `claude_bg.ending` reads from the run's `harness.tail`:

- `state`: how the launcher saw the session end (`done`, `quiet`, `failed`, `stopped`,
  `blocked`, `gone`, `not-started`), as it was given.
- `session_id`: the session's ID, as `claude agents --json --all` listed it, or null.
- `usage`: the run's own tokens, from the transcript's lines after `lines before` (what an
  earlier run of a resumed session wrote is left out): each assistant message's `usage`,
  counted once by message ID (Claude Code writes one line per content block, each with the
  message's usage so far), summed.
- `cost_usd`: the run's own cost, from the transcript's `cost-state` lines. Claude Code writes
  one when a session stops; its `totalCostUSD` is the session's whole life, resumes included,
  so the run's is the last one after `lines before` minus the last one before. Null when
  there is none after, or when a resumed session had none before.
- `tools`: the run's answered tool calls by tool, each `[calls, failed]` (`tool_counts`,
  which `claude_code.py` uses on `-p`'s stream too): names and counts only.
- `last`: the run's last assistant message, as far as `claude_bg.ending` needs it: whether it
  is an API error, its `error`, the start of its text, and its `timestamp` (`at`), against
  which a usage limit's "resets 7:10pm (UTC)" is read.

Only the standard library: it runs inside the run's unit, as `factory`, under `python3 -I`.
Everything it reads is the agent's to write, and the runner believes what it says no more than
it believes `-p`'s stream.
"""

import json
import re
import sys
from pathlib import Path
from typing import Any

TEXT_MAX = 300
# A tool's name as Claude Code writes it, an MCP server's included; anything else is not counted.
TOOL_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,99}")
# At most this many tools are told apart, so the line stays well inside harness.tail.
TOOLS_MAX = 50
COUNTS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def _records(lines: list[str]) -> list[dict[str, Any]]:
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _cost(record: dict[str, Any] | None) -> float | None:
    if record is None:
        return None
    value = record.get("totalCostUSD")
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content[:TEXT_MAX]
    if isinstance(content, list):
        texts = [part.get("text") for part in content if isinstance(part, dict) and isinstance(part.get("text"), str)]
        return " ".join(texts)[:TEXT_MAX]
    return ""


def tool_counts(records: list[dict[str, Any]]) -> dict[str, list[int]]:
    """The tool calls that got an answer, by tool: `[calls, failed]`. A session's transcript and
    `-p`'s stream hold them alike: an assistant message's `tool_use` block, and a user message's
    `tool_result` that names it, with `is_error` true for a command that exited non-zero, a
    call that was denied and a tool that did not work. A result whose call is not in `records`
    counts for nothing, nor does a call that was never answered."""
    asked: dict[str, str] = {}
    counts: dict[str, list[int]] = {}
    for record in records:
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            if record.get("type") == "assistant" and part.get("type") == "tool_use":
                name, call = part.get("name"), part.get("id")
                if isinstance(name, str) and TOOL_NAME.fullmatch(name) and isinstance(call, str):
                    asked[call] = name
            elif record.get("type") == "user" and part.get("type") == "tool_result":
                call = part.get("tool_use_id")
                name = asked.pop(call, None) if isinstance(call, str) else None
                if name is None or (name not in counts and len(counts) >= TOOLS_MAX):
                    continue
                one = counts.setdefault(name, [0, 0])
                one[0] += 1
                one[1] += part.get("is_error") is True
    return counts


def summary(lines: list[str], before: int) -> dict[str, Any]:
    """The run's tokens, cost, tool calls and last message from a transcript's lines, of which the first
    `before` were there when the run started."""
    earlier, own = _records(lines[:before]), _records(lines[before:])
    usage: dict[str, dict[str, Any]] = {}
    last: dict[str, Any] | None = None
    for record in own:
        if record.get("type") != "assistant" or not isinstance(record.get("message"), dict):
            continue
        message = record["message"]
        last = {
            "api_error": record.get("isApiErrorMessage") is True,
            "error": str(record.get("error") or "")[:40],
            "text": _text(message),
            "at": str(record.get("timestamp") or "")[:40],
        }
        if isinstance(message.get("usage"), dict):
            # The message's last line wins: its usage is the message's whole.
            usage[str(message.get("id") or record.get("uuid") or len(usage))] = message["usage"]
    tokens = {key: sum(_count(one.get(key)) for one in usage.values()) for key in COUNTS} if usage else None
    cost_before = next((r for r in reversed(earlier) if r.get("type") == "cost-state"), None)
    cost_after = next((r for r in reversed(own) if r.get("type") == "cost-state"), None)
    cost = None
    if _cost(cost_after) is not None:
        if before == 0:
            cost = _cost(cost_after)
        elif _cost(cost_before) is not None:
            cost = max(_cost(cost_after) - _cost(cost_before), 0.0)
    return {"usage": tokens, "cost_usd": cost, "last": last, "requests": len(usage), "tools": tool_counts(own)}


def main(argv: list[str]) -> int:
    if len(argv) != 5:
        print("usage: bg_end.py <state> <session id> <transcript> <lines before>", file=sys.stderr)
        return 2
    state, session_id, transcript, before = argv[1], argv[2], argv[3], argv[4]
    try:
        lines = Path(transcript).read_text(encoding="utf-8", errors="replace").splitlines() if transcript else []
    except OSError:
        lines = []
    try:
        start = max(int(before), 0)
    except ValueError:
        start = 0
    end = {"type": "bg-end", "state": state[:20], "session_id": session_id or None} | summary(lines, start)
    print(json.dumps(end, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

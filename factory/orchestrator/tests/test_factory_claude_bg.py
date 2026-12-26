"""The background-session adapter (claude_bg.py) and the end summary the launcher runs in the
unit (bg_end.py, #3242). The transcript lines are made up in the shape Claude Code 2.1.339
wrote in the spike's units: assistant lines with `message.id` and `usage`, a
`system`/`turn_duration` line at a turn's end, and a `cost-state` line when the session stops."""

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from factory.orchestrator import bg_end, claude_bg
from factory.orchestrator.claude_code import AgentJob

RUN = "/var/home/factory/runs/work-20261211T120000Z-abc123"
SESSION = "db81364d-9ac6-4897-bd22-602dc45cc843"
JOB = AgentJob(
    run_dir=RUN,
    role_dir=f"{RUN}/kit/role",
    system_prompt_file=f"{RUN}/kit/system-prompt.md",
    prompt="You are run work-20261211T120000Z-abc123.",
    session_id="",
)


def flag(argv, name):
    return argv[argv.index(name) + 1]


def test_a_new_session_starts_in_the_background_with_the_runs_flags_and_no_session_id():
    argv = claude_bg.argv(JOB)
    assert argv[:4] == ["claude-bg", "--bg", "-n", claude_bg.LISTED_AS] and argv[-1] == JOB.prompt
    assert flag(argv, "--setting-sources") == ""
    assert flag(argv, "--plugin-dir") == JOB.role_dir
    assert flag(argv, "--settings") == f"{JOB.role_dir}/settings.json"
    assert flag(argv, "--append-system-prompt-file") == JOB.system_prompt_file
    assert flag(argv, "--permission-mode") == "dontAsk"
    assert "--strict-mcp-config" in argv and "--mcp-config" not in argv
    # --bg refuses --session-id, and prints no stream.
    for absent in ("--session-id", "--resume", "-p", "--output-format", "--verbose", "--dangerously-skip-permissions"):
        assert absent not in argv


def test_a_resumed_session_names_it_and_a_model_and_mcp_config_come_before_the_prompt():
    job = replace(JOB, session_id=SESSION, resume=True, model="claude-fable-5-2", mcp_config=f"{RUN}/kit/mcp.json")
    argv = claude_bg.argv(job)
    assert flag(argv, "--resume") == SESSION and flag(argv, "--model") == "claude-fable-5-2"
    assert flag(argv, "--mcp-config") == f"{RUN}/kit/mcp.json"
    assert argv.index("--mcp-config") < argv.index("--strict-mcp-config") < len(argv) - 1


@pytest.mark.parametrize("session", ["", "--dangerously-skip-permissions", "db81364d", SESSION + "x"])
def test_only_a_uuid_is_resumed(session):
    with pytest.raises(ValueError):
        claude_bg.argv(replace(JOB, session_id=session, resume=True))


def test_a_role_must_keep_its_edits_in_its_clones():
    assert claude_bg.role_problem({"worktree": {"bgIsolation": "none"}}) is None
    for settings in ({}, {"worktree": {}}, {"worktree": {"bgIsolation": "worktree"}}, [], None):
        assert "bgIsolation" in claude_bg.role_problem(settings)


def assistant(message_id, usage=None, text="", **extra):
    message = {"id": message_id, "role": "assistant", "content": [{"type": "text", "text": text}]}
    if usage is not None:
        message["usage"] = usage
    return json.dumps({"type": "assistant", "message": message, **extra})


def usage(inp, out, read, write):
    return {"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": read, "cache_creation_input_tokens": write}


def cost(total):
    return json.dumps({"type": "cost-state", "sessionId": SESSION, "totalCostUSD": total})


TURN = json.dumps({"type": "system", "subtype": "turn_duration"})


def test_the_summary_counts_each_message_once_and_only_the_runs_own_lines():
    earlier = [assistant("m0", usage(9, 9, 9, 9)), TURN, cost(1.5)]
    own = [
        "not json",
        # One line per content block, each with the message's usage so far: the last counts.
        assistant("m1", usage(2, 1, 100, 10)),
        assistant("m1", usage(2, 7, 100, 10), text="done"),
        assistant("m2", usage(1, 3, 200, 0)),
        TURN,
        cost(2.25),
    ]
    said = bg_end.summary(earlier + own, len(earlier))
    assert said["usage"] == usage(3, 10, 300, 10)
    assert said["requests"] == 2 and said["cost_usd"] == 0.75
    assert said["last"] == {"api_error": False, "error": "", "text": "", "at": ""}


def test_a_new_sessions_cost_is_its_last_cost_state_and_a_resumed_one_needs_one_before():
    lines = [assistant("m1", usage(1, 1, 1, 1)), cost(0.5), cost(0.8)]
    assert bg_end.summary(lines, 0)["cost_usd"] == 0.8
    # Resumed, but no cost-state before: the run's own share is not known.
    assert bg_end.summary([assistant("m0", usage(1, 1, 1, 1)), *lines], 1)["cost_usd"] is None
    # No cost-state after the start (the session was not stopped): none.
    assert bg_end.summary([cost(0.5), assistant("m1", usage(1, 1, 1, 1))], 1)["cost_usd"] is None


def test_the_summary_keeps_the_last_message_and_whether_it_is_an_api_error():
    lines = [assistant("m1", text="x" * 1000, isApiErrorMessage=True, error="rate_limit")]
    last = bg_end.summary(lines, 0)["last"]
    assert last["api_error"] is True and last["error"] == "rate_limit" and len(last["text"]) == bg_end.TEXT_MAX
    assert bg_end.summary([], 0) == {"usage": None, "cost_usd": None, "last": None, "requests": 0, "tools": {}}


def tool_call(number, tool, failed=False):
    asked = {"type": "tool_use", "id": f"t{number}", "name": tool, "input": {}}
    answer = {"type": "tool_result", "tool_use_id": f"t{number}", "content": "made up", "is_error": failed}
    return [
        json.dumps({"type": "assistant", "message": {"id": f"m{number}", "content": [asked]}}),
        json.dumps({"type": "user", "message": {"role": "user", "content": [answer]}}),
    ]


def test_the_summary_counts_the_runs_own_tool_calls_by_tool():
    earlier = tool_call(0, "Bash")
    own = [*tool_call(1, "Bash", True), *tool_call(2, "Bash", True), *tool_call(3, "mcp__grafana__grafana_search")]
    # Asked and never answered; answered but asked in the earlier run; a name no tool has.
    own += [tool_call(4, "Read")[0], tool_call(0, "Bash", True)[1], *tool_call(5, "not a tool", True)]
    assert bg_end.summary(earlier + own, len(earlier))["tools"] == {"Bash": [2, 2], "mcp__grafana__grafana_search": [1, 0]}


def test_the_summary_tells_a_bounded_number_of_tools_apart():
    lines = [line for number in range(bg_end.TOOLS_MAX + 5) for line in tool_call(number, f"T{number}")]
    assert len(bg_end.summary(lines, 0)["tools"]) == bg_end.TOOLS_MAX


@pytest.mark.parametrize("tools", [None, [], {"Bash": 3}, {"Bash": [3]}, {"Bash": [3, "3"]}, {"Bash": [3, True]}, {"Bash": [3, -1]}, {"a b=c": [3, 3]}])
def test_counts_that_are_not_the_summary_s_shape_are_none(tools):
    assert claude_bg.ending(tail(end_line(tools=tools))).tools is None
    assert claude_bg.ending(tail(end_line(tools={"Bash": [3, 2]}))).tools == {"Bash": [3, 2]}


def test_the_script_prints_one_bg_end_line_from_a_transcript_file(tmp_path):
    transcript = tmp_path / f"{SESSION}.jsonl"
    transcript.write_text("\n".join([cost(1.0), assistant("m1", usage(1, 2, 3, 4)), cost(1.25)]) + "\n")
    script = Path(bg_end.__file__)
    done = subprocess.run([sys.executable, "-I", str(script), "done", SESSION, str(transcript), "1"], capture_output=True, text=True, check=True)
    (line,) = done.stdout.splitlines()
    end = json.loads(line)
    assert (end["type"], end["state"], end["session_id"], end["cost_usd"]) == ("bg-end", "done", SESSION, 0.25)
    # No transcript (a start that failed): still one line.
    done = subprocess.run([sys.executable, "-I", str(script), "not-started", "", "", "0"], capture_output=True, text=True, check=True)
    assert json.loads(done.stdout) == {"type": "bg-end", "state": "not-started", "session_id": None, "usage": None, "cost_usd": None, "last": None, "requests": 0, "tools": {}}


def end_line(state="done", session=SESSION, **summary):
    return json.dumps({"type": "bg-end", "state": state, "session_id": session, "usage": usage(5, 6, 7, 8), "cost_usd": 1.2, "last": None, "requests": 1} | summary)


def tail(*lines):
    # The tail is cut mid-line at its start.
    return ("ckgrounded · db81364d · run\n" + "\n".join(lines) + "\n").encode()


@pytest.mark.parametrize("state", ["done", "quiet"])
def test_a_session_that_ended_its_turn_finished_with_its_tokens_cost_and_session(state):
    end = claude_bg.ending(tail(end_line(state)))
    assert (end.outcome, end.session_id, end.cost_usd) == ("finished", SESSION, 1.2)
    assert (end.tokens_in, end.tokens_out, end.cache_read, end.cache_write) == (5, 6, 7, 8)


@pytest.mark.parametrize("state", ["blocked", "failed"])
def test_a_session_whose_last_message_says_it_is_blocked_or_failed_finished_its_turn(state):
    # Claude Code's reading of the last message, not how the session ended (#3242).
    end = claude_bg.ending(tail(end_line(state)))
    assert (end.outcome, end.session_id) == ("finished", SESSION)


def test_a_session_that_did_not_start_is_an_error():
    end = claude_bg.ending(tail(end_line("not-started")))
    assert (end.outcome, end.detail) == ("error", "not-started")


def test_an_api_error_at_the_end_of_a_blocked_session_is_still_read():
    last = {"api_error": True, "error": "authentication_failed", "text": "Please run /login · API Error: 403"}
    end = claude_bg.ending(tail(end_line("blocked", last=last)))
    assert (end.outcome, end.detail) == ("error", "login")


@pytest.mark.parametrize(
    "last",
    [
        {"api_error": True, "error": "rate_limit", "text": ""},
        {"api_error": True, "error": "", "text": "You've hit your limit · resets 6pm"},
    ],
)
def test_a_last_message_that_is_a_limit_error_is_a_usage_limit_with_no_reset(last):
    # Neither names a reset in UTC with a timestamp to read it against.
    end = claude_bg.ending(tail(end_line("done", last=last)))
    assert (end.outcome, end.resets_at, end.session_id) == ("usage-limit", None, SESSION)


AT = "2026-12-01T18:05:00.123Z"


@pytest.mark.parametrize(
    ("text", "at", "resets"),
    [
        # The shapes seen in pilot's transcripts.
        ("You've hit your 5-hour limit · resets 7:10pm (UTC) · out of usage credits", AT, "2026-12-01T19:10:00+00:00"),
        ("You've hit your Fable limit · resets Dec 2, 12am (UTC)", AT, "2026-12-02T00:00:00+00:00"),
        ("You've hit your Fable limit · resets 12am (UTC)", AT, "2026-12-02T00:00:00+00:00"),
        # A time earlier in the day than the message is the next day's; a date past the year's end, next year's.
        ("You've hit your 5-hour limit · resets 2am (UTC)", AT, "2026-12-02T02:00:00+00:00"),
        ("You've hit your Fable limit · resets Jan 3, 9:30am (UTC)", "2026-12-30T10:00:00Z", "2027-01-03T09:30:00+00:00"),
        # Not read: another zone, no timestamp, no such date, too far off.
        ("You've hit your 5-hour limit · resets 7:10pm (Europe/London)", AT, None),
        ("You've hit your 5-hour limit · resets 7:10pm (UTC)", "", None),
        ("You've hit your Fable limit · resets Feb 30, 12am (UTC)", AT, None),
        ("You've hit your Fable limit · resets Nov 2, 12am (UTC)", AT, None),
        ("You've hit your 5-hour limit · resets 13pm (UTC)", AT, None),
    ],
)
def test_a_usage_limit_s_reset_is_read_from_its_text_against_its_timestamp(text, at, resets):
    last = {"api_error": True, "error": "rate_limit", "text": text, "at": at}
    end = claude_bg.ending(tail(end_line("done", last=last)))
    assert end.outcome == "usage-limit"
    assert (end.resets_at.isoformat() if end.resets_at else None) == resets


def test_the_end_summary_keeps_the_last_message_s_timestamp():
    lines = [{"type": "assistant", "timestamp": AT, "isApiErrorMessage": True, "error": "rate_limit",
              "message": {"id": "m", "content": [{"type": "text", "text": "resets 7:10pm (UTC)"}]}}]
    assert bg_end.summary([json.dumps(line) for line in lines], 0)["last"]["at"] == AT


def test_another_api_error_at_the_end_is_an_error_and_a_login_one_says_so():
    end = claude_bg.ending(tail(end_line("done", last={"api_error": True, "error": "overloaded", "text": "Overloaded"})))
    assert (end.outcome, end.detail) == ("error", "overloaded")
    end = claude_bg.ending(tail(end_line("done", last={"api_error": True, "error": "", "text": "OAuth token has expired"})))
    assert (end.outcome, end.detail) == ("error", "login")
    # The shape seen on pilot: a 403 the CLI reads as a login to redo.
    failed = {"api_error": True, "error": "authentication_failed", "text": "Please run /login · API Error: 403"}
    assert claude_bg.ending(tail(end_line("done", last=failed))).detail == "login"
    # Text that names a limit is believed only from an API error, as -p's is from an error result.
    end = claude_bg.ending(tail(end_line("done", last={"api_error": False, "error": "", "text": "usage limit reached"})))
    assert end.outcome == "finished"


def test_a_run_killed_at_its_cap_still_names_its_session_from_the_start_line():
    start = json.dumps({"type": "bg-start", "session_id": SESSION})
    end = claude_bg.ending(tail(start))
    assert (end.outcome, end.session_id, end.cost_usd, end.tokens_in) == ("unknown", SESSION, None, None)
    assert claude_bg.ending(b"") == claude_bg.ending(b"garbage") == claude_bg.AgentEnd("unknown")


@pytest.mark.parametrize("session", ["--resume", "db81364d", None, 7])
def test_a_session_that_is_not_a_uuid_is_never_named(session):
    assert claude_bg.ending(tail(end_line(session=session))).session_id is None
    assert claude_bg.ending(tail(json.dumps({"type": "bg-start", "session_id": session}))).session_id is None


def test_a_negative_cost_or_a_bad_count_is_left_out():
    end = claude_bg.ending(tail(end_line(cost_usd=-1, usage={"input_tokens": True, "output_tokens": -3, "cache_read_input_tokens": 4})))
    assert (end.cost_usd, end.tokens_in, end.tokens_out, end.cache_read, end.cache_write) == (None, None, None, 4, None)


def test_the_last_end_line_wins():
    end = claude_bg.ending(tail(end_line("failed"), end_line("done")))
    assert end.outcome == "finished"

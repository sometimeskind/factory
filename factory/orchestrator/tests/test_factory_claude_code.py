"""The Claude Code adapter (claude_code.py): the command line a run's launcher runs, and how
a session's last output is read. The events are made up in the shape of `claude -p
--output-format stream-json`."""

import json

from factory.orchestrator import claude_code
from factory.orchestrator.claude_code import AgentEnd, AgentJob

JOB = AgentJob(
    run_dir="/var/home/factory/runs/deploy-check-20261126T120000Z-abc123",
    role_dir="/var/home/factory/runs/deploy-check-20261126T120000Z-abc123/kit/role",
    system_prompt_file="/var/home/factory/runs/deploy-check-20261126T120000Z-abc123/kit/system-prompt.md",
    prompt="You are run deploy-check-20261126T120000Z-abc123.",
    session_id="0b9e3c2a-5d1f-4c8e-9a7b-123456789abc",
)


def flag(argv, name):
    return argv[argv.index(name) + 1]


def test_the_command_line_has_phase_zeros_flags_and_the_role():
    argv = claude_code.argv(JOB)
    assert argv[:2] == ["claude", "-p"] and argv[-1] == JOB.prompt
    assert flag(argv, "--setting-sources") == ""
    assert flag(argv, "--plugin-dir") == JOB.role_dir
    assert flag(argv, "--settings") == f"{JOB.role_dir}/settings.json"
    assert flag(argv, "--append-system-prompt-file") == JOB.system_prompt_file
    assert flag(argv, "--permission-mode") == "dontAsk"
    assert flag(argv, "--session-id") == JOB.session_id
    assert flag(argv, "--output-format") == "stream-json" and "--verbose" in argv


def test_the_session_gets_no_mcp_server_so_no_board():
    argv = claude_code.argv(JOB)
    assert "--strict-mcp-config" in argv and "--mcp-config" not in argv
    assert "--bg" not in argv and "--dangerously-skip-permissions" not in argv


def tail(*events, cut=b""):
    return cut + b"\n".join(json.dumps(event).encode() for event in events) + b"\n"


def result(**fields):
    return {"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.42, "session_id": JOB.session_id, **fields}


def test_a_session_that_ended_without_an_error_finished():
    end = claude_code.ending(tail({"type": "assistant"}, result(), cut=b'ped": "a line cut by the tail"}\n'))
    assert end == AgentEnd("finished", cost_usd=0.42, session_id=JOB.session_id)


def test_a_usage_limit_is_told_apart_from_other_errors():
    said = result(is_error=True, result="Claude AI usage limit reached|1764172800")
    assert claude_code.ending(tail(said)).outcome == "usage-limit"
    rejected = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}}
    assert claude_code.ending(tail(rejected)).outcome == "usage-limit"
    other = claude_code.ending(tail(result(is_error=True, result="API Error: 500", terminal_reason="api_error")))
    assert (other.outcome, other.detail) == ("error", "api_error")
    login = claude_code.ending(tail(result(is_error=True, result="OAuth token has expired")))
    assert login.detail == "login"


def test_no_result_event_is_an_unknown_end():
    assert claude_code.ending(b"").outcome == "unknown"
    assert claude_code.ending(tail({"type": "assistant"})).outcome == "unknown"
    assert claude_code.ending(b"\x00\xffnot json\n").outcome == "unknown"

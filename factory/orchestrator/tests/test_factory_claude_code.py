"""The Claude Code adapter (claude_code.py): the command line a run's launcher runs, and how
a session's last output is read. The events are made up in the shape of `claude -p
--output-format stream-json`."""

import json
from dataclasses import replace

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


def test_a_lean_job_names_its_tools_and_moves_the_dynamic_sections():
    argv = claude_code.argv(replace(JOB, tools=("Bash", "Read"), static_system_prompt=True, mcp_config="/kit/mcp.json"))
    assert flag(argv, "--tools") == "Bash,Read" and "--exclude-dynamic-system-prompt-sections" in argv
    # --tools is variadic: with no flag after its value it reads the prompt as a tool.
    assert argv[argv.index("--tools") + 2].startswith("--") and argv[-1] == JOB.prompt


def test_a_job_that_asks_for_neither_gets_claude_codes_defaults():
    argv = claude_code.argv(JOB)
    assert "--tools" not in argv and "--exclude-dynamic-system-prompt-sections" not in argv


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


# A session's last line as Claude Code 2.1.339 prints it (#3692): the `usage` keys are the ones
# its assistant events carried in a live run's `harness.out` on 2026-12-10; the numbers and IDs
# are made up.
RESULT_LINE = (
    b'{"type":"result","subtype":"success","is_error":false,"api_error_status":null,'
    b'"duration_ms":1834221,"duration_api_ms":1240117,"num_turns":87,"result":"Done.",'
    b'"stop_reason":"end_turn","session_id":"0b9e3c2a-5d1f-4c8e-9a7b-123456789abc",'
    b'"total_cost_usd":3.0712,"usage":{"input_tokens":214,"cache_creation_input_tokens":182330,'
    b'"cache_read_input_tokens":4410985,"output_tokens":41207,"server_tool_use":'
    b'{"web_search_requests":0,"web_fetch_requests":0},"service_tier":"standard","cache_creation":'
    b'{"ephemeral_1h_input_tokens":182330,"ephemeral_5m_input_tokens":0},"inference_geo":"global",'
    b'"speed":"standard"},"modelUsage":{"claude-opus-5-5":{"inputTokens":214,"outputTokens":41207,'
    b'"cacheReadInputTokens":4410985,"cacheCreationInputTokens":182330,"costUSD":3.0712}},'
    b'"permission_denials":[],"uuid":"5e0f2a51-0c55-4d55-9d0e-6a2b8f1c7d10"}\n'
)


def test_the_token_split_is_read_from_the_result_s_usage():
    end = claude_code.ending(tail({"type": "assistant"}) + RESULT_LINE)
    assert end == AgentEnd(
        "finished",
        cost_usd=3.0712,
        session_id=JOB.session_id,
        tokens_in=214,
        tokens_out=41207,
        cache_read=4410985,
        cache_write=182330,
    )


def test_a_count_that_is_missing_or_not_whole_is_absent():
    usage = {"input_tokens": "214", "output_tokens": True, "cache_read_input_tokens": 1.5, "cache_creation_input_tokens": 9}
    end = claude_code.ending(tail(result(usage=usage)))
    assert (end.tokens_in, end.tokens_out, end.cache_read, end.cache_write) == (None, None, None, 9)
    assert claude_code.ending(tail(result(usage="none"))).tokens_in is None
    # An error end keeps what the session used.
    failed = claude_code.ending(tail(result(is_error=True, terminal_reason="api_error", usage={"output_tokens": 12})))
    assert (failed.outcome, failed.tokens_out, failed.tokens_in) == ("error", 12, None)


def test_no_result_event_is_an_unknown_end():
    assert claude_code.ending(b"").outcome == "unknown"
    assert claude_code.ending(tail({"type": "assistant"})).outcome == "unknown"
    assert claude_code.ending(b"\x00\xffnot json\n").outcome == "unknown"

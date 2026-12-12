"""The Antigravity CLI adapter (agy.py): the command line a run's launcher runs, and how a
run's last output is read. The events are made up in the shape of `agy -p --output-format
stream-json` as Google's headless docs show it."""

import dataclasses
import json
from datetime import UTC, datetime, timedelta

import pytest

from factory.orchestrator import agy
from factory.orchestrator.claude_code import AgentEnd, AgentJob

RUN = "/var/home/factory/runs/review-20261207T120000Z-abc123"
JOB = AgentJob(
    run_dir=RUN,
    role_dir=f"{RUN}/kit/role",
    system_prompt_file=f"{RUN}/kit/system-prompt.md",
    prompt="You are run review-20261207T120000Z-abc123.",
    session_id="0b9e3c2a-5d1f-4c8e-9a7b-123456789abc",
)


def flag(argv, name):
    return argv[argv.index(name) + 1]


def result(**fields):
    return json.dumps({"event": "result", "result": fields}).encode() + b"\n"


def test_the_command_line_is_headless_stream_json_on_the_default_model():
    argv = agy.argv(JOB)
    assert argv[0] == "agy" and argv[-2:] == ["-p", JOB.prompt]
    assert flag(argv, "--output-format") == "stream-json"
    assert flag(argv, "--model") == "gemini-4-neon-high"
    assert "--disable-slash-commands" in argv


def test_a_model_in_the_job_wins():
    argv = agy.argv(dataclasses.replace(JOB, model="gemini-4-neon-xhigh"))
    assert flag(argv, "--model") == "gemini-4-neon-xhigh"


def test_the_run_never_approves_its_own_actions():
    argv = agy.argv(JOB)
    assert "--dangerously-skip-permissions" not in argv and "--mode" not in argv
    assert not any(arg.startswith("--remote") for arg in argv)


def test_a_run_given_an_mcp_server_is_refused():
    # #3410: the Gemini run's kit has no mcp.json, and no MCP server reaches Google.
    with pytest.raises(agy.UnsupportedJob):
        agy.argv(dataclasses.replace(JOB, mcp_config=f"{RUN}/kit/mcp.json"))


def test_a_resumed_run_is_refused():
    with pytest.raises(agy.UnsupportedJob):
        agy.argv(dataclasses.replace(JOB, resume=True))


def test_the_runner_text_and_the_system_prompt_stay_out_of_the_flags():
    # agy has no system prompt flag: the launcher puts it in the per-run HOME.
    argv = agy.argv(JOB)
    assert JOB.system_prompt_file not in argv and JOB.role_dir not in argv
    assert agy.SYSTEM_PROMPT_PATH == ".gemini/AGENTS.md"
    assert agy.SETTINGS_PATH == ".gemini/antigravity-cli/settings.json"


def test_a_successful_run_is_finished_with_its_conversation():
    tail = b'{"event":"step_upd' + b"\n" + result(
        conversation_id="c3b66b04-872b-4fbe-a3a4-058a026ef20a",
        status="SUCCESS",
        response="LGTM",
        usage={"input_tokens": 10418, "output_tokens": 589},
    )
    assert agy.ending(tail) == AgentEnd("finished", session_id="c3b66b04-872b-4fbe-a3a4-058a026ef20a")


def test_no_result_is_unknown():
    assert agy.ending(b'{"event":"init","init":{}}\n{"event":"step_update"}\n') == AgentEnd("unknown")
    assert agy.ending(b"") == AgentEnd("unknown")
    # A claude-shaped result is not agy's.
    assert agy.ending(b'{"type":"result","is_error":false}\n') == AgentEnd("unknown")


@pytest.mark.parametrize(
    "error",
    [
        "5-hour usage limit reached",
        "You have exhausted your quota on this model.",
        "Your AI credits balance is too low to continue.",
        "Your organization's prepaid balance is insufficient. Contact your administrator to add funds.",
    ],
)
def test_a_quota_refusal_is_a_usage_limit(error):
    end = agy.ending(result(conversation_id="c1", status="ERROR", error=error))
    assert end == AgentEnd("usage-limit", session_id="c1")


def test_the_individual_quota_refusal_is_a_usage_limit_until_its_reset():
    # The live text (#3840), from a shadow run on 2026-12-10: the Google AI Pro quota.
    error = "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 88h40m5s."
    now = datetime(2026, 12, 10, 19, 2, 6, tzinfo=UTC)
    end = agy.ending(result(conversation_id="c4", status="ERROR", error=error), now=now)
    assert end == AgentEnd("usage-limit", session_id="c4", resets_at=now + timedelta(hours=88, minutes=40, seconds=5))


@pytest.mark.parametrize(
    ("said", "after"),
    [
        ("Resets in 4h.", timedelta(hours=4)),
        ("Resets in 12m30s.", timedelta(minutes=12, seconds=30)),
        ("resets in 2d3h", timedelta(days=2, hours=3)),
        ("Resets soon.", None),
        ("", None),
    ],
)
def test_the_reset_is_read_from_any_parts_of_the_duration(said, after):
    now = datetime(2026, 12, 10, 19, 0, tzinfo=UTC)
    end = agy.ending(result(conversation_id="c5", status="ERROR", error=f"Individual quota reached. {said}"), now=now)
    assert end.outcome == "usage-limit"
    assert end.resets_at == (now + after if after is not None else None)


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        ("authentication required", "login"),
        ("failed to retrieve token: secret keyring is locked", "login"),
        ("invalid model selection: gemini-4-nope", "model"),
        ("something else broke", "error"),
        ("", "error"),
    ],
)
def test_an_error_names_what_failed(error, detail):
    end = agy.ending(result(conversation_id="", status="ERROR", error=error))
    assert end == AgentEnd("error", detail=detail)


@pytest.mark.parametrize("status", ["CANCELED", "INTERRUPTED", "INVALID", "WAITING"])
def test_a_turn_that_did_not_succeed_is_an_error_named_by_its_status(status):
    assert agy.ending(result(conversation_id="c2", status=status)) == AgentEnd("error", detail=status.lower(), session_id="c2")


def test_the_last_result_counts():
    tail = result(conversation_id="c3", status="ERROR", error="x") + result(conversation_id="c3", status="SUCCESS")
    assert agy.ending(tail).outcome == "finished"


def test_a_headless_ask_denial_with_empty_response_is_a_permission_error():
    """Seen live 2026-12-08 (#3410): in headless mode, an unallowed Ask tool halts the turn
    with status=SUCCESS, empty response, and non-empty denied_actions (exit 0)."""
    tail = result(
        conversation_id="1abc9bea-3645-4f51-a841-780b5f914588",
        status="SUCCESS",
        response="",
        denied_actions=[{"action": "command", "display_name": "Bash"}],
    )
    assert agy.ending(tail) == AgentEnd(
        "error",
        detail="permission",
        session_id="1abc9bea-3645-4f51-a841-780b5f914588",
    )


def test_a_success_with_non_empty_response_stays_finished_even_with_denied_actions():
    tail = result(
        conversation_id="c4",
        status="SUCCESS",
        response="done\n",
        denied_actions=[{"action": "command", "display_name": "Bash"}],
    )
    assert agy.ending(tail) == AgentEnd("finished", session_id="c4")

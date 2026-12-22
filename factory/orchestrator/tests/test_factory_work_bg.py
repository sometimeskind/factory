"""A `work` stage on `claude --bg` (#3242, runner.py with claude_bg.py): the session is Claude
Code's, so the runner keeps the one the end names; a ticket whose run named none starts its
next run in its parked directory with a new session; the role must keep its edits in its clones;
and a run is read by the harness it started with."""

import asyncio
import json
from dataclasses import replace

import pytest
from helpers_factory import STAGES, FakeSchemas, config
from test_factory_runner import (
    EXITED,
    GH_TOKEN,
    RUN_TOKEN,
    TIMEOUT,
    FakeDispatcher,
    FakeRunBoard,
    FakeSudo,
    harness_tail,
    run_line,
    untar,
)
from test_factory_work_ticket import FIRST, ON_ISSUE, READY, SECOND, THIRD, WIDGETS

from factory.orchestrator import tickets
from factory.orchestrator.config import Seat
from factory.orchestrator.runner import Run, RunnerError, SystemdRunner
from factory.orchestrator.secret import Secret
from factory.orchestrator.tokens import GitHubToken

SESSION ="db81364d-9ac6-4897-bd22-602dc45cc843"
BG_STAGES = {**STAGES, "work": replace(STAGES["work"], harness="claude-bg")}


@pytest.fixture
def definition(tmp_path):
    root = tmp_path / "factory"
    role = root / "roles" / "work"
    role.mkdir(parents=True)
    (role / "AGENTS.md").write_text("You do the work.\n")
    (role / "settings.json").write_text(json.dumps({"model": "opus", "worktree": {"bgIsolation": "none"}}))
    return root


def bg_tail(state="done", session=SESSION, **more):
    end = {"type": "bg-end", "state": state, "session_id": session, "usage": {"input_tokens": 3, "output_tokens": 4}, "cost_usd": 0.4, "last": None, "requests": 2, **more}
    return (json.dumps({"type": "bg-start", "session_id": session}) + "\n" + json.dumps(end) + "\n").encode()


class World:
    def __init__(self, tmp_path, definition, stages=BG_STAGES, sudo=None):
        self.sudo = sudo or FakeSudo({"result.json": READY, "harness.tail": bg_tail()})
        self.log, self.state = [], EXITED
        self.state_dir = tmp_path / "state"
        self.runner = SystemdRunner(
            config(stages=stages),
            state_dir=self.state_dir,
            runtime_dir=tmp_path / "runtime",
            definition_dir=definition,
            open_board=lambda token: FakeRunBoard(self.log, ON_ISSUE),
            sudo=self.sudo,
            show=lambda run_id: self.state,
            sha="abc1234",
            pr_branch=lambda repo, number: "fix/loop-41",
            result_schemas=FakeSchemas(),
        )

    def start(self, run_id):
        token = GitHubToken(Secret(GH_TOKEN), "2026-11-29T13:00:00Z", (WIDGETS,), {"contents": "write"})
        asyncio.run(self.runner.start(Run(ON_ISSUE, run_id, Secret(RUN_TOKEN), Seat("oslo", "normal"), token, 180)))
        return [args for args, _ in self.sudo.calls if args[0] == "start"][-1], untar(self.sudo.calls[-1][1])

    def finish(self):
        return asyncio.run(self.runner.finish(FakeDispatcher()))

    def ticket(self):
        (ticket,) = tickets.every(self.state_dir / tickets.DIR)
        return ticket


def test_a_bg_run_starts_with_no_session_of_the_runner_s_and_the_ticket_keeps_the_end_s(tmp_path, definition, capsys):
    world = World(tmp_path, definition)
    _, kit = world.start(FIRST)
    agent, manifest = json.loads(kit["agent.json"]), json.loads(kit["manifest.json"])
    assert agent["harness"] == "claude-bg" and agent["argv"][:2] == ["claude-bg", "--bg"]
    assert "--session-id" not in agent["argv"] and "--resume" not in agent["argv"]
    assert (manifest["harness"], manifest["session_id"]) == ("claude-bg", None)
    # The launcher's end summary is in the kit, beside the result check.
    assert "check/bg_end.py" in kit and b"def summary" in kit["check/bg_end.py"]
    assert world.finish() == 0 and world.sudo.commands() == ["start", "collect", "park"]
    assert world.ticket()["session_id"] == SESSION
    fields = run_line(capsys.readouterr().out)
    assert (fields["session"], fields["harness"], fields["cost_usd"], fields["tokens_in"]) == (SESSION, "finished", "0.40", "3")


def test_the_ticket_s_next_bg_run_resumes_the_session_the_end_named(tmp_path, definition):
    world = World(tmp_path, definition)
    world.start(FIRST)
    world.finish()
    args, kit = world.start(SECOND)
    agent, manifest = json.loads(kit["agent.json"])["argv"], json.loads(kit["manifest.json"])
    assert args == ["start", SECOND, "180", "yes", FIRST]
    assert agent[agent.index("--resume") + 1] == SESSION
    assert (manifest["session_id"], manifest["resumes"], manifest["resume"]) == (SESSION, FIRST, True)
    assert f"ran before, as {FIRST}" in agent[-1]


def test_a_bg_run_with_a_dead_tool_is_hollow_by_its_end_s_own_counts(tmp_path, definition, capsys):
    # homelab#3483: a --bg run has no stream, so its end line carries the transcript's counts.
    world = World(tmp_path, definition)
    world.start(FIRST)
    world.sudo.collected = {"result.json": READY, "harness.tail": bg_tail(tools={"Bash": [4, 4], "Write": [1, 0]})}
    assert world.finish() == 0 and "out" not in world.sudo.commands()
    fields = run_line(capsys.readouterr().out)
    assert (fields["outcome"], fields["released"], fields["dead_tools"]) == ("hollow", "result-refused", "Bash")
    assert (fields["tool_calls"], fields["tool_errors"]) == ("5", "4") and [call[0] for call in world.log] == ["my_item"]


def test_a_bg_run_whose_end_has_no_counts_is_submitted(tmp_path, definition, capsys):
    # A run whose kit was packed before the counts.
    world = World(tmp_path, definition)
    world.start(FIRST)
    assert world.finish() == 0
    fields = run_line(capsys.readouterr().out)
    assert (fields["tool_calls"], fields["tool_errors"]) == ("-", "-") and fields["outcome"] != "hollow"


def test_a_capped_bg_run_keeps_the_session_its_launcher_named_before_the_kill(tmp_path, definition, capsys):
    world = World(tmp_path, definition)
    world.sudo.collected = {"harness.tail": json.dumps({"type": "bg-start", "session_id": SESSION}).encode() + b"\n"}
    world.start(FIRST)
    world.state = TIMEOUT
    assert world.finish() == 0 and world.sudo.commands() == ["start", "collect", "park"]
    assert world.ticket()["session_id"] == SESSION
    fields = run_line(capsys.readouterr().out)
    assert (fields["outcome"], fields["session"]) == ("cap", SESSION)


def test_a_bg_run_that_named_no_session_leaves_the_ticket_a_new_one_in_its_directory(tmp_path, definition, capsys):
    world = World(tmp_path, definition)
    world.sudo.collected = {}
    world.start(FIRST)
    world.state = TIMEOUT
    world.finish()
    assert world.ticket()["session_id"] is None and world.ticket()["home"] == FIRST
    assert run_line(capsys.readouterr().out)["session"] == "-"
    world.state = EXITED
    args, kit = world.start(SECOND)
    agent, manifest = json.loads(kit["agent.json"])["argv"], json.loads(kit["manifest.json"])
    # The parked directory, its clones and branches, with a new conversation.
    assert args == ["start", SECOND, "180", "yes", FIRST] and "--resume" not in agent
    assert (manifest["resumes"], manifest["resume"], manifest["session_id"]) == (FIRST, False, None)
    assert "ran before" not in agent[-1] and f"An earlier run of this ticket, {FIRST}" in agent[-1]
    world.sudo.collected = {"result.json": READY, "harness.tail": bg_tail()}
    world.finish()
    assert world.ticket()["session_id"] == SESSION and world.ticket()["home"] == FIRST


def test_a_capped_bg_run_whose_collect_fails_keeps_the_session_it_started_with(tmp_path, definition, capsys):
    world = World(tmp_path, definition)
    world.start(FIRST)
    world.finish()
    world.start(SECOND)
    world.sudo.refuse_collect = True
    world.state = TIMEOUT
    assert world.finish() == 0
    assert world.ticket()["session_id"] == SESSION
    assert "its session not read at the cap" in capsys.readouterr().out


def test_a_ticket_s_session_that_is_not_a_uuid_is_never_resumed(tmp_path, definition, capsys):
    world = World(tmp_path, definition)
    world.start(FIRST)
    world.finish()
    ticket = world.ticket()
    path = next((world.state_dir / tickets.DIR).iterdir())
    path.write_text(json.dumps(ticket | {"session_id": "--dangerously-skip-permissions"}))
    args, kit = world.start(SECOND)
    agent = json.loads(kit["agent.json"])["argv"]
    # Refused as a session, so the ticket starts again elsewhere, as for a lost directory.
    assert args == ["start", SECOND, "180", "yes"] and "--resume" not in agent
    assert "--dangerously-skip-permissions" not in agent
    assert "not resumed, started fresh" in capsys.readouterr().out


def test_an_end_that_names_a_session_that_is_not_a_uuid_leaves_the_one_the_run_started_with(tmp_path, definition):
    world = World(tmp_path, definition)
    world.start(FIRST)
    world.finish()
    world.sudo.collected = {"result.json": READY, "harness.tail": bg_tail(session="--resume")}
    world.start(SECOND)
    world.finish()
    assert world.ticket()["session_id"] == SESSION


def test_a_role_that_would_move_its_edits_out_of_its_clones_does_not_start_on_bg(tmp_path, definition):
    (definition / "roles" / "work" / "settings.json").write_text(json.dumps({"model": "opus"}))
    world = World(tmp_path, definition)
    with pytest.raises(RunnerError, match="bgIsolation"):
        world.start(FIRST)
    assert world.sudo.commands() == [] and world.runner.records() == []


def test_a_run_is_read_by_the_harness_it_started_with(tmp_path, definition):
    # Started on -p; the stage is switched to --bg before the collect.
    sudo = FakeSudo({"result.json": READY, "harness.tail": harness_tail(session_id="s-1")})
    before = World(tmp_path, definition, stages=STAGES, sudo=sudo)
    _, kit = before.start(FIRST)
    session = json.loads(kit["manifest.json"])["session_id"]
    after = World(tmp_path, definition, sudo=sudo)
    assert after.finish() == 0
    assert after.ticket()["session_id"] == session and after.ticket()["cost_usd"] == 0.31


def test_a_p_ticket_resumes_on_bg_once_the_stage_is_switched(tmp_path, definition):
    sudo = FakeSudo({"result.json": READY, "harness.tail": harness_tail()})
    before = World(tmp_path, definition, stages=STAGES, sudo=sudo)
    before.start(FIRST)
    before.finish()
    session = before.ticket()["session_id"]
    after = World(tmp_path, definition, sudo=sudo)
    _, kit = after.start(SECOND)
    agent = json.loads(kit["agent.json"])
    assert agent["harness"] == "claude-bg" and agent["argv"][agent["argv"].index("--resume") + 1] == session
    sudo.collected = {"result.json": READY, "harness.tail": bg_tail()}
    after.finish()
    # The end names the session it went on: the same one, by Claude Code's ID.
    assert after.ticket()["session_id"] == SESSION
    _, kit = after.start(THIRD)
    argv = json.loads(kit["agent.json"])["argv"]
    assert argv[argv.index("--resume") + 1] == SESSION

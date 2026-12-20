"""A ticket's `work` runs (runner.py, tickets.py): the first is parked at its end, the next
starts in its directory with the session resumed, the ticket counts what its runs used, and
the directory goes when the issue is closed."""

import asyncio
import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from helpers_factory import HOMELAB, STAGES, config
from test_factory_runner import (
    EXITED,
    GH_TOKEN,
    GONE,
    RUN_TOKEN,
    FakeDispatcher,
    FakeRunBoard,
    FakeSudo,
    harness_tail,
    run_line,
    untar,
)

from factory.orchestrator import claude_code, tickets
from factory.orchestrator.config import Seat
from factory.orchestrator.runner import Run, RunnerError, SystemdRunner
from factory.orchestrator.secret import Secret
from factory.orchestrator.tokens import GitHubToken

RESULTS = Path(__file__).resolve().parents[2] / "results"
WIDGETS = "sometimeskind/widgets"
FIRST, SECOND, THIRD = (f"work-20261129T12000{n}Z-abc12{n}" for n in (1, 2, 3))
ON_ISSUE = {"id": "wrk00001", "kind": "work", "fields": {"kind": "work", "issue": {"repo": HOMELAB, "number": 41}, "repo": WIDGETS, "files": ["a.txt"], "pull_requests": 2}}
ON_PR = {"id": "wrk00002", "kind": "work", "fields": {"kind": "work", "repo": WIDGETS, "number": 7, "head_sha": "a" * 40, "cause": "review-blocked"}}
READY = {"close": {"outcome": "ready", "summary": "The widget is fixed.", "pr": {"repo": WIDGETS, "number": 7}, "head_sha": "b" * 40, "more": True}}


@pytest.fixture
def definition(tmp_path):
    root = tmp_path / "factory"
    role = root / "roles" / "work"
    role.mkdir(parents=True)
    (role / "AGENTS.md").write_text("You do the work.\n")
    (role / "settings.json").write_text(json.dumps({"model": "opus"}))
    (root / "results").mkdir()
    shutil.copy(RESULTS / "work.json", root / "results" / "work.json")
    return root


class World:
    """One runner over several runs: the wrapper's calls and the board's are kept."""

    def __init__(self, tmp_path, definition, closed=None, fail=()):
        self.sudo, self.log, self.item, self.state = FakeSudo({"result.json": READY, "harness.tail": harness_tail()}, fail=fail), [], ON_ISSUE, EXITED
        self.closed = {} if closed is None else closed
        self.branches = {(WIDGETS, 7): "fix/loop-41"}
        self.state_dir = tmp_path / "state"
        self.runner = SystemdRunner(
            config(stages=STAGES),
            state_dir=self.state_dir,
            runtime_dir=tmp_path / "runtime",
            definition_dir=definition,
            open_board=lambda token: FakeRunBoard(self.log, self.item),
            sudo=self.sudo,
            show=lambda run_id: self.state,
            sha="abc1234",
            issue_closed=lambda repo, number: self.closed.get((repo, number)),
            pr_branch=lambda repo, number: self.branches.get((repo, number)),
        )

    def start(self, run_id, item=ON_ISSUE):
        self.item = item
        token = GitHubToken(Secret(GH_TOKEN), "2026-11-29T13:00:00Z", (WIDGETS,), {"contents": "write"})
        asyncio.run(self.runner.start(Run(item, run_id, Secret(RUN_TOKEN), Seat("oslo", "normal"), token, 180)))
        return [args for args, _ in self.sudo.calls if args[0] == "start"][-1], untar(self.sudo.calls[-1][1])

    def finish(self):
        return asyncio.run(self.runner.finish(FakeDispatcher()))

    def ticket(self):
        (ticket,) = tickets.every(self.state_dir / tickets.DIR)
        return ticket


def test_a_ticket_s_first_run_is_new_and_parked_at_its_end(tmp_path, definition, capsys):
    world = World(tmp_path, definition)
    args, kit = world.start(FIRST)
    agent = json.loads(kit["agent.json"])["argv"]
    assert args == ["start", FIRST, "180", "yes"] and "--session-id" in agent and "--resume" not in agent
    assert "ran before" not in agent[-1]
    assert world.finish() == 0
    assert world.sudo.commands() == ["start", "collect", "park"]
    ticket = world.ticket()
    session = agent[agent.index("--session-id") + 1]
    assert (ticket["home"], ticket["session_id"], ticket["runs"]) == (FIRST, session, 1)
    assert ticket["pull_requests"] == [{"repo": WIDGETS, "number": 7}] and ticket["cost_usd"] == 0.31
    fields = run_line(capsys.readouterr().out)
    assert (fields["ticket"], fields["ticket_runs"], fields["ticket_cost_usd"]) == (f"{HOMELAB}#41", "1", "0.31")
    assert fields["minutes"] == "0"
    # A ticket's first run goes on from nothing: it is in no continuation's arm.
    assert "continuation" not in fields


@pytest.mark.parametrize("item", [ON_ISSUE, ON_PR], ids=["the-issue-s-next-item", "a-continuation-item"])
def test_the_ticket_s_next_run_starts_in_the_parked_directory_with_the_session_resumed(tmp_path, definition, item):
    world = World(tmp_path, definition)
    world.start(FIRST)
    world.finish()
    session = world.ticket()["session_id"]
    args, kit = world.start(SECOND, item)
    agent = json.loads(kit["agent.json"])["argv"]
    assert args == ["start", SECOND, "180", "yes", FIRST]
    assert agent[agent.index("--resume") + 1] == session and "--session-id" not in agent
    # Every path the harness is given is the parked directory's, where the unit runs.
    assert f"/runs/{FIRST}/kit/role" in " ".join(agent) and SECOND not in " ".join(agent[:-1])
    assert f"ran before, as {FIRST}" in agent[-1] and "read kit/item.json again" in agent[-1]
    assert world.finish() == 0 and world.sudo.commands()[-2:] == ["collect", "park"]
    ticket = world.ticket()
    assert (ticket["home"], ticket["session_id"], ticket["runs"], ticket["cost_usd"]) == (FIRST, session, 2, 0.62)
    assert ticket["pull_requests"] == [{"repo": WIDGETS, "number": 7}]


@pytest.mark.parametrize(
    ("continuation", "arm"),
    [("resume", "resume"), ("handoff", "handoff"), ("split", "handoff")],
    ids=["resume", "handoff", "split-on-an-odd-issue"],
)
def test_the_ticket_s_next_run_goes_on_in_the_arm_its_config_picks_and_its_run_line_says_which(tmp_path, definition, capsys, continuation, arm):
    # homelab#3693: `[runner] continuation`. Issue 41 is odd, so `split` hands it off.
    world = World(tmp_path, definition)
    world.runner._cfg = config(stages=STAGES, continuation=continuation)
    world.start(FIRST)
    world.finish()
    session = world.ticket()["session_id"]
    capsys.readouterr()
    args, kit = world.start(SECOND, ON_PR)
    agent = json.loads(kit["agent.json"])["argv"]
    # Either arm starts in the parked directory: the clones and the branch are as they were.
    assert args == ["start", SECOND, "180", "yes", FIRST]
    assert json.loads(kit["manifest.json"])["continuation"] == arm
    if arm == "resume":
        assert agent[agent.index("--resume") + 1] == session and f"ran before, as {FIRST}" in agent[-1]
    else:
        # A new session, and a prompt that says the conversation before is not the run's.
        assert "--resume" not in agent and agent[agent.index("--session-id") + 1] != session
        assert f"An earlier run of this ticket, {FIRST}" in agent[-1] and "ran before" not in agent[-1]
    assert world.finish() == 0 and world.sudo.commands()[-2:] == ["collect", "park"]
    assert run_line(capsys.readouterr().out)["continuation"] == arm
    # The ticket keeps the session the run ended in: a handed-off ticket's is the new one.
    assert (world.ticket()["session_id"] == session) == (arm == "resume")


NOTE = "Branch fix/loop-41, PR 7 ready and green.\n\n- Left: the second pull request.\n- Not to redo: the config key."


def test_a_run_s_handoff_note_is_kept_by_the_ticket_and_given_to_its_next_fresh_run(tmp_path, definition):
    # homelab#3693: the note rides in result.json, the ticket keeps it, and a continuation
    # that starts a new session finds it in its kit as handoff.md.
    world = World(tmp_path, definition)
    world.runner._cfg = config(stages=STAGES, continuation="handoff")
    world.sudo.collected = {"result.json": READY | {"handoff": NOTE}, "harness.tail": harness_tail()}
    _, kit = world.start(FIRST)
    # The ticket's first run has no note to read.
    assert "handoff.md" not in kit and "handoff_run" not in json.loads(kit["manifest.json"])
    assert world.finish() == 0
    assert (world.ticket()["handoff"], world.ticket()["handoff_run"]) == (NOTE, FIRST)
    # It never reaches the board.
    assert "Not to redo" not in repr(world.log)
    _, kit = world.start(SECOND, ON_PR)
    assert kit["handoff.md"].decode() == NOTE and json.loads(kit["manifest.json"])["handoff_run"] == FIRST
    prompt = json.loads(kit["agent.json"])["argv"][-1]
    assert f"The ticket's earlier run {FIRST} left a handoff note for you in kit/handoff.md" in prompt


def test_a_handed_off_run_that_writes_no_note_keeps_the_ticket_s_note(tmp_path, definition):
    # homelab#4082: the manifest names the note's writer for the prompt; a run that started
    # from the note and wrote none of its own must not hand that run ID to the ticket as a note.
    world = World(tmp_path, definition)
    world.runner._cfg = config(stages=STAGES, continuation="handoff")
    world.sudo.collected = {"result.json": READY | {"handoff": NOTE}, "harness.tail": harness_tail()}
    world.start(FIRST)
    world.finish()
    world.sudo.collected = {"result.json": READY, "harness.tail": harness_tail()}
    _, kit = world.start(SECOND, ON_PR)
    assert kit["handoff.md"].decode() == NOTE
    assert world.finish() == 0
    assert (world.ticket()["handoff"], world.ticket()["handoff_run"]) == (NOTE, FIRST)


def test_a_resumed_run_gets_no_handoff_file_and_a_run_that_writes_no_note_keeps_the_last(tmp_path, definition):
    world = World(tmp_path, definition)
    world.sudo.collected = {"result.json": READY | {"handoff": NOTE}, "harness.tail": harness_tail()}
    world.start(FIRST)
    world.finish()
    world.sudo.collected = {"result.json": READY, "harness.tail": harness_tail()}
    # The `resume` arm: the session that wrote the note goes on, so the kit has no copy.
    _, kit = world.start(SECOND, ON_PR)
    assert "--resume" in json.loads(kit["agent.json"])["argv"]
    assert "handoff.md" not in kit and "handoff note" not in json.loads(kit["agent.json"])["argv"][-1]
    world.finish()
    assert (world.ticket()["handoff"], world.ticket()["handoff_run"]) == (NOTE, FIRST)
    # A later run that starts fresh (its parked directory is gone) still gets it.

    def sudo(args, stdin):
        world.sudo.calls.append((args, stdin))
        if args[0] == "start" and len(args) == 5:
            raise RunnerError("factory-run start failed (2): no parked run")
        return b""

    world.runner._sudo = sudo
    _, kit = world.start(THIRD)
    assert kit["handoff.md"].decode() == NOTE


def test_split_picks_the_arm_by_the_ticket_s_issue_number():
    def ticket(number):
        return {"issue": {"repo": HOMELAB, "number": number}}

    assert [tickets.arm("split", ticket(number)) for number in (40, 41, 3692, 3693)] == ["resume", "handoff", "resume", "handoff"]
    # Resume and handoff are the arm whatever the number.
    assert {tickets.arm("resume", ticket(number)) for number in (40, 41)} == {"resume"}
    assert {tickets.arm("handoff", ticket(number)) for number in (40, 41)} == {"handoff"}


def test_the_ticket_sums_its_runs_tokens_and_its_run_line_shows_the_totals(tmp_path, definition, capsys):
    world = World(tmp_path, definition)
    first = {"input_tokens": 40, "output_tokens": 9000, "cache_read_input_tokens": 700000, "cache_creation_input_tokens": 60000}
    world.sudo.collected = {"result.json": READY, "harness.tail": harness_tail(usage=first)}
    world.start(FIRST)
    world.finish()
    capsys.readouterr()
    # The second run's end said nothing of its cache writes: it adds nothing to that sum.
    second = {"input_tokens": 12, "output_tokens": 3000, "cache_read_input_tokens": 500000}
    world.sudo.collected = {"result.json": READY, "harness.tail": harness_tail(usage=second)}
    world.start(SECOND)
    world.finish()
    ticket = world.ticket()
    assert (ticket["tokens_in"], ticket["tokens_out"], ticket["cache_read"], ticket["cache_write"]) == (52, 12000, 1200000, 60000)
    assert ticket["cost_usd"] == 0.62
    fields = run_line(capsys.readouterr().out)
    assert (fields["tokens_in"], fields["cache_write"]) == ("12", "-")
    totals = (fields["ticket_tokens_in"], fields["ticket_tokens_out"], fields["ticket_cache_read"], fields["ticket_cache_write"])
    assert totals == ("52", "12000", "1200000", "60000")


def test_a_ticket_from_before_the_token_split_starts_its_sums_at_its_next_run():
    ticket = {"issue": {"repo": HOMELAB, "number": 41}, "pull_requests": [], "runs": 2, "points": 9, "cost_usd": 3.1}
    after = tickets.ended(ticket, FIRST, "s-1", None, 1, 0.5, {"tokens_in": 7, "tokens_out": None, "cache_read": 30, "cache_write": 4})
    assert (after["runs"], after["tokens_in"], after["tokens_out"], after["cache_read"], after["cache_write"]) == (3, 7, 0, 30, 4)


def limits(kit):
    """The run's limits at the end of its system prompt (#3859)."""
    return kit["system-prompt.md"].decode().split("\n\n## This run's limits\n", 1)[1]


def test_a_work_run_is_told_its_ticket_s_cap_and_a_resumed_one_what_the_ticket_used(tmp_path, definition):
    # #3859: the first run's ticket has used nothing; the next one, resumed, is told the
    # ticket's count from its earlier runs, not zero.
    world = World(tmp_path, definition)
    _, kit = world.start(FIRST)
    manifest = json.loads(kit["manifest.json"])
    assert (manifest["cap_minutes"], manifest["ticket_points_cap"], manifest["ticket_points_used"]) == (180, 30, 0)
    assert "\n- Time cap: 180 minutes." in limits(kit)
    assert "\n- Ticket points cap: 30 points" in limits(kit) and "\n- Ticket points used: 0," in limits(kit)
    world.finish()
    # What the first run's windows added to the ticket.
    tickets.keep(world.state_dir / tickets.DIR, world.ticket() | {"points": 12})
    _, kit = world.start(SECOND)
    assert f"ran before, as {FIRST}" in json.loads(kit["agent.json"])["argv"][-1]
    manifest = json.loads(kit["manifest.json"])
    assert (manifest["ticket_points_cap"], manifest["ticket_points_used"]) == (30, 12)
    assert "\n- Ticket points used: 12," in limits(kit)
    world.finish()
    # After the operator let it go on at 12 points, what counts toward the cap is since then.
    tickets.keep(world.state_dir / tickets.DIR, world.ticket() | {"points": 40, "allowed_from": 12})
    _, kit = world.start(THIRD)
    assert json.loads(kit["manifest.json"])["ticket_points_used"] == 28
    assert "\n- Ticket points used: 28," in limits(kit)


def test_a_continuation_item_no_ticket_knows_is_an_ordinary_run(tmp_path, definition):
    world = World(tmp_path, definition)
    args, kit = world.start(FIRST, ON_PR)
    assert args == ["start", FIRST, "180", "yes"]
    # No ticket, so no ticket cap: the run is told its time cap only.
    assert "\n- Time cap: 180 minutes." in limits(kit) and "Ticket points" not in limits(kit)
    assert world.finish() == 0 and world.sudo.commands() == ["start", "collect", "remove"]
    assert tickets.every(world.state_dir / tickets.DIR) == []


def test_a_parked_directory_that_can_t_be_taken_means_a_fresh_start(tmp_path, definition, capsys):
    world = World(tmp_path, definition)
    world.start(FIRST)
    world.finish()

    def sudo(args, stdin):
        world.sudo.calls.append((args, stdin))
        if args[0] == "start" and len(args) == 5:
            raise RunnerError("factory-run start failed (2): no parked run")
        return b""

    world.runner._sudo = sudo
    args, kit = world.start(SECOND)
    agent = json.loads(kit["agent.json"])["argv"]
    assert args == ["start", SECOND, "180", "yes"] and "--session-id" in agent and "ran before" not in agent[-1]
    assert "not resumed, started fresh" in capsys.readouterr().out
    # The ticket keeps what it counted and its pull requests, and gets its new home at the end.
    assert "home" not in world.ticket() and world.ticket()["runs"] == 1


def test_a_start_that_fails_twice_is_the_dispatcher_s_to_release(tmp_path, definition):
    world = World(tmp_path, definition, fail={"start"})
    with pytest.raises(RunnerError):
        world.start(FIRST)
    assert world.runner.records() == []


def test_a_ticket_s_first_run_whose_unit_is_gone_is_parked_by_its_own_id(tmp_path, definition):
    # homelab#4118: a stop or a reboot took the unit, not the directory. It is parked all the
    # same, so the ticket's next run can take it; the launcher finds it by the run's name.
    world = World(tmp_path, definition)
    world.start(FIRST)
    world.state = GONE
    assert world.finish() == 0 and world.sudo.commands() == ["start", "park"]
    assert world.sudo.calls[-1][0] == ["park", FIRST] and world.runner.records() == []
    assert world.ticket()["home"] == FIRST


@pytest.mark.parametrize(("state", "parked"), [(EXITED, SECOND), (GONE, FIRST)], ids=["its-unit-there-by-its-own-id", "its-unit-gone-by-its-home"])
def test_a_ticket_s_run_in_the_parked_directory_is_parked_by_its_home_once_its_unit_is_gone(tmp_path, definition, state, parked):
    # A unit that is there names its directory itself; a gone one's run ID names no
    # directory of its own, so the park names the directory's run, the ticket's home.
    world = World(tmp_path, definition)
    world.start(FIRST)
    world.finish()
    world.start(SECOND, ON_PR)
    world.state = state
    assert world.finish() == 0 and world.sudo.calls[-1][0] == ["park", parked]
    assert world.runner.records() == [] and world.ticket()["home"] == FIRST


def test_a_gone_unit_s_park_that_fails_is_tried_again_next_tick(tmp_path, definition, capsys):
    world = World(tmp_path, definition, fail={"park"})
    world.start(FIRST)
    world.state = GONE
    assert world.finish() == 1 and len(world.runner.records()) == 1
    assert f"runner {FIRST}: RunnerError" in capsys.readouterr().out
    world.sudo.fail.clear()
    assert world.finish() == 0 and world.sudo.commands() == ["start", "park", "park"]
    # Counted once: the second tick only parks.
    assert world.runner.records() == [] and world.ticket()["runs"] == 1


def test_a_run_with_no_ticket_whose_unit_is_gone_is_removed(tmp_path, definition):
    world = World(tmp_path, definition)
    world.start(FIRST, ON_PR)
    world.state = GONE
    assert world.finish() == 0 and world.sudo.calls[-1][0] == ["remove", FIRST] and world.runner.records() == []


def test_the_ticket_counts_the_window_s_points_of_its_runs():
    assert tickets.window_points({"w5_start": "13", "w5_end": "21"}) == 8
    # The window began again during the run: what is used since is the end.
    assert tickets.window_points({"w5_start": "80", "w5_end": "6"}) == 6
    assert tickets.window_points({"w5_start": "13"}) == 0 and tickets.window_points({}) == 0
    ticket = {"issue": {"repo": HOMELAB, "number": 41}, "pull_requests": [], "runs": 0, "points": 0, "cost_usd": 0.0}
    once = tickets.ended(ticket, FIRST, "s-1", READY["close"], 8, 1.25)
    twice = tickets.ended(once, SECOND, "s-1", {"outcome": "gave-up"}, 6, None)
    assert (twice["home"], twice["runs"], twice["points"], twice["cost_usd"]) == (FIRST, 2, 14, 1.25)


def test_the_parked_directory_goes_when_the_issue_is_closed_and_not_before(tmp_path, definition, capsys):
    world = World(tmp_path, definition)
    world.start(FIRST)
    world.finish()
    now = datetime(2026, 11, 29, 14, 0, tzinfo=UTC)
    # GitHub did not say, then says open: the ticket stays, and is asked about once an hour.
    for answer in (None, False):
        world.closed[(HOMELAB, 41)] = answer
        asyncio.run(world.runner.sweep(now))
        assert world.ticket()["home"] == FIRST and "remove" not in world.sudo.commands()
        now += timedelta(hours=2)
    world.closed[(HOMELAB, 41)] = True
    asyncio.run(world.runner.sweep(now - timedelta(hours=1, minutes=30)))
    assert "remove" not in world.sudo.commands()
    capsys.readouterr()
    asyncio.run(world.runner.sweep(now))
    assert world.sudo.calls[-1][0] == ["remove", FIRST] and tickets.every(world.state_dir / tickets.DIR) == []
    assert f"event=ticket ticket={HOMELAB}#41 does=removed runs=1" in capsys.readouterr().out


def test_a_ticket_with_a_run_going_is_not_swept(tmp_path, definition):
    world = World(tmp_path, definition, closed={(HOMELAB, 41): True})
    world.start(FIRST)
    world.finish()
    world.start(SECOND)
    asyncio.run(world.runner.sweep(datetime(2026, 11, 30, tzinfo=UTC)))
    assert "remove" not in world.sudo.commands() and world.ticket()["home"] == FIRST


def test_a_ticket_file_that_is_not_one_is_skipped(tmp_path):
    directory = tmp_path / "tickets"
    directory.mkdir()
    (directory / "x.json").write_text("{")
    (directory / "sometimeskind__homelab__41.json").write_text(json.dumps({"issue": {"repo": HOMELAB, "number": 42}}))
    assert tickets.every(directory) == [] and tickets.of(directory, {"kind": "review", "fields": {}}) is None
    new = tickets.of(directory, ON_ISSUE)
    assert new == {"issue": {"repo": HOMELAB, "number": 41}, "pull_requests": [], "runs": 0, "points": 0, "cost_usd": 0.0}


def test_the_harness_resumes_only_when_asked():
    job = claude_code.AgentJob("/runs/x", "/runs/x/kit/role", "/runs/x/kit/system-prompt.md", "Go.", "s-1")
    assert "--resume" not in claude_code.argv(job)
    resumed = claude_code.argv(claude_code.AgentJob("/runs/x", "/runs/x/kit/role", "/runs/x/kit/system-prompt.md", "Go.", "s-1", resume=True))
    assert resumed[resumed.index("--resume") + 1] == "s-1" and "--session-id" not in resumed


@pytest.mark.parametrize("branch", ["fix/loop-42", "feat/41-widgets", None], ids=["another-ticket-s", "a-session-s", "no-answer"])
def test_a_pull_request_that_is_not_on_the_ticket_s_branch_is_not_the_ticket_s(tmp_path, definition, branch):
    world = World(tmp_path, definition)
    world.branches[(WIDGETS, 7)] = branch
    world.start(FIRST)
    assert world.finish() == 0
    assert world.ticket()["pull_requests"] == [] and world.ticket()["runs"] == 1
    # Its continuation item is then no ticket's: an ordinary run, in a directory of its own.
    args, _ = world.start(SECOND, ON_PR)
    assert args == ["start", SECOND, "180", "yes"]


def test_two_tickets_that_name_one_pull_request_get_neither_its_continuation(tmp_path):
    directory = tmp_path / "tickets"
    for number in (41, 42):
        tickets.keep(directory, {"issue": {"repo": HOMELAB, "number": number}, "pull_requests": [{"repo": WIDGETS, "number": 7}], "home": FIRST, "session_id": "s"})
    assert tickets.of(directory, ON_PR) is None

"""The run's record on the board (homelab#3979): the tick sends each run it collects, and each
lost start it releases, to the dispatcher's `report_run`, with the values the run's
`event=run` line shows, names and counts only. A refused or failing call never fails the
collect, and a run collected again sends the same record."""

import asyncio
import dataclasses
import json
from datetime import UTC, datetime, timedelta

import pytest
from helpers_factory import STAGES, FakeSchemas, config
from test_factory_runner import (
    EXITED,
    GONE,
    HEALTHY,
    ITEM,
    RUN_ID,
    RUN_TOKEN,
    TIMEOUT,
    FakeDispatcher,
    FakeRunBoard,
    FakeSudo,
    a_run,
    harness_tail,
    run_line,
)

from factory.orchestrator import replay, usage
from factory.orchestrator.runner import SystemdRunner, role_sha, run_record
from factory.orchestrator.secret import Secret

FIVE_HOUR_RESETS = datetime(2099, 1, 1, 12, 0, tzinfo=UTC)
WEEK_RESETS = datetime(2099, 1, 5, 0, 0, tzinfo=UTC)
WANTS = [
    {"capability": "metrics", "effect": "blocked", "why": "the alert's history over the week"},
    {"capability": "web", "effect": "slower", "why": "the upstream changelog"},
]
# What a record may hold: the board's `RunRecord` (factory-board kinds.py).
RECORD_FIELDS = {
    "run", "outcome", "minutes", "cost_usd", "w5_start", "w5_end", "w7_start", "w7_end",
    "model", "effort", "harness", "role_sha", "harness_end", "grafana", "egress", "wanted",
}


@pytest.fixture
def definition(tmp_path):
    """A fixture role for deploy-check, as test_factory_runner's."""
    root = tmp_path / "factory"
    role = root / "roles" / "deploy-check"
    role.mkdir(parents=True)
    (role / "AGENTS.md").write_text("You check that a merged change is live and healthy.\n")
    (role / "settings.json").write_text(json.dumps({"model": "sonnet", "effortLevel": "high", "permissions": {"deny": ["WebFetch"]}}))
    return root


def make(tmp_path, definition, collected, *, state=EXITED, fail=()):
    """A runner for a Grafana stage whose windows were read at 33 and 30 points before the
    start and 36 and 31 at the end, with `collected` as what the run left."""
    sudo = FakeSudo(collected, fail=fail)
    stage = dataclasses.replace(STAGES["deploy-check"], kubectl=True, grafana=True)
    log = []
    runner = SystemdRunner(
        config(stages={**STAGES, "deploy-check": stage}),
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "runtime",
        definition_dir=definition,
        open_board=lambda token: FakeRunBoard(log, ITEM, None) if token == Secret(RUN_TOKEN) else pytest.fail("wrong token"),
        sudo=sudo,
        show=lambda run_id: state,
        sha="abc1234",
        usage_probe=lambda now: usage.Reading(0.36, 0.31, FIVE_HOUR_RESETS, now, WEEK_RESETS),
        grafana_counts=tmp_path / "grafana",
        grafana_policy=tmp_path / "policy" / "grafana-gate-policy.toml",
        result_schemas=FakeSchemas(),
    )
    start = usage.Reading(0.33, 0.3, FIVE_HOUR_RESETS, datetime(2026, 11, 26, 12, 0, tzinfo=UTC), WEEK_RESETS)
    asyncio.run(runner.start(dataclasses.replace(a_run(), usage=start)))
    return runner, sudo, log


def collect(runner, queue=None):
    queue = queue or FakeDispatcher()
    status = asyncio.run(runner.finish(queue))
    return status, queue


def errors(out):
    return [line for line in out.splitlines() if line.startswith("event=error ")]


# --- the record of a submitted run ---


def variant(definition):
    """The variant a run of the fixture role is of, as its record has it."""
    return {"model": "sonnet", "effort": "high", "harness": "claude", "role_sha": role_sha(definition / "roles" / "deploy-check")}


def test_a_submitted_run_is_reported_with_what_its_run_line_shows(tmp_path, definition, capsys):
    result = {"close": HEALTHY["close"] | {"wanted": WANTS}}
    files = {"result.json": result, "harness.tail": harness_tail(), "egress/full": b"x"}
    runner, _, log = make(tmp_path, definition, files)
    (tmp_path / "grafana").mkdir()
    (tmp_path / "grafana" / f"{RUN_ID}.json").write_text(json.dumps({"run": RUN_ID, "calls": 5, "gated": 1, "refused": 0}))
    status, queue = collect(runner)
    out = capsys.readouterr().out
    line = run_line(out)
    assert status == 0 and log[1:] == [("close_my_item", result["close"])] and errors(out) == []
    (record,) = queue.reports
    assert record == {
        "run": RUN_ID,
        "outcome": "closed",
        "minutes": int(line["minutes"]),
        "cost_usd": 0.31,
        "w5_start": 33,
        "w5_end": 36,
        "w7_start": 30,
        "w7_end": 31,
        **variant(definition),
        "harness_end": "finished",
        "grafana": {"calls": 5, "gated": 1, "refused": 0},
        "egress": {"full": 1},
        "wanted": WANTS,
    }
    # The same values as the line's.
    assert (line["outcome"], line["cost_usd"], line["model"], line["harness"]) == ("closed", "0.31", "sonnet", "finished")
    assert [line[name] for name in ("w5_start", "w5_end", "w7_start", "w7_end")] == ["33", "36", "30", "31"]
    assert (line["grafana"], line["egress"], line["wanted"]) == ("5/1/0", "full", "metrics:blocked,web:slower")
    # Sent once, and the run is cleaned up as before.
    assert runner.records() == [] and queue.releases == []


def test_a_run_s_own_release_is_reported_in_the_board_s_spelling(tmp_path, definition, capsys):
    release = {"release": {"reason": "not-live", "not_before": "2026-11-26T12:30:00+00:00"}}
    runner, _, _ = make(tmp_path, definition, {"result.json": release, "harness.tail": harness_tail()})
    _, queue = collect(runner)
    assert run_line(capsys.readouterr().out)["outcome"] == "released:not-live"
    (record,) = queue.reports
    # The board's state names have no `:`; and a release names nothing it wanted.
    assert record["outcome"] == "released-not-live" and record["egress"] == {"full": 0} and "wanted" not in record
    # A run with no call through the gate (`grafana=-`) has no counts.
    assert "grafana" not in record


def test_an_error_end_of_the_harness_is_reported_in_the_board_s_spelling(tmp_path, definition, capsys):
    tail = harness_tail(is_error=True, subtype="error_max_turns", result="Reached the maximum number of turns.")
    runner, _, _ = make(tmp_path, definition, {"result.json": HEALTHY, "harness.tail": tail})
    _, queue = collect(runner)
    assert run_line(capsys.readouterr().out)["harness"] == "error:error_max_turns"
    (record,) = queue.reports
    assert record["harness_end"] == "error-error_max_turns"
    assert "maximum number" not in json.dumps(record)


# --- the record of a released claim ---


def test_a_stopped_run_is_reported_without_what_its_line_lacks(tmp_path, definition, capsys):
    runner, _, _ = make(tmp_path, definition, {"result.json": HEALTHY}, state=GONE)
    status, queue = collect(runner)
    line = run_line(capsys.readouterr().out)
    assert status == 0 and queue.releases == [("dck00001", "stopped")]
    (record,) = queue.reports
    # A stopped run's line has no harness end, cost, Grafana or egress: nor has its record. The
    # variant is known from its start.
    assert "harness" not in line and "cost_usd" not in line
    assert record == {
        "run": RUN_ID, "outcome": "stopped", "minutes": int(line["minutes"]),
        "w5_start": 33, "w5_end": 36, "w7_start": 30, "w7_end": 31, **variant(definition),
    }


def test_a_run_at_its_cap_is_reported(tmp_path, definition, capsys):
    runner, _, _ = make(tmp_path, definition, {}, state=TIMEOUT)
    _, queue = collect(runner)
    assert run_line(capsys.readouterr().out)["outcome"] == "cap"
    (record,) = queue.reports
    assert record["outcome"] == "cap" and "harness_end" not in record
    assert variant(definition).items() <= record.items()


def test_a_role_s_hash_is_of_its_text_and_not_of_its_settings(tmp_path, definition):
    role = definition / "roles" / "deploy-check"
    before = role_sha(role)
    (role / "settings.json").write_text(json.dumps({"model": "opus", "effortLevel": "low"}))
    (role / "__pycache__").mkdir()
    (role / "__pycache__" / "x.pyc").write_bytes(b"x")
    assert role_sha(role) == before and replay.Variant("claude-x", "low", role).role_sha == before
    (role / "AGENTS.md").write_text("Another text.\n")
    assert role_sha(role) != before


LOST_RUN = "work-20261126T120000Z-def456"
CLAIMED_AT = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
LOST_CLAIM = {"run": LOST_RUN, "item": "wrk00001", "stage": "work", "seat": "oslo", "seat_type": "normal", "urgent": False}


def lost_runner(tmp_path, definition):
    return SystemdRunner(
        config(),
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "runtime",
        definition_dir=definition,
        open_board=lambda token: pytest.fail("no run board for a lost start"),
        sudo=FakeSudo(),
        show=lambda run_id: GONE,
    )


def test_a_lost_start_the_board_released_is_reported(tmp_path, definition, capsys):
    queue = FakeDispatcher()
    held = asyncio.run(lost_runner(tmp_path, definition).release_lost(queue, [LOST_CLAIM], CLAIMED_AT + timedelta(minutes=5)))
    line = run_line(capsys.readouterr().out)
    assert held == [] and queue.releases == [("wrk00001", "start-failed")]
    assert (line["outcome"], line["released"], line["minutes"]) == ("released", "start-lost", "5")
    assert queue.reports == [{"run": LOST_RUN, "outcome": "released", "minutes": 5}]


def test_a_lost_start_the_board_did_not_release_is_not_reported(tmp_path, definition, capsys):
    # Looked at again next tick, with more minutes: a record now would refuse that one.
    queue = FakeDispatcher(fail=True)
    held = asyncio.run(lost_runner(tmp_path, definition).release_lost(queue, [LOST_CLAIM], CLAIMED_AT + timedelta(minutes=5)))
    assert held == [LOST_CLAIM] and queue.reports == []
    assert run_line(capsys.readouterr().out)["outcome"] == "start-lost"


def test_a_lost_start_whose_report_fails_is_still_released(tmp_path, definition, capsys):
    queue = FakeDispatcher(report_fails=True)
    held = asyncio.run(lost_runner(tmp_path, definition).release_lost(queue, [LOST_CLAIM], CLAIMED_AT + timedelta(minutes=5)))
    out = capsys.readouterr().out
    assert held == [] and queue.releases == [("wrk00001", "start-failed")]
    assert run_line(out)["released"] == "start-lost"
    assert [line for line in errors(out) if f"report_run {LOST_RUN}" in line]


# --- a refused or failing call ---


@pytest.mark.parametrize("state", [EXITED, GONE])
def test_a_failing_report_leaves_the_run_closed_or_released_and_its_lines_written(tmp_path, definition, capsys, state):
    runner, sudo, log = make(tmp_path, definition, {"result.json": HEALTHY, "harness.tail": harness_tail()}, state=state)
    status, queue = collect(runner, FakeDispatcher(report_fails=True))
    out = capsys.readouterr().out
    assert status == 0 and len(queue.reports) == 1
    if state is EXITED:
        assert log[1:] == [("close_my_item", HEALTHY["close"])] and run_line(out)["outcome"] == "closed"
    else:
        assert queue.releases == [("dck00001", "stopped")] and run_line(out)["outcome"] == "stopped"
    assert [line for line in errors(out) if f"report_run {RUN_ID}: RuntimeError" in line]
    # The collect went on: the run is removed as before.
    assert sudo.commands()[-1] == "remove" and runner.records() == []


def test_a_run_collected_again_after_a_failed_call_sends_the_same_record(tmp_path, definition, capsys):
    result = {"close": HEALTHY["close"] | {"wanted": WANTS}}
    runner, sudo, log = make(tmp_path, definition, {"result.json": result, "harness.tail": harness_tail()}, fail={"remove"})
    status, first = collect(runner, FakeDispatcher(report_fails=True))
    out = capsys.readouterr().out
    assert status == 1 and [line for line in errors(out) if "report_run" in line]
    # The record waits with the run's, for the tick that collects it again.
    (kept,) = runner.records()
    assert kept["handled"] == "closed" and kept["report"] == first.reports[0]
    sudo.fail.clear()
    status, again = collect(runner)
    assert status == 0 and again.reports == first.reports
    assert [call[0] for call in log].count("close_my_item") == 1 and runner.records() == []
    assert errors(capsys.readouterr().out) == []


def test_a_record_the_board_holds_already_is_no_error(tmp_path, definition, capsys):
    # The board took the first call, and its answer was lost: the next tick's same record is
    # answered `already-recorded`.
    runner, sudo, _ = make(tmp_path, definition, {"result.json": HEALTHY, "harness.tail": harness_tail()}, fail={"remove"})
    _, first = collect(runner, FakeDispatcher(report_fails=True))
    capsys.readouterr()
    board = FakeDispatcher()
    board.recorded[RUN_ID] = dict(first.reports[0])
    sudo.fail.clear()
    status, _ = collect(runner, board)
    assert status == 0 and board.reports == first.reports and errors(capsys.readouterr().out) == []
    assert asyncio.run(board.report_run(dict(first.reports[0])))["status"] == "already-recorded"


def test_a_record_the_board_took_is_not_sent_again(tmp_path, definition, capsys):
    runner, sudo, _ = make(tmp_path, definition, {"result.json": HEALTHY, "harness.tail": harness_tail()}, fail={"remove"})
    status, first = collect(runner)
    assert status == 1 and len(first.reports) == 1 and "report" not in runner.records()[0]
    sudo.fail.clear()
    _, again = collect(runner)
    assert again.reports == [] and runner.records() == []


# --- no free text ---


def test_the_record_carries_no_free_text_from_the_result_or_the_stream(tmp_path, definition, capsys):
    # Within the result's rules (at most 500 characters, no space at either end), so the close
    # is taken.
    said = ("level=error msg=" + "the consumer could not read the scan " * 12).strip()
    result = {"close": HEALTHY["close"] | {"summary": said, "evidence": [said[:200].strip()], "wanted": WANTS[:1]}}
    tail = harness_tail(result="Traceback (most recent call last): " + "x" * 2000, session_id="s-1")
    runner, _, _ = make(tmp_path, definition, {"result.json": result, "harness.tail": tail})
    _, queue = collect(runner)
    assert run_line(capsys.readouterr().out)["outcome"] == "closed"
    (record,) = queue.reports
    assert set(record) <= RECORD_FIELDS
    sent = json.dumps(record)
    assert "consumer" not in sent and "level=error" not in sent and "Traceback" not in sent and "s-1" not in sent
    # Only the close's `wanted` is taken from the result, as the board's record has it.
    assert record["wanted"] == WANTS[:1]


def test_a_value_outside_the_board_s_bounds_is_left_out_and_the_rest_sent():
    fields = {
        "outcome": "closed", "minutes": "12", "released": "no", "session": "s-1", "unit": "success",
        "cost_usd": "1e9", "w5_start": "-3", "w5_end": "40", "w7_start": "nan", "w7_end": "12",
        "model": "claude opus", "harness": "Error with spaces", "effort": "High", "harness_name": "-", "role_sha": "0" * 64, "grafana": "1/x/0", "egress": "maybe",
        "created": "dec00001", "tokens_in": "120", "ticket": "o/r#1", "wanted": "web:slower",
    }
    wanted = [{"capability": "web", "effect": "slower", "why": "w" * 301}]
    assert run_record(RUN_ID, fields, wanted) == {"run": RUN_ID, "outcome": "closed", "minutes": 12, "w5_end": 40, "w7_end": 12}


@pytest.mark.parametrize(
    "fields",
    [
        {"minutes": "3"},
        {"outcome": "closed"},
        {"outcome": "closed", "minutes": "2881"},
        {"outcome": "Closed", "minutes": "3"},
        {"outcome": "released:" + "x" * 40, "minutes": "3"},
    ],
)
def test_without_an_outcome_and_minutes_the_board_takes_there_is_no_record(fields):
    assert run_record(RUN_ID, fields) is None


def test_wanted_is_sent_only_when_the_line_names_it():
    fields = {"outcome": "refused", "minutes": "3"}
    # A close the board refused: its line has no `wanted`, nor has its record.
    assert "wanted" not in run_record(RUN_ID, fields, WANTS)
    assert run_record(RUN_ID, fields | {"wanted": "metrics:blocked,web:slower"}, WANTS)["wanted"] == WANTS
    twice = [WANTS[0], WANTS[0]]
    assert "wanted" not in run_record(RUN_ID, fields | {"wanted": "metrics:blocked,metrics:blocked"}, twice)

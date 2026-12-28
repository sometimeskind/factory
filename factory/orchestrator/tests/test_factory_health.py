"""The health stage (homelab#4674) from the day's item to its close: what of the pre-step's files
the run's kit holds, and what a dry run's result may not do. The board, the wrapper and gh are
fakes; the definition is the committed one, with the stage switched on. Every finding and file
is made up."""

import asyncio
import dataclasses
import json
from datetime import UTC, date, datetime

import pytest
from helpers_factory import HOMELAB, FakeSchemas, daily_item, result_schema
from test_factory_dispatcher import Gates
from test_factory_runner import (
    EXITED,
    FakeDispatcher,
    FakeRunBoard,
    FakeSudo,
    harness_tail,
    run_line,
    untar,
)

from factory.orchestrator import config, health, result_check
from factory.orchestrator.dispatcher import decide
from factory.orchestrator.runner import Run, SystemdRunner
from factory.orchestrator.secret import Secret
from factory.orchestrator.tokens import GitHubToken, body

DEFINITION = config.DEFAULT_PATH.parent
RUN_ID = "health-20261228T053100Z-abc123"
DAY = "2026-12-28"
NOW = datetime(2026, 12, 28, 5, 31, tzinfo=UTC)
ITEM = daily_item("health", DAY, item_id="hlt00001")
CLOSE = {"close": {"summary": "One finding.", "findings": [{"key": "restarts:widgets:press", "severity": "warn", "evidence": "kubectl get pods -n widgets"}]}}
DECISION = {
    "kind": "decision", "ticket": {"repo": HOMELAB, "number": 3001}, "summary": "Which of the two?", "options": ["a", "b"],
}
CREATES = {**CLOSE, "create": [{"item": DECISION}]}
WORK = {**CLOSE, "work": {"repo": HOMELAB, "files": ["a"], "evidence": ["b"], "issue": {"repo": HOMELAB, "number": 1}}}


def definition(**changes):
    cfg = config.load()
    return dataclasses.replace(cfg, switched_on=cfg.switched_on | {"health"}, **changes)


def written(at, **more):
    return json.dumps({"version": 1, "at": at, **more}).encode()


FILES = {
    "remediation.json": written(f"{DAY}T05:10:02Z", mode="live"),
    "health.json": written(f"{DAY}T05:12:40Z", step="health", checks=[{"name": "nodes", "exit": 0, "timed_out": False, "output": "ok"}]),
}


def play(tmp_path, files=FILES, result=CLOSE, *, served=None, **changes):
    """Dispatch the day's item, start its run with the pre-step's `files` on pilot, and finish it
    with `result`. Returns the kit, the board's calls and the dispatcher's board."""
    cfg = definition(**changes)
    presteps = tmp_path / "state" / "presteps" / "health"
    presteps.mkdir(parents=True)
    for name, data in files.items():
        (presteps / name).write_bytes(data)
    decision = decide([ITEM], [], [], {}, Gates(), cfg, now=NOW)
    assert (decision.does, decision.gate, decision.cap_minutes) == ("start", None, 30)
    log, sudo = [], FakeSudo({"result.json": result, "harness.tail": harness_tail()})
    runner = SystemdRunner(
        cfg,
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "runtime",
        definition_dir=DEFINITION,
        open_board=lambda token: FakeRunBoard(log, ITEM),
        sudo=sudo,
        show=lambda run_id: EXITED,
        result_schemas=FakeSchemas(served=served),
    )
    token = GitHubToken(Secret("ghs_made-up-token-0123456789"), "2026-12-28T06:31:00Z", (HOMELAB,), {"contents": "read"})
    asyncio.run(runner.start(Run(ITEM, RUN_ID, Secret("made-up-run-token-0123456789"), decision.seat, token, decision.cap_minutes)))
    queue = FakeDispatcher()
    asyncio.run(runner.finish(queue))
    return untar(sudo.calls[0][1]), log, queue


def in_kit(kit):
    return {name.removeprefix("prestep/"): data for name, data in kit.items() if name.startswith("prestep/") and data is not None}


# --- the pre-step's files ---


def test_a_run_on_the_days_item_has_both_pre_step_files_in_its_kit(tmp_path, capsys):
    kit, log, queue = play(tmp_path)
    assert in_kit(kit) == FILES
    manifest = json.loads(kit["manifest.json"])
    assert manifest["prestep"] == {"remediation.json": "in-kit", "health.json": "in-kit"}
    # The committed setting: a dry run, in the manifest the role reads and for the result check.
    assert manifest["dry_run"] is True and json.loads(kit["check/dry-run.json"]) == {"dry_run": True}
    assert json.loads(kit["item.json"]) == ITEM
    # Its close is submitted as the run wrote it.
    assert log == [("my_item",), ("close_my_item", CLOSE["close"])] and queue.releases == []
    assert run_line(capsys.readouterr().out)["outcome"] == "closed"


def test_a_file_from_an_earlier_day_is_left_out(tmp_path):
    kit, log, _ = play(tmp_path, {**FILES, "health.json": written("2026-12-27T05:12:40Z", checks=[])})
    assert in_kit(kit) == {"remediation.json": FILES["remediation.json"]}
    assert json.loads(kit["manifest.json"])["prestep"] == {"remediation.json": "in-kit", "health.json": "other-day"}
    assert log[-1][0] == "close_my_item"


def test_a_run_with_no_file_still_starts_and_is_told(tmp_path):
    kit, log, _ = play(tmp_path, {})
    # The directory is there, so the role's path holds.
    assert in_kit(kit) == {} and any(name.rstrip("/") == "prestep" for name in kit)
    assert json.loads(kit["manifest.json"])["prestep"] == {"remediation.json": "missing", "health.json": "missing"}
    assert log[-1][0] == "close_my_item"


@pytest.mark.parametrize(
    ("data", "state"),
    [
        (written(f"{DAY}T00:00:00Z"), "in-kit"),
        (written(f"{DAY}T23:59:59Z"), "in-kit"),
        # The day is the UTC one: 01:00 on the 28th at +02:00 is the 27th.
        (written(f"{DAY}T01:00:00+02:00"), "other-day"),
        (written("2026-12-29T01:00:00+02:00"), "in-kit"),
        (written("2026-12-29T05:12:40Z"), "other-day"),
        (written(f"{DAY}T05:12:40"), "unreadable"),
        (written("today"), "unreadable"),
        (written(1), "unreadable"),
        (b'{"version": 1}', "unreadable"),
        (b"[]", "unreadable"),
        (b"", "unreadable"),
        (b"\xff\xfe\x00", "unreadable"),
        (written(f"{DAY}T05:12:40Z", output="x" * health.FILE_MAX_BYTES), "too-large"),
        (None, "missing"),
    ],
)
def test_what_becomes_of_a_pre_step_file(tmp_path, data, state):
    if data is not None:
        (tmp_path / "health.json").write_bytes(data)
    files, states = health.prestep(tmp_path, date.fromisoformat(DAY))
    assert states == {"remediation.json": "missing", "health.json": state}
    assert files == ({"health.json": data} if state == "in-kit" else {})


def test_no_file_goes_in_for_an_item_whose_key_names_no_day(tmp_path):
    (tmp_path / "health.json").write_bytes(FILES["health.json"])
    assert health.day({"key": "health:daily"}) is None and health.day({"key": "health:2026-02-30"}) is None
    assert health.day({}) is None and health.day({"key": f"digest:{DAY}"}) is None
    assert health.prestep(tmp_path, None)[0] == {}


# --- the dry run ---


@pytest.mark.parametrize("result", [CREATES, WORK], ids=["an-operator-item", "a-work-item"])
def test_a_dry_run_result_that_writes_anything_is_refused(tmp_path, capsys, result):
    """Even with a board whose schema for the stage would take it."""
    lets = {**result_schema("health"), "creates": result_schema("assess")["creates"], "work": {"type": "object"}}
    kit, log, queue = play(tmp_path, result=result, served={"health": lets})
    # The run's own check says so first, while it can still mend its result.
    (tmp_path / "dry-run.json").write_bytes(kit["check/dry-run.json"])
    assert result_check.refused_in_dry_run(result, result_check.load_dry_run(tmp_path / "dry-run.json"))
    assert log == [("my_item",)] and queue.releases == [(ITEM["id"], "result-refused")]
    out = capsys.readouterr().out
    assert run_line(out)["outcome"] == "dry-run-refused" and "a dry run files no issue" in out


def test_with_the_dry_run_off_the_stages_schema_alone_decides(tmp_path):
    lets = {**result_schema("health"), "creates": result_schema("assess")["creates"]}
    kit, log, queue = play(tmp_path, result=CREATES, served={"health": lets}, health_dry_run=False)
    assert json.loads(kit["check/dry-run.json"]) == {"dry_run": False}
    assert [call[0] for call in log] == ["my_item", "create_item", "close_my_item"] and queue.releases == []


def test_another_stages_kit_says_nothing_of_a_dry_run():
    # The runner adds both for a health run alone; the check takes a kit without the file.
    assert result_check.load_dry_run(DEFINITION / "no-such-kit" / "dry-run.json") is False


# --- the token ---


def test_a_health_runs_token_reaches_every_repo_and_only_reads():
    cfg = config.load()
    request = body(cfg.stages["health"], ITEM, cfg)
    assert request["repositories"] == sorted(repo.name.split("/")[1] for repo in cfg.repos)
    assert set(request["permissions"].values()) == {"read"} and "issues" not in request["permissions"]

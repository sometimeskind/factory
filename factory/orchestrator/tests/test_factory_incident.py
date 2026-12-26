"""The incident stage (homelab#4070) from the board's item to its close: the dispatcher's
decision, the run's kit, the check of its result and what the runner writes on the board,
with the golden cases of factory/golden/incident/ as the runs; and the stage's issue script.
The board, the wrapper and gh are fakes; the definition is the committed one."""

import asyncio
import importlib.util
import json
import re
from datetime import UTC, datetime, timedelta

import pytest
from helpers_factory import HOMELAB, FakeSchemas, result_schema
from test_factory_dispatcher import Gates, item
from test_factory_runner import (
    EXITED,
    FakeDispatcher,
    FakeRunBoard,
    FakeSudo,
    harness_tail,
    run_line,
    untar,
)

from factory.orchestrator import config, incidents, result_check
from factory.orchestrator.dispatcher import decide
from factory.orchestrator.runner import Run, SystemdRunner
from factory.orchestrator.secret import Secret
from factory.orchestrator.tokens import GitHubToken, body

DEFINITION = config.DEFAULT_PATH.parent
RUN_ID = "incident-20261222T120000Z-abc123"
GOLDEN = {path.stem: path for path in sorted((DEFINITION / "golden" / "incident").glob("*.md"))}
SEVERITIES = ("P0", "P1", "P2", "P3")


def blocks(name, kind):
    """A golden case's fenced JSON blocks of one kind."""
    text = GOLDEN[name].read_text()
    return [json.loads(found) for found in re.findall(rf"^ *```{re.escape(kind)}\n(.*?)^ *```", text, re.MULTILINE | re.DOTALL)]


def schema():
    """The incident stage's schema as a run's kit has it."""
    return incidents.schema(result_schema("incident"), result_schema("assess"))


class IncidentBoard(FakeRunBoard):
    """A run's board with the incident run's own two tools. `no_fold` is the board's refusal
    of a page that closed since the run read it."""

    def __init__(self, *args, no_fold=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.no_fold = no_fold

    async def add_timeline_entry(self, text, kind):
        self._call("add_timeline_entry", kind, text)
        return {"status": "added"}

    async def fold_page(self, key):
        self._call("fold_page", key)
        if self.no_fold:
            raise RuntimeError(f"Error calling tool 'fold_page': the page {key} has no open item")
        return {"status": "folded"}


def play(tmp_path, page, result, *, others=(), schemas=None, **board):
    """Dispatch `page` with the committed definition, start its run and finish it with
    `result`. Returns the kit, the board's calls and the dispatcher's board."""
    cfg = config.load()
    decision = decide([page], [], [], {}, Gates(), cfg)
    assert (decision.does, decision.gate, decision.item["id"]) == ("start", None, page["id"])
    log, sudo, asked = [], FakeSudo({"result.json": result, "harness.tail": harness_tail()}), []

    async def pipeline_items(closed_since):
        asked.append(closed_since)
        return [page, *others]

    runner = SystemdRunner(
        cfg,
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "runtime",
        definition_dir=DEFINITION,
        open_board=lambda token: IncidentBoard(log, page, **board),
        sudo=sudo,
        show=lambda run_id: EXITED,
        result_schemas=schemas or FakeSchemas(),
        pipeline_items=pipeline_items,
    )
    token = GitHubToken(Secret("ghs_made-up-token-0123456789"), "2026-12-22T13:00:00Z", (HOMELAB,), {"issues": "write"})
    asyncio.run(runner.start(Run(page, RUN_ID, Secret("made-up-run-token-0123456789"), decision.seat, token, decision.cap_minutes)))
    # The other pages, closed ones as far back as the reconciler reads.
    (since,) = asked
    assert datetime.now(UTC) - datetime.fromisoformat(since) - cfg.item_lookback < timedelta(minutes=1)
    queue = FakeDispatcher()
    asyncio.run(runner.finish(queue))
    return untar(sudo.calls[0][1]), log, queue


# --- the golden cases ---


def test_the_golden_cases_are_the_three_the_issue_names():
    assert set(GOLDEN) == {"false-lead", "folded-page", "urgent-work"}


@pytest.mark.parametrize("name", GOLDEN)
def test_a_golden_case_is_dispatched_and_its_result_reaches_the_board(tmp_path, name, capsys):
    """homelab#4070: the item is claimed in its seat, the kit has the page and the schema the
    result is checked with, and the board gets the timeline first, then the folds, the work
    item and the operator's items, and the close last."""
    (page,), (result,) = blocks(name, "item.json"), blocks(name, "result.json")
    kit, log, queue = play(tmp_path, page, result)
    assert json.loads(kit["item.json"]) == page
    (tmp_path / "schema.json").write_bytes(kit["check/result.schema.json"])
    assert result_check.check(result, result_check.load_schema(tmp_path / "schema.json")) == []
    # Never above the ceiling the rule's label sets, and said in the timeline.
    severity = result["close"]["severity"]
    ceiling = "P2" if page["fields"]["alert"]["labels"].get("severity") == "warning" else "P0"
    assert SEVERITIES.index(severity) >= SEVERITIES.index(ceiling)
    assert [entry["text"].split(":")[0] for entry in result["timeline"] if entry["kind"] == "severity"] == [severity]
    expected = [("add_timeline_entry", entry["kind"], entry["text"]) for entry in result["timeline"]]
    expected += [("fold_page", key) for key in result.get("folds", [])]
    expected += [("write_work_item", {**result["work"], "done_when": []})] if "work" in result else []
    expected += [("create_item", "session", f"{page['key']}:operator")] if "create" in result else []
    # The close as the run wrote it: an incident's names no item.
    assert log == [("my_item",), *expected, ("close_my_item", result["close"])]
    assert queue.releases == [] and run_line(capsys.readouterr().out)["outcome"] == "closed"


def test_the_false_lead_is_ruled_out_and_the_fix_goes_elsewhere():
    (page,), (result,) = blocks("false-lead", "item.json"), blocks("false-lead", "result.json")
    (lead,) = page["leads"]
    assert any(f"homelab#{lead['number']} is not the cause" in entry["text"] for entry in result["timeline"])
    assert result["work"]["repo"] != lead["repo"] and result["close"]["outcome"] == "resolved"


def test_the_folded_page_is_the_one_with_the_same_cause():
    (page,), (pages,), (result,) = (blocks("folded-page", kind) for kind in ("item.json", "incidents.json", "result.json"))
    names = {entry["key"]: entry["labels"]["alertname"] for entry in pages["open"]}
    assert len(names) == 2 and [names[key] for key in result["folds"]] == ["WidgetFlowFailing"]
    assert result["close"]["outcome"] == "handed-off" and not {entry["text"] for entry in page["timeline"]} & {entry["text"] for entry in result["timeline"]}


def test_the_critical_page_writes_a_work_item_from_the_urgent_seat():
    (page,), (result,) = blocks("urgent-work", "item.json"), blocks("urgent-work", "result.json")
    decision = decide([page], [], [], {}, Gates(), config.load())
    # The board writes the item urgent because the page is (factory-board, write_work_item).
    assert page["urgent"] is True and decision.seat.type == "urgent"
    assert result["work"]["issue"] == {"repo": HOMELAB, "number": 9302} and result["close"]["outcome"] == "resolved"


# --- the dispatch ---


def test_a_page_goes_before_the_rest_as_the_board_ranks_it_and_needs_no_hash():
    (page,) = blocks("false-lead", "item.json")
    decision = decide([page, item("assess", "ass00001")], [], [], {}, Gates(), config.load())
    assert (decision.item["id"], decision.input_hash, decision.seat.type) == (page["id"], None, "normal")


def test_a_page_s_token_reaches_every_repo_and_writes_issues_alone():
    (page,) = blocks("false-lead", "item.json")
    cfg = config.load()
    request = body(cfg.stages["incident"], page, cfg)
    assert request["repositories"] == sorted(repo.name.split("/")[1] for repo in cfg.repos)
    assert [name for name, level in request["permissions"].items() if level == "write"] == ["issues"]


# --- the kit ---


def other(item_id, key, *, kind="incident", is_open=True, held_by=None, at=1, **extra):
    return {
        "id": item_id, "kind": kind, "key": key, "open": is_open, "held_by": held_by, "created_at": f"2026-12-20T0{at}:00:00+00:00",
        "fields": {"kind": kind, "alert": {"group_key": "{}:{}", "labels": {"alertname": "Made"}}}, "timeline": [], **extra,
    }


def test_the_kit_has_the_other_open_pages_and_the_page_s_own_past(tmp_path):
    (page,), (result,) = blocks("false-lead", "item.json"), blocks("false-lead", "result.json")
    closed = {"is_open": False, "resolution": "done", "result": {"outcome": "none"}}
    kit, _, _ = play(tmp_path, page, result, others=[
        other("inc00001", "alert:" + "1" * 16, at=1),
        other("inc00002", "alert:" + "2" * 16, at=2, held_by="run:incident-20261220T010000Z-abc123"),
        # A page an assess run works can't be folded; another group's past is not this page's.
        other("ass00001", "alert:" + "3" * 16, kind="assess"),
        other("inc00003", "alert:" + "4" * 16, **closed, closed_at="2026-12-19T01:00:00+00:00"),
        # Its own past, under either stage.
        other("ass00002", page["key"], kind="assess", **closed, closed_at="2026-12-18T01:00:00+00:00"),
        other("inc00004", page["key"], **closed, closed_at="2026-12-19T01:00:00+00:00"),
        # Not a page at all.
        item("work", "wrk00001"),
    ])
    pages = json.loads(kit[incidents.KIT_FILE])
    assert [(entry["id"], entry["held"]) for entry in pages["open"]] == [("inc00002", True), ("inc00001", False)]
    assert [(entry["id"], entry["result"]) for entry in pages["earlier"]] == [("inc00004", {"outcome": "none"}), ("ass00002", {"outcome": "none"})]


def test_the_work_schema_is_the_board_s_own_once_it_serves_one():
    served = {**result_schema("incident"), "work": {"type": "object", "properties": {}, "title": "Its own"}}
    assert incidents.schema(served, result_schema("assess"))["work"] == served["work"]
    # Nothing given in is changed: the fixtures and the assess stage's schema stay as they are.
    assert "issue" not in result_schema("assess")["work"]["properties"]


# --- the submit ---


def test_a_fold_the_board_refuses_is_noted_and_the_page_still_closes(tmp_path, capsys):
    (page,), (result,) = blocks("folded-page", "item.json"), blocks("folded-page", "result.json")
    _, log, queue = play(tmp_path, page, result, no_fold=True)
    (key,) = result["folds"]
    after = log[log.index(("fold_page", key)) + 1]
    assert after[:2] == ("add_timeline_entry", "note") and key in after[2] and "did not fold" in after[2]
    assert log[-1] == ("close_my_item", result["close"]) and queue.releases == []
    assert "not folded" in capsys.readouterr().out


def test_a_work_item_already_open_on_the_issue_is_noted_and_the_page_still_closes(tmp_path, capsys):
    """An assess run ends there (its close would say it wrote one); a page's cause is only
    better covered."""
    (page,), (result,) = blocks("false-lead", "item.json"), blocks("false-lead", "result.json")
    _, log, _ = play(tmp_path, page, result, work_note="A work item is open for this issue already.")
    assert log[-2][:2] == ("add_timeline_entry", "note") and "wrk00001 was open" in log[-2][2]
    assert log[-1] == ("close_my_item", result["close"])
    # Not one this run created.
    assert "created" not in run_line(capsys.readouterr().out)


def test_the_timeline_is_kept_when_the_board_refuses_the_close(tmp_path):
    (page,), (result,) = blocks("urgent-work", "item.json"), blocks("urgent-work", "result.json")
    _, log, queue = play(tmp_path, page, result, refuse="close_my_item")
    assert [call[0] for call in log].count("add_timeline_entry") == len(result["timeline"])
    assert queue.releases == [(page["id"], "result-refused")]


# --- the result check ---


def changed(**changes):
    (result,) = blocks("folded-page", "result.json")
    return {name: value for name, value in {**result, **changes}.items() if value is not None}


@pytest.mark.parametrize(
    ("result", "said"),
    [
        (changed(timeline=None), "/timeline: 1 to 10 entries"),
        (changed(timeline=[]), "/timeline: 1 to 10 entries"),
        (changed(timeline=[{"kind": "note", "text": "x"}] * 11), "/timeline: 1 to 10 entries"),
        (changed(timeline=[{"kind": "fold", "text": "x"}]), "/timeline/0/kind: must be one of"),
        (changed(timeline=[{"kind": "note", "text": "x" * 501}]), "/timeline/0/text: at most 500"),
        (changed(timeline=[{"kind": "note", "text": "a\nb"}]), "/timeline/0/text: control"),
        (changed(timeline=[{"kind": "note"}]), "/timeline/0/text: required"),
        (changed(folds=["alert:xyz"]), "/folds/0: a page's key"),
        (changed(folds=["alert:" + "1" * 16] * 2), "/folds: each page once"),
        (changed(folds=[f"alert:{n:016x}" for n in range(6)]), "/folds: at most 5"),
        (changed(work={"repo": HOMELAB, "files": ["a"]}), "/work/issue: required"),
        (changed(close={"outcome": "resolved", "summary": "x"}), "/close/severity: required"),
        (changed(close=None, release={"reason": "not-live"}), "releases with nothing: it closes"),
        (changed(handoff="x"), "/handoff: unknown field"),
    ],
)
def test_an_incident_result_is_checked(result, said):
    assert any(said in problem for problem in result_check.check(result, schema()))


def test_a_timeline_is_an_incident_run_s_alone():
    problems = result_check.check({"close": {}, "timeline": [], "folds": []}, result_schema("assess"))
    assert {"/timeline: unknown field", "/folds: unknown field"} <= set(problems)


# --- the issue script ---

spec = importlib.util.spec_from_file_location("incident_issue", DEFINITION / "roles" / "incident" / "issue.py")
issue = importlib.util.module_from_spec(spec)
spec.loader.exec_module(issue)


def file(tmp_path, page=None, title="The sync needs a key that is gone", text="What is wrong.\n"):
    page = page or blocks("false-lead", "item.json")[0]
    calls = []
    for name, content in {"item.json": json.dumps(page), "title.txt": title, "issue.md": text}.items():
        (tmp_path / name).write_text(content)

    def gh(args):
        calls.append(args)
        return f"https://github.com/{HOMELAB}/issues/9102\n"

    argv = ["file", "--title-file", str(tmp_path / "title.txt"), "--file", str(tmp_path / "issue.md")]
    return issue.main(argv, gh=gh, item_path=tmp_path / "item.json"), calls


def test_file_opens_the_issue_in_homelab_and_names_the_page(tmp_path, capsys):
    status, calls = file(tmp_path)
    assert status == 0 and capsys.readouterr().out == "issue 9102\n"
    text = "What is wrong.\n\nFiled by the factory's incident stage for the page WidgetSyncFailed (alert:91a0000000009101).\n"
    assert calls == [["issue", "create", "--repo", HOMELAB, "--title", "The sync needs a key that is gone", "--body", text]]


@pytest.mark.parametrize(
    "given",
    [
        {"title": "two\nlines"},
        {"title": " "},
        {"title": "x" * 201},
        {"text": ""},
        # The assess stage's line can hold a repository's bumps (dependencies.py).
        {"text": f"x\n\nFiled by the factory's assess stage for {HOMELAB}#1, a dependency bump"},
        {"page": {**blocks("false-lead", "item.json")[0], "kind": "assess"}},
        {"page": {**blocks("false-lead", "item.json")[0], "key": "alert:x) evil"}},
    ],
)
def test_file_refuses_what_it_can_t_write(tmp_path, capsys, given):
    status, calls = file(tmp_path, **given)
    assert status == 1 and calls == [] and capsys.readouterr().err.startswith("refused: ")


def test_file_refuses_a_credential_of_the_unit_s(tmp_path, capsys, monkeypatch):
    held = tmp_path / "credentials"
    held.mkdir()
    (held / "github-token").write_text("ghs_made-up-token-0123456789\n")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(held))
    status, calls = file(tmp_path, text="It is ghs_made-up-token-0123456789.")
    assert status == 1 and calls == [] and "credential" in capsys.readouterr().err

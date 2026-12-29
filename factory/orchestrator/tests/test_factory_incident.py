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
from helpers_factory import HOMELAB, NOW, FakeBoard, FakeSchemas, result_schema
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
from test_factory_selfstop import CFG, CHARTS, alert, landed, merge_item
from test_factory_tick import FakeGitHub

from factory.orchestrator import config, incidents, result_check
from factory.orchestrator.__main__ import tick
from factory.orchestrator.dispatcher import decide
from factory.orchestrator.runner import Run, SystemdRunner
from factory.orchestrator.secret import Secret
from factory.orchestrator.tokens import GitHubToken, body

DEFINITION = config.DEFAULT_PATH.parent
RUN_ID = "incident-20261222T120000Z-abc123"
RUN_TOKEN = "made-up-run-token-0123456789"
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
    """A run's board with the incident run's own three tools. `no_fold` is the board's refusal
    of a page that closed since the run read it; `pause` is the status `pause_for_incident`
    answers (factory-board#106)."""

    def __init__(self, *args, no_fold=False, pause="paused", **kwargs):
        super().__init__(*args, **kwargs)
        self.no_fold, self.pause = no_fold, pause

    async def add_timeline_entry(self, text, kind):
        self._call("add_timeline_entry", kind, text)
        return {"status": "added"}

    async def fold_page(self, key):
        self._call("fold_page", key)
        if self.no_fold:
            raise RuntimeError(f"Error calling tool 'fold_page': the page {key} has no open item")
        return {"status": "folded"}

    async def pause_for_incident(self, repo, number, reason):
        self._call("pause_for_incident", repo, number, reason)
        return {"status": self.pause, "paused": {"since": "2026-12-20T03:00:00+00:00", "by": f"run:{RUN_ID}", "reason": reason}}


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
        open_board=lambda token: IncidentBoard(log, page, **board) if token == Secret(RUN_TOKEN) else pytest.fail("wrong token"),
        sudo=sudo,
        show=lambda run_id: EXITED,
        result_schemas=schemas or FakeSchemas(),
        pipeline_items=pipeline_items,
    )
    token = GitHubToken(Secret("ghs_made-up-token-0123456789"), "2026-12-22T13:00:00Z", (HOMELAB,), {"issues": "write"})
    asyncio.run(runner.start(Run(page, RUN_ID, Secret(RUN_TOKEN), decision.seat, token, decision.cap_minutes)))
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
    result is checked with, and the board gets the timeline first, then the folds, the pause
    for a cause, the work item and the operator's items, and the close last."""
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
    expected += [("pause_for_incident", *(result["cause"][name] for name in ("repo", "number", "why")))] if "cause" in result else []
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
    assert "cause" not in result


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
    # The lead is shown to be the cause, so the result names it (homelab#4678).
    (lead,) = page["leads"]
    assert (result["cause"]["repo"], result["cause"]["number"]) == (lead["repo"], lead["number"])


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


# --- the incident's pause (homelab#4678) ---


def test_a_page_soon_after_a_factory_merge_pauses_nothing_without_a_cause(tmp_path):
    """The reconciler's pass records the merge as a lead and pauses nothing, and neither does
    the submit of a result that names no cause, though the page lists the lead."""
    manifest = tmp_path / "homelab" / "kubernetes" / "apps" / "charts.yaml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(CHARTS)
    page = {**alert("monitoring", after=timedelta(minutes=30)), "assignee": "incident", "kind": "incident", "timeline": []}
    page["fields"] = {**page["fields"], "kind": "incident"}
    board = FakeBoard(pipeline=[merge_item(), page])
    merge = FakeGitHub([], [landed(files=("kubernetes/apps/charts.yaml",))])
    assert asyncio.run(tick(CFG, merge, board, NOW, tmp_path / "seen.json", checkout=tmp_path / "homelab")) == 0
    ((item_id, lead),) = board.leads
    assert (item_id, lead["number"]) == (page["id"], 12) and board.pauses == [] and board.calls == ["record_lead"]
    (result,) = blocks("false-lead", "result.json")
    _, log, _ = play(tmp_path, {**page, "leads": [lead]}, result)
    assert log[-1] == ("close_my_item", result["close"])
    assert "pause_for_incident" not in [call[0] for call in log]


def test_a_cause_pauses_the_factory_once_before_the_work_item(tmp_path, capsys):
    # `play` fails on any token but the run's.
    (page,), (result,) = blocks("urgent-work", "item.json"), blocks("urgent-work", "result.json")
    _, log, _ = play(tmp_path, page, {**result, "folds": ["alert:" + "1" * 16]})
    names = [call[0] for call in log]
    assert names.count("pause_for_incident") == 1
    at = names.index("pause_for_incident")
    assert log[at] == ("pause_for_incident", HOMELAB, 9301, result["cause"]["why"])
    # After the timeline and the folds.
    assert names[at - 1 : at + 2] == ["fold_page", "pause_for_incident", "write_work_item"]
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("event=incident-pause ")]
    assert lines == [f"event=incident-pause does=paused run={RUN_ID} merge={HOMELAB}#9301"]


@pytest.mark.parametrize("answer", ["added", "repeat", "already-paused"])
def test_every_answer_to_the_pause_lets_the_submit_finish(tmp_path, capsys, answer):
    (page,), (result,) = blocks("urgent-work", "item.json"), blocks("urgent-work", "result.json")
    _, log, queue = play(tmp_path, page, result, pause=answer)
    assert [call[0] for call in log[-3:]] == ["pause_for_incident", "write_work_item", "close_my_item"] and queue.releases == []
    out = capsys.readouterr().out
    assert f"event=incident-pause does={answer} run={RUN_ID} merge={HOMELAB}#9301\n" in out and "event=error" not in out


@pytest.mark.parametrize(
    "board",
    [{"refuse": "pause_for_incident", "said": "Error calling tool 'pause_for_incident': refused\nthe second line"}, {"pause": "made-up"}],
    ids=["refused", "an-unknown-answer"],
)
def test_a_pause_that_fails_is_one_error_line_and_a_note_and_the_fix_is_still_written(tmp_path, capsys, board):
    (page,), (result,) = blocks("urgent-work", "item.json"), blocks("urgent-work", "result.json")
    _, log, queue = play(tmp_path, page, result, **board)
    assert [call[0] for call in log[-4:]] == ["pause_for_incident", "add_timeline_entry", "write_work_item", "close_my_item"]
    assert log[-3][1] == "note" and f"{HOMELAB}#9301" in log[-3][2] and queue.releases == []
    out = capsys.readouterr().out
    (line,) = [line for line in out.splitlines() if line.startswith("event=error ")]
    assert "pause_for_incident" in line and "event=incident-pause" not in out
    assert run_line(out)["outcome"] == "closed"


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


CAUSE = {"repo": HOMELAB, "number": 9301, "why": "Its image drops a flag the job passes."}


@pytest.mark.parametrize(
    ("cause", "said"),
    [
        ("homelab#9301", "/cause: must be object"),
        ({"repo": HOMELAB, "number": 9301}, "/cause/why: required"),
        ({**CAUSE, "merged_at": "x"}, "/cause/merged_at: unknown field"),
        ({**CAUSE, "repo": "homelab"}, "/cause/repo: does not match"),
        ({**CAUSE, "number": "9301"}, "/cause/number: must be integer"),
        ({**CAUSE, "number": 0}, "/cause/number: more than 0"),
        ({**CAUSE, "why": ""}, "/cause/why: at least 1"),
        ({**CAUSE, "why": "x" * 501}, "/cause/why: at most 500"),
        ({**CAUSE, "why": "a\nb"}, "/cause/why: control"),
    ],
)
def test_a_cause_has_the_shape_the_board_takes(cause, said):
    (problem,) = result_check.check(changed(cause=cause), schema())
    assert problem.startswith(said)


@pytest.mark.parametrize("outcome", ["resolved", "handed-off", "none"])
def test_a_cause_needs_a_work_object_or_a_hand_over(outcome):
    """homelab#4678: under the pause nothing else would fix the page, and nobody would know."""
    (result,) = blocks("urgent-work", "result.json")
    result = {**result, "close": {**result["close"], "outcome": outcome}}
    assert result_check.check(result, schema()) == []
    del result["work"]
    problems = result_check.check(result, schema())
    assert problems == [] if outcome == "handed-off" else [problem.split(":")[0] for problem in problems] == ["/cause"]


@pytest.mark.parametrize("stage", ["approver", "assess", "deploy-check", "health", "plan", "postmortem", "review", "work"])
def test_a_cause_is_an_incident_run_s_alone(stage):
    assert "/cause: unknown field" in result_check.check({"close": {}, "cause": CAUSE}, result_schema(stage))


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

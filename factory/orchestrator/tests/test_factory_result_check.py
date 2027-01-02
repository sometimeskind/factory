"""The run's result file and its check (result_check.py), against the fixture schemas in
tests/results/: copies of what the board's `result_schemas` answers (homelab#4166)."""

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest
from helpers_factory import RESULTS

from factory.orchestrator import result_check

DEFINITION = Path(__file__).resolve().parents[2]
CHECK = Path(result_check.__file__)
TICKET = {"repo": "sometimeskind/homelab", "number": 3001}
HEALTHY = {
    "close": {
        "outcome": "healthy",
        "live": {"by": "revision", "on": "homelab", "value": "c" * 40},
        "summary": "The Application is synced at the merge commit and its pods are ready.",
        "evidence": ["kubectl get application homelab -n argocd"],
    }
}
STUCK = {
    "create": [
        {
            "item": {
                "kind": "decision",
                "ticket": TICKET,
                "summary": "The change is not live a day after the merge.",
                "options": ["Sync it by hand", "Close the deploy check"],
            },
            "as": "decision",
        }
    ],
    "close": {"outcome": "stuck", "summary": "Not live after a day.", "evidence": ["the Application's history"]},
}
NOT_LIVE = {"release": {"reason": "not-live", "not_before": "2026-11-26T15:00:00+00:00"}}


def schema(stage="deploy-check"):
    return result_check.load_schema(RESULTS / f"{stage}.json")


def test_every_role_s_stage_has_a_fixture_schema_with_its_source():
    files = sorted(path.stem for path in RESULTS.glob("*.json"))
    roles = sorted(path.name for path in (DEFINITION / "roles").iterdir() if path.is_dir())
    assert files == roles == ["approver", "assess", "deploy-check", "health", "incident", "plan", "postmortem", "review", "work"]
    # Each is a stage's answer, as the board serves it: the runner parses it the same way.
    for stage in files:
        assert result_check.parse_schema(json.loads((RESULTS / f"{stage}.json").read_text()), stage, stage)["stage"] == stage
    data = json.loads((RESULTS / "deploy-check.json").read_text())
    assert data["board"]["repo"] == "sometimeskind/factory-board" and len(data["board"]["commit"]) == 40
    assert set(data["creates"]) == {"decision", "manual"} and data["releases"] == {"not-live": {"not_before": True}}
    # Only an assess run writes a work item.
    assert data["work"] is None and json.loads((RESULTS / "review.json").read_text())["work"] is None


@pytest.mark.parametrize("result", [HEALTHY, STUCK, NOT_LIVE], ids=["healthy", "stuck-with-decision", "not-live"])
def test_a_result_of_the_right_shape_checks(result):
    assert result_check.check(result, schema()) == []


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda r: r["close"].update(extra="x"), "/close/extra: unknown field"),
        (lambda r: r.update(note="x"), "/note: unknown field"),
        (lambda r: r["close"].update(outcome="fine"), "/close/outcome: must be one of"),
        (lambda r: r["close"].pop("summary"), "/close/summary: required"),
        (lambda r: r["close"].update(evidence=[]), "/close/evidence: at least 1 entries"),
        (lambda r: r["close"].update(evidence=["x"] * 11), "/close/evidence: at most 10 entries"),
        (lambda r: r["close"].update(summary="two\nlines"), "control or format character U+000A"),
        (lambda r: r["close"].update(summary=" padded"), "leading or trailing whitespace"),
        (lambda r: r["close"].update(summary="x" * 501), "at most 500 characters"),
        (lambda r: r["close"]["live"].update(on="Not A Name"), "/close/live/on: does not match"),
        (lambda r: r["close"]["live"].update(by=1), "/close/live/by: must be string"),
        (lambda r: r["close"].update(kind="review"), '/close/kind: must be "deploy-check"'),
        (lambda r: r.update(release={"reason": "not-live", "not_before": "2026-11-26T15:00:00+00:00"}), "not both"),
    ],
)
def test_a_close_of_the_wrong_shape_is_refused(change, said):
    result = copy.deepcopy(HEALTHY)
    change(result)
    problems = result_check.check(result, schema())
    assert any(said in problem for problem in problems), problems


def test_neither_a_close_nor_a_release_is_refused():
    assert result_check.check({}, schema()) == ["/: one of close or release, not both and not neither"]
    assert result_check.check([], schema()) == ["/: the result is an object"]


@pytest.mark.parametrize(
    ("release", "said"),
    [
        ({"reason": "not-live"}, "not-live needs it"),
        ({"reason": "not-live", "not_before": "2026-11-26T15:00:00"}, "with its UTC offset"),
        ({"reason": "not-live", "not_before": "tomorrow"}, "with its UTC offset"),
        ({"reason": "stopped"}, "releases with not-live, not 'stopped'"),
        ({"reason": "not-live", "not_before": "2026-11-26T15:00:00+00:00", "why": "x"}, "/release/why: unknown"),
    ],
)
def test_a_release_with_a_reason_the_stage_may_not_give_or_without_its_time_is_refused(release, said):
    problems = result_check.check({"release": release}, schema())
    assert any(said in problem for problem in problems), problems


def test_a_created_item_must_be_a_kind_the_stage_may_write_and_fit_its_model():
    session = copy.deepcopy(STUCK)
    session["create"][0]["item"] = {"kind": "session", "summary": "x", "prompt": "Do it."}
    assert any("creates decision, manual, not 'session'" in p for p in result_check.check(session, schema()))
    one_option = copy.deepcopy(STUCK)
    one_option["create"][0]["item"]["options"] = ["only"]
    assert any("/create/0/item/options: at least 2" in p for p in result_check.check(one_option, schema()))
    keyed = copy.deepcopy(STUCK)
    keyed["create"][0]["key"] = "not a key"
    assert any("/create/0/key" in p for p in result_check.check(keyed, schema()))


def test_as_fills_a_field_of_the_close_and_only_of_a_close():
    # The close may not carry the field itself: it is the created item's ID.
    both = copy.deepcopy(STUCK)
    both["close"]["decision"] = "abcd1234"
    assert any("filled from `work`, `continuation` or create's `as`" in p for p in result_check.check(both, schema()))
    release = {"release": NOT_LIVE["release"], "create": copy.deepcopy(STUCK["create"])}
    assert any("only a close takes" in p for p in result_check.check(release, schema()))
    # Without `as`, a stuck close has no decision: the shape allows it, the board refuses it.
    unnamed = copy.deepcopy(STUCK)
    del unnamed["create"][0]["as"]
    assert result_check.check(unnamed, schema()) == []


def test_a_stage_without_a_result_model_can_not_close(tmp_path):
    path = tmp_path / "review.json"
    path.write_text(json.dumps({"stage": "review", "close": None, "creates": {}, "releases": {}}))
    assert result_check.check(HEALTHY, result_check.load_schema(path)) == [
        "/close: the board has no result fields for a review run yet"
    ]


def test_a_schema_keyword_the_checker_does_not_know_fails_loudly(tmp_path):
    data = json.loads((RESULTS / "deploy-check.json").read_text())
    data["close"]["properties"]["summary"]["if"] = {}
    path = tmp_path / "deploy-check.json"
    path.write_text(json.dumps(data))
    with pytest.raises(result_check.SchemaError, match="if"):
        result_check.load_schema(path)


def run_check(tmp_path, content):
    result = tmp_path / "result.json"
    result.write_text(content if isinstance(content, str) else json.dumps(content))
    # As the agent runs it in its unit: the file alone, with the system python, isolated.
    return subprocess.run(
        [sys.executable, "-I", str(CHECK), str(RESULTS / "deploy-check.json"), str(result)],
        capture_output=True, text=True, check=False, cwd=tmp_path,
    )


def test_the_check_command_says_ok_for_a_good_file(tmp_path):
    done = run_check(tmp_path, HEALTHY)
    assert (done.returncode, done.stdout) == (0, "ok\n")


def test_the_check_command_lists_each_problem_and_fails(tmp_path):
    bad = copy.deepcopy(HEALTHY)
    bad["close"].update(outcome="fine", extra=1)
    done = run_check(tmp_path, bad)
    assert done.returncode == 1 and len(done.stdout.splitlines()) == 2
    assert run_check(tmp_path, "{not json").stdout.startswith("result.json: not JSON")


def test_a_release_the_runner_refuses_is_a_problem_and_a_close_is_not():
    # #3657: the runner's word from the start, in the kit's check/release.json.
    refused = ["sometimeskind/homelab#77 merged 24 hours or more before this run: close it (role step 4)"]
    assert result_check.refused_release(NOT_LIVE, refused) == [f"/release: refused: {refused[0]}"]
    assert result_check.refused_release(HEALTHY, refused) == []
    assert result_check.refused_release(NOT_LIVE, []) == []


def test_the_check_command_reads_the_refusals_beside_the_schema(tmp_path):
    # As the kit has them: check/result.schema.json and, for a deploy check, check/release.json.
    check = tmp_path / "check"
    check.mkdir()
    (check / "result.schema.json").write_text((RESULTS / "deploy-check.json").read_text())
    result = tmp_path / "result.json"

    def run(content):
        result.write_text(json.dumps(content))
        return subprocess.run(
            [sys.executable, "-I", str(CHECK), str(check / "result.schema.json"), str(result)],
            capture_output=True, text=True, check=False, cwd=tmp_path,
        )

    # No file (another stage's kit, or a run started before it existed): nothing is refused.
    assert run(NOT_LIVE).stdout == "ok\n"
    (check / "release.json").write_text(json.dumps({"refused": ["every changed path is hand-applied: close it (role step 4)"]}))
    done = run(NOT_LIVE)
    assert done.returncode == 1 and done.stdout == "/release: refused: every changed path is hand-applied: close it (role step 4)\n"
    assert run(HEALTHY).stdout == "ok\n"
    (check / "release.json").write_text(json.dumps({"refused": []}))
    assert run(NOT_LIVE).stdout == "ok\n"


HEALTH = {"close": {"summary": "One finding.", "findings": [{"key": "restarts:widgets:press", "severity": "warn", "evidence": "kubectl get pods -n widgets"}]}}


def test_a_health_close_carries_its_findings():
    assert result_check.check(HEALTH, schema("health")) == []
    assert result_check.check({"close": {"summary": "Nothing found.", "findings": []}}, schema("health")) == []
    for change, said in (
        ({"key": "restarts:widgets/press"}, "/close/findings/0/key"),
        ({"severity": "P1"}, "/close/findings/0/severity"),
        ({"evidence": ""}, "/close/findings/0/evidence"),
    ):
        bad = copy.deepcopy(HEALTH)
        bad["close"]["findings"][0].update(change)
        assert any(said in problem for problem in result_check.check(bad, schema("health")))
    assert "/close/findings: required" in result_check.check({"close": {"summary": "x"}}, schema("health"))


def test_a_dry_run_may_write_nothing_beside_its_close():
    """homelab#4674: whatever the stage's schema allows, and a field that is empty too."""
    for beside in ({"create": STUCK["create"]}, {"work": {"repo": "x"}}, {"create": []}, {"timeline": []}):
        (name,) = beside
        (problem,) = result_check.refused_in_dry_run(HEALTH | beside, True)
        assert problem.startswith(f"/{name}: refused: a dry run")
        assert result_check.refused_in_dry_run(HEALTH | beside, False) == []
    assert result_check.refused_in_dry_run(HEALTH, True) == result_check.refused_in_dry_run(NOT_LIVE, True) == []


def test_the_check_command_reads_the_dry_run_beside_the_schema(tmp_path):
    # With a schema that lets the stage write an operator item: the dry run alone refuses it.
    check = tmp_path / "check"
    check.mkdir()
    (check / "result.schema.json").write_text((RESULTS / "deploy-check.json").read_text())
    result = tmp_path / "result.json"

    def run(content):
        result.write_text(json.dumps(content))
        return subprocess.run(
            [sys.executable, "-I", str(CHECK), str(check / "result.schema.json"), str(result)],
            capture_output=True, text=True, check=False, cwd=tmp_path,
        )

    assert run(STUCK).stdout == "ok\n"
    (check / "dry-run.json").write_text(json.dumps({"dry_run": True}))
    done = run(STUCK)
    assert done.returncode == 1 and done.stdout.startswith("/create: refused: a dry run") and len(done.stdout.splitlines()) == 1
    assert run(HEALTHY).stdout == "ok\n"
    (check / "dry-run.json").write_text(json.dumps({"dry_run": False}))
    assert run(STUCK).stdout == "ok\n"
    # A file that does not say fails the check instead of passing as no dry run.
    (check / "dry-run.json").write_text("{}")
    assert run(HEALTHY).returncode != 0


def test_a_result_file_too_large_is_not_read(tmp_path):
    path = tmp_path / "result.json"
    path.write_text(" " * (result_check.MAX_BYTES + 1))
    assert result_check.read(path)[1] == [f"result.json: larger than {result_check.MAX_BYTES} bytes"]
    assert result_check.read(tmp_path / "missing.json")[1] == ["missing.json: missing"]


# --- the review stage's result ---

CHECKS = ("scope", "done-when", "test", "quoted-data")


def review_close(**fields):
    checks = [{"check": name, "outcome": "pass"} for name in CHECKS]
    return {"close": {"verdict": "pass", "summary": "The diff does what the issue asks.", "comment": 4242, "checks": checks, **fields}}


def test_a_review_pass_and_an_escalated_block_check():
    assert result_check.check(review_close(), schema("review")) == []
    failed = [{"check": name, "outcome": "fail", "note": "why"} for name in CHECKS]
    block = review_close(verdict="block", block="escalate", checks=failed)
    block["create"] = [{"item": {"kind": "decision", "summary": "Which of the two?", "options": ["a", "b"]}, "as": "decision"}]
    assert result_check.check(block, schema("review")) == []


@pytest.mark.parametrize(
    "fields",
    [{"verdict": "approve"}, {"comment": 0}, {"comment": "4242"}, {"checks": []}, {"block": "maybe"}, {"extra": 1}],
)
def test_a_review_result_of_another_shape_is_refused(fields):
    assert result_check.check(review_close(**fields), schema("review"))


def test_a_review_run_may_not_release():
    assert result_check.check({"release": {"reason": "not-live", "not_before": "2026-01-31T08:00:00+00:00"}}, schema("review"))


# --- the assess stage's result ---

RUBRIC = ("verifiable", "one-behaviour", "prs-alone", "located")
WORK = {"repo": "sometimeskind/homelab", "files": ["factory/factory.toml"], "evidence": ["the factory-tick journal"]}
DECISION = {"kind": "decision", "ticket": TICKET, "summary": "Which of the two?", "options": ["a", "b"]}
SESSION = {"kind": "session", "ticket": TICKET, "summary": "Too large for one PR.", "prompt": "Plan #3001 with me."}


def assess_close(outcome, done_when=("unmet",), **fields):
    rows = [{"item": str(index + 1), "state": state, "evidence": "the PR"} for index, state in enumerate(done_when)]
    rubric = [{"check": name, "outcome": "pass"} for name in RUBRIC]
    return {"close": {"outcome": outcome, "summary": "Why.", "done_when": rows, "rubric": rubric, **fields}}


def test_the_assess_schema_has_the_work_item_and_the_kinds_a_run_writes():
    data = json.loads((RESULTS / "assess.json").read_text())
    assert set(data["creates"]) == {"decision", "manual", "session"} and data["releases"] == {}
    # The board fills the issue and the kind from the run's own item.
    assert set(data["work"]["properties"]) == {"repo", "files", "evidence", "pull_requests"} and data["work"]["additionalProperties"] is False
    assert result_check.list_fields(schema("assess")) >= {"items", "done_when", "rubric"}
    assert "decision" not in result_check.list_fields(schema())


PROBES = [
    {"source": "prometheus", "query": 'sum(up{job="widgets"})', "expect": {"type": "compare", "op": ">=", "value": 1}},
    {"source": "loki", "query": '{namespace="widgets"} |= "synced"', "expect": {"type": "some"}, "reason": "the sync logs a line a run"},
    {"source": "kubectl", "namespace": "widgets", "resource": "deployment", "name": "widgets", "jsonpath": "{.spec.replicas}", "expect": {"type": "equals", "value": "1"}},
]


def test_a_done_when_row_says_how_its_item_is_verified():
    result = {**assess_close("work"), "work": WORK}
    rows = [{**result["close"]["done_when"][0], "kind": "probe", "probe": probe} for probe in PROBES]
    rows.append({**result["close"]["done_when"][0], "kind": "ci"})
    assert result_check.check({**result, "close": {**result["close"], "done_when": rows}}, schema("assess")) == []
    for change, said in (
        ({"kind": "manual"}, "/close/done_when/0/kind"),
        ({"kind": "probe", "probe": {**PROBES[1], "reason": None}}, "/close/done_when/0/probe"),
        ({"kind": "probe", "probe": {**PROBES[0], "expect": {"type": "most"}}}, "/close/done_when/0/probe"),
    ):
        bad = [{**rows[0], **change}]
        assert any(said in p for p in result_check.check({**result, "close": {**result["close"], "done_when": bad}}, schema("assess")))


@pytest.mark.parametrize("outcome", ["work", "operator", "plan", "wait", "close", "none"])
@pytest.mark.parametrize("row", [{"kind": "probe"}, {"kind": "probe", "probe": None}], ids=["no-probe", "null-probe"])
def test_a_probe_row_without_its_probe_is_refused_whatever_the_outcome(outcome, row):
    """homelab#3781: the board refuses a `probe` row with no probe for every outcome, so the
    run's own check does too, before the runner submits it."""
    result = assess_close(outcome)
    result["close"]["done_when"][0].update(row)
    assert "/close/done_when/0/probe: a row of kind probe carries its probe" in result_check.check(result, schema("assess"))
    # With its probe, or with no kind, the same row checks (a `work` close's other rules aside).
    result["close"]["done_when"][0].update(probe=PROBES[0])
    assert not any("/close/done_when/0/probe" in p for p in result_check.check(result, schema("assess")))
    del result["close"]["done_when"][0]["kind"], result["close"]["done_when"][0]["probe"]
    assert not any("/close/done_when/0/probe" in p for p in result_check.check(result, schema("assess")))


def test_the_assess_roles_work_example_checks_and_gives_each_row_a_kind():
    """homelab#3678: the `work` close the assess role shows is one the board takes, with a
    kind on every done-when row and a probe on each `probe` row, and step 3 says how."""
    text = (DEFINITION / "roles" / "assess" / "AGENTS.md").read_text()
    section = text.split("\n## The result\n", 1)[1]
    example = json.loads(section.split("```json\n", 1)[1].split("\n```", 1)[0])
    assert example["close"]["outcome"] == "work"
    assert result_check.check(example, schema("assess")) == []
    rows = example["close"]["done_when"]
    assert {row.get("kind") for row in rows} == {"ci", "probe", "operator"}
    assert all(row.get("probe") for row in rows if row["kind"] == "probe")
    step = " ".join(text.split("3. **Write the done-when rows.**", 1)[1].split("\n4. ", 1)[0].split())
    assert all(f'"type": "{form}"' in step for form in ("none", "some", "compare", "equals"))
    assert all(f'"source": "{source}"' in step for source in ("prometheus", "loki", "kubectl"))
    assert "`critical_namespaces`" in step and "is `operator`, not `probe`" in step
    # homelab#3781: the rule holds for every outcome, and an unwritten probe means no kind.
    assert "always carries its `probe`, whatever the outcome" in step and "gets no `kind`" in step
    assert "Other outcomes may give kinds and need not." not in step


@pytest.mark.parametrize(
    "result",
    [
        {**assess_close("work"), "work": WORK},
        {**assess_close("operator"), "create": [{"item": DECISION, "as": "items"}, {"item": DECISION, "key": "second", "as": "items"}]},
        {**assess_close("plan"), "create": [{"item": SESSION, "as": "items"}]},
        assess_close("wait", ("met", "cannot-judge"), wait={"not_before": "2026-12-05T08:00:00+00:00", "note": "The soak is over."}),
        assess_close("close", ("met",), comment=4242),
        assess_close("none"),
    ],
    ids=["work", "operator", "plan", "wait", "close", "none"],
)
def test_an_assess_result_of_each_outcome_checks(result):
    assert result_check.check(result, schema("assess")) == []


def test_a_work_item_is_for_a_close_of_a_stage_that_writes_one_and_fills_its_field():
    assert "/work: a deploy-check run writes no work item" in result_check.check({**HEALTHY, "work": WORK}, schema())
    named = {**assess_close("work", work="abcd1234"), "work": WORK}
    assert any("/close/work: filled from `work`" in p for p in result_check.check(named, schema("assess")))
    # The runner copies the close's done-when rows into the work item: the run writes them once.
    filled = (({"issue": TICKET}, "/work/issue: unknown field"), ({"done_when": []}, "/work/done_when: unknown field"))
    for change, said in (({"files": []}, "/work/files: at least 1 entries"), *filled):
        assert said in result_check.check({**assess_close("work"), "work": {**WORK, **change}}, schema("assess"))


CONTINUATION = {"head_sha": "a" * 40, "cause": "conflict"}


def test_a_continuation_stands_in_for_the_work_object_of_a_close():
    """homelab#3662: an assess run on a pull request sends it back to work."""
    result = {**assess_close("work"), "continuation": CONTINUATION}
    assert result_check.check(result, schema("assess")) == []
    both = result_check.check({**result, "work": WORK}, schema("assess"))
    assert any(p.startswith("/: one of work or continuation") for p in both)
    named = {**assess_close("work", work="abcd1234"), "continuation": CONTINUATION}
    assert any("/close/work: filled from" in p for p in result_check.check(named, schema("assess")))
    for change, at in (({"cause": "bored"}, "cause"), ({"head_sha": "abc"}, "head_sha"), ({"number": 7}, "number")):
        problems = result_check.check({**result, "continuation": {**CONTINUATION, **change}}, schema("assess"))
        assert any(p.startswith(f"/continuation/{at}") for p in problems)
    released = {"release": {"reason": "not-live"}, "continuation": CONTINUATION}
    assert "/continuation: only a close names a work item" in result_check.check(released, schema("assess"))


def test_a_board_that_serves_no_continuation_takes_none():
    older = schema("assess")
    del older["continuation"]
    result = {**assess_close("work"), "continuation": CONTINUATION}
    assert "/continuation: a assess run writes no continuation of a pull request" in result_check.check(result, older)
    refused = result_check.check({**HEALTHY, "continuation": CONTINUATION}, schema())
    assert "/continuation: a deploy-check run writes no continuation of a pull request" in refused
    with pytest.raises(result_check.SchemaError):
        result_check.parse_schema({**older, "continuation": {"type": "object", "unheard-of": 1}}, "the board", "assess")


def test_an_assess_run_writes_no_item_with_a_command_and_does_not_release():
    manual = {"kind": "manual", "ticket": TICKET, "summary": "Run it.", "machine": "pilot", "command": "true"}
    problems = result_check.check({**assess_close("operator"), "create": [{"item": manual, "as": "items"}]}, schema("assess"))
    assert any("/create/0/item/command: unknown field" in p for p in problems)
    assert any("/create/0/item" in p and "steps" in p for p in problems)
    assert result_check.check({"release": {"reason": "not-live", "not_before": "2026-01-31T08:00:00+00:00"}}, schema("assess"))
    # The close may not list items itself: each is one this run created.
    listed = {**assess_close("operator", items=["abcd1234"]), "create": [{"item": DECISION, "as": "items"}]}
    assert any("/close/items: filled from" in p for p in result_check.check(listed, schema("assess")))


def assess_example():
    """The role's own example of a step and the session behind it."""
    text = role_text("assess").split("**A step before a session.**")[1]
    return {**assess_close("plan"), **json.loads(text.split("```json")[1].split("```")[0])}


def test_the_assess_roles_example_of_a_step_before_a_session_checks():
    result = assess_example()
    assert [entry["item"]["kind"] for entry in result["create"]] == ["manual", "session"]
    assert result_check.check(result, schema("assess")) == []


@pytest.mark.parametrize("after", [[1], [2], [-1], [0, 0], [True], ["0"], [], 0, None])
def test_an_item_waits_on_earlier_entries_only(after):
    result = assess_example()
    result["create"][1]["after"] = after
    assert any(p.startswith("/create/1/after: ") for p in result_check.check(result, schema("assess")))


READY = {"type": "pr-ready", "repo": "sometimeskind/homelab", "branch": "feat/9000-widgets"}


def test_a_session_names_the_fact_that_closes_it():
    result = assess_example()
    result["create"][1]["closes_on"] = READY
    assert result_check.check(result, schema("assess")) == []
    for wrong in ({**READY, "branch": "a b"}, {"type": "pr-ready"}, {"type": "pr-merged", "repo": READY["repo"], "number": 1}, {"type": "comment-done", "x": 1}, "x", None):
        result["create"][1]["closes_on"] = wrong
        assert any(p.startswith("/create/1/closes_on") for p in result_check.check(result, schema("assess"))), wrong


def test_only_a_session_closes_on_a_fact_and_a_comment_needs_its_ticket():
    result = assess_example()
    result["create"][0]["closes_on"] = READY
    assert "/create/0/closes_on: on a session item only" in result_check.check(result, schema("assess"))
    result = assess_example()
    del result["create"][1]["item"]["ticket"]
    assert any("comment-done needs the item's ticket" in p for p in result_check.check(result, schema("assess")))


# --- the work stage's result ---


def work_close(outcome, **fields):
    return {"close": {"outcome": outcome, "summary": "Why.", "pr": {"repo": "sometimeskind/factory", "number": 7}, **fields}}


def test_a_ready_work_close_carries_head_sha_and_more():
    assert result_check.check(work_close("ready", head_sha="a" * 40, more=True), schema("work")) == []
    assert result_check.check(work_close("ready", head_sha="a" * 40), schema("work")) == []


@pytest.mark.parametrize("outcome", ["fork", "gave-up"])
@pytest.mark.parametrize(
    ("field", "value"),
    [("head_sha", "a" * 40), ("head_sha", None), ("more", True), ("more", False)],
    ids=["head-sha", "null-head-sha", "more", "more-false"],
)
def test_head_sha_or_more_on_a_work_close_that_is_not_ready_is_refused(outcome, field, value):
    """homelab#3921: the board refuses `head_sha` and `more` on a work close whose outcome
    isn't `ready`, so the run's own check does too, naming the field, while the run can
    still fix it."""
    problems = result_check.check(work_close(outcome, **{field: value}), schema("work"))
    assert f"/close/{field}: for the outcome ready only; leave it out" in problems
    # Without them the same close checks.
    assert result_check.check(work_close(outcome), schema("work")) == []


def test_the_work_roles_result_section_keeps_head_sha_and_more_to_ready():
    """homelab#3921: the role says so where it shows the shapes."""
    text = (DEFINITION / "roles" / "work" / "AGENTS.md").read_text()
    section = " ".join(text.split("\n## The result\n", 1)[1].split())
    assert "`head_sha` and `more` belong to `ready` only" in section


def test_a_work_result_carries_a_handoff_note_of_several_lines():
    """homelab#3693: the note for the ticket's next run, beside the close, on any outcome."""
    note = "Branch fix/loop-41, PR 7 ready.\n\n- Left:\tthe second pull request."
    assert result_check.check(work_close("ready", head_sha="a" * 40) | {"handoff": note}, schema("work")) == []
    assert result_check.check(work_close("gave-up") | {"handoff": note}, schema("work")) == []
    assert result_check.check(work_close("gave-up") | {"handoff": "x" * result_check.HANDOFF_MAX}, schema("work")) == []


@pytest.mark.parametrize(
    ("handoff", "said"),
    [
        ("x" * (result_check.HANDOFF_MAX + 1), f"/handoff: at most {result_check.HANDOFF_MAX} characters"),
        ("\n \n", "/handoff: at least 1 character"),
        ("a\x1b[31m b", "/handoff: control or format character U+001B is not allowed"),
        ("a" + chr(0x202E) + "b", "/handoff: control or format character U+202E is not allowed"),
        (["a"], "/handoff: must be string"),
    ],
    ids=["too-long", "blank", "escape", "bidi-override", "not-text"],
)
def test_a_handoff_note_of_the_wrong_shape_is_refused(handoff, said):
    assert said in result_check.check(work_close("gave-up") | {"handoff": handoff}, schema("work"))


def test_only_a_work_run_writes_a_handoff_note():
    problems = result_check.check(review_close() | {"handoff": "a note"}, schema("review"))
    assert problems == ["/handoff: unknown field"]


def test_a_helm_chart_live_by_chart_and_a_dependency_block_as_operator_check():
    # homelab#3394 and #3395: the shapes factory-board#33 added pass the run's own check.
    by_chart = {"close": {**HEALTHY["close"], "live": {"by": "chart", "on": "loki", "value": "21.6.4"}}}
    assert result_check.check(by_chart, schema("deploy-check")) == []
    failed = [{"check": name, "outcome": "fail", "note": "why"} for name in CHECKS]
    assert result_check.check(review_close(verdict="block", block="operator", checks=failed), schema("review")) == []


# --- friction, on every stage's close (homelab#3907) ---

FRICTION = [
    {"kind": "slow", "where": "the ci workflow's test job", "cost": "minutes", "why": "The suite took long to report."},
    {"kind": "bug-seen", "where": "factory/orchestrator/runner.py, _line", "cost": "wrong-turn", "why": "Seen in passing, not this item's task."},
]
CLOSES = {
    "assess": assess_close("none"),
    "deploy-check": HEALTHY,
    "review": review_close(),
    "work": {"close": {"outcome": "gave-up", "summary": "CI failed in a step the change did not touch."}},
}


@pytest.mark.parametrize("stage", sorted(CLOSES))
def test_a_close_that_carries_friction_checks_for_every_stage(stage):
    result = copy.deepcopy(CLOSES[stage])
    result["close"]["friction"] = copy.deepcopy(FRICTION)
    assert result_check.check(result, schema(stage)) == []
    for change, said in (
        (lambda costs: costs[0].update(kind="annoying"), "/close/friction/0/kind: must be one of"),
        (lambda costs: costs[1].update(cost="hours"), "/close/friction/1/cost: must be one of"),
        (lambda costs: costs[0].pop("where"), "/close/friction/0/where: required"),
        (lambda costs: costs[0].update(where="x" * 201), "/close/friction/0/where: at most 200 characters"),
        (lambda costs: costs[1].update(why="two\nlines"), "/close/friction/1/why: control or format character U+000A"),
        (lambda costs: costs.extend(copy.deepcopy(FRICTION) * 2), "/close/friction: at most 5 entries"),
    ):
        bad = copy.deepcopy(result)
        change(bad["close"]["friction"])
        problems = result_check.check(bad, schema(stage))
        assert any(said in problem for problem in problems), problems


# --- the option a decision's writer recommends (homelab#4775) ---

# A result that writes a `decision`, for each stage whose run may write one.
DECIDES = {
    "assess": {**assess_close("operator"), "create": [{"item": DECISION, "as": "items"}]},
    "deploy-check": STUCK,
    "incident": {
        "timeline": [{"kind": "note", "text": "What was found."}],
        "close": {"outcome": "handed-off", "severity": "P2", "data_at_risk": False, "summary": "Why."},
        "create": [{"item": DECISION}],
    },
    "plan": {"close": {"outcome": "operator", "summary": "Why."}, "create": [{"item": DECISION, "as": "decision"}]},
    "review": {
        **review_close(verdict="block", block="escalate", checks=[{"check": name, "outcome": "fail", "note": "why"} for name in CHECKS]),
        "create": [{"item": DECISION, "as": "decision"}],
    },
    "work": {"close": {"outcome": "fork", "summary": "Why."}, "create": [{"item": DECISION, "as": "decision"}]},
}
# The rule in each role's words, the same in all of them.
RECOMMENDS = (
    "Every `decision` carries `recommended`, the number of the option you would pick, counted from 1, "
    "and `recommended_reason`, why, in one sentence. The two go together"
)


def role_text(stage):
    return (DEFINITION / "roles" / stage / "AGENTS.md").read_text()


def test_the_stages_that_may_write_a_decision_are_the_ones_checked_here():
    assert {path.stem for path in RESULTS.glob("*.json") if "decision" in schema(path.stem)["creates"]} == set(DECIDES)


@pytest.mark.parametrize("stage", sorted(DECIDES))
def test_a_decision_with_a_recommended_option_checks_for_every_stage_that_writes_one(stage):
    result = copy.deepcopy(DECIDES[stage])
    result["create"][0]["item"].update(recommended=2, recommended_reason="It is the smaller change.")
    assert result_check.check(result, schema(stage)) == []
    for change, said in (
        ({"recommended": 0}, "/create/0/item/recommended: at least 1"),
        ({"recommended": "2"}, "/create/0/item/recommended: must be integer"),
        ({"recommended_reason": "x" * 501}, "/create/0/item/recommended_reason: at most 500 characters"),
        ({"recommended_reason": "two\nlines"}, "/create/0/item/recommended_reason: control or format character U+000A"),
    ):
        bad = copy.deepcopy(result)
        bad["create"][0]["item"].update(change)
        problems = result_check.check(bad, schema(stage))
        assert any(said in problem for problem in problems), problems


@pytest.mark.parametrize("stage", sorted(DECIDES))
def test_every_role_that_writes_a_decision_says_to_recommend_an_option(stage):
    assert RECOMMENDS in " ".join(role_text(stage).split())


def test_each_example_decision_in_a_role_recommends_an_option():
    examples = [part.split('"as"', 1)[0] for stage in DECIDES for part in role_text(stage).split('"kind": "decision"')[1:]]
    assert examples
    for example in examples:
        assert '"recommended": 1' in example and '"recommended_reason": "…"' in example


def test_the_assess_role_recommends_the_pick_of_its_reasoning_comment_and_among_fixed_options():
    text = " ".join(role_text("assess").split())
    assert "where this role fixes the options' wording (step 9)" in text.split(RECOMMENDS, 1)[1]
    reasoning = text.split("## The reasoning for a decision", 1)[1].split("## Closing an issue", 1)[0]
    assert "which you would pick and why (the item's `recommended` names the same pick)" in reasoning


# --- a step of the operator's, and the fact an option asks for (homelab#4931) ---

# The two rules in each role's words, the same in all of them.
STEPS = (
    "Write a step of the operator's that is written down in a repository as a `manual` item with `steps` "
    "and no command, not as a `decision`"
)
FACTS = (
    "An option that can't be acted on without something only the operator knows has an entry in `fact_labels`, "
    '`{"option": 1, "label": "room ID"}`: the option\'s number, counted from 1, and the fact in one line of at most '
    "100 characters. Leave the field out when no option asks for a fact."
)
STEP = {
    "kind": "manual",
    "ticket": TICKET,
    "summary": "Make the key for widgets.",
    "machine": "browser",
    "steps": {"repo": "sometimeskind/homelab", "path": "docs/widgets/runbook-new-key.md", "heading": "Make the key"},
}


@pytest.mark.parametrize("stage", sorted(DECIDES))
def test_every_role_that_writes_a_decision_says_when_to_write_a_step_and_when_to_ask_for_a_fact(stage):
    text = " ".join(role_text(stage).split())
    assert [rule for rule in (STEPS, FACTS) if rule not in text] == []
    assert "ever make up a pointer" in text.split(STEPS, 1)[1]


@pytest.mark.parametrize("stage", sorted(DECIDES))
def test_a_decision_that_asks_for_a_fact_and_a_written_step_check_for_every_stage(stage):
    result = copy.deepcopy(DECIDES[stage])
    result["create"][0]["item"]["fact_labels"] = [{"option": 2, "label": "room ID"}]
    # An assess close lists every item it wrote; the others' names its decision alone.
    result["create"].append({"item": copy.deepcopy(STEP)} | ({"as": "items"} if stage == "assess" else {}))
    assert result_check.check(result, schema(stage)) == []
    for at, change, said in (
        (0, {"fact_labels": [{"option": 0, "label": "room ID"}]}, "/create/0/item/fact_labels/0/option: at least 1"),
        (0, {"fact_labels": [{"option": 1, "label": "x" * 101}]}, "/create/0/item/fact_labels/0/label: at most 100 characters"),
        (0, {"fact_labels": [{"option": 1, "label": "two\nlines"}]}, "/create/0/item/fact_labels/0/label: control or format character"),
        (0, {"fact_labels": [{"option": 1}]}, "/create/0/item/fact_labels/0/label: required"),
        (1, {"command": "true"}, "/create/1/item/command: unknown field"),
        (1, {"steps": {"repo": "sometimeskind/homelab", "path": "docs/widgets/README.md"}}, "/create/1/item/steps/heading: required"),
    ):
        bad = copy.deepcopy(result)
        bad["create"][at]["item"].update(change)
        problems = result_check.check(bad, schema(stage))
        assert any(said in problem for problem in problems), problems
    del result["create"][1]["item"]["steps"]
    assert "/create/1/item/steps: required" in result_check.check(result, schema(stage))


# The close each role gives a step, where it shows one: the board takes `fork`, `operator` and
# `stuck` with a `decision` of the run's alone, so a step stands beside another close, or beside
# the decision.
STEP_CLOSES = {
    "deploy-check": STUCK,
    "incident": {**DECIDES["incident"], "create": []},
    "plan": {"close": {"outcome": "planned", "summary": "Why."}},
    "work": {"close": {"outcome": "gave-up", "summary": "Why."}},
}


@pytest.mark.parametrize("stage", sorted(STEP_CLOSES))
def test_each_role_s_example_of_a_step_checks_with_the_close_it_goes_with(stage):
    section = role_text(stage).split("\n## A step of the operator's\n", 1)[1].split("\n## ", 1)[0]
    example = json.loads(section.split("```json\n", 1)[1].split("```", 1)[0])
    assert [entry["item"]["kind"] for entry in example["create"]] == ["manual"] and "as" not in example["create"][0]
    close = STEP_CLOSES[stage]
    assert f"`{close['close']['outcome']}`" in section
    result = {**close, "create": [*close.get("create", []), *example["create"]]}
    assert result_check.check(result, schema(stage)) == []

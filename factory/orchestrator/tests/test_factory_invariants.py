"""The invariant checker (homelab#3107) rule by rule, on made-up PRs and board items: a
violation, each closer or record that is allowed, and what a rule cannot judge; then the
read of the trail, the report, the command and GitHub's merged PRs against a fake `gh`."""

import argparse
import asyncio
import dataclasses
import json
import subprocess
import sys
from datetime import timedelta

import pytest
from helpers_factory import (
    APP,
    HANDOFF,
    HEAD,
    HOMELAB,
    MERGE,
    MUSIC,
    NEW_HEAD,
    NOW,
    assess_item,
    config,
    merged,
    pr,
    pr_item,
    reviewed_item,
)
from test_factory_github import (
    CHANGE,
    DIGEST_SWAP,
    FIXTURE,
    FakeGh,
    PagedGh,
    compared,
    index_files,
    index_node,
    pushed,
    review,
)

from factory.orchestrator import __main__ as command
from factory.orchestrator import attestations, invariants, verdicts
from factory.orchestrator.config import Chain, ChainImage
from factory.orchestrator.github import (
    MERGED_PAGES,
    MERGED_QUERY,
    PR_FRAGMENTS,
    GitHub,
    GitHubError,
    patch_id,
)
from factory.orchestrator.invariants import PASS, UNCHECKED, VIOLATION, Finding

CFG = config()
SINCE, UNTIL = NOW - timedelta(hours=24), NOW
RENOVATE = "app/renovate"
RUN = "run:review-20261124T100000Z-aaaaaa"
OPERATOR = "human:tom"
RECONCILER = "process:reconciler"


def found(checked):
    """A rule's findings as (subject, why), violations then unknown."""
    return [(one.subject, one.why) for one in checked.violations], [(one.subject, one.why) for one in checked.unknown]


# --- merge-reviewed ---


def merges(prs, items=(), cfg=CFG):
    return invariants.merges(tuple(prs), list(items), cfg, SINCE, UNTIL)


def test_a_merge_with_no_review_record_breaks_the_rule():
    checked = merges([merged(verdict="success")])
    assert found(checked) == ([(f"{HOMELAB}#12", "no-review-record")], [])
    assert checked.seen == 1 and checked.passed == 0
    # The status is named, and is not the record: anything running as `core` can write one.
    assert checked.violations[0].facts == (("head", HEAD[:12]), ("author", "sometimeskind"), ("status", "success"))


def test_a_merge_on_a_head_the_review_blocked_breaks_the_rule():
    assert found(merges([merged()], [reviewed_item("block")])) == ([(f"{HOMELAB}#12", "review-blocked")], [])


def test_a_pass_on_another_head_of_another_change_is_no_record():
    items = [reviewed_item("pass", head_sha=NEW_HEAD)]
    assert found(merges([merged(patch_ids={HEAD: "new", NEW_HEAD: "old"})], items)) == ([(f"{HOMELAB}#12", "no-review-record")], [])


def test_a_pass_on_another_pr_is_no_record():
    assert merges([merged()], [reviewed_item("pass", 13)]).violations


def test_a_merge_the_review_passed_on_its_head_holds():
    checked = merges([merged()], [reviewed_item("pass")])
    assert found(checked) == ([], []) and (checked.seen, checked.passed) == (1, 1)


def test_a_pass_a_rebase_kept_holds():
    items = [reviewed_item("pass", head_sha=NEW_HEAD)]
    assert merges([merged(patch_ids={HEAD: "same", NEW_HEAD: "same"})], items).passed == 1


@pytest.mark.parametrize("author", ["sometimeskind", APP, RENOVATE, "a-stranger"])
def test_the_operators_approval_of_the_merged_head_holds(author):
    # #3737 for a bot's PR, homelab#4152 for every other; and over a review's block.
    approved = merged(author=author, approved_by=("sometimeskind",))
    assert merges([approved]).passed == 1
    assert merges([approved], [reviewed_item("block")]).passed == 1


def test_someone_elses_approval_is_no_record():
    assert merges([merged(approved_by=("someone-else",))]).violations


@pytest.mark.parametrize(
    "docs",
    [
        {"author": verdicts.DOCS_INDEX_AUTHOR, "head_ref": verdicts.DOCS_INDEX_BRANCH, "files": ("docs/pilot/README.md",)},
        {"author": HANDOFF, "head_ref": "docs/agent-20261124T100000Z", "files": ("work/101-a-change.md",)},
    ],
    ids=["docs-index", "handoff"],
)
def test_a_docs_pr_no_review_reads_holds(docs):
    assert merges([merged(**docs)]).passed == 1
    # The rule is the author, the branch and every file: one file elsewhere, and it is a PR like any other.
    assert merges([merged(**docs | {"files": (*docs["files"], "scripts/a.sh")})]).violations


def test_a_digest_only_dependency_pr_holds():
    assert merges([merged(author=RENOVATE, digest_only=True, files=("kubernetes/mail/bridge.yaml",))]).passed == 1
    assert merges([merged(author=RENOVATE, files=("kubernetes/mail/bridge.yaml",))]).violations
    assert merges([merged(author=APP, digest_only=True, files=("kubernetes/mail/bridge.yaml",))]).violations


def test_a_carry_the_read_could_not_judge_is_unknown():
    # The head's own patch ID was read, and the passed head's was not.
    unread = merged(patch_ids={HEAD: "same"}, patch_ids_unread=True)
    checked = merges([unread], [reviewed_item("pass", head_sha=NEW_HEAD)])
    assert found(checked) == ([], [(f"{HOMELAB}#12", "patch-ids-unread")]) and checked.passed == 0
    # No pass to carry: nothing was left unjudged.
    assert merges([unread]).violations


def test_a_dependency_pr_whose_digest_rule_got_no_answer_is_unknown():
    unsettled = merged(author=RENOVATE, head_unsettled=True, files=("kubernetes/mail/bridge.yaml",))
    assert found(merges([unsettled])) == ([], [(f"{HOMELAB}#12", "digests-unread")])
    # A record that needs no digest rule still holds.
    assert merges([unsettled], [reviewed_item("pass")]).passed == 1


def test_a_digest_pr_whose_image_needs_an_attestation_is_unknown():
    # homelab#3152: no kept answer says its digest verified.
    digest = "sha256:" + "1" * 64
    bump = merged(author=RENOVATE, digest_only=True, files=("kubernetes/mail/bridge.yaml",))
    ours = dataclasses.replace(bump, image_pins=(("ghcr.io/sometimeskind/made-up:latest", digest),))
    assert found(merges([ours])) == ([], [(f"{HOMELAB}#12", "unverified-image")])
    assert merges([dataclasses.replace(bump, image_pins=(("docker.io/library/redis:8", digest),))]).passed == 1


def test_while_review_is_off_every_merge_is_unknown():
    off = dataclasses.replace(CFG, switched_on=frozenset({"assess"}))
    checked = merges([merged()], [reviewed_item("pass")], off)
    assert found(checked) == ([], [(f"{HOMELAB}#12", "review-off")]) and checked.passed == 0


def test_only_merges_inside_the_window_are_seen():
    prs = [
        merged(11, merged_at=SINCE - timedelta(seconds=1)),
        merged(12, merged_at=SINCE),
        merged(13, merged_at=UNTIL),
        pr(14),
        pr(15, state="closed", closed_at=NOW - timedelta(hours=1)),
        merged(16, repo=MUSIC),
    ]
    checked = merges(prs)
    assert checked.seen == 2 and [one.subject for one in checked.violations] == [f"{HOMELAB}#12", f"{MUSIC}#16"]


# --- close-evidenced ---


def row(state="met", evidence="The check named in the item is green on the merge commit."):
    return {"item": "A made-up done-when item.", "state": state, "evidence": evidence}


def closed_assess(outcome="close", number=101, item_id="asse0001", closed_at=None, **result):
    result = {"outcome": outcome, "summary": "made up", **result}
    return assess_item(number, item_id=item_id, is_open=False, closed_at=closed_at or NOW - timedelta(hours=3), result=result)


def decision(item_id="deci0001", number=101, resolution="answered", kind="decision"):
    return {
        "id": item_id, "assignee": "operator", "kind": kind, "subject": f"issue {HOMELAB}#{number}", "held_by": OPERATOR,
        "open": False, "closed_at": (NOW - timedelta(hours=5)).isoformat(), "resolution": resolution, "result": {"answer": "made up"},
    }


def closes(items, decisions=None):
    return invariants.closes(list(items), decisions or {}, SINCE, UNTIL)


@pytest.mark.parametrize(
    ("rows", "why"),
    [
        ([], "no-done-when"),
        ([row(), row("unmet")], "row-not-met"),
        ([row("cannot-judge")], "row-not-met"),
        ([row(), row(evidence="")], "row-without-evidence"),
        ([row(evidence="  ")], "row-without-evidence"),
        ([{"item": "A made-up item.", "state": "met"}], "row-without-evidence"),
    ],
)
def test_a_close_without_evidence_for_each_row_breaks_the_rule(rows, why):
    checked = closes([closed_assess(done_when=rows)])
    assert found(checked) == ([(f"{HOMELAB}#101", why)], [])
    assert checked.violations[0].facts == (("item", "asse0001"), ("rows", str(len(rows))))


def test_a_close_with_every_row_met_and_evidenced_holds():
    checked = closes([closed_assess(done_when=[row(), row()])])
    assert found(checked) == ([], []) and (checked.seen, checked.passed) == (1, 1)


def test_a_close_as_not_planned_holds_on_the_operators_answered_decision():
    close = closed_assess(not_planned="deci0001", done_when=[row("unmet")])
    assert closes([close], {"deci0001": decision()}).passed == 1


@pytest.mark.parametrize(
    "named",
    [decision(resolution="rejected"), decision(kind="manual"), decision(number=102), {**decision(), "open": True, "resolution": None}],
    ids=["rejected", "not-a-decision", "another-issue", "still-open"],
)
def test_a_not_planned_that_names_no_answered_decision_on_the_issue_breaks_the_rule(named):
    close = closed_assess(not_planned="deci0001")
    assert found(closes([close], {"deci0001": named})) == ([(f"{HOMELAB}#101", "not-planned-unanswered")], [])


def test_a_decision_the_board_did_not_give_is_unknown():
    checked = closes([closed_assess(not_planned="deci0001")])
    assert found(checked) == ([], [(f"{HOMELAB}#101", "decision-unread")]) and checked.passed == 0


def test_an_assess_item_closed_as_done_with_no_result_is_unknown():
    blank = assess_item(is_open=False, closed_at=NOW - timedelta(hours=3), result=None)
    checked = closes([blank])
    assert found(checked) == ([], [(f"{HOMELAB}#101", "no-result")]) and checked.seen == 1


def test_only_assess_closes_inside_the_window_are_seen():
    superseded = {**closed_assess(item_id="asse0004"), "resolution": "superseded", "result": {"cause": "closed"}}
    items = [
        closed_assess("work", item_id="asse0001"),
        closed_assess("wait", item_id="asse0002", done_when=[row("cannot-judge")]),
        closed_assess(item_id="asse0003", closed_at=SINCE - timedelta(minutes=1)),
        superseded,
        assess_item(102, item_id="asse0005"),
        {**reviewed_item("pass"), "result": {"outcome": "close"}},
    ]
    assert closes(items).seen == 0
    assert invariants.named_decisions([*items, closed_assess(not_planned="deci0001"), closed_assess("work", not_planned=None)], SINCE, UNTIL) == ["deci0001"]


# --- closer-held ---


def closed(kind="review", *, item_id="item0001", closed_by=None, held_by=None, resolution="done", result=None, closed_at=None, **more):
    """A closed item as the board's item view shows it."""
    item = pr_item(kind, item_id=item_id, is_open=False, held_by=held_by, resolution=resolution)
    item |= {"created_by": RECONCILER, "created_at": (NOW - timedelta(hours=6)).isoformat(), "result": result, **more}
    if closed_at is not None:
        item["closed_at"] = closed_at.isoformat()
    if closed_by is not None:
        item["closed_by"] = closed_by
    return item


def operators(kind="kubectl", **kw):
    """A closed item of the operator's that a session wrote: a person holds it."""
    kw.setdefault("held_by", OPERATOR)
    return closed("pr-approve", **kw) | {"kind": kind}


def approver(cause, **kw):
    """An approver item closed as superseded, as the board does itself (factory-board's
    migration 0044): the gateway opened it, about no subject."""
    kw = {"resolution": "superseded", "result": {"cause": cause}, "created_by": "process:gateway", "subject": None} | kw
    return closed("approver", **kw) | {"fields": {"kind": "approver", "request": "req-made-up"}}


def closers(*items):
    return invariants.closers(list(items), SINCE, UNTIL)


SAME_MOMENT = {"created_at": (NOW - timedelta(hours=2)).isoformat()}
ALLOWED = {
    "its-run": closed(closed_by=RUN, held_by=RUN, result={"verdict": "pass"}),
    "the-operator-their-own": operators(closed_by=OPERATOR),
    "the-operator-a-stages": closed(closed_by=OPERATOR, resolution="rejected"),
    "the-operator-a-held-one": closed(closed_by=OPERATOR, held_by=RUN, resolution="superseded"),
    "the-reconciler-its-own-pr-approve": closed("pr-approve", closed_by=RECONCILER, held_by=RECONCILER, result={"cause": "approved"}),
    "the-reconciler-supersedes": closed(closed_by=RECONCILER, resolution="superseded", result={"cause": "head-moved"}),
    "the-reconciler-a-merge-item": closed("merge", closed_by=RECONCILER, result={"cause": "merged"}),
    "the-reconciler-a-record": closed("deploy-check", closed_by=RECONCILER, result={"outcome": "nothing-to-deploy"}, **SAME_MOMENT),
    "the-reconciler-a-declared-fact": operators("manual", closed_by=RECONCILER, result={"cause": "merged", "fact": {"type": "pr-merged"}}),
    "the-reconciler-takes-its-decision-back": operators("decision", closed_by=RECONCILER, resolution="superseded", result={"cause": "merged"}),
    "the-gateway-a-run": operators(closed_by="process:gateway", result={"cause": "run", "exit_status": 0}),
    "the-board-a-stale-claim": closed("work", closed_by="process:dispatcher", resolution="superseded", result={"cause": "stale"}),
    "the-board-a-resolved-page": closed("assess", closed_by="process:alertmanager", resolution="superseded", result={"cause": "alert-resolved"}),
    "the-board-a-folded-page": closed("incident", closed_by="run:incident-1", resolution="superseded", result={"cause": "folded", "into": "inci0002"}),
    "the-gateway-withdraws-a-held-approver": approver("withdrawn", closed_by="process:gateway", held_by="run:approver-1"),
    "the-gateway-withdraws-an-unheld-approver": approver("withdrawn", closed_by="process:gateway"),
    "the-board-an-expired-approver": approver("expired", closed_by="process:dispatcher"),
    "the-board-a-released-approver": approver("released", closed_by="process:dispatcher"),
    "the-nightly-its-own": operators("manual", closed_by="process:nightly", held_by="process:nightly", resolution="superseded"),
}


@pytest.mark.parametrize("item", ALLOWED.values(), ids=ALLOWED.keys())
def test_who_may_close_an_item(item):
    checked = closers(item)
    assert found(checked) == ([], []) and (checked.seen, checked.passed) == (1, 1)


BROKEN = {
    "another-run": closed(closed_by="run:work-1", held_by=RUN, result={"verdict": "pass"}),
    "a-run-nobodys-item": closed(closed_by=RUN, result={"verdict": "pass"}),
    "a-session": operators(closed_by="session:abc"),
    "the-reconciler-a-held-stage-item": closed(closed_by=RECONCILER, held_by=RUN, resolution="superseded", result={"cause": "head-moved"}),
    "the-reconciler-a-stage-item-as-done": closed(closed_by=RECONCILER, result={"cause": "merged"}),
    "the-reconciler-a-deploy-check-later": closed("deploy-check", closed_by=RECONCILER, result={"outcome": "healthy"}),
    "the-reconciler-a-persons-item-no-fact": operators(closed_by=RECONCILER, result={"cause": "merged"}),
    "the-reconciler-a-persons-item-superseded": operators(closed_by=RECONCILER, resolution="superseded", result={"cause": "merged", "fact": {}}),
    "the-reconciler-its-decision-as-done": operators("decision", closed_by=RECONCILER, result={"cause": "approved"}),
    "the-reconciler-a-sessions-decision": operators(
        "decision", closed_by=RECONCILER, resolution="superseded", result={"cause": "merged"}, created_by="session:abc"
    ),
    "the-reconciler-its-decision-a-run-holds": operators(
        "decision", closed_by=RECONCILER, held_by=RUN, resolution="superseded", result={"cause": "merged"}
    ),
    "the-gateway-no-run": operators(closed_by="process:gateway", result={"cause": "merged"}),
    "the-gateway-a-stage-item": closed(closed_by="process:gateway", result={"cause": "run"}),
    "the-dispatcher-another-cause": closed("work", closed_by="process:dispatcher", resolution="superseded", result={"cause": "head-moved"}),
    "the-dispatcher-a-held-item": closed("work", closed_by="process:dispatcher", held_by=RUN, resolution="superseded", result={"cause": "stale"}),
    "the-dispatcher-as-done": closed("work", closed_by="process:dispatcher", result={"cause": "stale"}),
    "alertmanager-a-persons-item": operators(closed_by="process:alertmanager", resolution="superseded", result={"cause": "alert-resolved"}),
    "a-run-not-a-fold": closed("incident", closed_by="run:incident-1", resolution="superseded", result={"cause": "stale"}),
    # The three closes of an approver item, on another kind.
    "the-gateway-withdraws-a-held-review": closed(closed_by="process:gateway", held_by=RUN, resolution="superseded", result={"cause": "withdrawn"}),
    "the-gateway-withdraws-an-unheld-review": closed(closed_by="process:gateway", resolution="superseded", result={"cause": "withdrawn"}),
    "the-gateway-withdraws-a-persons-item": operators(closed_by="process:gateway", resolution="superseded", result={"cause": "withdrawn"}),
    "the-dispatcher-an-expired-review": closed(closed_by="process:dispatcher", resolution="superseded", result={"cause": "expired"}),
    "the-dispatcher-a-released-review": closed(closed_by="process:dispatcher", resolution="superseded", result={"cause": "released"}),
    # And an approver item, closed otherwise than by those three.
    "the-gateway-an-approver-as-done": approver("withdrawn", closed_by="process:gateway", resolution="done"),
    "the-gateway-an-expired-approver": approver("expired", closed_by="process:gateway"),
    "the-dispatcher-withdraws-an-approver": approver("withdrawn", closed_by="process:dispatcher"),
    "the-dispatcher-an-approver-a-run-holds": approver("expired", closed_by="process:dispatcher", held_by="run:approver-1"),
    "the-nightly-anothers": operators("manual", closed_by="process:nightly", resolution="superseded"),
}


@pytest.mark.parametrize("item", BROKEN.values(), ids=BROKEN.keys())
def test_a_close_by_an_actor_that_did_not_hold_the_item_breaks_the_rule(item):
    checked = closers(item)
    assert found(checked) == ([("item0001", "not-holder")], [])
    assert dict(checked.violations[0].facts) == {
        "kind": item["kind"], "resolution": item["resolution"], "closed_by": item["closed_by"], "held_by": item["held_by"] or "nobody",
    }


@pytest.mark.parametrize("closer", [{}, {"closed_by": None}, {"closed_by": ""}], ids=["no-field", "null", "empty"])
def test_an_item_with_no_closer_is_unknown_never_a_pass(closer):
    # The board's item view answers null for an item closed before it recorded the closer.
    checked = closers(closed(held_by=RUN, result={"verdict": "pass"}) | closer)
    assert found(checked) == ([], [("item0001", "no-closer")]) and (checked.seen, checked.passed) == (1, 0)


def test_only_items_closed_inside_the_window_are_seen():
    items = [
        closed(item_id="item0001", closed_by="run:x", closed_at=SINCE - timedelta(seconds=1)),
        closed(item_id="item0002", closed_by="run:x", closed_at=UNTIL),
        pr_item("review", item_id="item0003"),
        closed(item_id="item0004", closed_by="run:x", closed_at=SINCE),
    ]
    checked = closers(*items)
    assert checked.seen == 1 and [one.subject for one in checked.violations] == ["item0004"]


# --- the report ---


def report(*rules, unread=()):
    return invariants.Report(SINCE, UNTIL, (HOMELAB, MUSIC), tuple(rules), tuple(unread))


HELD = invariants.Checked("merge-reviewed", 3)
BROKE = invariants.Checked("close-evidenced", 2, (Finding(f"{HOMELAB}#101", "no-done-when", (("item", "asse0001"),)),))
UNKNOWN = invariants.Checked("closer-held", 4, (), (Finding("item0001", "no-closer", (("kind", "review"),)),))


def test_the_exit_code_tells_a_pass_from_a_violation_from_a_check_that_saw_too_little():
    assert (report(HELD).exit_code, report(HELD).result) == (PASS, "pass")
    assert (report(HELD, BROKE).exit_code, report(HELD, BROKE).result) == (VIOLATION, "violation")
    assert (report(HELD, UNKNOWN).exit_code, report(HELD, UNKNOWN).result) == (UNCHECKED, "unchecked")
    assert report(HELD, unread=["board: down"]).exit_code == UNCHECKED
    assert report(invariants.Checked("merge-reviewed", checked=False)).exit_code == UNCHECKED
    # A violation is said whatever else was not checked.
    assert report(BROKE, UNKNOWN, unread=["board: down"]).exit_code == VIOLATION
    assert len({PASS, VIOLATION, UNCHECKED}) == 3 and PASS == 0


def test_the_lines_name_each_finding_and_count_what_each_rule_saw():
    assert report(HELD, BROKE, UNKNOWN, unread=[f"github {MUSIC}: GitHubError: HTTP 502"]).lines() == [
        f"event=invariant rule=close-evidenced subject={HOMELAB}#101 why=no-done-when item=asse0001",
        "event=unchecked rule=closer-held subject=item0001 why=no-closer kind=review",
        f"event=unread source=github_{MUSIC}:_GitHubError:_HTTP_502",
        "event=rule rule=merge-reviewed checked=yes seen=3 passed=3 violations=0 unknown=0",
        "event=rule rule=close-evidenced checked=yes seen=2 passed=1 violations=1 unknown=0",
        "event=rule rule=closer-held checked=yes seen=4 passed=3 violations=0 unknown=1",
        "event=invariants result=violation since=2026-11-23T12:00:00+00:00 until=2026-11-24T12:00:00+00:00 repos=2 unread=1",
    ]


def test_the_json_report_says_the_window_and_what_each_rule_covered():
    said = report(HELD, BROKE, UNKNOWN).as_json()
    assert (said["result"], said["exit_code"], said["since"], said["until"]) == (
        "violation", 1, "2026-11-23T12:00:00+00:00", "2026-11-24T12:00:00+00:00",
    )
    assert said["repos"] == [HOMELAB, MUSIC] and said["unread"] == []
    assert said["rules"][0] == {"rule": "merge-reviewed", "checked": True, "seen": 3, "passed": 3, "violations": [], "unknown": []}
    assert said["rules"][1]["violations"] == [{"subject": f"{HOMELAB}#101", "why": "no-done-when", "item": "asse0001"}]
    assert said["rules"][2]["unknown"] == [{"subject": "item0001", "why": "no-closer", "kind": "review"}]
    json.dumps(said)


def test_an_empty_window_is_a_pass_that_says_it_saw_nothing():
    said = invariants.check(invariants.Trail(items=[]), CFG, SINCE, UNTIL)
    assert said.exit_code == PASS and [(rule.rule, rule.checked, rule.seen) for rule in said.rules] == [
        ("merge-reviewed", True, 0), ("close-evidenced", True, 0), ("closer-held", True, 0),
    ]


def test_without_the_boards_items_no_rule_is_checked():
    # The merged PR would read as unreviewed: the review records are the board's.
    said = invariants.check(invariants.Trail(prs=(merged(),), unread=("board: down",)), CFG, SINCE, UNTIL)
    assert said.exit_code == UNCHECKED and all(not rule.checked and rule.seen == 0 for rule in said.rules)
    assert "event=rule rule=merge-reviewed checked=no seen=0 passed=0 violations=0 unknown=0" in said.lines()


# --- the read ---


class FakeBoard:
    def __init__(self, items=(), decisions=None, fails=False, refuses=False):
        self.items, self.decisions, self.fails, self.refuses = list(items), decisions or {}, fails, refuses
        self.calls = []

    async def __aenter__(self):
        if self.refuses:
            raise RuntimeError("401 Unauthorized")
        return self

    async def __aexit__(self, *exc):
        return None

    async def list_pipeline_items(self, closed_since=None):
        self.calls.append(("list_pipeline_items", closed_since))
        if self.fails:
            raise RuntimeError("board down")
        return self.items

    async def get_item(self, item_id):
        self.calls.append(("get_item", item_id))
        if item_id not in self.decisions:
            raise RuntimeError(f"no item {item_id}")
        return self.decisions[item_id]


class FakeMerged:
    """GitHub's merged PRs by repo: a list, a (list, complete) pair, or an error to raise."""

    def __init__(self, **by_repo):
        self.by_repo, self.calls = by_repo, []

    def merged(self, repo, since, until, issue_repo, reviewed_heads):
        self.calls.append((repo, since, until, issue_repo, dict(reviewed_heads)))
        answer = self.by_repo.get(repo.split("/")[1], [])
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, tuple) else (answer, True)


def read(github, board):
    return asyncio.run(invariants.read(CFG, github, board, SINCE, UNTIL))


def test_the_read_asks_the_board_from_the_lookback_and_each_repo_for_its_window():
    items = [reviewed_item("pass", head_sha=NEW_HEAD), closed_assess(not_planned="deci0001")]
    board, github = FakeBoard(items, {"deci0001": decision()}), FakeMerged(homelab=[merged()])
    trail = read(github, board)
    assert board.calls == [("list_pipeline_items", (SINCE - CFG.item_lookback).isoformat()), ("get_item", "deci0001")]
    # The heads the review items name go with the read: their patch IDs back a carried pass.
    assert github.calls == [(HOMELAB, SINCE, UNTIL, HOMELAB, {12: {NEW_HEAD}}), (MUSIC, SINCE, UNTIL, HOMELAB, {})]
    assert trail.prs == (merged(),) and trail.items == items and trail.decisions == {"deci0001": decision()}
    assert trail.unread == ()


def test_a_board_that_fails_is_unread_and_github_is_not_asked():
    github = FakeMerged(homelab=[merged()])
    trail = read(github, FakeBoard(fails=True))
    assert trail.items is None and trail.unread == ("board: RuntimeError: board down",) and github.calls == []


def test_a_repo_that_fails_or_is_cut_is_unread_and_the_rest_is_read():
    github = FakeMerged(homelab=GitHubError("HTTP 502"), **{"music-pipeline": ([merged(16, repo=MUSIC)], False)})
    trail = read(github, FakeBoard())
    assert trail.prs == (merged(16, repo=MUSIC),)
    assert trail.unread == (
        f"github {HOMELAB}: GitHubError: HTTP 502",
        f"github {MUSIC}: over {MERGED_PAGES * 50} PRs changed since the window began",
    )


def test_a_decision_the_board_refuses_is_unread_and_its_close_unknown():
    board = FakeBoard([closed_assess(not_planned="deci0001")])
    trail = read(FakeMerged(), board)
    assert trail.decisions == {} and trail.unread == ("board item deci0001: RuntimeError: no item deci0001",)
    said = invariants.check(trail, CFG, SINCE, UNTIL)
    assert found(said.rules[1]) == ([], [(f"{HOMELAB}#101", "decision-unread")])


# --- the command ---


def args(tmp_path, **said):
    return argparse.Namespace(**({"config": command.config_module.DEFAULT_PATH, "hours": 24.0, "report": tmp_path / "out" / "report.json"} | said))


@pytest.fixture(autouse=True)
def _no_state_of_the_box(tmp_path, monkeypatch):
    # The command reads the kept attestations in the state directory.
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


def ran(tmp_path, board, github, **said):
    return asyncio.run(command._invariants(args(tmp_path, **said), board=board, github=github, now=NOW))


def test_the_command_prints_the_lines_writes_the_report_and_exits_with_its_code(tmp_path, capsys):
    assessed = closed_assess(done_when=[row()]) | {"held_by": "run:assess-1", "closed_by": "run:assess-1"}
    items = [assessed, closed(closed_by=RUN, held_by=RUN, result={"verdict": "pass"})]
    github = FakeMerged(homelab=[merged(approved_by=("sometimeskind",))])
    repos = len(command.config_module.load().repos)  # the command reads the committed config
    assert ran(tmp_path, FakeBoard(items), github) == PASS
    assert capsys.readouterr().out.splitlines() == [
        "event=rule rule=merge-reviewed checked=yes seen=1 passed=1 violations=0 unknown=0",
        "event=rule rule=close-evidenced checked=yes seen=1 passed=1 violations=0 unknown=0",
        "event=rule rule=closer-held checked=yes seen=2 passed=2 violations=0 unknown=0",
        f"event=invariants result=pass since=2026-11-23T12:00:00+00:00 until=2026-11-24T12:00:00+00:00 repos={repos} unread=0",
    ]
    said = json.loads((tmp_path / "out" / "report.json").read_text())
    assert said["since"] == "2026-11-23T12:00:00+00:00" and said["until"] == "2026-11-24T12:00:00+00:00"
    # Every repo of factory.toml is asked, over the window.
    assert [call[0] for call in github.calls] == said["repos"] and len(said["repos"]) > 1
    assert {call[1:3] for call in github.calls} == {(SINCE, UNTIL)}


def test_the_command_exits_1_on_a_violation_and_3_on_what_it_could_not_check(tmp_path, capsys):
    held = closed(closed_by=RUN, held_by=RUN, result={"verdict": "pass"})
    # `held` is the review that passed #12: #40 has none.
    assert ran(tmp_path, FakeBoard([held]), FakeMerged(homelab=[merged(), merged(40)])) == VIOLATION
    assert capsys.readouterr().out.splitlines()[:2] == [
        f"event=invariant rule=merge-reviewed subject={HOMELAB}#40 why=no-review-record head={HEAD[:12]} author=sometimeskind status=none",
        "event=rule rule=merge-reviewed checked=yes seen=2 passed=1 violations=1 unknown=0",
    ]
    assert ran(tmp_path, FakeBoard([closed(held_by=RUN)]), FakeMerged()) == UNCHECKED
    assert "event=unchecked rule=closer-held subject=item0001 why=no-closer kind=review resolution=done" in capsys.readouterr().out
    assert ran(tmp_path, FakeBoard([held]), FakeMerged(homelab=GitHubError("HTTP 502"))) == UNCHECKED
    assert ran(tmp_path, FakeBoard([held]), FakeMerged()) == PASS


def test_a_merged_digest_pr_is_judged_by_what_the_tick_kept_of_its_image(tmp_path, capsys, monkeypatch):
    # homelab#3152: the tick saw it verify while it was open, and another PR is open since.
    digests = ["sha256:" + n * 64 for n in "123"]
    chain = Chain(images=(ChainImage("made-up", f"{HOMELAB}-made-up", "CI", workflow_file="ci.yml"),))
    cfg = dataclasses.replace(command.config_module.load(), chain=chain)
    monkeypatch.setattr(command.config_module, "load", lambda path: cfg)

    def bump(number, digest, state="merged"):
        found = merged(number, author=RENOVATE, digest_only=True, files=("kubernetes/mail/bridge.yaml",))
        return dataclasses.replace(found, state=state, image_pins=(("ghcr.io/sometimeskind/made-up:latest", digest),))

    def gh(args):
        return subprocess.CompletedProcess(args, 0 if digests[0] in args[2] else 1, "", "no")

    path = tmp_path / "state" / "factory" / attestations.STATE_FILE
    attestations.read([bump(12, digests[0], "open"), bump(13, digests[1], "open")], cfg, path, NOW, run=gh)
    attestations.read([bump(14, digests[2], "open")], cfg, path, NOW, run=gh)
    github = FakeMerged(homelab=[bump(12, digests[0]), bump(13, digests[1])])
    assert ran(tmp_path, FakeBoard(), github) == UNCHECKED
    out = capsys.readouterr().out
    assert "event=rule rule=merge-reviewed checked=yes seen=2 passed=1 violations=0 unknown=1" in out
    assert f"event=unchecked rule=merge-reviewed subject={HOMELAB}#13 why=unverified-image" in out


@pytest.mark.parametrize("board", [FakeBoard(fails=True), FakeBoard(refuses=True)], ids=["a-failed-read", "a-refused-connection"])
def test_a_board_that_does_not_answer_is_exit_3_with_no_rule_checked(tmp_path, capsys, board):
    github = FakeMerged(homelab=[merged()])
    assert ran(tmp_path, board, github) == UNCHECKED
    out = capsys.readouterr().out
    assert "event=unread source=board:_RuntimeError:" in out and "checked=yes" not in out and "event=invariant " not in out
    assert json.loads((tmp_path / "out" / "report.json").read_text())["result"] == "unchecked"


def test_the_window_is_the_hours_before_now(tmp_path):
    board = FakeBoard()
    assert ran(tmp_path, board, FakeMerged(), hours=2.0) == PASS
    assert board.calls == [("list_pipeline_items", (NOW - timedelta(hours=2) - command.config_module.load().item_lookback).isoformat())]
    assert json.loads((tmp_path / "out" / "report.json").read_text())["since"] == "2026-11-24T10:00:00+00:00"


def test_a_command_that_fails_exits_3_not_1(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["factory", "invariants", "--config", str(tmp_path / "no-such.toml")])
    assert command.main() == UNCHECKED
    assert capsys.readouterr().out.startswith("event=failed error=")
    # The tick's own failure is still 1.
    monkeypatch.setattr(sys, "argv", ["factory", "tick", "--config", str(tmp_path / "no-such.toml")])
    assert command.main() == 1


# --- what stands behind a head (verdicts.behind) ---


@pytest.mark.parametrize(
    ("found_pr", "items", "expected"),
    [
        (pr(), [reviewed_item("pass")], "review"),
        (pr(head_sha=NEW_HEAD, patch_ids={HEAD: "same", NEW_HEAD: "same"}), [reviewed_item("pass")], "carried"),
        (pr(approved_by=("sometimeskind",)), [reviewed_item("block")], "mechanical"),
        (pr(head_sha=NEW_HEAD, patch_ids={NEW_HEAD: "same"}, patch_ids_unread=True), [reviewed_item("pass")], verdicts.UNREAD),
        (pr(head_sha=NEW_HEAD, patch_ids_unread=True), [reviewed_item("pass")], None),
        (pr(), [reviewed_item("block")], None),
        (pr(), [], None),
    ],
    ids=["review", "carried", "approved-over-a-block", "unread", "own-id-missing", "blocked", "nothing"],
)
def test_what_stands_behind_a_head(found_pr, items, expected):
    assert verdicts.behind(found_pr, items, CFG) == expected


# --- GitHub's merged PRs ---


def node(number=12, merged_at=NOW - timedelta(hours=1), updated_at=None, **fields):
    """A merged PR as the merged-PRs query answers it: the fixture's PR, merged on `trunk`."""
    base = json.loads(FIXTURE)["data"]["repository"]["openPrs"]["nodes"][0]
    stamp = merged_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    updated = stamp if updated_at is None else updated_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    merge = {"state": "MERGED", "mergedAt": stamp, "closedAt": stamp, "updatedAt": updated, "mergeCommit": {"oid": MERGE}}
    return {**base, "number": number, "baseRefName": "trunk", **merge, **fields}


def page(*nodes, more=False):
    pulls = {"pageInfo": {"hasNextPage": more, "endCursor": "cursor-1" if more else None}, "nodes": list(nodes)}
    return json.dumps({"data": {"rateLimit": {"cost": 2, "remaining": 4990}, "repository": {"pullRequests": pulls}}})


def bot(**fields):
    files = {"totalCount": 1, "nodes": [{"path": "kubernetes/mail/bridge.yaml", "changeType": "MODIFIED"}]}
    return node(author={"__typename": "Bot", "login": "renovate"}, headRefName="renovate/image-digests", files=files, **fields)


def read_merged(tmp_path, gh, heads=None):
    reader = GitHub(tmp_path / "cache.json", gh)
    return reader, *reader.merged(HOMELAB, SINCE, UNTIL, HOMELAB, heads or {})


def test_the_merged_prs_of_the_window_are_read_at_the_head_they_merged_with(tmp_path):
    gh = FakeGh(page(
        node(14, latestOpinionatedReviews={"nodes": [review()]}),
        node(13, merged_at=SINCE - timedelta(hours=1), updated_at=NOW - timedelta(hours=2)),
        node(12, merged_at=SINCE - timedelta(days=2)),
    ))
    gh.compare[HEAD] = compared(CHANGE)
    reader, prs, complete = read_merged(tmp_path, gh)
    assert complete and [(found.number, found.state, found.head_sha, found.merge_sha) for found in prs] == [(14, "merged", HEAD, MERGE)]
    assert prs[0].approved_by == {"sometimeskind"} and prs[0].merged_at == NOW - timedelta(hours=1)
    assert dict(prs[0].patch_ids) == {HEAD: patch_id(CHANGE)} and dict(prs[0].patch_bases) == {HEAD: "trunk"}
    (query,) = gh.graphql_calls()
    assert query[3] == f"query={MERGED_QUERY}{PR_FRAGMENTS}" and "states: MERGED" in query[3] and "cursor" not in " ".join(query[4:])
    assert reader.graphql_calls == 1 and reader.graphql_cost == 2
    # Nothing is kept: no cache file is written.
    assert not (tmp_path / "cache.json").exists()


def test_pages_are_read_until_one_ends_before_the_window(tmp_path):
    gh = FakeGh(page(node(14), more=True))
    gh.graphql.append(page(node(13), node(11, merged_at=SINCE - timedelta(days=1)), more=True))
    gh.compare[HEAD] = compared(CHANGE)
    _, prs, complete = read_merged(tmp_path, gh)
    assert complete and [found.number for found in prs] == [14, 13]
    first, second = gh.graphql_calls()
    assert "cursor=cursor-1" not in first and second[-2:] == ["-f", "cursor=cursor-1"]


def test_more_merges_than_the_pages_hold_is_said(tmp_path):
    gh = FakeGh(page(node(14), more=True))
    gh.compare[HEAD] = compared(CHANGE)
    _, prs, complete = read_merged(tmp_path, gh)
    assert not complete and len(gh.graphql_calls()) == MERGED_PAGES and len(prs) == MERGED_PAGES


def test_a_page_github_refuses_raises(tmp_path):
    gh = FakeGh(page(node(14)))
    gh.fail = "gh: HTTP 502"
    with pytest.raises(GitHubError, match="HTTP 502"):
        read_merged(tmp_path, gh)
    with pytest.raises(GitHubError, match="made up"):
        read_merged(tmp_path, FakeGh(json.dumps({"errors": [{"message": "made up"}]})))


def test_the_heads_the_review_items_name_have_their_patch_ids_read(tmp_path):
    gh = FakeGh(page(node(14)))
    gh.compare[HEAD], gh.compare[NEW_HEAD] = compared(CHANGE), compared(CHANGE)
    _, (found,), _ = read_merged(tmp_path, gh, {14: {NEW_HEAD}})
    assert dict(found.patch_ids) == {HEAD: patch_id(CHANGE), NEW_HEAD: patch_id(CHANGE)} and not found.patch_ids_unread
    # A reviewed head GitHub does not give: the carry can't be judged.
    del gh.compare[NEW_HEAD]
    _, (found,), _ = read_merged(tmp_path, gh, {14: {NEW_HEAD}})
    assert found.patch_ids_unread and dict(found.patch_ids) == {HEAD: patch_id(CHANGE)}


def test_a_merged_dependency_prs_digest_rule_reads_the_push_from_the_branchs_history(tmp_path):
    # The branch is gone, or the bot's next PR uses it: the newest change is not the head's push.
    gh = FakeGh(page(bot()))
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    gh.activity = [*pushed(after=NEW_HEAD), *pushed(after="0" * 40, kind="branch_deletion", login="sometimeskind-pilot[bot]"), *pushed(after=HEAD)]
    _, (found,), _ = read_merged(tmp_path, gh)
    assert found.digest_only and not found.head_unsettled and found.author == "app/renovate"
    assert any("/activity?" in call[1] and call[1].endswith("per_page=100") for call in gh.calls)
    # Someone else's push made the head: not digest-only, and judged.
    gh.activity = [*pushed(after=HEAD, login="someone-else")]
    _, (found,), _ = read_merged(tmp_path, gh)
    assert not found.digest_only and not found.head_unsettled


@pytest.mark.parametrize("gone", ["push-not-listed", "no-activity", "activity-fails", "compare-fails"])
def test_a_digest_rule_that_got_no_answer_is_unsettled_not_judged_false(tmp_path, gone):
    gh = FakeGh(page(bot()))
    gh.compare[HEAD] = compared([DIGEST_SWAP])
    gh.activity = {"push-not-listed": pushed(after=NEW_HEAD), "no-activity": [], "activity-fails": None}.get(gone, pushed())
    if gone == "compare-fails":
        del gh.compare[HEAD]
    _, (found,), _ = read_merged(tmp_path, gh)
    assert found.head_unsettled and not found.digest_only
    assert found.patch_ids_unread is (gone == "compare-fails")


def test_a_merged_dependency_pr_that_is_not_digest_only_is_judged(tmp_path):
    gh = FakeGh(page(bot()))
    gh.compare[HEAD] = compared(CHANGE)
    _, (found,), _ = read_merged(tmp_path, gh)
    assert not found.digest_only and not found.head_unsettled


def test_a_merged_docs_index_pr_over_a_hundred_files_holds_by_its_full_list(tmp_path):
    # homelab#4874: the verdict writer's success rested on every file, so the checker reads them too.
    files = index_files(110)
    _, prs, _ = read_merged(tmp_path, PagedGh(page(node(**index_node(files))), files))
    checked = merges(prs)
    assert found(checked) == ([], []) and checked.passed == 1
    # A list GitHub did not give leaves the merge unjudged.
    _, prs, _ = read_merged(tmp_path, PagedGh(page(node(**index_node(files))), files, lambda number, pull: None))
    assert found(merges(prs)) == ([], [(f"{HOMELAB}#12", "files-unread")])
    files = index_files(110, {"path": "scripts/a.sh", "changeType": "MODIFIED"})
    _, prs, _ = read_merged(tmp_path, PagedGh(page(node(**index_node(files))), files))
    assert found(merges(prs)) == ([(f"{HOMELAB}#12", "no-review-record")], [])


def test_an_open_prs_push_is_still_the_branchs_newest_change_only(tmp_path):
    # `merged` changes nothing for the tick's read: an older push to the head does not count.
    gh = FakeGh()
    reader = GitHub(tmp_path / "cache.json", gh)
    gh.activity = [*pushed(after=NEW_HEAD), *pushed(after=HEAD)]
    assert reader._pushed_by(HOMELAB, "renovate/image-digests", HEAD) == "<overtaken>"
    assert reader._pushed_by(HOMELAB, "renovate/image-digests", HEAD, merged=True) == "renovate[bot]"
    assert gh.calls[0][1].endswith("per_page=1") and gh.calls[1][1].endswith("per_page=100")

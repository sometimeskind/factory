"""The decisions the reconciler takes back (homelab#4432): each one it wrote for the operator,
who holds it, is superseded once the fact it asked about goes away, with a cause the board
accepts for its key. One case for each pair of key and cause in the board's table."""

import asyncio
import dataclasses
from datetime import timedelta

import pytest
import test_factory_attestations as images
import test_factory_dependency_items as bumps
import test_factory_pull_requests as pulls
import test_factory_reconciler as issues
from helpers_factory import (
    APP,
    HEAD,
    HOMELAB,
    MERGE,
    NEW_HEAD,
    NOW,
    SUPERSEDE_CAUSES,
    FakeBoard,
    issue,
    merged,
    pr,
    pr_item,
)

from factory.orchestrator import chain, pull_requests, reconciler

APPROVED = ("sometimeskind",)
GONE = {"state": "closed", "closed_at": NOW - timedelta(hours=1)}
MERGED = {"state": "merged", "merged_at": NOW - timedelta(hours=1), "closed_at": NOW - timedelta(hours=1), "merge_sha": MERGE}


def on_pr(found, cfg=pulls.CFG, *others, links=None):
    """The pass over this PR (and `others`), given the items on the board."""

    def decided(items):
        return pull_requests.decide([found, *others], items, pulls.OWNERS, cfg, now=NOW, links=links)

    return decided


def on_issue(found, *assessments):
    def decided(items):
        return reconciler.decide([found], items, list(assessments), issues.CFG, NOW)

    return decided


def carried():
    late = pulls.satellite(merged_at=NOW - timedelta(hours=5))
    links = chain.Links(carriers={pulls.SOURCE: ((HOMELAB, 30),)}, builds={})
    return on_pr(late, pulls.CHAINED, pulls.digest_pr(state="open"), links=links)


BLOCK = f"dependency-block:homelab:12:{HEAD[:12]}"
REVERTED = "reverted-version:homelab:12:1762"
STUCK = f"orphaned-pr-limit:homelab:12:{HEAD[:12]}"
ONE = issue()
# (the decision's key, the cause it is closed with, the pass in which its fact is gone).
CASES = [
    (BLOCK, "head-moved", on_pr(bumps.bump(head_sha=NEW_HEAD), bumps.CFG)),
    (BLOCK, "approved", on_pr(bumps.bump(approved_by=APPROVED), bumps.CFG)),
    (BLOCK, "merged", on_pr(bumps.bump(**MERGED), bumps.CFG)),
    (BLOCK, "closed", on_pr(bumps.bump(**GONE), bumps.CFG)),
    ("continuation-limit:homelab:12", "merged", on_pr(merged(author=APP))),
    ("continuation-limit:homelab:12", "closed", on_pr(pulls.loop_pr(**GONE))),
    ("fixable-limit:homelab:12", "merged", on_pr(merged(author=APP))),
    ("fixable-limit:homelab:12", "closed", on_pr(pulls.loop_pr(**GONE))),
    ("closed-unmerged:homelab:12", "reopened", on_pr(pr(checks="pending"))),
    ("closed-unmerged:homelab:12", "merged", on_pr(merged())),
    (REVERTED, "approved", on_pr(pulls.bot_pr(reverted_by=1762, approved_by=APPROVED))),
    (REVERTED, "merged", on_pr(pulls.bot_pr(reverted_by=1762, **MERGED))),
    (REVERTED, "closed", on_pr(pulls.bot_pr(reverted_by=1762, **GONE))),
    (images.KEY, "head-moved", on_pr(images.bump(images.MEALS, head_sha=NEW_HEAD), images.CFG)),
    (images.KEY, "approved", on_pr(images.bump(images.MEALS, approved_by=APPROVED), images.CFG)),
    (images.KEY, "verified", on_pr(dataclasses.replace(images.bump(images.MEALS), attested=frozenset({f"meals-mcp@{images.D1}"})), images.CFG)),
    (images.KEY, "merged", on_pr(images.bump(images.MEALS, **MERGED), images.CFG)),
    (images.KEY, "closed", on_pr(images.bump(images.MEALS, **GONE), images.CFG)),
    ("chain-build:music-pipeline:7", "carried", carried()),
    ("chain-digest:music-pipeline:7", "carried", carried()),
    (STUCK, "head-moved", on_pr(pulls.loop_pr(head_sha=NEW_HEAD))),
    (STUCK, "merged", on_pr(merged(author=APP))),
    (STUCK, "closed", on_pr(pulls.loop_pr(**GONE))),
    ("orphaned-limit:homelab:101", "closed", on_issue(issue(is_open=False, closed_at=NOW - timedelta(hours=1)))),
    ("orphaned-limit:homelab:101", "assessed", on_issue(ONE, issues.assessed(ONE, closed_at=NOW - timedelta(hours=1)))),
]
EACH = pytest.mark.parametrize(("key", "cause", "decided"), CASES, ids=[f"{key.split(':')[0]}-{cause}" for key, cause, _ in CASES])


def asked(key, **changes):
    """The decision as the board lists it: the reconciler wrote it, the operator holds it."""
    item = pulls.decision_item(key)
    assert (item["created_by"], item["held_by"]) == (reconciler.RECONCILER, "human:tom")
    return item | changes


def closes(decided, item):
    """The pass's closes of this item, whatever else it does."""
    return [action for action in decided([item]) if action.item_id == item["id"]]


@EACH
def test_a_decision_the_operator_holds_is_superseded_with_a_cause_the_board_accepts(key, cause, decided):
    found = closes(decided, asked(key))
    assert [(action.kind, action.why) for action in found] == [("supersede", (cause,))]
    (causes,) = [causes for pattern, causes in SUPERSEDE_CAUSES if pattern.fullmatch(key)]
    assert found[0].why[0] in causes
    # As superseded, never as done: the reconciler answers nothing for the operator.
    board = FakeBoard()
    assert asyncio.run(reconciler.apply(found, board, write=True)) == (1, [])
    assert board.closes == [("dec00001", cause, True)]


@EACH
def test_a_decision_a_run_holds_is_left_alone(key, cause, decided):
    assert closes(decided, asked(key, held_by="run:review-1")) == []


@EACH
def test_a_decision_someone_else_wrote_is_left_alone(key, cause, decided):
    assert closes(decided, asked(key, created_by="human:tom")) == []


@EACH
def test_a_decision_the_operator_answered_keeps_its_answer(key, cause, decided):
    assert closes(decided, pulls.decision_item(key, is_open=False)) == []


def test_every_pair_the_board_accepts_has_its_case():
    table = {(pattern.pattern.split(":")[0], cause) for pattern, causes in SUPERSEDE_CAUSES for cause in causes}
    assert {(key.split(":")[0], cause) for key, cause, _ in CASES} == table and len(CASES) == len(table)


def test_a_decision_stays_while_its_fact_holds():
    limits = ("continuation-limit:homelab:12", "fixable-limit:homelab:12")
    still = [
        (BLOCK, on_pr(bumps.bump(verdict="failure"), bumps.CFG)),
        *((key, on_pr(pulls.loop_pr(checks="pending"))) for key in limits),
        ("closed-unmerged:homelab:12", on_pr(pr(**GONE))),
        (REVERTED, on_pr(pulls.bot_pr(reverted_by=1762))),
        (images.KEY, on_pr(images.bump(images.MEALS), images.CFG)),
        ("chain-digest:music-pipeline:7", on_pr(pulls.satellite(), pulls.CHAINED)),
        ("orphaned-limit:homelab:101", on_issue(ONE)),
    ]
    assert [key for key, decided in still if closes(decided, asked(key))] == []


def test_a_decision_goes_beside_the_merges_deploy_check():
    # The close comes first: what the merge writes follows it.
    decided = on_pr(merged(author=APP, files=("kubernetes/made-up/app.yaml",)))
    found = decided([asked("continuation-limit:homelab:12"), pr_item("review", item_id="rev00001")])
    assert [action.kind for action in found] == ["supersede", "supersede", "deploy-check"]

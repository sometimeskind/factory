"""The reconciler's PR rules, one test per rule, against fixture PRs and board items."""

import asyncio
import dataclasses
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
    FakeBoard,
    assess_item,
    config,
    merged,
    merging,
    pr,
    pr_assess_item,
    pr_item,
    reviewed_item,
    work_item,
)

from factory.orchestrator import chain, github, pull_requests, verdicts
from factory.orchestrator.config import Chain, ChainImage, Repo, load
from factory.orchestrator.github import BUILD_FAILED, BUILDING, BUILT, NO_BUILD
from factory.orchestrator.pull_requests import (
    answered_decision,
    decide,
    decisions_to_read,
    merge_block,
    request_reviews,
)
from factory.orchestrator.reconciler import RECONCILER

CFG = config()
OWNERS = {HOMELAB: "/kubernetes/apps/ @sometimeskind\n/talos/ @sometimeskind\n", MUSIC: ""}
OWNED = ("kubernetes/apps/made-up.yaml", "docs/a-note.md")
SESSION = "human:tom"
RUN = "run:review-1"


def what(prs, items=(), cfg=CFG):
    """(kind, PR number, why) of each action, in order."""
    return [(action.kind, action.number, action.why) for action in decide(list(prs), list(items), OWNERS, cfg)]


def kinds(prs, items=(), cfg=CFG):
    return [kind for kind, _, _ in what(prs, items, cfg)]


def one(prs, items=(), cfg=CFG):
    (action,) = decide(list(prs), list(items), OWNERS, cfg)
    return action


def loop_pr(**kw):
    """The factory's own PR: on fix/loop-<N>, by the App."""
    return pr(author=APP, head_ref="fix/loop-101", **kw)


def reviewed(**kw):
    """A closed review item for the head, so a test about another rule sees no review write."""
    return pr_item("review", item_id="rev00000", is_open=False, **kw)


# --- authors ---


def test_a_dependency_bots_pr_gets_nothing():
    assert what([pr(author="app/dependabot", files=OWNED)]) == []


def test_a_dependency_bots_merged_or_closed_pr_gets_nothing():
    bot = "app/dependabot"
    assert what([merged(author=bot), pr(13, author=bot, state="closed", closed_at=NOW)]) == []


def test_a_dependency_bots_pr_keeps_its_items():
    # Nothing in build step 3, so not a close either.
    assert what([pr(author="app/dependabot", head_sha=NEW_HEAD)], [pr_item("review")]) == []


def test_a_ready_pr_from_a_fork_gets_nothing():
    # homelab#3940: a fork's PR gets no item and no run, a decision included.
    assert what([pr(from_fork=True, files=OWNED)]) == []


def test_a_ready_pr_by_an_untrusted_author_gets_nothing():
    for author in ("someone-else", "app/made-up-bot", ""):
        assert what([pr(author=author, files=OWNED)]) == []


def test_an_untrusted_authors_failing_pr_on_the_factorys_branch_gets_no_continuation():
    untrusted = pr(author="app/made-up-bot", head_ref="fix/loop-101", checks="failed", conflicting=True)
    assert what([untrusted]) == []


def test_an_untrusted_authors_draft_gets_nothing():
    assert what([pr(author="someone-else", is_draft=True)]) == []
    assert what([pr(from_fork=True, is_draft=True)]) == []


def test_the_apps_pr_is_trusted():
    assert kinds([pr(author=APP)]) == ["review"]


# --- review ---


def test_a_ready_pr_with_green_checks_gets_a_review_item():
    action = one([pr()])
    assert (action.kind, action.repo, action.number, action.why) == ("review", HOMELAB, 12, ("ready-and-green",))
    assert (action.subject, action.head, action.not_before, action.closed_as) == ("pr", HEAD, None, None)
    assert action.item == {"kind": "review", "repo": HOMELAB, "number": 12, "head_sha": HEAD}


def test_a_satellites_pr_gets_a_review_item_too():
    action = one([pr(repo=MUSIC)])
    assert action.item == {"kind": "review", "repo": MUSIC, "number": 12, "head_sha": HEAD}


def test_a_handoff_pr_gets_no_review_item():
    # Its mechanical verdict stands in for a review (#3469).
    docs = pr(author=HANDOFF, head_ref="docs/agent-20261130T141204Z", files=("work/3001-backlog-loop.md",))
    assert kinds([docs]) == []


def test_a_handoff_pr_that_touches_more_gets_a_review_item():
    docs = pr(author=HANDOFF, head_ref="docs/agent-20261130T141204Z", files=("work/3001-backlog-loop.md", "docs/_agent/README.md"))
    assert kinds([docs]) == ["review"]


def test_a_handoff_shaped_pr_from_the_pilot_app_gets_a_review_item():
    # Every factory run pushes as the pilot App: only the handoff App's author is trusted.
    docs = pr(author=APP, head_ref="docs/agent-20261130T141204Z", files=("work/3001-backlog-loop.md",))
    assert kinds([docs]) == ["review"]


def test_a_draft_gets_nothing():
    assert what([pr(is_draft=True, files=OWNED)]) == []


def test_pending_checks_get_nothing():
    assert what([pr(checks="pending", files=OWNED)]) == []


def test_failed_checks_get_no_review():
    assert what([pr(checks="failed", files=OWNED)]) == []


def test_a_head_without_checks_is_not_green():
    assert what([pr(checks="none", files=OWNED)]) == []


def test_a_conflicting_pr_that_is_not_the_factorys_gets_no_continuation():
    assert what([pr(conflicting=True, checks="failed")]) == []


def test_a_conflicting_head_gets_no_review():
    assert what([pr(conflicting=True)]) == []


def test_a_conflict_leaves_the_open_review_alone():
    assert what([pr(conflicting=True)], [pr_item("review", 12)]) == []


def test_a_pr_the_operator_approved_gets_no_review():
    assert what([pr(approved_by=["sometimeskind"], files=OWNED)]) == []


def test_someone_elses_approval_is_not_the_operators():
    assert kinds([pr(approved_by=["someone-else"])]) == ["review"]


def test_a_review_is_written_once_while_its_item_is_open():
    assert what([pr()], [pr_item("review")]) == []


def test_a_review_is_written_once_while_a_run_holds_its_item():
    assert what([pr()], [pr_item("review", held_by=RUN)]) == []


def test_a_review_is_written_once_per_head_after_its_item_closed():
    for resolution in ("done", "rejected"):
        assert what([pr()], [pr_item("review", is_open=False, resolution=resolution)]) == []


def test_a_new_head_gets_a_new_review():
    old = pr_item("review", is_open=False)
    assert what([pr(head_sha=NEW_HEAD)], [old]) == [("review", 12, ("ready-and-green",))]


def test_a_superseded_review_does_not_block_a_rewrite():
    # Superseded when the checks failed; a re-run made the same head green again.
    gone = pr_item("review", is_open=False, resolution="superseded")
    assert what([pr()], [gone]) == [("review", 12, ("ready-and-green",))]


def test_another_prs_review_item_is_not_this_prs():
    assert what([pr(12)], [pr_item("review", 13), pr_item("review", 12, repo=MUSIC)]) == [("review", 12, ("ready-and-green",))]


def test_a_moved_head_supersedes_the_review_and_writes_the_new_one_after_it():
    actions = decide([pr(head_sha=NEW_HEAD)], [pr_item("review", item_id="rev00001")], OWNERS, CFG)
    assert [(a.kind, a.why, a.item_id) for a in actions] == [("supersede", ("head-moved",), "rev00001"), ("review", ("ready-and-green",), None)]
    assert actions[1].item["head_sha"] == NEW_HEAD and all(a.head == NEW_HEAD and a.subject == "pr" for a in actions)


def test_a_moved_head_with_pending_checks_only_supersedes_the_review():
    assert what([pr(head_sha=NEW_HEAD, checks="pending")], [pr_item("review")]) == [("supersede", 12, ("head-moved",))]


def test_failed_checks_supersede_the_review():
    assert what([pr(checks="failed")], [pr_item("review")]) == [("supersede", 12, ("checks-failed",))]


def test_pending_checks_leave_the_open_review_alone():
    assert what([pr(checks="pending")], [pr_item("review")]) == []


def test_going_back_to_draft_supersedes_the_review():
    assert what([pr(is_draft=True)], [pr_item("review")]) == [("supersede", 12, ("not-ready",))]


def test_the_operators_approval_supersedes_the_review():
    assert what([pr(approved_by=["sometimeskind"])], [pr_item("review")]) == [("supersede", 12, ("approved",))]


def test_a_merge_supersedes_the_review():
    actions = what([merged()], [pr_item("review"), pr_item("deploy-check", item_id="dep00001")])
    assert actions == [("supersede", 12, ("merged",))]


def test_a_close_supersedes_the_review():
    gone = pr(state="closed", closed_at=NOW, author="someone-else")
    assert what([gone], [pr_item("review")]) == [("supersede", 12, ("closed",))]


def test_a_review_a_run_holds_is_never_closed():
    held = pr_item("review", held_by=RUN)
    for now in (pr(head_sha=NEW_HEAD), pr(checks="failed"), pr(is_draft=True), pr(approved_by=["sometimeskind"])):
        assert what([now], [held]) == []
    assert what([pr(state="closed", closed_at=NOW, author="someone-else")], [held]) == []
    assert kinds([merged()], [held]) == ["deploy-check"]


# --- review: an answered escalate decision (#3746) ---

DECISION = "dec00001"


def escalated(head_sha=HEAD, decision=DECISION):
    """The review the board closed on the head: an `escalate` block that wrote `decision`."""
    item = pr_item("review", item_id="rev00007", is_open=False, head_sha=head_sha)
    item["result"] = {"verdict": "block", "block": "escalate", "summary": "Which of two readings?", "comment": 4242, "decision": decision}
    return item


def decision(resolution="answered", item_id=DECISION):
    """The decision as `get_item` answers it: closed with `resolution`, or open (None)."""
    item = {"id": item_id, "kind": "decision", "assignee": "operator", "held_by": "human:tom", "open": resolution is None,
            "fields": {"kind": "decision", "summary": "Which of two readings?", "options": ["As built", "As the issue words it"]}}
    if resolution is not None:
        item |= {"closed_at": NOW.isoformat(), "resolution": resolution, "result": {"option": "As built"}}
    return item


def answering(prs, items, answered, cfg=CFG):
    return [(a.kind, a.number, a.why) for a in decide(list(prs), list(items), OWNERS, cfg, answered=answered)]


def test_an_answered_escalate_decision_has_the_same_head_reviewed_again():
    actions = decide([pr()], [escalated()], OWNERS, CFG, answered={DECISION: decision()})
    assert [(a.kind, a.why, a.head) for a in actions] == [("review", ("decision-answered",), HEAD)]
    assert actions[0].item == {"kind": "review", "repo": HOMELAB, "number": 12, "head_sha": HEAD}


def test_a_decision_still_open_gets_no_review():
    assert answering([pr()], [escalated()], {}) == []
    assert answering([pr()], [escalated()], {DECISION: decision(None)}) == []


@pytest.mark.parametrize("resolution", ["rejected", "replied", "superseded", "done"])
def test_a_decision_closed_without_an_answer_gets_no_review(resolution):
    assert answering([pr()], [escalated()], {DECISION: decision(resolution)}) == []


def test_a_moved_head_gets_the_ordinary_review_only():
    moved = pr(head_sha=NEW_HEAD)
    assert answering([moved], [escalated()], {DECISION: decision()}) == [("review", 12, ("ready-and-green",))]


def test_the_answered_review_is_written_once_while_its_item_is_open():
    again = pr_item("review", item_id="rev00008")
    assert answering([pr()], [escalated(), again], {DECISION: decision()}) == []
    held = pr_item("review", item_id="rev00008", held_by=RUN)
    assert answering([pr()], [escalated(), held], {DECISION: decision()}) == []


def test_the_review_that_closed_after_the_answer_settles_the_head():
    after = reviewed_item("pass", item_id="rev00008", closed_at=NOW - timedelta(minutes=5))
    assert answering([pr()], [escalated(), after], {DECISION: decision()}) == []


def test_another_answered_decision_is_not_this_heads():
    assert answering([pr()], [escalated()], {"dec00002": decision(item_id="dec00002")}) == []


def test_a_fixable_block_is_not_reviewed_again_on_a_decision():
    blocked = escalated()
    blocked["result"]["block"] = "fixable"
    assert answering([pr()], [blocked], {DECISION: decision()}) == []


@pytest.mark.parametrize(
    "now",
    [pr(checks="failed"), pr(checks="pending"), pr(is_draft=True), pr(conflicting=True), pr(approved_by=["sometimeskind"])],
    ids=["failed", "pending", "draft", "conflict", "approved"],
)
def test_an_answered_decision_waits_for_a_head_a_review_could_run_on(now):
    assert "review" not in [kind for kind, _, _ in answering([now], [escalated()], {DECISION: decision()})]


def test_the_decisions_to_read_are_the_closed_ones_on_heads_waiting_for_them():
    waiting = [escalated()]
    assert decisions_to_read([pr()], waiting, [], CFG) == [DECISION]
    # Still in the operator's open items: not answered yet, so not read.
    assert decisions_to_read([pr()], waiting, [decision(None)], CFG) == []
    # A head that moved, a review open on the head, a head no review could run on: none.
    assert decisions_to_read([pr(head_sha=NEW_HEAD)], waiting, [], CFG) == []
    assert decisions_to_read([pr()], [*waiting, pr_item("review", item_id="rev00008")], [], CFG) == []
    assert decisions_to_read([pr(checks="pending")], waiting, [], CFG) == []
    assert decisions_to_read([pr(approved_by=["sometimeskind"])], waiting, [], CFG) == []
    assert decisions_to_read([merged()], waiting, [], CFG) == []


# --- the answered decision in the review run's kit (#3746) ---


def queued_review(head_sha=HEAD):
    """The review item the dispatcher starts, as list_claimable lists it."""
    return {**pr_item("review", item_id="rev00008", head_sha=head_sha), "urgent": False}


def kit_decision(items, item, decisions):
    board = FakeBoard(items=decisions)
    return asyncio.run(answered_decision(board, items, item)), board.item_reads


def test_a_review_after_an_answer_gets_the_decision_as_the_operator_answered_it():
    found, reads = kit_decision([escalated(), queued_review()], queued_review(), {DECISION: decision()})
    assert reads == [DECISION]
    assert found == {
        "id": DECISION,
        "summary": "Which of two readings?",
        "options": ["As built", "As the issue words it"],
        "resolution": "answered",
        "closed_at": NOW.isoformat(),
        "result": {"option": "As built"},
    }


def test_the_decisions_replies_come_with_it():
    replied = {**decision(), "replies": [{"by": "human:tom", "text": "Keep the default."}]}
    found, _ = kit_decision([escalated()], queued_review(), {DECISION: replied})
    assert found["replies"] == [{"by": "human:tom", "text": "Keep the default."}]


def test_a_review_with_no_escalate_block_on_its_head_reads_nothing():
    assert kit_decision([], queued_review(), {DECISION: decision()}) == (None, [])
    # The escalate block was on another head: this review is the new head's own.
    assert kit_decision([escalated()], queued_review(NEW_HEAD), {DECISION: decision()}) == (None, [])
    blocked = escalated()
    blocked["result"]["block"] = "fixable"
    assert kit_decision([blocked], queued_review(), {DECISION: decision()}) == (None, [])


@pytest.mark.parametrize("resolution", [None, "rejected", "replied"])
def test_a_decision_not_answered_is_not_in_the_kit(resolution):
    found, reads = kit_decision([escalated()], queued_review(), {DECISION: decision(resolution)})
    assert found is None and reads == [DECISION]


def test_a_decision_that_can_t_be_read_is_an_error():
    with pytest.raises(RuntimeError, match=DECISION):
        kit_decision([escalated()], queued_review(), {})


# --- work: the continuation item ---


def test_the_factorys_conflicting_pr_gets_a_continuation():
    action = one([loop_pr(conflicting=True, checks="pending")])
    assert (action.kind, action.why, action.subject, action.head) == ("work", ("conflict",), "pr", HEAD)
    assert action.item == {"kind": "work", "repo": HOMELAB, "number": 12, "head_sha": HEAD, "cause": "conflict"}


def test_the_factorys_pr_with_a_failed_check_gets_a_continuation():
    action = one([loop_pr(checks="failed")])
    assert (action.kind, action.why) == ("work", ("failed-check",))
    assert action.item == {"kind": "work", "repo": HOMELAB, "number": 12, "head_sha": HEAD, "cause": "failed-check"}


def test_the_factorys_healthy_pr_gets_no_continuation():
    assert kinds([loop_pr()]) == ["review"]
    assert what([loop_pr(checks="pending")]) == []


def test_a_continuation_only_on_the_factorys_branch():
    for branch in ("feat/101-a-change", "fix/loop-101-again", "fix/loop-", "my/fix/loop-101", "fix/101-a-bug"):
        assert what([pr(author=APP, head_ref=branch, checks="failed", conflicting=True)]) == []


def test_a_continuation_only_for_the_app():
    assert what([pr(author="sometimeskind", head_ref="fix/loop-101", checks="failed", conflicting=True)]) == []


def test_a_draft_gets_no_continuation():
    assert what([loop_pr(is_draft=True, checks="failed", conflicting=True)]) == []


def test_a_continuation_is_written_once_while_its_item_is_open():
    assert what([loop_pr(checks="failed")], [pr_item("work", cause="failed-check")]) == []


def test_a_continuation_is_written_once_while_a_run_holds_its_item():
    assert what([loop_pr(checks="failed")], [pr_item("work", cause="failed-check", held_by="run:work-1")]) == []


def test_a_continuation_is_written_once_per_head_and_cause_after_its_item_closed():
    done = pr_item("work", cause="failed-check", is_open=False)
    assert what([loop_pr(checks="failed")], [done]) == []


def test_another_cause_on_the_same_head_gets_its_own_continuation():
    done = pr_item("work", cause="failed-check", is_open=False)
    assert what([loop_pr(conflicting=True, checks="pending")], [done]) == [("work", 12, ("conflict",))]


def test_the_same_cause_on_a_new_head_gets_its_own_continuation():
    done = pr_item("work", cause="failed-check", is_open=False)
    assert what([loop_pr(checks="failed", head_sha=NEW_HEAD)], [done]) == [("work", 12, ("failed-check",))]


def test_a_moved_head_supersedes_the_continuation():
    waiting = pr_item("work", cause="failed-check", item_id="work0001")
    actions = decide([loop_pr(head_sha=NEW_HEAD, checks="pending")], [waiting], OWNERS, CFG)
    assert [(a.kind, a.why, a.item_id) for a in actions] == [("supersede", ("head-moved",), "work0001")]


def test_a_moved_head_that_fails_again_closes_the_old_continuation_before_writing_the_new():
    waiting = pr_item("work", cause="failed-check", item_id="work0001")
    actions = what([loop_pr(head_sha=NEW_HEAD, checks="failed")], [waiting])
    assert actions == [("supersede", 12, ("head-moved",)), ("work", 12, ("failed-check",))]


def test_a_cause_that_went_away_supersedes_the_continuation():
    assert what([loop_pr(checks="pending")], [pr_item("work", cause="failed-check")]) == [("supersede", 12, ("cause-gone",))]
    assert what([loop_pr(checks="pending")], [pr_item("work", cause="conflict")]) == [("supersede", 12, ("cause-gone",))]


def test_a_conflict_github_has_not_computed_keeps_the_rebase_continuation():
    # #3497: UNKNOWN is "don't know", not "no conflict". The item goes on a MERGEABLE read
    # of the same head, or when the head moves.
    waiting = pr_item("work", cause="conflict")
    assert what([loop_pr(conflict_unknown=True, checks="pending")], [waiting]) == []
    assert what([loop_pr(checks="pending")], [waiting]) == [("supersede", 12, ("cause-gone",))]
    moved = loop_pr(conflict_unknown=True, checks="pending", head_sha=NEW_HEAD)
    assert what([moved], [waiting]) == [("supersede", 12, ("head-moved",))]


def test_a_conflict_github_has_not_computed_neither_supersedes_the_rebase_nor_writes_a_merge_item():
    # #3497, as on homelab#3440: a passed, green PR waiting for its rebase reads UNKNOWN.
    waiting = pr_item("work", item_id="work0001", cause="conflict")
    passing = reviewed_item("pass", item_id="rev00000")
    assert what([loop_pr(conflict_unknown=True, verdict="success")], [passing, waiting], merging()) == []


def test_going_back_to_draft_supersedes_the_continuation():
    waiting = pr_item("work", cause="failed-check")
    assert what([loop_pr(is_draft=True, checks="failed")], [waiting]) == [("supersede", 12, ("cause-gone",))]


def test_a_merge_or_a_close_supersedes_the_continuation():
    waiting = pr_item("work", cause="conflict")
    assert what([merged(author=APP)], [waiting, pr_item("deploy-check", item_id="dep00001")]) == [("supersede", 12, ("merged",))]
    assert what([pr(state="closed", closed_at=NOW, author="someone-else")], [waiting]) == [("supersede", 12, ("closed",))]


def test_a_continuation_a_run_holds_is_never_closed():
    held = pr_item("work", cause="failed-check", held_by="run:work-1")
    assert what([loop_pr(head_sha=NEW_HEAD, checks="pending")], [held]) == []
    assert what([loop_pr(checks="pending")], [held]) == []
    assert what([pr(state="closed", closed_at=NOW, author="someone-else")], [held]) == []


def test_after_the_continuation_limit_the_next_is_a_decision():
    earlier = [
        pr_item("work", item_id=f"work000{n}", cause="failed-check", head_sha=str(n) * 40, is_open=False, resolution=resolution)
        for n, resolution in enumerate(("done", "superseded", "done"))
    ]
    assert what([loop_pr(checks="failed")], earlier) == [("pr-decision", 12, ("continuation-limit",))]


def test_below_the_continuation_limit_the_next_is_still_a_continuation():
    earlier = [pr_item("work", item_id=f"work000{n}", cause="failed-check", head_sha=str(n) * 40, is_open=False) for n in range(2)]
    assert what([loop_pr(checks="failed")], earlier) == [("work", 12, ("failed-check",))]


def test_the_continuation_limit_counts_one_prs_items_only():
    elsewhere = [pr_item("work", 13, item_id=f"work000{n}", cause="failed-check", head_sha=str(n) * 40, is_open=False) for n in range(3)]
    assert what([loop_pr(checks="failed")], elsewhere) == [("work", 12, ("failed-check",))]


def test_the_continuation_limit_comes_from_the_config():
    earlier = [pr_item("work", cause="conflict", head_sha="1" * 40, is_open=False)]
    assert what([loop_pr(checks="failed")], earlier, config(continuation_limit=1)) == [("pr-decision", 12, ("continuation-limit",))]


def fixable(head_sha=None, block="fixable"):
    """The review the board closed on the head: a block, of this class."""
    item = pr_item("review", item_id="rev00009", is_open=False, **({} if head_sha is None else {"head_sha": head_sha}))
    item["result"] = {"verdict": "block", "block": block, "summary": "A test is missing."}
    return item


def test_a_fixable_review_block_sends_the_factory_s_pr_back_to_work():
    (action,) = decide([loop_pr(checks="green")], [fixable()], OWNERS, CFG)
    assert (action.kind, action.why) == ("work", ("review-block",))
    assert action.item == {"kind": "work", "repo": HOMELAB, "number": 12, "head_sha": HEAD, "cause": "review-block"}


def test_an_escalated_block_or_a_pass_is_no_continuation():
    assert "work" not in kinds([loop_pr(checks="green")], [fixable(block="escalate")])
    passed = reviewed()
    passed["result"] = {"verdict": "pass", "summary": "Fine."}
    assert "work" not in kinds([loop_pr(checks="green")], [passed])


def test_a_fixable_block_on_someone_else_s_pr_is_no_continuation():
    assert "work" not in kinds([pr(checks="green")], [fixable()])


def test_a_fixable_block_on_an_old_head_is_no_continuation():
    assert "work" not in kinds([loop_pr(checks="green")], [fixable(head_sha=NEW_HEAD)])


def test_a_review_block_continuation_stays_while_its_head_does():
    waiting = pr_item("work", cause="review-block", item_id="work0001")
    assert what([loop_pr(checks="green")], [fixable(), waiting]) == []
    assert what([loop_pr(checks="green", head_sha=NEW_HEAD)], [fixable(), waiting])[0] == ("supersede", 12, ("head-moved",))


def test_after_two_fixable_rounds_the_next_is_a_decision():
    earlier = [
        pr_item("work", item_id=f"work000{n}", cause="review-block", head_sha=str(n) * 40, is_open=False) for n in range(2)
    ]
    assert ("pr-decision", 12, ("fixable-limit",)) in what([loop_pr(checks="green")], [fixable(), *earlier])
    # The other causes still go back to work: the limit is the review's rounds only.
    assert ("work", 12, ("failed-check",)) in what([loop_pr(checks="failed")], earlier)


def test_the_fixable_rounds_come_from_the_config():
    earlier = [pr_item("work", item_id="work0001", cause="review-block", head_sha="1" * 40, is_open=False)]
    assert ("pr-decision", 12, ("fixable-limit",)) in what([loop_pr(checks="green")], [fixable(), *earlier], config(fixable_rounds=1))


# --- pr-approve ---


def approve_item(held_by=RECONCILER, **kw):
    kw.setdefault("item_id", "appr0001")
    return pr_item("pr-approve", held_by=held_by, machine="browser", summary="made up", **kw)


def test_a_green_pr_that_touches_a_code_owned_path_gets_a_pr_approve_item():
    approve = one([pr(files=OWNED, issues=(101, 102))], [passes()])
    assert (approve.kind, approve.why, approve.subject, approve.head) == ("pr-approve", ("code-owned",), "pr", HEAD)
    summary = approve.item.pop("summary")
    assert approve.item == {
        "kind": "pr-approve", "repo": HOMELAB, "number": 12, "head_sha": HEAD, "machine": "browser",
        "ticket": {"repo": HOMELAB, "number": 101},
    }
    assert "/kubernetes/apps/" in summary and "/talos/" not in summary


def test_a_pr_approve_item_without_a_referenced_issue_has_no_ticket():
    approve = decide([pr(files=OWNED)], [passes()], OWNERS, CFG)[0]
    assert approve.kind == "pr-approve" and "ticket" not in approve.item


def test_a_satellites_pr_approve_item_names_the_issue_in_the_issue_repo():
    owners = {MUSIC: "* @sometimeskind\n"}
    approve = decide([pr(repo=MUSIC, issues=(101,))], [passes(repo=MUSIC)], owners, CFG)[0]
    assert approve.item["repo"] == MUSIC and approve.item["ticket"] == {"repo": HOMELAB, "number": 101}


def test_the_summary_names_at_most_five_patterns():
    text = "".join(f"/dir{n}/ @sometimeskind\n" for n in range(7))
    files = tuple(f"dir{n}/made-up.yaml" for n in range(7))
    approve = decide([pr(files=files)], [passes()], {HOMELAB: text}, CFG)[0]
    assert "/dir4/" in approve.item["summary"] and "/dir5/" not in approve.item["summary"] and "and 2 more" in approve.item["summary"]


def test_a_pr_that_touches_no_code_owned_path_gets_no_pr_approve_item():
    assert kinds([pr(files=("docs/a-note.md", "kubernetes/made-up/app.yaml"))]) == ["review"]


def test_a_repo_without_codeowners_gets_no_pr_approve_item():
    assert kinds([pr(repo=MUSIC, files=OWNED)]) == ["review"]
    assert [a.kind for a in decide([pr(files=OWNED)], [], {}, CFG)] == ["review"]


def test_a_pr_with_more_changed_paths_than_were_read_counts_as_code_owned():
    approve = decide([pr(files_complete=False)], [passes()], OWNERS, CFG)[0]
    assert approve.kind == "pr-approve" and "over 100 changed files" in approve.item["summary"]


def test_a_code_owned_pr_that_is_not_green_gets_no_pr_approve_item():
    for checks in ("pending", "failed", "none"):
        assert what([pr(files=OWNED, checks=checks)]) == []


def test_a_code_owned_draft_gets_no_pr_approve_item():
    assert what([pr(files=OWNED, is_draft=True)]) == []


def test_a_code_owned_pr_the_operator_approved_gets_no_pr_approve_item():
    assert what([pr(files=OWNED, approved_by=["sometimeskind"])]) == []


def test_an_untrusted_authors_code_owned_pr_gets_no_pr_approve_item():
    assert kinds([pr(files=OWNED, author="someone-else")]) == []


def test_a_pr_approve_item_is_written_once_while_it_is_open():
    assert what([pr(files=OWNED)], [passes(), approve_item()]) == []


def test_the_approval_of_the_head_closes_the_reconcilers_item_as_done():
    action = one([pr(files=OWNED, approved_by=["sometimeskind"])], [approve_item()])
    assert (action.kind, action.why, action.item_id) == ("done", ("approved",), "appr0001")


def test_a_moved_head_supersedes_the_reconcilers_item_and_writes_the_new_one_after_it():
    actions = decide([pr(files=OWNED, head_sha=NEW_HEAD)], [passes(head_sha=NEW_HEAD), approve_item()], OWNERS, CFG)
    assert [(a.kind, a.why, a.item_id) for a in actions] == [("supersede", ("head-moved",), "appr0001"), ("pr-approve", ("code-owned",), None)]
    assert actions[1].item["head_sha"] == NEW_HEAD


def test_going_back_to_draft_supersedes_the_reconcilers_item():
    assert what([pr(files=OWNED, is_draft=True)], [approve_item()]) == [("supersede", 12, ("not-ready",))]


def test_the_merge_closes_the_reconcilers_item_as_done():
    items = [approve_item(), pr_item("deploy-check", item_id="dep00001")]
    action = one([merged(files=OWNED)], items)
    assert (action.kind, action.why, action.item_id) == ("done", ("merged",), "appr0001")


def test_a_close_without_a_merge_supersedes_the_reconcilers_item():
    gone = pr(state="closed", closed_at=NOW, files=OWNED, author="someone-else")
    action = one([gone], [approve_item()])
    assert (action.kind, action.why, action.item_id) == ("supersede", ("closed",), "appr0001")


def test_checks_that_stop_being_green_leave_the_reconcilers_item_open():
    assert what([pr(files=OWNED, checks="pending")], [approve_item()]) == []


def test_a_sessions_pr_approve_item_is_left_alone():
    theirs = approve_item(held_by=SESSION)
    for now in (pr(files=OWNED, approved_by=["sometimeskind"]), pr(files=OWNED, is_draft=True)):
        assert what([now], [theirs]) == []
    assert what([pr(files=OWNED, head_sha=NEW_HEAD)], [theirs, passes(head_sha=NEW_HEAD)]) == []
    assert what([pr(state="closed", closed_at=NOW, author="someone-else")], [theirs]) == []
    assert kinds([merged(files=OWNED)], [theirs]) == ["deploy-check"]
    # A review that blocks its head leaves it too (homelab#4168).
    assert what([pr(files=OWNED)], [theirs, fixable()]) == []


def test_a_sessions_pr_approve_item_stands_in_the_new_ones_place():
    assert what([pr(files=OWNED)], [passes(), approve_item(held_by=SESSION)]) == []


def test_a_rejected_pr_approve_item_is_not_written_again_for_the_same_head():
    rejected = approve_item(is_open=False, resolution="rejected")
    assert what([pr(files=OWNED)], [passes(), rejected]) == []


def test_a_rejected_sessions_pr_approve_item_is_not_written_again_either():
    rejected = approve_item(held_by=SESSION, is_open=False, resolution="rejected")
    assert what([pr(files=OWNED)], [passes(), rejected]) == []


def test_a_rejected_pr_approve_item_is_written_again_for_a_new_head():
    rejected = approve_item(is_open=False, resolution="rejected")
    actions = what([pr(files=OWNED, head_sha=NEW_HEAD)], [passes(head_sha=NEW_HEAD), rejected])
    assert actions == [("pr-approve", 12, ("code-owned",))]


def test_a_superseded_pr_approve_item_is_written_again_for_the_same_head():
    # Superseded when the PR went back to draft; it is ready again on the same head.
    gone = approve_item(is_open=False, resolution="superseded")
    assert what([pr(files=OWNED)], [passes(), gone]) == [("pr-approve", 12, ("code-owned",))]


# The pr-approve item waits for a passing verdict on the head (homelab#4168).


def test_a_green_code_owned_pr_with_no_verdict_on_its_head_gets_no_pr_approve_item_yet():
    # No review yet: the review item alone.
    assert what([pr(files=OWNED)]) == [("review", 12, ("ready-and-green",))]
    # Its review open, waiting or held by a run.
    for held_by in (None, RUN):
        assert what([pr(files=OWNED)], [pr_item("review", item_id="rev00001", held_by=held_by)]) == []
    # A review closed without a verdict is none either.
    assert what([pr(files=OWNED)], [reviewed()]) == []


def test_a_review_closed_as_pass_on_the_head_brings_the_pr_approve_item():
    assert what([pr(files=OWNED)], [passes()]) == [("pr-approve", 12, ("code-owned",))]
    # A pass on another head counts for nothing on this one.
    assert what([pr(files=OWNED, head_sha=NEW_HEAD)], [passes()]) == [("review", 12, ("ready-and-green",))]


@pytest.mark.parametrize("block", ["fixable", "escalate"])
def test_a_green_code_owned_pr_whose_review_blocked_its_head_gets_no_pr_approve_item(block):
    assert what([pr(files=OWNED)], [fixable(block=block)]) == []


def test_the_review_closed_last_on_the_head_decides_the_pr_approve_item():
    earlier = passes(closed_at=NOW - timedelta(hours=3))
    later = reviewed_item("block", item_id="rev00002", closed_at=NOW - timedelta(hours=1))
    assert what([pr(files=OWNED)], [earlier, later]) == []
    passed_later = passes(closed_at=NOW - timedelta(hours=1))
    blocked_earlier = reviewed_item("block", item_id="rev00002", closed_at=NOW - timedelta(hours=3))
    assert what([pr(files=OWNED)], [blocked_earlier, passed_later]) == [("pr-approve", 12, ("code-owned",))]


@pytest.mark.parametrize("block", ["fixable", "escalate"])
def test_a_review_that_blocks_the_head_supersedes_the_reconcilers_pr_approve_item(block):
    assert what([pr(files=OWNED)], [approve_item(), fixable(block=block)]) == [("supersede", 12, ("review-block",))]


def test_a_block_on_another_head_leaves_the_pr_approve_item_on_this_one():
    assert what([pr(files=OWNED)], [passes(), approve_item(), fixable(head_sha=NEW_HEAD)]) == []


def test_a_pass_carried_to_the_head_brings_the_pr_approve_item():
    # A rebase that kept the change keeps its pass (verdicts.carried, #3520).
    moved = pr(files=OWNED, head_sha=NEW_HEAD, patch_ids={HEAD: "p1", NEW_HEAD: "p1"})
    assert what([moved], [passes()]) == [("pr-approve", 12, ("code-owned",))]


def test_a_mechanical_verdict_brings_the_pr_approve_item_at_once():
    # A handoff PR (verdicts.mechanical) on a code-owned path: no review run, and the item at once.
    owners = {HOMELAB: "/work/ @sometimeskind\n"}
    docs = pr(author=HANDOFF, head_ref="docs/agent-20261130T141204Z", files=("work/3001-backlog-loop.md",))
    assert [(a.kind, a.why) for a in decide([docs], [], owners, CFG)] == [("pr-approve", ("code-owned",))]


def test_with_every_pr_approved_the_pr_approve_item_waits_for_the_pass_too():
    plain = pr(files=("kubernetes/made-up/app.yaml",))
    assert what([plain], [], EVERY_PR) == [("review", 12, ("ready-and-green",))]
    assert what([plain], [fixable()], EVERY_PR) == []
    assert what([plain], [approve_item(), fixable()], EVERY_PR) == [("supersede", 12, ("review-block",))]
    assert what([plain], [passes()], EVERY_PR) == [("pr-approve", 12, ("every-pr",))]


# An approval of a head that conflicts leads to no merge, and the rebase moves the head (homelab#4774).


def test_a_conflicting_head_gets_no_pr_approve_item():
    assert what([pr(files=OWNED, conflicting=True)], [passes()]) == []
    assert what([pr(files=OWNED)], [passes()]) == [("pr-approve", 12, ("code-owned",))]
    plain = pr(files=("kubernetes/made-up/app.yaml",), conflicting=True)
    assert what([plain], [passes()], EVERY_PR) == []


def test_a_conflict_supersedes_the_reconcilers_pr_approve_item():
    assert what([pr(files=OWNED, conflicting=True)], [passes(), approve_item()]) == [("supersede", 12, ("conflict",))]
    # A session's own item is left alone, as on every other cause.
    assert what([pr(files=OWNED, conflicting=True)], [passes(), approve_item(held_by=SESSION)]) == []


def test_a_conflict_on_the_factorys_pr_supersedes_the_pr_approve_item_and_sends_it_back_to_work():
    found = what([loop_pr(files=OWNED, conflicting=True)], [passes(), approve_item()])
    assert found == [("supersede", 12, ("conflict",)), ("work", 12, ("conflict",))]


def test_a_conflict_github_has_not_computed_leaves_the_open_pr_approve_item_alone():
    # #3497: UNKNOWN is "don't know", so it takes nothing back.
    assert what([pr(files=OWNED, conflict_unknown=True)], [passes(), approve_item()]) == []


def test_a_pr_approve_item_a_conflict_took_back_is_written_again_only_on_a_decided_read():
    # Each trunk push makes the head read UNKNOWN for a pass or two: written then, the item
    # would come and go while the conflict stays.
    gone = approve_item(is_open=False, resolution="superseded")
    assert what([pr(files=OWNED, conflict_unknown=True)], [passes(), gone]) == []
    assert what([pr(files=OWNED)], [passes(), gone]) == [("pr-approve", 12, ("code-owned",))]


def test_a_new_head_without_the_conflict_is_asked_about_again():
    moved = pr(files=OWNED, head_sha=NEW_HEAD)
    gone = approve_item(is_open=False, resolution="superseded")
    assert what([moved], [gone, passes(head_sha=NEW_HEAD)]) == [("pr-approve", 12, ("code-owned",))]


# --- deploy-check ---


def test_a_merge_that_touches_a_deploy_path_gets_a_claimable_deploy_check():
    at = NOW - timedelta(minutes=3)
    action = one([merged(files=("kubernetes/made-up/app.yaml", "docs/a-note.md"), merged_at=at)])
    assert (action.kind, action.why, action.subject, action.closed_as) == ("deploy-check", ("merged",), "pr", None)
    assert action.not_before == at + timedelta(minutes=10)
    assert action.item == {"kind": "deploy-check", "repo": HOMELAB, "number": 12, "merge_sha": MERGE, "issues": []}


def test_a_merge_that_touches_no_deploy_path_gets_a_closed_deploy_check():
    action = one([merged(files=("docs/a-note.md", "scripts/kubernetes/made-up.sh"))])
    assert (action.kind, action.why, action.closed_as, action.not_before) == ("deploy-check", ("nothing-to-deploy",), "nothing-to-deploy", None)
    assert action.item == {"kind": "deploy-check", "repo": HOMELAB, "number": 12, "merge_sha": MERGE, "issues": []}


def test_a_satellites_merge_gets_a_deploy_check_closed_as_deploying_through_homelab():
    action = one([merged(repo=MUSIC, files=("kubernetes/made-up.yaml", "src/made_up.py"))])
    assert (action.kind, action.closed_as, action.not_before) == ("deploy-check", "deploys-through-homelab", None)
    assert action.why == ("deploys-through-homelab",) and action.item["repo"] == MUSIC


def test_a_merge_with_more_changed_paths_than_were_read_may_deploy():
    action = one([merged(files=("docs/a-note.md",), files_complete=False)])
    assert (action.why, action.closed_as) == (("merged",), None) and action.not_before is not None


def test_a_deploy_check_carries_the_issues_the_pr_references():
    action = one([merged(issues=(101, 102))])
    assert action.item["issues"] == [{"repo": HOMELAB, "number": 101}, {"repo": HOMELAB, "number": 102}]


def issues_of_a_pr_with_lower_links():
    """The issues GitHub's read gives a PR whose body opens with `Refs` to 900 and names twelve
    lower ones as closed further down, which GitHub links too (the read asks for ten)."""
    lower = range(201, 213)
    node = {
        "number": 12, "state": "OPEN", "headRefName": "feat/900-a-change", "headRefOid": HEAD, "files": None,
        "body": f"Refs {HOMELAB}#900\n\nDone before: " + ", ".join(f"closes #{number}" for number in lower),
        "closingIssuesReferences": {"nodes": [{"number": number, "repository": {"nameWithOwner": HOMELAB}} for number in lower[:10]]},
    }
    return github._pr(HOMELAB, node, HOMELAB).issues


def test_a_deploy_check_has_the_issue_the_pr_opens_with_however_many_lower_ones_it_links():
    # homelab#4588: the item takes ten, and they were the lowest ten.
    issues = one([merged(issues=issues_of_a_pr_with_lower_links())]).item["issues"]
    assert len(issues) == 10 and issues[0] == {"repo": HOMELAB, "number": 900}


def test_an_operator_items_ticket_is_the_issue_the_pr_opens_with():
    approve = one([pr(files=OWNED, issues=issues_of_a_pr_with_lower_links())], [passes()])
    assert approve.kind == "pr-approve" and approve.item["ticket"] == {"repo": HOMELAB, "number": 900}


def test_a_satellites_deploy_check_names_the_issues_in_the_issue_repo():
    assert one([merged(repo=MUSIC, issues=(101,))]).item["issues"] == [{"repo": HOMELAB, "number": 101}]


# A change only the operator applies, which nothing at home shows (#3312).
HAND = config(repos=(
    Repo(HOMELAB, issues=True, work_docs="work", deploy_paths=("kubernetes/", "hetzner/", "desec/"),
         hand_applied=(("desec/", "desec"), ("hetzner/", "hetzner"))),
    Repo(MUSIC, deploys_through=HOMELAB),
))


def test_a_hand_applied_merge_gets_an_apply_item_per_module_and_a_deploy_check_after_them():
    files = ("hetzner/manifests/scripts/lego.sh", "desec/records.tf", "kubernetes/made-up/app.yaml", "docs/a-note.md")
    action = one([merged(files=files, issues=(101, 102))], cfg=HAND)
    assert (action.kind, action.why, action.closed_as) == ("deploy-check", ("merged",), None)
    assert action.not_before is not None
    assert action.item["hand_applied"] == ["desec", "hetzner"]
    assert [key for key, _ in action.after_items] == ["apply:homelab:12:desec", "apply:homelab:12:hetzner"]
    _, apply = action.after_items[1]
    assert apply["kind"] == "terraform-apply" and apply["module"] == "hetzner"
    assert apply["pr"] == {"repo": HOMELAB, "number": 12}
    assert apply["ticket"] == {"repo": HOMELAB, "number": 101}
    assert "hetzner/" in apply["expected_plan"] and "#12" in apply["summary"]


def test_a_hand_applied_merge_that_references_no_issue_has_apply_items_on_their_key():
    ((_, apply),) = one([merged(files=("hetzner/main.tf",))], cfg=HAND).after_items
    assert apply["ticket"] is None


def test_a_merge_that_changes_only_markdown_under_a_hand_applied_prefix_gets_no_apply_item():
    # Terraform reads no .md file: a plan of the module shows nothing to apply (#3389).
    action = one([merged(files=("hetzner/README.md",))], cfg=HAND)
    assert (action.kind, action.why, action.closed_as) == ("deploy-check", ("merged",), None)
    assert action.after_items == () and "hand_applied" not in action.item


def test_markdown_beside_another_file_under_a_hand_applied_prefix_still_gets_the_apply_item():
    action = one([merged(files=("hetzner/README.md", "hetzner/main.tf"))], cfg=HAND)
    assert [key for key, _ in action.after_items] == ["apply:homelab:12:hetzner"]
    assert action.item["hand_applied"] == ["hetzner"]


def test_a_merge_under_no_hand_applied_prefix_waits_on_nothing():
    action = one([merged(files=("kubernetes/made-up/app.yaml",))], cfg=HAND)
    assert action.after_items == () and "hand_applied" not in action.item


# talos/ and helm/: only the operator applies them, but the cluster shows the change (#3857).
APPLIED = config(repos=(
    Repo(HOMELAB, issues=True, work_docs="work", deploy_paths=("kubernetes/", "helm/", "talos/", "hetzner/"),
         hand_applied=(("hetzner/", "hetzner"),), cluster_applied=(("helm/", "talos"), ("talos/", "talos"))),
    Repo(MUSIC, deploys_through=HOMELAB),
))


def test_a_talos_merge_gets_one_apply_item_and_a_deploy_check_after_it_that_still_looks():
    files = ("talos/cluster.tf", "helm/made-up/values.yaml", "kubernetes/made-up/app.yaml")
    action = one([merged(files=files, issues=(101,))], cfg=APPLIED)
    assert (action.kind, action.why, action.closed_as) == ("deploy-check", ("merged",), None)
    assert action.not_before is not None
    ((key, apply),) = action.after_items
    assert key == "apply:homelab:12:talos"
    assert apply["kind"] == "terraform-apply" and apply["module"] == "talos"
    assert apply["pr"] == {"repo": HOMELAB, "number": 12} and apply["ticket"] == {"repo": HOMELAB, "number": 101}
    assert "helm/" in apply["expected_plan"] and "talos/" in apply["expected_plan"]
    # The cluster shows the change, so the run still looks for it: the module is not named.
    assert "hand_applied" not in action.item


def test_a_helm_merge_waits_on_the_talos_apply():
    action = one([merged(files=("helm/made-up/values.yaml",))], cfg=APPLIED)
    assert [key for key, _ in action.after_items] == ["apply:homelab:12:talos"]
    assert "hand_applied" not in action.item


def test_talos_beside_a_hand_applied_module_gets_an_apply_item_a_module_and_waits_on_all():
    action = one([merged(files=("talos/cluster.tf", "hetzner/main.tf"))], cfg=APPLIED)
    assert [key for key, _ in action.after_items] == ["apply:homelab:12:hetzner", "apply:homelab:12:talos"]
    # Only the module nothing at home shows is named: the run still looks for talos's change.
    assert action.item["hand_applied"] == ["hetzner"]


@pytest.mark.parametrize("path", ["talos/argocd-projects.yaml", "helm/made-up/values.yaml"])
def test_the_talos_apply_item_names_the_manifest_sync_between_the_apply_and_done(path):
    # The apply alone leaves an existing inline-manifest object as it is (homelab#4636).
    ((_, apply),) = one([merged(files=(path,))], cfg=APPLIED).after_items
    summary = apply["summary"]
    assert "inline manifest" in summary
    assert 0 <= summary.find("apply talos") < summary.find("/sync-manifests") < summary.find("Done")


def test_another_modules_apply_item_names_no_manifest_sync():
    after = one([merged(files=("talos/cluster.tf", "hetzner/main.tf"))], cfg=APPLIED).after_items
    apply = dict(after)["apply:homelab:12:hetzner"]
    assert apply["summary"] == "homelab#12 is merged: apply hetzner. Its deploy check waits on this item's Done."
    assert "/sync-manifests" not in str(apply)


def test_a_merge_that_changes_only_markdown_under_talos_and_helm_gets_no_apply_item():
    action = one([merged(files=("talos/README.md", "helm/made-up/NOTES.md"))], cfg=APPLIED)
    assert (action.kind, action.why, action.closed_as) == ("deploy-check", ("merged",), None)
    assert action.after_items == () and "hand_applied" not in action.item


COMMITTED = config(repos=load().repos, chain=load().chain)


# The directories under kubernetes/ that talos/ reads into inline manifests, by homelab's
# committed entry: ArgoCD applies none of them (homelab#4537).
@pytest.mark.parametrize(
    "files",
    [
        ("kubernetes/agent-rbac/clusterrole.yaml",),
        ("kubernetes/gateway-rbac/clusterrole.yaml",),
        ("kubernetes/argocd-bootstrap/app.yaml",),
        ("kubernetes/agent-rbac/clusterrole.yaml", "kubernetes/gateway-rbac/clusterrole.yaml", "talos/locals.tf"),
    ],
)
def test_a_merge_of_an_inline_manifest_under_kubernetes_gets_one_talos_apply_item_and_a_deploy_check_after_it(files):
    action = one([merged(files=files, issues=(101,))], cfg=COMMITTED)
    assert (action.kind, action.why, action.closed_as) == ("deploy-check", ("merged",), None)
    ((key, apply),) = action.after_items
    assert key == "apply:homelab:12:talos"
    assert (apply["kind"], apply["module"], apply["pr"]) == ("terraform-apply", "talos", {"repo": HOMELAB, "number": 12})
    assert all(f"{path.rpartition('/')[0]}/" in apply["expected_plan"] for path in files)
    # The cluster shows the change, so the run still looks for it: the module is not named.
    assert "hand_applied" not in action.item


def test_a_merge_of_what_argocd_applies_under_kubernetes_waits_on_no_apply():
    action = one([merged(files=("kubernetes/apps/made-up/app.yaml", "kubernetes/kustomization.yaml"))], cfg=COMMITTED)
    assert (action.kind, action.why, action.closed_as) == ("deploy-check", ("merged",), None)
    assert action.after_items == ()


# What pilot runs from an installed copy, by homelab's committed entry: live only once the
# operator pulls the checkout and runs the bootstrap again (homelab#4818).
@pytest.mark.parametrize(
    "path",
    [
        "ucore/factory/factory-run.sh",
        "ucore/gh-app-token.sh",
        "ucore/claude-hooks/loop-guard.sh",
        # It writes units and pins versions itself, which a bot bumps.
        "ucore/pilot-bootstrap.sh",
    ],
)
def test_a_merge_of_an_installed_file_gets_one_operator_item_and_a_deploy_check_after_it(path):
    action = one([merged(files=(path, "ucore/tests/test_made_up.py", "docs/a-note.md"), issues=(101, 102))], cfg=COMMITTED)
    assert (action.kind, action.why, action.closed_as) == ("deploy-check", ("merged",), None)
    assert action.not_before is not None
    ((key, item),) = action.after_items
    assert key == "bootstrap:homelab:12"
    assert set(item) == {"kind", "ticket", "summary", "command", "machine"}
    assert (item["kind"], item["machine"], item["ticket"]) == ("manual", "pilot", {"repo": HOMELAB, "number": 101})
    assert "homelab#12" in item["summary"] and "~/src/homelab" in item["summary"] and "ucore/pilot-bootstrap.sh" in item["summary"]
    assert "pull" in item["command"] and "ucore/pilot-bootstrap.sh" in item["command"]
    assert "rebuild-rooms" not in str(item) and len(item["summary"]) <= 500
    # The board's deploy check has no field for it: the role and the runner know the paths.
    assert set(action.item) == {"kind", "repo", "number", "merge_sha", "issues"}


@pytest.mark.parametrize("path", ["ucore/rooms/room-session.py", "ucore/rooms/daemon/Containerfile"])
def test_the_item_for_a_change_to_the_rooms_names_rebuild_rooms_too(path):
    ((key, item),) = one([merged(files=(path, "ucore/gh-app-token.sh"))], cfg=COMMITTED).after_items
    assert key == "bootstrap:homelab:12" and "ticket" not in item
    assert "ucore/pilot-bootstrap.sh" in item["summary"] and "just rebuild-rooms" in item["summary"]
    assert "just rebuild-rooms" in item["command"] and len(item["summary"]) <= 500


def test_a_merge_of_the_rooms_code_here_waits_on_rebuild_rooms_and_on_no_digest_pr():
    # Its images are in no homelab manifest (homelab#4864): chained, it would wait for a digest PR for good.
    factory = "sometimeskind/factory"
    found = merged(repo=factory, files=("rooms/room-session.py", "rooms/tests/test_room_session.py"))
    assert chain.images(found, COMMITTED) == ()
    action = one([found], cfg=COMMITTED)
    assert (action.kind, action.why, action.closed_as) == ("deploy-check", ("merged",), None)
    ((key, item),) = action.after_items
    assert key == "bootstrap:factory:12" and "factory#12" in item["summary"] and "changes rooms/" in item["summary"]
    assert item["command"] == "cd ~/src/homelab && just rebuild-rooms" and len(item["summary"]) <= 500
    tests = one([merged(repo=factory, files=("rooms/tests/test_room_session.py", "rooms/README.md"))], cfg=COMMITTED)
    assert tests.closed_as == "nothing-to-deploy"


@pytest.mark.parametrize(
    "files",
    [
        ("ucore/README.md", "ucore/factory/README.md", "ucore/rooms/made-up.md"),
        ("ucore/tests/test_made_up.py", "ucore/claude-hooks/tests/loop-guard.sh"),
        # Read from a checkout, or by a new install alone: no installed copy.
        ("ucore/Brewfile", "ucore/ucore.bu", "ucore/agent-loops/settings-nightly.json", "ucore/factory/factory-drain-check.py"),
    ],
    ids=["markdown", "tests", "never-installed"],
)
def test_a_merge_that_changes_nothing_installed_under_ucore_closes_as_nothing_to_deploy(files):
    action = one([merged(files=files)], cfg=COMMITTED)
    assert (action.kind, action.why, action.closed_as) == ("deploy-check", ("nothing-to-deploy",), "nothing-to-deploy")
    assert action.after_items == ()


def test_markdown_under_ucore_beside_a_cluster_change_waits_on_nothing():
    action = one([merged(files=("ucore/README.md", "kubernetes/made-up/app.yaml"))], cfg=COMMITTED)
    assert (action.why, action.closed_as, action.after_items) == (("merged",), None, ())


def test_an_installed_file_beside_a_hand_applied_module_waits_on_both_items():
    action = one([merged(files=("ucore/gh-app-token.sh", "hetzner/main.tf", "kubernetes/made-up/app.yaml"))], cfg=COMMITTED)
    assert [key for key, _ in action.after_items] == ["apply:homelab:12:hetzner", "bootstrap:homelab:12"]
    assert action.item["hand_applied"] == ["hetzner"]


# --- when the operator marked what a deploy check waited on Done (homelab#4833) ---

DONE_AT = "2026-11-24T09:00:00+00:00"


def waited_on(key, *, item_id="op000001", resolution="done", closed_at=DONE_AT):
    """An operator item under the reconciler's key; `resolution` None is one still open."""
    kind = "manual" if key.startswith("bootstrap:") else "terraform-apply"
    item = {"id": item_id, "kind": kind, "key": key, "open": resolution is None, "fields": {"kind": kind}}
    return item if resolution is None else {**item, "resolution": resolution, "closed_at": closed_at}


def dones(waited, *, modules=("hetzner",), items=None):
    board = FakeBoard(items=items)
    check = pr_item("deploy-check", merge_sha=MERGE, issues=[], hand_applied=list(modules))
    return asyncio.run(pull_requests.operator_dones(board, waited, check)), board.item_reads


def test_the_keys_the_reconciler_writes_are_the_ones_the_dones_are_found_by():
    action = one([merged(files=("ucore/gh-app-token.sh", "hetzner/main.tf"))], cfg=COMMITTED)
    waited = [waited_on(key, item_id=f"op00000{n}") for n, (key, _) in enumerate(action.after_items)]
    found, reads = dones(waited, modules=action.item["hand_applied"])
    assert found == [{"part": "hetzner", "done_at": DONE_AT}, {"part": "pilot", "done_at": DONE_AT}] and reads == []


@pytest.mark.parametrize(
    "waited",
    [
        waited_on("apply:homelab:13:hetzner"),
        waited_on("bootstrap:music-pipeline:12"),
        # The home cluster shows talos's change: the run dates it from what it sees there.
        waited_on("apply:homelab:12:talos"),
        waited_on("apply:homelab:12:hetzner", resolution="rejected"),
        waited_on("apply:homelab:12:hetzner", closed_at=None),
    ],
    ids=["another-pr", "another-repo", "cluster-applied", "rejected", "no-time"],
)
def test_an_item_that_gives_the_check_no_done_is_left_out(waited):
    assert dones([waited]) == ([], [])


def test_an_item_marked_done_after_the_pass_read_the_board_is_read_again():
    key = "apply:homelab:12:hetzner"
    found, reads = dones([waited_on(key, resolution=None)], items={"op000001": waited_on(key)})
    assert found == [{"part": "hetzner", "done_at": DONE_AT}] and reads == ["op000001"]


# The factory's own repo, by its committed entry: what silhouette runs deploys, and the program
# does not (homelab#4375).
FACTORY = "sometimeskind/factory"


def test_a_merge_of_what_silhouette_syncs_gets_an_open_deploy_check_that_waits_on_nothing():
    files = ("deploy/silhouette/ci-runner/statefulset.yaml", "factory/orchestrator/config.py")
    action = one([merged(repo=FACTORY, files=files, issues=(101,))], cfg=COMMITTED)
    assert (action.kind, action.why, action.closed_as) == ("deploy-check", ("merged",), None)
    assert action.not_before is not None and action.after_items == ()
    assert action.item == {
        "kind": "deploy-check", "repo": FACTORY, "number": 12, "merge_sha": MERGE, "issues": [{"repo": HOMELAB, "number": 101}],
    }


def test_a_merge_of_silhouettes_terraform_gets_its_apply_item_and_a_deploy_check_after_it():
    files = ("infra/silhouette/variables.tf", "infra/silhouette/README.md", "deploy/silhouette/kustomization.yaml")
    action = one([merged(repo=FACTORY, files=files, issues=(101,))], cfg=COMMITTED)
    assert (action.kind, action.why, action.closed_as) == ("deploy-check", ("merged",), None)
    ((key, apply),) = action.after_items
    assert key == "apply:factory:12:silhouette"
    assert (apply["kind"], apply["module"], apply["pr"]) == ("terraform-apply", "silhouette", {"repo": FACTORY, "number": 12})
    assert apply["ticket"] == {"repo": HOMELAB, "number": 101} and "infra/silhouette/" in apply["expected_plan"]
    # silhouette shows the change, so the run still looks for it: the module is not named.
    assert "hand_applied" not in action.item


def test_a_check_that_waited_on_silhouettes_apply_gets_the_time_it_was_marked_done():
    # homelab#4837: the check names no module, so the item is found by its key alone.
    action = one([merged(repo=FACTORY, files=("infra/silhouette/cluster.tf",))], cfg=COMMITTED)
    ((key, _),) = action.after_items
    check = pr_item("deploy-check", repo=FACTORY, merge_sha=MERGE, issues=[])
    assert "hand_applied" not in check["fields"]
    found = asyncio.run(pull_requests.operator_dones(FakeBoard(), [waited_on(key)], check))
    assert found == [{"part": "silhouette", "done_at": DONE_AT}]


@pytest.mark.parametrize("path", ["infra/silhouette/cilium-values.yaml", "infra/silhouette/bootstrap.tf"])
def test_the_silhouette_apply_item_names_its_own_manifest_sync_between_the_apply_and_done(path):
    # Its inline manifests need a sync too, and homelab's skill names a home node (homelab#4762).
    ((_, apply),) = one([merged(repo=FACTORY, files=(path,))], cfg=COMMITTED).after_items
    summary = apply["summary"]
    assert "inline manifest" in summary and "infra/silhouette/README.md" in summary
    assert 0 <= summary.find("apply silhouette") < summary.find("talosctl upgrade-k8s") < summary.find("Done")
    assert "/sync-manifests" not in str(apply)
    assert len(summary) <= 500


@pytest.mark.parametrize("path", ["factory/orchestrator/config.py", "docs/README.md", "images/homelab-ci/Containerfile", "deploy/made-up.yaml"])
def test_a_factory_merge_that_changes_nothing_on_silhouette_closes_as_nothing_to_deploy(path):
    action = one([merged(repo=FACTORY, files=(path,))], cfg=COMMITTED)
    assert (action.kind, action.why, action.closed_as) == ("deploy-check", ("nothing-to-deploy",), "nothing-to-deploy")
    assert action.after_items == () and action.not_before is None


def test_a_factory_merge_that_builds_the_homelab_ci_image_waits_for_no_digest_pr():
    # homelab#4835: the image is in [chain] for its attestation alone. Its digest PR changes
    # homelab's workflows only, so a merge that waited for that PR's outcome would never get a check.
    built = merged(repo=FACTORY, files=("images/homelab-ci/Containerfile", ".github/workflows/homelab-ci-image.yml"))
    assert chain.images(built, COMMITTED) == () and chain.waiting([built], [], COMMITTED) == []
    assert one([built], cfg=COMMITTED).closed_as == "nothing-to-deploy"
    # What silhouette runs beside it is still applied and checked.
    action = one([merged(repo=FACTORY, files=("images/homelab-ci/Containerfile", "infra/silhouette/variables.tf"))], cfg=COMMITTED)
    assert (action.why, action.closed_as) == (("merged",), None)
    assert [key for key, _ in action.after_items] == ["apply:factory:12:silhouette"]


def test_a_deploy_check_is_written_once_per_merged_pr():
    for item in (
        pr_item("deploy-check", merge_sha=MERGE, issues=[]),
        pr_item("deploy-check", merge_sha=MERGE, issues=[], held_by="run:deploy-1"),
        pr_item("deploy-check", merge_sha=MERGE, issues=[], is_open=False),
        pr_item("deploy-check", merge_sha=MERGE, issues=[], is_open=False, resolution="superseded"),
    ):
        assert what([merged(files=("kubernetes/made-up/app.yaml",))], [item]) == []


def test_another_prs_deploy_check_is_not_this_prs():
    assert kinds([merged(12)], [pr_item("deploy-check", 13, merge_sha=MERGE, issues=[])]) == ["deploy-check"]


def test_an_open_pr_gets_no_deploy_check():
    assert "deploy-check" not in kinds([pr(files=("kubernetes/made-up/app.yaml",))])


def test_an_untrusted_authors_merged_pr_gets_a_deploy_check_too():
    assert kinds([merged(author="someone-else", from_fork=True)]) == ["deploy-check"]


# --- closed without a merge ---


def test_a_trusted_authors_pr_closed_unmerged_is_a_decision():
    for author in ("sometimeskind", APP):
        gone = pr(state="closed", closed_at=NOW - timedelta(hours=1), author=author)
        assert what([gone]) == [("pr-decision", 12, ("closed-unmerged",))]


def test_an_untrusted_authors_pr_closed_unmerged_gets_nothing():
    assert what([pr(state="closed", closed_at=NOW, author="someone-else")]) == []
    assert what([pr(state="closed", closed_at=NOW, from_fork=True)]) == []


def test_a_pr_closed_unmerged_gets_no_deploy_check():
    gone = pr(state="closed", closed_at=NOW, files=("kubernetes/made-up/app.yaml",))
    assert kinds([gone]) == ["pr-decision"]


def test_a_close_supersedes_the_open_items_before_the_decision():
    items = [pr_item("review", item_id="rev00001"), approve_item()]
    actions = decide([pr(state="closed", closed_at=NOW, files=OWNED)], items, OWNERS, CFG)
    assert [(a.kind, a.why, a.item_id) for a in actions] == [
        ("supersede", ("closed",), "rev00001"),
        ("supersede", ("closed",), "appr0001"),
        ("pr-decision", ("closed-unmerged",), None),
    ]


# --- the operator's decisions on a PR, written under their keys (homelab#4095) ---


def decision_item(key, *, item_id="dec00001", is_open=True, held_by="human:tom"):
    """A decision the reconciler wrote under its key, as `list_pipeline_items` lists it: the
    operator holds it, open, or closed with their answer."""
    item = {
        "id": item_id, "assignee": "operator", "kind": "decision", "key": key, "subject": f"issue {HOMELAB}#101",
        "created_by": RECONCILER, "held_by": held_by, "open": is_open, "created_at": (NOW - timedelta(hours=3)).isoformat(),
        "fields": {"kind": "decision", "ticket": {"repo": HOMELAB, "number": 101}, "summary": "made up", "options": ["a", "b"]},
    }
    if not is_open:
        item |= {"closed_at": (NOW - timedelta(hours=1)).isoformat(), "resolution": "answered", "result": {"option": 1}}
    return item


def labels(action):
    """The label before each option's first colon."""
    return [option.split(":", 1)[0] for option in action.item["options"]]


def continued(cause="failed-check", rounds=3):
    """The PR's closed continuations, one a head: `rounds` of them."""
    return [pr_item("work", item_id=f"work000{n}", cause=cause, head_sha=str(n) * 40, is_open=False) for n in range(rounds)]


def bot_pr(**kw):
    """A ready, green Renovate patch bump (the test config ignores Dependabot only)."""
    return pr(author="app/renovate", head_ref="renovate/made-up", labels=("update:patch",), files=("kubernetes/made-up/deployment.yaml",), **kw)


def test_the_continuation_limit_is_a_decision_item_under_its_key_with_the_prs_issue_as_ticket():
    (action,) = decide([loop_pr(checks="failed", issues=(101, 102))], continued(), OWNERS, CFG)
    assert (action.kind, action.why, action.item_key) == ("pr-decision", ("continuation-limit",), "continuation-limit:homelab:12")
    assert action.item["kind"] == "decision" and action.item["ticket"] == {"repo": HOMELAB, "number": 101}
    assert len(action.item["summary"]) <= 500
    # Take it over or close it: no option raises the limit.
    assert labels(action) == ["Take it over", "Close it"]


def test_a_pr_that_references_no_issue_gets_its_decision_without_a_ticket():
    (action,) = decide([loop_pr(checks="failed")], continued(), OWNERS, CFG)
    assert "ticket" not in action.item


def test_the_continuation_limit_decision_is_written_once_per_key():
    key = "continuation-limit:homelab:12"
    assert what([loop_pr(checks="failed")], [*continued(), decision_item(key)]) == []
    assert what([loop_pr(checks="failed")], [*continued(), decision_item(key, is_open=False)]) == []
    # Another PR's decision is not this one's.
    assert what([loop_pr(checks="failed")], [*continued(), decision_item("continuation-limit:homelab:13")]) == [
        ("pr-decision", 12, ("continuation-limit",))
    ]


def test_the_fixable_limit_is_a_decision_item_under_its_key_once():
    rounds = continued("review-block", 2)
    found = decide([loop_pr(checks="green", issues=(101,))], [fixable(), *rounds], OWNERS, CFG)
    (action,) = [action for action in found if action.kind == "pr-decision"]
    assert (action.why, action.item_key) == (("fixable-limit",), "fixable-limit:homelab:12")
    assert action.item["ticket"] == {"repo": HOMELAB, "number": 101} and labels(action) == ["Take it over", "Close it"]
    written = decision_item("fixable-limit:homelab:12")
    assert "pr-decision" not in kinds([loop_pr(checks="green")], [fixable(), *rounds, written])


def test_a_merge_or_a_close_supersedes_a_limit_decision():
    for key in ("continuation-limit:homelab:12", "fixable-limit:homelab:12"):
        asked = decision_item(key)
        assert what([merged(author=APP)], [asked, pr_item("deploy-check", item_id="dep00001")]) == [("supersede", 12, ("merged",))]
        assert what([loop_pr(state="closed", closed_at=NOW)], [asked]) == [
            ("supersede", 12, ("closed",)),
            ("pr-decision", 12, ("closed-unmerged",)),
        ]
        # While the PR is open it stays.
        assert what([loop_pr(checks="pending")], [asked]) == []


def test_a_decision_on_another_pr_or_one_a_run_holds_is_not_closed():
    assert what([merged(author=APP)], [decision_item("continuation-limit:homelab:13"), pr_item("deploy-check", item_id="dep00001")]) == []
    held = decision_item("continuation-limit:homelab:12", held_by=RUN)
    assert what([merged(author=APP)], [held, pr_item("deploy-check", item_id="dep00001")]) == []


def test_closed_unmerged_is_a_decision_item_under_its_key_once():
    gone = pr(state="closed", closed_at=NOW, issues=(101,))
    (action,) = decide([gone], [], OWNERS, CFG)
    assert (action.kind, action.why, action.item_key) == ("pr-decision", ("closed-unmerged",), "closed-unmerged:homelab:12")
    assert action.item["kind"] == "decision" and action.item["ticket"] == {"repo": HOMELAB, "number": 101}
    assert labels(action) == ["Re-open it to the factory", "Leave it closed"]
    key = "closed-unmerged:homelab:12"
    assert what([gone], [decision_item(key)]) == []
    assert what([gone], [decision_item(key, is_open=False)]) == []


def test_a_satellites_decision_is_keyed_by_the_repos_short_name():
    (action,) = decide([pr(repo=MUSIC, state="closed", closed_at=NOW)], [], OWNERS, CFG)
    assert action.item_key == "closed-unmerged:music-pipeline:12"


def test_a_reopen_or_a_merge_supersedes_the_closed_unmerged_decision():
    asked = decision_item("closed-unmerged:homelab:12")
    assert what([pr(checks="pending")], [asked]) == [("supersede", 12, ("reopened",))]
    assert what([merged()], [asked, pr_item("deploy-check", item_id="dep00001")]) == [("supersede", 12, ("merged",))]


def test_a_reverted_version_is_a_decision_item_under_its_key_with_the_revert():
    (action,) = decide([bot_pr(reverted_by=1762, issues=(101,))], [], OWNERS, CFG)
    assert (action.kind, action.why, action.item_key) == ("pr-decision", ("reverted-version",), "reverted-version:homelab:12:1762")
    assert action.item["kind"] == "decision" and action.item["ticket"] == {"repo": HOMELAB, "number": 101}
    assert labels(action) == ["Approve", "Close"]
    assert what([bot_pr(reverted_by=1762)], [decision_item("reverted-version:homelab:12:1762")]) == []
    assert what([bot_pr(reverted_by=1762)], [decision_item("reverted-version:homelab:12:1762", is_open=False)]) == []


def test_the_operators_approval_a_merge_or_a_close_supersedes_the_reverted_version_decision():
    asked = decision_item("reverted-version:homelab:12:1762")
    approved = bot_pr(reverted_by=1762, approved_by=("sometimeskind",))
    assert what([approved], [asked]) == [("supersede", 12, ("approved",))]
    bot_merged = merged(author="app/renovate", head_ref="renovate/made-up", reverted_by=1762)
    assert what([bot_merged], [asked, pr_item("deploy-check", item_id="dep00001")]) == [("supersede", 12, ("merged",))]
    assert what([bot_pr(state="closed", closed_at=NOW, reverted_by=1762)], [asked]) == [("supersede", 12, ("closed",))]
    # Not approved and open: it stays.
    assert what([bot_pr(reverted_by=1762)], [asked]) == []


# --- the whole pass ---


def test_a_merge_closes_the_open_items_before_it_writes_the_deploy_check():
    items = [pr_item("review", item_id="rev00001"), pr_item("work", item_id="work0001", cause="conflict"), approve_item()]
    actions = decide([merged(files=OWNED)], items, OWNERS, CFG)
    assert [(a.kind, a.item_id) for a in actions] == [("supersede", "rev00001"), ("supersede", "work0001"), ("done", "appr0001"), ("deploy-check", None)]


def test_an_open_prs_closes_come_before_its_writes():
    items = [pr_item("review", item_id="rev00001"), pr_item("work", item_id="work0001", cause="conflict"), approve_item()]
    now = pr(author=APP, head_ref="fix/loop-101", head_sha=NEW_HEAD, files=OWNED)
    assert kinds([now], items) == ["supersede", "supersede", "supersede", "review"]
    # Once the review passed on the new head, its pr-approve item follows.
    assert kinds([now], [*items, passes(head_sha=NEW_HEAD)]) == ["supersede", "supersede", "supersede", "pr-approve"]


def test_the_deploy_checks_written_closed_come_after_the_open_ones():
    # PR 12 deploys nothing and sorts first; 13 and 15 deploy; 14 is a satellite's. All name issue 101.
    deploys = ("kubernetes/made-up/app.yaml",)
    prs = [merged(12, issues=(101,)), merged(13, files=deploys, issues=(101,)), merged(15, files=deploys, issues=(101,)),
           merged(14, repo=MUSIC, issues=(101,)), pr(16)]
    actions = decide(prs, [pr_item("review", 13, item_id="rev00001")], OWNERS, CFG)
    assert [(a.kind, a.repo, a.number, a.closed_as) for a in actions] == [
        ("supersede", HOMELAB, 13, None),
        ("deploy-check", HOMELAB, 13, None),
        ("deploy-check", HOMELAB, 15, None),
        ("review", HOMELAB, 16, None),
        ("deploy-check", HOMELAB, 12, "nothing-to-deploy"),
        ("deploy-check", MUSIC, 14, "deploys-through-homelab"),
    ]


def test_closed_items_are_never_closed_again():
    items = [
        pr_item("review", item_id="rev00001", is_open=False, resolution="superseded"),
        pr_item("work", item_id="work0001", cause="conflict", is_open=False, resolution="superseded"),
        approve_item(is_open=False, resolution="superseded"),
    ]
    assert what([pr(state="closed", closed_at=NOW, author="someone-else")], items) == []
    assert what([pr(is_draft=True, head_sha=NEW_HEAD)], items) == []


def test_items_that_are_about_issues_are_no_prs_items():
    # An assess item of issue 12 is not PR 12's.
    assess = {"id": "item0001", "kind": "assess", "subject": f"issue {HOMELAB}#12", "held_by": None, "open": True,
              "fields": {"kind": "assess", "issue": {"repo": HOMELAB, "number": 12}}}
    assert kinds([pr()], [assess]) == ["review"]


def test_decisions_are_deterministic_and_ordered_by_repo_and_number():
    prs = [pr(14), pr(12, repo=MUSIC), pr(13, is_draft=True), pr(12)]
    actions = decide(prs, [], OWNERS, CFG)
    assert [(a.repo, a.number) for a in actions] == [(HOMELAB, 12), (HOMELAB, 14), (MUSIC, 12)]
    assert actions == decide(list(reversed(prs)), [], OWNERS, CFG)


def test_a_new_head_is_a_new_action():
    before, after = one([pr()]), one([pr(head_sha=NEW_HEAD)])
    assert before != after and before.key != after.key
    assert before.key == f"review pr {HOMELAB}#12 ready-and-green {HEAD[:12]}"


# --- an assess item on a PR (factory-board#18) ---


def test_an_assess_item_on_a_merged_pr_is_neither_superseded_nor_its_deploy_check():
    # Its subject is the PR, but it is the board's, written after the deploy-check closed:
    # the PR side leaves it alone, and it does not stand in for the deploy-check.
    deploys = merged(12, files=("kubernetes/apps/made-up.yaml",))
    assert what([deploys], [pr_assess_item(12)]) == [("deploy-check", 12, ("merged",))]
    assert what([deploys], [pr_assess_item(12), pr_item("deploy-check", merge_sha=MERGE, is_open=False)]) == []


def test_an_assess_item_on_an_open_pr_changes_nothing_on_it():
    assert what([pr(12)], [pr_assess_item(12)]) == what([pr(12)])


# --- merge ---

MERGING = merging()


def passed(**kw):
    """A ready, green PR whose head carries the verdict `success`."""
    return pr(**{"verdict": "success", **kw})


def passes(**kw):
    """The review the board closed as `pass` on the head."""
    return reviewed_item("pass", item_id="rev00000", **kw)


def merge_item(**kw):
    return pr_item("merge", item_id="mrg00001", **kw)


def test_a_passed_green_pr_gets_a_merge_item():
    action = one([passed()], [passes()], MERGING)
    assert (action.kind, action.why, action.head) == ("merge", ("passed-and-green",), HEAD)
    assert action.item == {"kind": "merge", "repo": HOMELAB, "number": 12, "head_sha": HEAD}


def test_a_merge_item_is_written_once_while_it_is_open():
    assert what([passed()], [passes(), merge_item()], MERGING) == []


def test_a_repo_the_factory_may_not_merge_in_gets_no_merge_item():
    assert what([passed()], [passes()]) == []
    assert merge_block(passed(), [passes()], "", CFG) == "repo-not-merged"


def test_a_satellites_pr_gets_one_too():
    assert kinds([passed(repo=MUSIC)], [passes(repo=MUSIC)], MERGING) == ["merge"]


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"is_draft": True}, "not-ready"),
        ({"checks": "failed"}, "checks-failed"),
        ({"checks": "pending"}, "checks-pending"),
        ({"checks": "none"}, "checks-none"),
        ({"conflicting": True}, "conflict"),
        ({"verdict": None}, "no-verdict"),
        ({"verdict": "failure"}, "no-verdict"),
        ({"verdict": "pending"}, "no-verdict"),
        ({"author": "a-stranger"}, "untrusted-author"),
        ({"from_fork": True}, "untrusted-author"),
        ({"author": "app/some-other-bot"}, "untrusted-author"),
        ({"state": "merged"}, "merged"),
        ({"state": "closed"}, "closed"),
    ],
)
def test_a_condition_that_does_not_hold_blocks_the_merge(change, why):
    assert merge_block(passed(**change), [passes()], "", MERGING) == why
    assert "merge" not in kinds([passed(**change)], [passes()], MERGING)


@pytest.mark.parametrize("change", [{"is_draft": True}, {"checks": "failed"}, {"checks": "pending"}, {"conflicting": True}, {"verdict": "failure"}])
def test_an_open_merge_item_is_superseded_when_a_condition_stops_holding(change):
    found = what([passed(**change)], [passes(), merge_item()], MERGING)
    assert ("supersede", 12, (merge_block(passed(**change), [passes()], "", MERGING),)) in found
    assert "merge" not in [kind for kind, _, _ in found]


def test_a_conflict_github_has_not_computed_blocks_the_merge_item():
    # #3497: with every other condition holding, UNKNOWN writes no merge item.
    assert merge_block(passed(conflict_unknown=True), [passes()], "", MERGING) == "conflict-unknown"
    assert what([passed(conflict_unknown=True)], [passes()], MERGING) == []


def test_a_conflict_github_has_not_computed_leaves_the_open_merge_item_alone():
    # #3497: an UNKNOWN read alone does not supersede it; a decided read does.
    assert what([passed(conflict_unknown=True)], [passes(), merge_item()], MERGING) == []
    assert what([passed(conflicting=True)], [passes(), merge_item()], MERGING) == [("supersede", 12, ("conflict",))]


def test_a_condition_that_stops_holding_still_supersedes_the_merge_item_while_the_conflict_is_not_computed():
    found = what([passed(conflict_unknown=True, checks="failed")], [passes(), merge_item()], MERGING)
    assert found == [("supersede", 12, ("checks-failed",))]


def test_a_merge_item_on_an_old_head_is_superseded_and_the_new_head_waits_for_its_review():
    found = what([passed(head_sha=NEW_HEAD, verdict=None)], [passes(), merge_item()], MERGING)
    assert found == [("supersede", 12, ("head-moved",)), ("review", 12, ("ready-and-green",))]


def test_a_superseded_merge_item_is_written_again_when_the_conditions_hold_again():
    items = [passes(), merge_item(is_open=False, resolution="superseded")]
    assert kinds([passed()], items, MERGING) == ["merge"]


def test_a_success_the_board_has_no_passed_review_for_gets_no_merge_item():
    # The status alone is not enough: the tripwire's case.
    assert merge_block(passed(), [], "", MERGING) == "no-review-record"
    assert merge_block(passed(), [reviewed_item("block", item_id="rev00000")], "", MERGING) == "no-review-record"
    assert merge_block(passed(), [passes(head_sha=NEW_HEAD)], "", MERGING) == "no-review-record"
    assert "merge" not in kinds([passed()], [reviewed_item("block", item_id="rev00000")], MERGING)


DIGESTS = ("kubernetes/made-up/deployment.yaml",)


@pytest.mark.parametrize("author", ["app/renovate", "app/dependabot"])
def test_a_digest_only_dependency_pr_merges_on_its_rule_without_a_review(author):
    assert merge_block(passed(author=author, digest_only=True, files=DIGESTS), [], "", MERGING) is None


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"from_fork": True}, "untrusted-author"),
        # Past 100 files it can't be told whether the bump rolls out through an apply.
        ({"files_complete": False}, "dependency-session"),
        ({"verdict": None}, "no-verdict"),
        ({"checks": "pending"}, "checks-pending"),
        ({"conflicting": True}, "conflict"),
    ],
)
def test_a_dependency_pr_that_is_not_ready_does_not_merge(change, why):
    bump = passed(**{"author": "app/renovate", "digest_only": True, "files": DIGESTS, **change})
    assert merge_block(bump, [], "", MERGING) == why
    assert merge_block(bump, [passes()], "", MERGING) == why


@pytest.mark.parametrize("change", [{"digest_only": False}, {"files_moved": True}])
def test_a_dependency_pr_that_is_not_digest_only_needs_a_passed_review(change):
    bump = passed(**{"author": "app/renovate", "digest_only": True, "files": DIGESTS, "labels": ("update:patch",), **change})
    assert merge_block(bump, [], "", MERGING) == "no-review-record"
    assert merge_block(bump, [reviewed_item("block", item_id="rev00000")], "", MERGING) == "no-review-record"
    assert merge_block(bump, [passes()], "", MERGING) is None


@pytest.mark.parametrize(
    "bump",
    [
        {"author": "app/renovate", "labels": ("update:patch",)},
        {"author": "app/renovate", "labels": ("update:minor",)},
        {"author": "app/dependabot", "title": "Bump made-up from 1.2.3 to 1.3.0"},
    ],
)
def test_a_patch_or_minor_bump_merges_on_a_passed_review(bump):
    assert merge_block(passed(files=DIGESTS, **bump), [passes()], "", MERGING) is None


@pytest.mark.parametrize(
    "bump",
    [
        {"author": "app/renovate", "labels": ("update:major",)},
        {"author": "app/renovate", "labels": ()},
        {"author": "app/renovate", "labels": ("update:patch", "manual-review")},
        {"author": "app/dependabot", "title": "Bump made-up from 1.2.3 to 2.0.0"},
        {"author": "app/dependabot", "title": "Bump the pip group across 1 directory with 3 updates"},
        {"author": "app/dependabot", "title": "Bump python from 3.14-slim to 3.15-slim in /", "files": ("Dockerfile",)},
    ],
)
def test_a_major_or_held_bump_merges_only_on_the_operators_approval(bump):
    found = passed(**{"files": DIGESTS, **bump})
    assert merge_block(found, [passes()], "", MERGING) == "not-approved"
    approved = dataclasses.replace(found, approved_by=frozenset({"sometimeskind"}))
    assert merge_block(approved, [passes()], "", MERGING) is None
    # On a bot's PR the approval of the head is its record where no review closed there (#3737).
    assert merge_block(approved, [], "", MERGING) is None


@pytest.mark.parametrize(
    "bump",
    [
        {"author": "app/renovate", "labels": ("update:patch",)},
        {"author": "app/renovate", "labels": ("update:major",)},
        {"author": "app/dependabot", "title": "Bump made-up from 1.2.3 to 2.0.0"},
    ],
)
def test_the_operators_approval_of_a_bots_head_is_its_record_without_a_review(bump):
    # #3737: a bot PR the operator approved before any review merges on the approval.
    approved = passed(**{"files": DIGESTS, "approved_by": ["sometimeskind"], **bump})
    assert merge_block(approved, [], "", MERGING) is None
    assert merge_block(approved, [], OWNERS[HOMELAB], MERGING) is None
    # Without it, or with someone else's, there is no record.
    for others in ((), ("someone-else",)):
        assert merge_block(dataclasses.replace(approved, approved_by=frozenset(others)), [], "", MERGING) == "no-review-record"
    # Every other condition still holds.
    for change, why in (({"conflicting": True}, "conflict"), ({"checks": "pending"}, "checks-pending"), ({"verdict": None}, "no-verdict")):
        assert merge_block(dataclasses.replace(approved, **change), [], "", MERGING) == why


def test_the_operators_approval_is_the_record_on_a_trusted_authors_pr():
    # homelab#4152: on any PR the approval of the head is its record, as it is for the status
    # (`verdicts.mechanical`), whether no review closed there or one blocked it.
    approved = passed(approved_by=["sometimeskind"])
    assert merge_block(approved, [], "", MERGING) is None
    assert merge_block(approved, [reviewed_item("block", item_id="rev00000")], "", MERGING) is None
    # Someone else's approval is none, and a block on another head is not this head's record.
    assert merge_block(passed(approved_by=["someone-else"]), [reviewed_item("block", item_id="rev00000")], "", MERGING) == "no-review-record"
    # Every other condition still holds.
    for change, why in (({"conflicting": True}, "conflict"), ({"checks": "pending"}, "checks-pending"), ({"verdict": None}, "no-verdict")):
        assert merge_block(dataclasses.replace(approved, **change), [], "", MERGING) == why


def test_an_approved_head_whose_review_blocked_gets_its_success_and_its_merge_item():
    # homelab#4152: the operator approved the head of a trusted author's PR, and its review then
    # closed there as a fixable block. The verdict writer writes the approval's success over
    # the block, and the reconciler writes the merge item: the status and the merge agree.
    block = reviewed_item("block", item_id="rev00000")
    approved = passed(verdict="failure", approved_by=["sometimeskind"])
    (status,) = verdicts.decide([approved], [block], MERGING)
    assert (status.kind, status.why) == ("verdict", ("success",))
    assert status.item["description"] == verdicts.approval_description(HEAD)
    shown = dataclasses.replace(approved, verdict="success")
    assert what([shown], [block], MERGING) == [("merge", 12, ("passed-and-green",))]


@pytest.mark.parametrize("path", ["talos/variables.tf", "hetzner/variables.tf", "helm/cilium-values.yaml"])
def test_a_bump_under_the_session_paths_is_never_the_factorys_to_merge(path):
    cfg = dataclasses.replace(
        MERGING, repos=tuple(dataclasses.replace(repo, session_paths=("talos/", "helm/", "hetzner/")) for repo in MERGING.repos)
    )
    for bump in (
        passed(author="app/renovate", labels=("update:patch",), files=(path,), approved_by=["sometimeskind"]),
        passed(author="app/renovate", digest_only=True, files=(path,), approved_by=["sometimeskind"]),
    ):
        assert merge_block(bump, [passes()], "", cfg) == "dependency-session"
    # A trusted author's change there is not a bump: the usual rules hold.
    assert merge_block(passed(files=(path,)), [passes()], "", cfg) is None


def test_a_trusted_authors_digest_swap_still_needs_its_review():
    # Only the bot's authorship makes a digest trustworthy (verdicts.mechanical).
    assert merge_block(passed(digest_only=True, files=DIGESTS), [], "", MERGING) == "no-review-record"


def test_a_review_that_blocked_a_digest_only_head_counts_over_the_rule():
    bump = passed(author="app/renovate", digest_only=True, files=DIGESTS)
    assert merge_block(bump, [reviewed_item("block", item_id="rev00000")], "", MERGING) == "no-review-record"
    assert merge_block(bump, [passes()], "", MERGING) is None


def test_a_code_owned_digest_only_pr_still_needs_the_operators_approval():
    bump = passed(author="app/renovate", digest_only=True, files=("kubernetes/apps/made-up.yaml",))
    assert merge_block(bump, [], OWNERS[HOMELAB], MERGING) == "not-approved"
    assert merge_block(dataclasses.replace(bump, approved_by=frozenset({"sometimeskind"})), [], OWNERS[HOMELAB], MERGING) is None


def test_a_digest_only_dependency_pr_gets_no_item_while_its_author_is_ignored():
    # The test config ignores Dependabot only; factory.toml ignores both bots.
    assert what([passed(author="app/dependabot", digest_only=True, files=DIGESTS)], [], MERGING) == []


def test_the_review_closed_last_on_the_head_counts():
    earlier = passes(closed_at=NOW - timedelta(hours=3))
    later = reviewed_item("block", item_id="rev00002", closed_at=NOW - timedelta(hours=1))
    assert merge_block(passed(), [earlier, later], "", MERGING) == "no-review-record"


def test_a_code_owned_pr_waits_for_the_operators_approval_of_the_head():
    owned = passed(files=OWNED)
    assert merge_block(owned, [passes()], OWNERS[HOMELAB], MERGING) == "not-approved"
    assert kinds([owned], [passes()], MERGING) == ["pr-approve"]
    assert merge_block(passed(files=OWNED, approved_by=["sometimeskind"]), [passes()], OWNERS[HOMELAB], MERGING) is None
    assert merge_block(passed(files=OWNED, approved_by=["someone-else"]), [passes()], OWNERS[HOMELAB], MERGING) == "not-approved"


def test_over_100_changed_files_count_as_code_owned():
    assert merge_block(passed(files_complete=False), [passes()], "", MERGING) == "not-approved"
    assert merge_block(passed(files_complete=False, approved_by=["sometimeskind"]), [passes()], "", MERGING) is None


def test_the_approval_closes_the_pr_approve_item_and_writes_the_merge_item_in_one_pass():
    approve = pr_item("pr-approve", item_id="apr00001", held_by=RECONCILER)
    found = what([passed(files=OWNED, approved_by=["sometimeskind"])], [passes(), approve], MERGING)
    assert found == [("done", 12, ("approved",)), ("merge", 12, ("passed-and-green",))]


def test_an_open_item_of_the_operators_on_the_pr_holds_the_merge():
    asked = pr_item("pr-approve", item_id="apr00001", held_by=SESSION)
    assert merge_block(passed(), [passes(), asked], "", MERGING) == "operator-item"
    assert what([passed()], [passes(), asked], MERGING) == []
    assert what([passed()], [passes(), asked, merge_item()], MERGING) == [("supersede", 12, ("operator-item",))]


def test_a_refused_merges_item_settles_the_head():
    refused = pr_item("pr-merge", item_id="prm00001", held_by=RECONCILER)
    assert merge_block(passed(), [passes(), refused], "", MERGING) == "refused"
    # The pass after the refusal: the merge item goes, and none is written for this head.
    assert what([passed()], [passes(), refused, merge_item()], MERGING) == [("supersede", 12, ("refused",))]
    assert what([passed()], [passes(), refused], MERGING) == []


@pytest.mark.parametrize("resolution", ["rejected", "superseded", "done"])
def test_a_closed_pr_merge_item_on_the_head_still_settles_it(resolution):
    closed = pr_item("pr-merge", item_id="prm00001", held_by=RECONCILER, is_open=False, resolution=resolution)
    assert what([passed()], [passes(), closed], MERGING) == []


def test_a_pr_merge_item_someone_else_wrote_on_the_head_leaves_the_merge_to_the_operator():
    asked = pr_item("pr-merge", item_id="prm00001", held_by=SESSION)
    assert merge_block(passed(), [passes(), asked], "", MERGING) == "operator-merges"


def test_a_pr_merge_item_on_an_older_head_settles_nothing():
    old = pr_item("pr-merge", item_id="prm00001", held_by=RECONCILER, is_open=False, resolution="superseded", head_sha=NEW_HEAD)
    assert kinds([passed()], [passes(), old], MERGING) == ["merge"]


def test_the_reconcilers_pr_merge_item_is_superseded_when_the_head_moves_or_the_pr_is_a_draft():
    refused = pr_item("pr-merge", item_id="prm00001", held_by=RECONCILER)
    assert ("supersede", 12, ("head-moved",)) in what([pr(head_sha=NEW_HEAD, checks="pending")], [refused], MERGING)
    assert what([passed(is_draft=True)], [passes(), refused], MERGING) == [("supersede", 12, ("not-ready",))]
    # The operator's approval closes a pr-approve item, never a pr-merge item.
    assert what([passed(approved_by=["sometimeskind"])], [passes(), refused], MERGING) == []


def test_a_session_written_pr_merge_item_is_left_alone():
    asked = pr_item("pr-merge", item_id="prm00001", held_by=SESSION)
    assert what([pr(head_sha=NEW_HEAD, checks="pending")], [asked], MERGING) == []
    assert kinds([merged()], [asked, pr_item("deploy-check", item_id="dep00001")], MERGING) == []


def test_the_merge_closes_the_merge_item_and_the_refused_item_as_done():
    items = [merge_item(), pr_item("pr-merge", item_id="prm00001", held_by=RECONCILER), pr_item("deploy-check", item_id="dep00001")]
    actions = decide([merged()], items, OWNERS, MERGING)
    assert [(action.kind, action.item_id, action.why) for action in actions] == [
        ("done", "mrg00001", ("merged",)),
        ("done", "prm00001", ("merged",)),
    ]


def test_a_pr_closed_unmerged_supersedes_its_merge_item():
    found = decide([pr(state="closed")], [merge_item()], OWNERS, MERGING)
    assert [(action.kind, action.item_id, action.why) for action in found] == [("supersede", "mrg00001", ("closed",)), ("pr-decision", None, ("closed-unmerged",))]


# --- every PR approved (2026-11-29, until the stages read alert state and Loki) ---

EVERY_PR = dataclasses.replace(MERGING, approve_every_pr=True)


def test_with_every_pr_approved_a_pr_on_no_code_owned_path_gets_a_pr_approve_item():
    (approve,) = decide([pr(files=("kubernetes/made-up/app.yaml",), issues=(101,))], [passes()], OWNERS, EVERY_PR)
    assert (approve.kind, approve.why) == ("pr-approve", ("every-pr",))
    assert "alert state and Loki" in approve.item["summary"] and approve.item["ticket"] == {"repo": HOMELAB, "number": 101}


def test_with_every_pr_approved_a_code_owned_pr_still_names_its_paths():
    approve = decide([pr(files=OWNED)], [passes()], OWNERS, EVERY_PR)[0]
    assert approve.why == ("code-owned",) and "/kubernetes/apps/" in approve.item["summary"]


def test_with_every_pr_approved_a_passed_pr_is_not_merged_until_the_operator_approves():
    plain = passed(files=("kubernetes/made-up/app.yaml",))
    assert merge_block(plain, [passes()], "", MERGING) is None
    assert merge_block(plain, [passes()], "", EVERY_PR) == "not-approved"
    approved = passed(files=("kubernetes/made-up/app.yaml",), approved_by=["sometimeskind"])
    assert merge_block(approved, [passes()], "", EVERY_PR) is None


class Asked:
    def __init__(self, refuse=()):
        self.asked, self.refuse = [], set(refuse)

    def request_review(self, repo, number, login):
        if number in self.refuse:
            raise RuntimeError("gh: HTTP 422")
        self.asked.append((repo, number, login))


def test_every_pr_approve_item_written_asks_the_operator_for_a_review():
    reviews = [passes(), reviewed_item("pass", 13, item_id="rev00013")]
    actions = decide([pr(number=12, files=OWNED), pr(number=13, files=("docs/a-note.md",))], reviews, OWNERS, EVERY_PR)
    github = Asked()
    assert request_reviews(actions, github, "sometimeskind", write=True) == (2, [])
    assert github.asked == [(HOMELAB, 12, "sometimeskind"), (HOMELAB, 13, "sometimeskind")]


def test_no_review_is_asked_for_without_a_pr_approve_item_or_in_a_dry_run():
    github = Asked()
    # A review item only: the PR is on no code-owned path and every PR is not approved.
    assert request_reviews(decide([pr(files=("docs/a-note.md",))], [], OWNERS, CFG), github, "sometimeskind", write=True) == (0, [])
    assert request_reviews(decide([pr(files=OWNED)], [], OWNERS, CFG), github, "sometimeskind", write=False) == (0, [])
    assert github.asked == []


def test_a_refused_review_request_is_an_error_and_the_rest_are_asked():
    reviews = [passes(), reviewed_item("pass", 13, item_id="rev00013")]
    actions = decide([pr(number=12, files=OWNED), pr(number=13, files=OWNED)], reviews, OWNERS, CFG)
    github = Asked(refuse={12})
    asked, errors = request_reviews(actions, github, "sometimeskind", write=True)
    assert asked == 1 and github.asked == [(HOMELAB, 13, "sometimeskind")]
    assert len(errors) == 1 and "review request" in errors[0] and "HTTP 422" in errors[0]


# --- urgent (#3460) ---


def urgent_assess(number=101, **kw):
    """An issue's assess item, urgent: the board wrote it for an alert, or the operator bumped it."""
    return assess_item(number, item_id="ass00001", **kw) | {"urgent": True}


DEPLOYS = ("kubernetes/made-up/app.yaml",)


def test_a_pr_for_an_issue_with_an_open_urgent_item_gets_an_urgent_review():
    action = one([pr(issues=(101,))], [urgent_assess(101)])
    assert (action.kind, action.urgent) == ("review", True)
    # Held by a run, it is still open.
    assert one([pr(issues=(101,))], [urgent_assess(101, held_by="run:assess-1")]).urgent is True


def test_a_pr_for_an_issue_without_an_open_urgent_item_gets_an_ordinary_review():
    ordinary = assess_item(101, item_id="ass00001") | {"urgent": False}
    assert one([pr(issues=(101,))], [ordinary]).urgent is False
    assert one([pr(issues=(101,))], [urgent_assess(101, is_open=False)]).urgent is False
    # Another issue's urgent item, or none referenced.
    assert one([pr(issues=(102,))], [urgent_assess(101)]).urgent is False
    assert one([pr()], [urgent_assess(101)]).urgent is False


def operator_item(number=101, *, urgent=True, kind="decision"):
    """One of the operator's open items on an issue, as `list_items` returns it."""
    return {"id": "oper0001", "kind": kind, "open": True, "urgent": urgent, "fields": {"ticket": {"repo": HOMELAB, "number": number}}}


def test_an_urgent_item_of_the_operators_on_the_issue_makes_the_review_urgent():
    # A decision the board wrote urgent, or one the operator bumped: not in the pipeline read.
    (action,) = decide([pr(issues=(101,))], [], OWNERS, CFG, operator_items=[operator_item(101)])
    assert (action.kind, action.urgent) == ("review", True)


def test_an_ordinary_item_of_the_operators_or_one_on_another_issue_leaves_the_review_ordinary():
    for items in ([operator_item(101, urgent=False)], [operator_item(102)], []):
        (action,) = decide([pr(issues=(101,))], [], OWNERS, CFG, operator_items=items)
        assert action.urgent is False


def test_an_urgent_assess_item_on_a_pr_names_no_issue():
    assert one([pr(issues=(101,))], [pr_assess_item(202)]).urgent is False


def test_a_pr_from_an_urgent_work_item_gets_an_urgent_review():
    # Its run is still on it (it marks the PR ready, then closes) or closed naming the PR.
    assert one([loop_pr()], [work_item(101, urgent=True, held_by="run:work-1")]).urgent is True
    assert one([loop_pr()], [work_item(101, urgent=True, is_open=False, pr=12)]).urgent is True


def test_a_pr_from_an_ordinary_work_item_gets_an_ordinary_review():
    assert one([loop_pr()], [work_item(101, held_by="run:work-1")]).urgent is False
    assert one([loop_pr()], [work_item(101, is_open=False, pr=12)]).urgent is False


def test_an_urgent_work_item_of_another_pr_leaves_the_review_ordinary():
    # The issue's earlier PR, an open item of another issue, and one of the issue in another repo.
    earlier = work_item(101, urgent=True, is_open=False, pr=11)
    other = work_item(102, item_id="wrk00002", urgent=True, held_by="run:work-1")
    satellite = work_item(101, item_id="wrk00003", urgent=True, held_by="run:work-2", repo=MUSIC)
    assert one([loop_pr()], [earlier, other, satellite]).urgent is False
    # Someone else's PR on a branch of that name is not the run's.
    assert one([pr(head_ref="fix/loop-101")], [work_item(101, urgent=True, held_by="run:work-1")]).urgent is False


def test_an_urgent_continuation_item_makes_the_re_review_urgent():
    continuation = pr_item("work", item_id="wrk00004", is_open=False, cause="review-block") | {"urgent": True}
    assert one([loop_pr(head_sha=NEW_HEAD)], [continuation]).urgent is True


def test_the_merge_and_deploy_check_items_of_an_urgent_pr_are_urgent_too():
    action = one([passed(issues=(101,))], [passes(), urgent_assess(101)], MERGING)
    assert (action.kind, action.urgent) == ("merge", True)
    assert one([passed(issues=(101,))], [passes()], MERGING).urgent is False
    check = one([merged(issues=(101,), files=DEPLOYS)], [urgent_assess(101)])
    assert (check.kind, check.closed_as, check.urgent) == ("deploy-check", None, True)
    assert one([merged(issues=(101,), files=DEPLOYS)]).urgent is False
    # The work item closed naming the PR still says where it came from after the merge.
    from_work = merged(author=APP, head_ref="fix/loop-101", files=DEPLOYS)
    assert one([from_work], [work_item(101, urgent=True, is_open=False, pr=12)]).urgent is True


def test_a_digest_only_bump_on_an_unsettled_head_does_not_merge_on_its_rule():
    # #3402: the merge script asks merge_block on its own read, where _bot_writes' guard
    # does not apply. The rule refuses the head, so it needs a review record like any other.
    bump = passed(author="app/renovate", digest_only=True, files=DIGESTS)
    assert merge_block(bump, [], "", MERGING) is None
    assert merge_block(dataclasses.replace(bump, head_unsettled=True), [], "", MERGING) == "no-review-record"


def repo_every_pr(name):
    """MERGING with the repo's own approve_every_pr set (homelab#3254: factory-board)."""
    repos = type(MERGING.repos)(dataclasses.replace(repo, approve_every_pr=repo.name == name) for repo in MERGING.repos)
    return dataclasses.replace(MERGING, repos=repos)


def test_a_repos_own_every_pr_holds_a_passed_pr_with_no_codeowners_until_approved():
    # The gate must not rest on the repo's CODEOWNERS: an empty one still needs the approval.
    plain = passed(files=("kubernetes/made-up/app.yaml",))
    assert merge_block(plain, [passes()], "", repo_every_pr(HOMELAB)) == "not-approved"
    approved = passed(files=("kubernetes/made-up/app.yaml",), approved_by=["sometimeskind"])
    assert merge_block(approved, [passes()], "", repo_every_pr(HOMELAB)) is None


def test_a_repos_own_every_pr_writes_a_pr_approve_item_that_names_the_repo():
    (approve,) = decide([pr(files=("kubernetes/made-up/app.yaml",), issues=(101,))], [passes()], {}, repo_every_pr(HOMELAB))
    assert (approve.kind, approve.why) == ("pr-approve", ("every-pr",))
    assert f"Every PR in {HOMELAB}" in approve.item["summary"] and "Loki" not in approve.item["summary"]


def test_another_repos_every_pr_leaves_this_repo_to_its_codeowners():
    plain = passed(files=("kubernetes/made-up/app.yaml",))
    assert merge_block(plain, [passes()], "", repo_every_pr("sometimeskind/factory-board")) is None


# --- the satellite chain (#3978) ---
# A chained merge goes live through Renovate's digest PR in homelab: its deploy check waits for
# that PR's, and is written closed with its outcome. What `chain.read` found comes in `links`.

BOARD = "sometimeskind/factory-board"
RENOVATE = "app/renovate"
CHAINED = config(
    repos=(*CFG.repos, Repo(BOARD, deploys_through=HOMELAB)),
    chain=Chain(
        images=(
            ChainImage("music-pipeline", MUSIC, "CI"),
            ChainImage("music-mcp", MUSIC, "CI"),
            ChainImage("goimapnotify", HOMELAB, "goimapnotify", "docker/goimapnotify/"),
        ),
        outside=("proton-bridge", "factory-board"),
    ),
)
SOURCE = (MUSIC, 7)


def satellite(number=7, **kw):
    """A merged music-pipeline PR, an hour ago: every merge there builds its two images."""
    kw.setdefault("merged_at", NOW - timedelta(hours=1))
    kw.setdefault("files", ("src/made_up.py",))
    return merged(number, repo=MUSIC, issues=(101,), **kw)


def digest_pr(number=30, *, state="merged", **kw):
    """Renovate's digest PR in homelab, merged half an hour ago unless open."""
    kw.setdefault("files", ("kubernetes/music/music-pipeline.yaml",))
    if state == "open":
        return pr(number, author=RENOVATE, head_ref="renovate/image-digests", **kw)
    kw.setdefault("merged_at", NOW - timedelta(minutes=30))
    return merged(number, author=RENOVATE, head_ref="renovate/image-digests", **kw)


def closed_check(outcome="unhealthy", number=30, *, item_id="chk00030", resolution="done", **result):
    """A digest PR's deploy-check a run closed with a deploy outcome."""
    item = pr_item("deploy-check", number, item_id=item_id, is_open=False, resolution=resolution)
    item["result"] = {"outcome": outcome, "summary": "made up", **result}
    return item


def chained(prs, items=(), *, carriers=None, builds=None, now=NOW, cfg=CHAINED, repo=MUSIC, **more):
    """The actions on `repo`'s PRs, with `links` as `chain.read` would find them."""
    links = chain.Links(carriers=carriers or {}, builds=builds or {})
    return [action for action in decide(list(prs), list(items), OWNERS, cfg, now=now, links=links, **more) if action.repo == repo]


def test_a_chained_satellite_merge_writes_no_deploy_check_at_the_merge():
    # So nothing wakes assess on its issue before the image is live.
    assert chained([satellite()]) == []
    assert chained([satellite()], builds={SOURCE: BUILT}) == []
    assert chained([satellite()], builds={SOURCE: BUILDING}) == []


@pytest.mark.parametrize("outcome", ["healthy", "unhealthy", "stuck"])
def test_the_waiting_check_is_written_closed_with_the_digest_prs_outcome_and_carried_by(outcome):
    (action,) = chained([satellite(), digest_pr()], [closed_check(outcome)], carriers={SOURCE: ((HOMELAB, 30),)})
    assert (action.kind, action.why, action.closed_as, action.carried_by) == ("deploy-check", ("carried",), outcome, "chk00030")
    assert action.item == {"kind": "deploy-check", "repo": MUSIC, "number": 7, "merge_sha": MERGE, "issues": [{"repo": HOMELAB, "number": 101}]}
    assert action.not_before is None


def test_one_digest_pr_carrying_two_merges_closes_both_checks():
    carriers = {SOURCE: ((HOMELAB, 30),), (MUSIC, 8): ((HOMELAB, 30),)}
    actions = chained([satellite(), satellite(8), digest_pr()], [closed_check("healthy")], carriers=carriers)
    assert [(a.number, a.closed_as, a.carried_by) for a in actions] == [(7, "healthy", "chk00030"), (8, "healthy", "chk00030")]


def test_the_waiting_check_waits_while_the_digest_prs_check_is_open_or_not_written():
    carriers = {SOURCE: ((HOMELAB, 30),)}
    still_open = pr_item("deploy-check", 30, item_id="chk00030")
    assert chained([satellite(), digest_pr()], [still_open], carriers=carriers) == []
    assert chained([satellite(), digest_pr()], [], carriers=carriers) == []


def test_an_open_digest_pr_that_carries_the_merge_holds_its_check_past_the_digest_wait():
    late = satellite(merged_at=NOW - timedelta(hours=5))
    assert chained([late, digest_pr(state="open")], carriers={SOURCE: ((HOMELAB, 30),)}, builds={SOURCE: BUILT}) == []


@pytest.mark.parametrize(
    "first",
    [
        closed_check("healthy", resolution="superseded"),
        # A record no run closed: the board lets none carry another (factory-board#55).
        closed_check("healthy", carried_by="chk00001"),
        closed_check("nothing-to-deploy"),
    ],
)
def test_a_carrier_whose_check_gave_no_outcome_passes_to_the_next_merged_one(first):
    earlier = digest_pr(30, merged_at=NOW - timedelta(minutes=50))
    later = digest_pr(31, merged_at=NOW - timedelta(minutes=20))
    items = [first, closed_check("unhealthy", 31, item_id="chk00031")]
    (action,) = chained([satellite(), earlier, later], items, carriers={SOURCE: ((HOMELAB, 30), (HOMELAB, 31))})
    assert (action.closed_as, action.carried_by) == ("unhealthy", "chk00031")


def test_the_earliest_merged_carrier_decides_while_its_check_is_open():
    earlier = digest_pr(30, merged_at=NOW - timedelta(minutes=50))
    later = digest_pr(31, merged_at=NOW - timedelta(minutes=20))
    items = [pr_item("deploy-check", 30, item_id="chk00030"), closed_check("healthy", 31, item_id="chk00031")]
    assert chained([satellite(), earlier, later], items, carriers={SOURCE: ((HOMELAB, 30), (HOMELAB, 31))}) == []


def test_a_satellite_merge_no_build_ran_for_is_nothing_to_deploy_after_the_grace():
    (action,) = chained([satellite()], builds={SOURCE: NO_BUILD})
    assert (action.kind, action.why, action.closed_as, action.carried_by) == ("deploy-check", ("nothing-to-deploy",), "nothing-to-deploy", None)
    # GitHub may not have created the run yet.
    assert chained([satellite(merged_at=NOW - timedelta(minutes=5))], builds={SOURCE: NO_BUILD}) == []


def test_a_failed_build_is_a_decision_for_the_operator_once():
    (action,) = chained([satellite()], builds={SOURCE: BUILD_FAILED})
    assert (action.kind, action.why, action.item_key) == ("chain-decision", ("chain-build-failed",), "chain-build:music-pipeline:7")
    assert action.item["kind"] == "decision" and len(action.item["options"]) == 2
    assert action.item["ticket"] == {"repo": HOMELAB, "number": 101}
    assert "music-pipeline, music-mcp" in action.item["summary"] and len(action.item["summary"]) <= 500
    written = {"id": "dec00001", "kind": "decision", "key": "chain-build:music-pipeline:7", "open": True, "fields": {}}
    assert chained([satellite()], [written], builds={SOURCE: BUILD_FAILED}) == []


def test_a_built_image_no_digest_pr_carries_within_three_hours_is_a_decision():
    assert chained([satellite(merged_at=NOW - timedelta(hours=2))], builds={SOURCE: BUILT}) == []
    (action,) = chained([satellite(merged_at=NOW - timedelta(hours=3))], builds={SOURCE: BUILT})
    assert (action.kind, action.why, action.item_key) == ("chain-decision", ("chain-no-digest-pr",), "chain-digest:music-pipeline:7")
    assert "Renovate has opened no digest PR for the image" in action.item["summary"]
    written = {"id": "dec00001", "kind": "decision", "key": "chain-digest:music-pipeline:7", "open": False, "fields": {}}
    assert chained([satellite(merged_at=NOW - timedelta(hours=3))], [written], builds={SOURCE: BUILT}) == []


def test_a_build_not_read_or_still_running_waits_however_long():
    late = satellite(merged_at=NOW - timedelta(hours=5))
    assert chained([late]) == []
    assert chained([late], builds={SOURCE: BUILDING}) == []


CHAIN_DECISION_KEYS = ["chain-digest:music-pipeline:7", "chain-build:music-pipeline:7"]


def closes(actions):
    """(kind, item ID, why) of each action."""
    return [(action.kind, action.item_id, action.why) for action in actions]


@pytest.mark.parametrize("key", CHAIN_DECISION_KEYS)
@pytest.mark.parametrize("carrying", ["open", "merged, its check open", "merged, its check not written"])
def test_a_chain_decision_is_superseded_once_a_digest_pr_carries_the_merge(key, carrying):
    # Renovate's digest PR came after the decision (homelab#4140): the wait it asked about is
    # over, and the merge's check now waits for that PR's, as any carried merge's.
    late = satellite(merged_at=NOW - timedelta(hours=5))
    carrier = digest_pr(state="open") if carrying == "open" else digest_pr()
    items = [decision_item(key)] + ([pr_item("deploy-check", 30, item_id="chk00030")] if carrying == "merged, its check open" else [])
    assert closes(chained([late, carrier], items, carriers={SOURCE: ((HOMELAB, 30),)})) == [("supersede", "dec00001", ("carried",))]


@pytest.mark.parametrize("key", CHAIN_DECISION_KEYS)
def test_a_chain_decision_is_superseded_before_the_carried_check_is_written(key):
    late = satellite(merged_at=NOW - timedelta(hours=5))
    found = chained([late, digest_pr()], [decision_item(key), closed_check("healthy")], carriers={SOURCE: ((HOMELAB, 30),)})
    assert [(action.kind, action.item_id, action.closed_as) for action in found] == [
        ("supersede", "dec00001", None),
        ("deploy-check", None, "healthy"),
    ]


@pytest.mark.parametrize("key", CHAIN_DECISION_KEYS)
def test_a_chain_decision_left_open_after_the_merges_check_was_written_is_superseded(key):
    # `chain.read` reads no link once the merge's check is written: the check is the carry.
    late = satellite(merged_at=NOW - timedelta(hours=5))
    check = pr_item("deploy-check", 7, repo=MUSIC, item_id="chk00007", is_open=False, merge_sha=MERGE)
    assert closes(chained([late], [decision_item(key), check])) == [("supersede", "dec00001", ("carried",))]


@pytest.mark.parametrize("key", CHAIN_DECISION_KEYS)
def test_a_chain_decision_stays_while_no_digest_pr_carries_the_merge(key):
    late = satellite(merged_at=NOW - timedelta(hours=5))
    build = BUILD_FAILED if key.startswith("chain-build") else BUILT
    assert chained([late], [decision_item(key)], builds={SOURCE: build}) == []


@pytest.mark.parametrize("decision", [decision_item(CHAIN_DECISION_KEYS[0], is_open=False), decision_item(CHAIN_DECISION_KEYS[0], held_by=RUN)])
def test_a_chain_decision_answered_or_held_by_a_run_is_left_alone(decision):
    late = satellite(merged_at=NOW - timedelta(hours=5))
    assert chained([late, digest_pr(state="open")], [decision], carriers={SOURCE: ((HOMELAB, 30),)}) == []


def test_a_homelab_pr_that_changes_a_chained_images_docker_dir_is_chained_as_a_whole():
    change = merged(12, files=("docker/goimapnotify/Dockerfile", "kubernetes/goimapnotify/goimapnotify.yaml"), issues=(101,))
    assert chained([change], repo=HOMELAB) == []
    (action,) = chained([change, digest_pr()], [closed_check("healthy")], carriers={(HOMELAB, 12): ((HOMELAB, 30),)}, repo=HOMELAB)
    assert (action.number, action.closed_as, action.carried_by) == (12, "healthy", "chk00030")


def test_a_homelab_pr_whose_image_no_build_ran_for_has_its_check_as_before():
    change = merged(12, files=("docker/goimapnotify/README.md", "kubernetes/goimapnotify/goimapnotify.yaml"))
    (action,) = chained([change], builds={(HOMELAB, 12): NO_BUILD}, repo=HOMELAB)
    assert (action.kind, action.why, action.closed_as) == ("deploy-check", ("merged",), None)


@pytest.mark.parametrize(
    "files, why",
    [
        (("docker/proton-bridge/Dockerfile",), "nothing-to-deploy"),
        (("docker/proton-bridge/Dockerfile", "kubernetes/proton-bridge/proton-bridge.yaml"), "merged"),
    ],
)
def test_a_homelab_pr_that_changes_only_proton_bridge_keeps_todays_check(files, why):
    (action,) = chained([merged(12, files=files)], repo=HOMELAB)
    assert (action.kind, action.why) == ("deploy-check", (why,))


def test_a_satellite_outside_the_chain_is_still_deploying_through_homelab():
    (action,) = chained([merged(9, repo=BOARD)], repo=BOARD)
    assert (action.closed_as, action.why) == ("deploys-through-homelab", ("deploys-through-homelab",))


def test_a_homelab_bump_waiting_for_its_digest_pr_holds_no_turn():
    # The digest PR is a bump in homelab too: held behind the merged one, it would never merge.
    cfg = dataclasses.replace(CHAINED, repos=tuple(dataclasses.replace(repo, merge=True) for repo in CHAINED.repos))
    bump = merged(40, author=RENOVATE, head_ref="renovate/goimapnotify", files=("docker/goimapnotify/Dockerfile",))
    waiting = digest_pr(31, state="open", head_sha=NEW_HEAD, digest_only=True, verdict="success")
    assert [(a.kind, a.number) for a in chained([bump, waiting], cfg=cfg, repo=HOMELAB)] == [("merge", 31)]
    # A merged bump that deploys itself holds the merges until its own check closes, as before.
    plain = merged(40, author=RENOVATE, head_ref="renovate/a-chart", files=("kubernetes/made-up/app.yaml",))
    assert [(a.kind, a.number) for a in chained([plain, waiting], cfg=cfg, repo=HOMELAB)] == [("deploy-check", 40)]


# --- an incident's pause and the digest PRs (homelab#4654) ---
# `incident` has the PRs the pause lets merge, as the tick makes it: the fix's, here SOURCE, and
# the digest PRs that carry one.

CARRIES = [{"repo": MUSIC, "number": 7}, {"repo": MUSIC, "number": 8}]
MERGING = dataclasses.replace(CHAINED, repos=tuple(dataclasses.replace(repo, merge=True) for repo in CHAINED.repos))


@pytest.mark.parametrize("state, kind", [("open", "review"), ("merged", "deploy-check")])
def test_a_digest_prs_review_and_deploy_check_name_the_merges_it_carries(state, kind):
    carriers = {(MUSIC, 8): ((HOMELAB, 30),), SOURCE: ((HOMELAB, 30),)}
    (action,) = chained([satellite(), satellite(8), digest_pr(state=state)], carriers=carriers, repo=HOMELAB)
    assert (action.kind, action.closed_as, action.item["carries"]) == (kind, None, CARRIES)
    # One that carries no merge has no such field.
    (action,) = chained([satellite(), satellite(8), digest_pr(state=state)], repo=HOMELAB)
    assert action.kind == kind and "carries" not in action.item


def test_a_digest_prs_merge_item_names_no_merges():
    # The board takes `carries` on a review and a deploy check only.
    ready = digest_pr(state="open", digest_only=True, verdict="success")
    (action,) = chained([satellite(), ready], carriers={SOURCE: ((HOMELAB, 30),)}, cfg=MERGING, repo=HOMELAB)
    assert action.kind == "merge" and "carries" not in action.item


def test_the_carried_merges_named_are_at_most_what_the_board_takes():
    carriers = {(MUSIC, number): ((HOMELAB, 30),) for number in range(1, 61)}
    (action,) = chained([digest_pr()], carriers=carriers, repo=HOMELAB)
    assert len(action.item["carries"]) == 50


def another_bump(state="open"):
    """A bump of homelab that carries nothing: open and ready to merge, or merged an hour ago."""
    made = {"author": RENOVATE, "head_ref": "renovate/a-chart", "files": ("kubernetes/made-up/app.yaml",)}
    return pr(20, digest_only=True, verdict="success", **made) if state == "open" else merged(20, **made)


def fix_lane(prs, items=(), *, incident=True, **more):
    """What homelab's bumps get beside the digest PR #31, ready to merge, that carries the fix."""
    fix = digest_pr(31, state="open", head_sha=NEW_HEAD, digest_only=True, verdict="success")
    let_through = frozenset({SOURCE, (HOMELAB, 30), (HOMELAB, 31)}) if incident else None
    found = chained(
        [satellite(), fix, *prs], items, carriers={SOURCE: ((HOMELAB, 30), (HOMELAB, 31))}, cfg=MERGING, repo=HOMELAB, incident=let_through, **more
    )
    return [(action.kind, action.number) for action in found]


CHECK = {"item_id": "chk00020", "merge_sha": MERGE}


@pytest.mark.parametrize(
    "bump, items",
    [
        (another_bump(), [pr_item("merge", 20, item_id="mrg00020")]),
        (another_bump("merged"), [pr_item("deploy-check", 20, **CHECK)]),
    ],
    ids=["open-merge-item", "open-deploy-check"],
)
def test_a_bump_an_incidents_pause_stops_does_not_hold_the_fixs_digest_pr(bump, items):
    assert fix_lane([bump], items, incident=False) == []
    assert fix_lane([bump], items) == [("merge", 31)]


def test_a_merged_bump_with_no_deploy_check_yet_does_not_hold_the_fixs_digest_pr():
    assert fix_lane([another_bump("merged")], incident=False) == [("deploy-check", 20)]
    assert fix_lane([another_bump("merged")]) == [("deploy-check", 20), ("merge", 31)]


def test_the_fixs_digest_pr_goes_before_an_older_bump_an_incidents_pause_stops():
    assert fix_lane([another_bump()], incident=False) == [("merge", 20)]
    assert fix_lane([another_bump()]) == [("merge", 31)]


UNHEALTHY = {
    "id": "ass00020", "kind": "assess", "subject": f"pr {HOMELAB}#20", "open": True, "held_by": None,
    "fields": {"kind": "assess", "issue": None, "pr": {"repo": HOMELAB, "number": 20}, "note": None},
}


@pytest.mark.parametrize(
    "bump, items",
    [
        # A run is checking it, so it is not stopped.
        (another_bump("merged"), [pr_item("deploy-check", 20, held_by=RUN, **CHECK)]),
        # Found unhealthy: assess is about to file the issue that holds the repo.
        (another_bump("merged"), [pr_item("deploy-check", 20, is_open=False, **CHECK), UNHEALTHY]),
        # The fix's own earlier digest PR, whose deploy check the pause lets start.
        (digest_pr(30), [pr_item("deploy-check", 30, item_id="chk00030", merge_sha=MERGE)]),
    ],
    ids=["being-checked", "unhealthy", "the-fixs-own"],
)
def test_a_bump_an_incidents_pause_does_not_stop_still_holds_the_lane(bump, items):
    assert fix_lane([bump], items) == []


def test_a_held_repo_stays_held_under_an_incidents_pause():
    assert fix_lane([], held=frozenset({HOMELAB})) == []


def test_an_incidents_pause_frees_the_lane_for_no_other_bump():
    # The fix's digest PR waits for its checks: the bump beside the merged one waits as before.
    pending = digest_pr(31, state="open", head_sha=NEW_HEAD, digest_only=True, checks="pending")
    items = [pr_item("deploy-check", 30, item_id="chk00030", merge_sha=MERGE)]
    merged_before = dataclasses.replace(another_bump("merged"), number=30)
    let_through = frozenset({SOURCE, (HOMELAB, 31)})
    found = chained(
        [satellite(), pending, merged_before, another_bump()], items, carriers={SOURCE: ((HOMELAB, 31),)}, cfg=MERGING, repo=HOMELAB,
        incident=let_through,
    )
    assert found == []

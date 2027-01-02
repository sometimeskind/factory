"""The reconciler's items for a dependency bot's PR (#3001, "Dependency and bot PRs"): which
bumps are reviewed (each that may start, #4038), which one of a repo merges, what each kind of
bump gets, and what the operator is asked.

The test config ignores Dependabot only, so these use Renovate."""

import asyncio
import dataclasses
import json
from datetime import timedelta

import pytest
from helpers_factory import (
    HEAD,
    HOMELAB,
    MERGE,
    MUSIC,
    NEW_HEAD,
    NOW,
    FakeBoard,
    issue,
    merging,
    pr,
    pr_item,
    reviewed_item,
)

from factory.orchestrator import dependencies
from factory.orchestrator.dependencies import holds
from factory.orchestrator.github import GitHubError
from factory.orchestrator.pull_requests import (
    BLOCK_OPTIONS,
    alongside,
    ask_rebases,
    asked_rebases,
    decide,
)
from factory.orchestrator.reconciler import RECONCILER, Action, apply

CFG = dataclasses.replace(
    merging(),
    repos=tuple(dataclasses.replace(repo, session_paths=("talos/",)) if repo.name == HOMELAB else repo for repo in merging().repos),
)
OWNERS = {HOMELAB: "/kubernetes/apps/ @sometimeskind\n/talos/ @sometimeskind\n", MUSIC: ""}
MANIFEST = ("kubernetes/made-up/deployment.yaml",)


def bump(number=12, **kw):
    """A ready, green Renovate patch bump, not digest-only."""
    kw.setdefault("labels", ("update:patch",))
    return pr(number, **{"author": "app/renovate", "head_ref": f"renovate/made-up-{number}", "files": MANIFEST, **kw})


def merged_bump(number, **kw):
    return bump(number, state="merged", merged_at=NOW - timedelta(hours=1), closed_at=NOW - timedelta(hours=1), merge_sha=MERGE, **kw)


def actions(prs, items=(), cfg=CFG):
    return decide(list(prs), list(items), OWNERS, cfg)


def what(prs, items=(), cfg=CFG):
    return [(action.kind, action.number, action.why) for action in actions(prs, items, cfg)]


def test_a_patch_bump_that_may_start_gets_a_review_item():
    assert what([bump()]) == [("review", 12, ("dependency",))]


def test_a_digest_only_bump_gets_its_merge_item_without_a_review():
    found = bump(digest_only=True, verdict="success")
    assert what([found]) == [("merge", 12, ("passed-and-green",))]


def test_every_bump_that_may_start_gets_its_review():
    # #4038: no lane for reviews; the dispatcher's queue ranks them with every other review.
    found = what([bump(13), bump(12), bump(14, repo=MUSIC)])
    assert found == [("review", 12, ("dependency",)), ("review", 13, ("dependency",)), ("review", 14, ("dependency",))]


@pytest.mark.parametrize(
    "change",
    [{"is_draft": True}, {"checks": "pending"}, {"checks": "failed"}, {"conflicting": True}],
)
def test_a_bump_that_cant_start_gets_no_review_and_the_next_does(change):
    assert what([bump(12, **change), bump(13)]) == [("review", 13, ("dependency",))]


def test_an_open_review_on_one_bump_holds_no_other_bumps_review():
    items = [pr_item("review", 12, item_id="rev00012")]
    assert what([bump(12), bump(13)], items) == [("review", 13, ("dependency",))]


def passed(number=12, **kw):
    """A bump whose review passed on its head, with the success the writer wrote for it."""
    return bump(number, verdict="success", **kw)


def passes(number=12):
    """The review the board closed as pass on a bump's head."""
    return reviewed_item("pass", number, item_id=f"rev{number:05d}")


def test_a_passed_bump_gets_its_merge_item_beside_the_others_reviews():
    assert what([bump(12), passed(13)], [passes(13)]) == [("review", 12, ("dependency",)), ("merge", 13, ("passed-and-green",))]


def test_a_merged_bump_holds_the_repos_merges_until_its_deploy_check_closes():
    done = merged_bump(11)
    assert [kind for kind, number, _ in what([done, passed(12)], [passes(12)]) if number == 12] == []
    checking = [pr_item("deploy-check", 11, item_id="dc000011", merge_sha=MERGE), passes(12)]
    assert what([done, passed(12)], checking) == []
    closed = [pr_item("deploy-check", 11, item_id="dc000011", is_open=False, merge_sha=MERGE), passes(12)]
    assert what([done, passed(12)], closed) == [("merge", 12, ("passed-and-green",))]


# #4038, done when 1: a bump is reviewed while another bump of its repo is in flight.


def test_a_bump_is_reviewed_while_another_ones_pr_approve_item_is_open():
    asked = pr_item("pr-approve", 12, item_id="apr00012", held_by=RECONCILER)
    assert what([major(12), bump(13)], [passes(12), asked]) == [("review", 13, ("dependency",))]


def test_a_bump_is_reviewed_while_another_ones_merge_item_is_open():
    assert what([passed(12), bump(13)], [passes(12), pr_item("merge", 12, item_id="mrg00012")]) == [("review", 13, ("dependency",))]


def test_bumps_are_reviewed_while_a_merged_ones_deploy_check_is_open():
    checking = [pr_item("deploy-check", 11, item_id="dc000011", merge_sha=MERGE)]
    found = what([merged_bump(11), bump(12), bump(13)], checking)
    assert found == [("review", 12, ("dependency",)), ("review", 13, ("dependency",))]


# #4038, done when 2: the operator is asked as soon as the review closed, lane or not.


def test_a_reviewed_bump_goes_to_the_operator_while_another_ones_deploy_check_is_open():
    checking = pr_item("deploy-check", 11, item_id="dc000011", merge_sha=MERGE)
    assert what([merged_bump(11), major(12)], [checking, passes(12)]) == [("pr-approve", 12, ("dependency",))]


def test_a_reviewed_bump_goes_to_the_operator_while_another_ones_merge_item_is_open():
    found = what([passed(11), major(12)], [passes(11), pr_item("merge", 11, item_id="mrg00011"), passes(12)])
    assert found == [("pr-approve", 12, ("dependency",))]


def test_a_blocked_bump_gets_its_decision_while_another_ones_deploy_check_is_open():
    checking = pr_item("deploy-check", 11, item_id="dc000011", merge_sha=MERGE)
    block = reviewed_item("block", 12, item_id="rev00012")
    assert what([merged_bump(11), bump(12, verdict="failure")], [checking, block]) == [("block-decision", 12, ("review-block",))]


def test_a_blocked_bump_gets_its_decision_while_another_ones_pr_approve_item_is_open():
    asked = pr_item("pr-approve", 11, item_id="apr00011", held_by=RECONCILER)
    block = reviewed_item("block", 12, item_id="rev00012")
    found = what([major(11), bump(12, verdict="failure")], [passes(11), asked, block])
    assert found == [("block-decision", 12, ("review-block",))]


# #4038, done when 3: one merge item a repo, for the oldest bump ready to merge.


def test_of_the_bumps_ready_to_merge_only_the_oldest_gets_its_merge_item():
    items = [passes(12), passes(13), reviewed_item("pass", 14, item_id="rev00014", repo=MUSIC)]
    found = what([passed(13), passed(12), passed(14, repo=MUSIC)], items)
    assert found == [("merge", 12, ("passed-and-green",)), ("merge", 14, ("passed-and-green",))]


def test_no_merge_item_while_another_bumps_merge_item_is_open():
    items = [passes(12), passes(13), pr_item("merge", 12, item_id="mrg00012")]
    assert what([passed(12), passed(13)], items) == []


def test_a_bump_not_ready_to_merge_leaves_the_merge_to_the_next():
    # #12 is older but waits on the operator: #13 merges first.
    asked = pr_item("pr-approve", 12, item_id="apr00012", held_by=RECONCILER)
    assert what([major(12), passed(13)], [passes(12), asked, passes(13)]) == [("merge", 13, ("passed-and-green",))]


def test_a_merged_satellite_bump_is_settled_by_its_deploy_check_written_closed():
    done = merged_bump(11, repo=MUSIC)
    assert what([done]) == [("deploy-check", 11, ("deploys-through-homelab",))]
    closed = [pr_item("deploy-check", 11, item_id="dc000011", repo=MUSIC, is_open=False, merge_sha=MERGE)]
    assert what([done, bump(12, repo=MUSIC)], closed) == [("review", 12, ("dependency",))]


def test_a_passed_patch_or_minor_needs_nothing_of_the_operator():
    for labels in (("update:patch",), ("update:minor",)):
        found = bump(labels=labels, verdict="success")
        assert what([found], [reviewed_item("pass", item_id="rev00012")]) == [("merge", 12, ("passed-and-green",))]


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"labels": ("update:major",)}, "it is a major update"),
        ({"labels": ()}, "its type can't be read"),
        ({"labels": ("update:patch", "manual-review")}, "a renovate.json rule holds it (manual-review)"),
        ({"files": ("kubernetes/apps/made-up.yaml",)}, "code-owned paths (/kubernetes/apps/)"),
    ],
)
def test_a_reviewed_bump_that_needs_the_operator_gets_a_pr_approve_item_with_the_review(change, says):
    found = bump(verdict="success", **change)
    review = reviewed_item("pass", item_id="rev00012", summary="Release notes name no change to anything our manifests set.")
    (action,) = actions([found], [review])
    assert (action.kind, action.why) == ("pr-approve", ("dependency",))
    assert says in action.item["summary"]
    assert "The review: Release notes name no change" in action.item["summary"]
    assert action.item["head_sha"] == HEAD and action.item["machine"] == "browser"


def test_a_major_gets_no_pr_approve_item_before_its_review():
    assert what([bump(labels=("update:major",))]) == [("review", 12, ("dependency",))]


def test_a_bump_that_starts_to_conflict_has_its_pr_approve_item_superseded():
    # homelab#4774: the bot's rebase moves the head, so an approval of this one is wasted.
    asked = pr_item("pr-approve", 12, item_id="apr00012", held_by=RECONCILER)
    assert what([major(12, conflicting=True)], [passes(12), asked]) == [("supersede", 12, ("conflict",))]
    assert what([major(12, conflict_unknown=True)], [passes(12), asked]) == []


def test_a_blocked_patch_merges_on_the_approval_of_its_merge_anyway():
    found = bump(verdict="failure")
    block = reviewed_item("block", item_id="rev00012", summary="The notes change a default our values set.")
    # Merge anyway: the pr-approve item as before the decision, the block among its reasons.
    answered = block_decision(is_open=False, option=MERGE_ANYWAY)
    (action,) = actions([found], [block, answered])
    assert action.kind == "pr-approve" and "the review blocked it" in action.item["summary"]
    # The approval closes the item, writes a mechanical success, and overrides the block.
    approved = bump(verdict="success", approved_by=["sometimeskind"])
    items = [block, answered, pr_item("pr-approve", item_id="apr00012", held_by=RECONCILER)]
    assert what([approved], items) == [("done", 12, ("approved",)), ("merge", 12, ("passed-and-green",))]
    closed = [
        block,
        answered,
        pr_item("pr-approve", item_id="apr00012", held_by=RECONCILER, is_open=False, resolution="done"),
    ]
    assert what([approved], closed) == [("merge", 12, ("passed-and-green",))]


# A review block on a bump (#3458): the operator is asked what to do about it, with the block's
# reason first, and not only for an approval that would override it.

BLOCK_KEY = f"dependency-block:homelab:12:{HEAD[:12]}"
# The options of a block decision, by the 1-based index the board stores as the answer.
FIX_FIRST, MERGE_ANYWAY, CLOSE = 1, 2, 3


def block_decision(
    number=12, *, head=HEAD, is_open=True, option=None, answer=True, resolution=None, hours_ago=1, item_id="dec00012", held_by="human:tom"
):
    """The reconciler's decision on a blocked bump's head, as `list_pipeline_items` lists it:
    the operator holds it, open, or closed with the option the operator picked in the board's shape, `result.option`
    its 1-based index in `fields.options` and `result.answer` its text (`answer=False` leaves
    the text out)."""
    item = {
        "id": item_id, "assignee": "operator", "kind": "decision", "key": f"dependency-block:homelab:{number}:{head[:12]}",
        "created_by": RECONCILER, "held_by": held_by, "open": is_open, "created_at": (NOW - timedelta(hours=hours_ago)).isoformat(),
        "fields": {"kind": "decision", "ticket": None, "summary": "The review blocked it.", "options": list(BLOCK_OPTIONS)},
    }
    if not is_open:
        answered = option is not None
        result = {"option": option, "answer": BLOCK_OPTIONS[option - 1]} if answered and answer else {"option": option}
        item |= {
            "closed_at": (NOW - timedelta(minutes=30)).isoformat(),
            "resolution": resolution or ("answered" if answered else "superseded"),
            "result": result if answered else None,
        }
    return item


def test_a_blocked_bump_gets_a_decision_with_the_blocks_reason_first_and_no_pr_approve():
    block = reviewed_item("block", item_id="rev00012", summary="Release 1.2 renames an option our values still set.")
    (action,) = actions([bump(verdict="failure")], [block])
    assert (action.kind, action.number, action.why, action.head) == ("block-decision", 12, ("review-block",), HEAD)
    assert action.item_key == BLOCK_KEY
    item = action.item
    assert item["kind"] == "decision" and len(item["summary"]) <= 500
    assert item["summary"].startswith(f"The review blocked homelab#12 at {HEAD[:12]}: Release 1.2 renames an option")
    assert [option.split(":")[0] for option in item["options"]] == ["Fix first", "Merge anyway", "Close"]
    assert all(len(option) <= 500 for option in item["options"])
    assert "ticket" not in item or item["ticket"] is None


def test_a_blocked_bumps_decision_names_the_issue_it_references():
    block = reviewed_item("block", item_id="rev00012")
    (action,) = actions([bump(verdict="failure", issues=(3081,))], [block])
    assert action.item["ticket"] == {"repo": HOMELAB, "number": 3081}


def test_a_blocked_major_gets_the_decision_too():
    block = reviewed_item("block", item_id="rev00012")
    assert what([bump(verdict="failure", labels=("update:major",))], [block]) == [("block-decision", 12, ("review-block",))]


def test_a_hold_with_no_block_still_gets_a_pr_approve_item():
    review = reviewed_item("pass", item_id="rev00012")
    assert what([major(12)], [review]) == [("pr-approve", 12, ("dependency",))]


@pytest.mark.parametrize(
    "decision",
    [
        block_decision(),
        block_decision(is_open=False),
        block_decision(is_open=False, option=CLOSE),
        block_decision(is_open=False, resolution="rejected"),
        block_decision(is_open=False, option=7, answer=False),
    ],
    ids=["open", "superseded", "close", "rejected", "no-such-option"],
)
def test_a_blocked_bumps_decision_is_written_once_a_head(decision):
    block = reviewed_item("block", item_id="rev00012")
    assert [entry for entry in what([bump(verdict="failure")], [block, decision]) if entry[1] == 12] == []


def test_a_new_head_gets_its_own_decision_and_the_old_one_goes():
    # homelab#4181: the board gives a decision to the operator, so it is held by them, not the
    # reconciler. The new head's block writes the one open decision.
    old = block_decision()
    block = reviewed_item("block", item_id="rev00012", head_sha=NEW_HEAD)
    found = what([bump(verdict="failure", head_sha=NEW_HEAD)], [old, block])
    assert found == [("supersede", 12, ("head-moved",)), ("block-decision", 12, ("review-block",))]
    # The same while the new head waits for its review: the old head's decision goes.
    assert what([bump(head_sha=NEW_HEAD)], [old]) == [("supersede", 12, ("head-moved",)), ("review", 12, ("dependency",))]


def test_a_decision_a_run_holds_is_left_alone():
    old = block_decision(held_by="run:review-1")
    block = reviewed_item("block", item_id="rev00012", head_sha=NEW_HEAD)
    assert what([bump(verdict="failure", head_sha=NEW_HEAD)], [old, block]) == [("block-decision", 12, ("review-block",))]


# homelab#4181: Fix first and Close hold for the PR, on whichever head they were answered;
# Merge anyway holds for its own head alone.

THIRD_HEAD = "d" * 40


def fix_first_assess(head=HEAD, *, is_open=True):
    """The assess item Fix first wrote on #12, its note naming the head the review blocked."""
    item = {
        "id": "ass00012", "kind": "assess", "subject": f"pr {HOMELAB}#12", "open": is_open, "held_by": None,
        "fields": {
            "kind": "assess", "issue": None, "pr": {"repo": HOMELAB, "number": 12},
            "note": f"The review blocked {head[:12]} and the operator answered Fix first.",
        },
    }
    if not is_open:
        item |= {"closed_at": (NOW - timedelta(minutes=10)).isoformat(), "resolution": "done", "result": None}
    return item


def test_fix_first_on_an_earlier_head_writes_the_assess_item_and_no_review_on_the_new_head():
    # The bot moved the head before the pass that read the answer: the answer still holds.
    block = reviewed_item("block", 12, item_id="rev00012", summary="Release 1.2 renames an option our values still set.")
    answered = block_decision(is_open=False, option=FIX_FIRST)
    (action,) = actions([bump(12, head_sha=NEW_HEAD)], [block, answered])
    assert (action.kind, action.number, action.why) == ("assess-pr", 12, ("fix-first",))
    assert action.item["kind"] == "assess" and action.item["pr"] == {"repo": HOMELAB, "number": 12}
    note = action.item["note"]
    assert f" {HEAD[:12]} " in f" {note} " and "Release 1.2 renames an option" in note and len(note) <= 500


def test_fix_first_on_an_earlier_head_writes_no_block_decision_on_the_new_head():
    # A review that blocked the new head before the answer was read: the one assess item, and
    # no second decision.
    block = reviewed_item("block", 12, item_id="rev00012")
    again = reviewed_item("block", 12, item_id="rev00013", head_sha=NEW_HEAD)
    answered = block_decision(is_open=False, option=FIX_FIRST)
    found = what([bump(12, head_sha=NEW_HEAD, verdict="failure"), bump(13)], [block, again, answered])
    assert found == [("assess-pr", 12, ("fix-first",)), ("review", 13, ("dependency",))]


@pytest.mark.parametrize("is_open", [True, False], ids=["open", "closed"])
def test_fix_first_writes_its_assess_item_once_a_pr(is_open):
    # Written on the old head: nothing more on any head the bot moves to while the fix is in
    # flight (its assess item open, then the issue it filed).
    block = reviewed_item("block", 12, item_id="rev00012")
    again = reviewed_item("block", 12, item_id="rev00013", head_sha=NEW_HEAD)
    items = [block, again, block_decision(is_open=False, option=FIX_FIRST), fix_first_assess(is_open=is_open)]
    fixing = frozenset() if is_open else FIXING
    assert decide([bump(12, head_sha=NEW_HEAD, verdict="failure")], items, OWNERS, CFG, fixing=fixing) == []
    assert decide([bump(12, head_sha=THIRD_HEAD)], items, OWNERS, CFG, fixing=fixing) == []


def test_close_on_an_earlier_head_writes_nothing_more_for_the_pr():
    block = reviewed_item("block", 12, item_id="rev00012")
    answered = block_decision(is_open=False, option=CLOSE)
    assert what([bump(12, head_sha=NEW_HEAD), bump(13)], [block, answered]) == [("review", 13, ("dependency",))]
    again = reviewed_item("block", 12, item_id="rev00013", head_sha=NEW_HEAD)
    assert what([bump(12, head_sha=NEW_HEAD, verdict="failure")], [block, again, answered]) == []


def test_merge_anyway_on_an_earlier_head_writes_no_pr_approve_item_for_the_new_head():
    # It ends in an approval of one commit: the new head is reviewed, and a block there is
    # asked about again.
    block = reviewed_item("block", 12, item_id="rev00012")
    answered = block_decision(is_open=False, option=MERGE_ANYWAY)
    assert what([bump(12, head_sha=NEW_HEAD)], [block, answered]) == [("review", 12, ("dependency",))]
    again = reviewed_item("block", 12, item_id="rev00013", head_sha=NEW_HEAD)
    found = what([bump(12, head_sha=NEW_HEAD, verdict="failure")], [block, again, answered])
    assert found == [("block-decision", 12, ("review-block",))]


def test_the_operators_approval_supersedes_the_open_decision():
    # Superseded, not done: the reconciler answers nothing for the operator (homelab#4432).
    # The pass that reads the approval: the block's failure is still the head's status (the
    # approval's success is written in this pass), so no merge item yet. #13's review doesn't wait.
    block = reviewed_item("block", 12, item_id="rev00012")
    approved = bump(12, verdict="failure", approved_by=APPROVED)
    assert what([approved, bump(13)], [block, block_decision()]) == [("supersede", 12, ("approved",)), ("review", 13, ("dependency",))]


@pytest.mark.parametrize(
    "decision",
    [block_decision(is_open=False), block_decision(is_open=False, option=CLOSE)],
    ids=["closed-on-the-approval", "answered-close"],
)
def test_an_approved_bump_whose_decision_is_closed_gets_its_merge_item(decision):
    # The pass after: the approval's success shows, and the approval overrides the block.
    block = reviewed_item("block", 12, item_id="rev00012")
    approved = bump(12, verdict="success", approved_by=APPROVED)
    assert what([approved, bump(13)], [block, decision]) == [("merge", 12, ("passed-and-green",)), ("review", 13, ("dependency",))]


@pytest.mark.parametrize("state", ["merged", "closed"])
def test_a_closed_or_merged_bump_supersedes_its_open_decision(state):
    gone = merged_bump(12) if state == "merged" else bump(12, state="closed", closed_at=NOW - timedelta(hours=1))
    found = what([gone], [reviewed_item("block", item_id="rev00012"), block_decision()])
    assert ("supersede", 12, (state,)) in found


def test_fix_first_writes_one_assess_item_on_the_pr_and_no_work_item():
    block = reviewed_item("block", item_id="rev00012", summary="Release 1.2 renames an option our values still set.")
    decision = block_decision(is_open=False, option=FIX_FIRST)
    (action,) = actions([bump(verdict="failure")], [block, decision])
    assert (action.kind, action.number, action.why, action.head) == ("assess-pr", 12, ("fix-first",), HEAD)
    assert action.item["kind"] == "assess" and action.item["pr"] == {"repo": HOMELAB, "number": 12} and "issue" not in action.item
    note = action.item["note"]
    assert f" {HEAD[:12]} " in f" {note} " and "Release 1.2 renames an option" in note and len(note) <= 500
    # Once a head: the assess item, open or closed, settles it.
    written = {
        "id": "ass00012", "kind": "assess", "subject": f"pr {HOMELAB}#12", "open": True,
        "fields": {"kind": "assess", "issue": None, "pr": {"repo": HOMELAB, "number": 12}, "note": note},
    }
    found = what([bump(verdict="failure")], [block, decision, written])
    assert found == [] and not any(kind == "work" for kind, _, _ in found)


def test_fix_first_holds_nothing_of_the_next_bump():
    block = reviewed_item("block", 12, item_id="rev00012")
    items = [block, block_decision(is_open=False, option=FIX_FIRST), fix_first_assess()]
    assert what([bump(12, verdict="failure"), bump(13)], items) == [("review", 13, ("dependency",))]


def test_merge_anyway_writes_the_pr_approve_item_beside_the_next_bumps_review():
    block = reviewed_item("block", 12, item_id="rev00012")
    items = [block, block_decision(is_open=False, option=MERGE_ANYWAY)]
    assert what([bump(12, verdict="failure"), bump(13)], items) == [("pr-approve", 12, ("dependency",)), ("review", 13, ("dependency",))]


@pytest.mark.parametrize(
    ("option", "kind", "why"),
    [(FIX_FIRST, "assess-pr", "fix-first"), (MERGE_ANYWAY, "pr-approve", "dependency")],
    ids=["fix-first", "merge-anyway"],
)
def test_an_answer_with_no_text_is_read_by_its_index_in_the_options(option, kind, why):
    # The board's answer is the option's 1-based index; its text, when there, is the same option's.
    block = reviewed_item("block", 12, item_id="rev00012")
    decision = block_decision(is_open=False, option=option, answer=False)
    assert what([bump(12, verdict="failure")], [block, decision]) == [(kind, 12, (why,))]


def test_an_open_decision_holds_no_other_bump():
    # #4038: the open block decision no longer holds the repo (#3458's lane), however young.
    block = reviewed_item("block", 12, item_id="rev00012")
    assert what_now([bump(12, verdict="failure"), bump(13)], [block, block_decision(hours_ago=1)]) == [("review", 13, ("dependency",))]
    ready = [block, block_decision(hours_ago=1), passes(13)]
    assert what_now([bump(12, verdict="failure"), passed(13)], ready) == [("merge", 13, ("passed-and-green",))]


def test_the_block_decision_is_written_under_its_key():
    board = FakeBoard()
    item = {"kind": "decision", "summary": "The review blocked it.", "options": ["a", "b", "c"]}
    action = Action("block-decision", HOMELAB, 12, ("review-block",), subject="pr", head=HEAD, item=item, item_key=BLOCK_KEY)
    assert asyncio.run(apply([action], board, write=True)) == (1, [])
    assert board.operator_writes == [(item, BLOCK_KEY, False)]


def test_a_rejected_pr_approve_item_is_not_written_again():
    block = reviewed_item("block", item_id="rev00012")
    rejected = pr_item("pr-approve", item_id="apr00012", held_by=RECONCILER, is_open=False, resolution="rejected")
    assert what([bump(12, verdict="failure"), bump(13)], [block, rejected]) == [("review", 13, ("dependency",))]


def test_a_digest_only_bump_on_a_code_owned_path_goes_to_the_operator_at_its_start():
    found = bump(digest_only=True, verdict="success", files=("kubernetes/apps/made-up.yaml",))
    (action,) = actions([found])
    assert action.kind == "pr-approve" and action.item["summary"].startswith("A digest-only dependency bump")
    approved = dataclasses.replace(found, approved_by=frozenset({"sometimeskind"}))
    closed = [pr_item("pr-approve", item_id="apr00012", held_by=RECONCILER, is_open=False, resolution="done")]
    assert what([approved], closed) == [("merge", 12, ("passed-and-green",))]


def test_a_bump_under_the_session_paths_gets_one_session_item_and_nothing_else():
    found = bump(files=("talos/variables.tf",), issues=(3001,))
    (action,) = actions([found])
    assert (action.kind, action.item_key) == ("session", "dependency-session:homelab:12")
    assert action.item["prompt"] == "/dependency-upgrades 12"
    assert action.item["ticket"] == {"repo": HOMELAB, "number": 3001}
    written = {"id": "ses00012", "kind": "session", "key": "dependency-session:homelab:12", "subject": "issue x", "open": False, "fields": {}}
    assert what([found], [written]) == []
    # It doesn't hold the repo: the next bump starts.
    assert what([found, bump(13)], [written]) == [("review", 13, ("dependency",))]


def test_a_bump_over_100_files_is_a_session_too():
    (action,) = actions([bump(files_complete=False)])
    assert action.kind == "session"


def test_a_conflicting_bump_gets_nothing():
    assert what([bump(conflicting=True)]) == []


@pytest.mark.parametrize(
    "found",
    [bump(head_unsettled=True), bump(head_unsettled=True, digest_only=True, verdict="success")],
    ids=["would-get-a-review", "would-get-its-merge-item"],
)
def test_a_bump_whose_head_moved_during_the_read_gets_nothing_until_it_settles(found):
    # #3402: the read's facts for a stale head are not this pass's to act on.
    assert what([found]) == []


def test_a_head_that_moved_supersedes_the_review_and_the_bump_starts_again():
    found = bump(head_sha=NEW_HEAD)
    assert what([found], [pr_item("review", 12, item_id="rev00012")]) == [
        ("supersede", 12, ("head-moved",)),
        ("review", 12, ("dependency",)),
    ]


# --- a rebase that leaves the bump's diff as it was keeps its review's pass (#3520) ---

SAME_DIFF = {HEAD: "same", NEW_HEAD: "same"}


def rebased_bump(number=12, **kw):
    """The bump on the head the bot rebased it to, whose diff is that of the reviewed head."""
    kw.setdefault("patch_ids", SAME_DIFF)
    return bump(number, head_sha=NEW_HEAD, **kw)


def test_a_rebased_bump_keeps_its_pass_and_gets_its_merge_item():
    # No second review of #12, on the carried pass; #11 is reviewed beside it.
    found = what([bump(11), rebased_bump(verdict="success")], [passes(12)])
    assert found == [("review", 11, ("dependency",)), ("merge", 12, ("passed-and-green",))]


def test_a_rebased_bump_waits_for_its_carried_success_before_its_merge_item():
    # The verdict writer writes the carried success in the same pass; the merge item follows.
    assert what([bump(11), rebased_bump()], [passes(12)]) == [("review", 11, ("dependency",))]


def test_a_rebased_bump_that_needs_the_operator_gets_its_pr_approve_item_with_the_carried_review():
    passed = reviewed_item("pass", item_id="rev00012", summary="Release notes name no change to anything our manifests set.")
    (action,) = actions([rebased_bump(labels=("update:major",), verdict="success")], [passed])
    assert (action.kind, action.why, action.item["head_sha"]) == ("pr-approve", ("dependency",), NEW_HEAD)
    assert "it is a major update" in action.item["summary"]
    assert "The review: Release notes name no change" in action.item["summary"]


@pytest.mark.parametrize(
    ("patch_ids", "verdict"),
    [({HEAD: "old", NEW_HEAD: "new"}, "pass"), (SAME_DIFF, "block"), ({HEAD: None, NEW_HEAD: None}, "pass")],
    ids=["other-diff", "block", "no-id"],
)
def test_a_rebased_bump_with_nothing_to_carry_is_reviewed_again(patch_ids, verdict):
    before = reviewed_item(verdict, item_id="rev00012")
    assert what([rebased_bump(patch_ids=patch_ids)], [before]) == [("review", 12, ("dependency",))]


def test_a_bumps_queued_review_goes_when_the_same_change_passes():
    # The bot rebased while the old head's review ran: the new head's review was queued before
    # that pass closed, and the pass now carries.
    queued = pr_item("review", item_id="rev00013", head_sha=NEW_HEAD)
    assert what([rebased_bump()], [reviewed_item("pass", item_id="rev00012"), queued]) == [("supersede", 12, ("carried",))]


def test_an_ignored_bots_pr_gets_nothing():
    assert what([bump(author="app/dependabot", title="Bump made-up from 1.2.3 to 1.2.4")]) == []


def test_a_bump_from_a_fork_gets_nothing():
    assert what([bump(from_fork=True)]) == []


def test_a_closed_bump_gets_no_decision():
    # Closing a bot PR is how the operator declines a version.
    closed = bump(state="closed", closed_at=NOW - timedelta(hours=1))
    open_approve = pr_item("pr-approve", item_id="apr00012", held_by=RECONCILER)
    assert what([closed], [open_approve]) == [("supersede", 12, ("closed",))]


def test_the_session_item_is_written_under_its_key():
    board = FakeBoard()
    item = {"kind": "session", "summary": "s", "prompt": "/dependency-upgrades 12"}
    action = Action("session", HOMELAB, 12, ("dependency-session",), subject="pr", head=HEAD, item=item, item_key="dependency-session:homelab:12")
    assert asyncio.run(apply([action], board, write=True)) == (1, [])
    assert board.operator_writes == [(item, "dependency-session:homelab:12", False)]


RED = NOW - timedelta(hours=25)


def red_ci(pr_item_list):
    return [action for action in pr_item_list if action.kind == "assess-pr"]


def test_a_bump_red_on_one_head_for_a_day_gets_an_assess_item_on_the_pr():
    (action,) = decide([bump(checks="failed", failed_since=RED)], [], OWNERS, CFG, now=NOW)
    assert (action.kind, action.why) == ("assess-pr", ("red-ci",))
    assert action.item["pr"] == {"repo": HOMELAB, "number": 12} and "issue" not in action.item
    assert HEAD[:12] in action.item["note"]


def test_a_bump_red_for_less_than_a_day_waits():
    assert decide([bump(checks="failed", failed_since=NOW - timedelta(hours=23))], [], OWNERS, CFG, now=NOW) == []


def test_the_clock_is_off_without_now_or_a_time():
    assert decide([bump(checks="failed", failed_since=RED)], [], OWNERS, CFG) == []
    assert decide([bump(checks="failed")], [], OWNERS, CFG, now=NOW) == []


def test_one_assess_item_a_head_and_a_new_head_starts_again():
    (action,) = decide([bump(checks="failed", failed_since=RED)], [], OWNERS, CFG, now=NOW)
    written = {
        "id": "ass00012", "kind": "assess", "subject": f"pr {HOMELAB}#12", "open": False, "resolution": "done",
        "fields": {"kind": "assess", "issue": None, "pr": {"repo": HOMELAB, "number": 12}, "note": action.item["note"]},
    }
    assert decide([bump(checks="failed", failed_since=RED)], [written], OWNERS, CFG, now=NOW) == []
    (again,) = decide([bump(checks="failed", failed_since=RED, head_sha=NEW_HEAD)], [written], OWNERS, CFG, now=NOW)
    assert again.kind == "assess-pr" and NEW_HEAD[:12] in again.item["note"]


def test_a_red_bump_does_not_hold_the_repo():
    found = decide([bump(12, checks="failed", failed_since=RED), bump(13)], [], OWNERS, CFG, now=NOW)
    assert [(action.kind, action.number) for action in found] == [("assess-pr", 12), ("review", 13)]


def test_a_trusted_authors_red_pr_gets_no_assess_item():
    found = pr(checks="failed", failed_since=RED)
    assert red_ci(decide([found], [], OWNERS, CFG, now=NOW)) == []


# homelab#4916: a red-CI item names its head as a Fix first one does, and settles no Fix first
# answer on that head.


def on_the_board(action, item_id, *, is_open=False):
    """The assess item this action wrote on #12, as the board lists it: with no reasons."""
    item = {
        "id": item_id, "kind": "assess", "subject": f"pr {HOMELAB}#12", "open": is_open, "held_by": None, "reasons": [],
        "fields": {"kind": "assess", "issue": None, "pr": action.item["pr"], "note": action.item["note"]},
    }
    if not is_open:
        item |= {"closed_at": (NOW - timedelta(hours=2)).isoformat(), "resolution": "done", "result": {"outcome": "none"}}
    return item


def red_ci_item(*, is_open=False):
    """The red-CI item of #12's head, as the clock writes it."""
    (action,) = decide([bump(checks="failed", failed_since=RED)], [], OWNERS, CFG, now=NOW)
    assert action.why == ("red-ci",)
    return on_the_board(action, "ass00011", is_open=is_open)


def answered_fix_first():
    """#12's head, green after a re-run: the review that blocked it, and the operator's Fix first."""
    return [reviewed_item("block", item_id="rev00012"), block_decision(is_open=False, option=FIX_FIRST)]


def fix_first_item(*, is_open=False):
    """The Fix first item of #12's head, as the answer writes it."""
    (action,) = actions([bump(verdict="failure")], answered_fix_first())
    assert action.why == ("fix-first",)
    return on_the_board(action, "ass00012", is_open=is_open)


@pytest.mark.parametrize("found", [bump(verdict="failure"), bump(head_sha=NEW_HEAD)], ids=["same-head", "moved-head"])
def test_a_closed_red_ci_item_on_the_head_settles_no_later_fix_first_answer(found):
    # On the head the bot moved to as well: the item for the answer, and no review.
    (action,) = actions([found], [red_ci_item(), *answered_fix_first()])
    assert (action.kind, action.number, action.why) == ("assess-pr", 12, ("fix-first",))
    assert f" {HEAD[:12]} " in action.item["note"]


@pytest.mark.parametrize("is_open", [True, False], ids=["open", "closed"])
def test_after_a_red_ci_item_too_fix_first_writes_its_item_once(is_open):
    items = [red_ci_item(), *answered_fix_first(), fix_first_item(is_open=is_open)]
    for found in (bump(verdict="failure"), bump(head_sha=NEW_HEAD), bump(head_sha=THIRD_HEAD)):
        assert red_ci(decide([found], items, OWNERS, CFG, now=NOW)) == []


def test_a_fix_first_answer_waits_for_the_open_red_ci_item_to_close():
    # The board keeps one open assess item a PR, and a write into it changes nothing of it: none
    # is asked for while it is open, the PR stays held, and the answer gets its item after it.
    for found in (bump(verdict="failure"), bump(head_sha=NEW_HEAD)):
        assert what([found], [red_ci_item(is_open=True), *answered_fix_first()]) == []
        assert what([found], [red_ci_item(), *answered_fix_first()]) == [("assess-pr", 12, ("fix-first",))]


@pytest.mark.parametrize("is_open", [True, False], ids=["open", "closed"])
@pytest.mark.parametrize("written", [red_ci_item, fix_first_item], ids=["red-ci", "fix-first"])
def test_the_red_ci_clock_writes_no_second_item_for_a_head_either_kind_names(written, is_open):
    answer = answered_fix_first() if written is fix_first_item else []
    red = bump(checks="failed", failed_since=RED)
    assert decide([red], [*answer, written(is_open=is_open)], OWNERS, CFG, now=NOW) == []


def test_the_assess_item_on_a_pr_is_written_with_no_reasons():
    board = FakeBoard()
    item = {"kind": "assess", "pr": {"repo": HOMELAB, "number": 12}, "note": "Red CI"}
    action = Action("assess-pr", HOMELAB, 12, ("red-ci",), subject="pr", head=HEAD, item=item)
    assert asyncio.run(apply([action], board, write=True)) == (1, [])
    assert board.writes == [(item, None, [], None)]


# --- the rebase: a red bot PR whose base moved since its checks failed (#3539) ---

BASE = "d" * 40
NEW_BASE = "e" * 40
# Dependabot's PRs are acted on here.
BOTH_BOTS = dataclasses.replace(CFG, ignored_authors=frozenset())


def red_bump(number=12, **kw):
    """A Renovate bump red for a day whose base moved since its failing checks began."""
    return bump(number, **{"checks": "failed", "failed_since": RED, "base_sha": BASE, "base_moved": True, **kw})


def rebases(prs, rebased=None, items=(), cfg=CFG):
    found = decide(list(prs), list(items), OWNERS, cfg, now=NOW, rebased=rebased)
    return [action for action in found if action.kind == "bot-rebase"]


def test_a_red_renovate_bump_whose_base_moved_is_asked_to_rebase_beside_its_assess_item():
    found = decide([red_bump()], [], OWNERS, CFG, now=NOW)
    assert [(action.kind, action.why) for action in found] == [("bot-rebase", ("base-moved",)), ("assess-pr", ("red-ci",))]
    assert found[0].item == {"author": "app/renovate", "base_sha": BASE} and found[0].head == HEAD


def test_a_red_dependabot_bump_whose_base_moved_is_not_asked_and_the_same_renovate_one_is():
    # homelab#4773: Dependabot refuses the App's command, so the factory has no way to ask it.
    assert rebases([red_bump(author="app/dependabot", head_ref="dependabot/made-up-1.2.4")], cfg=BOTH_BOTS) == []
    (action,) = rebases([red_bump()], cfg=BOTH_BOTS)
    assert action.item == {"author": "app/renovate", "base_sha": BASE}


def test_a_red_dependabot_bumps_note_says_the_factory_cannot_ask_for_its_rebase():
    said = "the factory cannot ask Dependabot to rebase it"
    dependabot = red_bump(author="app/dependabot", head_ref="dependabot/made-up-1.2.4")
    (action,) = red_ci(decide([dependabot], [], OWNERS, BOTH_BOTS, now=NOW))
    note = action.item["note"]
    assert said in note and "push access" in note and HEAD[:12] in note
    # The head in it still settles that head: one item a head.
    written = {
        "id": "ass00012", "kind": "assess", "subject": f"pr {HOMELAB}#12", "open": False, "resolution": "done",
        "fields": {"kind": "assess", "issue": None, "pr": {"repo": HOMELAB, "number": 12}, "note": note},
    }
    assert red_ci(decide([dependabot], [written], OWNERS, BOTH_BOTS, now=NOW)) == []
    (renovate,) = red_ci(decide([red_bump()], [], OWNERS, BOTH_BOTS, now=NOW))
    assert said not in renovate.item["note"] and "push access" not in renovate.item["note"]


def test_the_rebase_does_not_wait_on_the_assess_item():
    # The assess item was written for the head on an earlier pass: the rebase is still asked.
    (assess,) = red_ci(decide([red_bump()], [], OWNERS, CFG, now=NOW))
    written = {
        "id": "ass00012", "kind": "assess", "subject": f"pr {HOMELAB}#12", "open": True,
        "fields": {"kind": "assess", "issue": None, "pr": {"repo": HOMELAB, "number": 12}, "note": assess.item["note"]},
    }
    assert [action.kind for action in decide([red_bump()], [written], OWNERS, CFG, now=NOW)] == ["bot-rebase"]


@pytest.mark.parametrize(
    "change",
    [
        {"checks": "green", "failed_since": None},
        {"conflicting": True},
        {"conflict_unknown": True},
        {"failed_since": NOW - timedelta(hours=23)},
        {"base_moved": False},
        {"base_sha": None},
        {"is_draft": True},
        {"author": "sometimeskind", "head_ref": "feat/101-a-change"},
    ],
    ids=["green", "conflicting", "conflict-unknown", "red-under-a-day", "base-not-moved", "no-base", "draft", "not-a-bot"],
)
def test_no_rebase_is_asked_for(change):
    assert rebases([red_bump(**change)]) == []


def test_the_rebase_clock_is_off_without_now():
    assert [action for action in decide([red_bump()], [], OWNERS, CFG) if action.kind == "bot-rebase"] == []


def test_a_rebase_is_asked_once_a_base_sha_and_again_when_the_base_moves_on():
    asked = {(HOMELAB, 12): BASE}
    assert rebases([red_bump()], rebased=asked) == []
    (again,) = rebases([red_bump(base_sha=NEW_BASE)], rebased=asked)
    assert again.item["base_sha"] == NEW_BASE
    # Another PR's record is its own.
    assert [action.number for action in rebases([red_bump(13)], rebased=asked)] == [13]


class Rebaser:
    """Takes each rebase asked for; answers by PR number: True, False (no box) or an error."""

    def __init__(self, answers=None):
        self.asked, self.answers = [], answers or {}

    def ask_rebase(self, repo, number, author):
        self.asked.append((repo, number, author))
        answer = self.answers.get(number, True)
        if isinstance(answer, Exception):
            raise answer
        return answer


OPEN = {(HOMELAB, 12), (HOMELAB, 13)}


def test_each_rebase_is_asked_and_kept_at_its_base(tmp_path):
    path = tmp_path / "bot-rebases.json"
    prs = [red_bump(), red_bump(13, base_sha=NEW_BASE)]
    github = Rebaser()
    assert ask_rebases(decide(prs, [], OWNERS, CFG, now=NOW), github, path, OPEN, write=True) == (2, [])
    assert github.asked == [(HOMELAB, 12, "app/renovate"), (HOMELAB, 13, "app/renovate")]
    assert asked_rebases(path) == {(HOMELAB, 12): BASE, (HOMELAB, 13): NEW_BASE}
    # The next pass, with the record, asks nothing more.
    assert rebases(prs, rebased=asked_rebases(path)) == []


def test_a_refused_rebase_or_a_body_without_a_box_is_an_error_kept_as_asked(tmp_path):
    path = tmp_path / "bot-rebases.json"
    github = Rebaser({12: GitHubError("gh: HTTP 403"), 13: False})
    asked, errors = ask_rebases(decide([red_bump(), red_bump(13)], [], OWNERS, CFG, now=NOW), github, path, OPEN, write=True)
    assert asked == 0 and len(errors) == 2
    assert "HTTP 403" in errors[0] and "no rebase box" in errors[1]
    assert asked_rebases(path) == {(HOMELAB, 12): BASE, (HOMELAB, 13): BASE}


def test_nothing_is_asked_or_kept_without_write(tmp_path):
    path = tmp_path / "bot-rebases.json"
    github = Rebaser()
    assert ask_rebases(decide([red_bump()], [], OWNERS, CFG, now=NOW), github, path, OPEN, write=False) == (0, [])
    assert github.asked == [] and not path.exists()


def test_the_record_keeps_open_prs_only_and_a_bad_one_is_none(tmp_path):
    path = tmp_path / "bot-rebases.json"
    path.write_text(json.dumps({f"{HOMELAB}#9": BASE, f"{HOMELAB}#12": NEW_BASE}))
    assert asked_rebases(path) == {(HOMELAB, 9): BASE, (HOMELAB, 12): NEW_BASE}
    ask_rebases(decide([red_bump()], [], OWNERS, CFG, now=NOW), Rebaser(), path, {(HOMELAB, 12)}, write=True)
    assert asked_rebases(path) == {(HOMELAB, 12): BASE}
    path.write_text("not json")
    assert asked_rebases(path) == {}


HOLD_BODY = (
    "What broke.\n\nFiled by the factory's assess stage for sometimeskind/homelab#11, a dependency bump: the factory "
    "starts no other bump in sometimeskind/homelab while this issue is open, unless it carries the label `hold-lifted`.\n"
)


def held_issue(number=3300, *, body=HOLD_BODY, is_open=True, author="app/sometimeskind-pilot", labels=(), created_at=None):
    return dataclasses.replace(issue(number, is_open=is_open, author=author, labels=labels, created_at=created_at), body=body)


TRUSTED = frozenset({"sometimeskind", "app/sometimeskind-pilot"})


def test_an_open_hold_issue_holds_its_repo():
    assert holds([held_issue(), held_issue(3301)], TRUSTED) == {HOMELAB: (3300, 3301)}


@pytest.mark.parametrize(
    "change",
    [
        {"is_open": False},
        {"labels": ("hold-lifted",)},
        {"author": "a-stranger"},
        {"body": "Filed by the factory's assess stage for sometimeskind/homelab#11.\n"},
        {"body": "Quoted: " + HOLD_BODY.split("\n\n", 1)[1]},
        {"body": HOLD_BODY + "\n" + HOLD_BODY.split("\n\n", 1)[1]},
        {"body": HOLD_BODY.replace("bump in sometimeskind/homelab", "bump in sometimeskind/music-pipeline")},
    ],
    ids=["closed", "lifted", "untrusted", "plain", "not-a-whole-line", "two-lines", "two-repos"],
)
def test_a_closed_lifted_untrusted_or_plain_issue_holds_nothing(change):
    assert holds([held_issue(**change)], TRUSTED) == {}


def test_a_held_repo_still_reviews():
    # #4038: only its merges wait.
    found = decide([bump(12), bump(14, repo=MUSIC)], [], OWNERS, CFG, held=frozenset({HOMELAB}))
    assert [(action.kind, action.number) for action in found] == [("review", 12), ("review", 14)]


def test_nothing_merges_in_a_held_repo_and_the_rest_go_on():
    items = [passes(13), reviewed_item("pass", 14, item_id="rev00014", repo=MUSIC)]
    assert what_held([bump(12), passed(13), passed(14, repo=MUSIC)], items) == [
        ("review", 12, ("dependency",)),
        ("merge", 14, ("passed-and-green",)),
    ]


def what_held(prs, items):
    return [(a.kind, a.number, a.why) for a in decide(list(prs), list(items), OWNERS, CFG, held=frozenset({HOMELAB}))]


def test_a_merged_bump_with_an_open_assess_item_holds_the_repos_merges_until_the_issue_is_filed():
    done = merged_bump(11)
    closed_check = pr_item("deploy-check", 11, item_id="dc000011", is_open=False, merge_sha=MERGE)
    assess = {
        "id": "ass00011", "kind": "assess", "subject": f"pr {HOMELAB}#11", "open": True, "held_by": None,
        "fields": {"kind": "assess", "issue": None, "pr": {"repo": HOMELAB, "number": 11}, "note": None},
    }
    assert what([done, passed(12), bump(13)], [closed_check, assess, passes(12)]) == [("review", 13, ("dependency",))]
    assert what([done, passed(12)], [closed_check, passes(12)]) == [("merge", 12, ("passed-and-green",))]


def test_a_revised_intent_after_the_hold_keeps_it():
    revised = held_issue(body=HOLD_BODY + "\nIntent revised 2026-12-02: Only the pin.\n")
    assert holds([revised], TRUSTED) == {HOMELAB: (3300,)}


# A fix in flight for an open bump (#3458): the issue assess filed for it (Fix first on its
# block) holds that bump's reviews and block decisions while it is open.

FIX_BODY = "What the block names.\n\nFiled by the factory's assess stage for sometimeskind/homelab#12.\n"
FIXING = frozenset({(HOMELAB, 12)})


def test_an_open_issue_filed_for_an_open_bump_is_its_fix_in_flight():
    revised = held_issue(3401, body=FIX_BODY + "\nIntent revised 2026-12-14: Take 1.3 instead.\n")
    assert dependencies.fixing([held_issue(3400, body=FIX_BODY), revised], TRUSTED) == {(HOMELAB, 12): (3400, 3401)}


@pytest.mark.parametrize(
    "change",
    [
        {"is_open": False},
        {"author": "a-stranger"},
        {"body": "Quoted: Filed by the factory's assess stage for sometimeskind/homelab#12.\n"},
        {"body": FIX_BODY + "Filed by the factory's assess stage for sometimeskind/homelab#13.\n"},
        {"body": HOLD_BODY},
    ],
    ids=["closed", "untrusted", "not-a-whole-line", "two-lines", "merged-bumps-hold"],
)
def test_a_closed_untrusted_or_other_issue_is_no_fix_in_flight(change):
    assert dependencies.fixing([held_issue(3400, **{"body": FIX_BODY, **change})], TRUSTED) == {}


def test_a_bump_whose_fix_is_in_flight_gets_no_review_and_leaves_the_turn_to_the_next():
    # The bot moved #12 to a new head while its fix's issue is open: no review of it, and #13
    # starts instead.
    found = decide([bump(12, head_sha=NEW_HEAD), bump(13)], [], OWNERS, CFG, fixing=FIXING)
    assert [(action.kind, action.number) for action in found] == [("review", 13)]


def test_a_bump_whose_fix_is_in_flight_gets_no_block_decision():
    # A review that blocked a new head before the issue was filed: no second decision.
    block = reviewed_item("block", 12, item_id="rev00012", head_sha=NEW_HEAD)
    assert [action.kind for action in actions([bump(12, head_sha=NEW_HEAD, verdict="failure")], [block])] == ["block-decision"]
    assert decide([bump(12, head_sha=NEW_HEAD, verdict="failure")], [block], OWNERS, CFG, fixing=FIXING) == []


def test_an_open_fix_first_assess_item_holds_the_bumps_reviews_until_the_issue_is_filed():
    old = block_decision(is_open=False, option=FIX_FIRST)
    items = [reviewed_item("block", 12, item_id="rev00012"), old, fix_first_assess()]
    found = decide([bump(12, head_sha=NEW_HEAD), bump(13)], items, OWNERS, CFG)
    assert [(action.kind, action.number) for action in found] == [("review", 13)]


# homelab#4889: an assessment that closed with `wait` leaves a dated assess item on the bump. It
# fixes nothing, so it holds none of the bump's review, block decision and merge.


def bump_assess(*, note, reasons=()):
    """An open assess item on #12, as the board lists it. The reconciler's own writes (Fix first,
    red CI) have no reason; the one a wait leaves has `dated`."""
    return {
        "id": "ass00012", "kind": "assess", "subject": f"pr {HOMELAB}#12", "open": True, "held_by": None, "reasons": list(reasons),
        "fields": {"kind": "assess", "issue": None, "pr": {"repo": HOMELAB, "number": 12}, "note": note},
    }


def dated_assess(reasons=("dated",)):
    return bump_assess(note="Look again once the bot has rebased it.", reasons=reasons)


@pytest.mark.parametrize("reasons", [("dated",), ("dated", "waited-fact")], ids=["dated", "woken"])
def test_a_green_bump_whose_only_assess_item_is_a_dated_one_gets_its_review(reasons):
    assert what([bump(12, head_sha=NEW_HEAD)], [dated_assess(reasons)]) == [("review", 12, ("dependency",))]


def test_a_passed_bump_with_a_dated_assess_item_gets_its_merge_item():
    assert what([passed(12)], [passes(12), dated_assess()]) == [("merge", 12, ("passed-and-green",))]


def test_a_blocked_bump_with_a_dated_assess_item_gets_its_block_decision():
    block = reviewed_item("block", 12, item_id="rev00012")
    assert what([bump(12, verdict="failure")], [block, dated_assess()]) == [("block-decision", 12, ("review-block",))]


@pytest.mark.parametrize(
    ("items", "fixing"),
    [
        ([], FIXING),
        ([dated_assess()], FIXING),
        ([bump_assess(note=f"The review blocked {HEAD[:12]} and the operator answered Fix first.")], frozenset()),
        ([bump_assess(note=f"Red CI on {HEAD[:12]} since 2026-11-23 11:00 UTC: read the failing checks.")], frozenset()),
    ],
    ids=["fix-issue", "fix-issue-beside-a-dated-item", "fix-first", "red-ci"],
)
def test_a_fix_in_flight_still_holds_the_review_of_a_new_head(items, fixing):
    assert decide([bump(12, head_sha=NEW_HEAD)], items, OWNERS, CFG, fixing=fixing) == []


def test_a_fix_first_answer_beside_a_dated_assess_item_still_holds_the_review_of_a_new_head():
    # The board folds the write into the open dated item and keeps that item's note, so the
    # answer stays due, and holds the bump, until an item of its own is written.
    block = reviewed_item("block", 12, item_id="rev00012")
    items = [block, block_decision(is_open=False, option=FIX_FIRST), dated_assess()]
    assert what([bump(12, head_sha=NEW_HEAD)], items) == [("assess-pr", 12, ("fix-first",))]


def test_once_the_fixs_issue_closes_the_bump_is_reviewed_again():
    assert what([bump(12, head_sha=NEW_HEAD)]) == [("review", 12, ("dependency",))]
    closed = dependencies.fixing([held_issue(3400, body=FIX_BODY, is_open=False)], TRUSTED)
    assert decide([bump(12, head_sha=NEW_HEAD)], [], OWNERS, CFG, fixing=frozenset(closed)) == actions([bump(12, head_sha=NEW_HEAD)])


def test_the_operators_approval_still_lets_a_bump_whose_fix_is_in_flight_merge():
    approved = approved_bump(12, head_sha=NEW_HEAD)
    found = decide([approved], [], OWNERS, CFG, fixing=FIXING)
    assert [(action.kind, action.number) for action in found] == [("merge", 12)]



# The revert rule: a bump that puts back a version a recent revert took out (#3001).


def test_a_bump_that_puts_back_a_reverted_version_gets_a_decision_and_nothing_else():
    (found,) = actions([bump(12, reverted_by=1762)])
    assert (found.kind, found.number, found.why) == ("pr-decision", 12, ("reverted-version",))
    assert (found.item["kind"], found.item_key) == ("decision", "reverted-version:homelab:12:1762")


def test_a_reverted_version_neither_merges_nor_takes_the_repos_turn():
    digest = bump(12, reverted_by=1762, digest_only=True, verdict="success", labels=())
    assert what([digest, bump(14)]) == [("pr-decision", 12, ("reverted-version",)), ("review", 14, ("dependency",))]


def test_the_operators_approval_lets_a_reverted_version_go_on():
    approved = bump(12, reverted_by=1762, approved_by=frozenset({"sometimeskind"}))
    assert "pr-decision" not in [kind for kind, _, _ in what([approved])]



def test_merge_block_stops_a_reverted_version_unless_the_operator_approved_it():
    from factory.orchestrator.pull_requests import merge_block

    queued = bump(12, reverted_by=1762, digest_only=True, verdict="success", labels=())
    assert merge_block(queued, [], OWNERS[HOMELAB], CFG) == "reverted-version"
    approved = dataclasses.replace(queued, approved_by=frozenset({"sometimeskind"}))
    assert merge_block(approved, [], OWNERS[HOMELAB], CFG) != "reverted-version"


# The hold's 7-day nudge (#3001).


def nudges(issues, items=()):
    from factory.orchestrator.pull_requests import hold_nudges

    return hold_nudges(list(issues), list(items), CFG, NOW)


def test_a_hold_a_week_old_gets_one_urgent_item_that_holds_nothing():
    (found,) = nudges([held_issue(created_at=NOW - timedelta(days=7, hours=1))])
    assert (found.kind, found.number, found.item_key) == ("hold-nudge", 3300, "dependency-hold:homelab:3300")
    assert found.item["kind"] == "manual" and found.item["ticket"] == {"repo": HOMELAB, "number": 3300}
    assert found.item["command"] == f"gh issue edit 3300 --repo {HOMELAB} --add-label hold-lifted"
    assert "held for 7 days by homelab#3300" in found.item["summary"] and len(found.item["summary"]) <= 500
    board = FakeBoard()
    assert asyncio.run(apply([found], board, write=True)) == (1, [])
    assert board.operator_writes == [(found.item, "dependency-hold:homelab:3300", True, False)]


@pytest.mark.parametrize(
    "made",
    [
        {"created_at": NOW - timedelta(days=6)},
        {"created_at": None},
        {"created_at": NOW - timedelta(days=8), "labels": ("hold-lifted",)},
        {"created_at": NOW - timedelta(days=8), "is_open": False},
    ],
    ids=["six-days", "no-date", "lifted", "closed"],
)
def test_no_nudge_before_a_week_or_without_a_hold(made):
    assert nudges([held_issue(**made)]) == []


def test_a_nudge_is_written_once_even_after_the_operator_closed_it():
    written = {"id": "op000001", "kind": "manual", "key": "dependency-hold:homelab:3300", "open": False}
    assert nudges([held_issue(created_at=NOW - timedelta(days=9))], [written]) == []


# The 6-hour rule (#3413, the operator's answer of 2026-12-02): a merged bump whose deploy
# check has waited 6 hours on the operator no longer holds the repo's next merge.

OPEN_CHECK = pr_item("deploy-check", 11, item_id="dc000011", merge_sha=MERGE, issues=[])
MERGES = [("merge", 12, ("passed-and-green",))]


def waiting_on(kind, hours_ago, *, number=11, item_id="op000001", is_open=True, created=True):
    """An operator item a deploy check waits on, as the board lists it: the board's decision
    after two failed runs (the check's subject) or a hand-applied module's apply (its PR in
    `fields.pr`)."""
    if kind == "decision":
        item = {"subject": f"pr {HOMELAB}#{number}", "fields": {"kind": kind, "summary": "Two runs failed.", "options": ["a", "b"]}}
    else:
        item = {
            "subject": f"issue {HOMELAB}#101", "key": f"apply:homelab:{number}:hetzner",
            "fields": {"kind": kind, "pr": {"repo": HOMELAB, "number": number}, "module": "hetzner"},
        }
    item |= {"id": item_id, "kind": kind, "assignee": "operator", "held_by": None, "open": is_open}
    if created:
        item["created_at"] = (NOW - timedelta(hours=hours_ago)).isoformat()
    return item


def what_now(prs, items=(), operator=()):
    return [(a.kind, a.number, a.why) for a in decide(list(prs), list(items), OWNERS, CFG, now=NOW, operator_items=list(operator))]


@pytest.mark.parametrize("kind", ["decision", "terraform-apply"])
def test_a_bump_merges_once_the_merged_ones_deploy_check_has_waited_six_hours_on_the_operator(kind):
    assert what_now([merged_bump(11), passed(12)], [OPEN_CHECK, passes(12), waiting_on(kind, 6)]) == MERGES


@pytest.mark.parametrize("kind", ["decision", "terraform-apply"])
def test_under_six_hours_the_merged_bump_still_holds_the_repos_merges(kind):
    assert what_now([merged_bump(11), passed(12)], [OPEN_CHECK, passes(12), waiting_on(kind, 5.9)]) == []


def test_the_boards_decision_counts_from_the_operators_list_too():
    assert what_now([merged_bump(11), passed(12)], [OPEN_CHECK, passes(12)], [waiting_on("decision", 7)]) == MERGES
    # The same item in both lists is one wait.
    both = what_now([merged_bump(11), passed(12)], [OPEN_CHECK, passes(12), waiting_on("decision", 7)], [waiting_on("decision", 7)])
    assert both == MERGES


@pytest.mark.parametrize(
    "wait",
    [
        waiting_on("decision", 7, is_open=False),
        waiting_on("decision", 7, number=10),
        waiting_on("terraform-apply", 7, number=10),
        waiting_on("decision", 7, created=False),
        {**waiting_on("decision", 7), "kind": "manual"},
    ],
    ids=["answered", "another-prs-decision", "another-prs-apply", "no-creation-time", "not-a-wait-kind"],
)
def test_a_wait_that_is_not_this_checks_or_not_open_holds_as_before(wait):
    assert what_now([merged_bump(11), passed(12)], [OPEN_CHECK, passes(12), wait]) == []


def bootstrap_wait(hours_ago, *, number=11, **kw):
    """The operator's item to run pilot's bootstrap again after a merge (homelab#4818), as the
    board lists it: a `manual` item, which has no `fields.pr`, so only its key names the PR."""
    return {
        "id": "op000002", "kind": "manual", "key": f"bootstrap:homelab:{number}", "subject": f"issue {HOMELAB}#101",
        "assignee": "operator", "held_by": None, "open": True, "created_at": (NOW - timedelta(hours=hours_ago)).isoformat(),
        "fields": {"kind": "manual", "summary": "Run it again.", "command": "true", "machine": "pilot"}, **kw,
    }


@pytest.mark.parametrize("listed", ["pipeline", "operator"])
def test_a_bump_merges_once_the_merged_one_has_waited_six_hours_on_the_bootstrap(listed):
    prs = [merged_bump(11, files=("ucore/pilot-bootstrap.sh",)), passed(12)]
    for hours_ago, found in ((6, MERGES), (5.9, [])):
        wait = [bootstrap_wait(hours_ago)]
        items, operator = (wait, []) if listed == "pipeline" else ([], wait)
        assert what_now(prs, [OPEN_CHECK, passes(12), *items], operator) == found


@pytest.mark.parametrize(
    "wait",
    [
        bootstrap_wait(7, number=10),
        bootstrap_wait(7, open=False),
        bootstrap_wait(7, key="bootstrap:music-pipeline:11"),
        bootstrap_wait(7, key="dependency-hold:homelab:11"),
        bootstrap_wait(7, key=None),
    ],
    ids=["another-prs", "done", "another-repos", "the-holds-nudge", "a-session-s-own"],
)
def test_another_manual_item_is_no_wait_of_the_merged_bump(wait):
    assert what_now([merged_bump(11), passed(12)], [OPEN_CHECK, passes(12), wait]) == []


def test_a_deploy_check_open_for_long_without_an_operator_item_holds_as_before():
    # One that releases not-live for hours waits on the cluster, not on the operator.
    assert what_now([merged_bump(11), passed(12)], [OPEN_CHECK, passes(12)]) == []


def test_without_now_the_wait_is_off():
    assert what([merged_bump(11), passed(12)], [OPEN_CHECK, passes(12), waiting_on("decision", 7)]) == []


def test_the_bump_that_merged_meanwhile_holds_the_repos_merges_as_before():
    # #12 merged past #11's wait; its own check runs, so #13 waits for it.
    prs = [merged_bump(11), merged_bump(12), passed(13)]
    items = [OPEN_CHECK, waiting_on("decision", 8), pr_item("deploy-check", 12, item_id="dc000012", merge_sha=MERGE, issues=[]), passes(13)]
    assert what_now(prs, items) == []


# A merged bump under the session paths waits on its own session item (#3738): until the
# operator marks it Done, the session has not rolled it out, so it holds no turn and its
# deploy check doesn't start.

TALOS = ("talos/variables.tf",)


def session_item(number=11, *, is_open=True, item_id="ses00011"):
    """The operator's session item for a bump, as the board lists it: no `fields.pr`, only
    its key names the PR."""
    return {
        "id": item_id, "kind": "session", "key": f"dependency-session:homelab:{number}", "subject": "issue x",
        "assignee": "operator", "held_by": None, "open": is_open, "fields": {},
        "created_at": (NOW - timedelta(minutes=5)).isoformat(),
    }


@pytest.mark.parametrize("listed", ["pipeline", "operator"])
def test_a_hand_merged_session_bump_holds_no_turn_from_the_first_pass(listed):
    # No deploy check yet: the pass writes it, and the next bump merges beside it.
    items, operator = ([session_item(), passes(12)], []) if listed == "pipeline" else ([passes(12)], [session_item()])
    found = what_now([merged_bump(11, files=TALOS), passed(12)], items, operator)
    assert found == [("deploy-check", 11, ("merged",)), *MERGES]


def test_a_hand_merged_session_bump_whose_check_waits_on_its_session_item_holds_no_turn():
    assert what_now([merged_bump(11, files=TALOS), passed(12)], [OPEN_CHECK, session_item(), passes(12)]) == MERGES


def test_a_session_bump_is_in_flight_once_its_session_item_is_done():
    # The item's Done started the deploy check: the change is live, and the merge lane holds.
    assert what_now([merged_bump(11, files=TALOS), passed(12)], [OPEN_CHECK, session_item(is_open=False), passes(12)]) == []


@pytest.mark.parametrize(
    "session",
    [session_item(number=10, item_id="ses00010"), {**session_item(), "key": "dependency-session:music:11"}],
    ids=["another-prs", "another-repos"],
)
def test_an_ordinary_merged_bump_is_in_flight_as_before(session):
    assert what_now([merged_bump(11), passed(12)], [session, passes(12)]) == [("deploy-check", 11, ("merged",))]
    assert what_now([merged_bump(11), passed(12)], [OPEN_CHECK, session, passes(12)]) == []


def test_a_hand_merged_session_bumps_deploy_check_waits_on_its_session_item():
    (action,) = decide([merged_bump(11, files=TALOS)], [session_item()], OWNERS, CFG, now=NOW)
    assert (action.kind, action.why, action.closed_as) == ("deploy-check", ("merged",), None)
    # The open item itself: nothing is written for it again.
    assert action.after_ids == ("ses00011",) and action.after_items == ()
    assert "hand_applied" not in action.item


def test_a_session_bump_whose_session_item_is_done_gets_its_deploy_check_as_before():
    (action,) = decide([merged_bump(11, files=TALOS)], [session_item(is_open=False)], OWNERS, CFG, now=NOW)
    assert (action.kind, action.why, action.after_ids, action.after_items) == ("deploy-check", ("merged",), (), ())


# Before the merge nothing holds the lane (#4038): #3536's 6 hours on an open pr-approve item
# are gone, and a pr-merge item (GitHub refused the merge) holds the repo's merges.


def asking(hours_ago, number=12, **kw):
    """The reconciler's open pr-approve item on a bump's head, written `hours_ago`."""
    item = pr_item("pr-approve", number, item_id=f"apr{number:05d}", held_by=RECONCILER, **kw)
    item["created_at"] = (NOW - timedelta(hours=hours_ago)).isoformat()
    return item


def major(number=12, **kw):
    """A major bump whose review passed: it merges only with the operator's approval."""
    return bump(number, labels=("update:major",), verdict="success", **kw)


APPROVED = ["sometimeskind"]


def test_an_open_pr_approve_item_holds_no_other_bump_however_young():
    # #4038 drops #3536's 6 hours: nothing before the merge holds the repo.
    asked = [passes(12), asking(1)]
    assert what_now([major(12), bump(13)], asked) == [("review", 13, ("dependency",))]
    assert what_now([major(12), passed(13)], [*asked, passes(13)]) == [("merge", 13, ("passed-and-green",))]


def test_a_digest_only_bump_goes_to_the_operator_while_another_bump_is_in_flight():
    waiting = bump(12, digest_only=True, verdict="success", files=("kubernetes/apps/made-up.yaml",))
    checking = pr_item("deploy-check", 11, item_id="dc000011", merge_sha=MERGE)
    (action,) = actions([merged_bump(11), waiting], [checking])
    assert (action.kind, action.number) == ("pr-approve", 12)


def test_a_pr_merge_item_holds_the_repos_merges_however_long_it_waits():
    # GitHub refused the approved bump's merge: no other bump merges beside it.
    refused = asking(8, number=12)
    refused |= {"id": "prm00012", "kind": "pr-merge", "fields": {**refused["fields"], "kind": "pr-merge"}}
    items = [passes(12), dict(asking(9), open=False, resolution="done"), refused, passes(13)]
    assert what_now([major(12, approved_by=APPROVED), passed(13), bump(14)], items) == [("review", 14, ("dependency",))]


def test_the_operators_approval_closes_the_pr_approve_item_and_writes_the_merge_item():
    review = passes(12)
    # The pass that reads the approval closes the item and writes the merge; #13 is reviewed beside it.
    assert what_now([major(12, approved_by=APPROVED), bump(13)], [review, asking(8)]) == [
        ("done", 12, ("approved",)),
        ("merge", 12, ("passed-and-green",)),
        ("review", 13, ("dependency",)),
    ]
    closed = dict(asking(8), open=False, resolution="done")
    found = what_now([major(12, approved_by=APPROVED), bump(13)], [review, closed])
    assert found == [("merge", 12, ("passed-and-green",)), ("review", 13, ("dependency",))]


def test_an_approved_bump_merges_before_a_younger_one_that_passed():
    items = [passes(12), dict(asking(8), open=False, resolution="done"), passes(13)]
    assert what_now([major(12, approved_by=APPROVED), passed(13)], items) == [("merge", 12, ("passed-and-green",))]


# A bump the operator approved before any review (#3737): the approval of its head is its
# verdict, so it gets its merge item in its repo's merge lane, and no review.


def approved_bump(number=12, **kw):
    """A bump the operator approved on its head, with the success the approval is written as."""
    return bump(number, **{"approved_by": APPROVED, "verdict": "success", **kw})


@pytest.mark.parametrize(
    "change",
    [{}, {"labels": ("update:major",)}, {"labels": ("update:patch", "manual-review")}, {"files": ("kubernetes/apps/made-up.yaml",)}],
    ids=["patch", "major", "manual-review", "code-owned"],
)
def test_an_approved_bump_gets_its_merge_item_and_no_review(change):
    assert what([approved_bump(12, **change), bump(13)]) == [("merge", 12, ("passed-and-green",)), ("review", 13, ("dependency",))]


def test_an_approved_bump_whose_merge_item_is_open_holds_the_repos_merges():
    items = [pr_item("merge", 12, item_id="mrg00012"), passes(14)]
    assert what([approved_bump(12), bump(13), passed(14)], items) == [("review", 13, ("dependency",))]


def test_an_approved_bump_gets_its_merge_item_once_the_approvals_success_shows():
    # The pass that reads the approval writes its success; the merge item follows on the next.
    assert what([approved_bump(12, verdict=None), bump(13)]) == [("review", 13, ("dependency",))]


def test_an_approved_bump_that_conflicts_gets_nothing():
    assert what([approved_bump(12, conflicting=True), bump(13)]) == [("review", 13, ("dependency",))]


def test_an_approved_bump_under_the_session_paths_still_gets_only_its_session_item():
    found = approved_bump(12, files=("talos/variables.tf",))
    assert what([found]) == [("session", 12, ("dependency-session",))]
    written = {"id": "ses00012", "kind": "session", "key": "dependency-session:homelab:12", "subject": "issue x", "open": False, "fields": {}}
    assert what([found, bump(13)], [written]) == [("review", 13, ("dependency",))]


def test_a_bump_approved_on_an_older_head_only_starts_with_a_review():
    # The read keeps only approvals of the head: the rebased head has none, and the merge item
    # the approved head got goes with it.
    moved = bump(12, head_sha=NEW_HEAD)
    assert what([moved], [pr_item("merge", 12, item_id="mrg00012")]) == [
        ("supersede", 12, ("head-moved",)),
        ("review", 12, ("dependency",)),
    ]


def test_an_approved_bump_waits_for_the_merge_lane():
    # Another bump's review holds no merge: only a merge under way does.
    assert what([bump(11), approved_bump(12)]) == [("review", 11, ("dependency",)), ("merge", 12, ("passed-and-green",))]
    assert what([bump(11), approved_bump(12)], [pr_item("review", 11, item_id="rev00011")]) == [("merge", 12, ("passed-and-green",))]
    assert what([merged_bump(11), approved_bump(12)], [pr_item("deploy-check", 11, item_id="dc000011", merge_sha=MERGE)]) == []
    # Nor while an unhealthy bump's issue holds the repo.
    assert decide([approved_bump(12)], [], OWNERS, CFG, held=frozenset({HOMELAB})) == []


def test_an_approved_bump_in_a_repo_the_factory_does_not_merge_gets_nothing():
    cfg = dataclasses.replace(CFG, repos=tuple(dataclasses.replace(repo, merge=False) for repo in CFG.repos))
    assert what([approved_bump(12), bump(13)], cfg=cfg) == [("review", 13, ("dependency",))]


@pytest.mark.parametrize(("first", "second"), [(12, 13), (13, 12)])
def test_whichever_of_the_two_merges_second_has_its_deploy_check_name_the_other(first, second):
    prs = [landed(first, 3, labels=("update:major",)), landed(second, 1)]
    assert alongside(prs, [check(12), check(13)], CFG) == {
        f"dc{second:06d}": [{"repo": HOMELAB, "number": first, "merge_sha": f"{first:040d}"}],
    }


# The bumps a deploy check names beside its own (#3413): merged before it, their check open.


def landed(number, hours_ago, **kw):
    """A Renovate bump merged `hours_ago`, its merge commit made of its number."""
    at = NOW - timedelta(hours=hours_ago)
    return bump(number, state="merged", merged_at=at, closed_at=at, merge_sha=f"{number:040d}", **kw)


def check(number, *, is_open=True, repo=HOMELAB):
    return pr_item("deploy-check", number, item_id=f"dc{number:06d}", is_open=is_open, repo=repo, merge_sha=f"{number:040d}", issues=[])


def test_a_bumps_deploy_check_names_the_earlier_bumps_whose_check_is_open():
    prs = [landed(11, 9), landed(12, 1), landed(10, 20)]
    found = alongside(prs, [check(10), check(11), check(12)], CFG)
    assert found == {
        "dc000011": [{"repo": HOMELAB, "number": 10, "merge_sha": f"{10:040d}"}],
        "dc000012": [
            {"repo": HOMELAB, "number": 10, "merge_sha": f"{10:040d}"},
            {"repo": HOMELAB, "number": 11, "merge_sha": f"{11:040d}"},
        ],
    }


def test_a_bump_judged_already_or_in_another_repo_is_not_named():
    prs = [landed(10, 20), landed(11, 9, repo=MUSIC), landed(12, 1)]
    assert alongside(prs, [check(10, is_open=False), check(11, repo=MUSIC), check(12)], CFG) == {}


def test_only_a_dependency_bots_prs_are_named_or_name_others():
    by_hand = dataclasses.replace(landed(11, 9), author="sometimeskind")
    ignored = dataclasses.replace(landed(13, 3), author="app/dependabot")
    prs = [by_hand, landed(12, 1), ignored, dataclasses.replace(landed(14, 0.5), author="sometimeskind")]
    assert alongside(prs, [check(11), check(12), check(13), check(14)], CFG) == {}


def test_a_bump_with_no_deploy_check_yet_is_not_named():
    assert alongside([landed(11, 9), landed(12, 1)], [check(12)], CFG) == {}

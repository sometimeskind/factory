"""A review's pass carried over a rebase that left the change as it was (#3520): the verdict
writer, the tripwire, the review item and the merge check, on the patch IDs the read kept."""

from datetime import timedelta

import pytest
from helpers_factory import (
    APP,
    HEAD,
    HOMELAB,
    NEW_HEAD,
    NOW,
    config,
    merging,
    pr,
    pr_item,
    reviewed_item,
)

from factory.orchestrator import verdicts
from factory.orchestrator.pull_requests import decide, merge_block

CFG = config()
MERGING = merging()
SAME = {HEAD: "same", NEW_HEAD: "same"}
BETWEEN = "c" * 40


def rebased(**kw):
    """The PR on its new head, whose diff is the old head's."""
    kw.setdefault("patch_ids", SAME)
    return pr(head_sha=NEW_HEAD, **kw)


def passed_before(**kw):
    """The review that passed the old head."""
    return reviewed_item("pass", head_sha=HEAD, **kw)


def test_a_rebased_head_takes_the_pass_of_the_head_before():
    record = verdicts.reviewed([passed_before()], HOMELAB, 12, NEW_HEAD, carry=rebased())
    assert record is not None and record["id"] == "item0001" and record[verdicts.CARRIED_FROM] == HEAD


def test_without_carry_the_head_has_no_record():
    assert verdicts.reviewed([passed_before()], HOMELAB, 12, NEW_HEAD) is None


@pytest.mark.parametrize(
    ("change", "items"),
    [
        ({"patch_ids": {HEAD: "old", NEW_HEAD: "new"}}, [passed_before()]),
        ({"patch_ids": {NEW_HEAD: "same"}}, [passed_before()]),
        ({"patch_ids": {HEAD: "same"}}, [passed_before()]),
        ({"patch_ids": {HEAD: None, NEW_HEAD: None}}, [passed_before()]),
        ({}, [reviewed_item("block", head_sha=HEAD)]),
        ({"patch_ids": {**SAME, BETWEEN: "same"}},
         [passed_before(closed_at=NOW - timedelta(hours=3)),
          reviewed_item("block", item_id="item0002", head_sha=BETWEEN, closed_at=NOW - timedelta(hours=1))]),
        ({"from_fork": True}, [passed_before()]),
        ({"author": "app/renovate", "from_fork": True}, [passed_before()]),
        ({"author": "app/renovate", "patch_ids": {HEAD: "old", NEW_HEAD: "new"}}, [passed_before()]),
        ({"author": "app/renovate"}, [reviewed_item("block", head_sha=HEAD)]),
        ({}, [reviewed_item("pass", 13, head_sha=HEAD)]),
        ({}, []),
    ],
    ids=[
        "other-id", "old-unknown", "new-unknown", "no-id", "block", "later-block", "fork", "dependency-fork",
        "dependency-other-id", "dependency-block", "other-pr", "no-review",
    ],
)
def test_nothing_else_carries(change, items):
    assert verdicts.carried(items, rebased(**change)) is None


@pytest.mark.parametrize(
    "bases",
    [{HEAD: "trunk", NEW_HEAD: "release"}, {HEAD: "release", NEW_HEAD: "trunk"}, {NEW_HEAD: "release"}],
    ids=["reviewed-head", "head", "reviewed-head-unknown"],
)
def test_a_pass_does_not_carry_after_the_prs_base_changed(bases):
    # #3541: an ID read against another base than the PR's now names another diff.
    retargeted = rebased(base_ref="release", patch_bases=bases)
    assert verdicts.carried([passed_before()], retargeted) is None
    assert ("review", ("ready-and-green",)) in kinds([retargeted], [passed_before()])
    assert merge_block(rebased(base_ref="release", patch_bases=bases, verdict="success"), [passed_before()], "", MERGING) == "no-review-record"


def test_a_pass_carries_on_the_base_it_was_read_on():
    found = verdicts.carried([passed_before()], rebased(base_ref="release", patch_bases={HEAD: "release", NEW_HEAD: "release"}))
    assert found is not None and found[verdicts.CARRIED_FROM] == HEAD


@pytest.mark.parametrize("author", ["app/renovate", "app/dependabot"])
def test_a_dependency_prs_pass_carries_too(author):
    # The bots rebase every open PR after a merge to trunk (#3520's second PR).
    found = verdicts.carried([passed_before()], rebased(author=author))
    assert found is not None and found["id"] == "item0001" and found[verdicts.CARRIED_FROM] == HEAD


def test_the_review_of_the_same_change_closed_last_carries():
    older = passed_before(closed_at=NOW - timedelta(hours=3), summary="old")
    newer = reviewed_item("pass", item_id="item0002", head_sha=BETWEEN, closed_at=NOW - timedelta(hours=1), summary="new")
    found = verdicts.carried([older, newer], rebased(patch_ids={**SAME, BETWEEN: "same"}))
    assert found["id"] == "item0002" and found[verdicts.CARRIED_FROM] == BETWEEN


@pytest.mark.parametrize("verdict", ["pass", "block"])
def test_a_review_of_another_change_closing_later_leaves_the_carry(verdict):
    # A run still held the review of a head in between, with another diff, when the PR went
    # back to the passed change; it closed after the carried success was written (#3520's
    # review of 71467b85). The carry, and so the success's record, stays.
    between = reviewed_item(verdict, item_id="item0002", head_sha=BETWEEN, closed_at=NOW - timedelta(minutes=5))
    pr_now = rebased(patch_ids={**SAME, BETWEEN: "other"}, verdict="success")
    assert verdicts.carried([passed_before(), between], pr_now)["id"] == "item0001"
    assert verdicts.decide_tripwire([pr_now], [passed_before(), between], CFG) == []


def test_a_review_on_the_head_itself_counts_over_a_carried_one():
    own = reviewed_item("block", item_id="item0002", head_sha=NEW_HEAD)
    assert verdicts.reviewed([passed_before(), own], HOMELAB, 12, NEW_HEAD, carry=rebased())["id"] == "item0002"


# --- the verdict writer and the tripwire ---


def test_the_writer_writes_the_carried_success_on_the_new_head():
    (action,) = verdicts.decide([rebased()], [passed_before()], CFG)
    assert (action.kind, action.why, action.head, action.item_id) == ("verdict", ("success", "carried"), NEW_HEAD, "item0001")
    assert action.item["description"] == f"Carried over from {HEAD[:12]}, the same change rebased: The change does what its issue asks."
    assert action.item["url"] == f"https://github.com/{HOMELAB}/pull/12#issuecomment-4242"


def test_a_long_summary_is_cut_to_githubs_length():
    (action,) = verdicts.decide([rebased()], [passed_before(summary="word " * 60)], CFG)
    assert len(action.item["description"]) == 140


def test_a_carried_success_already_there_is_not_written_again():
    assert verdicts.decide([rebased(verdict="success")], [passed_before()], CFG) == []


def test_another_change_gets_no_verdict_but_its_queue():
    assert verdicts.decide([rebased(patch_ids={HEAD: "old", NEW_HEAD: "new"})], [passed_before()], CFG) == []


def test_the_tripwire_leaves_a_carried_success_alone():
    assert verdicts.decide_tripwire([rebased(verdict="success")], [passed_before()], CFG) == []


def test_the_tripwire_trips_when_a_later_block_of_the_same_change_took_the_carry():
    # Fail closed: the tripwire backs a success with `carried` alone, as the merge check does.
    block = reviewed_item("block", item_id="item0002", head_sha=BETWEEN, closed_at=NOW - timedelta(minutes=5))
    pr_now = rebased(patch_ids={**SAME, BETWEEN: "same"}, verdict="success")
    assert verdicts.carried([passed_before(), block], pr_now) is None
    assert [action.kind for action in verdicts.decide_tripwire([pr_now], [passed_before(), block], CFG)] == ["tripwire"]
    assert merge_block(pr_now, [passed_before(), block], "", MERGING) == "no-review-record"


def test_the_writer_and_the_tripwire_carry_a_dependency_prs_pass():
    bumped = rebased(author="app/renovate", labels=("update:patch",))
    (action,) = verdicts.decide([bumped], [passed_before()], CFG)
    assert (action.why, action.head) == (("success", "carried"), NEW_HEAD)
    assert verdicts.decide_tripwire([rebased(author="app/renovate", verdict="success")], [passed_before()], CFG) == []


def test_the_tripwire_waits_on_a_dependency_prs_unread_passed_head():
    pr_now = rebased(author="app/renovate", patch_ids={NEW_HEAD: "same"}, verdict="success", patch_ids_unread=True)
    assert verdicts.decide_tripwire([pr_now], [passed_before()], CFG) == []


def test_the_tripwire_waits_for_a_passed_heads_patch_id_the_read_could_not_get():
    pr_now = rebased(patch_ids={NEW_HEAD: "same"}, verdict="success", patch_ids_unread=True)
    assert verdicts.decide_tripwire([pr_now], [passed_before()], CFG) == []
    pr_read = rebased(patch_ids={NEW_HEAD: "same"}, verdict="success")
    assert [action.kind for action in verdicts.decide_tripwire([pr_read], [passed_before()], CFG)] == ["tripwire"]


@pytest.mark.parametrize(
    "patch_ids", [{HEAD: "same"}, {HEAD: "same", NEW_HEAD: None}], ids=["head-unread", "head-no-id"]
)
def test_the_tripwire_does_not_wait_on_the_heads_own_missing_id(patch_ids):
    # The author controls the head: a compare that always fails must not hide a success.
    pr_now = rebased(patch_ids=patch_ids, verdict="success", patch_ids_unread=True)
    assert [action.kind for action in verdicts.decide_tripwire([pr_now], [passed_before()], CFG)] == ["tripwire"]


def test_the_tripwire_does_not_wait_on_an_unread_head_no_review_passed():
    block = reviewed_item("block", head_sha=HEAD)
    pr_now = rebased(patch_ids={NEW_HEAD: "same"}, verdict="success", patch_ids_unread=True)
    assert [action.kind for action in verdicts.decide_tripwire([pr_now], [block], CFG)] == ["tripwire"]


def test_the_tripwire_trips_on_a_success_over_another_change():
    found = verdicts.decide_tripwire([rebased(verdict="success", patch_ids={HEAD: "old", NEW_HEAD: "new"})], [passed_before()], CFG)
    assert [action.kind for action in found] == ["tripwire"]


# --- the review item and the merge check ---


def kinds(prs, items, cfg=CFG):
    return [(action.kind, action.why) for action in decide(list(prs), list(items), {HOMELAB: ""}, cfg)]


def test_a_rebased_head_gets_no_review_item():
    assert ("review", ("ready-and-green",)) not in kinds([rebased()], [passed_before()])


def test_another_change_gets_its_review_item():
    assert ("review", ("ready-and-green",)) in kinds([rebased(patch_ids={HEAD: "old", NEW_HEAD: "new"})], [passed_before()])


def test_the_factorys_own_pr_gets_no_continuation_for_a_carried_pass():
    found = kinds([rebased(author=APP, head_ref="fix/loop-101")], [passed_before()])
    assert not any(kind in ("review", "work") for kind, _ in found)


def test_a_carried_pass_lets_the_head_merge():
    assert merge_block(rebased(verdict="success"), [passed_before()], "", MERGING) is None
    assert ("merge", ("passed-and-green",)) in kinds([rebased(verdict="success")], [passed_before()], MERGING)


def test_another_change_has_no_review_record_to_merge_on():
    found = merge_block(rebased(verdict="success", patch_ids={HEAD: "old", NEW_HEAD: "new"}), [passed_before()], "", MERGING)
    assert found == "no-review-record"


def test_a_queued_review_on_the_head_goes_when_the_same_change_passes():
    # A rebase while the old head's review ran: the new head's review was queued before that
    # pass closed, and the pass now carries.
    queued = pr_item("review", item_id="rev00002", head_sha=NEW_HEAD)
    assert kinds([rebased()], [passed_before(), queued]) == [("supersede", ("carried",))]


def test_a_review_a_run_holds_on_the_head_is_left_to_close():
    held = pr_item("review", item_id="rev00002", head_sha=NEW_HEAD, held_by="run:1")
    assert ("supersede", ("carried",)) not in kinds([rebased()], [passed_before(), held])


def test_review_heads_are_every_head_a_review_item_names():
    items = [passed_before(), pr_item("review", item_id="rev00002", head_sha=NEW_HEAD),
             pr_item("review", 13, item_id="rev00003", head_sha=BETWEEN), pr_item("work", item_id="w0000001", head_sha="d" * 40),
             pr_item("review", 14, item_id="rev00004", repo="sometimeskind/music-pipeline", head_sha=HEAD)]
    assert verdicts.review_heads(items, HOMELAB) == {12: {HEAD, NEW_HEAD}, 13: {BETWEEN}}


def test_an_open_review_on_the_old_head_is_superseded_and_none_written():
    # The old head's review was still queued: no pass to carry, so the new head is reviewed.
    found = kinds([rebased()], [pr_item("review", item_id="rev00001", head_sha=HEAD)])
    assert found == [("supersede", ("head-moved",)), ("review", ("ready-and-green",))]

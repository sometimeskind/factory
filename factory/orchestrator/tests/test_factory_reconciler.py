"""The reconciler's issue rules and the orphaned sweep, one test per rule, against fixture
issues and a fake board."""

import asyncio
import dataclasses
from datetime import UTC, datetime, time, timedelta, timezone

import pytest
from helpers_factory import (
    APP,
    HANDOFF,
    HEAD,
    HOMELAB,
    MERGE,
    MUSIC,
    NOW,
    FakeBoard,
    assess_item,
    config,
    daily_item,
    issue,
    merged,
    pr,
    pr_assess_item,
    pr_item,
    work_item,
)

from factory.orchestrator.reconciler import (
    RECONCILER,
    Action,
    apply,
    decide,
    decide_daily,
    decide_orphans,
    decide_waits,
    issue_hash,
    read_wait_facts,
    revised_from,
    wait_facts_to_read,
)

CFG = config()


def hash_of(an_issue):
    return issue_hash(an_issue, "parked")


def assessed(an_issue, **kw):
    """A closed assess item that ran under the issue's current hash."""
    return assess_item(an_issue.number, is_open=False, input_hash=hash_of(an_issue), **kw)


def why(actions):
    return [(action.kind, action.number, action.why) for action in actions]


# --- open issues ---


def test_a_new_issue_gets_an_assess_item_after_the_quiet_period():
    (action,) = decide([issue()], [], [], CFG, NOW)
    assert (action.kind, action.repo, action.number, action.why) == ("assess", HOMELAB, 101, ("new",))
    assert action.not_before == NOW + timedelta(minutes=10)


def test_an_issue_assessed_under_its_current_hash_gets_nothing():
    one = issue()
    assert decide([one], [], [assessed(one)], CFG, NOW) == []


def test_an_edited_issue_is_changed():
    before = issue(body="old")
    assert why(decide([issue(body="new")], [], [assessed(before)], CFG, NOW)) == [("assess", 101, ("changed",))]


def test_a_changed_work_doc_is_changed():
    before = issue(work_docs=[("101-plan.md", "sha1")])
    after = issue(work_docs=[("101-plan.md", "sha2")])
    assert why(decide([after], [], [assessed(before)], CFG, NOW)) == [("assess", 101, ("changed",))]


def test_a_comment_or_a_label_outside_the_hash_changes_nothing():
    before = issue()
    assert decide([issue(labels=["bug"])], [], [assessed(before)], CFG, NOW) == []


def test_an_issue_reopened_after_its_assessment_is_reopened():
    closed = issue(is_open=False)
    last = assessed(closed, closed_at=NOW - timedelta(days=2))
    reopened = issue(reopened_at=NOW - timedelta(hours=1))
    assert why(decide([reopened], [], [last], CFG, NOW)) == [("assess", 101, ("reopened",))]


def test_a_reopen_before_the_last_assessment_is_only_changed():
    before = issue(body="old", reopened_at=NOW - timedelta(days=9))
    last = assessed(before, closed_at=NOW - timedelta(days=2))
    edited = issue(body="new", reopened_at=NOW - timedelta(days=9))
    assert why(decide([edited], [], [last], CFG, NOW)) == [("assess", 101, ("changed",))]


def test_an_open_item_with_the_reason_is_not_written_again():
    # This is what makes a run of edits one assessment: the first write set the date.
    waiting = assess_item(reasons=["new"])
    assert decide([issue()], [waiting], [], CFG, NOW) == []


def test_a_new_reason_merges_into_the_open_item():
    before = issue(body="old")
    dated = assess_item(reasons=["dated"])
    assert why(decide([issue(body="new")], [dated], [assessed(before)], CFG, NOW)) == [("assess", 101, ("changed",))]


def test_an_open_dated_item_on_an_unchanged_issue_is_left_alone():
    one = issue()
    assert decide([one], [assess_item(reasons=["dated"])], [assessed(one)], CFG, NOW) == []


def test_an_item_a_run_holds_is_left_alone():
    before = issue(body="old")
    held = assess_item(held_by="run:nightly-1", reasons=["new"])
    assert decide([issue(body="new")], [held], [assessed(before)], CFG, NOW) == []


def test_a_closed_item_without_a_hash_is_no_assessment():
    # Closed as superseded or rejected before a run claimed it.
    never_ran = assess_item(is_open=False)
    assert why(decide([issue()], [], [never_ran], CFG, NOW)) == [("assess", 101, ("new",))]


def test_other_stages_and_other_repos_items_are_not_the_issues_assess_item():
    review = dict(assess_item(reasons=["new"]), kind="review")
    elsewhere = assess_item(reasons=["new"], repo="sometimeskind/music-pipeline")
    assert why(decide([issue()], [review, elsewhere], [], CFG, NOW)) == [("assess", 101, ("new",))]


# --- an issue the operator holds (#3499) ---


def held_decide(issues, items=(), assessments=(), *, prs=(), operator=()):
    return decide(list(issues), list(items), list(assessments), CFG, NOW, prs=list(prs), operator_items=list(operator))


def test_a_new_issue_an_operator_item_holds_gets_no_assess_item():
    assert held_decide([issue()], operator=[operator_item()]) == []
    assert held_decide([issue()], operator=[operator_item(holds=True)]) == []


def test_a_new_issue_an_open_pr_references_gets_no_assess_item():
    assert held_decide([issue()], prs=[pr(issues=(101,))]) == []
    assert held_decide([issue()], prs=[pr(repo=MUSIC, issues=(101,), is_draft=True)]) == []


def test_a_pr_of_an_untrusted_author_or_from_a_fork_holds_nothing():
    # Two of the factory's repos are public: a stranger's "Refs #101" must not silence #101.
    for stranger in (pr(issues=(101,), author="someone-else"), pr(repo=MUSIC, issues=(101,), from_fork=True)):
        assert why(held_decide([issue()], prs=[stranger])) == [("assess", 101, ("new",))]
        assert why(sweep([issue()], prs=[stranger])) == [("assess", 101, ("orphaned",))]


def test_a_parent_with_an_open_sub_issue_gets_no_assess_item():
    parent = issue(sub_issues=[f"{HOMELAB}#102"])
    assert why(held_decide([parent, issue(102)])) == [("assess", 102, ("new",))]


def test_a_changed_issue_the_operator_holds_gets_no_assess_item():
    before = issue(body="old")
    assert held_decide([issue(body="new")], assessments=[assessed(before)], operator=[operator_item()]) == []


def test_the_first_pass_after_the_hold_goes_writes_the_usual_reason():
    before = issue(body="old")
    assert why(held_decide([issue()], operator=[operator_item(holds=False)])) == [("assess", 101, ("new",))]
    assert why(held_decide([issue(body="new")], assessments=[assessed(before)], prs=[merged(issues=(101,))])) == [
        ("assess", 101, ("changed",))
    ]


def test_an_unclaimed_item_of_the_reconcilers_reasons_is_superseded_as_held():
    waiting = assess_item(reasons=["changed"])
    (action,) = held_decide([issue(body="new")], [waiting], [assessed(issue(body="old"))], operator=[operator_item()])
    assert (action.kind, action.number, action.why, action.item_id) == ("supersede", 101, ("held",), "item0001")


def test_a_wake_written_before_the_cover_is_superseded_as_held():
    # #3910: the operator closes the last holding item, the board wakes assess, and a new
    # holding item or a PR covers the issue before a run claims the wake.
    covers = {"operator item": {"operator": [operator_item()]}, "trusted PR": {"prs": [pr(issues=(101,))]}}
    for reasons in (
        ["operator-items-closed"], ["deploy-checks-closed"], ["operator-items-closed", "deploy-checks-closed"],
        ["operator-items-closed", "new"], ["changed", "operator-items-closed"],
    ):
        for cover, held_by in covers.items():
            waiting = assess_item(reasons=reasons)
            (action,) = held_decide([issue()], [waiting], [assessed(issue())], **held_by)
            assert (action.kind, action.number, action.why, action.item_id) == ("supersede", 101, ("held",), "item0001"), (reasons, cover)


def test_the_boards_other_wakes_are_left_alone_on_a_held_issue():
    for reasons in (
        ["dated"], ["changed", "dated"], ["operator-items-closed", "dated"], ["orphaned"], ["closed-elsewhere"],
        ["sub-issue-closed"], ["operator-items-closed", "sub-issue-closed"],
    ):
        waiting = assess_item(reasons=reasons)
        assert held_decide([issue()], [waiting], [assessed(issue())], operator=[operator_item()]) == [], reasons
        assert held_decide([issue()], [waiting], [assessed(issue())], prs=[pr(issues=(101,))]) == [], reasons


def test_an_urgent_or_running_item_on_a_held_issue_is_left_alone():
    # An unhealthy deploy check's wake is urgent: a fault on the merge still needs its cause filed.
    for reasons in (["changed"], ["deploy-checks-closed"], ["operator-items-closed"]):
        urgent = dict(assess_item(reasons=reasons), urgent=True)
        running = assess_item(reasons=reasons, held_by="run:assess-1")
        for item in (urgent, running):
            assert held_decide([issue(body="new")], [item], [assessed(issue(body="old"))], operator=[operator_item()]) == [], reasons
            assert held_decide([issue(body="new")], [item], [assessed(issue(body="old"))], prs=[pr(issues=(101,))]) == [], reasons


def test_a_wake_on_an_issue_nothing_holds_is_kept():
    for reasons in (["operator-items-closed"], ["deploy-checks-closed"]):
        waiting = assess_item(reasons=reasons)
        assert held_decide([issue()], [waiting], [assessed(issue())], operator=[operator_item(holds=False)]) == [], reasons
        assert held_decide([issue()], [waiting], [assessed(issue())], prs=[pr(issues=(101,), author="someone-else")]) == [], reasons


def test_once_a_pr_cover_merges_the_sweep_wakes_the_issue_whose_wake_was_superseded():
    # A PR cover's merge may wake nothing (outside deploy_paths, the issue unchanged): the
    # issue is then assessed under its current hash with nothing open, so the sweep takes it.
    waiting = assess_item(reasons=["operator-items-closed"])
    (action,) = held_decide([issue()], [waiting], [assessed(issue())], prs=[pr(issues=(101,))])
    assert action.why == ("held",)
    assert why(sweep([issue()], prs=[merged(issues=(101,))], assessments=[assessed(issue())])) == [("assess", 101, ("orphaned",))]
    # Had the board listed the superseded item as the issue's last, it has no hash: `new`.
    superseded = assess_item(is_open=False)
    assert why(held_decide([issue()], assessments=[superseded], prs=[merged(issues=(101,))])) == [("assess", 101, ("new",))]


def test_a_closed_issue_a_pr_still_references_gets_nothing():
    closed = issue(is_open=False, closed_at=NOW - timedelta(hours=1))
    assert held_decide([closed], prs=[pr(issues=(101,))]) == []


def test_without_prs_or_operator_items_nothing_is_held():
    assert why(decide([issue()], [], [], CFG, NOW)) == [("assess", 101, ("new",))]


# --- a draft a stopped work run left (homelab#4378) ---
# A work run that gives up or forks leaves its PR a draft, and nothing on the PR side moves a
# draft. It holds its issue only while a `work` item is open on that issue or on the PR.


def factory_draft(**kw):
    """The factory's own draft for issue 101: on fix/loop-101, by the App."""
    return pr(**{"author": APP, "head_ref": "fix/loop-101", "is_draft": True, "issues": (101,), **kw})


def test_an_issue_only_a_leftover_factory_draft_covers_is_an_orphan():
    for repo in (HOMELAB, MUSIC):
        assert why(sweep([issue()], prs=[factory_draft(repo=repo)])) == [("assess", 101, ("orphaned",))], repo
    # The stopped run's own item is closed, and another issue's item is not this one's.
    for item in (work_item(is_open=False), work_item(102)):
        assert why(sweep([issue()], prs=[factory_draft()], items=[item])) == [("assess", 101, ("orphaned",))]
    # Nor does the draft keep an edited issue from its usual item.
    before = assessed(issue(body="old"))
    assert why(held_decide([issue(body="new")], assessments=[before], prs=[factory_draft()])) == [("assess", 101, ("changed",))]


def test_a_factory_draft_with_an_open_work_item_holds_its_issue():
    # Queued or claimed, on the issue or, as a continuation, on the PR.
    before = assessed(issue(body="old"))
    for item in (work_item(), work_item(held_by="run:work-1"), pr_item("work", cause="conflict", held_by="run:work-1")):
        assert sweep([issue()], prs=[factory_draft()], items=[item]) == []
        assert held_decide([issue(body="new")], [item], [before], prs=[factory_draft()]) == []


def test_an_operator_item_holds_an_issue_with_a_leftover_factory_draft():
    before = assessed(issue(body="old"))
    assert sweep([issue()], prs=[factory_draft()], operator=[operator_item()]) == []
    assert held_decide([issue(body="new")], assessments=[before], prs=[factory_draft()], operator=[operator_item()]) == []
    assert why(sweep([issue()], prs=[factory_draft()], operator=[operator_item(holds=False)])) == [("assess", 101, ("orphaned",))]


def test_any_other_draft_and_a_ready_factory_pr_still_hold_the_issue():
    for change in (
        {"head_ref": "feat/101-a-change"}, {"head_ref": "fix/loop-101-again"}, {"author": "sometimeskind"}, {"author": HANDOFF},
        {"is_draft": False},
    ):
        assert sweep([issue()], prs=[factory_draft(**change)]) == [], change
        assert held_decide([issue()], prs=[factory_draft(**change)]) == [], change
    # Beside a leftover draft too.
    assert sweep([issue()], prs=[factory_draft(), pr(13, issues=(101,), is_draft=True)]) == []


def test_the_wake_after_a_forks_answered_decision_is_kept_beside_the_factory_draft():
    # The fork's decision holds the issue; its answer closes it, and the board wakes assess.
    waiting = assess_item(reasons=["operator-items-closed"])
    forked = work_item(is_open=False)
    assert held_decide([issue()], [waiting, forked], [assessed(issue())], prs=[factory_draft()]) == []
    # Someone else's draft covers the issue, so there the wake is superseded as before.
    (action,) = held_decide([issue()], [waiting, forked], [assessed(issue())], prs=[pr(issues=(101,), is_draft=True)])
    assert (action.kind, action.why) == ("supersede", ("held",))


# --- a sub-issue closed (#3480) ---
# A parent's last assessment saw a sub-issue open when the sub-issue closed after that
# assessment began: its newest claim, or its close when the board gives no claim.

SUB = f"{HOMELAB}#102"


def parent(closed_hours_ago=None, *, subs=(SUB,), **kw):
    """Issue 101 with its sub-issues, the first closed that many hours ago, or all open."""
    closed = [] if closed_hours_ago is None else [(subs[0], NOW - timedelta(hours=closed_hours_ago))]
    return issue(sub_issues=list(subs), closed_sub_issues=closed, **kw)


def assessed_at(an_issue, hours_ago, *, claimed_hours_ago=None):
    """The issue's last assessment, closed that many hours ago, with its claim when told."""
    item = assessed(an_issue, closed_at=NOW - timedelta(hours=hours_ago))
    if claimed_hours_ago is not None:
        item["claims"] = [{"run": "assess-1", "claimed_at": (NOW - timedelta(hours=claimed_hours_ago)).isoformat()}]
    return item


def test_a_parent_whose_sub_issue_closed_since_its_assessment_gets_one_assess_item():
    # Closed as completed or as not planned alike: the close reason is not read.
    (action,) = held_decide([parent(1)], assessments=[assessed_at(parent(), 2)])
    assert (action.kind, action.repo, action.number, action.why) == ("assess", HOMELAB, 101, ("sub-issue-closed",))
    assert action.not_before == NOW + timedelta(minutes=10)


def test_a_parent_whose_sub_issues_did_not_change_gets_none():
    assert held_decide([parent()], assessments=[assessed_at(parent(), 2)]) == []
    # Closed before the assessment: that assessment saw it closed.
    assert held_decide([parent(3)], assessments=[assessed_at(parent(), 2)]) == []


def test_a_closed_parent_gets_none():
    shut = parent(1, is_open=False, closed_at=NOW - timedelta(hours=3))
    # Assessed once as closed, two hours ago; its sub-issue closed after that.
    assert held_decide([shut], assessments=[assessed_at(shut, 2)]) == []


def test_a_parked_parent_gets_none():
    parked = parent(1, labels=["parked"])
    assert held_decide([parked], assessments=[assessed_at(parent(labels=["parked"]), 2)]) == []


def test_another_authors_parent_gets_nothing():
    theirs = parent(1, author="someone-else")
    assert held_decide([theirs], assessments=[assessed_at(theirs, 2)]) == []


def test_a_parent_with_another_open_sub_issue_is_woken_all_the_same():
    # The open sub-issue holds the parent from `new` and `changed`, not from this wake: assess
    # may file the next sub-issue while one is still open.
    two = parent(1, subs=(SUB, f"{HOMELAB}#103"))
    assessments = [assessed_at(parent(subs=(SUB, f"{HOMELAB}#103")), 2), assessed_at(issue(103), 2)]
    assert why(held_decide([two, issue(103)], assessments=assessments)) == [("assess", 101, ("sub-issue-closed",))]


def test_an_open_item_with_the_reason_is_not_written_again_for_a_sub_issue():
    waiting = assess_item(reasons=["sub-issue-closed"])
    assert held_decide([parent(1)], [waiting], [assessed_at(parent(), 2)]) == []


def test_the_reason_merges_into_an_open_item_of_another_reason():
    dated = assess_item(reasons=["dated"])
    assert why(held_decide([parent(1)], [dated], [assessed_at(parent(), 2)])) == [("assess", 101, ("sub-issue-closed",))]


def test_an_edited_parent_whose_sub_issue_closed_gets_both_reasons():
    last = assessed_at(parent(body="old"), 2)
    assert why(held_decide([parent(1, body="new")], assessments=[last])) == [("assess", 101, ("changed", "sub-issue-closed"))]


def test_a_held_parents_own_reason_item_takes_the_wake_instead_of_being_superseded():
    waiting = assess_item(reasons=["changed"])
    actions = held_decide([parent(1, body="new")], [waiting], [assessed_at(parent(body="old"), 2)], operator=[operator_item()])
    assert why(actions) == [("assess", 101, ("sub-issue-closed",))]


def test_a_running_assessment_is_left_alone_and_its_claim_decides_after():
    running = assess_item(reasons=["dated"], held_by="run:assess-1")
    assert held_decide([parent(1)], [running], [assessed_at(parent(), 3)]) == []
    # The run began two hours ago and closed half an hour ago; the sub-issue closed between.
    last = assessed_at(parent(), 0.5, claimed_hours_ago=2)
    assert why(held_decide([parent(1)], assessments=[last])) == [("assess", 101, ("sub-issue-closed",))]
    # Closed before the run began: the run read it closed.
    last = assessed_at(parent(), 0.5, claimed_hours_ago=2)
    assert held_decide([parent(3)], assessments=[last]) == []


def test_a_parent_never_assessed_is_new_and_nothing_more():
    assert why(held_decide([parent(1)])) == [("assess", 101, ("new",))]
    # A closed item without a hash (superseded before a run) is no assessment either.
    assert why(held_decide([parent(1)], assessments=[assess_item(is_open=False)])) == [("assess", 101, ("new",))]


# --- a parent with an Order list, edited while a sub-issue is open (homelab#4736) ---
# An open sub-issue holds an issue from `changed` (#3499), but not a parent with an Order list:
# an edit may add a chunk that can start, or take away what one waits for.

ORDER = "Intent.\n\n## Order\n\n1. One.\n2. Two.\n"


def edited_parent(before, after, items=(), *, chunk=None, hours_ago=2, claimed_hours_ago=None, **covers):
    """The pass on parent 101, assessed as `before` and now `after`, with sub-issue 102 open
    and itself assessed."""
    chunk = chunk or issue(102)
    last = [assessed_at(before, hours_ago, claimed_hours_ago=claimed_hours_ago), assessed(chunk)]
    return held_decide([after, chunk], items, last, **covers)


def test_an_edited_parent_with_an_order_list_is_changed_although_a_sub_issue_is_open():
    (action,) = edited_parent(parent(body=ORDER), parent(body=ORDER + "3. Three.\n"))
    assert (action.kind, action.repo, action.number, action.why) == ("assess", HOMELAB, 101, ("changed",))
    assert action.not_before == NOW + timedelta(minutes=10)
    # The heading may be one level down, the body GitHub's own newlines, the last line struck.
    for body in (ORDER.replace("## Order", "### Order"), ORDER.replace("\n", "\r\n"), "## Order\n\n~~1. One.~~\n"):
        assert why(edited_parent(parent(body=body), parent(body=body + "An edit.\n"))) == [("assess", 101, ("changed",))], body
    # Not edited, it gets none.
    assert edited_parent(parent(body=ORDER), parent(body=ORDER)) == []


def test_an_edited_issue_without_an_order_list_stays_held_by_its_open_sub_issue():
    for body in ("Intent.\n", "## Order\n\nNot planned yet.\n", "Steps:\n\n1. One.\n", "## Order of work\n\n1. One.\n"):
        assert edited_parent(parent(body=body), parent(body=body + "An edit.\n")) == [], body


def test_an_operator_item_or_a_pr_still_holds_an_edited_parent():
    before, after = parent(body=ORDER), parent(body=ORDER + "3. Three.\n")
    for cover in ({"operator": [operator_item()]}, {"prs": [pr(issues=(101,))]}):
        assert edited_parent(before, after, **cover) == []
        (action,) = edited_parent(before, after, [assess_item(reasons=["changed"])], **cover)
        assert (action.kind, action.number, action.why) == ("supersede", 101, ("held",))


def test_an_edited_parents_own_item_is_kept_and_not_written_again():
    before, after = parent(body=ORDER), parent(body=ORDER + "3. Three.\n")
    assert edited_parent(before, after, [assess_item(reasons=["changed"])]) == []
    # It merges into a wait's dated item, and into a wake of the board's.
    for reason in ("dated", "operator-items-closed"):
        assert why(edited_parent(before, after, [assess_item(reasons=[reason])])) == [("assess", 101, ("changed",))]
    # Not edited, it keeps the wake of an operator item's close all the same (homelab#4757).
    assert edited_parent(before, before, [assess_item(reasons=["operator-items-closed"])]) == []


def test_a_chunk_the_last_assessment_filed_is_no_edit_of_its_parent():
    # The sub-issues are in the hash, so without this each filing would cost a second run.
    before = parent(subs=(), body=ORDER)
    ran = {"hours_ago": 2, "claimed_hours_ago": 3}

    def filed(hours_ago, author=APP):
        return issue(102, author=author, created_at=NOW - timedelta(hours=hours_ago))

    assert edited_parent(before, parent(body=ORDER), chunk=filed(2.5), **ran) == []
    # The same run took an operator's answer in (#3843).
    revised = parent(body=ORDER + "\n\nIntent revised 2026-11-24: Made up.\n", editor=APP)
    assert edited_parent(before, revised, chunk=filed(2.5), **ran) == []
    # An edit beside it is one, and so is a sub-issue someone else filed, or filed since.
    for after, chunk in (
        (parent(body=ORDER + "3. Three.\n"), filed(2.5)), (parent(body=ORDER), filed(2.5, "sometimeskind")), (parent(body=ORDER), filed(1)),
    ):
        assert why(edited_parent(before, after, chunk=chunk, **ran)) == [("assess", 101, ("changed",))]


# --- the wake after an operator item's close on a parent with an Order list (homelab#4757) ---
# The answer may free a chunk, and only an assess run takes it in and files the chunk, so an
# open sub-issue alone does not drop the wake, the parent edited or not.

ANSWERED = (["operator-items-closed"], ["operator-items-closed", "deploy-checks-closed"], ["changed", "operator-items-closed"])


def test_an_answers_wake_on_an_unedited_parent_is_kept_although_a_sub_issue_is_open():
    before = parent(body=ORDER)
    for reasons in ANSWERED:
        assert edited_parent(before, before, [assess_item(reasons=reasons)]) == [], reasons
    # Its last assess item was dropped without a run: kept too, and no `new` beside it.
    waiting = assess_item(reasons=["operator-items-closed"])
    assert after_a_drop(before, assessed_at(before, 5), items=[waiting]) == []
    assert after_a_drop(before, items=[waiting]) == []


def test_an_operator_item_or_a_pr_still_drops_an_answers_wake_on_a_parent():
    before = parent(body=ORDER)
    for reasons in ANSWERED:
        for cover in ({"operator": [operator_item()]}, {"prs": [pr(issues=(101,))]}):
            (action,) = edited_parent(before, before, [assess_item(reasons=reasons)], **cover)
            assert (action.kind, action.number, action.why, action.item_id) == ("supersede", 101, ("held",), "item0001"), (reasons, cover)


def test_a_pr_that_nothing_moves_does_not_drop_an_answers_wake_on_a_parent():
    # Such a PR holds no issue (homelab#3662), so the open sub-issue is the only hold.
    before, orphan = parent(body=ORDER), pr(issues=(101,))
    items, last = [assess_item(reasons=["operator-items-closed"])], [assessed_at(before, 2), assessed(issue(102))]
    stuck = frozenset({(orphan.repo, orphan.number)})
    assert decide([before, issue(102)], items, last, CFG, NOW, prs=[orphan], stuck=stuck) == []


def test_an_answers_wake_on_an_issue_without_an_order_list_is_dropped_while_a_sub_issue_is_open():
    before = parent(body="Intent.\n")
    for reasons in ANSWERED:
        (action,) = edited_parent(before, before, [assess_item(reasons=reasons)])
        assert (action.kind, action.number, action.why, action.item_id) == ("supersede", 101, ("held",), "item0001"), reasons


def test_an_unedited_parents_item_without_an_answers_wake_is_dropped_while_a_sub_issue_is_open():
    before = parent(body=ORDER)
    for reasons in (["deploy-checks-closed"], ["changed"], ["new"]):
        assert why(edited_parent(before, before, [assess_item(reasons=reasons)])) == [("supersede", 101, ("held",))], reasons


# --- a parent whose last assess item was dropped without a run (homelab#4755) ---
# The board's last closed assess item of an issue may be one no run closed: it has no hash and
# no claim. The assessment before it is among the pipeline's closed items.


def dropped(hours_ago=1):
    """A wake on parent 101 that was superseded as `held` before a run claimed it."""
    item = assess_item(item_id="drop0001", is_open=False, reasons=["operator-items-closed"], closed_at=NOW - timedelta(hours=hours_ago))
    return item | {"resolution": "superseded"}


def after_a_drop(after, *runs, items=(), chunk=102, **covers):
    """The pass on parent 101 as `after`, with sub-issue `chunk` open and assessed: the board
    lists the dropped item as the parent's last, and `runs`, its assessments, as closed ones."""
    last = [dropped(), assessed(issue(chunk))]
    return held_decide([after, issue(chunk)], [*items, *runs, *last], last, **covers)


def test_an_edited_parent_is_changed_although_its_last_item_was_dropped_without_a_run():
    before, after = parent(body=ORDER), parent(body=ORDER + "3. Three.\n")
    ran = assessed_at(before, 5)
    assert why(after_a_drop(after, ran)) == [("assess", 101, ("changed",))]
    # The item it gets is neither written again nor superseded as `held`.
    assert after_a_drop(after, ran, items=[assess_item(reasons=["changed"])]) == []
    # An operator's item or a PR holds it as before.
    for cover in ({"operator": [operator_item()]}, {"prs": [pr(issues=(101,))]}):
        assert after_a_drop(after, ran, **cover) == []


def test_an_unedited_parent_whose_last_item_was_dropped_stays_held():
    before = parent(body=ORDER)
    assert after_a_drop(before, assessed_at(before, 5)) == []
    # The newest assessment counts, in whatever order the board lists them.
    runs = [assessed_at(before, 5), assessed_at(parent(body="old"), 9)]
    assert after_a_drop(before, *runs) == after_a_drop(before, *reversed(runs)) == []


def test_a_sub_issues_close_wakes_a_parent_whose_last_item_was_dropped():
    subs = (SUB, f"{HOMELAB}#103")
    before = parent(subs=subs, body=ORDER)
    assert why(after_a_drop(parent(2, subs=subs, body=ORDER), assessed_at(before, 5), chunk=103)) == [("assess", 101, ("sub-issue-closed",))]
    # Closed before that assessment began: it saw the sub-issue closed.
    assert after_a_drop(parent(6, subs=subs, body=ORDER), assessed_at(before, 4, claimed_hours_ago=5), chunk=103) == []


def test_a_parent_whose_only_items_were_dropped_was_never_assessed():
    # Held by its open sub-issue, and `new` once nothing holds it, as before.
    assert after_a_drop(parent(body=ORDER)) == []
    assert why(held_decide([parent(1, body=ORDER)], [dropped()], [dropped()])) == [("assess", 101, ("new",))]


def test_an_issue_without_a_list_is_new_after_a_drop_once_nothing_holds_it():
    # Its hash is its last assessment's, but the dropped wake never ran: as before, `new`.
    assert why(held_decide([issue()], [assessed_at(issue(), 5), dropped()], [dropped()])) == [("assess", 101, ("new",))]


# --- the author rule and parked ---


def test_the_apps_issue_is_assessed():
    assert why(decide([issue(author="app/sometimeskind-pilot")], [], [], CFG, NOW)) == [("assess", 101, ("new",))]


def test_another_authors_open_issue_gets_nothing():
    # homelab#3940: a stranger's issue gets no item and no run, a decision included.
    for author in ("app/renovate", "someone-else", ""):
        assert decide([issue(author=author)], [], [], CFG, NOW) == []


def test_another_authors_closed_issue_gets_nothing():
    gone = issue(author="app/renovate", is_open=False, closed_at=NOW - timedelta(hours=1))
    assert decide([gone], [], [], CFG, NOW) == []


def test_a_parked_issue_gets_nothing():
    assert decide([issue(labels=["parked"])], [], [], CFG, NOW) == []


def test_parking_supersedes_the_unclaimed_assess_item():
    waiting = assess_item(item_id="abcd1234", reasons=["new"])
    (action,) = decide([issue(labels=["parked"])], [waiting], [], CFG, NOW)
    assert (action.kind, action.why, action.item_id) == ("supersede", ("parked",), "abcd1234")


def test_parking_leaves_a_running_assessment_alone():
    held = assess_item(held_by="run:x", reasons=["new"])
    assert decide([issue(labels=["parked"])], [held], [], CFG, NOW) == []


def test_an_unparked_issue_is_assessed_because_parked_is_in_the_hash():
    was_parked = issue(labels=["parked"])
    assert why(decide([issue()], [], [assessed(was_parked)], CFG, NOW)) == [("assess", 101, ("changed",))]


# --- closed issues ---


def closed(hours_ago=1, **kw):
    return issue(is_open=False, closed_at=NOW - timedelta(hours=hours_ago), **kw)


# A closed issue gets no assess run: the role's rule already says its outcome is `none`
# (#3750). The one exception is an urgent item, a deploy check's unhealthy wake: a fault on
# a closed issue's merge still needs an issue filed for its cause.


def test_a_closed_issue_gets_no_assess_item():
    # Never assessed, closed by a merge:
    assert decide([closed()], [], [], CFG, NOW) == []
    # Assessed while open, then closed by a merge:
    assert decide([closed()], [], [assessed(issue())], CFG, NOW) == []
    # Closed by assess itself, by someone else after assess closed it, after another outcome:
    for hours_ago, outcome in ((59 / 60, "close"), (5, "close"), (59 / 60, "work")):
        last = assessed(issue(), closed_at=NOW - timedelta(hours=hours_ago), result={"outcome": outcome})
        assert decide([closed(hours_ago=1)], [], [last], CFG, NOW) == [], (hours_ago, outcome)


def test_an_issue_closed_before_the_window_gets_nothing():
    assert decide([closed(hours_ago=49)], [], [], CFG, NOW) == []


def test_an_unclaimed_item_on_a_closed_issue_is_superseded_as_closed():
    # Whoever wrote it: the reconciler's own reasons, an older reconciler's `closed-elsewhere`,
    # or the board's wakes on an issue that was already closed.
    for reasons in (
        ["closed-elsewhere"], ["operator-items-closed"], ["deploy-checks-closed"], ["dated"], ["new"], ["changed", "dated"],
    ):
        waiting = assess_item(item_id="abcd1234", reasons=reasons)
        (action,) = decide([closed()], [waiting], [], CFG, NOW)
        assert (action.kind, action.number, action.why, action.item_id) == ("supersede", 101, ("closed",), "abcd1234"), reasons


def test_an_urgent_item_on_a_closed_issue_is_kept():
    # An unhealthy deploy check's wake: assess files an issue for the fault's cause.
    urgent = dict(assess_item(reasons=["deploy-checks-closed"]), urgent=True)
    assert decide([closed()], [urgent], [], CFG, NOW) == []
    assert decide([closed()], [urgent], [assessed(issue())], CFG, NOW) == []


def test_a_running_item_on_a_closed_issue_is_left_alone():
    running = assess_item(held_by="run:assess-1", reasons=["operator-items-closed"])
    assert decide([closed()], [running], [], CFG, NOW) == []


def test_an_issue_reopened_after_a_close_is_still_reopened():
    # Its item was superseded while it was closed; the last assessment ran while it was open.
    last = assessed(issue(body="old"), closed_at=NOW - timedelta(days=2))
    reopened = issue(reopened_at=NOW - timedelta(hours=1))
    assert why(decide([reopened], [], [last], CFG, NOW)) == [("assess", 101, ("reopened",))]


def test_an_issue_closed_elsewhere_and_reopened_unedited_is_reopened():
    # homelab#4082: assessed open, closed by a PR or the operator (no assessment since #3750),
    # reopened with nothing edited: its hash is the last assessment's again.
    last = assessed(issue(), closed_at=NOW - timedelta(days=2))
    reopened = issue(reopened_at=NOW - timedelta(hours=1))
    assert why(decide([reopened], [], [last], CFG, NOW)) == [("assess", 101, ("reopened",))]


def test_a_reopen_before_the_last_assessment_of_an_unchanged_issue_wakes_nothing():
    last = assessed(issue(), closed_at=NOW - timedelta(days=2))
    assert decide([issue(reopened_at=NOW - timedelta(days=9))], [], [last], CFG, NOW) == []


# An open assess item on an issue closed before the window can never be claimed: the
# dispatcher claims with the issue's hash, and the reconciler stops reading the issue (#3238).


def test_the_item_of_an_issue_closed_before_the_window_is_superseded():
    waiting = assess_item(item_id="abcd1234", reasons=["closed-elsewhere"])
    (action,) = decide([closed(hours_ago=49)], [waiting], [], CFG, NOW)
    assert (action.kind, action.number, action.why, action.item_id) == ("supersede", 101, ("closed-past-lookback",), "abcd1234")


def test_the_item_of_an_issue_the_read_no_longer_has_is_superseded():
    # Every open issue is read, so an issue missing from the read is closed and out of the window.
    gone = assess_item(102, item_id="abcd1234", reasons=["closed-elsewhere"])
    (action,) = decide([issue()], [gone], [assessed(issue())], CFG, NOW)
    assert (action.kind, action.repo, action.number, action.why, action.item_id) == (
        "supersede", HOMELAB, 102, ("closed-past-lookback",), "abcd1234",
    )


def test_a_repo_whose_closed_read_was_cut_supersedes_nothing_missing_from_it():
    # Over 100 closed issues in the window: the oldest are left out of the read, so one that
    # is missing may be closed inside the window. Only an issue read as closed before it counts.
    gone = assess_item(102, item_id="abcd1234", reasons=["closed-elsewhere"])
    old = assess_item(103, item_id="efgh5678", reasons=["closed-elsewhere"])
    actions = decide([issue(), closed(49, number=103)], [gone, old], [assessed(issue())], CFG, NOW, cut={HOMELAB})
    assert why(actions) == [("supersede", 103, ("closed-past-lookback",))]


def test_the_urgent_item_of_an_issue_closed_inside_the_window_is_left_open():
    waiting = dict(assess_item(reasons=["deploy-checks-closed"]), urgent=True)
    assert decide([closed(hours_ago=47)], [waiting], [], CFG, NOW) == []


def test_the_urgent_item_of_an_issue_closed_before_the_window_is_superseded_all_the_same():
    # Nothing could claim it: the dispatcher needs the hash of an issue no longer read.
    waiting = dict(assess_item(item_id="abcd1234", reasons=["deploy-checks-closed"]), urgent=True)
    (action,) = decide([closed(hours_ago=49)], [waiting], [], CFG, NOW)
    assert (action.kind, action.why, action.item_id) == ("supersede", ("closed-past-lookback",), "abcd1234")


def test_a_held_item_of_an_issue_out_of_the_window_is_left_alone():
    held = assess_item(held_by="run:x", reasons=["closed-elsewhere"])
    assert decide([closed(hours_ago=49)], [held], [], CFG, NOW) == []
    assert decide([], [held], [], CFG, NOW) == []


def test_an_item_on_a_pr_or_a_repo_without_issues_is_not_superseded():
    assert decide([], [pr_assess_item(), assess_item(repo=MUSIC)], [], CFG, NOW) == []


# --- the orphaned sweep ---


def sweep(issues, *, prs=(), items=(), assessments=None, operator=(), decided=(), cfg=CFG):
    """The sweep's actions. Each issue was assessed under its current hash unless told otherwise."""
    if assessments is None:
        assessments = [assessed(one) for one in issues]
    return decide_orphans(list(issues), list(prs), list(items), assessments, list(operator), list(decided), cfg)


def operator_item(number=101, *, holds=None, kind="decision"):
    """An open item of the operator's on an issue, as the board lists it."""
    item = {"id": "oper0001", "assignee": "operator", "kind": kind, "subject": f"issue {HOMELAB}#{number}", "held_by": "human:tom",
            "open": True, "fields": {"kind": kind, "ticket": {"repo": HOMELAB, "number": number}}}
    if holds is not None:
        item["holds"] = holds
    return item


def woken(number, reasons, hours_ago):
    """A closed assessment of the issue, woken for these reasons."""
    return assess_item(number, is_open=False, reasons=reasons, input_hash="h", closed_at=NOW - timedelta(hours=hours_ago))


def test_an_orphan_is_assessed_again_at_once():
    (action,) = sweep([issue()])
    assert (action.kind, action.repo, action.number, action.why) == ("assess", HOMELAB, 101, ("orphaned",))
    assert action.not_before is None and action.subject == "issue"


def test_an_issue_with_an_open_assess_item_is_no_orphan():
    assert sweep([issue()], items=[assess_item(reasons=["dated"])]) == []


def test_an_issue_whose_assess_item_a_run_holds_is_no_orphan():
    assert sweep([issue()], items=[assess_item(held_by="run:assess-1")]) == []


def test_an_issue_named_by_an_open_deploy_check_is_no_orphan():
    waiting = pr_item("deploy-check", merge_sha=MERGE, issues=[{"repo": HOMELAB, "number": 101}])
    assert sweep([issue()], items=[waiting]) == []


def test_an_issue_that_is_the_ticket_of_an_open_pr_approve_item_is_no_orphan():
    waiting = pr_item("pr-approve", held_by="process:reconciler", ticket={"repo": HOMELAB, "number": 101})
    assert sweep([issue()], items=[waiting]) == []


def test_an_issue_whose_merged_pr_has_an_open_stage_item_is_no_orphan():
    # A continuation a run still holds on a PR that has merged meanwhile.
    held = pr_item("work", cause="conflict", held_by="run:work-1")
    assert sweep([issue()], prs=[merged(issues=(101,))], items=[held]) == []


def test_a_satellite_prs_open_stage_item_covers_the_homelab_issue():
    held = pr_item("work", repo=MUSIC, cause="conflict", held_by="run:work-1")
    assert sweep([issue()], prs=[merged(repo=MUSIC, issues=(101,))], items=[held]) == []


def test_a_closed_stage_item_does_not_cover():
    done = pr_item("deploy-check", is_open=False, merge_sha=MERGE, issues=[{"repo": HOMELAB, "number": 101}])
    assert why(sweep([issue()], items=[done])) == [("assess", 101, ("orphaned",))]


def test_another_issues_stage_item_does_not_cover():
    assert why(sweep([issue()], items=[assess_item(102)], assessments=[assessed(issue())])) == [("assess", 101, ("orphaned",))]


def test_an_issue_the_operator_holds_an_item_on_is_no_orphan():
    assert sweep([issue()], operator=[operator_item()]) == []
    assert sweep([issue()], operator=[operator_item(holds=True)]) == []


def test_an_operator_item_that_does_not_hold_does_not_cover():
    assert why(sweep([issue()], operator=[operator_item(holds=False)])) == [("assess", 101, ("orphaned",))]


def test_another_issues_operator_item_does_not_cover():
    assert why(sweep([issue()], operator=[operator_item(102)])) == [("assess", 101, ("orphaned",))]


def test_an_issue_an_open_pr_references_is_no_orphan():
    assert sweep([issue()], prs=[pr(issues=(101,), is_draft=True)]) == []
    assert sweep([issue()], prs=[pr(repo=MUSIC, issues=(101,))]) == []


def test_an_issue_whose_next_work_item_follows_a_merged_pr_is_no_orphan():
    # A work run closed ready with more; its PR merged and went live, and the board wrote the
    # issue's next work item. The merged PR no longer covers the issue; the item does (#3001).
    following = {"id": "work0002", "kind": "work", "assignee": "work", "subject": f"issue {HOMELAB}#101", "open": True,
                 "held_by": None, "fields": {"kind": "work", "repo": HOMELAB, "issue": {"repo": HOMELAB, "number": 101},
                                             "follows": {"repo": HOMELAB, "number": 13}, "pull_requests": 2}}
    assert sweep([issue()], prs=[merged(issues=(101,))], items=[following]) == []


def test_a_merged_or_closed_pr_does_not_cover():
    gone = [merged(issues=(101,)), pr(13, state="closed", closed_at=NOW, issues=(101,))]
    assert why(sweep([issue()], prs=gone)) == [("assess", 101, ("orphaned",))]


def test_an_open_pr_that_references_another_issue_does_not_cover():
    assert why(sweep([issue()], prs=[pr(issues=(102,))])) == [("assess", 101, ("orphaned",))]


def test_an_issue_with_an_open_sub_issue_is_no_orphan():
    parent = issue(sub_issues=[f"{HOMELAB}#102"])
    assert [action.number for action in sweep([parent, issue(102)])] == [102]


def test_a_closed_sub_issue_does_not_cover():
    parent = issue(sub_issues=[f"{HOMELAB}#102"])
    done = issue(102, is_open=False, closed_at=NOW - timedelta(hours=1))
    assert why(sweep([parent, done])) == [("assess", 101, ("orphaned",))]


def test_an_issue_with_an_action_decided_in_this_pass_is_no_orphan():
    decided = [Action("orphan-decision", HOMELAB, 101, ("orphaned-limit",))]
    assert sweep([issue()], decided=decided) == []


def test_an_issue_whose_pr_got_an_action_in_this_pass_is_no_orphan():
    # The PR merged a minute ago: its deploy-check is being written.
    decided = [Action("deploy-check", HOMELAB, 12, ("merged",), subject="pr", head=HEAD)]
    assert sweep([issue()], prs=[merged(issues=(101,))], decided=decided) == []


def test_an_action_on_the_pr_of_the_same_number_does_not_cover_the_issue():
    decided = [Action("review", HOMELAB, 101, ("ready-and-green",), subject="pr", head=HEAD)]
    assert why(sweep([issue()], prs=[merged(101)], decided=decided)) == [("assess", 101, ("orphaned",))]


def test_a_parked_issue_is_no_orphan():
    assert sweep([issue(labels=["parked"])]) == []


def test_another_authors_issue_is_no_orphan():
    assert sweep([issue(author="someone-else")]) == []


def test_a_closed_issue_is_no_orphan():
    assert sweep([issue(is_open=False, closed_at=NOW - timedelta(hours=1))]) == []


def test_an_issue_that_was_never_assessed_is_no_orphan():
    # The issue side writes its `new` item.
    assert sweep([issue()], assessments=[]) == []
    assert sweep([issue()], assessments=[assess_item(is_open=False)]) == []


def test_an_issue_edited_since_its_assessment_is_no_orphan():
    # The issue side writes its `changed` item.
    assert sweep([issue(body="new")], assessments=[assessed(issue(body="old"))]) == []


def test_orphans_are_ordered_and_deterministic():
    issues = [issue(103), issue(101), issue(102)]
    assert [action.number for action in sweep(issues)] == [101, 102, 103]
    assert sweep(issues) == sweep(list(reversed(issues)))


def test_one_assessment_the_sweep_woke_is_followed_by_another():
    assert why(sweep([issue()], items=[woken(101, ["orphaned"], 1)])) == [("assess", 101, ("orphaned",))]


def test_after_the_limit_of_sweep_only_assessments_the_next_is_a_decision():
    earlier = [woken(101, ["orphaned"], 2), woken(101, ["orphaned"], 1)]
    (action,) = sweep([issue()], items=earlier)
    assert (action.kind, action.number, action.why) == ("orphan-decision", 101, ("orphaned-limit",))


def test_only_assessments_in_a_row_count_toward_the_limit():
    earlier = [woken(101, ["orphaned"], 3), woken(101, ["changed"], 2), woken(101, ["orphaned"], 1)]
    assert why(sweep([issue()], items=earlier)) == [("assess", 101, ("orphaned",))]


def test_an_assessment_woken_for_another_reason_too_is_not_the_sweeps_alone():
    earlier = [woken(101, ["orphaned"], 2), woken(101, ["orphaned", "changed"], 1)]
    assert why(sweep([issue()], items=earlier)) == [("assess", 101, ("orphaned",))]


def test_another_issues_sweep_assessments_do_not_count():
    earlier = [woken(102, ["orphaned"], 2), woken(102, ["orphaned"], 1)]
    assert why(sweep([issue()], items=earlier)) == [("assess", 101, ("orphaned",))]


def test_the_orphan_limit_comes_from_the_config():
    earlier = [woken(101, ["orphaned"], 1)]
    assert why(sweep([issue()], items=earlier, cfg=config(orphan_limit=1))) == [("orphan-decision", 101, ("orphaned-limit",))]


# --- the orphaned limit's decision, written under its key (homelab#4095) ---

ORPHAN_KEY = "orphaned-limit:homelab:101"


def orphan_decision(number=101, *, is_open=True, held_by="human:tom", hours_ago=3):
    """The decision the sweep wrote under its key, as `list_pipeline_items` lists it: the
    operator holds it."""
    item = {
        "id": f"dec00{number}", "assignee": "operator", "kind": "decision", "key": f"orphaned-limit:homelab:{number}",
        "subject": f"issue {HOMELAB}#{number}", "held_by": held_by, "open": is_open,
        "created_by": RECONCILER, "created_at": (NOW - timedelta(hours=hours_ago)).isoformat(),
        "fields": {"kind": "decision", "ticket": {"repo": HOMELAB, "number": number}, "summary": "made up", "options": ["a", "b"]},
    }
    if not is_open:
        item |= {"closed_at": (NOW - timedelta(hours=1)).isoformat(), "resolution": "answered", "result": {"option": 1}}
    return item


def test_the_orphaned_limit_is_a_decision_item_under_its_key_with_the_issue_as_ticket():
    earlier = [woken(101, ["orphaned"], 2), woken(101, ["orphaned"], 1)]
    (action,) = sweep([issue()], items=earlier)
    assert (action.kind, action.subject, action.item_key) == ("orphan-decision", "issue", ORPHAN_KEY)
    assert action.item["kind"] == "decision" and action.item["ticket"] == {"repo": HOMELAB, "number": 101}
    assert len(action.item["summary"]) <= 500
    # Look at it by hand or park it: no option raises the limit.
    assert [option.split(":", 1)[0] for option in action.item["options"]] == ["Look at it by hand", "Park it"]


def test_the_orphaned_limit_decision_is_written_once_per_key():
    earlier = [woken(101, ["orphaned"], 4), woken(101, ["orphaned"], 3)]
    # Open, it holds the issue; closed within the lookback, its key is known.
    assert sweep([issue()], items=[*earlier, orphan_decision()]) == []
    assert sweep([issue()], items=[*earlier, orphan_decision(is_open=False)]) == []
    # Another issue's decision is not this one's.
    assert why(sweep([issue()], items=[*earlier, orphan_decision(102, is_open=False)])) == [("orphan-decision", 101, ("orphaned-limit",))]


def test_a_closed_issue_closes_its_orphaned_limit_decision():
    gone = issue(is_open=False, closed_at=NOW - timedelta(hours=1))
    (action,) = decide([gone], [orphan_decision()], [], CFG, NOW)
    assert (action.kind, action.number, action.why, action.item_id) == ("supersede", 101, ("closed",), "dec00101")


def test_an_issue_closed_before_the_window_closes_its_orphaned_limit_decision():
    # Every open issue is read, so one missing from the read is closed and out of the window.
    assert why(decide([], [orphan_decision()], [], CFG, NOW)) == [("supersede", 101, ("closed",))]
    # Unless the read of closed issues was cut: it may be one of those left out.
    assert decide([], [orphan_decision()], [], CFG, NOW, cut={HOMELAB}) == []


def test_an_assess_run_that_closed_since_closes_the_orphaned_limit_decision():
    one = issue()
    ran = assessed(one, closed_at=NOW - timedelta(hours=1))
    assert why(decide([one], [orphan_decision(hours_ago=3)], [ran], CFG, NOW)) == [("supersede", 101, ("assessed",))]
    # The same run listed with the pipeline's items closes it too.
    assert ("supersede", 101, ("assessed",)) in why(decide([one], [orphan_decision(hours_ago=3), ran], [], CFG, NOW))


def test_the_orphaned_limit_decision_stays_while_its_fact_holds():
    one = issue()
    before = assessed(one, closed_at=NOW - timedelta(hours=4))
    assert decide([one], [orphan_decision(hours_ago=3)], [before], CFG, NOW) == []
    # An assess item closed without a run (superseded) is no assessment.
    skipped = assess_item(101, is_open=False, closed_at=NOW - timedelta(hours=1))
    assert decide([one], [orphan_decision(hours_ago=3)], [skipped, before], CFG, NOW) == []


def test_an_orphaned_limit_decision_a_run_holds_or_that_is_closed_is_left_alone():
    gone = issue(is_open=False, closed_at=NOW - timedelta(hours=1))
    assert decide([gone], [orphan_decision(held_by="run:assess-1")], [], CFG, NOW) == []
    assert decide([gone], [orphan_decision(is_open=False)], [], CFG, NOW) == []


# --- apply ---


def test_decisions_are_deterministic_and_ordered():
    issues = [issue(103), issue(101), issue(102)]
    assert [a.number for a in decide(issues, [], [], CFG, NOW)] == [101, 102, 103]
    assert decide(issues, [], [], CFG, NOW) == decide(list(reversed(issues)), [], [], CFG, NOW)


def test_apply_writes_in_the_boards_tool_shapes():
    board = FakeBoard()
    actions = [
        Action("assess", HOMELAB, 101, ("new",), not_before=NOW + timedelta(minutes=10)),
        Action("supersede", HOMELAB, 102, ("parked",), item_id="abcd1234"),
    ]
    written, errors = asyncio.run(apply(actions, board, write=True))
    assert (written, errors) == (2, [])
    assert board.writes == [({"kind": "assess", "issue": {"repo": HOMELAB, "number": 101}}, "2026-11-24T12:10:00+00:00", ["new"], None)]
    assert board.closes == [("abcd1234", "parked", True)]


def test_apply_writes_each_decision_as_an_operator_item_under_its_key():
    # homelab#4095: no decision is only logged any more.
    board = FakeBoard()
    item = {"kind": "decision", "ticket": {"repo": HOMELAB, "number": 103}, "summary": "made up", "options": ["one", "two"]}
    actions = [
        Action("orphan-decision", HOMELAB, 103, ("orphaned-limit",), item=item, item_key="orphaned-limit:homelab:103"),
        Action("pr-decision", HOMELAB, 12, ("closed-unmerged",), subject="pr", head=HEAD, item=item, item_key="closed-unmerged:homelab:12"),
    ]
    assert asyncio.run(apply(actions, board, write=True)) == (2, [])
    assert board.operator_writes == [(item, "orphaned-limit:homelab:103", False), (item, "closed-unmerged:homelab:12", False)]


def test_apply_writes_nothing_unless_told_to():
    board = FakeBoard()
    actions = [Action("assess", HOMELAB, 101, ("new",), not_before=NOW)]
    assert asyncio.run(apply(actions, board, write=False)) == (0, [])
    assert board.writes == [] and board.closes == []


def test_one_refused_write_does_not_stop_the_rest():
    board = FakeBoard(refuse={101})
    actions = [Action("assess", HOMELAB, n, ("new",), not_before=NOW) for n in (101, 102)]
    taken = []
    written, errors = asyncio.run(apply(actions, board, write=True, taken=taken))
    assert written == 1 and len(errors) == 1 and "#101" in errors[0]
    assert taken == [actions[1]]


def test_apply_writes_a_review_and_a_continuation_as_stage_items():
    board = FakeBoard()
    review = {"kind": "review", "repo": HOMELAB, "number": 12, "head_sha": HEAD}
    work = {"kind": "work", "repo": HOMELAB, "number": 13, "head_sha": HEAD, "cause": "conflict"}
    actions = [
        Action("review", HOMELAB, 12, ("ready-and-green",), subject="pr", head=HEAD, item=review),
        Action("work", HOMELAB, 13, ("conflict",), subject="pr", head=HEAD, item=work),
    ]
    assert asyncio.run(apply(actions, board, write=True)) == (2, [])
    assert board.writes == [(review, None, [], None), (work, None, [], None)]


def test_apply_writes_an_urgent_prs_items_urgent_and_the_rest_ordinary():
    # #3460: the PR references an issue with an open urgent item, or came from an urgent work item.
    board = FakeBoard()
    review = {"kind": "review", "repo": HOMELAB, "number": 12, "head_sha": HEAD}
    merge = {"kind": "merge", "repo": HOMELAB, "number": 13, "head_sha": HEAD}
    check = {"kind": "deploy-check", "repo": HOMELAB, "number": 14, "merge_sha": MERGE, "issues": []}
    actions = [
        Action("review", HOMELAB, 12, ("ready-and-green",), subject="pr", head=HEAD, item=review, urgent=True),
        Action("merge", HOMELAB, 13, ("passed-and-green",), subject="pr", head=HEAD, item=merge),
        Action("deploy-check", HOMELAB, 14, ("merged",), subject="pr", head=HEAD, item=check, not_before=NOW, urgent=True),
    ]
    assert asyncio.run(apply(actions, board, write=True)) == (3, [])
    assert [write[0] for write in board.writes] == [review, merge, check]
    assert board.urgent_writes == [review, check]


def test_apply_writes_a_claimable_deploy_check_with_its_date():
    board = FakeBoard()
    item = {"kind": "deploy-check", "repo": HOMELAB, "number": 12, "merge_sha": MERGE, "issues": [{"repo": HOMELAB, "number": 101}]}
    action = Action("deploy-check", HOMELAB, 12, ("merged",), subject="pr", head=HEAD, item=item, not_before=NOW + timedelta(minutes=7))
    assert asyncio.run(apply([action], board, write=True)) == (1, [])
    assert board.writes == [(item, "2026-11-24T12:07:00+00:00", [], None)]


def test_apply_writes_a_deploy_check_that_needs_no_session_closed():
    board = FakeBoard()
    item = {"kind": "deploy-check", "repo": MUSIC, "number": 12, "merge_sha": MERGE, "issues": []}
    action = Action("deploy-check", MUSIC, 12, ("deploys-through-homelab",), subject="pr", head=HEAD, item=item, closed_as="deploys-through-homelab")
    assert asyncio.run(apply([action], board, write=True)) == (1, [])
    assert board.writes == [(item, None, [], "deploys-through-homelab")]


def test_apply_writes_the_apply_items_first_and_the_deploy_check_after_them():
    # The operator's terraform-apply items, then the deploy-check that waits on them (#3312).
    board = FakeBoard()
    item = {"kind": "deploy-check", "repo": HOMELAB, "number": 12, "merge_sha": MERGE, "issues": [], "hand_applied": ["desec", "hetzner"]}
    desec, hetzner = ({"kind": "terraform-apply", "module": module} for module in ("desec", "hetzner"))
    action = Action(
        "deploy-check", HOMELAB, 12, ("merged",), subject="pr", head=HEAD, item=item, not_before=NOW,
        after_items=(("apply:homelab:12:desec", desec), ("apply:homelab:12:hetzner", hetzner)),
    )
    assert asyncio.run(apply([action], board, write=True)) == (1, [])
    assert board.operator_writes == [(desec, "apply:homelab:12:desec", False), (hetzner, "apply:homelab:12:hetzner", False)]
    assert board.writes == [(item, NOW.isoformat(), [], None)]
    assert board.afters == [["op000001", "op000002"]]


def test_apply_writes_a_deploy_check_after_an_open_item_by_its_id():
    # A merged session bump's check waits on the session item already open (#3738): no
    # operator item is written for it.
    board = FakeBoard()
    item = {"kind": "deploy-check", "repo": HOMELAB, "number": 12, "merge_sha": MERGE, "issues": []}
    hetzner = {"kind": "terraform-apply", "module": "hetzner"}
    action = Action(
        "deploy-check", HOMELAB, 12, ("merged",), subject="pr", head=HEAD, item=item, not_before=NOW,
        after_ids=("ses00012",), after_items=(("apply:homelab:12:hetzner", hetzner),),
    )
    assert asyncio.run(apply([action], board, write=True)) == (1, [])
    assert board.operator_writes == [(hetzner, "apply:homelab:12:hetzner", False)]
    assert board.afters == [["ses00012", "op000001"]]


def test_a_refused_apply_item_writes_no_deploy_check():
    # The next pass writes both again: the board answers the open apply item by its key.
    board = FakeBoard(refuse={"terraform-apply"})
    action = Action(
        "deploy-check", HOMELAB, 12, ("merged",), subject="pr", head=HEAD, item={"kind": "deploy-check"},
        after_items=(("apply:homelab:12:hetzner", {"kind": "terraform-apply"}),),
    )
    written, errors = asyncio.run(apply([action], board, write=True))
    assert (written, board.writes, len(errors)) == (0, [], 1)


def test_apply_writes_a_pr_approve_item_as_an_operator_item():
    board = FakeBoard()
    item = {"kind": "pr-approve", "repo": HOMELAB, "number": 12, "head_sha": HEAD, "machine": "browser", "summary": "made up"}
    action = Action("pr-approve", HOMELAB, 12, ("code-owned",), subject="pr", head=HEAD, item=item)
    assert asyncio.run(apply([action], board, write=True)) == (1, [])
    assert board.operator_writes == [item] and board.writes == []


def test_apply_closes_as_done_or_as_superseded():
    board = FakeBoard()
    actions = [
        Action("done", HOMELAB, 12, ("approved",), subject="pr", head=HEAD, item_id="appr0001"),
        Action("supersede", HOMELAB, 13, ("head-moved",), subject="pr", head=HEAD, item_id="rev00001"),
    ]
    assert asyncio.run(apply(actions, board, write=True)) == (2, [])
    assert board.closes == [("appr0001", "approved", False), ("rev00001", "head-moved", True)]


def test_apply_sends_the_link_of_the_comment_a_close_rests_on():
    # homelab#4506; two items closed on one issue are two actions, so the tick logs both.
    link = f"https://github.com/{HOMELAB}/issues/101#issuecomment-1"
    board = FakeBoard()
    actions = [Action("done", HOMELAB, 101, ("commented",), item_id=item_id, comment=link) for item_id in ("sess0001", "sess0002")]
    assert asyncio.run(apply(actions, board, write=True)) == (2, [])
    assert board.closes == [("sess0001", "commented", False, link), ("sess0002", "commented", False, link)]
    assert len({action.key for action in actions}) == 2


def test_apply_writes_an_orphans_assess_item_without_a_date():
    board = FakeBoard()
    assert asyncio.run(apply([Action("assess", HOMELAB, 101, ("orphaned",))], board, write=True)) == (1, [])
    assert board.writes == [({"kind": "assess", "issue": {"repo": HOMELAB, "number": 101}}, None, ["orphaned"], None)]


def test_apply_keeps_the_order_of_the_actions():
    board, order = FakeBoard(), []
    board.close_for_fact, close = (lambda *a, **kw: order.append("close") or close(*a, **kw)), board.close_for_fact
    board.write_stage_item, write = (lambda *a, **kw: order.append("write") or write(*a, **kw)), board.write_stage_item
    actions = [
        Action("supersede", HOMELAB, 12, ("head-moved",), subject="pr", head=HEAD, item_id="rev00001"),
        Action("review", HOMELAB, 12, ("ready-and-green",), subject="pr", head=HEAD, item={"kind": "review", "repo": HOMELAB, "number": 12, "head_sha": HEAD}),
    ]
    asyncio.run(apply(actions, board, write=True))
    assert order == ["close", "write"]


def test_a_refused_pr_write_names_the_pr_and_its_head():
    board = FakeBoard(refuse={12})
    item = {"kind": "review", "repo": HOMELAB, "number": 12, "head_sha": HEAD}
    written, errors = asyncio.run(apply([Action("review", HOMELAB, 12, ("ready-and-green",), subject="pr", head=HEAD, item=item)], board, write=True))
    assert written == 0 and errors == [f"review pr {HOMELAB}#12 ready-and-green {HEAD[:12]}: the board refused it"]


# --- an assess item on a PR (factory-board#18) ---
# The board writes it, urgent, when a PR that references no issue had its deploy-check close
# unhealthy: `issue` null, `pr` set. The PR's number shares the repo's numbering with its
# issues, so each test puts it on number 101, where issue 101 lives.


def test_an_assess_item_on_a_pr_does_not_stand_in_for_the_issues_item():
    (action,) = decide([issue(101)], [pr_assess_item(101)], [], CFG, NOW)
    assert (action.kind, action.number, action.why) == ("assess", 101, ("new",))


def test_parking_an_issue_does_not_supersede_an_assess_item_on_a_pr():
    assert decide([issue(101, labels=["parked"])], [pr_assess_item(101)], [], CFG, NOW) == []


def test_a_closed_assess_item_on_a_pr_is_not_the_issues_last_assessment():
    one = issue(101)
    closed = pr_assess_item(101, is_open=False)
    closed["input_hash"] = hash_of(one)
    assert why(decide([one], [], [closed], CFG, NOW)) == [("assess", 101, ("new",))]


def test_an_issue_item_with_a_pr_key_is_still_the_issues_item():
    # Since factory-board#18 an assess item on an issue carries "pr": null.
    item = assess_item(101, reasons=["new"])
    item["fields"]["pr"] = None
    assert decide([issue(101)], [item], [], CFG, NOW) == []


def test_an_open_assess_item_on_a_pr_covers_no_issue_of_its_number():
    assert why(sweep([issue(101)], items=[pr_assess_item(101)])) == [("assess", 101, ("orphaned",))]


def test_an_open_assess_item_on_a_pr_covers_the_issues_that_pr_now_references():
    assert sweep([issue(101)], prs=[merged(12, issues=(101,))], items=[pr_assess_item(12)]) == []


def test_assessments_on_a_pr_do_not_count_toward_an_issues_sweep_limit():
    on_pr = [pr_assess_item(101, item_id=f"prass00{n}", is_open=False, closed_at=NOW - timedelta(hours=n)) for n in (1, 2)]
    for item in on_pr:
        item |= {"reasons": ["orphaned"], "input_hash": "h"}
    assert why(sweep([issue(101)], items=on_pr)) == [("assess", 101, ("orphaned",))]


# --- an assess run's own revision (#3843) ---
# The run that takes an operator's answer in appends one `Intent revised` line with
# `issue.py revise`, as the App, and goes on to decide: its line wakes no `changed` item.

BEFORE = "The intent.\n"
LINE = "\n\nIntent revised 2026-12-15: Only the weekly run is in scope.\n"


def revised(before, line=LINE, editor=APP):
    """The issue after `issue.py revise` appended `line` to its body, edited last by `editor`."""
    return dataclasses.replace(before, body=before.body + line, editor=editor)


def test_the_factorys_appended_intent_revised_line_wakes_no_changed_item():
    before = issue(body=BEFORE)
    assert decide([revised(before)], [], [assessed(before)], CFG, NOW) == []


def test_the_line_on_a_body_without_a_trailing_newline_or_with_crlf_wakes_nothing():
    for body, line in (("The intent.", LINE), ("The intent.\r\n", LINE.replace("\n", "\r\n"))):
        before = issue(body=body)
        assert decide([revised(before, line)], [], [assessed(before)], CFG, NOW) == []


def test_the_same_line_appended_by_someone_else_is_changed():
    before = issue(body=BEFORE)
    by_hand = revised(before, editor="sometimeskind")
    assert why(decide([by_hand], [], [assessed(before)], CFG, NOW)) == [("assess", 101, ("changed",))]


def test_an_edit_beyond_the_appended_line_is_changed():
    before = issue(body=BEFORE)
    widened = revised(issue(body="The intent, widened.\n"))
    assert why(decide([widened], [], [assessed(before)], CFG, NOW)) == [("assess", 101, ("changed",))]
    retitled = dataclasses.replace(revised(before), title="another title")
    assert why(decide([retitled], [], [assessed(before)], CFG, NOW)) == [("assess", 101, ("changed",))]


def test_a_line_someone_else_appended_before_the_factorys_is_changed():
    before = issue(body=BEFORE)
    by_hand = revised(before, "\n\nIntent revised 2026-12-14: Widened by hand.\n", editor="sometimeskind")
    assert why(decide([revised(by_hand)], [], [assessed(before)], CFG, NOW)) == [("assess", 101, ("changed",))]


def test_two_appended_lines_are_changed():
    before = issue(body=BEFORE)
    twice = revised(revised(before), "\n\nIntent revised 2026-12-15: And the daily run.\n")
    assert why(decide([twice], [], [assessed(before)], CFG, NOW)) == [("assess", 101, ("changed",))]


def test_the_app_editing_the_body_otherwise_is_changed():
    before = issue(body=BEFORE)
    rewritten = issue(body="The intent, rewritten.\n", editor=APP)
    assert why(decide([rewritten], [], [assessed(before)], CFG, NOW)) == [("assess", 101, ("changed",))]
    mid_body = revised(before, LINE + "More text.\n")
    assert why(decide([mid_body], [], [assessed(before)], CFG, NOW)) == [("assess", 101, ("changed",))]


def test_an_issue_assessed_after_its_revision_is_changed_by_the_next_edit():
    now = revised(issue(body=BEFORE))
    assert decide([now], [], [assessed(now)], CFG, NOW) == []
    edited = dataclasses.replace(now, body=now.body + "A later edit.\n", editor="sometimeskind")
    assert why(decide([edited], [], [assessed(now)], CFG, NOW)) == [("assess", 101, ("changed",))]


def test_revised_from_is_the_hash_before_the_line():
    before = issue(body=BEFORE)
    assert revised_from(revised(before), "parked") == hash_of(before)
    assert revised_from(before, "parked") is None
    assert revised_from(revised(before, editor="sometimeskind"), "parked") is None


def test_the_orphaned_sweep_reads_a_revised_issue_as_assessed():
    before = issue(body=BEFORE)
    assert why(sweep([revised(before)], assessments=[assessed(before)])) == [("assess", 101, ("orphaned",))]
    by_hand = revised(before, editor="sometimeskind")
    assert sweep([by_hand], assessments=[assessed(before)]) == []


# --- the satellite chain (#3978) ---


def test_apply_writes_a_carried_deploy_check_closed_with_the_check_it_names():
    board = FakeBoard()
    item = {"kind": "deploy-check", "repo": MUSIC, "number": 7, "merge_sha": MERGE, "issues": [{"repo": HOMELAB, "number": 101}]}
    action = Action(
        "deploy-check", MUSIC, 7, ("carried",), subject="pr", head=HEAD, item=item, closed_as="unhealthy", carried_by="chk00030"
    )
    assert asyncio.run(apply([action], board, write=True)) == (1, [])
    assert board.writes == [(item, None, [], "unhealthy")]
    assert board.carried == [(item, "chk00030")]


def test_apply_names_no_carrying_check_for_any_other_deploy_check():
    board = FakeBoard()
    item = {"kind": "deploy-check", "repo": HOMELAB, "number": 12, "merge_sha": MERGE, "issues": []}
    action = Action("deploy-check", HOMELAB, 12, ("nothing-to-deploy",), subject="pr", head=HEAD, item=item, closed_as="nothing-to-deploy")
    assert asyncio.run(apply([action], board, write=True)) == (1, [])
    assert board.carried == []


def test_apply_writes_a_chain_decision_under_its_key():
    board = FakeBoard()
    item = {"kind": "decision", "summary": "made up", "options": ["one", "two"]}
    action = Action("chain-decision", MUSIC, 7, ("chain-build-failed",), subject="pr", head=HEAD, item=item, item_key="chain-build:music-pipeline:7")
    assert asyncio.run(apply([action], board, write=True)) == (1, [])
    assert board.operator_writes == [(item, "chain-build:music-pipeline:7", False)]


def test_an_issue_a_waiting_chained_merge_references_is_no_orphan():
    # Its deploy check is written once the digest PR's closes, and that wakes assess: the
    # sweep must not wake it before the image is live.
    waiting = merged(7, repo=MUSIC, issues=(101,))
    assert decide_orphans([issue(101)], [waiting], [], [assessed(issue(101))], [], [], CFG, chained=[waiting]) == []
    assert why(sweep([issue(101)], prs=[waiting])) == [("assess", 101, ("orphaned",))]


# --- a wait's GitHub facts (homelab#4176) ---
# The board keeps the facts an assess run's wait named on the dated item, as `waits_on`. The
# reconciler wakes it with `waited-fact` when an issue it names is closed or a PR it names is
# merged, the facts in the item's `woken_by`.

ELSEWHERE = "someone/elsewhere"


def closed_fact(number, repo=HOMELAB):
    return {"fact": "issue-closed", "repo": repo, "number": number}


def merged_fact(number, repo=HOMELAB):
    return {"fact": "pr-merged", "repo": repo, "number": number}


def dated(number, *facts, woken=(), **kw):
    """A dated assess item as the board writes it from a wait with `on`."""
    kw.setdefault("item_id", "dat00001")
    item = assess_item(number, reasons=["dated"], **kw)
    item["fields"]["waits_on"] = list(facts)
    if woken:
        item["fields"]["woken_by"] = list(woken)
    return item


def wakes(actions):
    return [(action.kind, action.number, action.why, action.item["woken_by"]) for action in actions]


def closed_issue(number, hours_ago=1):
    return issue(number, is_open=False, closed_at=NOW - timedelta(hours=hours_ago))


def test_a_dated_item_is_woken_when_the_issue_it_waits_for_is_closed():
    item = dated(101, closed_fact(150))
    (action,) = decide_waits([issue(101), closed_issue(150)], [], [item], [], CFG)
    assert (action.kind, action.repo, action.number, action.why, action.subject) == ("wake", HOMELAB, 101, ("waited-fact",), "issue")
    assert action.item == {"kind": "assess", "issue": {"repo": HOMELAB, "number": 101}, "woken_by": [closed_fact(150)]}
    # Due at once, and it closes nothing.
    assert action.not_before is None and action.item_id is None


def test_a_dated_item_is_woken_when_the_pr_it_waits_for_is_merged():
    item = dated(101, merged_fact(7, MUSIC))
    assert wakes(decide_waits([issue(101)], [merged(7, repo=MUSIC)], [item], [], CFG)) == [
        ("wake", 101, ("waited-fact",), [merged_fact(7, MUSIC)]),
    ]


def test_a_fact_not_yet_true_wakes_nothing_and_asks_github_nothing():
    issues = [issue(101), issue(150)]
    # Open, or closed without its merge: the read settles each.
    prs = [pr(7, repo=MUSIC), pr(8, repo=MUSIC, state="closed", closed_at=NOW - timedelta(hours=1))]
    item = dated(101, closed_fact(150), merged_fact(7, MUSIC), merged_fact(8, MUSIC))
    assert decide_waits(issues, prs, [item], [], CFG) == []
    assert wait_facts_to_read(issues, prs, [item], [], CFG) == []


def test_the_facts_true_now_wake_the_item_once_and_are_all_named():
    issues = [issue(101), closed_issue(150), issue(151)]
    item = dated(101, closed_fact(150), closed_fact(151), merged_fact(12))
    assert wakes(decide_waits(issues, [merged(12)], [item], [], CFG)) == [
        ("wake", 101, ("waited-fact",), [closed_fact(150), merged_fact(12)]),
    ]


def test_a_fact_true_before_the_wait_was_written_is_caught_at_the_first_pass():
    # The check is on state: an issue closed a day before, inside the window, is in the read.
    item = dated(101, closed_fact(150))
    assert wakes(decide_waits([issue(101), closed_issue(150, hours_ago=24)], [], [item], [], CFG)) == [
        ("wake", 101, ("waited-fact",), [closed_fact(150)]),
    ]
    # Closed or merged before the window: the read has neither, so each is asked for on its own.
    item = dated(101, closed_fact(140), merged_fact(9, MUSIC))
    unread = wait_facts_to_read([issue(101)], [], [item], [], CFG)
    assert unread == [("issue-closed", HOMELAB, 140), ("pr-merged", MUSIC, 9)]
    read = {("issue-closed", HOMELAB, 140): True, ("pr-merged", MUSIC, 9): True}
    assert wakes(decide_waits([issue(101)], [], [item], [], CFG, read)) == [
        ("wake", 101, ("waited-fact",), [closed_fact(140), merged_fact(9, MUSIC)]),
    ]


def test_each_fact_the_read_lacks_is_asked_for_once():
    asked = []

    class Answering:
        def fact_true(self, fact, repo, number):
            asked.append((fact, repo, number))
            return fact == "pr-merged"

    facts = [("issue-closed", HOMELAB, 140), ("pr-merged", MUSIC, 9)]
    assert read_wait_facts(Answering(), facts) == {facts[0]: False, facts[1]: True}
    assert asked == facts
    # Two items waiting for the same fact ask once.
    one, two = dated(101, closed_fact(140)), dated(102, closed_fact(140), item_id="dat00002")
    assert wait_facts_to_read([issue(101), issue(102)], [], [one, two], [], CFG) == [("issue-closed", HOMELAB, 140)]


def test_a_fact_github_did_not_answer_wakes_nothing_and_fails_nothing():
    item = dated(101, closed_fact(140))
    assert decide_waits([issue(101)], [], [item], [], CFG, {("issue-closed", HOMELAB, 140): None}) == []
    assert decide_waits([issue(101)], [], [item], [], CFG) == []

    class Refusing:
        def fact_true(self, fact, repo, number):
            raise RuntimeError("gh: HTTP 502")

    assert read_wait_facts(Refusing(), [("issue-closed", HOMELAB, 140)]) == {("issue-closed", HOMELAB, 140): None}


def test_a_waiting_item_a_run_holds_is_left_alone():
    item = dated(101, closed_fact(150), closed_fact(140), held_by="run:assess-20261220T000000Z-abcdef")
    issues = [issue(101), closed_issue(150)]
    assert decide_waits(issues, [], [item], [], CFG, {("issue-closed", HOMELAB, 140): True}) == []
    assert wait_facts_to_read(issues, [], [item], [], CFG) == []


def test_a_fact_on_a_repo_the_reconciler_does_not_read_wakes_nothing():
    item = dated(101, closed_fact(5, ELSEWHERE), merged_fact(6, ELSEWHERE))
    assert wait_facts_to_read([issue(101)], [], [item], [], CFG) == []
    # Not even with an answer for it.
    read = {("issue-closed", ELSEWHERE, 5): True, ("pr-merged", ELSEWHERE, 6): True}
    assert decide_waits([issue(101)], [], [item], [], CFG, read) == []


def test_an_item_is_woken_once_for_a_fact():
    issues = [issue(101), closed_issue(150), closed_issue(151)]
    # The board kept the first wake's fact in `woken_by`: it wakes nothing again.
    once = dated(101, closed_fact(150), woken=[closed_fact(150)])
    assert decide_waits(issues, [], [once], [], CFG) == []
    assert wait_facts_to_read(issues, [], [once], [], CFG) == []
    # A second fact true since wakes it with that fact alone.
    second = dated(101, closed_fact(150), closed_fact(151), woken=[closed_fact(150)])
    assert wakes(decide_waits(issues, [], [second], [], CFG)) == [("wake", 101, ("waited-fact",), [closed_fact(151)])]


def test_the_boards_own_facts_are_left_to_the_board():
    item = dated(101, {"fact": "pr-live", "repo": HOMELAB, "number": 12}, {"fact": "item-closed", "id": "abcdefgh"})
    assert decide_waits([issue(101)], [merged(12)], [item], [], CFG) == []
    assert wait_facts_to_read([issue(101)], [merged(12)], [item], [], CFG) == []


def test_an_item_with_no_facts_or_facts_out_of_shape_wakes_nothing():
    plain = assess_item(101, reasons=["dated"])
    odd = dated(102, {"fact": "issue-closed", "repo": HOMELAB}, {"fact": "issue-closed", "repo": HOMELAB, "number": "150"}, "issue-closed", item_id="dat00002")
    issues = [issue(101), issue(102), closed_issue(150)]
    assert decide_waits(issues, [], [plain, odd], [], CFG) == []
    assert wait_facts_to_read(issues, [], [plain, odd], [], CFG) == []


def test_an_item_the_pass_closes_is_not_woken():
    # A closed issue's dated item is superseded in the same pass: a wake would open a new one.
    item = dated(101, closed_fact(101))
    decided = decide([closed_issue(101)], [item], [], CFG, NOW)
    assert why(decided) == [("supersede", 101, ("closed",))]
    assert decide_waits([closed_issue(101)], [], [item], decided, CFG) == []


def test_a_wait_on_an_item_about_a_pr_wakes_it_on_the_pr():
    item = pr_assess_item(202)
    item["fields"]["waits_on"] = [merged_fact(12)]
    (action,) = decide_waits([], [merged(12)], [item], [], CFG)
    assert (action.kind, action.subject, action.repo, action.number) == ("wake", "pr", HOMELAB, 202)
    assert action.item == {"kind": "assess", "pr": {"repo": HOMELAB, "number": 202}, "woken_by": [merged_fact(12)]}


def test_apply_writes_a_wake_due_at_once_with_its_facts():
    board = FakeBoard()
    item = {"kind": "assess", "issue": {"repo": HOMELAB, "number": 101}, "woken_by": [closed_fact(150)]}
    assert asyncio.run(apply([Action("wake", HOMELAB, 101, ("waited-fact",), item=item)], board, write=True)) == (1, [])
    assert board.writes == [(item, None, ["waited-fact"], None)]


# --- a wait's chunk of a parent (homelab#4675) ---
# A `chunk-closed` fact names a parent and a number of its Order list. The chunk's issue is the
# parent's sub-issue with the line `Chunk <n> of #<parent>.`, once it is filed.


def chunk_fact(chunk, number=300, repo=HOMELAB):
    return {"fact": "chunk-closed", "repo": repo, "number": number, "chunk": chunk}


def chunk_issue(number, chunk, *, is_open=True):
    closed_at = None if is_open else NOW - timedelta(hours=1)
    return issue(number, is_open=is_open, closed_at=closed_at, body=f"Chunk {chunk} of #300.\n\n## Intent\n\nMade up.\n", parent=f"{HOMELAB}#300")


def order_parent(*subs, unread=()):
    """Issue 300 with these sub-issues, and `unread`: numbers of ones closed before the window."""
    closed = [(f"{HOMELAB}#{one.number}", one.closed_at) for one in subs if not one.is_open]
    closed += [(f"{HOMELAB}#{number}", NOW - timedelta(days=9)) for number in unread]
    refs = [f"{HOMELAB}#{one.number}" for one in subs] + [f"{HOMELAB}#{number}" for number in unread]
    return issue(300, sub_issues=refs, closed_sub_issues=closed)


def test_a_dated_item_is_woken_when_the_chunk_it_waits_for_is_closed():
    # Completed or not planned: the pass's read has the close and not its reason, so both wake.
    chunk = chunk_issue(302, 2, is_open=False)
    item = dated(101, chunk_fact(2))
    (action,) = decide_waits([issue(101), order_parent(chunk), chunk], [], [item], [], CFG)
    assert (action.kind, action.number, action.why, action.not_before) == ("wake", 101, ("waited-fact",), None)
    assert action.item == {"kind": "assess", "issue": {"repo": HOMELAB, "number": 101}, "woken_by": [chunk_fact(2)]}


@pytest.mark.parametrize("filed", [False, True], ids=["not-filed", "open"])
def test_a_chunk_not_filed_or_open_wakes_nothing_and_asks_github_nothing(filed):
    # Chunk 11 is closed, and is not chunk 1.
    subs = [chunk_issue(311, 11, is_open=False), *([chunk_issue(301, 1)] if filed else [])]
    issues = [issue(101), order_parent(*subs), *subs]
    item = dated(101, chunk_fact(1))
    assert decide_waits(issues, [], [item], [], CFG) == []
    assert wait_facts_to_read(issues, [], [item], [], CFG) == []


def test_two_chunks_of_one_parent_are_two_facts():
    one, two = chunk_issue(301, 1, is_open=False), chunk_issue(302, 2)
    item = dated(101, chunk_fact(1), chunk_fact(2))
    issues = [issue(101), order_parent(one, two), one, two]
    # One true fact of two is enough, and is the only one named.
    assert wakes(decide_waits(issues, [], [item], [], CFG)) == [("wake", 101, ("waited-fact",), [chunk_fact(1)])]


def test_an_item_is_woken_once_for_a_chunk():
    one, two = chunk_issue(301, 1, is_open=False), chunk_issue(302, 2, is_open=False)
    issues = [issue(101), order_parent(one, two), one, two]
    once = dated(101, chunk_fact(1), woken=[chunk_fact(1)])
    assert decide_waits(issues, [], [once], [], CFG) == []
    assert wait_facts_to_read(issues, [], [once], [], CFG) == []
    # The parent's other chunk is a fact of its own.
    second = dated(101, chunk_fact(1), chunk_fact(2), woken=[chunk_fact(1)])
    assert wakes(decide_waits(issues, [], [second], [], CFG)) == [("wake", 101, ("waited-fact",), [chunk_fact(2)])]


def test_a_chunk_the_read_cant_settle_is_asked_for():
    asked = ("chunk-closed", HOMELAB, 300, 2)
    item = dated(101, chunk_fact(2))
    # A sub-issue closed before the window may be the chunk's; a parent may be closed that long.
    for issues in ([issue(101), order_parent(unread=[302])], [issue(101)]):
        assert wait_facts_to_read(issues, [], [item], [], CFG) == [asked]
        assert wakes(decide_waits(issues, [], [item], [], CFG, {asked: True})) == [("wake", 101, ("waited-fact",), [chunk_fact(2)])]
        assert decide_waits(issues, [], [item], [], CFG, {asked: False}) == []
        # GitHub did not answer for the parent.
        assert decide_waits(issues, [], [item], [], CFG, {asked: None}) == []
    # Asked for beside the other facts, each once and in order.
    both = dated(102, chunk_fact(2), chunk_fact(1), closed_fact(140), item_id="dat00002")
    assert wait_facts_to_read([issue(101), issue(102)], [], [item, both], [], CFG) == [
        ("chunk-closed", HOMELAB, 300, 1), asked, ("issue-closed", HOMELAB, 140),
    ]


def test_a_chunks_fact_is_asked_with_its_chunk_and_a_refusal_fails_nothing():
    calls = []

    class Refusing:
        def fact_true(self, *fact):
            calls.append(fact)
            raise RuntimeError("gh: HTTP 502")

    fact = ("chunk-closed", HOMELAB, 300, 2)
    assert read_wait_facts(Refusing(), [fact]) == {fact: None} and calls == [fact]


def test_a_chunk_a_held_item_an_unread_repo_or_an_odd_shape_names_wakes_nothing():
    chunk = chunk_issue(302, 2, is_open=False)
    issues = [issue(101), order_parent(chunk), chunk]
    held = dated(101, chunk_fact(2), held_by="run:assess-20261220T000000Z-abcdef")
    elsewhere = dated(101, chunk_fact(2, repo=ELSEWHERE))
    odd = dated(101, {"fact": "chunk-closed", "repo": HOMELAB, "number": 300}, chunk_fact("2"))
    read = {("chunk-closed", ELSEWHERE, 300, 2): True}
    for item in (held, elsewhere, odd):
        assert decide_waits(issues, [], [item], [], CFG, read) == []
        assert wait_facts_to_read(issues, [], [item], [], CFG) == []


# --- the day's health and digest items (homelab#3975) ---

DAILY = config(health_at=time(5, 30), digest_at=time(7, 0))
DAY, NEXT_DAY = "2026-11-24", "2026-11-25"


def at(hour, minute=0, day=DAY):
    return datetime.fromisoformat(f"{day}T{hour:02}:{minute:02}:00+00:00")


def passes(items, *times):
    """Run a writing pass at each time against `items`, the board's list, which keeps what a
    pass writes open. What was written, as (time, key)."""
    written = []
    for now in times:
        board = FakeBoard()
        actions = decide_daily(items, DAILY, now)
        assert asyncio.run(apply(actions, board, write=True)) == (len(actions), [])
        # The board takes the kind alone, with no reason and no date (factory-board#85).
        assert board.writes == [(item, None, [], None) for item, _ in board.keyed]
        for item, key in board.keyed:
            kind, _, day = key.partition(":")
            assert item == {"kind": kind}
            items.append(daily_item(kind, day))
            written.append((f"{now:%H:%M}", key))
    return written


def test_the_health_item_is_written_once_from_its_hour_on_keyed_by_the_utc_date():
    items = []
    assert passes(items, at(0), at(5), at(5, 29)) == []
    assert passes(items, at(5, 30), at(5, 31), at(6, 59)) == [("05:30", f"health:{DAY}")]


def test_a_first_pass_after_the_hour_still_writes_the_days_health_item():
    assert passes([], at(6, 12)) == [("06:12", f"health:{DAY}")]


def test_a_closed_health_item_is_not_written_again():
    # The board keeps one open a key, and would take a second write once the first closed.
    items = [daily_item("health", DAY, is_open=False), daily_item("digest", DAY, is_open=False)]
    assert passes(items, at(5, 45), at(7), at(23, 59)) == []


def test_the_day_is_the_utc_date_whatever_zone_the_time_is_in():
    # 01:00 on the 25th at +02:00 is 23:00 UTC on the 24th.
    now = datetime(2026, 11, 25, 1, 0, tzinfo=timezone(timedelta(hours=2)))
    assert [action.item_key for action in decide_daily([], DAILY, now)] == [f"health:{DAY}", f"digest:{DAY}"]
    assert now.astimezone(UTC).date().isoformat() == DAY


def test_the_digest_item_is_written_when_the_days_health_item_closes_and_only_once():
    items = [daily_item("health", DAY)]
    assert passes(items, at(5, 40), at(6, 10)) == []
    items[0] = daily_item("health", DAY, is_open=False)
    assert passes(items, at(6, 11), at(6, 12), at(7), at(23, 59)) == [("06:11", f"digest:{DAY}")]


def test_the_digest_item_is_written_at_its_hour_when_the_health_item_is_still_open_and_only_once():
    items = [daily_item("health", DAY, held_by="run:health-20261124T053000Z-abcdef")]
    assert passes(items, at(6, 59), at(7), at(7, 1)) == [("07:00", f"digest:{DAY}")]
    # Its close afterwards writes no second one, nor does the digest's own.
    items[0] = daily_item("health", DAY, is_open=False)
    items[1] = daily_item("digest", DAY, is_open=False)
    assert passes(items, at(7, 30), at(23, 59)) == []


def test_a_first_pass_after_the_digests_hour_writes_both():
    # No health item was ever written: the digest does not wait for one.
    assert passes([], at(9), at(9, 1)) == [("09:00", f"health:{DAY}"), ("09:00", f"digest:{DAY}")]


def test_yesterdays_items_say_nothing_about_today():
    closed_yesterday = [daily_item("health", DAY, is_open=False), daily_item("digest", DAY, is_open=False)]
    assert passes(closed_yesterday, at(5, 29, NEXT_DAY)) == []
    # Yesterday's health item is closed, today's is open: today's digest waits.
    assert passes(closed_yesterday, at(5, 30, NEXT_DAY), at(6, 0, NEXT_DAY)) == [("05:30", f"health:{NEXT_DAY}")]


def test_a_day_with_no_pass_after_the_hour_is_not_caught_up_the_next_day():
    # The last pass of the first day is before 05:30, the next one after midnight.
    items = []
    assert passes(items, at(5, 29), at(0, 0, NEXT_DAY), at(5, 29, NEXT_DAY)) == []
    assert passes(items, at(5, 30, NEXT_DAY), at(7, 0, NEXT_DAY)) == [("05:30", f"health:{NEXT_DAY}"), ("07:00", f"digest:{NEXT_DAY}")]


def test_a_missed_digest_is_not_caught_up_the_next_day():
    # The health item closed after the first day's last pass.
    items = [daily_item("health", DAY, is_open=False)]
    assert passes(items, at(0, 0, NEXT_DAY), at(5, 29, NEXT_DAY)) == []


def test_an_older_days_open_health_item_is_closed_and_not_run():
    """homelab#4674: a run judges the current day alone, so a missed day's item is closed."""
    items = [daily_item("health", "2026-11-22", item_id="hea11220"), daily_item("health", DAY, item_id="hea11240")]
    board = FakeBoard()
    late = decide_daily(items, DAILY, at(23, 59))
    assert [action.item_id for action in late if action.kind == "supersede"] == ["hea11220"]
    # From the first pass of the next UTC day on, before that day's own item is due.
    actions = decide_daily(items, DAILY, at(0, 0, NEXT_DAY))
    assert [(action.kind, action.subject, action.item_id, action.item_key, action.why) for action in actions] == [
        ("supersede", "day", "hea11220", "health:2026-11-22", ("past-day",)),
        ("supersede", "day", "hea11240", f"health:{DAY}", ("past-day",)),
    ]
    assert asyncio.run(apply(actions, board, write=True)) == (2, [])
    assert board.closes == [("hea11220", "past-day", True), ("hea11240", "past-day", True)] and board.writes == []


@pytest.mark.parametrize(
    "item",
    [
        daily_item("health", NEXT_DAY),
        # A run that went on past midnight still closes its own item.
        daily_item("health", DAY, held_by="run:health-20261124T235000Z-abcdef"),
        daily_item("health", DAY, is_open=False),
        daily_item("digest", DAY),
        # The day is the key's: one that names none says nothing.
        {**daily_item("health", DAY), "key": "health:daily"},
        {**daily_item("health", DAY), "key": None},
    ],
    ids=["todays", "held", "closed", "a-digest", "no-day", "no-key"],
)
def test_no_other_daily_item_is_closed(item):
    assert [action for action in decide_daily([item], DAILY, at(5, 29, NEXT_DAY)) if action.kind == "supersede"] == []


def test_the_days_hours_come_from_the_config():
    later = config(health_at=time(13, 0), digest_at=time(14, 0))
    assert decide_daily([], later, at(12, 59)) == []
    assert [action.kind for action in decide_daily([], later, at(13))] == ["health"]
    assert decide_daily([], CFG, NOW) == []


@pytest.mark.parametrize("kind", ["health", "digest"])
def test_a_refused_daily_item_names_its_key_and_the_other_is_still_written(kind):
    board = FakeBoard(refuse={kind})
    written, errors = asyncio.run(apply(decide_daily([], DAILY, at(9)), board, write=True))
    assert (written, errors) == (1, [f"{kind}:{DAY} due: the board refused it"])


def test_no_daily_item_is_written_when_the_pass_does_not_write():
    board = FakeBoard()
    actions = decide_daily([], DAILY, at(9))
    assert len(actions) == 2 and asyncio.run(apply(actions, board, write=False)) == (0, [])
    assert board.writes == []


def test_the_days_items_change_nothing_about_the_issues():
    days = [daily_item("health", DAY), daily_item("digest", DAY, is_open=False)]
    assert why(decide([issue()], days, [], CFG, NOW)) == why(decide([issue()], [], [], CFG, NOW))
    assert why(sweep([issue(101)], items=days)) == [("assess", 101, ("orphaned",))]

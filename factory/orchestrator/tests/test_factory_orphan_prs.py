"""The open pull requests that nothing moves (orphan_prs.py, homelab#3662), one test a rule."""

import dataclasses
from datetime import timedelta

import pytest
from helpers_factory import (
    APP,
    HEAD,
    HOMELAB,
    MUSIC,
    NEW_HEAD,
    NOW,
    SUPERSEDE_CAUSES,
    assess_item,
    config,
    issue,
    pr,
    pr_assess_item,
    pr_item,
    reviewed_item,
    work_item,
)

from factory.orchestrator import orphan_prs, pull_requests
from factory.orchestrator.config import Repo
from factory.orchestrator.reconciler import (
    Action,
    decide,
    decide_orphans,
    issue_hash,
    operator_holds,
)

RENOVATE = "app/renovate"
CFG = config(ignored_authors=frozenset(), repos=(Repo(HOMELAB, issues=True, merge=True), Repo(MUSIC, deploys_through=HOMELAB)))
LONG_AGO = NOW - timedelta(days=3)


def stuck(**changes):
    """A PR of the factory's, days old, that conflicts."""
    defaults = {"author": APP, "head_ref": "fix/loop-101", "issues": (101,), "conflicting": True, "created_at": LONG_AGO, "head_committed_at": LONG_AGO}
    return pr(**{**defaults, **changes})


def gave_up(hours=25, **changes):
    """The continuation that gave up on the head, closed that long ago."""
    item = pr_item("work", is_open=False, cause="conflict", item_id="wrk00012", **changes)
    return item | {"closed_at": (NOW - timedelta(hours=hours)).isoformat(), "result": {"outcome": "gave-up"}}


def orphaned_assessment(days, *, item_id, reasons=("orphaned",)):
    item = pr_assess_item(12, item_id=item_id, is_open=False, closed_at=NOW - timedelta(days=days))
    return item | {"reasons": list(reasons), "result": {"outcome": "none"}}


def find(prs, items=(), operator=(), decided=(), cfg=CFG, **more):
    return orphan_prs.find(list(prs), list(items), list(operator), list(decided), {}, cfg, NOW, **more)


def numbers(*args, **kw):
    return [orphan.pr.number for orphan in find(*args, **kw)]


def operator_item(**changes):
    """An open item an assess run wrote for the operator, as `list_items` shows it."""
    return {"id": "ses00001", "kind": "session", "open": True, "holds": True, "key": None, "subject": None, "fields": {"kind": "session"}} | changes


def test_a_continuation_that_gave_up_on_the_head_leaves_an_orphan_after_a_day():
    assert numbers([stuck()], [gave_up(hours=23)]) == []
    orphans = find([stuck()], [gave_up(hours=25)])
    [action] = orphan_prs.decide(orphans, [gave_up(hours=25)], CFG)
    assert (action.kind, action.subject, action.number, action.why) == ("assess-pr", "pr", 12, ("orphaned",))
    assert action.item["pr"] == {"repo": HOMELAB, "number": 12} and "issue" not in action.item
    assert action.item["note"] == f"Nothing has moved head {HEAD[:12]} since 2026-11-23 11:00 UTC. Last: work wrk00012 closed gave-up on this head."
    # The PR side itself writes nothing more for that head, so nothing else would.
    assert pull_requests.decide([stuck()], [gave_up(hours=25)], {}, CFG, now=NOW) == []


def test_the_clock_starts_again_with_a_new_head_or_a_new_pr():
    assert numbers([stuck(head_committed_at=NOW - timedelta(hours=23))]) == []
    assert numbers([stuck(created_at=NOW - timedelta(hours=23))]) == []
    assert numbers([stuck()]) == [12]
    # No time at all: no clock.
    assert numbers([stuck(created_at=None, head_committed_at=None)]) == []


@pytest.mark.parametrize(
    "item",
    [pr_item("review"), pr_item("work", cause="conflict"), pr_item("merge"), pr_item("pr-approve", held_by="process:reconciler"), pr_assess_item(12)],
    ids=lambda item: item["kind"],
)
def test_an_open_item_on_the_pr_moves_it(item):
    assert numbers([stuck()], [item]) == []


def test_an_open_item_on_an_issue_it_references_moves_it():
    for item in (work_item(101), assess_item(101)):
        assert numbers([stuck()], [item]) == []
    ticket = {"kind": "session", "ticket": {"repo": HOMELAB, "number": 101}}
    assert numbers([stuck()], operator=[operator_item(fields=ticket)]) == []
    # One that holds nothing, and one on another issue, do not.
    assert numbers([stuck()], operator=[operator_item(fields=ticket, holds=False)]) == [12]
    assert numbers([stuck()], [work_item(102)]) == [12]


@pytest.mark.parametrize(
    "named",
    [
        {"key": "orphaned:homelab:12"},
        {"key": f"orphaned-pr-limit:homelab:12:{HEAD[:12]}"},
        {"key": "dependency-session:homelab:12"},
        {"subject": f"pr {HOMELAB}#12"},
        {"fields": {"kind": "terraform-apply", "pr": {"repo": HOMELAB, "number": 12}}},
    ],
    ids=["run-key", "limit-key", "session-key", "subject", "pr-field"],
)
def test_an_open_operator_item_that_names_the_pr_moves_it(named):
    assert numbers([stuck()], operator=[operator_item(**named)]) == []
    assert numbers([stuck(number=13)], operator=[operator_item(**named)]) == [13]


def test_an_action_of_this_pass_moves_it():
    for kind in ("work", "rerun", "supersede"):
        assert numbers([stuck()], decided=[Action(kind, HOMELAB, 12, ("conflict",), subject="pr")]) == []
    # One about the issue of the same number does not.
    assert numbers([stuck()], decided=[Action("assess", HOMELAB, 12, ("new",))]) == [12]


@pytest.mark.parametrize(
    "changes",
    [{"is_draft": True}, {"author": "sometimeskind"}, {"author": "stranger"}, {"from_fork": True}, {"state": "merged"}, {"head_unsettled": True}],
    ids=lambda changes: next(iter(changes)) + "-" + str(next(iter(changes.values()))),
)
def test_these_are_never_orphans(changes):
    assert numbers([stuck(**changes)]) == []


def bump(**changes):
    return stuck(**{"author": RENOVATE, "head_ref": "renovate/x", "issues": (), "conflicting": False, "labels": ("update:patch",), **changes})


def passed():
    return reviewed_item(closed_at=NOW - timedelta(days=2))


def test_a_bump_the_bot_never_rebases_is_an_orphan():
    assert numbers([bump(conflicting=True)]) == [12]
    # Not one whose author the factory leaves alone.
    ignoring = dataclasses.replace(CFG, ignored_authors=frozenset({RENOVATE}))
    assert numbers([bump(conflicting=True)], cfg=ignoring) == []


def test_a_bump_that_waits_for_its_turn_is_no_orphan():
    # Ready to merge, and another bump of the repo is in the lane: the pass decides nothing.
    ready = bump(verdict="success")
    assert pull_requests.merge_block(ready, [passed()], "", CFG) is None
    assert numbers([ready], [passed()]) == []
    # Its repo is held, or its fix is in flight.
    assert numbers([bump(conflicting=True)], held={HOMELAB}) == []
    assert numbers([bump(conflicting=True)], fixing=frozenset({(HOMELAB, 12)})) == []


def test_a_bump_with_a_dated_assess_item_is_no_orphan():
    # homelab#4889: the wait's item holds no review, but it is still what moves the PR next.
    waiting = pr_assess_item(12) | {"reasons": ["dated"]}
    conflicting = bump(conflicting=True)
    assert numbers([conflicting]) == [12]
    assert orphan_prs.decide(find([conflicting], [waiting]), [waiting], CFG) == []
    assert orphan_prs._has_its_turn_ahead(conflicting, [waiting], "", CFG, NOW, (), frozenset())


def test_a_red_bump_is_the_red_ci_clock_s_until_it_runs_out():
    # Committed over a day ago, red for just under one: the clock's item is still to come.
    red = bump(checks="failed", failed_since=NOW - timedelta(hours=23, minutes=50))
    assert pull_requests.decide([red], [], {}, CFG, now=NOW) == [] and numbers([red]) == []
    # The pass it runs out in writes that item, which moves the PR.
    due = bump(checks="failed", failed_since=NOW - timedelta(hours=24))
    decided = pull_requests.decide([due], [], {}, CFG, now=NOW)
    assert [(action.kind, action.why) for action in decided] == [("assess-pr", ("red-ci",))]
    assert numbers([due], decided=decided) == []
    # Nothing came of it for a day: an orphan.
    seen = pr_assess_item(12, is_open=False, closed_at=NOW - timedelta(hours=25)) | {"reasons": []}
    seen["fields"] = seen["fields"] | {"note": decided[0].item["note"]}
    assert pull_requests.decide([due], [seen], {}, CFG, now=NOW) == [] and numbers([due], [seen]) == [12]


def test_an_orphaned_assessment_of_a_head_takes_no_other_item_s_place():
    conflicting = bump(conflicting=True)
    [action] = orphan_prs.decide(find([conflicting]), [], CFG)
    closed = orphaned_assessment(0.5, item_id="ass00001")
    closed["fields"] = closed["fields"] | {"note": action.item["note"]}
    assert f" {HEAD[:12]} " in action.item["note"]
    red = bump(checks="failed", failed_since=NOW - timedelta(hours=25))
    assert [found.why for found in pull_requests.decide([red], [closed], {}, CFG, now=NOW)] == [("red-ci",)]
    # The operator's Fix first on that head stays due, while the assessment is open too: only an
    # item of its own settles it (homelab#4916).
    answer = {"id": "dec00012", "kind": "decision", "open": False, "resolution": "answered", "key": f"dependency-block:homelab:12:{HEAD[:12]}",
              "closed_at": NOW.isoformat(), "result": {"answer": pull_requests.FIX_FIRST}, "fields": {"kind": "decision"}}
    assert pull_requests._fix_first_due([closed, answer]) == answer
    still = closed | {"open": True}
    assert pull_requests._fix_first_due([still, answer]) == answer
    assert pull_requests.decide([red], [still], {}, CFG, now=NOW) == []


def test_a_head_assessed_to_the_limit_gets_a_decision_once():
    once, twice = orphaned_assessment(2, item_id="ass00001"), orphaned_assessment(1.5, item_id="ass00002")
    [action] = orphan_prs.decide(find([stuck()], [once]), [once], CFG)
    assert action.kind == "assess-pr"
    # A continuation that gave up in between is nothing new.
    items = [once, gave_up(hours=40), twice]
    [action] = orphan_prs.decide(find([stuck()], items), items, CFG)
    assert (action.kind, action.item_key) == ("pr-decision", f"orphaned-pr-limit:homelab:12:{HEAD[:12]}")
    assert action.item["ticket"] == {"repo": HOMELAB, "number": 101} and len(action.item["options"]) == 2
    assert "2 times" in action.item["summary"] and "close" in action.item["options"][1].lower()
    # Asked already on this head: nothing more.
    asked = {"id": "dec00001", "kind": "decision", "open": False, "key": action.item_key, "closed_at": LONG_AGO.isoformat(), "fields": {"kind": "decision"}}
    assert orphan_prs.decide(find([stuck()], [*items, asked]), [*items, asked], CFG) == []


def test_only_orphaned_assessments_of_this_head_count():
    other = orphaned_assessment(1.5, item_id="ass00002", reasons=("deploy-checks-closed",))
    items = [orphaned_assessment(2, item_id="ass00001"), other]
    assert [action.kind for action in orphan_prs.decide(find([stuck()], items), items, CFG)] == ["assess-pr"]
    older = [orphaned_assessment(3, item_id="ass00001"), orphaned_assessment(2.5, item_id="ass00002")]
    moved = stuck(head_sha=NEW_HEAD, head_committed_at=NOW - timedelta(days=2))
    assert [action.kind for action in orphan_prs.decide(find([moved], older), older, CFG)] == ["assess-pr"]


@pytest.mark.parametrize("changes,cause", [({"head_sha": NEW_HEAD}, "head-moved"), ({"state": "closed"}, "closed"), ({"state": "merged"}, "merged")])
def test_the_limit_s_decision_is_taken_back_when_its_fact_goes(changes, cause):
    key = f"orphaned-pr-limit:homelab:12:{HEAD[:12]}"
    asked = {"id": "dec00001", "kind": "decision", "open": True, "key": key, "subject": None, "created_by": "process:reconciler", "held_by": "human:tom",
             "fields": {"kind": "decision"}}
    kept = pull_requests.decide([stuck()], [asked, gave_up()], {}, CFG, now=NOW)
    assert not any(action.item_id == "dec00001" for action in kept)
    actions = pull_requests.decide([stuck(**changes)], [asked, gave_up()], {}, CFG, now=NOW)
    assert [(action.kind, action.why) for action in actions if action.item_id == "dec00001"] == [("supersede", (cause,))]
    assert [cause in causes for pattern, causes in SUPERSEDE_CAUSES if pattern.fullmatch(key)] == [True]


def test_an_orphaned_pr_no_longer_hides_its_issue():
    found, about = issue(101), {(HOMELAB, 12)}
    assert operator_holds([found], [stuck()], [], [], CFG) == {(HOMELAB, 101)}
    assert operator_holds([found], [stuck()], [], [], CFG, about) == set()
    last = assess_item(101, is_open=False, input_hash=issue_hash(found, CFG.parked_label))
    # The sweep takes the issue up once the PR side has nothing more to write for the PR.
    assert decide_orphans([found], [stuck()], [], [last], [], [], CFG) == []
    [swept] = decide_orphans([found], [stuck()], [], [last], [], [], CFG, stuck=about)
    assert (swept.kind, swept.number, swept.why) == ("assess", 101, ("orphaned",))
    # In a pass that has the PR assessed, that assessment covers the issue.
    decided = orphan_prs.decide(find([stuck()]), [], CFG)
    assert decide_orphans([found], [stuck()], [], [last], [], decided, CFG, stuck=about) == []
    # And an edit of the issue is seen again.
    edited = assess_item(101, is_open=False, input_hash="0" * 64)
    assert decide([found], [], [edited], CFG, NOW, prs=[stuck()]) == []
    assert [action.why for action in decide([found], [], [edited], CFG, NOW, prs=[stuck()], stuck=about)] == [("changed",)]

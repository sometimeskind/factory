"""Each open issue's state (issue_state.py, homelab#4204): homelab's
`scripts/tests/test_backlog_queue.py` ported case by case, each named after the script's test
it ports, and the cases of `pipeline` and `waiting`, the branch claims the read could not settle, and the
module's purity.

Not ported, since the module reads nothing itself: the script's board gauge reads
(`board_items`, `fetch_board_items`), its GitHub reads (`review_status`, `fetch_repo`; the
factory reads the review's status in `github._verdict`), and its ordering, counts and
rendering (`compute`'s sort, `render`, `main`), which are a report's, not a state's."""

import ast
import dataclasses
from datetime import timedelta
from pathlib import Path

import pytest
from helpers_factory import (
    APP,
    HOMELAB,
    MUSIC,
    NOW,
    assess_item,
    issue,
    pr,
    pr_item,
    work_item,
)

from factory.orchestrator.github import Branch, body_refs
from factory.orchestrator.issue_state import (
    OPERATOR_STATES,
    STATES,
    claims,
    clip,
    compute,
    pr_issues,
    report,
)

PACKAGE = Path(__file__).resolve().parents[1]


def sub_issues(*subs):
    """Sub-issues as (number, state) or (number, state, repo), as an Issue carries them."""
    refs = [f"{s[2] if len(s) > 2 else HOMELAB}#{s[0]}" for s in subs]
    closed = [(ref, NOW) for ref, s in zip(refs, subs, strict=True) if s[1] == "CLOSED"]
    return {"sub_issues": refs, "closed_sub_issues": closed}


def iss(number=100, labels=(), body="", subs=()):
    return issue(number, labels=labels, body=body, author=APP, **sub_issues(*subs))


def opr(number, branch, body="", draft=False, author=APP, repo=HOMELAB, review=None):
    """An open PR as the read has it: its body's references in `issues`; `review` is its head's
    `pipeline/review` as (state, description)."""
    return pr(
        number, repo=repo, head_ref=branch, is_draft=draft, author=author,
        issues=sorted(body_refs(body, repo, HOMELAB)),
        verdict=review[0] if review else None, verdict_description=review[1] if review else None,
    )


def operator_item(number=100, *, item_id="oper0001", holds=None, kind="decision", fields=None):
    """An open item of the operator's on an issue, as the board lists it."""
    item = {"id": item_id, "assignee": "operator", "kind": kind, "held_by": "human:tom", "open": True,
            "fields": fields or {"kind": kind, "ticket": {"repo": HOMELAB, "number": number}}}
    if holds is not None:
        item["holds"] = holds
    return item


def items_on(number, count):
    return [operator_item(number, item_id=f"oper{n:04d}") for n in range(count)]


def states(issues, prs=(), items=(), branches=None, pipeline=()):
    found = compute(HOMELAB, issues, prs, branches or {HOMELAB: ()}, pipeline, items, NOW)
    return {row.number: row for row in found}


def state_of(one, prs=(), items=0, branches=None, pipeline=()):
    return states([one], prs, items_on(one.number, items), branches, pipeline)[one.number]


def said(row):
    return (row.state, row.reason)


# ---------------------------------------------------------------- references
@pytest.mark.parametrize(("body", "homelab", "want"), [
    ("Closes #12", True, {12}),
    ("Refs #12, #13 and #14.", True, {12, 13, 14}),
    ("Refs: sometimeskind/homelab#12", True, {12}),
    ("Seen first in #12; unrelated to #13", True, set()),
    ("fixes\n#12", True, {12}),
    ("Refs sometimeskind/homelab#12 (follow-up to #523)", False, {12}),
    ("Fixes homelab#12", False, {12}),
    ("Closes #513", False, set()),
    ("Refs other/repo#12", False, set()),
    ("The keyword rule reads `Fixes #12` and\n```\nCloses #13\n```\nRefs #14", True, {14}),
    (None, True, set()),
])
def test_body_refs(body, homelab, want):
    # The read's grammar (github.body_refs) is the script's.
    assert set(body_refs(body, HOMELAB if homelab else MUSIC, HOMELAB)) == want


def test_pr_issues_reads_the_branch_name_only_in_homelab():
    assert pr_issues(opr(1, "fix/100-thing"), HOMELAB) == {100}
    assert pr_issues(opr(1, "fix/513-own-issue", "Closes #513", repo=MUSIC), HOMELAB) == set()
    assert pr_issues(opr(1, "fix/loop-100-thing", repo=MUSIC), HOMELAB) == {100}
    assert pr_issues(opr(1, "fix/loop-100", repo=MUSIC), HOMELAB) == {100}
    assert pr_issues(opr(1, "fix/loop-nightly-20261119T053036Z-thing", repo=MUSIC), HOMELAB) == set()


def test_pr_issues_ignores_bot_bodies():
    renovate = opr(1, "renovate/loki-21.x", "Release notes: fixes #100", author="app/renovate")
    assert pr_issues(renovate, HOMELAB) == set()
    dependabot = opr(1, "dependabot/pip/a-1", "Fixes #100", author="app/dependabot")
    assert pr_issues(dependabot, HOMELAB) == set()
    # A factory branch still names its issue, whoever opened it.
    assert pr_issues(opr(1, "fix/loop-100", author="app/renovate"), HOMELAB) == {100}


def test_claim_branches():
    branches = [
        Branch("fix/100-live", "aaa", 100, ()),                  # a claim
        Branch("fix/101-leftover", "bbb", 101, ("bbb",)),        # tip is a merged PR's head
        Branch("fix/102-has-open-pr", "ccc", 102, None),         # the open PR speaks for it
        Branch("fix/loop-103-thing", "ddd", None, None),         # not named <type>/<N>-<slug>
        Branch("fix/999-closed-issue", "eee", 999, None),        # not an open issue
        Branch("trunk", "fff", None, None),
        Branch("fix/104-moved-on", "ggg", 104, ("old",)),        # a closed PR, but new commits since
    ]
    prs = [opr(7, "fix/102-has-open-pr", draft=True)]
    found, unread = claims({HOMELAB: branches}, prs, {100, 101, 102, 103, 104})
    assert found == {100: ["homelab:fix/100-live"], 104: ["homelab:fix/104-moved-on"]}
    # The branches that are no candidate have no closed heads read, and that is no gap.
    assert unread == set()


# ---------------------------------------------------------------- states
def test_parked_beats_an_item():
    assert state_of(iss(labels=["bug", "parked"]), items=1).state == "parked"


def test_an_item_on_the_board_means_the_operator():
    got = state_of(iss(body="- Due: 2026-12-01 x"), [opr(1, "fix/100-thing")], items=2)
    assert said(got) == ("operator", "2 open item(s) on the board")


def test_the_retired_labels_are_not_a_state():
    for label in ("needs-design", "needs-operator"):
        assert state_of(iss(labels=[label])).state == "queue"


def test_an_open_ready_pr_is_review_in_any_repo():
    got = state_of(iss(), [opr(7, "fix/x", "Refs sometimeskind/homelab#100", repo=MUSIC)])
    assert said(got) == ("review", "open PR music-pipeline#7")


def test_a_factory_branch_is_read_like_any_other():
    assert state_of(iss(), [opr(1, "fix/loop-100")]).state == "review"
    assert state_of(iss(), [opr(1, "fix/loop-100", draft=True)]).state == "someone-else"


def test_a_ready_pr_beats_a_draft():
    prs = [opr(1, "feat/100-a", draft=True), opr(2, "fix/b", "Refs sometimeskind/homelab#100", repo=MUSIC)]
    assert state_of(iss(), prs).state == "review"


def test_a_ready_pr_the_review_blocked_is_blocked():
    # #3953: a ready PR whose head carries pipeline/review failure is stuck, not in review.
    why = "touches a file outside the issue " + "x" * 200
    got = state_of(iss(), [opr(1, "fix/loop-100", review=("failure", why))])
    assert got.state == "blocked"
    assert got.reason == "review blocked homelab#1: " + clip(why, 140)
    assert len(got.reason) == len("review blocked homelab#1: ") + 140
    assert STATES.index("operator") < STATES.index("blocked") < STATES.index("review")
    assert "blocked" in OPERATOR_STATES


@pytest.mark.parametrize("review", [None, ("success", "passed"), ("pending", "running")])
def test_a_ready_pr_the_review_did_not_block_is_review(review):
    got = state_of(iss(), [opr(1, "fix/loop-100", review=review)])
    assert said(got) == ("review", "open PR homelab#1")


def test_one_blocked_ready_pr_blocks_the_issue_and_the_reason_names_it():
    prs = [opr(1, "fix/loop-100", review=("success", "passed")),
           opr(7, "fix/x", "Refs sometimeskind/homelab#100", repo=MUSIC, review=("failure", "out of scope"))]
    assert said(state_of(iss(), prs)) == ("blocked", "review blocked music-pipeline#7: out of scope")


def test_a_blocked_draft_is_not_blocked_and_an_item_beats_a_block():
    draft = opr(1, "fix/loop-100", draft=True, review=("failure", "x"))
    assert state_of(iss(), [draft]).state == "someone-else"
    blocked = opr(1, "fix/loop-100", review=("failure", "x"))
    assert state_of(iss(), [blocked], items=1).state == "operator"


def test_the_state_filter_takes_blocked():
    # The script's `--state blocked` over two issues: one blocked, one in review.
    got = states([iss(100), iss(101)], [opr(1, "fix/loop-100", review=("failure", "why")), opr(2, "fix/loop-101")])
    assert said(got[100]) == ("blocked", "review blocked homelab#1: why")
    assert got[101].state == "review"
    assert sum(row.state in OPERATOR_STATES for row in got.values()) == 2


def test_a_parent_of_a_blocked_sub_issue_waits_on_the_operator():
    got = states([iss(1, subs=[(2, "OPEN")]), iss(2)], [opr(9, "fix/loop-2", review=("failure", "why"))])
    assert said(got[2]) == ("blocked", "review blocked homelab#9: why")
    assert said(got[1]) == ("operator", "open sub-issues #2 wait on the operator")


def test_someone_elses_draft_or_branch():
    assert state_of(iss(), [opr(1, "feat/100-a", draft=True)]).state == "someone-else"
    got = state_of(iss(), branches={HOMELAB: [Branch("fix/100-live", "aaa", 100, ())]})
    assert said(got) == ("someone-else", "branch homelab:fix/100-live")
    both = state_of(iss(), [opr(1, "feat/100-a", draft=True)], branches={HOMELAB: [Branch("fix/100-live", "aaa", 100, ())]})
    assert said(both) == ("someone-else", "draft PR homelab#1; branch homelab:fix/100-live")


def test_dated_lines_in_the_body_are_not_read():
    for body in ("- After: 2026-12-01 the soak ends", "- Due: 2026-11-24 look", "- Due: 2026-11-10 (agent) look"):
        assert state_of(iss(body=body)).state == "queue"
    assert "after" not in STATES and "due" not in STATES


def test_nothing_means_the_queue():
    assert said(state_of(iss())) == ("queue", "no item, and nothing claims it")


def test_compute_states_of_several_issues():
    # The script's ordering test, for the states it gives: its order and counts are a report's.
    issues = [iss(1), iss(2, labels=["bug"]), iss(3), iss(4), iss(5), iss(6)]
    got = states(issues, [opr(9, "fix/6-thing")], [*items_on(4, 1), *items_on(5, 3)])
    assert {n: row.state for n, row in got.items()} == {
        1: "queue", 2: "queue", 3: "queue", 4: "operator", 5: "operator", 6: "review"}
    assert said(got[5]) == ("operator", "3 open item(s) on the board")


def test_a_parent_whose_open_sub_issues_all_wait_on_the_operator_waits_on_the_operator():
    parent = iss(1, subs=[(2, "OPEN"), (3, "OPEN"), (4, "CLOSED")])
    got = states([parent, iss(2), iss(3)], [opr(9, "fix/3-thing")], items_on(2, 1))
    assert said(got[1]) == ("operator", "open sub-issues #2, #3 wait on the operator")
    assert not any(row.state == "queue" for row in got.values())


def test_a_parent_with_a_sub_issue_the_agents_own_or_out_of_reach_keeps_its_state():
    assert states([iss(1, subs=[(2, "OPEN"), (3, "OPEN")]), iss(2), iss(3)], items=items_on(2, 1))[1].state == "queue"
    assert states([iss(1, subs=[(2, "OPEN")]), iss(2, labels=["parked"])])[1].state == "queue"
    elsewhere = iss(1, subs=[(2, "OPEN"), (5, "OPEN", MUSIC)])
    assert states([elsewhere, iss(2)], items=items_on(2, 1))[1].state == "queue"
    assert states([iss(1, subs=[(2, "CLOSED")])])[1].state == "queue"
    # A sub-issue listed open that the issue listing doesn't have is not known to wait.
    assert states([iss(1, subs=[(2, "OPEN")])])[1].state == "queue"
    # Only the queue is read through: a parked parent stays parked.
    assert states([iss(1, labels=["parked"], subs=[(2, "OPEN")]), iss(2)], items=items_on(2, 1))[1].state == "parked"


def test_a_parent_of_parents_follows_its_children():
    got = states([iss(1, subs=[(2, "OPEN")]), iss(2, subs=[(3, "OPEN")]), iss(3)], items=items_on(3, 1))
    assert said(got[2]) == ("operator", "open sub-issues #3 wait on the operator")
    assert said(got[1]) == ("operator", "open sub-issues #2 wait on the operator")


# ---------------------------------------------------------------- pipeline
def test_pipeline_wins_over_every_pr_based_state():
    stage = [work_item(100, is_open=True)]
    cases = {
        "blocked": [opr(1, "fix/loop-100", review=("failure", "why"))],
        "review": [opr(1, "fix/loop-100")],
        "someone-else": [opr(1, "fix/loop-100", draft=True)],
    }
    for without, prs in cases.items():
        assert state_of(iss(), prs).state == without
        assert said(state_of(iss(), prs, pipeline=stage)) == ("pipeline", "open stage item(s): work")
    claimed = {HOMELAB: [Branch("fix/100-live", "aaa", 100, ())]}
    assert state_of(iss(), branches=claimed, pipeline=stage).state == "pipeline"
    assert STATES.index("operator") < STATES.index("pipeline") < STATES.index("blocked")


def test_pipeline_is_taken_through_a_stage_item_on_the_issues_pr():
    # A review item on the PR, not on the issue: the PR references the issue.
    review = pr_item("review", 1)
    got = state_of(iss(), [opr(1, "fix/loop-100")], pipeline=[review])
    assert said(got) == ("pipeline", "open stage item(s): review")


def test_pipeline_loses_to_parked_and_the_operators_item():
    stage = [assess_item(100), work_item(100)]
    prs = [opr(1, "fix/loop-100")]
    assert state_of(iss(labels=["parked"]), prs, pipeline=stage).state == "parked"
    assert state_of(iss(), prs, items=1, pipeline=stage).state == "operator"
    assert said(state_of(iss(), prs, pipeline=stage)) == ("pipeline", "open stage item(s): assess, work")


def test_only_an_open_stage_item_is_pipeline():
    closed = [assess_item(100, is_open=False, input_hash="h"), work_item(100, is_open=False)]
    assert state_of(iss(), pipeline=closed).state == "queue"
    # The reconciler's own operator items come with the pipeline's: a decision is no stage.
    decision = {"id": "dec00001", "kind": "decision", "open": True, "held_by": "process:reconciler",
                "fields": {"kind": "decision", "ticket": {"repo": HOMELAB, "number": 100}}}
    assert state_of(iss(), pipeline=[decision]).state == "queue"
    # Another issue's item, or one on another repo's issue of the same number.
    assert state_of(iss(), pipeline=[work_item(101), assess_item(100, repo=MUSIC)]).state == "queue"


def test_a_pipeline_sub_issue_does_not_move_its_parent():
    parent = iss(1, subs=[(2, "OPEN"), (3, "OPEN")])
    got = states([parent, iss(2), iss(3)], items=items_on(2, 1), pipeline=[work_item(3)])
    assert got[3].state == "pipeline"
    assert said(got[1]) == ("queue", "no item, and nothing claims it")
    assert "pipeline" not in OPERATOR_STATES


# ---------------------------------------------------------------- waiting (homelab#3538)
def dated(number=100, ahead=timedelta(days=17), reasons=("dated",), **kw):
    """The assess item the board writes for a `wait` close, deferred `ahead` of the pass."""
    return assess_item(number, reasons=reasons, **kw) | {"deferred_until": (NOW + ahead).isoformat()}


def test_an_issue_whose_assess_waits_for_a_date_is_waiting():
    got = state_of(iss(), pipeline=[dated()])
    assert said(got) == ("waiting", "assess again on 2026-12-11") and not got.incomplete
    assert STATES.index("someone-else") < STATES.index("waiting") < STATES.index("queue")
    assert "waiting" not in OPERATOR_STATES


@pytest.mark.parametrize("item", [
    dated(ahead=-timedelta(minutes=1)),
    dated(ahead=timedelta()),
    dated(ahead=timedelta(minutes=10), reasons=("new",)),
    dated(held_by="run:assess-1"),
    assess_item(100, reasons=("dated",)),
    assess_item(100, reasons=("dated",)) | {"deferred_until": None},
], ids=["passed", "due-now", "a-new-issue-s-ten-minutes", "claimed", "no-date", "null-date"])
def test_an_assess_item_that_waits_for_no_date_ahead_is_pipeline(item):
    assert said(state_of(iss(), pipeline=[item])) == ("pipeline", "open stage item(s): assess")


def test_every_other_state_wins_over_waiting():
    wait = [dated()]
    assert state_of(iss(labels=["parked"]), pipeline=wait).state == "parked"
    assert state_of(iss(), items=1, pipeline=wait).state == "operator"
    assert said(state_of(iss(), pipeline=[*wait, work_item(100)])) == ("pipeline", "open stage item(s): work")
    assert state_of(iss(), [opr(1, "fix/loop-100", review=("failure", "why"))], pipeline=wait).state == "blocked"
    assert state_of(iss(), [opr(1, "fix/loop-100")], pipeline=wait).state == "review"
    assert state_of(iss(), [opr(1, "fix/loop-100", draft=True)], pipeline=wait).state == "someone-else"
    claimed = {HOMELAB: [Branch("fix/100-live", "aaa", 100, ())]}
    assert state_of(iss(), branches=claimed, pipeline=wait).state == "someone-else"


def test_a_closed_dated_item_and_another_issues_are_not_waiting():
    assert state_of(iss(), pipeline=[dated(is_open=False), dated(101)]).state == "queue"


def test_a_waiting_issue_a_branch_might_claim_is_left_out_of_the_report():
    unread = {HOMELAB: [Branch("fix/100-maybe", "aaa", 100, None)]}
    got = state_of(iss(), branches=unread, pipeline=[dated()])
    assert got.state == "waiting" and got.incomplete
    one = issue(100, created_at=NOW)
    assert reported(one, branches=unread, pipeline=[dated()]) == {}
    assert reported(one, pipeline=[dated()])[100]["state"] == "waiting"


def test_a_waiting_sub_issue_does_not_move_its_parent_and_a_waiting_parent_stays():
    parent = iss(1, subs=[(2, "OPEN"), (3, "OPEN")])
    assert states([parent, iss(2), iss(3)], items=items_on(2, 1), pipeline=[dated(3)])[1].state == "queue"
    assert states([iss(1, subs=[(2, "OPEN")]), iss(2)], items=items_on(2, 1), pipeline=[dated(1)])[1].state == "waiting"


# ---------------------------------------------------------------- the operator's items
def test_an_item_that_does_not_hold_or_is_on_a_pr_is_not_the_operator():
    assert state_of(iss(), items=0).state == "queue"
    assert states([iss()], items=[operator_item(holds=False)])[100].state == "queue"
    # The operator's item on a PR (a pr-approve) is not on the issue: the PR gives review.
    approve = operator_item(kind="pr-approve", fields={"kind": "pr-approve", "repo": HOMELAB, "number": 1})
    assert states([iss()], [opr(1, "fix/loop-100")], items=[approve])[100].state == "review"
    # One item counts once, wherever it names the issue.
    twice = operator_item(fields={"kind": "decision", "ticket": {"repo": HOMELAB, "number": 100},
                                  "issues": [{"repo": HOMELAB, "number": 100}]})
    assert said(states([iss()], items=[twice])[100]) == ("operator", "1 open item(s) on the board")


# ---------------------------------------------------------------- claims the read could not settle
def test_a_leftover_branch_is_not_a_claim():
    leftover = {HOMELAB: [Branch("fix/100-done", "bbb", 100, ("aaa", "bbb"))]}
    got = state_of(iss(), branches=leftover)
    assert said(got) == ("queue", "no item, and nothing claims it") and not got.incomplete


def test_a_failed_closed_heads_read_is_not_a_claim_and_marks_the_state_incomplete():
    unread = {HOMELAB: [Branch("fix/100-maybe", "aaa", 100, None)]}
    got = state_of(iss(), branches=unread)
    assert got.state == "queue" and got.incomplete
    # The claim would not change a state the issue has from something else.
    assert not state_of(iss(), [opr(1, "fix/loop-100")], branches=unread).incomplete
    assert not state_of(iss(), items=1, branches=unread).incomplete
    # A parent moved through its sub-issues stays a guess: the claim would have held it.
    got = states([iss(100, subs=[(2, "OPEN")]), iss(2)], items=items_on(2, 1), branches=unread)
    assert got[100].state == "operator" and got[100].incomplete and not got[2].incomplete


@pytest.mark.parametrize("chain", [(1, 2, 3), (3, 2, 1), (2, 1, 3), (1, 2, 3, 4), (4, 3, 2, 1)])
def test_a_state_that_rests_on_an_incomplete_sub_issue_is_incomplete_at_any_depth(chain):
    # homelab#4337: `chain` runs from the top issue to the one the operator's item is on. The
    # unread branch is on the last parent: read as a claim, it would hold every issue above it.
    *parents, leaf = chain
    issues = [iss(parent, subs=[(sub, "OPEN")]) for parent, sub in zip(parents, chain[1:], strict=True)]
    # The top issue has a second sub-issue, whose state is no guess: one incomplete is enough.
    issues[0] = iss(chain[0], subs=[(chain[1], "OPEN"), (9, "OPEN")])
    items = [*items_on(leaf, 1), operator_item(9, item_id="oper0009")]
    unread = {HOMELAB: [Branch(f"fix/{parents[-1]}-maybe", "aaa", parents[-1], None)]}
    got = states([*issues, iss(leaf), iss(9)], items=items, branches=unread)
    assert {n: (row.state, row.incomplete) for n, row in got.items()} == {
        **{n: ("operator", True) for n in parents}, leaf: ("operator", False), 9: ("operator", False)}
    # Every branch read: the same states, and none of them a guess.
    settled = states([*issues, iss(leaf), iss(9)], items=items)
    assert {row.state for row in settled.values()} == {"operator"}
    assert not any(row.incomplete for row in settled.values())


def test_a_branch_list_the_read_could_not_get_marks_every_queue_state_incomplete():
    got = states([iss(100), iss(101)], [opr(1, "fix/loop-101")], branches={HOMELAB: None})
    assert (got[100].state, got[100].incomplete) == ("queue", True)
    assert (got[101].state, got[101].incomplete) == ("review", False)


def test_closed_issues_and_other_repos_issues_get_no_state():
    gone = issue(102, is_open=False)
    elsewhere = dataclasses.replace(issue(103), repo=MUSIC)
    assert list(states([iss(), gone, elsewhere])) == [100]


# ---------------------------------------------------------------- the board's report
def reported(*issues, items=(), branches=None, pipeline=(), covered=(HOMELAB,)):
    found = compute(HOMELAB, issues, [], branches or {HOMELAB: ()}, pipeline, items, NOW)
    return {entry["number"]: entry for entry in report(issues, found, HOMELAB, covered)}


def test_an_entry_has_the_fields_of_the_board_s_reported_issue():
    one = issue(100, labels=["music", "bug"], created_at=NOW, parent=f"{HOMELAB}#90")
    assert reported(one) == {100: {
        "repo": HOMELAB, "number": 100, "title": "issue 100", "created_at": "2026-11-24T12:00:00+00:00",
        "state": "queue", "reason": "no item, and nothing claims it", "labels": ["bug", "music"], "parent": 90,
    }}


@pytest.mark.parametrize("parent", ["", f"{MUSIC}#7", f"{HOMELAB}#100"], ids=["none", "another-repo", "itself"])
def test_only_another_issue_of_the_same_repo_is_sent_as_the_parent(parent):
    assert "parent" not in reported(issue(100, created_at=NOW, parent=parent))[100]


@pytest.mark.parametrize(("subs", "covered", "want"), [
    ([(5, "OPEN", MUSIC)], (HOMELAB,), 1),
    # Counted by repo: a covered one's and a closed one are not, the same number elsewhere is.
    ([(2, "OPEN"), (2, "OPEN", MUSIC), (6, "OPEN", "other/repo"), (7, "CLOSED", MUSIC)], (HOMELAB,), 2),
    # Covered is every repo the report names, not the entry's own alone.
    ([(5, "OPEN", MUSIC), (6, "OPEN", "other/repo")], (HOMELAB, MUSIC), 1),
], ids=["one", "mixed", "two-repos-covered"])
def test_open_sub_issues_in_repos_the_report_does_not_cover_are_counted(subs, covered, want):
    parent = issue(100, created_at=NOW, **sub_issues(*subs))
    entry = reported(parent, covered=covered)[100]
    assert entry["outside_sub_issues"] == want
    # Nothing else of the entry changes with them.
    del entry["outside_sub_issues"]
    assert entry == reported(issue(100, created_at=NOW))[100]


@pytest.mark.parametrize(("subs", "covered"), [
    ([], (HOMELAB,)),
    ([(5, "CLOSED", MUSIC), (2, "CLOSED")], (HOMELAB,)),
    ([(2, "OPEN")], (HOMELAB,)),
    ([(2, "OPEN"), (5, "OPEN", MUSIC)], (HOMELAB, MUSIC)),
], ids=["none", "closed", "same-repo", "another-covered-repo"])
def test_an_issue_with_no_open_sub_issue_outside_the_report_has_no_count(subs, covered):
    parent = issue(100, created_at=NOW, **sub_issues(*subs))
    assert "outside_sub_issues" not in reported(parent, covered=covered)[100]


def test_an_incomplete_state_and_an_issue_with_no_time_of_opening_are_left_out():
    unread = {HOMELAB: [Branch("fix/100-maybe", "aaa", 100, None)]}
    issues = [issue(100, created_at=NOW), issue(101, created_at=NOW), issue(102)]
    assert list(reported(*issues, branches=unread)) == [101]


def test_a_text_of_refused_characters_alone_is_never_sent_empty():
    entry = reported(issue(100, created_at=NOW, title="\u200b \u202e\x07", labels=["\u200b", "bug"]))[100]
    assert (entry["title"], entry["labels"]) == ("#100", ["bug"])


# ---------------------------------------------------------------- pure, and called by the tick alone
def _imports(path):
    tree = ast.parse(path.read_text())
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            found |= {f"{'.' * node.level}{node.module or ''}"} | {alias.name for alias in node.names}
    return found


def test_the_module_reads_nothing_itself_and_the_tick_alone_calls_it():
    imports = _imports(PACKAGE / "issue_state.py")
    assert not imports & {"subprocess", "urllib", "urllib.request", "socket", "httpx", ".board", "Board", "fastmcp"}
    assert {".config", ".github"} >= {name for name in imports if name.startswith(".")}
    names = {".issue_state", "issue_state", "factory.orchestrator.issue_state"}
    assert [path.name for path in PACKAGE.glob("*.py") if names & _imports(path)] == ["__main__.py"]

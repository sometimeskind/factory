"""The operator's items that close on a declared fact (closes_on.py, homelab#4104)."""

import asyncio
from datetime import timedelta

import pytest
from helpers_factory import (
    HEAD,
    HOMELAB,
    MUSIC,
    NEW_HEAD,
    NOW,
    FakeBoard,
    config,
    issue,
    merged,
    pr,
    pr_item,
)
from test_factory_tick import FakeGitHub

from factory.orchestrator import closes_on
from factory.orchestrator.__main__ import tick

CFG = config()
WRITTEN = NOW - timedelta(hours=3)
BRANCH = "feat/101-a-change"


def approve_item(number=12, **changes):
    """A session's pr-approve item, as `list_items` shows it: the board wrote its fact."""
    item = pr_item("pr-approve", number, item_id="appr0001", held_by="human:tom", ticket={"repo": HOMELAB, "number": 101})
    return item | {"created_at": WRITTEN.isoformat(), "closes_on": {"type": "pr-approved", "repo": HOMELAB, "number": number}} | changes


def session_item(fact, *, ticket=101, **changes):
    fields = {"kind": "session", "ticket": None if ticket is None else {"repo": HOMELAB, "number": ticket}}
    return {
        "id": "sess0001", "assignee": "operator", "kind": "session", "held_by": "human:tom", "open": True,
        "created_at": WRITTEN.isoformat(), "fields": fields, "closes_on": fact,
    } | changes


MERGED = {"type": "pr-merged", "repo": HOMELAB, "number": 12}
READY = {"type": "pr-ready", "repo": HOMELAB, "branch": BRANCH}


def ready_pr(**kw):
    return pr(12, **{"issues": (101,), "head_ref": BRANCH, "created_at": NOW - timedelta(hours=1)} | kw)


def closed(prs, *items):
    return [(action.item_id, action.why) for action in closes_on.decide(prs, items, CFG)[0]]


def mismatched(prs, *items):
    return [action.why for action in closes_on.decide(prs, items, CFG)[1]]


# --- pr-approved ---


def test_a_sessions_pr_approve_item_closes_on_the_operators_approval_of_its_head():
    assert closed([pr(12, approved_by=("sometimeskind",))], approve_item()) == [("appr0001", ("approved",))]


@pytest.mark.parametrize(
    "found",
    [
        pr(12),
        pr(12, approved_by=("somebody-else",)),
        # The approval is of a head the item does not name.
        pr(12, head_sha=NEW_HEAD, approved_by=("sometimeskind",)),
        pr(12, state="closed", closed_at=NOW, approved_by=("sometimeskind",)),
        pr(13, approved_by=("sometimeskind",)),
        pr(12, repo=MUSIC, approved_by=("sometimeskind",)),
    ],
)
def test_nothing_else_closes_it(found):
    assert closes_on.decide([found], [approve_item()], CFG) == ([], [])


def test_it_closes_on_the_merge_whatever_head_merged():
    assert closed([merged(12, head_sha=NEW_HEAD)], approve_item()) == [("appr0001", ("merged",))]


# --- pr-merged and pr-ready ---


def test_a_merged_pr_closes_the_item_that_names_it():
    assert closed([merged(12, issues=(101,))], session_item(MERGED)) == [("sess0001", ("merged",))]
    # The branch names the ticket when the body doesn't, and an item with no ticket has no such guard.
    assert closed([merged(12)], session_item(MERGED)) == [("sess0001", ("merged",))]
    assert closed([merged(12, head_ref="docs/x")], session_item(MERGED, ticket=None)) == [("sess0001", ("merged",))]
    assert closed([ready_pr()], session_item(MERGED)) == []


@pytest.mark.parametrize("found", [ready_pr(), merged(12, head_ref=BRANCH, created_at=NOW - timedelta(hours=1))])
def test_a_ready_or_merged_pr_from_the_branch_closes_the_item(found):
    assert closed([found], session_item(READY)) == [("sess0001", ("ready",))]


@pytest.mark.parametrize(
    "changes", [{"is_draft": True}, {"from_fork": True}, {"head_ref": "feat/101-another"}, {"state": "closed", "closed_at": NOW}, {"repo": MUSIC}]
)
def test_a_draft_a_fork_another_branch_or_a_closed_pr_does_not(changes):
    assert closes_on.decide([ready_pr(**changes)], [session_item(READY)], CFG) == ([], [])


@pytest.mark.parametrize(
    ("found", "item", "why"),
    [
        (merged(12, head_ref="feat/102-other", issues=(102,)), session_item(MERGED), ("sess0001", "merged", "other-issue")),
        (merged(12, merged_at=WRITTEN - timedelta(minutes=1)), session_item(MERGED), ("sess0001", "merged", "before-the-item")),
        (ready_pr(created_at=WRITTEN - timedelta(minutes=1)), session_item(READY), ("sess0001", "ready", "before-the-item")),
        (merged(12), session_item(MERGED) | {"fields": {"ticket": {"repo": MUSIC, "number": 101}}}, ("sess0001", "merged", "other-issue")),
    ],
)
def test_a_fact_that_fails_a_guard_leaves_the_item_open_and_is_a_mismatch(found, item, why):
    assert closed([found], item) == []
    assert mismatched([found], item) == [why]


def test_a_pr_with_no_opening_time_waits_and_is_no_mismatch():
    assert closes_on.decide([ready_pr(created_at=None)], [session_item(READY)], CFG) == ([], [])


# --- never the operator's other items ---


@pytest.mark.parametrize(
    "changes",
    [
        {"closes_on": None},
        {"closes_on": {"type": "applied", "module": "talos", "pr": {"repo": HOMELAB, "number": 12}}},
        {"closes_on": {"type": "made-up", "repo": HOMELAB, "number": 12}},
        {"kind": "decision"},
        {"waiting_on": ["other001"]},
        {"held_by": "process:reconciler"},
        {"open": False},
    ],
)
def test_no_other_item_closes(changes):
    assert closes_on.decide([merged(12)], [session_item(MERGED) | changes], CFG) == ([], [])


def test_a_pr_approved_fact_closes_a_pr_approve_item_only():
    fact = {"type": "pr-approved", "repo": HOMELAB, "number": 12}
    assert closes_on.decide([merged(12)], [session_item(fact)], CFG) == ([], [])


# --- the pass ---


class OnePr(FakeGitHub):
    """Answers a PR asked for on its own from `ones`, and keeps what was asked."""

    def __init__(self, prs=(), ones=()):
        super().__init__([issue(101)], prs)
        self.ones, self.read_ones = {(one.repo, one.number): one for one in ones}, []

    def pull_request(self, repo, number, issue_repo):
        self.read_ones.append((repo, number))
        return self.ones[(repo, number)]


def passes(github, board, tmp_path, mode="write"):
    return asyncio.run(tick(config(mode), github, board, NOW, tmp_path / "seen.json"))


def test_the_tick_closes_a_sessions_approved_item_as_done(tmp_path, capsys):
    item = approve_item()
    board = FakeBoard(pipeline=[item], operator=[item])
    github = OnePr([pr(12, approved_by=("sometimeskind",))])
    assert passes(github, board, tmp_path) == 0
    assert board.closes == [("appr0001", "approved", False)] and github.read_ones == []
    assert f"kind=done pr={HOMELAB}#12 head={HEAD[:12]} why=approved" in capsys.readouterr().out


def test_a_pr_merged_before_the_window_is_asked_for_once_a_pass(tmp_path):
    item = approve_item()
    board = FakeBoard(pipeline=[item], operator=[item])
    github = OnePr(ones=[merged(12, merged_at=NOW - timedelta(days=9))])
    assert passes(github, board, tmp_path) == 0
    assert github.read_ones == [(HOMELAB, 12)] and board.closes == [("appr0001", "merged", False)]


def test_a_pr_github_does_not_answer_for_closes_and_fails_nothing(tmp_path):
    board = FakeBoard(operator=[approve_item()])
    assert passes(OnePr(), board, tmp_path) == 0
    assert board.closes == [] and board.heartbeats == 1


def test_log_only_closes_nothing(tmp_path):
    board = FakeBoard(operator=[approve_item()])
    assert passes(OnePr([merged(12)]), board, tmp_path, mode="log-only") == 0
    assert board.closes == []


def test_a_mismatch_is_logged_once_and_closes_nothing(tmp_path, capsys):
    board = FakeBoard(operator=[session_item(MERGED)])
    github = OnePr([merged(12, head_ref="feat/102-other", issues=(102,))])
    assert passes(github, board, tmp_path) == 0
    line = f"event=note item=sess0001 pr={HOMELAB}#12 note=closes-on-mismatch cause=merged guard=other-issue"
    assert line in capsys.readouterr().out and board.closes == []
    passes(github, board, tmp_path)
    assert "closes-on-mismatch" not in capsys.readouterr().out


def test_a_repo_the_reconciler_does_not_read_is_never_asked_for():
    elsewhere = session_item(MERGED | {"repo": "example/elsewhere"})
    assert closes_on.to_read([], [elsewhere, session_item(READY)], CFG) == []
    assert closes_on.to_read([merged(12)], [session_item(MERGED)], CFG) == []
    assert closes_on.to_read([], [session_item(MERGED), approve_item()], CFG) == [(HOMELAB, 12)]

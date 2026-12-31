"""One tick end to end, with a fake GitHub reader and a fake board; and the token cache."""

import asyncio
import dataclasses
import json
import os
import re
import stat
import threading
import unicodedata
from datetime import datetime, time, timedelta

import pytest
from helpers_factory import (
    HEAD,
    HOMELAB,
    MERGE,
    MUSIC,
    NOW,
    STAGES,
    FakeBoard,
    assess_item,
    config,
    daily_item,
    issue,
    merged,
    merging,
    pr,
    pr_assess_item,
    pr_item,
    reviewed_item,
)

from factory.orchestrator import usage
from factory.orchestrator.__main__ import Starter, dispatch, tick
from factory.orchestrator.board import Claimed, NoBoard, NotClaimed, TokenCache
from factory.orchestrator.config import Chain, ChainImage, Seat, Stage
from factory.orchestrator.dispatcher import Gates, read_gates
from factory.orchestrator.github import Branch, GitHubError, Read
from factory.orchestrator.reconciler import issue_hash
from factory.orchestrator.secret import Secret


class FakeGitHub:
    rest_calls = rest_unchanged = graphql_calls = graphql_cost = 0

    def __init__(self, issues, prs=(), fail=False, refuse_status=False, runs=None, refuse_rerun=False):
        self._issues, self._prs, self._fail, self.repos = issues, list(prs), fail, []
        self.refuse_status, self.statuses, self.forgotten = refuse_status, [], []
        self.requested = []
        # The PRs each read was asked to watch the reviews of, by repo.
        self.awaiting = {}
        # The failed workflow runs by head, as (run ID, workflow name); the heads asked about
        # and the runs re-run (#3416).
        self.runs, self.refuse_rerun, self.asked, self.reran = runs or {}, refuse_rerun, [], []
        # The head a PR has by now, by number, where a push moved it since the pass's read
        # (homelab#4410).
        self.moved = {}
        # The bots asked to rebase (#3539).
        self.rebased = []
        # Each repo's branches, none for a repo not named here and None for a list that was not
        # read; the closed heads `settle_branches` finds, by branch; and what it was asked
        # (homelab#4338).
        self.branches, self.closed_heads, self.settled = {}, {}, []

    def settle_branches(self, repo, read, issues):
        self.settled.append((repo, set(issues)))
        if read.branches is None:
            return read
        found = tuple(dataclasses.replace(one, closed_heads=self.closed_heads.get(one.name)) for one in read.branches)
        return dataclasses.replace(read, branches=found)

    def ask_rebase(self, repo, number, author):
        self.rebased.append((repo, number, author))
        return True

    def failed_runs(self, repo, sha):
        self.asked.append((repo, sha))
        return self.runs.get(sha, [])

    def pr_head(self, repo, number):
        return self.moved.get(number) or next(pr.head_sha for pr in self._prs if (pr.repo, pr.number) == (repo, number))

    def rerun_failed_jobs(self, repo, run_id):
        if self.refuse_rerun:
            raise GitHubError("gh: HTTP 403")
        self.reran.append((repo, run_id))

    def verdict(self, repo, sha):
        return None

    def request_review(self, repo, number, login):
        self.requested.append((repo, number, login))

    def write_verdict(self, repo, sha, state, description, url=None):
        if self.refuse_status:
            raise GitHubError("gh: HTTP 403")
        self.statuses.append((repo, sha, state, description, url))

    def forget(self, repo):
        self.forgotten.append(repo)

    def read(self, repo, **kw):
        if self._fail:
            raise GitHubError("gh: HTTP 502")
        self.repos.append(repo.name)
        self.awaiting[repo.name] = kw.get("awaiting_approval")
        return Read(
            self._issues if repo.issues else [],
            "full",
            prs=[pr for pr in self._prs if pr.repo == repo.name],
            codeowners=OWNERS if repo.issues else "",
            branches=self.branches.get(repo.name, ()),
        )


ISSUES = [issue(101), issue(102, labels=["parked"]), issue(103, author="app/renovate")]


OWNERS = "/kubernetes/apps/ @sometimeskind\n"


def run(mode, board, tmp_path, issues=ISSUES, prs=(), refuse_status=False, **changes):
    github = FakeGitHub(issues, prs, refuse_status=refuse_status)
    status = asyncio.run(tick(config(mode, **changes), github, board, NOW, tmp_path / "seen.json"))
    return status, github


def test_write_mode_writes_stage_items_and_nothing_for_an_untrusted_authors_issue(tmp_path, capsys):
    board = FakeBoard(pipeline=[assess_item(102, item_id="park0001", reasons=["new"])])
    status, github = run("write", board, tmp_path)
    # Every repo is read: the satellites for their PRs.
    assert status == 0 and sorted(github.repos) == ["sometimeskind/homelab", "sometimeskind/music-pipeline"]
    assert [write[0]["issue"]["number"] for write in board.writes] == [101]
    assert board.closes == [("park0001", "parked", True)]
    out = capsys.readouterr().out
    assert "does=write kind=assess issue=sometimeskind/homelab#101 why=new" in out
    # homelab#3940: #103 is a stranger's, so it gets no item, a decision included.
    assert "issue=sometimeskind/homelab#103" not in out
    assert "event=tick" in out and "mode=write" in out and "actions=2 written=2 errors=0" in out


def test_log_only_reads_the_board_and_writes_nothing(tmp_path, capsys):
    board = FakeBoard(pipeline=[assess_item(102, item_id="park0001", reasons=["new"])])
    status, _ = run("log-only", board, tmp_path)
    assert status == 0 and board.writes == [] and board.closes == []
    out = capsys.readouterr().out
    assert "does=would-write kind=assess" in out and "does=would-write kind=supersede" in out
    assert "actions=2 written=0" in out


def test_github_only_never_needs_a_board(tmp_path, capsys):
    status, _ = run("github-only", NoBoard(), tmp_path)
    assert status == 0 and "actions=1 written=0" in capsys.readouterr().out


def test_an_action_is_logged_once_while_it_stays_decided(tmp_path, capsys):
    run("log-only", FakeBoard(), tmp_path)
    assert capsys.readouterr().out.count("event=action") == 1
    run("log-only", FakeBoard(), tmp_path)
    again = capsys.readouterr().out
    assert again.count("event=action") == 0 and "actions=1" in again
    run("log-only", FakeBoard(), tmp_path, issues=[*ISSUES, issue(104)])
    assert capsys.readouterr().out.count("event=action") == 1


def test_no_title_or_body_reaches_the_log(tmp_path, capsys):
    run("log-only", FakeBoard(), tmp_path, issues=[issue(101, body="a private body"), issue(103, author="x")])
    out = capsys.readouterr().out
    assert "issue 101" not in out and "issue 103" not in out and "private" not in out


def test_a_refused_write_fails_the_tick(tmp_path, capsys):
    status, _ = run("write", FakeBoard(refuse={101}), tmp_path)
    assert status == 1 and "event=error" in capsys.readouterr().out


# homelab#3975: the day's items, at NOW (12:00 UTC) past both hours.
HOURS = {"health_at": time(5, 30), "digest_at": time(7, 0)}
TODAY = NOW.date().isoformat()


def test_a_writing_pass_writes_the_days_items_under_their_keys(tmp_path, capsys):
    board = FakeBoard()
    status, _ = run("write", board, tmp_path, issues=[], **HOURS)
    assert status == 0 and board.heartbeats == 1
    assert board.keyed == [({"kind": "health"}, f"health:{TODAY}"), ({"kind": "digest"}, f"digest:{TODAY}")]
    out = capsys.readouterr().out
    assert f"event=action does=write kind=health key=health:{TODAY} why=due\n" in out
    assert f"event=action does=write kind=digest key=digest:{TODAY} why=due\n" in out
    assert "actions=2 written=2 errors=0" in out


def test_a_pass_that_lists_the_days_items_writes_none_and_goes_on_as_before(tmp_path):
    # Items about no issue and no PR go through every rule of the pass.
    days = [daily_item("health", TODAY), daily_item("digest", TODAY, is_open=False)]
    board = FakeBoard(pipeline=days)
    status, _ = run("write", board, tmp_path, prs=[pr()], orphan_sweep=True, **HOURS)
    assert status == 0 and board.keyed == [] and board.closes == []
    assert [write[0]["kind"] for write in board.writes] == ["assess", "review"]


def test_a_pass_closes_yesterdays_open_health_item(tmp_path, capsys):
    """homelab#4674: a missed day is not caught up."""
    yesterday = (NOW - timedelta(days=1)).date().isoformat()
    days = [daily_item("health", yesterday, item_id="hea00001"), daily_item("health", TODAY), daily_item("digest", TODAY, is_open=False)]
    board = FakeBoard(pipeline=days)
    status, _ = run("write", board, tmp_path, issues=[], **HOURS)
    assert status == 0 and board.closes == [("hea00001", "past-day", True)] and board.writes == []
    assert f"kind=supersede key=health:{yesterday} why=past-day" in capsys.readouterr().out


@pytest.mark.parametrize("mode", ["log-only", "github-only"])
def test_a_pass_outside_write_mode_writes_no_daily_item(tmp_path, capsys, mode):
    board = FakeBoard()
    status, _ = run(mode, board, tmp_path, issues=[], **HOURS)
    assert status == 0 and board.writes == [] and board.keyed == []
    out = capsys.readouterr().out
    assert f"does=would-write kind=health key=health:{TODAY}" in out and "actions=2 written=0" in out


def test_the_repos_are_read_side_by_side_and_used_in_the_configs_order(tmp_path, capsys):
    class Meeting(FakeGitHub):
        """Each read waits for the other: read in turn, the first would wait for ever."""

        barrier = threading.Barrier(2, timeout=5)

        def read(self, repo, **kw):
            self.barrier.wait()
            read = super().read(repo, **kw)
            return Read(read.issues, "full" if repo.issues else "cache", prs=read.prs, codeowners=read.codeowners)

    status = asyncio.run(tick(config("github-only"), Meeting(ISSUES), NoBoard(), NOW, tmp_path / "seen.json"))
    assert status == 0 and "read=full,cache" in capsys.readouterr().out


def test_a_failed_read_writes_nothing(tmp_path):
    board = FakeBoard()
    with pytest.raises(GitHubError):
        asyncio.run(tick(config("write"), FakeGitHub([], fail=True), board, NOW, tmp_path / "seen.json"))
    assert board.writes == []


# --- the PR side ---


def test_a_pr_action_is_logged_with_its_pr_and_twelve_characters_of_its_head(tmp_path, capsys):
    board = FakeBoard()
    status, _ = run("write", board, tmp_path, issues=[], prs=[pr()])
    assert status == 0 and [write[0]["kind"] for write in board.writes] == ["review"]
    out = capsys.readouterr().out
    assert f"event=action does=write kind=review pr={HOMELAB}#12 head={'a' * 12} why=ready-and-green\n" in out
    assert HEAD not in out and "issue=" not in out
    assert "issues=0 prs=1" in out and "actions=1 written=1 errors=0" in out


def test_a_closed_reviews_verdict_is_written_to_github_and_counted(tmp_path, capsys):
    board = FakeBoard(pipeline=[reviewed_item("pass")])
    status, github = run("write", board, tmp_path, issues=[], prs=[pr()])
    assert status == 0 and board.writes == [] and board.heartbeats == 1
    assert [(s[0], s[1], s[2]) for s in github.statuses] == [(HOMELAB, HEAD, "success")]
    assert github.forgotten == [HOMELAB]
    out = capsys.readouterr().out
    assert f"event=action does=write kind=verdict pr={HOMELAB}#12 head={'a' * 12} why=success\n" in out
    assert "actions=1 written=1 errors=0" in out
    # The summary is the status's, not the journal's.
    assert "does what its issue asks" not in out


def escalated_review():
    """A review closed on the head as an `escalate` block that wrote the decision `dec00001`."""
    item = reviewed_item("block")
    item["result"] |= {"block": "escalate", "decision": "dec00001"}
    return item


ANSWERED = {"id": "dec00001", "kind": "decision", "open": False, "resolution": "answered", "result": {"option": "As built"}}


def test_an_answered_escalate_decision_is_read_and_the_head_reviewed_again(tmp_path, capsys):
    # #3746: the decision is no longer among the operator's open items, so the pass reads it.
    board = FakeBoard(pipeline=[escalated_review()], items={"dec00001": ANSWERED})
    status, _ = run("write", board, tmp_path, issues=[], prs=[pr()])
    assert status == 0 and board.item_reads == ["dec00001"]
    assert [write[0] for write in board.writes] == [{"kind": "review", "repo": HOMELAB, "number": 12, "head_sha": HEAD}]
    assert f"kind=review pr={HOMELAB}#12 head={'a' * 12} why=decision-answered\n" in capsys.readouterr().out


def test_a_decision_still_open_is_not_read(tmp_path):
    board = FakeBoard(pipeline=[escalated_review()], operator=[{**ANSWERED, "open": True}], items={"dec00001": ANSWERED})
    status, _ = run("write", board, tmp_path, issues=[], prs=[pr()])
    assert status == 0 and board.item_reads == [] and board.writes == []


def test_a_decision_that_can_t_be_read_fails_the_pass_and_writes_no_review(tmp_path, capsys):
    board = FakeBoard(pipeline=[escalated_review()], refuse={"dec00001"}, items={"dec00001": ANSWERED})
    status, _ = run("write", board, tmp_path, issues=[], prs=[pr()])
    assert status == 1 and board.writes == [] and board.heartbeats == 0
    assert "decision dec00001" in capsys.readouterr().out


def test_a_queued_review_is_written_as_pending(tmp_path, capsys):
    board = FakeBoard(pipeline=[pr_item("review")])
    status, github = run("write", board, tmp_path, issues=[], prs=[pr()])
    assert status == 0 and board.writes == [] and board.closes == []
    assert github.statuses == [(HOMELAB, HEAD, "pending", "review queued", None)]
    assert f"kind=verdict pr={HOMELAB}#12 head={'a' * 12} why=pending,queued\n" in capsys.readouterr().out


def test_a_review_the_pass_supersedes_on_a_head_that_stays_is_an_error(tmp_path):
    board = FakeBoard(pipeline=[pr_item("review")])
    status, github = run("write", board, tmp_path, issues=[], prs=[pr(is_draft=True, verdict="pending", verdict_description="review queued")])
    assert status == 0 and board.closes == [("item0001", "not-ready", True)]
    assert github.statuses == [(HOMELAB, HEAD, "error", "review cancelled: not-ready", None)]


def test_log_only_writes_no_verdict(tmp_path, capsys):
    board = FakeBoard(pipeline=[reviewed_item("block")])
    status, github = run("log-only", board, tmp_path, issues=[], prs=[pr()])
    assert status == 0 and github.statuses == []
    assert "does=would-write kind=verdict" in capsys.readouterr().out


def test_a_refused_verdict_fails_the_tick_and_records_no_heartbeat(tmp_path, capsys):
    board = FakeBoard(pipeline=[reviewed_item("pass")])
    status, github = run("write", board, tmp_path, issues=[], prs=[pr()], refuse_status=True)
    assert status == 1 and board.heartbeats == 0 and github.forgotten == []
    out = capsys.readouterr().out
    assert "errors=1 heartbeat=no" in out and "HTTP 403" in out


def test_an_unmatched_success_pauses_the_factory_then_writes_an_urgent_decision(tmp_path, capsys):
    board = FakeBoard()
    status, github = run("write", board, tmp_path, issues=[], prs=[pr(verdict="success", checks="failed")])
    assert status == 0 and board.calls == ["pause", "write_operator_item"]
    ((item, key, urgent),) = board.operator_writes
    assert (item["kind"], key, urgent) == ("decision", f"tripwire:homelab:12:{'a' * 12}", True)
    assert board.pauses[0].startswith("tripwire: ") and len(board.pauses[0]) <= 500
    assert github.statuses == []
    out = capsys.readouterr().out
    assert f"event=action does=write kind=tripwire pr={HOMELAB}#12 head={'a' * 12} why=unmatched-verdict\n" in out


RED_BUMP = pr(
    author="app/renovate", head_ref="renovate/made-up", checks="failed", failed_since=NOW - timedelta(hours=25),
    base_sha="d" * 40, base_moved=True,
)


def test_a_red_bump_whose_base_moved_is_asked_to_rebase_once_a_base_and_logged(tmp_path, capsys):
    status, github = run("write", FakeBoard(), tmp_path, issues=[], prs=[RED_BUMP])
    assert status == 0 and github.rebased == [(HOMELAB, 12, "app/renovate")]
    out = capsys.readouterr().out
    assert f"event=action does=write kind=bot-rebase pr={HOMELAB}#12 head={'a' * 12} why=base-moved\n" in out
    assert "errors=0" in out
    # The next tick knows it asked at this base.
    status, github = run("write", FakeBoard(), tmp_path, issues=[], prs=[RED_BUMP])
    assert status == 0 and github.rebased == []


def test_log_only_asks_no_rebase(tmp_path, capsys):
    status, github = run("log-only", FakeBoard(), tmp_path, issues=[], prs=[RED_BUMP])
    assert status == 0 and github.rebased == [] and not (tmp_path / "bot-rebases.json").exists()
    assert "does=would-write kind=bot-rebase" in capsys.readouterr().out


def test_a_refused_tripwire_item_leaves_the_pause_and_fails_the_tick(tmp_path, capsys):
    board = FakeBoard(refuse={"decision"})
    status, _ = run("write", board, tmp_path, issues=[], prs=[pr(verdict="success", checks="failed")])
    assert status == 1 and len(board.pauses) == 1 and board.operator_writes == [] and board.heartbeats == 0


def test_log_only_trips_nothing(tmp_path, capsys):
    board = FakeBoard()
    status, _ = run("log-only", board, tmp_path, issues=[], prs=[pr(verdict="success", checks="failed")])
    assert status == 0 and board.pauses == [] and board.operator_writes == []
    assert "does=would-write kind=tripwire" in capsys.readouterr().out


def test_a_verdict_the_factory_wrote_trips_nothing(tmp_path):
    board = FakeBoard(pipeline=[reviewed_item("pass")])
    status, github = run("write", board, tmp_path, issues=[], prs=[pr(verdict="success")])
    assert status == 0 and board.pauses == [] and github.statuses == []


# homelab#4634: a draft open far longer than the item lookback, on the head its review passed.
LONG_AGO = NOW - timedelta(days=75)
LEFT_THE_READ = NOW - timedelta(days=31)


def long_open(**kw):
    return pr(**({"is_draft": True, "verdict": "success", "created_at": LONG_AGO} | kw))


def test_a_success_whose_pass_left_the_item_lookback_trips_nothing(tmp_path):
    board = FakeBoard(older=[reviewed_item("pass", closed_at=LEFT_THE_READ)])
    status, github = run("write", board, tmp_path, issues=[], prs=[long_open()])
    assert status == 0 and board.pauses == [] and board.operator_writes == [] and github.statuses == []
    # The second read goes back to when the PR was opened: no review of it is older.
    assert board.closed_since == [(NOW - timedelta(days=30)).isoformat(), LONG_AGO.isoformat()]


def test_an_old_success_with_no_review_on_the_board_still_pauses_the_factory(tmp_path):
    # Another PR's pass and another head's are no record, however far back the read goes.
    board = FakeBoard(older=[
        reviewed_item("pass", 13, item_id="rev00013", closed_at=LEFT_THE_READ),
        reviewed_item("pass", item_id="rev00012", head_sha="b" * 40, closed_at=LEFT_THE_READ),
    ])
    status, _ = run("write", board, tmp_path, issues=[], prs=[long_open()])
    assert status == 0 and board.calls == ["pause", "write_operator_item"] and len(board.closed_since) == 2
    ((item, key, urgent),) = board.operator_writes
    assert (item["kind"], key, urgent) == ("decision", f"tripwire:homelab:12:{'a' * 12}", True)


def test_an_older_read_that_fails_trips_and_fails_the_pass(tmp_path, capsys):
    board = FakeBoard(older=[reviewed_item("pass", closed_at=LEFT_THE_READ)], refuse={"older"})
    status, _ = run("write", board, tmp_path, issues=[], prs=[long_open()])
    assert status == 1 and board.calls == ["pause", "write_operator_item"] and board.heartbeats == 0
    assert "tripwire: older reviews not read" in capsys.readouterr().out


def test_a_pr_opened_within_the_lookback_has_no_older_read(tmp_path):
    board = FakeBoard()
    run("write", board, tmp_path, issues=[], prs=[long_open(created_at=NOW - timedelta(days=29))])
    assert board.calls == ["pause", "write_operator_item"] and len(board.closed_since) == 1


def tick_with(github, board, tmp_path, mode="write"):
    return asyncio.run(tick(config(mode), github, board, NOW, tmp_path / "seen.json"))


def test_a_failed_check_is_run_again_once_a_head_logged_and_counted(tmp_path, capsys):
    github = FakeGitHub([], [pr(checks="failed")], runs={HEAD: [(901, "Validate")]})
    assert tick_with(github, FakeBoard(), tmp_path) == 0
    assert github.reran == [(HOMELAB, 901)]
    out = capsys.readouterr().out
    assert f"event=action does=write kind=rerun pr={HOMELAB}#12 head={'a' * 12} why=failed-check\n" in out
    assert f'event=rerun pr={HOMELAB}#12 head={"a" * 12} run=901 workflow="Validate"\n' in out
    assert "reruns=1 " in out
    # The next pass asks nothing again for the same head, whatever its checks say.
    assert tick_with(github, FakeBoard(), tmp_path) == 0
    assert github.asked == [(HOMELAB, HEAD)] and github.reran == [(HOMELAB, 901)]
    assert "reruns=0 " in capsys.readouterr().out


def test_a_head_with_no_failed_run_is_logged_as_such(tmp_path, capsys):
    github = FakeGitHub([], [pr(checks="failed")])
    assert tick_with(github, FakeBoard(), tmp_path) == 0
    assert f"event=rerun pr={HOMELAB}#12 head={'a' * 12} run=none\n" in capsys.readouterr().out


def test_a_head_that_moved_during_the_pass_is_logged_and_not_run_again(tmp_path, capsys):
    # homelab#4410: the push came after the pass read the PR.
    github = FakeGitHub([], [pr(checks="failed")], runs={HEAD: [(901, "Validate")]})
    github.moved[12] = "b" * 40
    board = FakeBoard()
    assert tick_with(github, board, tmp_path) == 0 and github.reran == [] and board.heartbeats == 1
    out = capsys.readouterr().out
    assert f"event=rerun pr={HOMELAB}#12 head={'a' * 12} run=none moved_to={'b' * 12}\n" in out
    assert "reruns=0 " in out


def test_a_refused_rerun_fails_the_pass_once(tmp_path, capsys):
    github = FakeGitHub([], [pr(checks="failed")], runs={HEAD: [(901, "Validate")]}, refuse_rerun=True)
    board = FakeBoard()
    assert tick_with(github, board, tmp_path) == 1 and board.heartbeats == 0
    assert "HTTP 403" in capsys.readouterr().out
    # Not asked again: once a head, whatever GitHub answered.
    assert tick_with(github, board, tmp_path) == 0 and github.asked == [(HOMELAB, HEAD)]


def test_log_only_runs_nothing_again(tmp_path, capsys):
    github = FakeGitHub([], [pr(checks="failed")], runs={HEAD: [(901, "Validate")]})
    assert tick_with(github, FakeBoard(), tmp_path, mode="log-only") == 0
    assert github.asked == [] and github.reran == []
    assert "does=would-write kind=rerun" in capsys.readouterr().out


def test_the_factorys_continuation_waits_for_the_rerun_of_its_head(tmp_path):
    loop = pr(checks="failed", author="app/sometimeskind-pilot", head_ref="fix/loop-101")
    github = FakeGitHub([], [loop], runs={HEAD: [(901, "Validate")]})
    board = FakeBoard()
    assert tick_with(github, board, tmp_path) == 0 and board.writes == [] and github.reran == [(HOMELAB, 901)]
    # The run failed again on the same head: now the continuation is written.
    assert tick_with(github, board, tmp_path) == 0
    assert [(write[0]["kind"], write[0]["cause"]) for write in board.writes] == [("work", "failed-check")]


def test_a_satellites_pr_is_decided_too(tmp_path, capsys):
    board = FakeBoard()
    run("write", board, tmp_path, issues=[], prs=[merged(repo=MUSIC)])
    assert [(write[0]["kind"], write[0]["repo"], write[3]) for write in board.writes] == [("deploy-check", MUSIC, "deploys-through-homelab")]
    assert f"kind=deploy-check pr={MUSIC}#12" in capsys.readouterr().out


def test_a_pr_for_an_issue_with_an_open_urgent_item_gets_its_review_written_urgent(tmp_path):
    # #3460: the issue's assess item is urgent and a run holds it; the other PR is ordinary.
    urgent = assess_item(101, item_id="ass00001", held_by="run:assess-1") | {"urgent": True}
    board = FakeBoard(pipeline=[urgent])
    status, _ = run("write", board, tmp_path, issues=[], prs=[pr(12, issues=(101,)), pr(13)])
    assert status == 0
    assert [(write[0]["kind"], write[0]["number"]) for write in board.writes] == [("review", 12), ("review", 13)]
    assert [item["number"] for item in board.urgent_writes] == [12]


def test_an_urgent_item_of_the_operators_on_the_issue_makes_the_review_urgent(tmp_path):
    # Read every pass, with the orphaned sweep off too: a decision the board wrote urgent.
    board = FakeBoard()
    board.operator = [{"id": "oper0001", "kind": "decision", "open": True, "urgent": True, "fields": {"ticket": {"repo": HOMELAB, "number": 101}}}]
    status, _ = run("write", board, tmp_path, issues=[], prs=[pr(12, issues=(101,)), pr(13, issues=(102,))])
    assert status == 0 and board.operator_reads == 1
    assert [item["number"] for item in board.urgent_writes] == [12]


def test_a_pass_writes_its_open_deploy_checks_before_the_ones_written_closed(tmp_path, capsys):
    # The board wakes assess when a closed one arrives and no open one names the issue yet.
    deploys = ("kubernetes/made-up/app.yaml",)
    prs = [merged(12, issues=(101,)), merged(13, files=deploys, issues=(101,)), merged(14, files=deploys, issues=(101,))]
    for mode in ("write", "log-only"):
        board = FakeBoard()
        status, _ = run(mode, board, tmp_path / mode, issues=[], prs=prs)
        assert status == 0
        if mode == "write":
            assert [(write[0]["number"], write[3]) for write in board.writes] == [(13, None), (14, None), (12, "nothing-to-deploy")]
        # The log names them in the order they are (or would be) written.
        logged = [line.split(" pr=")[1].split(" ")[0] for line in capsys.readouterr().out.splitlines() if "kind=deploy-check" in line]
        assert logged == [f"{HOMELAB}#13", f"{HOMELAB}#14", f"{HOMELAB}#12"]


def passed_reviews():
    """The reviews the board closed as pass on PR 12's head in homelab and music-pipeline: a
    pr-approve item waits for one (homelab#4168)."""
    return [reviewed_item("pass", item_id="rev00012"), reviewed_item("pass", item_id="rev00112", repo=MUSIC)]


def test_each_repos_codeowners_decides_its_pr_approve_items(tmp_path):
    board = FakeBoard(pipeline=passed_reviews())
    files = ("kubernetes/apps/made-up.yaml",)
    run("write", board, tmp_path, issues=[], prs=[pr(files=files), pr(repo=MUSIC, files=files)])
    assert [(item["kind"], item["repo"]) for item in board.operator_writes] == [("pr-approve", HOMELAB)]


def test_the_operator_is_asked_on_github_for_a_review_with_each_pr_approve_item(tmp_path):
    files = ("kubernetes/apps/made-up.yaml",)
    _, github = run("write", FakeBoard(pipeline=passed_reviews()), tmp_path, issues=[], prs=[pr(files=files), pr(repo=MUSIC, files=files)])
    assert github.requested == [(HOMELAB, 12, "sometimeskind")]
    _, github = run("log-only", FakeBoard(pipeline=passed_reviews()), tmp_path / "dry", issues=[], prs=[pr(files=files)])
    assert github.requested == []


def test_a_refused_review_request_is_an_error_and_the_item_is_still_written(tmp_path, capsys):
    class Refusing(FakeGitHub):
        def request_review(self, repo, number, login):
            raise GitHubError("gh: HTTP 422")

    board = FakeBoard(pipeline=passed_reviews())
    status = asyncio.run(tick(config("write"), Refusing([], [pr(files=("kubernetes/apps/made-up.yaml",))]), board, NOW, tmp_path / "seen.json"))
    assert status == 1 and [item["kind"] for item in board.operator_writes] == ["pr-approve"]
    assert "review request" in capsys.readouterr().out


def test_a_decision_on_a_pr_is_written_once_under_its_key(tmp_path, capsys):
    # homelab#4095: written to the board, not only logged.
    gone = pr(state="closed", closed_at=NOW, issues=(101,))
    board = FakeBoard()
    status, _ = run("write", board, tmp_path, issues=[], prs=[gone])
    assert status == 0 and board.writes == []
    ((item, key, urgent),) = board.operator_writes
    assert (item["kind"], item["ticket"], key, urgent) == ("decision", {"repo": HOMELAB, "number": 101}, "closed-unmerged:homelab:12", False)
    out = capsys.readouterr().out
    assert f"does=write kind=pr-decision pr={HOMELAB}#12 head={'a' * 12} why=closed-unmerged" in out
    assert "would-write" not in out
    # The next pass lists it under its key: nothing is written again, and it stays open.
    written = {"id": "dec00001", "kind": "decision", "key": key, "created_by": "process:reconciler", "held_by": "human:tom", "open": True,
               "created_at": NOW.isoformat(), "fields": item}
    board = FakeBoard(pipeline=[written])
    status, _ = run("write", board, tmp_path, issues=[], prs=[gone])
    assert status == 0 and board.operator_writes == [] and board.closes == []


def test_a_reopened_pr_closes_its_closed_unmerged_decision(tmp_path):
    written = {"id": "dec00001", "kind": "decision", "key": "closed-unmerged:homelab:12", "created_by": "process:reconciler",
               "held_by": "human:tom", "open": True, "created_at": NOW.isoformat(), "fields": {"kind": "decision", "ticket": {"repo": HOMELAB, "number": 101}}}
    board = FakeBoard(pipeline=[written])
    status, _ = run("write", board, tmp_path, issues=[], prs=[pr(checks="pending", issues=(101,))])
    assert status == 0 and board.closes == [("dec00001", "reopened", True)]


def test_the_orphaned_limit_decision_is_written_under_its_key(tmp_path, capsys):
    one = issue(101)
    earlier = [
        assess_item(101, item_id=f"ass0000{n}", is_open=False, reasons=["orphaned"], input_hash=issue_hash(one, "parked"),
                    closed_at=NOW - timedelta(hours=n))
        for n in (1, 2)
    ]
    board = FakeBoard(pipeline=earlier, assessments=[earlier[0]])
    status, _ = run("write", board, tmp_path, issues=[one], orphan_sweep=True)
    assert status == 0 and board.writes == []
    ((item, key, urgent),) = board.operator_writes
    assert (item["kind"], item["ticket"], key, urgent) == ("decision", {"repo": HOMELAB, "number": 101}, "orphaned-limit:homelab:101", False)
    assert f"does=write kind=orphan-decision issue={HOMELAB}#101 why=orphaned-limit" in capsys.readouterr().out
    # The next pass: open, it is neither written again nor closed.
    written = {"id": "dec00101", "kind": "decision", "key": key, "created_by": "process:reconciler", "held_by": "human:tom", "open": True,
               "created_at": NOW.isoformat(), "fields": item}
    board = FakeBoard(pipeline=[*earlier, written], assessments=[earlier[0]])
    status, _ = run("write", board, tmp_path, issues=[one], orphan_sweep=True)
    assert status == 0 and board.operator_writes == [] and board.closes == []


def test_an_edited_parent_is_assessed_past_an_item_dropped_without_a_run(tmp_path):
    """homelab#4755: `list_assessments` answers the dropped item, `list_pipeline_items` the run before it too."""
    before = issue(101, body="## Order\n\n1. One.\n", sub_issues=[f"{HOMELAB}#102"])
    after = dataclasses.replace(before, body=before.body + "2. Two.\n")
    ran = assess_item(101, is_open=False, input_hash=issue_hash(before, "parked"), closed_at=NOW - timedelta(days=6))
    dropped = assess_item(101, item_id="drop0001", is_open=False, reasons=["operator-items-closed"]) | {"resolution": "superseded"}
    chunk = assess_item(102, item_id="ass00102", is_open=False, input_hash=issue_hash(issue(102), "parked"))
    for found, reasons in ((after, [["changed"]]), (before, [])):
        board = FakeBoard(pipeline=[ran, dropped, chunk], assessments=[dropped, chunk])
        status, _ = run("write", board, tmp_path, issues=[found, issue(102)])
        assert status == 0 and [write[2] for write in board.writes] == reasons


def test_an_open_pr_nothing_moves_is_assessed_and_holds_its_issue_no_longer(tmp_path, capsys):
    """homelab#3662, on homelab#3561's facts: a continuation gave up on the head, and nothing followed."""
    old = NOW - timedelta(days=3)
    stuck = pr(author="app/sometimeskind-pilot", head_ref="fix/loop-101", issues=(101,), conflicting=True, created_at=old, head_committed_at=old)
    gave_up = pr_item("work", item_id="wrk00012", is_open=False, cause="conflict") | {"closed_at": (NOW - timedelta(hours=25)).isoformat(), "result": {"outcome": "gave-up"}}
    edited = assess_item(101, is_open=False, input_hash="0" * 64)
    facts = {"issues": [issue(101)], "prs": [stuck]}
    board = FakeBoard(pipeline=[gave_up, edited], assessments=[edited])
    status, _ = run("write", board, tmp_path, orphan_sweep=True, **facts)
    assert status == 0 and board.operator_writes == []
    about_issue, about_pr = board.writes
    assert about_issue[0]["issue"]["number"] == 101 and about_issue[2] == ["changed"]
    assert about_pr[0]["pr"] == {"repo": HOMELAB, "number": 12} and about_pr[1:3] == (None, ["orphaned"])
    assert f"kind=assess-pr pr={HOMELAB}#12 head={HEAD[:12]} why=orphaned" in capsys.readouterr().out
    # The next pass, with both open: neither is written again, and the issue's is not taken
    # back as held by the PR.
    written = [
        assess_item(101, item_id="ass00101") | {"reasons": ["changed"]},
        pr_assess_item(12, item_id="ass00012") | {"reasons": ["orphaned"], "urgent": False, "fields": {"issue": None, **about_pr[0]}},
    ]
    board = FakeBoard(pipeline=[gave_up, edited, *written], assessments=[edited, written[0]])
    status, _ = run("write", board, tmp_path / "next", orphan_sweep=True, **facts)
    assert status == 0 and board.writes == [] and board.closes == [] and board.operator_writes == []
    # Switched off, the PR hides its issue as before.
    board = FakeBoard(pipeline=[gave_up, edited], assessments=[edited])
    run("write", board, tmp_path / "off", **facts)
    assert board.writes == []


def test_a_pr_from_a_fork_is_not_even_logged(tmp_path, capsys):
    # homelab#3940: a fork's PR gets no item and no run, a decision included.
    board = FakeBoard()
    status, _ = run("write", board, tmp_path, issues=[], prs=[pr(from_fork=True)])
    assert status == 0 and board.writes == [] and board.operator_writes == []
    assert "event=action" not in capsys.readouterr().out


def test_each_repo_watches_the_reviews_of_its_prs_with_an_open_pr_approve_item(tmp_path):
    # #3425: the operator's approval is seen between full reads only through the PR's reviews.
    board = FakeBoard(pipeline=[
        pr_item("pr-approve", 14, item_id="apr00014", held_by="process:reconciler"),
        pr_item("pr-approve", 12, item_id="apr00012", held_by="process:reconciler"),
        pr_item("pr-approve", 13, item_id="apr00013", held_by="process:reconciler", is_open=False),
        pr_item("pr-approve", 15, item_id="apr00015", repo=MUSIC, held_by="process:reconciler"),
        pr_item("pr-merge", 16, item_id="mrg00016", held_by="process:reconciler"),
        pr_item("review", 17, item_id="rev00017"),
    ])
    status, github = run("log-only", board, tmp_path, issues=[])
    assert status == 0 and github.awaiting == {HOMELAB: (12, 14), MUSIC: (15,)}


def test_no_reviews_are_watched_without_an_open_pr_approve_item(tmp_path):
    board = FakeBoard(pipeline=[reviewed_item("pass"), pr_item("pr-approve", 12, held_by="process:reconciler", is_open=False)])
    status, github = run("log-only", board, tmp_path, issues=[], prs=[pr()])
    assert status == 0 and github.awaiting == {HOMELAB: (), MUSIC: ()}


def test_the_boards_items_are_read_once_with_the_item_lookback(tmp_path):
    board = FakeBoard()
    run("log-only", board, tmp_path)
    assert board.closed_since == ["2026-10-25T12:00:00+00:00"]


def test_no_pr_text_reaches_the_log(tmp_path, capsys):
    private = pr(head_ref="feat/a-private-branch", files=("kubernetes/apps/a-private-path.yaml",), issues=(101,))
    board = FakeBoard(pipeline=passed_reviews())
    run("write", board, tmp_path, issues=[], prs=[private])
    out = capsys.readouterr().out
    assert "kind=pr-approve" in out and board.operator_writes[0]["summary"]
    # Not the branch, not a path, not the item's summary with its CODEOWNERS patterns.
    assert "private" not in out and "kubernetes" not in out and "code-owned paths" not in out


# --- the heartbeat ---


def test_a_pass_without_errors_in_write_mode_records_a_heartbeat(tmp_path, capsys):
    board = FakeBoard()
    status, _ = run("write", board, tmp_path)
    assert status == 0 and board.heartbeats == 1 and "heartbeat=yes" in capsys.readouterr().out


def test_a_pass_with_nothing_to_do_records_a_heartbeat(tmp_path):
    board = FakeBoard()
    run("write", board, tmp_path, issues=[])
    assert board.heartbeats == 1 and board.writes == []


def test_log_only_records_no_heartbeat(tmp_path, capsys):
    board = FakeBoard()
    status, _ = run("log-only", board, tmp_path)
    assert status == 0 and board.heartbeats == 0 and "heartbeat=no" in capsys.readouterr().out


def test_github_only_records_no_heartbeat(tmp_path, capsys):
    # NoBoard's heartbeat raises: a call would fail the pass.
    status, _ = run("github-only", NoBoard(), tmp_path)
    out = capsys.readouterr().out
    assert status == 0 and "heartbeat=no" in out and "event=error" not in out


def test_a_pass_with_an_error_records_no_heartbeat(tmp_path, capsys):
    board = FakeBoard(refuse={101})
    status, _ = run("write", board, tmp_path)
    assert status == 1 and board.heartbeats == 0 and "heartbeat=no" in capsys.readouterr().out


def test_a_failed_read_records_no_heartbeat(tmp_path):
    board = FakeBoard()
    with pytest.raises(GitHubError):
        asyncio.run(tick(config("write"), FakeGitHub([], fail=True), board, NOW, tmp_path / "seen.json"))
    assert board.heartbeats == 0


def test_a_refused_heartbeat_fails_the_tick(tmp_path, capsys):
    board = FakeBoard(refuse_heartbeat=True)
    status, _ = run("write", board, tmp_path)
    out = capsys.readouterr().out
    assert status == 1 and "heartbeat: the board refused the heartbeat" in out and "errors=1 heartbeat=no" in out


# --- the orphaned sweep ---


def orphan_board():
    """Issue 101 was assessed under its current hash and nothing is open for it."""
    done = assess_item(101, is_open=False, input_hash=issue_hash(issue(101), "parked"))
    return FakeBoard(assessments=[done])


def test_without_the_sweep_no_orphan_is_woken(tmp_path, capsys):
    # The operator's items are still read, once, for the PR side's urgency (#3460).
    board = orphan_board()
    status, _ = run("write", board, tmp_path, issues=[issue(101)])
    assert status == 0 and board.operator_reads == 1 and board.writes == []
    assert "orphaned" not in capsys.readouterr().out


def test_the_sweep_reads_the_operators_items_and_wakes_the_orphan(tmp_path, capsys):
    board = orphan_board()
    status, _ = run("write", board, tmp_path, issues=[issue(101)], orphan_sweep=True)
    assert status == 0 and board.operator_reads == 1
    assert board.writes == [({"kind": "assess", "issue": {"repo": HOMELAB, "number": 101}}, None, ["orphaned"], None)]
    assert f"does=write kind=assess issue={HOMELAB}#101 why=orphaned" in capsys.readouterr().out


def test_the_sweep_leaves_an_issue_the_operator_holds_an_item_on(tmp_path):
    board = orphan_board()
    board.operator = [{"id": "oper0001", "kind": "decision", "open": True, "fields": {"ticket": {"repo": HOMELAB, "number": 101}}}]
    run("write", board, tmp_path, issues=[issue(101)], orphan_sweep=True)
    assert board.operator_reads == 1 and board.writes == []


# --- a wait's GitHub facts (homelab#4176) ---


class Facts(FakeGitHub):
    """Answers a wait's fact the read lacks from `answers` (None: GitHub said nothing), and
    keeps the facts asked for."""

    def __init__(self, issues, answers=None):
        super().__init__(issues)
        self.answers, self.facts = answers or {}, []

    def fact_true(self, *fact):
        self.facts.append(fact)
        return self.answers.get(fact)


def waiting_board(*facts):
    """Issue 101 was assessed under its current hash, and its run waits for `facts`."""
    item = assess_item(101, item_id="dat00001", reasons=["dated"])
    item["fields"]["waits_on"] = list(facts)
    return FakeBoard(pipeline=[item], assessments=[assess_item(101, is_open=False, input_hash=issue_hash(issue(101), "parked"))])


def woken(*facts):
    return ({"kind": "assess", "issue": {"repo": HOMELAB, "number": 101}, "woken_by": list(facts)}, None, ["waited-fact"], None)


def test_a_closed_issue_the_read_has_wakes_its_wait(tmp_path, capsys):
    fact = {"fact": "issue-closed", "repo": HOMELAB, "number": 150}
    board = waiting_board(fact)
    github = Facts([issue(101), issue(150, is_open=False, closed_at=NOW - timedelta(hours=1))])
    assert asyncio.run(tick(config("write"), github, board, NOW, tmp_path / "seen.json")) == 0
    assert board.writes == [woken(fact)] and github.facts == []
    assert f"does=write kind=wake issue={HOMELAB}#101 why=waited-fact" in capsys.readouterr().out


def test_a_fact_the_read_lacks_is_asked_for_and_wakes_only_on_githubs_yes(tmp_path):
    fact = {"fact": "pr-merged", "repo": MUSIC, "number": 9}
    board = waiting_board(fact)
    silent = Facts([issue(101)])
    assert asyncio.run(tick(config("write"), silent, board, NOW, tmp_path / "seen.json")) == 0
    assert silent.facts == [("pr-merged", MUSIC, 9)] and board.writes == []
    merged_now = Facts([issue(101)], answers={("pr-merged", MUSIC, 9): True})
    assert asyncio.run(tick(config("write"), merged_now, board, NOW, tmp_path / "seen.json")) == 0
    assert board.writes == [woken(fact)]


def test_a_chunk_the_read_lacks_is_asked_for_and_wakes_its_wait(tmp_path):
    # homelab#4675: the parent is not in the read. A parent GitHub does not answer for wakes
    # nothing and fails no pass.
    fact = {"fact": "chunk-closed", "repo": HOMELAB, "number": 300, "chunk": 2}
    asked = ("chunk-closed", HOMELAB, 300, 2)
    board = waiting_board(fact)
    silent = Facts([issue(101)])
    assert asyncio.run(tick(config("write"), silent, board, NOW, tmp_path / "seen.json")) == 0
    assert silent.facts == [asked] and board.writes == []
    closed_now = Facts([issue(101)], answers={asked: True})
    assert asyncio.run(tick(config("write"), closed_now, board, NOW, tmp_path / "seen.json")) == 0
    assert board.writes == [woken(fact)]


def test_the_operators_decision_on_a_waiting_deploy_check_lets_the_next_bump_merge(tmp_path):
    # #3413: the board's decision on #11's deploy check, 7 hours old, is on the operator's
    # list only; the PR side reads it from there and #12, passed, gets its merge item.
    done = merged(11, author="app/renovate")
    check = pr_item("deploy-check", 11, item_id="dc000011", merge_sha=done.merge_sha, issues=[])
    decision = {
        "id": "oper0011", "kind": "decision", "subject": f"pr {HOMELAB}#11", "open": True,
        "created_at": (NOW - timedelta(hours=7)).isoformat(), "fields": {"kind": "decision"},
    }
    bump = pr(
        12, author="app/renovate", head_ref="renovate/made-up-12", labels=("update:patch",), files=("kubernetes/made-up/x.yaml",),
        verdict="success",
    )
    passed = reviewed_item("pass", 12, item_id="rev00012")
    held = FakeBoard(pipeline=[check, passed])
    run("write", held, tmp_path, issues=[], prs=[done, bump], orphan_sweep=True, repos=merging().repos)
    assert [write[0]["kind"] for write in held.writes] == []
    board = FakeBoard(pipeline=[check, passed], operator=[decision])
    run("write", board, tmp_path, issues=[], prs=[done, bump], orphan_sweep=True, repos=merging().repos)
    assert [(write[0]["kind"], write[0]["number"]) for write in board.writes] == [("merge", 12)]


def test_bumps_are_reviewed_while_a_merged_ones_deploy_check_is_open(tmp_path, capsys):
    # #4038: the journal shows a review written for each bump while #11's check runs.
    done = merged(11, author="app/renovate")
    check = pr_item("deploy-check", 11, item_id="dc000011", merge_sha=done.merge_sha, issues=[])
    bumps = [
        pr(number, author="app/renovate", head_ref=f"renovate/made-up-{number}", labels=("update:patch",), files=("kubernetes/made-up/x.yaml",))
        for number in (12, 13)
    ]
    board = FakeBoard(pipeline=[check])
    run("write", board, tmp_path, issues=[], prs=[done, *bumps], repos=merging().repos)
    assert [(write[0]["kind"], write[0]["number"]) for write in board.writes] == [("review", 12), ("review", 13)]
    out = capsys.readouterr().out
    assert "kind=review pr=sometimeskind/homelab#12" in out and "kind=review pr=sometimeskind/homelab#13" in out


def test_an_open_issue_filed_for_a_bump_holds_its_review(tmp_path):
    # #3458: the tick reads the open issues and passes the bumps whose fix is in flight on.
    bump = pr(12, author="app/renovate", head_ref="renovate/made-up-12", labels=("update:patch",), files=("kubernetes/made-up/x.yaml",))
    filed = issue(3400, body="What broke.\n\nFiled by the factory's assess stage for sometimeskind/homelab#12.\n")
    board = FakeBoard()
    run("write", board, tmp_path, issues=[filed], prs=[bump])
    assert [write[0]["kind"] for write in board.writes if write[0]["kind"] == "review"] == []
    plain = FakeBoard()
    run("write", plain, tmp_path, issues=[], prs=[bump])
    assert [(write[0]["kind"], write[0]["number"]) for write in plain.writes] == [("review", 12)]


def test_the_sweep_leaves_an_issue_whose_pr_got_an_action_in_this_pass(tmp_path):
    board = orphan_board()
    run("write", board, tmp_path, issues=[issue(101)], prs=[merged(issues=(101,))], orphan_sweep=True)
    assert [write[0]["kind"] for write in board.writes] == ["deploy-check"]


# --- the satellite chain (#3978) ---

CHAINED = {"chain": Chain(images=(ChainImage("music-pipeline", MUSIC, "CI"),))}
DIGEST = "sha256:" + "1" * 64


class ChainGitHub(FakeGitHub):
    """The fake with the link's reads: builds by (merge, workflow), a PR's files by number,
    inclusions by (merge, revision)."""

    def __init__(self, issues, prs, builds=None, files=None, includes=None):
        super().__init__(issues, prs)
        self.builds, self.files, self.included = builds or {}, files or {}, includes or {}

    def build(self, repo, sha, workflow):
        return self.builds.get((sha, workflow))

    def pr_files(self, repo, number):
        return self.files.get(number)

    def includes(self, repo, commit, later):
        return self.included.get((commit, later))


def chain_tick(tmp_path, github, board, **changes):
    return asyncio.run(tick(config("write", **CHAINED, **changes), github, board, NOW, tmp_path / "seen.json"))


def test_a_chained_merge_writes_no_deploy_check_and_the_sweep_leaves_its_issue(tmp_path):
    # Nothing wakes assess on the issue at the merge: no record, and no orphaned item.
    board = orphan_board()
    github = ChainGitHub([issue(101)], [merged(7, repo=MUSIC, issues=(101,))], builds={(MERGE, "CI"): "building"})
    assert chain_tick(tmp_path, github, board, orphan_sweep=True) == 0
    assert board.writes == [] and board.operator_writes == []


def test_a_chained_merge_whose_build_failed_gets_the_operators_decision(tmp_path, capsys):
    board = FakeBoard()
    github = ChainGitHub([], [merged(7, repo=MUSIC, issues=(101,))], builds={(MERGE, "CI"): "failed"})
    assert chain_tick(tmp_path, github, board) == 0
    assert board.writes == [] and [write[1] for write in board.operator_writes] == ["chain-build:music-pipeline:7"]
    assert f"does=write kind=chain-decision pr={MUSIC}#7" in capsys.readouterr().out


def test_a_chained_merges_check_is_written_closed_once_its_digest_prs_closes(tmp_path):
    # The digest PR's pin and its revision were read in an earlier pass and kept.
    digest = merged(30, author="app/renovate", files=("kubernetes/music-pipeline/music-pipeline.yaml",), merged_at=NOW - timedelta(minutes=30))
    (tmp_path / "chain.json").write_text(json.dumps({
        "pins": {f"{HOMELAB}#30@{HEAD}": [["music-pipeline", DIGEST]]},
        "revisions": {f"music-pipeline@{DIGEST}": MERGE},
    }))
    check = pr_item("deploy-check", 30, item_id="chk00030", is_open=False)
    check["result"] = {"outcome": "unhealthy", "summary": "made up"}
    board = FakeBoard(pipeline=[check])
    github = ChainGitHub([], [merged(7, repo=MUSIC, issues=(101,)), digest], includes={(MERGE, MERGE): True})
    assert chain_tick(tmp_path, github, board) == 0
    item = {"kind": "deploy-check", "repo": MUSIC, "number": 7, "merge_sha": MERGE, "issues": [{"repo": HOMELAB, "number": 101}]}
    assert board.writes == [(item, None, [], "unhealthy")] and board.carried == [(item, "chk00030")]


# --- the token cache ---


def test_the_token_is_read_once_and_kept_private(tmp_path):
    reads = []
    cache = TokenCache("op://v/i/f", tmp_path / "factory" / "token", read=lambda ref: reads.append(ref) or "s3cret")
    assert cache.get() == "s3cret" and cache.get() == "s3cret"
    assert reads == ["op://v/i/f"]
    assert stat.S_IMODE(os.stat(tmp_path / "factory" / "token").st_mode) == 0o600


def test_a_refused_young_token_is_kept_and_an_old_one_dropped(tmp_path):
    path = tmp_path / "token"
    cache = TokenCache("op://v/i/f", path, read=lambda ref: "s3cret")
    cache.get()
    born = path.stat().st_mtime
    cache.refused(now=born + 60)
    assert path.exists()
    cache.refused(now=born + 3600)
    assert not path.exists()
    cache.refused(now=born + 7200)


RUN_TOKEN = "run-token-s3cret-0123456789"
GH_TOKEN = "ghs_s3cretGitHubToken0123456789"


class FakeQueue:
    """The dispatcher's board: what list_claimable returns, and the claims and releases."""

    def __init__(self, items=(), last_claims=(), running=(), fail=False, refuse=None, release_fails=False, refuse_status=False):
        self.listing = {"expired": [], "items": list(items), "last_claims": list(last_claims), "running": list(running), "paused": None}
        self.fail, self.entered, self.refuse, self.release_fails = fail, 0, refuse, release_fails
        self.claims, self.releases = [], []
        # The statuses `report_status` was sent (homelab#4121), and whether the board refuses them.
        self.statuses, self.refuse_status = [], refuse_status

    async def __aenter__(self):
        if self.fail:
            raise RuntimeError("401 Unauthorized")
        self.entered += 1
        return self

    async def __aexit__(self, *exc):
        return None

    async def list_claimable(self):
        return self.listing

    async def claim(self, item_id, run_id, cap_minutes, seat, seat_type, input_hash):
        self.claims.append({"item": item_id, "run": run_id, "cap": cap_minutes, "seat": seat, "seat_type": seat_type, "hash": input_hash})
        return self.refuse or Claimed(run_id, Secret(RUN_TOKEN))

    async def release(self, item_id, reason):
        if self.release_fails:
            raise RuntimeError("the board is down")
        self.releases.append((item_id, reason))
        return {"status": "released"}

    async def report_status(self, status):
        self.statuses.append(status)
        if self.refuse_status:
            raise RuntimeError("1 validation error for report_status")
        return {"status": "stored"}


class FakeRunner:
    def __init__(self, fail=None, finish_status=0, lost=()):
        self.runs, self.fail, self.finished, self.finish_status = [], fail, [], finish_status
        self.pending = True
        # The items whose claim release_lost gives back, and the claims it was shown.
        self.lost, self.looked = set(lost), []
        # The token call and the time renew_tokens was given, once a pass.
        self.renewed = []

    async def release_lost(self, board, running, now):
        self.looked.append((list(running), now))
        return [claim for claim in running if claim["item"] not in self.lost]

    async def start(self, run):
        if self.fail:
            raise RuntimeError(self.fail)
        self.runs.append(run)
        # Its setup was over when the start returned, as a unit's always is.
        return True

    def has_runs(self):
        return self.pending

    async def renew_tokens(self, mint, now):
        self.renewed.append((mint, now))

    async def finish(self, board):
        # The board's claims as finish saw them: before or after this tick's claim.
        self.finished.append(len(board.claims))
        return self.finish_status


def fake_mint(requests, fail=False):
    """GitHub's answer to the token call, narrowed as asked."""

    def mint(request):
        requests.append(request)
        if fail:
            raise RuntimeError("gh-app-token narrow failed: token request failed")
        return {
            "token": GH_TOKEN,
            "expires_at": "2026-11-24T13:00:00Z",
            "permissions": {**request["permissions"], "metadata": "read"},
            "repositories": [{"full_name": f"sometimeskind/{name}"} for name in request["repositories"]],
        }

    return mint


def queued_assess(number=101):
    return {
        "id": "ass00001",
        "kind": "assess",
        "urgent": False,
        "open": True,
        "held_by": None,
        "subject": f"issue {HOMELAB}#{number}",
        "fields": {"kind": "assess", "issue": {"repo": HOMELAB, "number": number}},
    }


def dispatched(board, queue, tmp_path, *, gates=None, starter=None, mode="dry-run", **changes):
    cfg = config("write", dispatcher_mode=mode, **changes)
    return asyncio.run(
        tick(cfg, FakeGitHub(ISSUES), board, NOW, tmp_path / "seen.json", dispatcher_board=queue, gates=gates, starter=starter)
    )


def dispatch_lines(out, event="dispatch"):
    return [line for line in out.splitlines() if line.startswith(f"event={event} ")]


def test_the_dispatcher_is_off_unless_the_config_says_so(tmp_path, capsys):
    queue = FakeQueue([queued_assess()])
    status = asyncio.run(
        tick(config("write"), FakeGitHub(ISSUES), FakeBoard(), NOW, tmp_path / "seen.json", dispatcher_board=queue)
    )
    assert status == 0 and queue.entered == 0 and "event=dispatch" not in capsys.readouterr().out


def test_a_dry_run_logs_one_line_with_the_item_and_the_hash_the_reconciler_computed(tmp_path, capsys):
    status = dispatched(FakeBoard(), FakeQueue([queued_assess()]), tmp_path)
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("event=dispatch")]
    assert status == 0 and len(lines) == 1
    current = issue_hash(ISSUES[0], "parked")[:12]
    assert "mode=dry-run" in lines[0] and "does=would-start item=ass00001 stage=assess" in lines[0]
    assert f"hash={current}" in lines[0] and "cap_minutes=40" in lines[0]
    assert "seat=lisbon seat_type=normal" in lines[0]


def test_the_dispatcher_passes_over_a_health_item_of_the_day_before(tmp_path, capsys):
    # homelab#4674: one a run gave back in this tick, after the reconciler's read of the board.
    stages = {**STAGES, "health": Stage("health", 30, (Seat("geneva", "normal"),))}
    queue = FakeQueue([daily_item("health", (NOW - timedelta(days=1)).date().isoformat(), item_id="hea00001")])
    assert dispatched(FakeBoard(), queue, tmp_path, stages=stages, switched_on=frozenset(stages)) == 0
    (line,) = dispatch_lines(capsys.readouterr().out)
    assert "does=none gate=empty" in line and "skipped=hea00001:past-day" in line


def test_a_dry_run_logs_the_boards_pause(tmp_path, capsys):
    queue = FakeQueue([queued_assess()])
    queue.listing["paused"] = {"since": "2026-01-01T00:00:00+00:00", "by": "human:operator", "reason": "moving the press"}
    status = dispatched(FakeBoard(), queue, tmp_path)
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("event=dispatch")]
    assert status == 0 and len(lines) == 1
    assert "does=none gate=paused item=ass00001" in lines[0] and "paused=yes" in lines[0]
    # The reason is the operator's text and stays on the board.
    assert "press" not in lines[0]


def test_a_board_that_lifted_its_pause_is_not_paused(tmp_path, capsys):
    queue = FakeQueue([queued_assess()])
    queue.listing["paused"] = None
    dispatched(FakeBoard(), queue, tmp_path)
    assert "does=would-start item=ass00001" in capsys.readouterr().out


def test_a_dry_run_logs_the_gate_that_stops_the_start(tmp_path, capsys):
    from factory.orchestrator.dispatcher import Gates

    dispatched(FakeBoard(), FakeQueue([queued_assess()]), tmp_path, gates=Gates(usage_backoff=True))
    assert "does=none gate=usage-backoff item=ass00001" in capsys.readouterr().out


def test_nothing_is_decided_after_a_reconciler_pass_with_errors(tmp_path, capsys):
    queue = FakeQueue([queued_assess()])
    status = dispatched(FakeBoard(refuse={101}), queue, tmp_path)
    assert status == 1 and queue.entered == 0
    assert "event=dispatch mode=dry-run does=none gate=reconciler-failed" in capsys.readouterr().out


def test_a_board_that_refuses_the_dispatcher_fails_the_tick_after_the_reconcilers_writes(tmp_path, capsys):
    board = FakeBoard()
    status = dispatched(board, FakeQueue(fail=True), tmp_path)
    out = capsys.readouterr().out
    assert status == 1 and board.heartbeats == 1 and [w[0]["issue"]["number"] for w in board.writes] == [101]
    assert "event=error" in out and "dispatcher: 401" in out and "event=dispatch" not in out


def test_every_pass_renews_the_live_runs_tokens_first_with_the_starter_s_token_call(tmp_path):
    # homelab#3482: before the board is opened, so a board that refuses is not in its way.
    runner, mint = FakeRunner(), fake_mint([])
    starter = Starter(runner, tmp_path / "starts.json", mint)
    assert dispatched(FakeBoard(), FakeQueue(fail=True), tmp_path, starter=starter) == 1
    assert runner.renewed == [(mint, NOW)] and runner.finished == []


def test_a_renewal_that_raises_is_said_and_the_pass_goes_on(tmp_path, capsys):
    class Raising(FakeRunner):
        async def renew_tokens(self, mint, now):
            raise OSError("the records can't be read")

    runner = Raising()
    starter = Starter(runner, tmp_path / "starts.json", fake_mint([]))
    assert dispatched(FakeBoard(), FakeQueue([queued_assess()]), tmp_path, starter=starter) == 0
    out = capsys.readouterr().out
    assert "token renewal: OSError: the records can't be read" in out and runner.finished == [0]
    assert len(dispatch_lines(out)) == 1


def test_a_dry_run_claims_nothing(tmp_path):
    queue, runner = FakeQueue([queued_assess()]), FakeRunner()
    starter = Starter(runner, tmp_path / "starts.json", fake_mint([]))
    assert dispatched(FakeBoard(), queue, tmp_path, starter=starter) == 0
    assert queue.claims == [] and runner.runs == [] and not (tmp_path / "starts.json").exists()


def test_a_dry_run_with_no_stage_switched_on_names_the_item_and_seat_and_claims_nothing(tmp_path, capsys):
    queue = FakeQueue([queued_assess()])
    starter = Starter(FakeRunner(), tmp_path / "starts.json", fake_mint([]))
    assert dispatched(FakeBoard(), queue, tmp_path, switched_on=frozenset()) == 0
    (line,) = dispatch_lines(capsys.readouterr().out)
    assert "does=none gate=stage-off item=ass00001" in line and "seat=lisbon" in line and "off=1" in line
    # Nor does the run mode claim anything while the stage is off.
    assert dispatched(FakeBoard(), queue, tmp_path, starter=starter, mode="run", switched_on=frozenset()) == 0
    assert queue.claims == []


def test_the_seat_a_running_claim_sits_in_stops_the_dry_run(tmp_path, capsys):
    claim = {"run": "r1", "item": "held0001", "stage": "work", "seat": "oslo", "seat_type": "normal", "urgent": False}
    dispatched(FakeBoard(), FakeQueue([queued_assess()], running=[claim]), tmp_path)
    (line,) = dispatch_lines(capsys.readouterr().out)
    assert "running=1 does=none gate=seat item=ass00001" in line


def test_a_claim_whose_run_never_started_is_given_back_before_the_decision(tmp_path, capsys):
    # #3424: a tick killed between the claim and the start held pilot's one normal seat.
    claim = {"run": "work-20261124T115500Z-abc123", "item": "held0001", "stage": "work", "seat": "oslo", "seat_type": "normal", "urgent": False}
    runner = FakeRunner(lost={"held0001"})
    queue = FakeQueue([queued_assess()], running=[claim])
    assert dispatched(FakeBoard(), queue, tmp_path, starter=Starter(runner, tmp_path / "starts.json", fake_mint([]))) == 0
    assert runner.looked == [([claim], NOW)] and queue.listing["running"] == [claim]
    (line,) = dispatch_lines(capsys.readouterr().out)
    assert "running=0 does=would-start item=ass00001" in line


def test_a_board_without_running_claims_fails_the_dispatcher(tmp_path, capsys):
    queue = FakeQueue([queued_assess()])
    del queue.listing["running"]
    assert dispatched(FakeBoard(), queue, tmp_path) == 1
    out = capsys.readouterr().out
    assert "dispatcher: list_claimable sent no running claims" in out and "event=dispatch" not in out


# --- the run mode: claim, mint, hand over (a fake runner; runner.py has its own tests) ---


def run_mode(tmp_path, queue, *, runner=None, requests=None, mint_fails=False, **changes):
    runner = runner or FakeRunner()
    starter = Starter(runner, tmp_path / "state" / "starts.json", fake_mint([] if requests is None else requests, mint_fails))
    status = dispatched(FakeBoard(), queue, tmp_path, starter=starter, mode="run", **changes)
    return status, runner


def test_a_start_claims_from_the_seat_mints_the_token_and_hands_both_to_the_runner(tmp_path, capsys):
    queue, requests = FakeQueue([queued_assess()]), []
    status, runner = run_mode(tmp_path, queue, requests=requests)
    assert status == 0
    (claim,) = queue.claims
    assert (claim["item"], claim["cap"], claim["seat"], claim["seat_type"]) == ("ass00001", 40, "lisbon", "normal")
    assert claim["hash"] == issue_hash(ISSUES[0], "parked") and claim["run"].startswith("assess-20261124T120000Z-")
    # assess reaches every configured repo, issues write and the rest read.
    assert requests == [{
        "repositories": ["homelab", "music-pipeline"],
        "permissions": {"issues": "write", "contents": "read", "pull_requests": "read", "actions": "read"},
    }]
    (run,) = runner.runs
    assert (run.item["id"], run.run_id, run.seat, run.cap_minutes) == ("ass00001", claim["run"], Seat("lisbon", "normal"), 40)
    assert run.run_token.reveal() == RUN_TOKEN and run.github_token.token.reveal() == GH_TOKEN
    assert run.github_token.repositories == ("sometimeskind/homelab", "sometimeskind/music-pipeline")
    assert queue.releases == []
    out = capsys.readouterr().out
    (line,) = dispatch_lines(out)
    assert "mode=run queue=1 running=0 does=start item=ass00001" in line and "seat=lisbon" in line
    assert f"event=start run={claim['run']} item=ass00001 outcome=started seat=lisbon" in out


def test_a_bumps_deploy_check_starts_with_the_earlier_bumps_whose_check_is_open(tmp_path):
    # #3413: the tick's own read decides which bumps the run names beside its own.
    def landed(number, hours_ago):
        at = NOW - timedelta(hours=hours_ago)
        return pr(number, state="merged", author="app/renovate", merged_at=at, closed_at=at, merge_sha=f"{number:040d}")

    def check(number):
        return pr_item("deploy-check", number, item_id=f"dc{number:06d}", merge_sha=f"{number:040d}", issues=[])

    queued = {**check(12), "urgent": False}
    queue, runner = FakeQueue([queued]), FakeRunner()
    starter = Starter(runner, tmp_path / "state" / "starts.json", fake_mint([]))
    github = FakeGitHub(ISSUES, [landed(11, 9), landed(12, 1)])
    cfg = config("write", dispatcher_mode="run")
    board = FakeBoard(pipeline=[check(11), check(12)])
    assert asyncio.run(tick(cfg, github, board, NOW, tmp_path / "seen.json", dispatcher_board=queue, starter=starter)) == 0
    (run,) = runner.runs
    assert run.item["id"] == "dc000012"
    assert run.alongside == ({"repo": HOMELAB, "number": 11, "merge_sha": f"{11:040d}"},)


def hand_applied_start(tmp_path, *, refuse=()):
    """A tick that starts the deploy check of a hand-applied change, whose apply item was marked
    Done after the tick read the board. Returns the status, the runner and the queue."""
    check = pr_item("deploy-check", 12, item_id="dc000012", merge_sha="c" * 40, issues=[], hand_applied=["hetzner"])
    apply = {
        "id": "tfa00001", "kind": "terraform-apply", "key": "apply:homelab:12:hetzner", "open": True, "subject": None,
        "fields": {"kind": "terraform-apply", "module": "hetzner", "pr": {"repo": HOMELAB, "number": 12}},
    }
    closed = {**apply, "open": False, "resolution": "done", "closed_at": (NOW - timedelta(seconds=20)).isoformat()}
    queue, runner = FakeQueue([{**check, "urgent": False}]), FakeRunner()
    starter = Starter(runner, tmp_path / "state" / "starts.json", fake_mint([]))
    board = FakeBoard(pipeline=[apply, check], items={"tfa00001": closed}, refuse=refuse)
    cfg = config("write", dispatcher_mode="run")
    status = asyncio.run(tick(cfg, FakeGitHub(ISSUES), board, NOW, tmp_path / "seen.json", dispatcher_board=queue, starter=starter))
    return status, runner, queue


def test_a_deploy_check_starts_with_the_time_of_the_done_it_waited_on(tmp_path):
    # homelab#4833: the part that Done made live is dated from it.
    status, runner, _ = hand_applied_start(tmp_path)
    (run,) = runner.runs
    assert status == 0 and run.item["id"] == "dc000012"
    assert run.operator_done == ({"part": "hetzner", "done_at": (NOW - timedelta(seconds=20)).isoformat()},)


def test_a_deploy_check_whose_done_can_t_be_read_is_released(tmp_path, capsys):
    status, runner, queue = hand_applied_start(tmp_path, refuse={"tfa00001"})
    assert status == 1 and runner.runs == [] and queue.releases == [("dc000012", "start-failed")]
    assert "outcome=operator-done-failed" in capsys.readouterr().out


def test_a_review_after_an_answered_decision_starts_with_the_decision(tmp_path, capsys):
    # #3746: the reconciler wrote the review in an earlier pass; the start reads the decision
    # again with the reconciler's get_item and hands it to the runner.
    queued = {**pr_item("review", item_id="rev00008"), "urgent": False}
    queue, runner = FakeQueue([queued]), FakeRunner()
    starter = Starter(runner, tmp_path / "state" / "starts.json", fake_mint([]))
    board = FakeBoard(pipeline=[escalated_review(), queued], items={"dec00001": ANSWERED})
    cfg = config("write", dispatcher_mode="run")
    status = asyncio.run(tick(cfg, FakeGitHub([], [pr()]), board, NOW, tmp_path / "seen.json", dispatcher_board=queue, starter=starter))
    assert status == 0 and board.item_reads == ["dec00001"]
    (run,) = runner.runs
    assert run.item["id"] == "rev00008" and run.decision == {"id": "dec00001", "resolution": "answered", "result": {"option": "As built"}}


def test_a_start_whose_decision_can_t_be_read_is_released(tmp_path, capsys):
    queued = {**pr_item("review", item_id="rev00008"), "urgent": False}
    queue, runner = FakeQueue([queued]), FakeRunner()
    starter = Starter(runner, tmp_path / "state" / "starts.json", fake_mint([]))
    board = FakeBoard(pipeline=[escalated_review(), queued])
    cfg = config("write", dispatcher_mode="run")
    status = asyncio.run(tick(cfg, FakeGitHub([], [pr()]), board, NOW, tmp_path / "seen.json", dispatcher_board=queue, starter=starter))
    assert status == 1 and runner.runs == [] and queue.releases == [("rev00008", "start-failed")]
    assert "outcome=decision-failed" in capsys.readouterr().out


def test_any_other_start_reads_no_decision(tmp_path):
    queue, runner = FakeQueue([queued_assess()]), FakeRunner()
    starter = Starter(runner, tmp_path / "state" / "starts.json", fake_mint([]))
    board = FakeBoard()
    assert dispatched(board, queue, tmp_path, starter=starter, mode="run") == 0
    (run,) = runner.runs
    assert run.decision is None and board.item_reads == []


# --- the usage windows: a reading before every real start (#3240) ---


def windows(five_hour, seven_day=0.1, at=None):
    return usage.Reading(five_hour, seven_day, None, at or NOW)


def probing(tmp_path, queue, answer, *, gates=None, stored=None, **changes):
    """A run-mode tick whose probe answers `answer`. Returns the status, the runner and how
    often the probe was asked."""
    path, asked = tmp_path / "state" / "usage.json", []
    if stored is not None:
        usage.store(path, stored)

    def probe(now):
        asked.append(now)
        return answer

    runner = FakeRunner()
    starter = Starter(runner, tmp_path / "state" / "starts.json", fake_mint([]), usage_path=path, usage_probe=probe)
    status = dispatched(FakeBoard(), queue, tmp_path, starter=starter, mode="run", gates=gates, **changes)
    return status, runner, asked


def test_a_start_is_probed_first_and_the_run_carries_the_reading(tmp_path, capsys):
    status, runner, asked = probing(tmp_path, FakeQueue([queued_assess()]), windows(0.31, 0.2))
    (run,) = runner.runs
    assert status == 0 and asked == [NOW] and run.usage == windows(0.31, 0.2)
    assert usage.load(tmp_path / "state" / "usage.json") == windows(0.31, 0.2)
    assert "does=start" in dispatch_lines(capsys.readouterr().out)[0]


def test_a_window_half_used_claims_nothing_and_the_line_says_what_it_read(tmp_path, capsys):
    queue = FakeQueue([queued_assess()])
    status, runner, asked = probing(tmp_path, queue, windows(0.5, 0.2))
    (line,) = dispatch_lines(capsys.readouterr().out)
    assert status == 0 and runner.runs == [] and queue.claims == [] and len(asked) == 1
    assert "does=none gate=usage-share item=ass00001" in line and "w5=50 w7=20" in line


def test_an_urgent_item_past_the_share_starts_and_the_line_says_what_it_passed(tmp_path, capsys):
    # #3453: under urgent_five_hour_share an urgent item starts, and its line names the gate
    # it passed and the points it passed at.
    queue = FakeQueue([{**queued_assess(), "urgent": True}])
    status, runner, asked = probing(tmp_path, queue, windows(0.6, 0.2))
    (line,) = dispatch_lines(capsys.readouterr().out)
    (run,) = runner.runs
    assert status == 0 and run.seat == Seat("vienna", "urgent") and len(asked) == 1
    assert "does=start" in line and "passed=usage-share" in line and "w5=60 w7=20" in line


def test_a_probe_with_no_answer_claims_nothing(tmp_path, capsys):
    queue = FakeQueue([queued_assess()])
    status, runner, _ = probing(tmp_path, queue, None)
    (line,) = dispatch_lines(capsys.readouterr().out)
    assert status == 0 and runner.runs == [] and queue.claims == []
    assert "gate=usage-share" in line and "usage=unknown" in line


def test_a_closed_gate_is_not_probed_again_while_its_reading_is_fresh(tmp_path, capsys):
    stored = windows(0.8)
    _, runner, asked = probing(tmp_path, FakeQueue([queued_assess()]), windows(0.1), gates=Gates(usage=stored), stored=stored)
    assert asked == [] and runner.runs == []
    assert "gate=usage-share" in dispatch_lines(capsys.readouterr().out)[0]


def test_a_stored_reading_under_the_share_is_never_the_start_s(tmp_path):
    # However young: the tick's own probe (asked once a tick, usage.once) is what a start rests on.
    stored = windows(0.2, at=NOW - timedelta(seconds=20))
    _, runner, asked = probing(tmp_path, FakeQueue([queued_assess()]), windows(0.9), stored=stored)
    assert asked == [NOW] and runner.runs == []


def test_a_closed_gate_leaves_a_run_that_is_going_alone(tmp_path, capsys):
    # The gate holds starts only: the tick still collects what ended, and stops nothing.
    claim = {"run": "r1", "item": "held0001", "stage": "review", "seat": "oslo", "seat_type": "normal", "urgent": False}
    stored, queue = windows(0.8), FakeQueue([queued_assess()], running=[claim])
    status, runner, _ = probing(tmp_path, queue, windows(0.8), gates=Gates(usage=stored), stored=stored)
    assert status == 0 and runner.finished == [0] and runner.runs == [] and queue.claims == [] and queue.releases == []
    assert "running=1 does=none gate=usage-share" in dispatch_lines(capsys.readouterr().out)[0]


def test_an_older_stored_reading_under_the_share_is_probed_again_before_a_start(tmp_path):
    # The operator's sessions move the window too: ten minutes old is not this tick's.
    stored = windows(0.2, at=NOW - timedelta(minutes=5))
    _, runner, asked = probing(tmp_path, FakeQueue([queued_assess()]), windows(0.6), gates=Gates(usage=stored), stored=stored)
    assert len(asked) == 1 and runner.runs == []


def test_an_unreadable_stored_reading_claims_nothing(tmp_path, capsys):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "usage.json").write_text("{")
    queue = FakeQueue([queued_assess()])
    _, runner, asked = probing(tmp_path, queue, windows(0.1))
    assert asked == [] and runner.runs == [] and queue.claims == []
    assert "gate=usage-share" in dispatch_lines(capsys.readouterr().out)[0]


def test_a_reading_that_can_t_be_stored_still_starts_logs_the_dispatch_and_merges(tmp_path, capsys, monkeypatch):
    def refuse(path, reading):
        raise PermissionError("usage.json: read-only")

    monkeypatch.setattr(usage, "store", refuse)
    path, merged = tmp_path / "state" / "usage.json", []
    runner = FakeRunner()
    starter = Starter(runner, tmp_path / "state" / "starts.json", fake_mint([]), usage_path=path, usage_probe=lambda now: windows(0.31))

    async def merges(paused, through):
        merged.append(paused)
        return 0

    cfg = config("write", dispatcher_mode="run")
    hashes = {(issue.repo, issue.number): issue_hash(issue, cfg.parked_label) for issue in ISSUES}
    status = asyncio.run(
        dispatch(cfg, FakeQueue([queued_assess()]), hashes, Gates(), reconciled=True, now=NOW, starter=starter, merges=merges)
    )
    out = capsys.readouterr().out
    (run,) = runner.runs
    assert status == 0 and run.usage == windows(0.31) and merged == [False]
    assert "does=start" in dispatch_lines(out)[0]
    assert "usage.json not written" in out


def test_a_dry_run_and_a_closed_gate_ask_for_no_probe(tmp_path):
    path, asked = tmp_path / "state" / "usage.json", []
    starter = Starter(FakeRunner(), tmp_path / "state" / "starts.json", fake_mint([]), usage_path=path, usage_probe=asked.append)
    dispatched(FakeBoard(), FakeQueue([queued_assess()]), tmp_path, starter=starter)
    dispatched(FakeBoard(), FakeQueue([queued_assess()]), tmp_path, starter=starter, mode="run", gates=Gates(usage_backoff=True))
    assert asked == []


def test_a_start_is_counted_for_the_start_limit(tmp_path):
    run_mode(tmp_path, FakeQueue([queued_assess()]))
    assert json.loads((tmp_path / "state" / "starts.json").read_text()) == [NOW.isoformat()]


def test_a_deploy_check_starts_past_the_shared_limit_and_is_counted_in_its_own_file(tmp_path):
    # #3414: deploy checks have their own hourly limit, counted apart from starts.json.
    queued = {**pr_item("deploy-check", 12, item_id="dc000012", merge_sha="c" * 40, issues=[]), "urgent": False}
    status, runner = run_mode(tmp_path, FakeQueue([queued]), gates=Gates(starts_last_hour=12))
    assert status == 0 and [run.item["id"] for run in runner.runs] == ["dc000012"]
    assert json.loads((tmp_path / "state" / "deploy-check-starts.json").read_text()) == [NOW.isoformat()]
    assert not (tmp_path / "state" / "starts.json").exists()


def test_no_token_reaches_the_log_or_a_repr(tmp_path, capsys):
    status, runner = run_mode(tmp_path, FakeQueue([queued_assess()]))
    out = capsys.readouterr().out
    assert status == 0 and RUN_TOKEN not in out and GH_TOKEN not in out
    shown = repr(runner.runs[0])
    assert RUN_TOKEN not in shown and GH_TOKEN not in shown and "Secret(***)" in shown


def test_an_assess_item_on_a_pr_is_claimed_without_a_hash(tmp_path):
    queue = FakeQueue([pr_assess_item(202, item_id="ass00002")])
    status, runner = run_mode(tmp_path, queue)
    assert status == 0 and queue.claims[0]["hash"] is None
    assert (queue.claims[0]["seat"], queue.claims[0]["seat_type"]) == ("vienna", "urgent")
    assert runner.runs[0].item["id"] == "ass00002"


@pytest.mark.parametrize("why", ["seat-taken", "paused", "not-claimable", "closed", "stale"])
def test_a_refused_claim_starts_nothing_and_counts_no_start(tmp_path, capsys, why):
    queue = FakeQueue([queued_assess()], refuse=NotClaimed(why, "the board's message"))
    status, runner = run_mode(tmp_path, queue)
    assert status == 0 and runner.runs == [] and queue.releases == []
    assert not (tmp_path / "state" / "starts.json").exists()
    assert f"item=ass00001 outcome={why}" in capsys.readouterr().out


def test_a_failed_mint_releases_the_claim(tmp_path, capsys):
    queue = FakeQueue([queued_assess()])
    status, runner = run_mode(tmp_path, queue, mint_fails=True)
    assert status == 1 and runner.runs == [] and queue.releases == [("ass00001", "start-failed")]
    out = capsys.readouterr().out
    assert "outcome=mint-failed released=yes" in out and "gh-app-token narrow failed" in out


def test_a_runner_that_fails_releases_the_claim_and_its_error_shows_no_token(tmp_path, capsys):
    queue = FakeQueue([queued_assess()])
    runner = FakeRunner(fail=f"systemd-run refused: Environment=GH_TOKEN={GH_TOKEN} BOARD={RUN_TOKEN}")
    status, _ = run_mode(tmp_path, queue, runner=runner)
    assert status == 1 and queue.releases == [("ass00001", "start-failed")]
    out = capsys.readouterr().out
    assert "outcome=start-failed released=yes" in out and "systemd-run refused" in out
    assert GH_TOKEN not in out and RUN_TOKEN not in out


def test_a_release_that_fails_is_logged_and_the_claim_left_to_run_out(tmp_path, capsys):
    queue = FakeQueue([queued_assess()], release_fails=True)
    status, _ = run_mode(tmp_path, queue, mint_fails=True)
    out = capsys.readouterr().out
    assert status == 1 and "outcome=mint-failed released=no" in out and "the board is down" in out


def test_a_start_that_cannot_be_counted_is_released(tmp_path, capsys):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "starts.json").write_text("not json")
    queue = FakeQueue([queued_assess()])
    # The gate reads the file as unreadable and stops the start before any claim.
    from factory.orchestrator.dispatcher import read_gates

    gates = read_gates(config(), tmp_path / "state", tmp_path, NOW, tmp_path / "missing")
    starter = Starter(FakeRunner(), tmp_path / "state" / "starts.json", fake_mint([]))
    dispatched(FakeBoard(), queue, tmp_path, starter=starter, mode="run", gates=gates)
    assert queue.claims == [] and "gate=start-limit" in capsys.readouterr().out
    # Past the gate (the file broke after it was read), the claim is released.
    status = dispatched(FakeBoard(), queue, tmp_path, starter=starter, mode="run")
    assert status == 1 and queue.releases == [("ass00001", "start-failed")]
    assert "outcome=record-failed" in capsys.readouterr().out


CONTINUATION = {
    "id": "wrk00001", "kind": "work", "urgent": False, "open": True, "held_by": None, "subject": f"pr {MUSIC}#12",
    "fields": {"kind": "work", "repo": MUSIC, "number": 12, "head_sha": HEAD, "cause": "conflict"},
}


def test_a_work_run_gets_a_token_for_its_one_repo(tmp_path):
    work = CONTINUATION
    requests = []
    status, runner = run_mode(tmp_path, FakeQueue([work]), requests=requests)
    assert status == 0 and requests[0]["repositories"] == ["music-pipeline"]
    assert requests[0]["permissions"] == {"contents": "write", "pull_requests": "write", "actions": "read"}
    assert runner.runs[0].cap_minutes == 180 and runner.runs[0].seat == Seat("oslo", "normal")


def test_a_work_run_on_another_repo_s_issue_gets_a_second_token_that_only_reads_it(tmp_path):
    # homelab#4306: the item changes music-pipeline, its issue is in homelab.
    work = {
        "id": "wrk00002", "kind": "work", "urgent": False, "open": True, "held_by": None, "subject": f"issue {HOMELAB}#101",
        "fields": {"kind": "work", "issue": {"repo": HOMELAB, "number": 101}, "repo": MUSIC, "files": [], "evidence": []},
    }
    reading = dataclasses.replace(STAGES["work"], token=dataclasses.replace(STAGES["work"].token, reads="issue-repo"))
    requests = []
    status, runner = run_mode(tmp_path, FakeQueue([work]), requests=requests, stages={**STAGES, "work": reading})
    assert status == 0
    assert [request["repositories"] for request in requests] == [["music-pipeline"], ["homelab"]]
    assert requests[1]["permissions"] == {"contents": "read"}
    (run,) = runner.runs
    assert run.github_token.repositories == (MUSIC,) and run.read_token.repositories == (HOMELAB,)
    # Without the setting, and for an item in its issue's own repo, the one token as before.
    requests.clear()
    status, runner = run_mode(tmp_path, FakeQueue([work]), requests=requests)
    assert status == 0 and len(requests) == 1 and runner.runs[0].read_token is None


# --- homelab#4154: an item whose start keeps failing backs off ---


def ticked(tmp_path, queue, runner, now):
    """A run-mode tick at `now`, with the gates read from the state directory as `_main`
    reads them. Returns the status."""
    state = tmp_path / "state"
    gates = read_gates(config(), state, tmp_path, now, tmp_path / "missing")
    starter = Starter(runner, state / "starts.json", fake_mint([]))
    cfg = config("write", dispatcher_mode="run")
    return asyncio.run(
        tick(cfg, FakeGitHub(ISSUES), FakeBoard(), now, tmp_path / "seen.json", dispatcher_board=queue, gates=gates, starter=starter)
    )


def test_an_item_whose_start_failed_three_times_in_a_row_backs_off_while_the_one_behind_it_starts(tmp_path, capsys):
    queue = FakeQueue([queued_assess(), CONTINUATION])
    failing = FakeRunner(fail="systemd-run refused")
    for minutes in range(3):
        assert ticked(tmp_path, queue, failing, NOW + timedelta(minutes=minutes)) == 1
    assert [claim["item"] for claim in queue.claims] == ["ass00001"] * 3
    capsys.readouterr()
    runner = FakeRunner()
    assert ticked(tmp_path, queue, runner, NOW + timedelta(minutes=3)) == 0
    (line,) = dispatch_lines(capsys.readouterr().out)
    assert "does=start item=wrk00001" in line and "skipped=ass00001:start-backoff" in line
    assert [run.item["id"] for run in runner.runs] == ["wrk00001"]
    # Its hour after the third failure is over: it is decided on again.
    runner = FakeRunner()
    assert ticked(tmp_path, queue, runner, NOW + timedelta(hours=1, minutes=2)) == 0
    assert [run.item["id"] for run in runner.runs] == ["ass00001"]


def test_a_start_that_succeeds_resets_the_count_of_failed_starts(tmp_path):
    queue = FakeQueue([queued_assess(), CONTINUATION])
    failing = FakeRunner(fail="systemd-run refused")
    ticked(tmp_path, queue, failing, NOW)
    ticked(tmp_path, queue, failing, NOW + timedelta(minutes=1))
    started = FakeRunner()
    assert ticked(tmp_path, queue, started, NOW + timedelta(minutes=2)) == 0
    assert [run.item["id"] for run in started.runs] == ["ass00001"]
    ticked(tmp_path, queue, failing, NOW + timedelta(minutes=3))
    ticked(tmp_path, queue, failing, NOW + timedelta(minutes=4))
    # Four failures, but two in a row since the start that succeeded: no back-off.
    runner = FakeRunner()
    assert ticked(tmp_path, queue, runner, NOW + timedelta(minutes=5)) == 0
    assert [run.item["id"] for run in runner.runs] == ["ass00001"]


def test_the_run_mode_without_a_runner_claims_nothing(tmp_path, capsys):
    queue = FakeQueue([queued_assess()])
    assert dispatched(FakeBoard(), queue, tmp_path, mode="run") == 1
    assert queue.claims == [] and "run mode with no runner" in capsys.readouterr().out


def test_the_run_mode_with_no_stage_switched_on_starts_nothing(tmp_path, capsys):
    # Trunk's factory.toml: switched_on = [].
    queue = FakeQueue([queued_assess()])
    status, runner = run_mode(tmp_path, queue, switched_on=frozenset())
    assert status == 0 and queue.claims == [] and runner.runs == [] and queue.releases == []
    assert "gate=stage-off" in capsys.readouterr().out and not (tmp_path / "state" / "starts.json").exists()


def test_finished_runs_are_submitted_before_the_decision(tmp_path):
    queue = FakeQueue([queued_assess()])
    status, runner = run_mode(tmp_path, queue)
    assert status == 0 and runner.finished == [0] and len(queue.claims) == 1


def test_finished_runs_are_submitted_in_a_dry_run_and_after_a_failed_reconciler_pass(tmp_path, capsys):
    runner = FakeRunner()
    starter = Starter(runner, tmp_path / "starts.json", fake_mint([]))
    assert dispatched(FakeBoard(), FakeQueue([queued_assess()]), tmp_path, starter=starter) == 0
    queue = FakeQueue([queued_assess()])
    assert dispatched(FakeBoard(refuse={101}), queue, tmp_path, starter=starter) == 1
    assert runner.finished == [0, 0] and queue.claims == []
    assert "gate=reconciler-failed" in capsys.readouterr().out
    # With no run in flight a failed pass opens no dispatcher connection, as before.
    runner.pending, quiet = False, FakeQueue([queued_assess()])
    assert dispatched(FakeBoard(refuse={101}), quiet, tmp_path, starter=starter) == 1
    assert quiet.entered == 0 and runner.finished == [0, 0]


def test_a_run_that_could_not_be_finished_fails_the_tick_but_not_the_start(tmp_path):
    queue = FakeQueue([queued_assess()])
    status, runner = run_mode(tmp_path, queue, runner=FakeRunner(finish_status=1))
    assert status == 1 and len(runner.runs) == 1


class LimitedRunner(FakeRunner):
    """A runner whose finish collects a run that ended on the usage limit: it writes the flag."""

    def __init__(self, flag):
        super().__init__()
        self.flag = flag

    async def finish(self, board):
        self.flag.parent.mkdir(parents=True, exist_ok=True)
        self.flag.write_text('{"item_id": "ass00009"}')
        return await super().finish(board)


def test_a_usage_limit_collected_in_the_tick_holds_that_tick_s_start(tmp_path, capsys):
    from factory.orchestrator import dispatcher as dispatcher_module

    runner = LimitedRunner(tmp_path / "state" / dispatcher_module.USAGE_LIMIT_FLAG)
    queue = FakeQueue([queued_assess()])
    status, _ = run_mode(tmp_path, queue, runner=runner)
    assert status == 0 and queue.claims == [] and runner.runs == []
    assert "gate=usage-backoff" in capsys.readouterr().out


class SpendingRunner(FakeRunner):
    """A runner whose finish collects a run that brings the factory's own points to `own`."""

    def __init__(self, ledger, own):
        super().__init__()
        self.ledger, self.own = ledger, own

    async def finish(self, board):
        usage.store_own(self.ledger, self.own)
        return await super().finish(board)


def test_the_factory_s_own_points_collected_in_the_tick_hold_that_tick_s_start(tmp_path, capsys):
    # #3753: the gates were read before the collect; the ledger is read again after it, and
    # the line says the own points per window.
    own = usage.Own(usage.Spent(55, NOW + timedelta(hours=1)), usage.Spent(20, NOW + timedelta(days=2)))
    runner = SpendingRunner(tmp_path / "state" / usage.OWN_FILE, own)
    queue = FakeQueue([queued_assess()])
    status, _ = run_mode(tmp_path, queue, runner=runner)
    (line,) = dispatch_lines(capsys.readouterr().out)
    assert status == 0 and queue.claims == [] and runner.runs == []
    assert "does=none gate=own-share item=ass00001" in line and "own_w5=55 own_w7=20" in line


def test_an_urgent_item_starts_past_the_factory_s_own_five_hour_share(tmp_path, capsys):
    own = usage.Own(usage.Spent(70, NOW + timedelta(hours=1)), usage.Spent(20, NOW + timedelta(days=2)))
    queue = FakeQueue([{**queued_assess(), "urgent": True}])
    status, runner = run_mode(tmp_path, queue, runner=SpendingRunner(tmp_path / "state" / usage.OWN_FILE, own))
    (run,) = runner.runs
    assert status == 0 and run.seat == Seat("vienna", "urgent")


def test_a_ledger_that_can_t_be_read_after_the_collect_holds_the_start(tmp_path, capsys):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / usage.OWN_FILE).write_text("{")
    queue = FakeQueue([queued_assess()])
    status, runner = run_mode(tmp_path, queue)
    assert status == 0 and queue.claims == [] and runner.runs == []
    assert "gate=own-share" in capsys.readouterr().out


# --- homelab#4281: a fresh reading lowers the factory's own ledger after an early usage reset ---

OWN_FIVE_HOUR_RESETS = NOW + timedelta(hours=1)
OWN_WEEK_RESETS = NOW + timedelta(days=2)


def own_ledger(tmp_path, seven_day):
    """A ledger with 4 points of the 5-hour window and `seven_day` of the week. Returns its path."""
    path = tmp_path / "state" / usage.OWN_FILE
    usage.store_own(path, usage.Own(usage.Spent(4, OWN_FIVE_HOUR_RESETS), usage.Spent(seven_day, OWN_WEEK_RESETS)))
    return path


def account(five_hour, seven_day):
    """A reading in the ledger's windows: their end times did not move."""
    return usage.Reading(five_hour, seven_day, OWN_FIVE_HOUR_RESETS, NOW, OWN_WEEK_RESETS)


def test_a_fresh_reading_opens_the_gate_a_stale_ledger_closed(tmp_path, capsys):
    path = own_ledger(tmp_path, 75)
    status, runner, asked = probing(tmp_path, FakeQueue([queued_assess()]), account(0.02, 0.13))
    assert status == 0 and asked == [NOW] and [run.usage for run in runner.runs] == [account(0.02, 0.13)]
    assert "does=start" in dispatch_lines(capsys.readouterr().out)[0]
    assert usage.load_own(path) == usage.Own(usage.Spent(2, OWN_FIVE_HOUR_RESETS), usage.Spent(13, OWN_WEEK_RESETS))


def test_after_an_early_reset_the_started_run_s_points_count_from_the_reading(tmp_path):
    path = own_ledger(tmp_path, 66)
    _, runner, _ = probing(tmp_path, FakeQueue([queued_assess()]), account(0.0, 0.0))
    (run,) = runner.runs
    assert usage.load_own(path).at(NOW) == (0, 0)
    # The account moves on by more than the run's own points before it starts and ends.
    end = dataclasses.replace(account(0.05, 0.03), at=NOW + timedelta(minutes=20))
    assert usage.spend(usage.load_own(path), run.usage, end).at(end.at) == (5, 3)


def test_a_failed_probe_leaves_the_ledger_and_its_gate_as_they_were(tmp_path, capsys):
    path = own_ledger(tmp_path, 75)
    before = path.read_bytes()
    queue = FakeQueue([queued_assess()])
    status, runner, asked = probing(tmp_path, queue, None)
    (line,) = dispatch_lines(capsys.readouterr().out)
    assert status == 0 and asked == [NOW] and runner.runs == [] and queue.claims == []
    assert "gate=own-share" in line and "own_w5=4 own_w7=75" in line and path.read_bytes() == before


def test_a_reading_above_the_ledger_leaves_it_and_the_gate_closed(tmp_path, capsys):
    path = own_ledger(tmp_path, 75)
    before = path.read_bytes()
    _, runner, asked = probing(tmp_path, FakeQueue([queued_assess()]), account(0.1, 0.8))
    assert asked == [NOW] and runner.runs == [] and path.read_bytes() == before
    assert "gate=own-share" in dispatch_lines(capsys.readouterr().out)[0]
    assert usage.load(tmp_path / "state" / "usage.json") == account(0.1, 0.8)


def test_a_start_held_by_the_own_share_is_probed_at_the_usual_interval_only(tmp_path, capsys):
    own_ledger(tmp_path, 75)
    stored = account(0.1, 0.8)
    _, runner, asked = probing(tmp_path, FakeQueue([queued_assess()]), account(0.0, 0.0), gates=Gates(usage=stored), stored=stored)
    assert asked == [] and runner.runs == []
    assert "gate=own-share" in dispatch_lines(capsys.readouterr().out)[0]


def test_an_unreadable_ledger_stays_closed_and_is_not_probed_for(tmp_path, capsys):
    path = own_ledger(tmp_path, 75)
    path.write_text("{")
    _, runner, asked = probing(tmp_path, FakeQueue([queued_assess()]), account(0.0, 0.0))
    assert asked == [] and runner.runs == [] and path.read_text() == "{"
    assert "gate=own-share" in dispatch_lines(capsys.readouterr().out)[0]


def test_a_lowered_ledger_that_can_t_be_stored_is_still_this_tick_s(tmp_path, capsys, monkeypatch):
    own_ledger(tmp_path, 75)

    def refuse(path, own):
        raise PermissionError("read-only")

    monkeypatch.setattr(usage, "store_own", refuse)
    status, runner, _ = probing(tmp_path, FakeQueue([queued_assess()]), account(0.0, 0.0))
    assert status == 0 and len(runner.runs) == 1
    assert "own-usage.json not written" in capsys.readouterr().out


def test_a_back_off_flag_that_can_t_be_read_after_the_collect_holds_the_start(tmp_path, capsys, monkeypatch):
    from factory.orchestrator import dispatcher as dispatcher_module

    def unreadable(path, now, backoff):
        raise dispatcher_module.Unreadable

    monkeypatch.setattr(dispatcher_module, "backing_off", unreadable)
    queue = FakeQueue([queued_assess()])
    status, runner = run_mode(tmp_path, queue)
    assert status == 0 and queue.claims == [] and runner.runs == []
    assert "unreadable=usage-backoff" in capsys.readouterr().out


# --- the tick's status on the board (homelab#4121) ---

# factory-board's `TickStatus` (kinds.py, factory-board#40), which the tests can't import: CI
# runs them without the board's package. Every model there forbids unknown fields.
STATE_NAME = re.compile(r"[a-z][a-z0-9-]{0,39}")
TOOL_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,99}")
SEAT_FIELDS = {"seat", "run", "turns", "tool_calls", "last_event_age_seconds"}


def _number(value, high):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and 0 <= value <= high


def _aware(text):
    return datetime.fromisoformat(text).tzinfo is not None


def fits_tick_status(status):
    """Whether `status` is what the board's `TickStatus` takes: its fields and no other, each
    of its type, within its bounds and patterns. It must also survive the trip as JSON."""
    assert json.loads(json.dumps(status)) == status
    assert {"at", "decision"} <= set(status) <= {"at", "usage", "decision", "seats"} and _aware(status["at"])
    decision = status["decision"]
    assert {"action"} <= set(decision) <= {"action", "gate", "item"} and STATE_NAME.fullmatch(decision["action"])
    assert decision.get("gate") is None or STATE_NAME.fullmatch(decision["gate"])
    assert decision.get("item") is None or re.fullmatch(r"[a-z0-9]{8}", decision["item"])
    for window in (status.get("usage") or {}).values():
        assert set(window) <= {"points", "resets_at"} and _number(window["points"], 1000)
        assert window.get("resets_at") is None or _aware(window["resets_at"])
    assert set(status.get("usage") or {}) <= {"w5", "w7"}
    seats = status.get("seats") or []
    assert len(seats) <= 30 and len({entry["seat"] for entry in seats}) == len(seats)
    for entry in seats:
        assert {"seat", "run", "turns"} <= set(entry) <= SEAT_FIELDS
        assert re.fullmatch(r"[a-z]+(-[a-z]+)*", entry["seat"]) and type(entry["turns"]) is int and 0 <= entry["turns"] <= 1_000_000
        assert len(entry.get("tool_calls", {})) <= 50
        assert all(TOOL_NAME.fullmatch(name) and type(n) is int and 0 <= n <= 1_000_000 for name, n in entry.get("tool_calls", {}).items())
        assert entry.get("last_event_age_seconds") is None or _number(entry["last_event_age_seconds"], 7 * 86400)
    return True


GOING = "work-20261124T115000Z-abc123"
# A work run going in the urgent seat: the normal seat is free for the queued assess item.
GOING_CLAIM = {"run": GOING, "item": "wrk00001", "stage": "work", "seat": "lima", "seat_type": "urgent", "urgent": True}
# What `factory-run progress <run>` prints: a seat's counts as JSON.
PROGRESS = {"turns": 7, "tool_calls": {"Bash": 4, "mcp__grafana__grafana_execute": 1}, "last_event_age_seconds": 12.5}
FIVE_HOUR_RESETS = NOW + timedelta(hours=3)
WEEK_RESETS = NOW + timedelta(days=4)


def progress_of(answers, asked):
    """A stub of the wrapper's `progress` verb: each run's answer, as bytes, JSON, or raised."""

    def progress(run_id):
        asked.append(run_id)
        answer = answers[run_id]
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, bytes) else json.dumps(answer).encode()

    return progress


def status_run(tmp_path, queue, progress, *, reading=None, mode="run", **changes):
    """A tick whose probe reads `reading` and whose runner's runs answer `progress`."""
    runner = FakeRunner()
    starter = Starter(
        runner,
        tmp_path / "state" / "starts.json",
        fake_mint([]),
        usage_path=tmp_path / "state" / "usage.json",
        usage_probe=lambda now: reading,
        progress=progress,
    )
    return dispatched(FakeBoard(), queue, tmp_path, starter=starter, mode=mode, **changes), runner


def test_a_pass_sends_one_status_with_its_time_reading_decision_and_a_seat_from_progress(tmp_path, capsys):
    reading = usage.Reading(0.31, 0.2, FIVE_HOUR_RESETS, NOW, WEEK_RESETS)
    asked = []
    # Anything else the verb prints is not sent: the board refuses an unknown field.
    progress = progress_of({GOING: {**PROGRESS, "seat": "elsewhere", "pid": 4242}}, asked)
    queue = FakeQueue([queued_assess()], running=[GOING_CLAIM])
    status, runner = status_run(tmp_path, queue, progress, reading=reading)
    out = capsys.readouterr().out
    assert status == 0 and len(runner.runs) == 1 and asked == [GOING]
    assert queue.statuses == [{
        "at": NOW.isoformat(),
        "decision": {"action": "start", "item": "ass00001"},
        "usage": {
            "w5": {"points": 31, "resets_at": FIVE_HOUR_RESETS.isoformat()},
            "w7": {"points": 20, "resets_at": WEEK_RESETS.isoformat()},
        },
        "seats": [{"seat": "lima", "run": GOING, **PROGRESS}],
    }]
    assert fits_tick_status(queue.statuses[0])
    assert "event=error" not in out and "does=start" in dispatch_lines(out)[0]


def test_a_dry_run_sends_the_gate_that_held_it_and_the_item_it_names(tmp_path, capsys):
    queue = FakeQueue([queued_assess()])
    assert dispatched(FakeBoard(), queue, tmp_path, gates=Gates(usage_backoff=True)) == 0
    # No reading and no runner to ask: no usage and no seats.
    assert queue.statuses == [{"at": NOW.isoformat(), "decision": {"action": "none", "gate": "usage-backoff", "item": "ass00001"}}]
    assert fits_tick_status(queue.statuses[0])


def test_a_dry_run_start_is_sent_as_the_line_says_it(tmp_path):
    queue = FakeQueue([queued_assess()])
    status, _ = status_run(tmp_path, queue, progress_of({}, []), mode="dry-run")
    assert status == 0 and queue.statuses[0]["decision"] == {"action": "would-start", "item": "ass00001"}
    assert queue.statuses[0]["seats"] == [] and fits_tick_status(queue.statuses[0])


def test_an_empty_queue_sends_its_gate_and_no_item(tmp_path):
    queue = FakeQueue()
    assert dispatched(FakeBoard(), queue, tmp_path) == 0
    (sent,) = queue.statuses
    assert sent["decision"] == {"action": "none", "gate": "empty"} and fits_tick_status(sent)


def test_a_pass_after_a_failed_reconciler_pass_sends_that_gate(tmp_path, capsys):
    # The board is opened for the runs that may have ended; nothing is decided on the queue.
    queue = FakeQueue([queued_assess()])
    starter = Starter(FakeRunner(), tmp_path / "starts.json", fake_mint([]))
    assert dispatched(FakeBoard(refuse={101}), queue, tmp_path, starter=starter) == 1
    assert queue.statuses == [{"at": NOW.isoformat(), "decision": {"action": "none", "gate": "reconciler-failed"}}]
    assert "event=dispatch mode=dry-run does=none gate=reconciler-failed" in capsys.readouterr().out


def test_only_the_runs_of_this_runner_s_stages_are_asked_and_a_seat_is_listed_once(tmp_path):
    health = {"run": "health-20261124T115000Z-abc123", "item": "hlt00001", "stage": "health", "seat": "rome", "seat_type": "normal"}
    other = {"run": "r1", "item": "held0002", "stage": "work", "seat": "oslo", "seat_type": "normal"}
    twice = {**GOING_CLAIM, "run": "work-20261124T115500Z-def456"}
    asked = []
    queue = FakeQueue([queued_assess()], running=[health, other, GOING_CLAIM, twice])
    status_run(tmp_path, queue, progress_of({GOING: PROGRESS}, asked), mode="dry-run")
    assert asked == [GOING] and [entry["seat"] for entry in queue.statuses[0]["seats"]] == ["lima"]


def test_a_failed_progress_call_drops_its_seat_and_leaves_the_dispatch_as_it_was(tmp_path, capsys):
    from factory.orchestrator.runner import RunnerError

    reading = usage.Reading(0.31, 0.2, FIVE_HOUR_RESETS, NOW, WEEK_RESETS)
    progress = progress_of({GOING: RunnerError("factory-run progress failed (2): no such run")}, [])
    queue = FakeQueue([queued_assess()], running=[GOING_CLAIM])
    status, runner = status_run(tmp_path, queue, progress, reading=reading)
    out = capsys.readouterr().out
    assert status == 0 and len(runner.runs) == 1 and len(queue.claims) == 1
    assert "event=start" in out and "outcome=started" in out
    (sent,) = queue.statuses
    assert sent["seats"] == [] and sent["decision"] == {"action": "start", "item": "ass00001"} and fits_tick_status(sent)
    errors = [line for line in out.splitlines() if line.startswith("event=error ")]
    assert len(errors) == 1 and f"progress {GOING}" in errors[0] and "no such run" in errors[0]


@pytest.mark.parametrize(
    "answer",
    [
        b"not json",
        [],
        {"tool_calls": {}},
        {"turns": True},
        {"turns": -1},
        {"turns": 2_000_000},
        {"turns": 3, "tool_calls": {"Bash tool": 1}},
        {"turns": 3, "tool_calls": {"Bash": 1.5}},
        {"turns": 3, "tool_calls": {f"T{n}": 1 for n in range(51)}},
        {"turns": 3, "last_event_age_seconds": -1},
        {"turns": 3, "last_event_age_seconds": 8 * 86400},
        {"turns": 3, "last_event_age_seconds": "12"},
    ],
)
def test_a_progress_answer_outside_the_boards_rules_drops_its_seat(tmp_path, capsys, answer):
    queue = FakeQueue([queued_assess()], running=[GOING_CLAIM])
    status, _ = status_run(tmp_path, queue, progress_of({GOING: answer}, []), mode="dry-run")
    errors = [line for line in capsys.readouterr().out.splitlines() if line.startswith("event=error ")]
    assert status == 0 and queue.statuses[0]["seats"] == [] and len(errors) == 1
    assert fits_tick_status(queue.statuses[0])


def test_a_seat_with_turns_only_is_sent_with_no_tool_calls(tmp_path):
    queue = FakeQueue([queued_assess()], running=[GOING_CLAIM])
    status_run(tmp_path, queue, progress_of({GOING: {"turns": 0}}, []), mode="dry-run")
    assert queue.statuses[0]["seats"] == [{"seat": "lima", "run": GOING, "turns": 0, "tool_calls": {}}]


def test_a_refused_status_leaves_the_pass_the_start_and_the_merges_as_they_were(tmp_path, capsys):
    reading = usage.Reading(0.31, 0.2, FIVE_HOUR_RESETS, NOW, WEEK_RESETS)
    queue = FakeQueue([queued_assess()], running=[GOING_CLAIM], refuse_status=True)
    status, runner = status_run(tmp_path, queue, progress_of({GOING: PROGRESS}, []), reading=reading)
    out = capsys.readouterr().out
    assert status == 0 and len(runner.runs) == 1 and len(queue.statuses) == 1
    (line,) = dispatch_lines(out)
    assert "does=start item=ass00001" in line and "outcome=started" in out
    errors = [line for line in out.splitlines() if line.startswith("event=error ")]
    assert len(errors) == 1 and "report_status" in errors[0]


def test_a_refused_status_leaves_the_merges_to_run(tmp_path):
    merged = []

    async def merges(paused, through):
        merged.append(paused)
        return 0

    cfg = config("write", dispatcher_mode="run")
    queue = FakeQueue([queued_assess()], refuse_status=True)
    starter = Starter(FakeRunner(), tmp_path / "state" / "starts.json", fake_mint([]))
    status = asyncio.run(dispatch(cfg, queue, {}, Gates(), reconciled=True, now=NOW, starter=starter, merges=merges))
    assert merged == [False] and len(queue.statuses) == 1 and status == 0


# --- the open issues' states, sent to the board (homelab#4338) ---

OPENED = NOW - timedelta(days=3)
TIP = "1" * 40


def opened(number, **kw):
    return issue(number, created_at=OPENED, **kw)


def fits_reported_issue(entry):
    """factory-board's `ReportedIssue` (its kinds.py): every field within the board's bounds."""

    def line(text, high):
        refused = any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in text)
        return isinstance(text, str) and 1 <= len(text) <= high and text == text.strip() and not refused

    labels = entry["labels"]
    return (
        set(entry) - {"parent", "outside_sub_issues"} == {"repo", "number", "title", "created_at", "state", "reason", "labels"}
        and 0 <= entry.get("outside_sub_issues", 0) <= 100
        and line(entry["title"], 256)
        and line(entry["reason"], 200)
        and len(labels) <= 20
        and len(set(labels)) == len(labels)
        and all(line(label, 50) for label in labels)
        and datetime.fromisoformat(entry["created_at"]).tzinfo is not None
    )


def report_of(board):
    """The one report the pass sent: its repos, and its entries by issue number."""
    ((repos, entries),) = board.issue_reports
    assert all(fits_reported_issue(entry) for entry in entries)
    return repos, {entry["number"]: entry for entry in entries}


def test_a_writing_pass_sends_one_report_with_an_entry_per_open_issue(tmp_path, capsys):
    issues = [
        opened(101, labels=["bug"], parent=f"{HOMELAB}#103"),
        opened(102, labels=["parked"], parent=f"{MUSIC}#7"),
        opened(103),
        opened(104, is_open=False, closed_at=NOW - timedelta(hours=1)),
    ]
    held = {
        "id": "oper0001", "assignee": "operator", "kind": "decision", "held_by": "human:tom", "open": True,
        "fields": {"kind": "decision", "ticket": {"repo": HOMELAB, "number": 103}},
    }
    board = FakeBoard(operator=[held])
    status, _ = run("write", board, tmp_path, issues=issues)
    assert status == 0 and board.heartbeats == 1 and "event=error" not in capsys.readouterr().out
    # The satellite's issues are not read, so its snapshot is not this report's to replace.
    assert board.issue_reports == [([HOMELAB], [
        {"repo": HOMELAB, "number": 101, "title": "issue 101", "created_at": OPENED.isoformat(), "state": "queue",
         "reason": "no item, and nothing claims it", "labels": ["bug"], "parent": 103},
        {"repo": HOMELAB, "number": 102, "title": "issue 102", "created_at": OPENED.isoformat(), "state": "parked",
         "reason": "label parked", "labels": ["parked"]},
        {"repo": HOMELAB, "number": 103, "title": "issue 103", "created_at": OPENED.isoformat(), "state": "operator",
         "reason": "1 open item(s) on the board", "labels": []},
    ])]


def test_a_pass_counts_a_parent_s_open_sub_issues_in_a_repo_whose_issues_are_not_read(tmp_path):
    # homelab#4810: the satellite is in the config, but its issues are not in the report.
    board = FakeBoard()
    run("write", board, tmp_path, issues=[opened(101, sub_issues=[f"{HOMELAB}#102", f"{MUSIC}#7"]), opened(102)])
    _, entries = report_of(board)
    assert entries[101]["outside_sub_issues"] == 1 and "outside_sub_issues" not in entries[102]


def test_a_pass_with_no_open_issue_reports_the_repo_with_none(tmp_path):
    board = FakeBoard()
    run("write", board, tmp_path, issues=[])
    assert board.issue_reports == [([HOMELAB], [])]


@pytest.mark.parametrize("mode", ["log-only", "github-only"])
def test_a_pass_that_writes_nothing_sends_no_report(tmp_path, capsys, mode):
    board = FakeBoard()
    status, _ = run(mode, board, tmp_path, issues=[opened(101)])
    assert status == 0 and board.issue_reports == [] and "report_issues" not in capsys.readouterr().out


def test_a_pass_whose_reads_failed_sends_no_report(tmp_path):
    board = FakeBoard()
    with pytest.raises(GitHubError):
        asyncio.run(tick(config("write"), FakeGitHub([opened(101)], fail=True), board, NOW, tmp_path / "seen.json"))
    assert board.issue_reports == []


def test_a_pass_with_a_refused_write_still_reports(tmp_path):
    board = FakeBoard(refuse={101})
    status, _ = run("write", board, tmp_path, issues=[opened(101)])
    assert status == 1 and list(report_of(board)[1]) == [101]


@pytest.mark.parametrize(
    ("closed", "want"),
    [
        ((), ("someone-else", "branch music-pipeline:fix/101-live")),
        ((TIP,), ("queue", "no item, and nothing claims it")),
        # Its closed PRs were not read: the state is a guess, and is left out.
        (None, None),
    ],
    ids=["claim", "leftover", "unread"],
)
def test_a_branch_in_a_repo_other_than_the_issue_repo_claims_the_issue_it_is_named_for(tmp_path, closed, want):
    github = FakeGitHub([opened(101), opened(102, labels=["parked"]), opened(103, is_open=False, closed_at=NOW - timedelta(hours=1))])
    github.branches = {MUSIC: (Branch("fix/101-live", TIP, 101),)}
    github.closed_heads = {} if closed is None else {"fix/101-live": closed}
    board = FakeBoard()
    assert tick_with(github, board, tmp_path) == 0
    # The satellite's branches are settled against the issue repo's open issues.
    assert github.settled == [(MUSIC, {101, 102})]
    _, entries = report_of(board)
    assert (entries[101]["state"], entries[101]["reason"]) == want if want else 101 not in entries
    assert entries[102]["state"] == "parked"


@pytest.mark.parametrize("repo", [HOMELAB, MUSIC])
def test_a_repo_whose_branches_were_not_read_leaves_the_queue_out_of_the_report(tmp_path, repo):
    github = FakeGitHub([opened(101), opened(102, labels=["parked"])])
    github.branches = {repo: None}
    board = FakeBoard()
    assert tick_with(github, board, tmp_path) == 0
    assert list(report_of(board)[1]) == [102]


def test_an_entry_outside_the_board_s_bounds_is_brought_within_them(tmp_path):
    title = " \u200bA made-up\ttitle\u202e with\r\ntwo lines " + "x" * 300
    labels = [f"label-{n:02d}" for n in range(24)] + ["a" * 60, "a\u200b b "]
    blocked = [
        pr(number, head_sha=sha, issues=(101,), verdict="failure", verdict_description="y" * 140)
        for number, sha in ((12, HEAD), (13, "b" * 40))
    ]
    board = FakeBoard()
    run("write", board, tmp_path, issues=[opened(101, title=title, labels=labels), opened(102)], prs=blocked)
    _, entries = report_of(board)
    entry = entries[101]
    assert entry["title"].startswith("A made-up title with two lines xxx") and entry["title"].endswith("x…") and len(entry["title"]) == 256
    assert entry["state"] == "blocked" and entry["reason"].startswith("review blocked homelab#12: yyy") and len(entry["reason"]) == 200
    assert entry["labels"] == ["a b", "a" * 49 + "…", *(f"label-{n:02d}" for n in range(18))]
    # The other issue is in the same report, as it is.
    assert entries[102]["title"] == "issue 102"


def test_a_refused_report_is_one_error_line_and_changes_nothing_else(tmp_path, capsys):
    # The board's message as pydantic writes it: the refused value is quoted under its place.
    refusal = (
        "Error calling tool 'report_issues': 1 validation error for call[report_issues]\n"
        "issues.1.title\n  Value error, not one line [type=value_error, input_value='a private title', input_type=str]"
    )
    board = FakeBoard(refuse_report=refusal)
    status, _ = run("write", board, tmp_path, issues=[opened(101), opened(102, title="a private title")])
    out = capsys.readouterr().out
    assert status == 0 and len(board.issue_reports) == 1 and board.heartbeats == 1
    assert [write[0]["issue"]["number"] for write in board.writes] == [101, 102]
    (line,) = [line for line in out.splitlines() if line.startswith("event=error ")]
    assert "report_issues" in line and "1 validation error" in line and "#102 title" in line
    assert "a private title" not in out and "errors=0 heartbeat=yes" in out


# --- the lift of an incident's pause, asked of the board (homelab#4673) ---

STANDING = {
    "since": NOW.isoformat(), "by": "run:incident-1", "reason": "a made-up reason",
    "incidents": [
        {"incident": "inc00001", "merge": {"repo": HOMELAB, "number": 12}},
        {"incident": "inc00002", "merge": {"repo": MUSIC, "number": 7}},
    ],
}
TAKEN_OVER = {"since": NOW.isoformat(), "by": "process:reconciler", "reason": "tripwire: made up"}


def lifting(answer, tmp_path, capsys, **kw):
    """A writing pass on a board whose lift gives `answer`: its status, the board, the lines
    about the pause or an error, and the pass's whole output."""
    board = FakeBoard()
    board.lift = answer
    status, _ = run("write", board, tmp_path, **kw)
    out = capsys.readouterr().out
    said = [line for line in out.splitlines() if line.startswith(("event=incident-pause ", "event=error "))]
    return status, board, said, out


def test_a_writing_pass_asks_for_the_lift_once_after_its_other_writes(tmp_path):
    # The pass writes an assess item, closes a parked one's, trips the tripwire (a pause and an
    # operator item), reports the issues and records its heartbeat.
    board = FakeBoard(pipeline=[assess_item(102, item_id="park0001", reasons=["new"])])
    status, _ = run("write", board, tmp_path, prs=[pr(verdict="success", checks="failed")])
    assert status == 0 and board.lifts == [board.written()]
    assert all(count > 0 for count in board.written().values())


@pytest.mark.parametrize("mode", ["log-only", "github-only"])
def test_a_pass_that_writes_nothing_does_not_ask_for_the_lift(tmp_path, mode):
    board = FakeBoard()
    status, _ = run(mode, board, tmp_path)
    assert status == 0 and board.lifts == []


def test_a_waiting_lift_logs_each_incident_with_its_failing_checks_every_pass(tmp_path, capsys):
    answer = {
        "status": "waiting", "paused": STANDING,
        "incidents": [
            {"incident": "inc00001", "failing": ["fix-live", "pages-quiet", "closed-resolved"]},
            {"incident": "inc00002", "failing": []},
        ],
    }
    for _ in range(2):
        status, board, said, out = lifting(answer, tmp_path, capsys)
        assert status == 0 and board.operator_writes == [] and board.pauses == []
        assert said == [
            "event=incident-pause does=waiting incident=inc00001 failing=fix-live,pages-quiet,closed-resolved",
            "event=incident-pause does=waiting incident=inc00002 failing=none",
        ]
        assert "a made-up reason" not in out


def test_a_lifted_pause_is_one_line_that_names_its_incidents(tmp_path, capsys):
    status, board, said, _ = lifting({"status": "lifted", "was": STANDING}, tmp_path, capsys)
    assert status == 0 and said == ["event=incident-pause does=lifted incidents=inc00001,inc00002"]
    # The board tells the operator: the reconciler writes no item for it.
    assert board.operator_writes == []


@pytest.mark.parametrize("answer", [{"status": "not-paused"}, {"status": "not-an-incidents", "paused": TAKEN_OVER}], ids=["none", "kept"])
def test_no_incident_s_pause_logs_nothing(tmp_path, capsys, answer):
    status, board, said, _ = lifting(answer, tmp_path, capsys)
    assert status == 0 and len(board.lifts) == 1 and said == []


@pytest.mark.parametrize(
    "answer",
    [RuntimeError("Error calling tool 'lift_incident_pause': refused\nthe second line"), {"status": "made-up"}, {"status": "waiting"}],
    ids=["refused", "unknown", "malformed"],
)
def test_a_failed_lift_is_one_error_line_and_no_error_of_the_pass(tmp_path, capsys, answer):
    status, board, said, out = lifting(answer, tmp_path, capsys)
    assert status == 0 and board.heartbeats == 1 and "errors=0 heartbeat=yes" in out
    (line,) = said
    assert line.startswith("event=error ") and "lift_incident_pause" in line and "the second line" not in out


def test_a_failed_lift_leaves_the_dispatch_to_run(tmp_path, capsys):
    board = FakeBoard()
    board.lift = RuntimeError("the board refused the lift")
    status = dispatched(board, FakeQueue([queued_assess()]), tmp_path)
    (line,) = dispatch_lines(capsys.readouterr().out)
    assert status == 0 and len(board.lifts) == 1 and "does=would-start item=ass00001" in line

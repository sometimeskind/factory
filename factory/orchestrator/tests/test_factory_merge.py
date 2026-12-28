"""The merge script: which open `merge` items become merges, what a refusal leaves behind,
and where the step sits in the tick (after the pause read, never after a failed pass)."""

import asyncio
import dataclasses
import json

import pytest
from helpers_factory import (
    HEAD,
    HOMELAB,
    MERGE,
    MUSIC,
    NEW_HEAD,
    NOW,
    FakeBoard,
    merged,
    merging,
    pr,
    pr_item,
    reviewed_item,
)
from test_factory_tick import CHAINED, DIGEST, ISSUES, ChainGitHub, FakeQueue
from test_factory_tick import FakeGitHub as TickGitHub

from factory.orchestrator import merge
from factory.orchestrator.__main__ import tick
from factory.orchestrator.github import GitHubError
from factory.orchestrator.reconciler import RECONCILER

OWNERS = {HOMELAB: "/kubernetes/apps/ @sometimeskind\n", MUSIC: ""}
REFUSAL = "X Pull request is not mergeable: the base branch policy prohibits the merge."


def passed(number=12, **kw):
    return pr(number, **{"verdict": "success", **kw})


def items_for(number=12, repo=HOMELAB, **kw):
    """What the board holds for a PR the factory may merge: the passed review and the merge item."""
    return [
        reviewed_item("pass", number, item_id=f"rev{number:05d}", repo=repo, **kw),
        pr_item("merge", number, item_id=f"mrg{number:05d}", repo=repo, **kw),
    ]


class FakeMerges:
    """GitHub as the step uses it: each PR's fresh reads in turn (the last one repeats), and
    the merges asked for."""

    def __init__(self, *reads, refuse=None, fail_read=False):
        self.reads = {}
        for found in reads:
            self.reads.setdefault((found.repo, found.number), []).append(found)
        self.refuse, self.fail_read = refuse, fail_read
        self.read_calls, self.merges, self.forgotten = [], [], []

    def pull_request(self, repo, number, issue_repo, reviewed_heads=()):
        self.read_calls.append((repo, number, issue_repo))
        if self.fail_read:
            raise GitHubError("gh: HTTP 502")
        reads = self.reads[(repo, number)]
        return reads.pop(0) if len(reads) > 1 else reads[0]

    def merge(self, repo, number, sha):
        self.merges.append((repo, number, sha))
        if self.refuse:
            raise GitHubError(f"{repo}#{number} merge at {sha[:12]}: {self.refuse}")

    def forget(self, repo):
        self.forgotten.append(repo)


def step(github, items, *, board=None, closing=(), cfg=None, only=None, **changes):
    cfg = cfg or merging(**{"merge_mode": "run", **changes})
    board = board or FakeBoard()
    outcomes, errors = asyncio.run(merge.step(cfg, github, board, list(items), OWNERS, set(closing), only=only))
    return [(outcome.does, outcome.number, outcome.why) for outcome in outcomes], errors, board


# --- the step ---


def test_a_pr_that_still_meets_every_condition_is_merged_at_the_items_head():
    github = FakeMerges(passed())
    done, errors, board = step(github, items_for())
    assert done == [("merged", 12, "")] and errors == []
    assert github.merges == [(HOMELAB, 12, HEAD)]
    # Read now, with the repo whose issues PRs reference; the repo's cached read is dropped.
    assert github.read_calls == [(HOMELAB, 12, HOMELAB)] and github.forgotten == [HOMELAB]
    assert board.operator_writes == [] and board.closes == []


def test_off_reads_nothing_and_merges_nothing():
    github = FakeMerges(passed())
    assert step(github, items_for(), merge_mode="off")[:2] == ([], [])
    assert github.read_calls == [] and github.merges == []


def test_a_dry_run_reads_again_and_says_what_it_would_merge():
    github = FakeMerges(passed())
    done, errors, _ = step(github, items_for(), merge_mode="dry-run")
    assert done == [("would-merge", 12, "")] and errors == []
    assert github.read_calls == [(HOMELAB, 12, HOMELAB)] and github.merges == [] and github.forgotten == []


def test_run_merges_nothing_while_the_reconciler_writes_nothing():
    github = FakeMerges(passed())
    done, _, _ = step(github, items_for(), cfg=merging("log-only", merge_mode="run"))
    assert done == [("would-merge", 12, "")] and github.merges == []


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"head_sha": NEW_HEAD}, "head-moved"),
        ({"is_draft": True}, "not-ready"),
        ({"checks": "failed"}, "checks-failed"),
        ({"checks": "pending"}, "checks-pending"),
        ({"conflicting": True}, "conflict"),
        ({"conflict_unknown": True}, "conflict-unknown"),
        ({"verdict": "failure"}, "no-verdict"),
        ({"verdict": None}, "no-verdict"),
        ({"state": "closed"}, "closed"),
        ({"state": "merged"}, "merged"),
        ({"author": "a-stranger"}, "untrusted-author"),
        ({"files": ("kubernetes/apps/made-up.yaml",)}, "not-approved"),
    ],
)
def test_a_condition_the_fresh_read_does_not_show_stops_the_merge(change, why):
    github = FakeMerges(passed(**change))
    done, errors, board = step(github, items_for())
    assert done == [("skip", 12, why)] and errors == []
    assert github.merges == [] and board.operator_writes == []


def test_the_head_is_the_items_and_never_the_reads():
    # A new head that is green and carries a success of its own is not what the item says.
    github = FakeMerges(passed(head_sha=NEW_HEAD))
    items = [*items_for(), reviewed_item("pass", item_id="rev00002", head_sha=NEW_HEAD)]
    assert step(github, items)[0] == [("skip", 12, "head-moved")] and github.merges == []


def test_a_code_owned_pr_is_merged_with_the_operators_approval_of_the_head():
    github = FakeMerges(passed(files=("kubernetes/apps/made-up.yaml",), approved_by=["sometimeskind"]))
    assert step(github, items_for())[0] == [("merged", 12, "")]


def test_a_success_the_board_has_no_passed_review_for_is_not_merged():
    github = FakeMerges(passed())
    done, _, _ = step(github, [pr_item("merge", item_id="mrg00012")])
    assert done == [("skip", 12, "no-review-record")] and github.merges == []


def test_a_digest_only_dependency_pr_is_merged_on_its_rule_without_a_review():
    github = FakeMerges(passed(author="app/renovate", digest_only=True, files=("kubernetes/made-up/deployment.yaml",)))
    assert step(github, [pr_item("merge", item_id="mrg00012")])[0] == [("merged", 12, "")]


def test_a_dependency_pr_the_fresh_read_shows_is_not_digest_only_is_not_merged():
    github = FakeMerges(passed(author="app/renovate", digest_only=False, files=("kubernetes/made-up/deployment.yaml",)))
    done, _, _ = step(github, [pr_item("merge", item_id="mrg00012")])
    assert done == [("skip", 12, "no-review-record")] and github.merges == []


def test_a_major_the_fresh_read_shows_is_not_merged_without_the_approval():
    github = FakeMerges(passed(author="app/renovate", labels=("update:major",), files=("kubernetes/made-up/deployment.yaml",)))
    done, _, _ = step(github, items_for())
    assert done == [("skip", 12, "not-approved")] and github.merges == []


def test_a_dependency_pr_the_operator_approved_is_merged_without_a_review():
    # #3737: the approval of the head is the record a bot PR merges on.
    approved = passed(
        author="app/renovate", labels=("update:major",), files=("kubernetes/made-up/deployment.yaml",), approved_by=["sometimeskind"]
    )
    github = FakeMerges(approved)
    assert step(github, [pr_item("merge", item_id="mrg00012")])[0] == [("merged", 12, "")]
    assert github.merges == [(HOMELAB, 12, HEAD)]


def test_a_trusted_authors_pr_the_operator_approved_is_merged_over_its_reviews_block():
    # homelab#4152: the approval of the head overrides the review's block on any PR.
    github = FakeMerges(passed(approved_by=["sometimeskind"]))
    items = [reviewed_item("block", item_id="rev00012"), pr_item("merge", item_id="mrg00012")]
    assert step(github, items)[0] == [("merged", 12, "")]
    assert github.merges == [(HOMELAB, 12, HEAD)]
    # The approval dismissed by the fresh read: the block stands.
    github = FakeMerges(passed())
    assert step(github, items)[0] == [("skip", 12, "no-review-record")] and github.merges == []


@pytest.mark.parametrize(
    ("change", "why"),
    [({"approved_by": frozenset()}, "no-review-record"), ({"conflicting": True}, "conflict"), ({"files": ("talos/variables.tf",)}, "dependency-session")],
    ids=["approval-dismissed", "conflict", "session-paths"],
)
def test_a_dependency_pr_the_operator_approved_still_meets_every_other_condition(change, why):
    approved = passed(
        author="app/renovate", labels=("update:patch",), files=("kubernetes/made-up/deployment.yaml",), approved_by=["sometimeskind"]
    )
    cfg = merging(merge_mode="run")
    cfg = dataclasses.replace(cfg, repos=tuple(dataclasses.replace(repo, session_paths=("talos/",)) for repo in cfg.repos))
    github = FakeMerges(dataclasses.replace(approved, **change))
    assert step(github, [pr_item("merge", item_id="mrg00012")], cfg=cfg)[0] == [("skip", 12, why)]
    assert github.merges == []


def test_another_prs_review_does_not_count():
    github = FakeMerges(passed())
    items = [pr_item("merge", item_id="mrg00012"), reviewed_item("pass", 13, item_id="rev00013")]
    assert step(github, items)[0] == [("skip", 12, "no-review-record")]


def test_an_item_the_reconciler_closes_in_this_pass_is_not_tried():
    github = FakeMerges(passed())
    assert step(github, items_for(), closing=["mrg00012"])[0] == [] and github.read_calls == []


def test_a_closed_or_held_merge_item_is_not_a_candidate():
    closed = pr_item("merge", item_id="mrg00001", is_open=False)
    assert merge.candidates([closed, pr_item("review", item_id="rev00001")], set()) == []


def test_an_open_item_of_the_operators_holds_the_merge_unless_this_pass_closes_it():
    approve = pr_item("pr-approve", item_id="apr00001", held_by=RECONCILER)
    github = FakeMerges(passed())
    assert step(github, [*items_for(), approve])[0] == [("skip", 12, "operator-item")]
    assert step(github, [*items_for(), approve], closing=["apr00001"])[0] == [("merged", 12, "")]


def test_at_most_one_merge_a_repo_in_a_tick():
    github = FakeMerges(passed(12), passed(13), passed(7, repo=MUSIC))
    done, _, _ = step(github, [*items_for(12), *items_for(13), *items_for(7, repo=MUSIC)])
    assert done == [("merged", 12, ""), ("merged", 7, "")]
    assert github.merges == [(HOMELAB, 12, HEAD), (MUSIC, 7, HEAD)]


def test_a_pr_the_pause_lets_merge_still_meets_every_condition():
    github = FakeMerges(passed(12), passed(13, files=("kubernetes/apps/made-up.yaml",)))
    done, _, _ = step(github, [*items_for(12), *items_for(13)], only=frozenset({(HOMELAB, 13)}))
    assert done == [("skip", 13, "not-approved")] and github.merges == []


def test_a_skipped_pr_does_not_use_up_its_repos_merge():
    github = FakeMerges(passed(12, is_draft=True), passed(13))
    done, _, _ = step(github, [*items_for(12), *items_for(13)])
    assert done == [("skip", 12, "not-ready"), ("merged", 13, "")]


def test_a_dry_run_lists_every_item():
    github = FakeMerges(passed(12), passed(13))
    done, _, _ = step(github, [*items_for(12), *items_for(13)], merge_mode="dry-run")
    assert done == [("would-merge", 12, ""), ("would-merge", 13, "")]


# --- a refused merge ---


def test_a_refused_merge_becomes_a_pr_merge_item_for_the_operator():
    github = FakeMerges(passed(), refuse=REFUSAL)
    done, errors, board = step(github, items_for())
    assert [(does, number) for does, number, _ in done] == [("refused", 12)] and "base branch policy" in done[0][2]
    # Tried once, read again once, and not an error: the item is the outcome.
    assert errors == [] and github.merges == [(HOMELAB, 12, HEAD)] and len(github.read_calls) == 2
    (item,) = board.operator_writes
    assert {key: item[key] for key in ("kind", "repo", "number", "head_sha")} == {
        "kind": "pr-merge", "repo": HOMELAB, "number": 12, "head_sha": HEAD,
    }
    # The item points at the journal and does not quote GitHub's message.
    assert "journalctl" in item["summary"] and "base branch policy" not in item["summary"]
    assert github.forgotten == []


def test_the_refused_item_names_the_issue_the_prs_other_items_name():
    ticket = {"repo": HOMELAB, "number": 101}
    approve = pr_item("pr-approve", item_id="apr00001", held_by=RECONCILER, is_open=False, ticket=ticket)
    github = FakeMerges(passed(), refuse=REFUSAL)
    _, _, board = step(github, [*items_for(), approve])
    assert board.operator_writes[0]["ticket"] == ticket


def test_a_refusal_uses_up_its_repos_merge_for_the_tick():
    github = FakeMerges(passed(12), passed(13), refuse=REFUSAL)
    done, _, board = step(github, [*items_for(12), *items_for(13)])
    assert [(does, number) for does, number, _ in done] == [("refused", 12)] and len(board.operator_writes) == 1


def test_a_merge_the_command_complained_about_that_happened_counts():
    github = FakeMerges(passed(), merged(), refuse="the branch could not be deleted")
    done, errors, board = step(github, items_for())
    assert done == [("merged", 12, "")] and errors == [] and board.operator_writes == []
    assert github.forgotten == [HOMELAB]


def test_a_refusal_because_the_head_moved_writes_no_item():
    github = FakeMerges(passed(), passed(head_sha=NEW_HEAD, verdict=None), refuse="Head branch was modified")
    done, errors, board = step(github, items_for())
    assert done == [("skip", 12, "head-moved")] and errors == [] and board.operator_writes == []


def test_a_refused_item_the_board_refuses_fails_the_step_so_the_merge_is_tried_again():
    github = FakeMerges(passed(), refuse=REFUSAL)
    done, errors, board = step(github, items_for(), board=FakeBoard(refuse=[12]))
    assert done[0][0] == "refused" and board.operator_writes == []
    assert len(errors) == 1 and "pr-merge item" in errors[0]


def test_a_failed_read_is_an_error_and_merges_nothing():
    github = FakeMerges(passed(), fail_read=True)
    done, errors, board = step(github, items_for())
    assert done[0][:2] == ("error", 12) and "502" in errors[0]
    assert github.merges == [] and board.operator_writes == []


def test_one_failed_item_does_not_stop_the_next_repos():
    class Flaky(FakeMerges):
        def pull_request(self, repo, number, issue_repo, reviewed_heads=()):
            if repo == HOMELAB:
                raise GitHubError("gh: HTTP 502")
            return super().pull_request(repo, number, issue_repo)

    github = Flaky(passed(12), passed(7, repo=MUSIC))
    done, errors, _ = step(github, [*items_for(12), *items_for(7, repo=MUSIC)])
    assert [(does, number) for does, number, _ in done] == [("error", 12), ("merged", 7)] and len(errors) == 1


# --- in the tick ---


class FakeGitHub(TickGitHub, FakeMerges):
    """The tick's reader (the cached read of every repo) and the step's fresh reads."""

    def __init__(self, prs, *fresh, **kw):
        TickGitHub.__init__(self, ISSUES, prs)
        FakeMerges.__init__(self, *(fresh or prs), **kw)

    def forget(self, repo):
        FakeMerges.forget(self, repo)


def ticked(github, board, tmp_path, *, queue=None, mode="run", **changes):
    cfg = merging("write", dispatcher_mode="dry-run", merge_mode=mode, **changes)
    queue = FakeQueue() if queue is None else queue
    return asyncio.run(tick(cfg, github, board, NOW, tmp_path / "seen.json", dispatcher_board=queue))


def merge_lines(out):
    return [line for line in out.splitlines() if line.startswith("event=merge ")]


def test_the_tick_merges_an_open_merge_item_after_the_dispatchers_read(tmp_path, capsys):
    github = FakeGitHub([passed()])
    assert ticked(github, FakeBoard(pipeline=items_for()), tmp_path) == 0
    assert github.merges == [(HOMELAB, 12, HEAD)]
    out = capsys.readouterr().out
    assert merge_lines(out) == [f"event=merge mode=run does=merged pr={HOMELAB}#12 head={HEAD[:12]}"]
    assert out.index("event=dispatch") < out.index("event=merge")


def test_the_item_is_written_in_one_tick_and_merged_in_the_next(tmp_path, capsys):
    # The pass that writes the merge item holds no open one yet.
    github = FakeGitHub([passed()])
    board = FakeBoard(pipeline=[reviewed_item("pass", item_id="rev00012")])
    assert ticked(github, board, tmp_path) == 0
    assert [write[0]["kind"] for write in board.writes] == ["assess", "merge"] and github.merges == []
    assert merge_lines(capsys.readouterr().out) == []


def test_nothing_merges_while_the_factory_is_paused(tmp_path, capsys):
    queue = FakeQueue()
    queue.listing["paused"] = {"since": "2026-01-01T00:00:00+00:00", "by": "process:reconciler", "reason": "tripwire"}
    github = FakeGitHub([passed()])
    assert ticked(github, FakeBoard(pipeline=items_for()), tmp_path, queue=queue) == 0
    assert github.merges == [] and github.read_calls == []
    assert merge_lines(capsys.readouterr().out) == ["event=merge mode=run does=none gate=paused items=1"]


# Under an incident's pause (homelab#4654) the board names the fix's PRs in `let_through`.


def incident_queue(*prs, **kw):
    queue = FakeQueue(**kw)
    queue.listing["paused"] = {"since": "2026-01-01T00:00:00+00:00", "by": "run:incident-1", "reason": "made up"}
    queue.listing["let_through"] = {"items": [], "prs": [{"repo": repo, "number": number} for repo, number in prs]}
    return queue


def test_an_incidents_pause_merges_the_fixs_pr_and_no_other(tmp_path, capsys):
    github = FakeGitHub([passed(12), passed(13)])
    board = FakeBoard(pipeline=[*items_for(12), *items_for(13)])
    assert ticked(github, board, tmp_path, queue=incident_queue((HOMELAB, 13))) == 0
    assert github.merges == [(HOMELAB, 13, HEAD)] and github.read_calls == [(HOMELAB, 13, HOMELAB)]
    assert merge_lines(capsys.readouterr().out) == [
        "event=merge mode=run does=none gate=paused items=1",
        f"event=merge mode=run does=merged pr={HOMELAB}#13 head={HEAD[:12]}",
    ]


def test_an_incidents_pause_with_no_pr_of_the_fix_merges_nothing(tmp_path, capsys):
    github = FakeGitHub([passed()])
    assert ticked(github, FakeBoard(pipeline=items_for()), tmp_path, queue=incident_queue()) == 0
    assert github.merges == [] and github.read_calls == []
    assert merge_lines(capsys.readouterr().out) == ["event=merge mode=run does=none gate=paused items=1"]


class ChainMerges(ChainGitHub, FakeMerges):
    """The tick's reader with the satellite chain's reads, and the step's fresh reads."""

    def __init__(self, prs, **kw):
        ChainGitHub.__init__(self, [], prs, **kw)
        FakeMerges.__init__(self, *prs)

    def forget(self, repo):
        FakeMerges.forget(self, repo)


def digest_only(number):
    """Renovate's open digest-only PR in homelab, green, with the success its rule wrote."""
    return passed(number, author="app/renovate", digest_only=True, files=("kubernetes/made-up/deployment.yaml",))


def carrying(tmp_path, items, queue):
    """One tick over the merged fix, music-pipeline#7, and two digest-only PRs: #30 pins the
    image built from the fix's merge, #29 pins none of ours. Both heads' pins and the image's
    revision were read in an earlier pass and kept."""
    (tmp_path / "chain.json").write_text(json.dumps({
        "pins": {f"{HOMELAB}#29@{HEAD}": [], f"{HOMELAB}#30@{HEAD}": [["music-pipeline", DIGEST]]},
        "revisions": {f"music-pipeline@{DIGEST}": MERGE},
    }))
    github = ChainMerges([merged(7, repo=MUSIC), digest_only(29), digest_only(30)], includes={(MERGE, MERGE): True})
    board = FakeBoard(pipeline=items)
    return ticked(github, board, tmp_path, queue=queue, **CHAINED), github, board


def test_an_incidents_pause_merges_the_digest_only_pr_that_carries_the_fix_and_no_other(tmp_path, capsys):
    # The board can't name #30: no item of a digest-only PR says what it carries before the merge.
    items = [pr_item("merge", 29, item_id="mrg00029"), pr_item("merge", 30, item_id="mrg00030")]
    status, github, _ = carrying(tmp_path, items, incident_queue((MUSIC, 7)))
    assert status == 0 and github.merges == [(HOMELAB, 30, HEAD)]
    assert "event=merge mode=run does=none gate=paused items=1" in merge_lines(capsys.readouterr().out)


def test_an_incidents_pause_of_another_fix_merges_neither_digest_pr(tmp_path):
    items = [pr_item("merge", 29, item_id="mrg00029"), pr_item("merge", 30, item_id="mrg00030")]
    status, github, _ = carrying(tmp_path, items, incident_queue((MUSIC, 8)))
    assert status == 0 and github.merges == []


def merges_written(board):
    return [write[0]["number"] for write in board.writes if write[0]["kind"] == "merge"]


def test_the_tick_reads_an_incidents_pause_before_it_decides_the_merge_lane(tmp_path):
    # #29's open merge item holds the lane, but not against the fix's digest PR under its pause.
    status, _, board = carrying(tmp_path, [pr_item("merge", 29, item_id="mrg00029")], incident_queue((MUSIC, 7)))
    assert status == 0 and merges_written(board) == [30]
    status, _, board = carrying(tmp_path, [pr_item("merge", 29, item_id="mrg00029")], FakeQueue())
    assert status == 0 and merges_written(board) == []


def test_a_pause_that_can_not_be_read_leaves_the_reconcilers_pass_as_it_is(tmp_path, capsys):
    # The dispatcher's own read fails after it, and fails the tick as before.
    status, _, board = carrying(tmp_path, [pr_item("merge", 29, item_id="mrg00029")], incident_queue((MUSIC, 7), fail=True))
    assert status == 1 and merges_written(board) == [] and board.heartbeats == 1
    assert "the pause was not read" in capsys.readouterr().out


def test_a_paused_factory_with_no_merge_item_says_nothing(tmp_path, capsys):
    queue = FakeQueue()
    queue.listing["paused"] = {"since": "2026-01-01T00:00:00+00:00", "by": "human:operator", "reason": "a look"}
    assert ticked(FakeGitHub([pr()]), FakeBoard(), tmp_path, queue=queue) == 0
    assert merge_lines(capsys.readouterr().out) == []


def test_nothing_merges_after_a_failed_reconciler_pass(tmp_path, capsys):
    github = FakeGitHub([passed()])
    board = FakeBoard(pipeline=items_for(), refuse_heartbeat=True)
    assert ticked(github, board, tmp_path) == 1
    assert github.merges == [] and github.read_calls == []
    assert "gate=reconciler-failed" in capsys.readouterr().out


def test_nothing_merges_when_the_dispatchers_board_can_not_be_read(tmp_path):
    github = FakeGitHub([passed()])
    assert ticked(github, FakeBoard(pipeline=items_for()), tmp_path, queue=FakeQueue(fail=True)) == 1
    assert github.merges == [] and github.read_calls == []


def test_the_tick_does_not_merge_what_its_own_pass_supersedes(tmp_path, capsys):
    # The tick's read shows the PR as a draft: the pass supersedes the item, and the step
    # does not read the PR at all.
    github = FakeGitHub([passed(is_draft=True)], passed())
    board = FakeBoard(pipeline=items_for())
    assert ticked(github, board, tmp_path) == 0
    assert ("mrg00012", "not-ready", True) in board.closes and github.read_calls == [] and github.merges == []


def test_the_fresh_read_wins_over_the_ticks_cached_one(tmp_path, capsys):
    # The cached read still shows a PR to merge; read now, its head has moved.
    github = FakeGitHub([passed()], passed(head_sha=NEW_HEAD, verdict=None))
    assert ticked(github, FakeBoard(pipeline=items_for()), tmp_path) == 0
    assert github.merges == []
    assert merge_lines(capsys.readouterr().out) == [f"event=merge mode=run does=skip pr={HOMELAB}#12 head={HEAD[:12]} why=head-moved"]


def test_a_dry_run_says_would_merge_once_while_it_stays_so(tmp_path, capsys):
    for expected in (1, 0):
        github = FakeGitHub([passed()])
        assert ticked(github, FakeBoard(pipeline=items_for()), tmp_path, mode="dry-run") == 0
        assert github.merges == [] and len(github.read_calls) == 1
        lines = merge_lines(capsys.readouterr().out)
        assert len(lines) == expected
    assert "does=would-merge" not in "".join(lines)


def test_a_refusal_in_the_tick_writes_the_item_and_logs_githubs_message(tmp_path, capsys):
    github = FakeGitHub([passed()], refuse=REFUSAL)
    board = FakeBoard(pipeline=items_for())
    assert ticked(github, board, tmp_path) == 0
    assert [item["kind"] for item in board.operator_writes] == ["pr-merge"]
    (line,) = merge_lines(capsys.readouterr().out)
    assert "does=refused" in line and "base branch policy" in line


def test_the_tick_after_a_refusal_supersedes_the_merge_item_and_tries_nothing(tmp_path, capsys):
    refused = pr_item("pr-merge", item_id="prm00012", held_by=RECONCILER)
    github = FakeGitHub([passed()], refuse=REFUSAL)
    board = FakeBoard(pipeline=[*items_for(), refused])
    assert ticked(github, board, tmp_path) == 0
    assert board.closes == [("mrg00012", "refused", True)]
    assert github.merges == [] and github.read_calls == [] and board.operator_writes == []


def test_a_failed_merge_read_fails_the_tick(tmp_path, capsys):
    github = FakeGitHub([passed()], fail_read=True)
    # The tick's own read is the other fake's: only the step's read fails.
    github._fail = False
    assert ticked(github, FakeBoard(pipeline=items_for()), tmp_path) == 1
    out = capsys.readouterr().out
    assert "does=error" in out and "event=error" in out


def test_the_merge_closes_the_item_as_done_in_the_pass_that_sees_it(tmp_path):
    board = FakeBoard(pipeline=[*items_for(), pr_item("deploy-check", item_id="dep00012")])
    github = FakeGitHub([merged()])
    assert ticked(github, board, tmp_path) == 0
    assert board.closes == [("mrg00012", "merged", False)] and github.read_calls == []


def test_off_in_the_tick_leaves_the_items_alone(tmp_path, capsys):
    github = FakeGitHub([passed()])
    cfg_off = dataclasses.replace(merging("write", dispatcher_mode="dry-run"), merge_mode="off")
    status = asyncio.run(tick(cfg_off, github, FakeBoard(pipeline=items_for()), NOW, tmp_path / "seen.json", dispatcher_board=FakeQueue()))
    assert status == 0 and github.read_calls == [] and merge_lines(capsys.readouterr().out) == []

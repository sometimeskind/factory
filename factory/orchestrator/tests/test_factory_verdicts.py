"""The verdict writer rule by rule: which closed review item becomes which commit status, and
how the write asks GitHub first."""

import asyncio
import dataclasses
from datetime import timedelta

import pytest
from helpers_factory import (
    APP,
    HANDOFF,
    HEAD,
    HOMELAB,
    MUSIC,
    NEW_HEAD,
    NOW,
    FakeBoard,
    config,
    merged,
    pr,
    pr_item,
    reviewed_item,
)

from factory.orchestrator import verdicts
from factory.orchestrator.github import GitHubError
from factory.orchestrator.reconciler import Action

CFG = config()


def decided(prs, items):
    return [(a.kind, a.repo, a.number, a.why, a.head, a.item_id, a.item) for a in verdicts.decide(prs, items, CFG)]


class FakeStatuses:
    def __init__(self, there=None, fail_write=(), fail_read=()):
        # A status there is a state, or a state and its description.
        there = {where: (status, "") if isinstance(status, str) else status for where, status in (there or {}).items()}
        self.there, self.fail_write, self.fail_read = there, set(fail_write), set(fail_read)
        self.written, self.forgotten = [], []

    def verdict(self, repo, sha):
        if repo in self.fail_read:
            raise GitHubError("gh: HTTP 502")
        return self.there.get((repo, sha))

    def write_verdict(self, repo, sha, state, description, url=None):
        if repo in self.fail_write:
            raise GitHubError("gh: HTTP 403 Resource not accessible by integration")
        self.written.append((repo, sha, state, description, url))
        self.there[(repo, sha)] = (state, description)

    def forget(self, repo):
        self.forgotten.append(repo)


# --- decide ---


def test_a_pass_on_the_head_is_a_success_with_the_summary_and_the_comments_link():
    (action,) = decided([pr()], [reviewed_item("pass")])
    assert action[:6] == ("verdict", HOMELAB, 12, ("success",), HEAD, "item0001")
    assert action[6] == {
        "description": "The change does what its issue asks.",
        "url": f"https://github.com/{HOMELAB}/pull/12#issuecomment-4242",
    }


def test_a_block_on_the_head_is_a_failure():
    (action,) = decided([pr()], [reviewed_item("block")])
    assert action[3] == ("failure",)


def test_a_head_that_moved_gets_nothing():
    assert decided([pr(head_sha=NEW_HEAD)], [reviewed_item("pass")]) == []


def test_a_merged_or_closed_pr_gets_nothing():
    assert decided([merged(), pr(13, state="closed")], [reviewed_item("pass"), reviewed_item("pass", 13)]) == []


def test_a_verdict_the_read_already_shows_is_not_decided_again():
    assert decided([pr(verdict="success")], [reviewed_item("pass")]) == []
    assert decided([pr(verdict="failure")], [reviewed_item("block")]) == []


def test_another_verdict_on_the_head_is_replaced_by_the_items():
    (action,) = decided([pr(verdict="success")], [reviewed_item("block")])
    assert action[3] == ("failure",)
    (action,) = decided([pr(verdict="pending")], [reviewed_item("pass")])
    assert action[3] == ("success",)


def test_a_review_item_closed_without_a_result_gives_nothing():
    items = [pr_item("review", 13, is_open=False, resolution="superseded")]
    assert decided([pr(13)], items) == []


def test_only_a_review_item_carries_a_verdict():
    item = reviewed_item("pass")
    item["kind"] = "work"
    assert decided([pr()], [item]) == []


def test_another_prs_item_and_another_repos_item_do_not_count():
    assert decided([pr(12)], [reviewed_item("pass", 13)]) == []
    assert decided([pr(12)], [reviewed_item("pass", 12, repo=MUSIC)]) == []


def test_the_review_closed_last_on_a_head_counts():
    older = reviewed_item("pass", item_id="item0001", closed_at=NOW - timedelta(hours=3))
    newer = reviewed_item("block", item_id="item0002", closed_at=NOW - timedelta(hours=1))
    for items in ([older, newer], [newer, older]):
        (action,) = decided([pr()], items)
        assert (action[3], action[5]) == (("failure",), "item0002")


def test_the_description_is_one_line_cut_at_140_characters():
    (action,) = decided([pr()], [reviewed_item("pass", summary="a  line\nbroken " + "x" * 200)])
    assert action[6]["description"].startswith("a line broken xxx") and len(action[6]["description"]) == 140


def test_a_result_without_a_comment_has_no_link():
    (action,) = decided([pr()], [reviewed_item("pass", comment=None)])
    assert action[6]["url"] is None


# --- mechanical verdicts: a success no review run wrote (#3325) ---

DOCS = {"author": HANDOFF, "head_ref": "docs/agent-20261130T141204Z", "files": ("work/3001-backlog-loop.md", "docs/_agent/notes/a-lesson.md")}
INDEX = {"author": "app/sometimeskind-docs-index", "head_ref": "docs-index/trunk", "files": ("docs/README.md", "docs/pilot/README.md")}


def test_the_operators_approval_of_the_head_is_a_success_without_a_review():
    (action,) = decided([pr(approved_by=("sometimeskind",))], [])
    assert action[:6] == ("verdict", HOMELAB, 12, ("success",), HEAD, None)
    assert action[6] == {"description": f"The operator approved {HEAD[:12]}: no review run is needed.", "url": None}


def test_the_approval_overrides_a_block_on_that_head():
    (action,) = decided([pr(approved_by=("sometimeskind",), verdict="failure")], [reviewed_item("block")])
    assert action[3] == ("success",) and action[6]["description"].startswith("The operator approved")


def test_someone_elses_approval_is_no_verdict():
    assert decided([pr(approved_by=(APP,))], []) == []


def test_a_handoff_pr_is_a_success():
    # A handoff has its fresh-context reader in /handoff, so no review run reads it (the
    # operator, 2026-12-03, #3469; it was reviewed from 2026-11-30, #3325).
    (action,) = decided([pr(**DOCS)], [])
    assert action[3] == ("success",)
    assert action[6]["description"] == "Handoff docs only, from agent-docs-pr.sh: no review run is needed."


@pytest.mark.parametrize(
    "change",
    [
        {"files": ("work/3001-backlog-loop.md", "docs/_agent/README.md")},
        {"files": ("work/3001-backlog-loop.md", "docs/pilot/README.md")},
        {"files": ("work/3001-backlog-loop.md", "factory/factory.toml")},
        {"files": ("work/old/3001-backlog-loop.md",)},
        {"files": ("docs/_agent/notes/sub/a-lesson.md",)},
        {"files": ("work/3001-backlog-loop.txt",)},
        {"author": "sometimeskind"},
        {"author": "app/sometimeskind-docs-index"},
        {"author": APP},
        {"head_ref": "docs/agent-x"},
        {"head_ref": "fix/loop-3001"},
        {"head_ref": "docs/agent-20261130T141204Z-2"},
        {"files_complete": False},
        {"files": ()},
        {"from_fork": True},
        {"repo": MUSIC},
        {"files_moved": True},
    ],
    ids=[
        "agent-readme", "domain-doc", "code", "nested-work", "nested-note", "not-markdown", "operator", "docs-index-app", "pilot-app",
        "branch-name", "factory-branch", "branch-suffix", "files-cut", "no-files", "fork", "satellite", "renamed",
    ],
)
def test_a_handoff_pr_that_breaks_one_condition_is_no_verdict(change):
    assert decided([pr(**(DOCS | change))], []) == []


def test_the_docs_index_pr_is_a_success():
    (action,) = decided([pr(**INDEX)], [])
    assert action[3] == ("success",)
    assert action[6]["description"] == "Generated docs only, from the Docs index workflow: no review run is needed."


@pytest.mark.parametrize(
    "change",
    [
        {"files": ("docs/README.md", ".claude/rules/docs-pilot.md")},
        {"files": ("docs/README.md", "docs/pilot/diagram.png")},
        {"author": APP},
        {"head_ref": "docs-index/other"},
        {"files_complete": False},
        {"files": ()},
        {"from_fork": True},
        {"repo": MUSIC},
        {"files_moved": True},
    ],
    ids=["rule-file", "not-markdown", "author", "branch", "files-cut", "no-files", "fork", "satellite", "renamed"],
)
def test_a_docs_index_pr_that_breaks_one_condition_is_no_verdict(change):
    assert decided([pr(**(INDEX | change))], []) == []


def test_a_mechanical_success_the_read_already_shows_is_not_decided_again():
    assert decided([pr(approved_by=("sometimeskind",), verdict="success")], []) == []
    assert decided([pr(**INDEX, verdict="success")], []) == []
    assert decided([pr(**DIGESTS, verdict="success")], []) == []


# --- digest-only dependency PRs (#3001) ---

DIGESTS = {"author": "app/renovate", "head_ref": "renovate/image-digests", "files": ("kubernetes/mail/bridge.yaml",), "digest_only": True}


@pytest.mark.parametrize(("author", "repo"), [("app/renovate", HOMELAB), ("app/dependabot", MUSIC)])
def test_a_digest_only_dependency_pr_is_a_success(author, repo):
    (action,) = decided([pr(**(DIGESTS | {"author": author, "repo": repo}))], [])
    assert action[:6] == ("verdict", repo, 12, ("success",), HEAD, None)
    assert action[6] == {"description": f"Image digests only, from {author[4:]}: no review run is needed.", "url": None}


@pytest.mark.parametrize(
    "change",
    [
        {"digest_only": False},
        {"author": APP},
        {"author": "sometimeskind"},
        {"from_fork": True},
        {"files_complete": False},
        {"files": ()},
        {"files_moved": True},
    ],
    ids=["not-digest-only", "pilot-app", "operator", "fork", "files-cut", "no-files", "renamed"],
)
def test_a_digest_pr_that_breaks_one_condition_is_no_verdict(change):
    assert decided([pr(**(DIGESTS | change))], []) == []


def test_a_review_that_closed_on_a_digest_prs_head_counts_over_the_rule():
    (action,) = decided([pr(**DIGESTS)], [reviewed_item("block")])
    assert action[3] == ("failure",)


def test_a_digest_only_success_does_not_trip():
    assert verdicts.decide_tripwire([pr(**DIGESTS, verdict="success")], [], CFG) == []


def test_a_success_on_a_dependency_pr_that_is_not_digest_only_trips():
    assert [a.kind for a in verdicts.decide_tripwire([pr(**(DIGESTS | {"digest_only": False}), verdict="success")], [], CFG)] == ["tripwire"]


# --- before a verdict: a review queued, running or cancelled (#3324) ---


def superseding(why, item_id="item0001", number=12):
    """The PR side's close of a review item in this pass, as pull_requests.decide writes it."""
    return Action("supersede", HOMELAB, number, (why,), item_id=item_id, subject="pr", head=HEAD)


def before(prs, items, closing=()):
    return [(a.why, a.head, a.item_id, a.item) for a in verdicts.decide(prs, items, CFG, closing)]


def test_a_queued_review_is_pending_review_queued():
    assert before([pr()], [pr_item("review")]) == [(("pending", "queued"), HEAD, None, {"description": "review queued", "url": None})]


def test_a_claimed_review_is_pending_review_running():
    (found,) = before([pr()], [pr_item("review", held_by="run:review-20261130T150000Z-aaaaaa")])
    assert found[0] == ("pending", "running") and found[3]["description"] == "review running"


def test_a_queued_review_the_read_already_shows_is_not_decided_again():
    assert before([pr(verdict="pending", verdict_description="review queued")], [pr_item("review")]) == []


def test_a_claim_changes_the_description_of_a_pending_verdict():
    held = pr_item("review", held_by="run:review-20261130T150000Z-aaaaaa")
    (found,) = before([pr(verdict="pending", verdict_description="review queued")], [held])
    assert found[3]["description"] == "review running"
    assert before([pr(verdict="pending", verdict_description="review running")], [held]) == []


def test_a_queued_review_is_written_once():
    github = FakeStatuses()
    for _ in range(2):
        # The read is the cache's both times: the commit itself says the status is there.
        verdicts.apply(verdicts.decide([pr()], [pr_item("review")], CFG), github, write=True)
    assert github.written == [(HOMELAB, HEAD, "pending", "review queued", None)]


def test_a_claim_is_written_over_the_queued_status():
    github = FakeStatuses({(HOMELAB, HEAD): ("pending", "review queued")})
    held = pr_item("review", held_by="run:review-20261130T150000Z-aaaaaa")
    assert verdicts.apply(verdicts.decide([pr()], [held], CFG), github, write=True) == (1, [])
    assert github.written == [(HOMELAB, HEAD, "pending", "review running", None)]


def test_queued_and_running_are_two_actions():
    queued = verdicts.decide([pr()], [pr_item("review")], CFG)
    running = verdicts.decide([pr()], [pr_item("review", held_by="run:review-20261130T150000Z-aaaaaa")], CFG)
    assert queued[0].key != running[0].key


def test_a_review_item_on_another_head_or_another_pr_is_not_this_heads():
    assert before([pr(head_sha=NEW_HEAD)], [pr_item("review")]) == []
    assert before([pr(13)], [pr_item("review")]) == []
    assert before([pr(7, repo=MUSIC)], [pr_item("review", 7)]) == []


def test_a_merged_or_closed_pr_gets_no_pending():
    assert before([merged(), pr(13, state="closed")], [pr_item("review"), pr_item("review", 13, item_id="item0002")]) == []


def test_a_verdict_on_the_head_comes_before_a_pending():
    # A review that closed with a verdict settles its head: nothing queued there is shown.
    items = [reviewed_item("pass"), pr_item("review", item_id="item0002")]
    assert [found[0] for found in before([pr(verdict="pending", verdict_description="review queued")], items)] == [("success",)]


@pytest.mark.parametrize("why", ["not-ready", "checks-failed"])
def test_a_review_cancelled_on_a_head_that_stays_is_an_error(why):
    (found,) = before([pr(verdict="pending", verdict_description="review queued")], [pr_item("review")], [superseding(why)])
    assert found == (("error", why), HEAD, None, {"description": f"review cancelled: {why}", "url": None})


def test_a_cancel_the_read_already_shows_is_not_decided_again():
    shown = pr(verdict="error", verdict_description="review cancelled: not-ready")
    assert before([shown], [pr_item("review")], [superseding("not-ready")]) == []


def test_a_cancel_for_approval_writes_nothing_here():
    # The operator's approval of the head is a mechanical success (#3325), not a cancel.
    approved = {"approved_by": ("sometimeskind",)}
    assert before([pr(verdict="success", **approved)], [pr_item("review")], [superseding("approved")]) == []
    (found,) = before([pr(verdict="pending", verdict_description="review queued", **approved)], [pr_item("review")], [superseding("approved")])
    assert found[0] == ("success",) and found[3]["description"].startswith("The operator approved")


def test_a_cancel_for_approval_does_not_trip():
    approved = pr(verdict="success", approved_by=("sometimeskind",))
    assert verdicts.decide_tripwire([approved], [pr_item("review", is_open=False, resolution="superseded")], CFG) == []


def test_a_head_moved_cancel_writes_nothing():
    # The item is on the head the PR left; the new head gets its own item and status.
    assert before([pr(head_sha=NEW_HEAD)], [pr_item("review")], [superseding("head-moved")]) == []


def test_another_prs_or_items_supersede_is_no_cancel():
    items = [pr_item("review"), pr_item("review", 13, item_id="item0002")]
    found = before([pr(), pr(13)], items, [superseding("not-ready", item_id="item0009"), superseding("not-ready", item_id="item0002", number=13)])
    assert [f[0] for f in found] == [("pending", "queued"), ("error", "not-ready")]
    # A work item superseded on the PR is not its review.
    work = pr_item("work", item_id="work0001", cause="conflict")
    assert before([pr()], [work], [superseding("cause-gone", item_id="work0001")]) == []


def test_an_error_is_written_over_a_pending_status():
    github = FakeStatuses({(HOMELAB, HEAD): ("pending", "review queued")})
    actions = verdicts.decide([pr()], [pr_item("review")], CFG, [superseding("checks-failed")])
    assert verdicts.apply(actions, github, write=True) == (1, [])
    assert github.written == [(HOMELAB, HEAD, "error", "review cancelled: checks-failed", None)]


def test_a_success_github_has_is_not_written_again_for_its_description_alone():
    # Only a pending or an error status is told apart by its description.
    github = FakeStatuses({(HOMELAB, HEAD): ("success", "written by an earlier tick")})
    assert verdicts.apply(verdicts.decide([pr()], [reviewed_item("pass")], CFG), github, write=True) == (0, [])


def test_the_action_is_keyed_by_its_pr_its_state_and_its_head():
    (action,) = verdicts.decide([pr()], [reviewed_item("pass")], CFG)
    assert action.key == f"verdict pr {HOMELAB}#12 success {HEAD[:12]}"


# --- apply ---


def test_a_decided_verdict_is_written_and_the_repos_cache_dropped():
    github = FakeStatuses()
    actions = verdicts.decide([pr()], [reviewed_item("pass")], CFG)
    assert verdicts.apply(actions, github, write=True) == (1, [])
    assert github.written == [
        (HOMELAB, HEAD, "success", "The change does what its issue asks.", f"https://github.com/{HOMELAB}/pull/12#issuecomment-4242")
    ]
    assert github.forgotten == [HOMELAB]


def test_a_status_github_already_has_is_not_written_again():
    # The read was the cache's: the commit itself says the status is there.
    github = FakeStatuses({(HOMELAB, HEAD): "success"})
    assert verdicts.apply(verdicts.decide([pr()], [reviewed_item("pass")], CFG), github, write=True) == (0, [])
    assert github.written == [] and github.forgotten == []


def test_another_status_github_has_is_overwritten():
    github = FakeStatuses({(HOMELAB, HEAD): "success"})
    assert verdicts.apply(verdicts.decide([pr()], [reviewed_item("block")], CFG), github, write=True) == (1, [])
    assert github.written[0][2] == "failure"


def test_a_mode_that_does_not_write_asks_and_writes_nothing():
    class Untouched:
        def __getattr__(self, name):
            raise AssertionError(f"{name} was called")

    assert verdicts.apply(verdicts.decide([pr()], [reviewed_item("pass")], CFG), Untouched(), write=False) == (0, [])


def test_a_failed_write_is_an_error_and_the_next_one_is_still_written():
    github = FakeStatuses(fail_write={HOMELAB})
    actions = verdicts.decide([pr(), pr(7, repo=MUSIC)], [reviewed_item("pass"), reviewed_item("pass", 7, repo=MUSIC, item_id="item0002")], CFG)
    written, errors = verdicts.apply(actions, github, write=True)
    assert written == 1 and [w[0] for w in github.written] == [MUSIC]
    assert len(errors) == 1 and errors[0].startswith(f"verdict pr {HOMELAB}#12 success") and "403" in errors[0]
    assert github.forgotten == [MUSIC]


def test_a_failed_read_writes_nothing_for_that_verdict():
    github = FakeStatuses(fail_read={HOMELAB})
    written, errors = verdicts.apply(verdicts.decide([pr()], [reviewed_item("pass")], CFG), github, write=True)
    assert (written, github.written, len(errors)) == (0, [], 1)


def test_apply_leaves_every_other_action_alone():
    github = FakeStatuses()
    assert verdicts.apply([Action("assess", HOMELAB, 101, ("new",))], github, write=True) == (0, [])
    assert github.written == []


# --- the tripwire ---


def tripped(prs, items):
    return [(a.kind, a.repo, a.number, a.why, a.head, a.item_key) for a in verdicts.decide_tripwire(prs, items, CFG)]


KEY = f"tripwire:homelab:12:{HEAD[:12]}"


def test_a_success_with_no_review_behind_it_trips():
    (action,) = verdicts.decide_tripwire([pr(verdict="success")], [], CFG)
    assert (action.kind, action.why, action.head, action.item_key) == ("tripwire", ("unmatched-verdict",), HEAD, KEY)
    assert action.item["kind"] == "decision" and len(action.item["options"]) == 2
    assert f"{HOMELAB}#12 at {HEAD[:12]}" in action.item["summary"] and len(action.item["summary"]) <= 500
    assert "\n" not in action.item["summary"]


def test_a_success_behind_a_pass_on_that_commit_does_not_trip():
    assert tripped([pr(verdict="success")], [reviewed_item("pass")]) == []


def test_a_success_where_the_review_blocked_trips():
    assert [t[0] for t in tripped([pr(verdict="success")], [reviewed_item("block")])] == ["tripwire"]


def test_a_pass_on_another_commit_or_another_pr_is_no_record():
    assert len(tripped([pr(verdict="success", head_sha=NEW_HEAD)], [reviewed_item("pass")])) == 1
    assert len(tripped([pr(verdict="success")], [reviewed_item("pass", 13)])) == 1


def test_the_review_closed_last_is_the_record():
    older = reviewed_item("pass", item_id="item0001", closed_at=NOW - timedelta(hours=3))
    newer = reviewed_item("block", item_id="item0002", closed_at=NOW - timedelta(hours=1))
    assert len(tripped([pr(verdict="success")], [older, newer])) == 1


@pytest.mark.parametrize("verdict", [None, "failure", "pending", "error"])
def test_only_a_success_can_trip(verdict):
    assert tripped([pr(verdict=verdict)], []) == []


def test_a_merged_or_closed_pr_does_not_trip():
    assert tripped([merged(verdict="success"), pr(13, state="closed", verdict="success")], []) == []


@pytest.mark.parametrize("is_open", [True, False])
def test_it_trips_once_per_commit_while_its_item_is_open_or_lately_closed(is_open):
    item = {"id": "item0009", "kind": "decision", "key": KEY, "open": is_open, "fields": {"kind": "decision"}}
    assert tripped([pr(verdict="success")], [item]) == []
    # A new head is a new finding.
    assert [t[5] for t in tripped([pr(verdict="success", head_sha=NEW_HEAD)], [item])] == [f"tripwire:homelab:12:{NEW_HEAD[:12]}"]


@pytest.mark.parametrize(
    "mechanical",
    [{"approved_by": ("sometimeskind",)}, INDEX, DOCS],
    ids=["approved", "docs-index", "handoff"],
)
def test_a_mechanical_success_does_not_trip(mechanical):
    assert tripped([pr(verdict="success", **mechanical)], []) == []


def test_a_success_on_a_handoff_pr_that_touches_more_trips():
    assert len(tripped([pr(verdict="success", **(DOCS | {"files": ("work/a.md", "docs/_agent/README.md")}))], [])) == 1


def test_a_success_on_a_docs_pr_a_review_blocked_trips():
    # The verdict writer writes the block there, not the docs rule's success (decide), so a
    # success on that head was written by something else.
    assert len(tripped([pr(verdict="success", **INDEX)], [reviewed_item("block")])) == 1
    # The operator's approval still overrides the block.
    assert tripped([pr(verdict="success", approved_by=("sometimeskind",))], [reviewed_item("block")]) == []


def test_a_success_on_a_docs_pr_that_touches_more_trips():
    assert len(tripped([pr(verdict="success", **(INDEX | {"files": ("docs/README.md", "factory/factory.toml")}))], [])) == 1


# --- a PR open past the item lookback (homelab#4634) ---


OPENED = NOW - timedelta(days=75)
LEFT_THE_READ = NOW - timedelta(days=40)


class FakePatchIds:
    """GitHub's patch IDs by head; a head missing here is one it did not answer for."""

    def __init__(self, ids=()):
        self.ids, self.asked = dict(ids), []

    def read_patch_ids(self, found, heads):
        self.asked.append((found.number, set(heads)))
        ids = dict(found.patch_ids) | {head: self.ids[head] for head in heads if head in self.ids}
        return dataclasses.replace(
            found, patch_ids=tuple(ids.items()), patch_bases=tuple((head, found.base_ref) for head in ids),
            patch_ids_unread=not set(heads) <= set(ids),
        )


def looked_back(prs, older, items=(), github=None):
    """The PRs that trip after the look further back, by number, and the board it asked."""
    board = FakeBoard(pipeline=items, older=older)
    actions, errors = asyncio.run(verdicts.tripwire(prs, list(items), CFG, board, github or FakePatchIds(), NOW))
    assert errors == []
    return [action.number for action in actions], board


def long_open(number=12, **kw):
    return pr(number, **({"verdict": "success", "created_at": OPENED} | kw))


def test_only_the_pr_whose_old_review_is_missing_trips():
    # One read, back to when the oldest of them was opened.
    prs = [long_open(12), long_open(13, created_at=OPENED - timedelta(days=5)), long_open(14)]
    older = [reviewed_item("pass", 12, item_id="rev00012", closed_at=LEFT_THE_READ),
             reviewed_item("pass", 13, item_id="rev00013", closed_at=OPENED - timedelta(days=1))]
    tripping, board = looked_back(prs, older)
    assert tripping == [14] and board.closed_since == [(OPENED - timedelta(days=5)).isoformat()]


def test_an_old_pass_with_a_later_block_on_the_head_trips():
    older = [reviewed_item("pass", item_id="rev00001", closed_at=LEFT_THE_READ)]
    block = reviewed_item("block", item_id="rev00002", closed_at=NOW - timedelta(days=2))
    assert looked_back([long_open()], older, [block])[0] == [12]


def test_an_old_tripwire_item_does_not_keep_a_new_one_back():
    asked = {"id": "item0009", "kind": "decision", "key": KEY, "open": False, "closed_at": LEFT_THE_READ.isoformat(), "fields": {"kind": "decision"}}
    assert looked_back([long_open()], [asked])[0] == [12]


def test_nothing_older_is_read_while_nothing_trips():
    tripping, board = looked_back([long_open()], [], [reviewed_item("pass")])
    assert tripping == [] and board.closed_since == []


@pytest.mark.parametrize(
    ("ids", "tripping"), [({HEAD: "same"}, []), ({HEAD: "other"}, [12]), ({}, [])], ids=["carried", "another-change", "unread"]
)
def test_an_old_pass_a_rebase_carried_is_found_by_its_heads_patch_id(ids, tripping):
    # The read keeps no ID of a head only an old review names, so it is asked for. One GitHub
    # gives no answer for waits, as it does within the lookback.
    github = FakePatchIds(ids)
    older = [reviewed_item("pass", closed_at=LEFT_THE_READ)]
    found, _ = looked_back([long_open(head_sha=NEW_HEAD, patch_ids={NEW_HEAD: "same"})], older, github=github)
    assert found == tripping and github.asked == [(12, {HEAD})]


def test_a_satellites_key_names_its_repo():
    assert verdicts.tripwire_key(MUSIC, 7, HEAD) == f"tripwire:music-pipeline:7:{HEAD[:12]}"


def test_the_key_is_one_the_board_takes():
    import re

    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", verdicts.tripwire_key("sometimeskind/transaction-pipeline", 99999, HEAD))


# --- a dismissed approval (#3372) ---


APPROVED = f"The operator approved {HEAD[:12]}: no review run is needed."


def stale(**fields):
    """A head whose newest status is the approval's success, and whose approval the read no
    longer shows: the operator dismissed their own approval of this head, which the read
    keeps from GitHub's ReviewDismissedEvent."""
    return pr(**({"verdict": "success", "verdict_description": APPROVED, "approval_withdrawn_by": ("sometimeskind",)} | fields))


@pytest.mark.parametrize(
    "items",
    [[], [pr_item("review")], [reviewed_item("block")]],
    ids=["no-review", "review-queued", "review-blocked"],
)
def test_a_dismissed_approvals_success_does_not_trip(items):
    assert verdicts.decide_tripwire([stale()], items, CFG) == []


def test_a_dismissed_approvals_success_is_withdrawn_as_an_error_with_no_review_queued():
    (found,) = before([stale()], [])
    assert found[0] == ("error", "approval-dismissed") and found[1] == HEAD
    assert found[3] == {"description": verdicts.WITHDRAWN, "url": None}


def test_a_dismissed_approvals_success_is_pending_once_a_review_is_queued():
    (found,) = before([stale()], [pr_item("review")])
    assert found[0] == ("pending", "queued") and found[3]["description"] == "review queued"


def test_a_dismissed_approvals_success_is_the_reviews_block_when_one_closed():
    (found,) = decided([stale()], [reviewed_item("block")])
    assert found[3] == ("failure",)


def test_the_withdrawal_the_read_already_shows_is_not_decided_again():
    assert before([pr(verdict="error", verdict_description=verdicts.WITHDRAWN)], []) == []


def test_an_approval_still_there_is_not_withdrawn():
    assert before([stale(approved_by=("sometimeskind",))], []) == []
    assert verdicts.decide_tripwire([stale(approved_by=("sometimeskind",))], [], CFG) == []


@pytest.mark.parametrize(
    "description",
    [
        "Looks fine.",
        f"The operator approved {NEW_HEAD[:12]}: no review run is needed.",
        "Generated docs only, from the Docs index workflow: no review run is needed.",
    ],
    ids=["other", "another-heads-approval", "a-rule-that-does-not-hold"],
)
def test_any_other_success_with_no_record_still_trips(description):
    assert [a.kind for a in verdicts.decide_tripwire([stale(verdict_description=description)], [], CFG)] == ["tripwire"]


@pytest.mark.parametrize(
    "approval_withdrawn_by",
    [(), ("someone-else",)],
    ids=["no-withdrawn-approval", "someone-elses-withdrawn-approval"],
)
def test_the_approvals_text_with_no_withdrawn_approval_of_the_operators_still_trips(approval_withdrawn_by):
    # A status forged with the approval's exact description: without GitHub's record that the
    # operator dismissed their own approval of this head, nothing says the factory wrote it.
    forged = stale(approval_withdrawn_by=approval_withdrawn_by)
    assert [a.kind for a in verdicts.decide_tripwire([forged], [], CFG)] == ["tripwire"]
    assert before([forged], []) == []

# --- a head that moved during the read (#3402) ---


def test_a_success_on_a_head_the_read_left_unsettled_does_not_trip():
    # The factory's own digest-only success on a head a bot force-pushed over mid-read: the
    # pusher check found the newer push, so the rule could not be judged. The next read does.
    moved = pr(author="app/renovate", verdict="success", head_unsettled=True)
    assert verdicts.decide_tripwire([moved], [], CFG) == []
    assert verdicts.decide([moved], [], CFG) == []


def test_the_same_success_on_a_settled_head_still_trips():
    found = pr(author="app/renovate", verdict="success")
    assert [a.kind for a in verdicts.decide_tripwire([found], [], CFG)] == ["tripwire"]


def test_the_digest_rule_does_not_hold_on_an_unsettled_head():
    # #3402's item 2: the rule itself refuses the head, not only the read's missing answer.
    # A head with the digest answer and unsettled still gets no mechanical success.
    assert verdicts.mechanical(pr(**DIGESTS), CFG) is not None
    assert verdicts.mechanical(pr(**(DIGESTS | {"head_unsettled": True})), CFG) is None

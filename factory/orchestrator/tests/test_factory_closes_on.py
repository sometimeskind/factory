"""The operator's items that close on a declared fact (closes_on.py, homelab#4104, homelab#4506)
and the tick's report of them (homelab#4586)."""

import asyncio
import json
from datetime import timedelta

import pytest
from helpers_factory import (
    APP,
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
from factory.orchestrator.github import Comment, GitHubError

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
        "subject": None if ticket is None else f"issue {HOMELAB}#{ticket}",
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


def passes(github, board, tmp_path, mode="write", now=NOW):
    return asyncio.run(tick(config(mode), github, board, now, tmp_path / "seen.json"))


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


# --- comment-done ---

SAID = {"type": "comment-done"}
TICKET = (HOMELAB, 101)
LINE = "Board item sess0001: done"
LINK = f"https://github.com/{HOMELAB}/issues/101#issuecomment-"


def says(body=LINE, *, author=APP, at=WRITTEN + timedelta(hours=1), number=1):
    return Comment(author, body, at.isoformat(), f"{LINK}{number}")


def commented(comments, *items):
    return [(action.item_id, action.why, action.comment) for action in closes_on.decide_comments({TICKET: comments}, items, CFG)]


def test_the_line_in_a_later_comment_by_a_trusted_author_closes_the_item():
    first, second = says(f"The host is patched.\r\n\r\n{LINE}  \r\nNothing is left.", number=2), says(number=3)
    assert commented([says("Started.", number=1), first, second], session_item(SAID)) == [("sess0001", ("commented",), f"{LINK}2")]


@pytest.mark.parametrize(
    "body",
    [
        "Board item sess0001 is about this.",
        f"I will write `{LINE}` later.",
        f"{LINE}, I think",
        f"Not yet: {LINE}",
        "board item sess0001: done",
        "Board item sess0002: done",
        f"- {LINE}",
        "",
    ],
)
def test_a_comment_that_only_names_the_item_does_not(body):
    assert commented([says(body)], session_item(SAID)) == []


@pytest.mark.parametrize("at", [WRITTEN - timedelta(minutes=1), WRITTEN])
def test_a_comment_no_younger_than_the_item_does_not(at):
    assert commented([says(at=at)], session_item(SAID)) == []


# The last is a person whose login is the App's bare name.
@pytest.mark.parametrize("author", ["somebody-else", "", "sometimeskind-pilot"])
def test_a_comment_by_another_account_does_not(author):
    assert commented([says(author=author)], session_item(SAID)) == []


def test_a_comment_or_an_item_with_no_time_and_a_comment_with_no_link_do_not():
    assert commented([Comment(APP, LINE, "", f"{LINK}1")], session_item(SAID)) == []
    assert commented([Comment(APP, LINE, NOW.isoformat(), "")], session_item(SAID)) == []
    assert commented([says()], session_item(SAID, created_at=None)) == []


@pytest.mark.parametrize(
    "body",
    [
        f"> {LINE}",
        f">{LINE}\n\nNot so.",
        # A line right under a quote is still in it.
        f"> The prompt says:\n{LINE}",
        f"- > The prompt says:\n{LINE}",
    ],
)
def test_the_line_inside_a_quote_does_not(body):
    assert commented([says(body)], session_item(SAID)) == []


@pytest.mark.parametrize(
    "body",
    [
        f"```\n{LINE}\n```",
        f"~~~text\n{LINE}\n~~~",
        f"End with:\n```text\n\n{LINE}\n\n```\n",
        # Never closed, so it runs to the comment's end.
        f"```\n{LINE}",
        # A fence inside a longer one, or of the other kind, closes nothing.
        f"````\n```\n{LINE}\n```\n````",
        f"~~~\n```\n{LINE}\n~~~",
        # Nor does one with a word after it, or one indented as code.
        f"```\n```text\n{LINE}\n```",
        f"```\n    ```\n{LINE}\n```",
        # A code block by indentation, and one in a list item.
        f"    {LINE}",
        f"\t{LINE}",
        f"- ```\n  {LINE}\n  ```",
        # An indented fence opens no block that the next one would close.
        f"    ```\n\n```\n{LINE}\n```",
        # A line left of a list item's fence ends the item, so the next fence opens a block.
        f"- Ran:\n  ```\n  ran\n```\n{LINE}\n```",
        f"- Ran:\n  ```\n  ran\nThen:\n  ```\n{LINE}\n  ```",
        f"- ```\n ran\n  ```\n{LINE}\n  ```",
    ],
)
def test_the_line_inside_a_code_block_does_not(body):
    assert commented([says(body)], session_item(SAID)) == []


@pytest.mark.parametrize(
    "body",
    [
        f"```\nmake it so\n```\n{LINE}",
        f"````text\n```\n````\n\n{LINE}",
        f"> The prompt says so.\n\n{LINE}",
        f"> The prompt says so.\n```\nran\n```\n{LINE}",
        f"1. Ran it:\n   ```\n   ran\n   ```\n\n{LINE}",
        f"- ```\n  ran\n  ```\n\n{LINE}",
        # The list item ended, and its code block with it.
        f"- ```\n  ran\n\n{LINE}",
        f"```ran``` it.\n{LINE}",
    ],
)
def test_the_line_after_a_quote_or_a_code_block_closes_it(body):
    assert commented([says(body)], session_item(SAID)) == [("sess0001", ("commented",), f"{LINK}1")]


@pytest.mark.parametrize(
    "changes",
    [
        {"waiting_on": ["other001"]},
        {"closes_on": None},
        {"closes_on": MERGED},
        {"closes_on": {"type": "made-up"}},
        {"kind": "decision"},
        {"held_by": "process:reconciler"},
        {"open": False},
        {"fields": {"kind": "session", "ticket": None}},
    ],
)
def test_no_other_item_closes_on_such_a_comment_or_has_its_ticket_read(changes):
    item = session_item(SAID) | changes
    assert commented([says()], item) == [] and closes_on.tickets_to_read([item]) == []


def test_a_ticket_two_items_share_is_read_once_and_each_closes_on_its_own_line():
    items = [session_item(SAID), session_item(SAID, id="sess0002"), session_item(SAID, id="sess0003")]
    assert closes_on.tickets_to_read(items) == [TICKET]
    both = says(f"{LINE}\nBoard item sess0002: done")
    assert [item_id for item_id, _, _ in commented([both], *items)] == ["sess0001", "sess0002"]


class Talk(OnePr):
    """Answers an issue's comments from `comments`, by ticket, and refuses any other."""

    def __init__(self, prs=(), comments=None):
        super().__init__(prs)
        self.comments, self.read_tickets = comments or {}, []

    def issue_comments(self, repo, number):
        self.read_tickets.append((repo, number))
        if (repo, number) not in self.comments:
            raise GitHubError("gh: HTTP 502")
        return self.comments[(repo, number)]


def test_the_tick_closes_the_item_as_done_with_the_comments_link(tmp_path, capsys):
    board, github = FakeBoard(operator=[session_item(SAID)]), Talk(comments={TICKET: [says()]})
    assert passes(github, board, tmp_path) == 0
    assert board.closes == [("sess0001", "commented", False, f"{LINK}1")] and github.read_tickets == [TICKET]
    assert f"event=action does=write kind=done issue={HOMELAB}#101 why=commented" in capsys.readouterr().out


def test_a_failed_comment_read_closes_nothing_and_the_rest_of_the_pass_runs(tmp_path):
    other = session_item(SAID, ticket=102, id="sess0002")
    board = FakeBoard(operator=[session_item(SAID), other, approve_item()])
    github = Talk([merged(12)], {(HOMELAB, 102): [says("Board item sess0002: done")]})
    assert passes(github, board, tmp_path) == 0
    # The other facts' close sends no link: it has no fourth value.
    assert board.closes == [("appr0001", "merged", False), ("sess0002", "commented", False, f"{LINK}1")]
    assert github.read_tickets == [TICKET, (HOMELAB, 102)] and board.heartbeats == 1


def test_log_only_closes_nothing_on_a_comment(tmp_path, capsys):
    board = FakeBoard(operator=[session_item(SAID)])
    assert passes(Talk(comments={TICKET: [says()]}), board, tmp_path, mode="log-only") == 0
    assert board.closes == [] and "does=would-write kind=done" in capsys.readouterr().out


def test_the_closes_on_the_other_facts_send_no_link():
    found = [ready_pr(), merged(13, issues=(101,)), pr(14, approved_by=("sometimeskind",))]
    items = [session_item(READY), session_item(MERGED | {"number": 13}, id="sess0002"), approve_item(14)]
    closes, _ = closes_on.decide(found, items, CFG)
    assert [(action.why, action.comment) for action in closes] == [(("ready",), None), (("merged",), None), (("approved",), None)]


# --- the report ---

ISSUE = f"issue {HOMELAB}#101"
UNRELATED = merged(12, head_ref="feat/102-other", issues=(102,))


def reported(tmp_path):
    return json.loads((tmp_path / "closes-on.json").read_text())


def test_the_report_has_each_item_closed_on_its_fact_and_not_one_the_board_refused(tmp_path):
    items = [session_item(MERGED), session_item(SAID, id="sess0002"), session_item(MERGED, id="sess0003")]
    board = FakeBoard(operator=items, refuse={"sess0003"})
    github = Talk([merged(12)], {TICKET: [says("Board item sess0002: done")]})
    assert passes(github, board, tmp_path) == 1
    assert [close[0] for close in board.closes] == ["sess0001", "sess0002"]
    assert reported(tmp_path) == {
        "at": NOW.isoformat(),
        "closes": [
            {"item": "sess0001", "subject": ISSUE, "fact": MERGED, "cause": "merged", "at": NOW.isoformat()},
            {"item": "sess0002", "subject": ISSUE, "fact": SAID, "cause": "commented", "at": NOW.isoformat()},
        ],
        "mismatches": [],
    }


def test_a_mismatch_is_in_the_report_on_every_pass_while_it_lasts_and_not_after(tmp_path):
    board = FakeBoard(operator=[session_item(MERGED)])
    for minutes in (0, 1, 2):
        now = NOW + timedelta(minutes=minutes)
        assert passes(OnePr([UNRELATED]), board, tmp_path, now=now) == 0
        assert reported(tmp_path) == {
            "at": now.isoformat(),
            "closes": [],
            "mismatches": [{"item": "sess0001", "subject": ISSUE, "fact": MERGED, "guard": "other-issue"}],
        }
    # The PR's body names the ticket now: the item closes, and nothing mismatches.
    assert passes(OnePr([merged(12, issues=(101,))]), board, tmp_path, now=NOW + timedelta(minutes=3)) == 0
    assert reported(tmp_path)["mismatches"] == [] and [close["item"] for close in reported(tmp_path)["closes"]] == ["sess0001"]


def test_two_prs_from_the_branch_that_fail_one_guard_are_one_mismatch(tmp_path):
    early = {"head_ref": BRANCH, "created_at": WRITTEN - timedelta(minutes=1)}
    board = FakeBoard(operator=[session_item(READY)])
    assert passes(OnePr([merged(12, **early), merged(13, **early)]), board, tmp_path) == 0
    assert [entry["guard"] for entry in reported(tmp_path)["mismatches"]] == ["before-the-item"]


def test_a_later_pass_keeps_the_closes_of_seven_days_and_carries_its_own_time(tmp_path):
    assert passes(OnePr([merged(12)]), FakeBoard(operator=[session_item(MERGED)]), tmp_path) == 0
    later = NOW + timedelta(days=6)
    github = Talk(comments={TICKET: [says("Board item sess0002: done")]})
    assert passes(github, FakeBoard(operator=[session_item(SAID, id="sess0002")]), tmp_path, now=later) == 0
    found = reported(tmp_path)
    assert found["at"] == later.isoformat()
    assert [(close["item"], close["at"]) for close in found["closes"]] == [("sess0001", NOW.isoformat()), ("sess0002", later.isoformat())]
    last = NOW + timedelta(days=7, minutes=1)
    assert passes(OnePr(), FakeBoard(), tmp_path, now=last) == 0
    found = reported(tmp_path)
    assert found["at"] == last.isoformat() and [close["item"] for close in found["closes"]] == ["sess0002"]


@pytest.mark.parametrize("text", ["{", "[]", '{"closes": 1}', '{"closes": [1, {}, {"at": "soon"}]}'])
def test_a_report_that_can_t_be_read_is_started_again(tmp_path, text):
    (tmp_path / "closes-on.json").write_text(text)
    assert passes(OnePr(), FakeBoard(), tmp_path) == 0
    assert reported(tmp_path) == {"at": NOW.isoformat(), "closes": [], "mismatches": []}


def test_a_report_that_can_t_be_written_is_an_error_line_and_the_pass_goes_on(tmp_path, capsys):
    (tmp_path / "closes-on.tmp").mkdir()
    board = FakeBoard(operator=[session_item(MERGED)])
    assert passes(OnePr([merged(12)]), board, tmp_path) == 0
    assert board.heartbeats == 1 and "closes-on: closes-on.json not written" in capsys.readouterr().out


def test_log_only_reports_the_mismatches_and_no_close(tmp_path):
    board = FakeBoard(operator=[session_item(MERGED), session_item(MERGED, id="sess0002", ticket=102)])
    assert passes(OnePr([merged(12)]), board, tmp_path, mode="log-only") == 0
    found = reported(tmp_path)
    assert found["closes"] == [] and [entry["item"] for entry in found["mismatches"]] == ["sess0002"]


def test_a_github_only_pass_leaves_the_report_alone(tmp_path):
    assert passes(OnePr([merged(12)]), FakeBoard(), tmp_path, mode="github-only") == 0
    assert not (tmp_path / "closes-on.json").exists()

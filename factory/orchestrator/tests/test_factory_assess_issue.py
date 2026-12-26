"""The assess run's issue script (factory/roles/assess/issue.py): its five writes, each to
the place the run's own item names, against a fake gh."""

import dataclasses
import importlib.util
import json
import re
from pathlib import Path

import pytest
from helpers_factory import APP, homelab_tree_only

from factory.orchestrator.dependencies import HOLD_LIFTED, holds
from factory.orchestrator.github import Issue
from factory.orchestrator.reconciler import issue_hash, revised_from

SCRIPT = Path(__file__).resolve().parents[2] / "roles" / "assess" / "issue.py"
spec = importlib.util.spec_from_file_location("assess_issue", SCRIPT)
issue = importlib.util.module_from_spec(spec)
spec.loader.exec_module(issue)

HOMELAB = "sometimeskind/homelab"
ON_ISSUE = {"id": "ass00001", "kind": "assess", "fields": {"kind": "assess", "issue": {"repo": HOMELAB, "number": 3001}}}
ON_PR = {"id": "ass00002", "kind": "assess", "fields": {"kind": "assess", "pr": {"repo": "sometimeskind/factory-board", "number": 24}}}
# An alert-born item (#3700): the Alertmanager hook's key, no issue and no pull request.
ON_PAGE = {
    "id": "ass00003",
    "kind": "assess",
    "key": "alert:ca2ed1b4e034fa33",
    "fields": {"kind": "assess", "issue": None, "pr": None, "alert": {"group_key": "{}:{}", "labels": {"alertname": "WallTabletChargerPlugUnavailable"}}},
}
# A bug a run saw in passing (homelab#3983): the closed item's friction entry, no issue, no
# pull request and no alert.
BUG_SEEN = {
    "item": "wrk00042", "stage": "work", "subject": f"issue {HOMELAB}#3001",
    "kind": "bug-seen", "where": "sometimeskind/factory factory/orchestrator/runner.py keyed_on_page", "cost": "minutes",
    "why": "An operator item with no ticket gets no key.",
}
ON_BUG_SEEN = {
    "id": "ass00004",
    "kind": "assess",
    "fields": {"kind": "assess", "issue": None, "pr": None, "alert": None, "bug_seen": BUG_SEEN, "reasons": ["bug-seen"]},
}


RUN = "assess-20261129T120000Z-0a1b2c"


class Gh:
    def __init__(self, body="The intent.\n", state="OPEN", pr=None, labels=()):
        self.calls, self.body, self.state, self.labels = [], body, state, list(labels)
        # The pull request a `file` names, as `gh pr view --json author,state` prints it.
        self.pr = pr if pr is not None else {"author": {"login": "sometimeskind"}, "state": "MERGED"}

    def __call__(self, args):
        self.calls.append(args)
        if args[:2] == ["issue", "view"]:
            labels = [{"name": name, "description": "", "color": "ededed"} for name in self.labels]
            return json.dumps({"body": self.body, "state": self.state, "labels": labels})
        if args[:2] == ["issue", "comment"]:
            return f"https://github.com/{HOMELAB}/issues/3001#issuecomment-4242\n"
        if args[:2] == ["issue", "create"]:
            return f"https://github.com/{HOMELAB}/issues/3300\n"
        if args[:2] == ["pr", "view"]:
            return json.dumps(self.pr)
        if args[0] == "api" and "--method" not in args:
            # A filed issue's ID, as `gh api repos/<repo>/issues/<n> --jq .id` prints it.
            return "987654321\n"
        return ""

    def writes(self):
        reads = [args for args in self.calls if args[:2] in (["issue", "view"], ["pr", "view"]) or (args[0] == "api" and "--method" not in args)]
        return [args for args in self.calls if args not in reads]


def run(tmp_path, argv, item=ON_ISSUE, gh=None, **files):
    gh = gh or Gh()
    (tmp_path / "item.json").write_text(json.dumps(item))
    if not (tmp_path / "manifest.json").exists():
        (tmp_path / "manifest.json").write_text(json.dumps({"run_id": RUN}))
    for name, text in files.items():
        (tmp_path / name.replace("_", ".")).write_text(text)
    argv = [str(tmp_path / arg) if arg.endswith((".txt", ".md")) else arg for arg in argv]
    return issue.main(argv, gh=gh, item_path=tmp_path / "item.json", today="2026-11-28"), gh


def test_revise_adds_the_dated_line_to_the_end_of_the_item_s_issue(tmp_path, capsys):
    status, gh = run(tmp_path, ["revise", "--file", "revised.txt"], revised_txt="Only the weekly run is in scope.\n")
    assert status == 0 and capsys.readouterr().out == f"revised {HOMELAB}#3001\n"
    # After the body as it was, its trailing newline kept (#3843).
    assert gh.writes() == [
        ["issue", "edit", "3001", "--repo", HOMELAB, "--body", "The intent.\n\n\nIntent revised 2026-11-28: Only the weekly run is in scope.\n"]
    ]


@pytest.mark.parametrize("body", ["The intent.\n", "The intent.", "The intent.\r\n\r\n", "The intent.  \n"])
def test_the_reconciler_takes_the_revise_line_off_to_the_body_it_was_claimed_on(tmp_path, body):
    """#3843: the run's own line is no change. Whatever the body ended with, the reconciler's
    `revised_from` gets back the hash of the issue as it was before the line."""
    status, gh = run(tmp_path, ["revise", "--file", "revised.txt"], gh=Gh(body=body), revised_txt="Only the weekly run.")
    (edit,) = gh.writes()
    before = Issue(
        repo=HOMELAB, number=3001, title="A title", body=body, is_open=True, author="sometimeskind", labels=frozenset(),
        sub_issues=(), work_docs=(), closed_at=None, reopened_at=None,
    )
    after = dataclasses.replace(before, body=edit[-1], editor=APP)
    assert status == 0 and revised_from(after, "parked") == issue_hash(before, "parked") != issue_hash(after, "parked")


def test_revise_writes_nothing_twice(tmp_path, capsys):
    gh = Gh(body="The intent.\n\nIntent revised 2026-11-28: Only the weekly run.\n")
    status, gh = run(tmp_path, ["revise", "--file", "revised.txt"], gh=gh, revised_txt="Only the weekly run.")
    assert status == 0 and gh.writes() == [] and "unchanged" in capsys.readouterr().out


PREFIX = "Intent revised 2026-11-28: "


@pytest.mark.parametrize(
    "prefix",
    [PREFIX, PREFIX * 2, "Intent revised 2026-11-27: ", "Intent revised 2026-11-27: " + PREFIX, "Intent revised 2026-11-28:"],
    ids=["once", "twice", "another-day", "two-days", "no-space"],
)
def test_revise_writes_one_prefix_dated_today_when_the_file_has_it_already(tmp_path, capsys, prefix):
    """homelab#4430: a run that wrote the script's own prefix into the file got it twice."""
    status, gh = run(tmp_path, ["revise", "--file", "revised.txt"], revised_txt=f"{prefix}Only the weekly run.\n")
    assert status == 0 and capsys.readouterr().out == f"revised {HOMELAB}#3001\n"
    ((*_, body),) = gh.writes()
    assert body == f"The intent.\n\n\n{PREFIX}Only the weekly run.\n"


def test_revise_keeps_a_prefix_that_does_not_start_the_line(tmp_path):
    text = "Takes back the line Intent revised 2026-11-20: the weekly run."
    status, gh = run(tmp_path, ["revise", "--file", "revised.txt"], revised_txt=text)
    ((*_, body),) = gh.writes()
    assert status == 0 and body.endswith(f"\n\n{PREFIX}{text}\n")


@pytest.mark.parametrize("text", [PREFIX, PREFIX * 2, "Intent revised 2026-11-28:"], ids=["once", "twice", "no-space"])
def test_revise_refuses_a_line_that_holds_only_the_prefix(tmp_path, capsys, text):
    status, gh = run(tmp_path, ["revise", "--file", "revised.txt"], revised_txt=text)
    assert status == 1 and gh.calls == [] and capsys.readouterr().err == "refused: the revised intent is empty\n"


@pytest.mark.parametrize("prefix", [PREFIX, PREFIX * 2], ids=["once", "twice"])
def test_revise_writes_nothing_twice_for_the_prefixed_form_of_its_line(tmp_path, capsys, prefix):
    gh = Gh(body=f"The intent.\n\n{PREFIX}Only the weekly run.\n")
    status, gh = run(tmp_path, ["revise", "--file", "revised.txt"], gh=gh, revised_txt=f"{prefix}Only the weekly run.")
    assert status == 0 and gh.writes() == [] and capsys.readouterr().out == f"unchanged {HOMELAB}#3001\n"


@pytest.mark.parametrize("text", ["", "two\nlines", "x" * 501,"a" + chr(0x202E) + "b"], ids=["empty", "two-lines", "long", "format-character"])
def test_revise_refuses_what_is_not_one_short_line(tmp_path, capsys, text):
    status, gh = run(tmp_path, ["revise", "--file", "revised.txt"], revised_txt=text)
    assert status == 1 and gh.calls == [] and capsys.readouterr().err.startswith("refused: ")


def test_close_comments_then_closes_and_prints_the_comment_s_id(tmp_path, capsys):
    status, gh = run(tmp_path, ["close", "--file", "comment.md"], comment_md="1. Met: homelab#3227.\n")
    assert status == 0 and capsys.readouterr().out == "comment 4242\n"
    assert gh.writes() == [
        ["issue", "comment", "3001", "--repo", HOMELAB, "--body-file", str(tmp_path / "comment.md")],
        ["issue", "close", "3001", "--repo", HOMELAB, "--reason", "completed"],
    ]


SHOULD_IT = ["Close as not planned", "Do it as written", "Revise it"]
NOT_PLANNED = ["close", "--not-planned", "--file", "comment.md"]


def decision(answer="Close as not planned", item_id="dec00001", closed_at="2026-12-08T10:00:00+00:00", **changes):
    """A `decision` item on the issue as `my_issue_items` shows it, closed with the board's `answer`."""
    option = SHOULD_IT.index(answer) + 1 if answer in SHOULD_IT else None
    entry = {
        "id": item_id, "assignee": "operator", "kind": "decision", "subject": f"issue {HOMELAB}#3001",
        "open": False, "closed_at": closed_at, "resolution": "answered",
        "result": {"option": option, "answer": answer} if option else {"answer": answer},
        "fields": {"kind": "decision", "ticket": {"repo": HOMELAB, "number": 3001}, "summary": "Should it be done?", "options": SHOULD_IT},
        "replies": [],
    }
    return entry | changes


def with_items(tmp_path, *entries):
    (tmp_path / "issue-items.json").write_text(json.dumps({"items": list(entries), "more": False}))


def test_close_not_planned_on_the_operator_s_answer_names_it_and_closes_as_not_planned(tmp_path, capsys):
    with_items(tmp_path, decision())
    status, gh = run(tmp_path, NOT_PLANNED, comment_md="A duplicate of #2999.\n")
    assert status == 0 and capsys.readouterr().out == "comment 4242\n"
    (comment, closed) = gh.writes()
    assert comment[:6] == ["issue", "comment", "3001", "--repo", HOMELAB, "--body"]
    first, blank, rest = comment[6].split("\n", 2)
    assert first == "**Closed as not planned on the operator's answer to the board's decision item `dec00001`: Close as not planned.**"
    assert blank == "" and rest == "A duplicate of #2999.\n"
    assert closed == ["issue", "close", "3001", "--repo", HOMELAB, "--reason", "not planned"]


@pytest.mark.parametrize(
    "entries",
    [
        None,
        [],
        [decision("Do it as written")],
        [decision("Revise it")],
        [decision(answer="Close it, but later")],
        [decision(open=True, resolution=None, result=None)],
        [decision(resolution="rejected", result={"reason": "Not now."})],
        [decision(resolution="replied", result=None)],
        [decision(subject=f"issue {HOMELAB}#3002", fields={"kind": "decision", "ticket": {"repo": HOMELAB, "number": 3002}, "options": SHOULD_IT})],
        [decision(fields={"kind": "decision", "ticket": {"repo": HOMELAB, "number": 3001}, "options": ["Close as completed", "Keep it"]}, result={"answer": "Close as not planned"})],
        [decision(kind="session")],
        [decision(), decision("Do it as written", item_id="dec00002", closed_at="2026-12-09T10:00:00+00:00")],
    ],
    ids=[
        "no-file", "no-items", "do-it", "revise", "own-text", "still-open", "rejected", "replied",
        "another-issue", "not-the-should-it-question", "not-a-decision", "taken-back-later",
    ],
)
def test_close_not_planned_is_refused_without_the_operator_s_answer(tmp_path, capsys, entries):
    if entries is not None:
        with_items(tmp_path, *entries)
    status, gh = run(tmp_path, NOT_PLANNED, comment_md="A duplicate of #2999.\n")
    assert status == 1 and gh.writes() == [] and capsys.readouterr().err.startswith("refused: ")


@pytest.mark.parametrize("listed", [{"items": [decision()], "more": True}, {"items": [decision()]}, [decision()]], ids=["cut", "no-more", "bare-list"])
def test_close_not_planned_is_refused_on_a_list_that_may_leave_an_answer_out(tmp_path, capsys, listed):
    """The board lists the newest items only: an older question answered later may be missing."""
    (tmp_path / "issue-items.json").write_text(json.dumps(listed))
    status, gh = run(tmp_path, NOT_PLANNED, comment_md="A duplicate of #2999.\n")
    assert status == 1 and gh.writes() == []
    assert capsys.readouterr().err.startswith("refused: ")


def test_the_latest_answer_counts_whatever_the_file_s_order(tmp_path, capsys):
    later = decision(item_id="dec00002", closed_at="2026-12-09T10:00:00+00:00")
    with_items(tmp_path, later, decision("Do it as written", closed_at="2026-12-08T10:00:00+00:00"))
    status, gh = run(tmp_path, NOT_PLANNED, comment_md="Obsolete since #2990.\n")
    assert status == 0 and "`dec00002`" in gh.writes()[0][6]


def test_close_not_planned_writes_nothing_to_a_closed_issue(tmp_path, capsys):
    with_items(tmp_path, decision())
    status, gh = run(tmp_path, NOT_PLANNED, gh=Gh(state="CLOSED"), comment_md="A duplicate.\n")
    assert status == 1 and gh.writes() == [] and "is not open" in capsys.readouterr().err


def test_comment_posts_the_reasoning_under_the_script_s_own_first_line_and_closes_nothing(tmp_path, capsys):
    status, gh = run(tmp_path, ["comment", "--file", "comment.md"], comment_md="\nOption 1 keeps the timer.\n")
    url = f"https://github.com/{HOMELAB}/issues/3001#issuecomment-4242"
    assert status == 0 and capsys.readouterr().out == f"comment 4242\n{url}\n"
    (write,) = gh.writes()
    assert write[:5] == ["issue", "comment", "3001", "--repo", HOMELAB] and write[5] == "--body"
    first, blank, rest = write[6].split("\n", 2)
    assert first.startswith(f"**The assess run `{RUN}`'s reasoning for a decision item.**") and "not the operator's answer" in first
    assert blank == "" and rest == "Option 1 keeps the timer.\n"


@pytest.mark.parametrize("manifest", [None, "{", "[]", '{"run_id": "review-20261129T120000Z-0a1b2c"}', '{"run_id": "assess-1\\nx"}'])
def test_comment_needs_the_run_s_id_from_the_manifest(tmp_path, capsys, manifest):
    if manifest is None:
        (tmp_path / "manifest.json").mkdir()
    else:
        (tmp_path / "manifest.json").write_text(manifest)
    status, gh = run(tmp_path, ["comment", "--file", "comment.md"], comment_md="Why.")
    assert status == 1 and gh.calls == [] and capsys.readouterr().err.startswith("refused: ")


def test_comment_is_for_an_open_issue_s_item_and_has_the_size_limit(tmp_path, capsys):
    for item, gh, text in ((ON_PR, Gh(), "Why."), (ON_ISSUE, Gh(state="CLOSED"), "Why."), (ON_ISSUE, Gh(), "x" * 60_001), (ON_ISSUE, Gh(), " \n")):
        status, gh = run(tmp_path, ["comment", "--file", "comment.md"], item=item, gh=gh, comment_md=text)
        assert status == 1 and gh.writes() == [] and capsys.readouterr().err.startswith("refused: ")


def test_an_issue_that_is_not_open_gets_no_write(tmp_path, capsys):
    for argv, files in ((["close", "--file", "comment.md"], {"comment_md": "Met."}), (["revise", "--file", "revised.txt"], {"revised_txt": "Narrower."})):
        status, gh = run(tmp_path, argv, gh=Gh(state="CLOSED"), **files)
        assert status == 1 and gh.writes() == [] and "is not open" in capsys.readouterr().err


def test_an_item_about_a_pull_request_has_no_issue_to_write_to(tmp_path, capsys):
    status, gh = run(tmp_path, ["close", "--file", "comment.md"], item=ON_PR, comment_md="Met.")
    assert status == 1 and gh.calls == [] and "not an assess item about an issue" in capsys.readouterr().err


def test_file_opens_the_issue_for_a_pull_request_s_item_and_names_the_pull_request(tmp_path, capsys):
    status, gh = run(tmp_path, ["file", "--title-file", "title.txt", "--file", "issue.md"], item=ON_PR, title_txt="The board restarts after #24\n", issue_md="What is wrong.\n")
    assert status == 0 and capsys.readouterr().out == "issue 3300\n"
    ((*head, body),) = gh.writes()
    assert head == ["issue", "create", "--repo", HOMELAB, "--title", "The board restarts after #24", "--body"]
    assert body == "What is wrong.\n\nFiled by the factory's assess stage for sometimeskind/factory-board#24.\n"


def test_file_opens_the_issue_for_a_page_and_names_the_alert_and_its_key(tmp_path, capsys):
    status, gh = run(tmp_path, ["file", "--title-file", "title.txt", "--file", "issue.md"], item=ON_PAGE, title_txt="The plug drops off\n", issue_md="What is wrong.\n")
    assert status == 0 and capsys.readouterr().out == "issue 3300\n"
    ((*head, body),) = gh.writes()
    assert head == ["issue", "create", "--repo", HOMELAB, "--title", "The plug drops off", "--body"]
    assert body == (
        "What is wrong.\n\nFiled by the factory's assess stage for the page WallTabletChargerPlugUnavailable"
        " (alert:ca2ed1b4e034fa33).\n"
    )
    # A page is no pull request: nothing asks whether it is a merged bump.
    assert [call for call in gh.calls if call[:2] == ["pr", "view"]] == []


@pytest.mark.parametrize(
    "broken",
    [{"key": "alert ca2ed1b4"}, {"fields": {**ON_PAGE["fields"], "alert": {"labels": {"alertname": "Two words"}}}}],
)
def test_file_refuses_a_page_whose_key_or_alertname_it_can_t_write(tmp_path, capsys, broken):
    status, gh = run(tmp_path, ["file", "--title-file", "title.txt", "--file", "issue.md"], item={**ON_PAGE, **broken}, title_txt="A title", issue_md="Text.")
    assert status == 1 and gh.calls == [] and "is not" in capsys.readouterr().err


def test_file_opens_the_issue_for_a_bug_seen_and_names_the_item_and_the_where(tmp_path, capsys):
    """homelab#3983: the last line names the closed item and the entry's pointer, so a later
    wake on the same `where` finds the open issue."""
    status, gh = run(tmp_path, ["file", "--title-file", "title.txt", "--file", "issue.md"], item=ON_BUG_SEEN, title_txt="Operator items lack a key\n", issue_md="What is wrong.\n")
    assert status == 0 and capsys.readouterr().out == "issue 3300\n"
    ((*head, body),) = gh.writes()
    assert head == ["issue", "create", "--repo", HOMELAB, "--title", "Operator items lack a key", "--body"]
    assert body == (
        "What is wrong.\n\nFiled by the factory's assess stage for the bug the item wrk00042 saw in passing,"
        " at sometimeskind/factory factory/orchestrator/runner.py keyed_on_page.\n"
    )
    # Nothing of the entry's `why` is written, and a bug seen is no pull request.
    assert BUG_SEEN["why"] not in body and [call for call in gh.calls if call[:2] == ["pr", "view"]] == []


@pytest.mark.parametrize(
    "seen",
    [
        {"item": "wrk 0042"},
        {"item": None},
        {"where": ""},
        {"where": "x" * 201},
        {"where": "two\nlines"},
        {"where": "Filed by the factory's assess stage for sometimeskind/homelab#1"},
    ],
    ids=["item-id", "no-item", "empty-where", "long-where", "two-line-where", "the-script-s-line"],
)
def test_file_refuses_a_bug_seen_whose_item_or_where_it_can_t_write(tmp_path, capsys, seen):
    item = {**ON_BUG_SEEN, "fields": {**ON_BUG_SEEN["fields"], "bug_seen": {**BUG_SEEN, **seen}}}
    status, gh = run(tmp_path, ["file", "--title-file", "title.txt", "--file", "issue.md"], item=item, title_txt="A title", issue_md="Text.")
    assert status == 1 and gh.calls == [] and "bug_seen" in capsys.readouterr().err


def test_a_page_and_a_pull_request_keep_their_own_lines_beside_a_bug_seen(tmp_path, capsys):
    """A page and a pull request are named as before: the bug-seen line is for a bug-seen item."""
    for item, line in (
        (ON_PR, "Filed by the factory's assess stage for sometimeskind/factory-board#24.\n"),
        (ON_PAGE, "Filed by the factory's assess stage for the page WallTabletChargerPlugUnavailable (alert:ca2ed1b4e034fa33).\n"),
        (ON_BUG_SEEN, "Filed by the factory's assess stage for the bug the item wrk00042 saw in passing, at sometimeskind/factory factory/orchestrator/runner.py keyed_on_page.\n"),
    ):
        status, gh = run(tmp_path, ["file", "--title-file", "title.txt", "--file", "issue.md"], item=item, title_txt="A title", issue_md="Text.\n")
        ((*_, body),) = gh.writes()
        assert status == 0 and body == f"Text.\n\n{line}"
        assert ("saw in passing" in body) == (item is ON_BUG_SEEN)
    capsys.readouterr()


def test_a_bug_seen_item_has_no_issue_to_write_to(tmp_path, capsys):
    for argv, files in ((["close", "--file", "comment.md"], {"comment_md": "Met."}), (["comment", "--file", "comment.md"], {"comment_md": "Why."}), (["severity", "P3"], {})):
        status, gh = run(tmp_path, argv, item=ON_BUG_SEEN, **files)
        assert status == 1 and gh.calls == [] and "not an assess item about an issue" in capsys.readouterr().err


def test_file_is_for_a_pull_request_s_item_only(tmp_path, capsys):
    status, gh = run(tmp_path, ["file", "--title-file", "title.txt", "--file", "issue.md"], title_txt="A title", issue_md="Text.")
    assert status == 1 and gh.calls == [] and "not an assess item about a pull request" in capsys.readouterr().err


# A parent's chunk filed as its sub-issue (#3481).

SUB_ISSUE = ["file", "--parent", "3001", "--title-file", "title.txt", "--file", "issue.md"]
LINK = ["api", "--method", "POST", f"repos/{HOMELAB}/issues/3001/sub_issues", "-F", "sub_issue_id=987654321"]


def test_file_with_parent_files_the_chunk_in_the_parent_s_repo_and_links_it(tmp_path, capsys):
    status, gh = run(tmp_path, SUB_ISSUE, title_txt="Matrix: working rooms\n", issue_md="Chunk 2 of #3001.\n\n## Intent\n\nRooms.\n")
    assert status == 0 and capsys.readouterr().out == "issue 3300\n"
    (create, link) = gh.writes()
    assert create[:7] == ["issue", "create", "--repo", HOMELAB, "--title", "Matrix: working rooms", "--body"]
    assert create[7] == (
        "Chunk 2 of #3001.\n\n## Intent\n\nRooms.\n\n"
        f"Filed by the factory's assess stage for {HOMELAB}#3001, as a chunk of its Order list.\n"
    )
    assert link == LINK
    # The parent is checked open before anything is filed, and the link takes the new issue's ID.
    assert gh.calls.index(["issue", "view", "3001", "--repo", HOMELAB, "--json", "body,state"]) < gh.calls.index(create)
    assert ["api", f"repos/{HOMELAB}/issues/3300", "--jq", ".id"] in gh.calls


def test_file_with_parent_names_the_filed_issue_when_the_link_is_refused(tmp_path, capsys):
    """The App's token may not be allowed the link: the issue is filed by then, so the run is
    told which one, and that it is unlinked, and nothing is filed again."""
    fake = Gh()

    def gh(args):
        if args[:2] == ["api", "--method"]:
            fake.calls.append(args)
            raise issue.Refused("gh api --method failed: HTTP 403: Resource not accessible by integration")
        return fake(args)

    status, _ = run(tmp_path, SUB_ISSUE, gh=gh, title_txt="A chunk", issue_md="Chunk 2 of #3001.\n")
    out, err = capsys.readouterr()
    assert status == 1 and out == "issue 3300\n"
    assert err.startswith(f"refused: {HOMELAB}#3300 is filed, and its link to {HOMELAB}#3001 was refused: gh api --method failed")
    assert [args[:2] for args in fake.writes()] == [["issue", "create"], ["api", "--method"]]


def test_file_with_parent_links_nothing_when_gh_prints_no_id(tmp_path, capsys):
    fake = Gh()

    def gh(args):
        return "\n" if args[0] == "api" else fake(args)

    status, _ = run(tmp_path, SUB_ISSUE, gh=gh, title_txt="A chunk", issue_md="Chunk 2 of #3001.\n")
    out, err = capsys.readouterr()
    assert status == 1 and out == "issue 3300\n" and "gh printed no ID" in err
    assert [args[:2] for args in fake.calls if args[:2] != ["issue", "view"]] == [["issue", "create"]]


@pytest.mark.parametrize(
    "argv,item",
    [
        (["file", "--parent", "3002", "--title-file", "title.txt", "--file", "issue.md"], ON_ISSUE),
        (["file", "--parent", "0", "--title-file", "title.txt", "--file", "issue.md"], ON_ISSUE),
        (["file", "--parent", "24", "--title-file", "title.txt", "--file", "issue.md"], ON_PR),
        (SUB_ISSUE, ON_PAGE),
    ],
    ids=["another-issue", "zero", "pull-request-item", "page-item"],
)
def test_file_with_parent_takes_the_item_s_own_issue_alone(tmp_path, capsys, argv, item):
    status, gh = run(tmp_path, argv, item=item, title_txt="A chunk", issue_md="Text.")
    assert status == 1 and gh.calls == [] and capsys.readouterr().err.startswith("refused: ")


def test_file_with_parent_files_nothing_under_a_closed_parent(tmp_path, capsys):
    status, gh = run(tmp_path, SUB_ISSUE, gh=Gh(state="CLOSED"), title_txt="A chunk", issue_md="Text.")
    assert status == 1 and gh.writes() == [] and "is not open" in capsys.readouterr().err


@pytest.mark.parametrize("files", [{"title_txt": "A chunk", "issue_md": "Filed by the factory's assess stage for a/b#1"}, {"title_txt": "two\nlines", "issue_md": "Text."}])
def test_file_with_parent_refuses_the_script_s_own_line_and_a_title_of_two_lines(tmp_path, capsys, files):
    status, gh = run(tmp_path, SUB_ISSUE, **files)
    assert status == 1 and gh.writes() == [] and capsys.readouterr().err.startswith("refused: ")


def test_the_script_takes_no_issue_number_and_no_other_command():
    for argv in (["close", "--file", "comment.md", "--issue", "1"], ["reopen", "--file", "comment.md"], ["comment", "3001"], ["close", "3001"]):
        with pytest.raises(SystemExit):
            issue.main(argv, gh=Gh())


def test_the_issue_repo_is_the_config_s():
    from factory.orchestrator import config

    assert issue.ISSUE_REPO == config.load().issue_repo


def test_no_text_with_one_of_the_unit_s_credentials_is_posted(tmp_path, capsys, monkeypatch):
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    (credentials / "github-token").write_text("ghs_s3cretGitHubToken0123456789\n")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(credentials))
    leaks = "The token is ghs_s3cretGitHubToken0123456789."
    for argv, item, files in (
        (["close", "--file", "comment.md"], ON_ISSUE, {"comment_md": leaks}),
        (NOT_PLANNED, ON_ISSUE, {"comment_md": leaks}),
        (["comment", "--file", "comment.md"], ON_ISSUE, {"comment_md": leaks}),
        (["revise", "--file", "revised.txt"], ON_ISSUE, {"revised_txt": leaks}),
        (["file", "--title-file", "title.txt", "--file", "issue.md"], ON_PR, {"title_txt": "A title", "issue_md": leaks}),
        (SUB_ISSUE, ON_ISSUE, {"title_txt": "A title", "issue_md": leaks}),
    ):
        status, gh = run(tmp_path, argv, item=item, **files)
        assert status == 1 and gh.writes() == [] and "holds one of this run's credentials" in capsys.readouterr().err
    status, gh = run(tmp_path, ["close", "--file", "comment.md"], comment_md="Met.")
    assert status == 0 and len(gh.writes()) == 2


ON_BUMP = {"id": "ass00003", "kind": "assess", "fields": {"kind": "assess", "pr": {"repo": "sometimeskind/music-pipeline", "number": 548}}}
FILE = ["file", "--title-file", "title.txt", "--file", "issue.md"]


@pytest.mark.parametrize("login", ["app/renovate", "app/dependabot", "dependabot[bot]"])
def test_a_merged_bumps_issue_holds_its_repos_other_bumps(tmp_path, capsys, login):
    gh = Gh(pr={"author": {"login": login, "is_bot": True}, "state": "MERGED"})
    status, gh = run(tmp_path, FILE, item=ON_BUMP, gh=gh, title_txt="A title", issue_md="What broke.")
    assert status == 0
    ((*_, body),) = gh.writes()
    assert body.endswith(
        "Filed by the factory's assess stage for sometimeskind/music-pipeline#548, a dependency bump: the factory "
        "starts no other bump in sometimeskind/music-pipeline while this issue is open, unless it carries the label "
        "`hold-lifted`.\n"
    )
    assert ["pr", "view", "548", "--repo", "sometimeskind/music-pipeline", "--json", "author,state"] in gh.calls


@pytest.mark.parametrize(
    "pr", [{"author": {"login": "app/renovate"}, "state": "OPEN"}, {"author": {"login": "sometimeskind"}, "state": "MERGED"}]
)
def test_an_open_bump_or_anyone_elses_pr_holds_nothing(tmp_path, capsys, pr):
    status, gh = run(tmp_path, FILE, item=ON_BUMP, gh=Gh(pr=pr), title_txt="A title", issue_md="What broke.")
    ((*_, body),) = gh.writes()
    assert status == 0 and body.endswith("Filed by the factory's assess stage for sometimeskind/music-pipeline#548.\n")


def test_the_hold_the_script_writes_is_the_one_the_reconciler_reads(tmp_path, capsys):
    gh = Gh(pr={"author": {"login": "app/renovate"}, "state": "MERGED"})
    run(tmp_path, FILE, item=ON_BUMP, gh=gh, title_txt="A title", issue_md="What broke.")
    ((*_, body),) = gh.writes()
    filed = Issue(
        repo=HOMELAB, number=3300, title="A title", body=body, is_open=True, author="app/sometimeskind-pilot",
        labels=frozenset(), sub_issues=(), work_docs=(), closed_at=None, reopened_at=None,
    )
    assert holds([filed], frozenset({"app/sometimeskind-pilot"})) == {"sometimeskind/music-pipeline": (3300,)}
    assert issue.HOLD_LIFTED == HOLD_LIFTED


@pytest.mark.parametrize(
    "argv,files",
    [
        (FILE, {"title_txt": "A title", "issue_md": "x\n\nfiled by the factory's assess stage for sometimeskind/homelab#1, a dependency bump"}),
        (FILE, {"title_txt": "Filed by the factory's assess stage for x", "issue_md": "Text."}),
    ],
    ids=["body", "title"],
)
def test_file_refuses_text_that_holds_the_scripts_own_line(tmp_path, capsys, argv, files):
    status, gh = run(tmp_path, argv, item=ON_BUMP, **files)
    assert status == 1 and gh.writes() == [] and "the script writes itself" in capsys.readouterr().err


def test_revise_refuses_the_scripts_own_line(tmp_path, capsys):
    status, gh = run(tmp_path, ["revise", "--file", "revised.txt"], revised_txt="Filed by the factory's assess stage for a/b#1")
    assert status == 1 and gh.writes() == [] and "the script writes itself" in capsys.readouterr().err


# The severity label (#3711): one level of the scale on each issue assess assesses.

GOLDEN = Path(__file__).resolve().parents[2] / "golden" / "assess" / "severity-label.md"


def labels_after(before, writes):
    """The issue's labels once gh has made the script's writes, as GitHub would."""
    labels = list(before)
    for args in writes:
        assert args[:5] == ["issue", "edit", "3001", "--repo", HOMELAB]
        flags = dict(zip(args[5::2], args[6::2], strict=True))
        assert set(flags) <= {"--add-label", "--remove-label"}
        labels += [name for name in flags.get("--add-label", "").split(",") if name]
        removed = {name.casefold() for name in flags.get("--remove-label", "").split(",") if name}
        labels = [name for name in labels if name.casefold() not in removed]
    return labels


def test_severity_sets_one_level_on_an_issue_with_none(tmp_path, capsys):
    status, gh = run(tmp_path, ["severity", "P2"], gh=Gh(labels=["bug"]))
    assert status == 0 and capsys.readouterr().out == f"severity P2 {HOMELAB}#3001, was none\n"
    assert gh.writes() == [["issue", "edit", "3001", "--repo", HOMELAB, "--add-label", "P2"]]
    assert ["issue", "view", "3001", "--repo", HOMELAB, "--json", "labels,state"] in gh.calls


def test_severity_leaves_one_level_on_an_issue_with_two(tmp_path, capsys):
    status, gh = run(tmp_path, ["severity", "P0"], gh=Gh(labels=["P1", "enhancement", "P3"]))
    assert status == 0 and capsys.readouterr().out == f"severity P0 {HOMELAB}#3001, was P1,P3\n"
    assert gh.writes() == [["issue", "edit", "3001", "--repo", HOMELAB, "--add-label", "P0", "--remove-label", "P1,P3"]]
    assert labels_after(["P1", "enhancement", "P3"], gh.writes()) == ["enhancement", "P0"]


def test_severity_keeps_a_level_the_issue_carries_and_drops_the_other(tmp_path, capsys):
    status, gh = run(tmp_path, ["severity", "P1"], gh=Gh(labels=["P1", "P3"]))
    assert status == 0 and capsys.readouterr().out == f"severity P1 {HOMELAB}#3001, was P1,P3\n"
    assert gh.writes() == [["issue", "edit", "3001", "--repo", HOMELAB, "--remove-label", "P3"]]


def test_severity_writes_nothing_when_the_level_is_already_the_only_one(tmp_path, capsys):
    status, gh = run(tmp_path, ["severity", "P3"], gh=Gh(labels=["P3", "bug"]))
    assert status == 0 and gh.writes() == [] and capsys.readouterr().out == f"unchanged {HOMELAB}#3001 P3\n"


def test_severity_is_for_an_open_issue_s_item(tmp_path, capsys):
    for item, gh in ((ON_ISSUE, Gh(state="CLOSED")), (ON_PR, Gh()), (ON_PAGE, Gh())):
        status, gh = run(tmp_path, ["severity", "P2"], item=item, gh=gh)
        assert status == 1 and gh.writes() == [] and capsys.readouterr().err.startswith("refused: ")


@pytest.mark.parametrize("argv", [["severity", "P4"], ["severity", "p2"], ["severity"], ["severity", "P2", "3001"], ["severity", "P2", "--repo", "a/b"]])
def test_severity_takes_one_level_of_the_scale_and_nothing_else(argv):
    with pytest.raises(SystemExit):
        issue.main(argv, gh=Gh())


def test_severity_says_so_when_gh_refuses_the_label(tmp_path, capsys):
    """A repo without the labels (github/labels.tf not applied there): gh fails the edit."""

    def gh(args):
        if args[:2] == ["issue", "edit"]:
            raise issue.Refused("gh issue edit failed: 'P2' not found")
        return Gh(labels=[])(args)

    status, _ = run(tmp_path, ["severity", "P2"], gh=gh)
    assert status == 1 and capsys.readouterr().err.startswith("refused: gh issue edit failed")


@homelab_tree_only
def test_the_scale_is_the_labels_terraform_declares():
    labels = (Path(__file__).resolve().parents[3] / "github" / "labels.tf").read_text()
    block = labels.split("severity_labels = {", 1)[1].split("\n  }\n", 1)[0]
    assert tuple(re.findall(r"^    (P[0-9]) = \{$", block, flags=re.MULTILINE)) == issue.SEVERITIES


def golden_cases():
    """The cases, or none where the file is absent: it was adapted from real issues (#3107), so
    scripts/factory-import.py leaves it out of the public factory repo, whose CI then skips these."""
    if not GOLDEN.exists():
        return []
    found = re.search(r"```json\n(.*?)\n```", GOLDEN.read_text(), flags=re.DOTALL)
    return json.loads(found.group(1))


@pytest.mark.skipif(not GOLDEN.exists(), reason="the golden file is homelab's only (#3107)")
def test_the_golden_set_has_a_case_with_no_level_and_one_with_two():
    before = [[name for name in case["labels"] if name.upper() in issue.SEVERITIES] for case in golden_cases()]
    assert [] in before and any(len(held) == 2 for held in before)


@pytest.mark.parametrize("case", golden_cases(), ids=lambda case: case["case"])
def test_the_golden_severity_cases(tmp_path, capsys, case):
    status, gh = run(tmp_path, ["severity", case["level"]], gh=Gh(labels=case["labels"]))
    assert status == 0
    after = labels_after(case["labels"], gh.writes())
    assert sorted(after) == sorted(case["after"])
    assert [name for name in after if name.upper() in issue.SEVERITIES] == [case["level"]]


def test_a_severity_label_does_not_wake_assess_again():
    """The label is assess's own write: were it in the issue's hash, setting it would make
    the issue `changed` and start another assessment of it."""

    def labelled(labels):
        return Issue(
            repo=HOMELAB, number=3001, title="A title", body="The intent.", is_open=True, author="sometimeskind",
            labels=frozenset(labels), sub_issues=(), work_docs=(), closed_at=None, reopened_at=None,
        )

    assert issue_hash(labelled([]), "parked") == issue_hash(labelled(["P2"]), "parked") == issue_hash(labelled(["P0", "P3"]), "parked")


RENEWED = "ghs_r3newedGitHubToken9876543210"
LEAKS_RENEWED = f"The token is {RENEWED}."


@pytest.mark.parametrize("named_by", ["the kit", "the launcher"])
def test_no_text_with_the_run_s_renewed_token_is_posted(tmp_path, capsys, monkeypatch, named_by):
    # homelab#3482: past its first hour a run's token is a file in its kit, not a credential
    # of the unit. Found beside item.json whatever the environment says, and where the
    # launcher's FACTORY_GITHUB_TOKEN_FILE names it.
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    (credentials / "github-token").write_text("ghs_s3cretGitHubToken0123456789\n")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(credentials))
    renewed = tmp_path / "github-token"
    renewed.write_text(RENEWED)
    if named_by == "the kit":
        monkeypatch.delenv("FACTORY_GITHUB_TOKEN_FILE", raising=False)
        monkeypatch.setattr(issue, "RENEWED_TOKEN", renewed)
    else:
        monkeypatch.setattr(issue, "RENEWED_TOKEN", tmp_path / "nowhere" / "github-token")
        monkeypatch.setenv("FACTORY_GITHUB_TOKEN_FILE", str(renewed))
    for argv, item, files in (
        (["close", "--file", "comment.md"], ON_ISSUE, {"comment_md": LEAKS_RENEWED}),
        (["comment", "--file", "comment.md"], ON_ISSUE, {"comment_md": LEAKS_RENEWED}),
        (["revise", "--file", "revised.txt"], ON_ISSUE, {"revised_txt": LEAKS_RENEWED}),
        (["file", "--title-file", "title.txt", "--file", "issue.md"], ON_PR, {"title_txt": "A title", "issue_md": LEAKS_RENEWED}),
    ):
        status, gh = run(tmp_path, argv, item=item, **files)
        assert status == 1 and gh.writes() == [] and "holds one of this run's credentials" in capsys.readouterr().err
    # The unit's first token is still one of them.
    status, gh = run(tmp_path, ["comment", "--file", "comment.md"], comment_md="It is ghs_s3cretGitHubToken0123456789.")
    assert status == 1 and gh.writes() == []


@pytest.mark.parametrize("state", ["missing", "empty", "directory", "unreadable"])
def test_a_renewed_token_that_is_not_there_or_can_t_be_read_is_no_credential_and_stops_nothing(tmp_path, monkeypatch, state):
    # As a credential file the script can't read: what this script can't read, the run's own
    # tools (the same user) could not have read either. The first hour of every run is `missing`.
    renewed = tmp_path / "github-token"
    if state == "empty":
        renewed.write_text("")
    elif state == "directory":
        renewed.mkdir()
    elif state == "unreadable":
        renewed.write_bytes(b"\xff\xfe not text")
    monkeypatch.setattr(issue, "RENEWED_TOKEN", renewed)
    monkeypatch.setenv("FACTORY_GITHUB_TOKEN_FILE", str(renewed))
    assert issue._credentials() == []
    status, gh = run(tmp_path, ["comment", "--file", "comment.md"], comment_md="Met.")
    assert status == 0 and len(gh.writes()) == 1

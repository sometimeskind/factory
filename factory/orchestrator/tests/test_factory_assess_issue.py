"""The assess run's issue script (factory/roles/assess/issue.py): its four writes, each to
the place the run's own item names, against a fake gh."""

import importlib.util
import json
from pathlib import Path

import pytest

from factory.orchestrator.dependencies import HOLD_LIFTED, holds
from factory.orchestrator.github import Issue

SCRIPT = Path(__file__).resolve().parents[2] / "roles" / "assess" / "issue.py"
spec = importlib.util.spec_from_file_location("assess_issue", SCRIPT)
issue = importlib.util.module_from_spec(spec)
spec.loader.exec_module(issue)

HOMELAB = "sometimeskind/homelab"
ON_ISSUE = {"id": "ass00001", "kind": "assess", "fields": {"kind": "assess", "issue": {"repo": HOMELAB, "number": 3001}}}
ON_PR = {"id": "ass00002", "kind": "assess", "fields": {"kind": "assess", "pr": {"repo": "sometimeskind/factory-board", "number": 24}}}


RUN = "assess-20261129T120000Z-0a1b2c"


class Gh:
    def __init__(self, body="The intent.\n", state="OPEN", pr=None):
        self.calls, self.body, self.state = [], body, state
        # The pull request a `file` names, as `gh pr view --json author,state` prints it.
        self.pr = pr if pr is not None else {"author": {"login": "sometimeskind"}, "state": "MERGED"}

    def __call__(self, args):
        self.calls.append(args)
        if args[:2] == ["issue", "view"]:
            return json.dumps({"body": self.body, "state": self.state})
        if args[:2] == ["issue", "comment"]:
            return f"https://github.com/{HOMELAB}/issues/3001#issuecomment-4242\n"
        if args[:2] == ["issue", "create"]:
            return f"https://github.com/{HOMELAB}/issues/3300\n"
        if args[:2] == ["pr", "view"]:
            return json.dumps(self.pr)
        return ""

    def writes(self):
        return [args for args in self.calls if args[:2] not in (["issue", "view"], ["pr", "view"])]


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
    assert gh.writes() == [
        ["issue", "edit", "3001", "--repo", HOMELAB, "--body", "The intent.\n\nIntent revised 2026-11-28: Only the weekly run is in scope.\n"]
    ]


def test_revise_writes_nothing_twice(tmp_path, capsys):
    gh = Gh(body="The intent.\n\nIntent revised 2026-11-28: Only the weekly run.\n")
    status, gh = run(tmp_path, ["revise", "--file", "revised.txt"], gh=gh, revised_txt="Only the weekly run.")
    assert status == 0 and gh.writes() == [] and "unchanged" in capsys.readouterr().out


@pytest.mark.parametrize("text", ["", "two\nlines", "x" * 501, "a" + chr(0x202E) + "b"], ids=["empty", "two-lines", "long", "format-character"])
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


def test_file_is_for_a_pull_request_s_item_only(tmp_path, capsys):
    status, gh = run(tmp_path, ["file", "--title-file", "title.txt", "--file", "issue.md"], title_txt="A title", issue_md="Text.")
    assert status == 1 and gh.calls == [] and "not an assess item about a pull request" in capsys.readouterr().err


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
        (["comment", "--file", "comment.md"], ON_ISSUE, {"comment_md": leaks}),
        (["revise", "--file", "revised.txt"], ON_ISSUE, {"revised_txt": leaks}),
        (["file", "--title-file", "title.txt", "--file", "issue.md"], ON_PR, {"title_txt": "A title", "issue_md": leaks}),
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

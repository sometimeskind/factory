"""The work run's git script (factory/roles/work/git_work.py), against a real clone of a
local remote: the one branch it makes and pushes, and what it refuses."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "roles" / "work" / "git_work.py"
spec = importlib.util.spec_from_file_location("work_git", SCRIPT)
work_git = importlib.util.module_from_spec(spec)
spec.loader.exec_module(work_git)

REPO = "sometimeskind/widgets"
RUN = "work-20261129T120000Z-0a1b2c"
ON_ISSUE = {"kind": "work", "fields": {"kind": "work", "issue": {"repo": "sometimeskind/homelab", "number": 41}, "repo": REPO, "files": ["a.txt"]}}
ON_PR = {"kind": "work", "fields": {"kind": "work", "repo": REPO, "number": 7, "head_sha": "0" * 40, "cause": "review-blocked"}}
ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "PATH": "/usr/bin:/bin:/usr/local/bin:/home/linuxbrew/.linuxbrew/bin"}
NOT_SERVED = "fatal: could not fetch 0a1b2c from promisor remote\n"


def git(cwd, *args):
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "init.defaultBranch=trunk", "-c", "protocol.file.allow=always"]
    done = subprocess.run(["git", *identity, *args], cwd=cwd, check=True, capture_output=True, text=True, env=ENV)
    return done.stdout.strip()


@pytest.fixture
def run_dir(tmp_path):
    """A run's directory: kit/ and repos/widgets, a clone of a remote with one commit."""
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q")
    for name in ("a.txt", "work/plan.md", ".github/workflows/ci.yml"):
        (seed / name).parent.mkdir(parents=True, exist_ok=True)
        (seed / name).write_text("one\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "first")
    remote = tmp_path / "remote.git"
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(remote))
    root = tmp_path / "run"
    (root / "repos").mkdir(parents=True)
    git(root / "repos", "clone", "-q", str(remote), "widgets")
    work_git.REMOTE = str(remote)
    (root / "kit").mkdir()
    (root / "kit" / "manifest.json").write_text(json.dumps({"run_id": RUN}))
    return root


def call(root, argv, item=ON_ISSUE, pr=None, failing=None):
    """`failing` holds what each of the next merges leaves in the clone before it fails: one
    is taken for each merge, and a merge with none left is git's own."""
    (root / "kit" / "item.json").write_text(json.dumps(item))

    def run(command, cwd=None):
        if command[0] == "gh":
            return subprocess.CompletedProcess(command, 0, json.dumps(pr or {}), "")
        if failing and "merge" in command and "--no-edit" in command:
            failing.pop(0)(cwd)
            return subprocess.CompletedProcess(command, 128, "", NOT_SERVED)
        # The local remote is a path: the script's own refusal of the file protocol is lifted
        # for the test alone.
        command = ["protocol.file.allow=always" if word == "protocol.file.allow=never" else word for word in command]
        return subprocess.run(command, cwd=cwd, check=False, capture_output=True, text=True, env=ENV)

    return work_git.main(argv, kit=root / "kit", root=root, run=run)


def test_start_makes_the_issue_s_branch_and_push_sends_it_alone(run_dir, capsys):
    clone, remote = run_dir / "repos" / "widgets", run_dir.parent / "remote.git"
    assert call(run_dir, ["start"]) == 0
    assert capsys.readouterr().out == "branch fix/loop-41 (new, from origin/trunk), default branch trunk\n"
    (clone / "a.txt").write_text("two\n")
    (run_dir / "message.txt").write_text("fix: the widget\n")
    assert call(run_dir, ["add", "a.txt"]) == 0 and call(run_dir, ["commit", "--file", str(run_dir / "message.txt")]) == 0
    assert git(clone, "log", "-1", "--format=%an%n%B").splitlines() == ["sometimeskind-pilot[bot]", "fix: the widget", "", f"Factory-Run: {RUN}"]
    assert call(run_dir, ["push"]) == 0
    assert git(remote, "rev-parse", "fix/loop-41") == git(clone, "rev-parse", "HEAD")
    assert git(remote, "rev-parse", "trunk") == git(clone, "rev-parse", "origin/trunk")
    # A second start, as a resumed run makes it, keeps the branch.
    capsys.readouterr()
    assert call(run_dir, ["start"]) == 0 and "as this directory had it" in capsys.readouterr().out


def test_the_issue_s_next_pull_request_begins_the_branch_again_once(run_dir, capsys):
    clone, remote = run_dir / "repos" / "widgets", run_dir.parent / "remote.git"
    (run_dir / "message.txt").write_text("fix\n")

    def change(text, item):
        (clone / "a.txt").write_text(text)
        assert call(run_dir, ["add", "a.txt"], item=item) == 0
        assert call(run_dir, ["commit", "--file", str(run_dir / "message.txt")], item=item) == 0

    assert call(run_dir, ["start"]) == 0
    change("first\n", ON_ISSUE)
    assert call(run_dir, ["push"]) == 0
    # The pull request is merged and GitHub deletes its branch.
    git(remote, "branch", "-D", "fix/loop-41")
    after = {**ON_ISSUE, "fields": {**ON_ISSUE["fields"], "follows": {"repo": REPO, "number": 7}}}
    capsys.readouterr()
    assert call(run_dir, ["start"], item=after) == 0 and "begun again from origin/trunk, after #7" in capsys.readouterr().out
    assert git(clone, "rev-parse", "HEAD") == git(clone, "rev-parse", "origin/trunk")
    # A later start of the same item keeps what it committed since.
    change("second\n", after)
    kept = git(clone, "rev-parse", "HEAD")
    assert call(run_dir, ["start"], item=after) == 0 and git(clone, "rev-parse", "HEAD") == kept


def commit_on_the_branch(run_dir, text):
    """A change to a.txt committed on the run's branch, as the run makes it."""
    (run_dir / "repos" / "widgets" / "a.txt").write_text(text)
    (run_dir / "message.txt").write_text("fix\n")
    assert call(run_dir, ["add", "a.txt"]) == 0
    assert call(run_dir, ["commit", "--file", str(run_dir / "message.txt")]) == 0
    return git(run_dir / "repos" / "widgets", "rev-parse", "HEAD")


def pushed_from_elsewhere(run_dir):
    """A commit pushed to the remote branch by someone else (another run, a review), which
    this directory's clone has not fetched."""
    remote, other = run_dir.parent / "remote.git", run_dir.parent / "elsewhere"
    git(run_dir.parent, "clone", "-q", "--branch", "fix/loop-41", str(remote), str(other))
    (other / "b.txt").write_text("elsewhere\n")
    git(other, "add", "b.txt")
    git(other, "commit", "-q", "-m", "elsewhere")
    git(other, "push", "-q", "origin", "fix/loop-41")
    return git(remote, "rev-parse", "fix/loop-41")


def test_start_fast_forwards_a_local_branch_that_is_behind_the_remote(run_dir, capsys):
    clone, remote = run_dir / "repos" / "widgets", run_dir.parent / "remote.git"
    assert call(run_dir, ["start"]) == 0
    commit_on_the_branch(run_dir, "first\n")
    assert call(run_dir, ["push"]) == 0
    theirs = pushed_from_elsewhere(run_dir)
    capsys.readouterr()
    assert call(run_dir, ["start"]) == 0
    assert "fast-forwarded to origin/fix/loop-41" in capsys.readouterr().out
    assert git(clone, "rev-parse", "HEAD") == theirs
    # The run can push what it commits next.
    ours = commit_on_the_branch(run_dir, "second\n")
    assert call(run_dir, ["push"]) == 0, capsys.readouterr().err
    assert git(remote, "rev-parse", "fix/loop-41") == ours


def test_start_keeps_a_local_branch_that_is_ahead_of_the_remote(run_dir, capsys):
    clone, remote = run_dir / "repos" / "widgets", run_dir.parent / "remote.git"
    assert call(run_dir, ["start"]) == 0
    pushed = commit_on_the_branch(run_dir, "first\n")
    assert call(run_dir, ["push"]) == 0
    kept = commit_on_the_branch(run_dir, "second\n")
    capsys.readouterr()
    assert call(run_dir, ["start"]) == 0
    assert "as this directory had it" in capsys.readouterr().out
    assert git(clone, "rev-parse", "HEAD") == kept
    assert git(remote, "rev-parse", "fix/loop-41") == pushed


def test_start_keeps_a_local_branch_that_has_diverged_and_says_so(run_dir, capsys):
    clone = run_dir / "repos" / "widgets"
    assert call(run_dir, ["start"]) == 0
    commit_on_the_branch(run_dir, "first\n")
    assert call(run_dir, ["push"]) == 0
    theirs = pushed_from_elsewhere(run_dir)
    kept = commit_on_the_branch(run_dir, "second\n")
    capsys.readouterr()
    assert call(run_dir, ["start"]) == 0
    assert "diverged from origin/fix/loop-41" in capsys.readouterr().out
    assert git(clone, "rev-parse", "HEAD") == kept
    assert git(clone, "rev-parse", "origin/fix/loop-41") == theirs


def test_a_continuation_item_s_branch_is_the_pull_request_s(run_dir, capsys):
    remote = run_dir.parent / "remote.git"
    git(remote, "branch", "fix/loop-41", "trunk")
    open_pr = {"headRefName": "fix/loop-41", "state": "OPEN", "isCrossRepository": False}
    assert call(run_dir, ["start"], item=ON_PR, pr=open_pr) == 0
    assert "branch fix/loop-41 (from the remote branch)" in capsys.readouterr().out
    assert call(run_dir, ["status"], item=ON_PR, pr=open_pr) == 0


@pytest.mark.parametrize(
    "pr",
    [
        {"headRefName": "trunk", "state": "OPEN", "isCrossRepository": False},
        {"headRefName": "feat/41-widgets", "state": "OPEN", "isCrossRepository": False},
        {"headRefName": "fix/loop-41", "state": "MERGED", "isCrossRepository": False},
        {"headRefName": "fix/loop-41", "state": "OPEN", "isCrossRepository": True},
        {"headRefName": "fix/loop-99", "state": "OPEN", "isCrossRepository": False},
    ],
    ids=["default-branch", "a-session-s-branch", "merged", "fork", "not-on-the-remote"],
)
def test_a_pull_request_that_is_not_the_factory_s_open_one_is_refused(run_dir, capsys, pr):
    git(run_dir.parent / "remote.git", "branch", "fix/loop-41", "trunk")
    assert call(run_dir, ["start"], item=ON_PR, pr=pr) == 2 and capsys.readouterr().err.startswith("refused: ")


def test_nothing_is_committed_or_pushed_off_the_run_s_branch(run_dir, capsys):
    (run_dir / "message.txt").write_text("x\n")
    for argv in (["add", "a.txt"], ["commit", "--file", str(run_dir / "message.txt")], ["push"], ["sync"], ["restore", "a.txt"], ["rm", "a.txt"]):
        assert call(run_dir, argv) == 2 and "run `start` first" in capsys.readouterr().err


@pytest.mark.parametrize("path", ["work/plan.md", "work", "docs/_agent/notes/x.md", ".github/workflows/ci.yml", ".git/config", "../seed/a.txt", "/etc/passwd", "--all", "sub/../../x"])
def test_a_path_the_run_may_not_change_is_refused(run_dir, capsys, path):
    assert call(run_dir, ["start"]) == 0
    capsys.readouterr()
    assert call(run_dir, ["add", path]) == 2 and capsys.readouterr().err.startswith("refused: ")


def test_rm_deletes_a_tracked_file_and_stages_the_deletion(run_dir, capsys):
    clone, remote = run_dir / "repos" / "widgets", run_dir.parent / "remote.git"
    assert call(run_dir, ["start"]) == 0
    capsys.readouterr()
    assert call(run_dir, ["rm", "a.txt"]) == 0 and capsys.readouterr().out == "removed 1 path(s)\n"
    assert not (clone / "a.txt").exists()
    assert git(clone, "diff", "--staged", "--name-status") == "D\ta.txt"
    (run_dir / "message.txt").write_text("chore: drop a.txt\n")
    assert call(run_dir, ["commit", "--file", str(run_dir / "message.txt")]) == 0 and call(run_dir, ["push"]) == 0
    assert "a.txt" not in git(remote, "ls-tree", "--name-only", "fix/loop-41").split()


@pytest.mark.parametrize(
    "argv",
    [
        ["rm", "../seed/a.txt"],
        ["rm", "/etc/passwd"],
        ["rm", ".git/config"],
        ["rm", "work/plan.md"],
        ["rm", "work"],
        ["rm", ".github/workflows/ci.yml"],
        ["rm", "--cached"],
        ["rm", "new.txt"],
        ["rm", "a.txt", "new.txt"],
        ["rm", "."],
        ["rm"],
    ],
    ids=["outside", "absolute", "git-s-own", "withheld", "withheld-dir", "workflow", "option", "untracked", "one-untracked", "a-directory", "no-path"],
)
def test_rm_refuses_a_path_the_run_may_not_delete_and_changes_nothing(run_dir, capsys, argv):
    clone, seed = run_dir / "repos" / "widgets", run_dir.parent / "seed"
    assert call(run_dir, ["start"]) == 0
    (clone / "new.txt").write_text("untracked\n")
    before = git(clone, "status", "--porcelain", "--untracked-files=all")
    capsys.readouterr()
    assert call(run_dir, argv) == 2 and capsys.readouterr().err.startswith("refused: ")
    assert git(clone, "status", "--porcelain", "--untracked-files=all") == before == "?? new.txt"
    for path in (clone / "a.txt", clone / "new.txt", clone / "work" / "plan.md", clone / ".github" / "workflows" / "ci.yml", clone / ".git" / "config", seed / "a.txt"):
        assert path.is_file()


def test_a_directory_s_add_never_stages_a_withheld_path(run_dir, capsys):
    clone = run_dir / "repos" / "widgets"
    assert call(run_dir, ["start"]) == 0
    (clone / "work" / "plan.md").write_text("changed\n")
    (clone / "a.txt").write_text("two\n")
    assert call(run_dir, ["add", "."]) == 2 and "work/plan.md" in capsys.readouterr().err
    assert git(clone, "diff", "--staged", "--name-only") == "a.txt"


def allow_workflows(run_dir, value=True):
    (run_dir / "kit" / "manifest.json").write_text(json.dumps({"run_id": RUN, "workflows": value}))


def test_a_run_whose_token_may_push_workflows_changes_them(run_dir, capsys):
    """homelab#4109: the manifest says so, and what else is withheld stays so."""
    clone = run_dir / "repos" / "widgets"
    allow_workflows(run_dir)
    assert call(run_dir, ["start"]) == 0
    (clone / ".github" / "workflows" / "ci.yml").write_text("two\n")
    assert call(run_dir, ["add", ".github/workflows/ci.yml"]) == 0
    assert git(clone, "diff", "--staged", "--name-only") == ".github/workflows/ci.yml"
    assert call(run_dir, ["restore", ".github/workflows/ci.yml"]) == 0
    (clone / ".github" / "workflows" / "new.yml").write_text("new\n")
    assert call(run_dir, ["add", "."]) == 0
    assert git(clone, "diff", "--staged", "--name-only") == ".github/workflows/new.yml"
    assert call(run_dir, ["rm", ".github/workflows/ci.yml"]) == 0
    (clone / "work" / "plan.md").write_text("changed\n")
    capsys.readouterr()
    assert call(run_dir, ["add", "work/plan.md"]) == 2 and call(run_dir, ["add", "."]) == 2
    assert "work/plan.md" in capsys.readouterr().err
    assert git(clone, "diff", "--staged", "--name-only").split() == [".github/workflows/ci.yml", ".github/workflows/new.yml"]


@pytest.mark.parametrize("value", [False, None, "true", 1, "write", {}])
def test_only_true_in_the_manifest_allows_a_workflow(run_dir, capsys, value):
    clone = run_dir / "repos" / "widgets"
    allow_workflows(run_dir, value)
    assert call(run_dir, ["start"]) == 0
    (clone / ".github" / "workflows" / "ci.yml").write_text("two\n")
    capsys.readouterr()
    for argv in (["add", ".github/workflows/ci.yml"], ["add", "."], ["rm", ".github/workflows/ci.yml"]):
        assert call(run_dir, argv) == 2 and ".github/workflows" in capsys.readouterr().err
    assert git(clone, "diff", "--staged", "--name-only") == ""


def test_a_symlinked_directory_does_not_lead_out_of_the_clone(run_dir, capsys):
    clone = run_dir / "repos" / "widgets"
    assert call(run_dir, ["start"]) == 0
    (clone / "out").symlink_to(run_dir.parent)
    assert call(run_dir, ["add", "out/seed/a.txt"]) == 2 and "out of the clone" in capsys.readouterr().err


@pytest.mark.parametrize("target", [".git/config", ".git", ".", "..", "sub/.."], ids=["config", "git-dir", "the-clone", "above", "the-clone-by-a-detour"])
def test_a_link_into_git_s_own_files_stops_every_command(run_dir, capsys, target):
    clone = run_dir / "repos" / "widgets"
    assert call(run_dir, ["start"]) == 0
    (clone / "sub").mkdir()
    (clone / "notes").symlink_to(target)
    capsys.readouterr()
    for argv in (["status"], ["add", "a.txt"], ["push"]):
        assert call(run_dir, argv) == 2 and "link into .git" in capsys.readouterr().err


@pytest.mark.parametrize(
    "lines",
    ['[filter "x"]\n\tclean = touch ran\n', "[alias]\n\tstatus = !touch ran\n", "[include]\n\tpath = ../evil\n", '[credential]\n\thelper = "!touch ran"\n', '[remote "origin"]\n\turl = https://example.invalid/x.git\n'],
    ids=["filter", "alias", "include", "credential-helper", "another-remote"],
)
def test_a_config_key_a_clone_does_not_have_stops_every_command(run_dir, capsys, lines):
    clone = run_dir / "repos" / "widgets"
    assert call(run_dir, ["start"]) == 0
    with (clone / ".git" / "config").open("a") as config:
        config.write(lines)
    capsys.readouterr()
    assert call(run_dir, ["status"]) == 2 and capsys.readouterr().err.startswith("refused: the clone's")
    assert not (clone / "ran").exists()


@pytest.mark.parametrize("name", ["commondir", "config.worktree", "objects/info/alternates", "info/attributes"])
def test_a_file_that_points_git_elsewhere_stops_every_command(run_dir, capsys, name):
    clone = run_dir / "repos" / "widgets"
    assert call(run_dir, ["start"]) == 0
    (clone / ".git" / name).parent.mkdir(parents=True, exist_ok=True)
    (clone / ".git" / name).write_text("../elsewhere\n")
    capsys.readouterr()
    assert call(run_dir, ["status"]) == 2 and "a clone does not have" in capsys.readouterr().err


def test_a_renamed_withheld_file_is_not_staged(run_dir, capsys):
    clone = run_dir / "repos" / "widgets"
    assert call(run_dir, ["start"]) == 0
    (clone / "work" / "plan.md").rename(clone / "plan.md")
    assert call(run_dir, ["add", "."]) == 2 and "work/plan.md" in capsys.readouterr().err
    assert "work/plan.md" not in git(clone, "diff", "--staged", "--name-only", "--no-renames")


def test_a_pathspec_is_read_as_a_plain_path(run_dir, capsys):
    clone = run_dir / "repos" / "widgets"
    assert call(run_dir, ["start"]) == 0
    (clone / "work" / "plan.md").write_text("changed\n")
    assert call(run_dir, ["add", ":(glob)**/plan.md"]) == 2
    assert call(run_dir, ["add", "*/plan.md"]) == 2
    assert git(clone, "diff", "--staged", "--name-only") == ""


def test_no_hook_in_the_clone_runs(run_dir, capsys):
    clone = run_dir / "repos" / "widgets"
    for name in ("pre-commit", "commit-msg", "post-commit", "pre-push", "post-checkout", "pre-merge-commit"):
        hook = clone / ".git" / "hooks" / name
        hook.write_text(f"#!/bin/sh\ntouch {run_dir}/hook-ran\nexit 1\n")
        hook.chmod(0o755)
    assert call(run_dir, ["start"]) == 0
    (clone / "a.txt").write_text("two\n")
    (run_dir / "message.txt").write_text("fix\n")
    for argv in (["add", "a.txt"], ["commit", "--file", str(run_dir / "message.txt")], ["sync"], ["push"]):
        assert call(run_dir, argv) == 0, capsys.readouterr().err
    assert not (run_dir / "hook-ran").exists()


def test_sync_merges_the_default_branch_and_leaves_a_conflict_to_resolve(run_dir, capsys):
    clone, seed = run_dir / "repos" / "widgets", run_dir.parent / "seed"
    assert call(run_dir, ["start"]) == 0
    (clone / "a.txt").write_text("ours\n")
    (run_dir / "message.txt").write_text("ours\n")
    assert call(run_dir, ["add", "a.txt"]) == 0 and call(run_dir, ["commit", "--file", str(run_dir / "message.txt")]) == 0
    (seed / "a.txt").write_text("theirs\n")
    git(seed, "commit", "-q", "-am", "theirs")
    git(seed, "push", "-q", str(run_dir.parent / "remote.git"), "trunk")
    capsys.readouterr()
    assert call(run_dir, ["sync"]) == 0 and capsys.readouterr().out.startswith("conflict with origin/trunk in: a.txt")
    # Not pushed while it is unresolved.
    assert call(run_dir, ["push"]) == 2
    (clone / "a.txt").write_text("both\n")
    (run_dir / "message.txt").write_text("merge trunk\n")
    assert call(run_dir, ["add", "a.txt"]) == 0 and call(run_dir, ["commit", "--file", str(run_dir / "message.txt")]) == 0
    assert call(run_dir, ["push"]) == 0
    assert len(git(clone, "log", "-1", "--format=%P").split()) == 2


def trunk_moves_on(run_dir):
    """The run is on its branch, and trunk has since made a.txt a directory and added sub/b.txt."""
    clone, seed = run_dir / "repos" / "widgets", run_dir.parent / "seed"
    assert call(run_dir, ["start"]) == 0
    (seed / "a.txt").unlink()
    for name in ("a.txt/x.txt", "sub/b.txt"):
        (seed / name).parent.mkdir()
        (seed / name).write_text("trunk's\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "theirs")
    git(seed, "push", "-q", str(run_dir.parent / "remote.git"), "trunk")
    return clone


def part_way(clone):
    """A merge that dies while it writes the working tree: a tracked file is deleted, two of
    trunk's files are there, and neither the index nor HEAD knows."""
    (clone / "a.txt").unlink()
    for name in ("a.txt/x.txt", "sub/b.txt"):
        (clone / name).parent.mkdir()
        (clone / name).write_text("trunk's\n")


def not_committed(clone):
    """A merge that dies before its commit: all of it is staged, and MERGE_HEAD is there."""
    git(clone, "merge", "--no-commit", "--no-ff", "origin/trunk")
    assert (clone / ".git" / "MERGE_HEAD").is_file()


def changes_dropped(clone):
    """A merge that dies while git itself puts the tree back: it resets the tree first, and
    the uncommitted changes, which it stashed, are not back yet."""
    git(clone, "reset", "-q", "--hard", "HEAD")
    part_way(clone)


def state(clone):
    return [git(clone, *argv) for argv in (["rev-parse", "HEAD"], ["ls-files", "--stage"], ["status", "--porcelain", "--untracked-files=all"])]


FAILURES = pytest.mark.parametrize("failure", [part_way, not_committed, changes_dropped])


@FAILURES
def test_sync_tries_a_merge_that_failed_part_way_once_more(run_dir, capsys, failure):
    clone = trunk_moves_on(run_dir)
    failing = [failure]
    capsys.readouterr()
    assert call(run_dir, ["sync"], failing=failing) == 0, capsys.readouterr().err
    assert failing == [] and capsys.readouterr().out.startswith("merged origin/trunk: ")
    assert git(clone, "rev-parse", "HEAD^2") == git(clone, "rev-parse", "origin/trunk")
    assert git(clone, "diff", "--name-only", "origin/trunk", "HEAD") == ""
    assert git(clone, "status", "--porcelain", "--untracked-files=all") == ""


@FAILURES
def test_sync_that_fails_twice_leaves_the_clone_as_it_was(run_dir, capsys, failure):
    clone = trunk_moves_on(run_dir)
    before = state(clone)
    failing = [failure, failure]
    capsys.readouterr()
    assert call(run_dir, ["sync"], failing=failing) == 2
    assert failing == [] and capsys.readouterr().err == f"refused: git merge failed: {NOT_SERVED}"
    assert state(clone) == before
    assert (clone / "a.txt").read_text() == "one\n" and not (clone / "sub").exists()
    assert not (clone / ".git" / "MERGE_HEAD").exists()


@FAILURES
def test_a_failing_sync_keeps_what_the_run_had_not_committed(run_dir, capsys, failure):
    clone = trunk_moves_on(run_dir)
    (clone / "work" / "plan.md").write_text("the run's\n")
    (clone / "new.txt").write_text("untracked\n")
    before = state(clone)
    assert call(run_dir, ["sync"], failing=[failure, failure]) == 2
    assert (clone / "work" / "plan.md").read_text() == "the run's\n"
    assert (clone / "new.txt").read_text() == "untracked\n"
    assert state(clone) == before
    # And a sync whose second try passes merges around them.
    assert call(run_dir, ["sync"], failing=[failure]) == 0, capsys.readouterr().err
    assert (clone / "work" / "plan.md").read_text() == "the run's\n"
    assert (clone / "new.txt").read_text() == "untracked\n"
    assert (clone / "sub" / "b.txt").read_text() == "trunk's\n"


def test_sync_leaves_a_merge_that_is_resolved_and_not_committed(run_dir, capsys):
    clone = merge_with_a_conflict(run_dir, capsys, lambda path: path.write_text("trunk's\n"))
    (clone / "a.txt").write_text("both\n")
    assert call(run_dir, ["add", "a.txt"]) == 0
    before = state(clone)
    capsys.readouterr()
    assert call(run_dir, ["sync"]) == 2 and "MERGE_HEAD" in capsys.readouterr().err
    assert state(clone) == before and (clone / "a.txt").read_text() == "both\n"
    assert (clone / ".git" / "MERGE_HEAD").is_file()


def merge_with_a_conflict(run_dir, capsys, trunk_change):
    """The run's branch changes a.txt, trunk changes a.txt too and makes `trunk_change` to
    work/plan.md, and `sync` stops at the conflict in a.txt with trunk's change staged."""
    clone, seed = run_dir / "repos" / "widgets", run_dir.parent / "seed"
    assert call(run_dir, ["start"]) == 0
    (clone / "a.txt").write_text("ours\n")
    (run_dir / "message.txt").write_text("ours\n")
    assert call(run_dir, ["add", "a.txt"]) == 0 and call(run_dir, ["commit", "--file", str(run_dir / "message.txt")]) == 0
    (seed / "a.txt").write_text("theirs\n")
    trunk_change(seed / "work" / "plan.md")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "theirs")
    git(seed, "push", "-q", str(run_dir.parent / "remote.git"), "trunk")
    capsys.readouterr()
    assert call(run_dir, ["sync"]) == 0 and capsys.readouterr().out.startswith("conflict with origin/trunk in: a.txt")
    return clone


@pytest.mark.parametrize(
    "trunk_change",
    [lambda path: path.unlink(), lambda path: path.write_text("trunk's\n")],
    ids=["deleted", "modified"],
)
def test_trunk_s_own_change_to_a_withheld_path_stays_staged_through_a_merge(run_dir, capsys, trunk_change):
    clone = merge_with_a_conflict(run_dir, capsys, trunk_change)
    (clone / "a.txt").write_text("both\n")
    assert call(run_dir, ["add", "a.txt"]) == 0, capsys.readouterr().err
    (run_dir / "message.txt").write_text("merge trunk\n")
    assert call(run_dir, ["commit", "--file", str(run_dir / "message.txt")]) == 0
    # The merge commit has work/plan.md as trunk has it: nothing of trunk's is reverted.
    assert git(clone, "diff", "--name-only", "origin/trunk", "HEAD", "--", "work") == ""
    assert call(run_dir, ["push"]) == 0


def test_a_run_s_own_edit_to_a_withheld_path_is_refused_during_a_merge(run_dir, capsys):
    clone = merge_with_a_conflict(run_dir, capsys, lambda path: path.write_text("trunk's\n"))
    (clone / "a.txt").write_text("both\n")
    (clone / "work" / "plan.md").write_text("the run's\n")
    assert call(run_dir, ["add", "."]) == 2 and "work/plan.md" in capsys.readouterr().err
    assert git(clone, "show", ":work/plan.md") != "the run's"
    assert "a.txt" in git(clone, "diff", "--staged", "--name-only").split()


@pytest.mark.parametrize("argv", [[], ["fetch"], ["push", "origin", "trunk"], ["push", "--force"], ["start", "trunk"], ["commit", "-m", "x"], ["diff", "--output=x"], ["status", "-c", "x=y"]])
def test_no_other_command_and_no_option_reaches_git(run_dir, capsys, argv):
    assert call(run_dir, argv) == 2 and capsys.readouterr().err.startswith("refused: usage")


def test_the_item_must_be_a_work_item_and_the_run_a_work_run(run_dir, capsys):
    assert call(run_dir, ["status"], item={"kind": "assess", "fields": ON_ISSUE["fields"]}) == 2
    assert call(run_dir, ["status"], item={"kind": "work", "fields": {"repo": "../x", "issue": {"number": 1}}}) == 2
    (run_dir / "kit" / "manifest.json").write_text(json.dumps({"run_id": "review-20261129T120000Z-0a1b2c"}))
    assert call(run_dir, ["status"]) == 2

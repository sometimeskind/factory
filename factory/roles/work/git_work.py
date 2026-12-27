"""The work run's git writes (#3001, "Stages: contracts and credentials").

A work run's token may push to its one repository, and the run reads text that is not all
its author's. Plain `git` is denied to every role, since an allow rule on it also matches
options that run a program (`factory/orchestrator/git_read.py`). So the role allows this
script, which changes the one clone the run's item names and pushes one branch:

    python3 kit/role/git_work.py start
        Fetch, and put the clone on the run's branch: the pull request's branch for a
        continuation item, `fix/loop-<issue>` for an issue's item (from the remote branch
        when it is there, else from the default branch). A local branch the directory
        already has is kept, fast-forwarded when it is only behind the remote branch.
        Prints the branch and its base, and when the two branches have diverged.
    python3 kit/role/git_work.py status
    python3 kit/role/git_work.py diff [--staged]
    python3 kit/role/git_work.py add <path>…        (with what was deleted under a path)
    python3 kit/role/git_work.py restore <path>…    (the working tree back to the commit)
    python3 kit/role/git_work.py rm <path>…         (a tracked file deleted, and staged so)
    python3 kit/role/git_work.py commit --file message.txt
        Commit what is staged, with the file as the message and the run's trailer.
    python3 kit/role/git_work.py sync
        Fetch and merge the default branch into the run's branch. A conflict is left in
        the working tree: resolve it, `add`, `commit`. A merge that fails otherwise (the
        clone is partial, so it fetches while it runs) is undone, with what was not committed
        kept, and tried once more.
    python3 kit/role/git_work.py push
        Push the run's branch to the branch of the same name, and nowhere else. Never
        forced: the branch is only ever added to (`sync` merges, nothing rebases).

Nothing else of git is reachable: no option, no remote, no ref is an argument. A path is
inside the clone, never under `.git/`, and never under a directory the factory's runs do
not write (WITHHELD, and WORKFLOWS unless the kit's manifest allows it). git runs with no
hook, no pager, no editor, no signing and no filesystem monitor, so nothing in the clone is
run by it.

The clone and the branch are never arguments: they come from `kit/item.json`, beside this
file's directory, which the unit mounts read-only. Standard library only; `git` and `gh` are
the unit's, with the run's token.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/([A-Za-z0-9_][A-Za-z0-9._-]{0,99})")
BRANCH = re.compile(r"fix/loop-[1-9][0-9]{0,8}")
DEFAULT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
RUN_ID = re.compile(r"work-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}")
# Work docs and agent lessons are an interactive session's to write.
WITHHELD = ("work", "docs/_agent")
# Withheld too, unless the manifest says the run's token may push it (homelab#4109): a workflow
# on a branch runs before any review, so only a repo whose Actions secrets were checked is listed.
WORKFLOWS = ".github/workflows"
MESSAGE_MAX = 5000
# The App's identity, as its interactive sessions commit.
# The clone's own config, as `git clone --filter=blob:none` and this script's `switch` leave
# it. The run's Write tool could reach it through a symlink the repository itself holds, and
# a key outside this list can run a program (a filter, a credential helper, an alias, an
# include), so any other key refuses every command.
CONFIG_KEYS = re.compile(
    r"core\.(repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|precomposeunicode)"
    r"|remote\.origin\.(url|fetch|promisor|partialclonefilter)"
    r"|branch\.[a-z0-9/._-]+\.(remote|merge)"
    r"|extensions\.partialclone"
)
REMOTE = "https://github.com/{repo}.git"
AUTHOR = ("sometimeskind-pilot[bot]", "341599776+sometimeskind-pilot[bot]@users.noreply.github.com")
SAFE = [
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=false",
    "-c", "core.pager=cat",
    "-c", "core.editor=true",
    "-c", "commit.gpgsign=false",
    "-c", "merge.ff=false",
    "-c", "protocol.file.allow=never",
    "-c", "core.attributesFile=/dev/null",
    "-c", "diff.renames=false",
    "-c", f"user.name={AUTHOR[0]}",
    "-c", f"user.email={AUTHOR[1]}",
]  # fmt: skip


class Refused(Exception):
    """What the script will not do, said in a line."""


def _run(argv: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(argv, cwd=cwd, check=False, capture_output=True, text=True, timeout=600)


class Work:
    """The run's clone and branch, read from its item."""

    def __init__(self, kit: Path, root: Path, run=_run):
        self.run = run
        try:
            item = json.loads((kit / "item.json").read_text())
            manifest = json.loads((kit / "manifest.json").read_text())
        except (OSError, ValueError) as exc:
            raise Refused(f"the kit can't be read ({type(exc).__name__})") from exc
        fields = item.get("fields") if isinstance(item, dict) else None
        if not isinstance(fields, dict) or item.get("kind") != "work":
            raise Refused("this item is not a work item")
        self.run_id = manifest.get("run_id") if isinstance(manifest, dict) else None
        if not isinstance(self.run_id, str) or not RUN_ID.fullmatch(self.run_id):
            raise Refused("the manifest names no work run")
        # Only `true` itself allows it: a manifest without the key withholds the workflows.
        self.withheld = WITHHELD if manifest.get("workflows") is True else (*WITHHELD, WORKFLOWS)
        self.repo = fields.get("repo")
        named = REPO.fullmatch(self.repo) if isinstance(self.repo, str) else None
        if not named:
            raise Refused("the item's repo is not a repo")
        self.clone = root / "repos" / named.group(1)
        if not (self.clone / ".git").is_dir():
            raise Refused(f"repos/{named.group(1)} is not a clone")
        self._untampered()
        issue, number = fields.get("issue"), fields.get("number")
        if isinstance(issue, dict) and _positive(issue.get("number")):
            self.pull_request, self.branch = None, f"fix/loop-{issue['number']}"
            follows = fields.get("follows")
            self.follows = follows.get("number") if isinstance(follows, dict) and _positive(follows.get("number")) else None
        elif _positive(number):
            self.pull_request, self.branch, self.follows = number, None, None
        else:
            raise Refused("the item names no issue and no pull request")

    def _untampered(self) -> None:
        """Nothing in the working tree leads into `.git/` or out of the clone, and the
        clone's config holds only what a clone has. Checked before any git command runs."""
        clone = self.clone.resolve()
        for directory, names, files in os.walk(clone):
            if Path(directory) == clone and ".git" in names:
                names.remove(".git")
            for name in (*names, *files):
                path = Path(directory) / name
                if path.is_symlink():
                    target = path.resolve()
                    # A link to the clone itself (or above it) would reach `.git/` by another
                    # name, which the role's deny rule on `repos/*/.git/**` does not match.
                    if target == clone or clone not in target.parents or target == clone / ".git" or clone / ".git" in target.parents:
                        raise Refused(f"{path.relative_to(clone)} is a link into .git or out of the clone: nothing runs while it is there")
        # What would point git at another config or object store.
        for name in ("commondir", "config.worktree", "objects/info/alternates", "info/attributes"):
            if (clone / ".git" / name).exists() or (clone / ".git" / name).is_symlink():
                raise Refused(f".git/{name} is there, which a clone does not have: nothing runs")
        if not (clone / ".git").is_dir() or (clone / ".git").is_symlink():
            raise Refused("the clone's .git is not a plain directory")
        config = clone / ".git" / "config"
        if config.is_symlink() or not config.is_file():
            raise Refused("the clone's config is not a plain file")
        # `--file` reads this one file and follows no include.
        listed = self.run(["git", "config", "--file", str(config), "--null", "--list"], cwd=clone)
        if listed.returncode != 0:
            raise Refused("the clone's config can't be read")
        for entry in filter(None, listed.stdout.split("\0")):
            key, _, value = entry.partition("\n")
            if not CONFIG_KEYS.fullmatch(key):
                raise Refused(f"the clone's config holds {key}, which a clone does not: nothing runs")
            if key == "remote.origin.url" and value != REMOTE.format(repo=self.repo):
                raise Refused("the clone's remote is not the item's repository")

    def git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        done = self.run(["git", "--literal-pathspecs", *SAFE, *args], cwd=self.clone)
        if check and done.returncode != 0:
            raise Refused(f"git {args[0]} failed: {(done.stderr or done.stdout).strip()[:500]}")
        return done

    def default(self) -> str:
        head = self.git("symbolic-ref", "--short", "refs/remotes/origin/HEAD").stdout.strip()
        name = head.removeprefix("origin/")
        if not DEFAULT.fullmatch(name) or BRANCH.fullmatch(name):
            raise Refused("the clone's default branch can't be told")
        return name

    def its_branch(self) -> str:
        """The run's branch. A continuation item names a pull request: its branch is asked
        of GitHub once, by `start`, and is the clone's own branch from then on."""
        if self.branch is None:
            done = self.run(
                ["gh", "pr", "view", str(self.pull_request), "--repo", self.repo, "--json", "headRefName,state,isCrossRepository"]
            )
            if done.returncode != 0:
                raise Refused(f"gh pr view failed: {done.stderr.strip()[:300]}")
            found = json.loads(done.stdout)
            if found.get("state") != "OPEN" or found.get("isCrossRepository"):
                raise Refused(f"{self.repo}#{self.pull_request} is not an open pull request of this repo")
            self.branch = str(found.get("headRefName"))
        if not BRANCH.fullmatch(self.branch):
            raise Refused(f"{self.branch} is not a branch of the factory's (fix/loop-<issue>)")
        return self.branch

    def on_its_branch(self) -> str:
        current = self.git("symbolic-ref", "--short", "HEAD").stdout.strip()
        if not BRANCH.fullmatch(current) or (self.branch is not None and current != self.branch):
            raise Refused("the clone is not on the run's branch: run `start` first")
        return current

    def paths(self, given: list[str]) -> list[str]:
        if not given:
            raise Refused("name at least one path")
        clone = self.clone.resolve()
        kept = []
        for text in given:
            path = Path(text)
            if text.startswith("-") or any(ord(char) < 32 for char in text) or path.is_absolute() or ".." in path.parts:
                raise Refused(f"{text!r} is not a path in the clone")
            relative = path.as_posix()
            if ".git" in path.parts:
                raise Refused(f"{text} is git's own")
            # No symlinked directory leads git out of the clone.
            parent = (clone / path).parent.resolve() if path.parts else clone
            if parent != clone and clone not in parent.parents:
                raise Refused(f"{text} is outside the clone")
            for withheld in self.withheld:
                if relative == withheld or relative.startswith(f"{withheld}/"):
                    raise Refused(f"{withheld}/ is not a work run's to change")
            kept.append(relative)
        return kept


def _positive(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_ancestor(work: Work, older: str, newer: str) -> bool:
    return work.git("merge-base", "--is-ancestor", older, newer, check=False).returncode == 0


def start(work: Work) -> str:
    branch = work.its_branch()
    work.git("fetch", "--quiet", "--prune", "origin")
    default = work.default()
    remote = work.git("rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}", check=False).returncode == 0
    local = work.git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0
    # The issue's next pull request, in a directory that made the one before: that one is
    # merged and its branch gone from the remote, so the branch begins again, once (the
    # mark keeps a later start of the same item from dropping what it has committed since).
    mark = work.clone / ".git" / "factory-follows"
    if local and not remote and work.follows is not None and (not mark.is_file() or mark.read_text().strip() != str(work.follows)):
        work.git("switch", "--quiet", "--discard-changes", "--force-create", branch, "--no-track", f"origin/{default}")
        mark.write_text(f"{work.follows}\n")
        return f"branch {branch} (begun again from origin/{default}, after #{work.follows}), default branch {default}"
    if local:
        # A resumed run: the branch is as the agent left it, unless another run or a review
        # pushed to the remote branch since and the local one is only behind it (#4151):
        # then it is fast-forwarded, or the run's next push would be refused. A local branch
        # that has diverged keeps its commits, and the line says so.
        work.git("switch", "--quiet", branch)
        if remote:
            ours = work.git("rev-parse", "--verify", f"refs/heads/{branch}").stdout.strip()
            theirs = work.git("rev-parse", "--verify", f"refs/remotes/origin/{branch}").stdout.strip()
            if ours != theirs and _is_ancestor(work, f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
                done = work.git("merge", "--quiet", "--ff-only", "--no-verify", f"refs/remotes/origin/{branch}", check=False)
                if done.returncode == 0:
                    return f"branch {branch} (as this directory had it, fast-forwarded to origin/{branch}), default branch {default}"
                return f"branch {branch} (as this directory had it, behind origin/{branch} and not fast-forwarded: {(done.stderr or done.stdout).strip()[:300]}), default branch {default}"
            if ours != theirs and not _is_ancestor(work, f"refs/remotes/origin/{branch}", f"refs/heads/{branch}"):
                return f"branch {branch} (as this directory had it, diverged from origin/{branch}: left as it was, and a push is refused until the two are merged), default branch {default}"
        return f"branch {branch} (as this directory had it), default branch {default}"
    if remote:
        work.git("switch", "--quiet", "--create", branch, "--track", f"origin/{branch}")
        return f"branch {branch} (from the remote branch), default branch {default}"
    if work.pull_request is not None:
        raise Refused(f"the pull request's branch {branch} is not on the remote")
    work.git("switch", "--quiet", "--create", branch, "--no-track", f"origin/{default}")
    return f"branch {branch} (new, from origin/{default}), default branch {default}"


def status(work: Work) -> str:
    return work.git("status", "--short", "--branch").stdout.rstrip()


def diff(work: Work, staged: bool) -> str:
    args = ["diff", "--no-ext-diff", "--no-textconv", "--no-color"]
    return work.git(*args, *(["--staged"] if staged else [])).stdout.rstrip()


def add(work: Work, given: list[str]) -> str:
    work.on_its_branch()
    paths = work.paths(given)
    work.git("add", "--all", "--", *paths)
    staged = work.git("diff", "--staged", "--name-only", "--no-renames", "--no-ext-diff").stdout.split("\n")
    # A directory's add may have swept a withheld path in: nothing the run changed of those
    # is ever staged.
    swept = [name for name in staged if name and any(name == w or name.startswith(f"{w}/") for w in work.withheld)]
    if swept:
        # A merge of the default branch (`sync`) stages that branch's own changes to them (a
        # `work/` file it deleted): those stay, or the merge commit would revert them. Only a
        # path staged otherwise than `origin/<default>` has it is the run's change. The
        # pathspecs are the withheld directories, so the two lists name a path alike.
        theirs = work.git("diff", "--staged", "--name-only", "--no-renames", "--no-ext-diff", f"origin/{work.default()}", "--", *work.withheld)
        changed = set(theirs.stdout.split("\n"))
        swept = [name for name in swept if name in changed]
    if swept:
        work.git("reset", "--quiet", "--", *swept)
        raise Refused(f"not staged, a work run does not change them: {', '.join(swept[:5])}")
    return f"staged {len([name for name in staged if name])} file(s)"


def restore(work: Work, given: list[str]) -> str:
    work.on_its_branch()
    paths = work.paths(given)
    work.git("restore", "--staged", "--worktree", "--source=HEAD", "--", *paths)
    return f"restored {len(paths)} path(s)"


def rm(work: Work, given: list[str]) -> str:
    """Delete tracked files from the working tree and stage it (#4110): the run's Write and
    Edit tools can only write a file. Never recursive, so a directory, which could hold a
    withheld path, is refused by git itself."""
    work.on_its_branch()
    paths = work.paths(given)
    # Every path is checked before any is deleted, so a refusal changes nothing.
    for path in paths:
        if work.git("ls-files", "--error-unmatch", "--", path, check=False).returncode != 0:
            raise Refused(f"{path} is not tracked: nothing to delete")
    work.git("rm", "--quiet", "--", *paths)
    return f"removed {len(paths)} path(s)"


def commit(work: Work, message_path: Path) -> str:
    work.on_its_branch()
    try:
        message = message_path.read_text()
    except (OSError, ValueError) as exc:
        raise Refused(f"{message_path.name}: can't be read ({type(exc).__name__})") from exc
    if not message.strip() or len(message) > MESSAGE_MAX:
        raise Refused(f"the message is empty or over {MESSAGE_MAX} characters")
    if any(ord(char) < 32 and char not in "\n\t" for char in message):
        raise Refused("the message holds a control character")
    whole = f"{message.strip()}\n\nFactory-Run: {work.run_id}\n"
    work.git("commit", "--quiet", "--no-verify", "--cleanup=verbatim", f"--message={whole}")
    return "committed " + work.git("rev-parse", "HEAD").stdout.strip()


class Before:
    """The clone as it is before a merge of `other`, to put back when the merge fails part
    way (homelab#4611): HEAD, the index, and every file the merge could change. Those are the
    files HEAD and `other` have differently (renames are off, so a merge writes no other
    path), and the run's uncommitted ones, which git may stash and reset. They are kept as
    bytes: git could need the remote again to write them."""

    def __init__(self, work: Work, other: str):
        self.work = work
        self.head = work.git("rev-parse", "HEAD").stdout.strip()
        names = ["diff", "--name-only", "-z", "--no-renames", "--no-ext-diff"]
        listed = work.git(*names, "HEAD", other, "--").stdout + work.git(*names, "HEAD", "--").stdout
        self.files = {path: self._file(path) for path in listed.split("\0") if path}
        self.index = work.clone / ".git" / "index"
        self.staged = self.index.read_bytes()

    def _file(self, path: str) -> tuple[int | None, bytes] | None:
        """A file's mode and bytes, or None and a link's target. None when no file is there:
        a directory is none, nor is what a linked directory leads to."""
        clone, at = self.work.clone, self.work.clone / path
        if any((clone / parent).is_symlink() for parent in list(Path(path).parents)[:-1]):
            return None
        if at.is_symlink():
            return None, os.fsencode(os.readlink(at))
        return (at.stat().st_mode & 0o777, at.read_bytes()) if at.is_file() else None

    def put_back(self) -> None:
        clone = self.work.clone
        changed = {path: was for path, was in self.files.items() if self._file(path) != was}
        # What the merge wrote goes first, with the directories it made: a file may have been
        # where one of them is.
        for path in changed:
            if self._file(path) is not None:
                (clone / path).unlink()
        for path in self.files:
            for parent in list(Path(path).parents)[:-1]:
                try:
                    (clone / parent).rmdir()
                except OSError:
                    continue  # not empty, or not there
        for path, was in changed.items():
            if was is None:
                continue
            at, (mode, held) = clone / path, was
            at.parent.mkdir(parents=True, exist_ok=True)
            if mode is None:
                at.symlink_to(os.fsdecode(held))
            else:
                at.write_bytes(held)
                at.chmod(mode)
        self.index.write_bytes(self.staged)
        # Without this a later commit would record the merge with none of its changes.
        self.work.git("merge", "--quit")
        self.work.git("reset", "--quiet", "--soft", self.head)


def sync(work: Work) -> str:
    work.on_its_branch()
    default = work.default()
    work.git("fetch", "--quiet", "origin")
    # With a merge the run has not committed yet, git refuses to begin another and changes
    # nothing: that merge is the run's, so it is neither put back nor tried again.
    before = None if (work.clone / ".git" / "MERGE_HEAD").exists() else Before(work, f"origin/{default}")
    for _ in range(1 if before is None else 2):
        done = work.git("merge", "--no-edit", "--no-verify", f"origin/{default}", check=False)
        if done.returncode == 0:
            return f"merged origin/{default}: " + work.git("rev-parse", "HEAD").stdout.strip()
        # Read from the index alone: a `git diff` here could need a blob the clone does not have.
        listed = work.git("ls-files", "--unmerged").stdout.splitlines()
        unmerged = list(dict.fromkeys(line.partition("\t")[2] for line in listed))
        if unmerged:
            return f"conflict with origin/{default} in: {', '.join(unmerged)}\nresolve each, then add and commit"
        if before is not None:
            before.put_back()
    raise Refused(f"git merge failed: {(done.stderr or done.stdout).strip()[:500]}")


def push(work: Work) -> str:
    branch = work.on_its_branch()
    if work.git("status", "--porcelain").stdout.strip():
        raise Refused("the working tree has changes that are not committed")
    work.git("push", "--quiet", "--no-verify", "origin", f"refs/heads/{branch}:refs/heads/{branch}")
    return f"pushed {branch} at " + work.git("rev-parse", "HEAD").stdout.strip()


def main(argv: list[str], kit: Path = KIT, root: Path | None = None, run=_run) -> int:
    command, rest = (argv[0], argv[1:]) if argv else ("", [])
    try:
        work = Work(kit, root or Path.cwd(), run)
        if command in ("start", "status", "sync", "push") and not rest:
            said = {"start": start, "status": status, "sync": sync, "push": push}[command](work)
        elif command == "diff" and rest in ([], ["--staged"]):
            said = diff(work, bool(rest))
        elif command == "add":
            said = add(work, rest)
        elif command == "restore":
            said = restore(work, rest)
        elif command == "rm":
            said = rm(work, rest)
        elif command == "commit" and len(rest) == 2 and rest[0] == "--file":
            said = commit(work, Path(rest[1]))
        else:
            raise Refused("usage: start | status | diff [--staged] | add <path>… | restore <path>… | rm <path>… | commit --file <file> | sync | push")
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(said)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""A run's git reads (#3229): seven verbs on a clone, with the options on a list.

A role's settings used to allow `git -C repos/* <verb> *`. That pattern also matches options
that run a program: `-c diff.external=<cmd>` before the verb (the `*` after `repos/` matches
spaces), `git grep -O<cmd>`, `--ext-diff`, `--output=<file>`. Seen live on 2026-11-28: under
the review role's settings `git -C repos/homelab -c diff.external=echo diff HEAD~1 HEAD` ran
echo. A deny list can't close it, since git takes any unambiguous abbreviation of a long
option (`--open-files`, `--op`) and clusters short ones.

So a role allows this script instead, and denies `git` itself:

    python3 kit/check/git_read.py <clone> <verb> [<arguments>]
    python3 kit/check/git_read.py homelab show --stat --format=%cI <sha>
    python3 kit/check/git_read.py homelab merge-base --is-ancestor <a> <b>

- `<clone>` is a directory under `repos/` in the working directory.
- `<verb>` is one of VERBS. Nothing goes before it: no global option reaches git.
- Every argument that starts with `-` is an option on the verb's list, spelled in full: no
  abbreviation, no cluster (`-nO…`), nothing unknown. A listed option that takes a value
  takes it attached (`--format=%h`, `-n5`, `-U3`) or, for the short ones, as the next
  argument (`-n 5`, `-e <pattern>`). After `--` everything is a path.
- git runs with no pager, no external diff and no textconv.

It prints git's output and exits with git's status (`merge-base --is-ancestor` answers with
it), or prints `refused: …` and exits 2. Standard library only, and it stands alone: the
runner copies it into each run's kit beside the result check.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

CLONE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}")

# What shows a commit or a diff: shared by log, show and diff.
_FORMAT_FLAGS = {
    "--stat", "--numstat", "--shortstat", "--summary", "--raw", "--name-only", "--name-status",
    "--patch", "-p", "--no-patch", "-s", "--oneline", "--abbrev-commit", "--no-abbrev-commit",
    "--no-color", "--find-renames", "-M", "--find-copies", "-C", "--ignore-all-space", "-w",
    "--ignore-space-change", "-b", "--ignore-blank-lines", "--word-diff", "--minimal",
    "--patience", "--histogram", "--full-index", "--binary", "--text", "-a", "-R", "--cc", "-c",
    "-m", "--no-renames", "--compact-summary", "--patch-with-stat", "--check", "--exit-code",
    "--quiet", "-q", "--function-context", "-W", "--pickaxe-regex", "--pickaxe-all",
}
_FORMAT_VALUES = {
    "--format", "--pretty", "--date", "--unified", "--diff-filter", "--abbrev", "--stat",
    "--word-diff", "--color", "--inter-hunk-context", "--find-renames", "--diff-algorithm",
}
# Short options whose value is attached or the next argument.
_FORMAT_SHORT = {"-U", "-S", "-G"}
_LOG_FLAGS = {
    "--first-parent", "--merges", "--no-merges", "--reverse", "--follow", "--all", "--graph",
    "--decorate", "--no-decorate", "--topo-order", "--date-order", "--ancestry-path",
    "--full-history", "--simplify-merges", "--no-walk", "--left-right", "--cherry-pick",
    "--branches", "--tags", "--remotes", "--boundary", "--source", "--regexp-ignore-case", "-i",
    "--extended-regexp", "-E", "--fixed-strings", "-F", "--all-match", "--invert-grep",
    "--show-signature", "--parents", "--children",
}
_LOG_VALUES = {
    "--max-count", "--skip", "--since", "--after", "--until", "--before", "--author",
    "--committer", "--grep", "--min-parents", "--max-parents", "--decorate", "--branches",
    "--tags", "--remotes", "--glob", "--exclude",
}


class Verb:
    def __init__(self, flags=(), values=(), short=(), dash_number=False, hardening=()):
        # Options that stand alone; long options that take `=<value>`; short options whose
        # value is attached or the next argument; whether `-<number>` is an option.
        self.flags, self.values, self.short = frozenset(flags), frozenset(values), frozenset(short)
        self.dash_number, self.hardening = dash_number, tuple(hardening)


_NO_PROGRAM = ("--no-ext-diff", "--no-textconv")
VERBS = {
    "log": Verb(_FORMAT_FLAGS | _LOG_FLAGS, _FORMAT_VALUES | _LOG_VALUES, _FORMAT_SHORT | {"-n", "-L"}, True, _NO_PROGRAM),
    "show": Verb(_FORMAT_FLAGS | {"--first-parent"}, _FORMAT_VALUES, _FORMAT_SHORT, False, _NO_PROGRAM),
    "diff": Verb(_FORMAT_FLAGS | {"--cached", "--staged", "--merge-base"}, _FORMAT_VALUES, _FORMAT_SHORT, False, _NO_PROGRAM),
    "merge-base": Verb({"--is-ancestor", "--all", "-a", "--octopus", "--independent", "--fork-point"}),
    "rev-parse": Verb(
        {"--verify", "--quiet", "-q", "--short", "--abbrev-ref", "--symbolic", "--symbolic-full-name", "--all",
         "--branches", "--tags", "--remotes", "--show-toplevel", "--is-inside-work-tree", "--not"},
        {"--short", "--abbrev-ref", "--default"},
    ),
    "grep": Verb(
        {"-n", "--line-number", "-i", "--ignore-case", "-l", "--files-with-matches", "--name-only", "-L",
         "--files-without-match", "-c", "--count", "-w", "--word-regexp", "-v", "--invert-match", "-h", "-H",
         "-E", "--extended-regexp", "-F", "--fixed-strings", "-P", "--perl-regexp", "-G", "--basic-regexp",
         "-I", "-a", "--text", "--heading", "--break", "-o", "--only-matching", "-q", "--quiet", "--all-match",
         "--and", "--or", "--not", "(", ")", "--full-name", "--no-color", "--column", "-p", "--show-function",
         "-W", "--function-context", "--cached"},
        {"--max-depth", "--max-count", "--color", "--context", "--after-context", "--before-context", "--threads"},
        {"-e", "-A", "-B", "-C", "-m"},
        True,
        # No hardening option: grep reads none after its pattern, and --textconv (off by
        # default) is not on the list.
    ),
    "ls-tree": Verb(
        {"-r", "-t", "-d", "-l", "--long", "-z", "--name-only", "--name-status", "--object-only", "--full-name", "--full-tree"},
        {"--abbrev", "--format"},
    ),
}


class Refused(Exception):
    pass


def checked(verb: str, arguments: list[str]) -> list[str]:
    """The arguments as git gets them, or Refused with the first one that is not on the
    verb's list. The verb's own hardening options go last among the options (before `--`),
    so nothing given before them can undo them."""
    spec = VERBS[verb]
    index, paths_from = 0, len(arguments)
    while index < len(arguments):
        arg = arguments[index]
        index += 1
        if arg == "--":
            paths_from = index - 1
            break
        if not arg.startswith("-") or arg == "-":
            continue
        if arg in spec.flags:
            continue
        if arg.startswith("--"):
            name, eq, _ = arg.partition("=")
            if eq and name in spec.values:
                continue
            raise Refused(f"{arg.partition('=')[0]} is not an option `{verb}` takes here; options are spelled in full, and a long option's value is attached with =")
        if spec.dash_number and re.fullmatch(r"-[0-9]{1,6}", arg):
            continue
        if arg[:2] in spec.short:
            if len(arg) == 2:
                if index >= len(arguments):
                    raise Refused(f"{arg} needs a value")
                # The next argument is its value. Only a grep pattern may start with a dash:
                # git reads some short options' values attached only (-U), and would take
                # a dashed "value" for an option of its own.
                if arguments[index].startswith("-") and not (verb == "grep" and arg == "-e"):
                    raise Refused(f"the value of {arg} starts with a dash: attach it, as {arg}<value>")
                index += 1
            continue
        raise Refused(f"{arg} is not an option `{verb}` takes here; short options are given one at a time")
    return [*arguments[:paths_from], *spec.hardening, *arguments[paths_from:]]


def command(clone: str, verb: str, arguments: list[str], repos: Path) -> list[str]:
    if not CLONE.fullmatch(clone) or not (repos / clone).is_dir():
        raise Refused(f"{clone!r} is not a clone under repos/")
    if verb not in VERBS:
        raise Refused(f"{verb!r} is not one of {', '.join(sorted(VERBS))}")
    return [
        "git", "--no-pager", "-c", "core.pager=cat", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
        "-C", str(repos / clone), verb, *checked(verb, arguments),
    ]  # fmt: skip


def main(argv: list[str], repos: Path | None = None, run=subprocess.run) -> int:
    if len(argv) < 2:
        print("usage: git_read.py <clone> <verb> [<arguments>]; verbs: " + ", ".join(sorted(VERBS)), file=sys.stderr)
        return 2
    try:
        line = command(argv[0], argv[1], argv[2:], repos or Path.cwd() / "repos")
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    env = {name: value for name, value in os.environ.items() if name not in ("GIT_EXTERNAL_DIFF", "GIT_DIFF_OPTS")}
    env.update(GIT_PAGER="cat", PAGER="cat", GIT_TERMINAL_PROMPT="0")
    return run(line, env=env, check=False).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

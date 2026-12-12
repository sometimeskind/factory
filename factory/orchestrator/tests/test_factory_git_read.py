"""A run's git reads (git_read.py): seven verbs on a clone, every option on a list. The
last tests run real git against a throwaway repo, with a program that would leave a file."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

from factory.orchestrator import git_read

SCRIPT = Path(git_read.__file__)


def line(*argv, repos):
    return git_read.command(argv[0], argv[1], list(argv[2:]), repos)


@pytest.fixture
def repos(tmp_path):
    (tmp_path / "repos" / "homelab").mkdir(parents=True)
    return tmp_path / "repos"


@pytest.mark.parametrize(
    "argv",
    [
        ("show", "--stat", "--format=%cI", "abc123"),
        ("show", "abc123:factory/README.md"),
        ("log", "--format=%h %cI %s", "abc..origin/HEAD", "--", "kubernetes/x"),
        ("log", "-n", "5", "--oneline"),
        ("log", "-5", "-n3", "--since=2026-11-01", "-S", "needle", "-Gneedle"),
        ("diff", "origin/trunk...abc123", "--name-only", "-U10"),
        ("diff", "abc", "def", "--", "-a-path-with-a-dash"),
        ("merge-base", "--is-ancestor", "abc", "def"),
        ("rev-parse", "--short=12", "--verify", "HEAD"),
        ("grep", "-n", "-i", "-e", "-Oecho", "abc123", "--", "factory"),
        ("grep", "-C", "3", "--max-depth=2", "needle", "abc123"),
        ("ls-tree", "-r", "--name-only", "abc123", "factory/"),
    ],
    ids=lambda argv: " ".join(argv[:3]),
)
def test_the_reads_the_roles_name_are_let_through(repos, argv):
    built = line("homelab", *argv, repos=repos)
    start = built.index(argv[0])
    assert built[:start] == ["git", "--no-pager", "-c", "core.pager=cat", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", str(repos / "homelab")]
    # Every argument reaches git, in order; only the hardening options are added.
    assert [arg for arg in built[start + 1 :] if arg not in ("--no-ext-diff", "--no-textconv")] == list(argv[1:])


def test_a_diffing_verb_gets_no_external_diff_and_no_textconv_last_among_its_options(repos):
    assert line("homelab", "diff", "--stat", "a", "b", "--", "p", repos=repos)[-7:] == ["--stat", "a", "b", "--no-ext-diff", "--no-textconv", "--", "p"]
    assert line("homelab", "show", "a", repos=repos)[-3:] == ["a", "--no-ext-diff", "--no-textconv"]
    # grep reads no option after its pattern, and textconv is off unless asked for.
    assert line("homelab", "grep", "x", "abc", repos=repos)[-3:] == ["grep", "x", "abc"]
    assert "--no-ext-diff" not in line("homelab", "merge-base", "a", "b", repos=repos)


@pytest.mark.parametrize(
    "argv",
    [
        ("grep", "-Oecho", "needle"),
        ("grep", "--open-files-in-pager=echo", "needle"),
        ("grep", "--open-files", "needle"),
        ("grep", "--op=echo", "needle"),
        ("grep", "-nOecho", "needle"),
        ("grep", "--no-index", "needle", "/etc"),
        ("grep", "-f", "/etc/passwd"),
        ("diff", "--ext-diff", "a", "b"),
        ("diff", "--ext", "a", "b"),
        ("diff", "--textconv", "a", "b"),
        ("grep", "--textconv", "needle"),
        ("diff", "--output=result.json", "a", "b"),
        ("diff", "--out=result.json", "a", "b"),
        ("diff", "--no-index", "/etc/hostname", "/etc/hosts"),
        ("diff", "-U", "--ext-diff", "a", "b"),
        ("log", "-n", "--ext-diff"),
        ("log", "--format", "%h"),
        ("show", "--exec-path=/tmp"),
        ("log", "-pO"),
        ("rev-parse", "--git-dir=/tmp"),
        ("ls-tree", "--output=x", "HEAD"),
    ],
    ids=lambda argv: " ".join(argv[:2]),
)
def test_an_option_that_runs_a_program_writes_a_file_or_is_abbreviated_is_refused(repos, argv):
    with pytest.raises(git_read.Refused):
        line("homelab", *argv, repos=repos)


@pytest.mark.parametrize(
    "argv",
    [
        ("-c", "diff.external=echo", "diff"),
        ("homelab", "-c", "diff.external=echo", "diff"),
        ("homelab -c diff.external=echo", "diff"),
        ("--git-dir=/tmp", "log"),
        ("../../etc", "log"),
        ("missing", "log"),
        ("homelab", "config", "--get", "user.name"),
        ("homelab", "fetch"),
        ("homelab", "push"),
        ("homelab", "commit"),
        ("homelab", "checkout", "x"),
    ],
    ids=lambda argv: " ".join(argv),
)
def test_no_global_option_no_other_clone_and_no_other_verb(repos, argv):
    with pytest.raises(git_read.Refused):
        git_read.command(argv[0], argv[1], list(argv[2:]), repos)


def test_a_refusal_is_one_line_and_status_2_and_git_is_not_run(repos, capsys):
    ran = []
    status = git_read.main(["homelab", "grep", "--open-files", "x"], repos=repos, run=lambda *a, **k: ran.append(a))
    assert status == 2 and ran == []
    assert capsys.readouterr().err.startswith("refused: --open-files is not an option `grep` takes here")
    assert git_read.main(["homelab"], repos=repos) == 2


# --- every listed option of every verb (#3229) ---


def _given_in_full():
    """Each listed option of each verb, in every form the script takes it."""
    for verb, spec in sorted(git_read.VERBS.items()):
        for flag in sorted(spec.flags):
            yield verb, (flag,)
        for name in sorted(spec.values):
            yield verb, (f"{name}=1",)
        for short in sorted(spec.short):
            yield verb, (f"{short}1",)
            yield verb, (short, "1")
        if spec.dash_number:
            yield verb, ("-5",)


def _not_as_listed():
    """Each listed option of each verb, in a form the script does not take: one letter
    short, a value where it takes none, no value where it needs one, a dashed next value,
    or another short option clustered on."""
    for verb, spec in sorted(git_read.VERBS.items()):
        for name in sorted(option for option in spec.flags | spec.values if option.startswith("--")):
            cut = name[:-1]
            if cut not in spec.flags:
                yield verb, (cut,)
            if cut not in spec.values:
                yield verb, (f"{cut}=1",)
            if name not in spec.values:
                yield verb, (f"{name}=1",)
            if name not in spec.flags:
                yield verb, (name,)
        for short in sorted(spec.short):
            if not (verb == "grep" and short == "-e"):
                yield verb, (short, "--ext-diff")
        for flag in sorted(spec.flags):
            if re.fullmatch(r"-[A-Za-z]", flag) and flag not in spec.short:
                yield verb, (f"{flag}Oecho",)


def _ids(case):
    return " ".join(case) if isinstance(case, tuple) else case


@pytest.mark.parametrize(("verb", "options"), list(_given_in_full()), ids=_ids)
def test_every_listed_option_of_every_verb_reaches_git_as_given(repos, verb, options):
    built = line("homelab", verb, *options, "abc", "--", "p", repos=repos)
    hardening = list(git_read.VERBS[verb].hardening)
    assert built == [
        "git", "--no-pager", "-c", "core.pager=cat", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
        "-C", str(repos / "homelab"), verb, *options, "abc", *hardening, "--", "p",
    ]  # fmt: skip


@pytest.mark.parametrize(("verb", "options"), list(_not_as_listed()), ids=_ids)
def test_every_listed_option_of_every_verb_is_refused_in_any_other_form(repos, verb, options):
    with pytest.raises(git_read.Refused):
        line("homelab", verb, *options, "abc", repos=repos)


def test_the_option_lists_cover_every_verb_and_the_cases_are_not_empty():
    assert set(git_read.VERBS) == {"log", "show", "diff", "merge-base", "rev-parse", "grep", "ls-tree"}
    given = {verb for verb, _ in _given_in_full()}
    refused = {verb for verb, _ in _not_as_listed()}
    assert given == refused == set(git_read.VERBS)


# --- against real git ---


@pytest.fixture
def repo(tmp_path):
    clone = tmp_path / "repos" / "one"
    clone.mkdir(parents=True)
    env = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(clone)], check=True, env=env)
    for text in ("one\n", "one\ntwo needle\n"):
        (clone / "file.txt").write_text(text)
        subprocess.run(["git", "-C", str(clone), "add", "file.txt"], check=True, env=env)
        subprocess.run(["git", "-C", str(clone), *ident, "commit", "-q", "-m", "change"], check=True, env=env)
    return tmp_path, env


def script(cwd, env, *argv):
    return subprocess.run([sys.executable, str(SCRIPT), *argv], cwd=cwd, env=env, capture_output=True, text=True, check=False)


def test_the_reads_work_and_merge_base_answers_with_its_status(repo):
    cwd, env = repo
    assert "+two needle" in script(cwd, env, "one", "diff", "HEAD~1", "HEAD").stdout
    assert script(cwd, env, "one", "grep", "-n", "needle", "HEAD").stdout == "HEAD:file.txt:2:two needle\n"
    assert script(cwd, env, "one", "show", "HEAD:file.txt").stdout == "one\ntwo needle\n"
    assert script(cwd, env, "one", "merge-base", "--is-ancestor", "HEAD~1", "HEAD").returncode == 0
    assert script(cwd, env, "one", "merge-base", "--is-ancestor", "HEAD", "HEAD~1").returncode == 1


def test_an_external_diff_from_the_environment_or_the_repo_s_config_is_not_run(repo):
    cwd, env = repo
    marker = cwd / "ran"
    program = cwd / "program.sh"
    program.write_text(f"#!/bin/sh\ntouch {marker}\n")
    program.chmod(0o755)
    # What `-c diff.external=…` did under the old allow rule, from the two places left.
    subprocess.run(["git", "-C", str(cwd / "repos" / "one"), "config", "diff.external", str(program)], check=True, env=env)
    done = script(cwd, {**env, "GIT_EXTERNAL_DIFF": str(program)}, "one", "diff", "HEAD~1", "HEAD")
    assert "+two needle" in done.stdout and not marker.exists()
    # The same diff with plain git does run it: the fixture is a real one.
    subprocess.run(["git", "-C", str(cwd / "repos" / "one"), "diff", "HEAD~1", "HEAD"], check=False, env=env, capture_output=True)
    assert marker.exists()

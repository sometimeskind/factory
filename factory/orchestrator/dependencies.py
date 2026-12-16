"""A dependency PR's update type, and what that asks of the operator (#3001, "Dependency and
bot PRs" in work/3001-backlog-loop.md).

Decided from facts only, never from the PR's body:

- **Renovate**: its `update:<type>` label (`renovate.json`'s `addLabels`, homelab#3361).
  Renovate makes a grouped PR's type `major` when any upgrade in it is one
  (`generateBranchConfig`), so a group never reads as smaller than its largest bump. A PR
  with several such labels takes the largest.
- **Dependabot**: its title, `Bump <package> from <A> to <B>`, with A and B compared as
  semver: a leading `v` is dropped, and a suffix such as `-alpine` only when both sides
  carry the same one.
- **What can't be read counts as a major**: a Renovate PR with no `update:` label, a type
  Renovate names that is not a version step (`lockFileMaintenance`, `replacement`,
  `rollback`, `bump`), a Dependabot title that is not one `Bump … from … to …` (a grouped
  update), versions that are not numbers or carry different suffixes, or a step that does
  not go up.
- **A minor that touches a Dockerfile counts as a major**: a runtime base image's minor
  (`python:3.14-slim` to `3.15-slim`) changes the interpreter the code runs on.

A digest-only PR is `digest` (verdicts.dependency_digests): it needs no review. A Renovate
`digest`, `pin` or `pinDigest` that is not digest-only by that strict rule takes the patch
or minor path, as the design's table has it.
"""

import re

from .github import Issue, PullRequest
from .verdicts import dependency_digests

RENOVATE = "app/renovate"
DEPENDABOT = "app/dependabot"
# The label a `renovate.json` rule sets on a PR the operator holds: its review answers the
# rule's `description`, and it merges only on the operator's approval.
MANUAL_REVIEW = "manual-review"
UPDATE_LABEL = "update:"

# Renovate's update types that a review may pass on its own, with their order. Anything
# else Renovate names is read as a major.
_REVIEWABLE = {"patch": 0, "digest": 0, "pin": 0, "pinDigest": 0, "minor": 1}
_TITLE = re.compile(r"\b[Bb]ump (\S+) from (\S+) to (\S+)")
_VERSION = re.compile(r"v?(\d+(?:\.\d+)*)(.*)")
_DOCKERFILE = re.compile(r"(?:^|/)(?:Dockerfile|Containerfile)[^/]*$|\.(?:Dockerfile|Containerfile)$")

PATCH, MINOR, MAJOR, DIGEST = "patch", "minor", "major", "digest"


def _renovate(labels: frozenset[str]) -> str:
    types = [label.removeprefix(UPDATE_LABEL) for label in labels if label.startswith(UPDATE_LABEL)]
    if not types or any(kind not in _REVIEWABLE for kind in types):
        return MAJOR
    return MINOR if any(_REVIEWABLE[kind] == 1 for kind in types) else PATCH


def semver_step(before: str, after: str) -> str:
    """`patch`, `minor` or `major` between two version strings, `major` when they can't be
    compared."""
    old, new = _VERSION.fullmatch(before), _VERSION.fullmatch(after)
    if old is None or new is None or old.group(2) != new.group(2):
        return MAJOR
    a = [int(part) for part in old.group(1).split(".")]
    b = [int(part) for part in new.group(1).split(".")]
    width = max(len(a), len(b), 3)
    a, b = a + [0] * (width - len(a)), b + [0] * (width - len(b))
    if b <= a:
        return MAJOR
    if a[0] != b[0]:
        return MAJOR
    if a[1] != b[1]:
        return MINOR
    return PATCH


def _dependabot(title: str) -> str:
    found = _TITLE.findall(title)
    if len(found) != 1:
        return MAJOR
    _, before, after = found[0]
    return semver_step(before, after)


def update_type(pr: PullRequest) -> str:
    """`digest`, `patch`, `minor` or `major`. Only for a dependency bot's PR: anyone else's
    reads as `major`."""
    if dependency_digests(pr):
        return DIGEST
    if pr.author == RENOVATE:
        kind = _renovate(pr.labels)
    elif pr.author == DEPENDABOT:
        kind = _dependabot(pr.title)
    else:
        return MAJOR
    if kind == MINOR and any(_DOCKERFILE.search(path) for path in pr.files):
        return MAJOR
    return kind


def operator_approves(pr: PullRequest) -> str | None:
    """Why a dependency PR that is not digest-only merges only on the operator's approval of
    its head, or None when a passed review is enough: `major` (a major, an update type that
    can't be read or a runtime base image's minor) or `manual-review` (a `renovate.json`
    rule holds it)."""
    if MANUAL_REVIEW in pr.labels:
        return MANUAL_REVIEW
    if update_type(pr) == MAJOR:
        return MAJOR
    return None


# A repo's hold after an unhealthy bump (#3001, "Dependency and bot PRs"): the issue assess
# filed for the bump ends with this sentence (factory/roles/assess/issue.py, `file`), and while
# it is open no other bump in that repo starts, unless the operator lifts it with the label.
# The sentence is read only as a whole line, naming the same repo twice: issue.py refuses any
# text of a run's that holds its opening, so the line is the script's (the body is written
# from text the run read). A later `Intent revised` line after it keeps the hold.
HOLD_LIFTED = "hold-lifted"
_HOLD = re.compile(
    r"^Filed by the factory's assess stage for (?P<repo>[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100})#[0-9]+, "
    r"a dependency bump: the factory starts no other bump in (?P=repo) while this issue is open, "
    r"unless it carries the label `hold-lifted`\.$",
    re.MULTILINE,
)


def holding(issues: list[Issue], trusted_authors: frozenset[str]) -> list[tuple[str, Issue]]:
    """Each issue that holds a repo's bumps, as (the held repo, the issue): open, by a trusted
    author (the factory files them as its App), with the hold's sentence as one whole line,
    and without `hold-lifted`."""
    found = []
    for issue in issues:
        if not issue.is_open or issue.author not in trusted_authors or HOLD_LIFTED in issue.labels:
            continue
        lines = list(_HOLD.finditer(issue.body or ""))
        # One line, and the script's: two mean text that was not.
        if len(lines) == 1:
            found.append((lines[0]["repo"], issue))
    return found


# An open bump's fix in flight (#3458): the issue assess filed for a dependency PR that was still
# open (a block answered Fix first, or red CI) ends with issue.py's plain line naming the PR.
# Read, as the hold's sentence, only as one whole line: issue.py refuses any run's text that
# holds its opening.
_FILED_FOR = re.compile(
    r"^Filed by the factory's assess stage for (?P<repo>[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100})#(?P<number>[0-9]+)\.$",
    re.MULTILINE,
)


def fixing(issues: list[Issue], trusted_authors: frozenset[str]) -> dict[tuple[str, int], tuple[int, ...]]:
    """The open PRs whose fix is in flight, as (repo, number), each with the issues filed for
    it: open, by a trusted author, with issue.py's plain line naming the PR as one whole
    line. While one is open the PR gets no new review or block decision
    (`pull_requests._bot_writes`): the factory's own PR ships the bump with its fix."""
    found: dict[tuple[str, int], set[int]] = {}
    for issue in issues:
        if not issue.is_open or issue.author not in trusted_authors:
            continue
        lines = list(_FILED_FOR.finditer(issue.body or ""))
        # One line, and the script's: two mean text that was not.
        if len(lines) == 1:
            found.setdefault((lines[0]["repo"], int(lines[0]["number"])), set()).add(issue.number)
    return {pr: tuple(sorted(numbers)) for pr, numbers in sorted(found.items())}


def holds(issues: list[Issue], trusted_authors: frozenset[str]) -> dict[str, tuple[int, ...]]:
    """The repos whose bumps are held, each with the issues that hold it (`holding`)."""
    found: dict[str, set[int]] = {}
    for repo, issue in holding(issues, trusted_authors):
        found.setdefault(repo, set()).add(issue.number)
    return {repo: tuple(sorted(numbers)) for repo, numbers in sorted(found.items())}

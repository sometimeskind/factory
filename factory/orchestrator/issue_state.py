"""Each open issue's state, computed from what a reconciler pass has read (homelab#4204,
chunk 2 of homelab#4123): the rules and precedence of homelab's `scripts/backlog-queue.py`
(`classify`, `pr_issues`, `claim_branches`, `through_sub_issues`, `compute`), plus
`pipeline`, an issue a stage item is open on.

Pure: issues, PRs, branches, board items and the pass's time in, states out. No `gh`, no board call, no I/O.
Each writing pass of the tick calls `compute` and sends the board what `report` makes of the
states (homelab#4338, `__main__._report_issues`).

States, first match wins:

    parked        the issue has the parked label: the reconciler leaves it alone
    operator      an open item of the operator's that holds it names it (its issue, ticket
                  or issues; an item written with `holds: false` doesn't hold). Before
                  `pipeline`: the operator's item holds the issue, whatever a stage does
    pipeline      a stage item (`STAGE_KINDS`) is open on it: its own issue, its ticket, or
                  a PR that references it (a `review` or `deploy-check` item on its PR).
                  Ahead of every PR-based state: the factory is moving it. An assess item
                  that waits for a date (`waits_until`) is not counted: nothing moves until then
    blocked       an open, ready PR references it and its head's `pipeline/review` is
                  `failure`: the review blocked it (#3953)
    review        an open, ready PR references it
    someone-else  a draft PR references it, or a branch claims it (`claims`)
    waiting       its assess item waits for a date still ahead (homelab#3538): an assess run
                  closed as `wait`. The reason says the date
    queue         none of the above

A PR references an issue as the script's `pr_issues` reads it: a factory branch
`fix/loop-<N>` in any repo; then, unless a dependency bot opened it (its body quotes
changelogs), a branch named `<type>/<N>-<slug>` in the issue repo, and the issues the read
found in its body and closing references (`PullRequest.issues`, `github.body_refs`, the
script's grammar). Any author's PR counts, a fork's too, as in the script.

A branch claims an issue as the script's `claim_branches` reads it: named for an open issue
(`github.NAMED_BRANCH`), no open PR of its repo has it as its head, and its tip is not the
head of a closed or merged PR from it (a leftover). A branch whose closed heads could not be
read (`Branch.closed_heads` None), or a repo whose branch list could not be read, claims
nothing. The issue it might claim is marked `incomplete` when that could change its state:
when, without the claim, the issue is in `waiting` or `queue`, where a claim would make it
`someone-else`. `report` leaves an incomplete state out.

Then the script's sub-issue pass (`through_sub_issues`, #3532): a parent in `queue` with an
open sub-issue, every open sub-issue an issue of the issue repo in `operator`, `blocked` or
`review` (`OPERATOR_STATES`), waits on the operator and moves to `operator`, repeated until
nothing changes. A sub-issue in another repo, one the read of open issues does not have, or
one in `pipeline` or `waiting` keeps the parent where it is. A parent it moves is `incomplete` when it was
before, or when any of those sub-issues is, at any depth (homelab#4337).
"""

import re
import unicodedata
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from .config import STAGE_NAMES
from .github import DEPENDENCY_AUTHORS, NAMED_BRANCH, Branch, Issue, PullRequest

STATES = ("parked", "operator", "pipeline", "blocked", "review", "someone-else", "waiting", "queue")
# The states that wait on the operator: a parent whose open sub-issues are all in one of
# these waits on the operator too. `blocked` does, since an approval overrides the review's
# block (#3953); `pipeline` does not, the factory is on it, and neither does `waiting`.
OPERATOR_STATES = ("operator", "blocked", "review")
# The states a branch's claim would change to `someone-else`.
UNCLAIMED_STATES = ("waiting", "queue")
# The board's reason on the assess item it writes for an assess run's `wait` close.
DATED = "dated"
# The board's stage kinds: every stage a stage.toml may define, and `merge`, the tick's script.
STAGE_KINDS = frozenset(STAGE_NAMES) | {"merge"}
# The factory's branch is fix/loop-<N>; the first rollout's was fix/loop-<N>-<slug>.
LOOP_BRANCH = re.compile(r"^fix/loop-(\d+)(?:-|$)")
# A blocked review's description is cut to this in the reason, as GitHub cuts a status's.
BLOCKED_REASON_MAX = 140
# The board's bounds on an issue it is told of (factory-board kinds.py, `ReportedIssue`). One
# entry outside them has the whole report refused.
TITLE_MAX = 256
REASON_MAX = 200
LABEL_MAX = 50
LABELS_MAX = 20


@dataclass(frozen=True)
class IssueState:
    number: int
    state: str
    # One line: what put the issue in its state.
    reason: str
    # A branch that might claim the issue, or a sub-issue its state rests on, could not be read
    # in full, and the claim would have changed its state: the state is a guess, not to be
    # posted.
    incomplete: bool = False


def clip(text: str, limit: int) -> str:
    """The text on one line, cut to `limit` characters with an ellipsis (the script's `clip`)."""
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def pr_issues(pr: PullRequest, issue_repo: str) -> set[int]:
    """The issues of `issue_repo` an open PR references."""
    found = set()
    if loop := LOOP_BRANCH.match(pr.head_ref):
        found.add(int(loop.group(1)))
    if pr.author in DEPENDENCY_AUTHORS:
        return found
    if pr.repo == issue_repo and (named := NAMED_BRANCH.match(pr.head_ref)):
        found.add(int(named.group(1)))
    return found | set(pr.issues)


def claims(
    branches: Mapping[str, Sequence[Branch] | None], prs: Sequence[PullRequest], numbers: set[int]
) -> tuple[dict[int, list[str]], set[int]]:
    """The branches that claim an open issue, as `<repo name>:<branch>` by issue number, and
    the issues a branch might claim that could not be read. `branches` maps a repo to its
    branches as the read has them, None when its list could not be read; a repo not in it is
    not looked at."""
    found: dict[int, list[str]] = {}
    unread: set[int] = set()
    for repo, listed in branches.items():
        if listed is None:
            unread |= numbers
            continue
        heads = {pr.head_ref for pr in prs if pr.repo == repo and pr.state == "open"}
        for branch in sorted(listed, key=lambda b: b.name):
            named = NAMED_BRANCH.match(branch.name)
            if not named or int(named.group(1)) not in numbers or branch.name in heads:
                continue
            number = int(named.group(1))
            if branch.closed_heads is None:
                unread.add(number)
            elif branch.sha not in branch.closed_heads:
                found.setdefault(number, []).append(f"{repo.split('/')[-1]}:{branch.name}")
    return found, unread


def _about(item: Mapping[str, Any], by_pr: Mapping[tuple[str, int], set[int]] | None, issue_repo: str) -> set[int]:
    """The issues of `issue_repo` an item is about: its own, its ticket, a deploy-check's, and
    with `by_pr` the ones its PR references (as reconciler._tickets reads an item)."""
    fields = item.get("fields") or {}
    named = [fields.get("issue"), fields.get("ticket"), *(fields.get("issues") or [])]
    found = {ticket["number"] for ticket in named if ticket and ticket.get("repo") == issue_repo}
    if by_pr is not None:
        if "repo" in fields and "number" in fields:
            found |= by_pr.get((fields["repo"], fields["number"]), set())
        if fields.get("pr"):
            found |= by_pr.get((fields["pr"]["repo"], fields["pr"]["number"]), set())
    return found


def waits_until(item: Mapping[str, Any], now: datetime) -> datetime | None:
    """The date still ahead that an open assess item waits for, None when it waits for none
    (homelab#3538). Only a `dated` item waits: a new issue's is deferred too, for the minutes
    its filing takes to settle, and that one is in the pipeline. So is one whose date passed."""
    until = item.get("deferred_until")
    if item.get("kind") != "assess" or item.get("held_by") or DATED not in (item.get("reasons") or []) or not until:
        return None
    date = datetime.fromisoformat(until)
    return date if date > now else None


def _ref(pr: PullRequest) -> str:
    return f"{pr.repo.split('/')[-1]}#{pr.number}"


def _classify(
    issue: Issue,
    prs: list[PullRequest],
    branches: list[str],
    operator: int,
    stages: list[str],
    until: datetime | None,
    parked_label: str,
) -> tuple[str, str]:
    ready = [pr for pr in prs if not pr.is_draft]
    drafts = [pr for pr in prs if pr.is_draft]
    blocked = [pr for pr in ready if pr.verdict == "failure"]
    if parked_label in issue.labels:
        return "parked", f"label {parked_label}"
    if operator:
        return "operator", f"{operator} open item(s) on the board"
    if stages:
        return "pipeline", "open stage item(s): " + ", ".join(sorted(set(stages)))
    if blocked:
        return "blocked", "; ".join(
            f"review blocked {_ref(pr)}: {clip(pr.verdict_description or 'no description', BLOCKED_REASON_MAX)}"
            for pr in blocked
        )
    if ready:
        return "review", "open PR " + ", ".join(_ref(pr) for pr in ready)
    if drafts or branches:
        said = []
        if drafts:
            said.append("draft PR " + ", ".join(_ref(pr) for pr in drafts))
        if branches:
            said.append("branch " + ", ".join(branches))
        return "someone-else", "; ".join(said)
    if until:
        return "waiting", f"assess again on {until.astimezone(UTC):%Y-%m-%d}"
    return "queue", "no item, and nothing claims it"


def _open_sub_issues(issue: Issue) -> list[str]:
    """The issue's sub-issues the read shows open, as `owner/repo#number`, in its order."""
    closed = {ref for ref, _ in issue.closed_sub_issues}
    return [ref for ref in issue.sub_issues if ref not in closed]


def _through_sub_issues(states: dict[int, IssueState], issues: Iterable[Issue], issue_repo: str) -> None:
    """A parent in `queue` whose open sub-issues all wait on the operator waits on the
    operator (#3532), until nothing changes. The parent's state is as good as the ones it
    rests on: it is incomplete when its own is or any of theirs is. A sub-issue the pass moves
    has its flag settled by then, so the order the issues come in changes nothing."""
    subs = {issue.number: _open_sub_issues(issue) for issue in issues}
    changed = True
    while changed:
        changed = False
        for number, row in states.items():
            found = subs.get(number) or []
            if row.state != "queue" or not found:
                continue
            kids = []
            for ref in found:
                repo, _, sub = ref.rpartition("#")
                kids.append(states.get(int(sub)) if repo == issue_repo and sub.isdigit() else None)
            if all(kid is not None and kid.state in OPERATOR_STATES for kid in kids):
                reason = "open sub-issues " + ", ".join(f"#{kid.number}" for kid in kids) + " wait on the operator"
                incomplete = row.incomplete or any(kid.incomplete for kid in kids)
                states[number] = replace(row, state="operator", reason=reason, incomplete=incomplete)
                changed = True


def compute(
    issue_repo: str,
    issues: Sequence[Issue],
    prs: Sequence[PullRequest],
    branches: Mapping[str, Sequence[Branch] | None],
    pipeline_items: Sequence[Mapping[str, Any]],
    operator_items: Sequence[Mapping[str, Any]],
    now: datetime,
    parked_label: str = "parked",
) -> list[IssueState]:
    """Every open issue of `issue_repo`, by number, with its state.

    `issues` and `prs` are the pass's read (closed ones are left out here), `branches` the
    branches of each repo the read listed them for (`Read.branches`), `pipeline_items` the
    board's items as `list_pipeline_items` gives them (stage items are taken from them), and
    `operator_items` the operator's open items as `list_operator_items` gives them. `now` is
    the pass's time, which a dated assess item's date is read against."""
    open_issues = sorted((i for i in issues if i.repo == issue_repo and i.is_open), key=lambda i: i.number)
    numbers = {issue.number for issue in open_issues}
    open_prs = [pr for pr in prs if pr.state == "open"]
    by_pr = {(pr.repo, pr.number): pr_issues(pr, issue_repo) for pr in open_prs}

    referencing: dict[int, list[PullRequest]] = {}
    for pr in open_prs:
        for number in sorted(by_pr[(pr.repo, pr.number)]):
            referencing.setdefault(number, []).append(pr)
    claimed, unread = claims(branches, open_prs, numbers)

    # The operator's items on an issue, each once (an item without an ID counts once).
    held: dict[int, set[str]] = {}
    for index, item in enumerate(operator_items):
        if item.get("open", True) and item.get("holds", True):
            for number in _about(item, None, issue_repo):
                held.setdefault(number, set()).add(str(item.get("id") or f"#{index}"))
    staged: dict[int, list[str]] = {}
    waits: dict[int, datetime] = {}
    for item in pipeline_items:
        if item.get("open") and item.get("kind") in STAGE_KINDS:
            until = waits_until(item, now)
            for number in _about(item, by_pr, issue_repo):
                if until:
                    waits[number] = min(until, waits.get(number, until))
                else:
                    staged.setdefault(number, []).append(item["kind"])

    states: dict[int, IssueState] = {}
    for issue in open_issues:
        state, reason = _classify(
            issue,
            referencing.get(issue.number, []),
            claimed.get(issue.number, []),
            len(held.get(issue.number, ())),
            staged.get(issue.number, []),
            waits.get(issue.number),
            parked_label,
        )
        states[issue.number] = IssueState(issue.number, state, reason, state in UNCLAIMED_STATES and issue.number in unread)
    _through_sub_issues(states, open_issues, issue_repo)
    return list(states.values())


def _bounded(text: str, limit: int) -> str:
    """The text as the board takes one: on one line, with no space at either end and no control
    or format character (nor any other of Unicode's C categories), cut to `limit`."""
    return clip("".join(c for c in text if c.isspace() or not unicodedata.category(c).startswith("C")), limit)


def _labels(labels: Iterable[str]) -> list[str]:
    """An issue's labels within the board's bounds: the first `LABELS_MAX` by name, each once."""
    return sorted({bounded for label in labels if (bounded := _bounded(label, LABEL_MAX))})[:LABELS_MAX]


def _parent(issue: Issue) -> int | None:
    """The number of the issue's parent when that is an issue of the same repo."""
    repo, _, number = issue.parent.rpartition("#")
    return int(number) if repo == issue.repo and number.isdigit() and int(number) != issue.number else None


def _outside_sub_issues(issue: Issue, covered: Collection[str]) -> int:
    """How many open sub-issues the issue has in repos not in `covered`. At most 100, the
    board's bound: the read takes an issue's first 100 sub-issues."""
    return sum(ref.rpartition("#")[0] not in covered for ref in _open_sub_issues(issue))


def report(
    issues: Iterable[Issue], states: Iterable[IssueState], issue_repo: str, covered: Collection[str]
) -> list[dict[str, Any]]:
    """The entries of factory-board's `report_issues` for `issue_repo` (its `ReportedIssue`,
    homelab#4338): one for each of `states`, which `compute` made from `issues`, within the
    board's bounds. An `incomplete` state is left out, and so is an issue GitHub gave no time
    of opening for, which the board requires. A title of refused characters alone is sent as
    the issue's number. `covered` are all the repos the report names: an issue with open
    sub-issues in any other has their number as `outside_sub_issues` (homelab#4810), since the
    board's snapshot lacks them."""
    by_number = {issue.number: issue for issue in issues if issue.repo == issue_repo and issue.is_open}
    entries = []
    for row in states:
        issue = by_number[row.number]
        if row.incomplete or issue.created_at is None:
            continue
        entry: dict[str, Any] = {
            "repo": issue_repo,
            "number": row.number,
            "title": _bounded(issue.title, TITLE_MAX) or f"#{row.number}",
            "created_at": issue.created_at.isoformat(),
            "state": row.state,
            "reason": _bounded(row.reason, REASON_MAX) or row.state,
            "labels": _labels(issue.labels),
        }
        if (parent := _parent(issue)) is not None:
            entry["parent"] = parent
        if outside := _outside_sub_issues(issue, covered):
            entry["outside_sub_issues"] = outside
        entries.append(entry)
    return entries

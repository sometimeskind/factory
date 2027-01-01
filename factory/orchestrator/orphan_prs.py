"""The PR side of the orphaned sweep (homelab#3662): an open pull request that nothing moves.

`find` is pure: this pass's read, the board's items and the actions the pass has decided in,
the orphaned PRs out. A PR is orphaned when it is open, ready (no draft), by a trusted author
other than the operator, not from a fork, or by a dependency bot, and for `pr_orphan_after`
none of these could take it to a merge or a close:

- an open item on it, a stage's or the operator's;
- an open item about an issue it references: a stage's, or one of the operator's that holds it;
- an action on it that this pass decided, a re-run of its checks included;
- for a dependency PR, a turn it waits for: its repo is held, it is ready for the merge lane,
  its fix is in flight, its head is red and the red-CI clock (`pull_requests.RED_CI`) still
  runs, or the operator answered Close on its block.

The clock runs from the latest of when the PR was opened, its head was committed, and the last
of its items closed. A head committed long before it was pushed counts as older than it is:
GitHub's read has no time of the push, and the cost is one early assessment.

`decide` writes one `assess` item on each, with the reason `orphaned` and a note that names the
head and what the PR last had. After `orphan_limit` such assessments of the same head, the next
is a `decision` item (`pull_requests.ORPHANED_LIMIT`, once a head): a continuation that gave up
on the head in between is nothing new, so a PR can't go round for ever.

The issue side counts no orphaned PR as holding the issue it references
(`reconciler.operator_holds`), nor one whose orphaned assessment is still open (`stuck`)."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import pull_requests
from .config import Config
from .github import PullRequest
from .reconciler import ORPHANED, Action, _aware, _tickets


@dataclass(frozen=True)
class Orphan:
    pr: PullRequest
    since: datetime
    # The PR's items the board lists, all closed.
    items: tuple[dict[str, Any], ...]


def find(
    prs: list[PullRequest],
    pipeline_items: list[dict[str, Any]],
    operator_items: list[dict[str, Any]],
    decided: list[Action],
    owners: dict[str, str],
    cfg: Config,
    now: datetime,
    *,
    held: Collection[str] = (),
    fixing: frozenset[tuple[str, int]] = frozenset(),
) -> list[Orphan]:
    """`decided`: the PR side's actions of this pass, and its re-runs. `held` and `fixing` as
    `pull_requests.decide` takes them."""
    names = [repo.name for repo in cfg.repos]
    by_pr = pull_requests._by_pr(pipeline_items, names)
    moving = {(action.repo, action.number) for action in decided if action.subject == "pr"}
    asked = {found for item in operator_items if item.get("open", True) for found in _names(item, names)}
    # The issues something is open about.
    covered: set[tuple[str, int]] = set()
    for item in pipeline_items:
        if item.get("open"):
            covered |= _tickets(item, {})
    for item in operator_items:
        if item.get("open", True) and item.get("holds", True):
            covered |= _tickets(item, {})
    found = []
    for pr in sorted(prs, key=lambda p: (p.repo, p.number)):
        about = (pr.repo, pr.number)
        bot = pull_requests._bot(pr, cfg)
        ours = pr.author in cfg.trusted_authors and pr.author != cfg.operator and not pr.from_fork
        if pr.state != "open" or pr.is_draft or pr.head_unsettled or not (bot or ours) or pr.author in cfg.ignored_authors:
            continue
        items = by_pr.get(about, [])
        if about in moving or about in asked or any(item.get("open") for item in items):
            continue
        if any((cfg.issue_repo, number) in covered for number in pr.issues):
            continue
        if bot and _has_its_turn_ahead(pr, items, owners.get(pr.repo, ""), cfg, now, held, fixing):
            continue
        times = [pr.created_at, pr.head_committed_at, *(_aware(item.get("closed_at")) for item in items)]
        known = [at for at in times if at is not None]
        # With no time at all there is no clock to run.
        if known and now - max(known) >= cfg.pr_orphan_after:
            found.append(Orphan(pr, max(known), tuple(items)))
    return found


def stuck(orphans: list[Orphan], pipeline_items: list[dict[str, Any]], cfg: Config) -> frozenset[tuple[str, int]]:
    """The PRs that hold no issue, as (repo, number): this pass's orphans, and those whose
    orphaned assessment is open. Without the second, the pass after would find the PR held by
    that item and take the issue's own back before a run had it."""
    by_pr = pull_requests._by_pr(pipeline_items, [repo.name for repo in cfg.repos])
    waiting = {about for about, items in by_pr.items() if any(item["kind"] == "assess" and item.get("open") and item.get("reasons") == [ORPHANED] for item in items)}
    return frozenset({(orphan.pr.repo, orphan.pr.number) for orphan in orphans} | waiting)


def _names(item: dict[str, Any], repos: list[str]) -> set[tuple[str, int]]:
    """The PRs an operator item is about: by its `pr` field, its fields, its subject, or its
    key (one of the reconciler's, or an assess run's `orphaned:<repo>:<pr>`)."""
    fields = item.get("fields") or {}
    found = {(name["repo"], name["number"]) for name in (fields.get("pr"), fields) if isinstance(name, dict) and "repo" in name and "number" in name}
    subject = pull_requests.PR_SUBJECT.fullmatch(item.get("subject") or "")
    if subject is not None:
        found.add((subject.group(1), int(subject.group(2))))
    key = item.get("key") or ""
    named = pull_requests._keyed_pr(key)
    for pattern in (pull_requests.ORPHANED_KEY, pull_requests.SESSION_KEY):
        if (match := pattern.fullmatch(key)) is not None:
            named = match.group(1), int(match.group(2))
    if named is not None:
        found |= {(repo, named[1]) for repo in repos if repo.split("/")[-1] == named[0]}
    return found


def _has_its_turn_ahead(
    pr: PullRequest,
    items: list[dict[str, Any]],
    owners: str,
    cfg: Config,
    now: datetime,
    held: Collection[str],
    fixing: frozenset[tuple[str, int]],
) -> bool:
    """A dependency PR that something else has to finish before, or that the operator is to
    close: its repo's bumps are held, its fix is in flight, an assess item on it is open (one
    that a wait left too, which is no fix in flight but moves the PR at its date,
    homelab#4889), the red-CI clock of its head runs (it writes an assess item of its own),
    or only the lane keeps its merge."""
    return (
        pr.repo in held
        or pull_requests._fixing(pr, items, fixing)
        or pull_requests._open(items, "assess") is not None
        or (pr.checks == "failed" and pr.failed_since is not None and now - pr.failed_since < pull_requests.RED_CI)
        or bool(pull_requests._answered_for_the_pr(items, pull_requests.CLOSE))
        or pull_requests.merge_block(pr, items, owners, cfg) is None
    )


def _rounds(orphan: Orphan) -> int:
    """The orphaned assessments of the head as it is: those closed since it was committed."""
    head = orphan.pr.head_committed_at
    return sum(
        item.get("kind") == "assess"
        and item.get("reasons") == [ORPHANED]
        and item.get("resolution") == "done"
        and (head is None or ((at := _aware(item.get("closed_at"))) is not None and at > head))
        for item in orphan.items
    )


def _note(orphan: Orphan) -> str:
    text = f"Nothing has moved head {orphan.pr.head_sha[:12]} since {orphan.since:%Y-%m-%d %H:%M} UTC."
    closed = [(at, item) for item in orphan.items if (at := _aware(item.get("closed_at"))) is not None]
    if not closed:
        return f"{text} It has had no item."
    _, last = max(closed, key=lambda entry: entry[0])
    result = last.get("result")
    outcome = (result.get("outcome") or result.get("verdict")) if isinstance(result, dict) else None
    on = " on this head" if (last.get("fields") or {}).get("head_sha") == orphan.pr.head_sha else ""
    return f"{text} Last: {last['kind']} {last['id']} closed {outcome or last.get('resolution')}{on}."


def decide(orphans: list[Orphan], pipeline_items: list[dict[str, Any]], cfg: Config) -> list[Action]:
    known = frozenset(item["key"] for item in pipeline_items if item.get("key"))
    actions = []
    for orphan in orphans:
        pr, rounds = orphan.pr, _rounds(orphan)
        if rounds >= cfg.orphan_limit:
            actions += pull_requests._pr_decision(pr, pull_requests.ORPHANED_LIMIT, cfg, known, rounds=rounds)
            continue
        item = {"kind": "assess", "pr": {"repo": pr.repo, "number": pr.number}, "note": _note(orphan)}
        actions.append(Action("assess-pr", pr.repo, pr.number, (ORPHANED,), subject="pr", head=pr.head_sha, item=item))
    return actions

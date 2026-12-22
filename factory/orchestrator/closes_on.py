"""The operator's items that close on a fact on GitHub (homelab#3605, homelab#4104).

An item a person holds may name, in `closes_on`, the one fact that shows its step is done; the
board writes it on a session's `pr-approve` item itself. The board refuses to close such an item
on anything else (`close_for_fact`, factory-board's migrations 0022 and 0024), and this is the
only place that asks it to. pull_requests.py closes the items the reconciler holds and leaves
these alone.

| Fact | Holds when | Cause |
|---|---|---|
| `pr-approved` | the operator approved the PR at the item's head, or the PR merged | `approved`, `merged` |
| `pr-merged` | the PR is merged | `merged` |
| `pr-ready` | a PR from the branch is open and out of draft, or merged | `ready` |

`applied` is homelab#3565's, and a type this module does not know closes nothing.

`pr-merged` and `pr-ready` are a writer's word, so two guards stand before the close: the PR
references the item's ticket, when it has one, and the fact came about after the item was
written. A closed item can't be reopened: a fact that holds and fails a guard leaves the item
open and is a mismatch, which the tick logs. `pr-approved` has neither: the board writes it
from the PR the item itself is about.

Never asked for, since the board refuses it and a refused close fails the pass: an item that
waits on another (it closes on the pass after the other did) and a `decision`, which only the
operator's answer closes.
"""

import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from .config import Config
from .github import PullRequest
from .reconciler import Action, _aware

PR_APPROVED, PR_MERGED, PR_READY = "pr-approved", "pr-merged", "pr-ready"
# A branch that names its issue, as homelab#3605 settled it.
ISSUE_BRANCH = re.compile(r"(?:feat|fix|chore)/(\d+)-")
# No mismatch: GitHub or the board gave no time, and a later read may.
TIME_UNKNOWN = "time-unknown"
# A PR as a fact names it: (repo, number).
Ref = tuple[str, int]


def _watched(operator_items: Sequence[dict[str, Any]], cfg: Config) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """The open items a person holds that the board would close on a fact, with their fact, on
    a repo the reconciler reads."""
    repos = {repo.name for repo in cfg.repos}
    found = []
    for item in operator_items:
        fact = item.get("closes_on")
        if item.get("kind") == "decision" or item.get("waiting_on"):
            continue
        if not item.get("open", True) or not str(item.get("held_by")).startswith("human:"):
            continue
        if isinstance(fact, dict) and fact.get("repo") in repos:
            found.append((item, fact))
    return found


def to_read(prs: Sequence[PullRequest], operator_items: Sequence[dict[str, Any]], cfg: Config) -> list[Ref]:
    """The PRs a fact names by number that the pass's read lacks, each once: every open PR is
    in it, so these merged or closed before its window. `read` asks GitHub for them. A
    `pr-ready` fact names a branch: only the pass's read settles it."""
    have = {(pr.repo, pr.number) for pr in prs}
    named = {
        (fact["repo"], fact["number"]) for _, fact in _watched(operator_items, cfg)
        if fact.get("type") in (PR_APPROVED, PR_MERGED) and type(fact.get("number")) is int
    }
    return sorted(named - have)


def read(github: Any, refs: Sequence[Ref], issue_repo: str) -> list[PullRequest]:
    """Each PR as GitHub has it now, one request a PR. One it did not answer for closes nothing
    and fails nothing: the next pass asks again."""
    found: dict[Ref, PullRequest | None] = {}
    for repo, number in refs:
        try:
            found[(repo, number)] = github.pull_request(repo, number, issue_repo)
        except Exception:  # noqa: BLE001 - an unread fact waits for the next pass
            found[(repo, number)] = None
    return [pr for pr in found.values() if pr is not None]


def _guard(pr: PullRequest, item: dict[str, Any], since: datetime | None, cfg: Config) -> str | None:
    """Why the fact on this PR, true `since`, does not close the item, or None when it does."""
    ticket = (item.get("fields") or {}).get("ticket")
    if ticket:
        branch = ISSUE_BRANCH.match(pr.head_ref)
        named = set(pr.issues) | ({int(branch.group(1))} if branch else set())
        if ticket.get("repo") != cfg.issue_repo or ticket.get("number") not in named:
            return "other-issue"
    written = _aware(item.get("created_at"))
    if since is None or written is None:
        return TIME_UNKNOWN
    return None if since > written else "before-the-item"


def decide(
    prs: Sequence[PullRequest], operator_items: Sequence[dict[str, Any]], cfg: Config
) -> tuple[list[Action], list[Action]]:
    """The closes (`done`), and the mismatches: facts that hold and fail a guard, as actions
    the tick only logs. `prs`: the pass's read and `read`'s."""
    by_ref = {(pr.repo, pr.number): pr for pr in prs}
    closes, mismatches = [], []
    for item, fact in _watched(operator_items, cfg):
        kind, pr = fact.get("type"), by_ref.get((fact["repo"], fact.get("number")))

        def act(pr: PullRequest, *why: str, kind: str = "done", item: dict[str, Any] = item) -> Action:
            return Action(kind, pr.repo, pr.number, why, item_id=item["id"], subject="pr", head=pr.head_sha)

        if kind == PR_APPROVED and pr is not None and item.get("kind") == "pr-approve":
            if pr.state == "merged":
                closes.append(act(pr, "merged"))
            elif pr.state == "open" and cfg.operator in pr.approved_by and (item.get("fields") or {}).get("head_sha") == pr.head_sha:
                closes.append(act(pr, "approved"))
            continue
        if kind == PR_MERGED:
            cause, holding = "merged", [(pr, pr.merged_at)] if pr is not None and pr.state == "merged" else []
        elif kind == PR_READY:
            # A fork's branch of the same name is someone else's.
            cause = "ready"
            holding = [
                (one, one.created_at) for one in prs
                if one.repo == fact["repo"] and one.head_ref == fact.get("branch") and not one.from_fork
                and (one.state == "merged" or (one.state == "open" and not one.is_draft))
            ]
        else:
            continue
        guarded = [(one, _guard(one, item, since, cfg)) for one, since in holding]
        passed = next((one for one, why in guarded if why is None), None)
        if passed is not None:
            closes.append(act(passed, cause))
        else:
            mismatches += [act(one, item["id"], cause, str(why), kind="mismatch") for one, why in guarded if why not in (None, TIME_UNKNOWN)]
    return closes, mismatches

"""The merge script: the open `merge` items become merges, in the tick, with no session.

The reconciler writes a `merge` item when a PR meets every condition at its head
(pull_requests.py, `merge_block`) and closes it when GitHub shows the merge. Nobody claims
one. This step takes the open ones, oldest first, and for each:

1. **reads the PR again, now** (`GitHub.pull_request`): the tick's read may be the cache's,
   up to `full_read_minutes` old;
2. asks `merge_block` again on that read, with the item's head: the PR is open and its head
   is the item's commit, it is ready, green and without a conflict, `pipeline/review` is
   `success` on the head and the board holds the review that passed it (on any PR, the
   operator's approval of the head stands in for it, #3737, homelab#4152), a code-owned diff
   has the operator's approval of the head, and nothing of the operator's is open on the PR.
   A conflict GitHub has not computed yet waits for the next tick;
3. merges with `gh pr merge --squash --match-head-commit <the item's head>`, as whoever
   pilot's `gh` is (`core`: the App).

It never reads the PR's body: a hold is said by making the PR a draft.

**The pause stops it.** A tripped wire means a verdict nobody accounts for, so nothing merges
while the factory is paused, but for one case. Under an incident's pause (homelab#4654) the
step takes the `merge` items of the PRs the board lets through (`let_through.prs`) and of the
digest PRs this pass's chain read shows to carry the merge of one of them, on the same
conditions as ever: the board can't name a digest-only PR before it merged, since no item of
its says what it carries. Every other `merge` item waits. Only the dispatcher's read shows the
pause, so the tick runs this step after that read (`dispatch` in `__main__.py`), and never
after a failed reconciler pass.

**A merge GitHub refuses is tried once.** When the merge fails, the PR is read once more: if
it is merged after all, the merge counts; if a condition stopped holding (the head moved),
the reconciler's next pass supersedes the item. Otherwise GitHub refused a merge this step
thought allowed (a ruleset it can't see, an API fault): the step writes a `pr-merge` item
for the operator, held by the reconciler, and that item settles the head: the next pass
supersedes the `merge` item as `refused` and writes none for that head again
(the operator, 2026-11-28). All of that state is on the board; nothing is kept on pilot. If
the item can't be written the pass fails, and the next tick tries the merge again.

**At most one merge a repo in a tick**: a second squash onto a base that just moved is what
GitHub refuses with "base branch was modified", and a refusal costs the operator an item.

The mode (`[merge] mode`): `off` does nothing; `dry-run` reads each PR again and says what it
would merge; `run` merges, and only while the reconciler's mode is `write`: a pass that
writes nothing merges nothing.
"""

import asyncio
from collections.abc import Collection
from dataclasses import dataclass, replace
from typing import Any, Protocol

from . import pull_requests, verdicts
from .board import Board
from .config import RUN_MODE, Config
from .github import PullRequest


class Merges(Protocol):
    def pull_request(self, repo: str, number: int, issue_repo: str, reviewed_heads: Collection[str] = ()) -> PullRequest: ...
    def merge(self, repo: str, number: int, sha: str) -> None: ...
    def forget(self, repo: str) -> None: ...


@dataclass(frozen=True)
class Outcome:
    repo: str
    number: int
    head: str
    # "merged", "would-merge" (a dry run), "skip" (a condition does not hold on the fresh
    # read), "refused" (GitHub refused the merge with every condition holding) or "error".
    does: str
    # The condition that stopped it, or GitHub's message for a refusal or an error.
    why: str = ""

    @property
    def key(self) -> str:
        return f"{self.does} {self.repo}#{self.number} {self.why} {self.head[:12]}"


def candidates(
    items: list[dict[str, Any]], closing: set[str | None], only: frozenset[tuple[str, int]] | None = None
) -> list[dict[str, Any]]:
    """The open `merge` items this pass's reconciler left open, oldest first (the board's
    order). One it just superseded or closed is not tried. `only`: the PRs a pause lets merge,
    as (repo, number); None is no pause."""
    return [
        item
        for item in items
        if item.get("kind") == "merge"
        and item.get("open")
        and item.get("id") not in closing
        and (only is None or (item["fields"]["repo"], item["fields"]["number"]) in only)
    ]


def _block(pr: PullRequest, head: str, items: list[dict[str, Any]], owners: str, cfg: Config) -> str | None:
    if pr.state == "open" and pr.head_sha != head:
        return "head-moved"
    return pull_requests.merge_block(pr, items, owners, cfg) or ("conflict-unknown" if pr.conflict_unknown else None)


def _one(
    item: dict[str, Any], items: list[dict[str, Any]], owners: str, cfg: Config, github: Merges, *, run: bool, attested: frozenset[str]
) -> Outcome:
    """One item, start to end. The `gh` calls block: the caller runs this off the event loop."""
    fields = item["fields"]
    repo, number, head = fields["repo"], fields["number"], fields["head_sha"]

    def outcome(does: str, why: str = "") -> Outcome:
        return Outcome(repo, number, head, does, why)

    # The heads this PR's review items name: their patch IDs back a carried pass (#3520).
    reviewed = verdicts.review_heads(items, repo).get(number, set())

    def fresh() -> PullRequest:
        # With the digests the pass knows to verify (attestations.py): asked of no one here.
        return replace(github.pull_request(repo, number, cfg.issue_repo, reviewed), attested=attested)

    try:
        why = _block(fresh(), head, items, owners, cfg)
        if why:
            return outcome("skip", why)
        if not run:
            return outcome("would-merge")
        try:
            github.merge(repo, number, head)
        except Exception as exc:  # noqa: BLE001 - GitHub's refusal is the message
            again = fresh()
            if again.state != "merged":
                why = _block(again, head, items, owners, cfg)
                return outcome("skip", why) if why else outcome("refused", str(exc)[:200])
            # The command complained and the PR is merged all the same.
        # The next pass reads the repo in full: it closes the item and writes the deploy-check.
        github.forget(repo)
        return outcome("merged")
    except Exception as exc:  # noqa: BLE001 - a failed read: nothing is known, nothing is done
        return outcome("error", f"{type(exc).__name__}: {str(exc)[:200]}")


def refused_item(outcome: Outcome, items: list[dict[str, Any]]) -> dict[str, Any]:
    """The operator's item for a merge GitHub refused. It names the PR and the commit and
    points at the journal for GitHub's message, which it does not quote."""
    item: dict[str, Any] = {
        "kind": "pr-merge",
        "repo": outcome.repo,
        "number": outcome.number,
        "head_sha": outcome.head,
        "summary": (
            "GitHub refused the factory's merge of this head, though the PR is ready, green, passed by review"
            " and approved where it has to be. Merge it by hand, or reject this item to leave the PR open."
            " GitHub's message is in pilot's journal: journalctl --user -u factory-tick, the line event=merge"
            f" does=refused for {outcome.repo}#{outcome.number}."
        ),
    }
    # The issue the PR's other items name, so the item shows under it.
    ticket = next((found["fields"]["ticket"] for found in items if (found.get("fields") or {}).get("ticket")), None)
    if ticket:
        item["ticket"] = ticket
    return item


async def step(
    cfg: Config,
    github: Merges,
    board: Board,
    items: list[dict[str, Any]],
    owners: dict[str, str],
    closing: set[str | None],
    attested: frozenset[str] = frozenset(),
    *,
    only: frozenset[tuple[str, int]] | None = None,
) -> tuple[list[Outcome], list[str]]:
    """Take the open `merge` items. Returns what was done with each and the errors; one
    failed item does not stop the rest. The caller has read the pause: `only` has the PRs it
    lets merge (`candidates`), None when nothing is paused. `attested`: the digests that
    verified (`attestations.attested`)."""
    outcomes: list[Outcome] = []
    errors: list[str] = []
    if cfg.merge_mode == "off":
        return outcomes, errors
    run = cfg.merge_mode == RUN_MODE and cfg.mode == "write"
    tried: set[str] = set()
    for item in candidates(items, closing, only):
        fields = item["fields"]
        repo, number = fields["repo"], fields["number"]
        if repo in tried:
            continue
        on_pr = [
            found for found in items
            if (found.get("fields") or {}).get("repo") == repo and found["fields"].get("number") == number
            and (found.get("subject") or "").startswith("pr ") and found.get("id") not in closing
        ]
        outcome = await asyncio.to_thread(_one, item, on_pr, owners.get(repo, ""), cfg, github, run=run, attested=attested)
        outcomes.append(outcome)
        if outcome.does in ("merged", "refused"):
            tried.add(repo)
        if outcome.does == "error":
            errors.append(f"merge {repo}#{number}: {outcome.why}")
        if outcome.does == "refused":
            try:
                await board.write_operator_item(refused_item(outcome, on_pr))
            except Exception as exc:  # noqa: BLE001 - the board's refusal is the message
                errors.append(f"merge {repo}#{number}: pr-merge item: {str(exc)[:200]}")
    return outcomes, errors

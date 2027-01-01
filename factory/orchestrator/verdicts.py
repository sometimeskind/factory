"""The verdict writer: a closed `review` item becomes the commit status `pipeline/review`.

A review run holds no right to write a status (docs/notes/verdict-written-by-the-tick.md):
it closes its item with `verdict` and `summary`, and the orchestrator, as whoever pilot's
`gh` is (`core`: the App), writes the status in the tick after the close.

`decide` is pure, like the reconciler's other sides: PRs and the board's pipeline items in,
actions out. A `verdict` action is decided for an open PR when a `review` item closed with a
result on the PR's head commit and the read shows another verdict there, or none.

- `pass` is `success` and `block` is `failure`. The description is the result's summary, cut
  to GitHub's 140 characters; the status links to the review's PR comment.
- **A mechanical success needs no review** (`mechanical`, #3325): the operator's approval of
  the head, which comes before a review's verdict, and the Docs index PR, a handoff PR from
  the App sometimeskind-handoff (#3469) and a digest-only dependency PR (#3001), where no
  review closed on the head. The description says which;
  there is no link.
- **A head that moved gets nothing.** The status goes on the item's `head_sha` only while
  that is the PR's head. A review of a commit the PR has left is not written anywhere: the
  new head gets its own review item, and its own verdict.
- **A rebase keeps a pass** (`carried`, #3520): a head no review closed on takes the pass
  of the PR's review that closed last on a head with this head's patch ID (the same change
  on another commit of the same base branch, `github.patch_id`; both IDs read against the
  PR's base branch now, #3541). The success says it is carried over and from which
  head, and links that review's comment. Not a block, and not on a fork's PR. A dependency
  PR's pass carries too: the bots rebase every open PR after a merge to trunk.
- A merged or closed PR gets nothing.
- When several review items closed on one head, the one closed last counts.

Before a verdict, the head shows where its review is (#3324). Both are decided only where no
review closed on the head and no mechanical success applies, and neither has a link:

- **Queued**: an open `review` item on the head is `pending`, `review queued` while it waits
  for a run and `review running` once one holds it. The description is what changes there, so
  it is compared too.
- **Cancelled**: a `review` item this pass supersedes while its head is still the PR's is
  `error`, `review cancelled: <why>` (`not-ready`, `checks-failed`). The board keeps no cause
  with a closed item, so this is decided from the pass's own `supersede` actions, in the pass
  that closes the item. `head-moved` writes nothing (the new head gets its own item), and
  neither does `approved`: the operator's approval is a mechanical success.

`apply` is how the writer knows a status is already written: **it asks GitHub**. The read's
`PullRequest.verdict` comes from the same query as the checks, so it costs nothing, but a
status touches nothing the probes watch and a cached read can be half an hour behind. So
before a write, `apply` reads the commit's statuses (one REST request), and writes only when
the newest `pipeline/review` there differs: in its state, and for `pending` and `error` in
its description too. After a write it drops the repo's cached read,
so the next tick reads the repo in full and sees the status; from then on nothing is decided.
Nothing is kept on pilot or on the board about what was written.

A verdict someone else wrote on the head (anything running as `core` can) that differs from
the item's is overwritten: the newest status counts.

**The tripwire** (`decide_tripwire`) is the other half: every `pipeline/review` success the
read shows on an open PR's head is compared with the board's records, and one with no
`review` item closed as `pass` on that commit behind it (the review closed last there, when
several did) trips it. The reconciler then sets the board's pause and writes an urgent
`decision` item under a key that names the PR and the commit (`apply` in reconciler.py: the
pause first, so a refused item still leaves the factory paused). It trips once per commit:
while an item with that key is open, or closed within the item lookback, nothing is decided.
It does not prevent a forged verdict; it makes one visible. A mechanical success is its own
record: the tripwire recomputes the rule from the same read. A PR that stays on one head past
the item lookback outlives its record in that read, so before the tripwire trips on a PR opened
before the lookback, `tripwire` reads the board again from when the PR was opened, and a passing
review found there stands behind the success (homelab#4634). That read is made in every pass
while the PR stays so. Its limits: a success is seen at the next full read of the repo, up to
`full_read_minutes` later; an older read that fails counts as no review found, and trips; and so
does every recent verdict after the board's database is restored from before it.
"""

import asyncio
import re
from collections.abc import Collection
from datetime import datetime
from typing import Any, Protocol

from . import attestations
from .config import Config
from .github import (
    DEPENDENCY_AUTHORS,
    DOCS_INDEX_AUTHOR,
    VERDICT_DESCRIPTION_MAX,
    PullRequest,
)
from .reconciler import Action

# A review result's verdict, and the status's state it is written as.
STATES = {"pass": "success", "block": "failure"}

# A review item open on the head, waiting for a run or held by one (#3324).
QUEUED = "review queued"
RUNNING = "review running"
# The states whose description is what they say: one that differs only there is written again.
DESCRIBED = ("pending", "error")
# What replaces the approval's success on a head whose approval was dismissed, while no review
# item is open there (#3372). Once one is, the head is `review queued` like any other.
WITHDRAWN = "approval dismissed: no review queued"
# What replaces a digest-only head's success once an image it pins needs an attestation that is
# not verified (homelab#3152).
UNVERIFIED = "an image's provenance is not verified"
# The key `carried` adds to the review it returns: the head that review closed on (#3520).
CARRIED_FROM = "carried_from"
# `behind`'s answer for a head whose carried pass, or whose Docs index rule, the read could
# not judge.
UNREAD = "unread"
# A review item superseded for one of these writes nothing: a moved head has its own item,
# and the operator's approval is a mechanical success.
SILENT_CANCELS = ("head-moved", "approved")

# The docs PRs no review run reads, in the issue repo. scripts/docs-index-merge.sh pushes the
# generated docs as the Docs index App, always to one branch, which a branch ruleset is to let
# only that App push to (the operator's step, #3325). The App is `github.DOCS_INDEX_AUTHOR`: the
# read takes its PR's files past the first hundred too, up to `github.FILE_PAGES` pages
# (homelab#4874).
DOCS_INDEX_BRANCH = "docs-index/trunk"
DOCS_INDEX_FILE = re.compile(r"docs/.+\.md")
# A handoff from scripts/agent-docs-pr.sh (#3469): the App sometimeskind-handoff, the script's
# branch, and work docs and agent notes only, one level deep. /handoff has a fresh-context
# reader check it, so no review run reads it (the operator, 2026-12-03). From 2026-11-30 it was
# reviewed, because every agent session and `work` run pushes as the pilot App. The handoff
# App's key is out of a factory run's reach, and the branch ruleset `handoff-branches` lets
# only that App write docs/agent-*, so the author tells a handoff from a run's PR.
HANDOFF_AUTHOR = "app/sometimeskind-handoff"
HANDOFF_BRANCH = re.compile(r"docs/agent-\d{8}T\d{6}Z")
HANDOFF_FILE = re.compile(r"work/[^/]+\.md|docs/_agent/notes/[^/]+\.md")


def dependency_digests(pr: PullRequest) -> bool:
    """A digest-only dependency PR: by Renovate or Dependabot, not from a fork, every file
    read and none moved, and every changed line only swaps an image's `@sha256:` value
    (`github.digest_only`, read from the diff of this head). `mechanical` writes its success,
    and `pull_requests.merge_block` takes the rule in place of a review record."""
    return (
        pr.author in DEPENDENCY_AUTHORS
        and pr.digest_only
        # A head a push overtook during the read (#3402): the answer is not this head's.
        and not pr.head_unsettled
        and not pr.from_fork
        and bool(pr.files)
        and pr.files_complete
        and not pr.files_moved
    )


def approval_description(head: str) -> str:
    """The success the operator's approval of this head is written as."""
    return f"The operator approved {head[:12]}: no review run is needed."


def withdrawn_approval(pr: PullRequest, cfg: Config) -> bool:
    """The head's newest status is the success the operator's approval was written as, the
    read no longer shows that approval, and GitHub records that an approval of this head by
    the operator was dismissed (#3372), by them or by a change of the PR's base
    (homelab#4737). GitHub keeps the status, and no rule holds behind it.
    The tripwire leaves the head alone and `decide` replaces the status in the same pass, so
    the factory's own success never pauses it and never outlives the approval. The
    description alone is not enough: anything running as `core` can write it, but not the
    operator's approval of this head, so a forged copy on a head they never approved still
    trips."""
    return (
        pr.state == "open"
        and pr.verdict == "success"
        and cfg.operator not in pr.approved_by
        and cfg.operator in pr.approval_withdrawn_by
        and (pr.verdict_description or "") == approval_description(pr.head_sha)[:VERDICT_DESCRIPTION_MAX]
    )


def _docs_index(pr: PullRequest, cfg: Config) -> bool:
    """The Docs index workflow's PR, by its author, its branch and every file the read has:
    `mechanical` also wants the read to have them all."""
    return (
        pr.repo == cfg.issue_repo
        and pr.author == DOCS_INDEX_AUTHOR
        and pr.head_ref == DOCS_INDEX_BRANCH
        and not pr.from_fork
        and bool(pr.files)
        and not pr.files_moved
        and all(DOCS_INDEX_FILE.fullmatch(path) for path in pr.files)
    )


def mechanical(pr: PullRequest, cfg: Config) -> str | None:
    """The description of a success no review run is needed for, or None (#3325).

    - The operator approved the head (the read keeps only approvals of the head): that
      overrides a review's block on any PR, as the design's table has it, and
      `pull_requests.merge_block` takes the same approval as the head's record, so the
      status and the merge agree (homelab#4152).
    - The Docs index workflow's PR, told by its author, its branch and every one of its
      files (a PR whose files were not all read, or that renames or copies one, gets nothing).
    - A handoff PR from `agent-docs-pr.sh` (#3469), told the same way: the handoff App, a
      `docs/agent-<time>` branch, and only `work/*.md` and `docs/_agent/notes/*.md`.
    - A digest-only dependency PR, in any repo (#3001, "Dependency and bot PRs"): its author
      is Renovate or Dependabot, and every changed line only swaps an image's `@sha256:`
      value (`github.digest_only`, read from the diff of this head). Its author is what
      makes a digest trustworthy: a model's PR that swaps a digest is reviewed. One that pins an
      image of ours without a verified attestation gets nothing (`attestations.unverified`,
      homelab#3152): neither a success nor a review run, whose pass would merge it.

    The tripwire recomputes it from the same read: the rule is the record behind the status."""
    if cfg.operator in pr.approved_by:
        return approval_description(pr.head_sha)
    if dependency_digests(pr):
        if attestations.unverified(pr, cfg):
            return None
        return f"Image digests only, from {pr.author.removeprefix('app/')}: no review run is needed."
    if pr.from_fork or not pr.files or not pr.files_complete or pr.files_moved:
        return None
    if pr.repo != cfg.issue_repo:
        return None
    if _docs_index(pr, cfg):
        return "Generated docs only, from the Docs index workflow: no review run is needed."
    if (
        pr.author == HANDOFF_AUTHOR
        and HANDOFF_BRANCH.fullmatch(pr.head_ref)
        and all(HANDOFF_FILE.fullmatch(path) for path in pr.files)
    ):
        return "Handoff docs only, from agent-docs-pr.sh: no review run is needed."
    return None


class Statuses(Protocol):
    def verdict(self, repo: str, sha: str) -> tuple[str, str] | None: ...
    def write_verdict(self, repo: str, sha: str, state: str, description: str, url: str | None = None) -> None: ...
    def forget(self, repo: str) -> None: ...


def _reviews(items: list[dict[str, Any]], repo: str, number: int) -> list[dict[str, Any]]:
    """The `review` items that closed with a verdict on this PR, on any head."""
    return [
        item
        for item in items
        if item.get("kind") == "review"
        and not item.get("open")
        and (item.get("result") or {}).get("verdict") in STATES
        and (item.get("fields") or {}).get("repo") == repo
        and item["fields"].get("number") == number
    ]


def reviewed(
    items: list[dict[str, Any]], repo: str, number: int, head: str, *, carry: PullRequest | None = None
) -> dict[str, Any] | None:
    """The `review` item that closed last with a verdict on this head of this PR. `carry`:
    the PR as read, whose head, when no review closed on it, takes the pass `carried` finds."""
    found = [item for item in _reviews(items, repo, number) if item["fields"].get("head_sha") == head]
    record = max(found, key=lambda item: item["closed_at"], default=None)
    if record is None and carry is not None and carry.head_sha == head:
        return carried(items, carry)
    return record


def carried(items: list[dict[str, Any]], pr: PullRequest) -> dict[str, Any] | None:
    """The pass a rebase keeps (#3520). Of the PR's reviews that closed with a verdict on
    another head with the PR's head's patch ID (`github.patch_id`: the same change, on
    another commit of the base branch), the one that closed last, when it passed. It comes
    back with `CARRIED_FROM`, that head. Both IDs must have been read against the PR's base
    branch now (`PullRequest.patch_bases`, #3541): after a PR is retargeted, the next head is
    reviewed. None when no such review passed last, when the head has no ID, and for a
    fork's PR. A dependency PR's pass carries as any other's (#3520): the
    bump gets no new review (`pull_requests._may_start`) and goes on to its pr-approve or merge
    item. A review of another change, closing whenever, doesn't touch it. The read keeps
    the IDs of every head a review names (`PullRequest.patch_ids`), so the tripwire and
    the merge script judge it as the writer did."""
    same = _same_change(items, pr)
    last = max(same, key=lambda item: item["closed_at"], default=None)
    if last is None or last["result"]["verdict"] != "pass":
        return None
    return {**last, CARRIED_FROM: last["fields"]["head_sha"]}


def _same_change(items: list[dict[str, Any]], pr: PullRequest) -> list[dict[str, Any]]:
    """The PR's reviews with a verdict on another head with its head's patch ID, both IDs read
    against the PR's base branch now (#3541)."""
    if pr.from_fork:
        return []
    ids, bases = dict(pr.patch_ids), dict(pr.patch_bases)
    mine = ids.get(pr.head_sha)
    if mine is None or bases.get(pr.head_sha) != pr.base_ref:
        return []
    return [
        item
        for item in _reviews(items, pr.repo, pr.number)
        if item["fields"].get("head_sha") != pr.head_sha
        and ids.get(item["fields"].get("head_sha")) == mine
        and bases.get(item["fields"].get("head_sha")) == pr.base_ref
    ]


def _pass_unread(items: list[dict[str, Any]], pr: PullRequest) -> bool:
    """The head's patch ID was read, and a review passed on another head whose ID wasn't."""
    ids = dict(pr.patch_ids)
    if ids.get(pr.head_sha) is None or pr.from_fork:
        return False
    return any(
        item["result"]["verdict"] == "pass" and item["fields"].get("head_sha") not in ids
        for item in _reviews(items, pr.repo, pr.number)
    )


def review_heads(items: list[dict[str, Any]], repo: str) -> dict[int, set[str]]:
    """The heads each PR's `review` items name, open or closed, by PR number: the read keeps
    their patch IDs (#3520), so a head reviewed before a push can still lend its pass."""
    found: dict[int, set[str]] = {}
    for item in items:
        fields = item.get("fields") or {}
        number, head = fields.get("number"), fields.get("head_sha")
        if item.get("kind") == "review" and fields.get("repo") == repo and isinstance(number, int) and isinstance(head, str):
            found.setdefault(number, set()).add(head)
    return found


def behind(pr: PullRequest, items: list[dict[str, Any]], cfg: Config) -> str | None:
    """What stands behind a success on this PR's head, for the tripwire and for the invariant
    checker's merged PRs (invariants.py): `"review"`, a review the board closed as pass on
    the head (the one closed last there); `"carried"`, such a pass a rebase kept; or
    `"mechanical"`, under the condition `decide` writes a mechanical success: a docs rule
    only where no review closed on the head, the operator's approval over a block too.

    `UNREAD` for a passed head whose patch ID the read could not get, while the head's own
    was read: the carry can't be judged (#3520). Not when the head's own ID is missing: its
    author controls it (a branch with no common ancestor fails every compare), so that fails
    closed. `UNREAD` too for a Docs index PR whose files past the first hundred GitHub did not
    give (`PullRequest.files_unread`, homelab#4874), while those the read has all match the rule:
    one failed request must not pause the factory over its own success. None when nothing
    stands behind it."""
    record = reviewed(items, pr.repo, pr.number, pr.head_sha, carry=pr)
    if record is not None and record["result"]["verdict"] == "pass":
        return "carried" if record.get(CARRIED_FROM) else "review"
    if mechanical(pr, cfg) is not None and (record is None or cfg.operator in pr.approved_by):
        return "mechanical"
    if record is None and pr.patch_ids_unread and _pass_unread(items, pr):
        return UNREAD
    if record is None and pr.files_unread and _docs_index(pr, cfg):
        return UNREAD
    return None


def tripwire_key(repo: str, number: int, head: str) -> str:
    """The key of the tripwire's item for this commit of this PR, in the board's spelling of
    a key (no `/` or `#`): `tripwire:homelab:12:<12 of the SHA>`."""
    return f"tripwire:{repo.split('/')[-1]}:{number}:{head[:12]}"


def decide_tripwire(prs: list[PullRequest], pipeline_items: list[dict[str, Any]], cfg: Config) -> list[Action]:
    known = {item.get("key") for item in pipeline_items}
    actions = []
    for pr in sorted(prs, key=lambda p: (p.repo, p.number)):
        # A head a push overtook during the read (#3402): its rule could not be judged, and
        # the next read judges the new head.
        if pr.state != "open" or pr.verdict != "success" or pr.head_unsettled:
            continue
        # A review that passed the head, a pass a rebase kept, or a mechanical success; and a
        # carry or a file list the read could not judge this pass, which the next full read asks
        # again.
        if behind(pr, pipeline_items, cfg) is not None:
            continue
        # A digest rule's success from before an image needed an attestation, or whose kept
        # answer was lost: `decide` withdraws it in this pass, and `merge_block` holds the head.
        if dependency_digests(pr) and reviewed(pipeline_items, pr.repo, pr.number, pr.head_sha, carry=pr) is None:
            continue
        # The approval's own success after a dismissal: `decide` withdraws it in this pass.
        if withdrawn_approval(pr, cfg):
            continue
        key = tripwire_key(pr.repo, pr.number, pr.head_sha)
        if key in known:
            continue
        where = f"{pr.repo}#{pr.number} at {pr.head_sha[:12]}"
        item = {
            "kind": "decision",
            "summary": (
                f"The status pipeline/review is success on {where}, and the board has no review item "
                "closed as pass on that commit: the factory did not write it. The factory is paused."
            ),
            "options": [
                "The status is expected (written by hand, or the board lost its records): resume the factory",
                "It is not expected: leave the factory paused and find what wrote it",
            ],
        }
        actions.append(
            Action("tripwire", pr.repo, pr.number, ("unmatched-verdict",), subject="pr", head=pr.head_sha, item=item, item_key=key)
        )
    return actions


class PastItems(Protocol):
    async def list_pipeline_items(self, closed_since: str | None = None) -> list[dict[str, Any]]: ...


class PatchIds(Protocol):
    def read_patch_ids(self, pr: PullRequest, heads: Collection[str]) -> PullRequest: ...


async def tripwire(
    prs: list[PullRequest], pipeline_items: list[dict[str, Any]], cfg: Config, board: PastItems, github: PatchIds, now: datetime
) -> tuple[list[Action], list[str]]:
    """`decide_tripwire`, with a look further back before it trips (homelab#4634): a PR open on
    one head longer than the item lookback outlives its review in the pass's read of the board.
    Returns the actions and the errors.

    The board is read again from when the oldest PR that would trip was opened: every review of
    a PR closed after that, the one of a carried pass included. Only the reviews are taken from
    that read: an old tripwire item does not keep a new one back. Nothing more is read while
    nothing trips, or for a PR opened within the lookback, whose reviews the pass has. When the
    read fails, it trips as before and the failure is an error of the pass."""
    actions = decide_tripwire(prs, pipeline_items, cfg)
    tripped = {(action.repo, action.number) for action in actions}
    edge = now - cfg.item_lookback
    older = [pr for pr in prs if (pr.repo, pr.number) in tripped and pr.created_at is not None and pr.created_at < edge]
    if not older:
        return actions, []
    try:
        past = await board.list_pipeline_items(min(pr.created_at for pr in older if pr.created_at).isoformat())
    except Exception as exc:  # noqa: BLE001 - the board's refusal is the message
        return actions, [f"tripwire: older reviews not read: {str(exc)[:200]}"]
    reviews = [item for item in past if item.get("kind") == "review"]
    backed = set()
    for pr in older:
        if behind(pr, reviews, cfg) is None and _pass_unread(reviews, pr):
            # A pass a rebase kept: the read has no patch ID of a head only an old review names.
            heads = review_heads(reviews, pr.repo).get(pr.number, set())
            pr = await asyncio.to_thread(github.read_patch_ids, pr, heads)
        if behind(pr, reviews, cfg) is not None:
            backed.add((pr.repo, pr.number))
    return [action for action in actions if (action.repo, action.number) not in backed], []


def _same(state: str, description: str, there: tuple[str | None, str | None] | None) -> bool:
    """The newest status on the commit already says this."""
    if there is None or there[0] != state:
        return False
    return state not in DESCRIBED or (there[1] or "") == description


def _before_verdict(pr: PullRequest, items: list[dict[str, Any]], superseded: dict[str, str]) -> tuple[str, str, str] | None:
    """The state, the description and the cause of the status for a head whose review has
    no verdict yet: queued, running or cancelled. None when none is to be written."""
    on_head = [
        item
        for item in items
        if item.get("kind") == "review"
        and item.get("open")
        and (item.get("fields") or {}).get("repo") == pr.repo
        and item["fields"].get("number") == pr.number
        and item["fields"].get("head_sha") == pr.head_sha
    ]
    for item in on_head:
        if item.get("id") not in superseded:
            return ("pending", RUNNING, "running") if item.get("held_by") else ("pending", QUEUED, "queued")
    for item in on_head:
        why = superseded[item["id"]]
        if why not in SILENT_CANCELS:
            return "error", f"review cancelled: {why}"[:VERDICT_DESCRIPTION_MAX], why
    return None


def decide(
    prs: list[PullRequest], pipeline_items: list[dict[str, Any]], cfg: Config, closing: list[Action] | tuple[Action, ...] = ()
) -> list[Action]:
    """`closing` is the pass's actions so far: a `supersede` of a review item there is a
    review cancelled."""
    superseded = {action.item_id: action.why[0] for action in closing if action.kind == "supersede" and action.item_id}
    actions = []
    for pr in sorted(prs, key=lambda p: (p.repo, p.number)):
        if pr.state != "open" or pr.head_unsettled:
            continue
        item = reviewed(pipeline_items, pr.repo, pr.number, pr.head_sha, carry=pr)
        rule = mechanical(pr, cfg)
        # The operator's approval comes before a review's verdict; a docs rule only applies
        # where no review closed on the head.
        if rule is not None and (item is None or cfg.operator in pr.approved_by):
            if pr.verdict != "success":
                status = {"description": rule[:VERDICT_DESCRIPTION_MAX], "url": None}
                actions.append(Action("verdict", pr.repo, pr.number, ("success",), subject="pr", head=pr.head_sha, item=status))
            continue
        if item is None:
            found = _before_verdict(pr, pipeline_items, superseded)
            if found is None and withdrawn_approval(pr, cfg):
                # The approval's success outlived it, and no review is queued yet (#3372).
                found = ("error", WITHDRAWN, "approval-dismissed")
            elif found is None and pr.verdict == "success" and dependency_digests(pr):
                # No rule covers it any more: an image it pins is unverified (homelab#3152).
                found = ("error", UNVERIFIED, "unverified-image")
            if found is None:
                continue
            state, description, cause = found
            if _same(state, description, (pr.verdict, pr.verdict_description)):
                continue
            # No item ID: the review item is open, and an action's ID reads as an item the
            # pass closes (the ticket caps leave those out).
            status = {"description": description, "url": None}
            actions.append(Action("verdict", pr.repo, pr.number, (state, cause), subject="pr", head=pr.head_sha, item=status))
            continue
        result = item["result"]
        state = STATES[result["verdict"]]
        if pr.verdict == state:
            continue
        comment = result.get("comment")
        # One line: a summary is prose, and a status's description takes no line break.
        summary = " ".join(str(result.get("summary") or "").split())
        old = item.get(CARRIED_FROM)
        if old:
            summary = f"Carried over from {old[:12]}, the same change rebased: {summary}"
        status = {
            "description": summary[:VERDICT_DESCRIPTION_MAX],
            "url": f"https://github.com/{pr.repo}/pull/{pr.number}#issuecomment-{comment}" if comment else None,
        }
        why = (state, "carried") if old else (state,)
        actions.append(
            Action("verdict", pr.repo, pr.number, why, item_id=item["id"], subject="pr", head=pr.head_sha, item=status)
        )
    return actions


def apply(actions: list[Action], github: Statuses, *, write: bool) -> tuple[int, list[str]]:
    """Write the decided verdicts. Returns how many statuses were written and the errors; one
    failed write does not stop the rest, and the next tick decides it again."""
    written, errors = 0, []
    if not write:
        return written, errors
    for action in actions:
        if action.kind != "verdict":
            continue
        assert action.head is not None and action.item is not None
        state = action.why[0]
        try:
            if _same(state, action.item["description"], github.verdict(action.repo, action.head)):
                # Written already: the read was the cache's, from before the status.
                continue
            github.write_verdict(action.repo, action.head, state, action.item["description"], action.item["url"])
            written += 1
            github.forget(action.repo)
        except Exception as exc:  # noqa: BLE001 - GitHub's refusal is the message
            errors.append(f"{action.key}: {str(exc)[:200]}")
    return written, errors

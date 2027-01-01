"""`python -m factory.orchestrator invariants`: did the trail keep its rules? (homelab#3107)

Three rules, checked after the fact over a window of time, from the merged PRs GitHub shows
and the board's pipeline items. Each rule is a pure function: what was read in, a `Checked`
out. It checks facts and fields, never an item's or a PR's text.

- **`merge-reviewed`** (`merges`): no PR merged without a review verdict on the head it
  merged with. Every PR merged in the window, in every repo of `factory.toml`, whoever merged
  it (the merge script, a session, the operator by hand). What stands behind the head is
  `verdicts.behind`, the tripwire's own rule: a review the board closed as `pass` on that
  head; a pass a rebase kept (`verdicts.carried`); or a mechanical success
  (`verdicts.mechanical`: the operator's approval of the head, on any PR and over a block;
  the Docs index PR; a handoff PR; a digest-only dependency PR). The status
  `pipeline/review` is not the record, since anything running as `core` can write one: it is
  only named on the line.
- **`close-evidenced`** (`closes`): no issue closed by an assess `close` without evidence for
  each done-when row. Every `assess` item closed in the window with the outcome `close`: its
  result has at least one done-when row, every row is `met`, and every row has evidence. The
  exemption is the board's own: a close that names `not_planned`, the decision item on the
  same subject that the operator answered. Which option they picked is text, and not read.
- **`closer-held`** (`closers`): no item closed by an actor that did not hold it. Every
  pipeline item closed in the window, by its `closed_by` and `held_by`. Who else may close
  (`_may_close`) is what the board's own code lets close:
  - the operator (`human:`), any item;
  - the reconciler, a stage's item nobody holds: as superseded; a `merge` item as done; a
    deploy-check it wrote closed, a record (`created_at` is `closed_at`). And an operator's
    item a person holds, as done on the fact the item declared (`closes_on`: the result
    names the `fact`), or, a `decision` it wrote itself, as superseded once the fact it
    asked about went away (`reconciler.takes_back`, homelab#4432);
  - the gateway, a `kubectl` item a person holds, as done when its run exited 0 (the cause
    `run`);
  - the board itself, a stage's item nobody holds, as superseded: for the dispatcher's claim
    under another hash (`stale`), for Alertmanager's resolved page (`alert-resolved`), and
    for an incident run that folded the page into its own (`folded`);
  - the board itself, an `approver` item and no other kind, as superseded: for the gateway
    that withdrew it (`withdrawn`), whether a run held it or nobody did, and for the
    dispatcher whose claim on it ran out (`expired`) or was released (`released`), which
    leaves it held by nobody.
  The nightly closes only items it holds, which is the rule itself.

**Unknown is never a pass.** What a rule could not judge is counted as unknown, with why:

- `merge-reviewed`: a patch ID GitHub did not give (`patch-ids-unread`: a carried pass can't
  be judged), a Docs index PR whose files past the first hundred GitHub did not give
  (`files-unread`, homelab#4874), a dependency PR whose digest rule got no answer
  (`digests-unread`), a digest-only one that pins an image of ours that needs an attestation that
  no kept answer verifies (`unverified-image`, attestations.py, homelab#3152: it merged before
  the image needed one, its digest never verified, or the answers were lost. A digest that
  verified only after the merge counts as verified), and every
  merge while the review stage is not in `switched_on` (`review-off`).
- `close-evidenced`: an assess item closed as done with no result (`no-result`), and a
  `not_planned` decision the board did not give (`decision-unread`).
- `closer-held`: an item with no `closed_by` (`no-closer`). The board records the closer
  since factory-board's migration 0026 (`items.closed_by`), and a closed item's view, which
  `list_pipeline_items` answers, shows it since factory-board#83. An item closed before that
  migration has none.

A source that could not be read at all (the board, a repo's merged PRs, a repo with more
merges than `github.MERGED_PAGES` pages hold) is in the report's `unread`, and a rule that
needs it is not checked, or covers only what was read.

**Limits.** The board's read is `list_pipeline_items`, with the reconciler's token: the
stages' items, every pr-approve and pr-merge item, and the operator's items the reconciler
wrote. An item a session, a run or the nightly wrote for the operator is not in it, so
`closer-held` does not cover those. The review records are read as far back as the item
lookback before the window: a PR whose review closed longer ago than that reads as
unreviewed, as it does to the tripwire. The rules are today's: a window that reaches back
before the review stage was switched on (2026-11-27), or before a repo was listed, reports
what merged then.

The command prints one `event=invariant` line per violation, one `event=unchecked` line per
unknown, one `event=unread` line per source, and a count per rule; and writes the same as a
JSON report. Its exit code is `PASS` (0) when nothing was broken and everything was checked,
`VIOLATION` (1) when a rule was broken, whatever else, and `UNCHECKED` (3) when no rule was
seen broken and something could not be checked. A command that fails exits 3 too. It writes
nothing to GitHub or the board.
"""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Protocol

from . import attestations, verdicts
from .config import Config
from .github import MERGED_PAGES, PullRequest
from .reconciler import RECONCILER

PASS, VIOLATION, UNCHECKED = 0, 1, 3

GATEWAY = "process:gateway"
# The board's own closes of a stage's item nobody holds, as (who was acting, the result's
# cause): factory-board's `claim_item` (migrations/0031_plan_kind.sql) and `alert_resolved`
# (0029_incident_timeline.sql). `fold_page` (0030) is a run's, any run's: see `_may_close`.
BOARD_CLOSES = frozenset({("process:dispatcher", "stale"), ("process:alertmanager", "alert-resolved")})
# The same for an `approver` item alone: factory-board's `withdraw_approver`, `expire_claims`
# and `release_claim` (migrations/0044_approver_kind.sql). Only the first may find it held.
APPROVER_CLOSES = frozenset({(GATEWAY, "withdrawn"), ("process:dispatcher", "expired"), ("process:dispatcher", "released")})


@dataclass(frozen=True)
class Finding:
    """One PR, issue or item a rule broke on, or could not judge. `subject` is `owner/repo#n`
    or an item's ID; `facts` are the fields the line and the report show beside it."""

    subject: str
    why: str
    facts: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Checked:
    """One rule over the window: how many subjects it saw, which broke it and which it could
    not judge. `checked` is false when what it reads was not read: it saw nothing."""

    rule: str
    seen: int = 0
    violations: tuple[Finding, ...] = ()
    unknown: tuple[Finding, ...] = ()
    checked: bool = True

    @property
    def passed(self) -> int:
        return self.seen - len(self.violations) - len(self.unknown)


@dataclass(frozen=True)
class Trail:
    """What was read for a window. `items` is None when the board did not answer; `decisions`
    are the items the assess closes name in `not_planned`, by ID, where the board gave them;
    `unread` names each source that could not be read, or not in full."""

    prs: tuple[PullRequest, ...] = ()
    items: list[dict[str, Any]] | None = None
    decisions: Mapping[str, dict[str, Any]] | None = None
    unread: tuple[str, ...] = ()


@dataclass(frozen=True)
class Report:
    since: datetime
    until: datetime
    repos: tuple[str, ...]
    rules: tuple[Checked, ...]
    unread: tuple[str, ...]

    @property
    def exit_code(self) -> int:
        if any(rule.violations for rule in self.rules):
            return VIOLATION
        if self.unread or any(rule.unknown or not rule.checked for rule in self.rules):
            return UNCHECKED
        return PASS

    @property
    def result(self) -> str:
        return {PASS: "pass", VIOLATION: "violation", UNCHECKED: "unchecked"}[self.exit_code]

    def lines(self) -> list[str]:
        """The report as key=value lines: the violations first, the counts last."""
        out = []
        for event, kept in (("invariant", "violations"), ("unchecked", "unknown")):
            for rule in self.rules:
                for found in getattr(rule, kept):
                    facts = "".join(f" {key}={value}" for key, value in found.facts)
                    out.append(f"event={event} rule={rule.rule} subject={found.subject} why={found.why}{facts}")
        # A source's error is GitHub's or the board's message: one word a field, so no spaces.
        out += [f"event=unread source={source.replace(' ', '_')}" for source in self.unread]
        for rule in self.rules:
            counts = f"seen={rule.seen} passed={rule.passed} violations={len(rule.violations)} unknown={len(rule.unknown)}"
            out.append(f"event=rule rule={rule.rule} checked={'yes' if rule.checked else 'no'} {counts}")
        window = f"since={self.since.isoformat()} until={self.until.isoformat()}"
        out.append(f"event=invariants result={self.result} {window} repos={len(self.repos)} unread={len(self.unread)}")
        return out

    def as_json(self) -> dict[str, Any]:
        def found(kept: tuple[Finding, ...]) -> list[dict[str, str]]:
            return [{"subject": one.subject, "why": one.why, **dict(one.facts)} for one in kept]

        return {
            "result": self.result,
            "exit_code": self.exit_code,
            "since": self.since.isoformat(),
            "until": self.until.isoformat(),
            "repos": list(self.repos),
            "unread": list(self.unread),
            "rules": [
                {
                    "rule": rule.rule,
                    "checked": rule.checked,
                    "seen": rule.seen,
                    "passed": rule.passed,
                    "violations": found(rule.violations),
                    "unknown": found(rule.unknown),
                }
                for rule in self.rules
            ],
        }


def _closed_in(item: dict[str, Any], since: datetime, until: datetime) -> bool:
    """The item closed from `since` to before `until`."""
    if item.get("open") or not item.get("closed_at"):
        return False
    return since <= datetime.fromisoformat(item["closed_at"]) < until


def merges(prs: tuple[PullRequest, ...], items: list[dict[str, Any]], cfg: Config, since: datetime, until: datetime) -> Checked:
    """`merge-reviewed`. `prs` as `GitHub.merged` reads them: each at the head it merged
    with, with that head's approvals, patch IDs and digest rule."""
    seen, violations, unknown = 0, [], []
    for pr in sorted(prs, key=lambda p: (p.repo, p.number)):
        if pr.state != "merged" or pr.merged_at is None or not since <= pr.merged_at < until:
            continue
        seen += 1
        facts = (("head", pr.head_sha[:12]), ("author", pr.author or "none"), ("status", pr.verdict or "none"))
        subject = f"{pr.repo}#{pr.number}"
        if "review" not in cfg.switched_on:
            unknown.append(Finding(subject, "review-off", facts))
            continue
        behind = verdicts.behind(pr, items, cfg)
        if behind == verdicts.UNREAD:
            unknown.append(Finding(subject, "files-unread" if pr.files_unread else "patch-ids-unread", facts))
        elif behind is None and pr.head_unsettled:
            unknown.append(Finding(subject, "digests-unread", facts))
        elif behind is None:
            blocked = verdicts.reviewed(items, pr.repo, pr.number, pr.head_sha) is not None
            if not blocked and verdicts.dependency_digests(pr) and attestations.unverified(pr, cfg):
                unknown.append(Finding(subject, "unverified-image", facts))
                continue
            violations.append(Finding(subject, "review-blocked" if blocked else "no-review-record", facts))
    return Checked("merge-reviewed", seen, tuple(violations), tuple(unknown))


def _assess_closes(items: list[dict[str, Any]], since: datetime, until: datetime) -> list[dict[str, Any]]:
    """The `assess` items a run closed in the window, oldest close first."""
    found = [item for item in items if item.get("kind") == "assess" and item.get("resolution") == "done" and _closed_in(item, since, until)]
    return sorted(found, key=lambda item: (item["closed_at"], item["id"]))


def named_decisions(items: list[dict[str, Any]], since: datetime, until: datetime) -> list[str]:
    """The items the window's assess closes name in `not_planned`: `closes` needs each."""
    named = {(item.get("result") or {}).get("not_planned") for item in _assess_closes(items, since, until)}
    return sorted(name for name in named if isinstance(name, str))


def closes(items: list[dict[str, Any]], decisions: Mapping[str, dict[str, Any]], since: datetime, until: datetime) -> Checked:
    """`close-evidenced`. The board refuses such a close when it is made (factory-board's
    `AssessResult`); this reads the record it kept."""
    seen, violations, unknown = 0, [], []
    for item in _assess_closes(items, since, until):
        result = item.get("result")
        facts = (("item", item["id"]),)
        subject = str(item.get("subject") or item["id"]).rpartition(" ")[2]
        if not isinstance(result, dict) or "outcome" not in result:
            seen += 1
            unknown.append(Finding(subject, "no-result", facts))
            continue
        if result["outcome"] != "close":
            continue
        seen += 1
        named = result.get("not_planned")
        if named is not None:
            decision = decisions.get(named)
            if decision is None:
                unknown.append(Finding(subject, "decision-unread", (*facts, ("decision", str(named)))))
            elif (
                decision.get("kind") != "decision"
                or decision.get("resolution") != "answered"
                or decision.get("subject") != item.get("subject")
            ):
                violations.append(Finding(subject, "not-planned-unanswered", (*facts, ("decision", str(named)))))
            continue
        rows = result.get("done_when") or []
        counted = (*facts, ("rows", str(len(rows))))
        if not rows:
            violations.append(Finding(subject, "no-done-when", counted))
        elif any(row.get("state") != "met" for row in rows):
            violations.append(Finding(subject, "row-not-met", counted))
        elif any(not str(row.get("evidence") or "").strip() for row in rows):
            violations.append(Finding(subject, "row-without-evidence", counted))
    return Checked("close-evidenced", seen, tuple(violations), tuple(unknown))


def _may_close(item: dict[str, Any], closer: str) -> bool:
    """Whether `closer` may have closed this item: its holder, or one of the closers the
    board's own code lets close an item it does not hold (the module's docstring)."""
    holder = item.get("held_by")
    result = item.get("result") or {}
    resolution, cause = item.get("resolution"), result.get("cause")
    operators = item.get("assignee") == "operator"
    unheld_stage = holder is None and not operators
    held_by_person = operators and (holder or "").startswith("human:")
    if closer == holder or closer.startswith("human:"):
        return True
    if closer == RECONCILER and unheld_stage:
        record = item.get("kind") == "deploy-check" and item.get("created_at") == item.get("closed_at")
        return resolution == "superseded" or item.get("kind") == "merge" or record
    if closer == RECONCILER:
        taken_back = resolution == "superseded" and item.get("kind") == "decision" and item.get("created_by") == RECONCILER
        return held_by_person and (taken_back or (resolution == "done" and "fact" in result))
    if item.get("kind") == "approver" and resolution == "superseded" and (closer, cause) in APPROVER_CLOSES:
        return holder is None or (closer == GATEWAY and holder.startswith("run:"))
    if closer == GATEWAY:
        return held_by_person and resolution == "done" and cause == "run"
    if unheld_stage and resolution == "superseded":
        return (closer, cause) in BOARD_CLOSES or (closer.startswith("run:") and cause == "folded")
    return False


def closers(items: list[dict[str, Any]], since: datetime, until: datetime) -> Checked:
    """`closer-held`. An item without `closed_by` is unknown: it closed before the board
    recorded the closer (the module's docstring)."""
    seen, violations, unknown = 0, [], []
    for item in sorted(items, key=lambda item: item["id"]):
        if not _closed_in(item, since, until):
            continue
        seen += 1
        closer = item.get("closed_by")
        facts = (("kind", str(item.get("kind"))), ("resolution", str(item.get("resolution"))))
        if not isinstance(closer, str) or not closer:
            unknown.append(Finding(item["id"], "no-closer", facts))
        elif not _may_close(item, closer):
            who = (("closed_by", closer), ("held_by", item.get("held_by") or "nobody"))
            violations.append(Finding(item["id"], "not-holder", (*facts, *who)))
    return Checked("closer-held", seen, tuple(violations), tuple(unknown))


def check(trail: Trail, cfg: Config, since: datetime, until: datetime) -> Report:
    """The three rules over what was read. Without the board's items no rule is checked:
    the review records are there too."""
    if trail.items is None:
        rules = tuple(Checked(rule, checked=False) for rule in ("merge-reviewed", "close-evidenced", "closer-held"))
    else:
        rules = (
            merges(trail.prs, trail.items, cfg, since, until),
            closes(trail.items, trail.decisions or {}, since, until),
            closers(trail.items, since, until),
        )
    return Report(since, until, tuple(repo.name for repo in cfg.repos), rules, trail.unread)


class Merged(Protocol):
    def merged(
        self, repo: str, since: datetime, until: datetime, issue_repo: str, reviewed_heads: Mapping[int, Any]
    ) -> tuple[list[PullRequest], bool]: ...


class Items(Protocol):
    async def list_pipeline_items(self, closed_since: str | None = None) -> list[dict[str, Any]]: ...
    async def get_item(self, item_id: str) -> dict[str, Any]: ...


async def read(
    cfg: Config, github: Merged, board: Items, since: datetime, until: datetime, attested: frozenset[str] = frozenset()
) -> Trail:
    """Read the window's trail: the board first, since GitHub's read asks for the patch IDs
    of the heads the review items name. Three reads, no write. A source that fails is named
    in `unread`, and the rest is still read; without the board GitHub is not asked."""
    unread = []
    try:
        # The review records behind a merge may be older than the window: as the tick reads.
        items = await board.list_pipeline_items((since - cfg.item_lookback).isoformat())
    except Exception as exc:  # noqa: BLE001 - the board's refusal is the message
        return Trail(unread=(f"board: {type(exc).__name__}: {str(exc)[:200]}",))
    decisions = {}
    for item_id in named_decisions(items, since, until):
        try:
            decisions[item_id] = await board.get_item(item_id)
        except Exception as exc:  # noqa: BLE001 - `closes` counts the close that names it as unknown
            unread.append(f"board item {item_id}: {type(exc).__name__}: {str(exc)[:200]}")
    prs: list[PullRequest] = []
    for repo in cfg.repos:
        try:
            found, complete = await asyncio.to_thread(
                github.merged, repo.name, since, until, cfg.issue_repo, verdicts.review_heads(items, repo.name)
            )
        except Exception as exc:  # noqa: BLE001 - GitHub's refusal is the message
            unread.append(f"github {repo.name}: {type(exc).__name__}: {str(exc)[:200]}")
            continue
        # The image digests the tick saw verify (`attestations.attested`): the digest rule asks.
        prs += [replace(pr, attested=attested) for pr in found]
        if not complete:
            unread.append(f"github {repo.name}: over {MERGED_PAGES * 50} PRs changed since the window began")
    return Trail(tuple(prs), items, decisions, tuple(unread))

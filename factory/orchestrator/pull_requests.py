"""The reconciler's PR side: which items follow from the facts on a PR.

`decide` is pure, like the issue side: PRs, the board's pipeline items (open ones and those
closed within the item lookback) and each repo's CODEOWNERS in, actions out. A close comes
before the write that replaces it.

The rules (work/3001-backlog-loop.md, "Triggers and concurrency", "Stages"):

- A PR from a fork, or by anyone else who is not a trusted author or a dependency bot, gets a
  `decision` item when it is ready and nothing else while open; decisions are only logged in
  build step 3.
- **A dependency bot's PR** (#3001, "Dependency and bot PRs"; nothing while its author is in
  `ignored_authors`): one at a time a repo (`_starts`, `_in_flight`), except that a merged
  bump whose deploy check has waited `OPERATOR_WAIT` (6 hours) on an open `decision` or
  `terraform-apply` item no longer holds the next one (#3413). A bump under the repo's
  `session_paths`, or over 100 files, gets a `session` item once (`/dependency-upgrades <n>`)
  and nothing else. One that conflicts gets nothing: the bot rebases it. The PR its repo may
  start gets a `review` item, or, digest-only, its `merge` item straight away. Its head goes
  to the operator (`pr-approve`, `_bot_approval`) once the review closed on it, when it is a
  major, held by `manual-review`, on a code-owned path or blocked, with the review's summary;
  a digest-only one on a code-owned path at its start. A head the bot rebased without
  changing the diff takes the pass of the review before (`verdicts.carried`, #3520): it
  keeps its turn, gets no new review and goes on as if the review had closed on it. The
  operator's approval overrides a
  review's block. No continuation item: no stage owns the bot's branch. A head red for
  `RED_CI` (24 hours, from the earliest failure on it now) gets one `assess` item on the PR,
  its note naming the head; a new head starts the clock again. **The hold**: no bump starts
  in a repo while the issue assess filed for an unhealthy bump there is open, unless it
  carries `hold-lifted` (`dependencies.holds`), nor while a merged bump's assess item is open.
  **The revert rule**: a PR that puts back a version a revert merged in the last 30 days took
  out (`PullRequest.reverted_by`, read in github.py from the revert's `Reverts #<n>` and the
  reverted PR's diff) gets a `decision` and no review or merge until the operator approves it.
- **review**: a ready PR with green checks on its head that the operator has not approved,
  once per head commit. A head that conflicts with its base gets none: it can't merge, and
  its rebase makes a new head with a review of its own (the operator, 2026-11-28). A
  conflict GitHub has not computed yet counts as none, and a review item already open
  when the conflict shows stays. A review item nobody holds is superseded when the head
  moves, the checks fail, the PR goes back to draft, is approved, merged or closed, or a
  review of the same change passes (`carried`, #3520). A head whose change a review passed
  on another head gets none (`verdicts.carried`).
- **work** (a continuation item): only on the factory's own branch `fix/loop-<N>`, by the
  App, when the ready PR conflicts, a check on its head failed, or the review the board
  closed last on its head is a `fixable` block (cause `review-block`); once per head commit
  and cause. After `continuation_limit` of them on one PR, or `fixable_rounds` of the
  `review-block` ones, the next is a `decision` item. A conflict GitHub has not computed
  yet (`UNKNOWN`) writes none, and an open `conflict` one stays: only a `MERGEABLE` read
  of its head, or a new head, ends it (#3497).
- **pr-approve**: a ready PR with green checks whose diff touches a code-owned path (or any
  PR, with `[merge] approve_every_pr`, or in a repo whose entry sets it) and which the operator has not approved on its head. The reconciler holds the item: it closes
  it as done on the approval or the merge, and as superseded when the head moves, the PR
  goes back to draft or is closed. An item someone else wrote (a session's, held by the
  operator) is left alone, and stands in the new one's place. One the operator rejected is
  not written again for the same head. With each one written, the operator is asked for a
  review on GitHub (`request_reviews`): CODEOWNERS asks only for a code-owned path, and only
  when the PR is opened or leaves draft.
- **merge**: a PR the factory may merge at its head (`merge_block` says why not), once per
  head: ready, by a trusted author or a dependency bot and not from a fork, green, without a
  conflict, with `pipeline/review` `success` on the head and a review the board closed as
  `pass` there (a digest-only dependency PR, `verdicts.dependency_digests`, needs none where
  no review closed on the head), in a repo with `merge = true`, with the operator's approval
  of the head when the diff touches a code-owned path, `[merge] approve_every_pr` is set or the repo's entry sets it,
  or when a bot's bump that is not digest-only is a major or held by `manual-review`
  (`dependencies.operator_approves`), and with nothing of the operator's open on the PR. A
  bot's PR under the repo's `session_paths` is never merged here: the operator's interactive
  session does it (`dependency-session`). Nobody claims a
  `merge` item: the merge script (merge.py) takes the open ones in the tick. It is superseded
  when any of that stops holding, closed as done when GitHub shows the merge, and
  superseded when the PR is closed. A conflict GitHub has not computed yet (`UNKNOWN`,
  `conflict-unknown`, the last condition asked) writes no merge item and supersedes none:
  the next decided read does (#3497).
- **pr-merge**: written by the merge script, not here, when GitHub refuses a merge. The
  reconciler holds it like a pr-approve item: done on the merge, superseded when the head
  moves, the PR goes back to draft or is closed. Any pr-merge item on a head, open or
  closed, settles that head: no `merge` item is written for it again.
- **deploy-check**: one per merged PR, with the issues the PR references. Written closed
  when the merge deploys nothing here (a satellite: "deploys through homelab"; no changed
  path under the repo's `deploy_paths`: "nothing to deploy"); otherwise claimable from
  `deploy_check_delay` after the merge. The ones written closed come after every open one
  of the pass: a closed one wakes assess for an issue no open deploy-check names yet. A
  merge under one of the repo's `hand_applied` prefixes first gets one `terraform-apply`
  item per module for the operator, and its deploy-check waits on them (`after`, #3312).
  A Markdown file under a prefix does not count (#3389). A dependency PR's deploy check
  names the repo's bumps merged before it whose own check is still open (`alongside`,
  #3413): the runner hands them to the run, which attributes a fault to any of them.
- A trusted author's PR closed unmerged is a `decision` item.
- **Urgent** (#3460): a PR's `review`, `merge` and `deploy-check` items are written urgent
  when the PR references an issue that an open urgent item on the board is about (its
  `issue`, `ticket` or `issues`), or when it came from an urgent `work` item: one whose run
  closed naming the PR, an open one on the issue the PR's `fix/loop-<N>` branch is for, or a
  continuation item on the PR. Every other item is ordinary. The board's items are the
  pipeline's (`list_pipeline_items`) and the operator's open ones (`list_items`, read every
  pass), so an urgent decision or a bumped item of the operator's on the issue counts too.
  An item that is already open keeps its own urgency.
- An item a run holds is never closed here.

The verdict of a closed `review` item, and the mechanical ones, are written by verdicts.py.
Not built yet: a `pr-merge` item for a PR in a repo the factory may not merge, the
`review-block` continuation and the satellite chain.
"""

import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from . import codeowners, dependencies, verdicts
from .config import Config, Repo
from .github import DEPENDENCY_AUTHORS, Issue, PullRequest
from .reconciler import RECONCILER, Action, _tickets

FACTORY_BRANCH = re.compile(r"fix/loop-\d+")
PR_ITEM_KINDS = ("pr-approve", "pr-merge")
# The items that, open on a dependency PR, put it in flight (`_in_flight`).
IN_FLIGHT_KINDS = ("review", "merge", *PR_ITEM_KINDS)
# How much of a review's summary a dependency PR's pr-approve item carries (the review
# role's "A dependency pull request" tells the run so; the item's summary is 500 at most).
REVIEW_SUMMARY_SHOWN = 300
# A closed item with one of these resolutions settles its head commit: it is not written again.
SETTLED = ("done", "rejected")
# A dependency PR whose head stays red this long gets an assess item on the PR (#3001,
# "Dependency and bot PRs"): the clock is per head, so a rebase starts it again.
RED_CI = timedelta(hours=24)
# A repo's hold after an unhealthy bump: once its issue has been open this long, the operator
# gets an urgent item about it (#3001, "Dependency and bot PRs").
HOLD_NUDGE = timedelta(days=7)
# A merged bump whose open deploy check has waited this long on an operator item stops
# holding its repo's next bump (#3413, the operator's answer of 2026-12-02).
OPERATOR_WAIT = timedelta(hours=6)
# The operator items a deploy check waits on: the board's decision after two failed runs,
# and a hand-applied module's apply (`after`, #3312).
WAIT_KINDS = ("decision", "terraform-apply")
PR_SUBJECT = re.compile(r"pr (\S+)#(\d+)")
# `merge_block`'s answer while GitHub has not computed whether the head conflicts (`UNKNOWN`):
# no merge item is written, and an open one stays until a decided read (#3497).
CONFLICT_UNKNOWN = "conflict-unknown"


def _by_pr(items: list[dict[str, Any]]) -> dict[tuple[str, int], list[dict[str, Any]]]:
    found: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for item in items:
        fields = item.get("fields") or {}
        if (item.get("subject") or "").startswith("pr ") and "repo" in fields and "number" in fields:
            found.setdefault((fields["repo"], fields["number"]), []).append(item)
        elif item.get("kind") == "assess" and isinstance(fields.get("pr"), dict):
            # An assess item about a PR (the red-CI clock's, or the board's after an
            # unhealthy deploy check) names it under `pr`.
            found.setdefault((fields["pr"].get("repo"), fields["pr"].get("number")), []).append(item)
    return found


def _urgent_issues(pipeline_items: list[dict[str, Any]], operator_items: list[dict[str, Any]]) -> frozenset[tuple[str, int]]:
    """The issues an open urgent item on the board is about, as (repo, number): a pipeline
    item, or one of the operator's open items (`list_items`, which lists open ones only)."""
    found: set[tuple[str, int]] = set()
    for item in pipeline_items:
        if item.get("open") and item.get("urgent") is True:
            found |= _tickets(item, {})
    for item in operator_items:
        if item.get("open", True) and item.get("urgent") is True:
            found |= _tickets(item, {})
    return frozenset(found)


def _from_urgent_work(pr: PullRequest, urgent_work: list[dict[str, Any]]) -> bool:
    """The PR came from one of these urgent `work` items: its run closed naming the PR
    (`result.pr`), it is a continuation item on the PR, or it is open on the issue the
    factory's branch `fix/loop-<N>` is for, in the PR's repo (its run is still on it)."""
    branch = FACTORY_BRANCH.fullmatch(pr.head_ref) is not None and pr.author.startswith("app/")
    issue = int(pr.head_ref.removeprefix("fix/loop-")) if branch else None
    for item in urgent_work:
        fields = item.get("fields") or {}
        result = item.get("result")
        named = result.get("pr") if isinstance(result, dict) else None
        if isinstance(named, dict) and (named.get("repo"), named.get("number")) == (pr.repo, pr.number):
            return True
        if (fields.get("repo"), fields.get("number")) == (pr.repo, pr.number):
            return True
        ticket = fields.get("issue") or {}
        if item.get("open") and issue is not None and fields.get("repo") == pr.repo and ticket.get("number") == issue:
            return True
    return False


def _urgent(pr: PullRequest, urgent_issues: frozenset[tuple[str, int]], urgent_work: list[dict[str, Any]], cfg: Config) -> bool:
    """Whether the PR's review, merge and deploy-check items are written urgent (#3460)."""
    return any((cfg.issue_repo, number) in urgent_issues for number in pr.issues) or _from_urgent_work(pr, urgent_work)


def _red_ci_note(pr: PullRequest) -> str:
    """The red-CI assess item's note: the head it is about, and since when it is red. The
    head's first 12 characters in it settle that head: one item a head."""
    assert pr.failed_since is not None
    return f"Red CI on {pr.head_sha[:12]} since {pr.failed_since:%Y-%m-%d %H:%M} UTC: read the failing checks."


def _red_ci(pr: PullRequest, items: list[dict[str, Any]], now: datetime | None) -> dict[str, Any] | None:
    """The assess item for a dependency PR whose head has been red for `RED_CI`, or None:
    once a head, open or closed."""
    if now is None or pr.checks != "failed" or pr.failed_since is None or now - pr.failed_since < RED_CI:
        return None
    marker = f" {pr.head_sha[:12]} "
    if any(item["kind"] == "assess" and marker in f" {(item.get('fields') or {}).get('note') or ''} " for item in items):
        return None
    return {"kind": "assess", "pr": {"repo": pr.repo, "number": pr.number}, "note": _red_ci_note(pr)}


def _open(items: list[dict[str, Any]], *kinds: str) -> dict[str, Any] | None:
    return next((item for item in items if item["kind"] in kinds and item.get("open")), None)


def _fixable(items: list[dict[str, Any]], pr: PullRequest) -> bool:
    """The review the board closed last on the PR's head is a block the author can fix."""
    record = verdicts.reviewed(items, pr.repo, pr.number, pr.head_sha)
    return record is not None and record["result"].get("verdict") == "block" and record["result"].get("block") == "fixable"


def _rounds(items: list[dict[str, Any]]) -> int:
    """The PR's continuation items for a fixable review, superseded ones included."""
    return sum(item["kind"] == "work" and (item.get("fields") or {}).get("cause") == "review-block" for item in items)


def _settled(items: list[dict[str, Any]], kind: str, head: str, cause: str | None = None) -> bool:
    """An item of this kind for this head (and cause) is open, or closed with a result."""
    for item in items:
        fields = item["fields"]
        if item["kind"] != kind or fields.get("head_sha") != head:
            continue
        if cause is not None and fields.get("cause") != cause:
            continue
        if item.get("open") or item.get("resolution") in SETTLED:
            return True
    return False


def _code_owned(pr: PullRequest, owners: str) -> list[str]:
    """The CODEOWNERS patterns the diff touches. Past the first 100 changed paths the rest
    is unknown: such a PR counts as code-owned."""
    return codeowners.owned(owners, pr.files) or ([] if pr.files_complete else ["over 100 changed files"])


def _approve_every(pr: PullRequest, cfg: Config) -> bool:
    """Every PR here needs the operator's approval of its head: `[merge] approve_every_pr`,
    or the repo's own (factory-board, whose gate must not rest on its own CODEOWNERS)."""
    return cfg.approve_every_pr or any(repo.name == pr.repo and repo.approve_every_pr for repo in cfg.repos)


def _needs_approval(pr: PullRequest, owners: str, cfg: Config) -> bool:
    return bool(_code_owned(pr, owners)) or _approve_every(pr, cfg)


def _session_bump(pr: PullRequest, repo: Repo) -> bool:
    """A bump that rolls out through an apply (the `dependency-upgrades` skill's types B to E):
    the operator's interactive session merges it, digest-only or not (#3001, "Dependency and
    bot PRs"). Past the first 100 changed paths the rest is unknown: such a PR counts as one."""
    if not pr.files_complete:
        return True
    return bool(repo.session_paths) and any(path.startswith(repo.session_paths) for path in pr.files)


def merge_block(pr: PullRequest, items: list[dict[str, Any]], owners: str, cfg: Config) -> str | None:
    """Why the factory may not merge this PR at its head, or None when it may. `items` are
    the board's items on this PR. The reconciler asks before it writes a `merge` item and to
    supersede one; the merge script asks again on its own fresh read of the PR. Every
    condition is a fact: the PR's body is never read."""
    if pr.state != "open":
        return pr.state
    repo = next((repo for repo in cfg.repos if repo.name == pr.repo and repo.merge), None)
    if repo is None:
        return "repo-not-merged"
    bot = pr.author in DEPENDENCY_AUTHORS
    if (pr.author not in cfg.trusted_authors and not bot) or pr.from_fork:
        return "untrusted-author"
    if bot and _session_bump(pr, repo):
        return "dependency-session"
    if bot and pr.reverted_by is not None and cfg.operator not in pr.approved_by:
        # A merge item queued before the revert merged stops here (the revert rule).
        return "reverted-version"
    digests = verdicts.dependency_digests(pr)
    if pr.is_draft:
        return "not-ready"
    if pr.checks != "green":
        return f"checks-{pr.checks}"
    if pr.conflicting:
        return "conflict"
    if pr.verdict != "success":
        return "no-verdict"
    # The status alone is not enough: anything running as `core` can write one. The board
    # has to hold the review that passed this commit (what the tripwire compares, too), or,
    # where no review closed on it, the head has to be a digest-only dependency PR: the rule
    # recomputed from this read is the record behind the verdict writer's success. A review
    # that closed on the head counts over the rule, as it does for the writer.
    # On a bot's PR the operator's approval of the head overrides a review's block (#3001,
    # "A block on a bot PR is never a continuation item"); the review still has to have run.
    # A pass a rebase kept counts as the head's own (verdicts.carried, #3520).
    record = verdicts.reviewed(items, pr.repo, pr.number, pr.head_sha, carry=pr)
    overridden = bot and cfg.operator in pr.approved_by
    if (record is None and not digests) or (record is not None and record["result"]["verdict"] != "pass" and not overridden):
        return "no-review-record"
    # A bot's bump that is not digest-only also needs the approval when it is a major (or its
    # type can't be read) or a `manual-review` rule holds it: a passed review is enough only
    # for a patch or a minor (dependencies.operator_approves).
    held = bot and not digests and dependencies.operator_approves(pr) is not None
    if (held or _needs_approval(pr, owners, cfg)) and cfg.operator not in pr.approved_by:
        return "not-approved"
    for item in items:
        if item["kind"] == "pr-merge" and item["fields"].get("head_sha") == pr.head_sha:
            # The merge script's own item says GitHub refused this head; anyone else's says
            # the operator was asked to merge it.
            return "refused" if item.get("held_by") == RECONCILER else "operator-merges"
    if _open(items, *PR_ITEM_KINDS) is not None:
        return "operator-item"
    # Last, so that it shows only when everything else holds: a merge item's supersede
    # ignores it (#3497), and must not miss a condition that did stop holding.
    if pr.conflict_unknown:
        return CONFLICT_UNKNOWN
    return None


def _ticket(pr: PullRequest, cfg: Config) -> list[dict[str, Any]]:
    return [{"repo": cfg.issue_repo, "number": number} for number in pr.issues]


def _apply_items(
    pr: PullRequest, hand_applied: tuple[tuple[str, str], ...], cfg: Config
) -> tuple[tuple[str, dict[str, Any]], ...]:
    """The operator's terraform-apply items for a merged PR's hand-applied modules, as
    (key, item), by module. Their Done is the deploy fact: nothing at home shows the
    change, so the deploy-check waits on them (#3312). The key, `apply:<repo>:<pr>:<module>`
    (the tripwire keys' spelling: the board's keys take no `#` or `/`), keeps one open per PR
    and module; the ticket is the first issue the PR references, if any. Only the files the
    read has count: a PR past 100 changed files (`files_complete` false) gets no item for a
    module touched only past that, and its deploy-check polls as before. A Markdown file
    (`*.md`) does not count: Terraform reads none, so a PR whose files under a prefix are all
    Markdown has nothing to apply there (#3389). Every other file counts, since a module can
    read any file through `templatefile` or `file`."""
    touched: dict[str, list[str]] = {}
    for prefix, module in hand_applied:
        if any(path.startswith(prefix) and not path.endswith(".md") for path in pr.files):
            touched.setdefault(module, []).append(prefix)
    tickets = _ticket(pr, cfg)
    name = pr.repo.split("/")[-1]
    applies = []
    for module, prefixes in sorted(touched.items()):
        under = ", ".join(prefixes)
        applies.append((
            f"apply:{name}:{pr.number}:{module}",
            {
                "kind": "terraform-apply",
                "ticket": tickets[0] if tickets else None,
                "summary": f"{name}#{pr.number} is merged: apply {module}. Its deploy check waits on this item's Done.",
                "module": module,
                "pr": {"repo": pr.repo, "number": pr.number},
                "expected_plan": f"The change of {name}#{pr.number} under {under}; anything else in the plan is drift to read first.",
            },
        ))
    return tuple(applies)


def _bot(pr: PullRequest, cfg: Config) -> bool:
    """A dependency bot's PR the reconciler acts on: not from a fork, its author not ignored."""
    return pr.author in DEPENDENCY_AUTHORS and not pr.from_fork and pr.author not in cfg.ignored_authors


def _operator_waits(*lists: list[dict[str, Any]]) -> dict[tuple[str, int], list[dict[str, Any]]]:
    """The open operator items a merged PR's deploy check may wait on (`WAIT_KINDS`), by PR:
    a `terraform-apply` names its PR under `fields.pr`, and the board's decision after two
    failed runs has the deploy check's subject (`pr <repo>#<n>`). The reconciler's own items
    come with the pipeline's, the rest with the operator's list: one item once."""
    found: dict[tuple[str, int], list[dict[str, Any]]] = {}
    seen: set[str] = set()
    for item in (item for items in lists for item in items):
        # The operator's list holds open items only, and may not say so.
        if item.get("kind") not in WAIT_KINDS or not item.get("open", True) or item.get("id") in seen:
            continue
        seen.add(str(item.get("id")))
        fields = item.get("fields") or {}
        named = fields.get("pr")
        subject = PR_SUBJECT.fullmatch(item.get("subject") or "")
        if isinstance(named, dict) and isinstance(named.get("number"), int):
            found.setdefault((named.get("repo"), named["number"]), []).append(item)
        elif subject is not None:
            found.setdefault((subject.group(1), int(subject.group(2))), []).append(item)
    return found


def _created(item: dict[str, Any]) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(item.get("created_at")))
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def _waited(waits: Sequence[dict[str, Any]], now: datetime | None) -> bool:
    """An open operator item the deploy check waits on is `OPERATOR_WAIT` old or more. One
    whose creation can't be read counts as new: the one-at-a-time rule holds."""
    if now is None:
        return False
    return any(at is not None and now - at >= OPERATOR_WAIT for at in map(_created, waits))


def _in_flight(
    pr: PullRequest, items: list[dict[str, Any]], waits: Sequence[dict[str, Any]] = (), now: datetime | None = None
) -> bool:
    """A dependency PR between its review (or, digest-only, its merge item) and a closed deploy
    check (#3001, "One at a time"). Open: an open review, merge, pr-approve or pr-merge item
    on its head, or a review closed on its head (or a pass carried to it from a head with
    the same diff, `verdicts.carried`, #3520) or a pr-approve item the operator's approval
    closed there, unless a pr-merge item (GitHub refused it) or the operator's rejection of
    its pr-approve item settled the head. Merged: no deploy-check yet, or an open one, unless
    that one has waited `OPERATOR_WAIT` on the operator (`waits`, the PR's open decision or
    terraform-apply items; #3413): then the repo's next bump starts, and its deploy check
    names this one beside its own (`alongside`). Items on a head the PR has left count for
    nothing: this pass supersedes them."""
    if pr.state == "open":
        head = pr.head_sha
        on_head = [item for item in items if item["fields"].get("head_sha") == head]
        if _open(on_head, *IN_FLIGHT_KINDS) is not None:
            return True
        if any(
            item["kind"] == "pr-merge" or (item["kind"] == "pr-approve" and item.get("resolution") == "rejected")
            for item in on_head
        ):
            return False
        approved = any(item["kind"] == "pr-approve" and item.get("resolution") == "done" for item in on_head)
        return approved or verdicts.reviewed(items, pr.repo, pr.number, head, carry=pr) is not None
    if pr.state == "merged":
        # An open assess item on it: its deploy check was unhealthy, and assess has not yet
        # filed the issue whose hold takes over (`dependencies.holds`).
        if _open(items, "assess") is not None:
            return True
        checks = [item for item in items if item["kind"] == "deploy-check"]
        if not checks:
            return True
        return any(item.get("open") for item in checks) and not _waited(waits, now)
    return False


def _may_start(pr: PullRequest, items: list[dict[str, Any]], cfg: Config, repo: Repo) -> bool:
    """An open dependency PR that could start now: ready, green, without a conflict, not
    approved (the operator has it), not one for an interactive session, and nothing
    settled on its head yet (a review, a carried pass, a merge or a pr-approve item, any
    pr-merge item)."""
    head = pr.head_sha
    return (
        pr.state == "open"
        and not pr.is_draft
        and pr.checks == "green"
        and not pr.conflicting
        and cfg.operator not in pr.approved_by
        and not _session_bump(pr, repo)
        and pr.reverted_by is None
        and verdicts.reviewed(items, pr.repo, pr.number, head, carry=pr) is None
        and not any(_settled(items, kind, head) for kind in ("review", "merge", "pr-approve"))
        and not any(item["kind"] == "pr-merge" and item["fields"].get("head_sha") == head for item in items)
    )


def _starts(
    prs: list[PullRequest],
    by_pr: dict[tuple[str, int], list[dict[str, Any]]],
    cfg: Config,
    held: frozenset[str] = frozenset(),
    waits: dict[tuple[str, int], list[dict[str, Any]]] | None = None,
    now: datetime | None = None,
) -> set[tuple[str, int]]:
    """The dependency PR each repo may start now, as (repo, number): the oldest that may start,
    and only in a repo where no dependency PR is in flight (#3001, "One at a time": a bump's
    deploy check blames the right PR, and the bot's rebase after a neighbour's merge would
    void a verdict already spent). A merged one whose deploy check has waited `OPERATOR_WAIT`
    on the operator (`waits`, by PR) is not in flight (#3413). Nothing starts in a `held`
    repo: an unhealthy bump's issue is open there (`dependencies.holds`)."""
    repos = {repo.name: repo for repo in cfg.repos}
    waits = waits or {}
    starts = set()
    for name in sorted({pr.repo for pr in prs}):
        bots = [pr for pr in prs if pr.repo == name and _bot(pr, cfg)]
        if name not in repos or name in held or any(
            _in_flight(pr, by_pr.get((pr.repo, pr.number), []), waits.get((pr.repo, pr.number), ()), now) for pr in bots
        ):
            continue
        waiting = [pr for pr in bots if _may_start(pr, by_pr.get((pr.repo, pr.number), []), cfg, repos[name])]
        if waiting:
            starts.add((name, min(pr.number for pr in waiting)))
    return starts


def alongside(prs: list[PullRequest], pipeline_items: list[dict[str, Any]], cfg: Config) -> dict[str, list[dict[str, Any]]]:
    """The bumps a dependency PR's deploy check names beside its own (#3413), by the open
    deploy-check item's ID: the repo's other dependency PRs merged before it whose deploy
    check is still open, oldest merge first, as `repo`, `number` and `merge_sha`. Their
    change is live in the check's window and nobody has judged it yet, so a fault there is
    either's. The runner puts the list in the run's `item.json` (`alongside`). A deploy
    check with none is not named here."""
    by_pr = _by_pr(pipeline_items)
    unjudged: list[tuple[datetime, PullRequest, dict[str, Any]]] = []
    for pr in prs:
        if pr.state != "merged" or pr.merged_at is None or pr.merge_sha is None or not _bot(pr, cfg):
            continue
        check = _open(by_pr.get((pr.repo, pr.number), []), "deploy-check")
        if check is not None:
            unjudged.append((pr.merged_at, pr, check))
    unjudged.sort(key=lambda found: (found[0], found[1].number))
    named: dict[str, list[dict[str, Any]]] = {}
    for merged_at, pr, check in unjudged:
        earlier = [
            {"repo": other.repo, "number": other.number, "merge_sha": other.merge_sha}
            for other_merged_at, other, _ in unjudged
            if other.repo == pr.repo and other.number != pr.number and other_merged_at < merged_at
        ]
        if earlier:
            named[check["id"]] = earlier
    return named


def _single_line(text: str, limit: int) -> str:
    return " ".join(text.split())[:limit].rstrip()


def _session_item(pr: PullRequest, cfg: Config) -> tuple[str, dict[str, Any]]:
    """The operator's `session` item for a bump an interactive session merges, as (key,
    item). The key, `dependency-session:<repo>:<pr>` (the board's keys take no `#` or `/`),
    keeps it to one a PR."""
    name = pr.repo.split("/")[-1]
    prompt = f"/dependency-upgrades {pr.number}" if pr.repo == cfg.issue_repo else f"/dependency-upgrades {pr.number} in {pr.repo}"
    item: dict[str, Any] = {
        "kind": "session",
        "summary": (
            f"{name}#{pr.number} is a dependency bump that rolls out through an apply (an infra window or the "
            "workstation), or changes over 100 files: the factory doesn't merge it. Mark this Done once the "
            "session has merged and rolled it out, or closed it."
        ),
        "prompt": prompt,
    }
    if pr.issues:
        item["ticket"] = _ticket(pr, cfg)[0]
    return f"dependency-session:{name}:{pr.number}", item


def _bot_approval(pr: PullRequest, items: list[dict[str, Any]], owners: str, cfg: Config) -> str | None:
    """Why a dependency PR's head goes to the operator, as the pr-approve item's summary, or
    None. A digest-only one only for a code-owned path, before any review (it gets none); any
    other only once a review closed on the head (or its pass carried to it, #3520), and
    then carrying what the review said: for a major, a `manual-review` hold, a code-owned
    path, or the review's block."""
    patterns = _code_owned(pr, owners)
    reasons = []
    if patterns:
        shown = ", ".join(patterns[:3]) + (f" and {len(patterns) - 3} more" if len(patterns) > 3 else "")
        reasons.append(f"it changes code-owned paths ({shown})")
    elif _approve_every(pr, cfg):
        reasons.append("every PR merges only with the approval")
    if verdicts.dependency_digests(pr):
        return f"A digest-only dependency bump: {reasons[0]}, so it merges only with the operator's approval of this head." if reasons else None
    record = verdicts.reviewed(items, pr.repo, pr.number, pr.head_sha, carry=pr)
    if record is None:
        return None
    held = dependencies.operator_approves(pr)
    if held == dependencies.MAJOR:
        reasons.append("it is a major update, or its type can't be read from its update: label or title")
    elif held == dependencies.MANUAL_REVIEW:
        reasons.append("a renovate.json rule holds it (manual-review)")
    blocked = record["result"].get("verdict") == "block"
    if blocked:
        reasons.append("the review blocked it")
    if not reasons:
        return None
    said = _single_line(str(record["result"].get("summary") or ""), REVIEW_SUMMARY_SHOWN)
    review = f" The review: {said}" if said else ""
    return _single_line(f"A dependency bump that merges only with the operator's approval of this head: {'; '.join(reasons)}.{review}", 500)


def _bot_writes(
    pr: PullRequest,
    items: list[dict[str, Any]],
    cfg: Config,
    owners: str,
    *,
    review: dict[str, Any] | None,
    approve: dict[str, Any] | None,
    merge: dict[str, Any] | None,
    block: str | None,
    start: bool,
    known_keys: frozenset[str],
    now: datetime | None = None,
    urgent: bool = False,
) -> list[Action]:
    """The items for a ready dependency PR (#3001, "Dependency and bot PRs"): a `session` item
    once for a bump an interactive session merges; else nothing while it conflicts (the bot
    rebases it); a `decision` (logged only, as every decision today) and nothing else while
    it puts back a version a recent revert took out and the operator hasn't approved it; a `review` item when it may start and is not digest-only; a `pr-approve`
    item when its head needs the operator (`_bot_approval`); and its `merge` item when
    `merge_block` lets it, once it is in flight or may start."""

    def act(kind: str, why: str, **more: Any) -> Action:
        return Action(kind, pr.repo, pr.number, (why,), subject="pr", head=pr.head_sha, **more)

    repo = next(repo for repo in cfg.repos if repo.name == pr.repo)
    if _session_bump(pr, repo):
        key, item = _session_item(pr, cfg)
        return [] if key in known_keys else [act("session", "dependency-session", item=item, item_key=key)]
    # Nothing while it conflicts (the bot rebases it), or while the read left its head
    # unsettled (#3402): the next read has the facts for the head the branch is at.
    if pr.conflicting or pr.head_unsettled:
        return []
    if pr.reverted_by is not None and cfg.operator not in pr.approved_by:
        # It puts back a version a recent revert took out: the operator decides, and their
        # approval on GitHub is the answer that lets it go on.
        return [act("decision", "reverted-version", item={"revert": pr.reverted_by})]
    red = _red_ci(pr, items, now)
    if red is not None:
        return [act("assess-pr", "red-ci", item=red)]
    stage = {"repo": pr.repo, "number": pr.number, "head_sha": pr.head_sha}
    approved = cfg.operator in pr.approved_by
    going = start or _in_flight(pr, items)
    actions = []
    if start and not verdicts.dependency_digests(pr) and review is None:
        actions.append(act("review", "dependency", item={"kind": "review", **stage}, urgent=urgent))
    rejected = any(
        item["kind"] == "pr-approve" and item.get("resolution") == "rejected" and item["fields"]["head_sha"] == pr.head_sha
        for item in items
    )
    if going and pr.checks == "green" and not approved and approve is None and not rejected:
        summary = _bot_approval(pr, items, owners, cfg)
        if summary is not None:
            item = {"kind": "pr-approve", **stage, "machine": "browser", "summary": summary}
            if pr.issues:
                item["ticket"] = _ticket(pr, cfg)[0]
            actions.append(act("pr-approve", "dependency", item=item))
    if going and block is None and merge is None:
        actions.append(act("merge", "passed-and-green", item={"kind": "merge", **stage}, urgent=urgent))
    return actions


def _decide_open(
    pr: PullRequest,
    items: list[dict[str, Any]],
    cfg: Config,
    owners: str,
    *,
    start: bool = False,
    known_keys: frozenset[str] = frozenset(),
    now: datetime | None = None,
    urgent: bool = False,
) -> list[Action]:
    """`start`: this is the dependency PR its repo may start now (`_starts`). `known_keys`:
    the keys of the board's items, open or closed within the lookback. `urgent`: its review
    and merge items are written urgent (`_urgent`)."""

    def act(kind: str, why: str, **more: Any) -> Action:
        return Action(kind, pr.repo, pr.number, (why,), subject="pr", head=pr.head_sha, **more)

    actions = []
    ready = not pr.is_draft
    approved = cfg.operator in pr.approved_by
    bot = _bot(pr, cfg)
    trusted = (pr.author in cfg.trusted_authors and not pr.from_fork) or bot

    review = _open(items, "review")
    if review is not None and review.get("held_by") is None:
        gone = (
            "head-moved" if review["fields"]["head_sha"] != pr.head_sha
            else "not-ready" if not ready
            else "approved" if approved
            else "checks-failed" if pr.checks == "failed"
            # A review of the same change closed as pass after this one was written: a
            # rebase during that run (#3520).
            else "carried" if verdicts.carried(items, pr) is not None
            else None
        )
        if gone:
            actions.append(act("supersede", gone, item_id=review["id"]))
            review = None
    work = _open(items, "work")
    if work is not None and work.get("held_by") is None:
        cause = work["fields"]["cause"]
        # A conflict GitHub has not computed yet (`UNKNOWN`) keeps the rebase: only a
        # MERGEABLE read of the head ends its cause (#3497).
        still = ready and (
            (cause == "conflict" and (pr.conflicting or pr.conflict_unknown))
            or (cause == "failed-check" and pr.checks == "failed")
            or (cause == "review-block" and _fixable(items, pr))
        )
        if work["fields"]["head_sha"] != pr.head_sha or not still:
            why = "head-moved" if work["fields"]["head_sha"] != pr.head_sha else "cause-gone"
            actions.append(act("supersede", why, item_id=work["id"]))
            work = None
    approve = _open(items, *PR_ITEM_KINDS)
    if approve is not None and approve.get("held_by") == RECONCILER:
        # A pr-merge item (the merge script's, after a refused merge) closes on the merge only.
        if approve["kind"] == "pr-approve" and approved and approve["fields"]["head_sha"] == pr.head_sha:
            actions.append(act("done", "approved", item_id=approve["id"]))
            approve = None
        elif approve["fields"]["head_sha"] != pr.head_sha or not ready:
            why = "head-moved" if approve["fields"]["head_sha"] != pr.head_sha else "not-ready"
            actions.append(act("supersede", why, item_id=approve["id"]))
            approve = None
    # Asked without the items this pass closes: an approval that closes its pr-approve item
    # lets the merge item be written in the same pass.
    closing = {action.item_id for action in actions}
    block = merge_block(pr, [item for item in items if item.get("id") not in closing], owners, cfg)
    merge = _open(items, "merge")
    if merge is not None and merge.get("held_by") is None:
        gone = "head-moved" if merge["fields"]["head_sha"] != pr.head_sha else block
        # An UNKNOWN read alone leaves it: the next decided read settles it (#3497).
        if gone and gone != CONFLICT_UNKNOWN:
            actions.append(act("supersede", gone, item_id=merge["id"]))
            merge = None

    if not trusted:
        if ready:
            actions.append(act("decision", "untrusted-author"))
        return actions
    if not ready:
        return actions
    if bot:
        return actions + _bot_writes(
            pr, items, cfg, owners, review=review, approve=approve, merge=merge, block=block, start=start, known_keys=known_keys, now=now,
            urgent=urgent,
        )

    stage = {"repo": pr.repo, "number": pr.number, "head_sha": pr.head_sha}
    # A head a mechanical verdict covers (a handoff, #3469) needs no review run.
    if (
        pr.checks == "green"
        and not pr.conflicting
        and not approved
        and review is None
        and not _settled(items, "review", pr.head_sha)
        # A rebase that left the change as it was keeps its pass: no new run (#3520).
        and verdicts.carried(items, pr) is None
        and verdicts.mechanical(pr, cfg) is None
    ):
        actions.append(act("review", "ready-and-green", item={"kind": "review", **stage}, urgent=urgent))

    if pr.author.startswith("app/") and FACTORY_BRANCH.fullmatch(pr.head_ref) and work is None:
        cause = (
            "conflict" if pr.conflicting
            else "failed-check" if pr.checks == "failed"
            else "review-block" if _fixable(items, pr)
            else None
        )
        if cause and not _settled(items, "work", pr.head_sha, cause):
            # Superseded ones count too: each was a round the PR went back for.
            if sum(item["kind"] == "work" for item in items) >= cfg.continuation_limit:
                actions.append(act("decision", "continuation-limit"))
            elif cause == "review-block" and _rounds(items) >= cfg.fixable_rounds:
                # The tuning register's cap that ended the ticket: the review's rounds.
                actions.append(act("decision", "fixable-limit"))
            else:
                actions.append(act("work", cause, item={"kind": "work", **stage, "cause": cause}))

    if pr.checks == "green" and not approved and approve is None:
        patterns = _code_owned(pr, owners)
        rejected = any(
            item["kind"] == "pr-approve" and item.get("resolution") == "rejected" and item["fields"]["head_sha"] == pr.head_sha
            for item in items
        )
        if (patterns or _approve_every(pr, cfg)) and not rejected:
            if patterns:
                shown = ", ".join(patterns[:5]) + (f" and {len(patterns) - 5} more" if len(patterns) > 5 else "")
                summary = f"The PR is ready with green checks and changes code-owned paths ({shown}), so it merges only with the operator's approval of this head."
            elif cfg.approve_every_pr:
                summary = "The PR is ready with green checks. Until the factory's stages can read alert state and Loki, every PR merges only with the operator's approval of this head."
            else:
                summary = f"The PR is ready with green checks. Every PR in {pr.repo} merges only with the operator's approval of this head."
            item = {"kind": "pr-approve", **stage, "machine": "browser", "summary": summary}
            if pr.issues:
                item["ticket"] = _ticket(pr, cfg)[0]
            actions.append(act("pr-approve", "code-owned" if patterns else "every-pr", item=item))

    if block is None and merge is None:
        actions.append(act("merge", "passed-and-green", item={"kind": "merge", **stage}, urgent=urgent))
    return actions


def _decide_done(pr: PullRequest, items: list[dict[str, Any]], cfg: Config, *, urgent: bool = False) -> list[Action]:
    """`urgent`: its deploy-check is written urgent (`_urgent`)."""

    def act(kind: str, why: str, **more: Any) -> Action:
        return Action(kind, pr.repo, pr.number, (why,), subject="pr", head=pr.head_sha, **more)

    actions = []
    for item in items:
        if not item.get("open"):
            continue
        if item["kind"] in ("review", "work") and item.get("held_by") is None:
            actions.append(act("supersede", pr.state, item_id=item["id"]))
        elif (item["kind"] in PR_ITEM_KINDS and item.get("held_by") == RECONCILER) or (
            item["kind"] == "merge" and item.get("held_by") is None
        ):
            # The merge is the fact the item waited for; a close without one took it away.
            actions.append(act("done" if pr.state == "merged" else "supersede", pr.state, item_id=item["id"]))
    if pr.state == "closed":
        if pr.author in cfg.trusted_authors and not pr.from_fork:
            actions.append(act("decision", "closed-unmerged"))
        return actions
    if pr.merge_sha is None or pr.merged_at is None or any(item["kind"] == "deploy-check" for item in items):
        return actions
    repo = next(repo for repo in cfg.repos if repo.name == pr.repo)
    item = {"kind": "deploy-check", "repo": pr.repo, "number": pr.number, "merge_sha": pr.merge_sha, "issues": _ticket(pr, cfg)[:10]}
    if repo.deploys_through is not None:
        actions.append(act("deploy-check", "deploys-through-homelab", item=item, closed_as="deploys-through-homelab", urgent=urgent))
    elif pr.files_complete and not any(path.startswith(repo.deploy_paths) for path in pr.files):
        actions.append(act("deploy-check", "nothing-to-deploy", item=item, closed_as="nothing-to-deploy", urgent=urgent))
    else:
        applies = _apply_items(pr, repo.hand_applied, cfg)
        if applies:
            item["hand_applied"] = [apply["module"] for _, apply in applies]
        not_before = pr.merged_at + cfg.deploy_check_delay
        actions.append(act("deploy-check", "merged", item=item, not_before=not_before, after_items=applies, urgent=urgent))
    return actions


def decide(
    prs: list[PullRequest],
    pipeline_items: list[dict[str, Any]],
    owners: dict[str, str],
    cfg: Config,
    *,
    now: datetime | None = None,
    held: frozenset[str] = frozenset(),
    operator_items: list[dict[str, Any]] | None = None,
) -> list[Action]:
    """`now` runs the red-CI clock of dependency PRs and the operator wait of a merged bump's
    deploy check (`OPERATOR_WAIT`); without it both are off. `held`: the repos where no
    dependency PR starts (`dependencies.holds`). `operator_items`: the operator's open items
    (`list_operator_items`), where the board's own decision on a deploy check is when the
    pipeline's list leaves it out, and an urgent one makes a PR on its issue urgent."""
    by_pr = _by_pr(pipeline_items)
    waits = _operator_waits(pipeline_items, operator_items or [])
    starts = _starts(prs, by_pr, cfg, held, waits, now)
    known_keys = frozenset(item["key"] for item in pipeline_items if item.get("key"))
    urgent_issues = _urgent_issues(pipeline_items, operator_items or [])
    urgent_work = [item for item in pipeline_items if item.get("kind") == "work" and item.get("urgent") is True]
    actions = []
    for pr in sorted(prs, key=lambda p: (p.repo, p.number)):
        if pr.author in cfg.ignored_authors:
            continue
        items = by_pr.get((pr.repo, pr.number), [])
        urgent = _urgent(pr, urgent_issues, urgent_work, cfg)
        if pr.state == "open":
            start = (pr.repo, pr.number) in starts
            actions += _decide_open(pr, items, cfg, owners.get(pr.repo, ""), start=start, known_keys=known_keys, now=now, urgent=urgent)
        else:
            actions += _decide_done(pr, items, cfg, urgent=urgent)
    # The deploy-checks written closed go last, after every open one. The board wakes assess
    # when a closed one arrives and no open deploy-check names its issue yet, so an open one
    # written later in the same pass would come too late (#3001, 2026-11-25). The sort keeps
    # every other order, so a close still comes before the write that replaces it.
    return sorted(actions, key=lambda action: action.kind == "deploy-check" and action.closed_as is not None)


class Reviewers(Protocol):
    def request_review(self, repo: str, number: int, login: str) -> None: ...


def request_reviews(actions: list[Action], github: Reviewers, operator: str, *, write: bool) -> tuple[int, list[str]]:
    """Ask the operator on GitHub for a review of each PR that this pass writes a `pr-approve`
    item for: the item is on the board, and the request puts the PR in GitHub's own list and
    notifications. Returns how many were asked and the errors; one refused request does not
    stop the rest. A refused one is not asked again: the item is written, so the next pass
    decides no `pr-approve` for that head."""
    asked, errors = 0, []
    if not write:
        return asked, errors
    for action in actions:
        if action.kind != "pr-approve":
            continue
        try:
            github.request_review(action.repo, action.number, operator)
            asked += 1
        except Exception as exc:  # noqa: BLE001 - GitHub's refusal is the message
            errors.append(f"{action.key}: review request: {str(exc)[:200]}")
    return asked, errors


def hold_nudges(issues: list[Issue], pipeline_items: list[dict[str, Any]], cfg: Config, now: datetime) -> list[Action]:
    """One urgent `manual` item for each issue that has held a repo's bumps for `HOLD_NUDGE`
    (`dependencies.holding`, counted from the issue's creation, which wrote the hold), keyed
    `dependency-hold:<repo>:<issue>` so that it is written once: while the board lists an item
    under that key, open or closed, none is written again. It holds nothing, so the issue's
    fix stays the agents'. The operator holds it and closes it: the reconciler can't."""
    known = frozenset(item["key"] for item in pipeline_items if item.get("key"))
    actions = []
    for held, issue in dependencies.holding(issues, cfg.trusted_authors):
        if issue.created_at is None or now - issue.created_at < HOLD_NUDGE:
            continue
        name = held.split("/")[-1]
        key = f"dependency-hold:{name}:{issue.number}"
        if key in known:
            continue
        days = (now - issue.created_at).days
        item = {
            "kind": "manual",
            "ticket": {"repo": issue.repo, "number": issue.number},
            "summary": (
                f"Dependency bumps in {name} have been held for {days} days by {issue.repo.split('/')[-1]}#{issue.number}, "
                "the issue for an unhealthy bump. Close the issue once its fix is live, or lift the hold with the label "
                "hold-lifted; then mark this Done."
            ),
            "command": f"gh issue edit {issue.number} --repo {issue.repo} --add-label hold-lifted",
            "machine": "workstation",
        }
        actions.append(Action("hold-nudge", issue.repo, issue.number, ("dependency-hold",), item=item, item_key=key))
    return actions

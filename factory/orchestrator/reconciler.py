"""The reconciler's issue side: which issues need an `assess` item, from GitHub facts.
The PR side is pull_requests.py; both return the `Action`s that `apply` carries out.

`decide` is pure: issues, the board's open assess items and its last assessments in, actions
out. It keeps nothing between ticks, so a lost, repeated or late tick changes nothing: every
tick re-reads the state and writes only what is missing.

The rules (docs/how-it-works.md, "The loop"):

- Only an issue opened by a trusted author is assessed. Anyone else's issue gets nothing:
  no item and no run, a decision included (homelab#3940).
- A `parked` issue gets nothing, and its unclaimed assess item is closed as superseded.
- An open issue is assessed when it was never assessed (`new`), or when its staleness hash
  differs from the one its last assessment ran under (`changed`, or `reopened` when it was
  reopened after that assessment).
- An assess run's own revision is no change (#3843): when the body's last edit is the
  factory's App's (`FACTORY_APP`) and only appended one `Intent revised` line (the assess
  role's `issue.py revise`), the hash the issue had without that line (`revised_from`)
  counts as its current one. Any other edit, or one by anyone else, still differs. The
  dispatcher takes a `work` or a `plan` item written after the revision the same way.
- A closed issue gets no item: assess's own rule gives it the outcome `none` (#3750). Only
  issues closed within the lookback window are looked at. An unclaimed assess item on an
  issue closed inside the window is closed as superseded (`closed`), whoever wrote it (the
  board's `operator-items-closed`, `deploy-checks-closed` or `dated` wakes, an older pass's
  `closed-elsewhere`), unless it is urgent: an unhealthy deploy check's wake keeps its run,
  since a fault on the issue's merge still needs an issue filed for its cause. One on an
  issue closed before the window is closed as superseded (`closed-past-lookback`), urgent or
  not: nothing could claim it any more (#3238).
- An assess item a run holds is left alone: after its close the hash decides.
- An open issue the operator holds (`operator_holds`: an open operator item that holds it,
  an open PR of a trusted author that references it, an open sub-issue) gets no `new`, `changed` or `reopened`
  item (#3499). One PR is no such hold: a draft on the factory's own branch by its App with
  no `work` item open on its issue or on the PR, which a run that stopped left
  (`_left_behind`, homelab#4378): no stage takes it up, so assess decides. Nor is a PR that
  nothing has moved for a day (orphan_prs.py, homelab#3662). An unclaimed,
  non-urgent item whose reasons are drawn from those and the board's `operator-items-closed` and `deploy-checks-closed` wakes (`HELD_REASONS`) is
  superseded as `held`, whoever wrote it (#3910): the run could only say the issue is
  covered, and a wake the board wrote before the cover appeared is no different. Once
  nothing holds it, its hash still differs from its last assessment, so the next pass
  writes the item with its usual reason; an issue assessed under its current hash is the
  orphaned sweep's, and an operator item's close wakes it again. Kept: an urgent item (an
  unhealthy deploy check's wake, a page), and any item with a `dated`, `sub-issue-closed`,
  `orphaned` or `closed-elsewhere` reason.
- An open sub-issue alone does not hold an edited parent with an `## Order` list
  (`has_order_list`, homelab#4736): it gets its `changed` item (`reopened` when it was
  reopened since) when its hash differs from its last assessment's, since the edit may have
  freed a chunk that assess can file. Such an item is not superseded as `held`. A chunk that
  assessment filed itself is in the hash and is no edit (`_edited_parent`), or every filing
  would cost a second run. An operator's item or a PR holds the parent as before, and an
  unedited parent, one never assessed and an issue without a list are held as any other.
- Nor does an open sub-issue alone drop the wake after an operator's answer on a parent with
  such a list, edited or not (homelab#4757): an item with the reason `operator-items-closed`
  is not superseded as `held` there. It is an exception to #3910, since its run has work to
  do: it takes the answer in and files the chunk the answer freed. An operator's item or a PR
  that holds the parent drops the wake as before.
- An open parent whose sub-issue closed (as completed or as not planned) after its last
  assessment began is assessed again (`sub-issue-closed`, #3480), whether or not the
  operator holds it: an open sibling holds it from the reasons above, not from this one, so
  assess can file the next sub-issue or close the parent. "Began" is the assessment's
  newest claim, or its close when the board lists no claim; the sub-issues' state and close
  times come from the same query as the parent, so nothing new is kept. A parent never
  assessed gets `new` instead; a closed, parked or untrusted parent gets nothing; a
  reopened sub-issue is open again and wakes nothing.
- For those two, an edited parent and a closed sub-issue, the last assessment is the last one
  that ran (`_last_runs`, homelab#4755). The board's last assessments list an issue's last
  closed assess item, which may be one superseded before a run claimed it; the run before it
  is then found among the pipeline's closed items, for as long as the item lookback reaches.
  Everywhere else such an item is the issue's last: once nothing holds the issue it is `new`,
  and the orphaned sweep passes it over.
- A write carries a `not_before` one quiet period from now. The board keeps the earlier
  date when it merges into an open item, and the reconciler writes again only for a reason
  the item does not have yet, so a run of edits is assessed once, a quiet period after the
  first edit was seen.

The orphaned sweep (`decide_orphans`) is the backstop for a missed wake: an open issue of a
trusted author, not parked, assessed under its current hash, with nothing open that could
move it (no stage item, no item of the operator's that holds it, no open PR of a trusted
author that references it, a stopped run's draft aside, no open sub-issue, no action decided
in this pass, no chained merge that references it and waits for its digest PR, #3978) is assessed again with the reason
`orphaned`, due at once. After `orphan_limit` assessments in a row that only the sweep woke,
the next one is a `decision` item for the operator instead, with the issue as its ticket:
assess keeps leaving the issue with nothing open. It is written under the key
`orphaned-limit:<repo>:<issue>`, once while the board lists that key (homelab#4095). The
operator holds it, and the reconciler takes it back as superseded while it is open
(`takes_back`, homelab#4432): when the issue is closed (`closed`), or when an assess run
closes on it after the item was written (`assessed`; `_orphan_decisions_gone`). The
reconciler reads no answer: its close wakes assess.

A wait's GitHub facts (`decide_waits`, homelab#4176): an assess run that waits names the facts
it waits for in its `wait.on`, and the board keeps them on the dated assess item as `waits_on`.
The board wakes `item-closed` and `pr-live` itself; `issue-closed`, `pr-merged` and
`chunk-closed` are on GitHub and so the reconciler's. Each pass looks at every open assess item
no run holds and that this pass does not close: each of its `issue-closed` facts whose issue is
closed, each `pr-merged` fact whose PR is merged, and each `chunk-closed` fact whose chunk's
issue is closed, that its `woken_by` does not name yet, wakes it with the reason `waited-fact`
and the facts in the item's `woken_by` (the board's `write_stage_item`), due at once. The check
is on state, so a fact true before the wait was written is caught on the next pass, and one the
item's `woken_by` names already wakes nothing again. A fact is settled from the pass's own read
when it has the issue or the PR; otherwise from one GitHub request of its own a pass
(`wait_facts_to_read`, `read_wait_facts`): an issue closed or a PR merged before the read's
window, an issue of a repo whose issues are not read. A fact on a repo the reconciler does not
read, or one GitHub did not answer, wakes nothing and fails nothing: the item's `not_before`
stays the fallback.

A `chunk-closed` fact (homelab#4675) names a parent issue and a `chunk`, a number of its `Order`
list, so a run can wait for a chunk that has no issue yet. It is true when a sub-issue of the
parent has the line `Chunk <chunk> of #<parent>.` in its body (`github.names_chunk`) and is
closed, as completed or as not planned; a chunk not filed, or whose issue is open, is not true
yet. The read settles it when it has the parent and the body of each closed sub-issue it needs;
one closed before the window is not in the read, so the parent's sub-issues are then asked for,
in one request.

The day's items (`decide_daily`, homelab#3975): the board has no clock, so the reconciler
writes one `health` item a UTC date, keyed `health:<YYYY-MM-DD>`, at or after `health_at`; and
one `digest` item, keyed `digest:<YYYY-MM-DD>`, once that day's `health` item is closed, or at
or after `digest_at` whatever became of it, so a failed health run still gets a digest. A key
the board lists, open or closed, is not written again. Only the date of the pass is looked at,
so a day with no pass after its hour is skipped, never caught up. For the same reason an older
day's `health` item that is still open, and that no run holds, is closed as superseded
(`past-day`, homelab#4674): a run judges the current day alone. The items are about no issue
and no PR. A run starts on a `health` item only while the stage is switched on, and on no
`digest` item, whose stage has no stage.toml (dispatcher.py).
"""

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from . import health as health_stage
from .board import Board
from .config import Config
from .github import Issue, PullRequest, names_chunk
from .hashing import input_hash

# Why an unclaimed, non-urgent assess item on a closed issue is superseded: its run could only
# close `none` (#3750).
CLOSED = "closed"
# The reasons the reconciler writes for an open issue, as against the board's own wakes.
OWN_REASONS = frozenset({"new", "changed", "reopened"})
# The board's wake once an issue's last operator item closed: a parent with an Order list keeps
# it while only a sub-issue is open (homelab#4757).
OPERATOR_ITEMS_CLOSED = "operator-items-closed"
# The reasons an unclaimed, non-urgent assess item may have and still be superseded while the
# operator holds the issue: its own, and the board's wakes a cover can arrive after (#3910).
HELD_REASONS = OWN_REASONS | {OPERATOR_ITEMS_CLOSED, "deploy-checks-closed"}
# Why such an item is superseded while the operator holds the issue.
HELD = "held"
# Why an open parent is assessed again: a sub-issue closed since its last assessment began
# (#3480). The board must know the reason, or it refuses the write.
SUB_ISSUE_CLOSED = "sub-issue-closed"
# Why an assess item on an issue closed before the window is superseded: the dispatcher
# claims it with the issue's hash, which the reconciler no longer reads (#3238).
PAST_LOOKBACK = "closed-past-lookback"
# The identity that holds the pr-approve items the reconciler writes.
RECONCILER = "process:reconciler"
# The App whose installation tokens the factory's runs hold (tokens.py), spelled as
# `Issue.editor` spells it: an assess run's `Intent revised` line is its edit (#3843).
FACTORY_APP = "app/sometimeskind-pilot"
# The branch a work run pushes: `fix/loop-<the issue's number>`, and nothing after it.
FACTORY_BRANCH = re.compile(r"fix/loop-(\d+)")
# The line `issue.py revise` appends to the body as it was: a blank line, the dated line, a
# newline. Its text is one line with no control character, which the script checks.
_REVISED = re.compile(r"(?:\r?\n){2}Intent revised [0-9]{4}-[0-9]{2}-[0-9]{2}: [^\r\n]*(?:\r?\n)?\Z")
# A parent's list of chunks: the heading as the assess role reads it and roles/plan/order.py
# writes it, and a numbered line, struck through or not.
_ORDER = re.compile(r"^#{2,3}[ \t]+Order[ \t]*\r?$", re.MULTILINE)
_CHUNK = re.compile(r"^[ \t]*(?:~~[ \t]*)?[0-9]{1,4}[.)][ \t]", re.MULTILINE)
# The orphaned sweep's decision at its limit (homelab#4095), under its key
# `orphaned-limit:<repo>:<issue>` (the board's keys take no `#` or `/`), and why it is
# superseded once an assess run closed on the issue after it was written.
ORPHANED_LIMIT = "orphaned-limit"
# The sweep's own reason, on an issue's item or a PR's (orphan_prs.py, homelab#3662).
ORPHANED = "orphaned"
ORPHAN_KEY = re.compile(r"orphaned-limit:([^:/#]+):(\d+)")
ASSESSED = "assessed"
# Why a dated assess item is woken before its date: a fact its wait names came true
# (homelab#4176). The board takes it only with the facts in the item's `woken_by`.
WAITED_FACT = "waited-fact"
# The fact that a parent's chunk is closed, filed or not when the wait was written (homelab#4675).
CHUNK_CLOSED = "chunk-closed"
# The facts a wait may name that GitHub shows, and so the reconciler wakes. The board wakes
# the other two (`item-closed`, `pr-live`) and refuses them from the reconciler.
GITHUB_FACTS = frozenset({"issue-closed", "pr-merged", CHUNK_CLOSED})
# A wait's fact as the reconciler keys it: (fact, repo, number), and for `chunk-closed`, whose
# number is the parent's, the chunk after them: two chunks of one parent are two facts.
Fact = tuple[str, str, int] | tuple[str, str, int, int]


@dataclass(frozen=True)
class Action:
    # A write: "assess", "review", "work" (a continuation), "merge", "deploy-check",
    # "pr-approve", "session" (a dependency bump an interactive session merges, under its
    # `item_key`), "block-decision" (the operator's `decision` on a dependency PR's blocked
    # head, under its `item_key`, #3458), "chain-decision" (the operator's `decision` on a
    # chained merge whose build failed or that no digest PR carries in time, under its
    # `item_key`, #3978), "assess-pr" (an assess item on a dependency PR red
    # for a day, or answered Fix first on its block, or on any PR that nothing moves,
    # orphan_prs.py) or
    # "hold-nudge" (an urgent item: a repo's bumps held for a week, under its `item_key`). A close: "supersede" (the fact went away) or "done" (it came about: a
    # pr-approve, pr-merge or merge item).
    # "verdict": a commit status on a PR's head, written to GitHub by verdicts.py, not here.
    # "bot-rebase": Renovate asked to rebase its red PR onto a moved base (#3539),
    # written to GitHub by pull_requests.ask_rebases, not here; its `item` has the PR's
    # `author` and the `base_sha` it was decided at.
    # "tripwire": a verdict nothing on the board accounts for: the pause and an urgent decision.
    # "lead": a page soon after a factory merge in its namespace, or after the operator's
    # apply of a merged PR (selfstop.py): the PR is recorded on the page's item (`item_id`)
    # as a lead (`item`); nothing is paused (#3697).
    # "pr-decision": the operator's `decision` on a PR (the continuation or fixable limit, a
    # PR closed unmerged, a reverted version; pull_requests.py), and "orphan-decision": the
    # operator's `decision` on an issue at the orphaned sweep's limit; each under its
    # `item_key`, once a key (homelab#4095).
    # "wake": a dated assess item woken by a fact its wait names (`decide_waits`,
    # homelab#4176); its `item` is the assess item with the facts in `woken_by`.
    # "health" and "digest": the day's items (`decide_daily`, homelab#3975), each under its
    # `item_key`, which names the day. An older day's open `health` item gets a "supersede"
    # with the subject "day" (homelab#4674).
    kind: str
    repo: str
    number: int
    # The assess reasons, or the cause of any other action.
    why: tuple[str, ...]
    not_before: datetime | None = None
    item_id: str | None = None
    # What `number` counts: "issue" or "pr". "day" for the day's items, which are about
    # neither: `repo` is empty, `number` is 0, and `item_key` says which day.
    subject: str = "issue"
    # A PR's head commit when the action was decided, so a new head is a new action.
    head: str | None = None
    # The PR side's item, in the shape the board's tool takes; a verdict's description and URL.
    item: dict[str, Any] | None = field(default=None, compare=False)
    # A deploy-check that needs no session is written closed, with this outcome.
    closed_as: str | None = None
    # A chained merge's deploy-check written closed with a deploy outcome (`healthy`,
    # `unhealthy`, `stuck`): the ID of the digest PR's deploy-check it was copied from (#3978).
    carried_by: str | None = None
    # The board key of an item that is about no issue (the tripwire's).
    item_key: str | None = None
    # A deploy-check's operator items, as (key, item): written first, and the deploy-check
    # waits on them (`after`). The terraform-apply items of a hand-applied change (#3312), and
    # the `manual` item to run pilot's bootstrap again (homelab#4818).
    after_items: tuple[tuple[str, dict[str, Any]], ...] = field(default=(), compare=False)
    # A deploy-check's open operator items it waits on too, by ID: nothing is written for
    # them. A merged session bump's own `session` item (#3738).
    after_ids: tuple[str, ...] = field(default=(), compare=False)
    # A PR's review, merge or deploy-check item written urgent: the PR references an issue
    # with an open urgent item, or came from an urgent `work` item (#3460).
    urgent: bool = False
    # The link of the comment a `done` closes on, for the cause `commented` only (homelab#4506).
    comment: str | None = None

    @property
    def key(self) -> str:
        if self.subject == "day":
            return f"{self.item_key} {','.join(self.why)}"
        if self.subject == "issue":
            # Several items on one issue may close on comments, each an action of its own.
            of = f" {self.item_id}" if self.comment else ""
            return f"{self.kind} {self.repo}#{self.number} {','.join(self.why)}{of}"
        return f"{self.kind} pr {self.repo}#{self.number} {','.join(self.why)} {(self.head or '')[:12]}"


def issue_hash(issue: Issue, parked_label: str) -> str:
    return input_hash(
        title=issue.title,
        body=issue.body,
        is_open=issue.is_open,
        parked=parked_label in issue.labels,
        sub_issues=issue.sub_issues,
        work_docs=issue.work_docs,
    )


def revised_from(issue: Issue, parked_label: str) -> str | None:
    """The issue's hash before an assess run's own revision (#3843): the hash of the issue
    without the last line of its body, when the body's last edit is `FACTORY_APP`'s and that
    line is an `Intent revised` line appended as `issue.py revise` does. None otherwise: an
    edit by anyone else, or a body that ends otherwise. The editor is the body's last one, so
    a line someone else appended before the App's own stays in, and the hash differs."""
    if issue.editor != FACTORY_APP:
        return None
    found = _REVISED.search(issue.body)
    if found is None:
        return None
    return issue_hash(replace(issue, body=issue.body[: found.start()]), parked_label)


def assessed_as(issue: Issue, known: str | None, parked_label: str) -> bool:
    """Whether `known`, the hash an assessment ran under or a `work` item carries, is the
    issue's as it stands: its current hash, or the one it had before an assess run's own
    revision (`revised_from`)."""
    return known is not None and known in (issue_hash(issue, parked_label), revised_from(issue, parked_label))


def _by_issue(items: list[dict[str, Any]], repo: str, *, want_open: bool) -> dict[int, dict[str, Any]]:
    """Assess items of the repo by issue number. `list_pipeline_items` returns every stage's.
    An assess item on a PR (factory-board#18: `issue` null, `pr` set) is on no issue: it is
    not here, so it neither stands in for an issue's item nor is superseded for one."""
    found = {}
    for item in items:
        ticket = (item.get("fields") or {}).get("issue") or {}
        if item.get("kind") == "assess" and ticket.get("repo") == repo and item.get("open") is want_open:
            found[ticket["number"]] = item
    return found


def _last_runs(pipeline_items: list[dict[str, Any]], assessments: list[dict[str, Any]], repo: str) -> dict[int, dict[str, Any]]:
    """Each issue's newest closed assess item that a run was on (it has a hash), by issue
    number (homelab#4755). The board's last assessments list an issue's last closed item,
    which may be one dropped without a run; the assessment before it is then among the
    pipeline's closed items, as far back as the item lookback."""
    ran = [
        item for item in [*pipeline_items, *assessments]
        if item.get("kind") == "assess" and not item.get("open") and item.get("input_hash") is not None
    ]
    # `_by_issue` keeps the last item of an issue it meets.
    return _by_issue(sorted(ran, key=lambda item: _time(item["closed_at"])), repo, want_open=False)


def _time(text: str | None) -> datetime | None:
    return None if text is None else datetime.fromisoformat(text)


def _reason(issue: Issue, last: dict[str, Any] | None, parked_label: str) -> str | None:
    # A closed issue gets none: assess's own rule gives it the outcome `none` (#3750).
    if not issue.is_open:
        return None
    # An item closed without a run (superseded, rejected) has no hash and is no assessment.
    assessed = last is not None and last.get("input_hash") is not None
    if not assessed:
        return "new"
    # A reopen after the last assessment comes before the hash: an issue closed elsewhere (no
    # assessment since #3750) and reopened unedited has that assessment's hash again (homelab#4082).
    closed_item = _time(last.get("closed_at"))
    if issue.reopened_at is not None and closed_item is not None and issue.reopened_at > closed_item:
        return "reopened"
    # The run's own `Intent revised` line is no change (#3843).
    if assessed_as(issue, last["input_hash"], parked_label):
        return None
    return "changed"


def _assessed_from(last: dict[str, Any] | None) -> datetime | None:
    """When the issue's last assessment began: its newest claim, or its close when the board
    lists no claim. None when it has had no assessment (an item closed without a run has no
    hash)."""
    if last is None or last.get("input_hash") is None:
        return None
    claims = [_time(claim["claimed_at"]) for claim in last.get("claims") or [] if claim.get("claimed_at")]
    return max(claims) if claims else _time(last.get("closed_at"))


def _sub_issue_closed(issue: Issue, last: dict[str, Any] | None) -> bool:
    """A sub-issue of the open issue closed after its last assessment began: that assessment
    saw it open."""
    since = _assessed_from(last)
    return issue.is_open and since is not None and any(at > since for _, at in issue.closed_sub_issues)


def has_order_list(body: str) -> bool:
    """Whether an issue's body has an `## Order` (or `### Order`) heading with a numbered line
    after it: what makes it a parent whose chunks assess files (roles/assess/AGENTS.md, "A
    parent with an Order list")."""
    heading = _ORDER.search(body)
    return heading is not None and _CHUNK.search(body, heading.end()) is not None


def _edited_parent(issue: Issue, last: dict[str, Any] | None, by_ref: dict[str, Issue], parked_label: str) -> bool:
    """The issue has an Order list and changed since its last assessment (homelab#4736), by
    more than that assessment's own writes: its `Intent revised` line (`assessed_as`) and the
    chunks it filed, the sub-issues the App opened between its claim and its close. `by_ref` is
    the pass's issues, by `owner/repo#number`; a sub-issue it lacks counts as an edit."""
    since = _assessed_from(last)
    if since is None or not has_order_list(issue.body):
        return False
    until = _time(last.get("closed_at"))

    def filed(ref: str) -> bool:
        sub = by_ref.get(ref)
        if sub is None or sub.author != FACTORY_APP or sub.created_at is None or until is None:
            return False
        return since <= sub.created_at <= until

    before = replace(issue, sub_issues=tuple(ref for ref in issue.sub_issues if not filed(ref)))
    return not any(assessed_as(seen, last["input_hash"], parked_label) for seen in (issue, before))


def _left_behind(pr: PullRequest, pipeline_items: list[dict[str, Any]], cfg: Config) -> bool:
    """The PR is a draft a stopped work run left (homelab#4378): the factory's own
    (`FACTORY_BRANCH`, by `FACTORY_APP`), with no `work` item open on the branch's issue or, as
    a continuation, on the PR. Nothing on the PR side moves a draft, so nothing moves it."""
    branch = FACTORY_BRANCH.fullmatch(pr.head_ref)
    if not pr.is_draft or pr.author != FACTORY_APP or branch is None:
        return False
    for item in pipeline_items:
        if item.get("kind") != "work" or not item.get("open"):
            continue
        fields = item.get("fields") or {}
        ticket = fields.get("issue") or {}
        if (ticket.get("repo"), ticket.get("number")) == (cfg.issue_repo, int(branch.group(1))):
            return False
        if (fields.get("repo"), fields.get("number")) == (pr.repo, pr.number):
            return False
    return True


def operator_holds(
    issues: list[Issue],
    prs: list[PullRequest],
    operator_items: list[dict[str, Any]],
    pipeline_items: list[dict[str, Any]],
    cfg: Config,
    stuck: Collection[tuple[str, int]] = (),
) -> set[tuple[str, int]]:
    """The issues the operator holds: named by an open operator item that holds (an item
    written with `holds: false` doesn't), referenced by an open PR of a trusted author and
    not from a fork, or with an open sub-issue. Stage items are not counted: the reconciler
    writes some of them itself. They only say whether a run is still on the factory's own
    draft: one a stopped run left holds nothing (`_left_behind`). Nor does a PR of `stuck`,
    those that nothing moves, as (repo, number) (orphan_prs.py, homelab#3662). A PR by anyone else holds
    nothing: two of the factory's repos are public, and a stranger's `Refs #<n>` must not keep
    an issue from being assessed."""
    pr_issues = {(pr.repo, pr.number): {(cfg.issue_repo, number) for number in pr.issues} for pr in prs}
    found: set[tuple[str, int]] = set()
    for item in operator_items:
        if item.get("open", True) and item.get("holds", True):
            found |= _tickets(item, {})
    for pr in prs:
        trusted = pr.author in cfg.trusted_authors and not pr.from_fork
        if pr.state == "open" and trusted and (pr.repo, pr.number) not in stuck and not _left_behind(pr, pipeline_items, cfg):
            found |= pr_issues[(pr.repo, pr.number)]
    open_refs = {f"{issue.repo}#{issue.number}" for issue in issues if issue.is_open}
    for issue in issues:
        if open_refs.intersection(issue.sub_issues):
            found.add((issue.repo, issue.number))
    return found


def decide(
    issues: list[Issue],
    pipeline_items: list[dict[str, Any]],
    assessments: list[dict[str, Any]],
    cfg: Config,
    now: datetime,
    cut: frozenset[str] | set[str] = frozenset(),
    *,
    prs: list[PullRequest] = (),
    operator_items: list[dict[str, Any]] = (),
    stuck: Collection[tuple[str, int]] = (),
) -> list[Action]:
    """`cut` names the repos whose read of closed issues left the oldest out (over 100 in
    the window): an issue missing from such a read may still be inside the window. `prs`
    and `operator_items` say which issues the operator holds (`operator_holds`), the open
    `work` items among `pipeline_items` whether a run is still on a factory draft."""
    actions = []
    holding = operator_holds(issues, list(prs), list(operator_items), pipeline_items, cfg, stuck)
    repos = {issue.repo for issue in issues}
    open_items = {repo: _by_issue(pipeline_items, repo, want_open=True) for repo in repos}
    last_closed = {repo: _by_issue(assessments, repo, want_open=False) for repo in repos}
    last_runs = {repo: _last_runs(pipeline_items, assessments, repo) for repo in repos}
    # Held by an operator item or a PR: with no issues given, no open sub-issue counts.
    asked = operator_holds([], list(prs), list(operator_items), pipeline_items, cfg, stuck)
    by_ref = {f"{issue.repo}#{issue.number}": issue for issue in issues}
    for issue in sorted(issues, key=lambda i: (i.repo, i.number)):
        item = open_items[issue.repo].get(issue.number)
        held = item is not None and item.get("held_by") is not None
        if cfg.parked_label in issue.labels:
            if item is not None and not held:
                actions.append(Action("supersede", issue.repo, issue.number, ("parked",), item_id=item["id"]))
            continue
        if issue.author not in cfg.trusted_authors:
            # Nothing for a stranger's issue, a decision included (homelab#3940).
            continue
        if held:
            continue
        if item is not None and _past_lookback(issue, cfg, now):
            actions.append(Action("supersede", issue.repo, issue.number, (PAST_LOOKBACK,), item_id=item["id"]))
            continue
        if not issue.is_open:
            # Its run could only close `none`; an urgent item (an unhealthy deploy check's
            # wake) is kept, since a fault on the issue's merge still needs its cause filed.
            if item is not None and not item.get("urgent"):
                actions.append(Action("supersede", issue.repo, issue.number, (CLOSED,), item_id=item["id"]))
            continue
        last = last_closed[issue.repo].get(issue.number)
        # An item dropped since without a run hides nothing from these two (homelab#4755).
        ran = last_runs[issue.repo].get(issue.number)
        has = set(item.get("reasons") or []) if item is not None else set()
        woken = _sub_issue_closed(issue, ran) and SUB_ISSUE_CLOSED not in has
        why: list[str] = []
        key = (issue.repo, issue.number)
        # An open sub-issue alone does not hold an edited parent with an Order list (homelab#4736).
        edited = key not in asked and _edited_parent(issue, ran, by_ref, cfg.parked_label)
        # Nor does it drop the wake after an operator's answer on such a parent (homelab#4757).
        answered = OPERATOR_ITEMS_CLOSED in has and key not in asked and has_order_list(issue.body)
        if issue.is_open and key in holding and not edited:
            # A sub-issue's wake merges into the open item instead.
            if not woken and not answered and item is not None and has and has <= HELD_REASONS and not item.get("urgent"):
                actions.append(Action("supersede", issue.repo, issue.number, (HELD,), item_id=item["id"]))
        else:
            reason = _reason(issue, ran if edited else last, cfg.parked_label)
            if reason is not None and reason not in has:
                why.append(reason)
        if woken:
            why.append(SUB_ISSUE_CLOSED)
        if why:
            actions.append(Action("assess", issue.repo, issue.number, tuple(why), not_before=now + cfg.quiet_period))
    # Every open issue of a repo with issues is read (a failed read fails the pass), so an
    # issue missing from the read is closed and out of the window, unless the read of closed
    # issues was cut: then it may be one of those left out.
    for repo in (repo.name for repo in cfg.repos if repo.issues and repo.name not in cut):
        read = {issue.number for issue in issues if issue.repo == repo}
        for number, item in sorted(_by_issue(pipeline_items, repo, want_open=True).items()):
            if number not in read and item.get("held_by") is None:
                actions.append(Action("supersede", repo, number, (PAST_LOOKBACK,), item_id=item["id"]))
    return actions + _orphan_decisions_gone(issues, pipeline_items, assessments, cfg, cut)


def _aware(text: Any) -> datetime | None:
    """A board time, with UTC when it names no zone; None when it can't be read."""
    try:
        at = datetime.fromisoformat(str(text))
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def takes_back(item: dict[str, Any]) -> bool:
    """The item is an open decision the reconciler wrote and a person holds, as the board gives
    each one it writes to the operator (homelab#4432): what the reconciler may supersede once
    the fact it asked about goes away. The board accepts that for the keys and causes of its
    `SUPERSEDE_CAUSES` (factory-board's kinds.py) and refuses any other, so a new key or cause
    goes there first. One a run holds, one someone else wrote and one the operator answered are
    left alone."""
    return (
        item.get("kind") == "decision"
        and bool(item.get("open"))
        and item.get("created_by") == RECONCILER
        and str(item.get("held_by") or "").startswith("human:")
    )


def _orphan_decisions_gone(
    issues: list[Issue], pipeline_items: list[dict[str, Any]], assessments: list[dict[str, Any]], cfg: Config, cut: frozenset[str] | set[str]
) -> list[Action]:
    """Supersede each orphaned-limit decision (`takes_back`) whose fact went away
    (homelab#4095): its issue is closed (`closed`: closed in the read, or missing from a read
    of its repo that was not cut, which reads every open issue), or an assess run closed on it
    after the decision was written (`ASSESSED`: an assess item with a hash, from the pipeline's
    items or the last assessments). One whose creation can't be read waits for the issue."""
    repos = {repo.name.split("/")[-1]: repo.name for repo in cfg.repos if repo.issues}
    read = {(issue.repo, issue.number): issue for issue in issues}
    runs = [
        item for item in [*pipeline_items, *assessments]
        if item.get("kind") == "assess" and not item.get("open") and item.get("input_hash") is not None
    ]
    actions = []
    for item in pipeline_items:
        keyed = ORPHAN_KEY.fullmatch(item.get("key") or "")
        if keyed is None or not takes_back(item):
            continue
        repo, number = repos.get(keyed.group(1)), int(keyed.group(2))
        if repo is None:
            continue
        issue = read.get((repo, number))
        written = _aware(item.get("created_at"))
        if (issue is None and repo not in cut) or (issue is not None and not issue.is_open):
            gone = CLOSED
        elif written is not None and any(_ran_on(run, repo, number, written) for run in runs):
            gone = ASSESSED
        else:
            continue
        actions.append(Action("supersede", repo, number, (gone,), item_id=item["id"]))
    return actions


def _ran_on(run: dict[str, Any], repo: str, number: int, since: datetime) -> bool:
    """The closed assess run is on this issue and closed after `since`."""
    ticket = (run.get("fields") or {}).get("issue") or {}
    closed = _aware(run.get("closed_at"))
    return ticket.get("repo") == repo and ticket.get("number") == number and closed is not None and closed > since


def _past_lookback(issue: Issue, cfg: Config, now: datetime) -> bool:
    return not issue.is_open and issue.closed_at is not None and issue.closed_at < now - cfg.closed_lookback


def _tickets(item: dict[str, Any], pr_issues: dict[tuple[str, int], set[tuple[str, int]]]) -> set[tuple[str, int]]:
    """The issues an item is about: its own, its ticket, a deploy-check's, its PR's. An
    assess item on a PR is about the issues that PR references, if it now references any."""
    fields = item.get("fields") or {}
    named = [fields.get("issue"), fields.get("ticket"), *(fields.get("issues") or [])]
    found = {(ticket["repo"], ticket["number"]) for ticket in named if ticket}
    if "repo" in fields and "number" in fields:
        found |= pr_issues.get((fields["repo"], fields["number"]), set())
    if fields.get("pr"):
        found |= pr_issues.get((fields["pr"]["repo"], fields["pr"]["number"]), set())
    return found


def decide_orphans(
    issues: list[Issue],
    prs: list[PullRequest],
    pipeline_items: list[dict[str, Any]],
    assessments: list[dict[str, Any]],
    operator_items: list[dict[str, Any]],
    decided: list[Action],
    cfg: Config,
    *,
    chained: Sequence[PullRequest] = (),
    stuck: Collection[tuple[str, int]] = (),
) -> list[Action]:
    """`chained`: the chained merges whose deploy check waits for a digest PR (`chain.waiting`,
    #3978). The issues they reference are covered: their deploy check wakes assess once the
    image is live, so the sweep must not wake it before."""
    pr_issues = {(pr.repo, pr.number): {(cfg.issue_repo, number) for number in pr.issues} for pr in prs}
    covered = operator_holds(issues, prs, operator_items, pipeline_items, cfg, stuck)
    for pr in chained:
        covered |= pr_issues.get((pr.repo, pr.number), set())
    for item in pipeline_items:
        if item.get("open"):
            covered |= _tickets(item, pr_issues)
    for action in decided:
        if action.subject == "issue":
            covered.add((action.repo, action.number))
        else:
            covered |= pr_issues.get((action.repo, action.number), set())
    known = frozenset(item["key"] for item in pipeline_items if item.get("key"))
    actions = []
    for issue in sorted(issues, key=lambda i: (i.repo, i.number)):
        if not issue.is_open or (issue.repo, issue.number) in covered:
            continue
        if cfg.parked_label in issue.labels or issue.author not in cfg.trusted_authors:
            continue
        last = _by_issue(assessments, issue.repo, want_open=False).get(issue.number)
        if last is None or not assessed_as(issue, last.get("input_hash"), cfg.parked_label):
            continue
        # Its closed assessments, the newest first: how many in a row did only the sweep wake?
        closed = sorted(
            (
                item for item in pipeline_items
                if item.get("kind") == "assess" and not item.get("open")
                and item.get("input_hash") is not None
                and (issue.repo, issue.number) in _tickets(item, {})
            ),
            key=lambda item: item["closed_at"],
            reverse=True,
        )
        streak = 0
        for item in closed:
            if item.get("reasons") != [ORPHANED]:
                break
            streak += 1
        if streak >= cfg.orphan_limit:
            # Once a key: while the board lists it (open, or closed within the lookback),
            # the operator has been asked; one that aged out is asked again.
            key = orphan_key(issue.repo, issue.number)
            if key not in known:
                item = _orphan_question(issue, streak, cfg)
                actions.append(Action("orphan-decision", issue.repo, issue.number, (ORPHANED_LIMIT,), item=item, item_key=key))
        else:
            actions.append(Action("assess", issue.repo, issue.number, (ORPHANED,)))
    return actions


def orphan_key(repo: str, number: int) -> str:
    return f"{ORPHANED_LIMIT}:{repo.split('/')[-1]}:{number}"


def _orphan_question(issue: Issue, streak: int, cfg: Config) -> dict[str, Any]:
    """The orphaned limit's `decision` (homelab#4095): the issue is its ticket, so its close
    wakes assess. No option raises the limit."""
    name = f"{issue.repo.split('/')[-1]}#{issue.number}"
    summary = (
        f"{name} was assessed {streak} times in a row woken only by the orphaned sweep, and each run left nothing "
        "open on it: no stage item, no PR and no operator item. The sweep stops waking it while this item is open."
    )
    return {
        "kind": "decision",
        "ticket": {"repo": issue.repo, "number": issue.number},
        "summary": summary[:500],
        "options": [
            (
                "Look at it by hand: read the issue and its last assessments, then change the issue or do the work. "
                "Closing this item wakes assess on it."
            ),
            f"Park it: add the label {cfg.parked_label} to the issue. The factory leaves it alone until the label is removed.",
        ],
    }


def _fact(raw: Any) -> Fact | None:
    """A wait's fact the reconciler wakes, as its `Fact`; None for the board's own facts and
    for anything not in the board's shape."""
    if not isinstance(raw, dict) or raw.get("fact") not in GITHUB_FACTS:
        return None
    repo, number = raw.get("repo"), raw.get("number")
    if not isinstance(repo, str) or type(number) is not int:
        return None
    if raw["fact"] != CHUNK_CLOSED:
        return (raw["fact"], repo, number)
    chunk = raw.get("chunk")
    return (CHUNK_CLOSED, repo, number, chunk) if type(chunk) is int else None


def _woken_by(fact: Fact) -> dict[str, Any]:
    """The fact as the board takes it in `woken_by`: the shape `_fact` read."""
    return dict(zip(("fact", "repo", "number", "chunk"), fact, strict=False))


def _pending_facts(item: dict[str, Any]) -> list[Fact]:
    """The GitHub facts the item's `waits_on` names and its `woken_by` does not, each once,
    in the wait's order: those already woken it for wake nothing again."""
    fields = item.get("fields") or {}
    waits, woken = fields.get("waits_on"), fields.get("woken_by")
    if not isinstance(waits, list):
        return []
    had = {_fact(raw) for raw in woken} if isinstance(woken, list) else set()
    found: list[Fact] = []
    for raw in waits:
        fact = _fact(raw)
        if fact is not None and fact not in had and fact not in found:
            found.append(fact)
    return found


def _waiting(pipeline_items: list[dict[str, Any]], decided: Sequence[Action]) -> list[tuple[dict[str, Any], list[Fact]]]:
    """The open assess items no run holds, with the GitHub facts they still wait for, leaving
    out an item this pass closes (`decided`'s supersede and done: a parked or closed issue's)."""
    closing = {action.item_id for action in decided if action.kind in ("supersede", "done")}
    found = []
    for item in pipeline_items:
        if item.get("kind") != "assess" or not item.get("open") or item.get("held_by") is not None:
            continue
        fields = item.get("fields") or {}
        if item.get("id") in closing or not (fields.get("issue") or fields.get("pr")):
            continue
        pending = _pending_facts(item)
        if pending:
            found.append((item, pending))
    return found


def _settled(fact: Fact, issues: dict[tuple[str, int], Issue], prs: dict[tuple[str, int], PullRequest]) -> bool | None:
    """Whether the fact is true by the pass's own read, or None when the read does not have
    its issue or PR: closed or merged before the window, or of a repo whose issues it skips."""
    kind, repo, number = fact[:3]
    if kind == CHUNK_CLOSED:
        return _chunk_settled(repo, number, fact[3], issues)
    if kind == "issue-closed":
        found = issues.get((repo, number))
        return None if found is None else not found.is_open
    pr = prs.get((repo, number))
    return None if pr is None else pr.state == "merged"


def _chunk_settled(repo: str, number: int, chunk: int, issues: dict[tuple[str, int], Issue]) -> bool | None:
    """Whether a closed sub-issue of the parent carries the chunk's line, by the pass's own
    read. None when the read lacks the parent, or lacks a closed sub-issue (closed before the
    window) while none it has carries the line: that one may be the chunk's."""
    parent = issues.get((repo, number))
    if parent is None:
        return None
    unread = False
    for ref, _ in parent.closed_sub_issues:
        name, _, sub = ref.rpartition("#")
        found = issues.get((name, int(sub)))
        if found is None:
            unread = True
        elif names_chunk(found.body, chunk, number):
            return True
    return None if unread else False


def wait_facts_to_read(
    issues: list[Issue], prs: Sequence[PullRequest], pipeline_items: list[dict[str, Any]], decided: Sequence[Action], cfg: Config
) -> list[Fact]:
    """The GitHub facts waiting items name that the pass's read does not settle, on a repo the
    reconciler reads (`cfg.repos`), each once and in order: `read_wait_facts` asks GitHub."""
    read_repos = {repo.name for repo in cfg.repos}
    by_issue = {(issue.repo, issue.number): issue for issue in issues}
    by_pr = {(pr.repo, pr.number): pr for pr in prs}
    found: set[Fact] = set()
    for _, pending in _waiting(pipeline_items, decided):
        found |= {fact for fact in pending if fact[1] in read_repos and _settled(fact, by_issue, by_pr) is None}
    return sorted(found)


def read_wait_facts(github: Any, facts: Sequence[Fact]) -> dict[Fact, bool | None]:
    """Each fact as GitHub says it is now (`GitHub.fact_true`, one request a fact): None when
    GitHub did not answer, which wakes nothing and fails nothing."""
    found: dict[Fact, bool | None] = {}
    for fact in facts:
        try:
            found[fact] = github.fact_true(*fact)
        except Exception:  # noqa: BLE001 - an unread fact waits for the next pass or the date
            found[fact] = None
    return found


def decide_waits(
    issues: list[Issue],
    prs: Sequence[PullRequest],
    pipeline_items: list[dict[str, Any]],
    decided: Sequence[Action],
    cfg: Config,
    read: dict[Fact, bool | None] | None = None,
) -> list[Action]:
    """Wake each waiting assess item whose GitHub facts came true (homelab#4176): one `wake`
    action an item, with every fact of it true now and not in its `woken_by` yet. A fact is
    settled from the pass's read, else from `read` (`read_wait_facts`); one on a repo the
    reconciler does not read, or that neither settles, wakes nothing."""
    read = read or {}
    read_repos = {repo.name for repo in cfg.repos}
    by_issue = {(issue.repo, issue.number): issue for issue in issues}
    by_pr = {(pr.repo, pr.number): pr for pr in prs}
    actions = []
    for item, pending in _waiting(pipeline_items, decided):
        fired = []
        for fact in pending:
            if fact[1] not in read_repos:
                continue
            true = _settled(fact, by_issue, by_pr)
            if true is None:
                true = read.get(fact)
            if true:
                fired.append(fact)
        if not fired:
            continue
        fields = item.get("fields") or {}
        subject = "issue" if fields.get("issue") else "pr"
        ticket = fields[subject]
        woken = {
            "kind": "assess",
            subject: {"repo": ticket["repo"], "number": ticket["number"]},
            "woken_by": [_woken_by(fact) for fact in fired],
        }
        actions.append(Action("wake", ticket["repo"], ticket["number"], (WAITED_FACT,), subject=subject, item=woken))
    return actions


def decide_daily(pipeline_items: list[dict[str, Any]], cfg: Config, now: datetime) -> list[Action]:
    """The day's `health` and `digest` items that are due and not on the board yet
    (homelab#3975; the module's docstring has the rule). `pipeline_items` lists the closed ones
    of the item lookback too: the board keeps one item open a key, and a closed one does not
    stop a second write. Without the hours nothing is written. An older day's `health` item
    that is open and that no run holds is closed first (homelab#4674)."""
    if cfg.health_at is None or cfg.digest_at is None:
        return []
    at = now.astimezone(UTC)
    health_key, digest_key = (f"{kind}:{at.date().isoformat()}" for kind in ("health", "digest"))
    health = [item for item in pipeline_items if item.get("key") == health_key]
    actions = [
        Action("supersede", "", 0, (health_stage.PAST_DAY,), item_id=item["id"], subject="day", item_key=item["key"])
        for item in pipeline_items
        if item.get("kind") == health_stage.STAGE and item.get("open") and item.get("held_by") is None and health_stage.past(item, now)
    ]
    if not health and at.time() >= cfg.health_at:
        actions.append(Action("health", "", 0, ("due",), subject="day", item_key=health_key))
    if not any(item.get("key") == digest_key for item in pipeline_items):
        closed = bool(health) and not any(item.get("open") for item in health)
        if closed or at.time() >= cfg.digest_at:
            why = "health-closed" if closed else "due"
            actions.append(Action("digest", "", 0, (why,), subject="day", item_key=digest_key))
    return actions


async def apply(actions: list[Action], board: Board, *, write: bool, taken: list[Action] | None = None) -> tuple[int, list[str]]:
    """Carry the actions out. Returns how many were written and the errors; one failed write
    does not stop the rest, and the next tick tries it again. Each action the board took is
    added to `taken`, for a caller that must know which (homelab#4586)."""
    written, errors = 0, []
    if not write:
        return written, errors
    for action in actions:
        try:
            if action.kind == "assess":
                await board.write_stage_item(
                    {"kind": "assess", "issue": {"repo": action.repo, "number": action.number}},
                    None if action.not_before is None else action.not_before.isoformat(),
                    list(action.why),
                )
            elif action.kind in ("review", "work", "merge", "deploy-check"):
                # The items it waits on first; a refused one leaves both for the next pass,
                # where the board answers an apply item that is already open by its key.
                after = list(action.after_ids)
                for key, item in action.after_items:
                    after.append((await board.write_operator_item(item, key=key))["item"]["id"])
                await board.write_stage_item(
                    action.item,
                    None if action.not_before is None else action.not_before.isoformat(),
                    [],
                    closed_as=action.closed_as,
                    after=after or None,
                    urgent=action.urgent,
                    carried_by=action.carried_by,
                )
            elif action.kind == "wake":
                # Due at once: the board merges it into the open item, and the earlier date wins.
                await board.write_stage_item(action.item, None, list(action.why))
            elif action.kind in ("health", "digest"):
                # The board takes the kind alone, and the day from the key (factory-board#85).
                await board.write_stage_item({"kind": action.kind}, None, [], key=action.item_key)
            elif action.kind == "pr-approve":
                await board.write_operator_item(action.item)
            elif action.kind in ("session", "block-decision", "chain-decision", "pr-decision", "orphan-decision"):
                await board.write_operator_item(action.item, key=action.item_key)
            elif action.kind == "hold-nudge":
                # Urgent, and holding nothing: the issue's fix stays the agents' to make.
                await board.write_operator_item(action.item, key=action.item_key, urgent=True, holds=False)
            elif action.kind == "assess-pr":
                # An assess item about a PR. The board's reasons are an issue's, but for
                # `orphaned` (factory-board#116): the item's note says why.
                await board.write_stage_item(action.item, None, [why for why in action.why if why == ORPHANED])
            elif action.kind == "tripwire":
                # The pause first: it is kept when it already stands, and a refused item
                # then still leaves the factory paused. The next tick writes the item.
                await board.pause(f"{action.kind}: {action.item['summary']}"[:500])
                await board.write_operator_item(action.item, key=action.item_key, urgent=True)
            elif action.kind == "lead":
                # A page's item that closed meanwhile is left as it is: the board says so and
                # changes nothing, and the next pass decides nothing for it.
                await board.record_lead(action.item_id, action.item)
            elif action.kind in ("supersede", "done"):
                await board.close_for_fact(action.item_id, action.why[0], superseded=action.kind == "supersede", comment=action.comment)
            else:
                # A verdict is verdicts.py's to write, a bot-rebase pull_requests.ask_rebases'
                # and a rerun pull_requests.rerun's.
                continue
            written += 1
            if taken is not None:
                taken.append(action)
        except Exception as exc:  # noqa: BLE001 - the board's refusal is the message
            errors.append(f"{action.key}: {str(exc)[:200]}")
    return written, errors

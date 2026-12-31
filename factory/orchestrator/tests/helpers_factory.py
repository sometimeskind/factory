"""Shared by the orchestrator's tests: a config, issues, PRs, board items and a fake board.
Issue and PR numbers and texts are made up."""

import dataclasses
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from factory.orchestrator.config import Config, Repo, Seat, Stage, TokenSpec
from factory.orchestrator.github import Issue, PullRequest

HOMELAB = "sometimeskind/homelab"

# A contract test between the program and homelab's own tree (its manifests, labels, image
# workflows) runs where that tree is beside factory/, in homelab, and is skipped in
# sometimeskind/factory, which holds the program only (homelab#3254).
HOMELAB_TREE = Path(__file__).resolve().parents[3]
homelab_tree_only = pytest.mark.skipif(
    not (HOMELAB_TREE / "kubernetes").is_dir(), reason="reads homelab's tree, which this checkout doesn't hold"
)
MUSIC = "sometimeskind/music-pipeline"
APP = "app/sometimeskind-pilot"
# The App that opens handoff PRs (#3469).
HANDOFF = "app/sometimeskind-handoff"
NOW = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
HEAD = "a" * 40
NEW_HEAD = "b" * 40
MERGE = "c" * 40


READ = {"contents": "read", "pull_requests": "read", "actions": "read"}
# The four session stages as the tests know them: one normal and one urgent seat each.
STAGES = {
    "assess": Stage("assess", 40, (Seat("lisbon", "normal"), Seat("vienna", "urgent")), TokenSpec("all", {"issues": "write", **READ})),
    "work": Stage("work", 180, (Seat("oslo", "normal"), Seat("lima", "urgent")), TokenSpec("item", {**READ, "contents": "write", "pull_requests": "write"})),
    "review": Stage("review", 40, (Seat("dublin", "normal"), Seat("hanoi", "urgent")), TokenSpec("item", {**READ, "pull_requests": "write"})),
    "deploy-check": Stage("deploy-check", 30, (Seat("nairobi", "normal"), Seat("addis-ababa", "urgent")), TokenSpec("item-homelab-and-carried", READ)),
}


def config(mode="write", **changes):
    cfg = Config(
        board_url="https://board.invalid/mcp",
        reconciler_token="op://vault/item/field",
        dispatcher_token="op://vault/item/dispatcher",
        trusted_authors=frozenset({"sometimeskind", APP, HANDOFF}),
        ignored_authors=frozenset({"app/dependabot"}),
        operator="sometimeskind",
        parked_label="parked",
        repos=(
            Repo(HOMELAB, issues=True, work_docs="work", deploy_paths=("kubernetes/", "talos/")),
            Repo(MUSIC, deploys_through=HOMELAB),
        ),
        mode=mode,
        quiet_period=timedelta(minutes=10),
        closed_lookback=timedelta(hours=48),
        full_read=timedelta(minutes=30),
        item_lookback=timedelta(days=30),
        deploy_check_delay=timedelta(minutes=10),
        continuation_limit=3,
        fixable_rounds=2,
        ticket_points=30,
        orphan_sweep=False,
        orphan_limit=2,
        pr_orphan_after=timedelta(hours=24),
        dispatcher_mode="off",
        switched_on=frozenset(STAGES),
        pilot_seats={"normal": 1, "urgent": 1, "approver": 1},
        memory_floor_mb=1536,
        starts_per_hour=12,
        deploy_check_starts_per_hour=12,
        usage_backoff=timedelta(minutes=60),
        five_hour_share=0.5,
        seven_day_share=0.85,
        usage_reading=timedelta(minutes=10),
        stages=STAGES,
        urgent_five_hour_share=0.85,
        own_five_hour_share=0.5,
        own_seven_day_share=0.5,
    )
    return dataclasses.replace(cfg, **changes)


def merging(mode="write", **changes):
    """The config with both repos ones the factory may merge in. `config()` has none, so a
    test about another rule sees no merge item."""
    cfg = config(mode)
    return dataclasses.replace(cfg, repos=tuple(dataclasses.replace(repo, merge=True) for repo in cfg.repos), **changes)


def issue(number=101, *, is_open=True, author="sometimeskind", labels=(), body="body", closed_at=None, reopened_at=None, work_docs=(), sub_issues=(),
          created_at=None, closed_sub_issues=(), editor="", title=None, parent=""):
    return Issue(
        repo=HOMELAB, number=number, title=f"issue {number}" if title is None else title, body=body, is_open=is_open, author=author,
        labels=frozenset(labels), sub_issues=tuple(sub_issues), work_docs=tuple(work_docs), closed_at=closed_at, reopened_at=reopened_at,
        created_at=created_at, closed_sub_issues=tuple(closed_sub_issues), editor=editor, parent=parent,
    )


def pr(number=12, *, repo=HOMELAB, state="open", is_draft=False, author="sometimeskind", from_fork=False, head_ref="feat/101-a-change",
       head_sha=HEAD, conflicting=False, checks="green", approved_by=(), files=("docs/a-note.md",), files_complete=True, issues=(),
       merged_at=None, closed_at=None, merge_sha=None, verdict=None, conflict_unknown=False, files_moved=False,
       verdict_description=None, digest_only=False, title="", labels=(), failed_since=None, reverted_by=None, approval_withdrawn_by=(), head_unsettled=False,
       patch_ids=(), patch_ids_unread=False, base_ref="trunk", patch_bases=None, base_sha=None, base_moved=False, created_at=None, head_committed_at=None):
    """An open, ready PR with green checks that touches nothing special, unless told otherwise.
    Every patch ID was read against `base_ref` unless `patch_bases` says otherwise (#3541)."""
    patch_bases = {sha: base_ref for sha in dict(patch_ids)} if patch_bases is None else patch_bases
    return PullRequest(
        repo=repo, number=number, state=state, is_draft=is_draft, author=author, from_fork=from_fork, head_ref=head_ref,
        head_sha=head_sha, conflicting=conflicting, checks=checks, approved_by=frozenset(approved_by), files=tuple(files),
        files_complete=files_complete, issues=tuple(issues), merged_at=merged_at, closed_at=closed_at, merge_sha=merge_sha,
        verdict=verdict, conflict_unknown=conflict_unknown, files_moved=files_moved, verdict_description=verdict_description,
        digest_only=digest_only, title=title, labels=frozenset(labels), failed_since=failed_since, reverted_by=reverted_by,
        approval_withdrawn_by=frozenset(approval_withdrawn_by),
        head_unsettled=head_unsettled, patch_ids=tuple(dict(patch_ids).items()), patch_ids_unread=patch_ids_unread,
        base_ref=base_ref, patch_bases=tuple(dict(patch_bases).items()), base_sha=base_sha, base_moved=base_moved,
        created_at=created_at, head_committed_at=head_committed_at,
    )


def merged(number=12, **kw):
    kw.setdefault("merged_at", NOW - timedelta(hours=1))
    return pr(number, state="merged", closed_at=kw["merged_at"], merge_sha=MERGE, **kw)


def pr_item(kind, number=12, *, item_id="item0001", repo=HOMELAB, is_open=True, held_by=None, resolution="done", **fields):
    """A PR's item as the board's `view` returns it: a stage item (review, work, deploy-check)
    or a pr-approve or pr-merge item (held by process:reconciler, or by human:tom when a session
    wrote it)."""
    if kind != "deploy-check":
        fields.setdefault("head_sha", HEAD)
    item = {
        "id": item_id, "assignee": "operator" if kind in ("pr-approve", "pr-merge") else kind, "kind": kind, "subject": f"pr {repo}#{number}",
        "held_by": held_by, "open": is_open, "fields": {"kind": kind, "repo": repo, "number": number, **fields},
    }
    if not is_open:
        item |= {"closed_at": (NOW - timedelta(hours=2)).isoformat(), "resolution": resolution, "result": None}
    return item


def reviewed_item(verdict="pass", number=12, *, summary="The change does what its issue asks.", comment=4242, closed_at=None, **kw):
    """A review item a run closed, with the result fields the writer reads (factory-board#20)."""
    item = pr_item("review", number, is_open=False, **kw)
    item["result"] = {"verdict": verdict, "block": None if verdict == "pass" else "fixable", "summary": summary, "comment": comment}
    if closed_at is not None:
        item["closed_at"] = closed_at.isoformat()
    return item


def assess_item(number=101, *, item_id="item0001", is_open=True, held_by=None, reasons=(), input_hash=None, closed_at=None, result=None, repo=HOMELAB):
    """An assess item as the board's `view` returns it (factory-board#11)."""
    item = {
        "id": item_id, "assignee": "assess", "kind": "assess", "subject": f"issue {repo}#{number}",
        "held_by": held_by, "open": is_open, "fields": {"kind": "assess", "issue": {"repo": repo, "number": number}, "note": None},
    }
    if reasons:
        item["reasons"] = list(reasons)
    if input_hash is not None:
        item["input_hash"] = input_hash
    if not is_open:
        item |= {"closed_at": (closed_at or NOW - timedelta(days=1)).isoformat(), "resolution": "done", "result": result}
    return item


def pr_assess_item(number=202, *, item_id="item0002", repo=HOMELAB, is_open=True, held_by=None, closed_at=None):
    """An assess item on a PR (factory-board#18): the board writes it, urgent, when a PR that
    references no issue had its deploy-check close unhealthy."""
    item = {
        "id": item_id, "assignee": "assess", "kind": "assess", "subject": f"pr {repo}#{number}", "urgent": True,
        "held_by": held_by, "open": is_open, "reasons": ["deploy-checks-closed"],
        "fields": {"kind": "assess", "issue": None, "pr": {"repo": repo, "number": number}, "note": None},
    }
    if not is_open:
        item |= {"closed_at": (closed_at or NOW - timedelta(days=1)).isoformat(), "resolution": "done", "result": None}
    return item


def work_item(issue_number=101, *, item_id="wrk00001", repo=HOMELAB, urgent=False, is_open=True, held_by=None, pr=None):
    """An issue's `work` item as the board's `view` returns it (factory-board#25); closed with
    a `ready` result naming `pr` (a PR number in `repo`) when `pr` is set."""
    item = {
        "id": item_id, "assignee": "work", "kind": "work", "subject": f"issue {HOMELAB}#{issue_number}", "urgent": urgent,
        "held_by": held_by, "open": is_open,
        "fields": {"kind": "work", "issue": {"repo": HOMELAB, "number": issue_number}, "repo": repo, "files": [], "evidence": []},
    }
    if not is_open:
        result = None if pr is None else {"outcome": "ready", "summary": "made up", "pr": {"repo": repo, "number": pr}, "head_sha": HEAD}
        item |= {"closed_at": (NOW - timedelta(hours=1)).isoformat(), "resolution": "done", "result": result}
    return item


def daily_item(kind, day, *, item_id=None, is_open=True, held_by=None):
    """The day's `health` or `digest` item as the board's `view` returns it (factory-board#85):
    about no issue and no PR, its fields the kind alone, the day in its key."""
    item = {
        "id": item_id or f"{kind[:3]}{day[-5:].replace('-', '')}0", "assignee": kind, "kind": kind, "subject": None,
        "key": f"{kind}:{day}", "urgent": False, "held_by": held_by, "open": is_open, "fields": {"kind": kind},
    }
    if not is_open:
        item |= {"closed_at": NOW.isoformat(), "resolution": "done", "result": None}
    return item


# The board's table of the decisions the reconciler may take back from the operator, by key, and
# the causes it accepts for each: a copy of `SUPERSEDE_CAUSES` in factory-board's
# `factory_board/kinds.py` at c45bc96 (factory-board#90), which the tests can't import. The
# board refuses any other pair.
SUPERSEDE_CAUSES = (
    (re.compile(r"dependency-block:[^:/#]+:[0-9]+:[0-9a-f]{12}"), ("head-moved", "approved", "merged", "closed")),
    (re.compile(r"continuation-limit:[^:/#]+:[0-9]+"), ("merged", "closed")),
    (re.compile(r"fixable-limit:[^:/#]+:[0-9]+"), ("merged", "closed")),
    (re.compile(r"closed-unmerged:[^:/#]+:[0-9]+"), ("reopened", "merged")),
    (re.compile(r"reverted-version:[^:/#]+:[0-9]+:[0-9]+"), ("approved", "merged", "closed")),
    (re.compile(r"unverified-image:[^:/#]+:[0-9]+:[0-9a-f]{12}"), ("head-moved", "approved", "verified", "merged", "closed")),
    (re.compile(r"chain-build:[^:/#]+:[0-9]+"), ("carried",)),
    (re.compile(r"chain-digest:[^:/#]+:[0-9]+"), ("carried",)),
    (re.compile(r"orphaned-limit:[^:/#]+:[0-9]+"), ("closed", "assessed")),
    # Not on the board at that commit: sent there first (homelab#3662).
    (re.compile(r"orphaned-pr-limit:[^:/#]+:[0-9]+:[0-9a-f]{12}"), ("head-moved", "merged", "closed")),
)


# Each stage's result schema as the board serves it (its `result_schemas`, homelab#4166): copies
# of factory-board's export at the commit each file names, for the stages the tests check.
RESULTS = Path(__file__).resolve().parent / "results"


def result_schema(stage):
    """A stage's result schema, as the board answers `result_schemas` for it."""
    return json.loads((RESULTS / f"{stage}.json").read_text())


class FakeSchemas:
    """The dispatcher's `result_schemas` as the board answers it, from the fixtures in
    RESULTS. `refuse` is the board's error for every call; `served` overrides a stage's
    answer. `asked` keeps each stage asked for."""

    def __init__(self, refuse=None, served=None):
        self.refuse, self.served, self.asked = refuse, dict(served or {}), []

    async def __call__(self, stage):
        self.asked.append(stage)
        if self.refuse is not None:
            raise RuntimeError(self.refuse)
        return self.served[stage] if stage in self.served else result_schema(stage)


class FakeBoard:
    def __init__(self, pipeline=(), assessments=(), operator=(), refuse=(), refuse_heartbeat=False, items=None, refuse_report=None, older=()):
        # Closed items `list_pipeline_items` answers only when asked from their close or before
        # it (homelab#4634). `older` in `refuse`: every read after the first is refused.
        self.older = list(older)
        # The issue reports asked for, as (repos, issues) (homelab#4338); `refuse_report` is
        # the board's message when it refuses each.
        self.issue_reports, self.refuse_report = [], refuse_report
        self.pipeline, self.assessments, self.operator = list(pipeline), list(assessments), list(operator)
        self.refuse, self.refuse_heartbeat = set(refuse), refuse_heartbeat
        self.writes, self.operator_writes, self.closes, self.pauses, self.calls = [], [], [], [], []
        # The leads recorded, as (item ID, lead).
        self.leads = []
        self.closed_since, self.operator_reads, self.heartbeats = [], 0, 0
        # The `after` of each stage write that had one.
        self.afters = []
        # The items of the stage writes that were urgent (#3460).
        self.urgent_writes = []
        # The stage writes that named a carrying check, as (item, its ID) (#3978).
        self.carried = []
        # The stage writes under a key, as (item, key): the day's items (homelab#3975).
        self.keyed = []
        # The items `get_item` answers, by ID, and the IDs it was asked for (#3746). An ID in
        # `refuse` is refused.
        self.items, self.item_reads = dict(items or {}), []
        # What `lift_incident_pause` answers, an Exception raised; and for each call, how many
        # writes the board had taken before it, by kind (homelab#4673).
        self.lift, self.lifts = {"status": "not-paused"}, []

    async def list_pipeline_items(self, closed_since=None):
        self.closed_since.append(closed_since)
        if "older" in self.refuse and len(self.closed_since) > 1:
            raise RuntimeError("the board refused the read")
        return self.pipeline + [
            item for item in self.older if datetime.fromisoformat(closed_since) <= datetime.fromisoformat(item["closed_at"])
        ]

    async def get_item(self, item_id):
        self.item_reads.append(item_id)
        if item_id in self.refuse or item_id not in self.items:
            raise RuntimeError(f"no item {item_id}")
        return self.items[item_id]

    async def list_assessments(self, repo):
        return self.assessments

    async def list_operator_items(self):
        self.operator_reads += 1
        return self.operator

    def _refuse(self, item):
        if (item.get("issue") or item).get("number", item.get("kind")) in self.refuse:
            raise RuntimeError("the board refused it")

    async def write_stage_item(self, item, not_before, reasons, *, closed_as=None, after=None, urgent=False, carried_by=None, key=None):
        self._refuse(item)
        self.writes.append((item, not_before, reasons, closed_as))
        if key is not None:
            self.keyed.append((item, key))
        if after:
            self.afters.append(list(after))
        if carried_by is not None:
            self.carried.append((item, carried_by))
        if urgent:
            self.urgent_writes.append(item)
        return {"status": "created"}

    async def write_operator_item(self, item, *, key=None, urgent=False, holds=True):
        self._refuse(item)
        self.calls.append("write_operator_item")
        if not holds:
            self.operator_writes.append((item, key, urgent, holds))
        else:
            self.operator_writes.append(item if key is None and not urgent else (item, key, urgent))
        return {"status": "created", "item": {"id": f"op{len(self.operator_writes):06d}"}}

    async def pause(self, reason):
        if "pause" in self.refuse:
            raise RuntimeError("the board refused the pause")
        self.calls.append("pause")
        self.pauses.append(reason)
        return {"status": "paused"}

    def written(self):
        """How many writes of each kind the board has taken so far, the lift aside."""
        return {
            "stage": len(self.writes), "operator": len(self.operator_writes), "closes": len(self.closes), "pauses": len(self.pauses),
            "reports": len(self.issue_reports), "heartbeats": self.heartbeats,
        }

    async def lift_incident_pause(self):
        self.lifts.append(self.written())
        if isinstance(self.lift, Exception):
            raise self.lift
        return self.lift

    async def record_lead(self, item_id, lead):
        if "lead" in self.refuse:
            raise RuntimeError("the board refused the lead")
        self.calls.append("record_lead")
        self.leads.append((item_id, lead))
        return {"status": "recorded"}

    async def close_for_fact(self, item_id, cause, *, superseded=True, comment=None):
        if item_id in self.refuse:
            raise RuntimeError("the board refused the close")
        # A close that sends a comment's link has it as a fourth value (homelab#4506).
        self.closes.append((item_id, cause, superseded) if comment is None else (item_id, cause, superseded, comment))
        return {"status": "superseded" if superseded else "done"}

    async def report_issues(self, repos, issues):
        self.issue_reports.append((repos, issues))
        if self.refuse_report is not None:
            raise RuntimeError(self.refuse_report)
        return {"status": "stored", "received_at": NOW.isoformat()}

    async def heartbeat(self):
        if self.refuse_heartbeat:
            raise RuntimeError("the board refused the heartbeat")
        self.heartbeats += 1
        return {"status": "ok"}

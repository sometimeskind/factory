"""Shadow reviewers (#3410): every closed review is reviewed again by the review stage's shadow
arms (`[[shadows]]` in factory/stages/review/stage.toml), to measure what another reviewer
catches. A shadow run gives no verdict and writes nothing to the PR.

**Queued** (`queue`, the runner's `on_review`): when the board takes a review's close, each arm
gets an entry in `shadow/queue.json` for the item the review read (its repo, PR and head). The
review's own close and run line go to the PR's results directory first, as the `review` arm. A
head with a results directory already was shadowed: it is not queued again.

**Started** (`step`, in every tick of the `run` mode, after the dispatcher's decision): one
shadow run at a time across all arms, and none while one is going. The first entry that may
start is started; it leaves the queue at the start, whatever the start does, so a failing one
is never retried. It holds no claim and no seat and never sees the board. What may start:

- Nothing while the operator's pause stands, an infra window is open or pilot's memory is
  under the floor (the caller's `may_start`).
- An arm on the `claude` harness only while the dispatcher had nothing to start (its gate was
  `empty` or `stage-off`), the usage-backoff gate is open and a fresh reading of the windows is
  under the shares (the caller's `may_start_claude`): it spends the subscription the real runs
  use, and gives way to them.
- An arm that ended on its usage limit waits until the limit resets (`backoff.json`): the time
  the stream said, held to BACKOFF_MAX, or BACKOFF. The PRs it skipped are not reviewed again.
- An entry older than QUEUE_MAX_AGE, or of an arm no longer configured, is dropped.

The run is a review run as the wrapper sees it: its ID is `review-<time>-<hex>`, so the launcher
and the Grafana gate treat it as one. The kit is the review role's, with the arm's harness and
model, `kubectl` false and the Grafana gate only for an arm with `grafana` (never agy: the
config refuses it, and the wrapper refuses an agy kit with an `mcp.json`). Its prompt says it is
a shadow run and must write nothing to GitHub. Its GitHub token is the stage's, narrowed to read
only (READ_ONLY): a comment it tried anyway is refused by GitHub, whatever the role allows. Its
result schema is the review stage's as the running board serves it at the start (the
dispatcher's `result_schemas`, homelab#4166), in the kit and in the shadow run's record; a
board that can't be reached or refuses fails the start.

**Ended** (`step`): once the unit is over, its files are collected (`factory-run collect`) and
the end of its harness.out (`factory-run out`, the transcript), and kept in
`shadow/results/<owner>_<repo>-<pr>-<head 12>/<arm>/`: `result.json` as the run wrote it,
`comment.md` (the comment it would have posted), `harness.out`, and `run.json` (how it ended, its model, minutes and cost, whether the result
checks against the review schema its record kept from the start: `unchecked` for a record
from before it kept one). Then the run is removed (`factory-run remove`, which keeps a
Claude run's transcripts as for any run). One `event=shadow` line per queue, start and end.

The results are kept until the comparison on #3410 is done: nothing here deletes them.
"""

import asyncio
import dataclasses
import json
import os
import re
import secrets
import shutil
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import agy, claude_code, result_check, tokens
from .config import Config, ShadowArm, TokenSpec
from .runner import (
    FACTORY_RUNS,
    GRAFANA_MCP,
    RUN_ID,
    CollectRefused,
    IssueFiles,
    ResultSchemas,
    RunnerError,
    Show,
    Sudo,
    _collected,
    _json,
    _line,
    _write_private,
    _write_whole,
    kit,
    prompt,
)

STAGE = "review"
DIR = "shadow"
QUEUE_FILE = "queue.json"
BACKOFF_FILE = "backoff.json"
# What a shadow run's token may do: read the PR, its files and its checks, and the issues a
# done-when item names a fact of (homelab#3952), as the review's own token does. Never write.
# The repos are the stage's (`item-and-homelab`), so it reads where the review reads.
READ_ONLY = {"pull_requests": "read", "contents": "read", "actions": "read", "issues": "read"}
# A review older than this is not shadowed any more: the queue never grows without end.
QUEUE_MAX_AGE = timedelta(days=2)
# An arm past its usage limit waits this long when the stream named no reset, at most BACKOFF_MAX.
BACKOFF = timedelta(hours=5)
BACKOFF_MAX = timedelta(days=8)
# What `factory-run out` hands back of a shadow run (the transcript, and the comment it wrote and
# did not post), and the bound on each (the wrapper's OUT_MAX).
OUT_NAMES = ("harness.out", "comment.md")
OUT_MAX_BYTES = 16 * 1024 * 1024
# The dispatcher's gates under which nothing real was waiting to start, so a Claude arm may.
IDLE_GATES = frozenset({"empty", "stage-off"})
HARNESSES = {claude_code.NAME: claude_code, agy.NAME: agy}
_SHA = re.compile(r"[0-9a-f]{40}")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")


def pr_key(item: dict[str, Any]) -> str:
    """The directory of a reviewed head: `<owner>_<repo>-<pr>-<first 12 of the head>`."""
    fields = item.get("fields") or {}
    repo, number, head = fields.get("repo"), fields.get("number"), fields.get("head_sha")
    if not (isinstance(repo, str) and _REPO.fullmatch(repo) and type(number) is int and isinstance(head, str) and _SHA.fullmatch(head)):
        raise RunnerError(f"item {item.get('id')} names no PR head")
    return f"{repo.replace('/', '_')}-{number}-{head[:12]}"


def new_run_id(now: datetime) -> str:
    return f"{STAGE}-{now.astimezone(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"


class ShadowRunner:
    def __init__(
        self,
        cfg: Config,
        *,
        state_dir: Path,
        runtime_dir: Path,
        definition_dir: Path,
        sudo: Sudo,
        show: Show,
        issue_files: IssueFiles,
        mint: tokens.Mint,
        critical_namespaces: Callable[[], list[str]],
        sha: str = "unknown",
        result_schemas: ResultSchemas | None = None,
    ) -> None:
        self._cfg = cfg
        # The review stage's result schema from the running board, at a start (homelab#4166).
        self._result_schemas = result_schemas
        self._dir = state_dir / DIR
        self._records = self._dir / "runs"
        self._results = self._dir / "results"
        self._secrets = runtime_dir / "runs"
        self._definition = definition_dir
        self._sudo = sudo
        self._show = show
        self._issue_files = issue_files
        self._mint = mint
        self._critical_namespaces = critical_namespaces
        self._sha = sha

    @property
    def arms(self) -> tuple[ShadowArm, ...]:
        stage = self._cfg.stages.get(STAGE)
        return () if stage is None else stage.shadows

    # --- the queue ---

    def _queue(self) -> list[dict[str, Any]]:
        try:
            entries = json.loads((self._dir / QUEUE_FILE).read_text())
        except (OSError, ValueError):
            return []
        return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []

    def _home(self) -> Path:
        """`shadow/`, core's alone (0700): the transcripts quote the PR and its issues."""
        self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self._dir, 0o700)
        return self._dir

    def _keep_queue(self, entries: list[dict[str, Any]]) -> None:
        self._home()
        _write_whole(self._dir / QUEUE_FILE, entries)  # type: ignore[arg-type]

    def queue(self, record: dict[str, Any], fields: dict[str, Any]) -> None:
        """The runner's `on_review`: a review's close was taken. Keep the review's own close
        and run line as the `review` arm, and queue the head for every shadow arm."""
        if not self.arms:
            return
        item = record.get("item")
        if not isinstance(item, dict):
            raise RunnerError(f"the record of {record.get('run_id')} has no item")
        key = pr_key(item)
        self._home()
        results = self._results / key
        if results.exists():
            _line(event="shadow", does="skipped", review=record["run_id"], pr=key, why="shadowed")
            return
        own = results / STAGE
        own.mkdir(mode=0o700, parents=True)
        _write_whole(own / "result.json", {"close": record.get("closed_with")})
        _write_whole(own / "run.json", {"run_id": record["run_id"], "model": record.get("model"), "started_at": record.get("started_at"), **fields})
        now = datetime.now(UTC).isoformat(timespec="seconds")
        entries = self._queue()
        entries += [{"review": record["run_id"], "arm": arm.name, "key": key, "item": item, "queued_at": now} for arm in self.arms]
        self._keep_queue(entries)
        _line(event="shadow", does="queued", review=record["run_id"], pr=key, arms=",".join(arm.name for arm in self.arms))

    # --- the back-off ---

    def backing_off(self, now: datetime) -> dict[str, datetime]:
        try:
            data = json.loads((self._dir / BACKOFF_FILE).read_text())
            until = {arm: datetime.fromisoformat(at) for arm, at in data.items() if isinstance(at, str)}
        except (OSError, ValueError, TypeError, AttributeError):
            return {}
        return {arm: at for arm, at in until.items() if at > now}

    def _back_off(self, arm: str, now: datetime, resets_at: datetime | None) -> datetime:
        until = resets_at if resets_at is not None and now < resets_at <= now + BACKOFF_MAX else now + BACKOFF
        backing = self.backing_off(now) | {arm: until}
        self._home()
        _write_whole(self._dir / BACKOFF_FILE, {name: at.isoformat(timespec="seconds") for name, at in backing.items()})
        return until

    # --- the runs ---

    def records(self) -> list[dict[str, Any]]:
        found = []
        for path in sorted(self._records.glob("*.json")) if self._records.is_dir() else []:
            record = _json(path.read_bytes())
            if isinstance(record, dict) and RUN_ID.fullmatch(str(record.get("run_id"))):
                found.append(record)
            else:
                _line(event="error", error=json.dumps(f"shadow: {path.name} is not a run's record"))
        return found

    async def step(self, *, may_start: bool, may_start_claude: Callable[[], Awaitable[bool]], now: datetime | None = None) -> int:
        """End the shadow runs that are over, then start the next one when none is going.
        Returns 1 when something failed; it is tried again in the next tick."""
        now = now or datetime.now(UTC)
        status, going = 0, False
        for record in self.records():
            run_id = record["run_id"]
            try:
                state = await asyncio.to_thread(self._show, run_id)
                if state.busy:
                    going = True
                    continue
                await self._end(record, state, now)
            except Exception as exc:  # noqa: BLE001 - logged, and tried again next tick
                _line(event="error", error=json.dumps(f"shadow {run_id}: {type(exc).__name__}: {str(exc)[:300]}"))
                status, going = 1, True
        if going or not may_start:
            return status
        entry = await self._next(may_start_claude, now)
        if entry is None:
            return status
        try:
            await self._start(entry, now)
        except Exception as exc:  # noqa: BLE001 - the entry is gone: a failing start is never retried
            _line(event="shadow", does="start-failed", review=entry.get("review"), arm=entry.get("arm"), pr=entry.get("key"))
            _line(event="error", error=json.dumps(f"shadow start: {type(exc).__name__}: {str(exc)[:300]}"))
            status = 1
        return status

    async def _next(self, may_start_claude: Callable[[], Awaitable[bool]], now: datetime) -> dict[str, Any] | None:
        """Take the first entry that may start off the queue; drop the stale ones on the way."""
        arms = {arm.name: arm for arm in self.arms}
        backing = self.backing_off(now)
        kept, chosen, claude_ok = [], None, None
        for entry in self._queue():
            try:
                queued = datetime.fromisoformat(entry["queued_at"])
            except (KeyError, ValueError, TypeError):
                queued = None
            arm = arms.get(entry.get("arm"))
            if arm is None or queued is None or now - queued > QUEUE_MAX_AGE:
                _line(event="shadow", does="dropped", review=entry.get("review"), arm=entry.get("arm"), pr=entry.get("key"))
                continue
            if chosen is None and arm.name not in backing:
                if arm.harness == claude_code.NAME and claude_ok is None:
                    claude_ok = await may_start_claude()
                if arm.harness != claude_code.NAME or claude_ok:
                    chosen = entry
                    continue
            kept.append(entry)
        self._keep_queue(kept)
        return chosen

    def _role(self, harness: Any) -> Path:
        role = self._definition / "roles" / STAGE
        missing = [str(path) for path in (role / "AGENTS.md", role / harness.ROLE_SETTINGS) if not path.is_file()]
        if missing:
            raise RunnerError(f"no {', '.join(missing)}")
        return role

    async def _schema(self) -> dict[str, Any]:
        """The review stage's result schema as the running board serves it now (homelab#4166),
        checked as the run's own check reads it. Raises when there is none to be had."""
        if self._result_schemas is None:
            raise RunnerError(f"no board to read the {STAGE} stage's result schema from")
        return result_check.parse_schema(await self._result_schemas(STAGE), "the board's result_schemas", STAGE)

    async def _start(self, entry: dict[str, Any], now: datetime) -> None:
        arm = next(arm for arm in self.arms if arm.name == entry["arm"])
        harness = HARNESSES[arm.harness]
        stage = self._cfg.stages[STAGE]
        assert stage.token is not None
        item = entry["item"]
        role = self._role(harness)
        schema = await self._schema()
        run_id = new_run_id(now)
        run_dir = f"{FACTORY_RUNS}/{run_id}"
        narrowed = dataclasses.replace(stage, token=TokenSpec(stage.token.repos, READ_ONLY))
        github = await asyncio.to_thread(tokens.mint, narrowed, item, self._cfg, self._mint)
        assert github is not None
        manifest = {
            "run_id": run_id,
            "item_id": item.get("id"),
            "stage": STAGE,
            "seat": "shadow",
            "seat_type": "shadow",
            "started_at": now.isoformat(timespec="seconds"),
            "cap_minutes": stage.cap_minutes,
            "session_id": str(uuid.uuid4()),
            "harness": harness.NAME,
            "definition": self._sha,
            "clone": list(github.repositories),
            "kubectl": False,
            "model": arm.model,
            "grafana": arm.grafana,
            "shadow": arm.name,
        }
        job = claude_code.AgentJob(
            run_dir=run_dir,
            role_dir=f"{run_dir}/kit/role",
            system_prompt_file=f"{run_dir}/kit/system-prompt.md",
            prompt=prompt(manifest),
            session_id=manifest["session_id"],
            model=arm.model,
            mcp_config=f"{run_dir}/kit/mcp.json" if arm.grafana else None,
        )
        agent = {"harness": harness.NAME, "argv": harness.argv(job)}
        issues = await asyncio.to_thread(self._issue_files, item)
        packed = kit(manifest, item, agent, role, schema, issues, None, GRAFANA_MCP if arm.grafana else None, self._critical_namespaces())
        # The schema the kit has, for the check at the end (homelab#4166).
        record = manifest | {"review": entry["review"], "key": entry["key"], "result_schema": schema}
        secrets_dir = self._secrets / run_id
        token_file = secrets_dir / "github-token"
        try:
            _write_private(token_file, github.token.reveal())
            self._home()
            self._records.mkdir(mode=0o700, parents=True, exist_ok=True)
            _write_whole(self._records / f"{run_id}.json", record)
            await asyncio.to_thread(self._sudo, ["start", run_id, str(stage.cap_minutes), "yes"], packed)
        except Exception:
            self._forget(run_id)
            raise
        finally:
            token_file.unlink(missing_ok=True)
        _line(event="shadow", does="started", run=run_id, review=entry["review"], arm=arm.name, pr=entry["key"], model=arm.model)

    def _forget(self, run_id: str) -> None:
        (self._records / f"{run_id}.json").unlink(missing_ok=True)
        shutil.rmtree(self._secrets / run_id, ignore_errors=True)

    async def _end(self, record: dict[str, Any], state: Any, now: datetime) -> None:
        run_id, arm = record["run_id"], record["shadow"]
        fields: dict[str, Any] = {"unit": state.result or state.active}
        files: dict[str, bytes] = {}
        out: dict[str, bytes] = {}
        if state.gone:
            fields["outcome"] = "stopped"
        else:
            try:
                files = _collected(await asyncio.to_thread(self._sudo, ["collect", run_id], None))
            except CollectRefused as exc:
                _line(event="error", error=json.dumps(f"shadow {run_id}: {str(exc)[:300]}"))
                fields["outcome"] = "collect-refused"
            for name in OUT_NAMES:
                try:
                    out[name] = (await asyncio.to_thread(self._sudo, ["out", run_id, name], None))[-OUT_MAX_BYTES:]
                except RunnerError as exc:
                    # A wrapper from before `out`: the result is kept without it.
                    _line(event="error", error=json.dumps(f"shadow {run_id}: no {name}: {str(exc)[:200]}"))
        harness = HARNESSES.get(record.get("harness", ""), claude_code)
        end = harness.ending(files.get("harness.tail", b""))
        fields["harness"] = end.outcome + (f":{end.detail}" if end.detail else "")
        if end.cost_usd is not None:
            fields["cost_usd"] = f"{end.cost_usd:.2f}"
        if end.outcome == "usage-limit":
            until = self._back_off(arm, now, end.resets_at)
            _line(event="shadow", does="backoff", arm=arm, until=until.isoformat(timespec="seconds"))
        if "outcome" not in fields:
            data = _json(files.get("result.json"))
            if "result.json" not in files:
                fields["outcome"] = "usage-limit" if end.outcome == "usage-limit" else "no-result"
            elif data is None:
                fields["outcome"] = "invalid"
            elif record.get("result_schema") is None:
                # A shadow run started before its record kept the schema: no copy is left to
                # check it against, and a shadow's result is a measure, not a submit.
                fields["outcome"] = "unchecked"
            else:
                schema = result_check.parse_schema(record["result_schema"], f"the result schema of {run_id}", STAGE)
                problems = result_check.check(data, schema)
                fields["outcome"] = "invalid" if problems else "reviewed"
                close = data.get("close") if isinstance(data, dict) else None
                if isinstance(close, dict) and isinstance(close.get("verdict"), str):
                    fields["verdict"] = close["verdict"][:20]
        try:
            took = now - datetime.fromisoformat(record["started_at"])
            fields["minutes"] = str(max(round(took.total_seconds() / 60), 0))
        except (KeyError, ValueError, TypeError):
            pass
        self._home()
        kept = self._results / record["key"] / arm
        kept.mkdir(mode=0o700, parents=True, exist_ok=True)
        if "result.json" in files:
            (kept / "result.json").write_bytes(files["result.json"])
        for name, data in out.items():
            if data:
                (kept / name).write_bytes(data)
        _write_whole(kept / "run.json", {"run_id": run_id, "review": record.get("review"), "model": record.get("model"), "harness_name": record.get("harness"), "started_at": record.get("started_at"), "ended_at": now.isoformat(timespec="seconds"), **fields})
        await asyncio.to_thread(self._sudo, ["remove", run_id], None)
        self._forget(run_id)
        _line(event="shadow", does="ended", run=run_id, review=record.get("review"), arm=arm, pr=record["key"], model=record.get("model"), **fields)

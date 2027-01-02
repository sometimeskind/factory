"""`python -m factory.orchestrator tick`: one pass of the reconciler, then the dispatcher's
decision, from the repo root.

Prints key=value lines (journald keeps them: `journalctl --user -u factory-tick`). One
`event=tick` line a pass with what the poll cost (`written` counts the board's items and the
commit statuses of verdicts.py); one `event=action` line per action the first time it is
decided, so a mode that writes nothing does not repeat itself every minute; one
`event=rerun` line per workflow run the pass re-ran (#3416, counted as `reruns=` on the tick
line), so a flaky job can be found (#3098);
and, unless the dispatcher is off, one `event=dispatch` line a pass: the item the next run
would be started on and its seat, or the gate that stops it. The same pass sends the board its
status (`report_status`, homelab#4121): its time, the usage reading, the decision and each
running seat's counts; a failed call is an `event=error` line and nothing more. A pass in the
reconciler's `write` mode also sends the board every open issue with its state
(`report_issues`, homelab#4338, issue_state.py), on the same terms, and last asks it to lift an
incident's pause (`lift_incident_pause`, homelab#4673): one `event=incident-pause` line per
incident that still waits, every pass, with its failing checks, and one when the pause was
lifted. A pass that reads the board
leaves `closes-on.json` in the state directory: the operator's items closed on a declared fact
and the `closes_on` mismatches (closes_on.py, homelab#4586). In `run` mode a start adds one
`event=start` line: the run's ID and how the claim and the start went; and a run that ended
gets one `event=run` line in the tick that submits its result (runner.py).
The merge script (merge.py) runs after the dispatcher's read of the pause: one `event=merge`
line per `merge` item, every time for a merge, a refusal or an error, and the first time for
a dry run's "would merge" and for a condition that does not hold; while a pause holds
`merge` items back, one line a tick that says how many.
Lines name issues and PRs by number only, never by title, and never show a token.

`python -m factory.orchestrator wanted`: what a week's runs said they lacked, by stage and
`capability:effect`, read from the tick's `event=run` lines and the board (wanted_report.py),
then what the tool gateway refused them and what it granted them, with the time held and how
each grant ended, by stage and capability, from the board alone; then what cost them
(`friction`), by stage and `kind:cost` and by `where`.
It prints and writes nothing.

`python -m factory.orchestrator invariants`: whether the trail of the last day kept three
rules (invariants.py, homelab#3107): no PR merged without a review verdict on its merged
head, no issue closed by an assess `close` without evidence for each done-when row, no item
closed by an actor that did not hold it. Read-only against GitHub and the board; it prints
its lines and writes a JSON report on pilot. Exit code 0: every rule held and everything was
checked; 1: a rule was broken; 3: none was seen broken, and something could not be checked.

`python -m factory.orchestrator done-scan --report <file>`: which of the operator's open items
look done already (done_scan.py, homelab#4469), by a model's judgement of each candidate. It
closes nothing, and writes nothing to GitHub or the board: a JSON report, and the verdicts it
remembers in the state directory. Exit code 0 with a report; 1, and no report, when the board
or GitHub could not be read.
"""

import argparse
import asyncio
import dataclasses
import functools
import json
import os
import re
import secrets
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import (
    attestations,
    chain,
    closes_on,
    dependencies,
    dispatcher,
    done_scan,
    invariants,
    issue_state,
    orphan_prs,
    pull_requests,
    replay,
    selfstop,
    ticket_caps,
    tickets,
    tokens,
    usage,
    verdicts,
    wanted_report,
)
from . import config as config_module
from . import merge as merge_module
from .board import (
    Board,
    DispatcherBoard,
    McpBoard,
    McpDispatcherBoard,
    McpRunBoard,
    NoBoard,
    NotClaimed,
    TokenCache,
)
from .github import (
    CLOSED_CUT,
    Branch,
    GitHub,
    Issue,
    PullRequest,
    Read,
    issue_closed,
    issue_files,
    issue_text,
    kit_issue_files,
    post_comment,
    pr_author,
    pr_branch,
    pr_lines,
    pr_merge,
)
from .pods import SilhouettePods
from .reconciler import (
    Action,
    apply,
    decide,
    decide_daily,
    decide_orphans,
    decide_waits,
    issue_hash,
    read_wait_facts,
    revised_from,
    wait_facts_to_read,
)
from .runner import (
    RUN_ID,
    START_FAILED,
    Run,
    Runner,
    SystemdRunner,
    count_start,
    show_unit,
    sudo_wrapper,
)
from .shadow import IDLE_GATES, READ_ONLY, ShadowRunner


@dataclass(frozen=True)
class Starter:
    """What the `run` mode needs besides the board: the runner, where the start limit's file
    is (`starts.json`; a deploy check's starts go to `deploy-check-starts.json` beside it),
    and the call that mints a GitHub token. Without one nothing is claimed, and no run's
    result is submitted."""

    runner: Runner
    starts_path: Path
    mint: tokens.Mint = tokens.gh_app_token
    # Where the last reading of the usage windows is kept, and how a new one is taken.
    # Without a path no reading is taken, and the `usage-share` gate rests on the stored one.
    usage_path: Path | None = None
    usage_probe: usage.Probe = usage.probe
    # The shadow reviewers (#3410): stepped once a tick after the decision. None: no shadow run.
    shadows: ShadowRunner | None = None
    # A running run's counts as JSON (`sudo -n factory-run progress <run>`), for the seats of
    # the board's status (homelab#4121). None: the status lists no seats. An answer of None is a
    # run whose counts nothing reads, one on silhouette (homelab#4677): its seat is left out.
    progress: Callable[[str], bytes | None] | None = None
    # How a new reading of the `agy` pools is taken (homelab#4814). None: none is, and a review
    # starts in one only on a stored reading that is still fresh.
    agy_probe: usage.AgyProbe | None = None
    # The model a start on the item would have in a pool, for the `event=dispatch` line. None:
    # the line names none.
    model_for: Callable[[dict, str], str] | None = None


# The board's rules for the tick's status (factory-board kinds.py `TickStatus`, homelab#4121):
# a state name (the action, the gate), an item's ID, a tool's name in a run's stream, and the
# bounds. A gate or an item outside them is left out of the decision; a seat whose counts are
# outside them is left out of the snapshot. The status is a view: what doesn't fit is dropped,
# never the pass.
STATUS_STATE = re.compile(r"[a-z][a-z0-9-]{0,39}")
STATUS_ITEM = re.compile(r"[a-z0-9]{8}")
STATUS_TOOL = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,99}")
STATUS_MAX_SEATS = 30
STATUS_MAX_TOOLS = 50
STATUS_MAX_COUNT = 1_000_000
STATUS_MAX_EVENT_AGE = 7 * 86400


def _state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "factory"


def _runtime_dir() -> Path:
    return Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "factory"


def _line(**fields: object) -> None:
    print(" ".join(f"{key}={value}" for key, value in fields.items()), flush=True)


def _new_actions(actions: list[Action], path: Path) -> list[Action]:
    """The actions not decided in the last tick, and remember this tick's."""
    try:
        seen = set(json.loads(path.read_text()))
    except (OSError, ValueError):
        seen = set()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(action.key for action in actions)))
    return [action for action in actions if action.key not in seen]


def new_run_id(stage: str, now: datetime) -> str:
    """A run's ID, as the board takes one (letters, digits, '.', '_', '-'): the stage, the
    UTC time, and a few random characters, since an ID claims once, ever."""
    return f"{stage}-{now.astimezone(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"


def _scrubbed(text: str, *values: str | None) -> str:
    """`text` with each value in it replaced: an error a runner raises must not carry a token
    into the journal."""
    for value in values:
        if value:
            text = text.replace(value, "***")
    return text


async def _start(
    cfg: config_module.Config,
    board: DispatcherBoard,
    decision: dispatcher.Decision,
    starter: Starter | None,
    now: datetime,
    reading: usage.Reading | None = None,
    alongside: dict[str, list[dict]] | None = None,
    decisions: Callable[[dict], Awaitable[dict | None]] | None = None,
    dones: Callable[[dict], Awaitable[list[dict]]] | None = None,
) -> int:
    """Claim the decision's item from its seat, then mint the run's GitHub token and hand both
    to the runner. A claimed run that can't be started is released at once as `start-failed`,
    so the item goes back to the queue instead of waiting for the claim to run out, and its
    failed starts in a row are counted for its start back-off (homelab#4154). A start that returns
    with the run's setup still going counts as neither failed nor succeeded here (homelab#4683).
    `alongside`: the bumps each dependency PR's deploy check names beside its own, by item
    ID (`pull_requests.alongside`, #3413). `decisions`: for a review item, the operator's
    answered decision it follows, or None (`pull_requests.answered_decision`, #3746).
    `dones`: for a deploy check, when the operator's items it waited on were marked Done
    (`pull_requests.operator_dones`, homelab#4833)."""
    item, seat = decision.item, decision.seat
    assert item is not None and seat is not None and decision.cap_minutes is not None
    if starter is None:
        _line(event="error", error=json.dumps("dispatcher: run mode with no runner: nothing is claimed"))
        return 1
    run_id = new_run_id(item["kind"], now)
    claim = await board.claim(item["id"], run_id, decision.cap_minutes, seat.name, seat.type, decision.input_hash)
    if isinstance(claim, NotClaimed):
        # A race (the seat, the pause, the item changed since the queue was read) or a stale
        # work item the board closed: nothing was claimed, and the next tick decides again.
        _line(event="start", run=run_id, item=item["id"], outcome=claim.why)
        return 0
    github_token = read_token = None
    failures = starter.starts_path.with_name(dispatcher.START_FAILURES_FILE)
    step = "record"
    try:
        # Counted at the claim: a run that then fails to start still uses one of the hour's. A
        # deploy check is counted in a file of its own, beside starts.json (#3414).
        starts = starter.starts_path
        if item["kind"] == dispatcher.DEPLOY_CHECK:
            starts = starts.with_name(dispatcher.DEPLOY_CHECK_STARTS_FILE)
        dispatcher.record_start(starts, now)
        step = "mint"
        stage = cfg.stages[item["kind"]]
        if decision.pool != config_module.CLAUDE_POOL:
            # agy runs none of the role's egress hooks, so its run can only read GitHub, and the
            # runner posts its comment (homelab#4814). The config refuses a stage with no token.
            assert stage.token is not None
            stage = dataclasses.replace(stage, token=config_module.TokenSpec(stage.token.repos, READ_ONLY))
        github_token = tokens.mint(stage, item, cfg, starter.mint)
        # A repo the run only reads, with a token of its own (homelab#4306).
        read_token = tokens.mint_read(stage, item, cfg, starter.mint)
        step = "decision"
        answered = await decisions(item) if decisions is not None and item["kind"] == "review" else None
        step = "operator-done"
        done = tuple(await dones(item)) if dones is not None and item["kind"] == dispatcher.DEPLOY_CHECK else ()
        step = "start"
        named = tuple((alongside or {}).get(item["id"], ()))
        past_setup = await starter.runner.start(
            Run(
                item, run_id, claim.token, seat, github_token, decision.cap_minutes, reading, named,
                decision=answered, read_token=read_token, gateway_token=claim.gateway_token,
                input_hash=decision.input_hash, operator_done=done, pool=decision.pool,
            )
        )
    except Exception as exc:  # noqa: BLE001 - every failure after the claim releases it
        said = _scrubbed(
            f"{type(exc).__name__}: {exc}",
            claim.token.reveal(),
            None if github_token is None else github_token.token.reveal(),
            None if read_token is None else read_token.token.reveal(),
            None if claim.gateway_token is None else claim.gateway_token.reveal(),
        )
        try:
            await board.release(item["id"], START_FAILED)
            released = "yes"
        except Exception as release_exc:  # noqa: BLE001 - the claim then runs out by itself
            released = "no"
            _line(event="error", error=json.dumps(f"release {run_id}: {str(release_exc)[:200]}"))
        _line(event="start", run=run_id, item=item["id"], outcome=f"{step}-failed", released=released)
        _line(event="error", error=json.dumps(f"start {run_id}: {said[:300]}"))
        count_start(failures, item["id"], failed=True, input_hash=decision.input_hash, now=now)
        return 1
    _line(event="start", run=run_id, item=item["id"], outcome="started", seat=seat.name)
    if past_setup:
        # Else the runner counts it, once a later tick sees how the setup ended (homelab#4683).
        count_start(failures, item["id"], failed=False, input_hash=decision.input_hash, now=now)
    return 0


async def _with_reading(gates: dispatcher.Gates, starter: Starter, now: datetime) -> dispatcher.Gates:
    """The gates with a reading of the usage windows taken in this tick. The tick's probe
    answers once (`usage.once`), so a run collected a moment ago and this start share the
    reading. No reading closes the gate."""
    assert starter.usage_path is not None
    if "usage-share" in gates.unreadable:
        # A health or a digest start, which the gate does not hold: no reading for its run.
        return gates
    try:
        usage.load(starter.usage_path)
    except usage.Unreadable:
        return dataclasses.replace(gates, unreadable=(*gates.unreadable, "usage-share"))
    reading = await asyncio.to_thread(starter.usage_probe, now)
    if reading is None:
        return dataclasses.replace(gates, usage=None, usage_unknown=True)
    try:
        usage.store(starter.usage_path, reading)
    except OSError as exc:
        # The reading is good for this tick's start; only the next tick's cache is lost. Not
        # caught, it ended the dispatch with no `event=dispatch` line and no merges (#3248).
        _line(event="error", error=json.dumps(f"dispatcher: usage.json not written: {str(exc)[:120]}"))
    return _with_own(dataclasses.replace(gates, usage=reading), starter, reading, now)


async def _with_pools(gates: dispatcher.Gates, starter: Starter, now: datetime) -> dispatcher.Gates:
    """The gates with a reading of the `agy` pools taken in this tick (homelab#4814), and stored.
    A pool the probe says nothing of keeps what the gates had of it."""
    assert starter.agy_probe is not None
    said = await asyncio.to_thread(starter.agy_probe, now)
    read = {pool: reading for pool, reading in said.items() if reading is not None}
    for pool, reading in read.items():
        try:
            usage.store(starter.starts_path.parent / usage.POOL_READING_FILES[pool], reading)
        except OSError as exc:
            # Still this tick's, as the Claude reading is.
            _line(event="error", error=json.dumps(f"dispatcher: {usage.POOL_READING_FILES[pool]} not written: {str(exc)[:120]}"))
    return dataclasses.replace(gates, pool_usage={**gates.pool_usage, **read})


async def _named_model(starter: Starter, item: dict, pool: str) -> str:
    """The model the start will have, for the `event=dispatch` line: `-` when it can't be said,
    which never stops the start."""
    assert starter.model_for is not None
    try:
        return await asyncio.to_thread(starter.model_for, item, pool) or "-"
    except Exception as exc:  # noqa: BLE001 - the line is a log, and the start works it out again
        _line(event="error", error=json.dumps(f"dispatcher: the model of {item['id']} not read: {type(exc).__name__}: {str(exc)[:120]}"))
        return "-"


def _with_own(gates: dispatcher.Gates, starter: Starter, reading: usage.Reading, now: datetime) -> dispatcher.Gates:
    """The gates with the factory's own ledger lowered to the reading, and stored, where it was
    above it: after a usage reset given before the window's end (homelab#4281). A ledger that
    can't be read is not written over and keeps `own-share` closed."""
    if "own-share" in gates.unreadable:
        return gates
    path = starter.starts_path.parent / usage.OWN_FILE
    try:
        before = usage.load_own(path)
    except usage.Unreadable:
        return dataclasses.replace(gates, unreadable=(*gates.unreadable, "own-share"))
    own = usage.capped(before, reading)
    if own != before:
        try:
            usage.store_own(path, own)
        except OSError as exc:
            # Still this tick's, as the reading is: the next one lowers the ledger again.
            _line(event="error", error=json.dumps(f"dispatcher: {usage.OWN_FILE} not written: {str(exc)[:120]}"))
    return dataclasses.replace(gates, own_points=own.at(now))


async def _shadow(
    cfg: config_module.Config,
    starter: Starter,
    gates: dispatcher.Gates,
    decision: dispatcher.Decision,
    paused: bool,
    now: datetime,
) -> int:
    """Step the shadow reviewers (shadow.py, #3410). Nothing starts under the pause, an infra
    window, low memory or a gate whose file can't be read; an arm on the Claude subscription
    only while the dispatcher had nothing to start and the usage windows are under the shares,
    read in this tick when the stored reading is too old."""
    assert starter.shadows is not None
    low_memory = gates.memory_available_mb is not None and gates.memory_available_mb < cfg.memory_floor_mb
    may_start = not (paused or gates.infra_window or low_memory or gates.unreadable)

    async def may_start_claude() -> bool:
        if decision.gate not in IDLE_GATES or gates.usage_backoff:
            return False
        read = gates
        if read.usage is None and starter.usage_path is not None:
            read = await _with_reading(gates, starter, now)
        under_ceiling = read.usage is not None and not read.usage.over(cfg.five_hour_share, cfg.seven_day_share)
        # A shadow run spends the factory's own share too (#3753).
        return under_ceiling and not read.unreadable and not dispatcher.own_over(read, cfg)

    return await starter.shadows.step(may_start=may_start, may_start_claude=may_start_claude, now=now)


def _count(value: object) -> bool:
    return type(value) is int and 0 <= value <= STATUS_MAX_COUNT


def seat_counts(data: object) -> dict[str, object]:
    """A seat's counts from `factory-run progress`'s JSON, as the board's `SeatStatus` takes
    them: `turns`, `tool_calls` (by tool name) and `last_event_age_seconds` when it says one.
    Anything else the answer holds is not sent. Raises TypeError for an answer that is not an
    object, ValueError for one outside the board's rules; the message names the field only,
    never a value from the run's stream."""
    if not isinstance(data, dict):
        raise TypeError("not a JSON object")
    turns = data.get("turns")
    if not _count(turns):
        raise ValueError("turns is not a count")
    tools = data.get("tool_calls", {})
    if (
        not isinstance(tools, dict)
        or len(tools) > STATUS_MAX_TOOLS
        or not all(isinstance(name, str) and STATUS_TOOL.fullmatch(name) and _count(n) for name, n in tools.items())
    ):
        raise ValueError("tool_calls is not counts by tool name")
    counts: dict[str, object] = {"turns": turns, "tool_calls": dict(tools)}
    age = data.get("last_event_age_seconds")
    if age is not None:
        # A NaN is neither above 0 nor below the bound.
        if isinstance(age, bool) or not isinstance(age, (int, float)) or not 0 <= age <= STATUS_MAX_EVENT_AGE:
            raise ValueError("last_event_age_seconds is not an age")
        counts["last_event_age_seconds"] = age
    return counts


async def _seats(cfg: config_module.Config, running: list[dict], progress: Callable[[str], bytes | None] | None) -> list[dict] | None:
    """One entry a seat whose run is going, from the board's running claims: the seat, the run
    and its counts from `progress`. Only a run of a stage this runner starts is asked (a
    `digest` claim has no run of the runner's); a seat is listed once. A call
    that fails, or answers outside the board's rules, drops that seat with one `event=error`
    line, and one that answers None drops it with none. None when there is no `progress` to
    ask: the status then lists no seats."""
    if progress is None:
        return None
    seats: list[dict] = []
    for claim in running:
        run_id = str(claim.get("run") or "").removeprefix("run:")
        seat = claim.get("seat")
        if not RUN_ID.fullmatch(run_id) or run_id.rsplit("-", 2)[0] not in cfg.stages:
            continue
        if not isinstance(seat, str) or len(seat) > config_module.SEAT_NAME_MAX or not config_module.SEAT_NAME.fullmatch(seat):
            continue
        if any(entry["seat"] == seat for entry in seats):
            continue
        if len(seats) >= STATUS_MAX_SEATS:
            break
        try:
            answer = await asyncio.to_thread(progress, run_id)
            if answer is None:
                continue
            counts = seat_counts(json.loads(answer))
        except Exception as exc:  # noqa: BLE001 - the seat is left out, and the pass goes on
            _line(event="error", error=json.dumps(f"status: progress {run_id}: {type(exc).__name__}: {str(exc)[:200]}"))
            continue
        seats.append({"seat": seat, "run": run_id, **counts})
    return seats


def tick_status(
    action: str, gate: str | None, item: dict | None, reading: usage.Reading | None, now: datetime, seats: list[dict] | None
) -> dict:
    """The tick's status on this pass, as factory-board's `TickStatus` takes it (homelab#4121):
    the pass's time, the usage reading the dispatcher used (each window in whole points, as
    the `event=dispatch` line has them, with its reset time), the decision as the line says it
    (`action` is its `does`, with the gate that held it and the item it names) and the seats.
    No reading is no `usage`; None for `seats` lists none."""
    decision: dict[str, object] = {"action": action}
    if gate is not None and STATUS_STATE.fullmatch(gate):
        decision["gate"] = gate
    item_id = None if item is None else item.get("id")
    if isinstance(item_id, str) and STATUS_ITEM.fullmatch(item_id):
        decision["item"] = item_id
    status: dict[str, object] = {"at": now.isoformat(), "decision": decision}
    if reading is not None:

        def window(share: float, resets: datetime | None) -> dict[str, object]:
            aware = resets is not None and resets.tzinfo is not None
            return {"points": round(share * 100), "resets_at": resets.isoformat() if aware else None}

        status["usage"] = {
            "w5": window(reading.five_hour, reading.five_hour_resets),
            "w7": window(reading.seven_day, reading.seven_day_resets),
        }
    if seats is not None:
        status["seats"] = seats
    return status


async def _report_status(board: DispatcherBoard, status: dict) -> None:
    """Send the pass's status. The status is a view, never something the tick waits on: a
    refused or failed call is one `event=error` line, and the pass's status is unchanged."""
    try:
        await board.report_status(status)
    except Exception as exc:  # noqa: BLE001 - the board's refusal is the message
        _line(event="error", error=json.dumps(f"status: report_status: {type(exc).__name__}: {str(exc)[:200]}"))


async def dispatch(
    cfg: config_module.Config,
    board: DispatcherBoard | None,
    hashes: dict[tuple[str, int], str],
    gates: dispatcher.Gates,
    *,
    reconciled: bool,
    now: datetime,
    starter: Starter | None = None,
    merges: Callable[[bool, dispatcher.LetThrough | None], Awaitable[int]] | None = None,
    alongside: dict[str, list[dict]] | None = None,
    decisions: Callable[[dict], Awaitable[dict | None]] | None = None,
    revised: dict[tuple[str, int], str] | None = None,
    dones: Callable[[dict], Awaitable[list[dict]]] | None = None,
) -> int:
    """The dispatcher's part of a tick: submit the results of the runs that ended, decide and
    log, and in `run` mode start the run. Then the merge script (`merges`, called with the
    pause this read showed and what it lets through), never after a failed pass.
    `alongside` is the pass's `pull_requests.alongside`, for a deploy check's start;
    `decisions` reads the answered decision a review's start follows (#3746), and `dones` when
    the operator's items a deploy check waited on were marked Done (homelab#4833); `revised` is
    each issue's hash before an assess run's own revision (`reconciler.revised_from`, #3843).
    Returns the exit status: 1 when the board could not be read, a start failed, a run could
    not be finished or a merge failed."""

    def unreconciled() -> int:
        # Nothing is decided on a queue the reconciler could not refresh in this tick.
        _line(event="dispatch", mode=cfg.dispatcher_mode, does="none", gate="reconciler-failed")
        return 0

    if starter is not None:
        # First, and whatever the board and the reconciler said: a live run's GitHub token
        # ends on the clock (homelab#3482). It logs each run's failure itself; anything else
        # (a record that can't be read) is said here and is never in the way of the pass.
        try:
            await starter.runner.renew_tokens(starter.mint, now)
        except Exception as exc:  # noqa: BLE001 - the pass goes on
            _line(event="error", error=json.dumps(f"token renewal: {type(exc).__name__}: {str(exc)[:200]}"))
    # After a failed pass the board is opened only for a run that may have ended.
    if board is None or (not reconciled and (starter is None or not starter.runner.has_runs())):
        return unreconciled()
    run_mode = cfg.dispatcher_mode == config_module.RUN_MODE
    try:
        # Its own connection, opened here: a refused dispatcher token must not stop the reconciler.
        async with board:
            # Before the decision, so a seat a finished run held is free in this tick, and
            # whatever the reconciler did: a run's result does not wait for GitHub's reads.
            finished = 0 if starter is None else await starter.runner.finish(board)
            if starter is not None and not gates.usage_backoff:
                # A run collected just now may have ended on the usage limit: the gate was read
                # before it was, at the tick's start, and would start the next run on the same
                # limit. A flag that is there and can't be read closes the gate, as at the start.
                try:
                    if dispatcher.backing_off(starter.starts_path.parent / dispatcher.USAGE_LIMIT_FLAG, now, cfg.usage_backoff):
                        gates = dataclasses.replace(gates, usage_backoff=True)
                except dispatcher.Unreadable:
                    gates = dataclasses.replace(gates, unreadable=(*gates.unreadable, "usage-backoff"))
            if starter is not None and dispatcher.lists_agy(cfg):
                # And one in an `agy` pool on that pool's limit (homelab#4814).
                gates = dataclasses.replace(gates, pools_backing_off=frozenset(usage.backing_off(starter.starts_path.parent, now)))
            if starter is not None and "own-share" not in gates.unreadable:
                # The runs collected just now added their points to the factory's own ledger
                # (#3753) after the gates were read: read it again, as the back-off.
                try:
                    own = dispatcher.own_points(starter.starts_path.parent / usage.OWN_FILE, now)
                    gates = dataclasses.replace(gates, own_points=own)
                except dispatcher.Unreadable:
                    gates = dataclasses.replace(gates, unreadable=(*gates.unreadable, "own-share"))
            if starter is not None:
                # A run collected just now may have failed in its setup, which counts in its item's
                # start back-off (homelab#4683), and the item is in the queue again: read it again too.
                failures = starter.starts_path.with_name(dispatcher.START_FAILURES_FILE)
                gates = dataclasses.replace(gates, start_backoff=dispatcher.start_backoff(failures, now))
            if not reconciled:
                status = unreconciled() | finished
                await _report_status(board, tick_status("none", "reconciler-failed", None, gates.usage, now, None))
                return status
            listing = await board.list_claimable()
            # No `running` is a board from before seats: which seats are taken is unknown,
            # so nothing is decided. No `paused` is a board from before the flag: not paused.
            if "running" not in listing:
                raise RuntimeError("list_claimable sent no running claims (a board from before seats)")
            paused = bool(listing.get("paused"))
            # What an incident's pause lets through (homelab#4654), None under any other.
            through = dispatcher.let_through(listing)
            running = listing["running"]
            if starter is not None:
                # A claim whose run never started (a tick killed between the claim and the
                # start, #3424) is given back here, so its seat is free for this decision.
                running = await starter.runner.release_lost(board, running, now)

            def decided(gates: dispatcher.Gates) -> dispatcher.Decision:
                return dispatcher.decide(
                    listing["items"], listing["last_claims"], running, hashes, gates, cfg, paused=paused, through=through, revised=revised, now=now
                )

            decision = decided(gates)
            if run_mode and starter is not None and starter.agy_probe is not None and dispatcher.pools_to_read(decision, gates, cfg):
                # A review that an `agy` pool might take, and nothing fresh is known of it
                # (homelab#4814): the tick's one reading of both, and the decision again.
                gates = await _with_pools(gates, starter, now)
                decision = decided(gates)
            if run_mode and starter is not None and starter.usage_path is not None:
                # A start in an `agy` pool spends nothing of the windows read here.
                if decision.does == "start" and decision.pool == config_module.CLAUDE_POOL:
                    # A real start: the tick's own reading of the windows, and the decision again.
                    gates = await _with_reading(gates, starter, now)
                    decision = decided(gates)
                elif decision.gate == "own-share" and gates.usage is None and "own-share" not in gates.unreadable:
                    # Held by the ledger, which only a reading can lower after an early usage
                    # reset (homelab#4281): one is taken once the stored one is too old, as for
                    # a closed `usage-share`. No answer changes nothing.
                    read = await _with_reading(gates, starter, now)
                    if read.usage is not None:
                        gates = read
                        decision = decided(gates)
            said = dispatcher.fields(decision, dry_run=not run_mode)
            if decision.gate == "usage-share":
                said |= usage.points(gates.usage) or {"usage": "unknown"}
            elif decision.gate == "own-share":
                # The factory's own points in each window (#3753).
                said |= {"own_w5": str(gates.own_points[0]), "own_w7": str(gates.own_points[1])}
            elif decision.urgent_share:
                # An urgent start past five_hour_share (#3453): the points it passed at.
                said |= usage.points(gates.usage)
            if run_mode and decision.does == "start" and decision.item is not None and starter is not None and starter.model_for is not None:
                said["model"] = await _named_model(starter, decision.item, decision.pool)
            _line(event="dispatch", mode=cfg.dispatcher_mode, **said)
            status = finished
            if run_mode and decision.does == "start":
                # The Claude windows before the start, for a run that spends them.
                reading = gates.usage if decision.pool == config_module.CLAUDE_POOL else None
                status |= await _start(cfg, board, decision, starter, now, reading, alongside, decisions, dones)
            # The board's view of this pass for the overview page (homelab#4121), after the
            # start so it never holds one up. Neither a seat's call nor the report changes
            # `status`: the status is a view, never something the tick waits on.
            seats = await _seats(cfg, running, None if starter is None else starter.progress)
            gate = None if decision.does == "start" else decision.gate
            await _report_status(board, tick_status(str(said["does"]), gate, decision.item, gates.usage, now, seats))
            if run_mode and starter is not None and starter.shadows is not None:
                try:
                    status |= await _shadow(cfg, starter, gates, decision, paused, now)
                except Exception as exc:  # noqa: BLE001 - a shadow is never in the way of the merges
                    _line(event="error", error=json.dumps(f"shadow: {type(exc).__name__}: {str(exc)[:200]}"))
                    status = 1
            if merges is not None:
                status |= await merges(paused, through)
            return status
    except Exception as exc:  # noqa: BLE001 - the board's refusal is the message
        _line(event="error", error=json.dumps(f"dispatcher: {str(exc)[:200]}"))
        return 1


async def _let_through(board: DispatcherBoard | None) -> dispatcher.LetThrough | None:
    """What an incident's pause lets through, read before the PR side decides, which needs it
    for the merge lane (homelab#4654). `list_claimable` is the dispatcher's tool, so its
    connection is opened for this read alone. A read that fails is one line and lets nothing
    through, so the lanes are as without a pause; `dispatch` reads again."""
    if board is None:
        return None
    try:
        async with board:
            return dispatcher.let_through(await board.list_claimable())
    except Exception as exc:  # noqa: BLE001 - the dispatcher's token must not stop the reconciler
        _line(event="error", error=json.dumps(f"the pause was not read: {type(exc).__name__}: {str(exc)[:200]}"))
        return None


async def _merge(
    cfg: config_module.Config,
    github: GitHub,
    board: Board,
    items: list[dict],
    owners: dict[str, str],
    actions: list[Action],
    seen_path: Path,
    *,
    only: frozenset[tuple[str, int]] | None,
) -> int:
    """The merge script's part of a tick, after the dispatcher's read of the pause. `only`:
    the PRs that pause lets merge, none of them for one that is no incident's; None when
    nothing is paused. Returns the exit status: 1 when a read, a merge or the item for a
    refusal failed."""
    closing = {action.item_id for action in actions if action.kind in ("supersede", "done")}
    if only is not None:
        waiting = len(merge_module.candidates(items, closing)) - len(merge_module.candidates(items, closing, only))
        if waiting and cfg.merge_mode != "off":
            _line(event="merge", mode=cfg.merge_mode, does="none", gate="paused", items=waiting)
        if not only:
            return 0
    try:
        verified = attestations.attested(seen_path.with_name(attestations.STATE_FILE))
        outcomes, errors = await merge_module.step(cfg, github, board, items, owners, closing, verified, only=only)
    except Exception as exc:  # noqa: BLE001 - one line in the journal, and the tick goes on
        outcomes, errors = [], [f"merge: {type(exc).__name__}: {str(exc)[:200]}"]
    new = {outcome.key for outcome in _new_actions(outcomes, seen_path)}
    for outcome in outcomes:
        if outcome.does in ("skip", "would-merge") and outcome.key not in new:
            continue
        said = {"why": json.dumps(outcome.why)} if outcome.does in ("refused", "error") else {"why": outcome.why} if outcome.why else {}
        _line(event="merge", mode=cfg.merge_mode, does=outcome.does, pr=f"{outcome.repo}#{outcome.number}", head=outcome.head[:12], **said)
    for error in errors:
        _line(event="error", error=json.dumps(error))
    return 1 if errors else 0


# Where the board's refusal of an issue report points: an entry's index and its field.
REFUSED_ENTRY = re.compile(r"\bissues\.(\d+)\.([a-z_]+)")


async def _report_issues(
    cfg: config_module.Config,
    board: Board,
    issues: list[Issue],
    prs: list[PullRequest],
    branches: dict[str, tuple[Branch, ...] | None],
    items: list[dict],
    operator_items: list[dict],
    now: datetime,
) -> None:
    """Send the board every open issue of the repos whose issues are read, with its state, from
    what this pass read (homelab#4338). Like the tick's status it is a view: a refused or failed
    call is one `event=error` line, and nothing else of the pass changes. The line has the first
    line of the board's message, and each entry it refuses by the issue's number and the field:
    the lines after the first quote the value, which may be an issue's title."""
    repos = [repo.name for repo in cfg.repos if repo.issues]
    entries: list[dict] = []
    try:
        for repo in repos:
            states = issue_state.compute(repo, issues, prs, branches, items, operator_items, now, cfg.parked_label)
            entries += issue_state.report(issues, states, repo, repos)
        await board.report_issues(repos, entries)
    except Exception as exc:  # noqa: BLE001 - the board's refusal is the message
        first = (str(exc).splitlines() or [""])[0]
        at = [f"#{entries[int(index)]['number']} {field}" for index, field in REFUSED_ENTRY.findall(str(exc)) if int(index) < len(entries)]
        said = f"issues: report_issues: {type(exc).__name__}: {first[:200]}"
        _line(event="error", error=json.dumps(f"{said} ({', '.join(at[:5])})" if at else said))


async def _lift_incident_pause(board: Board) -> None:
    """Ask the board to lift an incident's pause (homelab#4673). The board judges the checks and
    lifts no pause of the operator's or the reconciler's; the reconciler only logs the answer: one
    line for each incident that waits, with its failing checks, or one for the pause that was
    lifted. A failed or refused call is one `event=error` line and the pause stays: it is no error
    of the pass, which would stop the dispatch and the merges the fix needs."""
    try:
        answer = await board.lift_incident_pause()
        status = answer["status"]
        if status == "waiting":
            # An incident whose own checks all hold may wait for another one in the pause.
            waiting = [(entry["incident"], ",".join(entry["failing"]) or "none") for entry in answer["incidents"]]
            for incident, failing in waiting:
                _line(event="incident-pause", does="waiting", incident=incident, failing=failing)
        elif status == "lifted":
            _line(event="incident-pause", does="lifted", incidents=",".join(entry["incident"] for entry in answer["was"]["incidents"]))
        elif status not in ("not-paused", "not-an-incidents"):
            raise RuntimeError(f"answered {status!r}")
    except Exception as exc:  # noqa: BLE001 - the board's refusal is the message
        first = (str(exc).splitlines() or [""])[0]
        _line(event="error", error=json.dumps(f"incident-pause: lift_incident_pause: {type(exc).__name__}: {first[:200]}"))


def _awaiting_approval(items: list[dict]) -> dict[str, tuple[int, ...]]:
    """The PRs with an open pr-approve item, by repo, in number order."""
    found: dict[str, set[int]] = {}
    for item in items:
        fields = item.get("fields") or {}
        if item.get("kind") == "pr-approve" and item.get("open") and isinstance(fields.get("number"), int):
            found.setdefault(fields.get("repo"), set()).add(fields["number"])
    return {repo: tuple(sorted(numbers)) for repo, numbers in found.items()}


async def tick(
    cfg: config_module.Config,
    github: GitHub,
    board: Board,
    now: datetime,
    seen_path: Path,
    *,
    dispatcher_board: DispatcherBoard | None = None,
    gates: dispatcher.Gates | None = None,
    starter: Starter | None = None,
    checkout: Path = selfstop.CHECKOUT,
) -> int:
    """One pass. Returns the exit status: 1 when a read or a write failed. `checkout` is the
    homelab checkout whose Argo CD manifests say where a merged path deploys (the self-stop)."""
    started = time.monotonic()
    actions, sources, issues, prs, owners = [], [], [], [], {}
    # The board first: a PR with an open pr-approve item has its reviews probed between full
    # reads, so the operator's approval is seen within a tick (#3425).
    items = await board.list_pipeline_items((now - cfg.item_lookback).isoformat())
    awaiting = _awaiting_approval(items)
    # Every repo is read before anything is decided: a failed read fails the pass whole.
    # The repos are read side by side, one thread each: a read is a row of `gh` calls, and
    # eight repos read in turn took 55 s of the 60-second tick on a cold cache.
    reads = await asyncio.gather(
        *(
            asyncio.to_thread(
                github.read,
                repo,
                now=now,
                lookback=cfg.closed_lookback,
                full_read=cfg.full_read,
                issue_repo=cfg.issue_repo,
                awaiting_approval=awaiting.get(repo.name, ()),
                reviewed_heads=verdicts.review_heads(items, repo.name),
            )
            for repo in cfg.repos
        )
    )
    # A branch in any repo may claim an issue of the issue repo (homelab#4338). Which are open
    # is known only now, so the other repos' branches named for one are asked about here.
    numbers = {issue.number for read in reads for issue in read.issues if issue.repo == cfg.issue_repo and issue.is_open}

    async def settled(repo: config_module.Repo, read: Read) -> Read:
        return read if repo.issues else await asyncio.to_thread(github.settle_branches, repo.name, read, numbers)

    reads = await asyncio.gather(*(settled(repo, read) for repo, read in zip(cfg.repos, reads, strict=True)))
    branches = {repo.name: read.branches for repo, read in zip(cfg.repos, reads, strict=True)}
    cut = set()
    for repo, read in zip(cfg.repos, reads, strict=True):
        for note in read.notes:
            _line(event="note", repo=repo.name, note=json.dumps(note))
        if CLOSED_CUT in read.notes:
            cut.add(repo.name)
        sources.append(read.source)
        issues += read.issues
        prs += read.prs
        owners[repo.name] = read.codeowners
    # The provenance of our images a digest PR pins (homelab#3152), before any rule reads the
    # PRs. `gh` calls, so off the event loop; bounded, and none while no image needs one.
    prs, checked, attestation_errors = await asyncio.to_thread(
        attestations.read, prs, cfg, seen_path.with_name(attestations.STATE_FILE), now
    )
    for said in checked:
        _line(event="attestation", **said)
    assessments = []
    for repo in cfg.repos:
        if repo.issues:
            assessments += await board.list_assessments(repo.name)
    # The operator's open items, every pass: the issue side skips the issues the operator
    # holds (#3499); the PR side looks there for the decision a deploy check waits on (#3413),
    # and an urgent one on an issue makes the items of a PR that references it urgent (#3460);
    # the orphaned sweep reads them too.
    operator_items = await board.list_operator_items()
    held = frozenset(dependencies.holds(issues, cfg.trusted_authors))
    # The open bumps whose fix's issue is open get no new review or block decision (#3458).
    fixing = frozenset(dependencies.fixing(issues, cfg.trusted_authors))
    # The failed heads run again in this pass (#3416), decided first: the factory's own PR
    # gets no failed-check continuation while its head is run again.
    reruns_path = seen_path.with_name(pull_requests.RERUNS_FILE)
    asked = pull_requests.asked_heads(reruns_path)
    reruns = pull_requests.reruns(prs, cfg, asked)
    rerunning = frozenset(action.head for action in reruns if action.head)
    # The decisions of escalate blocks that left the operator's open items, read one by one:
    # an answered one has its head reviewed again (#3746). A failed read fails the pass, after
    # the writes, as a failed write does.
    answered, read_errors = await pull_requests.read_decisions(board, pull_requests.decisions_to_read(prs, items, operator_items, cfg))
    # The base SHA each dependency PR was last asked to rebase at (#3539).
    rebases_path = seen_path.with_name(pull_requests.REBASES_FILE)
    rebased = pull_requests.asked_rebases(rebases_path)
    # The satellite chain's link (#3978): the digest PRs that carry each chained merge whose
    # deploy check waits, and its build while none does. `gh` and registry calls, so off the
    # event loop; nothing is asked while no merge waits. A read without an answer counts for
    # nothing in this pass; a state file that can't be written fails it.
    chained = chain.waiting(prs, items, cfg)
    links = await asyncio.to_thread(chain.read, prs, items, cfg, github, seen_path.with_name(chain.CHAIN_FILE)) if chained else chain.Links()
    read_errors += links.errors + attestation_errors
    # Under an incident's pause the bumps it stops hold no merge lane against a digest PR that
    # carries the fix (homelab#4654). Asked only while a digest PR carries a merge at all.
    through = await _let_through(dispatcher_board) if links.carriers and cfg.dispatcher_mode != "off" else None
    actions += pull_requests.decide(
        prs, items, owners, cfg, now=now, held=held, operator_items=operator_items, rerunning=rerunning, answered=answered,
        fixing=fixing, rebased=rebased, links=links, incident=None if through is None else links.with_carriers(through.prs),
    )
    # The open PRs nothing moves (homelab#3662), once the PR side has decided. The issue side
    # comes after it, since such a PR holds no issue; its writes still go first.
    orphans = (
        orphan_prs.find(prs, items, operator_items, [*actions, *reruns], owners, cfg, now, held=held, fixing=fixing)
        if cfg.orphan_sweep else []
    )
    actions += orphan_prs.decide(orphans, items, cfg)
    stuck = orphan_prs.stuck(orphans, items, cfg) if cfg.orphan_sweep else frozenset()
    pr_side = actions
    actions = decide(issues, items, assessments, cfg, now, cut=cut, prs=prs, operator_items=operator_items, stuck=stuck)
    # A dated assess item's wait on an issue's close, a PR's merge (homelab#4176) or a parent's
    # chunk (homelab#4675): a fact the read does not hold is asked for on its own, off the event
    # loop; one GitHub does not answer wakes nothing, and the item's date stays the fallback.
    unread = wait_facts_to_read(issues, prs, items, actions, cfg)
    facts = await asyncio.to_thread(read_wait_facts, github, unread) if unread else {}
    actions += decide_waits(issues, prs, items, actions, cfg, facts)
    actions += pr_side
    actions += pull_requests.hold_nudges(issues, items, cfg, now)
    if cfg.orphan_sweep:
        actions += decide_orphans(issues, prs, items, assessments, operator_items, actions, cfg, chained=chained, stuck=stuck)
    # The day's health and digest items, by the clock (homelab#3975).
    actions += decide_daily(items, cfg, now)
    # A success with no record in this read has its review looked for further back on the board
    # before it trips (homelab#4634); a failed older read trips, and fails the pass.
    tripped, trip_errors = await verdicts.tripwire(prs, items, cfg, board, github, now)
    actions += tripped
    read_errors += trip_errors
    # A page soon after a factory merge in its namespace gets the merge as a lead (#3475,
    # #3697), and so does one soon after the operator's apply (homelab#4571). The manifests are
    # read only once the board lists a page: until then no route is needed. A PR applied after
    # it left the read's window is asked for on its own, off the event loop; one GitHub does
    # not answer for is no lead in this pass, and the next asks again.
    if selfstop.pages(items):
        late = selfstop.to_read(prs, items, cfg)
        applied = await asyncio.to_thread(closes_on.read, github, late, cfg.issue_repo) if late else []
        actions += selfstop.decide([*prs, *applied], items, selfstop.routes(checkout), cfg)
    # After the PR side: a review item it supersedes on a head that stays is a review cancelled.
    actions += verdicts.decide(prs, items, cfg, actions)
    # After the orphaned sweep, which a re-run must not stand in for: it is no item.
    actions += reruns
    # The operator's items whose declared fact holds (homelab#4104). A PR merged before the
    # read's window is asked for on its own, off the event loop.
    older = closes_on.to_read(prs, operator_items, cfg)
    found = await asyncio.to_thread(closes_on.read, github, older, cfg.issue_repo) if older else []
    closes, mismatches = closes_on.decide([*prs, *found], operator_items, cfg)
    # Those that close on a comment on their ticket (homelab#4506), each ticket read on its own.
    talked = closes_on.tickets_to_read(operator_items)
    comments = await asyncio.to_thread(closes_on.read_comments, github, talked) if talked else {}
    closes += closes_on.decide_comments(comments, operator_items, cfg)
    actions += closes
    # Every action is carried out: each decision is an item under its key (homelab#4095).
    writes = actions
    taken: list[Action] = []
    written, errors = await apply(writes, board, write=cfg.mode == "write", taken=taken)
    errors = read_errors + errors
    # What closed on its fact and what does not match, for a reader without a board token
    # (homelab#4586). A view, as the board's status is: a report that can't be written is one
    # line, and the pass goes on. A github-only pass reads no items, so it has none to report.
    if cfg.mode != "github-only":
        try:
            closed_on_fact = [action for action in closes if action in taken]
            closes_on.write_report(seen_path.with_name(closes_on.REPORT_FILE), operator_items, closed_on_fact, mismatches, now)
        except OSError as exc:
            _line(event="error", error=json.dumps(f"closes-on: {closes_on.REPORT_FILE} not written: {str(exc)[:120]}"))
    # The caps on `work` tickets, from the runner's state on pilot. Items this pass closed
    # already are not closed again.
    closed = {action.item_id for action in writes if action.item_id}
    ticket_dir = seen_path.parent / tickets.DIR
    caps = ticket_caps.decide(tickets.every(ticket_dir), [item for item in items if item.get("id") not in closed], cfg.ticket_points)
    capped, cap_errors = await ticket_caps.apply(caps, board, ticket_dir, _line, write=cfg.mode == "write")
    written += capped
    errors += cap_errors
    # The verdicts, the review requests and the bots' rebases go to GitHub, not to the board:
    # `gh` calls, so off the event loop.
    statuses, status_errors = await asyncio.to_thread(verdicts.apply, writes, github, write=cfg.mode == "write")
    requested, request_errors = await asyncio.to_thread(
        pull_requests.request_reviews, writes, github, cfg.operator, write=cfg.mode == "write"
    )
    open_prs = {(pr.repo, pr.number) for pr in prs if pr.state == "open"}
    rebases, rebase_errors = await asyncio.to_thread(
        pull_requests.ask_rebases, writes, github, rebases_path, open_prs, write=cfg.mode == "write"
    )
    written += statuses + requested + rebases
    errors += status_errors + request_errors + rebase_errors
    # The re-runs (#3416): the heads are recorded first, so a head is asked about once,
    # whatever GitHub answers. A record that can't be written fails the pass and runs nothing.
    rerun_done: list[pull_requests.Rerun] = []
    if cfg.mode == "write" and reruns:
        try:
            pull_requests.record_asked(reruns_path, asked, reruns, prs)
        except OSError as exc:
            errors.append(f"reruns: {pull_requests.RERUNS_FILE} not written: {str(exc)[:120]}")
        else:
            rerun_done, rerun_errors = await asyncio.to_thread(pull_requests.rerun, writes, github, write=True)
            errors += rerun_errors
    for done in rerun_done:
        # One line a run, so a flaky job can be counted by workflow (#3098).
        said = {"run": done.run_id, "workflow": json.dumps(done.workflow)} if done.run_id is not None else {"run": "none"}
        if done.moved_to is not None:
            # A push moved the head since the read: its runs were left alone (homelab#4410).
            said["moved_to"] = done.moved_to[:12]
        _line(event="rerun", pr=f"{done.repo}#{done.number}", head=done.head[:12], **said)
    for action in _new_actions(actions, seen_path):
        does = "write" if cfg.mode == "write" else "would-write"
        # The day's items are about no issue and no PR: their key names the day.
        about = {"key": action.item_key} if action.subject == "day" else {action.subject: f"{action.repo}#{action.number}"}
        if action.head:
            about["head"] = action.head[:12]
        _line(event="action", does=does, kind=action.kind, **about, why=",".join(action.why))
    for action in _new_actions(mismatches, seen_path.with_name("logged-mismatches.json")):
        item_id, cause, guard = action.why
        _line(event="note", item=item_id, pr=f"{action.repo}#{action.number}", note="closes-on-mismatch", cause=cause, guard=guard)
    for error in errors:
        _line(event="error", error=json.dumps(error))
    # After the writes, so it never holds one up, and whatever `errors` has: every read the
    # states rest on succeeded, or the pass would have ended there.
    if cfg.mode == "write":
        await _report_issues(cfg, board, issues, prs, branches, items, operator_items, now)
    # The heartbeat says "a pass finished without an error": the board exports its time, and
    # the ReconcilerStale alert reads it. Only a pass that may write records one.
    beat = "no"
    if cfg.mode == "write" and not errors:
        try:
            await board.heartbeat()
            beat = "yes"
        except Exception as exc:  # noqa: BLE001 - the board's refusal is the message
            errors.append(f"heartbeat: {str(exc)[:200]}")
            _line(event="error", error=json.dumps(errors[-1]))
    # After every other write of the pass, so a pause the tripwire set in it has taken over an
    # incident's before the lift is asked. Whatever `errors` has: a pass with errors starts and
    # merges nothing, and the next one sets a pause that failed here before it asks again.
    if cfg.mode == "write":
        await _lift_incident_pause(board)
    _line(
        event="tick",
        sha=os.environ.get("FACTORY_SHA", "unknown"),
        mode=cfg.mode,
        issues=len(issues),
        prs=len(prs),
        read=",".join(sources),
        rest_calls=github.rest_calls,
        rest_unchanged=github.rest_unchanged,
        graphql_calls=github.graphql_calls,
        graphql_cost=github.graphql_cost,
        actions=len(actions),
        written=written,
        errors=len(errors),
        heartbeat=beat,
        reruns=sum(done.run_id is not None for done in rerun_done),
        secs=f"{time.monotonic() - started:.1f}",
    )
    status = 1 if errors else 0
    if cfg.dispatcher_mode != "off":
        hashes = {(issue.repo, issue.number): issue_hash(issue, cfg.parked_label) for issue in issues}
        revised = {
            (issue.repo, issue.number): before
            for issue in issues
            if (before := revised_from(issue, cfg.parked_label)) is not None
        }

        async def merges(paused: bool, through: dispatcher.LetThrough | None) -> int:
            only = None if not paused else frozenset() if through is None else links.with_carriers(through.prs)
            return await _merge(cfg, github, board, items, owners, actions, seen_path.with_name("logged-merges.json"), only=only)

        async def decisions(item: dict) -> dict | None:
            # With the reconciler's board, which the dispatcher's token does not stand in for:
            # the same read as the pass's `read_decisions` (#3746).
            return await pull_requests.answered_decision(board, items, item)

        async def dones(item: dict) -> list[dict]:
            return await pull_requests.operator_dones(board, items, item)

        status |= await dispatch(
            cfg,
            dispatcher_board,
            hashes,
            gates or dispatcher.Gates(),
            reconciled=not errors,
            now=now,
            starter=starter,
            merges=merges,
            alongside=pull_requests.alongside(prs, items, cfg),
            decisions=decisions,
            revised=revised,
            dones=dones,
        )
    return status


def _kit_issues(cfg: config_module.Config, item: dict) -> dict[str, bytes] | None:
    """A review run reads the issues its PR references, and so does a work run on a
    continuation item. A work run on an issue's item reads that issue, with its comments. A
    sub-issue's parent is there too, whichever way the sub-issue came (homelab#4829).
    The run's token is for the repository it changes, which is often not the issues'."""
    fields = item["fields"]
    if item.get("kind") == "work" and fields.get("issue"):
        issue = fields["issue"]
        return kit_issue_files(issue["repo"], [issue["number"]], cfg.trusted_authors)
    if item.get("kind") not in ("review", "work"):
        return None
    return issue_files(fields["repo"], fields["number"], cfg.issue_repo, cfg.trusted_authors)


async def _main(args: argparse.Namespace) -> int:
    cfg = config_module.load(args.config)
    if args.mode:
        cfg = dataclasses.replace(cfg, mode=args.mode)
    if args.dispatcher:
        cfg = dataclasses.replace(cfg, dispatcher_mode=args.dispatcher)
    github = GitHub(_state_dir() / "github-cache.json")
    if cfg.mode == "github-only":
        board = NoBoard()
    else:
        board = McpBoard(cfg.board_url, TokenCache(cfg.reconciler_token, _runtime_dir() / "reconciler-token"))
    now = datetime.now(UTC)
    seen_path = _state_dir() / "logged-actions.json"
    if cfg.dispatcher_mode == "off":
        async with board:
            return await tick(cfg, github, board, now, seen_path)
    # The dispatcher has its own token: the board refuses it the reconciler's tools.
    queue = McpDispatcherBoard(cfg.board_url, TokenCache(cfg.dispatcher_token, _runtime_dir() / "dispatcher-token"))
    gates = dispatcher.read_gates(cfg, _state_dir(), _runtime_dir().parent, now)
    # A Starter in every mode but `off`: a dry run starts nothing, and still submits a run
    # started before the mode was changed.
    # One probe a tick at most, shared by the runs it collects and the start it makes.
    probe = usage.once(usage.probe, _line)
    definition = args.config.resolve().parent
    shadows = ShadowRunner(
        cfg,
        state_dir=_state_dir(),
        runtime_dir=_runtime_dir(),
        definition_dir=definition,
        sudo=sudo_wrapper,
        show=show_unit,
        issue_files=lambda item: _kit_issues(cfg, item),
        mint=tokens.gh_app_token,
        critical_namespaces=lambda: runner.critical_namespaces(),
        sha=os.environ.get("FACTORY_SHA", "unknown"),
        # Read in `dispatch`, while `queue` is open: a shadow starts in the same connection.
        result_schemas=queue.result_schemas,
    )
    runner = SystemdRunner(
        cfg,
        state_dir=_state_dir(),
        runtime_dir=_runtime_dir(),
        definition_dir=definition,
        open_board=lambda token: McpRunBoard(cfg.board_url, token),
        sha=os.environ.get("FACTORY_SHA", "unknown"),
        issue_files=lambda item: _kit_issues(cfg, item),
        issue_closed=issue_closed,
        pr_branch=pr_branch,
        # Asked once a tick for a PR: the dispatch line's model and the start both need them.
        pr_author=functools.cache(pr_author),
        pr_lines=functools.cache(pr_lines),
        pr_merge=pr_merge,
        post_comment=post_comment,
        usage_probe=probe,
        on_review=shadows.queue,
        # The stage's result schema for a run's kit (homelab#4166), with the dispatcher's
        # token: `_start` calls the runner while `queue` is open, after the claim, so a board
        # that refuses releases the claim as `start-failed`.
        result_schemas=queue.result_schemas,
        # The other pages for an incident run's kit (homelab#4070), over the same connection.
        pipeline_items=queue.list_pipeline_items,
        # In every tick, whatever the stages say now: a run there is finished after its stage moved
        # back to pilot too. It reads nothing until such a run starts or has a record.
        pods=SilhouettePods(),
    )
    starter = Starter(
        runner,
        _state_dir() / dispatcher.STARTS_FILE,
        usage_path=_state_dir() / usage.READING_FILE,
        usage_probe=probe,
        shadows=shadows if shadows.arms else None,
        progress=lambda run_id: None if runner.is_on_silhouette(run_id) else sudo_wrapper(["progress", run_id], None),
        agy_probe=usage.once_agy(usage.probe_agy, _line),
        model_for=runner.model_for,
    )
    async with board:
        return await tick(cfg, github, board, now, seen_path, dispatcher_board=queue, gates=gates, starter=starter)


async def _wanted(args: argparse.Namespace, board: Board | None = None, now: datetime | None = None) -> int:
    """The `wanted` report: the run lines since `--days` ago, from the journal or from
    `--journal` (`-` for stdin), and the `why` of each from the board's items, read with the
    reconciler's token; then what the tool gateway refused the runs and what it granted them,
    from the same items; then the friction section, its `where` and `why` from them too. A
    board that does not answer leaves the counts without a `where` or a `why`, and the
    refusals and the grants unread."""
    now = now or datetime.now(UTC)
    since = now - timedelta(days=args.days)
    if args.journal is None:
        lines = await asyncio.to_thread(wanted_report.journal, since)
    elif str(args.journal) == "-":
        lines = sys.stdin.read().splitlines()
    else:
        lines = args.journal.read_text().splitlines()
    items = None
    if not args.no_board:
        if board is None:
            cfg = config_module.load(args.config)
            board = McpBoard(cfg.board_url, TokenCache(cfg.reconciler_token, _runtime_dir() / "reconciler-token"))
        try:
            async with board:
                items = await board.list_pipeline_items(since.isoformat())
        except Exception as exc:  # noqa: BLE001 - the counts are still worth printing
            print(f"board: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr, flush=True)
    found = wanted_report.runs(lines)
    lines = wanted_report.report(found, items, since)
    lines += wanted_report.refusals_report(items, since) + wanted_report.grants_report(items, since, now)
    for line in lines + wanted_report.friction_report(found, items, since):
        print(line, flush=True)
    return 0


async def _invariants(
    args: argparse.Namespace, board: invariants.Items | None = None, github: invariants.Merged | None = None, now: datetime | None = None
) -> int:
    """The `invariants` check over the `--hours` before now: the board's pipeline items with
    the reconciler's token, each repo's merged PRs through pilot's `gh`, the three rules, the
    lines, and the JSON report at `--report` (the state directory's `invariants.json`).
    Returns the report's exit code (invariants.py)."""
    cfg = config_module.load(args.config)
    until = now or datetime.now(UTC)
    since = until - timedelta(hours=args.hours)
    if github is None:
        # No cache file: `GitHub.merged` reads none and keeps nothing.
        github = GitHub(Path(os.devnull))
    if board is None:
        board = McpBoard(cfg.board_url, TokenCache(cfg.reconciler_token, _runtime_dir() / "reconciler-token"))
    try:
        async with board:
            verified = attestations.attested(_state_dir() / attestations.STATE_FILE)
            trail = await invariants.read(cfg, github, board, since, until, verified)
    except Exception as exc:  # noqa: BLE001 - a board that refuses the connection is unread
        trail = invariants.Trail(unread=(f"board: {type(exc).__name__}: {str(exc)[:200]}",))
    report = invariants.check(trail, cfg, since, until)
    for line in report.lines():
        print(line, flush=True)
    path = args.report or _state_dir() / "invariants.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report.as_json(), indent=1) + "\n")
    return report.exit_code


async def _done_scan(
    args: argparse.Namespace,
    board: McpBoard | None = None,
    read: done_scan.ReadIssue | None = None,
    ask: done_scan.Judge = done_scan.judge,
    now: datetime | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """The `done-scan`: the operator's open items with the reconciler's token, each one's issue
    through pilot's `gh`, the model through the root wrapper, and the JSON report at `--report`
    (done_scan.py). A board or a GitHub that can't be read raises before the report is written."""
    began = clock()
    cfg = config_module.load(args.config)
    if board is None:
        board = McpBoard(cfg.board_url, TokenCache(cfg.reconciler_token, _runtime_dir() / "reconciler-token"))
    # One read. The connection is closed before the judging, which can take minutes.
    async with board:
        items = await board.list_operator_items()
    read = read or functools.partial(issue_text, trusted=cfg.trusted_authors)
    # Not off the event loop: nothing else runs on it.
    report = done_scan.scan(
        items, read, ask, _state_dir() / done_scan.VERDICTS_DIR, now or datetime.now(UTC), lambda: clock() - began, _line
    )
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report.as_json(), indent=1) + "\n")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m factory.orchestrator")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("tick", help="one pass of the reconciler")
    run.add_argument("--config", type=Path, default=config_module.DEFAULT_PATH)
    # No "write" here: only the code-owned config turns writing on.
    run.add_argument("--mode", choices=("github-only", "log-only"), help="run in a mode that writes nothing")
    run.add_argument("--dispatcher", choices=config_module.DISPATCHER_MODES, help="the dispatcher's mode for this pass")
    wanted = sub.add_parser("wanted", help="what a week's runs said they lacked, by stage and capability")
    wanted.add_argument("--config", type=Path, default=config_module.DEFAULT_PATH)
    wanted.add_argument("--days", type=float, default=7, help="the window, in days back from now")
    wanted.add_argument("--journal", type=Path, help="read the run lines from this file (- for stdin), not the journal")
    wanted.add_argument("--no-board", action="store_true", help="counts only: no `where`, `why` or gateway refusal from the board")
    checked = sub.add_parser("invariants", help="whether the trail kept its rules: merges, assess closes, closers")
    checked.add_argument("--config", type=Path, default=config_module.DEFAULT_PATH)
    checked.add_argument("--hours", type=float, default=24, help="the window, in hours back from now")
    checked.add_argument("--report", type=Path, help="write the JSON report here, not in the state directory")
    scanned = sub.add_parser("done-scan", help="which of the operator's open items look done already; closes nothing")
    scanned.add_argument("--config", type=Path, default=config_module.DEFAULT_PATH)
    scanned.add_argument("--report", type=Path, required=True, help="write the JSON report here")
    replayed = sub.add_parser("replay", help="run the assess stage over its golden set and score it; runs models")
    replayed.add_argument("--config", type=Path, default=config_module.DEFAULT_PATH)
    replayed.add_argument("--max-cost-usd", type=float, required=True, help="start no run once the runs before it cost this")
    replayed.add_argument("--variant", action="append", help="model=…,effort=…,role=<directory>, each the role's own when left out; repeat to compare")
    replayed.add_argument("--case", action="append", help="this case alone; repeat for more")
    replayed.add_argument("--repeats", type=int, default=1, help="runs of each case under each variant")
    replayed.add_argument("--jobs", type=int, default=2, help="runs at a time")
    replayed.add_argument("--schema", type=Path, help="the assess stage's result schema as the running board serves it")
    replayed.add_argument("--out", type=Path, help="a directory that isn't there yet, for the report and each run's files")
    args = parser.parse_args()
    try:
        if args.command == "replay":
            cap = config_module.load(args.config).stages[replay.STAGE].cap_minutes
            return replay.main(args, cap_minutes=cap, out=args.out or _state_dir() / "replay" / f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}")
        if args.command == "wanted":
            return asyncio.run(_wanted(args))
        if args.command == "invariants":
            return asyncio.run(_invariants(args))
        if args.command == "done-scan":
            return asyncio.run(_done_scan(args))
        return asyncio.run(_main(args))
    except Exception as exc:  # noqa: BLE001 - one line in the journal, and a failed unit
        _line(event="failed", error=json.dumps(f"{type(exc).__name__}: {str(exc)[:300]}"))
        # The invariants' 1 says a rule was broken: a check that failed found none.
        return invariants.UNCHECKED if args.command == "invariants" else 1


if __name__ == "__main__":
    sys.exit(main())

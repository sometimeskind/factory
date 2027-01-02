"""The dispatcher: which stage item the next run starts on, and in which seat.

It runs after the reconciler in the same tick and makes the whole decision, one
`event=dispatch` line a tick. In `dry-run` mode that is all it does. The `run`
mode (claim, mint the run's GitHub token, hand the run to the runner) is in `__main__.py`,
and the runner in `runner.py`.

`decide` is pure: the board's queue, its last two claims, its running claims, the issues'
current hashes and the gates in, a `Decision` out. `read_gates` reads the gates from pilot.
The rules (docs/how-it-works.md, "The loop"; docs/README.md, "The factory's tick"):

- The queue is the board's (`list_claimable`), already in order: anything urgent, then
  review, deploy-check, assess, work; the oldest first within a rank.
- An item is skipped, and the next one considered, when it can't be claimed as it is:
  - `stale`: a `work` item assessed under a hash that is no longer its issue's. A real
    claim closes it as superseded. The hash the issue had before an assess run's own
    `Intent revised` line (`revised`, reconciler.revised_from, #3843) is still its own: the
    board stamps the item with the hash its assessment was claimed under, from before the
    line, and the claim carries that hash, which the board compares with the item's.
  - `no-hash`: an `assess` or a `plan` item on an issue, or a `work` item that carries a
    hash, whose issue the reconciler did not read in this pass, so there is no current hash
    to claim it with. An `assess` item on a PR (factory-board#18: `pr` set, `issue` null)
    carries no hash and is claimed without one. A `plan` item (homelab#4078) is claimed with
    its issue's current hash, as an assess item is, unless it carries the one from before the
    assess run's own line: then with that one, as a `work` item is (homelab#4461). One with
    any other old hash is not skipped as `stale`: the claim closes it as superseded.
  - `no-stage`: a stage with no `factory/stages/<stage>/stage.toml`, so no seat and no cap.
  - `past-day`: a `health` item of a UTC day before the tick's (homelab#4674). The reconciler
    closes it; this holds the one a run gave back after the reconciler's read.
- The pause: while a pause stands on the board (`paused` in the answer of
  `list_claimable`), only a `health` or a `digest` item is considered. With none of those
  to claim the line says `gate=paused` and names the item at the head of the queue. An
  urgent item waits too. The other gates still apply to a `health` or `digest` item. An
  answer without `paused` (a board from before the flag) is not paused.
- An incident's pause (homelab#4654): the board answers `let_through` beside `paused`
  (`let_through` below reads it), and the items considered are the ones it lists, whatever
  their stage, and no others. The board decides which those are: `health`, `digest` and the
  incident's own work. Every other rule and gate here holds them as it does without a pause.
- Switched on: only an item of a stage that `[dispatcher] switched_on` lists is
  considered, and `off` counts the items passed over for it. Stages are switched on one at
  a time, least dangerous first; trunk lists every defined one. While no listed item's stage is
  switched on, the decision is still made on the whole queue, by every rule below, and a
  start becomes `gate=stage-off` with the item and the seat it would have taken: so the
  dry run keeps showing what the order and the seats would do. A gate below that is closed
  is reported instead.
- Its own start limit: an item whose stage's start limit holds it (`start-limit` or
  `deploy-check-start-limit` below: used up, or its file unreadable) is skipped with that
  gate as its reason, and the first item behind it that its own limit does not hold is
  decided on (#3414). So a deploy check at its limit at the head of the queue holds neither
  assess nor work, and a review at the shared limit holds no deploy check. With every item
  held, the first is decided on and the gate stops it.
- Its start back-off (homelab#4154): an item whose start failed three times in a row
  (`start-failed`, released by the tick's own start, or by a later tick when the setup of a run
  on silhouette outlasted its start and failed, homelab#4683) is skipped as `start-backoff` for an
  hour after the third failure, two after the fourth, then four and so on, at most a day, and
  the first item behind it is decided on, before the start limits are. Its count is kept with
  the hash its claims carried: a claim under another hash, or a start that succeeds, starts
  it again. With every item in its back-off the first is decided on and `start-backoff`
  stops it. The counts are in `start-failures.json` beside `starts.json`: a missing file
  backs nothing off, and so does one that can't be read or parsed. The back-off is a guard,
  not a gate, so a broken file must not stop every start.
- An approver first (homelab#4574): a run waits on an `approver` item, holding its own seat, and
  the gateway refuses the request ten minutes after it was made. So with an approver seat free
  the item goes before every other, one the seats would hold at the head of the queue
  included. With none free it is skipped as `seat` when another item waits, and holds nothing
  up. Every other gate below holds it as any urgent item, and so does a pause that does not
  let it through: its request then runs out, which grants nothing.
- Alternation: after two `assess` claims in a row, an ordinary `assess` item gives way to
  the oldest ordinary `work` item, if one waits.
- The gates, in the order they are reported. The first that stops the start is logged:
  - `infra-window`: an infra window is open. Nothing starts.
  - `memory`: pilot's available memory is under the floor.
  - `start-limit`: the hour's starts are used up (`starts_per_hour`). A deploy check is not
    counted here and not held by it (#3414): it is a short, cheap run, and a burst of them
    closed this gate on assess, review and work for most of an hour.
  - `deploy-check-start-limit`: for a `deploy-check` item in place of `start-limit`: the
    hour's deploy-check starts are used up (`deploy_check_starts_per_hour`), so a deploy
    check that is released and retried in a loop is still capped.
  - `usage-backoff`: a session ended on a usage-limit error within the back-off.
  - `usage-share`: the combined ceiling on the account, the operator's sessions included:
    the 5-hour window is at or above `five_hour_share`, or the weekly one at
    or above `seven_day_share` (#3240, usage.py). It holds starts only: a run that is going
    finishes, whatever the window reads. `read_gates` gives the stored reading while it is
    younger than `usage_reading_minutes` and its window has not started again, so a closed
    gate costs one probe per that many minutes. Before a real start the tick takes a
    reading of its own (`__main__.py`), and decides again with it; a probe that gave none
    closes the gate (`usage_unknown`), since the operator's sessions move the window too.
    A `health` or a `digest` item is not held by it, as under a pause. An urgent item is
    held at `urgent_five_hour_share` instead of `five_hour_share` (#3453), so a fix for
    something broken does not wait for the window to start again; the weekly share and a
    failed probe hold it as any other. A start past `five_hour_share` says
    `passed=usage-share` on its line, with the window's points. Without `urgent_five_hour_share` it is held like any
    other item.
  - `own-share`: the factory's own points (#3753, usage.py's ledger of its collected runs)
    in the current 5-hour window are at or above `own_five_hour_share`, or in the current
    week at or above `own_seven_day_share`, whatever the operator's sessions spent. An
    urgent item is not held by the 5-hour share, only by the weekly one; a `health` or a
    `digest` item by neither, as under `usage-share`. Without a key that half is off. The
    tick reads the ledger again after it collects the ended runs (`__main__.py`). While it
    holds a start and no stored reading is fresh, the tick takes one: a reading lower than
    the ledger (a usage reset given early) lowers it, and the tick decides again
    (homelab#4281).
  - `seat`: no seat is free for the item. A seat is free when no running claim sits in it
    (`running` in the answer of `list_claimable`) and pilot's limit on occupied seats of
    its type (`[dispatcher.pilot_seats]`) is not reached. A normal seat takes any item, an
    urgent seat an urgent item only (the board's rules), and an urgent item takes its
    stage's urgent seat first, so the normal seat stays for the next ordinary item. A
    running claim from before seats has no type and counts as normal. An `approver` item
    takes a seat of type `approver` and nothing else does (homelab#4574, the board's rule
    too), so it starts while the normal and the urgent seats are held.
- The pool (homelab#4814): a run starts in one usage pool, and `[dispatcher.stage_pools]` lists
  a stage's, in the order they are tried. Every stage has `claude` alone but `review`, which may
  list the two pools of `agy`'s account before it. A review goes to the first of those that is not
  backing off and whose fresh reading is under that pool's own shares (`[dispatcher.pools]`), and
  to `claude` when there is none: no reading is no start there. The gates that are about the
  Claude subscription (`usage-backoff`, `usage-share`, `own-share`) hold a run in the `claude`
  pool alone; every other one holds a run in any pool. The pool doesn't change which item is
  decided on: a review behind an item that one of those gates holds waits with it. A start's line
  names its `pool`, `harness` and, in `run` mode, `model`. The tick takes a reading of the `agy`
  pools only for a review that could start in one it knows nothing fresh of (`pools_to_read`).
- A gate whose file is missing is open: that is the state before anything wrote it. A
  gate whose file is there and can't be read or parsed is closed, and the line names it
  under `unreadable`: a corrupt `starts.json` (or `deploy-check-starts.json`) must not lift
  its start limit.
- `reconciler-failed` and `empty` are not gates of the design: the first is this package's
  choice (nothing is decided on a queue the reconciler could not refresh in this tick),
  the second is a tick with nothing to claim.
- `health` is switched on, as a dry run (homelab#4782), and `digest` has no stage.toml yet (the
  nightly and the digest still run from their own timers). So today a pause that is no
  incident's stops every start but the day's `health` run. Of the items the reconciler writes
  for the two each day (homelab#3975) the digest's is passed over as `no-stage`.

A start in `run` mode appends its time to `starts.json` once the claim succeeds
(`record_start`), so a claim whose run then fails to start still counts against the hour. A
deploy check's start goes to `deploy-check-starts.json` instead. A start that fails after
its claim adds one to the item's count in `start-failures.json` (`record_start_failure`),
and one that succeeds clears it (`clear_start_failures`). When a start returned with the setup still
going (a run on silhouette), the runner does either once the setup is over, and the tick reads the
back-off again after it collected the ended runs (homelab#4683).
The runner writes `usage-limit` (the item's ID) when a run's harness ended on the usage
limit, at most once a day for one item (runner.py), and the gate is closed for
`usage_backoff_minutes` from the file's time.
"""

import dataclasses
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import agy, health
from . import usage as usage_module
from .config import (
    AGY_POOLS,
    APPROVER,
    APPROVER_SEAT,
    CLAUDE_POOL,
    Config,
    Seat,
    Stage,
)

INFRA_WINDOW = "infra-session"
USAGE_LIMIT_FLAG = "usage-limit"
STARTS_FILE = "starts.json"
# The stage with a start limit of its own, and the file its starts are counted in (#3414).
DEPLOY_CHECK = "deploy-check"
DEPLOY_CHECK_STARTS_FILE = "deploy-check-starts.json"
# The start back-off (homelab#4154): each item's failed starts in a row, beside starts.json.
START_FAILURES_FILE = "start-failures.json"
# The failed starts in a row after which an item backs off, the first back-off (doubled at each
# failure after it), the longest, and how long a count is kept after its last failure.
BACKOFF_AFTER_FAILURES = 3
FIRST_START_BACKOFF = timedelta(hours=1)
LONGEST_START_BACKOFF = timedelta(hours=24)
FORGET_START_FAILURES = timedelta(days=7)
MEMINFO = Path("/proc/meminfo")
# The stages that still start while the factory is paused (under an incident's pause the board
# lists the items instead, `LetThrough`), and whatever the usage windows read (`usage-share`)
# or the factory's own points are (`own-share`).
STARTS_WHEN_PAUSED = frozenset({"health", "digest"})
USAGE_SHARES = frozenset({"usage-share", "own-share"})
# The gates that are about the Claude subscription: they hold no run in another pool.
CLAUDE_GATES = USAGE_SHARES | {"usage-backoff"}
# The stages whose item on an issue is claimed with the issue's current hash, whatever the item
# carries (homelab#4078 for `plan`), but for the exception below.
CLAIMED_WITH_THE_HASH = frozenset({"assess", "plan"})
# The stages whose item an assessment writes, stamped by the board with the hash that assessment
# was claimed under: claimed with it while it is the issue's current one or the one from before
# the assess run's own revision (#3843, homelab#4461 for `plan`).
WRITTEN_BY_AN_ASSESSMENT = frozenset({"work", "plan"})


@dataclass(frozen=True)
class Gates:
    infra_window: bool = False
    # None when /proc/meminfo is missing: the gate then stays open.
    memory_available_mb: int | None = None
    starts_last_hour: int = 0
    usage_backoff: bool = False
    # The stored reading of the usage windows, while it is fresh. None is no reading: the
    # gate is open until the tick has probed for a start.
    usage: usage_module.Reading | None = None
    # The tick probed for a start and got no reading.
    usage_unknown: bool = False
    # The gates (`memory`, `start-limit`, `deploy-check-start-limit`, `usage-backoff`,
    # `usage-share`, `own-share`) whose file is there and could not be read or parsed. Each
    # is closed.
    unreadable: tuple[str, ...] = ()
    # The deploy checks started in the last hour: counted apart from `starts_last_hour`.
    deploy_check_starts_last_hour: int = 0
    # The factory's own points in the current 5-hour and weekly window (#3753, usage.py's
    # ledger), as they stood when the gates were read.
    own_points: tuple[int, int] = (0, 0)
    # The items in their start back-off now (homelab#4154), each with the hash its failed
    # starts were claimed with (None: claimed without one).
    start_backoff: Mapping[str, str | None] = dataclasses.field(default_factory=dict)
    # The fresh readings of the `agy` pools, by pool, and the ones past their usage limit
    # (homelab#4814). Read only while a stage lists such a pool.
    pool_usage: Mapping[str, usage_module.Reading] = dataclasses.field(default_factory=dict)
    pools_backing_off: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Decision:
    # "start" (in a dry run: would start) or "none".
    does: str
    # The gate that stopped the start, "empty" for nothing to claim, or None on a start.
    gate: str | None
    # The item it would start, or the one the gate stopped.
    item: dict[str, Any] | None
    queue: int
    # The board's running claims: the seats that are taken.
    running: int
    # The hash a claim would carry (assess, plan and work on an issue).
    input_hash: str | None = None
    cap_minutes: int | None = None
    # The seat the run would take, on a start.
    seat: Seat | None = None
    # (item ID, reason) for each item passed over: stale, no-hash, no-stage, past-day, a start limit,
    # start-backoff, seat (an approver's only).
    skipped: tuple[tuple[str, str], ...] = ()
    alternated: bool = False
    # The gates that are closed because their file could not be read.
    unreadable: tuple[str, ...] = ()
    # A pause stood on the board, whoever set it.
    paused: bool = False
    # Items passed over because their stage is not switched on.
    off: int = 0
    # An urgent item started past `five_hour_share`, under `urgent_five_hour_share` (#3453).
    urgent_share: bool = False
    # The usage pool the run would spend (homelab#4814), and the harness it would run on.
    pool: str = CLAUDE_POOL
    harness: str | None = None


@dataclass(frozen=True)
class LetThrough:
    """What an incident's pause lets through (homelab#4654): the IDs of the items that may be
    claimed, and as (repo, number) the PRs that may merge, the fix's and the digest PRs the
    board knows to carry one of them."""

    items: frozenset[str]
    prs: frozenset[tuple[str, int]]


def let_through(listing: Mapping[str, Any]) -> LetThrough | None:
    """`let_through` in an answer of `list_claimable`. None when nothing is paused, and under a
    pause that lets nothing through: the operator's, the reconciler's, or an older board's.
    One that is not in the board's shape raises, so nothing starts or merges on it."""
    found = listing.get("let_through")
    if not listing.get("paused") or found is None:
        return None
    return LetThrough(frozenset(found["items"]), frozenset((pr["repo"], pr["number"]) for pr in found["prs"]))


class Unreadable(Exception):
    """A gate's file is there and could not be read or parsed."""


def _available_mb(meminfo: Path) -> int | None:
    try:
        for line in meminfo.read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except FileNotFoundError:
        return None
    except (OSError, ValueError, IndexError) as exc:
        raise Unreadable from exc
    raise Unreadable


def _start_times(path: Path) -> list[datetime]:
    """The starts recorded in a start limit's file, starts.json or deploy-check-starts.json
    (ISO times, one per start)."""
    try:
        times = json.loads(path.read_text())
        return [datetime.fromisoformat(text) for text in times]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError) as exc:
        raise Unreadable from exc


def _starts_since(path: Path, since: datetime) -> int:
    return sum(1 for when in _start_times(path) if when >= since)


def record_start(path: Path, now: datetime) -> None:
    """Append a start to a start limit's file (starts.json, or deploy-check-starts.json for a
    deploy check), keeping only the last hour's. A file that can't be
    read raises: rewriting it would lift the start limit. Written whole and renamed, so the
    next tick never reads half a file."""
    kept = [when for when in _start_times(path) if when >= now - timedelta(hours=1)]
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".tmp")
    partial.write_text(json.dumps([when.isoformat() for when in [*kept, now]]))
    os.replace(partial, path)


@dataclass(frozen=True)
class StartFailures:
    """An item's failed starts in a row, the hash their claims carried, and when the last was."""

    failures: int
    input_hash: str | None
    last: datetime

    def backoff(self) -> timedelta | None:
        """How long after the last failure the item is passed over, or None while it has
        failed fewer than BACKOFF_AFTER_FAILURES times in a row."""
        if self.failures < BACKOFF_AFTER_FAILURES:
            return None
        # Capped before it is raised: the longest back-off is reached long before 2**5.
        doublings = min(self.failures - BACKOFF_AFTER_FAILURES, 5)
        return min(FIRST_START_BACKOFF * 2**doublings, LONGEST_START_BACKOFF)


def _start_failures(path: Path) -> dict[str, StartFailures]:
    """start-failures.json: {item ID: {"failures", "hash", "last"}}. Missing is none."""
    try:
        kept = json.loads(path.read_text())
        out = {}
        for item_id, entry in kept.items():
            failures, input_hash = entry["failures"], entry["hash"]
            if type(failures) is not int or not (input_hash is None or isinstance(input_hash, str)):
                raise ValueError(f"start-failures.json: a malformed entry for {item_id!r}")
            last = datetime.fromisoformat(entry["last"])
            if last.tzinfo is None:
                raise ValueError(f"start-failures.json: a time without a zone for {item_id!r}")
            out[item_id] = StartFailures(failures, input_hash, last)
        return out
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise Unreadable from exc


def _write_start_failures(path: Path, failures: dict[str, StartFailures]) -> None:
    """Written whole and renamed, as starts.json is."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".tmp")
    partial.write_text(
        json.dumps(
            {item_id: {"failures": f.failures, "hash": f.input_hash, "last": f.last.isoformat()} for item_id, f in failures.items()}
        )
    )
    os.replace(partial, path)


def record_start_failure(path: Path, item_id: str, input_hash: str | None, now: datetime) -> StartFailures:
    """Count a start of the item that failed after its claim. A count kept under another hash
    starts again. A file that can't be read is started again too: the back-off is a guard,
    and losing its counts only lets an item be tried sooner. Counts whose last failure is older
    than FORGET_START_FAILURES are dropped. Raises OSError when the file can't be written."""
    try:
        failures = _start_failures(path)
    except Unreadable:
        failures = {}
    before = failures.get(item_id)
    in_a_row = before.failures + 1 if before is not None and before.input_hash == input_hash else 1
    failures[item_id] = StartFailures(in_a_row, input_hash, now)
    _write_start_failures(path, {key: f for key, f in failures.items() if now - f.last < FORGET_START_FAILURES})
    return failures[item_id]


def clear_start_failures(path: Path, item_id: str) -> None:
    """A start of the item succeeded: its count is dropped. Nothing is written when it has
    none, or the file can't be read. Raises OSError when the file can't be written."""
    try:
        failures = _start_failures(path)
    except Unreadable:
        return
    if failures.pop(item_id, None) is not None:
        _write_start_failures(path, failures)


def start_backoff(path: Path, now: datetime) -> dict[str, str | None]:
    """The items in their start back-off at `now`, each with the hash its failed starts were
    claimed with. A file that is missing, or can't be read or parsed, backs nothing off."""
    try:
        failures = _start_failures(path)
    except Unreadable:
        return {}
    held = {}
    for item_id, counted in failures.items():
        backoff = counted.backoff()
        if backoff is not None and now - counted.last < backoff:
            held[item_id] = counted.input_hash
    return held


def backing_off(path: Path, now: datetime, backoff: timedelta) -> bool:
    try:
        ended = datetime.fromtimestamp(path.stat().st_mtime, tz=now.tzinfo)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise Unreadable from exc
    return now - ended < backoff


def _fresh_usage(path: Path, now: datetime, max_age: timedelta) -> usage_module.Reading | None:
    try:
        reading = usage_module.load(path)
    except usage_module.Unreadable as exc:
        raise Unreadable from exc
    return reading if reading is not None and reading.fresh(now, max_age) else None


def own_points(path: Path, now: datetime) -> tuple[int, int]:
    """The factory's own points in the current 5-hour and weekly window, from the ledger
    (`own-usage.json`, usage.py). No ledger is none spent."""
    try:
        return usage_module.load_own(path).at(now)
    except usage_module.Unreadable as exc:
        raise Unreadable from exc


def lists_agy(cfg: Config) -> bool:
    """Whether any stage may start in an `agy` pool: with none, nothing about them is read."""
    return any(pool in AGY_POOLS for stage in cfg.stages for pool in cfg.pools_of(stage))


def pool_for(kind: str, gates: Gates, cfg: Config) -> str:
    """The pool a run of stage `kind` would start in (homelab#4814): the first of the stage's that
    is not backing off and whose fresh reading is under its shares, and `claude`, whose own gates
    are `decide`'s, when no `agy` pool is."""
    for pool in cfg.pools_of(kind):
        if pool == CLAUDE_POOL:
            break
        reading, shares = gates.pool_usage.get(pool), cfg.pools[pool]
        if pool in gates.pools_backing_off or reading is None:
            continue
        if not reading.over(shares.five_hour_share, shares.seven_day_share):
            return pool
    return CLAUDE_POOL


def pools_to_read(decision: Decision, gates: Gates, cfg: Config) -> tuple[str, ...]:
    """The `agy` pools whose reading could change the decision: the ones the item's stage would
    try before the pool it has, with no fresh reading and no back-off. None for an item that
    neither starts nor waits on the Claude subscription: something else holds it in any pool."""
    if decision.item is None or not (decision.does == "start" or decision.gate in CLAUDE_GATES):
        return ()
    pools = cfg.pools_of(decision.item["kind"])
    ahead = pools[: pools.index(decision.pool)]
    return tuple(pool for pool in ahead if pool not in gates.pool_usage and pool not in gates.pools_backing_off)


def read_gates(cfg: Config, state_dir: Path, runtime_dir: Path, now: datetime, meminfo: Path = MEMINFO) -> Gates:
    """The gates as pilot has them now. `runtime_dir` is /run/user/<uid>, `state_dir` the
    factory's state directory. A missing file leaves its gate open; one that is there and
    can't be read or parsed closes it (`unreadable`)."""
    hour_ago = now - timedelta(hours=1)
    readers = {
        "memory": ("memory_available_mb", lambda: _available_mb(meminfo)),
        "start-limit": ("starts_last_hour", lambda: _starts_since(state_dir / STARTS_FILE, hour_ago)),
        "deploy-check-start-limit": (
            "deploy_check_starts_last_hour",
            lambda: _starts_since(state_dir / DEPLOY_CHECK_STARTS_FILE, hour_ago),
        ),
        "usage-backoff": ("usage_backoff", lambda: backing_off(state_dir / USAGE_LIMIT_FLAG, now, cfg.usage_backoff)),
        "usage-share": ("usage", lambda: _fresh_usage(state_dir / usage_module.READING_FILE, now, cfg.usage_reading)),
        "own-share": ("own_points", lambda: own_points(state_dir / usage_module.OWN_FILE, now)),
    }
    values: dict[str, Any] = {}
    unreadable = []
    for gate, (field, read) in readers.items():
        try:
            values[field] = read()
        except Unreadable:
            unreadable.append(gate)
    if lists_agy(cfg):
        values["pool_usage"] = usage_module.fresh_pools(state_dir, now, cfg.usage_reading)
        values["pools_backing_off"] = frozenset(usage_module.backing_off(state_dir, now))
    return Gates(
        infra_window=(runtime_dir / INFRA_WINDOW).is_dir(),
        unreadable=tuple(unreadable),
        start_backoff=start_backoff(state_dir / START_FAILURES_FILE, now),
        **values,
    )


def _issue(item: dict[str, Any]) -> tuple[str, int] | None:
    """The issue an item is on, or None: a PR's stage item, and an assess item on a PR
    (factory-board#18: `issue` is null and `pr` is set), are on none."""
    issue = (item.get("fields") or {}).get("issue")
    return (issue["repo"], issue["number"]) if issue else None


def _claimable(
    queue: list[dict[str, Any]],
    hashes: dict[tuple[str, int], str],
    cfg: Config,
    revised: dict[tuple[str, int], str] | None = None,
    now: datetime | None = None,
) -> tuple[list[tuple[dict[str, Any], str | None]], list[tuple[str, str]]]:
    """The queue's items a claim could be made on, each with the hash the claim carries,
    and the ones passed over with the reason. `revised` is each issue's hash before an
    assess run's own revision, for an issue whose body ends with one (#3843). `now` says
    which `health` items are of an older day; without it none is."""
    revised = revised or {}
    kept, skipped = [], []
    for item in queue:
        kind, issue, own = item["kind"], _issue(item), item.get("input_hash")
        current = hashes.get(issue) if issue else None
        # An assess or a plan item on an issue is claimed with the hash, and so is a work item
        # that has one; an assess item on a PR has no issue, so no hash, and is claimed without one.
        carries = (kind in CLAIMED_WITH_THE_HASH and issue is not None) or (kind == "work" and own is not None)
        # Its own hash still holds: the current one, or the one before the run's own revision.
        holds = kind in WRITTEN_BY_AN_ASSESSMENT and own is not None and own in (current, revised.get(issue))
        if kind not in cfg.stages:
            skipped.append((item["id"], "no-stage"))
        elif kind == health.STAGE and now is not None and health.past(item, now):
            skipped.append((item["id"], health.PAST_DAY))
        elif carries and current is None:
            skipped.append((item["id"], "no-hash"))
        elif kind == "work" and carries and not holds:
            skipped.append((item["id"], "stale"))
        elif holds:
            kept.append((item, own))
        else:
            kept.append((item, current if carries else None))
    return kept, skipped


def _occupied(running: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"normal": 0, "urgent": 0, APPROVER_SEAT: 0}
    for claim in running:
        # A claim from before seats has no type: counted as normal, the type any item takes.
        seat_type = claim.get("seat_type")
        counts[seat_type if seat_type in counts else "normal"] += 1
    return counts


def _free_seat(stage: Stage, urgent: bool, running: list[dict[str, Any]], cfg: Config) -> Seat | None:
    """The seat at `stage` the item would take, or None. An approver item takes an approver
    seat only. Of the others an urgent item tries the urgent seats first; an ordinary one may
    take a normal seat only."""
    taken = {claim.get("seat") for claim in running}
    occupied = _occupied(running)
    if stage.name == APPROVER:
        seat_types: tuple[str, ...] = (APPROVER_SEAT,)
    else:
        seat_types = ("urgent", "normal") if urgent else ("normal",)
    for seat_type in seat_types:
        if occupied[seat_type] >= cfg.pilot_seats[seat_type]:
            continue
        for seat in stage.seats:
            if seat.type == seat_type and seat.name not in taken:
                return seat
    return None


def _start_limit(kind: str, gates: Gates, cfg: Config) -> tuple[str, bool]:
    """The start limit that holds an item of stage `kind`, and whether it holds it now: used
    up, or its file unreadable. A deploy check has its own hourly limit, every other stage
    shares one (#3414)."""
    if kind == DEPLOY_CHECK:
        gate, reached = "deploy-check-start-limit", gates.deploy_check_starts_last_hour >= cfg.deploy_check_starts_per_hour
    else:
        gate, reached = "start-limit", gates.starts_last_hour >= cfg.starts_per_hour
    return gate, reached or gate in gates.unreadable


def own_over(gates: Gates, cfg: Config, *, urgent: bool = False) -> bool:
    """Whether the factory's own points hold a start (#3753): the current 5-hour window at or
    above `own_five_hour_share`, which does not hold an urgent item, or the current week at
    or above `own_seven_day_share`. A share that is not configured holds nothing."""
    five_hour, seven_day = gates.own_points
    over_five_hour = cfg.own_five_hour_share is not None and five_hour / 100 >= cfg.own_five_hour_share
    over_seven_day = cfg.own_seven_day_share is not None and seven_day / 100 >= cfg.own_seven_day_share
    return (over_five_hour and not urgent) or over_seven_day


def decide(
    queue: list[dict[str, Any]],
    last_claims: list[dict[str, Any]],
    running: list[dict[str, Any]],
    hashes: dict[tuple[str, int], str],
    gates: Gates,
    cfg: Config,
    *,
    paused: bool = False,
    through: LetThrough | None = None,
    revised: dict[tuple[str, int], str] | None = None,
    now: datetime | None = None,
) -> Decision:
    """`through`: what the pause lets through, when it is an incident's (`let_through`).
    `now`: the tick's time, by which an older day's `health` item is passed over."""
    counts: dict[str, Any] = {
        "queue": len(queue),
        "running": len(running),
        "unreadable": gates.unreadable,
        "paused": paused,
    }
    candidates, skipped = _claimable(queue, hashes, cfg, revised, now)
    if not candidates:
        return Decision("none", "empty", None, **counts, skipped=tuple(skipped))
    if paused:
        head = candidates[0][0]
        candidates = [
            (i, h) for i, h in candidates if (i["kind"] in STARTS_WHEN_PAUSED if through is None else i["id"] in through.items)
        ]
        if not candidates:
            return Decision("none", "paused", head, **counts, skipped=tuple(skipped))
    switched_on = [(i, h) for i, h in candidates if i["kind"] in cfg.switched_on]
    off = len(candidates) - len(switched_on)
    # With none switched on the whole queue is decided on, and a start is reported as
    # `stage-off` at the end.
    all_off = not switched_on
    if not all_off:
        candidates = switched_on

    # An item whose start kept failing is passed over while its back-off lasts, if the claim
    # would carry the hash its failures were counted under (homelab#4154): one item released
    # `start-failed` over and over took most of the hour's starts. With every candidate in its
    # back-off the first is stopped.
    backing = [i["id"] for i, h in candidates if i["id"] in gates.start_backoff and gates.start_backoff[i["id"]] == h]
    if backing:
        if len(backing) == len(candidates):
            return Decision("none", "start-backoff", candidates[0][0], **counts, skipped=tuple(skipped), off=off)
        skipped += [(item_id, "start-backoff") for item_id in backing]
        candidates = [(i, h) for i, h in candidates if i["id"] not in backing]

    # A run waits on an approver item, for ten minutes at most, in a seat of its own type
    # (homelab#4574): it goes first while an approver seat is free, and else holds nothing up.
    approvers = [(i, h) for i, h in candidates if i["kind"] == APPROVER]
    others = [(i, h) for i, h in candidates if i["kind"] != APPROVER]
    if approvers and others:
        if _free_seat(cfg.stages[APPROVER], True, running, cfg) is None:
            skipped += [(i["id"], "seat") for i, _ in approvers]
            candidates = others
        else:
            candidates = [*approvers, *others]

    # An item its own stage's start limit holds gives way to the first one behind it that its
    # own limit does not hold (#3414): a deploy check at its limit at the head of the queue
    # must not hold assess and work, nor a review at the shared limit a deploy check. With
    # every candidate held, the first is decided on and its gate reported as before.
    free = next((n for n, (i, _) in enumerate(candidates) if not _start_limit(i["kind"], gates, cfg)[1]), None)
    if free:
        skipped += [(i["id"], _start_limit(i["kind"], gates, cfg)[0]) for i, _ in candidates[:free]]
        candidates = candidates[free:]

    alternated = False
    item, input_hash = candidates[0]
    two_assess = len(last_claims) >= 2 and all(claim.get("stage") == "assess" for claim in last_claims[:2])
    if two_assess and item["kind"] == "assess" and not item.get("urgent"):
        work = next(((i, h) for i, h in candidates if i["kind"] == "work" and not i.get("urgent")), None)
        if work is not None:
            (item, input_hash), alternated = work, True

    pool = pool_for(item["kind"], gates, cfg)

    def stopped(gate: str) -> Decision:
        return Decision("none", gate, item, **counts, skipped=tuple(skipped), alternated=alternated, off=off, pool=pool)

    stage = cfg.stages[item["kind"]]
    urgent = bool(item.get("urgent"))
    seat = _free_seat(stage, urgent, running, cfg)
    low_memory = gates.memory_available_mb is not None and gates.memory_available_mb < cfg.memory_floor_mb
    reading = gates.usage
    over_share = reading is not None and reading.over(cfg.five_hour_share, cfg.seven_day_share)
    urgent_share = (
        over_share
        and urgent
        and cfg.urgent_five_hour_share is not None
        and not reading.over(cfg.urgent_five_hour_share, cfg.seven_day_share)
    )
    limit_gate, limit_reached = _start_limit(item["kind"], gates, cfg)
    closed = {
        "infra-window": gates.infra_window,
        "memory": low_memory,
        limit_gate: limit_reached,
        "usage-backoff": gates.usage_backoff,
        "usage-share": gates.usage_unknown or (over_share and not urgent_share),
        "own-share": own_over(gates, cfg, urgent=urgent),
        "seat": seat is None,
    }
    for gate, is_closed in closed.items():
        if gate in USAGE_SHARES and item["kind"] in STARTS_WHEN_PAUSED:
            continue
        if gate in CLAUDE_GATES and pool != CLAUDE_POOL:
            continue
        if is_closed or gate in gates.unreadable:
            return stopped(gate)
    return Decision(
        "none" if all_off else "start",
        "stage-off" if all_off else None,
        item,
        **counts,
        input_hash=input_hash,
        cap_minutes=stage.cap_minutes,
        seat=seat,
        skipped=tuple(skipped),
        alternated=alternated,
        off=off,
        urgent_share=urgent_share and item["kind"] not in STARTS_WHEN_PAUSED and pool == CLAUDE_POOL,
        pool=pool,
        harness=stage.harness if pool == CLAUDE_POOL else agy.NAME,
    )


def fields(decision: Decision, *, dry_run: bool) -> dict[str, object]:
    """The decision as the tick's one `event=dispatch` line. Items are named by ID, stage
    and subject (a repo and a number), never by text."""
    out: dict[str, object] = {"queue": decision.queue, "running": decision.running}
    if decision.does == "start":
        out["does"] = "would-start" if dry_run else "start"
    else:
        out["does"] = "none"
        out["gate"] = decision.gate
    item = decision.item
    if item is not None:
        out |= {"item": item["id"], "stage": item["kind"], "urgent": "yes" if item.get("urgent") else "no"}
        if item.get("subject"):
            out["subject"] = str(item["subject"]).replace(" ", ":")
    if decision.seat is not None:
        out |= {"seat": decision.seat.name, "seat_type": decision.seat.type}
    if decision.cap_minutes is not None:
        out["cap_minutes"] = decision.cap_minutes
    if decision.does == "start":
        out |= {"pool": decision.pool, "harness": decision.harness}
    if decision.input_hash is not None:
        out["hash"] = decision.input_hash[:12]
    if decision.alternated:
        out["alternated"] = "yes"
    if decision.skipped:
        out["skipped"] = ",".join(f"{item_id}:{why}" for item_id, why in decision.skipped)
    if decision.off:
        out["off"] = decision.off
    if decision.unreadable:
        out["unreadable"] = ",".join(decision.unreadable)
    if decision.paused:
        out["paused"] = "yes"
    if decision.urgent_share:
        out["passed"] = "usage-share"
    return out

"""`python -m factory.orchestrator wanted`: what the runs of a week said they lacked (#3326).

Every stage's result may carry `wanted`, a list of `{capability, effect, why}` (#3263). The
runner writes `wanted=<capability>:<effect>,…` on the run's `event=run` line (runner.py,
`_wanted`), and the board keeps the whole list, `why` included, on the item's `result`.

This report reads a week of `event=run` lines from `factory-tick`'s journal and prints, per
stage and per `capability:effect`, the count and the run IDs. Each run's `why` comes from the
board item it closed (`list_pipeline_items`), cut to one line. Then one line a capability
across stages: three runs or more in the window is a pattern the retro stage must answer
(#3001, build step 7), marked `pattern=yes`.

A friction section follows (homelab#3982). A result may also carry `friction`, a list of
`{kind, where, cost, why}` (homelab#3579), and the runner writes `friction=<kind>:<cost>,…` on
the same line (runner.py, `_friction`). The section prints, per stage and per `kind:cost`,
the count and the run IDs from the lines; then one line a `where`, read from the board item
the run closed, with its kinds, the count of runs that named it, `pattern=yes` at
`PATTERN_RUNS` runs or more, the run IDs, and each run's `why` under it.

Between the two is a refusals section (homelab#4526): what the tool gateway refused the runs.
The board lists each refused request on the run's item, under the item's own `wanted` (not
its result's), with the run, the gateway's name for the capability, the target, the run's
reason and the time. The section prints, per stage and capability, the count of runs and
their IDs, and each request's target and reason under it; then one line a capability across
stages with the same `pattern` rule. The gateway's capabilities (`rollout-restart`) are not
the result's (`run-code`), so they have lines of their own (`refused=`, `gateway=`).

A grants section follows the refusals (homelab#4534): what the tool gateway let the runs do.
The board lists its copy of each grant on the run's item, under `grants`. The section prints,
per stage and capability, the count of grants, the runs, the minutes they were held in all and
how they ended (`ends=`: `expired`, `claim-ended`, `revoked`, or `open`), and each grant's own
under it with its target and justification. A grant is in the week the board recorded it in.

It runs on pilot as `core`, by hand or from a later report (#3259), and only prints: it
writes nothing to the board or anywhere else. Without the board (`--no-board`, or a board
that does not answer) the counts are printed with no `why`, and no `where`, and the refusals
and the grants, which only the board has, are `refused=unavailable` and `granted=unavailable`.
"""

import json
import re
import subprocess
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

# A capability asked for by this many runs in the window is a pattern retro answers.
PATTERN_RUNS = 3
# A `why` is printed on one line of at most this many characters.
WHY_CHARS = 160


@dataclass(frozen=True)
class RunWants:
    """One `event=run` line: its run, item and stage, the `capability:effect` pairs it named
    and the `kind:cost` pairs of its friction, each in the line's order."""

    run: str
    item: str
    stage: str
    wants: tuple[tuple[str, str], ...]
    friction: tuple[tuple[str, str], ...] = ()


def fields(line: str) -> dict[str, str]:
    """The `key=value` words of a journal line. A prefix journalctl adds (time, host, unit)
    has no `=` and is skipped."""
    said: dict[str, str] = {}
    for word in line.split():
        key, sep, value = word.partition("=")
        if sep and key and key not in said:
            said[key] = value
    return said


def parse_wanted(value: str) -> tuple[tuple[str, str], ...]:
    """`run-code:slower,metrics:blocked` as pairs; a malformed entry is left out."""
    pairs = []
    for entry in value.split(","):
        capability, sep, effect = entry.partition(":")
        if sep and capability and effect:
            pairs.append((capability, effect))
    return tuple(pairs)


def parse_friction(value: str) -> tuple[tuple[str, str], ...]:
    """`slow:minutes,toil:wrong-turn` as `(kind, cost)` pairs: the shape of `wanted`, read
    the same way, so a malformed entry is left out."""
    return parse_wanted(value)


def runs(lines: Iterable[str]) -> list[RunWants]:
    """Every `event=run` line, with or without `wanted`. A run is counted once, at its first
    line: the runner writes one a run, and a journal read twice must not count it twice."""
    found: list[RunWants] = []
    seen: set[str] = set()
    for line in lines:
        said = fields(line)
        if said.get("event") != "run" or not said.get("run") or said["run"] in seen:
            continue
        seen.add(said["run"])
        found.append(
            RunWants(
                said["run"],
                said.get("item", ""),
                said.get("stage", "-"),
                parse_wanted(said.get("wanted", "")),
                parse_friction(said.get("friction", "")),
            )
        )
    return found


def one_line(text: str, limit: int = WHY_CHARS) -> str:
    """A `why` on one line: whitespace and control characters made single spaces, cut."""
    flat = re.sub(r"[\s\x00-\x1f\x7f]+", " ", text).strip()
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def whys(items: Iterable[dict[str, Any]]) -> dict[str, dict[str, list[str]]]:
    """For each item whose result names `wanted`: the item's ID, then `capability:effect`, then
    the `why` texts the result gave for it. An item's result is its closing run's, so the
    report takes a why only for the run the item's last claim names, when the item says."""
    found: dict[str, dict[str, list[str]]] = {}
    for item in items:
        result = item.get("result")
        wanted = result.get("wanted") if isinstance(result, dict) else None
        if not isinstance(wanted, list) or not isinstance(item.get("id"), str):
            continue
        by_want: dict[str, list[str]] = {}
        for want in wanted:
            if not isinstance(want, dict):
                continue
            key = f"{want.get('capability')}:{want.get('effect')}"
            why = want.get("why")
            by_want.setdefault(key, []).append(one_line(why) if isinstance(why, str) else "")
        found[item["id"]] = by_want
    return found


def _closer(item: dict[str, Any]) -> str | None:
    """The run of an item's last claim: the run that closed it. None when the item does not
    list its claims."""
    claims = item.get("claims")
    if not isinstance(claims, list) or not claims or not isinstance(claims[-1], dict):
        return None
    run = claims[-1].get("run")
    return run if isinstance(run, str) else None


def report(found: list[RunWants], items: list[dict[str, Any]] | None, since: datetime) -> list[str]:
    """The report's lines. `items` None is a report without the board: no `why`."""
    closers = {item["id"]: _closer(item) for item in items or [] if isinstance(item.get("id"), str)}
    texts = whys(items or [])
    asking = [run for run in found if run.wants]
    lines = [f"wanted since={since.isoformat(timespec='seconds')} runs={len(found)} with_wanted={len(asking)}"]
    if items is None:
        lines.append("whys=unavailable")
    # stage → capability:effect → run IDs, each in the order first seen.
    table: dict[str, dict[str, list[str]]] = {}
    for run in asking:
        for capability, effect in run.wants:
            ids = table.setdefault(run.stage, {}).setdefault(f"{capability}:{effect}", [])
            if run.run not in ids:
                ids.append(run.run)
    by_run = {run.run: run for run in asking}
    for stage in sorted(table):
        for want in sorted(table[stage], key=lambda want: (-len(table[stage][want]), want)):
            ids = table[stage][want]
            lines.append(f"stage={stage} want={want} runs={len(ids)} ids={','.join(ids)}")
            if items is None:
                continue
            for run_id in ids:
                item_id = by_run[run_id].item
                closer = closers.get(item_id)
                said = texts.get(item_id, {}).get(want) if closer in (None, run_id) else None
                if said:
                    lines.extend(f"  {run_id}: {why or '(no why)'}" for why in said)
                else:
                    lines.append(f"  {run_id}: (no why on the board)")
    # capability → the runs that asked for it, in any stage and with either effect.
    capabilities: dict[str, list[RunWants]] = {}
    for run in asking:
        for capability in dict.fromkeys(capability for capability, _ in run.wants):
            capabilities.setdefault(capability, []).append(run)
    for capability in sorted(capabilities, key=lambda name: (-len(capabilities[name]), name)):
        asked = capabilities[capability]
        stages = ",".join(sorted({run.stage for run in asked}))
        pattern = "yes" if len(asked) >= PATTERN_RUNS else "no"
        lines.append(f"capability={capability} runs={len(asked)} stages={stages} pattern={pattern} ids={','.join(run.run for run in asked)}")
    return lines


@dataclass(frozen=True)
class Refusal:
    """A request of a run that the tool gateway refused, as the board lists it on the item the
    run held. `stage` is the item's kind; `said` is its target and the run's reason, one line."""

    run: str
    stage: str
    capability: str
    said: str


def _since(at: Any, since: datetime) -> bool:
    """Whether a refusal's time is in the window. One whose time can't be read counts."""
    try:
        return datetime.fromisoformat(at) >= since
    except (TypeError, ValueError):
        return True


def refusals(items: Iterable[dict[str, Any]], since: datetime) -> list[Refusal]:
    """The refusals the board lists on the items since `since`: an item that is still open may
    list a run of long before. An entry that is not the gateway's, or names no run or no
    capability, is left out."""
    found: list[Refusal] = []
    for item in items:
        listed = item.get("wanted")
        for entry in listed if isinstance(listed, list) else []:
            if not isinstance(entry, dict) or entry.get("from") != "gateway" or not _since(entry.get("at"), since):
                continue
            run, capability = entry.get("run"), entry.get("capability")
            if not (isinstance(run, str) and run and isinstance(capability, str) and capability):
                continue
            texts = [one_line(text) for text in (entry.get("target"), entry.get("reason")) if isinstance(text, str)]
            found.append(Refusal(run, str(item.get("kind") or "-"), capability, ": ".join(text for text in texts if text)))
    return found


def refusals_report(items: list[dict[str, Any]] | None, since: datetime) -> list[str]:
    """The refusals section's lines (homelab#4526). A run counts once for a capability, however
    often it asked. `items` None is a report without the board, which alone has them."""
    header = f"refusals since={since.isoformat(timespec='seconds')}"
    if items is None:
        return [header, "refused=unavailable"]
    found = refusals(items, since)
    # stage → capability → run → what it asked, each in the order first seen.
    table: dict[str, dict[str, dict[str, list[str]]]] = {}
    # capability → the runs it was refused, in any stage, each with its stage.
    capabilities: dict[str, dict[str, str]] = {}
    for refusal in found:
        said = table.setdefault(refusal.stage, {}).setdefault(refusal.capability, {}).setdefault(refusal.run, [])
        if refusal.said not in said:
            said.append(refusal.said)
        capabilities.setdefault(refusal.capability, {}).setdefault(refusal.run, refusal.stage)
    lines = [f"{header} requests={len(found)} with_refusals={len({refusal.run for refusal in found})}"]
    for stage in sorted(table):
        for capability in sorted(table[stage], key=lambda name: (-len(table[stage][name]), name)):
            by_run = table[stage][capability]
            lines.append(f"stage={stage} refused={capability} runs={len(by_run)} ids={','.join(by_run)}")
            for run_id, said in by_run.items():
                lines.extend(f"  {run_id}: {text or '(no reason on the board)'}" for text in said)
    for capability in sorted(capabilities, key=lambda name: (-len(capabilities[name]), name)):
        asked = capabilities[capability]
        pattern = "yes" if len(asked) >= PATTERN_RUNS else "no"
        lines.append(f"gateway={capability} runs={len(asked)} stages={','.join(sorted(set(asked.values())))} pattern={pattern} ids={','.join(asked)}")
    return lines


@dataclass(frozen=True)
class Grant:
    """What the tool gateway let a run do, from the board's copy on the item the run held.
    `stage` is the item's kind; `held` the time from its record to its end, or to now; `end`
    how it ended, or `open`; `said` its target and justification, one line."""

    run: str
    stage: str
    capability: str
    held: timedelta
    end: str
    said: str


def _time(at: Any) -> datetime | None:
    """A time the board gave, or None when it is not one with a UTC offset."""
    try:
        when = datetime.fromisoformat(at)
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else None


def grants(items: Iterable[dict[str, Any]], since: datetime, now: datetime) -> list[Grant]:
    """The grants the board recorded since `since`. One from before is left out even when it
    ended later, so two weeks never count it twice. So is an entry that names no run or no
    capability, or whose record or expiry can't be read: it has no time held.

    A grant ends when the gateway marked it ended (`ended_at`), else when the operator revoked
    it (`revoked_at`), else at its expiry. One the operator revoked is `revoked` whatever the
    gateway says of it, as in the board's own `state`."""
    found: list[Grant] = []
    for item in items:
        listed = item.get("grants")
        for entry in listed if isinstance(listed, list) else []:
            if not isinstance(entry, dict):
                continue
            run, capability = entry.get("run"), entry.get("capability")
            recorded, expires = _time(entry.get("recorded_at")), _time(entry.get("expires"))
            if not (isinstance(run, str) and run and isinstance(capability, str) and capability):
                continue
            if recorded is None or expires is None or recorded < since:
                continue
            ended, revoked_at = entry.get("ended"), _time(entry.get("revoked_at"))
            if revoked_at is not None:
                end = "revoked"
            elif isinstance(ended, str) and ended:
                end = ended
            else:
                end = "open" if now < expires else "expired"
            until = _time(entry.get("ended_at")) or revoked_at or min(expires, now)
            # The board may get a grant only after its expiry: it was held for no time it knows.
            held = max(until - recorded, timedelta())
            texts = [one_line(text) for text in (entry.get("target"), entry.get("justification")) if isinstance(text, str)]
            found.append(Grant(run, str(item.get("kind") or "-"), capability, held, end, ": ".join(text for text in texts if text)))
    return found


def _minutes(held: timedelta) -> str:
    return f"{held.total_seconds() / 60:.1f}"


def grants_report(items: list[dict[str, Any]] | None, since: datetime, now: datetime) -> list[str]:
    """The grants section's lines (homelab#4534). `items` None is a report without the board,
    which alone has them."""
    header = f"grants since={since.isoformat(timespec='seconds')}"
    if items is None:
        return [header, "granted=unavailable"]
    found = grants(items, since, now)
    # stage → capability → its grants, in the order first seen.
    table: dict[str, dict[str, list[Grant]]] = {}
    for grant in found:
        table.setdefault(grant.stage, {}).setdefault(grant.capability, []).append(grant)
    lines = [f"{header} grants={len(found)} with_grants={len({grant.run for grant in found})}"]
    for stage in sorted(table):
        for capability in sorted(table[stage], key=lambda name: (-len(table[stage][name]), name)):
            given = table[stage][capability]
            ids = list(dict.fromkeys(grant.run for grant in given))
            held = _minutes(sum((grant.held for grant in given), timedelta()))
            counts = Counter(grant.end for grant in given)
            ends = ",".join(f"{end}:{counts[end]}" for end in sorted(counts, key=lambda end: (-counts[end], end)))
            lines.append(
                f"stage={stage} granted={capability} grants={len(given)} runs={len(ids)} held_minutes={held} ends={ends} ids={','.join(ids)}"
            )
            lines.extend(f"  {grant.run}: {grant.end} held_minutes={_minutes(grant.held)} {grant.said or '(no target on the board)'}" for grant in given)
    return lines


def places(items: Iterable[dict[str, Any]]) ->dict[str, list[tuple[str, str, str | None]]]:
    """For each item whose result names `friction`: the item's ID, then each entry as
    `(where, kind, why)`, `where` and `why` cut to one line, `why` None when the entry has
    none. An entry with no `where` text is left out."""
    found: dict[str, list[tuple[str, str, str | None]]] = {}
    for item in items:
        result = item.get("result")
        friction = result.get("friction") if isinstance(result, dict) else None
        if not isinstance(friction, list) or not isinstance(item.get("id"), str):
            continue
        entries: list[tuple[str, str, str | None]] = []
        for cost in friction:
            if not isinstance(cost, dict) or not isinstance(cost.get("where"), str):
                continue
            where = one_line(cost["where"])
            why = cost.get("why")
            if where:
                entries.append((where, str(cost.get("kind")), one_line(why) if isinstance(why, str) and why.strip() else None))
        found[item["id"]] = entries
    return found


def friction_report(found: list[RunWants], items: list[dict[str, Any]] | None, since: datetime) -> list[str]:
    """The friction section's lines (homelab#3982). `items` None is a report without the
    board: the per-stage counts only, no `where` and no `why`."""
    naming = [run for run in found if run.friction]
    lines = [f"friction since={since.isoformat(timespec='seconds')} runs={len(found)} with_friction={len(naming)}"]
    if items is None:
        lines.append("whys=unavailable")
    # stage → kind:cost → run IDs, each in the order first seen, as the wanted lines.
    table: dict[str, dict[str, list[str]]] = {}
    for run in naming:
        for kind, cost in run.friction:
            ids = table.setdefault(run.stage, {}).setdefault(f"{kind}:{cost}", [])
            if run.run not in ids:
                ids.append(run.run)
    for stage in sorted(table):
        for pair in sorted(table[stage], key=lambda pair: (-len(table[stage][pair]), pair)):
            ids = table[stage][pair]
            lines.append(f"stage={stage} friction={pair} runs={len(ids)} ids={','.join(ids)}")
    if items is None:
        return lines
    # where → its kinds, the runs that named it and each run's whys, in the order first seen.
    # An item's result is its closing run's, so a run takes its item's entries only when the
    # item's last claim names it (the `_closer` rule).
    closers = {item["id"]: _closer(item) for item in items if isinstance(item.get("id"), str)}
    entries = places(items)
    kinds: dict[str, list[str]] = {}
    named: dict[str, dict[str, list[str | None]]] = {}
    for run in naming:
        if closers.get(run.item, run.run) not in (None, run.run):
            continue
        for where, kind, why in entries.get(run.item, []):
            if kind not in kinds.setdefault(where, []):
                kinds[where].append(kind)
            named.setdefault(where, {}).setdefault(run.run, []).append(why)
    for where in sorted(named, key=lambda where: (-len(named[where]), where)):
        by_run = named[where]
        pattern = "yes" if len(by_run) >= PATTERN_RUNS else "no"
        lines.append(
            f"where={json.dumps(where, ensure_ascii=False)} kind={','.join(sorted(kinds[where]))} runs={len(by_run)} pattern={pattern} ids={','.join(by_run)}"
        )
        for run_id, said in by_run.items():
            lines.extend(f"  {run_id}: {why or '(no why on the board)'}" for why in said)
    return lines


def journal(since: datetime, unit: str = "factory-tick") -> list[str]:
    """The tick's journal since `since`, messages only, as `core` reads it."""
    done = subprocess.run(
        ["journalctl", "--user", "-u", unit, "--since", f"{since.astimezone(UTC):%Y-%m-%d %H:%M:%S} UTC", "--output", "cat", "--no-pager"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.splitlines()

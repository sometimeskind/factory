"""The subscription's usage windows, as Claude Code reports them (#3240).

A session's stream carries one `rate_limit_event`, near its start, with how much of the
5-hour and of the weekly window is used (`unifiedWindows`, a share from 0 to 1 in whole
points). Nothing documents it; `claude_code.ending` reads the same event for a limit end.
A run's own stream is therefore no reading of where the window stands when the run ends,
and the operator's sessions move the window too. So the tick asks: `probe` is a one-word
Haiku session with no tools, as the pipeline user `factory` with the runs' token, so it reads
the account the runs use (#3248). `core` reaches `factory` only through the root wrapper,
whose `probe` verb holds the whole command line (ucore/factory/factory-run.sh).

A reading is used twice. The dispatcher's `usage-share` gate holds every start while the
5-hour window is at or above `five_hour_share`, or the weekly one at or above
`seven_day_share` (dispatcher.py). And a run's `event=run` line carries the reading taken
before its start and the one taken when it was collected, so the window's points per run
and per dollar can be read by stage and model (runner.py).

`usage.json` in the state directory holds the last reading. It saves a probe while the gate
is closed: one per `usage_reading_minutes`, not one a tick.

A tick probes once at most (`once`): the runs it collects and the start it makes share the
reading, and each probe has one `event=usage-probe` line with what it read and what it cost.

The factory's own points (#3753): the reading is the account's, sessions included, so the
factory keeps a ledger of what its own runs spent, `own-usage.json` in the state directory.
Each collected run with a reading before its start and one at its end adds its points of
each window (`run_points`) to the window they fell in, keyed by that window's reset time in
the end reading (`spend`). A window that has started again starts at zero. A run's points
include whatever an operator session or another run spent at the same time: that overcounts,
which stops the factory early rather than late. The dispatcher's `own-share` gate reads it.

A usage reset can come before the window ends, and the window's end time then need not move
(homelab#4281). So every fresh reading, a start's or a collected run's, lowers an entry that
is above it to the reading (`capped`), and the next runs add to that. While `own-share` holds
every start there is soon no run to collect either, so the tick takes a reading for it, one
per `usage_reading_minutes`. A probe with no answer changes nothing.
"""

import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

READING_FILE = "usage.json"
# The factory's own points per window (#3753).
OWN_FILE = "own-usage.json"
# The tick probes once at most (`once`), and its cap (factory-tick.service) counts this
# bound in (#3352). A probe takes about 5 s. The wrapper kills the
# session after 10 s (and 2 more for a kill); this bounds the call, sudo included. One that
# runs out of time is no reading: the gate is closed until the next tick.
PROBE_SECONDS = 15
# The wrapper's verb takes no arguments: the session's command line is the wrapper's.
PROBE_ARGV = ("sudo", "-n", "/usr/local/libexec/factory/factory-run", "probe")


@dataclass(frozen=True)
class Reading:
    # Shares of the windows that are used, 0 to 1.
    five_hour: float
    seven_day: float
    # When the 5-hour window starts again. A reading from before it says nothing after it.
    five_hour_resets: datetime | None
    at: datetime
    # The same for the weekly window.
    seven_day_resets: datetime | None = None
    # What the probe that took it cost, API-equivalent. Logged, never stored.
    cost_usd: float | None = field(default=None, compare=False)

    def fresh(self, now: datetime, max_age: timedelta) -> bool:
        if any(resets is not None and now >= resets for resets in (self.five_hour_resets, self.seven_day_resets)):
            return False
        return timedelta(0) <= now - self.at < max_age

    def over(self, five_hour_share: float, seven_day_share: float) -> bool:
        return self.five_hour >= five_hour_share or self.seven_day >= seven_day_share


Probe = Callable[[datetime], Reading | None]


class Unreadable(Exception):
    """usage.json is there and could not be read or parsed."""


def _share(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 10:
        raise ValueError(value)
    return float(value)


def _time(value: Any) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return datetime.fromtimestamp(value, UTC)


def parse(stream: bytes, now: datetime) -> Reading | None:
    """The reading of a stream-json session's first `rate_limit_event` that has both windows,
    with the session's cost from its `result` event; None without such an event."""
    reading: Reading | None = None
    cost: float | None = None
    for line in stream.decode("utf-8", "replace").splitlines():
        try:
            event = json.loads(line)
            if not isinstance(event, dict):
                continue
            if event.get("type") == "result":
                said = event.get("total_cost_usd")
                if not isinstance(said, bool) and isinstance(said, (int, float)) and said >= 0:
                    cost = float(said)
            elif event.get("type") == "rate_limit_event" and reading is None:
                windows = event["rate_limit_info"]["unifiedWindows"]
                reading = Reading(
                    _share(windows["five_hour"]["utilization"]),
                    _share(windows["seven_day"]["utilization"]),
                    _time(windows["five_hour"].get("resetsAt")),
                    now,
                    _time(windows["seven_day"].get("resetsAt")),
                )
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError):
            continue
    return None if reading is None else replace(reading, cost_usd=cost)


def probe(now: datetime) -> Reading | None:
    """Ask Claude Code where the windows stand, through the wrapper's `probe` verb: as
    `factory`, in an empty directory with no settings, no tools and no stdin, and nothing of
    it is kept. None when it did not say: the wrapper refused or is not installed, no login,
    no answer in time, a release that no longer sends the event."""
    try:
        done = subprocess.run(
            PROBE_ARGV,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=PROBE_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return parse(done.stdout, now)


def once(probe: Probe, line: Callable[..., None]) -> Probe:
    """A tick's probe: asked once, however many runs the tick collects and whatever it
    starts, so the probes take one PROBE_SECONDS of the tick at most. The one that is made
    has an `event=usage-probe` line: the windows it read, or `usage=unknown`, and its cost."""
    answers: list[Reading | None] = []

    def asked(now: datetime) -> Reading | None:
        if not answers:
            reading = probe(now)
            answers.append(reading)
            said = points(reading) or {"usage": "unknown"}
            if reading is not None and reading.cost_usd is not None:
                said["cost_usd"] = f"{reading.cost_usd:.4f}"
            line(event="usage-probe", **said)
        return answers[0]

    return asked


def as_json(reading: Reading) -> dict[str, Any]:
    def iso(when: datetime | None) -> str | None:
        return None if when is None else when.isoformat()

    return {
        "five_hour": reading.five_hour,
        "seven_day": reading.seven_day,
        "five_hour_resets": iso(reading.five_hour_resets),
        "seven_day_resets": iso(reading.seven_day_resets),
        "at": reading.at.isoformat(),
    }


def from_json(data: Any) -> Reading:
    """Raises ValueError, KeyError or TypeError on anything that is not a reading."""

    def when(text: Any) -> datetime | None:
        return None if text is None else datetime.fromisoformat(text)

    return Reading(
        _share(data["five_hour"]),
        _share(data["seven_day"]),
        when(data["five_hour_resets"]),
        datetime.fromisoformat(data["at"]),
        when(data.get("seven_day_resets")),
    )


def load(path: Path) -> Reading | None:
    """The stored reading, or None when there is none yet."""
    try:
        return from_json(json.loads(path.read_text()))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise Unreadable from exc


def store(path: Path, reading: Reading) -> None:
    """Written whole and renamed, so the next tick never reads half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".tmp")
    partial.write_text(json.dumps(as_json(reading)))
    os.replace(partial, path)


def points(reading: Reading | None) -> dict[str, str]:
    """A reading as two fields of a log line, in whole points of each window."""
    if reading is None:
        return {}
    return {"w5": str(round(reading.five_hour * 100)), "w7": str(round(reading.seven_day * 100))}


@dataclass(frozen=True)
class Spent:
    """The factory's own points in one window, and when that window starts again."""

    points: int = 0
    resets: datetime | None = None

    def at(self, now: datetime) -> int:
        """The points while their window is the current one; zero once it has started again,
        and zero for points whose window is not known."""
        return self.points if self.resets is not None and now < self.resets else 0


@dataclass(frozen=True)
class Own:
    """The ledger of the factory's own points (#3753), one entry a window."""

    five_hour: Spent = Spent()
    seven_day: Spent = Spent()

    def at(self, now: datetime) -> tuple[int, int]:
        """The own points in the current 5-hour and weekly window."""
        return self.five_hour.at(now), self.seven_day.at(now)


def run_points(start: Reading, end: Reading) -> tuple[int, int]:
    """The points of the 5-hour and the weekly window a run spent, from the reading before its
    start and the one at its end. A window that started again during the run (the start's
    reset time had passed at the end, or the end reads lower) counts the end reading: that is
    what is known to be used since."""

    def spent(before: float, after: float, resets: datetime | None) -> int:
        first, last = round(before * 100), round(after * 100)
        restarted = last < first or (resets is not None and end.at >= resets)
        return last if restarted else last - first

    return (
        spent(start.five_hour, end.five_hour, start.five_hour_resets),
        spent(start.seven_day, end.seven_day, start.seven_day_resets),
    )


def _add(spent: Spent, points: int, resets: datetime | None, at: datetime) -> Spent:
    """`points` added to the window the end reading at `at` was in: the ledger's entry while
    that window is still going, else a new entry from zero. An end reading that does not say
    when its window starts again adds to the ledger's entry while it is current, and to
    nothing otherwise: points with no reset time would never go back to zero."""
    current = spent.at(at)
    if resets is None:
        return Spent(current + points, spent.resets) if spent.resets is not None and at < spent.resets else spent
    return Spent(current + points, resets)


def capped(own: Own, reading: Reading) -> Own:
    """The ledger with no entry above the account's reading of its window (homelab#4281): the
    factory's share can't be more than the whole. An entry is above it after a usage reset
    given before the window's end, which its end time need not show. A lowered entry takes the
    reading's end time when it says one. An entry whose window has ended counts zero already
    and is left alone, and so is one at or under the reading."""

    def cap(spent: Spent, share: float, resets: datetime | None) -> Spent:
        used = round(share * 100)
        return Spent(used, resets or spent.resets) if spent.at(reading.at) > used else spent

    return Own(
        cap(own.five_hour, reading.five_hour, reading.five_hour_resets),
        cap(own.seven_day, reading.seven_day, reading.seven_day_resets),
    )


def spend(own: Own, start: Reading, end: Reading) -> Own:
    """The ledger after one more collected run, never above the run's end reading."""
    five_hour, seven_day = run_points(start, end)
    added = Own(
        _add(own.five_hour, five_hour, end.five_hour_resets, end.at),
        _add(own.seven_day, seven_day, end.seven_day_resets, end.at),
    )
    return capped(added, end)


def _spent_json(spent: Spent) -> dict[str, Any]:
    return {"points": spent.points, "resets": None if spent.resets is None else spent.resets.isoformat()}


def _spent_from_json(data: Any) -> Spent:
    points, resets = data["points"], data["resets"]
    if isinstance(points, bool) or not isinstance(points, int) or points < 0:
        raise ValueError(points)
    when = None if resets is None else datetime.fromisoformat(resets)
    if when is not None and when.tzinfo is None:
        raise ValueError(resets)
    return Spent(points, when)


def load_own(path: Path) -> Own:
    """The ledger; an empty one when there is none yet. Raises Unreadable when the file is
    there and can't be read or parsed: rewriting it would lift the gate."""
    try:
        data = json.loads(path.read_text())
        return Own(_spent_from_json(data["five_hour"]), _spent_from_json(data["seven_day"]))
    except FileNotFoundError:
        return Own()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise Unreadable from exc


def store_own(path: Path, own: Own) -> None:
    """Written whole and renamed, as `store`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".tmp")
    partial.write_text(json.dumps({"five_hour": _spent_json(own.five_hour), "seven_day": _spent_json(own.seven_day)}))
    os.replace(partial, path)


def own_points(own: Own, now: datetime) -> dict[str, str]:
    """The own points of each window as two fields of a log line."""
    five_hour, seven_day = own.at(now)
    return {"own_w5": str(five_hour), "own_w7": str(seven_day)}

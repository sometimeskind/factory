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

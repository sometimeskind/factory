"""What a `health` run has that no other stage's run does (homelab#4674).

The reconciler writes one `health` item a UTC day, keyed `health:<YYYY-MM-DD>`
(`reconciler.decide_daily`), and a run judges the cluster's health for that day.

- **The item's day** (`day`, `past`). A run is started for the current day's item alone: an
  older day's is closed by the reconciler (`PAST_DAY`), and one that a run gave back since the
  reconciler's read is passed over by the dispatcher. A missed day is not caught up.
- **What it reads** (`prestep`). homelab's pre-step (`ucore/factory/factory-prestep.sh`) runs as
  `core` before the run and leaves two files in `presteps/health/` of the factory's state
  directory: what the remediation menu did, and what the catalogue's scripts said. Each says when
  it was written (`at`), and only one written on the item's own UTC day goes into the kit, under
  `prestep/`. The run's manifest says of each whether it is there, and why not, so the run can
  report a missing one as a finding.
"""

import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

STAGE = "health"
KEY = re.compile(r"health:([0-9]{4}-[0-9]{2}-[0-9]{2})")
# Why an older day's item is closed (the reconciler) or passed over (the dispatcher).
PAST_DAY = "past-day"
# The pre-step's directory under the factory's state directory, and its files.
PRESTEP_DIR = Path("presteps") / STAGE
PRESTEP_FILES = ("remediation.json", "health.json")
# Where they are in the kit.
KIT_DIR = "prestep"
# A larger file is left out: the kit as a whole may be 8 MiB (runner.KIT_MAX_BYTES).
FILE_MAX_BYTES = 3 * 1024 * 1024
# What became of a file, as the run's manifest says it.
IN_KIT, MISSING, OTHER_DAY, UNREADABLE, TOO_LARGE = "in-kit", "missing", "other-day", "unreadable", "too-large"


def day(item: dict[str, Any]) -> date | None:
    """The UTC day a `health` item is for, from its key; None for a key that names none."""
    key = item.get("key")
    found = KEY.fullmatch(key) if isinstance(key, str) else None
    try:
        return date.fromisoformat(found[1]) if found else None
    except ValueError:
        return None


def past(item: dict[str, Any], now: datetime) -> bool:
    """Whether the item is a `health` item of a UTC day before `now`'s."""
    of = day(item)
    return of is not None and of < now.astimezone(UTC).date()


def _read(path: Path, of: date | None) -> tuple[bytes, str]:
    """A pre-step file's content and what became of it; the content counts only with IN_KIT."""
    try:
        with path.open("rb") as handle:
            data = handle.read(FILE_MAX_BYTES + 1)
    except FileNotFoundError:
        return b"", MISSING
    except OSError:
        return b"", UNREADABLE
    if len(data) > FILE_MAX_BYTES:
        return b"", TOO_LARGE
    try:
        written = datetime.fromisoformat(json.loads(data)["at"])
    except (ValueError, KeyError, TypeError):
        return b"", UNREADABLE
    if written.tzinfo is None:
        return b"", UNREADABLE
    return data, IN_KIT if written.astimezone(UTC).date() == of else OTHER_DAY


def prestep(directory: Path, of: date | None) -> tuple[dict[str, bytes], dict[str, str]]:
    """The pre-step's files in `directory` that were written on the UTC day `of`, by name, and
    what became of each of PRESTEP_FILES. Nothing here raises: a file that can't be used is left
    out, and the run says so."""
    files, states = {}, {}
    for name in PRESTEP_FILES:
        data, states[name] = _read(directory / name, of)
        if states[name] == IN_KIT:
            files[name] = data
    return files, states

"""A ticket: what the runner keeps about an issue's `work` runs between them (#3001).

The `work` stage is ticket-long: one agent takes an issue from its first pull request to its
last, and each of its runs ends with a pull request handed over. Between two runs the run's
directory stays parked on pilot (`factory-run park`), with the clone and Claude Code's
session, and the next run of the ticket starts in it: with `--resume`, or with a new session
when `[runner] continuation` puts the ticket in the `handoff` arm (`arm`, homelab#3693). This
file is what finds that directory again:

    ~/.local/state/factory/tickets/<owner>__<repo>__<number>.json
    {"issue": {"repo": …, "number": …},
     "home": "<the run whose directory the ticket's runs use>",
     "session_id": "<Claude Code's session in it>",
     "pull_requests": [{"repo": …, "number": …}],     # what the ticket's runs closed with
     "runs": 3, "points": 12, "cost_usd": 4.31,       # the 5-hour window's points, and dollars
     "tokens_in": 812, "tokens_out": 90311,           # the runs' tokens, summed (#3692): fresh
     "cache_read": 6120544, "cache_write": 402117,    # input, output, and the prompt cache's
     "handoff": "…", "handoff_run": "<run>"}           # the latest run's note for the next (#3693)

A run's item names its ticket: an issue's `work` item by `fields.issue`, a continuation item
by its pull request, which an earlier run of the ticket closed with. A continuation item no
ticket knows (pilot was rebuilt, or the state deleted) has none, and its run is an ordinary
one: started fresh and removed at its end.

All of it can be deleted. The next run then starts fresh, and `git_work.py start` takes the
branch from the remote. Nothing here is a credential.
"""

import json
import os
import re
from pathlib import Path
from typing import Any

DIR = "tickets"
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")


def _named(value: object) -> tuple[str, int] | None:
    if not isinstance(value, dict):
        return None
    repo, number = value.get("repo"), value.get("number")
    if isinstance(repo, str) and _REPO.fullmatch(repo) and isinstance(number, int) and not isinstance(number, bool) and number > 0:
        return repo, number
    return None


def _path(directory: Path, issue: tuple[str, int]) -> Path:
    return directory / f"{issue[0].replace('/', '__')}__{issue[1]}.json"


def every(directory: Path) -> list[dict[str, Any]]:
    """Each ticket that can be read. One that can't is skipped: its next run starts fresh."""
    found = []
    for path in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        try:
            ticket = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(ticket, dict) and _named(ticket.get("issue")) and _path(directory, _named(ticket["issue"])) == path:
            found.append(ticket)
    return found


def of(directory: Path, item: dict[str, Any]) -> dict[str, Any] | None:
    """The ticket of a `work` item: the issue's (new when it has none yet), or the one whose
    run closed with the continuation item's pull request. None for any other item."""
    fields = item.get("fields") or {}
    if item.get("kind") != "work":
        return None
    issue = _named(fields.get("issue"))
    if issue is not None:
        for ticket in every(directory):
            if _named(ticket["issue"]) == issue:
                return ticket
        return {"issue": {"repo": issue[0], "number": issue[1]}, "pull_requests": [], "runs": 0, "points": 0, "cost_usd": 0.0}
    pull_request = _named(fields)
    claim = [ticket for ticket in every(directory) if pull_request is not None and pull_request in [_named(one) for one in ticket.get("pull_requests", [])]]
    # Two tickets that name one pull request: neither is trusted with it.
    return claim[0] if len(claim) == 1 else None


def keep(directory: Path, ticket: dict[str, Any]) -> None:
    issue = _named(ticket["issue"])
    assert issue is not None
    directory.mkdir(parents=True, exist_ok=True)
    path = _path(directory, issue)
    partial = path.with_suffix(".tmp")
    partial.write_text(json.dumps(ticket, indent=1, sort_keys=True))
    os.replace(partial, path)


def drop(directory: Path, ticket: dict[str, Any]) -> None:
    issue = _named(ticket["issue"])
    if issue is not None:
        _path(directory, issue).unlink(missing_ok=True)


def ended(
    ticket: dict[str, Any],
    run_id: str | None,
    session_id: str | None,
    close: Any,
    points: int,
    cost_usd: float | None,
    tokens: dict[str, int | None] | None = None,
    handoff: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """The ticket after one more of its runs: where it is parked, and what it has used.
    `run_id` is the run whose directory is the ticket's home, or None for a run on silhouette,
    which leaves no directory: the home stays what it was. `tokens` are the run's token
    counts by name (`tokens_in`, `cache_read`, …); the ticket keeps the sum of each, and a
    count the run did not have adds nothing, as a missing cost. `handoff` is the run's own ID
    and the note it left for the next run (homelab#3693): the ticket keeps the latest written,
    with the run that wrote it (`handoff_run`), so a run that wrote none (it hit its cap)
    leaves the one before."""
    after = dict(ticket)
    if handoff is not None:
        after["handoff_run"], after["handoff"] = handoff
    if run_id is not None:
        after.setdefault("home", run_id)
    after["session_id"] = session_id
    after["runs"] = int(ticket.get("runs", 0)) + 1
    after["points"] = int(ticket.get("points", 0)) + max(points, 0)
    after["cost_usd"] = round(float(ticket.get("cost_usd", 0.0)) + (cost_usd or 0.0), 2)
    for name, count in (tokens or {}).items():
        after[name] = int(ticket.get(name, 0)) + max(count or 0, 0)
    pull_request = _named(close.get("pr")) if isinstance(close, dict) else None
    known = [_named(one) for one in ticket.get("pull_requests", [])]
    if pull_request is not None and pull_request not in known:
        after["pull_requests"] = [*ticket.get("pull_requests", []), {"repo": pull_request[0], "number": pull_request[1]}]
    return after


def arm(continuation: str, ticket: dict[str, Any]) -> str:
    """How the ticket's next run in its parked directory goes on (homelab#3693): `resume` its
    session or `handoff` to a new one. `continuation` is `[runner] continuation`; under `split`
    the ticket's issue number picks the arm, an even one `resume` and an odd one `handoff`, so
    every run of one ticket is in the same arm."""
    if continuation != "split":
        return continuation
    issue = _named(ticket.get("issue"))
    return "resume" if issue is None or issue[1] % 2 == 0 else "handoff"


def window_points(fields: dict[str, Any]) -> int:
    """The points of the 5-hour window a run used, from its run line's fields. The window is
    one for every run and for the operator's own sessions, so this is the run's share only
    when nothing else ran. A window that began again during the run reads lower at the end:
    then the end is what is known to be used since."""
    try:
        start, end = int(fields["w5_start"]), int(fields["w5_end"])
    except (KeyError, ValueError, TypeError):
        return 0
    return end - start if end >= start else end

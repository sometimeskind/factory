"""What an `incident` run has that no other stage's run does (homelab#4070, chunk 13 of
homelab#3696).

The incident stage works a page: the board's Alertmanager hook writes an `incident` item per
alert group while its setting `FACTORY_BOARD_ALERT_STAGE` is `incident`, and an `assess` item
otherwise. The run never sees the board, as no run does, so what the board lets an incident
run do is spread over three places, and this module holds what the runner needs for them:

- **What it reads.** Its own item, with the page's `timeline` and `leads`, is `item.json` as
  for any run. `kit/incidents.json` (`others`) has the other pages: the open incident items,
  which it may fold into its own, and the last closed items of the same alert group.
- **What it may write.** `timeline` and `folds` are keys of `result.json` beside `close`,
  checked by result_check.py; the runner sends them with `add_timeline_entry` and `fold_page`.
  They are the factory's own, as a work run's `handoff` is: the board's schema has neither.
- **What pauses the factory.** `cause`, a key of the same kind (homelab#4678): the factory
  merge the run's diagnosis blames. With it the runner calls `pause_for_incident` before it
  writes the `work` item, and never without it: a page's `leads` pause nothing.
- **Its `work` item.** The board takes one from an incident run for an issue the run names
  (`write_work_item`'s `issue`), and its `result_schemas` serves no `work` for the stage
  (factory-board, `WORK_WRITERS` and `STAGE_WORK`). `schema` fills it in from the assess
  stage's, which is the same model without the issue, unless the board serves one.
"""

import copy
from typing import Any

STAGE = "incident"
KIT_FILE = "incidents.json"
# The other pages a run is shown, of each kind: the newest.
OTHERS_MAX = 20
FORMAT = (
    '; an incident run\'s has "timeline": [{"kind": "note" | "action" | "severity", "text": ...}]'
    ' and may have "folds": ["alert:<16 hex digits>"], and its `work` names its issue and gives'
    ' the close no field; with a `work` or the close handed-off it may have "cause":'
    ' {"repo": ..., "number": ..., "why": ...}, the factory merge it blames, which pauses the factory'
)
# What the board answers when an incident's pause stands, or one of the operator's or the
# reconciler's does (factory-board, `pause_for_incident`).
PAUSE_ANSWERS = frozenset({"paused", "added", "repeat", "already-paused"})


def schema(served: dict[str, Any], assess: dict[str, Any]) -> dict[str, Any]:
    """The incident stage's result schema as the board `served` it, with what the runner takes
    beside it: the assess stage's `work` with a required `issue`, and the `format` line."""
    out = copy.deepcopy(served)
    out["format"] = f"{served.get('format') or ''}{FORMAT}"
    if out.get("work") is None and assess.get("work") is not None:
        work = copy.deepcopy(assess["work"])
        # A ticket is a repo and a number, as a pull request is: spelled out, so nothing here
        # hangs on the names the board gives its definitions.
        work["properties"]["issue"] = {
            "type": "object",
            "additionalProperties": False,
            "required": ["repo", "number"],
            "properties": {"repo": copy.deepcopy(work["properties"]["repo"]), "number": {"type": "integer", "exclusiveMinimum": 0}},
        }
        work["required"] = [*work.get("required", ()), "issue"]
        out["work"] = work
    return out


def _page(item: dict[str, Any]) -> dict[str, Any]:
    fields = item.get("fields") or {}
    out = {
        "id": item.get("id"),
        "key": item.get("key"),
        "labels": (fields.get("alert") or {}).get("labels") or {},
        "created_at": item.get("created_at"),
        "timeline": item.get("timeline") or [],
    }
    if item.get("open"):
        return out | {"held": item.get("held_by") is not None}
    return out | {name: item.get(name) for name in ("closed_at", "resolution", "result")}


def others(items: list[dict[str, Any]], held: dict[str, Any]) -> dict[str, Any]:
    """`kit/incidents.json`: the pages beside the one the run holds. `open`: every other open
    `incident` item, held by another run or not. `earlier`: the closed items of the run's own
    alert group, under either stage that has worked pages. Each the newest OTHERS_MAX, newest
    first."""
    pages = [
        item for item in items
        if isinstance((item.get("fields") or {}).get("alert"), dict) and item.get("id") != held.get("id")
    ]
    still = [item for item in pages if item.get("open") and item.get("kind") == STAGE]
    earlier = [item for item in pages if not item.get("open") and item.get("key") is not None and item.get("key") == held.get("key")]
    return {
        "open": [_page(item) for item in sorted(still, key=lambda item: str(item.get("created_at")), reverse=True)[:OTHERS_MAX]],
        "earlier": [_page(item) for item in sorted(earlier, key=lambda item: str(item.get("closed_at")), reverse=True)[:OTHERS_MAX]],
    }

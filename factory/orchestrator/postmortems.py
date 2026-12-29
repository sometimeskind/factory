"""What a `postmortem` run has that no other stage's run does (homelab#4726, chunk 3 of
homelab#4569).

When a run closes an `incident` item, the board writes one `postmortem` item that names it
(`fields.incident`) and nothing else (factory-board#115). The run looks back at that incident
with a fresh context and never sees the board, as no run does. So the runner reads the incident
item for it, with the run's own token: the board lets a postmortem run `get_item` the one item
its own item names. The answer goes into the kit whole, as `kit/incident.json`: the page's
timeline and result, and on each claim what the tool gateway granted that run (`grants`) and
refused it (`wanted`). Those two are the board's copy of the gateway's records, which no run
writes, and the role audits the incident's actions from them.
"""

from typing import Any

STAGE = "postmortem"
KIT_FILE = "incident.json"


def incident_of(item: dict[str, Any]) -> str | None:
    """The ID of the incident item a `postmortem` item names, or None when it names none."""
    named = (item.get("fields") or {}).get("incident")
    return named if isinstance(named, str) and named else None

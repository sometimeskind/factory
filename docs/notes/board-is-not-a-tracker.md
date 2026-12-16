---
type: decision
description: "The board stays a small service of the factory's own, not a hosted tracker such as Linear, and does not grow into one (no projects, saved views, item edits or a second list): a tracker can't hold the four invariants the factory relies on, and a proxy that put them back would be the board without its table"
generated: { by: claude-code/claude-opus-5-5, at: 2026-12-16T12:20:00Z }
verified:
  - { by: claude-code/claude-opus-5-5, at: 2026-12-16T00:00:00Z }
---

# The board is not a tracker

Decided in homelab#3001 (2026-11), when a hosted tracker (Linear) was compared with the board
and rejected.

A tracker lacks four things the factory relies on (`sometimeskind/factory-board`):

- a tier that creates the operator's items but never edits or closes them (grants by column,
  its README's roles);
- commands rendered from typed, checked fields (`kinds.py`), not from a description any
  writer can change;
- atomic claims that expire (`migrations/0008_claims.sql`);
- one open item per stage and subject (`migrations/0001_items.sql`).

A proxy in front of a tracker that put those back would be the board minus its table, and the
items' text would sit on a service that can't be self-hosted.

So the board does not become one: no projects, no saved views, no editing an item, no second
list. Held in reserve, not planned: the board stays the record, with a one-way mirror into a
tracker as a view.

What relies on it: homelab#3090 (the board's own page and verbs), homelab#3223 (the
portability spike) and homelab#3898 (the board moves off the cluster).

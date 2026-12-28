---
type: decision
description: "A page never pauses the factory by itself: an incident run does, by naming in its result the factory merge its diagnosis shows to be the cause, and the reconciler lifts that pause on the board's checks; a lead matched on namespace and time is never enough"
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-28T21:45:00Z }
---

# An incident run pauses the factory, a page never does

Decided by the operator on the board item `5nsu35wm` (confirmed 2026-12-10), in the design of
the incident stage (homelab#3696). Built in homelab#4566; homelab#4678 switched it on.

- **A page alone pauses nothing.** The operator may not see one for hours, and a pause that
  waits for them can do more harm than the alert. The self-stop's match (`selfstop.py`) is a
  lead on the page, made on namespace and time alone.
- **An incident run sets the pause**, after diagnosis: its result names the merge as `cause`,
  and the runner calls the board's `pause_for_incident` before it writes the fix's `work` item.
- **The pause lets the fix through** and holds the rest, so nothing is built on a base that is
  known to be broken.
- **The reconciler asks for the lift, and the board judges it**: the fix is live and healthy,
  the pages have been quiet for 30 minutes, and a run closed the incident as `resolved`. No run
  lifts a pause. The operator can lift it at any time.

## Why a cause needs a fix or a hand-over

Under the pause no `assess` item starts, so a fix that is only an issue would wait for a pause
that waits for the fix. The result check (`cause_rules` in `result_check.py`) therefore takes a
`cause` only with a `work` object, or with the close `handed-off`, on which the board tells the
operator that the pause is theirs to lift.

How it runs is in the [README](../README.md): the Pause row, and "An incident run".

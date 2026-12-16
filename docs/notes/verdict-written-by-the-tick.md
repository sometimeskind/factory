---
type: decision
description: "The pipeline/review verdict is written by the tick with pilot's own App token, never by a review run, and the tripwire pauses the factory on a success that no closed review backs; a second GitHub App that only writes verdicts was not built, because it adds protection only once its key is out of reach of everything running as core, and core can read the App key today"
generated: { by: claude-code/claude-opus-5-5, at: 2026-12-16T12:20:00Z }
verified:
  - { by: claude-code/claude-opus-5-5, at: 2026-12-16T00:00:00Z }
---

# The verdict is the tick's to write, and has no App of its own

Decided in homelab#3001 (2026-11).

- A review run's token has no `statuses` permission (`factory/stages/review/stage.toml`,
  `[token]`). The run closes its `review` item with a result, and `verdicts.py` writes the
  commit status `pipeline/review` with the tick's own App token (the Verdict row of
  [the README](../README.md)).
- The tripwire (`verdicts.decide_tripwire`, called from `__main__.py`) pauses the factory and
  writes an urgent `decision` item when it sees a success on a head that no `review` item
  closed as `pass`, and no mechanical rule or approval explains. It detects a forged verdict;
  it doesn't prevent one.
- **Why not a second App for verdicts.** Its key would protect the verdict only if nothing
  that runs as `core` could read it: that needs a third Unix user and a small service that
  writes statuses. `core` already holds the credential that reads the pilot App's key, so a
  second App would add moving parts and change nothing.
- **When to revisit:** the tripwire fires on a verdict the factory didn't write, or `core`'s
  standing credentials are cut down (homelab#3898's credential proxy).

What relies on it: the rulesets that require `pipeline/review` in the repos the factory
reviews ([how-it-works](../how-it-works.md), "Why the verdict is required"), and homelab#3898.

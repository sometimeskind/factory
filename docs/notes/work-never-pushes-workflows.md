---
type: decision
description: "A work run never changes .github/workflows/, and assess sends no issue that needs it to work: a workflow on a pull request's branch runs with the repository's secrets before any review, so the workflows permission would let a run's output execute with credentials no run holds; never grant it through the wanted path"
generated: { by: claude-code/claude-opus-5-5, at: 2026-12-16T12:20:00Z }
verified:
  - { by: claude-code/claude-opus-5-5, at: 2026-12-16T00:00:00Z }
---

# A work run never pushes a workflow

Decided in homelab#3001 (the operator, 2026-11-30).

- `git_work.py` withholds `.github/workflows` from a push (`WITHHELD` in
  `factory/roles/work/git_work.py`), the stage's token has no `workflows` permission
  (`factory/stages/work/stage.toml`), and the assess role keeps any issue that changes a
  workflow out of `work` (`factory/roles/assess/AGENTS.md`, the gate for a `work` close).
- The code gives only the missing permission as the reason. The reason that binds is wider:
  a workflow on a pull request's branch runs with the repository's secrets before anyone
  reviews it, so a run that could push one would execute its own output with credentials no
  run is given.
- **What relies on it:** the `wanted` path ([the tuning register](factory-tuning-register.md))
  grants a capability that runs keep asking for when granting it opens no path the role's
  threat model closes. `workflows: write` opens that path (`config.py` accepts it as a
  permission name), so runs blocked on a workflow change get an operator item, not a grant.

`.claude/` is out of `work`'s reach for another reason, Claude Code's protected path (the
README's "Seen live" row).

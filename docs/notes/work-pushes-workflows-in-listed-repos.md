---
type: decision
description: "A work run may change .github/workflows/ only in a repository listed for it (workflows = true in factory.toml): a workflow on a pull request's branch runs with the repository's Actions secrets before any review, so a repository is listed only once no secret is readable from a branch; never grant workflows through the wanted path"
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-27T18:00:00Z }
verified:
  - { by: claude-code/claude-opus-5-6, at: 2026-12-27T00:00:00Z }
---

# A work run pushes a workflow in listed repositories only

Decided in homelab#4109 (the operator, 2026-12-19). It replaces the rule of homelab#3001
(2026-11-30) that no work run ever pushes one.

- **The list** is `workflows = true` on a repository in `[[github.repos]]` of
  `factory/factory.toml`. The work stage opts in with `workflows = "listed-repos"` in its
  `[token]`; no other stage does. `config.py` refuses `workflows` under
  `[token.permissions]`, which would grant it in every repository.
- **The token** gets `workflows: write` when it is minted for an item in a listed repository
  (`tokens.py`). The runner writes `"workflows": true` in the kit's `manifest.json` only when
  GitHub granted it, and `git_work.py` withholds `.github/workflows` without that key.
- **Assess** (and incident, for its `work` object) keeps a workflow change in any other
  repository out of `work`: it goes to the operator, as before.

## Before a repository is listed

A workflow on a pull request's branch runs before anyone reviews it, with every secret the
repository gives Actions. So the operator first confirms in the repository's Settings that:

- it has no repository secret for Actions, and
- each secret it does have is in an environment whose only deployment branch is the default
  one.

The session that lists it also checks that none of the repository's images is in `[chain]
unattested`, since a branch's workflow can push an image. A test holds that for the committed
configuration.

A secret added later to a listed repository goes in such an environment too. The factory's
App can't list secrets, so nothing here checks it.

## What stays possible

A run's workflow can raise its own `GITHUB_TOKEN`'s permissions, `packages: write` for one,
and use the runners the repository has. That is accepted for a repository where `.github/` is
code-owned (so the merge needs the operator's approval) and an image's digest is taken only
with an attestation from the default branch. The default branch also needs a check only the
factory's App can write, or the operator's approval of every pull request, as `factory`,
`factory-board` and `factory-gateway` do.

## The listed repositories

homelab was the first. homelab#4872 added `document-pipeline`, `transaction-pipeline`,
`meals-mcp`, `factory-board`, `factory-gateway` and `factory` on 2027-01-01: the operator
confirmed that none has a repository secret for Actions, GitHub listed no environment for any of
them, and the digest homelab pinned for each of the five images in `[chain]` verified.

## The `wanted` path never grants it

The `wanted` path ([the tuning register](factory-tuning-register.md)) grants a capability
that runs keep asking for when granting it opens no path the role's threat model closes.
`workflows: write` opens that path, so a run blocked on a workflow change in a repository
that isn't listed gets an operator item, not a grant.

`.claude/` is out of `work`'s reach for another reason, Claude Code's protected path (the
README's "Seen live" row).

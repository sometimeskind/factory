---
type: decision
description: "The factory's stage runs execute as the Unix user factory with the read-only ServiceAccount factory-agent, never as core: core's op token and GitHub App key can mint any credential, so a narrowed token handed to a run is only a boundary when the run can't read core's files; never give factory an op token, and keep core as the one that starts the runs"
generated: { by: claude-code/claude-opus-5-5, at: 2026-12-11T18:59:16Z }
verified:
  - { by: claude-code/claude-opus-5-5, at: 2026-11-26T00:00:00Z }
---

# The factory's runs are a separate Unix user

Decided in #3001 (session 3, 2026-11-22; the names `factory` and `factory-agent` on
2026-11-26, operator).

Every agent on pilot used to be `core`, which holds the 1Password service-account token and,
through it, the GitHub App's private key. A stage run as `core` could mint a full GitHub token
or read any `pilot-infra` item, so narrowing the token a run is handed would be a guard, not a
boundary. The runs therefore execute as `factory`:

- `factory` can't read `/var/home/core` (mode 700) and holds no op token. What it needs from
  1Password (its kubeconfig on a rebuild) is restored by `core`.
- Its kubectl is `kube-system/factory-agent`, with the shared read role `claude-agent-read`
  alone: it can't scale, delete, exec or port-forward. The read role is shared with
  `claude-agent`, so the list of API groups exists once, in
  `kubernetes/agent-rbac/clusterrole.yaml`. Since #3698 it also has no `pods/log`: a run reads
  pod logs in Loki through the Grafana gate, which records why for a personal-data namespace.
- `claude-agent-guard` protects `factory-agent`, its bindings and its roles exactly as it
  protects `claude-agent`.
- The boundary holds one way: `core` starts the runs and can reach `factory`'s files with sudo.

Accepted costs: a second Claude login, sudo to attach to a run, and bootstrap work.

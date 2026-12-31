---
type: decision
description: "silhouette gets IPv6 beside IPv4 on the running cluster: the change is merged first, then the operator runs the README's steps in one window. A merge or an apply alone doesn't give it IPv6, and syncing Cilium too early takes the pod network away"
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-31T00:00:00Z }
---

# silhouette gets IPv6 in one window, by hand

Decided by the operator (board item `s6fkxsju`), for homelab#4748; the change here is homelab#4796.
The pull requests are built and merged first. Then the operator runs the steps in one window, with
the factory's work on silhouette stopped.

- **IPv4 stays first**, so every Service there was keeps its address. The exception is `kube-dns`,
  which Talos writes: it gets an IPv6 address beside its IPv4 one.
- **Why a window**: a node gets its pod ranges when it registers, so the node object is deleted and
  the node reboots. There is one node, so everything on it stops meanwhile.
- **Why by hand and in that order**: Cilium with IPv6 on waits for the node's IPv6 range. If its
  manifests are synced before the node has one, the only node has no pod network.

Until the window is done, `infra/silhouette/` in trunk is ahead of the node. The steps, the checks and
the way back are in
[`infra/silhouette/README.md`](../../infra/silhouette/README.md#giving-a-running-node-ipv6).

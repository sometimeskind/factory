---
type: decision
description: "On silhouette a run's pod has two ways out, not one: its own stage's egress proxy, and the Grafana gate when the gate's policy lists its stage. The gate knows its caller by source address, so the proxy can't carry that traffic"
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-28T00:00:00Z }
---

# A run's pod reaches the Grafana gate beside its proxy

Decided by the operator on 2026-12-27 (board item `jxnjuydn`), for homelab#4356. The first plan
gave a run's pod on silhouette one exit, its stage's egress proxy.

- **What is allowed**: the pod's own stage's proxy, and the pods of `grafana-gate` on 8080 for a
  stage in `stages` of `deploy/silhouette/grafana-gate/grafana-gate-policy.toml`. Nothing else,
  DNS included.
- **Why not through the proxy**: the gate reads which run is calling from the connection's source
  address. Behind a proxy every run would have the proxy's address, and the gate would refuse
  them all.
- **Why not the proxy alone**: no run on silhouette would then reach Grafana, and a deploy check
  there would judge without metrics or logs.

The policies and the labels they go by are in
[`deploy/silhouette/README.md`](../../deploy/silhouette/README.md#what-a-run-pod-can-reach-homelab4356).

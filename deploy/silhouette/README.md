# deploy/silhouette

What runs on **silhouette**, the factory host: the Beelink as a standalone single-node Talos
cluster in the homelab's DMZ (homelab#4224). Its own ArgoCD syncs this directory from trunk
(`infra/silhouette/root-app.yaml`, homelab#4239). The Talos layer and the bootstrap are
[`infra/silhouette/`](../../infra/silhouette/README.md).

It lives here, not in homelab:
- it sits beside the program it runs (the factory's runs move here as pods, homelab#3913);
- the CI runner below can't block its own fix, since homelab's PRs and CI aren't in the way;
- the repo is public, so ArgoCD needs no deploy key.

Every PR here needs the operator's approval, and whatever merges here runs on the factory host.

| Path | Holds |
|------|-------|
| `local-path/` | rancher/local-path-provisioner, the default StorageClass, on the `local-path` user volume (`/var/mnt/local-path`). One disk, no replication: only rebuildable data goes there |
| `ci-runner/` | homelab's Validate runner, each job in its own pod (below) |
| `factory-agent/` | The read-only account of the factory's runs (below) |
| `factory-runs/` | The namespace of the factory's run pods, defined there and nowhere else, and each stage's egress proxy (below). No run starts in it yet (homelab#3913) |
| `grafana-gate/` | The Grafana gate of the factory's run pods: a program and its policy, not deployed yet (below) |
| `host-stack/` | silhouette's own metrics and logs: VictoriaMetrics, VictoriaLogs and a Grafana (below) |

## The CI runner (homelab#4241)

- **The runners** are three replicas of the StatefulSet `runner`, running GitHub's runner image
  unmodified, so three jobs run at once (homelab#4301). The operator registers each once, as
  `silhouette-<n>` with the label `silhouette`, each with its own token from homelab's
  Settings → Actions → Runners → New self-hosted runner (it lasts an hour):

  ```
  kubectl --kubeconfig ~/.kube/silhouette.yaml -n ci-runner exec -it runner-0 -- sh /scripts/register
  kubectl --kubeconfig ~/.kube/silhouette.yaml -n ci-runner exec -it runner-1 -- sh /scripts/register
  kubectl --kubeconfig ~/.kube/silhouette.yaml -n ci-runner exec -it runner-2 -- sh /scripts/register
  ```

  Until then a pod logs that it isn't registered. Each registration is on that replica's own
  volume `state-runner-<n>`, which only its pod mounts. No key that can mint runners or edit
  rulesets is on the host. Not GitHub's autoscaling runner scale sets: they need such a key.
- **Each job runs in its own pod**, started by GitHub's Kubernetes container hooks from the job's
  `container:` image, `ghcr.io/sometimeskind/homelab-ci` (`images/homelab-ci/`). A job without a
  container is refused.
  - A job pod runs as `runner`, never root, mounts only its runner's workspace volume `work-runner-<n>`, gets
    no service account token, and is held to 6 GB (`job-template.yaml`).
  - The runner's ServiceAccount may manage pods, Jobs and Secrets in `ci-runner` only.
- **Egress is open**, as on pilot: no NetworkPolicy selects these pods. silhouette's CNI is Cilium
  ([`infra/silhouette/`](../../infra/silhouette/README.md)), which enforces one where it exists.
  The policies of the factory's run pods are homelab#4356.
- **Cutover** is a homelab PR: Validate's `runs-on: [self-hosted, silhouette]` plus `container:`.

## The factory's read account (homelab#4349)

The ServiceAccount `kube-system/factory-agent`, named as on the home cluster, is bound to the
ClusterRole `factory-agent-read` and nothing else. The deploy check of a merge that changes
`deploy/silhouette/` or `infra/silhouette/` reads silhouette with it (homelab#4375; the
[role](../../factory/roles/deploy-check/AGENTS.md), "A factory merge"). No other stage uses it.

- **It may** get, list and watch the core resources the home cluster's read role lists, and
  everything in the API groups silhouette serves, ArgoCD's among them. The groups are named one
  by one, so an app that brings CRDs adds its group to `factory-agent/clusterrole.yaml` in the
  same PR; until then the account gets a Forbidden on them.
- **It may not** read Secrets or pod logs, mint a token, exec, attach, port-forward or write.
  `factory/orchestrator/tests/test_factory_silhouette_rbac.py` fails on any binding here that
  would let it.
- **No token is in the cluster or in git.** The operator mints a bound one through the
  TokenRequest API.

## The runs' namespace and their egress proxies (homelab#4599)

`factory-runs/` holds the namespace `factory-runs` and one egress proxy for each stage that has an
allowlist. The proxy is an HTTP proxy that tunnels (CONNECT) to the destinations on its stage's
list and refuses and counts everything else. **No run starts here yet** (homelab#3913), and until
homelab#4356 adds the policies, nothing holds a pod to its proxy: egress is open.

- **A run finds its proxy** at a fixed Service address, so it needs no DNS. The proxy resolves the
  names. The addresses are in 10.96.0.0/24, the part of the service range that Kubernetes hands
  out last; no other Service here may take one of them.

  | Stage | Proxy |
  |-------|-------|
  | `approver` | `10.96.0.80:3128` |
  | `assess` | `10.96.0.81:3128` |
  | `deploy-check` | `10.96.0.82:3128` |
  | `digest` | `10.96.0.83:3128` |
  | `health` | `10.96.0.84:3128` |
  | `incident` | `10.96.0.85:3128` |
  | `plan` | `10.96.0.86:3128` |
  | `retro` | `10.96.0.87:3128` |
  | `review` | `10.96.0.88:3128` |
  | `work` | `10.96.0.89:3128` |

- **A run names itself** by the username of the proxy URL, `http://<run ID>:x@<address>`. That is
  for the counts and the log only; the list is the control.
- **The allowlists** are `factory-runs/stages/<stage>/allowlist.txt`, one `host:port` a line. They
  are copies of homelab's `ucore/factory/allowlists/<stage>.txt`, which the dev box uses: a change
  is made there first, then here. A changed list rolls that stage's proxy, which ends its open
  connections.
- **Not reachable from here yet**: the pods have IPv4 only, and some lists name the home cluster's
  API server by its IPv6 address. The first stage that runs here settles that (homelab#3913).
- **A new stage** gets a directory under `stages/` with its list and the next free address, a line in
  `factory-runs/kustomization.yaml` and a row above.
  `factory/orchestrator/tests/test_factory_silhouette_egress_proxies.py` fails when a stage has no
  list, when a list has no proxy, or when a proxy has another stage's list.
- **A proxy pod** carries `factory.prins.id/proxy: <stage>`, never the two labels of a run. Its log
  has a line for each decision. The counts in its stats file last as long as the pod.

**The images** are built here by `.github/workflows/factory-images.yml` and pulled from GHCR
without a secret, so both packages are public:

| Image | Holds |
|-------|-------|
| `ghcr.io/sometimeskind/factory-egress-proxy` | The proxy (`images/factory-egress-proxy/`), a copy of the dev box's program. `factory-runs/proxy/deployment.yaml` pins it by digest, and Dependabot bumps it |
| `ghcr.io/sometimeskind/factory-run` | What a run needs, Claude Code, `gh` and `kubectl` included (`images/factory-run/`). Nothing uses it yet |

After a sync, every proxy is ready:

```
kubectl --kubeconfig ~/.kube/silhouette.yaml -n factory-runs get deployments,services
```

## The Grafana gate (homelab#4464)

`grafana-gate/grafana-gate.py` serves Grafana to the factory's run pods, as homelab's
`ucore/factory/grafana-gate.py` does on the dev box ([Grafana in a run](../../docs/README.md#grafana-in-a-run)):
the same two tools, the same policy, the same rule for when a call needs a reason. **Nothing
deploys it yet**: the directory has no manifest, and the root kustomization doesn't name it.

- **It speaks** MCP over Streamable HTTP at `/mcp`. Each session has its own `mcp-grafana`, so a
  hung call holds up no other run. One limit of 100 s covers all a request waits for, the start
  of `mcp-grafana` included, so a run gets the gate's error before its bridge gives up at 120 s.
- **Who is calling** is the pod of `factory-runs` that has the connection's source address, read
  from the API on every request. No forwarding header is read, so nothing that rewrites the
  source address may sit in front of the gate. A session belongs to the pod that opened it.
- **The two labels** that name a pod's run. Whatever makes a run pod sets both, and they are
  defined once, in the program:

  | Label | Value |
  |-------|-------|
  | `factory.prins.id/run` | The run ID, `<stage>-<YYYYMMDD>T<HHMMSS>Z-<6 hex>` |
  | `factory.prins.id/stage` | The stage, the same as in the run ID |

  They are the whole of a pod's identity here, so only what starts runs may create or label pods
  in `factory-runs`, and a run that must not read Grafana (an `agy` one) gets no labels.
- **Refused**, before `mcp-grafana` is started or asked: an address that is no pod there, or more
  than one live pod; a pod that isn't Running, is on the node's network, or whose labels are
  missing, malformed or of a stage the policy doesn't list; another pod's session; a request whose
  `X-Factory-Run` header names a run other than the pod's (the header is optional and never names
  the caller); and every request while the API can't be read.
- **Its account** needs `get` and `list` on the pods of `factory-runs`, and nothing else.
- **The log** has one `event=grafana-call` line a call with the run ID, as on the dev box, and an
  `event=grafana-refused` line for a refused request. **The counts** are one `<run>.json` a run
  (`calls`, `gated`, `refused`), kept a week.
- **The policy** `grafana-gate-policy.toml` is a copy of homelab's
  `ucore/factory/grafana-gate-policy.toml`: a change is made there first, then here. The gate
  reads it when it starts.

It is standard library only and runs as `python3 -I grafana-gate.py`. A probe is a TCP connect,
since an HTTP request from the node is refused. Its settings are environment variables:

| Variable | Default | Holds |
|----------|---------|-------|
| `GRAFANA_GATE_LISTEN` | `0.0.0.0:8080` | The address and port to serve on |
| `GRAFANA_GATE_POLICY` | `grafana-gate-policy.toml` beside the program | The policy |
| `GRAFANA_GATE_TOKEN_FILE` | `/etc/grafana-gate/token` | Grafana's token. Read when a session's `mcp-grafana` starts and passed in that child's environment only. Without it the gate starts, and refuses the calls |
| `GRAFANA_GATE_UPSTREAM` | `/usr/local/bin/mcp-grafana` | The `mcp-grafana` binary |
| `GRAFANA_GATE_COUNTS_DIR` | `/var/lib/grafana-gate` | The runs' counts, a directory it can write |
| `GRAFANA_GATE_API_URL` | `https://kubernetes.default.svc` | The API |
| `GRAFANA_GATE_API_CREDENTIALS` | `/var/run/secrets/kubernetes.io/serviceaccount` | The directory of its ServiceAccount's `token` and `ca.crt` |

## The metrics and logs stack (homelab#4318)

`host-stack/` is how silhouette is observed without the home cluster: VictoriaMetrics,
VictoriaLogs and a Grafana with both as datasources, in the namespace `host-stack`.
**VictoriaLogs is empty yet**: nothing ships logs into it until homelab#4162's chunk 9.

| Store | Keeps | Disk bound |
|-------|-------|------------|
| VictoriaMetrics | 30 days | Takes no new samples while the volume has under 10 GiB free. It has no cap on its own size |
| VictoriaLogs | 14 days | Drops its oldest days past 4 GiB |

What VictoriaMetrics scrapes (`scrape.yaml`):

| Job | Gives |
|-----|-------|
| `cadvisor` | Each container's CPU and memory, the CI job pods' included, every 15 s |
| `kubelet` | The kubelet itself |
| `node-exporter` | The node's CPU, memory, pressure, disks and temperature, every 15 s |
| `kube-state-metrics` | Pods and workloads: requests, limits, phase, restarts |
| `victoria-metrics`, `victoria-logs`, `grafana` | The stack itself |

node-exporter has no access to the host, so the node's network counters are not there, and the
free space of the two volumes is `node_filesystem_avail_bytes` (EPHEMERAL) and
`vm_free_disk_space_bytes` (local-path).

What the CI jobs use, in Grafana's Explore: CPU in cores, memory in bytes, and the share of time
something waited for a CPU:

```
sum by (pod) (rate(container_cpu_usage_seconds_total{namespace="ci-runner", pod!~"runner-[0-9]+", container!=""}[1m]))
sum by (pod) (container_memory_working_set_bytes{namespace="ci-runner", pod!~"runner-[0-9]+", container!=""})
rate(node_pressure_cpu_waiting_seconds_total[1m])
```

- **The bounds are the stores' own flags.** local-path enforces no size, so a claim's is only a
  number, and the volume is shared with the CI workspaces: a full one stops the metrics.
- **The data is not backed up.** Losing it is accepted, as for everything on local-path.
- **Only pods of `host-stack` can connect** (`networkpolicy.yaml`): the stores have no login, and
  CI jobs run a pull request's code on this node.
- **Grafana** is reached by a port-forward from the workstation, then `http://localhost:3000`. The
  first login is `admin` / `admin` and asks for a new password, which its volume keeps:

  ```
  kubectl --kubeconfig ~/.kube/silhouette.yaml -n host-stack port-forward svc/grafana 3000
  ```

- **Bumps**: Dependabot has the images. The VictoriaLogs plugin's version, in `grafana.yaml`,
  is bumped by hand. Grafana downloads it at its first start, so that start needs the internet.

After the first sync, and again after a reboot of the node, five pods are Ready and three claims
Bound:

```
kubectl --kubeconfig ~/.kube/silhouette.yaml -n host-stack get pods,pvc
```

## Checks

CI renders every kustomization here and lints it with kube-linter (`.kube-linter.yaml`, the
homelab's rules). Dependabot bumps the image pins; the local-path manifest URL is bumped by hand.

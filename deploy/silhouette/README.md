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
| `factory-runs/` | The namespace of the factory's run pods, defined there and nowhere else, the account that will start them, each stage's egress proxy, and the policies that make the proxy a run's exit (below). No run starts in it yet (homelab#3913) |
| `grafana-gate/` | The Grafana gate of the factory's run pods, in a namespace of its own (below) |
| `host-stack/` | silhouette's own metrics, logs and alerts: VictoriaMetrics, VictoriaLogs, a Grafana, vmalert and an Alertmanager (below) |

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
    no service account token, and is held to 6 GB (`job-template.yaml`). It requests half a core, so
    that three fit on the node, and has no CPU limit, so it uses the cores that are idle.
  - The runner's ServiceAccount may manage pods, Jobs and Secrets in `ci-runner` only.
- **Egress is an allowlist**: [what a CI job can reach](#what-a-ci-job-can-reach-homelab4622). The
  factory's run pods have [policies of their own](#what-a-run-pod-can-reach-homelab4356).
- **Cutover** is a homelab PR: Validate's `runs-on: [self-hosted, silhouette]` plus `container:`.

### What a CI job can reach (homelab#4622)

A job runs the code of homelab's pull requests, dependency updates included. Cilium policies in
`ci-runner/networkpolicy.yaml` hold the egress of every pod in `ci-runner`:

| Policy | Pods | They may connect to |
|--------|------|---------------------|
| `egress-every-pod` | Every pod | The cluster's DNS, and on 443 the GitHub hosts that jobs and runners share |
| `egress-jobs` | Every pod without the runners' label `app: ci-runner`: the job pods, and any pod nobody thought of | On 443, the other hosts the jobs need |
| `egress-runners` | The runners | The Kubernetes API, which the container hooks need, and on 443 the GitHub hosts only a runner needs |

- **Nothing else is open**: not the LAN (the home's private gateway included), the node, another pod
  or, for a job, the Kubernetes API. A connection that no policy allows times out; it is not refused.
- **The allowlist is the policies' `toFQDNs` lists.** Each host is there once, with what needs it.
  Cilium learns a host's addresses from the DNS answers a pod gets, so another host on the same
  address is let through too, and any name can be looked up.
- **The images** are pulled by the node, not by a pod, so no policy holds them.
- `factory/orchestrator/tests/test_factory_silhouette_ci_runner_egress.py` fails when a pod is under
  no policy, when a job pod may connect to the API, the node or a private address, or when a rule
  allows a destination without naming it.

**When a job needs a new host**, it hangs on the connection and fails with a timeout, and homelab's
Validate is red:

1. Find the host. The step's log usually names it. If not, the operator reads what Cilium dropped,
   soon after the failure, since it keeps only the latest flows:

   ```
   kubectl --kubeconfig ~/.kube/silhouette.yaml -n kube-system exec ds/cilium -c cilium-agent -- hubble observe --namespace ci-runner --verdict DROPPED --last 50
   ```

   `checkpoint-api.hashicorp.com` there is Terraform's check for a newer version. It is left out on
   purpose, and no step waits for it.
2. Add it to `egress-jobs` in a pull request here, with a line on what needs it. A download often
   redirects to a second host, which needs a line too (`curl -sIL <url>` shows it). A homelab pull
   request that brings a new host stays red until the one here is merged and synced.

**The way back**, when an allowlist miss blocks homelab: revert the pull request here. This repo's
own CI runs on GitHub's runners, so these policies can't block it, and egress is as before once
ArgoCD has synced.

After a sync, the three policies are there and valid:

```
kubectl --kubeconfig ~/.kube/silhouette.yaml -n ci-runner get ciliumnetworkpolicies
```

From a pod that isn't a runner, `github.com` prints `open`, and the other two, the home's private
gateway and a host off the allowlist, time out:

```
kubectl --kubeconfig ~/.kube/silhouette.yaml -n ci-runner run egress-check --rm -i --restart=Never --image=busybox:1.37 -- \
  sh -c 'for host in github.com 192.168.11.21 example.com; do nc -zv -w 5 $host 443; done'
```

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
list and refuses and counts everything else. [Policies](#what-a-run-pod-can-reach-homelab4356) hold a
run's pod to it. **No run starts here yet** (homelab#3913).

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
  | `postmortem` | `10.96.0.90:3128` |
  | `retro` | `10.96.0.87:3128` |
  | `review` | `10.96.0.88:3128` |
  | `work` | `10.96.0.89:3128` |

- **A run names itself** by the username of the proxy URL, `http://<run ID>:x@<address>`. That is
  for the counts and the log only; the list is the control.
- **The allowlists** are `factory-runs/stages/<stage>/allowlist.txt`, one `host:port` a line. They
  are copies of homelab's `ucore/factory/allowlists/<stage>.txt`, which the dev box uses: a change
  is made there first, then here. A changed list rolls that stage's proxy, which ends its open
  connections.
- **The home cluster's API server** is on the deploy-check list by both its addresses. A deploy-check
  pod uses the IPv4 one, `192.168.11.32:6443`, so its proxy needs no IPv6 (homelab#4919). The other
  lists that name the server have its IPv6 address alone, which takes a proxy that has an IPv6 address
  itself. A node built with IPv4 only gets there
  [in a window](../../infra/silhouette/README.md#giving-a-running-node-ipv6), which restarts the proxies.
- **To settle before the first stage runs here** (homelab#3913): a proxy with both families may try a
  name's IPv6 address first, and the router blocks silhouette from the IPv6 address of the home's
  private gateway. `gateway.prins.id`, on most lists, could then wait out the proxy's 10 s limit
  before the IPv4 address is tried. Not tried yet.
- **The Services stay IPv4 only**, at the addresses above. The policies go by labels, names and
  entities and hold no address range, so they cover both families.
- **A new stage** gets a directory under `stages/` with its list, the next free address and its name
  in the policy's patch, a line in `factory-runs/kustomization.yaml` and a row above.
  `factory/orchestrator/tests/test_factory_silhouette_egress_proxies.py` fails when a stage has no
  list, when a list has no proxy, or when a proxy has another stage's list.
- **A proxy pod** carries `factory.prins.id/proxy: <stage>`, never the two labels of a run. Its log
  has a line for each decision. The counts in its stats file last as long as the pod.

### The dispatcher's account (homelab#4663)

The ServiceAccount `factory-runs/factory-dispatcher` is what pilot's dispatcher starts, reads and
removes runs with, for a stage whose `stage.toml` says `runs_on = "silhouette"` (homelab#4677). **None
does yet**, and the tick makes no call with it until one does. It is bound to the Role of the same name
in `factory-runs` (`factory-runs/dispatcher.yaml`) and to nothing else, so it reaches no other namespace.

| On | It may | For |
|----|--------|-----|
| Pods | `get`, `list`, `watch`, `create`, `delete` | Starting, watching and removing a run |
| `pods/exec` | `get`, `create` | Handing a run its kit, and collecting what it wrote ([the verbs](../../images/factory-run/README.md#by-exec)) |
| Secrets | `create`, `update`, `delete` | Handing a run its secrets, and renewing them |

- **It may not** read a Secret through the API, read pod logs, attach, port-forward or request a
  token. `patch` on Secrets is left out because its answer holds the whole Secret. So a renewal is an
  `update`, which replaces all of the Secret's data: what is renewed alone belongs in a Secret of its own.
- **That is no wall against whoever holds the account.** It may create a pod and exec into it, so it
  can reach whatever a pod of `factory-runs` can mount, every Secret there included. Keep out of the
  namespace what the dispatcher must not have.
- **No token is in the cluster or in git.** The operator mints a bound one through the TokenRequest
  API, and a pod that names the account gets none by default.
- `factory/orchestrator/tests/test_factory_silhouette_dispatcher_rbac.py` fails when the account is
  bound anywhere else, or has one grant more or less than the table.

### What a run pod can reach (homelab#4356)

Cilium policies in `factory-runs` hold the egress of every pod there that is not a proxy. They go by
the pod's labels:

| The pod's labels | It may connect to |
|------------------|-------------------|
| `factory.prins.id/stage: <stage>` | The pods of that stage's proxy, on 3128 |
| The same, for a stage in `stages` of `grafana-gate/grafana-gate-policy.toml` | The pods of the [Grafana gate](#the-grafana-gate-homelab4464) too, on 8080 ([why](../../docs/notes/run-pods-reach-the-gate-beside-their-proxy.md)) |
| No stage, or a stage with no proxy | Nothing |
| `factory.prins.id/proxy: <stage>` | Anything: a proxy's allowlist is the control. So nothing but a proxy may carry this label |

- **Nothing else is open to a run's pod**: not another stage's proxy, the cluster's API, the LAN, the
  internet or a DNS resolver. It uses the two fixed addresses, and its proxy resolves the names. A
  connection that no policy allows times out; it is not refused.
- **The policies**: `run-egress-default-deny` and `run-egress-grafana-gate` are in
  `factory-runs/networkpolicy.yaml`. Each stage's `run-egress-<stage>` is
  `factory-runs/proxy/networkpolicy.yaml` with the name that `stages/<stage>/kustomization.yaml`
  patches in. What a stage may reach through its proxy is `stages/<stage>/allowlist.txt`, not a policy.
- **A stage added to the gate's policy** is added to `run-egress-grafana-gate` in the same PR.
- **What starts a run** sets `factory.prins.id/stage` beside `factory.prins.id/run`
  ([the two labels](#the-grafana-gate-homelab4464)). A pod without the stage label, an `agy` run's
  included, has no exit at all.
- `factory/orchestrator/tests/test_factory_silhouette_egress_policies.py` fails when a run pod may
  reach anything more, when a pod with no stage may reach anything, or when a stage has a proxy and
  no policy.

The policies, one for each stage and the two above:

```
kubectl --kubeconfig ~/.kube/silhouette.yaml -n factory-runs get ciliumnetworkpolicies
```

### The images

They are built here by `.github/workflows/factory-images.yml` and pulled from GHCR
without a secret, so both packages are public:

| Image | Holds |
|-------|-------|
| `ghcr.io/sometimeskind/factory-egress-proxy` | The proxy (`images/factory-egress-proxy/`), a copy of the dev box's program. `factory-runs/proxy/deployment.yaml` pins it by digest, and Dependabot bumps it |
| `ghcr.io/sometimeskind/factory-run` | What a run needs, Claude Code, `gh`, `kubectl` and the pod's launcher included. How a pod of it is started, given its kit and collected: [`images/factory-run/`](../../images/factory-run/README.md). Nothing uses it yet |

After a sync, every proxy is ready:

```
kubectl --kubeconfig ~/.kube/silhouette.yaml -n factory-runs get deployments,services
```

## The Grafana gate (homelab#4464)

`grafana-gate/grafana-gate.py` serves Grafana to the factory's run pods, as homelab's
`ucore/factory/grafana-gate.py` does on the dev box ([Grafana in a run](../../docs/README.md#grafana-in-a-run)):
the same two tools, the same policy, the same rule for when a call needs a reason. It runs without
Grafana's token until the operator [seals one](#sealing-its-token): it is ready then, and refuses
the calls.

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

### How it is deployed (homelab#4603)

Everything is in the namespace `grafana-gate`, which no run can reach into, but the Role and its
binding, which are in `factory-runs`.
`factory/orchestrator/tests/test_factory_silhouette_grafana_gate_deploy.py` fails when the account
may do more, when the NetworkPolicy lets in another source, or when anything outside the namespace
holds or mounts the token.

- **A run pod reaches it** at `http://10.96.0.64:8080/mcp`, the Service's fixed address, so it needs
  no DNS. No other Service here may take that address.
- **A run pod's kit** names it (homelab#4629): for a stage with `grafana = true`, the `grafana` server
  of `kit/mcp.json` is the run image's stdio-to-HTTP bridge,
  [`mcp-http-stdio`](../../images/factory-run/README.md), with that URL in `MCP_HTTP_URL` and no token.
  The bridge follows the proxy variables of its environment, so the kit also sets `no_proxy` to the
  gate's address for it: the call never goes through the stage's proxy, whose address the gate would
  see. The address is `GRAFANA_GATE` in `factory/orchestrator/runner.py`, and
  `factory/orchestrator/tests/test_factory_silhouette_runs.py` fails when it is not the Service's.
- **Only pods of `factory-runs` can connect** (`networkpolicy.yaml`), and only to that port. On their
  side, `run-egress-grafana-gate` lets out the stages the gate's policy lists
  ([what a run pod can reach](#what-a-run-pod-can-reach-homelab4356)).
- **No image is built for it.** The program and its policy are a ConfigMap on a stock Python image,
  and an init container copies the `mcp-grafana` binary out of upstream's image. A change to either
  file rolls the gate, which ends the open sessions: a run then gets a 404 and opens a new one.
- **Bumps**: Dependabot has both images. Keep `mcp-grafana` at the version pilot's runs use
  (`FACTORY_MCP_GRAFANA_VERSION` in homelab's `ucore/pilot-bootstrap.sh`), since the policy names
  that version's tools and flags.
- **The counts** are on the claim `grafana-gate-counts`, so a restart keeps them. Like all on
  local-path, they are not backed up.

### Sealing its token

By the operator, on the workstation. First make the Grafana service account `silhouette-mcp`
(role Viewer) and a token for it: homelab's `docs/pilot/runbook-grafana-mcp-token.md`, "The token of
silhouette's gate". Then, in a checkout of this repo, seal it with **silhouette's** key. This repo is
public: only the sealed form goes in it.

1. Fetch silhouette's sealing certificate, over a port-forward in a second terminal:

   ```
   kubectl --kubeconfig ~/.kube/silhouette.yaml -n sealed-secrets port-forward svc/sealed-secrets 8085:8080
   ```

   ```
   curl -sf http://127.0.0.1:8085/v1/cert.pem -o /tmp/silhouette-seal.pem
   openssl x509 -in /tmp/silhouette-seal.pem -noout -enddate
   ```

2. Seal the token. It is read without echo and is in no command line or file:

   ```
   read -rs GRAFANA_TOKEN
   printf %s "$GRAFANA_TOKEN" \
     | kubectl create secret generic grafana-gate-token -n grafana-gate --from-file=token=/dev/stdin --dry-run=client -o yaml \
     | kubeseal --cert /tmp/silhouette-seal.pem --format yaml > deploy/silhouette/grafana-gate/sealedsecret.yaml
   unset GRAFANA_TOKEN
   ```

3. Add `- sealedsecret.yaml` to `resources` in `grafana-gate/kustomization.yaml`, and commit both
   through a pull request.

The gate needs no restart. The token is in its mount a minute or two after the sync, and the next
session uses it. A wipe of silhouette makes a new sealing key, so the token has to be sealed again.

### What has to hold before a call gets through

- **The node's route** to `192.168.11.21`: [`infra/silhouette/`](../../infra/silhouette/README.md#the-route-to-the-home-private-gateway).
- **The router's rule pair** for silhouette to that address on 443: homelab's
  `docs/networking/notes/silhouette-vip-allowlist.md`. On 2026-12-27 it was still to be added.
- **The name.** A pod has to resolve `grafana.prins.id` to `192.168.11.21`. An IPv6 address beside it
  is of no use here, since the router blocks it. Not checked yet:

  ```
  kubectl --kubeconfig ~/.kube/silhouette.yaml run name-check --rm -i --restart=Never --image=busybox:1.37 -- nslookup grafana.prins.id
  ```

### Checking it

Without a token, the pod of `grafana-gate` is Ready, the claim is Bound and the root Application is
Synced and Healthy:

```
export KUBECONFIG=~/.kube/silhouette.yaml
kubectl -n grafana-gate get pods,pvc
kubectl -n argocd get application silhouette
```

With the token sealed and the three points above in place, by the operator:

1. Start a pod that looks like a run, and open a shell in it:

   ```
   kubectl -n factory-runs run gate-check --image=docker.io/curlimages/curl:8.10.1 \
     --labels=factory.prins.id/run=review-20260101T000000Z-000000,factory.prins.id/stage=review \
     --command -- sleep 3600
   kubectl -n factory-runs wait --for=condition=Ready pod/gate-check
   kubectl -n factory-runs exec -it gate-check -- sh
   ```

2. In that shell, open a session. The last line prints its ID, 32 hexadecimal characters:

   ```
   GATE=http://10.96.0.64:8080/mcp
   INIT='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}'
   SESSION=$(curl -sS -D - -o /dev/null -d "$INIT" $GATE | tr -d '\r' | sed -n 's/^Mcp-Session-Id: //p')
   call() { curl -sS -H "Mcp-Session-Id: $SESSION" -d "{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"tools/call\",\"params\":$1}" $GATE; echo; }
   echo "$SESSION"
   ```

3. Ask it for the tools, for Prometheus and for Loki. Each answer is a `result` without `isError`:
   the list of tools, then samples of `up`, then a count.

   ```
   call '{"name":"grafana_search","arguments":{}}'
   call '{"name":"grafana_execute","arguments":{"tool":"query_prometheus","arguments":{"datasourceUid":"prometheus","expr":"count(up)","queryType":"instant","endTime":"now"}}}'
   call '{"name":"grafana_execute","arguments":{"tool":"query_loki_logs","arguments":{"datasourceUid":"P8E80F9AEF21F6940","logql":"sum(count_over_time({namespace=\"argocd\"}[5m]))","queryType":"instant"}}}'
   ```

   Without a token each says that the gate has none. A timeout is the route, the rules or the name,
   and a 401 is the token.

4. Name another run. The gate refuses with a 403, "the request names another run than its pod's":

   ```
   curl -sS -i -H 'X-Factory-Run: review-20260101T000000Z-111111' -d "$INIT" $GATE
   ```

5. Look for the token in the pod's environment and files (Grafana's start with `glsa_`). Both print
   nothing:

   ```
   env | grep -i -e grafana -e glsa_
   grep -rl glsa_ /etc /home /opt /root /run /tmp /usr /var 2>/dev/null
   ```

6. Leave the shell and connect from another namespace. It times out:

   ```
   kubectl -n default run gate-check --rm -i --restart=Never --image=busybox:1.37 -- nc -zv -w 5 10.96.0.64 8080
   ```

7. See the calls in the gate's log, under the run's name, then delete the pod:

   ```
   kubectl -n grafana-gate logs deployment/grafana-gate | grep event=grafana-
   kubectl -n factory-runs delete pod gate-check
   ```

## The metrics and logs stack (homelab#4318)

`host-stack/` is how silhouette is observed without the home cluster: VictoriaMetrics,
VictoriaLogs, a Grafana with both as datasources, `vmalert` with the
[alert rules](#the-alert-rules-homelab4840), and an [Alertmanager](#the-alertmanager-homelab4845), in the
namespace `host-stack`.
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
| `victoria-metrics`, `victoria-logs`, `grafana`, `alertmanager`, `vmalert` | The stack itself |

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
- **Only pods of `host-stack` can connect** (`networkpolicy.yaml`): the stores, `vmalert` and the
  Alertmanager have no login, and CI jobs run a pull request's code on this node.
- **Grafana** is reached by a port-forward from the workstation, then `http://localhost:3000`. The
  first login is `admin` / `admin` and asks for a new password, which its volume keeps:

  ```
  kubectl --kubeconfig ~/.kube/silhouette.yaml -n host-stack port-forward svc/grafana 3000
  ```

- **Bumps**: Dependabot has the images. The VictoriaLogs plugin's version, in `grafana.yaml`,
  is bumped by hand. Grafana downloads it at its first start, so that start needs the internet.

After the first sync, and again after a reboot of the node, seven pods are Ready and four claims
Bound:

```
kubectl --kubeconfig ~/.kube/silhouette.yaml -n host-stack get pods,pvc
```

### The alert rules (homelab#4840)

`host-stack/rules.yaml` holds silhouette's alert rules, in the Prometheus rule file format. `vmalert`
(`host-stack/vmalert.yaml`, homelab#4917) evaluates them every minute against VictoriaMetrics, and sends
what fires to the [Alertmanager](#the-alertmanager-homelab4845). What has to happen before any of it
reaches the phone is there.

| Alerts | Fire on |
|--------|---------|
| `Watchdog` | Always: the heartbeat, whose silence is the alert |
| `TargetDown`, `VictoriaMetricsDown`, `VictoriaLogsDown` | A scrape that fails, and VictoriaMetrics storing no new samples |
| `NodeDiskUsageWarning`, `NodeDiskUsageCritical` | `/var` over 80% and 95% full |
| `LocalPathSpaceLow`, `LocalPathSpaceCritical` | Under 20 and 12 GiB free on the local-path volume, both above the floor at which VictoriaMetrics takes no new samples |
| `NodeMemoryLow`, `NodeMemoryCritical` | Under 10% and 5% of the memory available |
| `KubePodCrashLooping`, `KubePodNotReady` | A pod in that state for 15 minutes |

- **A changed rule** rolls `vmalert`, which reads the file when it starts.
- **Its alert state** is in VictoriaMetrics, as the series `ALERTS` and `ALERTS_FOR_STATE`. `vmalert` reads
  it back once, at its start, so a restart doesn't resolve a firing alert and send it again. When
  VictoriaMetrics doesn't answer at that moment, each alert waits out its `for` again.
- **Without VictoriaMetrics** no rule is evaluated, so nothing fires and the heartbeat stops.
- **The labels** follow the home cluster's routing: `severity: critical` pages, and a
  `severity: warning` reaches the phone only with `push: "true"`, which every warning here has.
- **The tests** are in `host-stack/rules.test.yaml`, for `promtool test rules`: each alert when it fires
  and when it doesn't. `pytest factory` runs them, and `promtool check rules`, with the promtool that
  `factory/orchestrator/tests/test_factory_silhouette_host_stack.py` pins and downloads. Without it the
  test fails in CI, and is skipped elsewhere. Its version is bumped by hand, with its SHA-256
  (`sha256sums.txt` of the Prometheus release).
- **The same file runs the images** of `vmalert`, VictoriaMetrics and the Alertmanager, as the manifests pin
  them, with docker or podman: the heartbeat arrives, a restart keeps the alert state, and the heartbeat
  stops without VictoriaMetrics. Where neither program works it fails in CI, and is skipped elsewhere.

### The Alertmanager (homelab#4845)

`host-stack/alertmanager.yaml` runs one Alertmanager, at the home cluster's version, and
`host-stack/alertmanager-config.yaml` holds its routes. They follow home's, without the board's hook:

| Matches | Goes to |
|---------|---------|
| `Watchdog` | The heartbeat: a webhook to a monitor in UptimeRobot, every 3 minutes, with no resolve |
| `severity="critical"` | Pushover, high priority |
| `severity="warning"` **and** `push="true"` | Pushover, normal priority |
| Anything else | The Alertmanager's UI only |

**Nothing reaches the phone until the operator has [sealed both Secrets](#sealing-its-two-secrets) and
made the UptimeRobot monitor.** Until then the alerts are in the Alertmanager's UI only: it is ready, and
what it tries to send fails, the heartbeat included.

- **An alert is sent once** when it fires and once when it resolves: the repeat interval is a year.
  What was sent is on the claim, so a restart sends nothing again. `--data.retention` has to stay longer
  than the longest repeat interval, or a firing alert is sent again when its entry is dropped.
- **The titles** start with `silhouette:`, after `[RESOLVED]` on a resolve.
- **The UI** is reached by a port-forward from the workstation, then `http://localhost:9093`, where the
  link in a Pushover message goes too:

  ```
  kubectl --kubeconfig ~/.kube/silhouette.yaml -n host-stack port-forward svc/alertmanager 9093
  ```

- **The tests**, in `factory/orchestrator/tests/test_factory_silhouette_host_stack.py`, ask the real
  `amtool` where an alert goes and what Pushover gets, and start the real Alertmanager without the
  Secrets. They pin its release by version and SHA-256, bumped by hand after Dependabot bumps the image.

#### Sealing its two Secrets

By the operator, on the workstation, in a checkout of this repo. Both are in the namespace
`host-stack`, and the names and keys are fixed, since the Alertmanager mounts them:

| Secret | Key | Holds |
|--------|-----|-------|
| `pushover-credentials` | `user_key` | The Pushover user key |
| | `token` | The API token of the Pushover application that sends. The home cluster's does |
| `alertmanager-heartbeat-url` | `url` | The heartbeat URL of silhouette's own UptimeRobot monitor |

1. In the UptimeRobot account, make a heartbeat monitor for silhouette, with an interval of 5 minutes, and
   copy its URL. Not home's monitor: the home cluster's heartbeat would hide silhouette's silence. It
   shows as down until the sealed URL is merged and synced, so pause it until then.
2. Fetch silhouette's sealing certificate to `/tmp/silhouette-seal.pem`: step 1 of
   [the gate's token](#sealing-its-token).
3. Seal both. The values are read without echo and are in no command line or file:

   ```
   read -rs PUSHOVER_USER
   read -rs PUSHOVER_TOKEN
   kubectl create secret generic pushover-credentials -n host-stack \
       --from-file=user_key=<(printf %s "$PUSHOVER_USER") --from-file=token=<(printf %s "$PUSHOVER_TOKEN") \
       --dry-run=client -o yaml \
     | kubeseal --cert /tmp/silhouette-seal.pem --format yaml > deploy/silhouette/host-stack/sealed-pushover-credentials.yaml
   unset PUSHOVER_USER PUSHOVER_TOKEN
   ```

   ```
   read -rs HEARTBEAT_URL
   printf %s "$HEARTBEAT_URL" \
     | kubectl create secret generic alertmanager-heartbeat-url -n host-stack --from-file=url=/dev/stdin --dry-run=client -o yaml \
     | kubeseal --cert /tmp/silhouette-seal.pem --format yaml > deploy/silhouette/host-stack/sealed-alertmanager-heartbeat-url.yaml
   unset HEARTBEAT_URL
   ```

4. Add `- sealed-pushover-credentials.yaml` and `- sealed-alertmanager-heartbeat-url.yaml` to `resources`
   in `host-stack/kustomization.yaml`, and commit all three files through a pull request. The stack's
   test admits these two Secrets when they are sealed, and refuses any other.

The Alertmanager needs no restart: it reads the files each time it sends, and they are in its mounts a
minute or two after the sync. A wipe of silhouette makes a new sealing key, so both have to be sealed
again.

To check Pushover, send a test alert during the port-forward above. It reaches the phone after 30 seconds,
at high priority, and its resolve follows within about 10 minutes:

```
curl -sf -H 'Content-Type: application/json' http://localhost:9093/api/v2/alerts \
  -d '[{"labels":{"alertname":"SealingCheck","severity":"critical"},"annotations":{"summary":"silhouette: a test alert"}}]'
```

## Checks

CI renders every kustomization here and lints it with kube-linter (`.kube-linter.yaml`, the
homelab's rules). `pytest factory` reads the manifests and tests the alert rules. Dependabot bumps
the image pins; the local-path manifest URL is bumped by hand.

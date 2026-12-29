# images/factory-run

The image of a factory run's pod on silhouette, and what runs a run in it (homelab#4666).
**No run is such a pod yet** (homelab#3913): the tick starts one for a stage whose `stage.toml` says
`runs_on = "silhouette"` (homelab#4677), and none does. This page is what the code that starts one
goes by, `factory/orchestrator/pod_runner.py`.

| File | In the image | What it is |
|------|--------------|------------|
| `factory-run-pod.sh` | `/usr/local/libexec/factory/factory-run-pod` | The pod's launcher. Written here |
| `factory-run-unit.sh` | `/usr/local/libexec/factory/factory-run-unit` | The run itself: kubeconfig check, clones, probes, harness, result files. A copy of homelab's `ucore/factory/factory-run-unit.sh` |
| `factory-gh.sh` | `/usr/local/libexec/factory/bin/gh` | `gh` with the run's newest token, for the harness and for git. A copy of homelab's `ucore/factory/factory-gh.sh` |
| `factory-gateway-mcp.sh` | `/usr/local/libexec/factory/bin/gateway-mcp` | The tool gateway's MCP server, as the kit names it. A copy of homelab's `ucore/factory/factory-gateway-mcp.sh` |
| `mcp-http-stdio.py` | `/usr/local/libexec/factory/mcp-http-stdio` | The bridge that wrapper runs, and by itself the kit's `grafana` MCP server, pointed at [silhouette's gate](../../deploy/silhouette/README.md#how-it-is-deployed-homelab4603) (homelab#4629). A copy of homelab's `ucore/mcp-http-stdio.py` |

**The copies are byte for byte.** A change is made in homelab first, where their tests are, then
copied here. So their comments speak of the dev box's units.

## The pod

| Field | Value |
|-------|-------|
| `args` | `["/usr/local/libexec/factory/factory-run-pod", "run", "<run ID>"]`. Not `command`: the image's entrypoint, tini, has to be PID 1. For the same reason no `shareProcessNamespace` |
| `restartPolicy` | `Never` |
| `activeDeadlineSeconds` | More than the stage's cap, with time to collect. [The cap itself](#the-order-of-a-run) is the starter's to keep |
| `terminationMessagePolicy` | `FallbackToLogsOnError` puts why a setup failed into the pod's status, for an account that can't read logs |
| Writable volumes | `/tmp` and `/var/home/factory`. The home may be empty |
| `/run/credentials/factory-run` | The run's Secrets, read-only, readable by uid 1000 (`fsGroup: 1000`) |
| Environment | The stage's proxy, as `HTTPS_PROXY`, with the Grafana gate in `NO_PROXY`. No credential |

The files of the credentials directory. The launcher reads this one directory, so the run's Secrets
(the login's, the GitHub token's and one for the rest) are mounted there as one `projected` volume,
never with `subPath`, which would not see a renewal:

| File | For |
|------|-----|
| `claude-token` | The harness's login. The launcher puts it in the harness's own environment and hands it to nothing else |
| `github-token` | `gh` and git, read again on every call. So a renewed Secret is used by the next call, once the kubelet has put it into the mount, which can take a minute or two |
| `github-read-token` | The setup's clones of the manifest's `clone_read` |
| `gateway-token` | The tool gateway's wrapper |
| `kubeconfig` | `~/.kube/config`, unless the pod has one there |

## By exec

Each is `/usr/local/libexec/factory/factory-run-pod <verb> <run ID> …`. Exit 2 is a refusal, with
the reason on stderr.

| Verb | What it does |
|------|--------------|
| `put <run> <bytes> <sha256>` | Reads the kit's tar, of that size and digest, from stdin. It returns after that many bytes, so stdin need not be closed. A kit that did not arrive whole leaves nothing behind and can be sent again. A run takes one kit |
| `state <run>` | One JSON object: `{"state":"waiting"}` for the kit, `{"state":"setup"}`, `{"state":"running"}`, or `{"state":"ended","exit_status":0,"stopped":false}` |
| `stop <run>` | Has the launcher stop the harness, and returns at once. The end shows in `state` within half a minute or so, with 143 and `"stopped":true`. A run that has ended stays as it is |
| `collect <run>` | A tar on stdout of `result.json`, `harness.tail`, `stopped.json` and the egress record, those there are. Exit 3 when one is not a regular file within its size. May be repeated |
| `out <run> <harness.out\|comment.md>` | The end of that file, at most 16 MiB. Nothing when there is none |

- `collect` and `out` have the names, the sizes and the exit 3 of the dev box's `factory-run`, and
  both refuse a run that has not ended.
- **An `exec` can be cut off**: a stop and the end of a run signal every process in the container.
  Ask again.

## The order of a run

1. Create the pod and its Secrets, then `put` the kit. Nothing starts before it is there whole. A kit
   that takes more than 5 minutes is a failed setup.
2. The setup has 4 minutes. A run whose harness is not Claude Code is refused here, since
   Antigravity is not in the image.
3. The harness runs. The launcher keeps no cap: at the stage's cap, call `stop`.
4. The harness ends, by itself or stopped. Every process it left is killed, then `state` says
   `ended`. The container **goes on**, whatever the exit status, and keeps the results.
5. `collect`, then delete the pod. That is what ends it; its deadline is the other way.

**A container that ended by itself** never had results to keep:

| Exit | Meaning |
|------|---------|
| 1 | The setup failed, or the kit never came. The harness did not start |
| 143 | Stopped before the harness started |
| Any other | The launcher failed or was killed. A failed run, not a failed start |

**Deleting the pod of a run that is going** stops the harness as `stop` does, and the results can be
collected for the rest of the grace period only. To keep them, `stop` first.

The pod takes everything with it, the session's transcript included. Going on in an earlier run's
directory, as the dev box does for a parked run, is not possible here.

## What the agent could do

On the dev box root and systemd stand outside a run. Here the launcher, the `exec` verbs and the
agent are one user in one container, so these are weaker:

- **The kit is read-only by its file modes**, which its owner can change back. The runner's own check
  of a result, outside the pod, is the one to rely on.
- **`state` is asked inside the container.** The launcher writes the end after every process of the
  run is dead, and `state` doesn't say `ended` while the harness's launcher is alive, so an agent
  can't be collected early and go on. It can signal the launcher, though, which reads as a stop.
  So take a run as stopped only when you stopped it.
- **It can read the credentials directory**, as in a unit.

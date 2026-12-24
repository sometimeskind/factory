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
ClusterRole `factory-agent-read` and nothing else. No run uses it yet.

- **It may** get, list and watch the core resources the home cluster's read role lists, and
  everything in the API groups silhouette serves, ArgoCD's among them. The groups are named one
  by one, so an app that brings CRDs adds its group to `factory-agent/clusterrole.yaml` in the
  same PR; until then the account gets a Forbidden on them.
- **It may not** read Secrets or pod logs, mint a token, exec, attach, port-forward or write.
  `factory/orchestrator/tests/test_factory_silhouette_rbac.py` fails on any binding here that
  would let it.
- **No token is in the cluster or in git.** The operator mints a bound one through the
  TokenRequest API.

## Checks

CI renders every kustomization here and lints it with kube-linter (`.kube-linter.yaml`, the
homelab's rules). Dependabot bumps the image pins; the local-path manifest URL is bumped by hand.

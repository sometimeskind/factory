# deploy/silhouette

What runs on **silhouette**, the factory host: the Beelink as a standalone single-node Talos
cluster in the homelab's DMZ (homelab#4224). Its own ArgoCD syncs this directory from trunk
(homelab `factory-host/root-app.yaml`, homelab#4239). The Talos layer, the bootstrap and the admin
credentials live in homelab's `factory-host/`.

It lives here, not in homelab:
- it sits beside the program it runs (the factory's runs move here as pods, homelab#3913);
- the CI runner below can't block its own fix, since homelab's PRs and CI aren't in the way;
- the repo is public, so ArgoCD needs no deploy key.

Every PR here needs the operator's approval, and whatever merges here runs on the factory host.

| Path | Holds |
|------|-------|
| `local-path/` | rancher/local-path-provisioner, the default StorageClass, on the `local-path` user volume (`/var/mnt/local-path`). One disk, no replication: only rebuildable data goes there |
| `ci-runner/` | homelab's Validate runner, each job in its own pod (below) |

## The CI runner (homelab#4241)

- **The runner** is a StatefulSet running GitHub's runner image unmodified. The operator
  registers it once as `silhouette`, with the label `silhouette`, using a token from homelab's
  Settings → Actions → Runners → New self-hosted runner (it lasts an hour):

  ```
  kubectl --kubeconfig ~/.kube/silhouette.yaml -n ci-runner exec -it ci-runner-0 -- sh /scripts/register
  ```

  Until then the pod logs that it isn't registered. The registration is on the volume
  `ci-runner-state`, which only the runner pod mounts. No key that can mint runners or edit
  rulesets is on the host.
- **Each job runs in its own pod**, started by GitHub's Kubernetes container hooks from the job's
  `container:` image, `ghcr.io/sometimeskind/homelab-ci` (`images/homelab-ci/`). A job without a
  container is refused.
  - A job pod runs as `runner`, never root, mounts only the workspace volume `ci-runner-work`, gets
    no service account token, and is held to 6 GB (`job-template.yaml`).
  - The runner's ServiceAccount may manage pods, Jobs and Secrets in `ci-runner` only.
- **Egress is open**, as on pilot: flannel enforces no NetworkPolicy. Cilium or an egress proxy
  is an open decision on homelab#4241.
- **Cutover** is a homelab PR: Validate's `runs-on: [self-hosted, silhouette]` plus `container:`.

## Checks

CI renders every kustomization here and lints it with kube-linter (`.kube-linter.yaml`, the
homelab's rules). Dependabot bumps the image pins; the local-path manifest URL is bumped by hand.

# infra/silhouette

**silhouette**, the factory host (homelab#4224): the Beelink (Celeron N5095, 128 GB M.2 SATA SSD, 16 GB)
as a standalone single-node Talos cluster in the homelab's DMZ at `192.168.11.35` /
`fd00:0:0:11::35`. This Terraform root installs and bootstraps it. What then runs on it is
[`deploy/silhouette/`](../../deploy/silhouette/README.md), which its own ArgoCD syncs.

The factory and the homelab are developed and deployed independently. silhouette is the
factory's: it is not a node of the home cluster, its config is not in the homelab repo, and
nothing it needs runs in the cluster the factory changes (homelab#3898). What it still takes from
the homelab is the network (a DMZ address, OPNsense's DNS, a switch port) and, for now, a key in
the homelab's Terraform state bucket (`silhouette/terraform.tfstate`).

| Path | Holds |
|------|-------|
| `cluster.tf` | Image Factory installer, secrets, machine config, apply, bootstrap, kubeconfig |
| `bootstrap.tf`, `argocd-values.yaml`, `root-app.yaml` | Sealed Secrets, ArgoCD and the root app, as Talos inline manifests (Delivery) |
| `image/` | The Image Factory schematic (`intel-ucode`, `realtek-firmware`) and its installer and ISO URLs, copied from homelab's `talos/modules/talos-factory` |
| `variables.tf`, `outputs.tf` | Name, versions, addresses, NIC, disks, `bootstrap_ip`; talosconfig, kubeconfig, installer, ISO |
| `tests/` | `machine-config` renders the config with the real generator; `variables` covers the guards |
| `justfile` | `just tf <args>`: terraform with the state key |

## The node

- **Talos defaults** wherever nothing needs otherwise: flannel, kube-proxy, workload isolation,
  a secure `/var`. The machine config contract is pinned at v1.14 (not `talos_version`), so a
  Talos upgrade never restructures the config.
- **Static DMZ addressing**, OPNsense Unbound for DNS, and no control-plane taint.
- **Disk.** The SSD is split at install. EPHEMERAL (`/var`: images, logs, etcd) is capped at
  `ephemeral_max_size` (60 GB), and the rest is the `local-path` user volume
  (`/var/mnt/local-path`), behind the default StorageClass. Neither can fill the other. Changing
  the split later means wiping the node (`talosctl reset`).

## First build

1. Bench: Secure Boot off, power-on after AC loss, the SSD as the boot disk. The NIC goes on a
   DMZ access port of the ES208GP.
2. Boot the plain `metal-amd64.iso` of the pinned Talos version (the GitHub release; the installer
   in the machine config brings the extensions). The DMZ pool (.200–.250) gives maintenance
   mode a lease, which the console shows.
3. In `infra/silhouette`, on the workstation (its `just tf` reads the state key from 1Password),
   or on pilot inside an infra session window opened with `B2_NAME_PREFIX=silhouette/`. A default
   window's key reaches only the home cluster's state object, not this one:

   ```
   just tf init
   just tf plan -var bootstrap_ip=<lease>
   just tf apply -var bootstrap_ip=<lease>
   ```

   The config goes to the lease. The node installs to the SSD, reboots onto `192.168.11.35`, and
   bootstrap waits for it there (up to 20 minutes). The same apply bootstraps Sealed Secrets and
   ArgoCD, and ArgoCD takes `deploy/silhouette/` from there.
4. Later runs pass no variables. With no `bootstrap_ip`, everything talks to the static address.
   A new NIC or disk means new `interface` and `install_disk_wwid` defaults: read them with
   `talosctl get links` and `talosctl get disks -o yaml` (`--insecure` in maintenance mode).

## Delivery

`bootstrap.tf` puts three things in the machine config as inline manifests, which Talos creates
once and never updates (a chart bump goes through `talosctl upgrade-k8s`):

- **Sealed Secrets, with silhouette's own key.** The homelab's key never comes here: with it,
  the factory host could open every home secret. Losing this key costs only a re-seal of
  silhouette's few secrets, so it has no backup.
- **ArgoCD** (`argocd-values.yaml`): no SSO, no ingress, no notifications. Reach it with
  `kubectl port-forward -n argocd svc/argocd-server 8080:80` and the password in
  `argocd-initial-admin-secret`.
- **The root Application** `silhouette` (`root-app.yaml`), which syncs `deploy/silhouette/` of this
  repo from trunk, with auto-sync, prune and self-heal. The repo is public, so it needs no deploy
  key. Every PR here needs the operator's approval, and what merges under `deploy/` runs on the
  factory host.

## Credentials

`talosconfig` and `kubeconfig` are outputs. Save them on the **workstation**
(`~/.talos/silhouette.yaml`, `~/.kube/silhouette.yaml`), never on pilot, where agent sessions run
(homelab#1511). Where the factory host's own admin credentials finally live is homelab#3913's
question.

## Verification

```
talosctl --talosconfig ~/.talos/silhouette.yaml -n 192.168.11.35 health
talosctl --talosconfig ~/.talos/silhouette.yaml -n 192.168.11.35 get extensions
kubectl --kubeconfig ~/.kube/silhouette.yaml get nodes -o wide
kubectl --kubeconfig ~/.kube/silhouette.yaml -n argocd get applications
```

## Upgrades

Dependabot bumps the providers. The Talos, Kubernetes and chart versions in `variables.tf` are
bumped by hand: nothing reads variable defaults. The installer only takes effect at install, so a
Talos upgrade is `talosctl upgrade --image $(just tf output -raw talos_installer)` on the one
node, which reboots it. A Kubernetes or bootstrap-chart bump is `talosctl upgrade-k8s`.

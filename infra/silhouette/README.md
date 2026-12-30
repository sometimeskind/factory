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
| `bootstrap.tf`, `cilium-values.yaml`, `argocd-values.yaml`, `root-app.yaml` | Cilium, Sealed Secrets, ArgoCD and the root app, as Talos inline manifests (Delivery) |
| `image/` | The Image Factory schematic (`intel-ucode`, `realtek-firmware`) and its installer and ISO URLs, copied from homelab's `talos/modules/talos-factory` |
| `variables.tf`, `outputs.tf` | Name, versions, addresses, NIC, disks, `bootstrap_ip`; talosconfig, kubeconfig, installer, ISO |
| `tests/` | `machine-config` renders the config with the real generator; `variables` covers the guards |
| `justfile` | `just tf <args>`: terraform with the state key |

## The node

- **Cilium is the CNI** (`cilium-values.yaml`, homelab#4411), in place of Talos's flannel and
  kube-proxy and set up as on the home cluster. flannel enforces no NetworkPolicy, and the
  factory's run pods need one enforced to have a single exit (homelab#4356). Nothing here adds a
  policy, so a pod's egress is open until one selects it. A node built before this is moved over
  [by hand](#moving-a-running-node-to-cilium).
- **Talos defaults** wherever nothing needs otherwise: workload isolation, a secure `/var`. The
  machine config contract is pinned at v1.14 (not `talos_version`), so a Talos upgrade never
  restructures the config.
- **Static DMZ addressing**, OPNsense Unbound for DNS, and no control-plane taint.
- **A host route to the home cluster's private gateway**, `192.168.11.21/32` via the router
  (homelab#4483), so that pods here can reach Grafana. The address is in the node's own /24 but
  answers no ARP there, so without the route the node looks for it on the link and finds nothing.
  IPv4 only, as the pod network is. A node built before this gets it
  [by an apply](#the-route-to-the-home-private-gateway).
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
   bootstrap waits for it there (up to 20 minutes). The same apply bootstraps Cilium, Sealed
   Secrets and ArgoCD, and ArgoCD takes `deploy/silhouette/` from there. The node is NotReady
   until Cilium runs.
4. Later runs pass no variables. With no `bootstrap_ip`, everything talks to the static address.
   A new NIC or disk means new `interface` and `install_disk_wwid` defaults: read them with
   `talosctl get links` and `talosctl get disks -o yaml` (`--insecure` in maintenance mode).

## Moving a running node to Cilium

For the node as it was built with flannel and kube-proxy (homelab#4411); a rebuilt one comes up
with Cilium. It keeps the runners' registrations, the PVCs and the Sealed Secrets key, and it
reboots the node, so homelab's Validate waits meanwhile. The operator runs it, with silhouette's
admin credentials:

```
export KUBECONFIG=~/.kube/silhouette.yaml TALOSCONFIG=~/.talos/silhouette.yaml
```

1. Pick a quiet time: `kubectl -n ci-runner get pods` lists the three `runner-<n>` pods and no job
   pod.
2. Apply the config from this directory. The plan must change
   `talos_machine_configuration_apply.this` in place, and nothing else.

   ```
   just tf plan
   just tf apply
   ```

   Talos doesn't reboot for it. It creates Cilium's objects, since they are missing, and leaves
   flannel and kube-proxy running, since it prunes nothing. Pods may lose their network from here
   until the reboot: Cilium and flannel both hand out addresses from the node's pod subnet.
3. Wait for Cilium. It runs on the host network, so it doesn't need flannel:

   ```
   kubectl -n kube-system rollout status daemonset/cilium --timeout=10m
   kubectl -n kube-system rollout status deployment/cilium-operator --timeout=5m
   ```

4. Remove what Talos left. Only after the apply: before it, Talos creates them again. The first
   two commands list what there is, and the deletes should cover all of it. kube-proxy's ConfigMap
   has a hash in its name, so its delete looks the name up:

   ```
   kubectl -n kube-system get daemonset,configmap,serviceaccount -o name | grep -E 'flannel|kube-proxy'
   kubectl get clusterrole,clusterrolebinding -o name | grep -E 'flannel|kube-proxy'

   kubectl -n kube-system delete --ignore-not-found daemonset kube-flannel kube-proxy
   kubectl -n kube-system delete --ignore-not-found configmap kube-flannel-cfg
   kubectl -n kube-system get configmap -o name | grep kube-proxy-config- | xargs -r kubectl -n kube-system delete
   kubectl -n kube-system delete --ignore-not-found serviceaccount flannel kube-proxy
   kubectl delete --ignore-not-found clusterrole flannel
   kubectl delete --ignore-not-found clusterrolebinding flannel kube-proxy
   ```

   Run the two lists again: both print nothing.
5. Reboot. It clears flannel's interfaces and kube-proxy's rules, and every pod comes back on
   Cilium:

   ```
   talosctl -n 192.168.11.35 reboot
   talosctl -n 192.168.11.35 health
   ```

6. Run the [verification](#verification), the NetworkPolicy check included, then re-run a homelab
   Validate job and see it complete on a `silhouette-<n>` runner.

If the node doesn't come back on Cilium, the fallback is to wipe it (`talosctl reset`) and build it
again ([First build](#first-build)). That costs registering the three runners again, re-sealing
silhouette's secrets and saving new credentials.

## The route to the home private gateway

For a node that runs without the route to `192.168.11.21` (homelab#4483); a rebuilt one comes up
with it. The operator runs it, with the same credentials as
[the move to Cilium](#moving-a-running-node-to-cilium).

What has to hold first:

- **The node is on Cilium.** An apply carries the whole machine config, not only the route, so on a
  node still on flannel it starts the move to Cilium too. The plan doesn't show which: Terraform
  hides the config as sensitive. Look at the node instead:

  ```
  kubectl -n kube-system get daemonsets
  ```

  With `kube-flannel` or `kube-proxy` in the list, or no `cilium`, do
  [the move](#moving-a-running-node-to-cilium) first, all of it. Its apply brings the route with
  it, so skip to step 2 here afterwards.
- **For step 3, the router lets the node through.** OPNsense blocks the DMZ from the home
  cluster's service addresses. It needs a pair of rules for silhouette to `192.168.11.21` on 443
  (homelab#4423), which are not in this repo. The apply doesn't wait for them, only the check does.

1. Apply the config from this directory. The plan must change
   `talos_machine_configuration_apply.this` in place, and nothing else. Talos adds a route without
   a reboot.

   ```
   just tf plan
   just tf apply
   ```

2. See the route on the node, `192.168.11.21/32` with gateway `192.168.11.1`, and both default
   routes still there:

   ```
   talosctl -n 192.168.11.35 get routes
   ```

3. Open a TCP connection to the gateway from a pod:

   ```
   kubectl run gateway-check --rm -i --restart=Never --image=busybox:1.37 -- nc -zv -w 5 192.168.11.21 443
   ```

   It prints `open`. When it times out with the route in place, look at the router's rules.

## Delivery

`bootstrap.tf` puts four things in the machine config as inline manifests, which Talos creates
once and never updates (a change to one needs [a sync](#syncing-the-inline-manifests) after the
apply):

- **Cilium** (`cilium-values.yaml`), without which no other pod gets a network. Its CRDs come from
  its operator.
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

### Syncing the inline manifests

After an apply that changes one of the four (a chart version, a values file, `root-app.yaml`), the
objects already on the cluster are still the old ones. `talosctl upgrade-k8s` to the Kubernetes
version the node already runs updates them. The operator runs it on the workstation, once the apply
is done, first as a dry run:

```
export KUBECONFIG=~/.kube/silhouette.yaml TALOSCONFIG=~/.talos/silhouette.yaml
k8s=$(kubectl version -o json | jq -r .serverVersion.gitVersion)
talosctl -n 192.168.11.35 upgrade-k8s --to "$k8s" --dry-run
talosctl -n 192.168.11.35 upgrade-k8s --to "$k8s"
```

**The sync also deletes**: every object that has left the inline manifests goes, even one that
something in the cluster manages by now. The dry run lists those as pruned, so read it before the
second command. Afterwards, look at the object the change was about: it has the new values.

Homelab's `/sync-manifests` skill is not for this: it names a home cluster node.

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
kubectl --kubeconfig ~/.kube/silhouette.yaml -n kube-system get daemonsets
kubectl --kubeconfig ~/.kube/silhouette.yaml -n kube-system exec ds/cilium -- cilium-dbg status --brief
```

The DaemonSets are `cilium` and `cilium-envoy`, with no `kube-flannel` or `kube-proxy`.

That NetworkPolicy is enforced: the same probe, a TCP connection to OPNsense's DNS, succeeds
before the policy and fails under it.

```
export KUBECONFIG=~/.kube/silhouette.yaml
kubectl create namespace netpol-check
kubectl -n netpol-check run before --rm -i --restart=Never --image=busybox:1.37 -- nc -zv -w 5 192.168.11.1 53
kubectl apply -f - <<'EOF'
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: deny-egress
  namespace: netpol-check
spec:
  podSelector: {}
  policyTypes: [Egress]
EOF
kubectl -n netpol-check run after --rm -i --restart=Never --image=busybox:1.37 -- nc -zv -w 5 192.168.11.1 53
kubectl delete namespace netpol-check
```

## Upgrades

Dependabot bumps the providers. The Talos, Kubernetes and chart versions in `variables.tf` are
bumped by hand: nothing reads variable defaults. The installer only takes effect at install, so a
Talos upgrade is `talosctl upgrade --image $(just tf output -raw talos_installer)` on the one
node, which reboots it. A Kubernetes or bootstrap-chart bump is an apply, then `talosctl upgrade-k8s`:
to the new version for Kubernetes, and to the running one for a chart
([the sync](#syncing-the-inline-manifests)).

A Kubernetes minor waits for a Cilium release whose compatibility matrix lists it, as on the home
cluster: Cilium 1.20 stops at Kubernetes 1.36.

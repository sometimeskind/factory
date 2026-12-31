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
- **IPv4 and IPv6 for pods and Services** (homelab#4796), IPv4 first, so a Service that names no
  family is IPv4 only. A node built before this gets IPv6
  [in a window](#giving-a-running-node-ipv6).

  | | IPv4 | IPv6 |
  |---|------|------|
  | Pods | `10.244.0.0/16` | `fd00:0:5::/48` |
  | Services | `10.96.0.0/12` | `fd00:0:6::/112` |

  Pods leave with the node's address of the same family. The node's IPv6 address is a private one,
  so count on IPv6 for the local network only, not for the internet.
- **A host route to the home cluster's private gateway**, `192.168.11.21/32` via the router
  (homelab#4483), so that pods here can reach Grafana. The address is in the node's own /24 but
  answers no ARP there, so without the route the node looks for it on the link and finds nothing.
  IPv4 only: the router lets silhouette reach the gateway's IPv4 address and not its IPv6 one. A
  node built before this gets it [by an apply](#the-route-to-the-home-private-gateway).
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

## Giving a running node IPv6

For the node as it was built with IPv4 only (homelab#4796); a rebuilt one comes up with both
families. The operator runs it in one window, on the workstation, with the same credentials as
[the move to Cilium](#moving-a-running-node-to-cilium). It reboots the node once and restarts every
pod. Nothing here was tried on silhouette before it was written: where a step says what to expect,
check it before going on.

- **The order matters.** Cilium's agent waits for a pod range of each family that is on, and a node
  gets its ranges only when it registers. Syncing the manifests before the node has an IPv6 range
  leaves the only node without a pod network. If that happened, do steps 2 and 3 of the window: they
  give the node the range that the agent waits for.
- **The `terraform-apply` item is not Done after the apply**, nor after the sync, though its text
  names only those two. Mark it Done when step 9 is through: the deploy check starts from it.

### Before the window

1. **The ranges are free.** On the router, look for `fd00:0:5:` and `fd00:0:6:` in the IPv6 routes, and
   in the interfaces, the firewall's aliases and the VPN's routes:

   ```
   netstat -rn -f inet6 | grep -E 'fd00:0:[56]:'
   ```

   It prints nothing. If a range is taken, stop: another one is a change to `cluster.tf` and its test.
2. **Nothing works on silhouette.** `ci-runner` has the three `runner-<n>` pods and no job pod, and
   `factory-runs` has only the proxies. If a stage has `runs_on = "silhouette"` by now, pause the
   factory first. Homelab's Validate waits while the node is away.

   ```
   kubectl -n ci-runner get pods
   kubectl -n factory-runs get pods
   ```

3. **The volumes can take it.** Deleting a node object deletes no claim, no volume and no directory.
   What would lose data is a claim that goes with its pod, or a volume that is tied to another node
   name. Save what is there, to compare with afterwards:

   ```
   mkdir -p ~/silhouette-ipv6
   kubectl get node silhouette -o yaml > ~/silhouette-ipv6/node.yaml
   kubectl get pvc -A -o custom-columns='NS:.metadata.namespace,NAME:.metadata.name,PHASE:.status.phase,VOLUME:.spec.volumeName' > ~/silhouette-ipv6/pvc
   talosctl -n 192.168.11.35 list /var/mnt/local-path > ~/silhouette-ipv6/directories
   cat ~/silhouette-ipv6/pvc ~/silhouette-ipv6/directories
   kubectl get pvc -A -o json | jq -r '.items[] | select(.metadata.ownerReferences or .metadata.deletionTimestamp) | "\(.metadata.namespace)/\(.metadata.name)"'
   kubectl get pv -o json | jq -r '.items[] | "\(.metadata.name) \([.spec.nodeAffinity.required.nodeSelectorTerms[]?.matchExpressions[]?.values[]?] | join(","))"'
   ```

   Every claim is `Bound` and has a directory. The first `jq`, which looks for claims with an owner or
   on their way out, prints nothing. The second prints `silhouette` beside every volume. Otherwise
   stop. Nothing on local-path is backed up, so copy out first what must not be lost.

### The window

1. **Apply the config** from this directory. The plan must change
   `talos_machine_configuration_apply.this` in place, and nothing else.

   ```
   just tf plan
   just tf apply
   ```

   The API server is away for a moment while its pod is replaced. Cilium stays as it was.
2. **See that the control plane has the new ranges.** A node that registers before that gets an IPv4
   range alone.

   ```
   kubectl -n kube-system get pod kube-controller-manager-silhouette kube-apiserver-silhouette -o yaml | grep -E -- '--(cluster-cidr|service-cluster-ip-range)='
   ```

   `--cluster-cidr` has both pod ranges, and `--service-cluster-ip-range` has both service ranges,
   once for each of the two pods. Wait until it does.
3. **Delete the node object and reboot at once**, so that the node registers again. Without the
   object the cluster starts to remove the node's pods, and only a restart of the kubelet makes a
   new one.

   ```
   kubectl delete node silhouette
   talosctl -n 192.168.11.35 reboot
   talosctl -n 192.168.11.35 health
   ```

4. **See two pod ranges.** Don't go on to step 6 without them.

   ```
   kubectl get node silhouette -o jsonpath='{.spec.podCIDRs}{"\n"}{.status.addresses}{"\n"}'
   ```

   The first line has a range from `10.244.0.0/16` and one from `fd00:0:5::/48`, the second an
   `InternalIP` of each family. With one range, go back to step 2 and repeat step 3. With one address
   but two ranges, the kubelet has not taken the new `nodeIP`: look at
   `talosctl -n 192.168.11.35 get nodeips -o yaml`.
5. **See the second service range.** The sync needs it, since it gives `kube-dns` an IPv6 address.

   ```
   kubectl get servicecidrs
   ```

   The API server should have added `fd00:0:6::/112` to its own object, `kubernetes`. On the home
   cluster it did, but some minutes after the second range was also made by hand. So if `kubernetes`
   still has IPv4 alone after five minutes, make the range by hand:

   ```
   kubectl apply -f - <<'EOF'
   apiVersion: networking.k8s.io/v1
   kind: ServiceCIDR
   metadata:
     name: kubernetes-ipv6
   spec:
     cidrs: ["fd00:0:6::/112"]
   EOF
   kubectl get servicecidr kubernetes-ipv6 -o jsonpath='{.status.conditions}{"\n"}'
   ```

   It becomes `Ready`. It may stay when `kubernetes` gets the range too: the home cluster has both.
6. **Sync the manifests**: [the two commands](#syncing-the-inline-manifests), the dry run first. The
   dry run should change `cilium-config` (IPv6 on, and its native routing range),
   `cilium-envoy-config`, and the Service `kube-dns`, and prune nothing. Talos writes `kube-dns`
   itself, so it is the one Service that gets an address of each family here. Then look at both:

   ```
   kubectl -n kube-system get configmap cilium-config -o yaml | grep ipv6
   kubectl -n kube-system get service kube-dns -o jsonpath='{.spec.clusterIPs}{"\n"}'
   ```

   `enable-ipv6` is `"true"`, `ipv6-native-routing-cidr` is `fd00:0:5::/48`, and `kube-dns` has
   `10.96.0.10` and `fd00:0:6::a`.
7. **Restart Cilium.** The sync changes its ConfigMaps, which running pods don't read again:

   ```
   kubectl -n kube-system rollout restart daemonset/cilium daemonset/cilium-envoy deployment/cilium-operator
   kubectl -n kube-system rollout status daemonset/cilium --timeout=10m
   kubectl -n kube-system rollout status daemonset/cilium-envoy --timeout=5m
   kubectl -n kube-system rollout status deployment/cilium-operator --timeout=5m
   kubectl -n kube-system exec ds/cilium -- cilium-dbg status | grep -E 'IPAM|Masquerading'
   ```

   `IPAM` shows addresses of both families. An agent that doesn't get Ready is waiting for a range:
   step 4.
8. **Restart the pods that have one address.** A pod gets its addresses when it starts, so those
   from before step 7 stay on IPv4. This lists them, whatever they are:

   ```
   kubectl get pods -A -o json | jq -r '.items[] | select(.spec.hostNetwork != true and .status.phase == "Running" and (.status.podIPs | length) < 2) | "\(.metadata.namespace) \(.metadata.name)"' | tee ~/silhouette-ipv6/one-address
   ```

   Two of them matter now: **CoreDNS**, since `kube-dns` has nothing behind its IPv6 address until it
   restarts, and **the stages' proxies**, which are what reaches the home API server for a run. The
   rest can follow in the same go:

   ```
   kubectl -n kube-system rollout restart deployment/coredns
   kubectl -n kube-system rollout status deployment/coredns --timeout=5m
   kubectl -n factory-runs delete pods -l factory.prins.id/proxy
   grep -vE '^(kube-system coredns-|factory-runs )' ~/silhouette-ipv6/one-address | xargs -r -n2 kubectl delete pod -n
   ```

   Run the list again once they are up: it prints nothing. A CI job that a runner took up after the
   reboot is cut off by this: run it again.
9. **Check it**, all of the next section, then mark the `terraform-apply` item Done.

### Checking IPv6

1. A new pod and a `PreferDualStack` Service have an address of each family:

   ```
   kubectl create namespace ipv6-check
   kubectl -n ipv6-check run web --image=busybox:1.37 --labels=app=web -- httpd -f -p 8080
   kubectl -n ipv6-check wait --for=condition=Ready pod/web --timeout=2m
   kubectl apply -f - <<'EOF'
   apiVersion: v1
   kind: Service
   metadata:
     name: web
     namespace: ipv6-check
   spec:
     ipFamilyPolicy: PreferDualStack
     selector:
       app: web
     ports:
     - port: 8080
   EOF
   WEB6=$(kubectl -n ipv6-check get pod web -o json | jq -r '.status.podIPs[].ip | select(contains(":"))')
   SERVICE=$(kubectl -n ipv6-check get service web -o jsonpath='{.spec.clusterIPs[*]}')
   echo "pod: $WEB6, service: $SERVICE"
   ```

2. From a pod under no policy, all of these print `open`: the Service on both addresses, the other
   pod, the home API server and silhouette's own, the last three over IPv6.

   ```
   kubectl -n ipv6-check run probe --rm -i --restart=Never --image=busybox:1.37 -- \
     sh -c "for ip in $SERVICE $WEB6; do nc -zv -w 5 \$ip 8080; done; for ip in fd00:0:0:11::32 fd00:0:0:11::35; do nc -zv -w 5 \$ip 6443; done"
   ```

3. From a pod with a run's labels, the first two print `open`, its stage's proxy and the Grafana
   gate. The three IPv6 addresses time out. They were open in step 2, so it is the policy that
   stops them.

   ```
   kubectl -n factory-runs run ipv6-check --rm -i --restart=Never --image=busybox:1.37 \
     --labels=factory.prins.id/run=review-20260101T000000Z-000000,factory.prins.id/stage=review -- \
     sh -c "nc -zv -w 5 10.96.0.88 3128; nc -zv -w 5 10.96.0.64 8080; nc -zv -w 5 $WEB6 8080; for ip in fd00:0:0:11::32 fd00:0:0:11::35; do nc -zv -w 5 \$ip 6443; done"
   ```

4. From a pod that stands for a CI job, `github.com` prints `open` and the three time out:

   ```
   kubectl -n ci-runner run ipv6-check --rm -i --restart=Never --image=busybox:1.37 -- \
     sh -c "nc -zv -w 5 github.com 443; nc -zv -w 5 $WEB6 8080; for ip in fd00:0:0:11::32 fd00:0:0:11::35; do nc -zv -w 5 \$ip 6443; done"
   ```

   Then from one with a runner's label. The home API server and the other pod time out here too.
   silhouette's own API server is left out: a runner may reach it.

   ```
   kubectl -n ci-runner run ipv6-check-runner --rm -i --restart=Never --image=busybox:1.37 --labels=app=ci-runner -- \
     sh -c "nc -zv -w 5 github.com 443; nc -zv -w 5 $WEB6 8080; nc -zv -w 5 fd00:0:0:11::32 6443"
   ```

5. The volumes are the ones from before. Both `diff`s print nothing:

   ```
   kubectl get pvc -A -o custom-columns='NS:.metadata.namespace,NAME:.metadata.name,PHASE:.status.phase,VOLUME:.spec.volumeName' | diff ~/silhouette-ipv6/pvc -
   talosctl -n 192.168.11.35 list /var/mnt/local-path | diff ~/silhouette-ipv6/directories -
   ```

   And the data is in them: the three runners show as idle in homelab's Settings without a new
   registration, and silhouette's Grafana has metrics from before the window.
6. Every Application is Synced and Healthy, every pod runs, and a homelab Validate job that is run
   again completes on a `silhouette-<n>` runner:

   ```
   kubectl -n argocd get applications
   kubectl get pods -A
   kubectl delete namespace ipv6-check
   ```

### The way back

Two things to know. Cilium must stop using IPv6 **before** the node loses its IPv6 range, and a
controller manager without an IPv6 range is expected to refuse to start while the node object still
has one, so the node object goes right after the apply. As above, none of this was tried.

1. **Only if the sync has run** (step 6): turn IPv6 off in Cilium, and take `kube-dns` back to one
   address while the API server still knows both ranges. This alone brings the pod network back
   when IPv6 is what broke it, so it is also the first aid.

   ```
   kubectl -n kube-system patch configmap cilium-config --type merge -p '{"data":{"enable-ipv6":"false"}}'
   kubectl -n kube-system rollout restart daemonset/cilium deployment/cilium-operator
   kubectl -n kube-system rollout status daemonset/cilium --timeout=10m
   kubectl -n kube-system patch service kube-dns --type merge -p '{"spec":{"ipFamilyPolicy":"SingleStack","ipFamilies":["IPv4"],"clusterIPs":["10.96.0.10"]}}'
   ```

2. Delete what else has an IPv6 Service address, `ipv6-check` for one. This lists the Services:

   ```
   kubectl get services -A -o json | jq -r '.items[] | select((.spec.ipFamilies // []) | index("IPv6")) | "\(.metadata.namespace)/\(.metadata.name)"'
   ```

3. Revert the pull request. From the reverted trunk (or, sooner, from a checkout of the commit
   before it) apply, then at once delete the node object and reboot:

   ```
   just tf plan
   just tf apply
   kubectl delete node silhouette
   talosctl -n 192.168.11.35 reboot
   talosctl -n 192.168.11.35 health
   ```

4. If the sync had run, [sync](#syncing-the-inline-manifests) again and restart Cilium as in step 7
   of the window. The node then has one pod range and the pods one address each.
5. The `ServiceCIDR` objects may keep the IPv6 range. With no Service in it, that does nothing.

If the node doesn't come back at all, the fallback is the same as for
[the move to Cilium](#moving-a-running-node-to-cilium): wipe it and build it again. That loses what
is on local-path.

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

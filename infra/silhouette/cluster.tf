# The factory host: one Talos node on the Beelink (N5095, 128 GB M.2 SATA SSD), a cluster of its
# own, separate from the home cluster it changes (homelab#3898). Cilium is its CNI, in place of
# Talos's flannel and kube-proxy, so NetworkPolicy is enforced (homelab#4411).
# Its workloads come from its own ArgoCD (bootstrap.tf, homelab#4239): the CI runner (homelab#4214) and the
# factory's runs (homelab#3913) move onto it later. README.md.

module "installer" {
  source        = "./image"
  talos_version = var.talos_version
  extensions    = ["intel-ucode", "realtek-firmware"]
}

locals {
  # Maintenance mode on the DHCP lease for the first apply, the static address after.
  talos_endpoint = coalesce(var.bootstrap_ip, var.node_ipv4)

  # Machine config version contract, pinned like talos/ and hetzner/ (homelab#2078): never
  # var.talos_version, so a Talos upgrade never restructures the config. Moving it is a
  # migration: homelab docs/cluster/notes/talos-config-contract-pinned.md.
  talos_config_contract = "v1.14"

  # The pod and service ranges, one per family (homelab#4796). The IPv4 ones are Talos's defaults,
  # the IPv6 ones are silhouette's own, not the home cluster's. Cilium is told the pod ranges too
  # (bootstrap.tf) and must agree with them; tests/machine-config.tftest.hcl. A node gets its pod
  # ranges when it registers, so changing one takes more than an apply: README.md, "Giving a
  # running node IPv6".
  pod_cidr          = "10.244.0.0/16"
  pod_cidr_ipv6     = "fd00:0:5::/48"
  service_cidr      = "10.96.0.0/12"
  service_cidr_ipv6 = "fd00:0:6::/112"
}

resource "talos_machine_secrets" "this" {
  # Only picks the feature contract at Create. A later bump would plan every secret as
  # unknown (seen on the edge, homelab#1707); the secrets must never change after bootstrap.
  talos_version = "v${var.talos_version}"

  lifecycle {
    ignore_changes = [talos_version]
  }
}

data "talos_client_configuration" "this" {
  cluster_name         = var.name
  client_configuration = talos_machine_secrets.this.client_configuration
  endpoints            = [var.node_ipv4]
  nodes                = [var.node_ipv4]
}

data "talos_machine_configuration" "this" {
  cluster_name       = var.name
  cluster_endpoint   = "https://${var.node_ipv4}:6443"
  machine_type       = "controlplane"
  machine_secrets    = talos_machine_secrets.this.machine_secrets
  talos_version      = local.talos_config_contract
  kubernetes_version = var.kubernetes_version
  docs               = false
  examples           = false

  # Talos defaults wherever nothing needs otherwise: NTP, weekly fstrim, workload isolation
  # and a nosuid,nodev /var. Under the v1.14 contract every
  # patch targets the multi-doc document, never the matching v1alpha1 field
  # (homelab docs/cluster/notes/talos-config-contract-pinned.md); tests/machine-config.tftest.hcl.
  config_patches = concat(local.bootstrap_patches, [
    # Cilium replaces flannel and kube-proxy, as on home (homelab talos/cluster.tf). Flannel is
    # off when its document is absent. kube-proxy is not: without its document Talos falls back
    # to v1alpha1, where it is on, so the document stays with enabled = false.
    yamlencode({ apiVersion = "v1alpha1", kind = "KubeFlannelCNIConfig", "$patch" = "delete" }),
    yamlencode({ apiVersion = "v1alpha1", kind = "KubeProxyConfig", enabled = false }),

    # IPv4 first: a Service that names no family gets the first range's, and the addresses that the
    # factory's runs are given (deploy/silhouette/README.md) are IPv4.
    yamlencode({
      apiVersion     = "v1alpha1"
      kind           = "KubeNetworkConfig"
      podSubnets     = [local.pod_cidr, local.pod_cidr_ipv6]
      serviceSubnets = [local.service_cidr, local.service_cidr_ipv6]
    }),

    # Only read at install time: an installed node ignores it, and upgrades pass the
    # installer image explicitly (README.md, "Upgrades").
    yamlencode({
      apiVersion = "v1alpha1"
      kind       = "UnattendedInstallConfig"
      installer  = { image = module.installer.factory_installer }
      provisioning = {
        diskSelector = { match = "disk.wwid == \"${var.install_disk_wwid}\"" }
        wipe         = false
      }
    }),

    # The 128 GB SSD is split at install: EPHEMERAL (/var: images, logs, etcd) is capped,
    # and the rest is the local-path user volume for PVCs (CI workspaces, later the factory's
    # runs), so neither can fill the other. Read at install only: changing either later means
    # wiping the node (`talosctl reset`), which is cheap only while it holds nothing.
    yamlencode({
      apiVersion = "v1alpha1"
      kind       = "VolumeConfig"
      name       = "EPHEMERAL"
      provisioning = {
        maxSize = var.ephemeral_max_size
      }
    }),
    yamlencode({
      apiVersion = "v1alpha1"
      kind       = "UserVolumeConfig"
      name       = "local-path"
      provisioning = {
        diskSelector = { match = "disk.wwid == \"${var.install_disk_wwid}\"" }
        # Talos rejects a user volume without minSize or maxSize (homelab talos/cluster.tf, homelab#1420).
        minSize = "20GB"
        grow    = true
      }
      filesystem = {
        type = "xfs"
      }
    }),

    yamlencode({
      apiVersion = "v1alpha1"
      kind       = "HostnameConfig"
      auto       = "off"
      hostname   = var.name
    }),

    # Static addressing on the DMZ, like the home nodes (homelab talos/cluster.tf, homelab#477). No DHCP:
    # the maintenance-mode lease is dropped once this applies.
    yamlencode({
      machine = {
        network = {
          interfaces = [{
            interface = var.interface
            addresses = ["${var.node_ipv4}/24", "${var.node_ipv6}/64"]
            routes = [
              { network = "0.0.0.0/0", gateway = "192.168.11.1" },
              { network = "::/0", gateway = "fd00:0:0:11::1" },
              # The home cluster's private gateway, for Grafana (homelab#4483). Its address is in the
              # node's own /24 but answers no ARP there: only the router knows the way.
              { network = "192.168.11.21/32", gateway = "192.168.11.1" },
            ]
          }]
        }
      }
      cluster = {
        etcd = {
          advertisedSubnets = ["${var.node_ipv4}/32"]
        }
      }
    }),

    # OPNsense Unbound, as on the home nodes (homelab talos/locals.tf). It is the router, not the
    # home cluster, so the factory host still doesn't depend on the cluster it changes.
    yamlencode({
      apiVersion  = "v1alpha1"
      kind        = "ResolverConfig"
      nameservers = [{ address = "fd00:0:0:11::1" }, { address = "192.168.11.1" }]
    }),

    # Pin the kubelet to the two static addresses, so that the node registers both. Single node:
    # drop the generated control-plane taint so workloads schedule (what v1alpha1
    # cluster.allowSchedulingOnControlPlanes did).
    yamlencode({
      apiVersion = "v1alpha1"
      kind       = "KubeNodeConfig"
      nodeIP = {
        validSubnets = ["${var.node_ipv4}/32", "${var.node_ipv6}/128"]
      }
      taints = {
        "node-role.kubernetes.io/control-plane" = { "$patch" = "delete" }
      }
    }),

    # Image GC below the 80% disk alert line, as on the home nodes (homelab#1134); the SSD is
    # 128 GB and CI images are large.
    yamlencode({
      apiVersion = "v1alpha1"
      kind       = "KubeletConfig"
      config = {
        imageGCHighThresholdPercent = 75
        imageGCLowThresholdPercent  = 65
      }
    }),
  ])
}

resource "talos_machine_configuration_apply" "this" {
  client_configuration        = talos_machine_secrets.this.client_configuration
  machine_configuration_input = data.talos_machine_configuration.this.machine_configuration
  node                        = local.talos_endpoint
  endpoint                    = local.talos_endpoint

  timeouts = {
    create = "15m"
  }
}

# After the first apply the node installs to the SSD, reboots and comes up on node_ipv4,
# so bootstrap and the kubeconfig always talk to the static address; the timeout covers
# the install and reboot.
resource "talos_machine_bootstrap" "this" {
  depends_on           = [talos_machine_configuration_apply.this]
  client_configuration = talos_machine_secrets.this.client_configuration
  node                 = var.node_ipv4
  endpoint             = var.node_ipv4

  timeouts = {
    create = "20m"
  }
}

# No talos_cluster_health data source, as on the edge: it would block every plan while the
# node is unhealthy. `talosctl health` is the check (README.md, "Verification").
resource "talos_cluster_kubeconfig" "this" {
  depends_on           = [talos_machine_bootstrap.this]
  client_configuration = talos_machine_secrets.this.client_configuration
  node                 = var.node_ipv4
  endpoint             = var.node_ipv4
}

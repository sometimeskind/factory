# Renders the factory host's machine config with the REAL siderolabs/talos config generator
# and asserts on its document layout (like homelab hetzner/tests/machine-config.tftest.hcl). Offline:
# the factory module is stubbed, so nothing touches the image factory or the node. Run
# "secrets" applies only talos_machine_secrets (a throwaway bundle generated in-process) so
# that run "render" can read the config data source during a plan. Never turn "render" into
# an apply.
#
# Run with: terraform -chdir=infra/silhouette init -backend=false && terraform -chdir=infra/silhouette test -filter=tests/machine-config.tftest.hcl

override_module {
  target = module.installer
  outputs = {
    factory_installer = "factory.talos.dev/metal-installer/aabbccdd11223344:v1.14.8"
    factory_iso       = "https://factory.talos.dev/image/aabbccdd11223344/v1.14.8/metal-amd64.iso"
  }
}

# The bootstrap charts, stubbed: the tests stay offline (no chart downloads).
override_data {
  target = data.helm_template.cilium
  values = { manifest = "apiVersion: apps/v1\nkind: DaemonSet\nmetadata:\n  name: cilium\n  namespace: kube-system\n" }
}
override_data {
  target = data.helm_template.sealed_secrets
  values = { manifest = "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: sealed-secrets\n  namespace: sealed-secrets\n" }
}
override_data {
  target = data.helm_template.argocd
  values = { manifest = "apiVersion: apps/v1\nkind: StatefulSet\nmetadata:\n  name: argocd-application-controller\n  namespace: argocd\n" }
}

variables {
  interface = "enp1s0"
}

run "secrets" {
  plan_options {
    target = [talos_machine_secrets.this]
  }
}

# Assertions pick a document by kind with
#   [for d in split("\n---\n", <config>) : yamldecode(d) if try(yamldecode(d).kind, "") == "<Kind>"][0]
# and the v1alpha1 document as the one without a kind.
run "render" {
  command = plan

  assert {
    condition = join(",", sort([
      for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) :
      try(yamldecode(d).kind, "v1alpha1") if trimspace(d) != ""
      ])) == join(",", [
      "DiscoveryIdentityConfig", "DiscoveryServiceConfig", "FilesystemTrimConfig", "HostnameConfig", "KubeAPIServerCAConfig", "KubeAPIServerConfig", "KubeAdmissionControlConfig", "KubeAggregatorCAConfig", "KubeAuditPolicyConfig", "KubeAuthenticationConfig", "KubeAuthorizerConfig", "KubeAuthorizerConfig", "KubeClusterConfig", "KubeControllerManagerConfig", "KubeCoreDNSConfig", "KubeEtcdEncryptionConfig", "KubeInlineManifestConfig", "KubeInlineManifestConfig", "KubeInlineManifestConfig", "KubeNetworkConfig", "KubeNodeConfig", "KubePrismConfig", "KubeProxyConfig", "KubeSchedulerConfig", "KubeServiceAccountConfig", "KubeletConfig", "ResolverConfig", "SecurityProfileConfig", "UnattendedInstallConfig", "UserVolumeConfig", "VolumeConfig", "v1alpha1",
    ])
    error_message = "Document set changed. No KubeFlannelCNIConfig (Cilium is the CNI). Other changes mean the contract or provider moved (local.talos_config_contract)."
  }
  assert {
    condition = alltrue([
      for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) :
      !can(yamldecode(d).machine.install) && !can(yamldecode(d).machine.kubelet) && !can(yamldecode(d).machine.network.hostname) &&
      !can(yamldecode(d).cluster.allowSchedulingOnControlPlanes) && !can(yamldecode(d).cluster.apiServer)
      if !can(yamldecode(d).kind)
    ])
    error_message = "The v1alpha1 document must not set fields that have a v1.14 document (install, kubelet, hostname, allowSchedulingOnControlPlanes, apiServer): they conflict and the node rejects the config."
  }

  assert {
    condition = (
      [for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if !can(yamldecode(d).kind) && can(yamldecode(d).machine)][0].machine.network.interfaces[0].interface == "enp1s0" &&
      [for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if !can(yamldecode(d).kind) && can(yamldecode(d).machine)][0].machine.network.interfaces[0].addresses == ["192.168.11.35/24", "fd00:0:0:11::35/64"] &&
      !can([for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if !can(yamldecode(d).kind) && can(yamldecode(d).machine)][0].machine.network.interfaces[0].dhcp) &&
      [for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if !can(yamldecode(d).kind) && can(yamldecode(d).machine)][0].cluster.etcd.advertisedSubnets == ["192.168.11.35/32"]
    )
    error_message = "The node must come up on its static DMZ addresses (no DHCP), with etcd on 192.168.11.35."
  }

  assert {
    condition = [for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if !can(yamldecode(d).kind) && can(yamldecode(d).machine)][0].machine.network.interfaces[0].routes == [
      { network = "0.0.0.0/0", gateway = "192.168.11.1" },
      { network = "::/0", gateway = "fd00:0:0:11::1" },
      { network = "192.168.11.21/32", gateway = "192.168.11.1" },
    ]
    error_message = "The node needs both default routes, and a host route through the router to the home cluster's private gateway, 192.168.11.21: it is in the node's subnet but answers no ARP there."
  }

  assert {
    condition = (
      [for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "KubeNodeConfig"][0].nodeIP.validSubnets == ["192.168.11.35/32", "fd00:0:0:11::35/128"] &&
      !can([for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "KubeNodeConfig"][0].taints["node-role.kubernetes.io/control-plane"])
    )
    error_message = "The kubelet must register the two static addresses and no other, and the control-plane taint must be gone so the single node schedules workloads."
  }

  assert {
    condition = (
      [for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "UnattendedInstallConfig"][0].installer.image == "factory.talos.dev/metal-installer/aabbccdd11223344:v1.14.8" &&
      [for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "UnattendedInstallConfig"][0].provisioning.diskSelector.match == "disk.wwid == \"naa.53a5a270090c1292\"" &&
      [for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "HostnameConfig"][0].hostname == "silhouette" &&
      [for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "HostnameConfig"][0].auto == "off"
    )
    error_message = "The node must install the factory installer onto the SSD and be named silhouette."
  }

  assert {
    condition     = [for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "KubeProxyConfig"][0].enabled == false
    error_message = "KubeProxyConfig must set enabled: false (Cilium replaces kube-proxy). Deleting the document is not enough: Talos falls back to v1alpha1, which defaults kube-proxy to enabled."
  }

  assert {
    condition = (
      yamldecode([for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "KubeInlineManifestConfig" && try(yamldecode(d).name, "") == "cilium"][0].manifest).kind == "DaemonSet" &&
      yamldecode([for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "KubeInlineManifestConfig" && try(yamldecode(d).name, "") == "cilium"][0].manifest).metadata.name == "cilium"
    )
    error_message = "The config must carry the Cilium chart's render as an inline manifest: with flannel gone, a rebuilt node has no other CNI."
  }

  assert {
    condition = (
      [for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "KubeNetworkConfig"][0].podSubnets == ["10.244.0.0/16", "fd00:0:5::/48"] &&
      [for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "KubeNetworkConfig"][0].serviceSubnets == ["10.96.0.0/12", "fd00:0:6::/112"]
    )
    error_message = "The cluster has a pod range and a service range of each family, IPv4 first: a Service that names no family gets the first one's, and the proxies and the Grafana gate have fixed IPv4 addresses."
  }

  assert {
    condition = (
      yamldecode(data.helm_template.cilium.values[0]).ipv6.enabled == true &&
      yamldecode(data.helm_template.cilium.values[1]).ipv4NativeRoutingCIDR == "10.244.0.0/16" &&
      yamldecode(data.helm_template.cilium.values[1]).ipv6NativeRoutingCIDR == "fd00:0:5::/48" &&
      yamldecode(data.helm_template.cilium.values[0]).kubeProxyReplacement == true
    )
    error_message = "Cilium must replace kube-proxy and have IPv6 on, and its native routing CIDRs must be the cluster's pod subnets: traffic outside them is masqueraded."
  }

  assert {
    condition = (
      [for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "SecurityProfileConfig"][0].workloadIsolation == true &&
      [for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "VolumeConfig" && try(yamldecode(d).name, "") == "EPHEMERAL"][0].mount.secure == true
    )
    error_message = "Keep the Talos defaults: workload isolation and a secure /var."
  }
  assert {
    condition = (
      [for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "VolumeConfig" && try(yamldecode(d).name, "") == "EPHEMERAL"][0].provisioning.maxSize == "60GB" &&
      [for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "UserVolumeConfig"][0].name == "local-path" &&
      [for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "UserVolumeConfig"][0].provisioning.grow == true &&
      [for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "UserVolumeConfig"][0].provisioning.diskSelector.match == "disk.wwid == \"naa.53a5a270090c1292\""
    )
    error_message = "The SSD must be split at install: EPHEMERAL capped at 60GB, the rest the local-path user volume on the same disk."
  }
  assert {
    condition = (
      join(",", sort([for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d).name if try(yamldecode(d).kind, "") == "KubeInlineManifestConfig"])) == "argocd,cilium,sealed-secrets" &&
      strcontains([for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "KubeInlineManifestConfig" && try(yamldecode(d).name, "") == "argocd"][0].manifest, "path: deploy/silhouette") &&
      strcontains([for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "KubeInlineManifestConfig" && try(yamldecode(d).name, "") == "argocd"][0].manifest, "repoURL: https://github.com/sometimeskind/factory.git") &&
      strcontains([for d in split("\n---\n", data.talos_machine_configuration.this.machine_configuration) : yamldecode(d) if try(yamldecode(d).kind, "") == "KubeInlineManifestConfig" && try(yamldecode(d).name, "") == "sealed-secrets"][0].manifest, "\"kind\": \"Namespace\"")
    )
    error_message = "silhouette bootstraps Cilium and its own Sealed Secrets and ArgoCD, and the root app syncs deploy/silhouette of the factory repo."
  }
}

# Variable validations and the management path, with a mock provider: no image factory or
# node access needed.
# Run with: terraform -chdir=infra/silhouette init -backend=false && terraform -chdir=infra/silhouette test -filter=tests/variables.tftest.hcl

mock_provider "talos" {}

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

run "defaults_talk_to_the_static_address" {
  command = plan

  assert {
    condition     = talos_machine_configuration_apply.this.node == "192.168.11.35" && talos_machine_bootstrap.this.node == "192.168.11.35"
    error_message = "With no bootstrap_ip, every resource talks to node_ipv4."
  }
}

run "first_apply_goes_to_the_dhcp_lease" {
  command = plan

  variables {
    bootstrap_ip = "192.168.11.213"
  }

  assert {
    condition     = talos_machine_configuration_apply.this.node == "192.168.11.213" && talos_machine_bootstrap.this.node == "192.168.11.35"
    error_message = "The first config apply goes to the maintenance-mode lease; bootstrap waits for the static address."
  }
}

run "bootstrap_ip_outside_the_pool" {
  command = plan
  variables {
    bootstrap_ip = "192.168.11.34"
  }
  expect_failures = [var.bootstrap_ip]
}

run "node_ipv4_outside_the_dmz" {
  command = plan
  variables {
    node_ipv4 = "192.168.10.35"
  }
  expect_failures = [var.node_ipv4]
}

run "node_ipv6_outside_the_dmz" {
  command = plan
  variables {
    node_ipv6 = "fd00:0:0:10::35"
  }
  expect_failures = [var.node_ipv6]
}

run "wifi_interface_refused" {
  command = plan
  variables {
    interface = "wlp2s0"
  }
  expect_failures = [var.interface]
}

run "uppercase_name_refused" {
  command = plan
  variables {
    name = "Silhouette"
  }
  expect_failures = [var.name]
}

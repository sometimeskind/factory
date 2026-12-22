output "talosconfig" {
  description = "talosctl config for the factory host (endpoint and node: the static DMZ address). Saved on the workstation only"
  value       = data.talos_client_configuration.this.talos_config
  sensitive   = true
}

output "kubeconfig" {
  description = "Admin kubeconfig for the factory host's cluster. Saved on the workstation only"
  value       = talos_cluster_kubeconfig.this.kubeconfig_raw
  sensitive   = true
}

output "talos_installer" {
  description = "Image Factory installer (intel-ucode, realtek-firmware) for in-place upgrades"
  value       = module.installer.factory_installer
}

output "talos_iso" {
  description = "Image Factory ISO with the same extensions, for a reinstall"
  value       = module.installer.factory_iso
}

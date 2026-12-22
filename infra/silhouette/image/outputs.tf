output "factory_installer" {
  value = data.talos_image_factory_urls.this.urls.installer
}

# Bootable ISO for bare-metal installs and reinstalls (infra/silhouette).
output "factory_iso" {
  value = data.talos_image_factory_urls.this.urls.iso
}

# Bootable disk image (raw.xz) for cloud platforms — what a Hetzner snapshot is
# written from (hetzner/, homelab#1580). The installer above is what upgrades use.
output "factory_disk_image" {
  value = data.talos_image_factory_urls.this.urls.disk_image
}

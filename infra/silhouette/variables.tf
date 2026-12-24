variable "name" {
  description = "Hostname and Talos cluster name of the factory host"
  type        = string
  default     = "silhouette"
  validation {
    condition     = can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?$", var.name))
    error_message = "name must be a lowercase DNS label."
  }
}

variable "talos_version" {
  description = "Talos Linux version (without 'v' prefix). Bumped by hand: Dependabot reads no variable default"
  type        = string
  default     = "1.14.8"
  validation {
    condition     = can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+$", var.talos_version))
    error_message = "talos_version must be in semver format without 'v' prefix (e.g. 1.12.4)."
  }
}

variable "kubernetes_version" {
  description = "Kubernetes version. Bumped by hand, with talos_version"
  type        = string
  default     = "v1.36.7"
  validation {
    condition     = can(regex("^v[0-9]+\\.[0-9]+\\.[0-9]+$", var.kubernetes_version))
    error_message = "kubernetes_version must include 'v' prefix (e.g. v1.36.4)."
  }
}

# --- Bootstrap charts. Bumped by hand; a bump reaches the node through `talosctl upgrade-k8s` ---

variable "cilium_version" {
  description = "Cilium Helm chart version. Its compatibility matrix caps kubernetes_version (README.md, \"Upgrades\")"
  type        = string
  default     = "1.20.5"
}

variable "argocd_version" {
  description = "ArgoCD Helm chart version"
  type        = string
  default     = "10.20.9"
}

variable "sealed_secrets_version" {
  description = "Sealed Secrets Helm chart version"
  type        = string
  default     = "2.22.0"
}

# --- Addressing: static on the DMZ (VLAN 11), like katana .32, sabre .33, pilot .34 ---

variable "node_ipv4" {
  description = "Static DMZ IPv4 of the factory host"
  type        = string
  default     = "192.168.11.35"
  validation {
    condition     = can(cidrhost("${var.node_ipv4}/24", 0)) && cidrhost("${var.node_ipv4}/24", 0) == "192.168.11.0"
    error_message = "node_ipv4 must be an address in the DMZ, 192.168.11.0/24."
  }
}

variable "node_ipv6" {
  description = "Static DMZ IPv6 (ULA) of the factory host"
  type        = string
  default     = "fd00:0:0:11::35"
  validation {
    condition     = can(cidrhost("${var.node_ipv6}/64", 0)) && cidrhost("${var.node_ipv6}/64", 0) == "fd00:0:0:11::"
    error_message = "node_ipv6 must be an address in the DMZ ULA, fd00:0:0:11::/64."
  }
}

variable "interface" {
  description = "The NIC's link name, as `talosctl get links` shows it: the Beelink's onboard port"
  type        = string
  default     = "enp2s0"
  validation {
    condition     = can(regex("^(en|eth)[a-z0-9]+$", var.interface))
    error_message = "interface must be a wired link name such as enp1s0 or eth0."
  }
}

variable "install_disk_wwid" {
  description = "Install target: the wwid of the Beelink's 128 GB M.2 SATA SSD, as `talosctl get disks -o yaml` shows it. A wwid, not a /dev path: the USB stick the node boots from at install is also /dev/sd*, and the order can change between boots"
  type        = string
  default     = "naa.53a5a270090c1292"
  validation {
    condition     = length(var.install_disk_wwid) > 0 && !strcontains(var.install_disk_wwid, "\"")
    error_message = "install_disk_wwid must be a non-empty wwid with no double quote."
  }
}

variable "ephemeral_max_size" {
  description = "Cap on EPHEMERAL (/var); the rest of the SSD is the local-path user volume. Install-time only"
  type        = string
  default     = "60GB"
  validation {
    condition     = can(regex("^[0-9]+GB$", var.ephemeral_max_size))
    error_message = "ephemeral_max_size must be a whole number of GB, e.g. 60GB."
  }
}

# --- Management path ---
# A first build reaches the node in maintenance mode on its DHCP lease (the DMZ pool,
# .200-.250): set bootstrap_ip to the address its console shows, for that one apply.
# The machine config then gives it node_ipv4, and every later run leaves bootstrap_ip
# unset so Terraform talks to the static address.
variable "bootstrap_ip" {
  description = "The DHCP address of the node in maintenance mode, for the first apply only; null afterwards"
  type        = string
  default     = null
  validation {
    condition     = var.bootstrap_ip == null || can(regex("^192\\.168\\.11\\.(2[0-4][0-9]|250)$", var.bootstrap_ip))
    error_message = "bootstrap_ip must be a lease from the DMZ DHCP pool (192.168.11.200-250)."
  }
}

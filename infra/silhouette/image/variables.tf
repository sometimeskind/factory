variable "talos_version" {
  type = string
  validation {
    condition     = can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+$", var.talos_version))
    error_message = "talos_version must be in semver format without 'v' prefix (e.g. 1.12.4)."
  }
}

variable "extensions" {
  type = set(string)
  validation {
    condition     = length(var.extensions) > 0
    error_message = "At least one extension must be specified."
  }
}

variable "architecture" {
  type    = string
  default = "amd64"
  validation {
    condition     = contains(["amd64", "arm64"], var.architecture)
    error_message = "architecture must be 'amd64' or 'arm64'."
  }
}

variable "platform" {
  type    = string
  default = "metal"
  validation {
    condition     = contains(["metal", "nocloud", "aws", "gcp", "azure", "hcloud"], var.platform)
    error_message = "platform must be one of: metal, nocloud, aws, gcp, azure, hcloud."
  }
}

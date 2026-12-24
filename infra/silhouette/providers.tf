terraform {
  required_version = ">= 1.10.0"

  required_providers {
    talos = {
      source  = "siderolabs/talos"
      version = "0.12.0"
    }
    # Renders the bootstrap charts (Cilium, Sealed Secrets, ArgoCD) into inline manifests, as homelab talos/.
    helm = {
      source  = "hashicorp/helm"
      version = "3.3.0"
    }
  }

  # Remote state on Backblaze B2, under its own key in the homelab's state bucket. The
  # justfile's `tf` recipe sets the env: from 1Password on the workstation, or from an infra
  # session window on pilot opened with B2_NAME_PREFIX=silhouette/ (a default window's key
  # reaches only the home cluster's state). A bucket of the factory's own can come later.
  # No state locking: single-admin use only, never two applies at once. Credentials come
  # from AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY only (homelab#1511), never -backend-config.
  backend "s3" {
    endpoints = {
      s3 = "https://s3.eu-central-003.backblazeb2.com"
    }
    bucket                      = "prins-id-homelab-terraform-state"
    key                         = "silhouette/terraform.tfstate"
    region                      = "eu-central-003"
    skip_credentials_validation = true
    skip_metadata_api_check     = true
    skip_region_validation      = true
    skip_requesting_account_id  = true
    use_path_style              = false
  }
}

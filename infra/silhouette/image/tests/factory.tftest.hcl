mock_provider "talos" {
  mock_data "talos_image_factory_extensions_versions" {
    defaults = {
      extensions_info = [
        { name = "siderolabs/intel-ucode" }
      ]
    }
  }

  mock_resource "talos_image_factory_schematic" {
    defaults = {
      id = "aabbccdd11223344aabbccdd11223344aabbccdd11223344aabbccdd11223344"
    }
  }

  mock_data "talos_image_factory_urls" {
    defaults = {
      urls = {
        installer  = "factory.talos.dev/installer/aabbccdd11223344aabbccdd11223344aabbccdd11223344aabbccdd11223344:v1.12.4"
        disk_image = "https://factory.talos.dev/image/aabbccdd11223344aabbccdd11223344aabbccdd11223344aabbccdd11223344/v1.12.4/hcloud-amd64.raw.xz"
      }
    }
  }
}

variables {
  talos_version = "1.12.4"
  extensions    = ["intel-ucode"]
}

run "installer_url_is_not_empty" {
  assert {
    condition     = output.factory_installer != ""
    error_message = "factory_installer output must not be empty."
  }
}

run "installer_url_references_image_factory" {
  assert {
    condition     = can(regex("factory\\.talos\\.dev", output.factory_installer))
    error_message = "factory_installer should reference the Talos image factory."
  }
}

run "nocloud_platform_produces_installer" {
  variables {
    platform = "nocloud"
  }
  assert {
    condition     = output.factory_installer != ""
    error_message = "factory_installer output must not be empty for nocloud platform."
  }
}

run "hcloud_platform_produces_disk_image" {
  variables {
    platform = "hcloud"
  }
  assert {
    condition     = can(regex("\\.raw\\.xz$", output.factory_disk_image))
    error_message = "factory_disk_image should be a raw.xz disk image URL for the hcloud platform."
  }
}

# --- Variable validation tests ---

run "rejects_talos_version_with_v_prefix" {
  command = plan
  variables {
    talos_version = "v1.12.4"
  }
  expect_failures = [var.talos_version]
}

run "rejects_empty_extensions" {
  command = plan
  variables {
    extensions = []
  }
  expect_failures = [var.extensions]
}

run "rejects_unknown_architecture" {
  command = plan
  variables {
    architecture = "riscv64"
  }
  expect_failures = [var.architecture]
}

run "rejects_unknown_platform" {
  command = plan
  variables {
    platform = "qemu"
  }
  expect_failures = [var.platform]
}

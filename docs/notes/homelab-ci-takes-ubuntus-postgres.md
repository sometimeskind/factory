---
type: decision
description: "The homelab-ci image takes Postgres from Ubuntu's postgresql package, so homelab's CI can dump and restore a real database; its major version is Ubuntu's, not the cluster's"
generated: { by: claude-code/claude-opus-5-6, at: 2027-01-01T15:44:00Z }
---

# The homelab-ci image takes Postgres from Ubuntu's package

Decided by the operator on the board on 2026-12-31 (item `qb8aq5cm`, option 1), for
homelab#4722; homelab#4839 is the change to the image.

- **What**: `images/homelab-ci/Containerfile` installs Ubuntu's `postgresql` with apt, beside
  the image's other packages.
- **Why**: homelab's CI needs a real server and the client tools to test a dump and its
  restore, with an extension that stock Postgres ships (`cube`).
- **Kept by**: the "Check the image" step of `.github/workflows/homelab-ci-image.yml`, which
  fails before the push when `initdb`, `pg_dump`, `pg_restore` or `cube` is missing.

The major version is the one Ubuntu's release ships, and it moves with the runner image's
Ubuntu, not with the cluster's Postgres. A test that needs the cluster's own version has to
bring it. A test finds the binaries in `/usr/lib/postgresql/<major>/bin`, since Ubuntu keeps
`initdb` and `pg_ctl` off `PATH`, and starts its own server as `runner`.

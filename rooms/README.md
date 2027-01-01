# rooms

The homelab's working rooms: a coding session in a container of its own, which the operator talks
to from Matrix, and the lobby daemon that starts and stops those sessions. The Matrix side is
[sometimeskind/agent-matrix](https://github.com/sometimeskind/agent-matrix). How the rooms are used,
and what a session can reach, is in homelab's `docs/pilot/README.md` (private), "Working-room sessions".

The code came from homelab's `ucore/rooms/` (homelab#4864). The rooms still run on the dev box,
pilot, and move to silhouette later (homelab#4688).

| File | What it is |
|------|------------|
| `Containerfile` | The image `ghcr.io/sometimeskind/room-session`: a room's session, the lobby agent's pod and the queue's pod |
| `daemon/Containerfile` | The image `ghcr.io/sometimeskind/agent-matrix-daemon`: the lobby daemon, with `room-session` in it |
| `room-session.py` | The CLI that builds the images on pilot and starts, stops and reads rooms through podman |
| `*-pod.yaml`, `daemon/daemon-pod.yaml` | The pods it renders |
| `room-entry.sh`, `lobby-entry.sh`, `room-brief.py`, `room-mcp.jq`, `room-gh-app-token.sh` | What runs in the session's image |
| `agent-matrix-channel/`, `test-channel/` | The channel, a build input: `install.sh` runs at the build, `configure` at each start |
| `daemon/daemon-report.sh` | Pilot's probe of the daemon, run by a user timer |
| `factory-board-mcp.sh`, `mcp-http-stdio.py` | Byte-for-byte copies of homelab's `ucore/` files, which pilot's own sessions use. A change is made there first, then here |

## Images

`.github/workflows/rooms-images.yml` builds and checks both on a pull request. A merge to `trunk`
publishes them to GHCR, tagged `sha-<commit>` and `latest`, and attests each digest:

```
gh attestation verify oci://ghcr.io/sometimeskind/room-session@sha256:<digest> --repo sometimeskind/factory \
  --signer-workflow sometimeskind/factory/.github/workflows/rooms-images.yml --source-ref refs/heads/trunk
```

Nothing pulls them yet: pilot builds its own from the same files, with `just rebuild-rooms` in homelab.
In `factory/factory.toml` both are in `[[chain.attest_only]]`, since no homelab manifest pins them.

## Versions

Every version is pinned here, and none is read from a host or a latest-release manifest at a build.

| What | Where | Bumped by |
|------|-------|-----------|
| The base images and `mcp-grafana` | The `FROM` lines | Dependabot. The daemon's Fedora major stays pilot's (`ignore` in `.github/dependabot.yml`) |
| Claude Code, `gh`, `kubectl`, `yq`, `kubeseal`, `agy` | `Containerfile`, each with its checksum | Hand. The comment there says where each checksum is |
| agent-matrix | `REF` in `agent-matrix-channel/install.sh`, for both images | Hand |
| agent-matrix's Python dependencies | `agent-matrix-channel/requirements.txt`, for both images | Dependabot; `mcp` with `REF`, by hand |
| The generic skills | `DOTFILES_REF` in `Containerfile` | Hand |

The distributions' own packages (`git`, `tmux`, `podman-remote` and the like) are what Debian's and
Fedora's repositories have at the build, as in `images/factory-run`.

## What is not here

This repo and its images are public, so what is the homelab's own comes from the host:

- **Claude Code's managed settings.** `room-session settings` copies the host's
  `/etc/claude-code/managed-settings.json` to `~/.local/share/room-session/managed/`, and every
  Claude session mounts that directory read-only at `/etc/claude-code`. Without the file neither a
  room nor the lobby's agent starts.
- **The Matrix server, the daemon's user and the operator's**: `ROOM_MATRIX_HOMESERVER`,
  `ROOM_MATRIX_USER` and `ROOM_MATRIX_OPERATOR`, in `~/.config/room-session/config.env`
  (`NAME=value` lines), which homelab's bootstrap installs. `install-daemon` changes nothing without them.
- **The Pushgateway's URL**, `ROOMS_PUSHGATEWAY`, from the probe's systemd unit.
- **Every credential**, from podman secrets and mounts that `room-session access` prepares.

Tests: `pytest rooms`.

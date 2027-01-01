# factory

The program of one homelab's agent factory: the orchestrator that runs on the homelab's dev
box once a minute, and the roles and stages of the runs it starts. It reads the homelab's
GitHub issues and pull requests, keeps an operator's to-do list on a board, starts Claude Code
runs that assess an issue, write the fix, review a pull request or check a deploy, and merges
what the operator has approved.

It is written for that one homelab and is public so it can be read; it is not packaged for
use elsewhere.

| Path | Holds |
|------|-------|
| `factory/` | The program, laid out as it was in the homelab repo: [`factory/README.md`](factory/README.md) |
| `images/homelab-ci/` | The job image for homelab's Validate on silhouette, built here because a Talos node can't build and this repo's minutes are free (homelab#4241) |
| `images/factory-run/` | The image of a run's pod on silhouette: the dev box's run image plus Claude Code, `gh` and `kubectl`, pinned in its Containerfile and bumped by hand, and the pod's launcher, with copies of homelab's in-run programs: [`images/factory-run/README.md`](images/factory-run/README.md). Nothing starts one yet (homelab#4599, homelab#4666) |
| `images/factory-egress-proxy/` | The egress proxy of silhouette's run pods. Its program is a copy of homelab's `ucore/factory/factory-egress-proxy.py`: a change is made there first, then here (homelab#4599) |
| `rooms/` | The working rooms of the homelab's operator: a Claude Code session in a container, reached from Matrix, and the lobby daemon that starts them. Its two images are built, published and attested here: [`rooms/README.md`](rooms/README.md) (homelab#4864) |
| `infra/silhouette/` | The factory host's Talos layer: install, disk split, and the bootstrap of its own ArgoCD: [`infra/silhouette/README.md`](infra/silhouette/README.md) (homelab#4224) |
| `deploy/silhouette/` | What runs on silhouette, the factory host, synced by its own ArgoCD: [`deploy/silhouette/README.md`](deploy/silhouette/README.md) (homelab#4239) |
| `docs/` | How it works: [`docs/how-it-works.md`](docs/how-it-works.md); how it runs on the dev box: [`docs/README.md`](docs/README.md) |

## History

`factory/` moved here from the homelab repo (homelab#3254). It was last imported from
homelab `d9a0e4a09dd8c77501e333dbc9c929eb311bc5de`, and its history up to that commit is in the homelab repo, which is
private. `rooms/` came the same way from homelab's `ucore/rooms/`, without its history (homelab#4864).

## What stays in the homelab repo

The host side: the launcher, the systemd units, the tick script, the in-run `gh`, and the
Grafana gate with its policy (`ucore/factory/`), installed by the dev box's bootstrap. Three
contracts cross the repos:

- `ucore/gh-app-token.sh narrow` mints a run's GitHub token, as
  `factory/orchestrator/tokens.py` asks for it;
- the runner reads the gate's installed policy,
  `/usr/local/libexec/factory/grafana-gate-policy.toml`, for the namespaces whose reads its
  egress check counts as critical;
- silhouette's own Grafana gate, for run pods, has a copy of that policy in
  `deploy/silhouette/grafana-gate/`, the image of its egress proxies has a copy of the dev
  box's proxy program, and the image of its run pods has copies of the launcher, the in-run `gh`
  and the tool gateway's wrapper and bridge.

A change that needs both repos lands in homelab first and is installed, then here.

Issues are filed in homelab, and a pull request here names its issue as
`sometimeskind/homelab#<number>`.

## Writing here

Everything in this repo is public: pull request bodies, commit messages and review comments.
They name a homelab issue by number and quote none of its text, and hold no log line and
nothing personal.

## Changes

Every pull request needs the operator's approval of its head (`.github/CODEOWNERS` is `*`,
and the repo's entry in `factory/factory.toml` sets `approve_every_pr`), then CI's `Tests`
job green. The factory merges it after that.

Tests: `pip install -r requirements-dev.txt`, then `ruff check factory rooms` and `pytest factory rooms`.

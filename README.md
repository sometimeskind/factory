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
| `docs/` | How it runs on the dev box: [`docs/README.md`](docs/README.md) |

## History

This repo starts at homelab `e13ef02dfc02bf5e6fc78768366e97cba8f7eef2` (homelab#3254). The earlier history of `factory/`
is in the homelab repo, which is private.

## What stays in the homelab repo

The host side: the launcher, the systemd units, the tick script, the in-run `gh`, and the
Grafana gate with its policy (`ucore/factory/`), installed by the dev box's bootstrap. Two
contracts cross the repos:

- `ucore/gh-app-token.sh narrow` mints a run's GitHub token, as
  `factory/orchestrator/tokens.py` asks for it;
- the runner reads the gate's installed policy,
  `/usr/local/libexec/factory/grafana-gate-policy.toml`, for the namespaces whose reads its
  egress check counts as critical.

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

Tests: `pip install -r requirements-dev.txt`, then `ruff check factory` and `pytest factory`.

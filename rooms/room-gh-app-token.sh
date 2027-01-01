#!/usr/bin/env bash
# gh-app-token in a working room (homelab#4394): `handoff` only, for scripts/agent-docs-pr.sh.
#
# A room has no App key. The host's gh-app-token (homelab's ucore/gh-app-token.sh) keeps a token of the App
# sometimeskind-handoff in its run directory, which the room mounts read-only at /run/gh-app, and
# renews it while under 45 min are left; this prints it. Every other verb is the host's: the
# rooms' own login is hosts.yml in the same directory, which gh reads directly.
set -euo pipefail

DIR=${ROOM_GH_APP_DIR:-/run/gh-app} # the tests point it elsewhere
MIN_LEFT=300                         # seconds: enough for agent-docs-pr.sh's push and PR

case "${1:-}" in
  handoff)
    exp=$(cat "$DIR/handoff_expires_at" 2>/dev/null) || exp=0
    [[ $exp =~ ^[0-9]+$ ]] || exp=0
    token=$(cat "$DIR/handoff-token" 2>/dev/null) || token=
    if [[ -z $token ]] || (( exp - $(date +%s) < MIN_LEFT )); then
      echo "gh-app-token: no valid handoff token in $DIR (on pilot, run gh-app-token refresh)" >&2
      exit 1
    fi
    printf '%s\n' "$token" ;;
  *)
    echo "gh-app-token: a working room has only \`gh-app-token handoff\` (homelab#4394); the rest runs on pilot" >&2
    exit 2 ;;
esac

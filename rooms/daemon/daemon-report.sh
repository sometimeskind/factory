#!/bin/sh
# Reports whether the working rooms' lobby daemon runs (homelab#4777), so that an alert can say when no
# message in any room gets an answer. A user timer on pilot (rooms-daemon-report.timer, installed
# by homelab's ucore/pilot-bootstrap.sh step 8) runs it every 2 minutes.
#
# Pushes one gauge to the Pushgateway on every run, up or down, so a timer that stops is seen too:
#   rooms_daemon_up  1 when the user unit is active and its container runs, else 0
# Alerts: LobbyDaemonDown and LobbyDaemonReportStale, group rooms-daemon in
# homelab's kubernetes/alert-rules/prometheus-rules.yaml. Runbook: homelab's docs/pilot/runbook-room-no-answer.md.
#
# The unit alone is not enough: it is active for the pod, and the daemon is a container in it.
# Whatever can't be read counts as down, so a podman that hangs or fails is never reported as up.
#
# It says nothing about Matrix: a daemon that runs and can't reach Synapse is up here.
#
# Exit 0 when the state was pushed, whichever it is; 1 when the push failed.
set -u

UNIT=agent-matrix.service
CONTAINER=agent-matrix-daemon
# The Pushgateway's URL, from the unit: this repo is public.
PUSHGATEWAY="${ROOMS_PUSHGATEWAY:?}/metrics/job/rooms-daemon"

up=1

if ! systemctl --user is-active --quiet "$UNIT"; then
  up=0
  echo "lobby daemon down: $UNIT is not active" >&2
fi

running=$(timeout 20 podman container inspect --format '{{.State.Running}}' "$CONTAINER" 2>/dev/null)
if [ "$running" != true ]; then
  up=0
  echo "lobby daemon down: container $CONTAINER is not running, or podman gave no answer" >&2
fi

# -f: a push the gateway refuses is a failed push, not a reported state.
if ! printf '# TYPE rooms_daemon_up gauge\nrooms_daemon_up %s\n' "$up" \
  | curl -fsS --max-time 10 --data-binary @- "$PUSHGATEWAY"; then
  echo "pushgateway push failed" >&2
  exit 1
fi

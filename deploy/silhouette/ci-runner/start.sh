#!/bin/sh
# The runner pod's entrypoint (homelab#4241). The image's runner is copied onto the state
# volume once and updates itself there, as on pilot (ucore/ci/ci-runner-start); the hooks are
# read from the image (ACTIONS_RUNNER_CONTAINER_HOOKS), so an image bump moves them.
set -eu
# The hooks mount this replica's own work claim into its job pods: volumeClaimTemplates name it
# work-<pod name> (homelab#4301).
export ACTIONS_RUNNER_CLAIM_NAME="work-${ACTIONS_RUNNER_POD_NAME}"
if [ ! -x /state/actions-runner/run.sh ]; then
  mkdir -p /state/actions-runner
  cp -a /home/runner/. /state/actions-runner/
fi
while [ ! -f /state/actions-runner/.runner ]; do
  echo "${ACTIONS_RUNNER_POD_NAME}: not registered yet; run /scripts/register once (deploy/silhouette/README.md)"
  sleep 60
done
exec /state/actions-runner/run.sh

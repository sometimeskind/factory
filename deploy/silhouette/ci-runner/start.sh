#!/bin/sh
# The runner pod's entrypoint (homelab#4241). The image's runner is copied onto the state
# volume once and updates itself there, as on pilot (ucore/ci/ci-runner-start); the hooks are
# read from the image (ACTIONS_RUNNER_CONTAINER_HOOKS), so an image bump moves them.
set -eu
# /state/actions-runner, not /state/runner: the first build mounted the work claim inside the
# latter, so the runtime made it root's and the runner could not write it (it is left on the volume).
if [ ! -x /state/actions-runner/run.sh ]; then
  mkdir -p /state/actions-runner
  cp -a /home/runner/. /state/actions-runner/
fi
while [ ! -f /state/actions-runner/.runner ]; do
  echo "ci-runner: not registered yet; run /scripts/register once (deploy/silhouette/README.md)"
  sleep 60
done
exec /state/actions-runner/run.sh

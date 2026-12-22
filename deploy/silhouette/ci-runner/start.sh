#!/bin/sh
# The runner pod's entrypoint (homelab#4241). The image's runner is copied onto the state
# volume once and updates itself there, as on pilot (ucore/ci/ci-runner-start); the hooks are
# read from the image (ACTIONS_RUNNER_CONTAINER_HOOKS), so an image bump moves them.
set -eu
if [ ! -x /state/runner/run.sh ]; then
  cp -a /home/runner/. /state/runner/
fi
while [ ! -f /state/runner/.runner ]; do
  echo "ci-runner: not registered yet; run /scripts/register once (deploy/silhouette/README.md)"
  sleep 60
done
exec /state/runner/run.sh

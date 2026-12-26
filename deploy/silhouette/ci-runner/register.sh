#!/bin/sh
# Registers this replica's runner once, run by the operator in each pod (homelab#4241, #4301):
#   kubectl --kubeconfig ~/.kube/silhouette.yaml -n ci-runner exec -it runner-0 -- sh /scripts/register
# runner-<n> registers as silhouette-<n>, every one with the label silhouette.
# The token comes from homelab's Settings > Actions > Runners > New self-hosted runner and lasts an
# hour. It is read without echo and never written down. Run it again to re-register.
set -eu
ordinal=${ACTIONS_RUNNER_POD_NAME##*-}
cd /state/actions-runner
printf 'Registration token: '
stty -echo
read -r token
stty echo
echo
./config.sh --unattended --replace \
  --url https://github.com/sometimeskind/homelab \
  --token "$token" \
  --name "silhouette-${ordinal}" \
  --labels silhouette \
  --work /work
echo "Registered as silhouette-${ordinal}. The runner starts within a minute."

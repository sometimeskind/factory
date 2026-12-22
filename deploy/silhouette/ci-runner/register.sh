#!/bin/sh
# Registers the runner once, run by the operator (homelab#4241):
#   kubectl --kubeconfig ~/.kube/silhouette.yaml -n ci-runner exec -it ci-runner-0 -- sh /scripts/register
# The token comes from homelab's Settings > Actions > Runners > New self-hosted runner and lasts an
# hour. It is read without echo and never written down. Run it again to re-register.
set -eu
cd /state/actions-runner
printf 'Registration token: '
stty -echo
read -r token
stty echo
echo
./config.sh --unattended --replace \
  --url https://github.com/sometimeskind/homelab \
  --token "$token" \
  --name silhouette \
  --labels silhouette \
  --work /work
echo "Registered. The runner starts within a minute."

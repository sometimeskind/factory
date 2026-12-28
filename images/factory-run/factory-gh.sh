#!/bin/bash
# gh inside a factory run's unit (#3001, build step 4). Installed root-owned to
# /usr/local/libexec/factory/bin/gh by pilot-bootstrap.sh, first on the unit's PATH, and
# named as git's credential helper by the launcher (factory-run-unit.sh).
#
# gh reads a token only from GH_TOKEN or from a login it stored, so this sets GH_TOKEN for
# gh's own process alone, from the run's credential (LoadCredential=github-token), each time
# it runs. The token is never in the unit's, the launcher's or the harness's environment.
# A stage without a token gets plain gh, which has no login in the unit.
#
# The credential is the token of the run's first hour, and an installation token lasts one.
# A run that goes on gets its renewed tokens as a file in its kit (#3482: factory-run.sh's
# `token`, named here by the launcher's FACTORY_GITHUB_TOKEN_FILE), which is read first once it
# is there. Either file is read anew by every gh and every git credential call, and nothing
# keeps a copy: the token a call uses is the newest the run was given.
set -euo pipefail

real=${FACTORY_REAL_GH:-/home/linuxbrew/.linuxbrew/bin/gh}
for token_file in "${FACTORY_GITHUB_TOKEN_FILE:-/nonexistent}" "${CREDENTIALS_DIRECTORY:-/nonexistent}/github-token"; do
  if [[ -f "$token_file" && -r "$token_file" && -s "$token_file" ]]; then
    GH_TOKEN=$(<"$token_file") exec "$real" "$@"
  fi
done
exec "$real" "$@"

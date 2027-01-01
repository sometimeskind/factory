#!/bin/sh
# agent-matrix's channel and hook client (sometimeskind/agent-matrix, homelab#3997), installed at build
# into a venv of its own at the commit pinned here, with its dependencies at the versions
# requirements.txt pins. Bump REF by hand to take a newer agent-matrix; the lobby daemon's image is
# built at the same one. The PyPI packages are pinned by version, not by checksum.
set -eu
REF=0be22d530dec2ed386593d9ecbbfa34834a830c3

apt-get update
apt-get install -y --no-install-recommends python3-venv
rm -rf /var/lib/apt/lists/*
python3 -m venv /opt/agent-matrix
pip="/opt/agent-matrix/bin/pip --disable-pip-version-check"
$pip install --no-cache-dir -r "$(dirname "$0")/requirements.txt"
$pip install --no-cache-dir --no-deps --no-build-isolation \
  "agent-matrix @ git+https://github.com/sometimeskind/agent-matrix@$REF"
$pip check
# agent-matrix-reader is the lobby agent's (lobby-entry.sh, homelab#4520); no room runs it.
for b in agent-matrix-channel agent-matrix-hook agent-matrix-config agent-matrix-reader; do
  ln -s "/opt/agent-matrix/bin/$b" "/usr/local/bin/$b"
done

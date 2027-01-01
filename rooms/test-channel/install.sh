#!/bin/sh
# The test channel needs nothing beyond the image's python3. agent-matrix's channel
# (../agent-matrix-channel/) installs its own.
set -eu
python3 -c 'import json, threading' 

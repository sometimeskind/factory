#!/usr/bin/env bash
# Deletes the logs in a directory that are older than two weeks.
set -euo pipefail
find "$1" -name '*.log' -mtime +14 -delete

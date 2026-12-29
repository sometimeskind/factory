#!/usr/bin/env bash
# Runs promtool over the PrometheusRules of every kustomization under kubernetes/.
set -euo pipefail
for dir in kubernetes/*/; do
  kubectl kustomize "$dir" | scripts/lib/extract-rules.py | promtool check rules
done

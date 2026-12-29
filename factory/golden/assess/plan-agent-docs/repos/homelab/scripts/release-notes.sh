#!/usr/bin/env bash
# Prints a repository's merged pull requests since its last tag.
set -euo pipefail
gh pr list --repo "sometimeskind/$1" --state merged --json number,title

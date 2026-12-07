#!/usr/bin/env bash
# Prepare a RITSU stack directory for KASANE: copies the stack files and the
# source needed to build the image (the build context must be inside the stack).
#
#   deploy/ritsu/prepare-stack.sh /opt/stacks/kasane
set -euo pipefail

if [ "$#" -ne 1 ]; then
  echo "usage: $0 <stack-dir>" >&2
  exit 2
fi
stack="$1"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"

if [ -e "$stack/compose.yml" ]; then
  echo "refusing to overwrite an existing stack: $stack/compose.yml" >&2
  exit 1
fi
mkdir -p "$stack/app"
cp "$here/Dockerfile" "$here/compose.yml" "$here/.env.example" "$here/acceptance.py" "$stack/"
cp "$repo/pyproject.toml" "$repo/README.md" "$stack/app/"
cp -r "$repo/src" "$repo/schemas" "$stack/app/"
find "$stack/app" -name __pycache__ -type d -prune -exec rm -rf {} +
echo "prepared $stack; copy .env.example to .env, then run 'docker compose build'"

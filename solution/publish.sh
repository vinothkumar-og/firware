#!/bin/bash
# Reference solution entrypoint.
#
# Installs the reference implementation (release-publisher.mjs, shipped
# alongside this script under solution/publisher/) into the environment at
# /app/publisher/release-publisher.mjs. This is the ONLY thing this script
# does: it does not run `npm run report` itself and does not touch anything
# else under /app. tests/test.sh runs the actual verification afterward.
#
# APP_DIR is overridable so this script can be exercised outside the built
# container (defaults to /app, the container's WORKDIR).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="${APP_DIR:-/app}"

SRC="$SCRIPT_DIR/publisher/release-publisher.mjs"
DEST_DIR="$APP_DIR/publisher"
DEST="$DEST_DIR/release-publisher.mjs"

if [ ! -f "$SRC" ]; then
  echo "solution/publish.sh: reference implementation missing at $SRC" >&2
  exit 1
fi

mkdir -p "$DEST_DIR"
cp "$SRC" "$DEST"

echo "solution/publish.sh: installed reference publisher at $DEST"

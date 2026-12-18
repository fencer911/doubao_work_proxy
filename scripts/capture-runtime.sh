#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

exec node "$SCRIPT_DIR/capture-runtime.mjs" --output-dir "$ROOT/runtime" "$@"

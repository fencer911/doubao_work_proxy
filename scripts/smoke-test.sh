#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
PYCACHE=$(mktemp -d "${TMPDIR:-/tmp}/doubao-adapter-pycache.XXXXXX")
trap 'rm -rf "$PYCACHE"' EXIT HUP INT TERM
export PYTHONPYCACHEPREFIX="$PYCACHE"

python3 -B "$ROOT/work/doubao_bdms_primitives.py" --selftest
python3 -B "$ROOT/src/doubao_bdms_signer.py" selftest
python3 -B "$ROOT/src/doubao_media_proxy.py" selftest
python3 -B "$ROOT/scripts/device-identity.py" selftest
python3 -B "$ROOT/doubao_media_client.py" --help >/dev/null
python3 -B "$ROOT/scripts/capture-accounts.py" --selftest
python3 -B "$ROOT/scripts/test-serve-accounts.py"
python3 -B "$ROOT/scripts/test-export-account.py"
if command -v node >/dev/null 2>&1; then
  node "$ROOT/scripts/capture-profile.mjs" --selftest
  node "$ROOT/scripts/test-capture-profile.mjs"
  node "$ROOT/scripts/capture-runtime.mjs" --selftest
else
  printf 'capture_runtime_selftest: skipped (node not installed)\n'
fi
python3 -m py_compile \
  "$ROOT/doubao_media_client.py" \
  "$ROOT/scripts/device-identity.py" \
  "$ROOT/scripts/capture-accounts.py" \
  "$ROOT/scripts/serve-accounts.py" \
  "$ROOT/scripts/test-serve-accounts.py" \
  "$ROOT/scripts/export-account.py" \
  "$ROOT/scripts/test-export-account.py" \
  "$ROOT/src/doubao_device_identity.py" \
  "$ROOT/src/doubao_media_proxy.py" \
  "$ROOT/src/doubao_bdms_signer.py" \
  "$ROOT/work/doubao_bdms_primitives.py"
printf 'package_smoke_test: ok\n'

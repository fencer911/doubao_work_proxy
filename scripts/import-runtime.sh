#!/bin/sh
set -eu

if [ "$#" -ne 1 ]; then
  printf 'usage: %s /path/to/doubao-capture\n' "$0" >&2
  exit 2
fi

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
SOURCE=$(CDPATH= cd -- "$1" && pwd)
TARGET="$ROOT/runtime"

umask 077
mkdir -p "$TARGET/workspace"

copied=0
for name in \
  cookie.txt \
  headers.json \
  request-body.json \
  query.txt \
  bdms-profile.json \
  device-id.txt \
  ms-token.txt
do
  if [ -f "$SOURCE/$name" ]; then
    cp "$SOURCE/$name" "$TARGET/$name"
    chmod 600 "$TARGET/$name"
    copied=$((copied + 1))
  fi
done

printf 'runtime_imported files=%s target=%s\n' "$copied" "$TARGET"

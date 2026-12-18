#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

if [ "${DOUBAO_SKIP_ENV_FILE:-0}" != 1 ] && [ -f "$ROOT/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$ROOT/.env"
  set +a
fi

RUNTIME=${DOUBAO_RUNTIME_DIR:-"$ROOT/runtime"}
umask 077
mkdir -p "$RUNTIME/workspace" "$HOME/DoubaoWork/chats"
RUNTIME=$(CDPATH= cd -- "$RUNTIME" && pwd)

: "${HOST:=0.0.0.0}"
: "${PORT:=8765}"
: "${DOUBAO_BASE_URL:=https://www.doubao.com}"
# 卡片应答要等补投/静默窗口，实测一条视频 3~4 分钟；与 start.ps1 保持一致给足余量。
: "${DOUBAO_TIMEOUT:=2400}"
: "${DOUBAO_TRANSPORT:=http}"
: "${DOUBAO_GENERATION_MODE:=protocol}"
: "${DOUBAO_TOOL_LOCAL:=1}"
: "${DOUBAO_BDMS_PAGE_ID:=26930}"
: "${DOUBAO_BDMS_AID:=0}"
: "${DOUBAO_BDMS_SDK_VERSION:=1.0.1.20-alpha.14}"
: "${DOUBAO_CAPTURE_DIR:=$RUNTIME}"
: "${DOUBAO_COOKIE_FILE:=$RUNTIME/cookie.txt}"
: "${DOUBAO_HEADERS_FILE:=$RUNTIME/headers.json}"
: "${DOUBAO_BODY_TEMPLATE:=$RUNTIME/request-body.json}"
: "${DOUBAO_BDMS_PROFILE_FILE:=$RUNTIME/bdms-profile.json}"
: "${DOUBAO_TOOL_DEVICE_ID_FILE:=$RUNTIME/device-id.txt}"
: "${DOUBAO_TOOL_WORKSPACE_ROOT:=$HOME/DoubaoWork/chats}"

if [ -z "${DOUBAO_QUERY:-}" ] && [ ! -f "$RUNTIME/query.txt" ]; then
  printf 'missing runtime/query.txt or DOUBAO_QUERY\n' >&2
  exit 2
fi

for path in \
  "$DOUBAO_COOKIE_FILE" \
  "$DOUBAO_HEADERS_FILE" \
  "$DOUBAO_BODY_TEMPLATE" \
  "$DOUBAO_BDMS_PROFILE_FILE" \
  "$DOUBAO_TOOL_DEVICE_ID_FILE"
do
  if [ ! -f "$path" ]; then
    printf 'missing required runtime file: %s\n' "$path" >&2
    exit 2
  fi
done

if [ -z "${DOUBAO_MS_TOKEN_FILE:-}" ] && [ -f "$RUNTIME/ms-token.txt" ]; then
  DOUBAO_MS_TOKEN_FILE="$RUNTIME/ms-token.txt"
fi

export HOST PORT DOUBAO_BASE_URL DOUBAO_TIMEOUT DOUBAO_TRANSPORT
export DOUBAO_GENERATION_MODE DOUBAO_TOOL_LOCAL DOUBAO_BDMS_PAGE_ID
export DOUBAO_BDMS_AID DOUBAO_BDMS_SDK_VERSION DOUBAO_CAPTURE_DIR
export DOUBAO_COOKIE_FILE DOUBAO_HEADERS_FILE DOUBAO_BODY_TEMPLATE
export DOUBAO_BDMS_PROFILE_FILE DOUBAO_TOOL_DEVICE_ID_FILE
export DOUBAO_TOOL_WORKSPACE_ROOT DOUBAO_MS_TOKEN_FILE
export PYTHONDONTWRITEBYTECODE=1

case "$HOST" in
  127.0.0.1|::1|localhost) ;;
  *) set -- --allow-remote "$@" ;;
esac

exec python3 "$ROOT/src/doubao_media_proxy.py" serve --host "$HOST" --port "$PORT" "$@"

#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

usage() {
  printf 'usage: %s [PORT] [--force]\n' "$(basename -- "$0")"
}

FORCE=0
PORT_ARG=
for arg in "$@"; do
  case "$arg" in
    -h|--help)
      usage
      exit 0
      ;;
    -f|--force)
      FORCE=1
      ;;
    ''|*[!0-9]*)
      printf 'unknown argument: %s\n' "$arg" >&2
      usage >&2
      exit 2
      ;;
    *)
      PORT_ARG=$arg
      ;;
  esac
done

PORT=
if [ "${DOUBAO_SKIP_ENV_FILE:-0}" != 1 ] && [ -f "$ROOT/.env" ]; then
  PORT=$(sed -nE 's/^[[:space:]]*(export[[:space:]]+)?PORT[[:space:]]*=[[:space:]]*//p' "$ROOT/.env" \
    | tail -n 1 | tr -d '\r' | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//")
fi
PORT=${PORT_ARG:-${PORT:-8765}}

case "$PORT" in
  ''|*[!0-9]*)
    printf 'invalid port: %s\n' "$PORT" >&2
    exit 2
    ;;
esac

case "$(uname -s 2>/dev/null || printf unknown)" in
  MINGW*|MSYS*|CYGWIN*)
    if [ "$FORCE" = 1 ]; then
      exec powershell.exe -NoProfile -ExecutionPolicy Bypass \
        -File "$SCRIPT_DIR/stop.ps1" -Port "$PORT" -Force
    fi
    exec powershell.exe -NoProfile -ExecutionPolicy Bypass \
      -File "$SCRIPT_DIR/stop.ps1" -Port "$PORT"
    ;;
esac

find_pids() {
  if command -v lsof >/dev/null 2>&1; then
    lsof -nP -ti "TCP:$PORT" -sTCP:LISTEN 2>/dev/null || true
  elif command -v ss >/dev/null 2>&1; then
    ss -H -ltnp 2>/dev/null \
      | grep -E "[:.]$PORT[[:space:]]" \
      | grep -o 'pid=[0-9]*' \
      | cut -d= -f2 \
      | sort -u
  elif command -v netstat >/dev/null 2>&1; then
    netstat -ltnp 2>/dev/null \
      | awk -v p=":$PORT" '$4 ~ p"$" && $6 == "LISTEN" { split($7, a, "/"); print a[1] }' \
      | sort -u
  fi
}

is_adapter() {
  pid=$1
  if [ -r "/proc/$pid/cmdline" ]; then
    tr '\0' ' ' < "/proc/$pid/cmdline" | grep -q 'doubao_media_proxy\.py'
  else
    ps -p "$pid" -o args= 2>/dev/null | grep -q 'doubao_media_proxy\.py'
  fi
}

PIDS=$(find_pids | tr '\n' ' ')
if [ -z "$PIDS" ]; then
  printf 'adapter not running on port %s\n' "$PORT"
  exit 0
fi

TARGETS=
for pid in $PIDS; do
  if is_adapter "$pid"; then
    TARGETS="$TARGETS $pid"
  else
    printf 'port %s is held by PID %s which is not the adapter; skipping\n' "$PORT" "$pid" >&2
  fi
done

if [ -z "$TARGETS" ]; then
  printf 'no adapter process found on port %s\n' "$PORT" >&2
  exit 1
fi

for pid in $TARGETS; do
  printf 'stopping adapter PID %s on port %s\n' "$pid" "$PORT"
  kill "$pid" 2>/dev/null || true
done

remaining=
i=0
while [ "$i" -lt 10 ]; do
  remaining=
  for pid in $TARGETS; do
    if kill -0 "$pid" 2>/dev/null; then
      remaining="$remaining $pid"
    fi
  done
  [ -z "$remaining" ] && break
  sleep 1
  i=$((i + 1))
done

if [ -n "$remaining" ]; then
  if [ "$FORCE" = 1 ]; then
    for pid in $remaining; do
      printf 'killing adapter PID %s\n' "$pid"
      kill -9 "$pid" 2>/dev/null || true
    done
  else
    printf 'adapter still running (PID%s); re-run with --force\n' "$remaining" >&2
    exit 1
  fi
fi

printf 'adapter stopped (port %s)\n' "$PORT"
exit 0

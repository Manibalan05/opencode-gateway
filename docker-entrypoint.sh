#!/bin/sh
set -eu

export HOME="${HOME:-/home/app}"
export OPENCODE_PORT="${OPENCODE_PORT:-49380}"

# Give this container its own OpenCode service port so it can coexist with a
# host-side OpenCode install (which defaults to 127.0.0.1:49374).
opencode service set port "$OPENCODE_PORT" >/dev/null 2>&1 || true
opencode service start >/dev/null 2>&1 || true

# Wait for the service to answer before exposing the gateway.
i=0
while [ "$i" -lt 60 ]; do
  if opencode api get /api/info >/dev/null 2>&1; then
    break
  fi
  i=$((i + 1))
  sleep 0.5
done

if ! opencode api get /api/info >/dev/null 2>&1; then
  echo "opencode service did not start on port $OPENCODE_PORT" >&2
  exit 1
fi

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

exec python3 "$SCRIPT_DIR/gateway.py"

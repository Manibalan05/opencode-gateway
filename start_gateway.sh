#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [ -f gateway.pid ]; then
  old="$(cat gateway.pid 2>/dev/null || true)"
  if [ -n "${old:-}" ] && kill -0 "$old" 2>/dev/null; then
    kill "$old" 2>/dev/null || true
    sleep 0.5
  fi
fi
pkill -f 'python3 gateway.py' 2>/dev/null || true
sleep 0.5

export GATEWAY_API_KEY="${GATEWAY_API_KEY:-local-secret}"
export GATEWAY_PORT="${GATEWAY_PORT:-8765}"

# Warm the shared OpenCode service so the first request does not pay for it.
opencode service status >/dev/null 2>&1 || opencode service start >/dev/null 2>&1 || true

nohup python3 gateway.py > gateway.log 2>&1 &
echo $! > gateway.pid
sleep 1

echo "pid=$(cat gateway.pid)"
curl -sS "http://127.0.0.1:${GATEWAY_PORT}/health" || {
  echo
  echo "gateway failed to start; log:"
  cat gateway.log
  exit 1
}
echo

#!/usr/bin/env bash
# TALYX Linux (dev mode) launcher.
#
# Ports this from the Windows-only upstream setup:
#  1. pynecore comes from PyPI (manylinux wheel), not the bundled win_amd64 wheel.
#  2. Pillow is installed unconditionally (agent module imports PIL on every platform).
#  3. httpx chokes on a bracketed IPv6 entry in no_proxy ("[::1]"); the bare "::1"
#     entry is already present, so the bracketed one is dropped for these processes.
#
# Usage:  scripts/start-linux.sh [data-dir]
#   backend  -> http://127.0.0.1:8000   (API + MCP)
#   frontend -> http://127.0.0.1:5173   (open this in the browser)
set -euo pipefail
cd "$(dirname "$0")/.."

export NO_PROXY='localhost,127.0.0.1,::1,open.bigmodel.cn,ark.cn-beijing.volces.com,token.sensenova.cn,api.deepseek.com,api.deepseek.org,opencode.ai,.cn'
export no_proxy="$NO_PROXY"

LOG_DIR="${TALYX_LOG_DIR:-output/logs}"
mkdir -p "$LOG_DIR"

.venv/bin/python -m host ${1:+--data-dir "$1"} >>"$LOG_DIR/backend.log" 2>&1 &
BACKEND_PID=$!
echo "backend  pid=$BACKEND_PID log=$LOG_DIR/backend.log"

npm --prefix web run dev >>"$LOG_DIR/frontend.log" 2>&1 &
FRONTEND_PID=$!
echo "frontend pid=$FRONTEND_PID log=$LOG_DIR/frontend.log"

stop() {
  kill "$BACKEND_PID" "$FRONTEND_PID" 2>/dev/null || true
  sleep 2
  # module subprocesses are spawned by the host; sweep any that outlive it
  pkill -TERM -f "$PWD/.venv/bin/python" 2>/dev/null || true
}
trap stop EXIT INT TERM
echo "TALYX UI: http://127.0.0.1:5173  (Ctrl+C to stop both)"
wait

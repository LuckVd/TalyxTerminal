#!/usr/bin/env bash
# TALYX Linux (dev mode) launcher.
#
# Ports this from the Windows-only upstream setup:
#  1. uv sync --locked installs Talyx's bundled PyneCore wheel for Linux x86-64.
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

# Give each job its own process group, so cleanup also reaches its descendants
# without touching another launcher or Python process from this checkout.
set -m
pids=()
stop() {
  local pid
  for pid in "${pids[@]}"; do
    kill -TERM -- "-$pid" 2>/dev/null || true
  done
}
trap stop EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

.venv/bin/python -m host ${1:+--data-dir "$1"} >>"$LOG_DIR/backend.log" 2>&1 &
pids+=("$!")
echo "backend  pid=$! log=$LOG_DIR/backend.log"

npm --prefix web run dev >>"$LOG_DIR/frontend.log" 2>&1 &
pids+=("$!")
echo "frontend pid=$! log=$LOG_DIR/frontend.log"

echo "TALYX UI: http://127.0.0.1:5173  (Ctrl+C to stop both)"
# The launcher exits as soon as either service stops, preserving its status.
wait -n "${pids[@]}"

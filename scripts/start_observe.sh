#!/bin/bash
# Start the read-only observe supervisor if it is not already running.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
RUNTIME="${PAPER_RUNTIME_DIR:-$ROOT/runtime}"
mkdir -p "$RUNTIME"
cd "$ROOT"
if pgrep -f "$SCRIPT_DIR/supervise_observe.sh" >/dev/null; then
  echo "already running"
  pgrep -af "$SCRIPT_DIR/supervise_observe.sh|bot\.observe" || true
  exit 0
fi
nohup "$SCRIPT_DIR/supervise_observe.sh" >> "$RUNTIME/supervise_observe.out" 2>&1 &
echo $! > "$RUNTIME/supervise_observe.pid"
sleep 1
echo "started supervisor pid=$(cat "$RUNTIME/supervise_observe.pid")"
pgrep -af "$SCRIPT_DIR/supervise_observe.sh|bot\.observe" || true

#!/bin/bash
# Start the read-only observe supervisor if it is not already running.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"
if pgrep -f "$ROOT/supervise_observe.sh" >/dev/null; then
  echo "already running"
  pgrep -af "$ROOT/(supervise_observe.sh|observe.py)" || true
  exit 0
fi
nohup "$ROOT/supervise_observe.sh" >> "$ROOT/supervise_observe.out" 2>&1 &
echo $! > "$ROOT/supervise_observe.pid"
sleep 1
echo "started supervisor pid=$(cat "$ROOT/supervise_observe.pid")"
pgrep -af "$ROOT/(supervise_observe.sh|observe.py)" || true

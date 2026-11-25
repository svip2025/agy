#!/bin/bash
# Restart the read-only observe loop if it exits. Does not place orders.
set -u
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
RUNTIME="${PAPER_RUNTIME_DIR:-$ROOT/runtime}"
mkdir -p "$RUNTIME"
cd "$ROOT"
LOG="$RUNTIME/supervise_observe.log"
echo "$(date -Iseconds) supervisor start pid=$$" >> "$LOG"
while true; do
  echo "$(date -Iseconds) launching bot.observe" >> "$LOG"
  python3 -u -m bot.observe >> "$RUNTIME/observe.out" 2>&1
  echo "$(date -Iseconds) observe exited $?, restart in 5s" >> "$LOG"
  sleep 5
done

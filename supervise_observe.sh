#!/bin/bash
# Restart the read-only observe loop if it exits. Does not place orders.
set -u
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"
LOG="$ROOT/supervise_observe.log"
echo "$(date -Iseconds) supervisor start pid=$$" >> "$LOG"
while true; do
  echo "$(date -Iseconds) launching observe.py" >> "$LOG"
  /usr/bin/python3 -u "$ROOT/observe.py" >> "$ROOT/observe.out" 2>&1
  echo "$(date -Iseconds) observe exited $?, restart in 5s" >> "$LOG"
  sleep 5
done

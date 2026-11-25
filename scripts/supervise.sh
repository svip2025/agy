#!/bin/bash
# Keep the paper trading daemon alive.
# cgroup move is optional (skipped if /sys/fs/cgroup/background is absent).
# A start grace period prevents a stale pre-restart heartbeat from killing the new process.
# This supervisor cannot recover if it is itself frozen; an out-of-band check must then restart it.
#
# WARNING: this launches `python3 -u -m bot.daemon`, which places/cancels orders when .env is present.
# Do not start this while another trading instance is running against the same account.
set -u
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
RUNTIME="${PAPER_RUNTIME_DIR:-$ROOT/runtime}"
mkdir -p "$RUNTIME"
cd "$ROOT"
LOG="$RUNTIME/supervise.log"
HB="$RUNTIME/heartbeat"
HB_LOCAL="${PAPER_HEARTBEAT_LOCAL:-$RUNTIME/heartbeat.local}"
STALE_SEC="${DAEMON_STALE_SEC:-90}"
GRACE_SEC="${DAEMON_START_GRACE_SEC:-90}"

join_background() {
  local pid="${1:-$$}"
  if [ -w /sys/fs/cgroup/background/cgroup.procs ]; then
    printf '%s' "$pid" > /sys/fs/cgroup/background/cgroup.procs 2>/dev/null || true
  fi
}

hb_ts() {
  local best=0 f ts
  for f in "$HB" "$HB_LOCAL"; do
    [ -f "$f" ] || continue
    ts=$(date -d "$(awk '{print $1}' "$f")" +%s 2>/dev/null || echo 0)
    # macOS date fallback
    if [ "$ts" = "0" ]; then
      ts=$(date -j -f "%Y-%m-%dT%H:%M:%S" "$(awk '{print $1}' "$f")" +%s 2>/dev/null || echo 0)
    fi
    if [ "$ts" -gt "$best" ]; then
      best=$ts
    fi
  done
  echo "$best"
}

write_hb() {
  local line
  line="$(date +%Y-%m-%dT%H:%M:%S) $*"
  printf '%s\n' "$line" > "$HB" 2>/dev/null || true
  printf '%s\n' "$line" > "$HB_LOCAL" 2>/dev/null || true
}

join_background "$$"
echo "$(date -Iseconds 2>/dev/null || date +%Y-%m-%dT%H:%M:%S%z) supervisor start pid=$$ cwd=$ROOT runtime=$RUNTIME" >> "$LOG"

while true; do
  join_background "$$"
  echo "$(date -Iseconds 2>/dev/null || date +%Y-%m-%dT%H:%M:%S%z) launching bot.daemon" >> "$LOG"
  python3 -u -m bot.daemon >> "$RUNTIME/daemon.out" 2>&1 &
  dpid=$!
  join_background "$dpid"
  echo "$dpid" > "$RUNTIME/daemon.pid"
  write_hb "pid=$dpid launching"
  launch_ts=$(date +%s)
  echo "$(date -Iseconds 2>/dev/null || date +%Y-%m-%dT%H:%M:%S%z) daemon pid=$dpid" >> "$LOG"

  while kill -0 "$dpid" 2>/dev/null; do
    now=$(date +%s)
    if [ $((now - launch_ts)) -ge "$GRACE_SEC" ]; then
      hb=$(hb_ts)
      if [ "$hb" -gt 0 ] && [ $((now - hb)) -gt "$STALE_SEC" ]; then
        echo "$(date -Iseconds 2>/dev/null || date +%Y-%m-%dT%H:%M:%S%z) heartbeat stale $((now - hb))s, killing $dpid" >> "$LOG"
        kill "$dpid" 2>/dev/null || true
        sleep 2
        kill -9 "$dpid" 2>/dev/null || true
        break
      fi
    fi
    sleep 5
  done
  wait "$dpid" 2>/dev/null
  echo "$(date -Iseconds 2>/dev/null || date +%Y-%m-%dT%H:%M:%S%z) daemon exited, restart in 3s" >> "$LOG"
  sleep 3
done

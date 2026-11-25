#!/bin/bash
# Keep the paper daemon alive in the background cgroup (not the agent session).
# A start grace period prevents a stale pre-restart heartbeat from killing the new process.
# This supervisor cannot recover if it is itself frozen; an out-of-band routine must then restart it.
set -u
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"
LOG="$ROOT/supervise.log"
HB="$ROOT/heartbeat"
HB_LOCAL="/tmp/paper-daemon-heartbeat"
STALE_SEC="${DAEMON_STALE_SEC:-90}"
GRACE_SEC="${DAEMON_START_GRACE_SEC:-90}"

join_background() {
  local pid="${1:-$$}"
  if [ -w /sys/fs/cgroup/background/cgroup.procs ]; then
    printf '%s' "$pid" > /sys/fs/cgroup/background/cgroup.procs 2>/dev/null || true
  else
    sudo -n bash -c "printf '%s' '$pid' > /sys/fs/cgroup/background/cgroup.procs" 2>/dev/null || true
  fi
}

hb_ts() {
  local best=0 f ts
  for f in "$HB" "$HB_LOCAL"; do
    [ -f "$f" ] || continue
    ts=$(date -d "$(awk '{print $1}' "$f")" +%s 2>/dev/null || echo 0)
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
echo "$(date -Iseconds) supervisor start pid=$$ cgroup=$(tr -d '\n' < /proc/$$/cgroup)" >> "$LOG"

while true; do
  join_background "$$"
  echo "$(date -Iseconds) launching daemon.py" >> "$LOG"
  python3 -u "$ROOT/daemon.py" >> "$ROOT/daemon.out" 2>&1 &
  dpid=$!
  join_background "$dpid"
  echo "$dpid" > "$ROOT/daemon.pid"
  write_hb "pid=$dpid launching"
  launch_ts=$(date +%s)
  echo "$(date -Iseconds) daemon pid=$dpid cgroup=$(tr -d '\n' < /proc/$dpid/cgroup 2>/dev/null)" >> "$LOG"

  while kill -0 "$dpid" 2>/dev/null; do
    now=$(date +%s)
    if [ $((now - launch_ts)) -ge "$GRACE_SEC" ]; then
      hb=$(hb_ts)
      if [ "$hb" -gt 0 ] && [ $((now - hb)) -gt "$STALE_SEC" ]; then
        echo "$(date -Iseconds) heartbeat stale $((now - hb))s, killing $dpid" >> "$LOG"
        kill "$dpid" 2>/dev/null || true
        sleep 2
        kill -9 "$dpid" 2>/dev/null || true
        break
      fi
    fi
    sleep 5
  done
  wait "$dpid" 2>/dev/null
  echo "$(date -Iseconds) daemon exited, restart in 3s" >> "$LOG"
  sleep 3
done

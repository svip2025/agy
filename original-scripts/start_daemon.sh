#!/bin/bash
# Start a supervised paper daemon in /background.
#   start_daemon.sh         always stop any previous instance and start fresh
#   start_daemon.sh ensure  start only if the supervisor/daemon is down or the heartbeat is stale
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"
chmod +x "$ROOT/supervise.sh"
STALE_SEC="${DAEMON_ENSURE_STALE_SEC:-180}"
HB="$ROOT/heartbeat"
HB_LOCAL="/tmp/paper-daemon-heartbeat"

is_paper() {
  local pid="$1" cmd cwd
  [ -d "/proc/$pid" ] || return 1
  [ "$pid" = "$$" ] && return 1
  cmd=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)
  cwd=$(readlink "/proc/$pid/cwd" 2>/dev/null || true)
  case "$cmd" in
    *start_daemon.sh*) return 1 ;;
  esac
  [[ "$cmd" == *daemon.py* || "$cmd" == *supervise.sh* ]] || return 1
  [[ "$cwd" == "$ROOT" || "$cmd" == *"$ROOT"* ]]
}

move_bg() {
  sudo -n bash -c "printf '%s' '$1' > /sys/fs/cgroup/background/cgroup.procs" 2>/dev/null || true
}

hb_age() {
  local best=0 f ts now
  now=$(date +%s)
  for f in "$HB" "$HB_LOCAL"; do
    [ -f "$f" ] || continue
    ts=$(date -d "$(awk '{print $1}' "$f")" +%s 2>/dev/null || echo 0)
    if [ "$ts" -gt "$best" ]; then
      best=$ts
    fi
  done
  if [ "$best" -le 0 ]; then
    echo 99999
    return
  fi
  echo $((now - best))
}

paper_status() {
  SUP=""
  DAE=""
  SUP_CG=""
  DAE_CG=""
  local pid cmd
  for pid in $(ps -eo pid=); do
    pid=${pid// /}
    is_paper "$pid" || continue
    cmd=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)
    if [[ "$cmd" == *supervise.sh* ]]; then
      SUP="$pid"
      SUP_CG=$(tr -d '\n' < "/proc/$pid/cgroup" 2>/dev/null || true)
    elif [[ "$cmd" == *daemon.py* ]]; then
      DAE="$pid"
      DAE_CG=$(tr -d '\n' < "/proc/$pid/cgroup" 2>/dev/null || true)
    fi
  done
  AGE=$(hb_age)
}

is_healthy() {
  paper_status
  [[ -n "$SUP" && -n "$DAE" ]] || return 1
  [[ "$SUP_CG" == */background* && "$DAE_CG" == */background* ]] || return 1
  [ "$AGE" -le "$STALE_SEC" ]
}

print_status() {
  paper_status
  echo "supervisor=${SUP:-down} cgroup=${SUP_CG:-n/a}"
  echo "daemon=${DAE:-down} cgroup=${DAE_CG:-n/a}"
  echo "heartbeat_age=${AGE}s stale_limit=${STALE_SEC}s"
}

if [ "${1:-}" = "status" ]; then
  print_status
  if is_healthy; then
    echo "healthy"
    exit 0
  fi
  echo "unhealthy"
  exit 1
fi

if [ "${1:-}" = "ensure" ]; then
  if is_healthy; then
    echo "already healthy"
    print_status
    exit 0
  fi
  echo "unhealthy, restarting..."
  print_status
fi

echo "Stopping previous paper daemon/supervisor (if any)..."
for pid in $(ps -eo pid=); do
  pid=${pid// /}
  if is_paper "$pid"; then
    echo "  stop $pid $(tr '\0' ' ' < /proc/$pid/cmdline 2>/dev/null)"
    kill "$pid" 2>/dev/null || true
  fi
done
sleep 1
for pid in $(ps -eo pid=); do
  pid=${pid// /}
  if is_paper "$pid"; then
    kill -9 "$pid" 2>/dev/null || true
  fi
done

echo "Starting supervisor..."
nohup "$ROOT/supervise.sh" >> "$ROOT/supervise.out" 2>&1 &
SPID=$!
sleep 1
move_bg "$SPID"
for pid in $(pgrep -P "$SPID" || true); do
  move_bg "$pid"
done
sleep 1

echo "--- status ---"
for pid in "$SPID" $(pgrep -P "$SPID" || true); do
  [ -d "/proc/$pid" ] || continue
  echo "pid=$pid cgroup=$(tr -d '\n' < /proc/$pid/cgroup 2>/dev/null) cmd=$(tr '\0' ' ' < /proc/$pid/cmdline 2>/dev/null)"
done
if ! grep -q '/background' "/proc/$SPID/cgroup" 2>/dev/null; then
  echo "WARNING: supervisor is not in /background cgroup" >&2
  exit 1
fi

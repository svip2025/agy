#!/bin/bash
# Explicit starter for the LIVE trading daemon (places/cancels demo/testnet orders).
# Default local workflow is read-only: python3 -m bot.observe
# This script refuses to start unless PAPER_TRADE_CONFIRM=YES.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
RUNTIME="${PAPER_RUNTIME_DIR:-$ROOT/runtime}"
mkdir -p "$RUNTIME"
cd "$ROOT"
chmod +x "$SCRIPT_DIR/supervise.sh"

echo "=============================================="
echo "这是交易 daemon，不是只读观察。"
echo "它会使用 config/.env（或根目录 .env）里的密钥，对同一币安期货模拟盘账户下单/撤单/改保护单。"
echo "不能与云端实例同时作为交易进程运行。"
echo "切换前必须先协调停掉云端 supervise/daemon。"
echo "不要用空白 config/state.example.json 接管云端已有仓位：空 plans 无法补挂原计划止损/止盈。"
echo "=============================================="

if [ "${PAPER_TRADE_CONFIRM:-}" != "YES" ]; then
  echo
  echo "已拒绝启动。只读测试请运行："
  echo "  python3 -m bot.observe --cycles 10"
  echo
  echo "若你已停掉云端、理解上述风险，并且准备好 config/.env 与合适的 runtime/state.json，才可以执行："
  echo "  PAPER_TRADE_CONFIRM=YES ./scripts/start_trading_daemon.sh"
  exit 1
fi

if [ -f "$ROOT/config/.env" ]; then
  ENV_FILE="$ROOT/config/.env"
elif [ -f "$ROOT/.env" ]; then
  ENV_FILE="$ROOT/.env"
else
  echo "缺少 $ROOT/config/.env（可从 config/.env.example 复制后自行填入密钥）。拒绝启动。"
  exit 1
fi

# Check keys are present without printing values
python3 - "$ENV_FILE" <<'PY'
import sys
from pathlib import Path
env = {}
for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
    s = line.strip()
    if not s or s.startswith("#") or "=" not in s:
        continue
    k, _, v = s.partition("=")
    env[k.strip()] = v.strip()
for k in ("BINANCE_API_KEY", "BINANCE_API_SECRET"):
    if not env.get(k):
        print(f"缺失或为空: {k}，拒绝启动。", file=sys.stderr)
        sys.exit(1)
base = env.get("BASE") or ""
if base and "binance" not in base.lower():
    print("BASE 看起来不是币安地址，拒绝启动。", file=sys.stderr)
    sys.exit(1)
print("已检测到 API 密钥字段（不回显）。BASE=%s" % (base or "default testnet"))
PY

STATE_FILE="$RUNTIME/state.json"
if [ ! -f "$STATE_FILE" ]; then
  echo "缺少 $STATE_FILE。若确认不是接管云端仓位，可先："
  echo "  cp config/state.example.json $STATE_FILE"
  echo "空模板不能安全接管已有持仓。拒绝自动复制。拒绝启动。"
  exit 1
fi

is_paper() {
  local pid="$1" cmd cwd
  [ -d "/proc/$pid" ] || return 1
  [ "$pid" = "$$" ] && return 1
  cmd=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)
  cwd=$(readlink "/proc/$pid/cwd" 2>/dev/null || true)
  case "$cmd" in
    *start_trading_daemon.sh*|*start_daemon.sh*) return 1 ;;
  esac
  [[ "$cmd" == *bot.daemon* || "$cmd" == *daemon.py* || "$cmd" == *supervise.sh* ]] || return 1
  [[ "$cwd" == "$ROOT" || "$cmd" == *"$ROOT"* ]]
}

if [ "${1:-}" = "status" ]; then
  found=0
  if [ -d /proc ]; then
    for pid in $(ps -eo pid= 2>/dev/null); do
      pid=${pid// /}
      is_paper "$pid" || continue
      echo "pid=$pid cmd=$(tr '\0' ' ' < /proc/$pid/cmdline 2>/dev/null)"
      found=1
    done
  fi
  if [ -f "$RUNTIME/heartbeat" ]; then
    echo "heartbeat=$(cat "$RUNTIME/heartbeat")"
  else
    echo "heartbeat=missing"
  fi
  [ "$found" -eq 1 ]
  exit $?
fi

echo "Stopping previous local paper daemon/supervisor in $ROOT (if any)..."
if [ -d /proc ]; then
  for pid in $(ps -eo pid=); do
    pid=${pid// /}
    if is_paper "$pid"; then
      echo "  stop $pid"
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
fi

echo "Starting supervisor (trading)..."
nohup "$SCRIPT_DIR/supervise.sh" >> "$RUNTIME/supervise.out" 2>&1 &
SPID=$!
sleep 1
echo "supervisor pid=$SPID"
echo "请用 PAPER_TRADE_CONFIRM=YES ./scripts/start_trading_daemon.sh status 或查看 runtime/heartbeat / runtime/daemon.log 确认。"
echo "停止：kill $SPID，并再检查是否还有本目录下的 bot.daemon。"

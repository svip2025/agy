#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
mkdir -p "$ROOT/runtime"

# Quick pre-flight check before spawning the daemon (skipped for read-only / paper flags)
SKIP_PREFLIGHT=0
ENV_FILE=""
PREV=""
for arg in "$@"; do
  if [[ "$PREV" == "--env-file" ]]; then
    ENV_FILE="$arg"
    PREV=""
    continue
  fi
  case "$arg" in
    -h|--help|--status|--compare|--paper|--dry-run)
      SKIP_PREFLIGHT=1
      ;;
    --env-file)
      PREV="--env-file"
      ;;
    --env-file=*)
      ENV_FILE="${arg#--env-file=}"
      ;;
  esac
done

if [[ "$SKIP_PREFLIGHT" -eq 0 ]]; then
  python3 - "$ENV_FILE" <<'PY'
import os, sys
from bot import exchange as EX

if sys.version_info < (3, 10):
    sys.exit(f"[start_twobook] ERROR: Python >= 3.10 required, got {sys.version.split()[0]}")

env_arg = sys.argv[1] or None
cfg = EX.load_dotenv(env_arg)
paper = str(cfg.get("TWOBOOK_PAPER") or os.environ.get("TWOBOOK_PAPER") or "0").lower() in ("1", "true", "yes")
dry = str(cfg.get("TWOBOOK_DRY_RUN") or os.environ.get("TWOBOOK_DRY_RUN") or "0").lower() in ("1", "true", "yes")
try:
    EX.validate_trade_target(cfg, paper=paper, dry_run=dry)
except Exception as ex:
    sys.exit(f"[start_twobook] PREFLIGHT FAILED: {ex}")
PY
fi

exec python3 -u -m bot.twobook_daemon "$@"

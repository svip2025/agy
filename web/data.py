"""Strict read-only data access layer for the agy web dashboard.

Reads runtime state/heartbeats/logs/backoff files and backtest_data artifacts
without mutating any workspace files, reading secrets, or calling exchanges.
"""
from __future__ import annotations

import bisect
import datetime as dt
import json
import os
import re
import time
from collections import OrderedDict
from typing import Any

from bot.paths import CONFIG_DIR, DATA_DIR, DOCS_DIR, RUNTIME_DIR

STALE_HEARTBEAT_SEC = 90
MAX_EQUITY_POINTS = 700
MAX_LOG_TAIL_LINES = 2000
MAX_KLINE_CACHE = 8

ALLOWED_LOG_EXTS = (".log", ".out", ".jsonl")
SAFE_CONFIG_ENV_KEYS = (
    "EXCHANGE",
    "TWOBOOK_SYMBOLS",
    "TWOBOOK_SIZING_PRESET",
    "TWOBOOK_B4_MO_ROLL",
    "TWOBOOK_B4_ROLL_HM",
    "TWOBOOK_INIT_EQUITY_PER_BOOK",
    "TWOBOOK_POLL_SEC",
    "TWOBOOK_DRY_RUN",
    "TWOBOOK_PAPER",
    "TWOBOOK_STRICT_BALANCE",
    "TWOBOOK_NOTIFY_PAPER",
    "PAPER_SLIPPAGE",
    "PAPER_TAKER_FEE",
    "BYBIT_BASE",
    "BYBIT_MARKET_BASE",
    "BYBIT_SETTLE_COIN",
    "BYBIT_HEDGE_MODE",
    "BASE",
    "BINANCE_MARKET_BASE",
    "BINANCE_SETTLE_COIN",
    "BINANCE_HEDGE_MODE",
    "PAPER_WEIGHT_LIMIT_1M",
    "PAPER_WEIGHT_SOFT_1M",
    "H3_PAPER",
    "H3_DRY_RUN",
    "H3_BASE",
    "H3_HEDGE_MODE",
)

_SUMMARY_CACHE: dict[str, tuple[float, int, dict[str, Any]]] = {}
_KLINE_CACHE: OrderedDict[str, tuple[float, list[list[Any]], list[int]]] = OrderedDict()


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _parse_iso_ts(value: str | None) -> float | None:
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.datetime.now().astimezone().tzinfo)
        return parsed.timestamp()
    except ValueError:
        return None


def _pid_alive(pid: int | None) -> bool | None:
    if pid is None or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None


def _read_json_safe(path: str) -> tuple[Any | None, str | None]:
    if not os.path.isfile(path):
        return None, None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), None
    except Exception as ex:
        return None, f"{type(ex).__name__}: {ex}"


def _read_state_with_bak(path: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    meta: dict[str, Any] = {
        "exists": False,
        "path": os.path.basename(path),
        "recovered_from_bak": False,
        "mtime": None,
        "error": None,
    }
    data, err = _read_json_safe(path)
    if isinstance(data, dict):
        meta["exists"] = True
        try:
            meta["mtime"] = os.path.getmtime(path)
        except OSError:
            pass
        return data, meta

    bak = path + ".bak"
    bak_data, bak_err = _read_json_safe(bak)
    if isinstance(bak_data, dict):
        meta["exists"] = True
        meta["recovered_from_bak"] = True
        meta["error"] = err
        try:
            meta["mtime"] = os.path.getmtime(bak)
        except OSError:
            pass
        return bak_data, meta

    if err or bak_err:
        meta["error"] = err or bak_err
    return None, meta


def _read_jsonl_tail(path: str, limit: int = 200) -> list[dict[str, Any]]:
    if not os.path.isfile(path):
        return []
    keep = max(1, int(limit))
    # Bound memory strictly for long-running equity/trade jsonl files via tail seek.
    max_bytes = min(12 * 1024 * 1024, max(256 * 1024, keep * 640))
    try:
        st = os.stat(path)
        with open(path, "rb") as f:
            if st.st_size > max_bytes:
                f.seek(st.st_size - max_bytes)
                f.readline()  # align to next full line
            raw_text = f.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    lines = raw_text.splitlines()
    rows: list[dict[str, Any]] = []
    for raw in lines[-keep:]:
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                rows.append(obj)
        except json.JSONDecodeError:
            continue
    return rows


def _parse_text_heartbeat(paths: list[str], now_ts: float, stale_sec: int) -> dict[str, Any]:
    best: dict[str, Any] | None = None
    best_ts = -1.0
    for path in paths:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                line = f.readline().strip()
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if not line:
            continue
        parts = line.split()
        ts = _parse_iso_ts(parts[0]) if parts else None
        if ts is None:
            ts = mtime
        pid = None
        stage_parts = []
        for token in parts[1:]:
            if token.startswith("pid="):
                try:
                    pid = int(token.split("=", 1)[1])
                except ValueError:
                    pass
            else:
                stage_parts.append(token)
        if ts > best_ts:
            best_ts = ts
            age = max(0.0, now_ts - ts)
            alive = _pid_alive(pid)
            status = "offline"
            if age <= stale_sec and alive is not False:
                status = "online"
            elif age <= stale_sec * 3:
                status = "stale"
            best = {
                "status": status,
                "source": os.path.basename(path),
                "time": parts[0] if parts else None,
                "age_sec": round(age, 1),
                "pid": pid,
                "pid_alive": alive,
                "stage": " ".join(stage_parts),
                "raw": line,
            }
    if best is None:
        return {
            "status": "offline",
            "source": None,
            "time": None,
            "age_sec": None,
            "pid": None,
            "pid_alive": None,
            "stage": "",
            "raw": "",
        }
    return best


def discover_twobook_instances(runtime_dir: str = RUNTIME_DIR) -> list[str]:
    """Discover default 'twobook' and any tagged 'twobook_<tag>' instances under runtime/."""
    found: set[str] = set()
    if os.path.isdir(runtime_dir):
        for name in os.listdir(runtime_dir):
            if not name.startswith("twobook"):
                continue
            for suf in ("_heartbeat.json", "_state.json.bak", "_state.json"):
                if name.endswith(suf):
                    prefix = name[: -len(suf)]
                    if prefix == "twobook" or (prefix.startswith("twobook_") and len(prefix) > len("twobook_")):
                        found.add(prefix)
                    break
    if not found:
        return ["twobook"]
    ordered = sorted(p for p in found if p != "twobook")
    if "twobook" in found:
        return ["twobook"] + ordered
    return ordered


def discover_h3_instances(runtime_dir: str = RUNTIME_DIR) -> list[str]:
    """Discover 'h3' and any tagged 'h3_<tag>' instances under runtime/."""
    found: set[str] = set()
    if os.path.isdir(runtime_dir):
        for name in os.listdir(runtime_dir):
            if not name.startswith("h3"):
                continue
            for suf in ("_heartbeat.json", "_state.json.bak", "_state.json"):
                if name.endswith(suf):
                    prefix = name[: -len(suf)]
                    if prefix == "h3" or (
                        prefix.startswith("h3_")
                        and len(prefix) > len("h3_")
                        and prefix != "h3_hourly_scan"
                    ):
                        found.add(prefix)
                    break
    ordered = sorted(p for p in found if p != "h3")
    if "h3" in found:
        return ["h3"] + ordered
    return ordered


def _parse_h3_heartbeat(
    runtime_dir: str,
    now_ts: float,
    stale_sec: int,
    *,
    prefix: str = "h3",
) -> dict[str, Any]:
    hb_name = f"{prefix}_heartbeat.json"
    hb_path = os.path.join(runtime_dir, hb_name)
    tag = prefix[len("h3_") :] if prefix.startswith("h3_") else "default"
    data, err = _read_json_safe(hb_path)
    if not isinstance(data, dict):
        return {
            "id": prefix,
            "tag": tag,
            "kind": "h3",
            "status": "offline",
            "source": None,
            "time": None,
            "age_sec": None,
            "uptime_sec": None,
            "ticks": None,
            "exchange": None,
            "dry_run": None,
            "max_leverage": None,
            "top_n": None,
            "symbols": [],
            "sizing_preset": None,
            "last_error": err or "",
            "payload": None,
        }
    ts = _parse_iso_ts(data.get("time"))
    if ts is None:
        try:
            ts = os.path.getmtime(hb_path)
        except OSError:
            ts = 0.0
    age = max(0.0, now_ts - ts)
    if age <= stale_sec:
        status = "online"
    elif age <= stale_sec * 3:
        status = "stale"
    else:
        status = "offline"
    return {
        "id": prefix,
        "tag": tag,
        "kind": "h3",
        "status": status,
        "source": hb_name,
        "time": data.get("time"),
        "age_sec": round(age, 1),
        "uptime_sec": data.get("uptime_sec"),
        "ticks": data.get("ticks"),
        "exchange": data.get("exchange"),
        "dry_run": data.get("dry_run"),
        "max_leverage": data.get("max_leverage"),
        "top_n": data.get("top_n"),
        "symbols": data.get("symbols") or [],
        "sizing_preset": data.get("sizing_preset"),
        "last_error": data.get("last_error") or "",
        "payload": data,
    }


def _parse_twobook_heartbeat(
    runtime_dir: str,
    now_ts: float,
    stale_sec: int,
    *,
    prefix: str = "twobook",
) -> dict[str, Any]:
    hb_name = f"{prefix}_heartbeat.json"
    hb_path = os.path.join(runtime_dir, hb_name)
    tag = prefix[len("twobook_") :] if prefix.startswith("twobook_") else "default"
    data, err = _read_json_safe(hb_path)
    if not isinstance(data, dict):
        return {
            "id": prefix,
            "tag": tag,
            "status": "offline",
            "source": None,
            "time": None,
            "age_sec": None,
            "uptime_sec": None,
            "ticks": None,
            "exchange": None,
            "dry_run": None,
            "symbols": [],
            "sizing_preset": None,
            "last_error": err or "",
            "payload": None,
        }
    ts = _parse_iso_ts(data.get("time"))
    if ts is None:
        try:
            ts = os.path.getmtime(hb_path)
        except OSError:
            ts = 0.0
    age = max(0.0, now_ts - ts)
    if age <= stale_sec:
        status = "online"
    elif age <= stale_sec * 3:
        status = "stale"
    else:
        status = "offline"
    return {
        "id": prefix,
        "tag": tag,
        "status": status,
        "source": hb_name,
        "time": data.get("time"),
        "age_sec": round(age, 1),
        "uptime_sec": data.get("uptime_sec"),
        "ticks": data.get("ticks"),
        "exchange": data.get("exchange"),
        "dry_run": data.get("dry_run"),
        "symbols": data.get("symbols") or [],
        "sizing_preset": data.get("sizing_preset"),
        "b4_mo_roll": bool(data.get("b4_mo_roll", False)),
        "last_error": data.get("last_error") or "",
        "payload": data,
    }


def _read_backoffs(runtime_dir: str, now_ts: float) -> list[dict[str, Any]]:
    if not os.path.isdir(runtime_dir):
        return []
    out: list[dict[str, Any]] = []
    for name in sorted(os.listdir(runtime_dir)):
        if not (name.startswith("backoff") and name.endswith(".json")):
            continue
        path = os.path.join(runtime_dir, name)
        data, err = _read_json_safe(path)
        if not isinstance(data, dict):
            continue
        until = float(data.get("until") or 0.0)
        remaining = max(0.0, until - now_ts)
        out.append(
            {
                "file": name,
                "active": remaining > 0,
                "until": until,
                "until_iso": dt.datetime.fromtimestamp(until).astimezone().isoformat(timespec="seconds")
                if until > 0
                else None,
                "remaining_sec": round(remaining, 1),
                "reason": str(data.get("reason") or ""),
                "ban": bool(data.get("ban", False)),
                "error": err,
            }
        )
    return out


def _read_notify_status(runtime_dir: str, config_dir: str) -> dict[str, Any]:
    webhook_path = os.path.join(config_dir, "webhook.json")
    if not os.path.isfile(webhook_path) and os.path.basename(os.path.normpath(config_dir)) == "config":
        legacy_hook = os.path.join(os.path.dirname(os.path.normpath(config_dir)), "webhook.json")
        if os.path.isfile(legacy_hook):
            webhook_path = legacy_hook
    configured = False
    if os.path.isfile(webhook_path):
        cfg, _ = _read_json_safe(webhook_path)
        if isinstance(cfg, dict):
            url = (cfg.get("url") or "").strip()
            key = (cfg.get("key") or "").strip()
            if url and key and not url.upper().startswith("PASTE_") and not key.upper().startswith("PASTE_"):
                configured = True
    snap_path = os.path.join(runtime_dir, "notify_snapshot.json")
    snap, _ = _read_json_safe(snap_path)
    alerts = _read_jsonl_tail(os.path.join(runtime_dir, "notify_alerts.jsonl"), limit=50)
    # Each instance retries a single batch. A later delivery or local audit
    # resolves its earlier attempts without rewriting the historical log.
    latest = {str(a.get("instance") or "default"): a for a in alerts}
    pending = [
        a
        for a in latest.values()
        if configured and a.get("webhook_ok") is not True
        and a.get("status") not in ("sent", "ok", "delivered", "local_only")
    ]
    snap_time = None
    if isinstance(snap, dict):
        snap_time = snap.get("updated") or snap.get("time_beijing")
    return {
        "webhook_configured": configured,
        "snapshot_exists": isinstance(snap, dict),
        "snapshot_time": snap_time,
        "recent_alerts_count": len(alerts),
        "pending_alerts_count": len(pending),
        "recent_alerts": alerts[-10:][::-1],
    }


def _read_safe_config_summary(config_dir: str) -> dict[str, Any]:
    """Read non-secret config overview. Never reads or returns API keys/secrets/URLs."""
    env_path = os.path.join(config_dir, ".env")
    if not os.path.isfile(env_path) and os.path.basename(os.path.normpath(config_dir)) == "config":
        legacy_env = os.path.join(os.path.dirname(os.path.normpath(config_dir)), ".env")
        if os.path.isfile(legacy_env):
            env_path = legacy_env
    env_exists = os.path.isfile(env_path)
    safe_vars: dict[str, str] = {}
    key_flags = {
        "bybit_key_set": False,
        "binance_key_set": False,
    }
    if env_exists:
        try:
            with open(env_path, encoding="utf-8", errors="replace") as f:
                for raw in f:
                    line = raw.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k in SAFE_CONFIG_ENV_KEYS:
                        safe_vars[k] = v
                    elif k in ("BYBIT_DEMO_API_KEY", "BYBIT_API_KEY") and v:
                        key_flags["bybit_key_set"] = True
                    elif k == "BINANCE_API_KEY" and v:
                        key_flags["binance_key_set"] = True
        except OSError:
            pass
    return {
        "env_exists": env_exists,
        "safe_env": safe_vars,
        "credentials": key_flags,
    }


def list_log_files(runtime_dir: str = RUNTIME_DIR) -> list[dict[str, Any]]:
    if not os.path.isdir(runtime_dir):
        return []
    files: list[dict[str, Any]] = []
    for name in sorted(os.listdir(runtime_dir)):
        if not name.endswith(ALLOWED_LOG_EXTS):
            continue
        path = os.path.join(runtime_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        files.append(
            {
                "name": name,
                "size": st.st_size,
                "mtime": st.st_mtime,
                "mtime_iso": dt.datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds"),
            }
        )
    files.sort(key=lambda x: x["mtime"], reverse=True)
    return files


def resolve_log_path(filename: str, runtime_dir: str = RUNTIME_DIR) -> str | None:
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        return None
    if not filename.endswith(ALLOWED_LOG_EXTS):
        return None
    root = os.path.realpath(runtime_dir)
    target = os.path.realpath(os.path.join(root, filename))
    try:
        if os.path.commonpath([root, target]) != root:
            return None
    except ValueError:
        return None
    if not os.path.isfile(target):
        return None
    return target


def classify_log_line(line: str) -> str:
    upper = line.upper()
    if any(tok in upper for tok in ("ERROR", "EXCEPTION", "TRACEBACK", "CRITICAL", "FAILED", "CORRUPT")):
        return "error"
    if any(tok in upper for tok in ("BACKOFF", "WARN", "STALE", "TIMEOUT", "429", "418", "RETRY")):
        return "warn"
    if any(tok in upper for tok in ("ENTERED", "CLOSED", "FILLED", "PROFIT", "ORDER", "AMEND SL", "ARM SL")):
        return "trade"
    if any(tok in upper for tok in ("START", "SIGNAL", "SHUTDOWN", "BOOTSTRAP")):
        return "system"
    return "info"


def tail_log_file(
    filename: str,
    *,
    runtime_dir: str = RUNTIME_DIR,
    lines: int = 200,
    query: str = "",
    level: str = "all",
    regex: bool = False,
) -> dict[str, Any]:
    path = resolve_log_path(filename, runtime_dir)
    if path is None:
        return {"error": "Log file not found", "file": filename, "entries": [], "total_lines": 0}

    limit = max(10, min(int(lines), MAX_LOG_TAIL_LINES))
    try:
        st = os.stat(path)
        # Read tail efficiently for large log files (up to last 2MB)
        max_bytes = 2 * 1024 * 1024
        with open(path, "rb") as f:
            if st.st_size > max_bytes:
                f.seek(st.st_size - max_bytes)
                f.readline()  # align to next full line
                truncated_head = True
            else:
                truncated_head = False
            raw_text = f.read().decode("utf-8", errors="replace")
    except OSError as ex:
        return {"error": str(ex), "file": filename, "entries": [], "total_lines": 0}

    all_lines = raw_text.splitlines()
    pattern = None
    if query:
        if regex:
            try:
                pattern = re.compile(query, re.IGNORECASE)
            except re.error as ex:
                return {"error": f"Invalid regex: {ex}", "file": filename, "entries": [], "total_lines": len(all_lines)}
        else:
            q_low = query.lower()

    matched: list[dict[str, Any]] = []
    for idx, text in enumerate(all_lines, start=1):
        lv = classify_log_line(text)
        if level and level != "all" and lv != level:
            continue
        if query:
            if pattern is not None:
                if not pattern.search(text):
                    continue
            elif q_low not in text.lower():
                continue
        matched.append({"line_no": idx, "level": lv, "text": text})

    return {
        "file": filename,
        "size": st.st_size,
        "mtime": st.st_mtime,
        "truncated_head": truncated_head,
        "total_lines": len(all_lines),
        "matched_lines": len(matched),
        "entries": matched[-limit:],
    }


def get_system_status(
    *,
    runtime_dir: str = RUNTIME_DIR,
    config_dir: str = CONFIG_DIR,
    data_dir: str = DATA_DIR,
    stale_sec: int = STALE_HEARTBEAT_SEC,
    hide_backtests: bool | None = None,
) -> dict[str, Any]:
    now_ts = time.time()
    tb_prefixes = discover_twobook_instances(runtime_dir)
    tb_hbs = [_parse_twobook_heartbeat(runtime_dir, now_ts, stale_sec, prefix=p) for p in tb_prefixes]
    twobook_hb = next((h for h in tb_hbs if h["id"] == "twobook"), tb_hbs[0])
    h3_prefixes = discover_h3_instances(runtime_dir)
    h3_hbs = [_parse_h3_heartbeat(runtime_dir, now_ts, stale_sec, prefix=p) for p in h3_prefixes]
    backoffs = _read_backoffs(runtime_dir, now_ts)
    notify = _read_notify_status(runtime_dir, config_dir)
    logs = list_log_files(runtime_dir)
    cfg = _read_safe_config_summary(config_dir)

    runs_dir = os.path.join(data_dir, "runs")
    run_count = 0
    if os.path.isdir(runs_dir):
        for name in os.listdir(runs_dir):
            if os.path.isfile(os.path.join(runs_dir, name, "summary.json")):
                run_count += 1

    klines_dir = os.path.join(data_dir, "klines")
    kline_files = sorted(f for f in os.listdir(klines_dir) if f.endswith(".json")) if os.path.isdir(klines_dir) else []

    active_backoff = any(b["active"] for b in backoffs)
    all_hbs = tb_hbs + h3_hbs
    any_online = any(p["status"] == "online" for p in all_hbs)
    any_stale = any(p["status"] == "stale" for p in all_hbs)

    show_backtests = (not hide_backtests) if hide_backtests is not None else (run_count > 0)

    return {
        "server_time": _now_iso(),
        "mode": "read-only",
        "overall": "backoff" if active_backoff else ("online" if any_online else ("stale" if any_stale else "idle")),
        "features": {
            "backtests": bool(show_backtests),
            "h3": bool(h3_prefixes),
        },
        "processes": {
            "twobook": {k: v for k, v in twobook_hb.items() if k != "payload"},
            "twobook_instances": [{k: v for k, v in h.items() if k != "payload"} for h in tb_hbs],
            "h3_instances": [{k: v for k, v in h.items() if k != "payload"} for h in h3_hbs],
        },
        "backoffs": backoffs,
        "notify": notify,
        "config": cfg,
        "logs": logs,
        "counts": {
            "backtest_runs": run_count,
            "kline_files": len(kline_files),
            "log_files": len(logs),
        },
    }


def _enrich_twobook_book(book_state: dict[str, Any], hb_book: dict[str, Any] | None, marks: dict[str, float]) -> dict[str, Any]:
    positions_raw = book_state.get("positions") or {}
    positions: list[dict[str, Any]] = []
    total_unrealized = 0.0
    for pos_key, pos in positions_raw.items():
        if not isinstance(pos, dict):
            continue
        sym = str(pos.get("symbol") or pos_key)
        tranche = str(pos.get("tranche") or book_state.get("book") or "")
        side = pos.get("side", "long")
        entry = float(pos.get("entry") or 0.0)
        qty = float(pos.get("qty") or 0.0)
        mark = marks.get(sym)
        if mark is not None and mark > 0 and entry > 0:
            unreal = (entry - mark) * qty if side == "short" else (mark - entry) * qty
            total_unrealized += unreal
            init_sl = pos.get("initial_sl")
            r_mult = None
            if init_sl is not None:
                r_dist = abs(entry - float(init_sl))
                if r_dist > 0:
                    signed_move = (entry - mark) if side == "short" else (mark - entry)
                    r_mult = round(signed_move / r_dist, 3)
        else:
            unreal = None
            r_mult = None
        positions.append(
            {
                "pos_key": pos_key,
                "symbol": sym,
                "tranche": tranche,
                "side": side,
                "entry": entry,
                "mark": mark,
                "qty": qty,
                "leverage": pos.get("leverage"),
                "sl": pos.get("sl"),
                "initial_sl": pos.get("initial_sl"),
                "trail_stage": pos.get("trail_stage", "initial"),
                "opened_ms": pos.get("opened_ms"),
                "entry_fee": pos.get("entry_fee"),
                "unrealized_pnl": round(unreal, 4) if unreal is not None else None,
                "r_multiple": r_mult,
                "sl_order_id": pos.get("sl_order_id"),
            }
        )

    pending_list: list[dict[str, Any]] = []
    for sym, sides in (book_state.get("pending") or {}).items():
        if not isinstance(sides, dict):
            continue
        for side, order in sides.items():
            if not isinstance(order, dict):
                continue
            pending_list.append(
                {
                    "symbol": sym,
                    "side": side,
                    "trigger": order.get("trigger") or order.get("trigger_px") or order.get("stop_px"),
                    "sl": order.get("sl") or order.get("initial_sl"),
                    "qty": order.get("qty"),
                    "created_ms": order.get("created_ms"),
                    "expires_ms": order.get("expires_ms"),
                    "order_id": order.get("order_id") or order.get("cid"),
                }
            )

    now_ms = int(time.time() * 1000)
    cooldowns: list[dict[str, Any]] = []
    for key, eligible_ms in (book_state.get("cooldowns") or {}).items():
        try:
            el = int(eligible_ms)
        except (TypeError, ValueError):
            continue
        rem_sec = max(0.0, (el - now_ms) / 1000.0)
        cooldowns.append(
            {
                "key": key,
                "eligible_ms": el,
                "active": rem_sec > 0,
                "remaining_sec": round(rem_sec, 1),
            }
        )

    wallet = float(book_state.get("wallet") or 0.0)
    starting = float(book_state.get("starting_equity") or 0.0)
    equity = hb_book.get("equity") if isinstance(hb_book, dict) and hb_book.get("equity") is not None else wallet + total_unrealized
    sizing = book_state.get("sizing") or {}
    trade_count = int(book_state.get("trade_count") or 0)
    wins = int(book_state.get("wins") or 0)

    return {
        "book": book_state.get("book") or "",
        "starting_equity": starting,
        "wallet": round(wallet, 4),
        "equity": round(float(equity), 4),
        "unrealized_pnl": round(float(equity) - wallet, 4),
        "realized_pnl": round(float(book_state.get("realized_pnl") or 0.0), 4),
        "fees_paid": round(float(book_state.get("fees_paid") or 0.0), 4),
        "trade_count": trade_count,
        "wins": wins,
        "win_rate": round(wins / trade_count, 4) if trade_count > 0 else 0.0,
        "vault_reserved": round(float(sizing.get("vault_reserved") or 0.0), 4),
        "peak_equity": round(float(sizing.get("peak_equity") or starting), 4),
        "slot_usdc": round(float(sizing.get("last_slot_usdc") or 0.0), 2),
        "drawdown_pct": round(float(sizing.get("last_drawdown_pct") or 0.0), 4),
        "brake_mult": float(sizing.get("last_brake_mult") or 1.0),
        "positions": positions,
        "pending": pending_list,
        "cooldowns": cooldowns,
        "last_1h_close_ms": book_state.get("last_1h_close_ms") or 0,
        "last_4h_close_ms": book_state.get("last_4h_close_ms") or 0,
        "last_1d_close_ms": book_state.get("last_1d_close_ms") or 0,
    }


def _load_twobook_instance(runtime_dir: str, prefix: str, now_ts: float) -> dict[str, Any]:
    tag = prefix[len("twobook_") :] if prefix.startswith("twobook_") else "default"
    tb_state, tb_meta = _read_state_with_bak(os.path.join(runtime_dir, f"{prefix}_state.json"))
    tb_hb = _parse_twobook_heartbeat(runtime_dir, now_ts, STALE_HEARTBEAT_SEC, prefix=prefix)
    tb_trades = _read_jsonl_tail(os.path.join(runtime_dir, f"{prefix}_trades.jsonl"), limit=300)

    out: dict[str, Any] = {
        "id": prefix,
        "tag": tag,
        "available": tb_state is not None,
        "meta": tb_meta,
        "heartbeat": {k: v for k, v in tb_hb.items() if k != "payload"},
        "trades": tb_trades[::-1],
    }

    if isinstance(tb_state, dict):
        hb_payload = tb_hb.get("payload") or {}
        marks = hb_payload.get("marks") if isinstance(hb_payload.get("marks"), dict) else {}
        e0 = _enrich_twobook_book(tb_state.get("e0") or {}, hb_payload.get("e0"), marks)
        b4 = _enrich_twobook_book(tb_state.get("b4") or {}, hb_payload.get("b4"), marks)
        total_start = e0["starting_equity"] + b4["starting_equity"]
        total_wallet = e0["wallet"] + b4["wallet"]
        total_equity = e0["equity"] + b4["equity"]
        total_vault = e0["vault_reserved"] + b4["vault_reserved"]
        out.update(
            {
                "version": tb_state.get("version"),
                "exchange": tb_state.get("exchange"),
                "symbols": tb_state.get("symbols") or [],
                "sizing_preset": tb_state.get("sizing_preset"),
                "b4_mo_roll": bool(tb_state.get("b4_mo_roll") or hb_payload.get("b4_mo_roll", False)),
                "sizing_config": tb_state.get("sizing_config") or {},
                "book_sizing_configs": tb_state.get("book_sizing_configs") or {},
                "created_at": tb_state.get("created_at"),
                "updated_at": tb_state.get("updated_at"),
                "marks": marks,
                "combined": {
                    "starting_equity": round(total_start, 4),
                    "wallet": round(total_wallet, 4),
                    "equity": round(total_equity, 4),
                    "unrealized_pnl": round(total_equity - total_wallet, 4),
                    "realized_pnl": round(e0["realized_pnl"] + b4["realized_pnl"], 4),
                    "fees_paid": round(e0["fees_paid"] + b4["fees_paid"], 4),
                    "vault_reserved": round(total_vault, 4),
                    "total_with_vault": round(total_equity + total_vault, 4),
                    "return_pct": round((total_equity + total_vault - total_start) / total_start, 6)
                    if total_start > 0
                    else 0.0,
                    "open_positions": len(e0["positions"]) + len(b4["positions"]),
                    "trade_count": e0["trade_count"] + b4["trade_count"],
                },
                "e0": e0,
                "b4": b4,
            }
        )
    return out


def get_live_data(runtime_dir: str = RUNTIME_DIR) -> dict[str, Any]:
    now_ts = time.time()
    prefixes = discover_twobook_instances(runtime_dir)
    instances = [_load_twobook_instance(runtime_dir, p, now_ts) for p in prefixes]
    twobook_out = next((x for x in instances if x["id"] == "twobook"), instances[0])

    return {
        "server_time": _now_iso(),
        "twobook": twobook_out,
        "twobook_instances": instances,
    }


def _downsample_live_points(points: list[dict[str, Any]], max_points: int) -> list[dict[str, Any]]:
    n = len(points)
    if n <= max_points or max_points < 4:
        return points
    buckets = max(2, (max_points - 2) // 2)
    step = (n - 2) / buckets
    out = [points[0]]
    for b in range(buckets):
        lo = 1 + int(b * step)
        hi = 1 + int((b + 1) * step)
        if lo >= n - 1:
            break
        hi = min(n - 1, max(lo + 1, hi))
        seg = points[lo:hi]
        min_idx = min(range(len(seg)), key=lambda i: seg[i]["total_eq"])
        max_idx = max(range(len(seg)), key=lambda i: seg[i]["total_eq"])
        if min_idx == max_idx:
            out.append(seg[min_idx])
        elif min_idx < max_idx:
            out.append(seg[min_idx])
            out.append(seg[max_idx])
        else:
            out.append(seg[max_idx])
            out.append(seg[min_idx])
    out.append(points[-1])
    return out


def _build_instance_equity_series(
    runtime_dir: str,
    inst: dict[str, Any],
    *,
    now_ms: int,
    range_key: str = "all",
    max_points: int = 500,
) -> dict[str, Any]:
    prefix = inst["id"]
    e0_info = inst.get("e0") or {}
    b4_info = inst.get("b4") or {}
    comb = inst.get("combined") or {}
    e0_start = float(e0_info.get("starting_equity") or 10_000.0)
    b4_start = float(b4_info.get("starting_equity") or 10_000.0)
    tot_start = float(comb.get("starting_equity") or (e0_start + b4_start))

    eq_file = os.path.join(runtime_dir, f"{prefix}_equity.jsonl")
    raw_rows = _read_jsonl_tail(eq_file, limit=25_000)
    source = "equity_jsonl" if raw_rows else "synthesized"

    points: list[dict[str, Any]] = []
    created_ts = _parse_iso_ts(inst.get("created_at"))
    created_ms = int(created_ts * 1000) if created_ts else None

    if raw_rows:
        for r in raw_rows:
            ms = r.get("ms")
            if ms is None:
                ts = _parse_iso_ts(r.get("t"))
                ms = int(ts * 1000) if ts else None
            if ms is None:
                continue
            e0_eq = float(r.get("e0_eq") if r.get("e0_eq") is not None else e0_start)
            b4_eq = float(r.get("b4_eq") if r.get("b4_eq") is not None else b4_start)
            e0_vlt = float(r.get("e0_vault") or 0.0)
            b4_vlt = float(r.get("b4_vault") or 0.0)
            vlt = float(r.get("vault") if r.get("vault") is not None else (e0_vlt + b4_vlt))
            eq = float(r.get("equity") if r.get("equity") is not None else (e0_eq + b4_eq))
            wal = float(r.get("wallet") if r.get("wallet") is not None else eq)
            tot_eq = float(r.get("total_eq") if r.get("total_eq") is not None else (eq + vlt))
            points.append(
                {
                    "ms": int(ms),
                    "t": r.get("t") or dt.datetime.fromtimestamp(int(ms) / 1000).astimezone().isoformat(timespec="seconds"),
                    "e0_eq": round(e0_eq + e0_vlt, 4),
                    "b4_eq": round(b4_eq + b4_vlt, 4),
                    "wallet": round(wal, 4),
                    "equity": round(eq, 4),
                    "vault": round(vlt, 4),
                    "total_eq": round(tot_eq, 4),
                    "open_pos": int(r.get("open_pos") or 0),
                }
            )
    else:
        # Synthesize curve from created_at + closed trades + current snapshot
        if created_ms is not None:
            points.append(
                {
                    "ms": created_ms,
                    "t": inst.get("created_at"),
                    "e0_eq": round(e0_start, 4),
                    "b4_eq": round(b4_start, 4),
                    "wallet": round(tot_start, 4),
                    "equity": round(tot_start, 4),
                    "vault": 0.0,
                    "total_eq": round(tot_start, 4),
                    "open_pos": 0,
                }
            )
        trades_chron = list(reversed(inst.get("trades") or []))
        cur_e0 = e0_start
        cur_b4 = b4_start
        for tr in trades_chron:
            ts = _parse_iso_ts(tr.get("time"))
            if not ts:
                continue
            pnl = float(tr.get("net_pnl") or 0.0)
            bk = str(tr.get("book") or "").upper()
            if bk == "E0":
                cur_e0 += pnl
            elif bk == "B4":
                cur_b4 += pnl
            tot_v = cur_e0 + cur_b4
            points.append(
                {
                    "ms": int(ts * 1000),
                    "t": tr.get("time"),
                    "e0_eq": round(cur_e0, 4),
                    "b4_eq": round(cur_b4, 4),
                    "wallet": round(tot_v, 4),
                    "equity": round(tot_v, 4),
                    "vault": 0.0,
                    "total_eq": round(tot_v, 4),
                    "open_pos": 0,
                }
            )

    # Anchor start at created_at if first sample is noticeably later
    if created_ms is not None and points and points[0]["ms"] - created_ms > 60_000:
        points.insert(
            0,
            {
                "ms": created_ms,
                "t": inst.get("created_at"),
                "e0_eq": round(e0_start, 4),
                "b4_eq": round(b4_start, 4),
                "wallet": round(tot_start, 4),
                "equity": round(tot_start, 4),
                "vault": 0.0,
                "total_eq": round(tot_start, 4),
                "open_pos": 0,
            },
        )

    # Append live real-time snapshot as latest point
    if inst.get("available") and comb:
        hb = inst.get("heartbeat") or {}
        live_ts = _parse_iso_ts(hb.get("time") or inst.get("updated_at"))
        live_ms = int(live_ts * 1000) if live_ts else now_ms
        if not points or live_ms > points[-1]["ms"]:
            e0_tot = float(e0_info.get("equity") or e0_start) + float(e0_info.get("vault_reserved") or 0.0)
            b4_tot = float(b4_info.get("equity") or b4_start) + float(b4_info.get("vault_reserved") or 0.0)
            points.append(
                {
                    "ms": live_ms,
                    "t": hb.get("time") or inst.get("updated_at") or _now_iso(),
                    "e0_eq": round(e0_tot, 4),
                    "b4_eq": round(b4_tot, 4),
                    "wallet": round(float(comb.get("wallet") or tot_start), 4),
                    "equity": round(float(comb.get("equity") or tot_start), 4),
                    "vault": round(float(comb.get("vault_reserved") or 0.0), 4),
                    "total_eq": round(float(comb.get("total_with_vault") or tot_start), 4),
                    "open_pos": int(comb.get("open_positions") or 0),
                }
            )

    points.sort(key=lambda x: x["ms"])

    # Compute running drawdown & return % before range slicing
    peak = None
    for p in points:
        te = p["total_eq"]
        if peak is None or te > peak:
            peak = te
        p["dd_pct"] = round(((te - peak) / peak) if peak > 0 else 0.0, 6)
        p["ret_pct"] = round(((te - tot_start) / tot_start) if tot_start > 0 else 0.0, 6)
        p["e0_ret_pct"] = round(((p["e0_eq"] - e0_start) / e0_start) if e0_start > 0 else 0.0, 6)
        p["b4_ret_pct"] = round(((p["b4_eq"] - b4_start) / b4_start) if b4_start > 0 else 0.0, 6)

    # Filter by time window
    win_map = {"24h": 86_400_000, "7d": 7 * 86_400_000, "30d": 30 * 86_400_000}
    win_ms = win_map.get(str(range_key or "all").lower())
    if win_ms and points:
        cutoff = now_ms - win_ms
        in_win = [p for p in points if p["ms"] >= cutoff]
        before = [p for p in points if p["ms"] < cutoff]
        if before and len(in_win) < len(points):
            in_win.insert(0, before[-1])
        points = in_win if in_win else points[-2:]

    total_pts = len(points)
    sampled = _downsample_live_points(points, max_points=max_points)
    return {
        "id": prefix,
        "tag": inst.get("tag") or "default",
        "exchange": inst.get("exchange") or (inst.get("heartbeat") or {}).get("exchange") or "",
        "sizing_preset": inst.get("sizing_preset") or "",
        "b4_mo_roll": bool(inst.get("b4_mo_roll", False)),
        "starting_equity": round(tot_start, 4),
        "e0_starting_equity": round(e0_start, 4),
        "b4_starting_equity": round(b4_start, 4),
        "source": source,
        "total_points": total_pts,
        "points": sampled,
    }


def get_live_equity_series(
    *,
    runtime_dir: str = RUNTIME_DIR,
    instance_id: str | None = None,
    range_key: str = "all",
    max_points: int = 500,
) -> dict[str, Any]:
    now_ts = time.time()
    now_ms = int(now_ts * 1000)
    prefixes = discover_twobook_instances(runtime_dir)
    if instance_id and instance_id != "all":
        prefixes = [p for p in prefixes if p == instance_id]
    series: list[dict[str, Any]] = []
    for p in prefixes:
        inst = _load_twobook_instance(runtime_dir, p, now_ts)
        if not inst.get("available"):
            continue
        series.append(
            _build_instance_equity_series(
                runtime_dir,
                inst,
                now_ms=now_ms,
                range_key=range_key,
                max_points=max_points,
            )
        )
    return {
        "server_time": _now_iso(),
        "range": range_key,
        "instances": series,
    }


def _enrich_h3_book(book_state: dict[str, Any], hb_book: dict[str, Any] | None, marks: dict[str, float]) -> dict[str, Any]:
    positions: list[dict[str, Any]] = []
    total_unrealized = 0.0
    for pos_key, pos in (book_state.get("positions") or {}).items():
        if not isinstance(pos, dict):
            continue
        sym = str(pos.get("symbol") or pos_key)
        side = pos.get("side", "long")
        entry = float(pos.get("entry") or 0.0)
        qty = float(pos.get("qty") or 0.0)
        mark = marks.get(sym) if marks.get(sym) is not None else pos.get("last_mark")
        if mark is not None and float(mark) > 0 and entry > 0:
            m_f = float(mark)
            unreal = (entry - m_f) * qty if side == "short" else (m_f - entry) * qty
            total_unrealized += unreal
            init_sl = pos.get("initial_sl") or pos.get("sl")
            r_mult = None
            if init_sl is not None:
                r_dist = abs(entry - float(init_sl))
                if r_dist > 0:
                    signed_move = (entry - m_f) if side == "short" else (m_f - entry)
                    r_mult = round(signed_move / r_dist, 3)
        else:
            m_f = None
            unreal = None
            r_mult = None
        positions.append(
            {
                "pos_key": pos_key,
                "symbol": sym,
                "tranche": pos.get("tranche") or "H3",
                "tag": pos.get("tag"),
                "pit_rank": pos.get("pit_rank"),
                "side": side,
                "entry": entry,
                "mark": m_f,
                "qty": qty,
                "leverage": pos.get("leverage"),
                "margin_usdt": pos.get("margin_usdt"),
                "sl": pos.get("sl"),
                "tp": pos.get("tp"),
                "opened_ms": pos.get("opened_ms"),
                "time_barrier_ms": pos.get("time_barrier_ms"),
                "entry_fee": pos.get("entry_fee"),
                "funding_pnl": round(float(pos.get("funding_pnl") or 0.0), 4),
                "unrealized_pnl": round(unreal, 4) if unreal is not None else None,
                "r_multiple": r_mult,
            }
        )

    pending_list: list[dict[str, Any]] = []
    for sym, order in (book_state.get("pending") or {}).items():
        if not isinstance(order, dict):
            continue
        pending_list.append(
            {
                "symbol": sym,
                "side": order.get("side"),
                "tag": order.get("tag"),
                "pit_rank": order.get("pit_rank"),
                "limit_px": order.get("limit_px"),
                "sl_px": order.get("sl_px"),
                "tp_px": order.get("tp_px"),
                "qty": order.get("qty"),
                "leverage": order.get("leverage"),
                "margin_usdt": order.get("margin_usdt"),
                "notional_usdt": order.get("notional_usdt"),
                "funding_z": order.get("funding_z"),
                "ret12_z": order.get("ret12_z"),
                "created_ms": order.get("created_ms"),
                "expires_ms": order.get("expires_ms"),
                "order_id": order.get("order_id") or order.get("cid"),
            }
        )

    wallet = float(book_state.get("wallet") or 0.0)
    starting = float(book_state.get("starting_equity") or 50_000.0)
    equity = (
        float(hb_book["equity"])
        if isinstance(hb_book, dict) and hb_book.get("equity") is not None
        else (wallet + total_unrealized)
    )
    sizing = book_state.get("sizing") or {}
    vault = float(sizing.get("vault_reserved") or 0.0)
    trade_count = int(book_state.get("trade_count") or 0)
    wins = int(book_state.get("wins") or 0)
    stats = dict(book_state.get("stats") or {})
    att = int(stats.get("maker_attempted") or 0)
    fil = int(stats.get("maker_filled") or 0)
    stats["fill_rate"] = round(fil / att, 4) if att > 0 else None

    return {
        "book": "H3",
        "starting_equity": starting,
        "wallet": round(wallet, 4),
        "equity": round(equity, 4),
        "unrealized_pnl": round(equity - wallet, 4),
        "realized_pnl": round(float(book_state.get("realized_pnl") or 0.0), 4),
        "funding_pnl": round(float(book_state.get("funding_pnl") or 0.0), 4),
        "fees_paid": round(float(book_state.get("fees_paid") or 0.0), 4),
        "vault_reserved": round(vault, 4),
        "total_with_vault": round(equity + vault, 4),
        "return_pct": round((equity + vault - starting) / starting, 6) if starting > 0 else 0.0,
        "peak_equity": round(float(sizing.get("peak_equity") or starting), 4),
        "slot_usdc": round(float(sizing.get("last_slot_usdc") or 0.0), 2),
        "drawdown_pct": round(float(sizing.get("last_drawdown_pct") or 0.0), 4),
        "brake_mult": float(sizing.get("last_brake_mult") or 1.0),
        "trade_count": trade_count,
        "wins": wins,
        "win_rate": round(wins / trade_count, 4) if trade_count > 0 else 0.0,
        "stats": stats,
        "positions": positions,
        "pending": pending_list,
        "last_1h_close_ms": book_state.get("last_1h_close_ms") or 0,
    }


def _load_h3_instance(runtime_dir: str, prefix: str, now_ts: float) -> dict[str, Any]:
    tag = prefix[len("h3_") :] if prefix.startswith("h3_") else "default"
    st_data, st_meta = _read_state_with_bak(os.path.join(runtime_dir, f"{prefix}_state.json"))
    hb = _parse_h3_heartbeat(runtime_dir, now_ts, STALE_HEARTBEAT_SEC, prefix=prefix)
    trades = _read_jsonl_tail(os.path.join(runtime_dir, f"{prefix}_trades.jsonl"), limit=300)

    out: dict[str, Any] = {
        "id": prefix,
        "tag": tag,
        "available": st_data is not None,
        "meta": st_meta,
        "heartbeat": {k: v for k, v in hb.items() if k != "payload"},
        "trades": trades[::-1],
    }
    if isinstance(st_data, dict):
        hb_payload = hb.get("payload") or {}
        marks = hb_payload.get("marks") if isinstance(hb_payload.get("marks"), dict) else {}
        h3_book = _enrich_h3_book(st_data.get("h3") or {}, hb_payload.get("h3"), marks)
        out.update(
            {
                "version": st_data.get("version"),
                "exchange": st_data.get("exchange"),
                "sizing_preset": st_data.get("sizing_preset"),
                "sizing_config": st_data.get("sizing_config") or {},
                "max_leverage": st_data.get("max_leverage") or 1,
                "max_slots": st_data.get("max_slots") or 5,
                "top_n": st_data.get("top_n") or 50,
                "min_24h_vol": st_data.get("min_24h_vol") or 10_000_000.0,
                "max_slot_loss_pct": st_data.get("max_slot_loss_pct"),
                "created_at": st_data.get("created_at"),
                "updated_at": st_data.get("updated_at"),
                "marks": marks,
                "last_scan": st_data.get("last_scan"),
                "h3": h3_book,
            }
        )
    return out


def get_h3_live_data(runtime_dir: str = RUNTIME_DIR) -> dict[str, Any]:
    now_ts = time.time()
    prefixes = discover_h3_instances(runtime_dir)
    instances = [_load_h3_instance(runtime_dir, p, now_ts) for p in prefixes]
    scan_cached, _ = _read_json_safe(os.path.join(runtime_dir, "h3_hourly_scan.json"))
    hourly_scan = None
    if isinstance(scan_cached, dict) and scan_cached.get("bar_close_ms"):
        hourly_scan = {
            "fetched_at": scan_cached.get("fetched_at"),
            "bar_open_ms": scan_cached.get("bar_open_ms"),
            "bar_close_ms": scan_cached.get("bar_close_ms"),
            "universe_count": scan_cached.get("universe_count", 0),
            "pit_eligible_count": scan_cached.get("pit_eligible_count", 0),
            "all_triggered_count": scan_cached.get("all_triggered_count", 0),
            "signals": scan_cached.get("signals") or [],
            "radar": (scan_cached.get("radar") or [])[:15],
        }
    elif instances:
        for inst in instances:
            if isinstance(inst.get("last_scan"), dict):
                hourly_scan = inst["last_scan"]
                break

    return {
        "server_time": _now_iso(),
        "h3_instances": instances,
        "hourly_scan": hourly_scan,
    }


def get_h3_equity_series(
    *,
    runtime_dir: str = RUNTIME_DIR,
    instance_id: str | None = None,
    range_key: str = "all",
    max_points: int = 500,
) -> dict[str, Any]:
    now_ts = time.time()
    now_ms = int(now_ts * 1000)
    prefixes = discover_h3_instances(runtime_dir)
    if instance_id and instance_id != "all":
        prefixes = [p for p in prefixes if p == instance_id]

    series: list[dict[str, Any]] = []
    win_map = {"24h": 86_400_000, "7d": 7 * 86_400_000, "30d": 30 * 86_400_000}
    win_ms = win_map.get(str(range_key or "all").lower())

    for p in prefixes:
        inst = _load_h3_instance(runtime_dir, p, now_ts)
        if not inst.get("available") or not inst.get("h3"):
            continue
        bk = inst["h3"]
        tot_start = float(bk.get("starting_equity") or 50_000.0)
        eq_file = os.path.join(runtime_dir, f"{p}_equity.jsonl")
        raw_rows = _read_jsonl_tail(eq_file, limit=25_000)
        points: list[dict[str, Any]] = []
        created_ts = _parse_iso_ts(inst.get("created_at"))
        created_ms = int(created_ts * 1000) if created_ts else None

        for r in raw_rows:
            ms = r.get("ms")
            if ms is None:
                ts = _parse_iso_ts(r.get("t"))
                ms = int(ts * 1000) if ts else None
            if ms is None:
                continue
            vlt = float(r.get("vault") or 0.0)
            eq = float(r.get("equity") if r.get("equity") is not None else tot_start)
            wal = float(r.get("wallet") if r.get("wallet") is not None else eq)
            tot_eq = float(r.get("total_eq") if r.get("total_eq") is not None else (eq + vlt))
            points.append(
                {
                    "ms": int(ms),
                    "t": r.get("t") or dt.datetime.fromtimestamp(int(ms) / 1000).astimezone().isoformat(timespec="seconds"),
                    "wallet": round(wal, 4),
                    "equity": round(eq, 4),
                    "vault": round(vlt, 4),
                    "total_eq": round(tot_eq, 4),
                    "open_pos": int(r.get("open_pos") or 0),
                }
            )

        if created_ms is not None and (not points or points[0]["ms"] - created_ms > 60_000):
            points.insert(
                0,
                {
                    "ms": created_ms,
                    "t": inst.get("created_at"),
                    "wallet": round(tot_start, 4),
                    "equity": round(tot_start, 4),
                    "vault": 0.0,
                    "total_eq": round(tot_start, 4),
                    "open_pos": 0,
                },
            )

        hb = inst.get("heartbeat") or {}
        live_ts = _parse_iso_ts(hb.get("time") or inst.get("updated_at"))
        live_ms = int(live_ts * 1000) if live_ts else now_ms
        if not points or live_ms > points[-1]["ms"]:
            points.append(
                {
                    "ms": live_ms,
                    "t": hb.get("time") or inst.get("updated_at") or _now_iso(),
                    "wallet": round(float(bk.get("wallet") or tot_start), 4),
                    "equity": round(float(bk.get("equity") or tot_start), 4),
                    "vault": round(float(bk.get("vault_reserved") or 0.0), 4),
                    "total_eq": round(float(bk.get("total_with_vault") or tot_start), 4),
                    "open_pos": len(bk.get("positions") or []),
                }
            )

        points.sort(key=lambda x: x["ms"])
        peak = None
        for pt in points:
            te = pt["total_eq"]
            if peak is None or te > peak:
                peak = te
            pt["dd_pct"] = round(((te - peak) / peak) if peak and peak > 0 else 0.0, 6)
            pt["ret_pct"] = round(((te - tot_start) / tot_start) if tot_start > 0 else 0.0, 6)

        if win_ms and points:
            cutoff = now_ms - win_ms
            in_win = [pt for pt in points if pt["ms"] >= cutoff]
            before = [pt for pt in points if pt["ms"] < cutoff]
            if before and len(in_win) < len(points):
                in_win.insert(0, before[-1])
            points = in_win if in_win else points[-2:]

        sampled = _downsample_live_points(points, max_points=max_points)
        series.append(
            {
                "id": p,
                "tag": inst.get("tag") or "default",
                "max_leverage": inst.get("max_leverage") or 1,
                "exchange": inst.get("exchange") or "",
                "sizing_preset": inst.get("sizing_preset") or "",
                "starting_equity": round(tot_start, 4),
                "total_points": len(points),
                "points": sampled,
            }
        )

    return {
        "server_time": _now_iso(),
        "range": range_key,
        "instances": series,
    }


def _extract_run_card(run_id: str, run_dir: str) -> dict[str, Any] | None:
    summary_path = os.path.join(run_dir, "summary.json")
    if not os.path.isfile(summary_path):
        return None
    try:
        st = os.stat(summary_path)
    except OSError:
        return None

    cached = _SUMMARY_CACHE.get(summary_path)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return cached[2]

    summary, err = _read_json_safe(summary_path)
    if not isinstance(summary, dict):
        return None

    cfg = summary.get("config") or {}
    rules = summary.get("rules") or cfg.get("rules") or "unknown"
    is_twobook = "combined" in summary and "e0" in summary and "b4" in summary

    if is_twobook:
        core = summary["combined"]
        stats = core.get("stats") or {}
        e0_stats = (summary.get("e0") or {}).get("stats") or {}
        b4_stats = (summary.get("b4") or {}).get("stats") or {}
        e0_pnl = summary["e0"].get("net_pnl")
        b4_pnl = summary["b4"].get("net_pnl")
    else:
        core = summary
        stats = summary.get("stats") or {}
        e0_stats = None
        b4_stats = None
        e0_pnl = None
        b4_pnl = None

    start_eq = float(core.get("starting_equity") or cfg.get("starting_equity") or 0.0)
    end_eq = float(core.get("ending_equity") or start_eq)
    net_pnl = float(core.get("net_pnl") or 0.0)
    ret_pct = (net_pnl / start_eq) if start_eq > 0 else 0.0

    card = {
        "id": run_id,
        "rules": rules,
        "kind": "twobook" if is_twobook else "single",
        "symbols": cfg.get("symbols") or [],
        "path_mode": cfg.get("path") or "",
        "use_funding": bool(cfg.get("use_funding", False)),
        "slippage": cfg.get("slippage"),
        "taker_fee": cfg.get("taker_fee"),
        "starting_equity": start_eq,
        "ending_equity": end_eq,
        "net_pnl": round(net_pnl, 2),
        "return_pct": round(ret_pct, 6),
        "fees": round(float(core.get("fees") or 0.0), 2),
        "funding": round(float(core.get("funding") or 0.0), 2),
        "trades": int(stats.get("trades") or 0),
        "wins": int(stats.get("wins") or 0),
        "losses": int(stats.get("losses") or 0),
        "win_rate": stats.get("win_rate"),
        "profit_factor": stats.get("profit_factor"),
        "profit_factor_infinite": bool(stats.get("profit_factor_infinite", False)),
        "max_drawdown": stats.get("max_drawdown"),
        "max_drawdown_pct": stats.get("max_drawdown_pct"),
        "t_stat": stats.get("t_stat"),
        "mean_hold_hours": stats.get("mean_hold_hours"),
        "e0_net_pnl": round(float(e0_pnl), 2) if e0_pnl is not None else None,
        "b4_net_pnl": round(float(b4_pnl), 2) if b4_pnl is not None else None,
        "e0_trades": e0_stats.get("trades") if isinstance(e0_stats, dict) else None,
        "b4_trades": b4_stats.get("trades") if isinstance(b4_stats, dict) else None,
        "has_subbooks": os.path.isfile(os.path.join(run_dir, "e0", "equity.json"))
        and os.path.isfile(os.path.join(run_dir, "b4", "equity.json")),
        "mtime": st.st_mtime,
        "mtime_iso": dt.datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds"),
    }
    _SUMMARY_CACHE[summary_path] = (st.st_mtime, st.st_size, card)
    return card


def list_backtests(data_dir: str = DATA_DIR) -> list[dict[str, Any]]:
    runs_dir = os.path.join(data_dir, "runs")
    if not os.path.isdir(runs_dir):
        return []
    cards: list[dict[str, Any]] = []
    for name in sorted(os.listdir(runs_dir)):
        run_dir = os.path.join(runs_dir, name)
        if not os.path.isdir(run_dir):
            continue
        card = _extract_run_card(name, run_dir)
        if card is not None:
            cards.append(card)
    cards.sort(key=lambda x: x["mtime"], reverse=True)
    return cards


def _resolve_run_dir(run_id: str, data_dir: str = DATA_DIR) -> str | None:
    if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id:
        return None
    runs_root = os.path.realpath(os.path.join(data_dir, "runs"))
    target = os.path.realpath(os.path.join(runs_root, run_id))
    try:
        if os.path.commonpath([runs_root, target]) != runs_root:
            return None
    except ValueError:
        return None
    if not os.path.isdir(target):
        return None
    return target


def downsample_equity(points: list[dict[str, Any]], max_points: int = MAX_EQUITY_POINTS) -> list[dict[str, Any]]:
    """Compute drawdown and decimate preserving local min/max extrema and endpoints."""
    if not points:
        return []
    peak = None
    enriched: list[dict[str, Any]] = []
    start_eq = float(points[0].get("equity") or points[0].get("wallet") or 0.0)
    for row in points:
        eq = float(row.get("equity") if row.get("equity") is not None else row.get("wallet") or 0.0)
        wal = float(row.get("wallet") if row.get("wallet") is not None else eq)
        if peak is None or eq > peak:
            peak = eq
        dd_abs = eq - peak
        dd_pct = (dd_abs / peak) if peak > 0 else 0.0
        ret_pct = ((eq - start_eq) / start_eq) if start_eq > 0 else 0.0
        enriched.append(
            {
                "t": row.get("time"),
                "ms": row.get("ms"),
                "equity": round(eq, 4),
                "wallet": round(wal, 4),
                "dd_pct": round(dd_pct, 6),
                "ret_pct": round(ret_pct, 6),
                "pnl": round(eq - start_eq, 2),
                "gross_notional": round(float(row.get("gross_notional") or 0.0), 2),
            }
        )

    n = len(enriched)
    if n <= max_points or max_points < 4:
        return enriched

    # Bucket min/max decimation: 2 points per bucket to preserve peaks and troughs
    buckets = max(2, (max_points - 2) // 2)
    step = (n - 2) / buckets
    out = [enriched[0]]
    for b in range(buckets):
        lo = 1 + int(b * step)
        hi = 1 + int((b + 1) * step)
        if lo >= n - 1:
            break
        hi = min(n - 1, max(lo + 1, hi))
        seg = enriched[lo:hi]
        min_idx = min(range(len(seg)), key=lambda i: seg[i]["equity"])
        max_idx = max(range(len(seg)), key=lambda i: seg[i]["equity"])
        if min_idx == max_idx:
            out.append(seg[min_idx])
        elif min_idx < max_idx:
            out.append(seg[min_idx])
            out.append(seg[max_idx])
        else:
            out.append(seg[max_idx])
            out.append(seg[min_idx])
    out.append(enriched[-1])
    return out


def get_backtest_detail(
    run_id: str,
    *,
    book: str = "combined",
    max_points: int = MAX_EQUITY_POINTS,
    include_events: bool = False,
    data_dir: str = DATA_DIR,
) -> dict[str, Any] | None:
    run_dir = _resolve_run_dir(run_id, data_dir)
    if run_dir is None:
        return None
    card = _extract_run_card(run_id, run_dir)
    if card is None:
        return None
    summary, _ = _read_json_safe(os.path.join(run_dir, "summary.json"))

    book_key = book.lower() if book else "combined"
    if book_key in ("e0", "b4") and os.path.isdir(os.path.join(run_dir, book_key)):
        target_dir = os.path.join(run_dir, book_key)
    else:
        target_dir = run_dir
        book_key = "combined"

    raw_eq, _ = _read_json_safe(os.path.join(target_dir, "equity.json"))
    raw_trades, _ = _read_json_safe(os.path.join(target_dir, "trades.json"))
    eq_series = downsample_equity(raw_eq if isinstance(raw_eq, list) else [], max_points=max_points)

    events_out: list[dict[str, Any]] = []
    if include_events:
        raw_events, _ = _read_json_safe(os.path.join(target_dir, "events.json"))
        if isinstance(raw_events, list):
            events_out = raw_events[-500:]

    return {
        "card": card,
        "book": book_key,
        "summary": summary,
        "equity_total_points": len(raw_eq) if isinstance(raw_eq, list) else 0,
        "equity": eq_series,
        "trades": raw_trades if isinstance(raw_trades, list) else [],
        "events": events_out,
    }


def _load_klines_cached(path: str) -> tuple[list[list[Any]], list[int]] | None:
    if not os.path.isfile(path):
        return None
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None

    hit = _KLINE_CACHE.get(path)
    if hit and hit[0] == mtime:
        _KLINE_CACHE.move_to_end(path)
        return hit[1], hit[2]

    raw, _ = _read_json_safe(path)
    if not isinstance(raw, list):
        return None
    opens: list[int] = []
    valid: list[list[Any]] = []
    for row in raw:
        if isinstance(row, list) and len(row) >= 6:
            try:
                t = int(row[0])
            except (TypeError, ValueError):
                continue
            opens.append(t)
            valid.append(row)
    _KLINE_CACHE[path] = (mtime, valid, opens)
    while len(_KLINE_CACHE) > MAX_KLINE_CACHE:
        _KLINE_CACHE.popitem(last=False)
    return valid, opens


def get_klines_slice(
    symbol: str,
    *,
    interval: str = "1h",
    start_ms: int | None = None,
    end_ms: int | None = None,
    pad_bars: int = 36,
    max_bars: int = 360,
    data_dir: str = DATA_DIR,
) -> dict[str, Any]:
    sym = re.sub(r"[^A-Z0-9]", "", (symbol or "").upper())
    itv = interval if interval in ("1h", "4h") else "1h"
    if not sym:
        return {"error": "Invalid symbol", "bars": []}

    klines_dir = os.path.join(data_dir, "klines")
    candidates = [f"{sym}_{itv}.json"]
    # Fallback USDT <-> USDC if exact quote pair isn't cached
    if sym.endswith("USDT"):
        candidates.append(f"{sym[:-4]}USDC_{itv}.json")
    elif sym.endswith("USDC"):
        candidates.append(f"{sym[:-4]}USDT_{itv}.json")

    loaded = None
    used_file = None
    for cand in candidates:
        p = os.path.join(klines_dir, cand)
        loaded = _load_klines_cached(p)
        if loaded is not None:
            used_file = cand
            break

    if loaded is None:
        return {"error": f"No cached klines found for {sym} ({itv})", "symbol": sym, "interval": itv, "bars": []}

    rows, opens = loaded
    n = len(rows)
    if n == 0:
        return {"symbol": sym, "interval": itv, "source": used_file, "bars": []}

    if start_ms is not None and end_ms is not None:
        lo = max(0, bisect.bisect_left(opens, start_ms) - pad_bars)
        hi = min(n, bisect.bisect_right(opens, end_ms) + pad_bars)
    else:
        hi = n
        lo = max(0, n - max_bars)

    sliced = rows[lo:hi]
    if len(sliced) > max_bars:
        stride = max(1, len(sliced) // max_bars)
        sliced = sliced[::stride]

    bars = [
        {
            "t": int(r[0]),
            "o": float(r[1]),
            "h": float(r[2]),
            "l": float(r[3]),
            "c": float(r[4]),
            "v": float(r[5]),
        }
        for r in sliced
    ]
    return {
        "symbol": sym,
        "interval": itv,
        "source": used_file,
        "count": len(bars),
        "bars": bars,
    }


def list_rules_docs(docs_dir: str = DOCS_DIR) -> list[dict[str, Any]]:
    rules_dir = os.path.join(docs_dir, "rules")
    if not os.path.isdir(rules_dir):
        return []
    out: list[dict[str, Any]] = []
    for name in sorted(os.listdir(rules_dir), reverse=True):
        if not name.endswith(".md"):
            continue
        p = os.path.join(rules_dir, name)
        if not os.path.isfile(p):
            continue
        try:
            st = os.stat(p)
        except OSError:
            continue
        out.append({"name": name, "size": st.st_size})
    return out

"""Notify Grok Bot on paper-account structural changes.

Compares positions, working algos, and new fills against the last snapshot.
Posts a webhook only when something actually changed. Never raises into the
trading loop; webhook failures are logged and retried without dropping the event.
Mark-price / unrealized PnL ticks are ignored.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from typing import Any

from bot.paths import RUNTIME_DIR, ensure_parent, resolve_config_file

ROOT = RUNTIME_DIR
WEBHOOK_PATH = resolve_config_file("webhook.json")
SNAPSHOT_PATH = os.path.join(RUNTIME_DIR, "notify_snapshot.json")
ALERTS_PATH = os.path.join(RUNTIME_DIR, "notify_alerts.jsonl")
RETRY_SEC = 60
WEBHOOK_TIMEOUT = 8


def log(msg: str) -> None:
    # Reuse daemon.log when imported from the trading process.
    line = f"{dt.datetime.now().isoformat(timespec='seconds')} notify {msg}"
    log_path = os.path.join(ROOT, "daemon.log")
    try:
        ensure_parent(log_path)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def fmt_bj(ts: dt.datetime | None = None) -> str:
    if ts is None:
        ts = dt.datetime.now(dt.timezone.utc)
    elif ts.tzinfo is None:
        ts = ts.replace(tzinfo=dt.timezone.utc)
    bj = ts.astimezone(dt.timezone(dt.timedelta(hours=8)))
    return bj.strftime("%Y-%m-%d %H:%M:%S")


def _load_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as ex:
        log(f"read {os.path.basename(path)} failed: {type(ex).__name__}")
        return default


def _atomic_write(path: str, data) -> None:
    ensure_parent(path)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def load_webhook() -> tuple[str, str]:
    cfg = _load_json(WEBHOOK_PATH, {}) or {}
    if not isinstance(cfg, dict):
        return "", ""
    return (cfg.get("url") or "").strip(), (cfg.get("key") or "").strip()


def norm_pos(p: dict) -> dict | None:
    try:
        amt = float(p.get("positionAmt") or 0)
    except (TypeError, ValueError):
        return None
    if amt == 0:
        return None
    try:
        entry = float(p.get("entryPrice") or 0)
    except (TypeError, ValueError):
        entry = 0.0
    return {
        "symbol": p.get("symbol"),
        "amt": f"{amt:.8f}".rstrip("0").rstrip("."),
        "entry": f"{entry:.8f}".rstrip("0").rstrip("."),
        "side": "short" if amt < 0 else "long",
    }


def norm_algo(o: dict) -> dict | None:
    if not isinstance(o, dict):
        return None
    algo_id = o.get("algoId")
    if algo_id is None:
        return None
    red = o.get("reduceOnly")
    if isinstance(red, str):
        red = red.lower() == "true"
    return {
        "algoId": str(algo_id),
        "symbol": o.get("symbol"),
        "side": o.get("side"),
        "orderType": o.get("orderType") or o.get("type"),
        "triggerPrice": str(o.get("triggerPrice") or o.get("stopPrice") or ""),
        "quantity": str(o.get("quantity") or o.get("origQty") or ""),
        "reduceOnly": bool(red),
        "clientAlgoId": o.get("clientAlgoId") or "",
    }


def snapshot_from_state(s: dict) -> dict:
    positions = {}
    for p in s.get("positions") or []:
        n = norm_pos(p)
        if n and n.get("symbol"):
            positions[n["symbol"]] = n
    algos = []
    for o in s.get("algo_open") or []:
        n = norm_algo(o)
        if n:
            algos.append(n)
    algos.sort(key=lambda x: (x["symbol"] or "", x["algoId"]))
    return {
        "time_beijing": fmt_bj(),
        "positions": positions,
        "algos": algos,
        "trade_ids": list(s.get("_trade_ids") or []),
    }


# Exchange algoStatus values that mean the conditional actually fired.
FINISHED_STATUSES = {"FINISHED", "TRIGGERED"}
CANCELLED_STATUSES = {"CANCELED", "CANCELLED"}


def _status_of(hist: dict | None) -> str:
    if not isinstance(hist, dict):
        return ""
    return str(hist.get("algoStatus") or "").strip().upper()


def algo_leave_kind(hist: dict | None) -> str:
    """Classify an algo that left the open list. Never default to cancelled."""
    status = _status_of(hist)
    if status in FINISHED_STATUSES:
        return "algo_finished"
    if status in CANCELLED_STATUSES:
        return "algo_cancelled"
    if status == "EXPIRED":
        return "algo_expired"
    return "algo_removed"


def _leave_event(role: str, before: dict, hist: dict | None) -> dict:
    ev = {"kind": algo_leave_kind(hist), "role": role, "before": before}
    status = _status_of(hist)
    ev["algoStatus"] = status or "UNKNOWN"
    if isinstance(hist, dict):
        for k in ("actualOrderId", "actualPrice", "actualQty", "actualType", "triggerTime"):
            if hist.get(k) not in (None, ""):
                ev[k] = hist.get(k)
    return ev


def disappeared_algos(prev: dict, cur: dict) -> list[dict]:
    cur_keys = {(x["algoId"], x["symbol"]) for x in (cur or {}).get("algos") or []}
    out = []
    for x in (prev or {}).get("algos") or []:
        if (x["algoId"], x["symbol"]) not in cur_keys:
            out.append(x)
    return out


def diff_snapshots(prev: dict, cur: dict, algo_history: dict | None = None) -> list[dict]:
    events: list[dict] = []
    history = {str(k): v for k, v in (algo_history or {}).items()}
    prev_pos = dict((prev or {}).get("positions") or {})
    cur_pos = dict((cur or {}).get("positions") or {})
    for sym in sorted(set(prev_pos) | set(cur_pos)):
        a, b = prev_pos.get(sym), cur_pos.get(sym)
        if a == b:
            continue
        if a and not b:
            events.append({"kind": "position_closed", "symbol": sym, "before": a})
        elif b and not a:
            events.append({"kind": "position_opened", "symbol": sym, "after": b})
        else:
            events.append({"kind": "position_changed", "symbol": sym, "before": a, "after": b})

    prev_algos = {(x["algoId"], x["symbol"]): x for x in (prev or {}).get("algos") or []}
    cur_algos = {(x["algoId"], x["symbol"]): x for x in (cur or {}).get("algos") or []}
    for key in sorted(set(prev_algos) | set(cur_algos), key=lambda k: (k[1], k[0])):
        a, b = prev_algos.get(key), cur_algos.get(key)
        if a == b:
            continue
        role = "protect" if (b or a).get("reduceOnly") else "entry"
        if a and not b:
            events.append(_leave_event(role, a, history.get(str(a["algoId"]))))
        elif b and not a:
            events.append({"kind": "algo_placed", "role": role, "after": b})
        else:
            events.append({"kind": "algo_changed", "role": role, "before": a, "after": b})

    prev_ids = set((prev or {}).get("trade_ids") or [])
    for t in (cur or {}).get("_new_trades") or []:
        tid = str(t.get("id") or t.get("tradeId") or "")
        if tid and tid not in prev_ids:
            events.append({
                "kind": "fill",
                "symbol": t.get("symbol"),
                "id": tid,
                "side": t.get("side"),
                "price": t.get("price"),
                "qty": t.get("qty"),
                "realizedPnl": t.get("realizedPnl"),
                "commission": t.get("commission"),
                "commissionAsset": t.get("commissionAsset"),
                "time": t.get("time"),
            })
    return events


def event_fingerprint(events: list[dict]) -> str:
    blob = json.dumps(events, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def fetch_algo_statuses(algos: list[dict]) -> dict[str, dict]:
    """Read-only lookup of algos that left the open list. Never places or cancels."""
    from bot import engine as e  # local import so unit tests need no exchange module
    out: dict[str, dict] = {}
    for a in algos:
        aid = (a or {}).get("algoId")
        if aid is None or aid == "":
            continue
        params = {"algoId": aid}
        sym = (a or {}).get("symbol")
        if sym:
            params["symbol"] = sym
        try:
            raw = e._req("/fapi/v1/algoOrder", params)
        except Exception as ex:
            log(f"algo status {aid} failed: {type(ex).__name__}")
            continue
        if isinstance(raw, dict) and raw.get("algoStatus") and "ERR" not in raw:
            out[str(aid)] = raw
        else:
            err = "bad"
            if isinstance(raw, dict) and raw.get("ERR") is not None:
                err = f"ERR {raw.get('ERR')}"
            log(f"algo status {aid} skipped: {err}")
    return out


# GRO-7: userTrades costs weight 5 per symbol. Fills always change positions or
# the open algo list, so only read trades when the book changed, a previous read
# was incomplete, or as a periodic safety sweep.
TRADE_SWEEP_SEC = 600
FETCH_STATUS = {"complete": True}


def _book_key(snap: dict | None):
    snap = snap or {}
    return json.dumps({"p": snap.get("positions") or {}, "a": snap.get("algos") or []}, sort_keys=True, default=str)


def need_trade_fetch(prev: dict | None, cur: dict, now_ts: float | None = None) -> bool:
    if prev is None:
        return True
    now_ts = time.time() if now_ts is None else now_ts
    if _book_key(prev) != _book_key(cur):
        return True
    if prev.get("_pending_fp"):
        return True
    try:
        last = float(prev.get("trades_checked_at") or 0)
    except (TypeError, ValueError):
        last = 0.0
    return (now_ts - last) >= TRADE_SWEEP_SEC


def fetch_new_trades(prev: dict) -> tuple[list[dict], list[str]]:
    from bot import engine as e
    from bot import rules as R
    prev_ids = [str(x) for x in (prev or {}).get("trade_ids") or []]
    known = set(prev_ids)
    # Look back a bit more than one cycle so a brief outage does not miss fills.
    lookback_ms = int(time.time() * 1000) - 6 * 60 * 60 * 1000
    collected: list[dict] = []
    for sym in R.SYMBOLS:
        raw = e._req("/fapi/v1/userTrades", {"symbol": sym, "startTime": lookback_ms, "limit": 100})
        if not isinstance(raw, list):
            FETCH_STATUS["complete"] = False
            log(f"userTrades {sym} skipped: {type(raw).__name__}")
            continue
        for t in raw:
            if not isinstance(t, dict):
                continue
            tid = str(t.get("id") or "")
            if not tid:
                continue
            collected.append(t)
    collected.sort(key=lambda t: (int(t.get("time") or 0), str(t.get("id") or "")))
    # Keep a rolling window of ids so the snapshot does not grow forever.
    all_ids = []
    seen = set()
    for t in collected:
        tid = str(t.get("id") or "")
        if tid and tid not in seen:
            seen.add(tid)
            all_ids.append(tid)
    new_trades = [t for t in collected if str(t.get("id") or "") not in known]
    # If we have no previous ids (first run), treat nothing as new.
    if not known:
        new_trades = []
    # Preserve older ids not in this lookback so a later overlap still dedups.
    merged_ids = []
    merged_seen = set()
    for tid in list(prev_ids) + all_ids:
        if tid not in merged_seen:
            merged_seen.add(tid)
            merged_ids.append(tid)
    merged_ids = merged_ids[-500:]
    return new_trades, merged_ids


def post_webhook(events: list[dict], snapshot: dict) -> bool:
    url, key = load_webhook()
    if not url or not key:
        log("webhook not configured; events queued in notify_alerts.jsonl only")
        return False
    body = json.dumps(
        {
            "source": "paper-watch-local",
            "time_beijing": fmt_bj(),
            "events": events,
            "positions": snapshot.get("positions") or {},
            "algos": snapshot.get("algos") or [],
        },
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
            "X-Automation-Key": key,
            "User-Agent": "paper-watch-local-notify/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=WEBHOOK_TIMEOUT) as resp:
            code = resp.getcode()
            log(f"webhook HTTP {code} for {len(events)} event(s)")
            return 200 <= code < 300
    except Exception as ex:
        # Do not include request headers or URL (they can hold the key).
        log(f"webhook post failed: {type(ex).__name__}")
        return False


def append_alerts(events: list[dict], webhook_ok: bool) -> None:
    rec = {
        "time_beijing": fmt_bj(),
        "events": events,
        "webhook_ok": webhook_ok,
    }
    try:
        ensure_parent(ALERTS_PATH)
        with open(ALERTS_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except OSError as ex:
        log(f"alerts write failed: {type(ex).__name__}")


def after_cycle(state: dict) -> None:
    """Called by daemon after a successful state refresh. Never raises."""
    try:
        _after_cycle_inner(state)
    except Exception as ex:
        log(f"after_cycle failed: {type(ex).__name__}: {ex!r}"[:240])


def _after_cycle_inner(state: dict) -> None:
    prev = _load_json(SNAPSHOT_PATH, None)
    cur = snapshot_from_state(state or {})
    if need_trade_fetch(prev, cur):
        FETCH_STATUS["complete"] = True
        try:
            new_trades, trade_ids = fetch_new_trades(prev or {})
        except Exception as ex:
            log(f"fetch trades failed: {type(ex).__name__}")
            FETCH_STATUS["complete"] = False
            new_trades, trade_ids = [], list((prev or {}).get("trade_ids") or [])
        # Incomplete read -> 0 forces another read next cycle.
        cur["trades_checked_at"] = time.time() if FETCH_STATUS["complete"] else 0
    else:
        new_trades, trade_ids = [], list((prev or {}).get("trade_ids") or [])
        cur["trades_checked_at"] = (prev or {}).get("trades_checked_at") or 0
    cur["trade_ids"] = trade_ids
    cur["_new_trades"] = new_trades

    if prev is None:
        # Baseline only: do not treat the current book as a burst of new events.
        save = {k: v for k, v in cur.items() if not k.startswith("_")}
        _atomic_write(SNAPSHOT_PATH, save)
        log("baseline snapshot saved; no webhook")
        return

    # Only hit the history endpoint for algos that vanished from the open list.
    gone = disappeared_algos(prev, cur)
    hist: dict[str, dict] = {}
    if gone:
        try:
            hist = fetch_algo_statuses(gone)
        except Exception as ex:
            log(f"fetch algo status failed: {type(ex).__name__}")
            hist = {}
    events = diff_snapshots(prev, cur, hist)
    if not events:
        save = {k: v for k, v in cur.items() if not k.startswith("_")}
        _atomic_write(SNAPSHOT_PATH, save)
        return

    fp = event_fingerprint(events)
    last_fp = (prev or {}).get("_pending_fp")
    last_try = float((prev or {}).get("_pending_try") or 0)
    if last_fp == fp and (time.time() - last_try) < RETRY_SEC:
        return

    webhook_ok = post_webhook(events, cur)
    append_alerts(events, webhook_ok)
    if webhook_ok:
        save = {k: v for k, v in cur.items() if not k.startswith("_")}
        _atomic_write(SNAPSHOT_PATH, save)
        log(f"notified {len(events)} event(s)")
    else:
        # Keep the previous snapshot so the same events retry.
        pending = dict(prev)
        pending["_pending_fp"] = fp
        pending["_pending_try"] = time.time()
        _atomic_write(SNAPSHOT_PATH, pending)
        log(f"queued {len(events)} event(s) for retry")


def status() -> dict:
    url, key = load_webhook()
    snap = _load_json(SNAPSHOT_PATH, None)
    return {
        "webhook_configured": bool(url and key),
        "snapshot": None if snap is None else {
            "time_beijing": (snap or {}).get("time_beijing"),
            "positions": (snap or {}).get("positions") or {},
            "algo_count": len((snap or {}).get("algos") or []),
        },
    }


if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "status":
        print(json.dumps(status(), indent=2, ensure_ascii=False))
    else:
        print("usage: python3 notify.py status", file=sys.stderr)
        sys.exit(2)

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
MAX_PENDING_EXTRA = 50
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
    url = (cfg.get("url") or "").strip()
    key = (cfg.get("key") or "").strip()
    if url.upper().startswith("PASTE_") or key.upper().startswith("PASTE_"):
        return "", ""
    return url, key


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
        "updated": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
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


def post_webhook(events: list[dict], snapshot: dict, *, webhook: tuple[str, str] | None = None) -> bool:
    url, key = load_webhook() if webhook is None else webhook
    if not url or not key:
        log("webhook not configured; events queued in notify_alerts.jsonl only")
        return False
    payload: dict[str, Any] = {
        "source": snapshot.get("source") or "paper-watch-local",
        "time_beijing": fmt_bj(),
        "events": events,
    }
    if snapshot.get("mode") == "twobook":
        payload["instance"] = snapshot.get("instance") or "twobook"
        payload["exchange"] = snapshot.get("exchange") or ""
        payload["books"] = snapshot.get("books") or {}
    else:
        payload["positions"] = snapshot.get("positions") or {}
        payload["algos"] = snapshot.get("algos") or []
    body = json.dumps(
        payload,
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


def append_alerts(
    events: list[dict],
    webhook_ok: bool | None,
    *,
    alerts_path: str | None = None,
    instance: str = "default",
) -> bool:
    target = alerts_path or ALERTS_PATH
    rec = {
        "time_beijing": fmt_bj(),
        "updated": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "instance": instance,
        "status": "local_only" if webhook_ok is None else ("sent" if webhook_ok else "pending"),
        "events": events,
        "webhook_ok": webhook_ok,
    }
    try:
        ensure_parent(target)
        with open(target, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        return True
    except OSError as ex:
        log(f"alerts write failed: {type(ex).__name__}")
        return False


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


def _fmt_num(val: Any, decimals: int = 8) -> str:
    try:
        f = float(val or 0.0)
    except (TypeError, ValueError):
        return "0"
    if abs(f) < 1e-12:
        return "0"
    return f"{f:.{decimals}f}".rstrip("0").rstrip(".")


def twobook_snapshot_from_state(state: dict, *, instance_id: str = "twobook") -> dict:
    """Build a mark-price-insensitive structural snapshot of E0 + B4 state."""
    st = state or {}
    books: dict[str, dict[str, Any]] = {}
    for bk in ("e0", "b4"):
        bs = st.get(bk) or {}
        positions: dict[str, dict[str, Any]] = {}
        for pos_key, pos in sorted((bs.get("positions") or {}).items()):
            if not isinstance(pos, dict):
                continue
            qty = _fmt_num(pos.get("qty"))
            if qty == "0":
                continue
            positions[str(pos_key)] = {
                "symbol": str(pos.get("symbol") or pos_key),
                "tranche": str(pos.get("tranche") or bk.upper()),
                "side": str(pos.get("side") or ""),
                "qty": qty,
                "entry": _fmt_num(pos.get("entry")),
                "sl": _fmt_num(pos.get("sl")),
                "trail_stage": str(pos.get("trail_stage") or "initial"),
            }
        pending: dict[str, dict[str, Any]] = {}
        for sym, sides in sorted((bs.get("pending") or {}).items()):
            if not isinstance(sides, dict):
                continue
            for side, ord_d in sorted(sides.items()):
                if not isinstance(ord_d, dict):
                    continue
                pending[f"{sym}:{side}"] = {
                    "symbol": str(sym),
                    "side": str(side),
                    "trigger": _fmt_num(ord_d.get("trigger") or ord_d.get("trigger_px")),
                    "sl": _fmt_num(ord_d.get("sl") or ord_d.get("initial_sl")),
                    "qty": _fmt_num(ord_d.get("qty")),
                }
        sz = bs.get("sizing") or {}
        needs_review = sorted(
            str(k)
            for k, rstop in (bs.get("retired_stops") or {}).items()
            if isinstance(rstop, dict) and rstop.get("needs_review")
        )
        books[bk] = {
            "positions": positions,
            "pending": pending,
            "sizing": {
                "skim_count": int(sz.get("skim_count") or 0),
                "vault_reserved": _fmt_num(sz.get("vault_reserved"), 4),
                "brake_mult": _fmt_num(sz.get("last_brake_mult", 1.0), 4),
            },
            "needs_review": needs_review,
        }
    return {
        "source": "agy-twobook",
        "mode": "twobook",
        "instance": instance_id,
        "exchange": str(st.get("exchange") or ""),
        "time_beijing": fmt_bj(),
        "updated": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "books": books,
    }


def _extra_by_fingerprint(events: list[dict]) -> dict[str, dict]:
    return {event_fingerprint([ev]): ev for ev in events if isinstance(ev, dict)}


def diff_twobook_snapshots(
    prev: dict | None,
    cur: dict,
    extra_events: list[dict] | None = None,
) -> list[dict]:
    events: list[dict] = []
    prev_books = (prev or {}).get("books") or {}
    cur_books = (cur or {}).get("books") or {}

    if prev is not None and prev_books:
        for bk in ("e0", "b4"):
            pb = prev_books.get(bk) or {}
            cb = cur_books.get(bk) or {}
            book_label = bk.upper()

            p_pos = pb.get("positions") or {}
            c_pos = cb.get("positions") or {}
            for pk in sorted(set(p_pos) | set(c_pos)):
                a, b = p_pos.get(pk), c_pos.get(pk)
                if a == b:
                    continue
                if b and not a:
                    events.append({"kind": "position_opened", "book": book_label, "pos_key": pk, "after": b})
                elif a and not b:
                    events.append({"kind": "position_closed", "book": book_label, "pos_key": pk, "before": a})
                else:
                    same_lot = (
                        a.get("qty") == b.get("qty")
                        and a.get("entry") == b.get("entry")
                        and a.get("side") == b.get("side")
                    )
                    if same_lot and a.get("sl") != b.get("sl"):
                        events.append({"kind": "sl_updated", "book": book_label, "pos_key": pk, "before": a, "after": b})
                    else:
                        events.append({"kind": "position_changed", "book": book_label, "pos_key": pk, "before": a, "after": b})

            p_pend = pb.get("pending") or {}
            c_pend = cb.get("pending") or {}
            for k in sorted(set(p_pend) | set(c_pend)):
                a, b = p_pend.get(k), c_pend.get(k)
                if a == b:
                    continue
                if b and not a:
                    events.append({"kind": "pending_placed", "book": book_label, "key": k, "after": b})
                elif a and not b:
                    events.append({"kind": "pending_removed", "book": book_label, "key": k, "before": a})
                else:
                    events.append({"kind": "pending_changed", "book": book_label, "key": k, "before": a, "after": b})

            p_sz = pb.get("sizing") or {}
            c_sz = cb.get("sizing") or {}
            if int(c_sz.get("skim_count") or 0) > int(p_sz.get("skim_count") or 0):
                events.append({
                    "kind": "profit_skim",
                    "book": book_label,
                    "skim_count": c_sz.get("skim_count"),
                    "vault_reserved": c_sz.get("vault_reserved"),
                })
            if p_sz.get("brake_mult") != c_sz.get("brake_mult"):
                events.append({
                    "kind": "drawdown_brake_changed",
                    "book": book_label,
                    "before": p_sz.get("brake_mult"),
                    "after": c_sz.get("brake_mult"),
                })

            p_rev = set(pb.get("needs_review") or [])
            c_rev = set(cb.get("needs_review") or [])
            for rk in sorted(c_rev - p_rev):
                events.append({"kind": "retired_stop_needs_review", "book": book_label, "stop_key": rk})

    events.extend(_extra_by_fingerprint(extra_events or []).values())
    return events


def after_twobook_tick(
    state: dict,
    *,
    instance_id: str = "twobook",
    runtime_dir: str | None = None,
    extra_events: list[dict] | None = None,
) -> None:
    """Called by TwoBookDaemon after each tick. Never raises."""
    try:
        _after_twobook_tick_inner(
            state,
            instance_id=instance_id,
            runtime_dir=runtime_dir or ROOT,
            extra_events=extra_events,
        )
    except Exception as ex:
        log(f"after_twobook_tick failed: {type(ex).__name__}: {ex!r}"[:240])


def _after_twobook_tick_inner(
    state: dict,
    *,
    instance_id: str,
    runtime_dir: str,
    extra_events: list[dict] | None,
) -> None:
    snap_name = "notify_snapshot.json" if instance_id == "twobook" else f"notify_{instance_id}_snapshot.json"
    snap_path = os.path.join(runtime_dir, snap_name)
    alerts_path = os.path.join(runtime_dir, "notify_alerts.jsonl")

    prev = _load_json(snap_path, None)
    cur = twobook_snapshot_from_state(state or {}, instance_id=instance_id)
    previous = prev or {}
    # Reconciliation reports each active mismatch every tick. Discrete events
    # such as a second OCO fill can legitimately recur with identical details.
    incoming = _extra_by_fingerprint(extra_events or [])
    active = sorted(fp for fp, ev in incoming.items() if ev.get("kind") == "reconcile_mismatch")
    previously_active = set(previous.get("_active_mismatches") or [])
    extras = _extra_by_fingerprint(previous.get("_pending_extra") or [])
    extras.update((fp, ev) for fp, ev in incoming.items() if fp not in previously_active)
    structural = diff_twobook_snapshots(prev, cur)
    events = structural + list(extras.values())
    if active:
        cur["_active_mismatches"] = active
    if not events:
        _atomic_write(snap_path, cur)
        return

    webhook = load_webhook()
    if not all(webhook):
        if append_alerts(events, None, alerts_path=alerts_path, instance=instance_id):
            _atomic_write(snap_path, cur)
        return

    # Only failed deliveries retain the old structural baseline. Limit the
    # persisted extras, including old snapshots written before this bound.
    retained = list(extras.values())[-MAX_PENDING_EXTRA:]
    pending = dict(prev or cur)
    pending.pop("_active_mismatches", None)
    if active:
        pending["_active_mismatches"] = active
    pending["_pending_extra"] = retained
    fp = event_fingerprint(events)
    last_try = float(previous.get("_pending_try") or 0)
    if previous.get("_pending_fp") == fp and (time.time() - last_try) < RETRY_SEC:
        if pending != prev:
            _atomic_write(snap_path, pending)
        return

    webhook_ok = post_webhook(events, cur, webhook=webhook)
    append_alerts(events, webhook_ok, alerts_path=alerts_path, instance=instance_id)
    if webhook_ok:
        _atomic_write(snap_path, cur)
        log(f"twobook ({instance_id}) notified {len(events)} event(s)")
    else:
        pending["_pending_fp"] = event_fingerprint(structural + retained)
        pending["_pending_try"] = time.time()
        _atomic_write(snap_path, pending)
        log(f"twobook ({instance_id}) queued {len(events)} event(s) for retry")


def status() -> dict:
    url, key = load_webhook()
    snap = _load_json(SNAPSHOT_PATH, None)
    if isinstance(snap, dict) and snap.get("mode") == "twobook":
        books = snap.get("books") or {}
        pos_cnt = sum(len((b.get("positions") or {})) for b in books.values() if isinstance(b, dict))
        pend_cnt = sum(len((b.get("pending") or {})) for b in books.values() if isinstance(b, dict))
        snap_out = {
            "mode": "twobook",
            "instance": snap.get("instance") or "twobook",
            "time_beijing": snap.get("time_beijing"),
            "updated": snap.get("updated"),
            "open_positions": pos_cnt,
            "pending_orders": pend_cnt,
            "books": books,
        }
    elif isinstance(snap, dict):
        snap_out = {
            "time_beijing": snap.get("time_beijing"),
            "updated": snap.get("updated"),
            "positions": snap.get("positions") or {},
            "algo_count": len(snap.get("algos") or []),
        }
    else:
        snap_out = None
    return {
        "webhook_configured": bool(url and key),
        "snapshot": snap_out,
    }


if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "status":
        print(json.dumps(status(), indent=2, ensure_ascii=False))
    else:
        print("usage: python3 notify.py status", file=sys.stderr)
        sys.exit(2)

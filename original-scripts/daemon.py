"""Paper strategy daemon — RULES_v2026-11-09.2
Places/cancels entry algos from plans; protects positions with SL/TP.
BTCUSDC/ETHUSDC testnet only. Never touches other symbols.
"""
from __future__ import annotations
import datetime as dt
import json
import os
import sys
import time
import traceback

sys.path.insert(0, "/workspace/paper")
import engine as e
import rules as R
import planner

STATE = "/workspace/paper/state.json"
LOG = "/workspace/paper/daemon.log"
PID_FILE = "/workspace/paper/daemon.pid"
HEARTBEAT = "/workspace/paper/heartbeat"
HEARTBEAT_LOCAL = "/tmp/paper-daemon-heartbeat"
CLIENT_PREFIX = "paper2_"


class ExchangeFetchError(RuntimeError):
    """Live exchange read failed; skip mutations this cycle."""


def beat(stage: str):
    line = f"{dt.datetime.now().isoformat(timespec='seconds')} pid={os.getpid()} {stage}\n"
    for path in (HEARTBEAT, HEARTBEAT_LOCAL):
        try:
            with open(path, "w") as f:
                f.write(line)
        except OSError:
            pass


def log(m: str):
    line = f"{dt.datetime.now().isoformat(timespec='seconds')} {m}"
    with open(LOG, "a") as f:
        f.write(line + "\n")


def load():
    return json.load(open(STATE))


def save(s):
    json.dump(s, open(STATE, "w"), indent=1, ensure_ascii=False)


def now():
    return dt.datetime.now().astimezone()


def parse_iso(s: str):
    try:
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=now().tzinfo)
        return d
    except Exception:
        return None


def strategy_positions():
    out = []
    for p in e.positions() or []:
        if p.get("symbol") in R.SYMBOLS and abs(float(p.get("positionAmt") or 0)) != 0:
            out.append(p)
    return out


def pos(sym):
    for p in strategy_positions():
        if p["symbol"] == sym:
            return p
    return None


def algo_open_sym(sym):
    ao = e.algo_open(sym)
    if isinstance(ao, dict) and ao.get("ERR"):
        raise ExchangeFetchError(f"algo_open ERR {sym} {ao}")
    if ao is None:
        return []
    if not isinstance(ao, list):
        raise ExchangeFetchError(f"algo_open bad {sym} {ao!r}"[:300])
    return ao


def cancel_algo(algo_id):
    return e._req("/fapi/v1/algoOrder", {"algoid": algo_id}, method="DELETE")


def client_id(plan_id: str) -> str:
    # Binance clientAlgoId max 36 chars typically
    raw = CLIENT_PREFIX + plan_id
    return raw[:36]


def ensure_margin(sym, leverage):
    try:
        e.set_margin_isolated(sym)
    except Exception as ex:
        log(f"marginType {sym} {ex!r}")
    r = e.set_leverage(sym, int(leverage))
    if isinstance(r, dict) and r.get("ERR"):
        log(f"leverage ERR {sym} {r}")
    return r


def place_entry(sym, side, plan):
    """STOP_MARKET algo entry. side long->BUY, short->SELL."""
    order_side = "BUY" if side == "long" else "SELL"
    ensure_margin(sym, plan.get("leverage") or 1)
    cid = client_id(plan["plan_id"])
    # idempotency: skip if matching open algo exists
    for o in algo_open_sym(sym):
        if o.get("clientAlgoId") == cid and not o.get("reduceOnly"):
            return {"skipped": "exists", "algoId": o.get("algoId")}
        # also match by side+trigger+qty roughly
        if (
            not o.get("reduceOnly")
            and o.get("side") == order_side
            and o.get("orderType") == "STOP_MARKET"
            and abs(float(o.get("triggerPrice") or 0) - float(plan["trigger"])) < R.TICK[sym] * 0.6
        ):
            return {"skipped": "similar", "algoId": o.get("algoId")}
    r = e._req(
        "/fapi/v1/algoOrder",
        {
            "algotype": "CONDITIONAL",
            "symbol": sym,
            "side": order_side,
            "type": "STOP_MARKET",
            "triggerprice": R.fmt_price(plan["trigger"], sym),
            "quantity": R.fmt_qty(plan["qty"], sym),
            "workingType": "MARK_PRICE",
            "timeInForce": "GTC",
            "clientalgoId": cid,
        },
        method="POST",
    )
    return r


def sync_entries(s, plans):
    """Place pending plan entries; cancel expired / orphans on strategy symbols."""
    live_ids = set()
    for sym, plan in (plans or {}).items():
        if sym not in R.SYMBOLS:
            continue
        if pos(sym):
            continue  # in market — entries managed elsewhere
        for side in ("long", "short"):
            sub = plan.get(side)
            if not sub or sub.get("status") not in (None, "pending", "armed"):
                continue
            exp = parse_iso(sub.get("expires") or "")
            if exp and now() > exp:
                log(f"expire skip {sym} {side}")
                continue
            # chase guard
            try:
                m = float(e._req("/fapi/v1/premiumIndex", {"symbol": sym}, signed=False)["markPrice"])
            except Exception:
                m = float(e.price(sym))
            trig = float(sub["trigger"])
            if side == "short" and m <= trig:
                log(f"no-chase short {sym} mark={m} trig={trig}")
                continue
            if side == "long" and m >= trig:
                log(f"no-chase long {sym} mark={m} trig={trig}")
                continue
            r = place_entry(sym, side, sub)
            log(f"entry {sym} {side} trig={trig} qty={sub['qty']} lev={sub.get('leverage')} risk={sub.get('risk_usd')} {json.dumps(r)[:180]}")
            if isinstance(r, dict) and r.get("algoId"):
                live_ids.add(int(r["algoId"]))
                sub["status"] = "armed"
                sub["algoId"] = r["algoId"]
            elif isinstance(r, dict) and r.get("skipped"):
                if r.get("algoId"):
                    live_ids.add(int(r["algoId"]))
                sub["status"] = "armed"

    # cancel orphan non-reduce entries on strategy symbols not matching current plans
    wanted = set()
    for sym, plan in (plans or {}).items():
        for side in ("long", "short"):
            sub = plan.get(side) or {}
            if sub.get("plan_id"):
                wanted.add(client_id(sub["plan_id"]))
            if sub.get("algoId"):
                wanted.add(str(sub["algoId"]))
    for sym in R.SYMBOLS:
        if pos(sym):
            continue
        for o in algo_open_sym(sym):
            if o.get("reduceOnly"):
                continue
            cid = o.get("clientAlgoId") or ""
            aid = str(o.get("algoId"))
            # Only manage our own clientAlgoId prefix — never cancel foreign/unknown entries.
            if not cid.startswith(CLIENT_PREFIX):
                continue
            keep = cid in wanted or aid in wanted
            for side in ("long", "short"):
                sub = (plans.get(sym) or {}).get(side) or {}
                if sub and abs(float(o.get("triggerPrice") or 0) - float(sub.get("trigger") or -1)) < R.TICK[sym] * 0.6:
                    if (side == "long" and o.get("side") == "BUY") or (side == "short" and o.get("side") == "SELL"):
                        keep = True
            if not keep:
                r = cancel_algo(o["algoId"])
                log(f"orphan entry cancel {sym} {o['algoId']} {json.dumps(r)[:100]}")


def protect_position(sym, plan):
    p = pos(sym)
    if not p:
        return
    amt = abs(float(p["positionAmt"]))
    long = float(p["positionAmt"]) > 0
    key = "long" if long else "short"
    close = "SELL" if long else "BUY"
    sub = (plan or {}).get(key) or {}
    # if no plan sub, still try to ensure a protective SL using state active or skip
    sl = sub.get("sl")
    tp = sub.get("tp")
    live = algo_open_sym(sym) or []
    # cancel opposite non-reduce entries
    for o in live:
        if not o.get("reduceOnly") and o["side"] != ("BUY" if long else "SELL"):
            # opposite entry
            if o.get("orderType") == "STOP_MARKET":
                cancel_algo(o["algoId"])
                log(f"OCO cancel opposite {sym} {o['algoId']}")
    kinds = {o.get("orderType") for o in live if o.get("reduceOnly")}
    mark = float(e._req("/fapi/v1/premiumIndex", {"symbol": sym}, signed=False)["markPrice"])
    if "STOP_MARKET" not in kinds and sl is not None:
        # immediate?
        immediate = (long and mark <= float(sl)) or ((not long) and mark >= float(sl))
        if immediate:
            r = e.market(sym, close, round(amt, 3), reduce=True)
            log(f"SL immediate flatten {sym} {amt} @{mark} {json.dumps(r)[:120]}")
            return
        r = e.algo_sl(sym, close, float(sl), round(amt, 3))
        log(f"SL {sym} {sl} {amt} {json.dumps(r)[:120]}")
        if isinstance(r, dict) and r.get("ERR"):
            r2 = e.market(sym, close, round(amt, 3), reduce=True)
            log(f"SL fail flatten {sym} {json.dumps(r2)[:120]}")
            return
    if "TAKE_PROFIT_MARKET" not in kinds and tp is not None:
        r = e.algo_tp(sym, close, float(tp), round(amt, 3))
        log(f"TP {sym} {tp} {amt} {json.dumps(r)[:120]}")
        if isinstance(r, dict) and r.get("ERR"):
            body = (r.get("body") or {})
            if body.get("code") == -2021:
                # would trigger — leave position; next loop may handle via price vs tp in optional market
                log(f"TP immediate-trigger skipped market (daemon will not chase half-exit without plan scale)")


def cancel_reduce_orphans():
    for o in e.algo_open() or []:
        if not isinstance(o, dict):
            continue
        sym = o.get("symbol")
        if sym not in R.SYMBOLS:
            continue
        if o.get("reduceOnly") and not pos(sym):
            cancel_algo(o["algoId"])
            log(f"orphan reduce cancel {sym} {o['algoId']}")


def refresh_state_snapshot(s, plans, flat_reason, reason_detail=None):
    try:
        eq = planner.usdc_equity()
    except Exception as ex:
        eq = s.get("equity")
        log(f"equity read {ex!r}")
    s["plans"] = plans
    s["flat_reason"] = flat_reason
    s["equity"] = eq
    s["cash_usdc"] = eq
    s["rules"] = R.VERSION
    s["rules_path"] = R.RULES_PATH
    s["base_principal"] = R.BASE_PRINCIPAL
    s["slot_usdc"] = R.SLOT_USDC
    s["slots_used"] = R.slots_used(strategy_positions(), set((plans or {}).keys()))
    if reason_detail is not None:
        s["planner_reasons"] = reason_detail
    s["daemon"] = "alive"
    s["daemon_note"] = f"daemon.py RULES={R.VERSION} pid={os.getpid()}"
    s["updated"] = now().isoformat(timespec="seconds")
    s["positions"] = [
        {"symbol": p["symbol"], "positionAmt": p["positionAmt"], "entryPrice": p.get("entryPrice"),
         "unRealizedProfit": p.get("unRealizedProfit")}
        for p in strategy_positions()
    ]
    alg = []
    oo = []
    for sym in R.SYMBOLS:
        for o in algo_open_sym(sym):
            alg.append({k: o.get(k) for k in ("symbol", "algoId", "side", "orderType", "triggerPrice", "quantity", "reduceOnly", "clientAlgoId")})
        raw = e.open_orders(sym)
        if isinstance(raw, list):
            for o in raw:
                oo.append({k: o.get(k) for k in ("symbol", "orderId", "side", "type", "stopPrice", "price", "origQty", "reduceOnly")})
    s["algo_open"] = alg
    s["open_orders"] = oo
    save(s)


def _protect_all(positions, plan_map):
    for p in positions:
        protect_position(p["symbol"], (plan_map or {}).get(p["symbol"]) or {})


def loop_once():
    beat("cycle_start")
    s = load()
    # Fetch positions first. On failure, do not cancel or place anything.
    try:
        positions = strategy_positions()
    except Exception as ex:
        log(f"positions fetch failed, skip cycle: {ex!r}")
        beat("cycle_skip_positions")
        return
    # Protect existing positions BEFORE planner work, using last known plans.
    # This keeps the fill-to-protect window short if evaluate() later hangs or fails.
    _protect_all(positions, s.get("plans") or {})
    beat("protected")
    planner_ok = False
    result = {"flat_reason": s.get("flat_reason") or "", "reason_detail": s.get("planner_reasons")}
    plans = s.get("plans") or {}
    try:
        result = planner.evaluate(positions=positions)
        plans = result["plans"]
        planner_ok = True
        beat("planned")
        # Re-apply with freshly evaluated plans (new SL/TP if a plan just appeared).
        _protect_all(positions, plans)
    except Exception as ex:
        log(f"planner failed, keep prior plans: {ex!r}")
        beat("planner_err")
    flat_reason = result.get("flat_reason") or s.get("flat_reason") or ""
    if positions:
        flat_plans = {sym: pl for sym, pl in (plans or {}).items() if not pos(sym)}
        sync_entries(s, flat_plans)
    else:
        sync_entries(s, plans)
    cancel_reduce_orphans()
    refresh_state_snapshot(s, plans, flat_reason, result.get("reason_detail"))
    beat("cycle_ok" + ("" if planner_ok else "_stale_plans"))


def main():
    with open(PID_FILE, "w") as f:
        f.write(str(os.getpid()))
    log(f"START pid={os.getpid()} rules={R.VERSION}")
    beat("start")
    while True:
        try:
            loop_once()
        except Exception as ex:
            log("ERR " + repr(ex)[:200])
            log(traceback.format_exc()[-500:])
            beat("cycle_err")
        time.sleep(45)


if __name__ == "__main__":
    main()

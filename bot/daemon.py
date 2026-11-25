"""Paper strategy daemon — RULES_v2026-11-21.2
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

from bot import engine as e
from bot import planner
from bot import rules as R
from bot import structure_guard as G
from bot.paths import PROJECT_ROOT, RUNTIME_DIR, ensure_parent

ROOT = PROJECT_ROOT
STATE = os.path.join(RUNTIME_DIR, "state.json")
LOG = os.path.join(RUNTIME_DIR, "daemon.log")
PID_FILE = os.path.join(RUNTIME_DIR, "daemon.pid")
HEARTBEAT = os.path.join(RUNTIME_DIR, "heartbeat")
HEARTBEAT_LOCAL = os.environ.get("PAPER_HEARTBEAT_LOCAL", os.path.join(RUNTIME_DIR, "heartbeat.local"))
CLIENT_PREFIX = "paper2_"


class ExchangeFetchError(RuntimeError):
    """Live exchange read failed; skip mutations this cycle."""


class BackoffActive(RuntimeError):
    """Rate-limit backoff started mid-cycle; stop this cycle quietly."""


# Per-cycle read cache (GRO-7). Reads are reused within one loop_once until we
# send any write (POST/DELETE bumps e.RL["mutations"]), which drops the cache.
# Right before a write that depends on "flat or not", pos_fresh() re-reads.
_RC: dict = {}


def _cycle_reset():
    _RC.clear()


def _cached(key, fetch):
    gen = e.RL.get("mutations", 0)
    hit = _RC.get(key)
    if hit is not None and hit[0] == gen:
        return hit[1]
    val = fetch()
    _RC[key] = (e.RL.get("mutations", 0), val)
    return val


def _drop_cache(prefix):
    for k in [k for k in _RC if k == prefix or (isinstance(k, tuple) and k[0] == prefix)]:
        _RC.pop(k, None)


_BACKOFF_LOGGED = {"until": 0.0}


def _log_backoff(stage=""):
    info = e.backoff_info()
    if info["until"] and info["until"] != _BACKOFF_LOGGED["until"]:
        _BACKOFF_LOGGED["until"] = info["until"]
        until_s = dt.datetime.fromtimestamp(info["until"]).astimezone().isoformat(timespec="seconds")
        log(f"rate-limit backoff{(' at ' + stage) if stage else ''}: no requests until {until_s} ({int(info['remaining'])}s); {info['reason']}")


def check_backoff(stage):
    if e.backoff_remaining() > 0:
        _log_backoff(stage)
        raise BackoffActive(stage)


def beat(stage: str):
    line = f"{dt.datetime.now().isoformat(timespec='seconds')} pid={os.getpid()} {stage}\n"
    for path in (HEARTBEAT, HEARTBEAT_LOCAL):
        try:
            ensure_parent(path)
            with open(path, "w", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass


def log(m: str):
    line = f"{dt.datetime.now().isoformat(timespec='seconds')} {m}"
    ensure_parent(LOG)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load():
    with open(STATE, encoding="utf-8") as f:
        return json.load(f)


def save(s):
    ensure_parent(STATE)
    tmp = f"{STATE}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(s, f, indent=1, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STATE)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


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


def _fetch_strategy_positions():
    out = []
    for p in e.positions() or []:
        if p.get("symbol") in R.SYMBOLS and abs(float(p.get("positionAmt") or 0)) != 0:
            out.append(p)
    return out


def strategy_positions():
    return list(_cached("positions", _fetch_strategy_positions))


def pos_fresh(sym):
    """Re-read positionRisk now (used right before a flat-only write)."""
    _drop_cache("positions")
    for p in strategy_positions():
        if p["symbol"] == sym:
            return p
    return None


def pos(sym):
    for p in strategy_positions():
        if p["symbol"] == sym:
            return p
    return None


def algo_open_sym(sym):
    return list(_cached(("algo", sym), lambda: _fetch_algo_open_sym(sym)))


def _fetch_algo_open_sym(sym):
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



def _protection_from_sub(side, sub):
    """Extract reduce-only SL/TP levels from a plan side, or None."""
    if not sub or sub.get("sl") is None:
        return None
    return {
        "side": side,
        "sl": sub.get("sl"),
        "tp": sub.get("tp"),
        "plan_id": sub.get("plan_id"),
        "qty": sub.get("qty"),
        "trigger": sub.get("trigger"),
        "kind": sub.get("kind"),
        "swing": sub.get("swing"),
        "break_t": sub.get("break_t"),
        "fail_t": sub.get("fail_t"),
        "rules": sub.get("rules"),
    }


def _levels_from_live(live, close_side):
    """Trigger prices of already-hanging reduce-only SL/TP, if any."""
    sl = tp = None
    for o in live or []:
        if not isinstance(o, dict) or not o.get("reduceOnly"):
            continue
        if o.get("side") != close_side:
            continue
        px = o.get("triggerPrice") or o.get("triggerprice")
        if px is None:
            continue
        typ = o.get("orderType") or o.get("type")
        try:
            px = float(px)
        except (TypeError, ValueError):
            continue
        if typ == "STOP_MARKET":
            sl = px
        elif typ == "TAKE_PROFIT_MARKET":
            tp = px
    return sl, tp


def remember_plan_protection(s, plans):
    """Keep SL/TP from live plans so a later fill can be protected after the plan is dropped."""
    if s is None:
        return
    prot = dict(s.get("protections") or {})
    for sym, plan in (plans or {}).items():
        if sym not in R.SYMBOLS:
            continue
        rec = dict(prot.get(sym) or {})
        pending = dict(rec.get("pending") or {})
        active = rec.get("active") or {}
        for side in ("long", "short"):
            item = _protection_from_sub(side, (plan or {}).get(side) or {})
            if not item:
                continue
            # Stamp the plan's rules version if the side dict omitted it.
            # Never default a missing value to the running daemon version.
            if not item.get("rules") and (plan or {}).get("rules"):
                item["rules"] = plan.get("rules")
            # An open position already froze its SL/TP. A later plan (e.g. new
            # rule version) must not rewrite pending, or a missing-order
            # re-place could use the new 5% levels on an old structure trade.
            if active.get("side") == side and active.get("sl") is not None:
                continue
            pending[side] = item
        if pending:
            rec["pending"] = pending
            prot[sym] = rec
    s["protections"] = prot


def _saved_protection(saved, side):
    rec = saved or {}
    active = rec.get("active") or {}
    if active.get("side") == side and active.get("sl") is not None:
        return active
    pending = (rec.get("pending") or {}).get(side) or {}
    if pending.get("sl") is not None:
        return pending
    return None


def resolve_protection(plan, saved, side, prefer_saved=False):
    """Resolve SL/TP for a side.

    Default (flat / new entry): live plan first, then persisted active/pending.
    When a position is already open (prefer_saved=True): persisted levels from
    the plan that armed the entry win, so a new rule's 5% stop cannot overwrite
    an existing trade. Missing protections are re-placed from those frozen
    levels, not from a later plan.
    """
    plan_item = _protection_from_sub(side, (plan or {}).get(side) or {})
    saved_item = _saved_protection(saved, side)
    if prefer_saved:
        if saved_item:
            return saved_item, "persisted"
        if plan_item:
            return plan_item, "plan"
        return {}, "none"
    if plan_item:
        return plan_item, "plan"
    if saved_item:
        return saved_item, "persisted"
    return {}, "none"


def _freeze_open_protection(active, prev, pos, side):
    """On fill, freeze entry / initial SL-TP / rules for trail eligibility.

    Already-open records keep their frozen fields. A missing rules version is
    left missing (legacy) and is never back-filled with the running VERSION.
    """
    active = dict(active or {})
    prev = prev or {}
    if pos.get("entryPrice") is not None:
        active["entry"] = pos.get("entryPrice")
    if prev.get("rules") and not active.get("rules"):
        active["rules"] = prev["rules"]
    if prev.get("initial_sl") is not None:
        active["initial_sl"] = prev["initial_sl"]
        if prev.get("initial_tp") is not None:
            active["initial_tp"] = prev["initial_tp"]
        if prev.get("trail"):
            active["trail"] = prev["trail"]
        return active
    entry = active.get("entry")
    sl = active.get("sl")
    tp = active.get("tp")
    sym = (pos or {}).get("symbol")
    if (
        sym
        and entry is not None
        and sl is not None
        and R.rules_enable_trail(active.get("rules"))
        and not R.is_legacy_open(sym, side, entry, sl, tp)
    ):
        active["initial_sl"] = float(sl)
        if tp is not None:
            active["initial_tp"] = tp
        active["trail"] = R.init_trail(side, float(entry), float(sl))
    return active


def promote_and_sweep_protections(s, plans, positions):
    """Promote pending levels onto an open position; drop active when flat; keep pending if still flat.

    Pending must survive a cycle where the planner drops the plan because mark is already
    through the trigger, but the fill is not yet visible in positionRisk. Only an explicit
    unfilled cancel (see mark_pending_cancelled) clears a pending side while flat.
    """
    remember_plan_protection(s, plans)
    prot = dict(s.get("protections") or {})
    pos_map = {p["symbol"]: p for p in (positions or []) if p.get("symbol") in R.SYMBOLS}
    out = {}
    for sym in set(list(prot) + list(pos_map) + list(plans or {})):
        if sym not in R.SYMBOLS:
            continue
        rec = dict(prot.get(sym) or {})
        p = pos_map.get(sym)
        if p:
            side = "long" if float(p["positionAmt"]) > 0 else "short"
            # Freeze existing levels; do not adopt a newly computed plan.
            item, _src = resolve_protection((plans or {}).get(sym) or {}, rec, side, prefer_saved=True)
            if item:
                active = dict(item)
                rec["active"] = _freeze_open_protection(active, rec.get("active") or {}, p, side)
            elif rec.get("active") and rec["active"].get("side") != side:
                rec.pop("active", None)
            if rec.get("pending") or rec.get("active"):
                out[sym] = rec
        else:
            pending = dict(rec.get("pending") or {})
            if pending:
                out[sym] = {"pending": pending}
    s["protections"] = out


def cancel_looks_unfilled(resp) -> bool:
    """True only when the exchange confirms a cancel, not a fill or error."""
    if not isinstance(resp, dict) or resp.get("ERR"):
        return False
    code = resp.get("code")
    if code is None:
        return False
    try:
        return int(code) == 200
    except (TypeError, ValueError):
        return str(code) == "200"


def mark_pending_cancelled(s, sym, side):
    recs = dict(s.get("protections") or {})
    rec = dict(recs.get(sym) or {})
    pending = dict(rec.get("pending") or {})
    if side in pending:
        pending.pop(side, None)
        rec["pending"] = pending
        if pending or rec.get("active"):
            recs[sym] = rec
        else:
            recs.pop(sym, None)
        s["protections"] = recs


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
    if pos_fresh(sym):
        return {"skipped_inpos": True}
    # Only when we are really about to place (was every cycle, even for "exists").
    ensure_margin(sym, plan.get("leverage") or 1)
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
            if isinstance(r, dict) and r.get("skipped_inpos"):
                log(f"entry skip {sym} {side}: position appeared this cycle")
                break
            log(f"entry {sym} {side} trig={trig} qty={sub['qty']} lev={sub.get('leverage')} risk={sub.get('risk_usd')} {json.dumps(r)[:180]}")
            if isinstance(r, dict) and r.get("algoId"):
                live_ids.add(int(r["algoId"]))
                sub["status"] = "armed"
                sub["algoId"] = r["algoId"]
                remember_plan_protection(s, {sym: {side: sub}})
            elif isinstance(r, dict) and r.get("skipped"):
                if r.get("algoId"):
                    live_ids.add(int(r["algoId"]))
                sub["status"] = "armed"
                remember_plan_protection(s, {sym: {side: sub}})

    # cancel orphan non-reduce entries on strategy symbols not matching current plans
    # Expired plans are excluded from wanted so resting expired orders get cancelled.
    wanted = set()
    for sym, plan in (plans or {}).items():
        for side in ("long", "short"):
            sub = plan.get(side) or {}
            exp = parse_iso(sub.get("expires") or "")
            if exp and now() > exp:
                continue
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
                exp = parse_iso(sub.get("expires") or "")
                if exp and now() > exp:
                    continue
                if sub and abs(float(o.get("triggerPrice") or 0) - float(sub.get("trigger") or -1)) < R.TICK[sym] * 0.6:
                    if (side == "long" and o.get("side") == "BUY") or (side == "short" and o.get("side") == "SELL"):
                        keep = True
            if not keep:
                r = cancel_algo(o["algoId"])
                log(f"orphan entry cancel {sym} {o['algoId']} {json.dumps(r)[:100]}")
                # Only drop persisted SL/TP if the entry was confirmed cancelled unfilled.
                # If cancel fails because the order already filled, keep pending for protect_position.
                if cancel_looks_unfilled(r):
                    cside = "long" if o.get("side") == "BUY" else "short"
                    mark_pending_cancelled(s, sym, cside)


def protect_position(sym, plan, saved=None):
    p = pos(sym)
    if not p:
        return
    amt = abs(float(p["positionAmt"]))
    long = float(p["positionAmt"]) > 0
    key = "long" if long else "short"
    close = "SELL" if long else "BUY"
    # Open positions keep the SL/TP that armed the entry (or already-hanging
    # reduce-only prices). A later plan must not reprice them.
    prot, src = resolve_protection(plan, saved, key, prefer_saved=True)
    sl = prot.get("sl")
    tp = prot.get("tp")
    live = algo_open_sym(sym) or []
    live_sl, live_tp = _levels_from_live(live, close)
    if sl is None and live_sl is not None:
        sl, src = live_sl, "live"
    if tp is None and live_tp is not None:
        tp = live_tp
    # cancel opposite non-reduce entries
    for o in live:
        if not o.get("reduceOnly") and o["side"] != ("BUY" if long else "SELL"):
            # opposite entry
            if o.get("orderType") == "STOP_MARKET":
                cancel_algo(o["algoId"])
                log(f"OCO cancel opposite {sym} {o['algoId']}")
    kinds = {o.get("orderType") for o in live if o.get("reduceOnly")}
    mark = float(e._req("/fapi/v1/premiumIndex", {"symbol": sym}, signed=False)["markPrice"])
    if "STOP_MARKET" not in kinds and sl is None:
        log(f"protect skip {sym} {key} no sl in plan or persisted protection")
    if "STOP_MARKET" not in kinds and sl is not None:
        # immediate?
        immediate = (long and mark <= float(sl)) or ((not long) and mark >= float(sl))
        if immediate:
            if src == "plan":
                r = e.market(sym, close, round(amt, 3), reduce=True)
                log(f"SL immediate flatten {sym} {amt} @{mark} {json.dumps(r)[:120]}")
            else:
                # Stale persisted level (e.g. an unprotected fill whose original SL is now
                # through the market) must not market-close or re-arm an instantly-filling stop.
                log(f"SL persisted immediate-trigger skipped place and flatten {sym} sl={sl} mark={mark}")
            return
        r = e.algo_sl(sym, close, float(sl), round(amt, 3))
        log(f"SL {sym} {sl} {amt} src={src} {json.dumps(r)[:120]}")
        if isinstance(r, dict) and r.get("ERR"):
            if src != "plan":
                log(f"SL persist place failed, skip flatten {sym} {json.dumps(r)[:120]}")
                return
            r2 = e.market(sym, close, round(amt, 3), reduce=True)
            log(f"SL fail flatten {sym} {json.dumps(r2)[:120]}")
            return
    if "TAKE_PROFIT_MARKET" not in kinds and tp is not None:
        r = e.algo_tp(sym, close, float(tp), round(amt, 3))
        log(f"TP {sym} {tp} {amt} src={src} {json.dumps(r)[:120]}")
        if isinstance(r, dict) and r.get("ERR"):
            body = (r.get("body") or {})
            if body.get("code") == -2021:
                # would trigger — leave position; next loop may handle via price vs tp in optional market
                log(f"TP immediate-trigger skipped market (daemon will not chase half-exit without plan scale)")


def cancel_reduce_orphans():
    # Per-symbol reads (weight 1 each) instead of the all-symbols list (weight 40);
    # only strategy symbols were ever acted on.
    for sym in R.SYMBOLS:
        try:
            live = algo_open_sym(sym)
        except ExchangeFetchError as ex:
            log(f"orphan reduce check skipped {sym}: {ex}"[:200])
            continue
        for o in live:
            if not isinstance(o, dict) or not o.get("reduceOnly"):
                continue
            if pos(sym):
                continue
            # Confirm flat with a fresh read before cancelling protection.
            if pos_fresh(sym):
                continue
            cancel_algo(o["algoId"])
            log(f"orphan reduce cancel {sym} {o['algoId']}")


def refresh_state_snapshot(s, plans, flat_reason, reason_detail=None, equity=None):
    if equity is not None:
        eq = equity  # read by planner.evaluate this cycle
    else:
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


def _live_reduce_stops(live, close_side):
    out = []
    for o in live or []:
        if not isinstance(o, dict) or not o.get("reduceOnly"):
            continue
        typ = o.get("orderType") or o.get("type")
        if typ != "STOP_MARKET":
            continue
        if close_side and o.get("side") != close_side:
            continue
        out.append(o)
    return out


def _live_reduce_tps(live, close_side):
    out = []
    for o in live or []:
        if not isinstance(o, dict) or not o.get("reduceOnly"):
            continue
        typ = o.get("orderType") or o.get("type")
        if typ != "TAKE_PROFIT_MARKET":
            continue
        if close_side and o.get("side") != close_side:
            continue
        out.append(o)
    return out


def _algo_place_ok(resp) -> bool:
    if not isinstance(resp, dict) or resp.get("ERR"):
        return False
    if not resp.get("algoId"):
        return False
    st = resp.get("algoStatus") or resp.get("status")
    if st is None:
        return True
    return str(st).upper() in ("NEW", "OPEN", "PENDING")


def _trail_client_id(sym, side, stage, sl):
    raw = f"{CLIENT_PREFIX}trl_{sym}_{side[0]}_{stage}_{R.fmt_price(sl, sym)}"
    return raw[:36]


def _same_trigger(a, b, sym) -> bool:
    try:
        return abs(float(a) - float(b)) <= R.TICK[sym] * 0.6 + 1e-12
    except (TypeError, ValueError):
        return False


def _seed_trail_day(sym, side, entry, r_dist, day, trail):
    """Once a Shanghai day, fold mark-price 5m kline extremes into the trail."""
    if (trail or {}).get("day_seeded") == day:
        return trail
    try:
        data = e._req(
            "/fapi/v1/premiumIndexKlines",
            {"symbol": sym, "interval": "5m", "limit": 300},
            signed=False,
        )
    except Exception as ex:
        log(f"trail kline seed skip {sym}: {ex!r}"[:200])
        return {**trail, "day_seeded": day}
    if not isinstance(data, list):
        return {**trail, "day_seeded": day}
    marks = []
    for k in data:
        try:
            open_ms = int(k[0])
            d = R.shanghai_day(dt.datetime.fromtimestamp(open_ms / 1000.0, R.SHANGHAI))
            if d != day:
                continue
            hi, lo = float(k[2]), float(k[3])
            marks.append(lo if side == "short" else hi)
        except (TypeError, ValueError, IndexError):
            continue
    out = R.fold_mark_prices(trail, side, entry, r_dist, marks, day=day)
    out["day_seeded"] = day
    return out


def replace_reduce_stop(sym, close_side, qty, new_sl, old_stops, tp_ids=None):
    """Place the tighter SL first, confirm NEW, then cancel looser stops. Never touch TP.

    Returns (ok, new_resp, cancel_resps). ok is True only when the new stop is
    NEW/open and every previous reduce-only stop has been cancelled.
    """
    tp_ids = {int(x) for x in (tp_ids or []) if x is not None}
    cid = _trail_client_id(sym, "long" if close_side == "SELL" else "short", "sl", new_sl)
    # Reuse an already-hanging stop at the desired price; just try to drop others.
    hanging = None
    for o in old_stops or []:
        if _same_trigger(o.get("triggerPrice") or o.get("triggerprice"), new_sl, sym):
            hanging = o
            break
    if hanging is None:
        resp = e._req(
            "/fapi/v1/algoOrder",
            {
                "algotype": "CONDITIONAL",
                "symbol": sym,
                "side": close_side,
                "type": "STOP_MARKET",
                "triggerprice": R.fmt_price(new_sl, sym),
                "quantity": R.fmt_qty(qty, sym),
                "reduceOnly": "true",
                "workingType": "MARK_PRICE",
                "timeInForce": "GTC",
                "clientalgoId": cid,
            },
            method="POST",
        )
        log(f"trail SL place {sym} {new_sl} {qty} {json.dumps(resp)[:180]}")
        if not _algo_place_ok(resp):
            return False, resp, []
        new_id = int(resp["algoId"])
    else:
        resp = {"algoId": hanging.get("algoId"), "algoStatus": hanging.get("algoStatus") or "NEW", "skipped": "exists"}
        new_id = int(hanging["algoId"])

    cancel_resps = []
    all_old_gone = True
    for o in old_stops or []:
        oid = o.get("algoId")
        if oid is None:
            continue
        try:
            oid_i = int(oid)
        except (TypeError, ValueError):
            continue
        if oid_i == new_id or oid_i in tp_ids:
            continue
        typ = o.get("orderType") or o.get("type")
        if typ != "STOP_MARKET":
            continue
        r = cancel_algo(oid)
        cancel_resps.append(r)
        log(f"trail SL cancel old {sym} {oid} {json.dumps(r)[:120]}")
        if not cancel_looks_unfilled(r):
            all_old_gone = False
    return all_old_gone, resp, cancel_resps


def manage_trails(s, positions, marks=None):
    """Tighten stops for 21.2+ opens only. Legacy BTC/ETH shorts are never touched."""
    if s is None:
        return
    prot = dict(s.get("protections") or {})
    changed = False
    for p in positions or []:
        sym = p.get("symbol")
        if sym not in R.SYMBOLS:
            continue
        rec = dict(prot.get(sym) or {})
        active = dict(rec.get("active") or {})
        amt = float(p.get("positionAmt") or 0)
        if amt == 0 or not active:
            continue
        side = "long" if amt > 0 else "short"
        close = "SELL" if amt > 0 else "BUY"
        entry = active.get("entry") or p.get("entryPrice")
        initial_sl = active.get("initial_sl")
        sl_now = active.get("sl")
        tp = active.get("tp") or active.get("initial_tp")
        try:
            live = algo_open_sym(sym) or []
        except ExchangeFetchError as ex:
            log(f"trail skip {sym}: {ex}"[:200])
            continue
        algo_ids = []
        for o in live:
            try:
                algo_ids.append(int(o.get("algoId")))
            except (TypeError, ValueError):
                pass
        if R.is_legacy_open(sym, side, entry, sl_now or initial_sl, tp, algo_ids=algo_ids):
            continue
        if not R.rules_enable_trail(active.get("rules")):
            continue
        if entry is None or initial_sl is None:
            log(f"trail skip {sym}: missing entry or initial_sl")
            continue
        entry_f, init_sl_f = float(entry), float(initial_sl)
        r_dist = R.r_distance(entry_f, init_sl_f)
        mark = None
        if marks and marks.get(sym) is not None:
            mark = float(marks[sym])
        else:
            try:
                mark = float(e._req("/fapi/v1/premiumIndex", {"symbol": sym}, signed=False)["markPrice"])
            except Exception as ex:
                log(f"trail skip {sym}: mark {ex!r}"[:200])
                continue
        day = R.shanghai_day()
        trail = dict(active.get("trail") or R.init_trail(side, entry_f, init_sl_f, mark, day=day))
        trail = _seed_trail_day(sym, side, entry_f, r_dist, day, trail)
        decision = R.evaluate_trail(sym, side, entry_f, init_sl_f, sl_now, mark, trail, day=day)
        new_trail = decision["trail"]
        if decision.get("skip") == "already_at_level" and new_trail.get("stage") != (active.get("trail") or {}).get("stage"):
            active["trail"] = new_trail
            rec["active"] = active
            prot[sym] = rec
            changed = True
        elif new_trail != (active.get("trail") or {}):
            # Persist MFE / day extreme even when there is no amend this cycle.
            active["trail"] = new_trail
            rec["active"] = active
            prot[sym] = rec
            changed = True
        if not decision.get("action"):
            continue
        desired = decision["desired_sl"]
        # Current live stop, if any, is the tighten baseline (in case state is stale).
        stops = _live_reduce_stops(live, close)
        tps = _live_reduce_tps(live, close)
        if tps and tp is None:
            tp = tps[0].get("triggerPrice") or tps[0].get("triggerprice")
        live_sl = None
        if stops:
            try:
                live_sl = float(stops[0].get("triggerPrice") or stops[0].get("triggerprice"))
            except (TypeError, ValueError):
                live_sl = None
        baseline = live_sl if live_sl is not None else sl_now
        # Re-check tighten / through-mark against the actual hanging stop.
        redo = R.evaluate_trail(sym, side, entry_f, init_sl_f, baseline, mark, new_trail, day=day)
        active["trail"] = redo["trail"]
        rec["active"] = active
        prot[sym] = rec
        changed = True
        if not redo.get("action"):
            if redo.get("skip") == "already_at_level":
                log(f"trail {sym} already at {desired} ({redo['reason']})")
            continue
        desired = redo["desired_sl"]
        tp_ids = []
        for o in tps:
            try:
                tp_ids.append(int(o.get("algoId")))
            except (TypeError, ValueError):
                pass
        ok, resp, _cancels = replace_reduce_stop(
            sym, close, abs(amt), desired, stops, tp_ids=tp_ids
        )
        if ok:
            active["sl"] = desired
            active["trail"] = {**redo["trail"], "stage": redo["action"]}
            rec["active"] = active
            prot[sym] = rec
            changed = True
            log(f"trail {sym} {redo['action']} sl {baseline} -> {desired} reason={redo['reason']} confirmed")
            s["protections"] = prot
            try:
                save(s)
            except Exception as ex:
                log(f"trail state save {ex!r}"[:200])
        else:
            log(f"trail {sym} amend not confirmed, leaving previous SL in place / dual stops if new was hung")
    if changed:
        s["protections"] = prot


def _protect_all(positions, plan_map, protections=None):
    protections = protections or {}
    for p in positions:
        sym = p["symbol"]
        protect_position(sym, (plan_map or {}).get(sym) or {}, protections.get(sym) or {})


_STATS = {"cycles": 0, "last_log": 0.0, "req_mark": 0, "ts_mark": 0.0}
STATS_EVERY_SEC = 600


def _base_host():
    import urllib.parse as _up
    return (_up.urlparse(e.BASE or "").hostname or "?")


def _log_rate_stats():
    now_ts = time.time()
    if not _STATS["ts_mark"]:
        _STATS.update(ts_mark=now_ts, req_mark=e.RL["requests"], cycles=0)
        return
    _STATS["cycles"] += 1
    if now_ts - _STATS["ts_mark"] >= STATS_EVERY_SEC:
        n = e.RL["requests"] - _STATS["req_mark"]
        mins = (now_ts - _STATS["ts_mark"]) / 60.0
        log(f"rate stats: {n} requests in {mins:.1f}min over {_STATS['cycles']} cycles "
            f"({n / max(1, _STATS['cycles']):.1f}/cycle); last X-MBX-USED-WEIGHT-1M={e.RL['weight_1m']} (this VPS egress IP, as reported by {_base_host()}); bans_seen={e.RL['bans']}; "
            f"time_offset={e.TS['offset_ms']:+.0f}ms rtt={e.TS['rtt_ms'] if e.TS['rtt_ms'] is None else round(e.TS['rtt_ms'])}ms recvWindow={e.RECV_WINDOW_MS} resync_1021={e.TS['resyncs_1021']}")
        _STATS.update(ts_mark=now_ts, req_mark=e.RL["requests"], cycles=0)


def loop_once():
    _cycle_reset()
    if e.backoff_remaining() > 0:
        _log_backoff("cycle_start")
        beat("backoff")
        return
    if _BACKOFF_LOGGED["until"]:
        log("rate-limit backoff over, resuming")
        _BACKOFF_LOGGED["until"] = 0.0
    try:
        _loop_once_inner()
    except BackoffActive as ex:
        beat("backoff")
    finally:
        _cycle_reset()


def _loop_once_inner():
    beat("cycle_start")
    s = load()
    # Fetch positions first. On failure, do not cancel or place anything.
    try:
        positions = strategy_positions()
    except Exception as ex:
        if e.backoff_remaining() > 0:
            _log_backoff("positions")
            beat("backoff")
            return
        log(f"positions fetch failed, skip cycle: {ex!r}")
        beat("cycle_skip_positions")
        return
    # Remember SL/TP from last known plans before the planner can drop them
    # (in-position, or mark already through the trigger while the fill is not yet visible).
    remember_plan_protection(s, s.get("plans") or {})
    # Protect existing positions BEFORE planner work, using last known plans / persisted levels.
    # This keeps the fill-to-protect window short if evaluate() later hangs or fails.
    _protect_all(positions, s.get("plans") or {}, s.get("protections") or {})
    check_backoff("protect")
    beat("protected")
    planner_ok = False
    result = {"flat_reason": s.get("flat_reason") or "", "reason_detail": s.get("planner_reasons")}
    prev_plans = s.get("plans") or {}
    plans = prev_plans
    try:
        result = planner.evaluate(positions=positions, invalidated=s.get("invalidated_structures") or [])
        plans = planner.preserve_plan_expiries(result["plans"], prev_plans)
        planner_ok = True
        beat("planned")
        remember_plan_protection(s, plans)
        # Re-apply with freshly evaluated plans (new SL/TP if a plan just appeared)
        # or with persisted levels if the planner omitted this symbol because it is in position.
        _protect_all(positions, plans, s.get("protections") or {})
    except Exception as ex:
        check_backoff("planner")
        log(f"planner failed, keep prior plans: {ex!r}")
        beat("planner_err")
    check_backoff("planner")
    flat_reason = result.get("flat_reason") or s.get("flat_reason") or ""
    if positions:
        flat_plans = {sym: pl for sym, pl in (plans or {}).items() if not pos(sym)}
        sync_entries(s, flat_plans)
    else:
        sync_entries(s, plans)
    cancel_reduce_orphans()
    # Void a pullback_fail swing-break when its position has just closed, while
    # protections.active still has swing/break_t. Do this before the sweep.
    closed = G.record_closed_pullback_structures(
        s, positions, marks=(result.get("mark") if isinstance(result, dict) else None), now_iso=now().isoformat(timespec="seconds")
    )
    for item in closed:
        log(f"structure invalidated {item.get('symbol')} {item.get('side')} swing={item.get('swing')} break_t={item.get('break_t')} reason={item.get('reason')}")
    seeded = G.ensure_seed_open_eth_1119(s, positions, now_iso=now().isoformat(timespec="seconds"))
    if seeded:
        log("structure invalidated ETHUSDC long 14:00/1802.01 seeded from open 11.043@1809.78 (no order placed)")
    promote_and_sweep_protections(s, plans, positions)
    check_backoff("sync")
    try:
        manage_trails(s, positions, marks=(result.get("mark") if isinstance(result, dict) else None))
    except BackoffActive:
        raise
    except Exception as ex:
        log(f"trail manage failed, protections left unchanged: {ex!r}"[:240])
    check_backoff("trail")
    refresh_state_snapshot(s, plans, flat_reason, result.get("reason_detail"),
                           equity=(result.get("equity") if planner_ok else None))
    check_backoff("snapshot")
    _log_rate_stats()
    beat("cycle_ok" + ("" if planner_ok else "_stale_plans"))
    try:
        from bot import notify as N
        N.after_cycle(s)
    except Exception as ex:
        log(f"notify failed: {ex!r}")


def main():
    ensure_parent(PID_FILE)
    with open(PID_FILE, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))
    log(f"START pid={os.getpid()} rules={R.VERSION} base={e.BASE} backoff_file={os.path.basename(e.BACKOFF_PATH)} "
        f"weight_limit={e.WEIGHT_LIMIT_1M} soft={e.WEIGHT_SOFT_1M} backoff_left={int(e.backoff_remaining())}s")
    beat("start")
    while True:
        try:
            loop_once()
        except Exception as ex:
            if e.backoff_remaining() > 0:
                # A request hit 418/429 mid-cycle and a later step failed on the
                # local refusal; not a code error.
                _log_backoff("cycle")
                beat("backoff")
            else:
                log("ERR " + repr(ex)[:200])
                log(traceback.format_exc()[-500:])
                beat("cycle_err")
        rem = e.backoff_remaining()
        # Keep the 45s heartbeat cadence (supervise.sh stale limit is 90s), but
        # wake right after a short backoff ends.
        time.sleep(min(45, rem + 1) if 0 < rem < 44 else 45)


if __name__ == "__main__":
    main()

"""Evaluate closed-candle structure -> plans using RULES_v2026-11-21.2."""
from __future__ import annotations
import datetime as dt
import json
import os
import sys
import time

from bot import engine as e
from bot import rules as R
from bot import structure_guard as G
from bot.paths import RUNTIME_DIR, ensure_parent

STATE = os.path.join(RUNTIME_DIR, "state.json")

def _now():
    return dt.datetime.now().astimezone()

def usdc_equity() -> float:
    acct = e._req("/fapi/v2/account")
    if isinstance(acct, dict) and acct.get("ERR"):
        raise RuntimeError(f"account err {acct}")
    for a in acct.get("assets") or []:
        if a.get("asset") == "USDC":
            return float(a.get("marginBalance") or a.get("walletBalance") or 0)
    return float(e.balance().get("USDC") or 0)

# GRO-7: rules only read closed candles (R.closed_only drops the last, forming
# one), so a kline response is reusable until that forming candle closes.
KLINE_CACHE: dict = {}
KLINE_CLOSE_MARGIN_SEC = 2.0
KLINE_MAX_AGE_SEC = {"1h": 3600, "4h": 4 * 3600}


def _kline_valid_until(data, interval) -> float:
    """Epoch seconds the response stays identical for closed-candle use; 0 = don't cache."""
    if not isinstance(data, list) or len(data) < 2:
        return 0.0
    try:
        close_ms = float(data[-1][6])  # closeTime of the forming candle
    except (TypeError, ValueError, IndexError):
        return 0.0
    until = close_ms / 1000.0 + KLINE_CLOSE_MARGIN_SEC
    now_ts = time.time()
    if until <= now_ts:
        return 0.0
    return min(until, now_ts + KLINE_MAX_AGE_SEC.get(interval, 3600))


def _klines_fetch(sym: str, interval: str, limit: int):
    return e._req("/fapi/v1/klines", {"symbol": sym, "interval": interval, "limit": limit}, signed=False)


def klines(sym: str, interval: str, limit: int = 80):
    key = (sym, interval, limit)
    hit = KLINE_CACHE.get(key)
    if hit and time.time() < hit[0]:
        return hit[1]
    data = _klines_fetch(sym, interval, limit)
    until = _kline_valid_until(data, interval)
    if until:
        KLINE_CACHE[key] = (until, data)
    else:
        KLINE_CACHE.pop(key, None)
    return data


def _need_klines(sym, interval, data):
    # Error dicts (e.g. 418 ban) used to reach R.closed_only and fail as
    # KeyError(slice(None, -1, None)). Fail the whole evaluate instead, so the
    # daemon keeps prior plans rather than acting on half the symbols.
    if not isinstance(data, list):
        raise RuntimeError(f"{sym} {interval} kline err {data!r}"[:300])
    return data

def mark_price(sym: str) -> float:
    d = e._req("/fapi/v1/premiumIndex", {"symbol": sym}, signed=False)
    return float(d["markPrice"])

def preserve_plan_expiries(plans: dict | None, prior_plans: dict | None) -> dict:
    """Preserve original expires/created for unchanged plan_ids across re-evaluations."""
    out = {}
    prior_plans = prior_plans or {}
    for sym, entry in (plans or {}).items():
        new_entry = dict(entry or {})
        prev_entry = prior_plans.get(sym) or {}
        preserved_any = False
        for side in ("long", "short"):
            sub = new_entry.get(side)
            if not isinstance(sub, dict):
                continue
            sub_copy = dict(sub)
            prev_sub = prev_entry.get(side)
            if (
                isinstance(prev_sub, dict)
                and prev_sub.get("plan_id")
                and prev_sub.get("plan_id") == sub_copy.get("plan_id")
                and prev_sub.get("expires")
            ):
                sub_copy["expires"] = prev_sub["expires"]
                preserved_any = True
            new_entry[side] = sub_copy
        if preserved_any and prev_entry.get("created"):
            new_entry["created"] = prev_entry["created"]
        out[sym] = new_entry
    return out


def evaluate(positions=None, invalidated=None, prior_plans=None) -> dict:
    positions = positions if positions is not None else []
    eq = usdc_equity()
    slot_usdc = R.slot_usdc_for_balance(eq)
    plans: dict = {}
    reasons = []
    marks, spots = {}, {}
    reserved: set[str] = set()
    for sym in R.SYMBOLS:
        k1 = _need_klines(sym, "1h", klines(sym, "1h", 80))
        k4 = _need_klines(sym, "4h", klines(sym, "4h", 40))
        m = mark_price(sym)
        marks[sym] = m
        spots[sym] = float(e.price(sym))
        sides, reason = R.build_plans_for_symbol(sym, k1, k4, m, slot_usdc=slot_usdc)
        if sides:
            sides = G.attach_fail_t(sides, R.closed_only(k1))
            sides, blocked = G.filter_invalidated_sides(sym, sides, invalidated)
            reasons.extend(blocked)
            if blocked and not sides:
                # structure still detected, but this swing-break is voided
                continue
        if sides and not R.can_reserve(sym, positions, reserved):
            reasons.append(f"{sym} signal but slot blocked (used={R.slots_used(positions, reserved)}/{R.N_SLOTS} or in-position)")
            continue
        reasons.append(reason)
        if not sides:
            continue
        reserved.add(sym)
        created = _now().isoformat(timespec="seconds")
        entry = {"created": created, "rules": R.VERSION, "slot_usdc": round(slot_usdc, 4)}
        for side, p in sides.items():
            exp_h = p.get("expire_h", 8)
            expires = (_now() + dt.timedelta(hours=exp_h)).isoformat(timespec="seconds")
            pid = f"{sym}_{side}_{p['kind']}_{int(p['trigger']*1000)}"
            entry[side] = {**p, "plan_id": pid, "expires": expires, "status": "pending", "rules": R.VERSION}
        plans[sym] = entry
    if prior_plans:
        plans = preserve_plan_expiries(plans, prior_plans)
    flat = "; ".join(reasons)
    return {
        "rules": R.VERSION,
        "rules_path": R.RULES_PATH,
        "asof": _now().isoformat(timespec="seconds"),
        "equity": eq,
        "base_principal": R.BASE_PRINCIPAL,
        "slot_usdc": round(slot_usdc, 4),
        "slots_used": R.slots_used(positions, reserved),
        "plans": plans,
        "flat_reason": "" if plans else flat,
        "reason_detail": reasons,
        "mark": marks,
        "spot": spots,
    }

def _atomic_write_json(path: str, data: dict) -> None:
    ensure_parent(path)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

def write_state_merge(result: dict) -> dict:
    s = {}
    if os.path.exists(STATE):
        with open(STATE, encoding="utf-8") as f:
            s = json.load(f)
    s["plans"] = result["plans"]
    s["flat_reason"] = result["flat_reason"]
    s["equity"] = result["equity"]
    s["cash_usdc"] = result["equity"]
    s["mark"] = result.get("mark") or s.get("mark")
    s["spot"] = result.get("spot") or s.get("spot")
    s["updated"] = result["asof"]
    s["rules"] = R.VERSION
    s["rules_path"] = R.RULES_PATH
    s["base_principal"] = R.BASE_PRINCIPAL
    s["slot_usdc"] = R.SLOT_USDC
    s["slots_used"] = result.get("slots_used")
    s["planner_reasons"] = result.get("reason_detail")
    _atomic_write_json(STATE, s)
    return s

if __name__ == "__main__":
    r = evaluate()
    print(json.dumps({k: r[k] for k in [
        "rules", "rules_path", "asof", "equity", "base_principal", "slot_usdc",
        "slots_used", "plans", "flat_reason", "reason_detail", "mark"
    ]}, indent=2, ensure_ascii=False))

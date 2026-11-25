"""Evaluate closed-candle structure -> plans using RULES_v2026-11-09.2."""
from __future__ import annotations
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import engine as e
import rules as R

STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")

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

def klines(sym: str, interval: str, limit: int = 80):
    return e._req("/fapi/v1/klines", {"symbol": sym, "interval": interval, "limit": limit}, signed=False)

def mark_price(sym: str) -> float:
    d = e._req("/fapi/v1/premiumIndex", {"symbol": sym}, signed=False)
    return float(d["markPrice"])

def evaluate(positions=None) -> dict:
    positions = positions if positions is not None else []
    eq = usdc_equity()
    plans: dict = {}
    reasons = []
    marks, spots = {}, {}
    reserved: set[str] = set()
    for sym in R.SYMBOLS:
        k1 = klines(sym, "1h", 80)
        k4 = klines(sym, "4h", 40)
        if isinstance(k1, dict) and k1.get("ERR"):
            reasons.append(f"{sym} kline err {k1}")
            continue
        m = mark_price(sym)
        marks[sym] = m
        spots[sym] = float(e.price(sym))
        sides, reason = R.build_plans_for_symbol(sym, k1, k4, m)
        if sides and not R.can_reserve(sym, positions, reserved):
            reasons.append(f"{sym} signal but slot blocked (used={R.slots_used(positions, reserved)}/{R.N_SLOTS} or in-position)")
            continue
        reasons.append(reason)
        if not sides:
            continue
        reserved.add(sym)
        created = _now().isoformat(timespec="seconds")
        entry = {"created": created, "rules": R.VERSION, "slot_usdc": R.SLOT_USDC}
        for side, p in sides.items():
            exp_h = p.get("expire_h", 8)
            expires = (_now() + dt.timedelta(hours=exp_h)).isoformat(timespec="seconds")
            pid = f"{sym}_{side}_{p['kind']}_{int(p['trigger']*1000)}"
            entry[side] = {**p, "plan_id": pid, "expires": expires, "status": "pending"}
        plans[sym] = entry
    flat = "; ".join(reasons)
    return {
        "rules": R.VERSION,
        "rules_path": R.RULES_PATH,
        "asof": _now().isoformat(timespec="seconds"),
        "equity": eq,
        "base_principal": R.BASE_PRINCIPAL,
        "slot_usdc": R.SLOT_USDC,
        "slots_used": R.slots_used(positions, reserved),
        "plans": plans,
        "flat_reason": "" if plans else flat,
        "reason_detail": reasons,
        "mark": marks,
        "spot": spots,
    }

def write_state_merge(result: dict) -> dict:
    s = {}
    if os.path.exists(STATE):
        s = json.load(open(STATE))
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
    json.dump(s, open(STATE, "w"), indent=1, ensure_ascii=False)
    return s

if __name__ == "__main__":
    r = evaluate()
    print(json.dumps({k: r[k] for k in [
        "rules", "rules_path", "asof", "equity", "base_principal", "slot_usdc",
        "slots_used", "plans", "flat_reason", "reason_detail", "mark"
    ]}, indent=2, ensure_ascii=False))

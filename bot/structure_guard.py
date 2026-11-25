"""Pullback-fail structure invalidation after a position exit.

Does not change detect_pullback_fail (the Entry B pattern itself).

A pullback_fail structure is identified by (symbol, side, swing, break_t):
the swing level and the break candle. The later failure/confirmation candle
(fail_t) is stored for audit only.

When the position opened from that structure closes — stop-loss, liquidation,
manual close, or take-profit — the structure is appended to
state["invalidated_structures"] and remains void.

A later Entry B plan is rejected if it matches an invalidated record on the
same symbol, side, swing (within 1 tick) and break_t. A new closed
confirmation candle on the SAME swing break is not enough to re-arm. That is
what blocks the 2026-11-19 20:25 ETH long (1808.93, 19:00 confirm) and the
22:00 long (1810.95, 21:00 confirm) after the 1796.01 stop on the 14:00
break of 1802.01.

Re-arm is allowed only when Entry B produces a new break structure:
different break_t and/or different swing. Compression plans are not affected.
This is not a time-based cooldown.
"""
from __future__ import annotations

from bot import rules as R

KIND = "pullback_fail"


def _tick(sym: str) -> float:
    return float(R.TICK.get(sym) or 0.01)


def _num(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _ts(v):
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return None


def structure_record(sym: str, side: str, plan: dict | None) -> dict | None:
    """Build a persistable identity for a pullback_fail plan/protection item."""
    plan = plan or {}
    kind = plan.get("kind") or KIND
    if kind != KIND:
        return None
    swing = _num(plan.get("swing"))
    break_t = _ts(plan.get("break_t"))
    if swing is None or break_t is None or side not in ("long", "short"):
        return None
    rec = {
        "symbol": sym,
        "side": side,
        "kind": KIND,
        "swing": swing,
        "break_t": break_t,
    }
    fail_t = _ts(plan.get("fail_t"))
    if fail_t is not None:
        rec["fail_t"] = fail_t
    for k in ("trigger", "sl", "tp", "plan_id", "entry", "qty"):
        if plan.get(k) is not None:
            rec[k] = plan.get(k)
    return rec


def same_break_structure(sym: str, a: dict | None, b: dict | None) -> bool:
    """True when two records are the same swing-break (confirmation bar ignored)."""
    if not a or not b:
        return False
    if (a.get("symbol") or sym) != (b.get("symbol") or sym):
        return False
    if a.get("side") != b.get("side"):
        return False
    if (a.get("kind") or KIND) != KIND or (b.get("kind") or KIND) != KIND:
        return False
    sa, sb = _num(a.get("swing")), _num(b.get("swing"))
    ba, bb = _ts(a.get("break_t")), _ts(b.get("break_t"))
    if sa is None or sb is None or ba is None or bb is None:
        return False
    if ba != bb:
        return False
    return abs(sa - sb) <= _tick(sym) * 1.01


def is_invalidated(sym: str, side: str, plan: dict | None, invalidated) -> dict | None:
    rec = structure_record(sym, side, plan)
    if not rec:
        return None
    for item in invalidated or []:
        if same_break_structure(sym, rec, item):
            return item
    return None


def attach_fail_t(sides: dict | None, closed_1h: list | None) -> dict:
    """Annotate pullback_fail plans with the latest closed 1H open-time. No pattern change."""
    sides = dict(sides or {})
    if not closed_1h:
        return sides
    fail_t = closed_1h[-1].get("t")
    for _side, p in sides.items():
        if isinstance(p, dict) and p.get("kind") == KIND and p.get("fail_t") is None:
            p["fail_t"] = fail_t
    return sides


def filter_invalidated_sides(sym: str, sides: dict | None, invalidated) -> tuple[dict, list[str]]:
    """Drop pullback_fail sides that match a voided swing-break. Return (kept, notes)."""
    notes = []
    kept = {}
    for side, p in (sides or {}).items():
        hit = is_invalidated(sym, side, p, invalidated)
        if hit:
            notes.append(
                f"{sym} {side} pullback_fail blocked: same swing={p.get('swing')} "
                f"break_t={p.get('break_t')} already invalidated"
                f"({hit.get('reason') or 'voided'} at {hit.get('invalidated_at') or '?'})"
            )
            continue
        kept[side] = p
    return kept, notes


def append_invalidated(store: list | None, rec: dict) -> list:
    """Add or refresh a voided structure; keyed by (symbol, side, swing, break_t)."""
    out = list(store or [])
    if not rec:
        return out
    sym = rec.get("symbol")
    replaced = False
    new_list = []
    for item in out:
        if same_break_structure(sym, rec, item):
            merged = dict(item)
            merged.update(rec)
            new_list.append(merged)
            replaced = True
        else:
            new_list.append(item)
    if not replaced:
        new_list.append(dict(rec))
    return new_list


def record_closed_pullback_structures(s: dict, current_positions, marks=None, now_iso=None) -> list:
    """If a strategy position disappeared this cycle, void its pullback_fail structure.

    Must run before promote_and_sweep_protections clears protections.active.
    Uses the previous state snapshot (s['positions']) plus persisted protection
    metadata (swing/break_t) from the plan that armed the entry.
    """
    added = []
    prev = s.get("positions") or []
    curr = {
        p["symbol"]
        for p in (current_positions or [])
        if p.get("symbol") in R.SYMBOLS and abs(float(p.get("positionAmt") or 0)) > 0
    }
    prot_map = s.get("protections") or {}
    invalidated = list(s.get("invalidated_structures") or [])
    for old in prev:
        sym = old.get("symbol")
        if sym not in R.SYMBOLS:
            continue
        try:
            amt = float(old.get("positionAmt") or 0)
        except (TypeError, ValueError):
            continue
        if amt == 0 or sym in curr:
            continue
        side = "long" if amt > 0 else "short"
        rec = prot_map.get(sym) or {}
        src = {}
        active = rec.get("active") or {}
        if active.get("side") == side:
            src = active
        elif (rec.get("pending") or {}).get(side):
            src = (rec.get("pending") or {}).get(side) or {}
        if (src.get("kind") or KIND) != KIND:
            continue
        item = structure_record(sym, side, src)
        if not item:
            continue
        mark = (marks or {}).get(sym)
        try:
            mark = float(mark) if mark is not None else None
        except (TypeError, ValueError):
            mark = None
        sl, tp = _num(src.get("sl")), _num(src.get("tp"))
        reason = "other_exit"
        if mark is not None and sl is not None:
            if (side == "long" and mark <= sl) or (side == "short" and mark >= sl):
                reason = "stop_loss"
        if reason == "other_exit" and mark is not None and tp is not None:
            if (side == "long" and mark >= tp) or (side == "short" and mark <= tp):
                reason = "take_profit"
        item["reason"] = reason
        item["invalidated_at"] = now_iso
        if old.get("entryPrice") is not None:
            item["entry"] = old.get("entryPrice")
        invalidated = append_invalidated(invalidated, item)
        added.append(item)
    s["invalidated_structures"] = invalidated
    return added


# Seed for the still-open 2026-11-19 22:02 ETH long (11.043@1809.78):
# 14:00 Asia/Shanghai break of swing 1802.01, 21:00 confirmation bar.
# Recorded so that when this position later closes (manual or liquidation),
# the same structure is not immediately re-armed. Does not place or cancel orders.
ETH_1119_OPEN_LONG = {
    "symbol": "ETHUSDC",
    "side": "long",
    "kind": KIND,
    "swing": 1802.01,
    "break_t": 1795068000000,  # 2026-11-19 14:00 Asia/Shanghai
    "fail_t": 1795093200000,   # 2026-11-19 21:00 Asia/Shanghai
    "trigger": 1810.95,
    "sl": 1793.52,
    "tp": 1845.81,
    "qty": 11.043,
    "entry": "1809.78",
    "plan_id": "ETHUSDC_long_pullback_fail_1810950",
    "reason": "seed_open_position",
    "note": "Filled 2026-11-19 22:02 Asia/Shanghai on 14:00 break of 1802.01 / 21:00 confirm",
}


def ensure_seed_open_eth_1119(s: dict, positions, now_iso=None) -> bool:
    """If the 11.043@1809.78 ETH long is still open, persist its voided structure.

    Writes only invalidated_structures. Does not write protections or stop prices
    that could be placed against the live position.
    """
    if not s or s.get("invalidated_eth_1119_seeded"):
        # still re-apply if the record was lost
        pass
    have_pos = False
    for p in positions or []:
        if p.get("symbol") != "ETHUSDC":
            continue
        try:
            amt = float(p.get("positionAmt") or 0)
            entry = float(p.get("entryPrice") or 0)
        except (TypeError, ValueError):
            continue
        if amt > 0 and abs(amt - 11.043) < 0.0005 and abs(entry - 1809.78) < 0.005:
            have_pos = True
            break
    if not have_pos:
        return False
    rec = dict(ETH_1119_OPEN_LONG)
    rec["invalidated_at"] = now_iso
    before = s.get("invalidated_structures") or []
    if is_invalidated("ETHUSDC", "long", rec, before):
        s["invalidated_eth_1119_seeded"] = True
        return False
    s["invalidated_structures"] = append_invalidated(before, rec)
    s["invalidated_eth_1119_seeded"] = True
    return True

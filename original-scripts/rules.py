"""RULES_v2026-11-09.2 — pure structure/sizing (closed candles only)."""
from __future__ import annotations
import math
from typing import Any

VERSION = "RULES_v2026-11-09.2"
RULES_PATH = "/workspace/paper/RULES_v2026-11-09.2.md"
SYMBOLS = ("BTCUSDC", "ETHUSDC")

# Risk — user 2026-11-09
BASE_PRINCIPAL = 5000.0
N_SLOTS = 5
SLOT_USDC = 1000.0  # fixed; profits do not auto-expand
MAX_LEVERAGE = 20  # ceiling, not default
SLOT_LOSS_PCT = 0.50  # max loss as fraction of slot margin
LOSS_CAP = SLOT_USDC * SLOT_LOSS_PCT  # 500 USDC
MIN_RR = 2.0

COMPRESS_MAX_WIDTH = {"BTCUSDC": 0.0090, "ETHUSDC": 0.0130}
COMPRESS_VOL_RATIO = 0.70
COMPRESS_MIN_BARS = 6
COMPRESS_MAX_BARS = 10
COMPRESS_EXPIRE_H = 12
PF_EXPIRE_H = 8
PF_LOOKBACK_BREAK = 20
PF_SWING = 8
TICK = {"BTCUSDC": 0.1, "ETHUSDC": 0.01}
QTY_STEP = {"BTCUSDC": 0.001, "ETHUSDC": 0.001}
MIN_QTY = {"BTCUSDC": 0.001, "ETHUSDC": 0.001}
MIN_NOTIONAL = {"BTCUSDC": 100.0, "ETHUSDC": 20.0}


def round_tick(px: float, sym: str, mode: str = "nearest") -> float:
    t = TICK[sym]
    if mode == "up":
        return math.ceil(px / t - 1e-12) * t
    if mode == "down":
        return math.floor(px / t + 1e-12) * t
    return round(px / t) * t


def floor_qty(qty: float, sym: str) -> float:
    step = QTY_STEP[sym]
    return math.floor(qty / step + 1e-12) * step


def _decimals(step: float) -> int:
    return max(0, -int(math.floor(math.log10(step) + 1e-12)))


def fmt_price(px: float, sym: str) -> str:
    return f"{float(px):.{_decimals(TICK[sym])}f}"


def fmt_qty(qty: float, sym: str) -> str:
    return f"{floor_qty(float(qty), sym):.{_decimals(QTY_STEP[sym])}f}"


def bar(o, h, l, c, v, t=None) -> dict:
    return {"o": float(o), "h": float(h), "l": float(l), "c": float(c), "v": float(v), "t": t}


def closed_only(klines: list) -> list[dict]:
    if not klines:
        return []
    body = klines[:-1] if len(klines) >= 2 else []
    return [bar(k[1], k[2], k[3], k[4], k[5], k[0]) for k in body]


def width_pct(high: float, low: float) -> float:
    mid = (high + low) / 2.0
    if mid <= 0:
        return 999.0
    return (high - low) / mid


def size_order(sym: str, entry: float, sl: float) -> dict[str, Any] | None:
    """Size one slot: loss at SL ≤ LOSS_CAP, leverage ≤ 20, margin budget SLOT_USDC."""
    if entry <= 0:
        return None
    dist = abs(entry - sl)
    if dist <= 0:
        return None
    qty = LOSS_CAP / dist
    max_notional = SLOT_USDC * MAX_LEVERAGE
    if qty * entry > max_notional:
        qty = max_notional / entry
    qty = floor_qty(qty, sym)
    if qty < MIN_QTY[sym] or qty * entry < MIN_NOTIONAL[sym]:
        return None
    actual_loss = qty * dist
    if actual_loss > LOSS_CAP * 1.001:
        qty = floor_qty(LOSS_CAP / dist, sym)
        if qty < MIN_QTY[sym] or qty * entry < MIN_NOTIONAL[sym]:
            return None
        actual_loss = qty * dist
    notional = qty * entry
    # leverage required for SLOT_USDC margin; ceiling 20; never force 20 if less needed
    lev = int(max(1, min(MAX_LEVERAGE, math.ceil(notional / SLOT_USDC - 1e-12))))
    # margin used at that lev
    margin = notional / lev if lev else notional
    if margin > SLOT_USDC * 1.001:
        # should not happen; cut qty
        qty = floor_qty(SLOT_USDC * lev / entry, sym)
        if qty < MIN_QTY[sym] or qty * entry < MIN_NOTIONAL[sym]:
            return None
        notional = qty * entry
        actual_loss = qty * dist
        lev = int(max(1, min(MAX_LEVERAGE, math.ceil(notional / SLOT_USDC - 1e-12))))
        margin = notional / lev
    return {
        "qty": qty,
        "leverage": lev,
        "risk_usd": round(actual_loss, 4),
        "notional": round(notional, 4),
        "margin_usd": round(margin, 4),
        "slot_usdc": SLOT_USDC,
        "loss_cap": LOSS_CAP,
        "tp_dist": MIN_RR * dist,
    }


def slots_used(positions: list, reserved_symbols: set[str]) -> int:
    """Each strategy symbol with a live position or reserved pending entry uses 1 slot."""
    used = set()
    for p in positions or []:
        sym = p.get("symbol")
        if sym in SYMBOLS and abs(float(p.get("positionAmt") or 0)) > 0:
            used.add(sym)
    for sym in reserved_symbols:
        if sym in SYMBOLS:
            used.add(sym)
    return len(used)


def can_reserve(sym: str, positions: list, reserved_symbols: set[str]) -> bool:
    if sym not in SYMBOLS:
        return False
    # already in position on sym → no stack
    for p in positions or []:
        if p.get("symbol") == sym and abs(float(p.get("positionAmt") or 0)) > 0:
            return False
    used = slots_used(positions, reserved_symbols)
    if sym in reserved_symbols or any(
        p.get("symbol") == sym and abs(float(p.get("positionAmt") or 0)) > 0 for p in (positions or [])
    ):
        return True  # refreshing same symbol reservation
    return used < N_SLOTS


def _tp(side: str, entry: float, sl: float, sym: str) -> float:
    dist = abs(entry - sl)
    if side == "long":
        return round_tick(entry + MIN_RR * dist, sym)
    return round_tick(entry - MIN_RR * dist, sym)


def detect_compression(sym: str, candles: list[dict], ref_4h_close: float | None = None) -> dict | None:
    n = len(candles)
    if n < COMPRESS_MIN_BARS * 2:
        return None
    max_w = COMPRESS_MAX_WIDTH[sym]
    best = None
    for length in range(COMPRESS_MIN_BARS, min(COMPRESS_MAX_BARS, n // 2) + 1):
        box = candles[-length:]
        prev = candles[-2 * length : -length]
        if len(prev) < length:
            continue
        hi = max(b["h"] for b in box)
        lo = min(b["l"] for b in box)
        w = width_pct(hi, lo)
        if w > max_w:
            continue
        v_box = sum(b["v"] for b in box) / length
        v_prev = sum(b["v"] for b in prev) / length
        if v_prev <= 0 or v_box > COMPRESS_VOL_RATIO * v_prev:
            continue
        mid = (hi + lo) / 2.0
        if ref_4h_close and abs(mid - ref_4h_close) / ref_4h_close > 0.03:
            continue
        cand = {"length": length, "high": hi, "low": lo, "width": w, "v_ratio": v_box / v_prev}
        if best is None or cand["width"] < best["width"]:
            best = cand
    if not best:
        return None
    hi, lo = best["high"], best["low"]
    tick = TICK[sym]
    long_trig = round_tick(hi + tick, sym, "up")
    long_sl = round_tick(lo - tick, sym, "down")
    short_trig = round_tick(lo - tick, sym, "down")
    short_sl = round_tick(hi + tick, sym, "up")
    plans = {}
    for side, trig, sl in (("long", long_trig, long_sl), ("short", short_trig, short_sl)):
        sz = size_order(sym, trig, sl)
        if not sz:
            continue
        plans[side] = {
            "kind": "compression",
            "trigger": trig,
            "sl": sl,
            "tp": _tp(side, trig, sl, sym),
            "qty": sz["qty"],
            "leverage": sz["leverage"],
            "risk_usd": sz["risk_usd"],
            "notional": sz["notional"],
            "margin_usd": sz["margin_usd"],
            "rr": MIN_RR,
            "box_high": hi,
            "box_low": lo,
            "box_bars": best["length"],
            "expire_h": COMPRESS_EXPIRE_H,
            "invalidate": "box_expand_or_opposite_fill_or_expire",
        }
    if not plans:
        return None
    return {"kind": "compression", "meta": best, "sides": plans}


def _median(xs: list[float]) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    m = len(s) // 2
    return s[m] if len(s) % 2 else 0.5 * (s[m - 1] + s[m])


def detect_pullback_fail(sym: str, candles: list[dict], mark: float) -> dict | None:
    n = len(candles)
    # Need swing window + break + >=2 post bars (retest+fail). Lookback is opportunistic.
    if n < PF_SWING + 5:
        return None
    ranges = [b["h"] - b["l"] for b in candles[-20:]]
    med_r = _median(ranges) or 0.0
    last_i = n - 1
    fail = candles[last_i]
    if med_r > 0 and (fail["h"] - fail["l"]) > 2.5 * med_r:
        return None

    found = None
    start = max(PF_SWING, n - PF_LOOKBACK_BREAK - 1)
    for i in range(n - 3, start - 1, -1):
        window = candles[i - PF_SWING : i]
        if len(window) < PF_SWING:
            continue
        swing_low = min(b["l"] for b in window)
        swing_high = max(b["h"] for b in window)
        b = candles[i]
        if b["c"] < swing_low and b["l"] < swing_low:
            after = candles[i + 1 : last_i + 1]
            if len(after) < 2:
                continue
            retest_high = max(x["h"] for x in after)
            if retest_high < swing_low * 0.999:
                continue
            if not (fail["c"] < swing_low and fail["c"] < fail["o"]):
                continue
            tick = TICK[sym]
            trig = round_tick(min(fail["l"], swing_low) - tick, sym, "down")
            sl = round_tick(max(retest_high, fail["h"]) + tick, sym, "up")
            if mark <= trig:
                continue
            sz = size_order(sym, trig, sl)
            if not sz:
                continue
            found = {
                "kind": "pullback_fail",
                "side": "short",
                "trigger": trig,
                "sl": sl,
                "tp": _tp("short", trig, sl, sym),
                "qty": sz["qty"],
                "leverage": sz["leverage"],
                "risk_usd": sz["risk_usd"],
                "notional": sz["notional"],
                "margin_usd": sz["margin_usd"],
                "rr": MIN_RR,
                "swing": swing_low,
                "break_t": candles[i]["t"],
                "expire_h": PF_EXPIRE_H,
                "invalidate": "closed_through_sl_or_expire_or_mark_through",
            }
            break
        if b["c"] > swing_high and b["h"] > swing_high:
            after = candles[i + 1 : last_i + 1]
            if len(after) < 2:
                continue
            retest_low = min(x["l"] for x in after)
            if retest_low > swing_high * 1.001:
                continue
            if not (fail["c"] > swing_high and fail["c"] > fail["o"]):
                continue
            tick = TICK[sym]
            trig = round_tick(max(fail["h"], swing_high) + tick, sym, "up")
            sl = round_tick(min(retest_low, fail["l"]) - tick, sym, "down")
            if mark >= trig:
                continue
            sz = size_order(sym, trig, sl)
            if not sz:
                continue
            found = {
                "kind": "pullback_fail",
                "side": "long",
                "trigger": trig,
                "sl": sl,
                "tp": _tp("long", trig, sl, sym),
                "qty": sz["qty"],
                "leverage": sz["leverage"],
                "risk_usd": sz["risk_usd"],
                "notional": sz["notional"],
                "margin_usd": sz["margin_usd"],
                "rr": MIN_RR,
                "swing": swing_high,
                "break_t": candles[i]["t"],
                "expire_h": PF_EXPIRE_H,
                "invalidate": "closed_through_sl_or_expire_or_mark_through",
            }
            break
    if not found:
        return None
    side = found.pop("side")
    return {"kind": "pullback_fail", "sides": {side: found}}


def build_plans_for_symbol(
    sym: str,
    candles_1h_incl_forming: list,
    candles_4h_incl_forming: list,
    mark: float,
) -> tuple[dict, str]:
    if sym not in SYMBOLS:
        return {}, f"{sym} not in scope"
    c1 = closed_only(candles_1h_incl_forming)
    c4 = closed_only(candles_4h_incl_forming)
    if len(c1) < 16:
        return {}, "insufficient closed 1H bars"
    ref4 = c4[-1]["c"] if c4 else None

    pf = detect_pullback_fail(sym, c1, mark)
    if pf and pf.get("sides"):
        return pf["sides"], f"{sym} pullback_fail armed"

    comp = detect_compression(sym, c1, ref4)
    if comp and comp.get("sides"):
        return (
            comp["sides"],
            f"{sym} compression box armed ({comp['meta']['length']} bars, width={comp['meta']['width']*100:.2f}%)",
        )

    if len(c1) >= 6:
        box = c1[-6:]
        hi, lo = max(b["h"] for b in box), min(b["l"] for b in box)
        w = width_pct(hi, lo) * 100
        return {}, (
            f"{sym} no structure: last6 1H width={w:.2f}% "
            f"(need≤{COMPRESS_MAX_WIDTH[sym]*100:.2f}%+vol shrink) "
            f"and no closed-bar pullback-fail; mark={mark}"
        )
    return {}, f"{sym} no structure"

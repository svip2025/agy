"""RULES_v2026-11-21.2 — structure entries, 10x slot stops, staged stop trail."""
from __future__ import annotations
import datetime as dt
import math
import os
import re
from typing import Any

from bot.paths import RULES_DIR

VERSION = "RULES_v2026-11-21.2"
RULES_PATH = os.path.join(RULES_DIR, "RULES_v2026-11-21.2.md")
SYMBOLS = ("BTCUSDC", "ETHUSDC")

# Risk — user 2026-11-21 (10x / 50% slot-stop). Entry triggers remain structural.
BASE_PRINCIPAL = 5000.0
N_SLOTS = 5
SLOT_USDC = 1000.0  # fixed; profits do not auto-expand
MAX_LEVERAGE = 20  # hard ceiling; this version does not use more than FIXED_LEVERAGE
FIXED_LEVERAGE = 10  # always 10x; no longer back-solved from structure distance
SLOT_LOSS_PCT = 0.50  # max loss as fraction of slot margin
LOSS_CAP = SLOT_USDC * SLOT_LOSS_PCT  # 500 USDC
STOP_PCT = SLOT_LOSS_PCT / FIXED_LEVERAGE  # 5% price distance at 10x
MIN_RR = 2.0

# Staged stop trail — user 2026-11-21 (RULES_v2026-11-21.2). New entries only.
TRAIL_RULES = "RULES_v2026-11-21.2"
FEE_ROUND_TRIP_PCT = 0.0008  # ~bilateral taker 0.04%+0.04%
TRAIL_T1_R = 1.0
TRAIL_T2_R = 1.5
TRAIL_RETRACE_R = 0.3
TRAIL_MARK_MAX_ABS_R = 5.0  # reject non-price samples (e.g. premium-index klines)
SHANGHAI = dt.timezone(dt.timedelta(hours=8))
# Grandfathered opens that must never be trailed (algo ids + fill/protect fingerprint).
LEGACY_OPENS = (
    {
        "symbol": "BTCUSDC",
        "side": "short",
        "entry": 58896.0,
        "sl": 62392.6,
        "tp": 51920.8,
        "sl_algo": 1000000295376202,
        "tp_algo": 1000000295376208,
    },
    {
        "symbol": "ETHUSDC",
        "side": "short",
        "entry": 1625.54,
        "sl": 1759.67,
        "tp": 1360.16,
        "sl_algo": 1000000295296292,
        "tp_algo": 1000000295296298,
    },
)

COMPRESS_MAX_WIDTH = {"BTCUSDC": 0.0090, "ETHUSDC": 0.0130}
COMPRESS_VOL_RATIO = 0.70
COMPRESS_MIN_BARS = 6
COMPRESS_MAX_BARS = 10
COMPRESS_EXPIRE_H = 12
PF_EXPIRE_H = 8
PF_LOOKBACK_BREAK = 20
PF_SWING = 8
# 4H volatility regime gate: fixed 5% stop sits inside noise when 4H ATR14% > 3.0%.
REGIME_4H_ATR_BARS = 14
REGIME_4H_MAX_ATR_PCT = 0.030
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


def stops_from_trigger(sym: str, side: str, trigger: float) -> tuple[float, float]:
    """Stop and 2R target from the trigger. SL is 5% of price (50% of 10x margin), not a structure invalidation level."""
    raw = float(trigger) * STOP_PCT
    if side == "long":
        sl = round_tick(trigger - raw, sym, "down")
        tp = round_tick(trigger + MIN_RR * (trigger - sl), sym)
    else:
        sl = round_tick(trigger + raw, sym, "up")
        tp = round_tick(trigger - MIN_RR * (sl - trigger), sym)
    # fmt_price strips binary float artifacts so plan levels match order prices.
    return float(fmt_price(sl, sym)), float(fmt_price(tp, sym))


def slot_usdc_for_balance(balance: float | None) -> float:
    """Per-slot margin = 1/N_SLOTS (1/5) of current balance; falls back to SLOT_USDC if None."""
    if balance is None:
        return SLOT_USDC
    b = float(balance)
    if b <= 0:
        return 0.0
    return b / float(N_SLOTS)


def size_order(sym: str, entry: float, sl: float, slot_usdc: float | None = None) -> dict[str, Any] | None:
    """Size one slot at fixed 10x: qty = floor(slot_usdc * 10 / entry), loss at SL ≤ 50% of slot_usdc."""
    if entry <= 0:
        return None
    dist = abs(entry - sl)
    if dist <= 0:
        return None
    slot = SLOT_USDC if slot_usdc is None else float(slot_usdc)
    if slot <= 0:
        return None
    loss_cap = slot * SLOT_LOSS_PCT
    lev = int(min(MAX_LEVERAGE, FIXED_LEVERAGE))
    qty = floor_qty(slot * lev / entry, sym)
    # Tick-rounded SL can make qty * dist slightly exceed loss_cap; shrink one step at a time.
    step = QTY_STEP[sym]
    while qty >= MIN_QTY[sym] and qty * dist > loss_cap:
        qty = floor_qty(qty - step, sym)
    if qty < MIN_QTY[sym] or qty * entry < MIN_NOTIONAL[sym]:
        return None
    actual_loss = qty * dist
    if actual_loss > loss_cap:
        return None
    notional = qty * entry
    margin = notional / lev if lev else notional
    if margin > slot * 1.001:
        qty = floor_qty(slot * lev / entry, sym)
        while qty >= MIN_QTY[sym] and qty * dist > loss_cap:
            qty = floor_qty(qty - step, sym)
        if qty < MIN_QTY[sym] or qty * entry < MIN_NOTIONAL[sym]:
            return None
        actual_loss = qty * dist
        if actual_loss > loss_cap:
            return None
        notional = qty * entry
        margin = notional / lev
    return {
        "qty": qty,
        "leverage": lev,
        "risk_usd": round(actual_loss, 4),
        "notional": round(notional, 4),
        "margin_usd": round(margin, 4),
        "slot_usdc": round(slot, 4),
        "loss_cap": round(loss_cap, 4),
        "tp_dist": MIN_RR * dist,
        "stop_pct": STOP_PCT,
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


def detect_compression(sym: str, candles: list[dict], ref_4h_close: float | None = None, slot_usdc: float | None = None) -> dict | None:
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
    short_trig = round_tick(lo - tick, sym, "down")
    plans = {}
    for side, trig in (("long", long_trig), ("short", short_trig)):
        sl, tp = stops_from_trigger(sym, side, trig)
        sz = size_order(sym, trig, sl, slot_usdc=slot_usdc)
        if not sz:
            continue
        plans[side] = {
            "kind": "compression",
            "trigger": trig,
            "sl": sl,
            "tp": tp,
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


def detect_pullback_fail(sym: str, candles: list[dict], mark: float, slot_usdc: float | None = None) -> dict | None:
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
            sl, tp = stops_from_trigger(sym, "short", trig)
            if mark <= trig:
                continue
            sz = size_order(sym, trig, sl, slot_usdc=slot_usdc)
            if not sz:
                continue
            found = {
                "kind": "pullback_fail",
                "side": "short",
                "trigger": trig,
                "sl": sl,
                "tp": tp,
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
            sl, tp = stops_from_trigger(sym, "long", trig)
            if mark >= trig:
                continue
            sz = size_order(sym, trig, sl, slot_usdc=slot_usdc)
            if not sz:
                continue
            found = {
                "kind": "pullback_fail",
                "side": "long",
                "trigger": trig,
                "sl": sl,
                "tp": tp,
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


def atr_pct_4h(candles_4h: list[dict], period: int = REGIME_4H_ATR_BARS) -> float | None:
    """Mean 4H True Range over the last `period` closed bars divided by latest 4H close."""
    if len(candles_4h) < period + 1:
        return None
    last_c = candles_4h[-1]["c"]
    if last_c <= 0:
        return None
    trs = []
    for i in range(len(candles_4h) - period, len(candles_4h)):
        h, l, pc = candles_4h[i]["h"], candles_4h[i]["l"], candles_4h[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return (sum(trs) / len(trs)) / last_c


def regime_allows_entry(candles_4h: list[dict]) -> tuple[bool, str]:
    """Block new entries when 4H volatility is too high for the fixed 5% slot stop."""
    a4 = atr_pct_4h(candles_4h)
    if a4 is not None and a4 > REGIME_4H_MAX_ATR_PCT:
        return False, f"4H ATR14={a4*100:.2f}%>{REGIME_4H_MAX_ATR_PCT*100:.2f}%"
    return True, ""


def build_plans_for_symbol(
    sym: str,
    candles_1h_incl_forming: list,
    candles_4h_incl_forming: list,
    mark: float,
    slot_usdc: float | None = None,
) -> tuple[dict, str]:
    if sym not in SYMBOLS:
        return {}, f"{sym} not in scope"
    c1 = closed_only(candles_1h_incl_forming)
    c4 = closed_only(candles_4h_incl_forming)
    if len(c1) < 16:
        return {}, "insufficient closed 1H bars"
    ok_regime, regime_note = regime_allows_entry(c4)
    if not ok_regime:
        return {}, f"{sym} regime blocked: {regime_note}; mark={mark}"
    ref4 = c4[-1]["c"] if c4 else None

    pf = detect_pullback_fail(sym, c1, mark, slot_usdc=slot_usdc)
    if pf and pf.get("sides"):
        return pf["sides"], f"{sym} pullback_fail armed"

    comp = detect_compression(sym, c1, ref4, slot_usdc=slot_usdc)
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


# --- Staged stop trail (RULES_v2026-11-21.2) ---------------------------------

_RULE_VER_RE = re.compile(r"^RULES_v(\d{4})-(\d{2})-(\d{2})\.(\d+)$")
_TRAIL_MIN_VERSION = (2026, 11, 21, 2)


def _parse_rule_version(version) -> tuple[int, int, int, int] | None:
    if not version:
        return None
    m = _RULE_VER_RE.match(str(version).strip())
    if not m:
        return None
    return tuple(int(g) for g in m.groups())


def rules_enable_trail(version) -> bool:
    """Only positions frozen under 21.2+ get the staged trail. Missing/older versions do not."""
    parsed = _parse_rule_version(version)
    if parsed is None:
        return False
    return parsed >= _TRAIL_MIN_VERSION


def _px_close(a, b, tick: float) -> bool:
    try:
        return abs(float(a) - float(b)) <= max(tick, 0.0) * 0.6 + 1e-12
    except (TypeError, ValueError):
        return False


def is_legacy_open(sym: str, side: str, entry=None, sl=None, tp=None, algo_ids=None) -> bool:
    """True for the grandfathered BTC/ETH shorts that must never be trailed or repriced."""
    ids = {int(x) for x in (algo_ids or []) if x is not None}
    for row in LEGACY_OPENS:
        if row["symbol"] != sym or row["side"] != side:
            continue
        if row["sl_algo"] in ids or row["tp_algo"] in ids:
            return True
        tick = TICK.get(sym, 0.01)
        if entry is not None and sl is not None:
            if _px_close(entry, row["entry"], tick) and _px_close(sl, row["sl"], tick):
                return True
        if entry is not None and tp is not None:
            if _px_close(entry, row["entry"], tick) and _px_close(tp, row["tp"], tick):
                return True
    return False


def r_distance(entry: float, initial_sl: float) -> float:
    return abs(float(entry) - float(initial_sl))


def favorable_r(side: str, entry: float, price: float, r_dist: float) -> float:
    if r_dist <= 0:
        return 0.0
    entry, price = float(entry), float(price)
    if side == "short":
        return (entry - price) / r_dist
    return (price - entry) / r_dist


def fee_buffer(sym: str, entry: float) -> float:
    raw = abs(float(entry)) * FEE_ROUND_TRIP_PCT
    return max(raw, TICK[sym])


def _tick_favorable(px: float, sym: str, side: str) -> float:
    mode = "down" if side == "short" else "up"
    return float(fmt_price(round_tick(px, sym, mode), sym))


def breakeven_sl(sym: str, side: str, entry: float) -> float:
    buf = fee_buffer(sym, entry)
    if side == "short":
        return _tick_favorable(float(entry) - buf, sym, side)
    return _tick_favorable(float(entry) + buf, sym, side)


def lock_1r_sl(sym: str, side: str, entry: float, r_dist: float) -> float:
    if side == "short":
        return _tick_favorable(float(entry) - float(r_dist), sym, side)
    return _tick_favorable(float(entry) + float(r_dist), sym, side)


def sl_is_tighter(side: str, new_sl: float, old_sl: float | None) -> bool:
    if old_sl is None:
        return True
    if side == "short":
        return float(new_sl) < float(old_sl) - 1e-12
    return float(new_sl) > float(old_sl) + 1e-12


def sl_through_mark(side: str, sl: float, mark: float) -> bool:
    if side == "long":
        return float(mark) <= float(sl)
    return float(mark) >= float(sl)


def shanghai_day(ts=None) -> str:
    if ts is None:
        t = dt.datetime.now(SHANGHAI)
    elif isinstance(ts, str):
        t = dt.datetime.fromisoformat(ts)
        if t.tzinfo is None:
            t = t.replace(tzinfo=SHANGHAI)
        else:
            t = t.astimezone(SHANGHAI)
    elif isinstance(ts, dt.datetime):
        t = ts if ts.tzinfo is not None else ts.replace(tzinfo=SHANGHAI)
        t = t.astimezone(SHANGHAI)
    else:
        t = dt.datetime.fromtimestamp(float(ts), SHANGHAI)
    return t.date().isoformat()


def init_trail(side: str, entry: float, initial_sl: float, mark: float | None = None, day: str | None = None) -> dict:
    r = r_distance(entry, initial_sl)
    trail = {
        "stage": "none",
        "r_dist": r,
        "mfe_r": 0.0,
        "mfe_px": float(entry),
        "day": day or shanghai_day(),
        "day_ext": None,
        "hit_1r": False,
        "hit_15r": False,
    }
    if mark is not None:
        trail = update_trail_extremes(trail, side, entry, mark, r, day=trail["day"])
    return trail


def trail_mark_usable(side: str, entry: float, mark, r_dist: float) -> bool:
    """True when mark looks like a price, not a premium-index or other non-price sample."""
    try:
        mark = float(mark)
    except (TypeError, ValueError):
        return False
    if mark <= 0:
        return False
    return abs(favorable_r(side, entry, mark, r_dist)) <= TRAIL_MARK_MAX_ABS_R + 1e-12


def update_trail_extremes(trail: dict, side: str, entry: float, mark: float, r_dist: float, day: str | None = None) -> dict:
    """Update MFE and Asia/Shanghai day extreme from a mark (and optional day key).

    Samples with mark <= 0 or |favorable_r| > 5R are ignored for MFE, hit
    flags, and day_ext (day rollover still applies).
    """
    out = dict(trail or {})
    today = day or shanghai_day()
    if out.get("day") != today:
        out["day"] = today
        out["day_ext"] = None
    try:
        mark = float(mark)
    except (TypeError, ValueError):
        out["r_dist"] = r_dist
        return out
    if not trail_mark_usable(side, entry, mark, r_dist):
        out["r_dist"] = r_dist
        return out
    fav = favorable_r(side, entry, mark, r_dist)
    prev_mfe = float(out.get("mfe_r") or 0.0)
    if fav > prev_mfe:
        out["mfe_r"] = fav
        out["mfe_px"] = mark
    ext = out.get("day_ext")
    if ext is None:
        out["day_ext"] = mark
    elif side == "short":
        out["day_ext"] = min(float(ext), mark)
    else:
        out["day_ext"] = max(float(ext), mark)
    if fav >= TRAIL_T1_R - 1e-12:
        out["hit_1r"] = True
    if fav >= TRAIL_T2_R - 1e-12:
        out["hit_15r"] = True
    out["r_dist"] = r_dist
    return out


def fold_mark_prices(trail: dict, side: str, entry: float, r_dist: float, marks, day: str | None = None) -> dict:
    out = dict(trail or {})
    for m in marks or []:
        if m is None:
            continue
        out = update_trail_extremes(out, side, entry, float(m), r_dist, day=day)
    return out


def day_extreme_is_1r(side: str, entry: float, day_ext, r_dist: float) -> bool:
    if day_ext is None or r_dist <= 0:
        return False
    return favorable_r(side, entry, float(day_ext), r_dist) >= TRAIL_T1_R - 1e-12


def retrace_from_day_ext(side: str, mark: float, day_ext, r_dist: float) -> bool:
    """True when mark has given back more than 0.3R from the Shanghai-day extreme."""
    if day_ext is None or r_dist <= 0:
        return False
    if side == "short":
        return float(mark) > float(day_ext) + TRAIL_RETRACE_R * r_dist
    return float(mark) < float(day_ext) - TRAIL_RETRACE_R * r_dist


def evaluate_trail(
    sym: str,
    side: str,
    entry: float,
    initial_sl: float,
    current_sl: float | None,
    mark: float,
    trail: dict | None,
    day: str | None = None,
) -> dict:
    """Pure decision: whether to tighten the stop, and to which stage.

    Never loosens. Skips a candidate that is already through the mark.
    """
    r_dist = r_distance(entry, initial_sl)
    st = update_trail_extremes(trail or init_trail(side, entry, initial_sl, mark, day=day),
                               side, entry, mark, r_dist, day=day)
    tick = TICK[sym]
    reason = "none"
    target = "none"
    desired = None
    if st.get("hit_15r") or (
        float(st.get("mfe_r") or 0.0) >= TRAIL_T1_R - 1e-12
        and day_extreme_is_1r(side, entry, st.get("day_ext"), r_dist)
        and retrace_from_day_ext(side, mark, st.get("day_ext"), r_dist)
    ):
        target = "lock1r"
        desired = lock_1r_sl(sym, side, entry, r_dist)
        reason = "1.5R" if st.get("hit_15r") else "retrace_1.0R"
    elif st.get("hit_1r"):
        target = "be"
        desired = breakeven_sl(sym, side, entry)
        reason = "1.0R_be"
    result = {
        "target": target,
        "desired_sl": desired,
        "reason": reason,
        "trail": st,
        "r_dist": r_dist,
        "action": None,
        "skip": None,
    }
    if target == "none" or desired is None:
        return result
    if current_sl is not None and _px_close(current_sl, desired, tick):
        result["skip"] = "already_at_level"
        result["trail"] = {**st, "stage": target}
        return result
    if not sl_is_tighter(side, desired, current_sl):
        result["skip"] = "not_tighter"
        return result
    if sl_through_mark(side, desired, mark):
        result["skip"] = "through_mark"
        return result
    result["action"] = target
    return result

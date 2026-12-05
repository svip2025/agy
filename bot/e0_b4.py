"""E0 + B4 two-book strategy rules (synced from sibling grok twobook research).

Book A — E0 (E0_comp_X1_ch3):
  - Entry: closed-1H compression breakout (Entry A only, OCO dual-side STOP_MARKET).
  - Initial SL: opposite box edge +/- 1 tick, capped at 5% from trigger.
  - Fixed TP: none (trail-only).
  - Exit: 4H Wilder ATR(14) * 3.0 Chandelier trailing stop updated on closed 1H bars.

Book B — B4 (independent slow trend book):
  - Direction (DIR): complete UTC 1D close vs EMA20(1D), EMA20(1D) slope vs 5 complete
    days prior, and closed 4H close vs EMA50(4H).
  - Entry (PB): on closed 4H bar, close breaks prior 4H extreme and at least one of the
    last 6 closed 4H bars (inclusive) touched EMA20(4H); executes at next 1H open.
  - Initial SL: fixed 5% adverse from actual entry price (outward tick rounding).
  - Fixed TP: none.
  - Exit (D1CH): updated strictly on complete UTC 1D closes as hh/ll_since_entry -/+ 3 *
    Wilder ATR14(1D) (outward tick rounding), monotonic tightening, effective next 1H open.
  - Cooldown: 6 full 4H bars per (symbol, side) after exit.

All functions are strictly causal (zero lookahead) and reuse bot.rules exchange filters
and fixed-slot sizing (10x, 1000 USDC slot margin, 500 USDC max initial loss).
"""
from __future__ import annotations

import bisect
import math
import os
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Any

from bot import rules as R
from bot.paths import RULES_DIR

VERSION = "E0+B4"
RULES_PATH = os.path.join(RULES_DIR, "E0_B4.md")

HOUR_MS = 3_600_000
FOUR_H_MS = 4 * HOUR_MS
DAY_MS = 24 * HOUR_MS

E0_CHAND_M = 3.0
E0_ATR_PERIOD = 14
B4_STOP_PCT = Decimal("0.05")
B4_D1CH_M = 3.0
B4_COOLDOWN_4H_BARS = 6


# ---------------------------------------------------------------------------
# Causal indicators (4H / complete UTC 1D)
# ---------------------------------------------------------------------------

def aggregate_daily_from_4h(c4: list[dict]) -> list[dict]:
    """Build strictly completed UTC 1D bars from closed 4H bars (6 contiguous bars/day).

    Incomplete UTC days (< 6 contiguous 00/04/08/12/16/20 UTC bars) are omitted so there
    is zero lookahead.
    """
    by_day: dict[int, list[dict]] = {}
    for b in c4:
        t = b.get("t")
        if t is None:
            continue
        day_t = (int(t) // DAY_MS) * DAY_MS
        by_day.setdefault(day_t, []).append(b)
    out: list[dict] = []
    for day_t in sorted(by_day):
        grp = sorted(by_day[day_t], key=lambda x: int(x["t"]))
        if len(grp) != 6:
            continue
        expected = [day_t + i * FOUR_H_MS for i in range(6)]
        if [int(x["t"]) for x in grp] != expected:
            continue
        if any(
            int(x.get("close_t", int(x["t"]) + FOUR_H_MS - 1)) != int(x["t"]) + FOUR_H_MS - 1
            for x in grp
        ):
            continue
        out.append(
            {
                "t": day_t,
                "close_t": day_t + DAY_MS - 1,
                "o": float(grp[0]["o"]),
                "h": max(float(x["h"]) for x in grp),
                "l": min(float(x["l"]) for x in grp),
                "c": float(grp[-1]["c"]),
                "v": sum(float(x["v"]) for x in grp),
            }
        )
    return out


def ema_series(bars: list[dict], period: int) -> list[float | None]:
    """Causal EMA seeded by SMA(period) of close."""
    n = len(bars)
    out: list[float | None] = [None] * n
    if period < 1 or n < period:
        return out
    out[period - 1] = sum(float(bars[i]["c"]) for i in range(period)) / period
    alpha = 2.0 / (period + 1.0)
    for i in range(period, n):
        prev = out[i - 1]
        assert prev is not None
        out[i] = prev + alpha * (float(bars[i]["c"]) - prev)
    return out


def atr_wilder_series(candles: list[dict], period: int = 14) -> list[float | None]:
    """Wilder's RMA ATR(period) seeded by SMA(period) of True Range."""
    n = len(candles)
    if n < period or period < 1:
        return [None] * n
    trs: list[float] = []
    prev_c: float | None = None
    for b in candles:
        h, l, c = float(b["h"]), float(b["l"]), float(b["c"])
        if prev_c is None:
            tr = h - l
        else:
            tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
        trs.append(tr)
        prev_c = c
    out: list[float | None] = [None] * n
    atr = sum(trs[:period]) / period
    out[period - 1] = atr
    for i in range(period, n):
        atr = (atr * (period - 1) + trs[i]) / period
        out[i] = atr
    return out


# ---------------------------------------------------------------------------
# Book A — E0 (Compression breakout + structure SL capped at 5% + 4H Chandelier 3x)
# ---------------------------------------------------------------------------

def cap_sl_from_trigger(sym: str, side: str, trigger: float) -> float:
    """Hard-cap stop: 5% of trigger rounded away from entry (adverse)."""
    raw = float(trigger) * R.STOP_PCT
    if side == "long":
        sl = R.round_tick(trigger - raw, sym, "down")
    else:
        sl = R.round_tick(trigger + raw, sym, "up")
    return float(R.fmt_price(sl, sym))


def sl_is_adverse(sym: str, side: str, trigger: float, sl: float) -> bool:
    """True when sl is at least 1 tick on the adverse side of trigger."""
    tick = R.TICK[sym]
    if side == "long":
        return float(sl) <= float(trigger) - tick + 1e-12
    return float(sl) >= float(trigger) + tick - 1e-12


def struct_sl_compression(sym: str, side: str, box_high: float, box_low: float) -> float:
    """Invalidation 1 tick outside the opposite compression box edge."""
    tick = R.TICK[sym]
    if side == "long":
        sl = R.round_tick(float(box_low) - tick, sym, "down")
    else:
        sl = R.round_tick(float(box_high) + tick, sym, "up")
    return float(R.fmt_price(sl, sym))


def apply_sl_cap(sym: str, side: str, trigger: float, struct_sl: float) -> float | None:
    """Actual initial SL: structure invalidation clipped to <= 5% from trigger."""
    if not sl_is_adverse(sym, side, trigger, struct_sl):
        return None
    cap = cap_sl_from_trigger(sym, side, trigger)
    sl = max(float(struct_sl), float(cap)) if side == "long" else min(float(struct_sl), float(cap))
    sl = float(R.fmt_price(sl, sym))
    if not sl_is_adverse(sym, side, trigger, sl):
        return None
    return sl


def find_compression_box(sym: str, candles: list[dict], ref_4h_close: float | None = None) -> dict | None:
    """Find the narrowest qualifying closed-1H compression box (length 6..10)."""
    n = len(candles)
    if n < R.COMPRESS_MIN_BARS * 2 or sym not in R.COMPRESS_MAX_WIDTH:
        return None
    max_w = R.COMPRESS_MAX_WIDTH[sym]
    best = None
    for length in range(R.COMPRESS_MIN_BARS, min(R.COMPRESS_MAX_BARS, n // 2) + 1):
        box = candles[-length:]
        prev = candles[-2 * length : -length]
        if len(prev) < length:
            continue
        hi = max(b["h"] for b in box)
        lo = min(b["l"] for b in box)
        w = R.width_pct(hi, lo)
        if w > max_w:
            continue
        v_box = sum(b["v"] for b in box) / length
        v_prev = sum(b["v"] for b in prev) / length
        if v_prev <= 0 or v_box > R.COMPRESS_VOL_RATIO * v_prev:
            continue
        mid = (hi + lo) / 2.0
        if ref_4h_close and abs(mid - ref_4h_close) / ref_4h_close > 0.03:
            continue
        cand = {"length": length, "high": hi, "low": lo, "width": w, "v_ratio": v_box / v_prev}
        if best is None or cand["width"] < best["width"]:
            best = cand
    return best


def detect_e0_compression(
    sym: str,
    candles_1h_closed: list[dict],
    ref_4h_close: float | None = None,
    slot_usdc: float | None = None,
) -> dict | None:
    """E0 entry plan: compression box dual-side STOP_MARKET, structure SL (<=5%), no fixed TP."""
    best = find_compression_box(sym, candles_1h_closed, ref_4h_close)
    if not best:
        return None
    hi, lo = best["high"], best["low"]
    tick = R.TICK[sym]
    long_trig = R.round_tick(hi + tick, sym, "up")
    short_trig = R.round_tick(lo - tick, sym, "down")
    plans: dict[str, dict[str, Any]] = {}
    for side, trig in (("long", long_trig), ("short", short_trig)):
        struct_sl = struct_sl_compression(sym, side, hi, lo)
        sl = apply_sl_cap(sym, side, trig, struct_sl)
        if sl is None:
            continue
        sz = R.size_order(sym, trig, sl, slot_usdc=slot_usdc)
        if not sz:
            continue
        plans[side] = {
            "kind": "compression",
            "trigger": trig,
            "sl": sl,
            "tp": None,
            "qty": sz["qty"],
            "leverage": sz["leverage"],
            "risk_usd": sz["risk_usd"],
            "notional": sz["notional"],
            "margin_usd": sz["margin_usd"],
            "rr": None,
            "struct_sl": struct_sl,
            "cap_sl": cap_sl_from_trigger(sym, side, trig),
            "tp_source": "trail_only",
            "box_high": hi,
            "box_low": lo,
            "box_bars": best["length"],
            "expire_h": R.COMPRESS_EXPIRE_H,
            "invalidate": "box_expand_or_opposite_fill_or_expire",
        }
    if not plans:
        return None
    return {"kind": "compression", "meta": best, "sides": plans}


def compute_e0_chandelier_sl(
    sym: str,
    side: str,
    current_sl: float,
    mark: float,
    hh_since_entry: float,
    ll_since_entry: float,
    atr4h_val: float | None,
    chand_m: float = E0_CHAND_M,
) -> tuple[float | None, str]:
    """Compute tighter 4H Chandelier trailing SL for E0.

    Never loosens; skips candidates already through current mark (bar close).
    """
    if atr4h_val is None or atr4h_val <= 0:
        return None, "none"
    if side == "long":
        cand = float(R.fmt_price(R.round_tick(hh_since_entry - float(chand_m) * atr4h_val, sym, "down"), sym))
    else:
        cand = float(R.fmt_price(R.round_tick(ll_since_entry + float(chand_m) * atr4h_val, sym, "up"), sym))
    if not R.sl_is_tighter(side, cand, current_sl):
        return None, "none"
    if R.sl_through_mark(side, cand, mark):
        return None, "none"
    return cand, f"chand_m{chand_m:g}"


# ---------------------------------------------------------------------------
# Book B — B4 (DIR + PB + fixed 5% initial SL + D1CH daily Chandelier)
# ---------------------------------------------------------------------------

def outward_tick(sym: str, side: str, raw: Decimal | float) -> float:
    """Round stop away from entry (floor for long, ceil for short) using exact Decimal."""
    tick = Decimal(str(R.TICK[sym]))
    mode = ROUND_FLOOR if side == "long" else ROUND_CEILING
    return float((Decimal(str(raw)) / tick).to_integral_value(rounding=mode) * tick)


def b4_initial_stop(sym: str, side: str, entry: float) -> float:
    """B4 initial stop: fixed 5% adverse from actual entry price, rounded outward."""
    px = Decimal(str(entry))
    d = 1 if side == "long" else -1
    distance = px * B4_STOP_PCT
    return outward_tick(sym, side, px - d * distance)


def b4_d1ch_sl(
    sym: str,
    side: str,
    hh_since_entry: float,
    ll_since_entry: float,
    atr1d: float,
    m: float = B4_D1CH_M,
) -> float:
    """B4 daily Chandelier candidate stop (outward tick rounding)."""
    raw = (hh_since_entry - float(m) * atr1d) if side == "long" else (ll_since_entry + float(m) * atr1d)
    return outward_tick(sym, side, raw)


def b4_next_eligible(exit_ms: int) -> int:
    """Earliest 1H open ms eligible for re-entry on the same (symbol, side): 6 full 4H bars."""
    return (int(exit_ms) + FOUR_H_MS - 1) // FOUR_H_MS * FOUR_H_MS + B4_COOLDOWN_4H_BARS * FOUR_H_MS


def pb_trigger(bars_4h: list[dict], ema20_4h: list[float | None], i: int, d: int) -> bool:
    """4H pullback-continuation trigger on closed 4H bar index i in direction d (+1 / -1).

    Requires:
      - i >= 5
      - bar[i].close breaks bar[i-1].high (long) or bar[i-1].low (short)
      - at least one bar in i-5..i (inclusive) touched EMA20(4H) (low <= ema20 for long;
        high >= ema20 for short).
    """
    extreme, touch = ("h", "l") if d == 1 else ("l", "h")
    return (
        i >= 5
        and d * bars_4h[i]["c"] > d * bars_4h[i - 1][extreme]
        and any(
            ema20_4h[j] is not None and d * (bars_4h[j][touch] - ema20_4h[j]) <= 0
            for j in range(i - 5, i + 1)
        )
    )


class B4MarketContext:
    """Strictly causal 4H / complete-UTC-1D context for B4 on one symbol."""

    def __init__(self, c4: list[dict]):
        self.c4 = sorted(
            (
                {
                    "t": int(b["t"]),
                    "close_t": int(b.get("close_t", int(b["t"]) + FOUR_H_MS - 1)),
                    "o": float(b["o"]),
                    "h": float(b["h"]),
                    "l": float(b["l"]),
                    "c": float(b["c"]),
                    "v": float(b["v"]),
                }
                for b in c4
            ),
            key=lambda x: x["close_t"],
        )
        self.d1 = aggregate_daily_from_4h(self.c4)
        self.c4_close_ts = [b["close_t"] for b in self.c4]
        self.d1_close_ts = [b["close_t"] for b in self.d1]

        self.ema20_4h = ema_series(self.c4, 20)
        self.ema50_4h = ema_series(self.c4, 50)
        self.ema20_1d = ema_series(self.d1, 20)
        self.atr14_1d = atr_wilder_series(self.d1, 14)

    def asof_4h_index(self, asof_close_ms: int) -> int:
        return bisect.bisect_right(self.c4_close_ts, asof_close_ms) - 1

    def asof_1d_index(self, asof_close_ms: int) -> int:
        return bisect.bisect_right(self.d1_close_ts, asof_close_ms) - 1

    def just_closed_4h(self, bar_close_ms: int) -> int | None:
        idx = self.asof_4h_index(bar_close_ms)
        if idx >= 0 and self.c4_close_ts[idx] == bar_close_ms:
            return idx
        return None

    def just_closed_1d(self, bar_close_ms: int) -> int | None:
        idx = self.asof_1d_index(bar_close_ms)
        if idx >= 0 and self.d1_close_ts[idx] == bar_close_ms:
            return idx
        return None

    def direction_dir(self, asof_close_ms: int) -> int:
        """B4 DIR filter: +1 (long), -1 (short), 0 (flat)."""
        i = self.asof_4h_index(asof_close_ms)
        j = self.asof_1d_index(asof_close_ms)
        if i < 0 or j < 5:
            return 0
        e50_4h = self.ema50_4h[i]
        e20_1d = self.ema20_1d[j]
        e20_1d_prev5 = self.ema20_1d[j - 5]
        if e50_4h is None or e20_1d is None or e20_1d_prev5 is None:
            return 0
        c4_close = self.c4[i]["c"]
        d1_close = self.d1[j]["c"]
        if d1_close > e20_1d and e20_1d > e20_1d_prev5 and c4_close > e50_4h:
            return 1
        if d1_close < e20_1d and e20_1d < e20_1d_prev5 and c4_close < e50_4h:
            return -1
        return 0

    def signal_b4(self, asof_close_ms: int) -> int:
        """Return +1 / -1 if a 4H bar just closed at asof_close_ms and DIR+PB fires."""
        i = self.just_closed_4h(asof_close_ms)
        if i is None:
            return 0
        d = self.direction_dir(asof_close_ms)
        if not d:
            return 0
        return d if pb_trigger(self.c4, self.ema20_4h, i, d) else 0

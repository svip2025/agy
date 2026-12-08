"""Pure-stdlib 1H H3_crowded_exhaustion cross-sectional signal & barrier planner.

1:1 deterministic port of the validated `1h · PIT Top-50 · Post-Only Maker (0.20 ATR)`
strategy from `bnquant` (365-day OOS Sharpe +2.27, DSR 0.91), using zero third-party
dependencies so it runs natively inside `agy` production daemons.

Core causal invariants (zero lookahead):
  - All rolling baselines (mean / pop-std / ATR) use strictly past closed bars;
  - `ret12_z` normalizes `close[t] - close[t-12]` by `sqrt(12) * ATR14[t-1]`;
  - `funding_z` normalizes `funding_rate(asof <= close_t)` against the lagged 720-hour
    (30-day) hourly backward-aligned funding distribution `[t-720h .. t-1h]`;
  - `PIT Top-50` ranks active symbols strictly by trailing 7-day (168h) quote volume
    and enforces trailing 24h quote volume >= $10,000,000;
  - Dynamic volatility leverage cap ensures per-slot stop loss at `1.5 * ATR` never
    exceeds `max_slot_loss_pct` (default 20% of the 1/5 slot = 4% total account risk),
    eliminating isolated-margin liquidation tail risk on parabolic altcoins.
"""
from __future__ import annotations

import bisect
import math
from typing import Any

from bot import rules as R

VERSION = "H3_EXHAUSTION_1H"
HOUR_MS = 3_600_000
DEFAULT_TOP_N = 50
DEFAULT_MIN_24H_VOL = 10_000_000.0
DEFAULT_MAX_PER_BAR = 2
DEFAULT_PULLBACK_ATR = 0.20
DEFAULT_SL_ATR_MULT = 1.5
DEFAULT_TP_ATR_MULT = 3.0
DEFAULT_MAX_HOLDING_BARS = 12
DEFAULT_MAX_SLOT_LOSS_PCT = 0.20  # 20% of 1/5 slot => <= 4.0% total account risk per trade


def tiered_half_spread_frac(sym: str, pit_rank: int) -> float:
    """Conservative half-spread buffer by dynamic Point-in-Time liquidity tier."""
    s = sym.upper()
    if s in ("BTCUSDT", "ETHUSDT", "BTCUSDC", "ETHUSDC"):
        return 0.00015  # 1.5 bps
    if pit_rank <= 20:
        return 0.00030  # 3.0 bps
    if pit_rank <= 50:
        return 0.00045  # 4.5 bps
    return 0.00065      # 6.5 bps


def asof_backward_value(
    target_ts: int,
    ts_list: list[int],
    val_list: list[float],
    *,
    max_staleness_ms: int | None = None,
) -> float | None:
    """Return latest `val_list[i]` with `ts_list[i] <= target_ts` (strictly causal)."""
    if not ts_list:
        return None
    idx = bisect.bisect_right(ts_list, target_ts) - 1
    if idx < 0:
        return None
    if max_staleness_ms is not None and (target_ts - ts_list[idx]) > max_staleness_ms:
        return None
    v = val_list[idx]
    return v if math.isfinite(v) else None


def align_hourly_funding_series(
    bar_close_ms: int,
    funding_events: list[dict[str, Any]],
    *,
    hours: int = 720,
    max_staleness_ms: int = 24 * HOUR_MS,
) -> list[float | None]:
    """Map settled funding events backward onto `[bar_close_ms - hours*1h .. bar_close_ms]`."""
    if not funding_events:
        return [None] * (hours + 1)
    pairs = sorted(
        (int(e["ts"]), float(e["rate"]))
        for e in funding_events
        if e.get("ts") is not None and e.get("rate") is not None and math.isfinite(float(e["rate"]))
    )
    if not pairs:
        return [None] * (hours + 1)
    ts_list = [p[0] for p in pairs]
    val_list = [p[1] for p in pairs]
    start_ms = bar_close_ms - hours * HOUR_MS
    return [
        asof_backward_value(start_ms + k * HOUR_MS, ts_list, val_list, max_staleness_ms=max_staleness_ms)
        for k in range(hours + 1)
    ]


def causal_zscore_last(seq: list[float | None], window: int) -> float | None:
    """Normalize `seq[-1]` using mean & population std of `seq[-window-1 : -1]` (matches bnquant)."""
    if len(seq) <= window or window < 2:
        return None
    xt = seq[-1]
    if xt is None or not math.isfinite(xt):
        return None
    hist = [float(v) for v in seq[-window - 1 : -1] if v is not None and math.isfinite(v)]
    min_req = max(5, window // 2)
    if len(hist) < min_req:
        return None
    n = len(hist)
    mean = math.fsum(hist) / n
    var = max(0.0, math.fsum(v * v for v in hist) / n - mean * mean)
    std = math.sqrt(var)
    if std <= 1e-12:
        return None
    return (float(xt) - mean) / std


def causal_atr14_pair(bars: list[dict[str, Any]], period: int = 14) -> tuple[float | None, float | None]:
    """Compute `(atr[t], atr[t-1])` via simple moving average of True Range over `period` closed bars."""
    n = len(bars)
    if n < period + 2:
        return None, None
    start = max(0, n - period - 2)
    trs: list[float] = []
    for i in range(start, n):
        h = float(bars[i]["h"])
        l = float(bars[i]["l"])
        prev_c = float(bars[0]["c"]) if i == 0 else float(bars[i - 1]["c"])
        tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
        if not math.isfinite(tr):
            return None, None
        trs.append(tr)
    if len(trs) < period + 1:
        return None, None
    atr_curr = math.fsum(trs[-period:]) / period
    atr_prev = math.fsum(trs[-period - 1 : -1]) / period
    if atr_curr <= 0 or atr_prev <= 0:
        return None, None
    return atr_curr, atr_prev


def evaluate_h3_cross_section(
    snapshots: dict[str, dict[str, Any]],
    *,
    top_n: int = DEFAULT_TOP_N,
    min_24h_vol: float = DEFAULT_MIN_24H_VOL,
    max_per_bar: int = DEFAULT_MAX_PER_BAR,
) -> dict[str, Any]:
    """Evaluate 1H H3_crowded_exhaustion signals across a candidate universe at the latest common closed bar.

    Each `snapshots[sym]` expects:
      - `bars`: list of closed 1h dicts `{t, close_t, o, h, l, c, qv, tbq}` (at least 25 bars, ideally 180)
      - `funding`: list of `{ts, rate}` dicts (past ~30 days)
      - `oi`: list of `{ts, oi}` dicts (recent 1h or 5m OI history)
    """
    latest_closes = [
        int(d["bars"][-1]["close_t"])
        for d in snapshots.values()
        if isinstance(d.get("bars"), list) and len(d["bars"]) >= 25
    ]
    if not latest_closes:
        return {
            "bar_open_ms": 0,
            "bar_close_ms": 0,
            "universe_count": 0,
            "pit_eligible_count": 0,
            "signals": [],
            "radar": [],
        }

    # Majority latest closed 1H timestamp (guards against a stray delisted/halted contract)
    freq: dict[int, int] = {}
    for ct in latest_closes:
        freq[ct] = freq.get(ct, 0) + 1
    ref_close_ms = max(freq.items(), key=lambda kv: (kv[1], kv[0]))[0]
    ref_open_ms = ref_close_ms - HOUR_MS + 1

    prelim: list[dict[str, Any]] = []
    for sym, data in sorted(snapshots.items()):
        bars = data.get("bars") or []
        if len(bars) < 25 or int(bars[-1]["close_t"]) != ref_close_ms:
            continue
        last = bars[-1]
        c_now = float(last["c"])
        o_now = float(last["o"])
        if not (math.isfinite(c_now) and c_now > 0 and math.isfinite(o_now) and o_now > 0):
            continue
        atr_curr, atr_prev = causal_atr14_pair(bars, 14)
        if atr_curr is None or atr_prev is None:
            continue

        qvs = [float(b.get("qv") or 0.0) for b in bars]
        trail_24h = math.fsum(qvs[-24:])
        w7 = min(168, max(10, len(qvs)))
        trail_7d = math.fsum(qvs[-w7:])
        if trail_7d <= 0:
            continue

        prelim.append(
            {
                "symbol": sym,
                "bars": bars,
                "funding": data.get("funding") or [],
                "oi": data.get("oi") or [],
                "open": o_now,
                "high": float(last["h"]),
                "low": float(last["l"]),
                "close": c_now,
                "quote_vol": qvs[-1],
                "taker_buy_quote": float(last.get("tbq") or 0.0),
                "atr": atr_curr,
                "atr_prev": atr_prev,
                "atr_pct": atr_curr / c_now,
                "trail_24h_vol": trail_24h,
                "trail_7d_vol": trail_7d,
            }
        )

    # Point-in-Time 7-day rolling volume ranking (1 = highest)
    prelim.sort(key=lambda item: (-item["trail_7d_vol"], item["symbol"]))
    raw_signals: list[dict[str, Any]] = []
    radar_items: list[dict[str, Any]] = []
    pit_eligible_count = 0

    for rank_idx, item in enumerate(prelim, start=1):
        sym = item["symbol"]
        bars = item["bars"]
        pit_ok = (rank_idx <= top_n) and (item["trail_24h_vol"] >= min_24h_vol)
        if pit_ok:
            pit_eligible_count += 1

        # 1. RVOL (qv[t] / mean(qv[t-20 : t])) & Taker Buy Ratio
        prev20_qv = [float(b.get("qv") or 0.0) for b in bars[-21:-1] if math.isfinite(float(b.get("qv") or 0.0))]
        mean20_qv = (math.fsum(prev20_qv) / len(prev20_qv)) if len(prev20_qv) >= 10 else 0.0
        rvol = (item["quote_vol"] / mean20_qv) if mean20_qv > 0 else 0.0
        tbr = max(0.0, min(1.0, item["taker_buy_quote"] / item["quote_vol"])) if item["quote_vol"] > 0 else 0.5

        # 2. 12-bar normalized price extension: (c[t] - c[t-12]) / (sqrt(12) * atr[t-1])
        c_prev12 = float(bars[-13]["c"]) if len(bars) >= 13 else float("nan")
        ret12_z = (
            (item["close"] - c_prev12) / (math.sqrt(12.0) * item["atr_prev"])
            if math.isfinite(c_prev12) and item["atr_prev"] > 0
            else 0.0
        )

        # 3. 1-bar contract OI change (%) backward-aligned to close_t[t] and close_t[t-1]
        oi_events = sorted(
            (int(e["ts"]), float(e["oi"]))
            for e in item["oi"]
            if e.get("ts") is not None and e.get("oi") is not None and float(e["oi"]) > 0
        )
        oi_chg_pct: float | None = None
        if len(oi_events) >= 2:
            oi_ts = [p[0] for p in oi_events]
            oi_vals = [p[1] for p in oi_events]
            oi_now = asof_backward_value(ref_close_ms, oi_ts, oi_vals, max_staleness_ms=6 * HOUR_MS)
            prev_close_ms = int(bars[-2]["close_t"])
            oi_prev1 = asof_backward_value(prev_close_ms, oi_ts, oi_vals, max_staleness_ms=6 * HOUR_MS)
            if oi_now is not None and oi_prev1 is not None and oi_prev1 > 0:
                oi_chg_pct = (oi_now / oi_prev1 - 1.0) * 100.0

        # 4. Funding rate & 720-hour (30d) causal funding_z
        hourly_fr = align_hourly_funding_series(ref_close_ms, item["funding"], hours=720)
        fr = hourly_fr[-1]
        valid_fr_len = sum(1 for v in hourly_fr if v is not None)
        f_win = min(720, max(30, valid_fr_len - 1)) if valid_fr_len > 35 else 720
        fz = causal_zscore_last(hourly_fr, f_win)

        bear_bar = item["close"] < item["open"]
        bull_bar = item["close"] > item["open"]
        long_unwind = (oi_chg_pct is not None and oi_chg_pct < -0.10) or (tbr <= 0.46)
        short_cover = (oi_chg_pct is not None and oi_chg_pct < -0.10) or (tbr >= 0.54)

        short_exhaust = (
            pit_ok
            and ((fz is not None and fz >= 1.6) or (fr is not None and fr >= 0.00030))
            and (ret12_z >= 1.2)
            and long_unwind
            and bear_bar
        )
        long_exhaust = (
            pit_ok
            and ((fz is not None and fz <= -1.5) or (fr is not None and fr <= -0.00015))
            and (ret12_z <= -1.2)
            and short_cover
            and bull_bar
        )

        score = abs(fz if fz is not None else 0.0) + abs(ret12_z) + rvol
        sig_side = ""
        sig_tag = ""
        if short_exhaust:
            sig_side = "short"
            sig_tag = "crowded_long_exhaust"
        if long_exhaust and not sig_side:
            sig_side = "long"
            sig_tag = "crowded_short_squeeze"

        row_summary = {
            "symbol": sym,
            "pit_rank": rank_idx,
            "pit_eligible": pit_ok,
            "open": round(item["open"], 8),
            "high": round(item["high"], 8),
            "low": round(item["low"], 8),
            "close": round(item["close"], 8),
            "atr": item["atr"],
            "atr_pct": round(item["atr_pct"], 6),
            "quote_vol": round(item["quote_vol"], 2),
            "trail_24h_vol": round(item["trail_24h_vol"], 2),
            "trail_7d_vol": round(item["trail_7d_vol"], 2),
            "rvol": round(rvol, 3),
            "tbr": round(tbr, 4),
            "ret12_z": round(ret12_z, 3),
            "oi_chg_pct": round(oi_chg_pct, 4) if oi_chg_pct is not None else None,
            "funding_rate": round(fr, 7) if fr is not None else None,
            "funding_z": round(fz, 3) if fz is not None else None,
            "score": round(score, 4),
            "signal": sig_side or None,
            "tag": sig_tag or None,
        }
        if pit_ok:
            radar_items.append(row_summary)
        if sig_side:
            raw_signals.append(row_summary)

    # Top-K cross-sectional de-collinearity selection by score descending
    raw_signals.sort(key=lambda s: (-float(s["score"]), -float(s["rvol"]), s["symbol"]))
    chosen = raw_signals[: max(1, int(max_per_bar))] if max_per_bar and max_per_bar > 0 else raw_signals

    # Order slot priority among chosen signals follows signal-bar RVOL descending (matches backtest.py)
    chosen.sort(key=lambda s: (-float(s["rvol"]), -float(s["score"]), s["symbol"]))

    radar_items.sort(
        key=lambda r: (
            0 if r["signal"] else 1,
            -(abs(float(r["funding_z"] or 0.0)) + 0.5 * abs(float(r["ret12_z"] or 0.0))),
            r["pit_rank"],
        )
    )

    return {
        "bar_open_ms": ref_open_ms,
        "bar_close_ms": ref_close_ms,
        "universe_count": len(prelim),
        "pit_eligible_count": pit_eligible_count,
        "signals": chosen,
        "all_triggered_count": len(raw_signals),
        "radar": radar_items[:15],
    }


def compute_effective_leverage(
    max_leverage: int,
    sl_dist_pct: float,
    *,
    max_slot_loss_pct: float = DEFAULT_MAX_SLOT_LOSS_PCT,
) -> int:
    """Volatility-adaptive isolated leverage cap: keeps 1.5*ATR stop loss <= max_slot_loss_pct of slot margin."""
    target = max(1, int(max_leverage))
    if target <= 1:
        return 1
    if max_slot_loss_pct > 0 and sl_dist_pct > 0:
        cap = int(math.floor(float(max_slot_loss_pct) / float(sl_dist_pct) + 1e-12))
        return max(1, min(target, cap))
    return target


def plan_h3_barriers(
    sym: str,
    side: str,
    entry_px: float,
    atr_sig: float,
    *,
    sl_atr_mult: float = DEFAULT_SL_ATR_MULT,
    tp_atr_mult: float = DEFAULT_TP_ATR_MULT,
) -> tuple[float, float]:
    """Compute tick-rounded (sl_px, tp_px) anchored on actual fill/limit entry price."""
    sl_dist = sl_atr_mult * atr_sig
    tp_dist = tp_atr_mult * atr_sig
    if side == "long":
        sl_raw = max(R.TICK[sym], entry_px - sl_dist)
        tp_raw = entry_px + tp_dist
        sl_px = float(R.fmt_price(R.round_tick(sl_raw, sym, "down"), sym))
        tp_px = float(R.fmt_price(R.round_tick(tp_raw, sym, "up"), sym))
    else:
        sl_raw = entry_px + sl_dist
        tp_raw = max(R.TICK[sym], entry_px - tp_dist)
        sl_px = float(R.fmt_price(R.round_tick(sl_raw, sym, "up"), sym))
        tp_px = float(R.fmt_price(R.round_tick(tp_raw, sym, "down"), sym))
    return sl_px, tp_px


def plan_h3_entry(
    sym: str,
    sig: dict[str, Any],
    *,
    live_mark: float,
    slot_margin_usdt: float,
    max_leverage: int = 1,
    max_slot_loss_pct: float = DEFAULT_MAX_SLOT_LOSS_PCT,
    pullback_atr: float = DEFAULT_PULLBACK_ATR,
    sl_atr_mult: float = DEFAULT_SL_ATR_MULT,
    tp_atr_mult: float = DEFAULT_TP_ATR_MULT,
) -> dict[str, Any] | None:
    """Build Post-Only (0.20 ATR pullback) entry order & triple-barrier plan for one H3 signal."""
    if sym not in R.TICK or sym not in R.QTY_STEP:
        return None
    side = str(sig.get("signal") or "")
    if side not in ("long", "short"):
        return None
    c_prev = float(sig["close"])
    atr_sig = float(sig["atr"])
    if c_prev <= 0 or atr_sig <= 0 or live_mark <= 0 or slot_margin_usdt <= 0:
        return None

    pit_rank = int(sig.get("pit_rank") or 50)
    half_sp = tiered_half_spread_frac(sym, pit_rank)
    tick = R.TICK[sym]

    if side == "long":
        raw_limit = min(live_mark * (1.0 - 0.5 * half_sp), c_prev - pullback_atr * atr_sig)
        raw_limit = min(raw_limit, live_mark - tick)
        if raw_limit <= 0:
            return None
        limit_px = float(R.fmt_price(R.round_tick(raw_limit, sym, "down"), sym))
    else:
        raw_limit = max(live_mark * (1.0 + 0.5 * half_sp), c_prev + pullback_atr * atr_sig)
        raw_limit = max(raw_limit, live_mark + tick)
        limit_px = float(R.fmt_price(R.round_tick(raw_limit, sym, "up"), sym))

    if limit_px <= 0:
        return None

    sl_px, tp_px = plan_h3_barriers(
        sym,
        side,
        limit_px,
        atr_sig,
        sl_atr_mult=sl_atr_mult,
        tp_atr_mult=tp_atr_mult,
    )
    sl_dist = abs(limit_px - sl_px)
    if sl_dist <= 0:
        return None
    sl_dist_pct = sl_dist / limit_px
    eff_lev = compute_effective_leverage(max_leverage, sl_dist_pct, max_slot_loss_pct=max_slot_loss_pct)

    notional_target = float(slot_margin_usdt) * eff_lev
    bar_qv = float(sig.get("quote_vol") or 0.0)
    if bar_qv > 0:
        # Participation rate cap: order notional <= 2% of signal-bar 1H volume
        notional_target = min(notional_target, 0.02 * bar_qv)

    qty = float(R.fmt_qty(R.floor_qty(notional_target / limit_px, sym), sym))
    min_qty = R.MIN_QTY.get(sym, R.QTY_STEP[sym])
    min_notional = R.MIN_NOTIONAL.get(sym, 5.0)
    if qty < min_qty or qty * limit_px < min_notional:
        return None

    actual_notional = qty * limit_px
    actual_margin = actual_notional / eff_lev
    est_sl_loss = qty * sl_dist

    return {
        "symbol": sym,
        "side": side,
        "tag": str(sig.get("tag") or "h3_exhaustion"),
        "pit_rank": pit_rank,
        "limit_px": limit_px,
        "sl_px": sl_px,
        "tp_px": tp_px,
        "atr_sig": atr_sig,
        "qty": qty,
        "leverage": eff_lev,
        "max_leverage": int(max_leverage),
        "half_spread_frac": half_sp,
        "notional_usdt": round(actual_notional, 4),
        "margin_usdt": round(actual_margin, 4),
        "slot_budget_usdt": round(float(slot_margin_usdt), 4),
        "risk_usdt": round(est_sl_loss, 4),
        "sl_dist_pct": round(sl_dist_pct, 6),
        "max_holding_bars": DEFAULT_MAX_HOLDING_BARS,
        "score": float(sig.get("score") or 0.0),
        "funding_rate": sig.get("funding_rate"),
        "funding_z": sig.get("funding_z"),
        "ret12_z": sig.get("ret12_z"),
        "rvol": sig.get("rvol"),
    }

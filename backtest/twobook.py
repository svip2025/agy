#!/usr/bin/env python3
"""Independent two-book backtest engine & CLI for E0 + B4.

Book A (E0): compression breakout + structure SL (<=5% cap) + 4H Chandelier 3*ATR14.
Book B (B4): DIR + 4H PB + fixed 5% initial SL + D1CH 3*ATR14(1D) + 6x4H cooldown.

Usage:
  python3 -m backtest.twobook --start 2026-01-01 --end 2026-12-05 --funding
  python3 -m backtest.twobook --start 2026-01-01 --end 2026-12-05 --funding --slippage 0.0002
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import math
import os
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from statistics import correlation, mean, pstdev, stdev
from typing import Any

from bot import e0_b4 as EB
from bot import rules as R
from bot import sizing as SZ
from backtest import data as D
from backtest import specs as S

WARMUP_1H = 80
WARMUP_4H = 300
DEFAULT_SLIPPAGE = 0.0
DEFAULT_E0_WINDOW_1H = 79
DEFAULT_E0_WINDOW_4H = 240


def slipped_price(side: str, px: float, rate: float, *, opening: bool) -> float:
    """Apply adverse slippage fraction to a fill price."""
    if not rate:
        return float(px)
    buying = (side == "long") == opening
    return float(px) * (1.0 + float(rate) if buying else 1.0 - float(rate))


def _fmt_px(sym: str, px: float) -> float:
    return float(R.fmt_price(float(px), sym))


def _gross(side: str, entry: float, exit_px: float, qty: float) -> float:
    return (entry - exit_px) * qty if side == "short" else (exit_px - entry) * qty


def _fee(qty: float, px: float, rate: float) -> float:
    return abs(qty * px * rate)


def _hit_stop(side: str, sl: float, px: float) -> bool:
    return (px >= sl) if side == "short" else (px <= sl)


def _fill_entry_px(side: str, trigger: float, bar: dict) -> float | None:
    if side == "short":
        if bar["o"] <= trigger:
            return bar["o"]
        if bar["l"] <= trigger:
            return trigger
        return None
    if bar["o"] >= trigger:
        return bar["o"]
    if bar["h"] >= trigger:
        return trigger
    return None


def _ms_to_iso(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000.0, R.SHANGHAI).isoformat(timespec="seconds")


def _day_shanghai(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000.0, R.SHANGHAI).date().isoformat()


def _bar_dict(row: list, default_span_ms: int = EB.HOUR_MS) -> dict:
    t = int(row[0])
    close_t = int(row[6]) if len(row) > 6 else t + default_span_ms - 1
    return {
        "t": t,
        "o": float(row[1]),
        "h": float(row[2]),
        "l": float(row[3]),
        "c": float(row[4]),
        "v": float(row[5]),
        "close_t": close_t,
    }


@dataclass
class TwoBookConfig:
    symbols: tuple[str, ...] = R.SYMBOLS
    starting_equity_per_book: float = 1_000_000.0
    slot_usdc: float = R.SLOT_USDC
    taker_fee: float = S.DEFAULT_TAKER_FEE
    slippage: float = DEFAULT_SLIPPAGE
    use_funding: bool = True
    path: str = S.DEFAULT_PATH
    trade_from_ms: int | None = None
    end_open_ms: int | None = None
    window_1h: int = DEFAULT_E0_WINDOW_1H
    window_4h: int = DEFAULT_E0_WINDOW_4H
    chand_m: float = EB.E0_CHAND_M
    d1_chand_m: float = EB.B4_D1CH_M
    sizing: SZ.SizingConfig | None = None
    b4_sizing: SZ.SizingConfig | None = None
    b4_mo_roll: bool = False
    b4_roll_house_money: bool = False
    b4_roll_step_pct: float = 0.10
    b4_roll_add_frac: float = 0.25
    b4_roll_max: int = 2


def _cfg_dict(cfg: TwoBookConfig) -> dict[str, Any]:
    d = asdict(cfg)
    if cfg.sizing is not None:
        d["sizing"] = cfg.sizing.to_dict()
    if cfg.b4_sizing is not None:
        d["b4_sizing"] = cfg.b4_sizing.to_dict()
    return d


@dataclass
class BookPosition:
    symbol: str
    side: str
    kind: str
    entry: float
    qty: float
    leverage: int
    sl: float
    initial_sl: float
    opened_ms: int
    plan_id: str
    rules: str
    entry_fee: float = 0.0
    funding: float = 0.0
    hh_since_entry: float = 0.0
    ll_since_entry: float = 0.0
    mfe_r: float = 0.0
    trail_stage: str = "none"
    pos_key: str = ""
    roll_count: int = 0
    last_roll_px: float = 0.0
    core_init_qty: float = 0.0
    core_init_lev: float = 0.0

    def __post_init__(self):
        if not self.pos_key:
            self.pos_key = str(self.symbol)
        if self.hh_since_entry <= 0.0:
            self.hh_since_entry = float(self.entry)
        if self.ll_since_entry <= 0.0:
            self.ll_since_entry = float(self.entry)
        if self.last_roll_px <= 0.0:
            self.last_roll_px = float(self.entry)
        if self.core_init_qty <= 0.0:
            self.core_init_qty = float(self.qty)

    def margin(self) -> float:
        return (self.qty * self.entry) / max(1, int(self.leverage))

    def liq_price(self) -> float:
        room = self.margin() * (1.0 - S.MAINT_FRAC)
        dist = room / self.qty if self.qty else 0.0
        return (self.entry + dist) if self.side == "short" else (self.entry - dist)


@dataclass
class BookTrade:
    book: str
    symbol: str
    side: str
    kind: str
    plan_id: str
    entry_time: str
    entry_ms: int
    entry_px: float
    qty: float
    leverage: int
    exit_time: str
    exit_ms: int
    exit_px: float
    exit_reason: str
    initial_sl: float
    final_sl: float
    gross_pnl: float
    entry_fee: float
    exit_fee: float
    funding: float
    net_pnl: float
    mfe_r: float
    trail_stage: str
    rules: str


@dataclass
class BookResult:
    book: str
    config: dict
    starting_equity: float
    ending_wallet: float
    ending_equity: float
    net_pnl: float
    closed_pnl: float
    open_adjustment: float
    fees: float
    funding: float
    trades: list[dict]
    equity_curve: list[dict]
    events: list[dict]
    open_positions: list[dict]
    stats: dict


@dataclass
class TwoBookResult:
    config: dict
    e0: BookResult
    b4: BookResult
    combined: BookResult
    pair_metrics: dict


class _BaseBook:
    book_name: str = "BASE"

    def __init__(self, cfg: TwoBookConfig, *, sizing_override: SZ.SizingConfig | None = None):
        if not 0.0 <= cfg.slippage < 0.1:
            raise ValueError("slippage must be in [0, 0.1)")
        if cfg.path not in ("favorable-first", "adverse-first"):
            raise ValueError(f"unknown path: {cfg.path}")
        self.cfg = cfg
        self.wallet = float(cfg.starting_equity_per_book)
        self.positions: dict[str, BookPosition] = {}
        self.trades: list[BookTrade] = []
        self.events: list[dict] = []
        self.equity_curve: list[dict] = []
        self.fees_paid = 0.0
        self.funding_paid = 0.0
        self._funding_by_bar: dict[str, dict[int, list[dict]]] = {}
        self._funding_used: set[tuple[str, int]] = set()
        eff_sizing = sizing_override if sizing_override is not None else cfg.sizing
        self.sizer: SZ.BookSizer | None = (
            SZ.BookSizer(eff_sizing, cfg.starting_equity_per_book)
            if (eff_sizing is not None and eff_sizing.mode != "fixed")
            else None
        )
        self.active_slot_usdc = float(cfg.slot_usdc)
        self._last_usable_equity = float(cfg.starting_equity_per_book)

    def vault(self) -> float:
        return self.sizer.state.vault_reserved if self.sizer is not None else 0.0

    def total_equity(self, marks: dict[str, float]) -> float:
        return self.equity(marks) + self.vault()

    def update_sizing(self, marks: dict[str, float], at_ms: int) -> float:
        if self.sizer is None:
            return self.active_slot_usdc
        dec = self.sizer.update(
            self.wallet,
            self.equity(marks),
            has_open_positions=bool(self.positions),
        )
        if dec.skimmed > 0.0:
            self.wallet -= dec.skimmed
            self.log(
                at_ms,
                "profit_skim",
                skimmed=round(dec.skimmed, 6),
                vault=round(self.sizer.state.vault_reserved, 6),
                wallet_after=round(self.wallet, 6),
            )
        self.active_slot_usdc = dec.slot_usdc
        self._last_usable_equity = dec.usable_equity
        return dec.slot_usdc

    def effective_leverage(self, notional: float, base_leverage: int = R.FIXED_LEVERAGE) -> int:
        if self.sizer is None:
            return int(base_leverage)
        return self.sizer.effective_leverage(
            notional,
            base_leverage=base_leverage,
            usable_equity=self._last_usable_equity,
        )

    def log(self, ms: int, event: str, **kw):
        row = {"time": _ms_to_iso(ms), "ms": ms, "book": self.book_name, "kind": event, **kw}
        self.events.append(row)

    def set_funding(self, funding_by_symbol: dict[str, list] | None):
        self._funding_by_bar = {}
        for sym, rows in (funding_by_symbol or {}).items():
            buckets: dict[int, list[dict]] = {}
            for row in rows or []:
                try:
                    ft = int(row["fundingTime"])
                except (KeyError, TypeError, ValueError):
                    continue
                bar_ms = ft - (ft % EB.HOUR_MS)
                if ft - bar_ms < 60_000:
                    buckets.setdefault(bar_ms, []).append(row)
            self._funding_by_bar[sym] = buckets

    def _apply_funding(self, sym: str, at_ms: int, mark_fallback: float, *, at_open: bool | None = None):
        if not self.cfg.use_funding:
            return
        sym_positions = [p for p in self.positions.values() if p.symbol == sym]
        if not sym_positions:
            return
        rows = (self._funding_by_bar.get(sym) or {}).get(at_ms)
        if not rows:
            return
        for row in rows:
            try:
                ft = int(row["fundingTime"])
                rate = float(row["fundingRate"])
            except (KeyError, TypeError, ValueError):
                continue
            if at_open is not None and (ft == at_ms) != at_open:
                continue
            mark = row.get("markPrice")
            try:
                mark = float(mark) if mark not in (None, "") else mark_fallback
            except (TypeError, ValueError):
                mark = mark_fallback
            for pos in sym_positions:
                key = (pos.pos_key, ft)
                if key in self._funding_used:
                    continue
                signed_qty = pos.qty if pos.side == "long" else -pos.qty
                cash = -signed_qty * mark * rate
                self.wallet += cash
                pos.funding += cash
                self.funding_paid += cash
                self._funding_used.add(key)
                self.log(at_ms, "funding", symbol=sym, pos_key=pos.pos_key, rate=rate, mark=mark, cash=round(cash, 8))

    def equity(self, marks: dict[str, float]) -> float:
        u = 0.0
        for pos in self.positions.values():
            if pos.symbol in marks:
                u += _gross(pos.side, pos.entry, marks[pos.symbol], pos.qty)
        return self.wallet + u

    def _close(self, pos: BookPosition, exit_px: float, exit_ms: int, reason: str) -> BookTrade:
        exit_px = _fmt_px(pos.symbol, slipped_price(pos.side, exit_px, self.cfg.slippage, opening=False))
        exit_fee = _fee(pos.qty, exit_px, self.cfg.taker_fee)
        gross = _gross(pos.side, pos.entry, exit_px, pos.qty)
        net = gross - pos.entry_fee - exit_fee + pos.funding
        self.wallet += gross - exit_fee
        self.fees_paid += exit_fee
        trade = BookTrade(
            book=self.book_name,
            symbol=pos.symbol,
            side=pos.side,
            kind=pos.kind,
            plan_id=pos.plan_id,
            entry_time=_ms_to_iso(pos.opened_ms),
            entry_ms=pos.opened_ms,
            entry_px=pos.entry,
            qty=pos.qty,
            leverage=pos.leverage,
            exit_time=_ms_to_iso(exit_ms),
            exit_ms=exit_ms,
            exit_px=exit_px,
            exit_reason=reason,
            initial_sl=pos.initial_sl,
            final_sl=pos.sl,
            gross_pnl=round(gross, 8),
            entry_fee=round(pos.entry_fee, 8),
            exit_fee=round(exit_fee, 8),
            funding=round(pos.funding, 8),
            net_pnl=round(net, 8),
            mfe_r=round(float(pos.mfe_r), 6),
            trail_stage=pos.trail_stage,
            rules=pos.rules,
        )
        self.trades.append(trade)
        self.positions.pop(pos.pos_key or pos.symbol, None)
        self.log(exit_ms, "exit", symbol=pos.symbol, side=pos.side, reason=reason, px=exit_px, net=trade.net_pnl)
        return trade

    def _try_exit_at(self, pos: BookPosition, px: float, ms: int) -> bool:
        liq = pos.liq_price()
        hit_liq = _hit_stop(pos.side, liq, px)
        hit_sl = _hit_stop(pos.side, pos.sl, px)
        if hit_liq and (not hit_sl or (pos.side == "short" and liq < pos.sl) or (pos.side == "long" and liq > pos.sl)):
            if hit_sl:
                self._close(pos, liq, ms, "liquidation")
                return True
        if hit_sl:
            self._close(pos, pos.sl, ms, "sl")
            return True
        return False

    def _exit_px_gap(self, pos: BookPosition, bar: dict) -> bool:
        o = bar["o"]
        liq = pos.liq_price()
        if _hit_stop(pos.side, liq, o):
            self._close(pos, liq, bar["t"], "liquidation")
            return True
        if _hit_stop(pos.side, pos.sl, o):
            self._close(pos, o, bar["t"], "sl")
            return True
        return False

    def _snapshot_open_positions(self, last_marks: dict[str, float]) -> list[dict]:
        out = []
        for _, pos in self.positions.items():
            mark = last_marks.get(pos.symbol, pos.entry)
            unreal = _gross(pos.side, pos.entry, mark, pos.qty)
            net_adj = unreal - pos.entry_fee + pos.funding
            out.append(
                {
                    **asdict(pos),
                    "book": self.book_name,
                    "entry_time": _ms_to_iso(pos.opened_ms),
                    "mark_px": mark,
                    "unrealized_pnl": round(unreal, 8),
                    "net_adjustment": round(net_adj, 8),
                }
            )
        return out


class E0Book(_BaseBook):
    """Book A — E0_comp_X1_ch3 (compression breakout + structure SL <=5% + 4H Chandelier 3x)."""

    book_name = "E0"

    def __init__(self, cfg: TwoBookConfig):
        super().__init__(cfg)
        self.pending: dict[str, dict[str, dict]] = {s: {} for s in cfg.symbols}
        self._c4_cache: dict[str, tuple[tuple[int, int], float | None]] = {}

    def _atr4h(self, sym: str, k4_rows_closed: list) -> float | None:
        key = (len(k4_rows_closed), int(k4_rows_closed[-1][0])) if k4_rows_closed else (0, 0)
        cached = self._c4_cache.get(sym)
        if cached is not None and cached[0] == key:
            return cached[1]
        c4 = [R.bar(k[1], k[2], k[3], k[4], k[5], k[0]) for k in k4_rows_closed]
        atrs = EB.atr_wilder_series(c4, period=EB.E0_ATR_PERIOD)
        val = atrs[-1] if atrs else None
        self._c4_cache[sym] = (key, val)
        return val

    def _open_from_pending(self, pend: dict, fill_px: float, fill_ms: int) -> None:
        if self.cfg.slippage:
            fill_px = _fmt_px(pend["symbol"], slipped_price(pend["side"], fill_px, self.cfg.slippage, opening=True))
        qty = float(pend["qty"])
        sl = float(pend["sl"])
        fee = _fee(qty, fill_px, self.cfg.taker_fee)
        lev = self.effective_leverage(qty * fill_px, int(pend["leverage"]))
        margin = (qty * fill_px) / max(1, lev)
        if self.wallet < fee + min(margin * 0.1, 1.0) or self.wallet <= 0:
            self.log(fill_ms, "skip_entry_wallet", symbol=pend["symbol"], side=pend["side"], wallet=self.wallet)
            return
        self.wallet -= fee
        self.fees_paid += fee
        self.positions[pend["symbol"]] = BookPosition(
            symbol=pend["symbol"],
            side=pend["side"],
            kind=pend["kind"],
            entry=fill_px,
            qty=qty,
            leverage=lev,
            sl=sl,
            initial_sl=sl,
            opened_ms=fill_ms,
            plan_id=pend["plan_id"],
            rules="E0",
            entry_fee=fee,
            hh_since_entry=fill_px,
            ll_since_entry=fill_px,
        )
        self.pending[pend["symbol"]] = {}
        self.log(
            fill_ms,
            "fill",
            symbol=pend["symbol"],
            side=pend["side"],
            entry_kind=pend["kind"],
            px=fill_px,
            qty=qty,
            sl=sl,
            plan_id=pend["plan_id"],
        )

    def _process_pending_fills(self, sym: str, bar: dict) -> None:
        sides = dict(self.pending.get(sym) or {})
        if not sides or sym in self.positions:
            return
        hits: list[tuple[str, dict, float]] = []
        for side, pend in sides.items():
            px = _fill_entry_px(side, float(pend["trigger"]), bar)
            if px is not None:
                hits.append((side, pend, px))
        if not hits:
            return
        if len(hits) > 1:
            o = bar["o"]
            hits.sort(key=lambda h: abs(float(h[1]["trigger"]) - o))
            self.log(bar["t"], "oco_ambiguous", symbol=sym, chosen=hits[0][0], rejected=hits[1][0])
        side, pend, px = hits[0]
        trig = float(pend["trigger"])
        fill_ms = (
            bar["t"]
            if ((side == "short" and bar["o"] <= trig) or (side == "long" and bar["o"] >= trig))
            else bar["close_t"]
        )
        self._open_from_pending(pend, _fmt_px(sym, px), fill_ms)

    def _simulate_position_bar(self, sym: str, bar: dict, k4_rows_closed: list) -> None:
        pos = self.positions.get(sym)
        if not pos:
            return
        if self._exit_px_gap(pos, bar):
            return
        fav = bar["l"] if pos.side == "short" else bar["h"]
        adv = bar["h"] if pos.side == "short" else bar["l"]
        close_ms = bar["close_t"]

        r_dist = R.r_distance(pos.entry, pos.initial_sl)
        fav_r = R.favorable_r(pos.side, pos.entry, fav, r_dist)
        if fav_r > pos.mfe_r:
            pos.mfe_r = fav_r

        # No fixed TP and no intra-bar trail upgrade in E0, so adverse extreme tests SL.
        if self._try_exit_at(pos, adv, close_ms):
            return

        pos = self.positions.get(sym)
        if not pos:
            return
        pos.hh_since_entry = max(pos.hh_since_entry, bar["h"])
        pos.ll_since_entry = min(pos.ll_since_entry, bar["l"])
        atr4h = self._atr4h(sym, k4_rows_closed)
        new_sl, label = EB.compute_e0_chandelier_sl(
            sym,
            pos.side,
            pos.sl,
            bar["c"],
            pos.hh_since_entry,
            pos.ll_since_entry,
            atr4h,
            chand_m=self.cfg.chand_m,
        )
        if new_sl is not None:
            old = pos.sl
            pos.sl = new_sl
            pos.trail_stage = label
            self.log(close_ms, "trail", symbol=sym, action=label, sl_from=old, sl_to=new_sl, mark=bar["c"])

    def _sync_plans(self, sym: str, sides: dict, now_ms: int, mark: float) -> None:
        if sym in self.positions:
            if self.pending.get(sym):
                self.log(now_ms, "cancel_in_position", symbol=sym, sides=list(self.pending[sym]))
                self.pending[sym] = {}
            return
        pos_list = [
            {"symbol": s, "positionAmt": (p.qty if p.side == "long" else -p.qty)}
            for s, p in self.positions.items()
        ]
        reserved = {s for s, sd in self.pending.items() if sd and s != sym}
        can = R.can_reserve(sym, pos_list, reserved)
        existing = dict(self.pending.get(sym) or {})
        wanted: dict[str, dict] = {}
        for side, p in (sides or {}).items():
            trig = float(p["trigger"])
            pid = f"{sym}_{side}_{p['kind']}_{int(trig * 1000)}"
            prev = existing.get(side)
            if prev and prev["plan_id"] == pid:
                wanted[side] = prev
                continue
            if side == "short" and mark <= trig:
                self.log(now_ms, "no_chase", symbol=sym, side=side, mark=mark, trigger=trig)
                continue
            if side == "long" and mark >= trig:
                self.log(now_ms, "no_chase", symbol=sym, side=side, mark=mark, trigger=trig)
                continue
            if not can and side not in existing:
                self.log(now_ms, "slot_blocked", symbol=sym, side=side)
                continue
            pend = {**p, "symbol": sym, "side": side, "plan_id": pid, "created_ms": now_ms}
            wanted[side] = pend
            self.log(now_ms, "arm", symbol=sym, side=side, trigger=trig, sl=pend["sl"], plan_id=pid)
        for side, prev in existing.items():
            if side not in wanted:
                self.log(now_ms, "orphan_cancel", symbol=sym, side=side, plan_id=prev["plan_id"])
        self.pending[sym] = wanted

    def step_bar(self, sym: str, bar: dict, k1_rows_closed: list, k4_rows_closed: list, trade_ok: bool) -> None:
        self._apply_funding(sym, bar["t"], bar["o"])
        if trade_ok:
            self._process_pending_fills(sym, bar)
            if sym in self.positions:
                self._simulate_position_bar(sym, bar, k4_rows_closed)
        if trade_ok or k1_rows_closed:
            if trade_ok and self.active_slot_usdc <= 0.0:
                self._sync_plans(sym, {}, bar["close_t"], bar["c"])
                return
            c1 = [R.bar(k[1], k[2], k[3], k[4], k[5], k[0]) for k in k1_rows_closed]
            ref4 = float(k4_rows_closed[-1][4]) if k4_rows_closed else None
            det = EB.detect_e0_compression(sym, c1, ref4, slot_usdc=self.active_slot_usdc) if len(c1) >= 16 else None
            sides = det["sides"] if det and det.get("sides") else {}
            self._sync_plans(sym, sides, bar["close_t"], bar["c"])


class B4Book(_BaseBook):
    """Book B — B4 (DIR + 4H PB + fixed 5% initial SL + D1CH daily Chandelier + 6x4H cooldown)."""

    book_name = "B4"

    def __init__(self, cfg: TwoBookConfig, contexts: dict[str, EB.B4MarketContext]):
        super().__init__(cfg, sizing_override=cfg.b4_sizing)
        self.contexts = contexts
        self.eligible: dict[tuple[str, str], int] = {}

    def _close(self, pos: BookPosition, exit_px: float, exit_ms: int, reason: str) -> BookTrade:
        if pos.kind == "B4":
            self.eligible[(pos.symbol, pos.side)] = EB.b4_next_eligible(exit_ms)
        return super()._close(pos, exit_px, exit_ms, reason)

    def _update_protection(self, pos: BookPosition, ctx: EB.B4MarketContext, timestamp_ms: int) -> None:
        j = ctx.just_closed_1d(timestamp_ms)
        if j is None:
            return
        atr = ctx.atr14_1d[j]
        if atr is None:
            return
        sl = EB.b4_d1ch_sl(pos.symbol, pos.side, pos.hh_since_entry, pos.ll_since_entry, atr, m=self.cfg.d1_chand_m)
        if R.sl_is_tighter(pos.side, sl, pos.sl):
            self.log(timestamp_ms + 1, "trail", symbol=pos.symbol, stage="D1CH", sl_from=pos.sl, sl_to=sl)
            pos.sl = sl
            pos.trail_stage = "D1CH"

    def _open_signal(self, sym: str, bar: dict, d: int, open_marks: dict[str, float] | None = None) -> None:
        side = "long" if d == 1 else "short"
        now = bar["t"]
        if now < self.eligible.get((sym, side), 0):
            return
        if self.active_slot_usdc <= 0.0:
            self.log(now, "skip_size_zero_slot", symbol=sym, side=side)
            return
        entry = _fmt_px(sym, slipped_price(side, bar["o"], self.cfg.slippage, opening=True))
        sl = EB.b4_initial_stop(sym, side, entry)
        sz = R.size_order(sym, entry, sl, slot_usdc=self.active_slot_usdc)
        if not sz:
            self.log(now, "skip_size_or_stop", symbol=sym, side=side)
            return
        qty = float(sz["qty"])
        lev = self.effective_leverage(qty * entry, int(sz["leverage"]))
        eq_before = max(1.0, self.equity(open_marks or {sym: bar["o"]}))
        fee = _fee(qty, entry, self.cfg.taker_fee)
        self.wallet -= fee
        self.fees_paid += fee
        self.positions[sym] = BookPosition(
            symbol=sym,
            side=side,
            kind="B4",
            entry=entry,
            qty=qty,
            leverage=lev,
            sl=sl,
            initial_sl=sl,
            opened_ms=now,
            plan_id=f"{sym}_B4_{now}",
            rules="B4",
            entry_fee=fee,
            hh_since_entry=entry,
            ll_since_entry=entry,
            pos_key=sym,
            last_roll_px=entry,
            core_init_qty=qty,
            core_init_lev=round((qty * entry) / eq_before, 6),
        )
        self.log(now, "entry", symbol=sym, side=side, entry=entry, stop=sl, qty=qty, signal_ms=now - 1)

    def _maybe_mo_roll(self, sym: str, bar: dict, marks: dict[str, float]) -> None:
        if not self.cfg.b4_mo_roll:
            return
        core = self.positions.get(sym)
        if not core or core.kind != "B4" or core.roll_count >= self.cfg.b4_roll_max:
            return
        mark = float(bar["c"])
        if mark <= 0.0:
            return
        ref_px = float(core.last_roll_px or core.entry)
        fav_move = ((mark - ref_px) / ref_px) if core.side == "long" else ((ref_px - mark) / ref_px)
        if fav_move < self.cfg.b4_roll_step_pct:
            return
        sym_tranches = [p for p in self.positions.values() if p.symbol == sym]
        sym_unrl = sum(_gross(p.side, p.entry, mark, p.qty) for p in sym_tranches)
        if sym_unrl <= 0.0:
            return
        cur_eq = self.equity({**marks, sym: mark})
        if cur_eq <= 0.0:
            return
        core_init_lev = core.core_init_lev or ((core.core_init_qty * core.entry) / max(1.0, cur_eq))
        cur_notional = sum(p.qty * mark for p in sym_tranches)
        avail_notional = core_init_lev * cur_eq - cur_notional
        if avail_notional <= 0.0:
            return
        raw_qty = min(core.core_init_qty * self.cfg.b4_roll_add_frac, avail_notional / mark)
        fill_px = _fmt_px(sym, slipped_price(core.side, mark, self.cfg.slippage, opening=True))
        sl = EB.b4_initial_stop(sym, core.side, fill_px)
        if self.cfg.b4_roll_house_money:
            existing_worst = sum(_gross(p.side, p.entry, p.sl, p.qty) - p.entry_fee for p in sym_tranches)
            if existing_worst <= 0.0:
                return
            loss_per_unit = abs(fill_px - sl) + fill_px * self.cfg.taker_fee * 2.0
            if loss_per_unit <= 0.0:
                return
            raw_qty = min(raw_qty, existing_worst / loss_per_unit)
        step = R.QTY_STEP[sym]
        qty = float(R.fmt_qty(math.floor(raw_qty / step) * step, sym))
        if qty < R.MIN_QTY[sym] or (qty * fill_px) < R.MIN_NOTIONAL[sym]:
            return
        next_idx = core.roll_count + 1
        pos_key = f"{sym}#R{next_idx}"
        if pos_key in self.positions:
            return
        fee = _fee(qty, fill_px, self.cfg.taker_fee)
        self.wallet -= fee
        self.fees_paid += fee
        close_ms = bar["close_t"]
        self.positions[pos_key] = BookPosition(
            symbol=sym,
            side=core.side,
            kind=f"B4_R{next_idx}",
            entry=fill_px,
            qty=qty,
            leverage=core.leverage,
            sl=sl,
            initial_sl=sl,
            opened_ms=close_ms,
            plan_id=f"{sym}_B4_R{next_idx}_{close_ms}",
            rules="B4",
            entry_fee=fee,
            hh_since_entry=fill_px,
            ll_since_entry=fill_px,
            pos_key=pos_key,
        )
        core.roll_count = next_idx
        core.last_roll_px = fill_px
        self.log(close_ms, "roll_entry", symbol=sym, pos_key=pos_key, side=core.side, entry=fill_px, stop=sl, qty=qty)

    def step_hour(self, sym: str, bar: dict, marks: dict[str, float] | None = None) -> None:
        """Single-symbol replay with externally managed sizing."""
        self.step_portfolio_hour({sym: bar}, {sym: bar["o"]}, marks or {sym: bar["c"]}, size_at_open=False)

    def step_portfolio_hour(
        self, bars: dict[str, dict], open_marks: dict[str, float], close_marks: dict[str, float],
        *, size_at_open: bool = True,
    ) -> None:
        now = next(iter(bars.values()))["t"]
        held_at_open = {pos.symbol for pos in self.positions.values()}
        for sym, bar in bars.items():
            self._apply_funding(sym, now, bar["o"], at_open=True)
        for pos in list(self.positions.values()):
            bar = bars.get(pos.symbol)
            if bar is not None:
                self._update_protection(pos, self.contexts[pos.symbol], now - 1)
                self._exit_px_gap(pos, bar)

        # Decide every open before settling any symbol's intrabar path. Earlier
        # opening fills may affect cash, but the current hour's range cannot.
        if size_at_open:
            self.update_sizing(open_marks, now)
        for sym, bar in bars.items():
            if sym not in held_at_open:
                direction = self.contexts[sym].signal_b4(now - 1)
                if direction:
                    self._open_signal(sym, bar, direction, open_marks)

        for sym, bar in bars.items():
            self._apply_funding(sym, now, bar["o"], at_open=False)
        for pos in list(self.positions.values()):
            bar = bars.get(pos.symbol)
            if bar is None:
                continue
            adverse, favorable = (bar["l"], bar["h"]) if pos.side == "long" else (bar["h"], bar["l"])
            ordered = (favorable, adverse) if self.cfg.path == "favorable-first" else (adverse, favorable)
            r_dist = R.r_distance(pos.entry, pos.initial_sl)
            pos.mfe_r = max(pos.mfe_r, R.favorable_r(pos.side, pos.entry, favorable, r_dist))
            if not any(self._try_exit_at(pos, price, bar["close_t"]) for price in ordered):
                pos.hh_since_entry = max(pos.hh_since_entry, bar["h"])
                pos.ll_since_entry = min(pos.ll_since_entry, bar["l"])

        if self.cfg.b4_mo_roll:
            for sym, bar in bars.items():
                self._maybe_mo_roll(sym, bar, close_marks)


# ---------------------------------------------------------------------------
# Metrics & combination
# ---------------------------------------------------------------------------

def _closed_drawdown(trades: list[dict], starting: float) -> tuple[float, float]:
    by_ms: dict[int, float] = defaultdict(float)
    for t in trades:
        by_ms[int(t["exit_ms"])] += float(t["net_pnl"])
    acc = peak = 0.0
    max_dd = max_dd_pct = 0.0
    for ms in sorted(by_ms):
        acc += by_ms[ms]
        if acc > peak:
            peak = acc
        dd = peak - acc
        if dd > max_dd:
            max_dd = dd
            denom = starting + peak
            max_dd_pct = (dd / denom) if denom > 0 else 0.0
    return max_dd, max_dd_pct


def _mtm_drawdown(curve: list[dict], starting: float) -> tuple[float, float]:
    peak = float(starting)
    max_dd = max_dd_pct = 0.0
    for row in curve:
        eq = float(row["equity"])
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > max_dd:
            max_dd = dd
            max_dd_pct = (dd / peak) if peak > 0 else 0.0
    return max_dd, max_dd_pct


def _group_trades(trades: list[dict], key: str) -> dict:
    out: dict[str, dict] = {}
    for t in trades:
        k = str(t.get(key))
        g = out.setdefault(k, {"trades": 0, "net": 0.0, "wins": 0})
        g["trades"] += 1
        g["net"] += float(t["net_pnl"])
        if float(t["net_pnl"]) > 0:
            g["wins"] += 1
    for g in out.values():
        g["net"] = round(g["net"], 4)
    return out


def _compute_stats(trades: list[dict], starting: float, ending: float, curve: list[dict]) -> dict:
    n = len(trades)
    pnls = [float(t["net_pnl"]) for t in trades]
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x <= 0]
    gp = sum(wins)
    gl = abs(sum(losses))
    pf = (gp / gl) if gl > 0 else (math.inf if gp > 0 else 0.0)
    t_stat = None
    if n >= 2:
        sd = stdev(pnls)
        t_stat = (mean(pnls) / (sd / math.sqrt(n))) if sd > 0 else None
    mtm_dd, mtm_dd_pct = _mtm_drawdown(curve, starting)
    cls_dd, cls_dd_pct = _closed_drawdown(trades, starting)
    hold_h = [
        (int(t["exit_ms"]) - int(t["entry_ms"])) / EB.HOUR_MS
        for t in trades
    ]
    exit_breakdown: dict[str, int] = defaultdict(int)
    for t in trades:
        r = t["exit_reason"]
        if r == "sl":
            r = "initial_sl" if abs(float(t["final_sl"]) - float(t["initial_sl"])) < 1e-12 else "trailing_sl"
        exit_breakdown[r] += 1
    mult = (ending / starting) if starting > 0 else 0.0
    cagr = None
    calmar = None
    if len(curve) >= 2 and mult > 0:
        span_ms = int(curve[-1]["ms"]) - int(curve[0]["ms"])
        if span_ms > 0:
            years = span_ms / (365.25 * 86_400_000.0)
            if years >= (1.0 / 365.25):
                cagr = mult ** (1.0 / years) - 1.0
                calmar = (cagr / mtm_dd_pct) if mtm_dd_pct > 0 else None
    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": (len(wins) / n) if n else 0.0,
        "profit_factor": pf if pf != math.inf else None,
        "profit_factor_infinite": pf == math.inf,
        "gross_profit": round(gp, 4),
        "gross_loss": round(-gl, 4),
        "closed_pnl": round(sum(pnls), 4),
        "net_pnl": round(ending - starting, 4),
        "multiple": round(mult, 6),
        "cagr": round(cagr, 6) if cagr is not None else None,
        "calmar": round(calmar, 4) if calmar is not None else None,
        "t_stat": round(t_stat, 4) if t_stat is not None else None,
        "max_single_loss": round(abs(min(pnls)) if pnls and min(pnls) < 0 else 0.0, 4),
        "mean_hold_hours": round(mean(hold_h), 2) if hold_h else None,
        "max_drawdown": round(mtm_dd, 4),
        "max_drawdown_pct": round(mtm_dd_pct, 6),
        "closed_max_drawdown": round(cls_dd, 4),
        "closed_max_drawdown_pct": round(cls_dd_pct, 6),
        "by_symbol": _group_trades(trades, "symbol"),
        "by_book": _group_trades(trades, "book"),
        "by_exit": dict(exit_breakdown),
    }


def _daily_series(book: BookResult) -> dict[str, dict[str, float]]:
    mtm: dict[str, float] = defaultdict(float)
    prev = float(book.starting_equity)
    for row in book.equity_curve:
        d = _day_shanghai(int(row["ms"]))
        eq = float(row["equity"])
        mtm[d] += eq - prev
        prev = eq
    closed = {d: 0.0 for d in mtm}
    for t in book.trades:
        d = _day_shanghai(int(t["exit_ms"]))
        if d in closed:
            closed[d] += float(t["net_pnl"])
    return {"mtm": dict(mtm), "closed": closed}


def _pair_metrics(e0: BookResult, b4: BookResult) -> dict:
    da, db = _daily_series(e0), _daily_series(b4)
    out = {}
    for kind in ("mtm", "closed"):
        days = sorted(set(da[kind]) & set(db[kind]))
        if not days:
            out[kind] = {}
            continue
        ax = [da[kind][d] for d in days]
        bx = [db[kind][d] for d in days]
        corr = correlation(ax, bx) if len(days) >= 2 and pstdev(ax) > 0 and pstdev(bx) > 0 else None
        a_loss_b = [b for a, b in zip(ax, bx) if a < 0]
        # Underwater overlap
        def _uw(vals):
            acc = peak = 0.0
            res = []
            for v in vals:
                acc += v
                if acc >= peak:
                    peak = acc
                res.append((peak - acc) > 1e-7)
            return res
        ua, ub = _uw(ax), _uw(bx)
        both = sum(1 for x, y in zip(ua, ub) if x and y)
        out[kind] = {
            "days": len(days),
            "correlation": round(corr, 4) if corr is not None else None,
            "e0_loss_days": len(a_loss_b),
            "b4_mean_on_e0_loss_days": round(mean(a_loss_b), 4) if a_loss_b else None,
            "drawdown_overlap_days": both,
            "drawdown_overlap_share": round(both / len(days), 4),
        }
    return out


def _build_book_result(
    book: _BaseBook,
    cfg: TwoBookConfig,
    last_marks: dict[str, float],
) -> BookResult:
    ending_eq = book.total_equity(last_marks)
    trades = [asdict(t) for t in book.trades]
    opens = book._snapshot_open_positions(last_marks)
    closed_pnl = sum(float(t["net_pnl"]) for t in trades)
    open_adj = sum(float(p["net_adjustment"]) for p in opens)
    stats = _compute_stats(trades, cfg.starting_equity_per_book, ending_eq, book.equity_curve)
    if book.sizer is not None:
        stats["sizing"] = book.sizer.summary()
    return BookResult(
        book=book.book_name,
        config={
            **_cfg_dict(cfg),
            "symbols": list(cfg.symbols),
            "book": book.book_name,
        },
        starting_equity=cfg.starting_equity_per_book,
        ending_wallet=round(book.wallet + book.vault(), 6),
        ending_equity=round(ending_eq, 6),
        net_pnl=round(ending_eq - cfg.starting_equity_per_book, 6),
        closed_pnl=round(closed_pnl, 6),
        open_adjustment=round(open_adj, 6),
        fees=round(book.fees_paid, 6),
        funding=round(book.funding_paid, 6),
        trades=trades,
        equity_curve=book.equity_curve,
        events=book.events,
        open_positions=opens,
        stats=stats,
    )


def combine_book_results(e0: BookResult, b4: BookResult, cfg: TwoBookConfig) -> BookResult:
    starting = e0.starting_equity + b4.starting_equity
    ending_wallet = e0.ending_wallet + b4.ending_wallet
    ending_eq = e0.ending_equity + b4.ending_equity
    trades = sorted(e0.trades + b4.trades, key=lambda t: (int(t["exit_ms"]), int(t["entry_ms"]), t["book"], t["symbol"]))
    events = sorted(e0.events + b4.events, key=lambda ev: (int(ev["ms"]), ev.get("book", "")))
    opens = e0.open_positions + b4.open_positions
    b4_by_ms = {int(r["ms"]): r for r in b4.equity_curve}
    curve = []
    for ra in e0.equity_curve:
        ms = int(ra["ms"])
        rb = b4_by_ms.get(ms)
        if rb is None:
            continue
        curve.append(
            {
                "time": ra["time"],
                "ms": ms,
                "wallet": round(float(ra["wallet"]) + float(rb["wallet"]), 6),
                "equity": round(float(ra["equity"]) + float(rb["equity"]), 6),
                "gross_notional": round(float(ra.get("gross_notional", 0.0)) + float(rb.get("gross_notional", 0.0)), 4),
            }
        )
    return BookResult(
        book="E0+B4",
        config={
            **_cfg_dict(cfg),
            "symbols": list(cfg.symbols),
            "book": "E0+B4",
            "starting_equity_total": starting,
        },
        starting_equity=starting,
        ending_wallet=round(ending_wallet, 6),
        ending_equity=round(ending_eq, 6),
        net_pnl=round(ending_eq - starting, 6),
        closed_pnl=round(e0.closed_pnl + b4.closed_pnl, 6),
        open_adjustment=round(e0.open_adjustment + b4.open_adjustment, 6),
        fees=round(e0.fees + b4.fees, 6),
        funding=round(e0.funding + b4.funding, 6),
        trades=trades,
        equity_curve=curve,
        events=events,
        open_positions=opens,
        stats=_compute_stats(trades, starting, ending_eq, curve),
    )


def run_e0_b4_backtest(
    klines_1h: dict[str, list],
    klines_4h: dict[str, list],
    funding: dict[str, list] | None = None,
    config: TwoBookConfig | None = None,
    symbol_specs: dict[str, S.SymbolSpec] | None = None,
) -> TwoBookResult:
    """Run independent E0 and B4 books over the same 1H/4H/funding dataset and combine."""
    cfg = config or TwoBookConfig()
    symbols = tuple(cfg.symbols)
    specs = S.default_specs_for(symbols, symbol_specs)
    with S.overlay_rules(specs):
        return _run_e0_b4_backtest_body(klines_1h, klines_4h, funding, cfg, symbols, specs)


def _run_e0_b4_backtest_body(
    klines_1h: dict[str, list],
    klines_4h: dict[str, list],
    funding: dict[str, list] | None,
    cfg: TwoBookConfig,
    symbols: tuple[str, ...],
    specs: dict[str, S.SymbolSpec],
) -> TwoBookResult:

    def _ct(r):
        return int(r[6]) if len(r) > 6 else int(r[0]) + EB.HOUR_MS - 1

    def _ct4(r):
        return int(r[6]) if len(r) > 6 else int(r[0]) + EB.FOUR_H_MS - 1

    raw1 = {s: sorted(klines_1h.get(s) or [], key=_ct) for s in symbols}
    raw4 = {s: sorted(klines_4h.get(s) or [], key=_ct4) for s in symbols}
    ct1 = {s: [_ct(r) for r in raw1[s]] for s in symbols}
    ct4 = {s: [_ct4(r) for r in raw4[s]] for s in symbols}

    # --- Book A: E0 ---
    e0 = E0Book(cfg)
    if cfg.use_funding:
        e0.set_funding(funding or {})

    times: dict[int, dict[str, dict]] = {}
    for sym in symbols:
        for row in raw1[sym]:
            b = _bar_dict(row, EB.HOUR_MS)
            if cfg.end_open_ms is not None and b["t"] > cfg.end_open_ms:
                continue
            times.setdefault(b["t"], {})[sym] = b
    opens = sorted(times)

    def _asof(rows, cts, asof_ms, window):
        j = bisect.bisect_right(cts, asof_ms)
        i = max(0, j - window) if window else 0
        return rows[i:j]

    for open_ms in opens:
        bars = times[open_ms]
        sample = next(iter(bars.values()))
        close_ms = sample["close_t"]
        trade_ok = cfg.trade_from_ms is None or open_ms >= cfg.trade_from_ms
        marks = {s: bars[s]["c"] for s in bars}
        if trade_ok:
            e0.update_sizing(marks, open_ms)
        for sym in symbols:
            if sym not in bars:
                continue
            bar = bars[sym]
            k1_closed = _asof(raw1[sym], ct1[sym], bar["close_t"], cfg.window_1h)
            k4_closed = _asof(raw4[sym], ct4[sym], bar["close_t"], cfg.window_4h)
            e0.step_bar(sym, bar, k1_closed, k4_closed, trade_ok)
            marks[sym] = bar["c"]
        if trade_ok:
            eq = e0.total_equity(marks)
            gross_notional = sum(p.qty * marks[s] for s, p in e0.positions.items() if s in marks)
            e0.equity_curve.append(
                {
                    "time": _ms_to_iso(close_ms),
                    "ms": close_ms,
                    "wallet": round(e0.wallet + e0.vault(), 6),
                    "equity": round(eq, 6),
                    "gross_notional": round(gross_notional, 4),
                }
            )

    last_marks = {s: times[opens[-1]][s]["c"] for s in times[opens[-1]]} if opens else {}
    e0_res = _build_book_result(e0, cfg, last_marks)

    # --- Book B: B4 ---
    end_bound = (cfg.end_open_ms if cfg.end_open_ms is not None else (opens[-1] if opens else 0)) + EB.HOUR_MS
    contexts = {}
    for sym in symbols:
        c4_bars = [_bar_dict(r, EB.FOUR_H_MS) for r in raw4[sym] if _ct4(r) < end_bound]
        contexts[sym] = EB.B4MarketContext(c4_bars)

    b4 = B4Book(cfg, contexts)
    if cfg.use_funding:
        b4.set_funding(funding or {})

    trade_opens = [t for t in opens if cfg.trade_from_ms is None or t >= cfg.trade_from_ms]
    marks: dict[str, float] = {}
    for open_ms in trade_opens:
        bars = times[open_ms]
        close_ms = next(iter(bars.values()))["close_t"]
        # A missing bar keeps its last observed close; every present bar has an opening mark.
        open_marks = {**marks, **{sym: bar["o"] for sym, bar in bars.items()}}
        marks.update({sym: bar["c"] for sym, bar in bars.items()})
        b4.step_portfolio_hour(bars, open_marks, marks)
        eq = b4.total_equity(marks)
        gross_notional = sum(p.qty * marks[p.symbol] for p in b4.positions.values() if p.symbol in marks)
        b4.equity_curve.append(
            {
                "time": _ms_to_iso(close_ms),
                "ms": close_ms,
                "wallet": round(b4.wallet + b4.vault(), 6),
                "equity": round(eq, 6),
                "gross_notional": round(gross_notional, 4),
            }
        )

    b4_res = _build_book_result(b4, cfg, marks)
    combined = combine_book_results(e0_res, b4_res, cfg)
    pair = _pair_metrics(e0_res, b4_res)
    return TwoBookResult(
        config={
            **_cfg_dict(cfg),
            "symbols": list(symbols),
            "rules": EB.VERSION,
            "symbol_specs": {k: asdict(v) for k, v in specs.items()},
        },
        e0=e0_res,
        b4=b4_res,
        combined=combined,
        pair_metrics=pair,
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _write_book_files(out_dir: str, res: BookResult) -> list[str]:
    os.makedirs(out_dir, exist_ok=True)
    paths = []
    summary = {
        "book": res.book,
        "config": res.config,
        "starting_equity": res.starting_equity,
        "ending_wallet": res.ending_wallet,
        "ending_equity": res.ending_equity,
        "net_pnl": res.net_pnl,
        "closed_pnl": res.closed_pnl,
        "open_adjustment": res.open_adjustment,
        "fees": res.fees,
        "funding": res.funding,
        "stats": res.stats,
        "open_positions": res.open_positions,
    }
    for name, data in (
        ("summary.json", summary),
        ("trades.json", res.trades),
        ("equity.json", res.equity_curve),
        ("events.json", res.events),
    ):
        p = os.path.join(out_dir, name)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        paths.append(p)
    return paths


def write_twobook_outputs(out_dir: str, result: TwoBookResult) -> list[str]:
    os.makedirs(out_dir, exist_ok=True)
    paths: list[str] = []
    paths.extend(_write_book_files(os.path.join(out_dir, "e0"), result.e0))
    paths.extend(_write_book_files(os.path.join(out_dir, "b4"), result.b4))
    summary = {
        "rules": EB.VERSION,
        "config": result.config,
        "e0": {
            "starting_equity": result.e0.starting_equity,
            "ending_equity": result.e0.ending_equity,
            "net_pnl": result.e0.net_pnl,
            "closed_pnl": result.e0.closed_pnl,
            "open_adjustment": result.e0.open_adjustment,
            "fees": result.e0.fees,
            "funding": result.e0.funding,
            "stats": result.e0.stats,
            "open_positions": result.e0.open_positions,
        },
        "b4": {
            "starting_equity": result.b4.starting_equity,
            "ending_equity": result.b4.ending_equity,
            "net_pnl": result.b4.net_pnl,
            "closed_pnl": result.b4.closed_pnl,
            "open_adjustment": result.b4.open_adjustment,
            "fees": result.b4.fees,
            "funding": result.b4.funding,
            "stats": result.b4.stats,
            "open_positions": result.b4.open_positions,
        },
        "combined": {
            "starting_equity": result.combined.starting_equity,
            "ending_equity": result.combined.ending_equity,
            "net_pnl": result.combined.net_pnl,
            "closed_pnl": result.combined.closed_pnl,
            "open_adjustment": result.combined.open_adjustment,
            "fees": result.combined.fees,
            "funding": result.combined.funding,
            "stats": result.combined.stats,
            "open_positions": result.combined.open_positions,
        },
        "equal_risk_half": {
            "net_pnl": round(result.combined.net_pnl / 2.0, 6),
            "closed_pnl": round(result.combined.closed_pnl / 2.0, 6),
            "mtm_max_drawdown": round(result.combined.stats["max_drawdown"] / 2.0, 4),
            "closed_max_drawdown": round(result.combined.stats["closed_max_drawdown"] / 2.0, 4),
        },
        "pair_metrics": result.pair_metrics,
    }
    for name, data in (
        ("summary.json", summary),
        ("trades.json", result.combined.trades),
        ("equity.json", result.combined.equity_curve),
        ("events.json", result.combined.events),
    ):
        p = os.path.join(out_dir, name)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        paths.append(p)
    return paths


def _print_book_line(label: str, res: BookResult) -> None:
    st = res.stats
    pf = "inf" if st.get("profit_factor_infinite") else (f"{st['profit_factor']:.2f}" if st.get("profit_factor") is not None else "n/a")
    print(
        f"  {label:<6} trades={st['trades']:<4} win={st['win_rate']:5.1%}  "
        f"closed={res.closed_pnl:+10.2f}  open={res.open_adjustment:+9.2f}  "
        f"net={res.net_pnl:+10.2f}  PF={pf:<5}  t={str(st['t_stat']):<6}  "
        f"clsDD={st['closed_max_drawdown']:8.2f}  mtmDD={st['max_drawdown']:8.2f}"
    )


def print_summary(result: TwoBookResult, out_dir: str) -> None:
    cfg = result.config
    print(f"rules:      {EB.VERSION}  symbols={','.join(cfg['symbols'])}")
    specs = cfg.get("symbol_specs") or {}
    if specs:
        bits = []
        for s, sp in specs.items():
            w = sp.get("compress_width")
            wtxt = f"width={w*100:.2f}%" if w is not None else "width=off"
            bits.append(f"{s} tick={sp.get('tick')} {wtxt}")
        print(f"filters:    {'; '.join(bits)}")
    print(
        f"settings:   path={cfg['path']}  slippage={cfg['slippage']*10000:.1f}bp  "
        f"fee={cfg['taker_fee']}  funding={cfg['use_funding']}  slot={cfg['slot_usdc']:.0f}"
    )
    sz = cfg.get("sizing")
    if isinstance(sz, dict) and sz.get("mode") != "fixed":
        brake_txt = f"brake={sz['brake_t1_dd']*100:.0f}%/{sz['brake_t2_dd']*100:.0f}%" if sz.get("use_brake") else "brake=off"
        skim_txt = f"skim={sz['skim_step']*100:.0f}%->{sz['skim_frac']*100:.0f}%" if sz.get("skim_step") else "skim=off"
        print(
            f"sizing:     mode={sz['mode']}  slot_frac={sz['slot_frac']*100:.1f}%/book  "
            f"{brake_txt}  {skim_txt}  bounds=[{sz['min_slot_usdc']:.0f},{sz['max_slot_usdc']:.0f}]"
        )
    if result.combined.equity_curve:
        print(
            f"period:     {result.combined.equity_curve[0]['time']} .. "
            f"{result.combined.equity_curve[-1]['time']} ({len(result.combined.equity_curve)} 1H bars)"
        )
    _print_book_line("E0", result.e0)
    _print_book_line("B4", result.b4)
    _print_book_line("E0+B4", result.combined)
    if isinstance(sz, dict) and sz.get("mode") != "fixed":
        cs = result.combined.stats
        vault_tot = (
            float((result.e0.stats.get("sizing") or {}).get("vault_reserved", 0.0))
            + float((result.b4.stats.get("sizing") or {}).get("vault_reserved", 0.0))
        )
        cagr_s = f"{cs['cagr']*100:.1f}%" if cs.get("cagr") is not None else "n/a"
        calmar_s = f"{cs['calmar']:.2f}" if cs.get("calmar") is not None else "n/a"
        print(
            f"  compound: start={result.combined.starting_equity:,.0f}  end={result.combined.ending_equity:,.2f} "
            f"({cs.get('multiple', 0):.2f}x)  CAGR={cagr_s}  MaxDD%={cs['max_drawdown_pct']*100:.1f}%  "
            f"Calmar={calmar_s}  vault={vault_tot:,.2f}"
        )
    else:
        print(
            f"  0.5xAB closed={result.combined.closed_pnl/2:+10.2f}  "
            f"net={result.combined.net_pnl/2:+10.2f}  "
            f"clsDD={result.combined.stats['closed_max_drawdown']/2:8.2f}  "
            f"mtmDD={result.combined.stats['max_drawdown']/2:8.2f}"
        )
    pm = result.pair_metrics.get("mtm") or {}
    if pm:
        print(
            f"  pair(mtm): days={pm.get('days')} corr={pm.get('correlation')}  "
            f"overlap={pm.get('drawdown_overlap_share')}  "
            f"B4_on_E0_loss={pm.get('b4_mean_on_e0_loss_days')}"
        )
    print(f"output:     {out_dir}")


def load_twobook_market(
    symbols: tuple[str, ...],
    start_ms: int,
    end_ms: int,
    cache_dir: str,
    cache_only: bool,
    want_funding: bool,
    quiet: bool,
    warmup_4h: int = WARMUP_4H,
) -> tuple[dict, dict, dict]:
    lookback_1h = start_ms - WARMUP_1H * EB.HOUR_MS
    lookback_4h = start_ms - int(warmup_4h) * EB.FOUR_H_MS
    prog = S.progress_logger(quiet)
    k1, k4, fr = {}, {}, {}
    for sym in symbols:
        if cache_only:
            a = D.load_cached_klines(cache_dir, sym, "1h", lookback_1h, end_ms)
            b = D.load_cached_klines(cache_dir, sym, "4h", lookback_4h, end_ms)
            if not a or not b:
                raise SystemExit(f"cache-only: missing 1h/4h klines for {sym} in {cache_dir}")
            k1[sym], k4[sym] = a, b
            if want_funding:
                fr[sym] = D.load_cached_funding(cache_dir, sym, start_ms, end_ms + EB.HOUR_MS)
        else:
            k1[sym] = D.fetch_klines(sym, "1h", lookback_1h, end_ms, cache_dir, progress=prog)
            k4[sym] = D.fetch_klines(sym, "4h", lookback_4h, end_ms, cache_dir, progress=prog)
            if want_funding:
                fr[sym] = D.fetch_funding(sym, start_ms, end_ms + EB.HOUR_MS, cache_dir, progress=prog)
            if not k1[sym] or not k4[sym]:
                raise SystemExit(f"no klines returned for {sym}")
    return k1, k4, fr


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Two-book backtest for E0 + B4 (local, no live orders)")
    p.add_argument(
        "-t", "--symbol",
        dest="t_symbols",
        action="append",
        default=None,
        metavar="SYMBOL",
        help="Symbol to backtest; repeatable or comma-separated (default BTCUSDC,ETHUSDC).",
    )
    p.add_argument("--symbols", default=None, help="Comma-separated symbols (default BTCUSDC,ETHUSDC)")
    p.add_argument(
        "--compress-width",
        type=float,
        default=None,
        metavar="PCT",
        help="Max E0 compression box width in percent for non-BTC/ETH symbols (e.g. 1.30 means 1.30%%). "
             "If omitted, non-BTC/ETH symbols skip E0 compression entries.",
    )
    p.add_argument("--start", required=True, help="Start date/time (Asia/Shanghai if no tz)")
    p.add_argument("--end", required=True, help="End date/time (Asia/Shanghai if no tz)")
    p.add_argument("--starting-equity", type=float, default=1_000_000.0, help="Starting equity per book (default 1000000)")
    p.add_argument("--slot-usdc", type=float, default=R.SLOT_USDC, help="Fixed slot margin USDC (default 1000; 500 for half-risk)")
    p.add_argument(
        "--sizing-preset",
        choices=("fixed", "conservative", "balanced", "aggressive", "aggressive_v2"),
        default="fixed",
        help="Money-management preset: fixed (default), conservative, balanced (Scheme 5), aggressive (Scheme 7 Base), aggressive_v2 (Scheme 7 Upgraded + A4: E0 20%%/10-20, B4 10%%/15-25, 50%%->30%% skim).",
    )
    p.add_argument("--slot-frac", type=float, default=None, help="Override compound slot fraction of single-book equity (e.g. 0.20)")
    p.add_argument("--min-slot", type=float, default=None, help="Min compound slot USDC (default 100)")
    p.add_argument("--max-slot", type=float, default=None, help="Max compound slot USDC (default 50000)")
    p.add_argument("--no-dd-brake", action="store_true", help="Disable drawdown brake in compound mode")
    p.add_argument("--skim-step", type=float, default=None, help="Profit-skim step fraction (e.g. 0.50 for +50%% milestones)")
    p.add_argument("--skim-frac", type=float, default=None, help="Fraction of milestone gain skimmed to vault (default 0.30)")
    p.add_argument("--b4-mo-roll", action="store_true", help="Enable B4 constant-leverage floating-profit rolling (+10%% move, +25%% isolated add-on, max 2 rolls)")
    p.add_argument("--b4-roll-hm", action="store_true", help="Require prior locked SL profit to cover add-on risk when --b4-mo-roll is enabled")
    p.add_argument("--taker-fee", type=float, default=S.DEFAULT_TAKER_FEE, help="Per-fill taker fee (default 0.0004)")
    p.add_argument("--slippage", type=float, default=DEFAULT_SLIPPAGE, help="Adverse slippage per fill (e.g. 0.0002 for 2bp)")
    p.add_argument("--funding", action="store_true", help="Apply official fundingRate history")
    p.add_argument("--path", choices=("favorable-first", "adverse-first"), default=S.DEFAULT_PATH)
    p.add_argument("--warmup-4h", type=int, default=WARMUP_4H, help="4H warmup bars before --start (default 300)")
    p.add_argument("--cache-dir", default=None, help="Cache directory (default ./backtest_data)")
    p.add_argument("--cache-only", action="store_true", help="Read local cache only")
    p.add_argument("--out", default=None, help="Output directory")
    p.add_argument("--quiet", action="store_true")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    symbols = S.resolve_symbols(args.t_symbols, args.symbols)
    if not symbols:
        print("no symbols", file=sys.stderr)
        return 2
    start_ms = S.to_ms(S.parse_when(args.start, end_of_day=False))
    end_ms = S.to_ms(S.parse_when(args.end, end_of_day=True))
    if end_ms <= start_ms:
        print("end must be after start", file=sys.stderr)
        return 2
    cache_dir = os.path.abspath(args.cache_dir or D.default_cache_dir())
    specs = S.load_specs(symbols, args.compress_width, cache_dir, args.cache_only, args.quiet)
    k1, k4, fr = load_twobook_market(
        symbols, start_ms, end_ms, cache_dir, args.cache_only, args.funding, args.quiet, warmup_4h=args.warmup_4h
    )
    sizing_cfg: SZ.SizingConfig | None = None
    b4_sizing_cfg: SZ.SizingConfig | None = None
    if args.sizing_preset != "fixed" or args.slot_frac is not None:
        preset_name = args.sizing_preset if args.sizing_preset != "fixed" else "aggressive"
        book_cfgs = SZ.preset_book_configs(
            preset_name,
            slot_frac=args.slot_frac,
            min_slot_usdc=args.min_slot,
            max_slot_usdc=args.max_slot,
            use_brake=False if args.no_dd_brake else None,
            skim_step=args.skim_step,
            skim_frac=args.skim_frac,
        )
        sizing_cfg = book_cfgs["e0"]
        if book_cfgs["b4"] != book_cfgs["e0"]:
            b4_sizing_cfg = book_cfgs["b4"]
    cfg = TwoBookConfig(
        symbols=symbols,
        starting_equity_per_book=float(args.starting_equity),
        slot_usdc=float(args.slot_usdc),
        taker_fee=float(args.taker_fee),
        slippage=float(args.slippage),
        use_funding=bool(args.funding),
        path=args.path,
        trade_from_ms=start_ms,
        end_open_ms=end_ms,
        sizing=sizing_cfg,
        b4_sizing=b4_sizing_cfg,
        b4_mo_roll=bool(args.b4_mo_roll),
        b4_roll_house_money=bool(args.b4_roll_hm),
    )
    result = run_e0_b4_backtest(k1, k4, funding=fr, config=cfg, symbol_specs=specs)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = os.path.abspath(args.out or os.path.join(cache_dir, "runs", f"e0_b4_{stamp}"))
    write_twobook_outputs(out_dir, result)
    print_summary(result, out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

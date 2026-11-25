"""Bar-walk backtest for RULES_v2026-11-21.2.

Reuses rules.py and structure_guard.py for detection, sizing, SL/TP, trail, and
pullback-fail invalidation. Does not import daemon.py / planner.py / engine.py
(those talk to the live exchange).
"""
from __future__ import annotations

import datetime as dt
import math
from contextlib import contextmanager
from dataclasses import dataclass, field, asdict
from typing import Any, Iterable

from bot import rules as R
from bot import structure_guard as G

# Match rules.FEE_ROUND_TRIP_PCT (0.08% bilateral ≈ 0.04% taker each side).
DEFAULT_TAKER_FEE = 0.0004
DEFAULT_PATH = "favorable-first"  # also: "adverse-first"
EXPIRE_REFRESH = "refresh"  # live planner rewrites expires=now+expire_h each eval
EXPIRE_FROM_ARM = "from-arm"  # stricter: expire from first hang, per the rules text
MAINT_FRAC = 0.004  # rough isolated maintenance; liquidation is approximate

# BTC's compression cap; documented fallback if the user passes --compress-width
# for a non-BTC/ETH symbol. We do not apply this silently (quieter names would over-arm).
FALLBACK_COMPRESS_WIDTH = 0.0090
LIVE_SCOPE = tuple(R.SYMBOLS)


@dataclass
class SymbolSpec:
    """Exchange filters + optional compression width for one backtest symbol."""
    symbol: str
    tick: float
    step: float
    min_qty: float
    min_notional: float
    compress_width: float | None  # None = do not run Entry A (compression)
    status: str | None = None
    contract_type: str | None = None
    underlying_type: str | None = None
    quote: str | None = None
    source: str = "manual"


def spec_from_rules(sym: str) -> SymbolSpec:
    if sym not in R.TICK:
        raise KeyError(sym)
    return SymbolSpec(
        symbol=sym,
        tick=float(R.TICK[sym]),
        step=float(R.QTY_STEP[sym]),
        min_qty=float(R.MIN_QTY[sym]),
        min_notional=float(R.MIN_NOTIONAL[sym]),
        compress_width=float(R.COMPRESS_MAX_WIDTH[sym]) if sym in R.COMPRESS_MAX_WIDTH else None,
        status="TRADING",
        contract_type="PERPETUAL",
        underlying_type="COIN",
        quote="USDC" if sym.endswith("USDC") else None,
        source="rules.py",
    )


def spec_from_filters(filt: dict, compress_width: float | None) -> SymbolSpec:
    sym = str(filt["symbol"]).upper()
    min_n = filt.get("minNotional")
    return SymbolSpec(
        symbol=sym,
        tick=float(filt["tickSize"]),
        step=float(filt["stepSize"]),
        min_qty=float(filt["minQty"]),
        min_notional=float(min_n if min_n is not None else 0.0) or 1.0,
        compress_width=compress_width,
        status=filt.get("status"),
        contract_type=filt.get("contractType"),
        underlying_type=filt.get("underlyingType"),
        quote=filt.get("quoteAsset") or filt.get("marginAsset"),
        source=str(filt.get("source") or "exchangeInfo"),
    )


def default_specs_for(symbols: tuple[str, ...], extra: dict[str, SymbolSpec] | None = None) -> dict[str, SymbolSpec]:
    out: dict[str, SymbolSpec] = {}
    extra = extra or {}
    for s in symbols:
        if s in extra:
            out[s] = extra[s]
        elif s in R.TICK:
            out[s] = spec_from_rules(s)
        else:
            raise ValueError(
                f"no SymbolSpec for {s}: pass filters from exchangeInfo or a test fixture"
            )
    return out


@contextmanager
def overlay_rules(specs: dict[str, SymbolSpec]):
    """Temporarily extend rules.py lookup tables so detect_*/size_order work for extra symbols.

    Restores the original dicts and SYMBOLS tuple on exit. Does not write any live file.
    """
    orig_tick = dict(R.TICK)
    orig_step = dict(R.QTY_STEP)
    orig_minq = dict(R.MIN_QTY)
    orig_notional = dict(R.MIN_NOTIONAL)
    orig_width = dict(R.COMPRESS_MAX_WIDTH)
    orig_symbols = R.SYMBOLS
    try:
        for sym, sp in specs.items():
            R.TICK[sym] = sp.tick
            R.QTY_STEP[sym] = sp.step
            R.MIN_QTY[sym] = sp.min_qty
            R.MIN_NOTIONAL[sym] = sp.min_notional
            if sp.compress_width is not None:
                R.COMPRESS_MAX_WIDTH[sym] = sp.compress_width
        R.SYMBOLS = tuple(specs.keys())
        yield
    finally:
        R.TICK.clear(); R.TICK.update(orig_tick)
        R.QTY_STEP.clear(); R.QTY_STEP.update(orig_step)
        R.MIN_QTY.clear(); R.MIN_QTY.update(orig_minq)
        R.MIN_NOTIONAL.clear(); R.MIN_NOTIONAL.update(orig_notional)
        R.COMPRESS_MAX_WIDTH.clear(); R.COMPRESS_MAX_WIDTH.update(orig_width)
        R.SYMBOLS = orig_symbols


def build_plans(
    sym: str,
    k1_incl: list,
    k4_incl: list,
    mark: float,
    allow_compression: bool,
    slot_usdc: float | None = None,
) -> tuple[dict, str]:
    """Same as rules.build_plans_for_symbol, but can skip Entry A when width is unscoped."""
    if allow_compression:
        return R.build_plans_for_symbol(sym, k1_incl, k4_incl, mark, slot_usdc=slot_usdc)
    if sym not in R.SYMBOLS:
        return {}, f"{sym} not in scope"
    c1 = R.closed_only(k1_incl)
    c4 = R.closed_only(k4_incl)
    if len(c1) < 16:
        return {}, "insufficient closed 1H bars"
    ok_regime, regime_note = R.regime_allows_entry(c4)
    if not ok_regime:
        return {}, f"{sym} regime blocked: {regime_note}; mark={mark}"
    pf = R.detect_pullback_fail(sym, c1, mark, slot_usdc=slot_usdc)
    if pf and pf.get("sides"):
        return pf["sides"], f"{sym} pullback_fail armed"
    return {}, (
        f"{sym} no structure: compression skipped (pass --compress-width for Entry A on "
        f"non-BTC/ETH symbols) and no closed-bar pullback-fail; mark={mark}"
    )



def _ms_to_iso(ms: int) -> str:
    t = dt.datetime.fromtimestamp(ms / 1000.0, R.SHANGHAI)
    return t.isoformat(timespec="seconds")


def _bar_dict(row: list) -> dict:
    return {
        "t": int(row[0]),
        "o": float(row[1]),
        "h": float(row[2]),
        "l": float(row[3]),
        "c": float(row[4]),
        "v": float(row[5]),
        "close_t": int(row[6]) if len(row) > 6 else int(row[0]) + 3_599_999,
    }


def _with_forming(closed_rows: list) -> list:
    """Append a dummy forming candle so rules.closed_only keeps the real last close."""
    if not closed_rows:
        return []
    last = closed_rows[-1]
    close_t = int(last[6]) if len(last) > 6 else int(last[0]) + 3_599_999
    px = float(last[4])
    forming = [close_t + 1, px, px, px, px, 0, close_t + 3_600_000]
    return list(closed_rows) + [forming]


def closed_rows_asof(rows: list, asof_close_ms: int) -> list:
    """Rows whose closeTime is at or before asof (fully closed)."""
    out = []
    for r in rows:
        try:
            ct = int(r[6]) if len(r) > 6 else int(r[0])
        except (TypeError, ValueError, IndexError):
            continue
        if ct <= asof_close_ms:
            out.append(r)
    return out


def plan_id(sym: str, side: str, kind: str, trigger: float) -> str:
    return f"{sym}_{side}_{kind}_{int(float(trigger) * 1000)}"


@dataclass
class PendingEntry:
    symbol: str
    side: str
    kind: str
    trigger: float
    sl: float
    tp: float
    qty: float
    leverage: int
    plan_id: str
    created_ms: int
    expire_h: float
    rules: str = R.VERSION
    swing: float | None = None
    break_t: int | None = None
    fail_t: int | None = None
    box_high: float | None = None
    box_low: float | None = None
    box_bars: int | None = None
    risk_usd: float | None = None

    def expires_ms(self) -> int:
        return int(self.created_ms + float(self.expire_h) * 3600 * 1000)


@dataclass
class Position:
    symbol: str
    side: str
    kind: str
    entry: float
    qty: float
    leverage: int
    sl: float
    initial_sl: float
    tp: float
    opened_ms: int
    plan_id: str
    rules: str = R.VERSION
    trail: dict = field(default_factory=dict)
    entry_fee: float = 0.0
    funding: float = 0.0
    swing: float | None = None
    break_t: int | None = None
    fail_t: int | None = None
    initial_tp: float | None = None

    def margin(self) -> float:
        return (self.qty * self.entry) / max(1, int(self.leverage))

    def liq_price(self) -> float:
        # Approximate: isolated loss of ~margin * (1 - maintenance).
        room = self.margin() * (1.0 - MAINT_FRAC)
        dist = room / self.qty if self.qty else 0.0
        if self.side == "short":
            return self.entry + dist
        return self.entry - dist


@dataclass
class Trade:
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
    tp: float
    gross_pnl: float
    entry_fee: float
    exit_fee: float
    funding: float
    net_pnl: float
    mfe_r: float
    trail_stage: str
    swing: float | None = None
    break_t: int | None = None
    rules: str = R.VERSION


@dataclass
class BacktestConfig:
    symbols: tuple[str, ...] = R.SYMBOLS
    starting_equity: float = R.BASE_PRINCIPAL
    taker_fee: float = DEFAULT_TAKER_FEE
    use_funding: bool = False
    path: str = DEFAULT_PATH
    expire_mode: str = EXPIRE_REFRESH
    trade_from_ms: int | None = None  # bars before this are warmup only
    symbol_specs: dict | None = None  # optional {sym: SymbolSpec}; filled by run_backtest
    dynamic_slot: bool = True  # True: slot_usdc = wallet / N_SLOTS (1/5 balance); False: fixed SLOT_USDC


@dataclass
class BacktestResult:
    config: dict
    starting_equity: float
    ending_wallet: float
    ending_equity: float
    net_pnl: float
    fees: float
    funding: float
    trades: list[dict]
    equity_curve: list[dict]
    events: list[dict]
    open_positions: list[dict]
    pending_entries: list[dict]
    invalidated: list
    assumptions: list[str]
    stats: dict


def _gross(side: str, entry: float, exit_px: float, qty: float) -> float:
    if side == "short":
        return (entry - exit_px) * qty
    return (exit_px - entry) * qty


def _fee(qty: float, px: float, rate: float) -> float:
    return abs(qty * px * rate)


def _fmt_px(sym: str, px: float) -> float:
    return float(R.fmt_price(float(px), sym))


def _hit_stop(side: str, sl: float, px: float) -> bool:
    return (px >= sl) if side == "short" else (px <= sl)


def _hit_tp(side: str, tp: float, px: float) -> bool:
    return (px <= tp) if side == "short" else (px >= tp)


def _fill_entry_px(side: str, trigger: float, bar: dict) -> float | None:
    """STOP_MARKET fill at trigger, or at open if the bar gaps through."""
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


def _unrealized(pos: Position, mark: float) -> float:
    return _gross(pos.side, pos.entry, mark, pos.qty)


class Simulator:
    def __init__(self, config: BacktestConfig | None = None):
        self.cfg = config or BacktestConfig()
        if self.cfg.path not in ("favorable-first", "adverse-first"):
            raise ValueError(f"unknown path: {self.cfg.path}")
        if self.cfg.expire_mode not in (EXPIRE_REFRESH, EXPIRE_FROM_ARM):
            raise ValueError(f"unknown expire_mode: {self.cfg.expire_mode}")
        if not self.cfg.symbols:
            raise ValueError("no symbols")
        self.specs = default_specs_for(self.cfg.symbols, self.cfg.symbol_specs)
        self.wallet = float(self.cfg.starting_equity)
        self.positions: dict[str, Position] = {}
        self.pending: dict[str, dict[str, PendingEntry]] = {s: {} for s in self.cfg.symbols}
        self.invalidated: list = []
        self.trades: list[Trade] = []
        self.events: list[dict] = []
        self.equity_curve: list[dict] = []
        self.fees_paid = 0.0
        self.funding_paid = 0.0  # net: negative means we paid
        self._funding_index: dict[str, list[dict]] = {}
        self._funding_used: set[tuple[str, int]] = set()

    def log(self, ms: int, event: str, **kw):
        if "kind" in kw:
            kw = {("entry_kind" if k == "kind" else k): v for k, v in kw.items()}
        row = {"time": _ms_to_iso(ms), "ms": ms, "kind": event, **kw}
        self.events.append(row)

    def slots_used(self) -> int:
        reserved = {s for s, sides in self.pending.items() if sides}
        pos = [
            {"symbol": s, "positionAmt": (p.qty if p.side == "long" else -p.qty)}
            for s, p in self.positions.items()
        ]
        return R.slots_used(pos, reserved)

    def equity(self, marks: dict[str, float]) -> float:
        u = 0.0
        for s, p in self.positions.items():
            if s in marks:
                u += _unrealized(p, marks[s])
        return self.wallet + u

    def set_funding(self, funding_by_symbol: dict[str, list] | None):
        # Index funding rows by snapped hour open_ms (Binance fundingTime often has 1-20ms jitter).
        idx: dict[str, dict[int, list[dict]]] = {}
        for s, rows in (funding_by_symbol or {}).items():
            by_hour: dict[int, list[dict]] = {}
            for row in rows or []:
                try:
                    ft = int(row["fundingTime"])
                except (KeyError, TypeError, ValueError):
                    continue
                snapped = round(ft / 3_600_000) * 3_600_000
                key_ms = snapped if abs(ft - snapped) <= 60_000 else ft
                by_hour.setdefault(key_ms, []).append(row)
            idx[s] = by_hour
        self._funding_index = idx

    def _apply_funding(self, sym: str, at_ms: int, mark_fallback: float):
        if not self.cfg.use_funding or sym not in self.positions:
            return
        pos = self.positions[sym]
        for row in (self._funding_index.get(sym) or {}).get(at_ms) or []:
            try:
                ft = int(row["fundingTime"])
                rate = float(row["fundingRate"])
            except (KeyError, TypeError, ValueError):
                continue
            key = (sym, ft)
            if key in self._funding_used:
                continue
            mark = row.get("markPrice")
            try:
                mark = float(mark) if mark not in (None, "") else mark_fallback
            except (TypeError, ValueError):
                mark = mark_fallback
            # Long pays positive funding; short receives it.
            signed_qty = pos.qty if pos.side == "long" else -pos.qty
            cash = -signed_qty * mark * rate
            self.wallet += cash
            pos.funding += cash
            self.funding_paid += cash
            self._funding_used.add(key)
            self.log(at_ms, "funding", symbol=sym, rate=rate, mark=mark, cash=round(cash, 8))

    def _apply_trail(self, pos: Position, mark: float, day: str, ms: int = 0) -> None:
        decision = R.evaluate_trail(
            pos.symbol, pos.side, pos.entry, pos.initial_sl, pos.sl, mark, pos.trail, day=day
        )
        pos.trail = decision["trail"]
        if decision.get("action") and decision.get("desired_sl") is not None:
            old = pos.sl
            pos.sl = float(decision["desired_sl"])
            pos.trail = {**decision["trail"], "stage": decision["action"]}
            self.log(
                ms,
                "trail",
                symbol=pos.symbol,
                action=decision["action"],
                reason=decision["reason"],
                sl_from=old,
                sl_to=pos.sl,
                mark=mark,
            )

    def _close(self, pos: Position, exit_px: float, exit_ms: int, reason: str) -> Trade:
        exit_px = _fmt_px(pos.symbol, exit_px)
        exit_fee = _fee(pos.qty, exit_px, self.cfg.taker_fee)
        gross = _gross(pos.side, pos.entry, exit_px, pos.qty)
        net = gross - pos.entry_fee - exit_fee + pos.funding
        self.wallet += gross - exit_fee
        self.fees_paid += exit_fee
        trade = Trade(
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
            tp=pos.tp,
            gross_pnl=round(gross, 8),
            entry_fee=round(pos.entry_fee, 8),
            exit_fee=round(exit_fee, 8),
            funding=round(pos.funding, 8),
            net_pnl=round(net, 8),
            mfe_r=round(float((pos.trail or {}).get("mfe_r") or 0.0), 6),
            trail_stage=str((pos.trail or {}).get("stage") or "none"),
            swing=pos.swing,
            break_t=pos.break_t,
            rules=pos.rules,
        )
        self.trades.append(trade)
        self.positions.pop(pos.symbol, None)
        self.log(
            exit_ms,
            "exit",
            symbol=pos.symbol,
            side=pos.side,
            reason=reason,
            px=exit_px,
            net=trade.net_pnl,
        )
        if pos.kind == "pullback_fail":
            rec = G.structure_record(
                pos.symbol,
                pos.side,
                {
                    "kind": pos.kind,
                    "swing": pos.swing,
                    "break_t": pos.break_t,
                    "fail_t": pos.fail_t,
                    "trigger": None,
                    "sl": pos.initial_sl,
                    "tp": pos.tp,
                    "plan_id": pos.plan_id,
                    "entry": pos.entry,
                    "qty": pos.qty,
                },
            )
            if rec:
                rec["reason"] = reason
                rec["invalidated_at"] = _ms_to_iso(exit_ms)
                self.invalidated = G.append_invalidated(self.invalidated, rec)
                self.log(
                    exit_ms,
                    "invalidate",
                    symbol=pos.symbol,
                    side=pos.side,
                    swing=pos.swing,
                    break_t=pos.break_t,
                    reason=reason,
                )
        return trade

    def _try_exit_at(self, pos: Position, px: float, ms: int, prefer: str) -> bool:
        """Check SL / TP / liq at a single price. prefer is 'sl' or 'tp' if both hit."""
        liq = pos.liq_price()
        hit_liq = _hit_stop(pos.side, liq, px)
        hit_sl = _hit_stop(pos.side, pos.sl, px)
        hit_tp = _hit_tp(pos.side, pos.tp, px)
        if hit_liq and (not hit_sl or (pos.side == "short" and liq < pos.sl) or (pos.side == "long" and liq > pos.sl)):
            # Gap through the stop past liquidation: use liq if the stop itself was also gapped.
            # If the stop is tighter than liq (always, unless gapped past both), SL should fire first
            # when the path actually trades through SL. Only liquidate when px is through liq
            # AND through SL (gap), using liq as the fill.
            if hit_sl:
                # Both: if this is a continuous touch, SL is first; if open already past liq, liq.
                # Caller passes open as the first price, so a gap is handled here.
                self._close(pos, liq, ms, "liquidation")
                return True
        if hit_sl and hit_tp:
            if prefer == "tp":
                self._close(pos, pos.tp, ms, "tp")
            else:
                self._close(pos, pos.sl, ms, "sl")
            return True
        if hit_sl:
            self._close(pos, pos.sl, ms, "sl")
            return True
        if hit_tp:
            self._close(pos, pos.tp, ms, "tp")
            return True
        return False

    def _exit_px_gap(self, pos: Position, bar: dict) -> bool:
        """If the bar opens through SL, TP, or liq, fill at open (or liq if past it)."""
        o = bar["o"]
        liq = pos.liq_price()
        if _hit_stop(pos.side, liq, o):
            self._close(pos, liq, bar["t"], "liquidation")
            return True
        if _hit_stop(pos.side, pos.sl, o):
            self._close(pos, o, bar["t"], "sl")
            return True
        if _hit_tp(pos.side, pos.tp, o):
            self._close(pos, o, bar["t"], "tp")
            return True
        return False

    def _simulate_position_bar(self, pos_key: str, bar: dict, day: str) -> None:
        pos = self.positions.get(pos_key)
        if not pos:
            return
        # Stamp day on any trail events in this bar.
        ev_before = len(self.events)
        if self._exit_px_gap(pos, bar):
            return
        fav = bar["l"] if pos.side == "short" else bar["h"]
        adv = bar["h"] if pos.side == "short" else bar["l"]
        close = bar["c"]
        close_ms = bar["close_t"]

        if self.cfg.path == "favorable-first":
            self._apply_trail(pos, fav, day, ms=close_ms)
            if self._try_exit_at(pos, fav, close_ms, prefer="tp"):
                return
            # Retrace from the day's extreme toward the adverse side (same bar).
            self._apply_trail(pos, adv, day, ms=close_ms)
            if pos_key not in self.positions:
                return
            if self._try_exit_at(self.positions[pos_key], adv, close_ms, prefer="sl"):
                return
        else:
            # Conservative: honor the stop/target on the adverse extreme before
            # granting intra-bar trail upgrades.
            if self._try_exit_at(pos, adv, close_ms, prefer="sl"):
                return
            self._apply_trail(pos, fav, day, ms=close_ms)
            if pos_key not in self.positions:
                return
            if self._try_exit_at(self.positions[pos_key], fav, close_ms, prefer="tp"):
                return

        pos = self.positions.get(pos_key)
        if not pos:
            return
        self._apply_trail(pos, close, day, ms=close_ms)
        for ev in self.events[ev_before:]:
            if ev.get("kind") == "trail" and ev.get("ms") == 0:
                ev["ms"] = close_ms
                ev["time"] = _ms_to_iso(close_ms)

    def _open_from_pending(self, pend: PendingEntry, fill_px: float, fill_ms: int) -> None:
        fee = _fee(pend.qty, fill_px, self.cfg.taker_fee)
        margin = (pend.qty * fill_px) / max(1, int(pend.leverage))
        if self.wallet < fee + min(margin * 0.1, 1.0) or self.wallet <= 0:
            self.log(fill_ms, "skip_entry_wallet", symbol=pend.symbol, side=pend.side, wallet=self.wallet)
            return
        self.wallet -= fee
        self.fees_paid += fee
        trail = R.init_trail(pend.side, fill_px, pend.sl, mark=fill_px, day=R.shanghai_day(fill_ms / 1000.0))
        pos = Position(
            symbol=pend.symbol,
            side=pend.side,
            kind=pend.kind,
            entry=fill_px,
            qty=pend.qty,
            leverage=int(pend.leverage),
            sl=pend.sl,
            initial_sl=pend.sl,
            tp=pend.tp,
            opened_ms=fill_ms,
            plan_id=pend.plan_id,
            rules=pend.rules,
            trail=trail,
            entry_fee=fee,
            swing=pend.swing,
            break_t=pend.break_t,
            fail_t=pend.fail_t,
            initial_tp=pend.tp,
        )
        self.positions[pend.symbol] = pos
        # OCO: drop all pending sides on this symbol.
        self.pending[pend.symbol] = {}
        self.log(
            fill_ms,
            "fill",
            symbol=pend.symbol,
            side=pend.side,
            entry_kind=pend.kind,
            px=fill_px,
            qty=pend.qty,
            sl=pend.sl,
            tp=pend.tp,
            plan_id=pend.plan_id,
        )

    def _process_pending_fills(self, sym: str, bar: dict) -> None:
        sides = dict(self.pending.get(sym) or {})
        if not sides or sym in self.positions:
            return
        hits: list[tuple[str, PendingEntry, float]] = []
        for side, pend in sides.items():
            px = _fill_entry_px(side, pend.trigger, bar)
            if px is not None:
                hits.append((side, pend, px))
        if not hits:
            return
        if len(hits) > 1:
            # Both compression sides touched in one bar: fill the trigger closer to open.
            o = bar["o"]
            hits.sort(key=lambda h: abs(h[1].trigger - o))
            self.log(
                bar["t"],
                "oco_ambiguous",
                symbol=sym,
                chosen=hits[0][0],
                rejected=hits[1][0],
            )
        side, pend, px = hits[0]
        fill_ms = bar["t"] if (
            (side == "short" and bar["o"] <= pend.trigger)
            or (side == "long" and bar["o"] >= pend.trigger)
        ) else bar["close_t"]
        self._open_from_pending(pend, _fmt_px(sym, px), fill_ms)

    def _expire_or_keep(self, pend: PendingEntry, now_ms: int) -> bool:
        """True if the pending entry should be cancelled for expiry."""
        if self.cfg.expire_mode == EXPIRE_FROM_ARM:
            return now_ms >= pend.expires_ms()
        # refresh mode: expiry only matters if we stopped re-emitting; handled as orphan.
        return False

    def _sync_plans(self, sym: str, sides: dict, now_ms: int, mark: float) -> None:
        if sym in self.positions:
            # In the market: cancel leftover entries (live cancel-opposite).
            if self.pending.get(sym):
                self.log(now_ms, "cancel_in_position", symbol=sym, sides=list(self.pending[sym]))
                self.pending[sym] = {}
            return

        wanted: dict[str, PendingEntry] = {}
        pos_list = [
            {"symbol": s, "positionAmt": (p.qty if p.side == "long" else -p.qty)}
            for s, p in self.positions.items()
        ]
        reserved = {s for s, sd in self.pending.items() if sd and s != sym}
        can = R.can_reserve(sym, pos_list, reserved)

        existing = dict(self.pending.get(sym) or {})
        for side, p in (sides or {}).items():
            pid = p.get("plan_id") or plan_id(sym, side, p["kind"], p["trigger"])
            prev = existing.get(side)
            if prev and prev.plan_id == pid:
                if self._expire_or_keep(prev, now_ms):
                    self.log(now_ms, "expire", symbol=sym, side=side, plan_id=pid)
                    continue
                wanted[side] = prev
                continue
            # New plan (or replacement). No-chase: do not hang if mark is already through.
            trig = float(p["trigger"])
            if side == "short" and mark <= trig:
                self.log(now_ms, "no_chase", symbol=sym, side=side, mark=mark, trigger=trig)
                continue
            if side == "long" and mark >= trig:
                self.log(now_ms, "no_chase", symbol=sym, side=side, mark=mark, trigger=trig)
                continue
            if not can and side not in existing:
                self.log(now_ms, "slot_blocked", symbol=sym, side=side, used=self.slots_used())
                continue
            pend = PendingEntry(
                symbol=sym,
                side=side,
                kind=p["kind"],
                trigger=trig,
                sl=float(p["sl"]),
                tp=float(p["tp"]),
                qty=float(p["qty"]),
                leverage=int(p.get("leverage") or R.FIXED_LEVERAGE),
                plan_id=pid,
                created_ms=now_ms,
                expire_h=float(p.get("expire_h") or (R.PF_EXPIRE_H if p["kind"] == "pullback_fail" else R.COMPRESS_EXPIRE_H)),
                rules=p.get("rules") or R.VERSION,
                swing=p.get("swing"),
                break_t=int(p["break_t"]) if p.get("break_t") is not None else None,
                fail_t=int(p["fail_t"]) if p.get("fail_t") is not None else None,
                box_high=p.get("box_high"),
                box_low=p.get("box_low"),
                box_bars=p.get("box_bars"),
                risk_usd=p.get("risk_usd"),
            )
            if self._expire_or_keep(pend, now_ms):
                continue
            wanted[side] = pend
            self.log(now_ms, "arm", symbol=sym, side=side, entry_kind=p["kind"], trigger=trig, sl=pend.sl, tp=pend.tp, plan_id=pid)

        for side, prev in existing.items():
            if side not in wanted:
                self.log(now_ms, "orphan_cancel", symbol=sym, side=side, plan_id=prev.plan_id, trigger=prev.trigger)
        self.pending[sym] = wanted

    def evaluate_symbol(self, sym: str, k1_incl: list, k4_incl: list, mark: float, now_ms: int) -> str:
        sp = self.specs.get(sym)
        allow_comp = bool(sp is None or sp.compress_width is not None)
        slot = R.slot_usdc_for_balance(self.wallet) if self.cfg.dynamic_slot else R.SLOT_USDC
        sides, reason = build_plans(sym, k1_incl, k4_incl, mark, allow_compression=allow_comp, slot_usdc=slot)
        if sides:
            sides = G.attach_fail_t(sides, R.closed_only(k1_incl))
            sides, blocked = G.filter_invalidated_sides(sym, sides, self.invalidated)
            for note in blocked:
                self.log(now_ms, "blocked_invalidated", symbol=sym, note=note)
            for side, p in list(sides.items()):
                p["plan_id"] = plan_id(sym, side, p["kind"], p["trigger"])
                p["rules"] = R.VERSION
        else:
            sides = {}
        self._sync_plans(sym, sides, now_ms, mark)
        return reason

    def step_bar(self, sym: str, bar: dict, k1_rows_closed: list, k4_rows_closed: list, trade_ok: bool):
        day = R.shanghai_day(bar["t"] / 1000.0)
        # Funding at the bar open (00:00/08:00/16:00 UTC) for positions already open.
        self._apply_funding(sym, bar["t"], bar["o"])
        if trade_ok:
            self._process_pending_fills(sym, bar)
            if sym in self.positions:
                self._simulate_position_bar(sym, bar, day)
        # Re-evaluate structure on this close (plans hang for the next bar).
        if trade_ok or k1_rows_closed:
            k1 = _with_forming(k1_rows_closed)
            k4 = _with_forming(k4_rows_closed)
            mark = bar["c"]
            self.evaluate_symbol(sym, k1, k4, mark, bar["close_t"])


def _assumptions(cfg: BacktestConfig) -> list[str]:
    return [
        "Market path is official https://fapi.binance.com 1H (and 4H) klines, not demo-fapi.",
        "1H OHLC is used as a mark-price proxy. Live entries/stops use MARK_PRICE; last-price klines can differ from mark.",
        f"Intra-bar path default is {cfg.path}: favorable-first updates trail / may take TP at the favorable extreme before testing the (possibly tightened) stop on the adverse extreme. adverse-first tests the existing stop/target on the adverse extreme before any intra-bar trail upgrade. If a bar's range touches both SL and TP, the path setting decides the winner.",
        "STOP_MARKET entries fill at the trigger, or at the bar open if it gaps through. No extra slippage model.",
        f"Taker fee is {cfg.taker_fee} per fill (entry and exit). Default 0.0004 (0.04%) matches rules.FEE_ROUND_TRIP_PCT=0.0008 used for the trail breakeven buffer. Live paper fees may differ slightly from this assumed demo/taker rate.",
        (
            "Funding is applied from official /fapi/v1/fundingRate at 00:00/08:00/16:00 UTC "
            "to positions still open at that instant (bar open), using the record's markPrice when present."
            if cfg.use_funding
            else "Funding is omitted in this run (--funding to enable official fundingRate history)."
        ),
        (
            "Unfilled-plan expiry: live planner rewrites expires=now+8h/12h on every evaluation, "
            "so a structure that remains valid is not expired at 8h. Default expire_mode=refresh matches that; "
            "orphans are cancelled when a closed-bar re-evaluation no longer emits the same plan. "
            "expire_mode=from-arm expires from the first hang instead (stricter than live code, closer to the rules text)."
            if cfg.expire_mode == EXPIRE_REFRESH
            else "expire_mode=from-arm: unfilled plans expire expire_h hours after first hang even if the structure is still valid. Live planner currently refreshes expires each cycle."
        ),
        "Day extremes and MFE for the staged trail are taken from 1H highs/lows, not 5m mark klines. Retrace-to-lock may fire less often than live.",
        "Liquidation price is an approximation (isolated margin minus a 0.4% maintenance fraction). A 10x 5% stop should normally exit before liquidation unless the bar gaps through the stop.",
        "If both compression entry triggers are touched in the same bar, the trigger closer to the open is filled and the other is cancelled (OCO).",
        "Pullback-fail invalidation uses structure_guard on (symbol, side, swing, break_t) after any exit of that structure. No backfill: detect_pullback_fail still only arms on a just-closed fail bar.",
        "Re-evaluation is once per closed 1H bar (not every few seconds like the live daemon). Same rules functions, coarser timing.",
        "Does not start or modify the live daemon, and does not place exchange orders.",
        "Live paper trading remains BTCUSDC/ETHUSDC only. Extra -t symbols are for this local backtest; they are not authorized live trades.",
        (
            "Compression width: BTCUSDC 0.90% and ETHUSDC 1.30% stay as in rules.py. "
            "Other symbols do not reuse those caps silently. Pass --compress-width (percent, e.g. 0.90) "
            "to enable Entry A; if omitted, only pullback_fail is evaluated for those names."
        ),
        "Tick/step/minQty/minNotional for non-BTC/ETH symbols come from official fapi exchangeInfo (cached under backtest_data/filters/), not from the BTC/ETH tables in rules.py.",
    ]


def _stats(trades: list[Trade], starting: float, ending: float, curve: list[dict]) -> dict:
    n = len(trades)
    wins = [t for t in trades if t.net_pnl > 0]
    losses = [t for t in trades if t.net_pnl <= 0]
    gp = sum(t.net_pnl for t in wins)
    gl = abs(sum(t.net_pnl for t in losses))
    pf = (gp / gl) if gl > 0 else (math.inf if gp > 0 else 0.0)
    peak = starting
    max_dd = 0.0
    max_dd_pct = 0.0
    for row in curve:
        eq = float(row["equity"])
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > max_dd:
            max_dd = dd
            max_dd_pct = dd / peak if peak else 0.0
    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": (len(wins) / n) if n else 0.0,
        "profit_factor": pf if pf != math.inf else None,
        "profit_factor_infinite": pf == math.inf,
        "gross_profit": round(gp, 4),
        "gross_loss": round(-gl, 4),
        "net_pnl": round(ending - starting, 4),
        "max_drawdown": round(max_dd, 4),
        "max_drawdown_pct": round(max_dd_pct, 6),
        "by_symbol": _group(trades, "symbol"),
        "by_kind": _group(trades, "kind"),
        "by_exit": _group(trades, "exit_reason"),
    }


def _group(trades: list[Trade], key: str) -> dict:
    out: dict[str, dict] = {}
    for t in trades:
        k = str(getattr(t, key))
        g = out.setdefault(k, {"trades": 0, "net": 0.0, "wins": 0})
        g["trades"] += 1
        g["net"] += t.net_pnl
        if t.net_pnl > 0:
            g["wins"] += 1
    for g in out.values():
        g["net"] = round(g["net"], 4)
    return out


def run_backtest(
    klines_1h: dict[str, list],
    klines_4h: dict[str, list] | None = None,
    funding: dict[str, list] | None = None,
    config: BacktestConfig | None = None,
) -> BacktestResult:
    cfg = config or BacktestConfig()
    specs = default_specs_for(cfg.symbols, cfg.symbol_specs)
    cfg.symbol_specs = specs
    with overlay_rules(specs):
        return _run_backtest_inner(klines_1h, klines_4h, funding, cfg)


def _run_backtest_inner(
    klines_1h: dict[str, list],
    klines_4h: dict[str, list] | None,
    funding: dict[str, list] | None,
    cfg: BacktestConfig,
) -> BacktestResult:
    sim = Simulator(cfg)
    if cfg.use_funding:
        sim.set_funding(funding or {})

    k4 = klines_4h or {}
    # Union of 1H open times across symbols, sorted.
    times: dict[int, dict[str, dict]] = {}
    for sym in cfg.symbols:
        for row in klines_1h.get(sym) or []:
            b = _bar_dict(row)
            times.setdefault(b["t"], {})[sym] = b
    opens = sorted(times)

    # Pre-sort raw rows by closeTime and advance pointers in O(N), keeping the same
    # trailing window as live planner.py (80 x 1H, 40 x 4H) so long runs stay fast.
    def _close_t(r):
        return int(r[6]) if len(r) > 6 else int(r[0])

    raw1 = {s: sorted(klines_1h.get(s) or [], key=_close_t) for s in cfg.symbols}
    raw4 = {s: sorted(k4.get(s) or [], key=_close_t) for s in cfg.symbols}
    ct1 = {s: [_close_t(r) for r in raw1[s]] for s in cfg.symbols}
    ct4 = {s: [_close_t(r) for r in raw4[s]] for s in cfg.symbols}
    ptr1 = {s: 0 for s in cfg.symbols}
    ptr4 = {s: 0 for s in cfg.symbols}

    for open_ms in opens:
        bars = times[open_ms]
        # Use any symbol's close as the asof (same 1H grid).
        sample = next(iter(bars.values()))
        close_ms = sample["close_t"]
        trade_ok = cfg.trade_from_ms is None or open_ms >= cfg.trade_from_ms
        marks = {s: bars[s]["c"] for s in bars}
        for sym in cfg.symbols:
            if sym not in bars:
                continue
            bar = bars[sym]
            bc = bar["close_t"]
            p1, c1_list = ptr1[sym], ct1[sym]
            n1 = len(c1_list)
            while p1 < n1 and c1_list[p1] <= bc:
                p1 += 1
            ptr1[sym] = p1
            p4, c4_list = ptr4[sym], ct4[sym]
            n4 = len(c4_list)
            while p4 < n4 and c4_list[p4] <= bc:
                p4 += 1
            ptr4[sym] = p4
            k1_closed = raw1[sym][max(0, p1 - 80) : p1]
            k4_closed = raw4[sym][max(0, p4 - 40) : p4]
            sim.step_bar(sym, bar, k1_closed, k4_closed, trade_ok)
            marks[sym] = bar["c"]
        if trade_ok:
            eq = sim.equity(marks)
            sim.equity_curve.append(
                {
                    "time": _ms_to_iso(close_ms),
                    "ms": close_ms,
                    "wallet": round(sim.wallet, 6),
                    "equity": round(eq, 6),
                    "positions": {
                        s: {
                            "side": p.side,
                            "entry": p.entry,
                            "qty": p.qty,
                            "sl": p.sl,
                            "u": round(_unrealized(p, marks[s]), 6) if s in marks else None,
                            "stage": (p.trail or {}).get("stage"),
                        }
                        for s, p in sim.positions.items()
                    },
                }
            )

    last_marks = {}
    if opens:
        last = times[opens[-1]]
        last_marks = {s: last[s]["c"] for s in last}
    ending_eq = sim.equity(last_marks)
    trades = sim.trades
    return BacktestResult(
        config={
            "symbols": list(cfg.symbols),
            "starting_equity": cfg.starting_equity,
            "taker_fee": cfg.taker_fee,
            "use_funding": cfg.use_funding,
            "path": cfg.path,
            "expire_mode": cfg.expire_mode,
            "dynamic_slot": cfg.dynamic_slot,
            "trade_from_ms": cfg.trade_from_ms,
            "rules": R.VERSION,
            "symbol_specs": {
                s: {
                    "tick": sp.tick,
                    "step": sp.step,
                    "min_qty": sp.min_qty,
                    "min_notional": sp.min_notional,
                    "compress_width": sp.compress_width,
                    "status": sp.status,
                    "contract_type": sp.contract_type,
                    "underlying_type": sp.underlying_type,
                    "quote": sp.quote,
                    "source": sp.source,
                }
                for s, sp in (cfg.symbol_specs or {}).items()
            },
        },
        starting_equity=cfg.starting_equity,
        ending_wallet=round(sim.wallet, 6),
        ending_equity=round(ending_eq, 6),
        net_pnl=round(ending_eq - cfg.starting_equity, 6),
        fees=round(sim.fees_paid, 6),
        funding=round(sim.funding_paid, 6),
        trades=[asdict(t) for t in trades],
        equity_curve=sim.equity_curve,
        events=sim.events,
        open_positions=[asdict(p) for p in sim.positions.values()],
        pending_entries=[asdict(p) for sides in sim.pending.values() for p in sides.values()],
        invalidated=sim.invalidated,
        assumptions=_assumptions(cfg),
        stats=_stats(trades, cfg.starting_equity, ending_eq, sim.equity_curve),
    )

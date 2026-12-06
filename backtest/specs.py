"""Shared symbol specs, rule overlays, and CLI time/symbol helpers for E0 + B4 backtests."""
from __future__ import annotations

import argparse
import datetime as dt
import sys
from contextlib import contextmanager
from dataclasses import dataclass

from bot import rules as R
from backtest import data as D

# Match rules.FEE_ROUND_TRIP_PCT (0.08% bilateral ~= 0.04% taker each side).
DEFAULT_TAKER_FEE = 0.0004
DEFAULT_PATH = "favorable-first"  # also: "adverse-first"
MAINT_FRAC = 0.004  # rough isolated maintenance; liquidation is approximate
DEFAULT_SYMBOLS = tuple(R.SYMBOLS)  # BTCUSDC, ETHUSDC

DEFAULT_COMPRESS_WIDTH_BY_BASE = {
    "BTC": 0.0090,
    "ETH": 0.0130,
}


@dataclass
class SymbolSpec:
    """Exchange filters + optional compression width for one backtest symbol."""

    symbol: str
    tick: float
    step: float
    min_qty: float
    min_notional: float
    compress_width: float | None  # None = do not run E0 compression entries
    status: str | None = None
    contract_type: str | None = None
    underlying_type: str | None = None
    quote: str | None = None
    source: str = "manual"


def infer_default_compress_width(sym: str) -> float | None:
    s = sym.upper()
    if s in R.COMPRESS_MAX_WIDTH:
        return float(R.COMPRESS_MAX_WIDTH[s])
    for prefix, width in DEFAULT_COMPRESS_WIDTH_BY_BASE.items():
        if s.startswith(prefix):
            return width
    return None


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
        quote="USDC" if sym.endswith("USDC") else ("USDT" if sym.endswith("USDT") else None),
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


def default_specs_for(
    symbols: tuple[str, ...],
    extra: dict[str, SymbolSpec] | None = None,
) -> dict[str, SymbolSpec]:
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
    """Temporarily extend rules.py lookup tables so detect_*/size_order work for any symbol."""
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
        R.TICK.clear()
        R.TICK.update(orig_tick)
        R.QTY_STEP.clear()
        R.QTY_STEP.update(orig_step)
        R.MIN_QTY.clear()
        R.MIN_QTY.update(orig_minq)
        R.MIN_NOTIONAL.clear()
        R.MIN_NOTIONAL.update(orig_notional)
        R.COMPRESS_MAX_WIDTH.clear()
        R.COMPRESS_MAX_WIDTH.update(orig_width)
        R.SYMBOLS = orig_symbols


def split_symbols(*parts) -> tuple[str, ...]:
    """Split and de-dupe symbol tokens from comma-separated strings or lists."""
    out: list[str] = []
    for part in parts:
        if part is None:
            continue
        if isinstance(part, (list, tuple)):
            out.extend(split_symbols(*part))
            continue
        for tok in str(part).split(","):
            s = tok.strip().upper()
            if s and s not in out:
                out.append(s)
    return tuple(out)


def resolve_symbols(t_symbols, symbols_opt) -> tuple[str, ...]:
    """If -t/--symbol or --symbols is provided, use that list; otherwise default symbols."""
    got = split_symbols(symbols_opt, t_symbols)
    return got or DEFAULT_SYMBOLS


def parse_when(text: str, end_of_day: bool = False) -> dt.datetime:
    """Parse YYYY-MM-DD or ISO. Naive values are Asia/Shanghai."""
    raw = text.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        t = dt.datetime.fromisoformat(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"bad time: {text}")
    if t.tzinfo is None:
        t = t.replace(tzinfo=R.SHANGHAI)
        if end_of_day and len(text.strip()) <= 10:
            t = t + dt.timedelta(hours=23, minutes=59, seconds=59)
    return t.astimezone(dt.timezone.utc)


def to_ms(t: dt.datetime) -> int:
    return int(t.timestamp() * 1000)


def progress_logger(quiet: bool):
    def fn(msg: str):
        if not quiet:
            print(msg, file=sys.stderr, flush=True)

    return fn


def load_specs(symbols, compress_width_pct, cache_dir, cache_only, quiet) -> dict[str, SymbolSpec]:
    """Build per-symbol filters. BTC/ETH use 0.90%/1.30% E0 widths; others use --compress-width."""
    prog = progress_logger(quiet)
    specs: dict[str, SymbolSpec] = {}
    extra_width = None
    if compress_width_pct is not None:
        if compress_width_pct <= 0:
            raise SystemExit("--compress-width must be a positive percent, e.g. 0.90")
        extra_width = float(compress_width_pct) / 100.0
    for sym in symbols:
        if sym in R.COMPRESS_MAX_WIDTH:
            specs[sym] = spec_from_rules(sym)
            if extra_width is not None and abs(extra_width - (specs[sym].compress_width or 0.0)) > 1e-15:
                if not quiet:
                    print(
                        f"note: --compress-width {compress_width_pct} is ignored for {sym}; "
                        f"live cap {specs[sym].compress_width*100:.2f}% from rules.py is kept.",
                        file=sys.stderr,
                    )
            continue
        try:
            filt = D.fetch_symbol_filters(sym, cache_dir, cache_only=cache_only, progress=prog)
        except Exception as ex:
            raise SystemExit(f"cannot load filters for {sym}: {ex}")
        if filt.get("status") and str(filt["status"]).upper() != "TRADING":
            raise SystemExit(f"{sym} status is {filt.get('status')}, not TRADING")
        inferred = infer_default_compress_width(sym)
        width = inferred if inferred is not None else extra_width
        specs[sym] = spec_from_filters(filt, width)
        if width is None and not quiet:
            print(
                f"note: {sym} has no default E0 width; Entry A (compression) is skipped. "
                f"Pass --compress-width 1.30 (percent) to enable it. Filters from {specs[sym].source}.",
                file=sys.stderr,
            )
    return specs

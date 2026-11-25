#!/usr/bin/env python3
"""Backtest RULES_v2026-11-21.2 on official fapi.binance.com historical klines.

Examples:
  python3 backtest.py --start 2026-10-01 --end 2026-11-25
  python3 backtest.py --symbols BTCUSDC,ETHUSDC --start 2026-01-01 --end 2026-11-25 \\
      --taker-fee 0.0004 --funding --path favorable-first
  python3 backtest.py --cache-only --start 2026-10-01 --end 2026-11-25

Does not place orders, does not start daemon.py / supervise.sh, and does not
need API keys. Cache is written under ./backtest_data/ by default.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys

from bot import rules as R
from backtest import data as D
from backtest import sim as S

# Closed 1H bars needed before the first trade date so detect_* has a window.
WARMUP_1H = 48
WARMUP_4H = 20
DEFAULT_SYMBOLS = tuple(R.SYMBOLS)  # BTCUSDC, ETHUSDC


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
    """If -t/--symbol or --symbols is provided, use that list; otherwise BTCUSDC+ETHUSDC."""
    got = split_symbols(symbols_opt, t_symbols)
    return got or DEFAULT_SYMBOLS


def _parse_when(text: str, end_of_day: bool = False) -> dt.datetime:
    """Parse YYYY-MM-DD or ISO. Naive values are Asia/Shanghai, matching the live rules."""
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


def _ms(t: dt.datetime) -> int:
    return int(t.timestamp() * 1000)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Backtest RULES_v2026-11-21.2 (local, no live orders)")
    p.add_argument(
        "-t", "--symbol",
        dest="t_symbols",
        action="append",
        default=None,
        metavar="SYMBOL",
        help="Symbol to backtest; repeatable or comma-separated, e.g. -t NVDAUSDT. Default if omitted: BTCUSDC,ETHUSDC.",
    )
    p.add_argument(
        "--symbols",
        default=None,
        help="Comma-separated list (same role as -t). Default if neither -t nor --symbols is set: BTCUSDC,ETHUSDC.",
    )
    p.add_argument(
        "--compress-width",
        type=float,
        default=None,
        metavar="PCT",
        help="Max compression box width in percent for symbols other than BTCUSDC/ETHUSDC (e.g. 0.90 means 0.90%%). "
             "If omitted, those symbols skip Entry A and only run pullback_fail. Does not override the live 0.90%%/1.30%% caps on BTC/ETH.",
    )
    p.add_argument("--start", required=True, help="First trade date (YYYY-MM-DD, Asia/Shanghai if no tz). Earlier bars are warmup.")
    p.add_argument("--end", required=True, help="Last trade date (YYYY-MM-DD inclusive if date-only, Asia/Shanghai if no tz).")
    p.add_argument("--starting-equity", type=float, default=R.BASE_PRINCIPAL, help=f"Default {R.BASE_PRINCIPAL:.0f} USDC.")
    p.add_argument("--taker-fee", type=float, default=S.DEFAULT_TAKER_FEE,
                   help="Per-fill taker rate. Default 0.0004 (0.04%%) so a round trip matches rules.FEE_ROUND_TRIP_PCT=0.0008.")
    p.add_argument("--funding", action="store_true", help="Apply official fapi fundingRate at 00:00/08:00/16:00 UTC.")
    p.add_argument("--path", choices=("favorable-first", "adverse-first"), default=S.DEFAULT_PATH,
                   help="Intra-bar SL/TP/trail order. See BACKTEST.md.")
    p.add_argument("--expire-mode", choices=(S.EXPIRE_REFRESH, S.EXPIRE_FROM_ARM), default=S.EXPIRE_REFRESH,
                   help="refresh = live planner (expires rewritten while the plan is re-emitted). from-arm = expire from first hang.")
    p.add_argument("--fixed-slot", action="store_true",
                   help="Use fixed 1000 USDC slot margin instead of dynamic 1/5 of current wallet balance.")
    p.add_argument("--cache-dir", default=None, help="Default: <this directory>/backtest_data/")
    p.add_argument("--cache-only", action="store_true", help="Do not hit the network; fail if the cache cannot cover the range.")
    p.add_argument("--out", default=None, help="Directory for summary/trades/equity JSON. Default: <cache-dir>/runs/<utc stamp>/")
    p.add_argument("--quiet", action="store_true")
    return p


def _progress(quiet: bool):
    def fn(msg: str):
        if not quiet:
            print(msg, file=sys.stderr, flush=True)
    return fn


def load_market(symbols, start_ms, end_ms, cache_dir, cache_only, want_funding, quiet) -> tuple[dict, dict, dict]:
    """Return (klines_1h, klines_4h, funding) including warmup bars before start_ms."""
    lookback_1h = start_ms - WARMUP_1H * 3_600_000
    lookback_4h = start_ms - WARMUP_4H * 14_400_000
    prog = _progress(quiet)
    k1, k4, fr = {}, {}, {}
    for sym in symbols:
        if cache_only:
            a = D.load_cached_klines(cache_dir, sym, "1h", lookback_1h, end_ms)
            b = D.load_cached_klines(cache_dir, sym, "4h", lookback_4h, end_ms)
            if not a:
                raise SystemExit(f"cache-only: no 1h klines for {sym} in {cache_dir}. Run once without --cache-only.")
            k1[sym], k4[sym] = a, b
            if want_funding:
                fr[sym] = D.load_cached_funding(cache_dir, sym, start_ms, end_ms + 3_600_000)
        else:
            k1[sym] = D.fetch_klines(sym, "1h", lookback_1h, end_ms, cache_dir, progress=prog)
            k4[sym] = D.fetch_klines(sym, "4h", lookback_4h, end_ms, cache_dir, progress=prog)
            if want_funding:
                fr[sym] = D.fetch_funding(sym, start_ms, end_ms + 3_600_000, cache_dir, progress=prog)
            if not k1[sym]:
                raise SystemExit(f"no 1h klines returned for {sym} in the requested range")
    return k1, k4, fr


def write_outputs(out_dir: str, result: S.BacktestResult) -> list[str]:
    os.makedirs(out_dir, exist_ok=True)
    paths = []
    payload = {
        "config": result.config,
        "starting_equity": result.starting_equity,
        "ending_wallet": result.ending_wallet,
        "ending_equity": result.ending_equity,
        "net_pnl": result.net_pnl,
        "fees": result.fees,
        "funding": result.funding,
        "stats": result.stats,
        "assumptions": result.assumptions,
        "open_positions": result.open_positions,
        "pending_entries": result.pending_entries,
        "invalidated": result.invalidated,
    }
    for name, data in (
        ("summary.json", payload),
        ("trades.json", result.trades),
        ("equity.json", result.equity_curve),
        ("events.json", result.events),
    ):
        path = os.path.join(out_dir, name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        paths.append(path)
    return paths


def print_summary(result: S.BacktestResult, out_dir: str | None, paths: list[str]):
    st = result.stats
    print(f"rules:              {result.config['rules']}")
    print(f"symbols:            {', '.join(result.config['symbols'])}")
    specs = result.config.get("symbol_specs") or {}
    if specs:
        bits = []
        for s, sp in specs.items():
            w = sp.get("compress_width")
            wtxt = f"width={w*100:.2f}%" if w is not None else "width=off"
            bits.append(f"{s} tick={sp.get('tick')} {wtxt}")
        print(f"filters:            {'; '.join(bits)}")
    print(f"path / expire:      {result.config['path']} / {result.config['expire_mode']}")
    print(f"taker fee / funding:{result.config['taker_fee']} / {result.config['use_funding']}")
    print(f"starting equity:    {result.starting_equity:.2f} USDC")
    print(f"ending wallet:      {result.ending_wallet:.2f} USDC")
    print(f"ending equity:      {result.ending_equity:.2f} USDC")
    print(f"net pnl:            {result.net_pnl:+.2f} USDC")
    print(f"fees / funding:     {result.fees:.4f} / {result.funding:+.4f} USDC")
    print(f"trades (W/L):       {st['trades']} ({st['wins']}/{st['losses']})  win={st['win_rate']:.1%}")
    pf = "inf" if st.get("profit_factor_infinite") else (f"{st['profit_factor']:.3f}" if st.get("profit_factor") is not None else "n/a")
    print(f"profit factor:      {pf}")
    print(f"max drawdown:       {st['max_drawdown']:.2f} ({st['max_drawdown_pct']:.2%})")
    if st.get("by_symbol"):
        print("by symbol:")
        for k, g in st["by_symbol"].items():
            print(f"  {k}: n={g['trades']} net={g['net']:+.2f} wins={g['wins']}")
    if st.get("by_kind"):
        print("by kind:")
        for k, g in st["by_kind"].items():
            print(f"  {k}: n={g['trades']} net={g['net']:+.2f}")
    if st.get("by_exit"):
        print("by exit:")
        for k, g in st["by_exit"].items():
            print(f"  {k}: n={g['trades']} net={g['net']:+.2f}")
    if result.open_positions:
        print(f"open at end:        {len(result.open_positions)} position(s)")
    if paths:
        print("wrote:")
        for p in paths:
            print(f"  {p}")


def load_specs(symbols, compress_width_pct, cache_dir, cache_only, quiet) -> dict:
    """Build per-symbol filters. BTC/ETH keep rules.py widths; others need --compress-width for Entry A."""
    prog = _progress(quiet)
    specs = {}
    extra_width = None
    if compress_width_pct is not None:
        if compress_width_pct <= 0:
            raise SystemExit("--compress-width must be a positive percent, e.g. 0.90")
        extra_width = float(compress_width_pct) / 100.0
    for sym in symbols:
        if sym in R.COMPRESS_MAX_WIDTH:
            specs[sym] = S.spec_from_rules(sym)
            if extra_width is not None and abs(extra_width - specs[sym].compress_width) > 1e-15:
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
        specs[sym] = S.spec_from_filters(filt, extra_width)
        if extra_width is None and not quiet:
            print(
                f"note: {sym} is not in the live 21.2 scope; Entry A (compression) is skipped. "
                f"Pass --compress-width 0.90 (percent) to enable it. Filters from {specs[sym].source}.",
                file=sys.stderr,
            )
    return specs


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    symbols = resolve_symbols(args.t_symbols, args.symbols)
    if not symbols:
        print("no symbols", file=sys.stderr)
        return 2
    start = _parse_when(args.start, end_of_day=False)
    end = _parse_when(args.end, end_of_day=True)
    if end <= start:
        print("end must be after start", file=sys.stderr)
        return 2
    start_ms, end_ms = _ms(start), _ms(end)
    cache_dir = os.path.abspath(args.cache_dir or D.default_cache_dir())
    specs = load_specs(symbols, args.compress_width, cache_dir, args.cache_only, args.quiet)
    k1, k4, fr = load_market(symbols, start_ms, end_ms, cache_dir, args.cache_only, args.funding, args.quiet)
    cfg = S.BacktestConfig(
        symbols=symbols,
        starting_equity=float(args.starting_equity),
        taker_fee=float(args.taker_fee),
        use_funding=bool(args.funding),
        path=args.path,
        expire_mode=args.expire_mode,
        trade_from_ms=start_ms,
        symbol_specs=specs,
        dynamic_slot=not bool(args.fixed_slot),
    )
    result = S.run_backtest(k1, k4, funding=fr, config=cfg)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = os.path.abspath(args.out or os.path.join(cache_dir, "runs", stamp))
    paths = write_outputs(out_dir, result)
    print_summary(result, out_dir, paths)
    return 0


if __name__ == "__main__":
    sys.exit(main())

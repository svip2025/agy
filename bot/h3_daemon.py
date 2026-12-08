#!/usr/bin/env python3
"""Independent 1H H3_crowded_exhaustion daemon (Paper / Binance USDS-M Demo).

Architecture & Isolation Guarantees:
  - Runs completely independently of `twobook_daemon.py` (`E0 + B4`), using dedicated
    `runtime/h3[_<tag>]_*` state/heartbeat/equity/trade/ledger files so existing E0+B4
    daemons experience zero code/state coupling.
  - Shares `bot/engine.py` host-level rate-limit backoff lock (`backoff.<host>.json`),
    `bot/sizing.py` (`BookSizer` 1/5 compounding + drawdown brake + profit vault), and
    `bot/statefile.py` atomic dual-backup persistence.
  - Shares a cross-process locked hourly scan cache (`runtime/h3_hourly_scan.json`) so
    multiple parallel H3 instances (e.g. `paper1x` vs `paper3x`) evaluate the exact same
    hourly PIT Top-50 cross-section without duplicating public REST requests.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime as dt
import json
import math
import os
import re
import signal
import sys
import time
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

from bot import exchange as EX
from bot import h3_exhaustion as H3
from bot import notify
from bot import rules as R
from bot import sizing as SZ
from bot import statefile
from bot.paths import RUNTIME_DIR, ensure_parent

DEFAULT_POLL_SEC = 15
DEFAULT_EQUITY_SAMPLE_SEC = 300
DEFAULT_INIT_EQUITY = 50_000.0
DEFAULT_MAX_SLOTS = 5
DEFAULT_CANDIDATE_POOL = 75
H3_SCAN_GRACE_MS = 5_000            # wait 5s after HH:00:00 so closed 1H klines & OI settle
H3_ENTRY_MAX_DELAY_MS = 20 * 60_000 # skip placing 1-bar entries if daemon booted >20m past hour
DEFAULT_MAKER_FEE_EST = 0.0002
DEFAULT_TAKER_FEE_EST = 0.0005


class H3StateLockError(RuntimeError):
    """Another H3Daemon process already holds the state or exchange-account lock."""


def _now_iso() -> str:
    return dt.datetime.now(R.SHANGHAI).isoformat(timespec="seconds")


def _short_sym(sym: str) -> str:
    s = sym.upper()
    for suf in ("USDT", "USDC", "PERP"):
        if s.endswith(suf) and len(s) > len(suf):
            return s[: -len(suf)]
    return s[:8]


def _cid(prefix: str, sym: str, side: str, *parts: Any) -> str:
    s_tag = "L" if side == "long" else "S"
    tail = "_".join(str(p) for p in parts)
    raw = f"{prefix}_{_short_sym(sym)}_{s_tag}_{tail}"
    return raw[:36]


def _gross_pnl(side: str, entry: float, exit_px: float, qty: float) -> float:
    return (entry - exit_px) * qty if side == "short" else (exit_px - entry) * qty


def _sanitize_tag(raw: str | None) -> str:
    t = re.sub(r"[^A-Za-z0-9_-]+", "", str(raw or "").strip())
    return t[:24]


def instance_prefix(tag: str | None = None) -> str:
    clean = _sanitize_tag(tag)
    return f"h3_{clean}" if clean else "h3"


def _fresh_h3_book(init_equity: float, sizing_cfg: SZ.SizingConfig) -> dict[str, Any]:
    sizer = SZ.BookSizer(sizing_cfg, init_equity)
    return {
        "book": "H3",
        "starting_equity": float(init_equity),
        "wallet": float(init_equity),
        "realized_pnl": 0.0,
        "funding_pnl": 0.0,
        "fees_paid": 0.0,
        "trade_count": 0,
        "wins": 0,
        "order_seq": 0,
        "positions": {},  # sym -> position dict
        "pending": {},    # sym -> pending Post-Only entry dict
        "stats": {
            "maker_attempted": 0,
            "maker_filled": 0,
            "maker_expired": 0,
            "maker_rejected": 0,
            "maker_cancelled": 0,
            "tp_exits": 0,
            "sl_exits": 0,
            "time_exits": 0,
        },
        "last_1h_close_ms": 0,
        "sizing": sizer.state.to_dict(),
    }


def _fresh_h3_state(
    *,
    exchange_name: str,
    init_equity: float,
    sizing_preset: str,
    sizing_cfg: SZ.SizingConfig,
    max_leverage: int,
    max_slots: int,
    top_n: int,
    min_24h_vol: float,
    max_slot_loss_pct: float,
) -> dict[str, Any]:
    return {
        "version": H3.VERSION,
        "mode": "h3",
        "exchange": exchange_name,
        "sizing_preset": sizing_preset,
        "sizing_config": sizing_cfg.to_dict(),
        "max_leverage": int(max_leverage),
        "max_slots": int(max_slots),
        "top_n": int(top_n),
        "min_24h_vol": float(min_24h_vol),
        "max_slot_loss_pct": float(max_slot_loss_pct),
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "symbol_filters": {},
        "last_scan": None,
        "h3": _fresh_h3_book(init_equity, sizing_cfg),
    }


def _serialize_installed_filters(symbols: list[str]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for sym in symbols:
        if sym in R.TICK and sym in R.QTY_STEP:
            out[sym] = {
                "tick": float(R.TICK[sym]),
                "step": float(R.QTY_STEP[sym]),
                "min_qty": float(R.MIN_QTY.get(sym, R.QTY_STEP[sym])),
                "min_notional": float(R.MIN_NOTIONAL.get(sym, 5.0)),
            }
    return out


def _restore_symbol_filters(raw_map: dict[str, Any] | None) -> None:
    if not isinstance(raw_map, dict):
        return
    to_install: dict[str, EX.ExchangeFilter] = {}
    for sym, d in raw_map.items():
        if not isinstance(d, dict):
            continue
        try:
            to_install[sym] = EX.ExchangeFilter(
                symbol=sym,
                tick=float(d["tick"]),
                step=float(d["step"]),
                min_qty=float(d.get("min_qty") or d["step"]),
                min_notional=float(d.get("min_notional") or 5.0),
                settle_coin="USDT",
            )
        except (KeyError, TypeError, ValueError):
            continue
    if to_install:
        EX.install_symbol_filters(to_install)


def fetch_live_h3_cross_section(
    adapter: Any,
    *,
    pool_size: int = DEFAULT_CANDIDATE_POOL,
    top_n: int = H3.DEFAULT_TOP_N,
    min_24h_vol: float = H3.DEFAULT_MIN_24H_VOL,
    max_per_bar: int = H3.DEFAULT_MAX_PER_BAR,
    workers: int = 6,
) -> dict[str, Any]:
    """Fetch public 1H klines, 30d funding rates & 1H OI history across liquid USDT perps."""
    candidates = adapter.discover_liquid_usdt_perps(
        pool_size=pool_size,
        min_24h_vol=min_24h_vol,
        min_age_days=90,
    )
    if not candidates:
        return {
            "fetched_at": _now_iso(),
            "fetched_ms": int(time.time() * 1000),
            "symbol_filters": {},
            **H3.evaluate_h3_cross_section({}, top_n=top_n, min_24h_vol=min_24h_vol, max_per_bar=max_per_bar),
        }

    def _fetch_one(sym: str) -> tuple[str, dict[str, Any] | None]:
        if adapter.backoff_remaining() > 0:
            return sym, None
        bars = adapter.get_klines_rich(sym, "1h", limit=180)
        if len(bars) < 30:
            return sym, None
        funding = adapter.get_funding_rates(sym, limit=200)
        try:
            oi = adapter.get_open_interest_hist(sym, period="1h", limit=12)
        except Exception:
            oi = []
        return sym, {"bars": bars, "funding": funding, "oi": oi}

    snapshots: dict[str, dict[str, Any]] = {}
    max_w = max(1, min(int(workers), 10))
    with ThreadPoolExecutor(max_workers=max_w) as pool:
        futs = {pool.submit(_fetch_one, sym): sym for sym in candidates}
        for fut in as_completed(futs):
            try:
                sym, payload = fut.result()
                if payload is not None:
                    snapshots[sym] = payload
            except Exception:
                continue

    result = H3.evaluate_h3_cross_section(
        snapshots,
        top_n=top_n,
        min_24h_vol=min_24h_vol,
        max_per_bar=max_per_bar,
    )
    latest_bars: dict[str, dict[str, Any]] = {}
    for sym, snap in snapshots.items():
        if snap["bars"]:
            latest_bars[sym] = snap["bars"][-1]

    return {
        "fetched_at": _now_iso(),
        "fetched_ms": int(time.time() * 1000),
        "candidate_count": len(candidates),
        "symbol_filters": _serialize_installed_filters(candidates),
        "latest_bars": latest_bars,
        **result,
    }


class H3Daemon:
    def __init__(
        self,
        adapter: Any,
        *,
        tag: str | None = None,
        sizing_preset: str = "aggressive",
        sizing_cfg: SZ.SizingConfig | None = None,
        fixed_slot_usdc: float | None = None,
        init_equity: float = DEFAULT_INIT_EQUITY,
        max_leverage: int = 1,
        max_slots: int = DEFAULT_MAX_SLOTS,
        top_n: int = H3.DEFAULT_TOP_N,
        pool_size: int = DEFAULT_CANDIDATE_POOL,
        min_24h_vol: float = H3.DEFAULT_MIN_24H_VOL,
        max_per_bar: int = H3.DEFAULT_MAX_PER_BAR,
        max_slot_loss_pct: float = H3.DEFAULT_MAX_SLOT_LOSS_PCT,
        runtime_dir: str = RUNTIME_DIR,
        state_path: str | None = None,
        heartbeat_path: str | None = None,
        trades_path: str | None = None,
        equity_path: str | None = None,
        log_path: str | None = None,
        scan_cache_path: str | None = None,
        dry_run: bool = False,
        poll_sec: int = DEFAULT_POLL_SEC,
        equity_sample_sec: int = DEFAULT_EQUITY_SAMPLE_SEC,
        scan_fetcher: Any = None,
    ) -> None:
        self.adapter = adapter
        self.tag = _sanitize_tag(tag)
        self.prefix = instance_prefix(self.tag)
        self.runtime_dir = runtime_dir
        self.sizing_preset = sizing_preset
        if sizing_cfg is not None:
            self.sizing_cfg = sizing_cfg
        else:
            slot_frac = 1.0 / max(1, int(max_slots))
            self.sizing_cfg = SZ.preset_config(
                sizing_preset,
                fixed_slot_usdc=fixed_slot_usdc,
                slot_frac=slot_frac if sizing_preset != "fixed" else None,
                max_slot_usdc=max(50_000.0, float(init_equity) * 2.0),
            )
        self.init_equity = float(init_equity)
        self.max_leverage = max(1, int(max_leverage))
        self.max_slots = max(1, int(max_slots))
        self.top_n = max(5, int(top_n))
        self.pool_size = max(self.top_n, int(pool_size))
        self.min_24h_vol = float(min_24h_vol)
        self.max_per_bar = max(1, int(max_per_bar))
        self.max_slot_loss_pct = float(max_slot_loss_pct)

        self.state_path = state_path or os.path.join(runtime_dir, f"{self.prefix}_state.json")
        self.heartbeat_path = heartbeat_path or os.path.join(runtime_dir, f"{self.prefix}_heartbeat.json")
        self.trades_path = trades_path or os.path.join(runtime_dir, f"{self.prefix}_trades.jsonl")
        self.equity_path = equity_path or os.path.join(runtime_dir, f"{self.prefix}_equity.jsonl")
        self.log_path = log_path or os.path.join(runtime_dir, f"{self.prefix}.log")
        self.scan_cache_path = scan_cache_path or os.path.join(runtime_dir, "h3_hourly_scan.json")

        self.dry_run = bool(dry_run)
        self.poll_sec = max(5, int(poll_sec))
        self.equity_sample_sec = max(10, int(equity_sample_sec))
        self.scan_fetcher = scan_fetcher or fetch_live_h3_cross_section

        self._lock_fh: Any = None
        self._acct_lock_fh: Any = None
        self._start_ts = time.time()
        self._ticks = 0
        self._last_error = ""
        self._last_equity_sample_ts = 0.0
        self._equity_dirty = False
        self._stop = False
        self.state: dict[str, Any] = {}

    def log(self, msg: str) -> None:
        line = f"{_now_iso()} [{self.prefix}] {msg}"
        print(line, flush=True)
        try:
            ensure_parent(self.log_path)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def _acquire_locks(self) -> None:
        if fcntl is None:
            return
        lock_path = self.state_path + ".lock"
        ensure_parent(lock_path)
        fh = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as ex:
            fh.close()
            raise H3StateLockError(f"State lock already held: {lock_path}") from ex
        self._lock_fh = fh

        acct_id = ""
        if not self.dry_run and hasattr(self.adapter, "account_identity"):
            acct_id = str(self.adapter.account_identity() or "")
        if acct_id:
            acct_lock = os.path.join(self.runtime_dir, f"account_{acct_id}.lock")
            ensure_parent(acct_lock)
            afh = open(acct_lock, "a+", encoding="utf-8")
            try:
                fcntl.flock(afh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as ex:
                afh.close()
                raise H3StateLockError(f"Exchange account lock already held: {acct_lock}") from ex
            self._acct_lock_fh = afh

    def _release_locks(self) -> None:
        for attr in ("_acct_lock_fh", "_lock_fh"):
            fh = getattr(self, attr, None)
            if fh is not None:
                try:
                    if fcntl is not None:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    fh.close()
                except OSError:
                    pass
                setattr(self, attr, None)

    def load_or_init_state(self) -> None:
        if os.path.exists(self.state_path) or os.path.exists(statefile.bak_path(self.state_path)):
            st = statefile.load_state(self.state_path)
            if isinstance(st, dict) and isinstance(st.get("h3"), dict):
                self.state = st
                _restore_symbol_filters(self.state.get("symbol_filters"))
                self.log(
                    f"RESTORED state: wallet={st['h3'].get('wallet'):.2f} "
                    f"open_pos={len(st['h3'].get('positions') or {})} "
                    f"pending={len(st['h3'].get('pending') or {})} max_lev={self.max_leverage}x"
                )
                return
        self.state = _fresh_h3_state(
            exchange_name=getattr(self.adapter, "exchange_name", "binance"),
            init_equity=self.init_equity,
            sizing_preset=self.sizing_preset,
            sizing_cfg=self.sizing_cfg,
            max_leverage=self.max_leverage,
            max_slots=self.max_slots,
            top_n=self.top_n,
            min_24h_vol=self.min_24h_vol,
            max_slot_loss_pct=self.max_slot_loss_pct,
        )
        statefile.save_state(self.state_path, self.state)
        self._equity_dirty = True
        self.log(
            f"INITIALIZED fresh H3 state: init_equity={self.init_equity:.2f} "
            f"preset={self.sizing_preset} max_lev={self.max_leverage}x slots={self.max_slots}"
        )

    def _save_state(self) -> None:
        self.state["updated_at"] = _now_iso()
        statefile.save_state(self.state_path, self.state)

    def _sizer(self) -> SZ.BookSizer:
        book = self.state["h3"]
        st = SZ.SizingState.from_dict(book.get("sizing") or {}, float(book.get("starting_equity") or self.init_equity))
        return SZ.BookSizer(self.sizing_cfg, float(book.get("starting_equity") or self.init_equity), state=st)

    def _next_seq(self) -> int:
        book = self.state["h3"]
        book["order_seq"] = int(book.get("order_seq") or 0) + 1
        return int(book["order_seq"])

    def _append_trade(self, rec: dict[str, Any]) -> None:
        ensure_parent(self.trades_path)
        with open(self.trades_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _sample_equity_if_due(self, marks: dict[str, float], *, force: bool = False) -> None:
        now_s = time.time()
        if not force and not self._equity_dirty and (now_s - self._last_equity_sample_ts) < self.equity_sample_sec:
            return
        book = self.state["h3"]
        wallet = float(book.get("wallet") or 0.0)
        unrl = 0.0
        for sym, pos in (book.get("positions") or {}).items():
            m = marks.get(sym) or pos.get("last_mark") or pos.get("entry")
            if m and float(m) > 0:
                unrl += _gross_pnl(pos["side"], float(pos["entry"]), float(m), float(pos["qty"]))
        equity = wallet + unrl
        vault = float((book.get("sizing") or {}).get("vault_reserved") or 0.0)
        row = {
            "ms": int(now_s * 1000),
            "t": _now_iso(),
            "wallet": round(wallet, 4),
            "equity": round(equity, 4),
            "vault": round(vault, 4),
            "total_eq": round(equity + vault, 4),
            "open_pos": len(book.get("positions") or {}),
            "pending": len(book.get("pending") or {}),
        }
        try:
            ensure_parent(self.equity_path)
            with open(self.equity_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            self._last_equity_sample_ts = now_s
            self._equity_dirty = False
        except OSError:
            pass

    def _write_heartbeat(self, marks: dict[str, float]) -> None:
        book = self.state.get("h3") or {}
        wallet = float(book.get("wallet") or 0.0)
        unrl = 0.0
        for sym, pos in (book.get("positions") or {}).items():
            m = marks.get(sym) or pos.get("last_mark") or pos.get("entry")
            if m and float(m) > 0:
                unrl += _gross_pnl(pos["side"], float(pos["entry"]), float(m), float(pos["qty"]))
        equity = wallet + unrl
        vault = float((book.get("sizing") or {}).get("vault_reserved") or 0.0)
        active_syms = sorted(set(book.get("positions") or {}) | set(book.get("pending") or {}))
        payload = {
            "time": _now_iso(),
            "mode": "h3",
            "instance": self.prefix,
            "tag": self.tag or "default",
            "uptime_sec": round(time.time() - self._start_ts, 1),
            "ticks": self._ticks,
            "exchange": getattr(self.adapter, "exchange_name", "binance"),
            "dry_run": self.dry_run,
            "max_leverage": self.max_leverage,
            "max_slots": self.max_slots,
            "top_n": self.top_n,
            "sizing_preset": self.sizing_preset,
            "symbols": active_syms,
            "marks": marks,
            "last_error": self._last_error,
            "h3": {
                "wallet": round(wallet, 4),
                "equity": round(equity, 4),
                "vault_reserved": round(vault, 4),
                "total_with_vault": round(equity + vault, 4),
                "open_positions": len(book.get("positions") or {}),
                "pending_orders": len(book.get("pending") or {}),
                "stats": book.get("stats") or {},
            },
        }
        try:
            statefile.save_state(self.heartbeat_path, payload)
        except OSError:
            pass

    def _get_or_run_hourly_scan(self, expected_close_ms: int) -> dict[str, Any]:
        """Load shared hourly scan if fresh for `expected_close_ms`, else compute & cache under flock."""
        lock_file = self.scan_cache_path + ".lock"
        ensure_parent(lock_file)
        fh = open(lock_file, "a+", encoding="utf-8")
        try:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            if os.path.isfile(self.scan_cache_path):
                try:
                    with open(self.scan_cache_path, encoding="utf-8") as f:
                        cached = json.load(f)
                    if isinstance(cached, dict) and int(cached.get("bar_close_ms") or 0) == int(expected_close_ms):
                        _restore_symbol_filters(cached.get("symbol_filters"))
                        return cached
                except Exception:
                    pass

            scan = self.scan_fetcher(
                self.adapter,
                pool_size=self.pool_size,
                top_n=self.top_n,
                min_24h_vol=self.min_24h_vol,
                max_per_bar=self.max_per_bar,
            )
            if isinstance(scan, dict) and int(scan.get("bar_close_ms") or 0) > 0:
                try:
                    statefile.save_state(self.scan_cache_path, scan)
                except OSError:
                    pass
            return scan
        finally:
            try:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            fh.close()

    def _arm_position_protections(self, sym: str, pos: dict[str, Any]) -> None:
        if self.dry_run:
            return
        side = pos["side"]
        qty = float(pos["qty"])
        sl_cid = pos["sl_cid"]
        tp_cid = pos["tp_cid"]
        r_sl = self.adapter.place_reduce_stop(sym, side, qty, float(pos["sl"]), sl_cid)
        if r_sl.get("ok"):
            pos["sl_order_id"] = r_sl.get("order_id") or sl_cid
        else:
            self.log(f"WARN arm SL failed {sym} {side} sl={pos['sl']}: {r_sl.get('error')}")
        r_tp = self.adapter.place_reduce_tp_limit(
            sym,
            side,
            qty,
            float(pos["tp"]),
            tp_cid,
            half_spread_frac=min(0.0002, float(pos.get("half_spread_frac") or 0.0003) * 0.5),
        )
        if r_tp.get("ok"):
            pos["tp_order_id"] = r_tp.get("order_id") or tp_cid
        else:
            self.log(f"WARN arm TP failed {sym} {side} tp={pos['tp']}: {r_tp.get('error')}")

    def _reconcile_pending_entries(self, now_ms: int, marks: dict[str, float]) -> None:
        book = self.state["h3"]
        pending = book["pending"]
        stats = book["stats"]

        for sym, pend in list(pending.items()):
            if self.dry_run:
                if now_ms >= int(pend.get("expires_ms") or 0):
                    pending.pop(sym, None)
                    stats["maker_expired"] = int(stats.get("maker_expired") or 0) + 1
                continue

            info = self.adapter.get_order_by_cid(sym, pend["cid"])
            st = str(info.get("status") or "UNKNOWN").upper()

            if st == "FILLED":
                fill_px = float(info.get("avg_price") or pend["limit_px"])
                fill_qty = float(info.get("filled_qty") or pend["qty"])
                fee = (
                    float(info["fee"])
                    if info.get("fee") is not None
                    else round(fill_qty * fill_px * DEFAULT_MAKER_FEE_EST, 8)
                )
                sl_px, tp_px = H3.plan_h3_barriers(sym, pend["side"], fill_px, float(pend["atr_sig"]))
                seq = self._next_seq()
                sl_cid = _cid("H3SL", sym, pend["side"], seq)
                tp_cid = _cid("H3TP", sym, pend["side"], seq)
                bar_open_ms = int(pend.get("entry_bar_open_ms") or now_ms)
                max_bars = int(pend.get("max_holding_bars") or H3.DEFAULT_MAX_HOLDING_BARS)
                time_barrier_ms = bar_open_ms + max_bars * H3.HOUR_MS - 1

                book["wallet"] = float(book["wallet"]) - fee
                book["fees_paid"] = float(book.get("fees_paid") or 0.0) + fee
                stats["maker_filled"] = int(stats.get("maker_filled") or 0) + 1

                pos = {
                    "symbol": sym,
                    "book": "H3",
                    "tranche": f"H3_{pend['leverage']}X",
                    "tag": pend.get("tag") or "h3_exhaustion",
                    "pit_rank": pend.get("pit_rank"),
                    "side": pend["side"],
                    "qty": fill_qty,
                    "entry": fill_px,
                    "last_mark": marks.get(sym) or fill_px,
                    "leverage": int(pend["leverage"]),
                    "margin_usdt": round((fill_qty * fill_px) / max(1, int(pend["leverage"])), 4),
                    "sl": sl_px,
                    "initial_sl": sl_px,
                    "tp": tp_px,
                    "atr_sig": float(pend["atr_sig"]),
                    "half_spread_frac": float(pend.get("half_spread_frac") or 0.0003),
                    "trail_stage": "1.5ATR_SL/3ATR_TP",
                    "opened_ms": int(info.get("updated_ms") or now_ms),
                    "entry_bar_open_ms": bar_open_ms,
                    "time_barrier_ms": time_barrier_ms,
                    "entry_fee": round(fee, 6),
                    "funding_pnl": 0.0,
                    "last_funding_ts": int(info.get("updated_ms") or now_ms),
                    "last_funding_check_ms": now_ms,
                    "entry_cid": pend["cid"],
                    "sl_cid": sl_cid,
                    "tp_cid": tp_cid,
                    "sl_order_id": "",
                    "tp_order_id": "",
                }
                self._arm_position_protections(sym, pos)
                book["positions"][sym] = pos
                pending.pop(sym, None)
                self._equity_dirty = True
                self.log(
                    f"FILLED Post-Only {sym} {pos['side'].upper()} qty={fill_qty} @ {fill_px} "
                    f"(lev={pos['leverage']}x SL={sl_px} TP={tp_px} fee={fee:.4f})"
                )
                continue

            if st == "CANCELLED":
                pending.pop(sym, None)
                stats["maker_cancelled"] = int(stats.get("maker_cancelled") or 0) + 1
                self.log(f"CANCELLED pending Post-Only {sym} {pend['side'].upper()} cid={pend['cid']}")
                continue

            if now_ms >= int(pend.get("expires_ms") or 0):
                self.adapter.cancel_order(sym, client_order_id=pend["cid"])
                recheck = self.adapter.get_order_by_cid(sym, pend["cid"])
                if str(recheck.get("status") or "").upper() == "FILLED":
                    # Caught race where order filled right before 1H expiry cancel
                    continue
                pending.pop(sym, None)
                stats["maker_expired"] = int(stats.get("maker_expired") or 0) + 1
                self.log(f"EXPIRED 1H Post-Only {sym} {pend['side'].upper()} limit={pend['limit_px']} (unfilled)")

    def _settle_position_funding(self, sym: str, pos: dict[str, Any], now_ms: int, marks: dict[str, float]) -> None:
        # Check funding rates whenever crossing an hour boundary or every 30 minutes
        last_chk = int(pos.get("last_funding_check_ms") or 0)
        if (now_ms - last_chk) < 1800_000 and (now_ms // H3.HOUR_MS) == (last_chk // H3.HOUR_MS):
            return
        pos["last_funding_check_ms"] = now_ms
        if self.adapter.backoff_remaining() > 0:
            return
        try:
            events = self.adapter.get_funding_rates(sym, limit=4)
        except Exception:
            return
        last_ts = int(pos.get("last_funding_ts") or pos.get("opened_ms") or 0)
        side_sign = 1.0 if pos["side"] == "long" else -1.0
        ref_px = float(marks.get(sym) or pos.get("last_mark") or pos["entry"])
        book = self.state["h3"]
        for ev in events:
            ev_ts = int(ev["ts"])
            if ev_ts <= last_ts or ev_ts > now_ms:
                continue
            rate = float(ev["rate"])
            cash = -side_sign * float(pos["qty"]) * ref_px * rate
            book["wallet"] = float(book["wallet"]) + cash
            book["funding_pnl"] = float(book.get("funding_pnl") or 0.0) + cash
            pos["funding_pnl"] = float(pos.get("funding_pnl") or 0.0) + cash
            pos["last_funding_ts"] = ev_ts
            self._equity_dirty = True
            self.log(f"FUNDING {sym} {pos['side'].upper()} rate={rate*100:+.4f}% cash={cash:+.4f} USDT")

    def _record_closed_position(
        self,
        sym: str,
        pos: dict[str, Any],
        *,
        exit_px: float,
        exit_fee: float,
        reason: str,
        closed_ms: int,
    ) -> None:
        book = self.state["h3"]
        stats = book["stats"]
        qty = float(pos["qty"])
        entry_px = float(pos["entry"])
        gross = _gross_pnl(pos["side"], entry_px, exit_px, qty)
        entry_fee = float(pos.get("entry_fee") or 0.0)
        funding_pnl = float(pos.get("funding_pnl") or 0.0)

        # Entry fee and funding cashflows were already applied to wallet upon entry/settlement;
        # apply gross price PnL minus exit fee on close.
        book["wallet"] = float(book["wallet"]) + gross - exit_fee
        book["fees_paid"] = float(book.get("fees_paid") or 0.0) + exit_fee
        net_trade_pnl = gross - entry_fee - exit_fee + funding_pnl
        book["realized_pnl"] = float(book.get("realized_pnl") or 0.0) + net_trade_pnl
        book["trade_count"] = int(book.get("trade_count") or 0) + 1
        if net_trade_pnl > 0:
            book["wins"] = int(book.get("wins") or 0) + 1

        if reason == "TP":
            stats["tp_exits"] = int(stats.get("tp_exits") or 0) + 1
        elif reason == "SL":
            stats["sl_exits"] = int(stats.get("sl_exits") or 0) + 1
        else:
            stats["time_exits"] = int(stats.get("time_exits") or 0) + 1

        book["positions"].pop(sym, None)
        sizer = self._sizer()
        dec = sizer.update(float(book["wallet"]), float(book["wallet"]), has_open_positions=bool(book["positions"]))
        if dec.skimmed > 0:
            book["wallet"] = float(book["wallet"]) - dec.skimmed
            self.log(f"VAULT SKIM +{dec.skimmed:.2f} USDT -> total_vault={sizer.state.vault_reserved:.2f}")
        book["sizing"] = sizer.state.to_dict()
        self._equity_dirty = True

        init_sl = float(pos.get("initial_sl") or pos.get("sl") or entry_px)
        r_dist = abs(entry_px - init_sl)
        r_mult = ((exit_px - entry_px) if pos["side"] == "long" else (entry_px - exit_px)) / r_dist if r_dist > 0 else 0.0

        trade_rec = {
            "time": _now_iso(),
            "closed_ms": int(closed_ms),
            "opened_ms": int(pos.get("opened_ms") or 0),
            "book": "H3",
            "symbol": sym,
            "side": pos["side"],
            "tag": pos.get("tag"),
            "pit_rank": pos.get("pit_rank"),
            "leverage": pos.get("leverage"),
            "qty": qty,
            "entry": entry_px,
            "exit": round(exit_px, 8),
            "reason": reason,
            "r_multiple": round(r_mult, 3),
            "gross_pnl": round(gross, 4),
            "fees": round(entry_fee + exit_fee, 4),
            "funding_pnl": round(funding_pnl, 4),
            "net_pnl": round(net_trade_pnl, 4),
            "wallet_after": round(float(book["wallet"]), 4),
        }
        self._append_trade(trade_rec)
        self.log(
            f"CLOSED {sym} {pos['side'].upper()} [{reason}] entry={entry_px} exit={exit_px} "
            f"net={net_trade_pnl:+.2f} USDT (R={r_mult:+.2f}, funding={funding_pnl:+.2f}) wallet={book['wallet']:.2f}"
        )

    def _reconcile_open_positions(self, now_ms: int, marks: dict[str, float]) -> None:
        book = self.state["h3"]
        for sym, pos in list(book["positions"].items()):
            if sym in marks:
                pos["last_mark"] = marks[sym]
            self._settle_position_funding(sym, pos, now_ms, marks)
            if self.dry_run:
                continue

            sl_info = self.adapter.get_order_by_cid(sym, pos["sl_cid"])
            tp_info = self.adapter.get_order_by_cid(sym, pos["tp_cid"])

            if str(sl_info.get("status") or "").upper() == "FILLED":
                self.adapter.cancel_order(sym, client_order_id=pos["tp_cid"])
                exit_px = float(sl_info.get("avg_price") or pos["sl"])
                qty = float(pos["qty"])
                exit_fee = (
                    float(sl_info["fee"])
                    if sl_info.get("fee") is not None
                    else round(qty * exit_px * DEFAULT_TAKER_FEE_EST, 8)
                )
                self._record_closed_position(
                    sym,
                    pos,
                    exit_px=exit_px,
                    exit_fee=exit_fee,
                    reason="SL",
                    closed_ms=int(sl_info.get("updated_ms") or now_ms),
                )
                continue

            if str(tp_info.get("status") or "").upper() == "FILLED":
                self.adapter.cancel_order(sym, client_order_id=pos["sl_cid"])
                exit_px = float(tp_info.get("avg_price") or pos["tp"])
                qty = float(pos["qty"])
                exit_fee = (
                    float(tp_info["fee"])
                    if tp_info.get("fee") is not None
                    else round(qty * exit_px * DEFAULT_MAKER_FEE_EST, 8)
                )
                self._record_closed_position(
                    sym,
                    pos,
                    exit_px=exit_px,
                    exit_fee=exit_fee,
                    reason="TP",
                    closed_ms=int(tp_info.get("updated_ms") or now_ms),
                )
                continue

            if now_ms >= int(pos.get("time_barrier_ms") or 0):
                self.adapter.cancel_order(sym, client_order_id=pos["sl_cid"])
                self.adapter.cancel_order(sym, client_order_id=pos["tp_cid"])
                close_cid = _cid("H3TM", sym, pos["side"], self._next_seq())
                res = self.adapter.close_position_market(sym, pos["side"], float(pos["qty"]), close_cid)
                if res.get("ok"):
                    c_info = self.adapter.get_order_by_cid(sym, close_cid)
                    exit_px = float(c_info.get("avg_price") or marks.get(sym) or pos.get("last_mark") or pos["entry"])
                    qty = float(pos["qty"])
                    exit_fee = (
                        float(c_info["fee"])
                        if c_info.get("fee") is not None
                        else round(qty * exit_px * DEFAULT_TAKER_FEE_EST, 8)
                    )
                    self._record_closed_position(
                        sym,
                        pos,
                        exit_px=exit_px,
                        exit_fee=exit_fee,
                        reason="TIME_12H",
                        closed_ms=now_ms,
                    )
                else:
                    self.log(f"ERROR time-barrier close failed {sym}: {res.get('error')}")

    def _process_hourly_scan(self, now_ms: int, expected_close_ms: int, marks: dict[str, float]) -> None:
        book = self.state["h3"]
        scan = self._get_or_run_hourly_scan(expected_close_ms)
        bar_close_ms = int(scan.get("bar_close_ms") or 0)
        if bar_close_ms <= 0:
            self.log("WARN hourly scan returned 0 valid symbols; will retry next tick")
            return

        # Feed closed 1H bar to PaperAdapter so intra-hour wicks on active orders/stops are never missed
        latest_bars = scan.get("latest_bars") or {}
        if hasattr(self.adapter, "on_closed_bar") and isinstance(latest_bars, dict):
            active_syms = sorted(set(book["positions"]) | set(book["pending"]))
            any_bar_fed = False
            for sym in active_syms:
                b = latest_bars.get(sym)
                if isinstance(b, dict):
                    self.adapter.on_closed_bar(sym, b)
                    any_bar_fed = True
            if any_bar_fed:
                self._reconcile_pending_entries(now_ms, marks)
                self._reconcile_open_positions(now_ms, marks)

        # Persist compact scan summary + symbol filters for Web UI & crash recovery
        if isinstance(scan.get("symbol_filters"), dict):
            merged_filters = dict(self.state.get("symbol_filters") or {})
            merged_filters.update(scan["symbol_filters"])
            self.state["symbol_filters"] = merged_filters

        self.state["last_scan"] = {
            "fetched_at": scan.get("fetched_at") or _now_iso(),
            "bar_open_ms": scan.get("bar_open_ms"),
            "bar_close_ms": bar_close_ms,
            "universe_count": scan.get("universe_count", 0),
            "pit_eligible_count": scan.get("pit_eligible_count", 0),
            "all_triggered_count": scan.get("all_triggered_count", 0),
            "signals": scan.get("signals") or [],
            "radar": (scan.get("radar") or [])[:12],
        }

        delay_ms = max(0, now_ms - bar_close_ms)
        signals = scan.get("signals") or []
        book["last_1h_close_ms"] = bar_close_ms

        if not signals:
            self.log(
                f"SCAN 1H close={bar_close_ms}: universe={scan.get('universe_count')} "
                f"PIT_Top{self.top_n}={scan.get('pit_eligible_count')} signals=0"
            )
            return

        if delay_ms > H3_ENTRY_MAX_DELAY_MS:
            sig_names = ", ".join(f"{s['symbol']}:{s['signal']}" for s in signals)
            self.log(
                f"SCAN 1H close={bar_close_ms}: skipping stale signals ({sig_names}) "
                f"because delay={delay_ms // 60000}m > {H3_ENTRY_MAX_DELAY_MS // 60000}m"
            )
            return

        # Compute current compounding slot budget via BookSizer
        wallet = float(book["wallet"])
        unrl = 0.0
        for sym, pos in book["positions"].items():
            m = marks.get(sym) or pos.get("last_mark") or pos["entry"]
            unrl += _gross_pnl(pos["side"], float(pos["entry"]), float(m), float(pos["qty"]))
        sizer = self._sizer()
        dec = sizer.update(wallet, wallet + unrl, has_open_positions=bool(book["positions"]))
        if dec.skimmed > 0:
            book["wallet"] = float(book["wallet"]) - dec.skimmed
        book["sizing"] = sizer.state.to_dict()

        used_slots = len(book["positions"]) + len(book["pending"])
        avail_slots = max(0, self.max_slots - used_slots)
        if avail_slots <= 0 or dec.slot_usdc <= 0:
            self.log(
                f"SCAN 1H close={bar_close_ms}: {len(signals)} signal(s) but slots full "
                f"({used_slots}/{self.max_slots}) or slot_usdc={dec.slot_usdc:.2f}"
            )
            return

        stats = book["stats"]
        placed = 0
        for sig in signals:
            if placed >= avail_slots:
                break
            sym = sig["symbol"]
            if sym in book["positions"] or sym in book["pending"]:
                continue
            try:
                live_mark = float(self.adapter.get_mark_price(sym))
                marks[sym] = live_mark
            except Exception as ex:
                self.log(f"WARN mark fetch failed for {sym}: {ex}")
                continue

            plan = H3.plan_h3_entry(
                sym,
                sig,
                live_mark=live_mark,
                slot_margin_usdt=dec.slot_usdc,
                max_leverage=self.max_leverage,
                max_slot_loss_pct=self.max_slot_loss_pct,
            )
            if not plan:
                self.log(f"SKIP {sym} signal: failed minQty/minNotional or tick planning")
                continue

            cid = _cid("H3EN", sym, plan["side"], self._next_seq())
            expires_ms = bar_close_ms + H3.HOUR_MS
            stats["maker_attempted"] = int(stats.get("maker_attempted") or 0) + 1

            if self.dry_run:
                book["pending"][sym] = {
                    **plan,
                    "cid": cid,
                    "order_id": f"DRY-{cid}",
                    "created_ms": now_ms,
                    "expires_ms": expires_ms,
                    "entry_bar_open_ms": bar_close_ms + 1,
                }
                placed += 1
                self.log(
                    f"[DRY-RUN] POST-ONLY {sym} {plan['side'].upper()} qty={plan['qty']} "
                    f"limit={plan['limit_px']} (mark={live_mark}, lev={plan['leverage']}x)"
                )
                continue

            self.adapter.ensure_symbol_setup(sym, int(plan["leverage"]), hedge_mode=True, isolate_margin=True)
            res = self.adapter.place_post_only_entry(
                sym,
                plan["side"],
                float(plan["qty"]),
                float(plan["limit_px"]),
                cid,
                half_spread_frac=float(plan["half_spread_frac"]),
            )
            if res.get("ok"):
                book["pending"][sym] = {
                    **plan,
                    "cid": cid,
                    "order_id": res.get("order_id") or cid,
                    "created_ms": now_ms,
                    "expires_ms": expires_ms,
                    "entry_bar_open_ms": bar_close_ms + 1,
                }
                placed += 1
                self.log(
                    f"ARMED Post-Only {sym} {plan['side'].upper()} qty={plan['qty']} @ {plan['limit_px']} "
                    f"(mark={live_mark} lev={plan['leverage']}x SL={plan['sl_px']} TP={plan['tp_px']} "
                    f"fundZ={plan['funding_z']} ret12Z={plan['ret12_z']})"
                )
            elif res.get("post_only_rejected"):
                stats["maker_rejected"] = int(stats.get("maker_rejected") or 0) + 1
                self.log(f"REJECTED Post-Only {sym} {plan['side'].upper()} @ {plan['limit_px']} (crossed book)")
            else:
                self.log(f"ERROR place_post_only_entry {sym}: {res.get('error')}")

    def step(self, now_ms: int | None = None) -> None:
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        self._ticks += 1

        if self.adapter.backoff_remaining() > 0:
            self._last_error = f"backoff {int(self.adapter.backoff_remaining())}s"
            self._write_heartbeat({})
            return

        book = self.state["h3"]
        marks: dict[str, float] = {}
        active_syms = sorted(set(book["positions"]) | set(book["pending"]))
        for sym in active_syms:
            try:
                marks[sym] = float(self.adapter.get_mark_price(sym))
            except Exception as ex:
                self._last_error = f"mark {sym}: {type(ex).__name__}"

        if hasattr(self.adapter, "on_tick") and marks:
            self.adapter.on_tick(marks)

        # 1. Reconcile active pending Post-Only entries & open positions on 15s tick
        self._reconcile_pending_entries(now, marks)
        self._reconcile_open_positions(now, marks)

        # 2. Check if a new 1H bar has closed (with 5s settlement grace)
        last_closed_1h_ms = (now // H3.HOUR_MS) * H3.HOUR_MS - 1
        if (now - last_closed_1h_ms) >= H3_SCAN_GRACE_MS and last_closed_1h_ms > int(book.get("last_1h_close_ms") or 0):
            self._process_hourly_scan(now, last_closed_1h_ms, marks)

        # 3. Refresh sizer drawdown telemetry & persist state
        wallet = float(book["wallet"])
        unrl = 0.0
        for sym, pos in book["positions"].items():
            m = marks.get(sym) or pos.get("last_mark") or pos["entry"]
            unrl += _gross_pnl(pos["side"], float(pos["entry"]), float(m), float(pos["qty"]))
        sizer = self._sizer()
        dec = sizer.update(wallet, wallet + unrl, has_open_positions=bool(book["positions"]))
        if dec.skimmed > 0:
            book["wallet"] = float(book["wallet"]) - dec.skimmed
        book["sizing"] = sizer.state.to_dict()

        self._last_error = ""
        self._save_state()
        self._sample_equity_if_due(marks)
        self._write_heartbeat(marks)

    def run_forever(self) -> None:
        self._acquire_locks()
        try:
            self.load_or_init_state()

            def _handle_sig(signum: int, _frame: Any) -> None:
                self.log(f"SIGNAL {signum} received; shutting down cleanly")
                self._stop = True

            signal.signal(signal.SIGTERM, _handle_sig)
            signal.signal(signal.SIGINT, _handle_sig)

            while not self._stop:
                t0 = time.time()
                try:
                    self.step()
                except Exception as ex:
                    self._last_error = f"{type(ex).__name__}: {ex}"[:200]
                    self.log(f"ERROR tick exception: {self._last_error}")
                    self._write_heartbeat({})
                elapsed = time.time() - t0
                sleep_s = max(1.0, self.poll_sec - elapsed)
                end_t = time.time() + sleep_s
                while not self._stop and time.time() < end_t:
                    time.sleep(min(0.5, end_t - time.time()))
        finally:
            self._release_locks()


def discover_h3_prefixes(runtime_dir: str = RUNTIME_DIR) -> list[str]:
    found: set[str] = set()
    if os.path.isdir(runtime_dir):
        for name in os.listdir(runtime_dir):
            if not name.startswith("h3"):
                continue
            for suf in ("_heartbeat.json", "_state.json.bak", "_state.json"):
                if name.endswith(suf):
                    prefix = name[: -len(suf)]
                    if prefix == "h3" or (prefix.startswith("h3_") and prefix != "h3_hourly_scan"):
                        found.add(prefix)
                    break
    ordered = sorted(p for p in found if p != "h3")
    return (["h3"] + ordered) if "h3" in found else ordered


def print_compare(runtime_dir: str = RUNTIME_DIR) -> int:
    prefixes = discover_h3_prefixes(runtime_dir)
    if not prefixes:
        print("No H3 instances found in runtime/.")
        return 0
    header = (
        f"{'INSTANCE':<16} {'LEV':>4} {'EQUITY':>12} {'VAULT':>10} {'RET%':>8} "
        f"{'DD%':>7} {'POS/PEND':>9} {'FILL(A/F/E)':>14} {'TRADES(W%)':>13}"
    )
    print(header)
    print("-" * len(header))
    for p in prefixes:
        st_path = os.path.join(runtime_dir, f"{p}_state.json")
        if not (os.path.exists(st_path) or os.path.exists(statefile.bak_path(st_path))):
            continue
        st = statefile.load_state(st_path)
        bk = st.get("h3") or {}
        sz = bk.get("sizing") or {}
        stats = bk.get("stats") or {}
        start_eq = float(bk.get("starting_equity") or DEFAULT_INIT_EQUITY)
        wal = float(bk.get("wallet") or start_eq)
        vlt = float(sz.get("vault_reserved") or 0.0)
        hb_path = os.path.join(runtime_dir, f"{p}_heartbeat.json")
        eq = wal
        if os.path.isfile(hb_path):
            try:
                with open(hb_path, encoding="utf-8") as f:
                    hb = json.load(f)
                eq = float((hb.get("h3") or {}).get("equity") or wal)
            except Exception:
                eq = wal
        tot = eq + vlt
        ret_pct = ((tot - start_eq) / start_eq * 100.0) if start_eq > 0 else 0.0
        dd_pct = float(sz.get("last_drawdown_pct") or 0.0) * 100.0
        n_pos = len(bk.get("positions") or {})
        n_pend = len(bk.get("pending") or {})
        att = int(stats.get("maker_attempted") or 0)
        fil = int(stats.get("maker_filled") or 0)
        exp = int(stats.get("maker_expired") or 0)
        tc = int(bk.get("trade_count") or 0)
        wins = int(bk.get("wins") or 0)
        wr = (wins / tc * 100.0) if tc > 0 else 0.0
        print(
            f"{p:<16} {str(st.get('max_leverage', 1))+'x':>4} {eq:>12.2f} {vlt:>10.2f} "
            f"{ret_pct:>+7.2f}% {dd_pct:>6.2f}% {f'{n_pos}/{n_pend}':>9} "
            f"{f'{att}/{fil}/{exp}':>14} {f'{tc} ({wr:.0f}%)':>13}"
        )
    return 0


def run_scan_once(args: argparse.Namespace) -> int:
    adapter = EX.build_h3_adapter(paper=True, dry_run=True, init_equity=args.init_equity)
    scan = fetch_live_h3_cross_section(
        adapter,
        pool_size=args.pool_size,
        top_n=args.top_n,
        min_24h_vol=args.min_24h_vol,
        max_per_bar=args.max_per_bar,
    )
    print(
        f"# H3 Live Cross-Sectional Scan (bar_close_ms={scan.get('bar_close_ms')}, "
        f"universe={scan.get('universe_count')}, PIT_Top{args.top_n}={scan.get('pit_eligible_count')}, "
        f"signals={len(scan.get('signals') or [])})"
    )
    for r in (scan.get("radar") or [])[:12]:
        fr_pct = (float(r["funding_rate"]) * 100.0) if r.get("funding_rate") is not None else 0.0
        sig_txt = f" => SIGNAL {r['signal'].upper()} ({r['tag']})" if r.get("signal") else ""
        print(
            f"  #{r['pit_rank']:02d} {r['symbol']:<14} close={r['close']:<10.6g} "
            f"fund={fr_pct:+.4f}% (Z={r.get('funding_z')}) ret12Z={r.get('ret12_z'):+.2f} "
            f"OI1h={r.get('oi_chg_pct')}% TBR={r.get('tbr'):.2f} RVOL={r.get('rvol'):.2f}x{sig_txt}"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="AGY Book C: 1H H3_crowded_exhaustion forward/paper daemon")
    ap.add_argument("--tag", default="", help="Instance tag (e.g. paper1x, paper3x)")
    ap.add_argument("--paper", action="store_true", help="Run zero-key shadow paper execution on live public fapi data")
    ap.add_argument("--dry-run", action="store_true", help="Observe signals without submitting orders")
    ap.add_argument("--max-leverage", type=int, default=1, help="Target isolated leverage cap (1 for 1x, 3 for x3)")
    ap.add_argument("--max-slots", type=int, default=DEFAULT_MAX_SLOTS, help="Isolated margin slots (default 5 => 20%%/slot)")
    ap.add_argument("--max-slot-loss-pct", type=float, default=H3.DEFAULT_MAX_SLOT_LOSS_PCT, help="Per-slot SL loss cap for dynamic vol leverage")
    ap.add_argument("--sizing-preset", default="aggressive", help="BookSizer preset (aggressive, aggressive_v2, balanced, fixed)")
    ap.add_argument("--slot-usdc", type=float, default=None, help="Fixed slot USDT when --sizing-preset=fixed")
    ap.add_argument("--init-equity", type=float, default=DEFAULT_INIT_EQUITY, help="Starting book equity in USDT (default 50000)")
    ap.add_argument("--top-n", type=int, default=H3.DEFAULT_TOP_N, help="Point-in-Time rolling 7d volume Top-N (default 50)")
    ap.add_argument("--pool-size", type=int, default=DEFAULT_CANDIDATE_POOL, help="Candidate discovery pool size (default 75)")
    ap.add_argument("--min-24h-vol", type=float, default=H3.DEFAULT_MIN_24H_VOL, help="Hard 24h volume floor in USDT (default 10M)")
    ap.add_argument("--max-per-bar", type=int, default=H3.DEFAULT_MAX_PER_BAR, help="Max concurrent signals selected per 1H bar")
    ap.add_argument("--poll-sec", type=int, default=DEFAULT_POLL_SEC)
    ap.add_argument("--env-file", default=None)
    ap.add_argument("--compare", action="store_true", help="Print side-by-side table of all H3 instances and exit")
    ap.add_argument("--scan-once", action="store_true", help="Run one read-only live PIT Top-50 scan and exit")
    args = ap.parse_args(argv)

    if args.compare:
        return print_compare(RUNTIME_DIR)
    if args.scan_once:
        return run_scan_once(args)

    cfg = EX.load_dotenv(args.env_file)
    paper = bool(args.paper or str(cfg.get("H3_PAPER") or "0").lower() in ("1", "true", "yes"))
    dry_run = bool(args.dry_run or str(cfg.get("H3_DRY_RUN") or "0").lower() in ("1", "true", "yes"))
    EX.validate_h3_trade_target(cfg, paper=paper, dry_run=dry_run)

    prefix = instance_prefix(args.tag)
    ledger_path = os.path.join(RUNTIME_DIR, f"{prefix}_paper_ledger.json")
    adapter = EX.build_h3_adapter(
        cfg,
        paper=paper,
        dry_run=dry_run,
        ledger_path=ledger_path,
        init_equity=args.init_equity,
    )
    daemon = H3Daemon(
        adapter,
        tag=args.tag,
        sizing_preset=args.sizing_preset,
        fixed_slot_usdc=args.slot_usdc,
        init_equity=args.init_equity,
        max_leverage=args.max_leverage,
        max_slots=args.max_slots,
        top_n=args.top_n,
        pool_size=args.pool_size,
        min_24h_vol=args.min_24h_vol,
        max_per_bar=args.max_per_bar,
        max_slot_loss_pct=args.max_slot_loss_pct,
        dry_run=dry_run,
        poll_sec=args.poll_sec,
    )
    daemon.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

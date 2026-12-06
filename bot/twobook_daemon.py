#!/usr/bin/env python3
"""E0 + B4 two-book forward-testing daemon (Bybit Demo / Binance Demo).

Architecture:
  - Runs Book A (E0: compression breakout + 4H Chandelier) and Book B (B4: DIR + 4H PB
    + fixed 5% SL + D1CH + 6x4H cooldown) with strictly isolated virtual accounting,
    Scheme 7 compounding + drawdown brake (bot/sizing.py), and atomic dual-backup
    persistence (bot/statefile.py).
  - On a single Hedge Mode account (e.g. Bybit Demo), opposite-side positions coexist
    via positionIdx=1/2, while same-side positions keep independent stops via per-book
    reduce-only conditional STOP_MARKET orders (place-new-before-cancel-old).
  - Official public market hosts supply clean closed klines/mark prices; signed order
    execution routes to the configured Demo/Live trading endpoint.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import random
import signal
import sys
import time
import uuid
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from bot import e0_b4 as EB
from bot import exchange as EX
from bot import rules as R
from bot import sizing as SZ
from bot import statefile
from bot.paths import RUNTIME_DIR, ensure_parent

DEFAULT_POLL_SEC = 15
DEFAULT_EQUITY_SAMPLE_SEC = 300
DEFAULT_INIT_EQUITY_PER_BOOK = 10_000.0
B4_ENTRY_MAX_DELAY_MS = 15 * 60 * 1000  # refuse stale 4H signals > 15m after close
DEFAULT_TAKER_FEE_EST = 0.0004


class StateLockError(RuntimeError):
    """Another TwoBookDaemon process already holds the state or exchange-account lock."""


class PositionModeError(RuntimeError):
    """The exchange did not confirm the requested position mode."""


def _now_iso() -> str:
    return dt.datetime.now(R.SHANGHAI).isoformat(timespec="seconds")


def _short_sym(sym: str) -> str:
    s = sym.upper()
    for suf in ("USDT", "USDC", "PERP"):
        if s.endswith(suf) and len(s) > len(suf):
            return s[: -len(suf)]
    return s[:6]


def _cid(prefix: str, sym: str, side: str, *parts: Any) -> str:
    s_tag = "L" if side == "long" else "S"
    tail = "_".join(str(p) for p in parts)
    raw = f"{prefix}_{_short_sym(sym)}_{s_tag}_{tail}"
    return raw[:36]


def _gross_pnl(side: str, entry: float, exit_px: float, qty: float) -> float:
    return (entry - exit_px) * qty if side == "short" else (exit_px - entry) * qty


def _book_unrealized(positions: dict[str, dict[str, Any]], marks: dict[str, float]) -> float:
    u = 0.0
    for pos_key, pos in positions.items():
        sym = str(pos.get("symbol") or pos_key)
        m = marks.get(sym)
        if m is not None and m > 0:
            u += _gross_pnl(pos["side"], float(pos["entry"]), float(m), float(pos["qty"]))
    return u


def _fresh_book_state(name: str, init_equity: float, sizing_cfg: SZ.SizingConfig) -> dict[str, Any]:
    sizer = SZ.BookSizer(sizing_cfg, init_equity)
    return {
        "book": name,
        "starting_equity": float(init_equity),
        "wallet": float(init_equity),
        "realized_pnl": 0.0,
        "fees_paid": 0.0,
        "trade_count": 0,
        "wins": 0,
        "sl_seq": 0,
        "positions": {},  # sym -> position dict
        "pending": {},    # sym -> {side -> pending order dict} (E0 only)
        "cooldowns": {},  # "SYM:side" -> eligible_ms (B4 only)
        "last_1h_close_ms": 0,
        "last_4h_close_ms": 0,
        "last_1d_close_ms": 0,
        "sizing": sizer.state.to_dict(),
    }


def _fresh_state(
    exchange_name: str,
    symbols: list[str],
    init_equity_per_book: float,
    sizing_preset: str,
    e0_sizing_cfg: SZ.SizingConfig,
    b4_sizing_cfg: SZ.SizingConfig | None = None,
) -> dict[str, Any]:
    e0_cfg = e0_sizing_cfg
    b4_cfg = b4_sizing_cfg or e0_sizing_cfg
    return {
        "version": EB.VERSION,
        "exchange": exchange_name,
        "symbols": list(symbols),
        "sizing_preset": sizing_preset,
        "sizing_config": e0_cfg.to_dict(),
        "book_sizing_configs": {
            "e0": e0_cfg.to_dict(),
            "b4": b4_cfg.to_dict(),
        },
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "e0": _fresh_book_state("E0", init_equity_per_book, e0_cfg),
        "b4": _fresh_book_state("B4", init_equity_per_book, b4_cfg),
    }


class TwoBookDaemon:
    def __init__(
        self,
        adapter: Any,
        *,
        symbols: tuple[str, ...],
        sizing_preset: str = "aggressive_v2",
        sizing_cfg: SZ.SizingConfig | None = None,
        b4_sizing_cfg: SZ.SizingConfig | None = None,
        fixed_slot_usdc: float | None = None,
        init_equity_per_book: float = DEFAULT_INIT_EQUITY_PER_BOOK,
        state_path: str | None = None,
        heartbeat_path: str | None = None,
        trades_path: str | None = None,
        equity_path: str | None = None,
        log_path: str | None = None,
        dry_run: bool = False,
        poll_sec: int = DEFAULT_POLL_SEC,
        equity_sample_sec: int = DEFAULT_EQUITY_SAMPLE_SEC,
        b4_mo_roll: bool = False,
        b4_roll_step_pct: float = 0.10,
        b4_roll_add_frac: float = 0.25,
        b4_roll_max: int = 2,
        b4_roll_house_money: bool = False,
        strict_balance: bool = False,
        enable_notify: bool = False,
    ) -> None:
        self.adapter = adapter
        self.symbols = tuple(symbols)
        self.sizing_preset = sizing_preset
        if sizing_cfg is not None:
            self.e0_sizing_cfg = sizing_cfg
            self.b4_sizing_cfg = b4_sizing_cfg or sizing_cfg
        else:
            book_cfgs = SZ.preset_book_configs(sizing_preset, fixed_slot_usdc=fixed_slot_usdc)
            self.e0_sizing_cfg = book_cfgs["e0"]
            self.b4_sizing_cfg = b4_sizing_cfg or book_cfgs["b4"]
        self.sizing_cfg = self.e0_sizing_cfg
        self.init_equity_per_book = float(init_equity_per_book)
        self.state_path = state_path or os.path.join(RUNTIME_DIR, "twobook_state.json")
        self.heartbeat_path = heartbeat_path or os.path.join(RUNTIME_DIR, "twobook_heartbeat.json")
        self.trades_path = trades_path or os.path.join(RUNTIME_DIR, "twobook_trades.jsonl")
        if equity_path:
            self.equity_path = equity_path
        elif trades_path and trades_path.endswith("_trades.jsonl"):
            self.equity_path = trades_path[: -len("_trades.jsonl")] + "_equity.jsonl"
        elif state_path:
            self.equity_path = os.path.join(os.path.dirname(os.path.abspath(state_path)), "twobook_equity.jsonl")
        else:
            self.equity_path = os.path.join(RUNTIME_DIR, "twobook_equity.jsonl")
        self.log_path = log_path or os.path.join(RUNTIME_DIR, "twobook_daemon.log")
        self.dry_run = bool(dry_run)
        self.poll_sec = max(5, int(poll_sec))
        self.equity_sample_sec = max(10, int(equity_sample_sec))
        self._last_equity_sample_ts = 0.0
        self._equity_dirty = False
        self.b4_mo_roll = bool(b4_mo_roll)
        self.b4_roll_step_pct = float(b4_roll_step_pct)
        self.b4_roll_add_frac = float(b4_roll_add_frac)
        self.b4_roll_max = int(b4_roll_max)
        self.b4_roll_house_money = bool(b4_roll_house_money)
        self.strict_balance = bool(strict_balance)
        self.enable_notify = bool(enable_notify)
        self.started_at = time.time()
        self.tick_count = 0
        self._tick_close_attempts: set[tuple[str, str]] = set()
        self._pending_alerts: list[dict[str, Any]] = []
        self._lock_fds: list[int] = []
        self.last_error = ""
        self._stop = False
        self._filters_installed = False
        # Deterministic per-instance slot + jitter (3..19s past 1H close) so multi-instance VPS daemons never collide
        inst_hash = int(hashlib.md5(os.path.basename(self.state_path).encode("utf-8")).hexdigest()[:8], 16)
        self._kline_stagger_ms = (inst_hash % 5) * 3_500 + random.randint(2_500, 4_500)
        self._kline_pause_sec = 0.25
        self._state = self._load_or_init_state()
        self._flush_trade_outbox()

    @property
    def instance_id(self) -> str:
        base = os.path.basename(self.state_path)
        if base.endswith("_state.json"):
            return base[: -len("_state.json")]
        return "twobook"

    def _lock_one_path(self, lock_path: str, label: str) -> None:
        ensure_parent(lock_path)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(fd, 0)
            os.write(fd, f"pid={os.getpid()} instance={self.instance_id} time={_now_iso()}\n".encode("utf-8"))
        except OSError as ex:
            os.close(fd)
            raise StateLockError(
                f"{label} lock already held ({lock_path}); another TwoBookDaemon is running"
            ) from ex
        self._lock_fds.append(fd)

    def acquire_lock(self) -> None:
        """Acquire non-blocking exclusive locks on state_path and (if live/demo) exchange account."""
        if self._lock_fds:
            return
        self._lock_one_path(f"{self.state_path}.lock", f"state[{self.instance_id}]")
        if not self.dry_run:
            acct_fn = getattr(self.adapter, "account_identity", None)
            acct_id = acct_fn() if callable(acct_fn) else ""
            if acct_id:
                acct_lock = os.path.join(
                    os.path.dirname(os.path.abspath(self.state_path)),
                    f"account_{acct_id}.lock",
                )
                try:
                    self._lock_one_path(acct_lock, f"account[{acct_id}]")
                except StateLockError:
                    self.release_lock()
                    raise

    def release_lock(self) -> None:
        while self._lock_fds:
            fd = self._lock_fds.pop()
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    # -- logging & persistence --

    def log(self, msg: str) -> None:
        line = f"{_now_iso()} | {msg}"
        print(line, flush=True)
        try:
            ensure_parent(self.log_path)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def _write_trade_once(self, row: dict[str, Any]) -> None:
        """The FIFO outbox only replays the most recently appended trade after a crash."""
        payload = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
        ensure_parent(self.trades_path)
        with open(self.trades_path, "a+b") as f:
            end = f.seek(0, os.SEEK_END)
            f.seek(max(0, end - max(4096, len(payload) + 1)))
            tail = f.read()
            last = tail.rstrip(b"\n").rsplit(b"\n", 1)[-1]
            try:
                previous = json.loads(last) if last else None
            except (ValueError, UnicodeDecodeError):
                previous = None
            if isinstance(previous, dict) and previous.get("trade_id") == row["trade_id"]:
                if not tail.endswith(b"\n"):
                    f.write(b"\n")
            elif tail and not tail.endswith(b"\n") and payload.startswith(last):
                f.write(payload[len(last):])  # Finish this interrupted append.
            else:
                if tail and not tail.endswith(b"\n"):
                    f.write(b"\n")
                f.write(payload)
            f.flush()
            os.fsync(f.fileno())

    def _flush_trade_outbox(self) -> None:
        outbox = self._state.get("trade_outbox", [])
        while outbox:
            try:
                self._write_trade_once(outbox[0])
            except OSError as ex:
                self.log(f"ERROR trade journal write pending: {ex}")
                return
            outbox.pop(0)
            self._save()

    def _maybe_append_equity(self, e0_eq: float, b4_eq: float) -> None:
        now = time.time()
        if not self._equity_dirty and (now - self._last_equity_sample_ts) < self.equity_sample_sec:
            return
        e0_s = self._state["e0"]
        b4_s = self._state["b4"]
        e0_wal = float(e0_s["wallet"])
        b4_wal = float(b4_s["wallet"])
        e0_vlt = float(e0_s["sizing"].get("vault_reserved", 0.0))
        b4_vlt = float(b4_s["sizing"].get("vault_reserved", 0.0))
        tot_wal = e0_wal + b4_wal
        tot_eq = e0_eq + b4_eq
        tot_vlt = e0_vlt + b4_vlt
        row = {
            "ms": int(now * 1000),
            "t": _now_iso(),
            "e0_wal": round(e0_wal, 4),
            "e0_eq": round(e0_eq, 4),
            "e0_vault": round(e0_vlt, 4),
            "b4_wal": round(b4_wal, 4),
            "b4_eq": round(b4_eq, 4),
            "b4_vault": round(b4_vlt, 4),
            "wallet": round(tot_wal, 4),
            "equity": round(tot_eq, 4),
            "vault": round(tot_vlt, 4),
            "total_eq": round(tot_eq + tot_vlt, 4),
            "open_pos": len(e0_s["positions"]) + len(b4_s["positions"]),
        }
        try:
            ensure_parent(self.equity_path)
            with open(self.equity_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            self._last_equity_sample_ts = now
            self._equity_dirty = False
        except Exception:
            pass

    def _load_or_init_state(self) -> dict[str, Any]:
        if os.path.exists(self.state_path) or os.path.exists(statefile.bak_path(self.state_path)):
            st = statefile.load_state(self.state_path, log=self.log)
            changed = False
            # Ensure both book sections exist if upgrading
            for key, label in (("e0", "E0"), ("b4", "B4")):
                if key not in st:
                    st[key] = _fresh_book_state(label, self.init_equity_per_book, self._cfg_for(key))
                    changed = True
            cfg_dict = self.e0_sizing_cfg.to_dict()
            book_cfgs_dict = {"e0": self.e0_sizing_cfg.to_dict(), "b4": self.b4_sizing_cfg.to_dict()}
            if (
                st.get("sizing_preset") != self.sizing_preset
                or st.get("sizing_config") != cfg_dict
                or st.get("book_sizing_configs") != book_cfgs_dict
                or st.get("b4_mo_roll") != self.b4_mo_roll
            ):
                st["sizing_preset"] = self.sizing_preset
                st["sizing_config"] = cfg_dict
                st["book_sizing_configs"] = book_cfgs_dict
                st["b4_mo_roll"] = self.b4_mo_roll
                # Refresh displayed slot/brake immediately from new per-book config without triggering skim
                for key in ("e0", "b4"):
                    bs = st[key]
                    sz_st = SZ.SizingState.from_dict(bs.get("sizing") or {}, default_equity=float(bs["starting_equity"]))
                    sizer = SZ.BookSizer(self._cfg_for(key), float(bs["starting_equity"]), state=sz_st)
                    w = float(bs["wallet"])
                    sizer.update(w, w, has_open_positions=True)
                    bs["sizing"] = sizer.state.to_dict()
                changed = True
            if changed:
                st["updated_at"] = _now_iso()
                statefile.save_state(self.state_path, st, log=self.log)
            return st
        st = _fresh_state(
            getattr(self.adapter, "exchange_name", "unknown"),
            list(self.symbols),
            self.init_equity_per_book,
            self.sizing_preset,
            self.e0_sizing_cfg,
            self.b4_sizing_cfg,
        )
        st["b4_mo_roll"] = self.b4_mo_roll
        statefile.save_state(self.state_path, st, log=self.log)
        return st

    def _save(self) -> None:
        self._state["updated_at"] = _now_iso()
        statefile.save_state(self.state_path, self._state, log=self.log)

    def _write_heartbeat(self, marks: dict[str, float]) -> None:
        e0_s = self._state["e0"]
        b4_s = self._state["b4"]
        e0_eq = float(e0_s["wallet"]) + _book_unrealized(e0_s["positions"], marks)
        b4_eq = float(b4_s["wallet"]) + _book_unrealized(b4_s["positions"], marks)
        payload = {
            "time": _now_iso(),
            "uptime_sec": round(time.time() - self.started_at, 1),
            "ticks": self.tick_count,
            "exchange": getattr(self.adapter, "exchange_name", "unknown"),
            "dry_run": self.dry_run,
            "symbols": list(self.symbols),
            "sizing_preset": self.sizing_preset,
            "b4_mo_roll": self.b4_mo_roll,
            "marks": marks,
            "e0": {
                "wallet": round(float(e0_s["wallet"]), 4),
                "equity": round(e0_eq, 4),
                "vault": round(float(e0_s["sizing"].get("vault_reserved", 0.0)), 4),
                "slot_usdc": round(float(e0_s["sizing"].get("last_slot_usdc", 0.0)), 2),
                "dd_pct": round(float(e0_s["sizing"].get("last_drawdown_pct", 0.0)), 4),
                "brake": e0_s["sizing"].get("last_brake_mult", 1.0),
                "positions": list(e0_s["positions"].keys()),
                "pending": {k: list(v.keys()) for k, v in e0_s["pending"].items() if v},
                "trades": e0_s["trade_count"],
                "last_1h_close_ms": e0_s["last_1h_close_ms"],
            },
            "b4": {
                "wallet": round(float(b4_s["wallet"]), 4),
                "equity": round(b4_eq, 4),
                "vault": round(float(b4_s["sizing"].get("vault_reserved", 0.0)), 4),
                "slot_usdc": round(float(b4_s["sizing"].get("last_slot_usdc", 0.0)), 2),
                "dd_pct": round(float(b4_s["sizing"].get("last_drawdown_pct", 0.0)), 4),
                "brake": b4_s["sizing"].get("last_brake_mult", 1.0),
                "positions": list(b4_s["positions"].keys()),
                "trades": b4_s["trade_count"],
                "last_4h_close_ms": b4_s["last_4h_close_ms"],
                "last_1d_close_ms": b4_s["last_1d_close_ms"],
            },
            "last_error": self.last_error,
        }
        try:
            ensure_parent(self.heartbeat_path)
            tmp = self.heartbeat_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
            os.replace(tmp, self.heartbeat_path)
        except OSError:
            pass
        self._maybe_append_equity(e0_eq, b4_eq)

    # -- sizer helper --

    def _cfg_for(self, book_key: str) -> SZ.SizingConfig:
        return self.b4_sizing_cfg if book_key == "b4" else self.e0_sizing_cfg

    def _sizer_for(self, book_key: str) -> SZ.BookSizer:
        bs = self._state[book_key]
        st = SZ.SizingState.from_dict(bs.get("sizing") or {}, default_equity=float(bs["starting_equity"]))
        return SZ.BookSizer(self._cfg_for(book_key), float(bs["starting_equity"]), state=st)

    def _update_book_slot(self, book_key: str, marks: dict[str, float]) -> tuple[SZ.SlotDecision, SZ.BookSizer]:
        bs = self._state[book_key]
        sizer = self._sizer_for(book_key)
        eq = float(bs["wallet"]) + _book_unrealized(bs["positions"], marks)
        dec = sizer.update(float(bs["wallet"]), eq, has_open_positions=bool(bs["positions"]))
        if dec.skimmed > 0.0:
            bs["wallet"] = float(bs["wallet"]) - dec.skimmed
            self.log(
                f"{bs['book']} PROFIT_SKIM skimmed={dec.skimmed:.2f} "
                f"vault={sizer.state.vault_reserved:.2f} wallet={bs['wallet']:.2f}"
            )
        bs["sizing"] = sizer.state.to_dict()
        return dec, sizer

    # -- bootstrap exchange filters & symbol modes --

    def _ensure_symbol_setup(self, sym: str, leverage: int) -> dict:
        result = self.adapter.ensure_symbol_setup(sym, leverage)
        if not isinstance(result, dict) or result.get("mode_ok") is not True:
            raise PositionModeError(f"{sym} position mode was not confirmed: {result}")
        return result

    def bootstrap(self) -> None:
        if self._filters_installed:
            return
        filters = self.adapter.fetch_symbol_filters(self.symbols)
        EX.install_symbol_filters(filters)
        desc = ", ".join(
            f"{s}(tick={f.tick},step={f.step},w={f.compress_width})" for s, f in filters.items()
        )
        self.log(f"BOOTSTRAP exchange={self.adapter.exchange_name} dry_run={self.dry_run} filters=[{desc}]")
        if not self.dry_run:
            for sym in self.symbols:
                res = self._ensure_symbol_setup(sym, R.FIXED_LEVERAGE)
                self.log(f"SETUP {sym}: {res}")
            try:
                bal = self.adapter.get_wallet_balance()
                alloc_e0 = float(self._state["e0"]["wallet"])
                alloc_b4 = float(self._state["b4"]["wallet"])
                alloc_tot = alloc_e0 + alloc_b4
                self.log(
                    f"ACCOUNT {bal['coin']} wallet={bal['wallet']:.2f} equity={bal['equity']:.2f} "
                    f"(allocated virtual: E0={alloc_e0:.2f}, B4={alloc_b4:.2f})"
                )
                ex_name = str(getattr(self.adapter, "exchange_name", "")).lower()
                if not ex_name.startswith("paper") and alloc_tot > 0 and float(bal["equity"]) < alloc_tot * 0.95:
                    warn_msg = (
                        f"ACCOUNT UNDERFUNDED: exchange {bal['coin']} equity={bal['equity']:.2f} "
                        f"< allocated virtual={alloc_tot:.2f}"
                    )
                    self.log(f"WARN {warn_msg}")
                    self._pending_alerts.append(
                        {"kind": "account_underfunded", "coin": bal["coin"], "exchange_equity": bal["equity"], "virtual_total": alloc_tot}
                    )
                    if self.strict_balance:
                        raise RuntimeError(warn_msg)
            except RuntimeError as ex:
                if self.strict_balance and "ACCOUNT UNDERFUNDED" in str(ex):
                    raise
                self.log(f"ACCOUNT wallet check warning: {ex}")
            except Exception as ex:
                self.log(f"ACCOUNT wallet check warning: {ex}")
        self._filters_installed = True

    def _market_pending(self, book_key: str, pos_key: str, kind: str | None = None) -> bool:
        return any(o["pos_key"] == pos_key and (kind is None or o["kind"] == kind)
                   for o in self._state[book_key].get("market_orders", {}).values())

    def _market_symbol_pending(self, sym: str) -> bool:
        if any(p.get("awaiting_report") for p in self._state["e0"]["pending"].get(sym, {}).values()):
            return True
        for key in ("e0", "b4"):
            book = self._state[key]
            if any(o["symbol"] == sym for o in book.get("market_orders", {}).values()):
                return True
            if any(o["symbol"] == sym for o in book.get("retired_stops", {}).values()):
                return True
            if any((p.get("symbol") or k) == sym and
                   (p.get("market_close_retry") or p.get("sl_resize_pending") or p.get("sl_replacement") or p.get("sl_triggered_cid"))
                   for k, p in book["positions"].items()):
                return True
        return False

    def _submit_market_order(self, book_key: str, order: dict, mark: float) -> bool:
        """Journal the exact client ID before the POST. An unknown outcome is never re-sent."""
        bs = self._state[book_key]
        pending = bs.setdefault("market_orders", {})
        cid, sym = order["cid"], order["symbol"]
        close = order["kind"] == "close"
        slot = f"{order['kind']}:{order['pos_key']}"
        if cid in pending or bs.get("last_market_cids", {}).get(slot) == cid:
            return False
        if not close and self._market_symbol_pending(sym):
            return False
        if close and any(s["symbol"] == sym and (s.get("needs_review") or s.get("unsettled_fill"))
                         for key in ("e0", "b4") for s in self._state[key].get("retired_stops", {}).values()):
            self.log(f"ERROR {sym} market close deferred until the conflicting stop fill is reconciled")
            return False
        if close and self.tick_count:
            leg = (book_key, order["pos_key"])
            if leg in self._tick_close_attempts:
                return False
            self._tick_close_attempts.add(leg)
        order.update(applied_qty=0.0, applied_value=0.0, applied_fee=0.0)
        pending[cid] = order
        self._save()
        send = self.adapter.close_position_market if close else self.adapter.place_market_entry
        try:
            reply = send(sym, order["side"], order["qty"], cid)
        except Exception as ex:
            self.log(f"ERROR market submit outcome unknown {cid}: {ex}")
        else:
            outcome = EX.order_submission_outcome(reply)
            if outcome != "accepted":
                self.log(f"ERROR market submit {cid} {outcome}: {reply}")
            if outcome == "not_sent":
                pending.pop(cid)
                self._save()
                return False
            if outcome == "rejected":
                self._finish_market_order(book_key, order)
                return False
        return self._check_market_order(book_key, order, mark, attempts=5)

    def _finish_market_order(self, book_key: str, order: dict) -> None:
        bs = self._state[book_key]
        bs["market_orders"].pop(order["cid"], None)
        slot = f"{order['kind']}:{order['pos_key']}"
        bs.setdefault("last_market_cids", {})[slot] = order["cid"]
        self._save()

    def _correct_market_fee(self, book_key: str, order: dict, total_fee: float) -> bool:
        """Settle a revised cumulative fee even if no new quantity filled."""
        adjustment = total_fee - order["applied_fee"]
        if abs(adjustment) < 1e-12:
            return True
        book = self._state[book_key]
        pos = book["positions"].get(order["pos_key"])
        partial = (pos or {}).get("partial_exit")
        if order["kind"] == "close" and partial:
            partial["exit_fee"] += adjustment
            book["realized_pnl"] -= adjustment
        elif pos and pos.get("entry_cid") == order["cid"]:
            still_open = min(1.0, pos["qty"] / order["applied_qty"])
            open_fee = adjustment * still_open
            pos["entry_fee"] += open_fee
            if partial:
                partial["entry_fee"] += adjustment - open_fee
                book["realized_pnl"] -= adjustment - open_fee
        else:
            self.log(f"ERROR fee correction for closed or conflicting lot {order['cid']}; reconciliation required")
            return False
        book["wallet"] -= adjustment
        book["fees_paid"] += adjustment
        order["applied_fee"] = total_fee
        self._save()
        return True

    def _apply_market_report(self, book_key: str, order: dict, info: dict, mark: float) -> bool:
        """Apply only the increase in cumulative execution value/qty; return True on a proven terminal outcome."""
        cid, sym = order["cid"], order["symbol"]
        if (info.get("client_order_id") and info["client_order_id"] != cid
                or info.get("symbol") and info["symbol"] != sym):
            self.log(f"ERROR unrelated order report for {cid}")
            return False
        status = info.get("status")
        if order["kind"] == "e0_entry":
            if not order.get("triggered") and self._has_trigger_evidence(info):
                order["triggered"] = True
                self._save()
            if info.get("parent_only") and order.get("triggered") and status == "CANCELLED":
                return False
        requested = float(order["qty"])
        applied = float(order["applied_qty"])
        tol = R.QTY_STEP.get(sym, 0.001) * 1e-7
        try:
            qty = float(info["filled_qty"])
            avg = float(info.get("avg_price") or 0.0)
        except (KeyError, ValueError, TypeError):
            return False
        if (not math.isfinite(qty) or not math.isfinite(avg) or qty < 0
                or qty > requested + tol or qty < applied - tol):
            self.log(f"ERROR inconsistent cumulative market fill {cid}: {qty} (applied {applied}, requested {requested})")
            return False
        delta = qty - applied
        try:
            value = float(info["filled_value"]) if info.get("filled_value") is not None else qty * avg
            fee = None if info.get("fee") is None else float(info["fee"])
        except (ValueError, TypeError):
            return False
        if not math.isfinite(value) or (fee is not None and not math.isfinite(fee)):
            return False
        if delta > tol:
            if order["kind"] == "close":
                pos = self._state[book_key]["positions"].get(order["pos_key"])
                if not pos or delta > pos["qty"] + tol:
                    self.log(f"ERROR market close {cid} exceeds remaining local position; reconciliation required")
                    return False
            price = (value - order["applied_value"]) / delta
            if not math.isfinite(price) or price <= 0 or avg <= 0:
                return False
            total_fee = fee if fee is not None else order["applied_fee"] + delta * price * DEFAULT_TAKER_FEE_EST
            fee_delta = total_fee - order["applied_fee"]
            if order["kind"] == "e0_entry":
                apply = self._apply_e0_entry_fill
            else:
                apply = self._apply_market_close_fill if order["kind"] == "close" else self._apply_market_entry_fill
            # The fill cursor and accounting are committed by the same statefile save
            # before protection is touched. Reload that checkpoint if application fails.
            order.update(applied_qty=qty, applied_value=value, applied_fee=total_fee,
                         fill_ms=info.get("updated_ms") or int(time.time() * 1000))
            try:
                apply(book_key, order, delta, price, fee_delta, mark)
            except Exception:
                self._state = statefile.load_state(self.state_path, log=self.log)
                raise
        elif qty > 0:
            if value and not math.isclose(value, order["applied_value"], rel_tol=1e-8, abs_tol=1e-8):
                self.log(f"ERROR cumulative market value changed without new fills {cid}; reconciliation required")
                return False
            if fee is not None and not self._correct_market_fee(book_key, order, fee):
                return False
        full = qty > 0 and abs(qty - requested) <= tol
        if full or status in ("CANCELLED", "CANCELED", "REJECTED", "EXPIRED") or (status == "FILLED" and qty > 0):
            if not full:
                self.log(f"ERROR market {cid} terminal {status}: confirmed {qty}/{requested}")
            self._finish_market_order(book_key, order)
            return True
        return False

    def _check_market_order(self, book_key: str, order: dict, mark: float, attempts: int = 1) -> bool:
        sym, cid = order["symbol"], order["cid"]
        for attempt in range(attempts):
            try:
                report = self.adapter.get_order_by_cid(sym, cid)
            except Exception as ex:
                self.log(f"ERROR market order lookup {cid}: {ex}")
                report = {}
            if self._apply_market_report(book_key, order, report, mark):
                return math.isclose(order["applied_qty"], order["qty"], rel_tol=1e-10)
            if self.adapter.backoff_remaining() > 0:
                return False
            if attempt + 1 < attempts:
                time.sleep(0.5)

        # Position risk is aggregate per side. A flat/changed position can also be
        # caused by another tranche, a resting stop or a manual trade. It has no
        # exit execution price. Resolve ownership and price from the CID's trades.
        try:
            positions = self.adapter.get_positions([sym])
            actual = sum(float(p["qty"]) for p in positions if p["symbol"] == sym and p["side"] == order["side"])
        except Exception as ex:
            actual = None
            self.log(f"ERROR market position check {cid}: {ex}")
        executions = getattr(self.adapter, "get_market_executions", None)
        if executions is not None:
            try:
                fills = executions(sym, cid)
            except Exception as ex:
                self.log(f"ERROR market executions lookup {cid}: {ex}")
            else:
                if (fills and report.get("status") in ("CANCELLED", "FILLED")
                        and fills.get("filled_qty") is not None and report.get("filled_qty") is not None
                        and math.isclose(float(fills["filled_qty"]), float(report["filled_qty"]), rel_tol=1e-12, abs_tol=1e-12)
                        and report.get("client_order_id", cid) == cid and report.get("symbol", sym) == sym):
                    fills = {**fills, "status": report["status"]}
                if self._apply_market_report(book_key, order, fills or {}, mark):
                    return math.isclose(order["applied_qty"], order["qty"], rel_tol=1e-10)
        self.log(f"ERROR market awaiting confirmation {cid}: applied={order['applied_qty']}/{order['qty']} "
                 f"exchange_side_qty={actual}")
        return False

    def _submit_market_close(self, book_key: str, pos_key: str, pos: dict, mark: float, reason: str) -> bool:
        if self._market_pending(book_key, pos_key, kind="close"):
            return False
        if ((pos.get("sl_cid") and pos["sl_cid"] == pos.get("sl_triggered_cid"))
                or (pos.get("sl_replacement") or {}).get("triggered")):
            return False
        bs = self._state[book_key]
        sym = str(pos.get("symbol") or pos_key)
        bs["sl_seq"] = int(bs.get("sl_seq") or 0) + 1
        cid = _cid(f"{bs['book']}X", sym, pos["side"], bs["sl_seq"], int(time.time()) % 100000)
        return self._submit_market_order(book_key, {
            "kind": "close", "cid": cid, "pos_key": pos_key, "symbol": sym,
            "side": pos["side"], "qty": float(pos["qty"]), "reason": reason,
        }, mark)

    # -- protective SL management (strict place-new-before-cancel-old) --

    @staticmethod
    def _has_trigger_evidence(info):
        return (info.get("triggered") or info.get("status") in ("TRIGGERED", "FILLED")
                or info.get("raw_status") in ("PartiallyFilled", "PARTIALLY_FILLED")
                or (info.get("filled_qty") or 0) > 0)

    def _observe_replacement(self, replacement, info):
        # Once triggered, a stale parent report cannot restore this CID as protection.
        if not replacement.get("triggered") and self._has_trigger_evidence(info):
            replacement["triggered"] = True
            self._save()

    def _arm_or_amend_sl(
        self,
        book_key: str,
        pos_key: str,
        pos: dict[str, Any],
        new_sl: float,
        mark: float,
        reason: str,
    ) -> bool:
        bs = self._state[book_key]
        if bs["positions"].get(pos_key) is not pos:
            return False  # A concurrently reported stop has already settled this lot.
        sym = str(pos.get("symbol") or pos_key)
        tranche = str(pos.get("tranche") or bs["book"])
        side = pos["side"]
        qty = float(pos["qty"])
        replacement = pos.get("sl_replacement")
        # A triggered replacement may already be closing this lot. Resolve its
        # child first, even if the market crosses the requested stop meanwhile.
        if R.sl_through_mark(side, new_sl, mark):
            self.log(f"{tranche} {sym} {side} SL_THROUGH_MARK sl={new_sl} mark={mark} -> MARKET CLOSE ({reason})")
            if self.dry_run:
                self._finalize_closed_position(book_key, pos_key, mark, int(time.time() * 1000), f"dry_{reason}_market", 0.0)
                return True
            retry = pos.get("market_close_retry")
            if not retry or (not retry.get("force_market") and R.sl_is_tighter(side, new_sl, retry["sl"])):
                pos["market_close_retry"] = {"sl": new_sl, "reason": reason}
                self._save()
            if not (replacement or {}).get("triggered"):
                return self._submit_market_close(book_key, pos_key, pos, mark, pos["market_close_retry"]["reason"])

        if pos.get("sl_cid") and pos["sl_cid"] == pos.get("sl_triggered_cid"):
            return False
        old_sl = pos.get("sl")
        if not replacement:
            bs["sl_seq"] = int(bs.get("sl_seq") or 0) + 1
            new_cid = _cid(f"{bs['book']}S", sym, side, bs["sl_seq"], int(round(new_sl * 100)))
            replacement = {"cid": new_cid, "sl": float(new_sl), "qty": qty, "reason": reason}
            if self.dry_run:
                self.log(f"[DRY] {tranche} {sym} {side} SL {old_sl} -> {new_sl} ({reason}) cid={new_cid}")
                pos.update(sl=float(new_sl), sl_cid=new_cid, sl_order_id="dry", sl_qty=qty, trail_stage=reason)
                pos.pop("sl_resize_pending", None)
                self._save()
                return True
            pos["sl_replacement"] = replacement
            self._save()
            try:
                placed = self.adapter.place_reduce_stop(sym, side, qty, new_sl, new_cid)
            except Exception as ex:
                self.log(f"ERROR stop submit {new_cid} outcome unknown: {ex}")
            else:
                outcome = EX.order_submission_outcome(placed)
                if outcome in ("not_sent", "rejected"):
                    pos.pop("sl_replacement")
                    self._save()
                    self.log(f"{tranche} {sym} ERROR stop submit {new_cid} {outcome}; keeping old SL {old_sl}: {placed}")
                    return False
                if outcome == "accepted":
                    replacement.update(accepted=True, order_id=placed.get("order_id"))
                    self._save()
                else:
                    self.log(f"{tranche} {sym} ERROR stop submit {new_cid} outcome unknown: {placed}")

        # An existing intent (including legacy state) may already have reached
        # the exchange. Reconcile it by CID even if the POST's reply was lost.
        cid = replacement["cid"]
        # An acknowledgement alone cannot authorize removing the previous protection.
        info = self.adapter.get_order_by_cid(sym, cid)
        status = info.get("status")
        filled = float(info.get("filled_qty") or 0)
        accounted = pos.get("stop_fills", {}).get(cid, {}).get("qty", 0.0)
        self._observe_replacement(replacement, info)
        if not math.isclose(filled, accounted, rel_tol=0.0, abs_tol=1e-12) or (status == "FILLED" and not filled):
            self.log(f"{tranche} {sym} replacement SL {cid} has executions; awaiting fill reconciliation")
            return False
        if (status in ("CANCELLED", "FILLED") and info.get("filled_qty") is not None
                and not (info.get("parent_only") and replacement.get("triggered"))):
            pos.pop("sl_replacement", None)
            self._save()
            self.log(f"{tranche} {sym} replacement stop {cid} {status}; retaining old SL")
            return False
        if status != "OPEN" or replacement.get("triggered") or info.get("working_stop") is False:
            self.log(f"{tranche} {sym} awaiting exchange confirmation for SL {cid}; retaining old SL")
            return False
        working_qty = float(info.get("qty") or replacement["qty"]) - filled
        matches = math.isclose(working_qty, qty, rel_tol=1e-12, abs_tol=1e-12)
        if not matches and pos.get("sl_cid"):
            # More fills arrived while this replacement was pending. Keep the original
            # stop until another replacement can cover the exact remaining quantity.
            self._retire_stop(bs, pos_key, pos, replacement.get("order_id"), cid)
            pos.pop("sl_replacement")
            pos["sl_resize_pending"] = True
            self._save()
            self._cancel_retired_stops(book_key)
            return False
        old_cid = pos.get("sl_cid")
        self._retire_stop(bs, pos_key, pos, pos.get("sl_order_id"), old_cid)
        pos.update(sl=replacement["sl"], sl_cid=cid, sl_order_id=info.get("order_id") or replacement.get("order_id"),
                   sl_qty=working_qty, trail_stage=replacement["reason"])
        pos.pop("sl_replacement")
        if matches:
            pos.pop("sl_resize_pending", None)
        else:
            pos["sl_resize_pending"] = True
        retry = pos.get("market_close_retry")
        if (matches and retry and not retry.get("force_market") and not R.sl_through_mark(side, pos["sl"], mark)
                and (pos["sl"] == retry["sl"] or R.sl_is_tighter(side, pos["sl"], retry["sl"]))):
            pos.pop("market_close_retry")
        self._save()
        self._cancel_retired_stops(book_key)
        self.log(f"{tranche} {sym} {side} SL {cid} {status} qty={pos['sl_qty']} trigger={pos['sl']}")
        return matches and not pos.get("sl_resize_pending")

    @staticmethod
    def _retire_stop(bs, pos_key, pos, oid, cid):
        if oid or cid:
            bs.setdefault("retired_stops", {})[cid or str(oid)] = {
                "symbol": pos.get("symbol") or pos_key, "oid": oid, "cid": cid, "pos_key": pos_key,
                "owner": pos.get("entry_cid") or pos.get("opened_ms"),
                "accounted_qty": pos.get("stop_fills", {}).get(cid, {}).get("qty", 0.0),
                "retired_at": int(time.time()),
            }

    def _cancel_retired_stops(self, book_key):
        retired = self._state[book_key].get("retired_stops", {})
        for key, stop in list(retired.items()):
            try:
                if key not in retired or stop.get("needs_review"):
                    continue
                result = self.adapter.cancel_order(stop["symbol"], order_id=stop["oid"], client_order_id=stop["cid"])
                if stop["cid"]:
                    # Some exchanges reject repeat cancellations even when the first succeeded.
                    info = self.adapter.get_order_by_cid(stop["symbol"], stop["cid"])
                    if info.get("filled_qty") is None:
                        retired_age = time.time() - float(stop.get("retired_at") or time.time())
                        if (
                            info.get("status") == "NOT_FOUND"
                            and result.get("ok")
                            and retired_age >= 86400
                            and self.adapter.backoff_remaining() <= 0
                        ):
                            executions = getattr(self.adapter, "get_market_executions", None)
                            fills = executions(stop["symbol"], stop["cid"]) if executions is not None else {}
                            if fills and float(fills.get("filled_qty") or 0.0) > stop["accounted_qty"] + 1e-12:
                                info = {**fills, "status": "CANCELLED"}
                            elif not fills and stop["accounted_qty"] <= 1e-12:
                                retired.pop(key, None)
                                self._save()
                                self.log(f"{book_key} INFO retired SL {key} expired from 24h history with no fills; cleared")
                                continue
                            else:
                                continue
                        else:
                            continue
                    filled = float(info["filled_qty"])
                    if filled > stop["accounted_qty"] + 1e-12:
                        pos_key = stop.get("pos_key")
                        pos = self._state[book_key]["positions"].get(pos_key)
                        if (not pos or not stop.get("owner") or stop["owner"] != (pos.get("entry_cid") or pos.get("opened_ms"))
                                or filled - stop["accounted_qty"] > pos["qty"] + 1e-12):
                            stop["needs_review"] = True
                            self._save()
                            self.log(f"{book_key} ERROR retired SL {key} fill exceeds its identifiable lot; reconciliation required")
                            continue
                        if not stop.get("unsettled_fill"):
                            stop["unsettled_fill"] = True
                            self._save()
                        self._settle_stop_report(book_key, pos_key, stop["cid"], info, None, retired=stop)
                    if stop.get("unsettled_fill"):
                        continue
                    if filled < stop["accounted_qty"] - 1e-12 or (info.get("status") == "FILLED" and not filled):
                        continue
                    if info.get("status") not in ("CANCELLED", "FILLED"):
                        self.log(f"{book_key} WARN cancellation pending for retired SL {key}: {info.get('status')}")
                        continue
                elif not result.get("ok"):
                    self.log(f"{book_key} WARN cancellation pending for retired SL {key}: {result}")
                    continue
            except Exception as ex:
                if self._state[book_key].get("retired_stops") is not retired:
                    # Settlement restored its durable checkpoint; abandon stale references.
                    raise
                self.log(f"{book_key} WARN retired SL {key} cancellation failed: {ex}")
                continue
            retired.pop(key, None)
            self._save()

    def _apply_market_close_fill(self, book_key, order, qty, price, fee, mark):
        self._apply_exit_fill(book_key, order["pos_key"], qty, price, fee, mark, f"{order['reason']}_market",
                              exit_ms=order.get("fill_ms"))

    def _apply_exit_fill(self, book_key, pos_key, qty, price, fee, mark, reason, *,
                         exit_ms=None, filled_stop_cid=None, stop_terminal=False):
        bs = self._state[book_key]
        pos = bs["positions"][pos_key]
        remaining = float(pos["qty"])
        if math.isclose(qty, remaining, rel_tol=1e-12, abs_tol=1e-12):
            self._finalize_closed_position(book_key, pos_key, price, exit_ms or int(time.time() * 1000),
                                           reason, fee, settled_stop_cid=filled_stop_cid if stop_terminal else None)
            return
        if not 0 < qty < remaining:
            raise ValueError(f"close fill {qty} exceeds remaining position {remaining} for {pos_key}")

        # Realize this portion once and keep the unallocated entry fee on the open lot.
        entry = float(pos["entry"])
        entry_fee = float(pos.get("entry_fee") or 0.0) * qty / remaining
        gross = _gross_pnl(pos["side"], entry, price, qty)
        bs["wallet"] += gross - fee
        bs["realized_pnl"] += gross - entry_fee - fee
        bs["fees_paid"] += fee
        partial = pos.setdefault("partial_exit", {"qty": 0.0, "value": 0.0, "gross": 0.0, "entry_fee": 0.0, "exit_fee": 0.0})
        partial["qty"] += qty
        partial["value"] += price * qty
        partial["gross"] += gross
        partial["entry_fee"] += entry_fee
        partial["exit_fee"] += fee
        pos["qty"] = remaining - qty
        pos["entry_fee"] = float(pos.get("entry_fee") or 0.0) - entry_fee
        pos["sl_resize_pending"] = True
        self._save()
        self.log(f"{book_key} {pos_key} partial exit ({reason}) qty={qty} price={price} remaining={pos['qty']}")
        # The old valid stop can cover the remainder while the desired tighter stop
        # is through the mark. Never start a second market close from this callback.
        sl = float(pos["sl"])
        if not filled_stop_cid and not R.sl_through_mark(pos["side"], sl, mark):
            self._arm_or_amend_sl(book_key, pos_key, pos, sl, mark, pos.get("trail_stage") or "resize_sl")

    def _finalize_closed_position(
        self,
        book_key: str,
        pos_key: str,
        exit_px: float,
        exit_ms: int,
        reason: str,
        exit_fee: float,
        *, settled_stop_cid: str | None = None,
    ) -> None:
        bs = self._state[book_key]
        pos = bs["positions"].pop(pos_key, None)
        if not pos:
            return
        sym = str(pos.get("symbol") or pos_key)
        if not self.dry_run:
            cid = pos.get("sl_cid")
            if not settled_stop_cid or settled_stop_cid != cid:
                self._retire_stop(bs, pos_key, pos, pos.get("sl_order_id"), cid)
            pending = pos.get("sl_replacement")
            if pending and pending["cid"] != settled_stop_cid:
                cid = pending["cid"]
                self._retire_stop(bs, pos_key, pos, pending.get("order_id"), cid)
        tranche = str(pos.get("tranche") or bs["book"])
        entry = float(pos["entry"])
        qty = float(pos["qty"])
        side = pos["side"]
        entry_fee = float(pos.get("entry_fee") or 0.0)
        gross = _gross_pnl(side, entry, exit_px, qty)
        net = gross - entry_fee - float(exit_fee)
        bs["wallet"] = float(bs["wallet"]) + gross - float(exit_fee)
        bs["realized_pnl"] = float(bs["realized_pnl"]) + net
        bs["fees_paid"] = float(bs["fees_paid"]) + float(exit_fee)
        partial = pos.get("partial_exit")
        if partial:
            total_qty = qty + partial["qty"]
            exit_px = (exit_px * qty + partial["value"]) / total_qty
            gross += partial["gross"]
            entry_fee += partial["entry_fee"]
            exit_fee += partial["exit_fee"]
            net = gross - entry_fee - exit_fee
            # Late entry fills can change the open lot's basis after a partial exit.
            entry = exit_px + (gross if side == "short" else -gross) / total_qty
            qty = total_qty
        bs["trade_count"] = int(bs["trade_count"]) + 1
        if net > 0:
            bs["wins"] = int(bs["wins"]) + 1
        if book_key == "b4" and tranche == "B4":
            bs["cooldowns"][f"{sym}:{side}"] = EB.b4_next_eligible(exit_ms)
        rec = {
            "trade_id": uuid.uuid4().hex,
            "time": _now_iso(),
            "book": bs["book"],
            "tranche": tranche,
            "symbol": sym,
            "side": side,
            "entry_px": entry,
            "exit_px": float(exit_px),
            "qty": qty,
            "initial_sl": pos.get("initial_sl"),
            "final_sl": pos.get("sl"),
            "gross_pnl": round(gross, 6),
            "entry_fee": round(entry_fee, 6),
            "exit_fee": round(float(exit_fee), 6),
            "net_pnl": round(net, 6),
            "reason": reason,
            "trail_stage": pos.get("trail_stage"),
            "wallet_after": round(float(bs["wallet"]), 4),
        }
        self._equity_dirty = True
        self._state.setdefault("trade_outbox", []).append(rec)
        self._save()
        self._flush_trade_outbox()
        if not self.dry_run:
            self._cancel_retired_stops(book_key)
        self.log(
            f"{tranche} CLOSED {sym} {side} {entry}->{exit_px} qty={qty} "
            f"net={net:+.2f} reason={reason} wallet={bs['wallet']:.2f}"
        )

    # -- reconciliation (runs on startup and every tick) --

    def _settle_stop_report(self, book_key, pos_key, cid, info, mark, *, retired=None):
        pos = self._state[book_key]["positions"][pos_key]
        sym = pos.get("symbol") or pos_key
        if (info.get("client_order_id") and info["client_order_id"] != cid
                or info.get("symbol") and info["symbol"] != sym):
            raise ValueError(f"unrelated stop report for {cid}")
        qty = float(info.get("filled_qty") or 0)
        previous = pos.get("stop_fills", {}).get(cid, {})
        delta = qty - previous.get("qty", 0.0)
        if delta <= R.QTY_STEP.get(sym, 0.001) * 1e-7:
            return
        value = (float(info["filled_value"]) if info.get("filled_value") is not None
                 else qty * float(info.get("avg_price") or 0))
        price = (value - previous.get("value", 0.0)) / delta
        fee = float(info["fee"]) if info.get("fee") is not None else value * DEFAULT_TAKER_FEE_EST
        if not all(math.isfinite(n) for n in (qty, price, fee)) or price <= 0:
            raise ValueError(f"unpriced stop execution {cid}")
        pos.setdefault("stop_fills", {})[cid] = {"qty": qty, "value": value, "fee": fee}
        if retired is not None:
            # This cursor and the remaining lot are committed by the same save.
            retired["accounted_qty"] = qty
            retired.pop("unsettled_fill", None)
        try:
            self._apply_exit_fill(book_key, pos_key, delta, price, fee - previous.get("fee", 0.0),
                                  mark if mark is not None else price, "sl_filled", exit_ms=info.get("updated_ms"),
                                  filled_stop_cid=cid, stop_terminal=info["status"] in ("FILLED", "CANCELLED"))
        except Exception:
            self._state = statefile.load_state(self.state_path, log=self.log)
            raise

    def _get_stop_report(self, sym: str, cid: str, *, was_triggered: bool) -> dict:
        try:
            info = self.adapter.get_order_by_cid(sym, cid)
        except Exception as ex:
            self.log(f"WARN stop lookup {cid}: {ex}")
            info = {"status": "UNKNOWN"}
        if info.get("symbol") not in (None, "", sym) or info.get("client_order_id") not in (None, "", cid):
            self.log(f"ERROR unrelated stop report for {cid}")
            info = {"status": "UNKNOWN"}
        status, qty = info.get("status"), info.get("filled_qty")
        if was_triggered and not qty and (status in ("OPEN", "NOT_FOUND", "UNKNOWN") or info.get("parent_only")):
            info = {"status": "TRIGGERED", "triggered": True}
            status, qty = "TRIGGERED", None
        value, avg = info.get("filled_value"), info.get("avg_price")
        if value is not None and (not math.isfinite(value) or value <= 0):
            info = {**info, "filled_value": None}
        unpriced = (qty or 0) > 0 and not (info.get("filled_value") or (math.isfinite(avg or 0) and (avg or 0) > 0))
        missing_qty = (qty is None and (info.get("triggered") or status in ("TRIGGERED", "FILLED", "CANCELLED"))
                       or status == "FILLED" and qty == 0)
        if not (unpriced or missing_qty):
            return info
        # A parent trigger price cannot price a fill. Read the exact order's executions.
        lookup = getattr(self.adapter, "get_market_executions", None)
        try:
            fills = lookup(sym, cid) if lookup else {}
        except Exception as ex:
            self.log(f"WARN stop execution lookup {cid}: {ex}")
            fills = {}
        if (fills and fills.get("client_order_id") == cid and fills.get("symbol") == sym
                and (fills.get("filled_qty") or 0) > 0 and (fills.get("avg_price") or 0) > 0):
            # A partial trade list alone cannot establish that the order is terminal.
            same_qty = qty is not None and math.isclose(qty, fills["filled_qty"], rel_tol=1e-12)
            return {**fills, "status": status if same_qty else "TRIGGERED", "triggered": True}
        return {"status": "UNKNOWN", "triggered": bool(self._has_trigger_evidence(info))}

    def _reconcile_stop_fills(self, marks: dict) -> dict:
        """Settle executions on old and replacement stops before applying later market fills."""
        reports = {}
        for book_key in ("e0", "b4"):
            positions = self._state[book_key]["positions"]
            for pos_key, pos in list(positions.items()):
                sym = str(pos.get("symbol") or pos_key)
                cids = [pos.get("sl_cid"), (pos.get("sl_replacement") or {}).get("cid")]
                for cid in filter(None, cids):
                    if pos_key not in positions:
                        break
                    replacement = pos.get("sl_replacement") or {}
                    was_triggered = pos.get("sl_triggered_cid") == cid
                    info = self._get_stop_report(sym, cid, was_triggered=was_triggered or
                                                 (cid == replacement.get("cid") and replacement.get("triggered", False)))
                    terminal = False
                    if cid == pos.get("sl_cid"):
                        qty = info.get("filled_qty")
                        status = info.get("status")
                        terminal = (qty is not None and (status == "CANCELLED" or status == "FILLED" and qty > 0)
                                    and not (was_triggered and info.get("parent_only"))
                                    and qty >= pos.get("stop_fills", {}).get(cid, {}).get("qty", 0))
                        if was_triggered and not terminal and status in ("OPEN", "NOT_FOUND", "CANCELLED"):
                            info = {**info, "status": "TRIGGERED"}
                        if not was_triggered and not terminal and self._has_trigger_evidence(info):
                            pos["sl_triggered_cid"] = cid
                            self._save()
                    elif cid == replacement.get("cid"):
                        self._observe_replacement(replacement, info)
                    reports[cid] = info
                    self._settle_stop_report(book_key, pos_key, cid, info, marks.get(sym))
                    if cid == pos.get("sl_triggered_cid") and terminal and pos_key in positions:
                        pos.pop("sl_triggered_cid")
                        self._save()
        return reports

    def _cancel_e0_pending(self, sym, side, pend):
        """Remove a stale entry only after its CID confirms a terminal zero fill."""
        sides = self._state["e0"]["pending"][sym]
        if self.dry_run:
            del sides[side]
            self._save()
            return
        if not pend.get("cancel_requested"):
            pend.update(cancel_requested=True, awaiting_report=True)
            self._save()
        try:
            cancelled = self.adapter.cancel_order(sym, order_id=pend.get("order_id"), client_order_id=pend["cid"])
            if cancelled.get("triggered") and not pend.get("triggered"):
                pend["triggered"] = True
                self._save()
            info = self.adapter.get_order_by_cid(sym, pend["cid"])
        except Exception as ex:
            self.log(f"WARN E0 awaiting cancellation {pend['cid']}: {ex}")
            return
        if (info.get("client_order_id") not in (None, "", pend["cid"])
                or info.get("symbol") not in (None, "", sym)):
            return
        if (info.get("status") == "CANCELLED" and info.get("filled_qty") == 0
                and not (info.get("parent_only") and pend.get("triggered"))):
            del sides[side]
        else:
            # Keep a fill observed during the cancellation race across a restart.
            if (info.get("filled_qty") or 0) > 0 and (info.get("avg_price") or 0) > 0:
                pend["execution_report"] = info
            if self._has_trigger_evidence(info):
                pend["triggered"] = True
        self._save()

    def _reconcile_e0_pending(self) -> None:
        """Transfer executed OCOs to cumulative fill tracking before side effects."""
        book = self._state["e0"]
        for sym, sides in book["pending"].items():
            reports = {}
            candidates = []
            for side, pend in list(sides.items()):
                try:
                    info = pend.get("execution_report") or self.adapter.get_order_by_cid(sym, pend["cid"])
                except Exception as ex:
                    self.log(f"WARN E0 pending lookup {pend['cid']}: {ex}")
                    info = {"status": "UNKNOWN"}
                status = info.get("status")
                qty = info.get("filled_qty")
                if (info.get("client_order_id") not in (None, "", pend["cid"])
                        or info.get("symbol") not in (None, "", sym)):
                    info, status, qty = {"status": "UNKNOWN"}, "UNKNOWN", None
                if not pend.get("triggered") and self._has_trigger_evidence(info):
                    pend["triggered"] = True
                    self._save()
                if info.get("parent_only") and pend.get("triggered") and status == "CANCELLED":
                    info, status, qty = {"status": "UNKNOWN", "triggered": True}, "UNKNOWN", None
                if (status == "CANCELLED" and qty == 0
                        or status == "NOT_FOUND" and not (pend.get("triggered") or pend.get("awaiting_report"))):
                    del sides[side]
                    self._save()
                    continue
                # Backfill missing terminal quantities or prices using trades for this CID.
                if (status in ("FILLED", "CANCELLED") or pend.get("triggered")) and (
                        qty is None or ((qty or 0) > 0 and not info.get("avg_price"))):
                    lookup = getattr(self.adapter, "get_market_executions", None)
                    try:
                        fills = lookup(sym, pend["cid"]) if lookup else {}
                    except Exception as ex:
                        self.log(f"WARN E0 execution lookup {pend['cid']}: {ex}")
                        fills = {}
                    if fills and fills.get("client_order_id") == pend["cid"] and fills.get("symbol") == sym:
                        info = {**fills, "status": status if qty == fills.get("filled_qty") else "UNKNOWN"}
                        qty = info.get("filled_qty")
                reports[side] = info
                if (math.isfinite(qty or 0) and 0 < (qty or 0) <= pend["qty"] + 1e-12
                        and math.isfinite(info.get("avg_price") or 0) and (info.get("avg_price") or 0) > 0):
                    candidates.append(side)
                    if not pend.get("execution_report"):
                        pend["execution_report"] = info
                        self._save()
                if status == "OPEN" and pend.get("cancel_requested") and not pend.get("triggered"):
                    self._cancel_e0_pending(sym, side, pend)
                    if side not in sides:
                        continue
                    if pend.get("execution_report"):
                        reports[side] = pend["execution_report"]
                        candidates.append(side)
                waiting = status != "OPEN" or bool(pend.get("triggered") or pend.get("cancel_requested"))
                if bool(pend.get("awaiting_report")) != waiting:
                    pend["awaiting_report"] = waiting
                    self._save()
            if not candidates:
                continue

            primary = min(candidates, key=lambda side: (reports[side].get("updated_ms") or math.inf, side))
            if sym in book["positions"] and book["positions"][sym].get("entry_cid") != sides[primary]["cid"]:
                primary = None
            pending = book.setdefault("market_orders", {})
            for side, pend in sides.items():
                cid = pend["cid"]
                secondary = side != primary
                pend.pop("execution_report", None)
                pending[cid] = {
                    **pend, "kind": "e0_entry", "symbol": sym, "side": side,
                    "pos_key": f"{sym}#OCO_{side}" if secondary else sym, "secondary": secondary,
                    "initial_report": reports[side], "applied_qty": 0.0, "applied_value": 0.0, "applied_fee": 0.0,
                }
            book["pending"][sym] = {}
            self._save()

    def _apply_e0_entry_fill(self, book_key, order, qty, price, fee, mark):
        book = self._state[book_key]
        sym, side, pos_key = order["symbol"], order["side"], order["pos_key"]
        pos = book["positions"].get(pos_key)
        if pos and pos.get("entry_cid") != order["cid"]:
            raise ValueError(f"E0 execution conflicts with existing lot {pos_key}")
        if pos:
            pos["entry"] = (pos["qty"] * pos["entry"] + qty * price) / (pos["qty"] + qty)
            pos["qty"] += qty
            pos["entry_fee"] += fee
            pos["hh_since_entry"] = max(pos["hh_since_entry"], price)
            pos["ll_since_entry"] = min(pos["ll_since_entry"], price)
            capped_sl = EB.apply_sl_cap(sym, side, pos["entry"], pos["struct_sl"])
            if capped_sl is not None:
                pos["initial_sl"] = capped_sl
                if R.sl_is_tighter(side, capped_sl, pos["sl"]):
                    pos["sl"] = capped_sl
        else:
            sl = EB.apply_sl_cap(sym, side, price, float(order["struct_sl"])) or order["sl"]
            pos = {
                "symbol": sym, "side": side, "entry": price, "qty": qty, "entry_fee": fee,
                "entry_cid": order["cid"], "leverage": int(order.get("leverage") or R.FIXED_LEVERAGE),
                "sl": float(sl), "initial_sl": float(sl), "struct_sl": float(order["struct_sl"]),
                "opened_ms": order["fill_ms"], "hh_since_entry": price, "ll_since_entry": price,
                "sl_cid": None, "sl_order_id": None, "trail_stage": "initial",
            }
            book["positions"][pos_key] = pos
            if order["secondary"]:
                pos.update(tranche="E0_OCO", trail_stage="oco_whipsaw",
                           market_close_retry={"reason": "oco_whipsaw", "force_market": True})
                self._pending_alerts.append({"kind": "oco_whipsaw", "symbol": sym, "side": side, "qty": qty, "entry_px": price})
        book["wallet"] -= fee
        book["fees_paid"] += fee
        if not order["secondary"]:
            pos["sl_resize_pending"] = True
        self._save()
        self.log(f"E0 FILL {pos_key} {side} qty={qty} price={price}")

    def reconcile(self, marks: dict[str, float]) -> None:
        self._flush_trade_outbox()
        if self.dry_run:
            return
        now_ms = int(time.time() * 1000)

        e0_s = self._state["e0"]
        self._reconcile_e0_pending()
        reports = self._reconcile_stop_fills(marks)
        pending_closes = set()
        for book_key in ("e0", "b4"):
            self._cancel_retired_stops(book_key)
            for order in list(self._state[book_key].get("market_orders", {}).values()):
                if order["kind"] == "close":
                    pending_closes.add((book_key, order["pos_key"]))
                order_mark = marks.get(order["symbol"])
                if order_mark is None:
                    self.log(f"WARN market order {order['cid']} skipped: missing mark for {order['symbol']}")
                    continue
                if order["kind"] == "e0_entry":
                    first = order.pop("initial_report", None)
                    if first and self._apply_market_report(book_key, order, first, order_mark):
                        continue
                    if order["secondary"] and not order.get("triggered"):
                        # An acknowledged cancellation may race a triggered child. Keep its
                        # CID until the confirmed cumulative execution has been accounted.
                        try:
                            self.adapter.cancel_order(order["symbol"], order_id=order.get("order_id"),
                                                      client_order_id=order["cid"])
                        except Exception as ex:
                            self.log(f"WARN E0 cancel {order['cid']}: {ex}")
                self._check_market_order(book_key, order, order_mark)

        # Protect all confirmed core entries after checkpointing both sides of each OCO.
        for sym, pos in list(e0_s["positions"].items()):
            if pos.get("sl_resize_pending") and not pos.get("sl_replacement") and not pos.get("tranche"):
                self._arm_or_amend_sl("e0", sym, pos, pos["sl"], marks.get(sym, pos["entry"]), pos["trail_stage"])

        # Secondary OCO lots must exit at market irrespective of price. Older
        # state can retain only the lot key after a stop displaced the exit.
        for pos_key, pos in list(e0_s["positions"].items()):
            sym = pos.get("symbol") or pos_key
            if pos.get("tranche") != "E0_OCO" and pos_key != f"{sym}#OCO_{pos['side']}":
                continue
            if not (pos.get("market_close_retry") or {}).get("force_market"):
                pos["market_close_retry"] = {"reason": "oco_whipsaw", "force_market": True}
                self._save()
            if ("e0", pos_key) not in pending_closes:
                self._submit_market_close("e0", pos_key, pos, marks.get(sym, float(pos["entry"])), "oco_whipsaw")

        # 2. Fetch current exchange positions once for sanity / orphan checks
        ex_pos_qty: dict[tuple[str, str], float] = {}
        try:
            for p in self.adapter.get_positions(self.symbols):
                key = (p["symbol"], p["side"])
                ex_pos_qty[key] = ex_pos_qty.get(key, 0.0) + float(p["qty"])
        except Exception as ex:
            self.log(f"RECONCILE position list error: {ex}")
            return

        # 3. Reconcile open positions & protective stops across E0 and B4
        for book_key in ("e0", "b4"):
            bs = self._state[book_key]
            for pos_key, pos in list(bs["positions"].items()):
                sym = str(pos.get("symbol") or pos_key)
                tranche = str(pos.get("tranche") or bs["book"])
                side = pos["side"]
                mark = marks.get(sym, float(pos["entry"]))
                sl_cid = pos.get("sl_cid")
                retry = pos.get("market_close_retry")
                closing = self._market_pending(book_key, pos_key, kind="close")
                working_sl_crossed = R.sl_through_mark(side, float(pos["sl"]), mark)
                if retry and retry.get("force_market"):
                    if not working_sl_crossed and (pos.get("sl_replacement") or pos.get("sl_resize_pending")):
                        self._arm_or_amend_sl(book_key, pos_key, pos, float(pos["sl"]), mark, "resize_sl")
                    continue
                if pos.get("sl_replacement") or (pos.get("sl_resize_pending") and not working_sl_crossed):
                    self._arm_or_amend_sl(book_key, pos_key, pos, float(pos["sl"]), mark, "resize_sl")
                    # A delayed replacement must not swallow a tighter exit signal.
                    retry = pos.get("market_close_retry")
                    if working_sl_crossed or not retry or not R.sl_through_mark(side, retry["sl"], mark):
                        continue
                if retry and not closing and (book_key, pos_key) not in pending_closes:
                    self._arm_or_amend_sl(book_key, pos_key, pos, retry["sl"], mark, retry["reason"])
                    continue
                if pos.get("sl_resize_pending") and not closing and not retry:
                    self._arm_or_amend_sl(book_key, pos_key, pos, float(pos["sl"]), mark, "resize_sl")
                    continue
                if closing or retry:
                    continue
                if sl_cid:
                    info = reports.get(sl_cid)
                    if info is None:
                        try:
                            info = self.adapter.get_order_by_cid(sym, sl_cid)
                        except Exception as ex:
                            self.log(f"WARN {tranche} {sym} SL lookup {sl_cid} failed: {ex}")
                            info = {"status": "UNKNOWN"}
                    if info.get("status") in ("OPEN", "TRIGGERED", "FILLED", "UNKNOWN"):
                        # New fills are settled by CID in _reconcile_stop_fills; UNKNOWN waits for recovery.
                        continue
                step = R.QTY_STEP.get(sym, 0.001)
                other_virt_qty = sum(
                    float(op["qty"])
                    for bk in ("e0", "b4")
                    for pk, op in self._state[bk]["positions"].items()
                    if not (bk == book_key and pk == pos_key)
                    and str(op.get("symbol") or pk) == sym
                    and op["side"] == side
                )
                if ex_pos_qty.get((sym, side), 0.0) <= other_virt_qty + step * 0.5:
                    if pos.get("entry_cid") or self._market_pending(book_key, pos_key):
                        self.log(f"ERROR {tranche} {sym} exchange flat; awaiting attributable exit")
                        continue
                    self._finalize_closed_position(book_key, pos_key, mark, now_ms, "reconciled_flat", 0.0)
                    continue
                self.log(f"{tranche} {sym} {side} missing SL; restoring protection at {pos['sl']}")
                self._arm_or_amend_sl(book_key, pos_key, pos, float(pos["sl"]), mark, "rearm_sl" if sl_cid else "recover_sl")

        # 4. Cross-check aggregate virtual qty vs exchange qty
        virt_qty: dict[tuple[str, str], float] = {}
        for book_key in ("e0", "b4"):
            for pos_key, pos in self._state[book_key]["positions"].items():
                sym = str(pos.get("symbol") or pos_key)
                key = (sym, pos["side"])
                virt_qty[key] = virt_qty.get(key, 0.0) + float(pos["qty"])
        for key in sorted(set(virt_qty) | set(ex_pos_qty)):
            vq = virt_qty.get(key, 0.0)
            eq = ex_pos_qty.get(key, 0.0)
            step = R.QTY_STEP.get(key[0], 0.001)
            if abs(vq - eq) > step * 1.5:
                self.log(f"WARN RECONCILE MISMATCH {key[0]} {key[1]}: virtual={vq:.6f} exchange={eq:.6f}")
                self._pending_alerts.append(
                    {"kind": "reconcile_mismatch", "symbol": key[0], "side": key[1], "virtual_qty": round(vq, 6), "exchange_qty": round(eq, 6)}
                )

    # -- E0 bar processing --

    def _step_e0_closed_bar(
        self,
        k1_by_sym: dict[str, list[dict[str, Any]]],
        k4_by_sym: dict[str, list[dict[str, Any]]],
        marks: dict[str, float],
        close_1h_ms: int,
    ) -> None:
        e0_s = self._state["e0"]
        dec, sizer = self._update_book_slot("e0", marks)
        slot_usdc = dec.slot_usdc
        self.log(
            f"E0 1H_EVAL close={close_1h_ms} wallet={e0_s['wallet']:.2f} "
            f"slot={slot_usdc:.2f} dd={dec.drawdown_pct*100:.1f}% brake={dec.brake_mult}x"
        )

        for sym in self.symbols:
            c1 = k1_by_sym.get(sym) or []
            c4 = k4_by_sym.get(sym) or []
            if not c1 or not c4:
                continue
            last_bar = c1[-1]
            mark = marks.get(sym, last_bar["c"])

            # A. Manage open E0 position (update extremes + 4H Chandelier)
            pos = e0_s["positions"].get(sym)
            if pos:
                pos["hh_since_entry"] = max(float(pos["hh_since_entry"]), float(last_bar["h"]))
                pos["ll_since_entry"] = min(float(pos["ll_since_entry"]), float(last_bar["l"]))
                atrs = EB.atr_wilder_series(c4[-240:], period=EB.E0_ATR_PERIOD)
                atr4 = atrs[-1] if atrs else None
                new_sl, label = EB.compute_e0_chandelier_sl(
                    sym,
                    pos["side"],
                    float(pos["sl"]),
                    float(last_bar["c"]),
                    float(pos["hh_since_entry"]),
                    float(pos["ll_since_entry"]),
                    atr4,
                )
                if new_sl is not None:
                    self._arm_or_amend_sl("e0", sym, pos, float(new_sl), mark, label)
                else:
                    self._save()
                # Ensure no stale pending orders while in position
                for side, pend in list((e0_s["pending"].get(sym) or {}).items()):
                    if not pend.get("awaiting_report"):
                        self._cancel_e0_pending(sym, side, pend)
                continue

            if self._market_symbol_pending(sym):
                continue
            # B. Flat on sym: detect compression box & sync OCO conditional entries
            ref4 = float(c4[-1]["c"])
            det = (
                EB.detect_e0_compression(sym, c1[-79:], ref4, slot_usdc=slot_usdc)
                if (len(c1) >= 16 and slot_usdc > 0.0)
                else None
            )
            wanted_sides = (det or {}).get("sides") or {}
            existing = e0_s["pending"].setdefault(sym, {})
            plan_ids = {side: f"{sym}_{side}_{plan['kind']}_{int(round(float(plan['trigger']) * 1000))}"
                        for side, plan in wanted_sides.items()}
            for side, prev in list(existing.items()):
                if side not in plan_ids or prev.get("plan_id") != plan_ids[side]:
                    self._cancel_e0_pending(sym, side, prev)
            if any(p.get("awaiting_report") for p in existing.values()):
                continue

            for side, plan in wanted_sides.items():
                if side in existing:
                    continue
                trig = float(plan["trigger"])
                pid = plan_ids[side]
                if side == "short" and mark <= trig:
                    self.log(f"E0 NO_CHASE {sym} short mark={mark} <= trig={trig}")
                    continue
                if side == "long" and mark >= trig:
                    self.log(f"E0 NO_CHASE {sym} long mark={mark} >= trig={trig}")
                    continue
                qty = float(plan["qty"])
                lev = sizer.effective_leverage(qty * trig, usable_equity=dec.usable_equity)
                cid = _cid("E0E", sym, side, int(round(trig * 100)), close_1h_ms // 1000)
                if self.dry_run:
                    self.log(
                        f"[DRY] E0 ARM {sym} {side} trig={trig} sl={plan['sl']} qty={qty} lev={lev}x cid={cid}"
                    )
                    existing[side] = {
                        "plan_id": pid,
                        "cid": cid,
                        "order_id": "dry",
                        "trigger": trig,
                        "sl": float(plan["sl"]),
                        "struct_sl": float(plan["struct_sl"]),
                        "qty": qty,
                        "leverage": lev,
                        "created_ms": close_1h_ms,
                    }
                    continue
                self._ensure_symbol_setup(sym, lev)
                res = self.adapter.place_stop_entry(sym, side, qty, trig, cid)
                if res.get("ok"):
                    existing[side] = {
                        "plan_id": pid,
                        "cid": res.get("client_order_id") or cid,
                        "order_id": res.get("order_id") or "",
                        "trigger": trig,
                        "sl": float(plan["sl"]),
                        "struct_sl": float(plan["struct_sl"]),
                        "qty": qty,
                        "leverage": lev,
                        "created_ms": close_1h_ms,
                    }
                    self.log(
                        f"E0 ARMED {sym} {side} trig={trig} sl={plan['sl']} qty={qty} lev={lev}x oid={res.get('order_id')}"
                    )
                else:
                    self.log(f"E0 ERROR place_stop_entry {sym} {side}: {res}")

        e0_s["last_1h_close_ms"] = close_1h_ms
        self._save()

    def _apply_market_entry_fill(
        self, book_key: str, order: dict[str, Any], qty: float, price: float, fee: float, mark: float,
    ) -> None:
        """Apply one newly confirmed fill to its originating B4 tranche."""
        book = self._state[book_key]
        positions = book["positions"]
        sym, side, pos_key = order["symbol"], order["side"], order["pos_key"]
        is_roll = order["kind"] == "roll"
        pos = positions.get(pos_key)
        if pos is None:
            initial_sl = EB.b4_initial_stop(sym, side, price)
            pos = {
                "symbol": sym, "side": side, "entry_cid": order["cid"],
                "tranche": f"B4_R{order['roll_index']}" if is_roll else "B4",
                "qty": qty, "entry": price, "entry_fee": fee, "leverage": order["leverage"],
                "sl": initial_sl, "initial_sl": initial_sl, "opened_ms": order["opened_ms"],
                "hh_since_entry": price, "ll_since_entry": price,
                "sl_cid": None, "sl_order_id": None, "trail_stage": "initial",
            }
            positions[pos_key] = pos
            if not is_roll:
                pos["roll_count"] = 0
        else:
            if pos.get("entry_cid") != order["cid"] or pos["side"] != side:
                raise RuntimeError(f"Market fill {order['cid']} conflicts with {pos_key}")
            old_qty = float(pos["qty"])
            pos["qty"] = old_qty + qty
            pos["entry"] = (old_qty * float(pos["entry"]) + qty * price) / pos["qty"]
            pos["entry_fee"] = float(pos["entry_fee"]) + fee
            pos["hh_since_entry"] = max(float(pos["hh_since_entry"]), price)
            pos["ll_since_entry"] = min(float(pos["ll_since_entry"]), price)
            pos["initial_sl"] = EB.b4_initial_stop(sym, side, pos["entry"])
            if R.sl_is_tighter(side, pos["initial_sl"], pos["sl"]):
                pos["sl"] = pos["initial_sl"]

        if is_roll:
            core = positions.get(sym)
            # The core can close while a rolled market order is awaiting confirmation.
            if core and (core.get("entry_cid") or core["opened_ms"]) == order["core_identity"]:
                core["roll_count"] = max(int(core.get("roll_count", 0)), order["roll_index"])
                core["last_roll_px"] = pos["entry"]
        else:
            pos["last_roll_px"] = pos["entry"]
            pos["core_init_qty"] = pos["qty"]
            pos["core_init_lev"] = round(pos["qty"] * pos["entry"] / order["equity_before"], 6)

        book["wallet"] -= fee
        book["fees_paid"] += fee
        pos["sl_resize_pending"] = True
        self._save()
        self.log(f"{pos['tranche']} ENTRY FILL {sym} {side} qty={qty} px={price} position={pos['qty']}")
        self._arm_or_amend_sl(book_key, pos_key, pos, pos["sl"], mark, pos["trail_stage"])

    # -- B4 Mo constant-leverage floating-profit rolling --

    def _maybe_b4_mo_roll(self, sym: str, marks: dict[str, float], now_ms: int) -> None:
        if not self.b4_mo_roll or self._market_symbol_pending(sym):
            return
        b4_s = self._state["b4"]
        core = b4_s["positions"].get(sym)
        if not core or str(core.get("tranche") or "B4") != "B4":
            return
        roll_cnt = int(core.get("roll_count") or 0)
        if roll_cnt >= self.b4_roll_max:
            return
        mark = float(marks.get(sym) or 0.0)
        if mark <= 0.0:
            return
        side = core["side"]
        ref_px = float(core.get("last_roll_px") or core["entry"])
        fav_move = ((mark - ref_px) / ref_px) if side == "long" else ((ref_px - mark) / ref_px)
        if fav_move < self.b4_roll_step_pct:
            return

        sym_tranches = [p for k, p in b4_s["positions"].items() if str(p.get("symbol") or k) == sym]
        sym_unrl = sum(_gross_pnl(p["side"], float(p["entry"]), mark, float(p["qty"])) for p in sym_tranches)
        if sym_unrl <= 0.0:
            return

        cur_eq = float(b4_s["wallet"]) + _book_unrealized(b4_s["positions"], marks)
        if cur_eq <= 0.0:
            return

        core_init_qty = float(core.get("core_init_qty") or core["qty"])
        core_init_lev = float(core.get("core_init_lev") or ((core_init_qty * float(core["entry"])) / max(1.0, cur_eq)))
        cur_notional = sum(float(p["qty"]) * mark for p in sym_tranches)
        avail_notional = core_init_lev * cur_eq - cur_notional
        if avail_notional <= 0.0:
            return

        raw_qty = min(core_init_qty * self.b4_roll_add_frac, avail_notional / mark)
        sl_est = EB.b4_initial_stop(sym, side, mark)

        if self.b4_roll_house_money:
            existing_worst = sum(
                _gross_pnl(p["side"], float(p["entry"]), float(p["sl"]), float(p["qty"])) - float(p.get("entry_fee") or 0.0)
                for p in sym_tranches
            )
            if existing_worst <= 0.0:
                return
            loss_per_unit = abs(mark - float(sl_est)) + mark * DEFAULT_TAKER_FEE_EST * 2.0
            if loss_per_unit <= 0.0:
                return
            raw_qty = min(raw_qty, existing_worst / loss_per_unit)

        step = R.QTY_STEP[sym]
        qty = float(R.fmt_qty(math.floor(raw_qty / step) * step, sym))
        if qty < R.MIN_QTY[sym] or (qty * mark) < R.MIN_NOTIONAL[sym]:
            return

        next_idx = roll_cnt + 1
        pos_key = f"{sym}#R{next_idx}"
        if pos_key in b4_s["positions"]:
            return
        lev = int(core.get("leverage") or R.FIXED_LEVERAGE)
        cid = _cid("B4R", sym, side, next_idx, now_ms // 1000)
        if self.dry_run:
            self.log(
                f"[DRY] B4_R{next_idx} ROLL {sym} {side} mark={mark} sl={sl_est} qty={qty} lev={lev}x cid={cid}"
            )
            return

        self._ensure_symbol_setup(sym, lev)
        self._submit_market_order("b4", {
            "kind": "roll", "cid": cid, "symbol": sym, "side": side, "qty": qty,
            "pos_key": pos_key, "leverage": lev, "opened_ms": now_ms, "roll_index": next_idx,
            "core_identity": core.get("entry_cid") or core["opened_ms"],
        }, mark)

    # -- B4 bar processing --

    def _step_b4_bars(
        self,
        k1_by_sym: dict[str, list[dict[str, Any]]],
        k4_by_sym: dict[str, list[dict[str, Any]]],
        marks: dict[str, float],
        close_1h_ms: int,
        now_ms: int,
    ) -> None:
        b4_s = self._state["b4"]

        # Always update open-position extremes from latest closed 1H bar (core + rolled tranches)
        for pos_key, pos in b4_s["positions"].items():
            sym = str(pos.get("symbol") or pos_key)
            c1 = k1_by_sym.get(sym) or []
            if c1:
                pos["hh_since_entry"] = max(float(pos["hh_since_entry"]), float(c1[-1]["h"]))
                pos["ll_since_entry"] = min(float(pos["ll_since_entry"]), float(c1[-1]["l"]))

        contexts = {sym: EB.B4MarketContext(k4_by_sym.get(sym) or []) for sym in self.symbols}
        latest_4h_close = max((ctx.c4_close_ts[-1] for ctx in contexts.values() if ctx.c4_close_ts), default=0)
        latest_1d_close = max((ctx.d1_close_ts[-1] for ctx in contexts.values() if ctx.d1_close_ts), default=0)

        # Fresh boot seeding: do not replay old historical 1D/4H bars; only act on fresh closes
        if int(b4_s["last_4h_close_ms"]) == 0:
            if (now_ms - latest_4h_close) > B4_ENTRY_MAX_DELAY_MS:
                b4_s["last_4h_close_ms"] = latest_4h_close
                b4_s["last_1d_close_ms"] = latest_1d_close
                b4_s["last_1h_close_ms"] = close_1h_ms
                self._update_book_slot("b4", marks)
                self._save()
                self.log(
                    f"B4 BOOT_SEEDED last_4h={latest_4h_close} last_1d={latest_1d_close} "
                    f"(age={(now_ms - latest_4h_close)/60000:.1f}m > 15m; waiting for next 4H close)"
                )
                return

        # 1. Complete UTC 1D close -> D1CH trailing stop update (core + rolled tranches)
        if latest_1d_close > int(b4_s["last_1d_close_ms"]):
            for pos_key, pos in list(b4_s["positions"].items()):
                sym = str(pos.get("symbol") or pos_key)
                ctx = contexts[sym]
                j = ctx.just_closed_1d(latest_1d_close)
                if j is None:
                    continue
                atr1d = ctx.atr14_1d[j]
                if atr1d is None:
                    continue
                cand = EB.b4_d1ch_sl(
                    sym,
                    pos["side"],
                    float(pos["hh_since_entry"]),
                    float(pos["ll_since_entry"]),
                    float(atr1d),
                )
                if R.sl_is_tighter(pos["side"], cand, float(pos["sl"])):
                    mark = marks.get(sym, float(pos["entry"]))
                    self._arm_or_amend_sl("b4", pos_key, pos, float(cand), mark, "D1CH")
            b4_s["last_1d_close_ms"] = latest_1d_close
            self._save()

        # 1b. Check Mo constant-leverage floating-profit roll on open core B4 positions
        if self.b4_mo_roll:
            for sym in self.symbols:
                self._maybe_b4_mo_roll(sym, marks, now_ms)

        # 2. Closed 4H bar -> DIR + PB entry check
        if latest_4h_close > int(b4_s["last_4h_close_ms"]):
            dec, sizer = self._update_book_slot("b4", marks)
            slot_usdc = dec.slot_usdc
            age_ms = now_ms - latest_4h_close
            self.log(
                f"B4 4H_EVAL close={latest_4h_close} age={age_ms/1000:.0f}s "
                f"wallet={b4_s['wallet']:.2f} slot={slot_usdc:.2f} dd={dec.drawdown_pct*100:.1f}% brake={dec.brake_mult}x"
            )
            if age_ms <= B4_ENTRY_MAX_DELAY_MS and slot_usdc > 0.0:
                for sym in self.symbols:
                    if self._market_symbol_pending(sym):
                        continue
                    if any(str(p.get("symbol") or k) == sym for k, p in b4_s["positions"].items()):
                        continue
                    ctx = contexts[sym]
                    sig = ctx.signal_b4(latest_4h_close)
                    if not sig:
                        continue
                    side = "long" if sig == 1 else "short"
                    cd_until = int(b4_s["cooldowns"].get(f"{sym}:{side}") or 0)
                    if now_ms < cd_until:
                        self.log(f"B4 COOLDOWN {sym} {side} until={cd_until}")
                        continue
                    mark = marks.get(sym)
                    if not mark or mark <= 0:
                        continue
                    sl_est = EB.b4_initial_stop(sym, side, mark)
                    sz = R.size_order(sym, mark, sl_est, slot_usdc=slot_usdc)
                    if not sz:
                        self.log(f"B4 SKIP_SIZE {sym} {side} mark={mark} sl={sl_est} slot={slot_usdc}")
                        continue
                    qty = float(sz["qty"])
                    lev = sizer.effective_leverage(qty * mark, usable_equity=dec.usable_equity)
                    cid = _cid("B4E", sym, side, latest_4h_close // 1000)
                    if self.dry_run:
                        self.log(
                            f"[DRY] B4 ENTRY {sym} {side} mark={mark} sl={sl_est} qty={qty} lev={lev}x cid={cid}"
                        )
                        continue
                    eq_before = max(1.0, float(b4_s["wallet"]) + _book_unrealized(b4_s["positions"], marks))
                    self._ensure_symbol_setup(sym, lev)
                    self._submit_market_order("b4", {
                        "kind": "entry", "cid": cid, "symbol": sym, "side": side, "qty": qty,
                        "pos_key": sym, "leverage": lev, "opened_ms": now_ms, "equity_before": eq_before,
                    }, mark)
            elif age_ms > B4_ENTRY_MAX_DELAY_MS:
                self.log(f"B4 STALE_4H_SKIP age={age_ms/60000:.1f}m > 15m")
            b4_s["last_4h_close_ms"] = latest_4h_close
            self._save()

        b4_s["last_1h_close_ms"] = close_1h_ms
        self._save()

    # -- single poll tick --

    def tick(self) -> None:
        self.tick_count += 1
        self._tick_close_attempts.clear()
        if self.adapter.backoff_remaining() > 0:
            self.log(f"BACKOFF active ({self.adapter.backoff_remaining():.1f}s remaining); skipping tick")
            return
        if not self._filters_installed:
            self.bootstrap()
            if self.adapter.backoff_remaining() > 0:
                return
        marks: dict[str, float] = {}
        for sym in self.symbols:
            marks[sym] = self.adapter.get_mark_price(sym)

        # 0. Advance local paper matching engine (if PaperAdapter)
        if hasattr(self.adapter, "on_tick"):
            self.adapter.on_tick(marks)

        # 1. Always reconcile fills & protective stops first
        self.reconcile(marks)

        # 2. Only poll klines when a new closed 1H bar can exist (avoids mid-hour rate-limit churn)
        now_ms = int(time.time() * 1000)
        last_e0_1h = int(self._state["e0"]["last_1h_close_ms"])
        last_b4_1h = int(self._state["b4"]["last_1h_close_ms"])
        min_last_1h = min(last_e0_1h, last_b4_1h)
        if min_last_1h > 0 and now_ms < (min_last_1h + EB.HOUR_MS + self._kline_stagger_ms):
            self.last_error = ""
            self._write_heartbeat(marks)
            self._emit_notifications()
            return

        # Fetch full 1H history for the first symbol directly (reused below; saves 1 redundant kline call)
        k1_first = self.adapter.get_klines(self.symbols[0], "1h", limit=100)
        if not k1_first:
            self._write_heartbeat(marks)
            return
        latest_1h_close = int(k1_first[-1]["close_t"])
        need_eval = latest_1h_close > last_e0_1h or latest_1h_close > last_b4_1h
        if need_eval:
            k1_by_sym: dict[str, list[dict[str, Any]]] = {self.symbols[0]: k1_first}
            for sym in self.symbols[1:]:
                if self._kline_pause_sec > 0:
                    time.sleep(self._kline_pause_sec)
                k1_by_sym[sym] = self.adapter.get_klines(sym, "1h", limit=100)
            if any(not k1_by_sym.get(s) for s in self.symbols):
                self._write_heartbeat(marks)
                self._emit_notifications()
                return
            common_1h_close = min(int(k1_by_sym[s][-1]["close_t"]) for s in self.symbols)
            if common_1h_close <= last_e0_1h and common_1h_close <= last_b4_1h:
                self.last_error = ""
                self._write_heartbeat(marks)
                self._emit_notifications()
                return
            latest_1h_close = common_1h_close
            k4_by_sym: dict[str, list[dict[str, Any]]] = {}
            for sym in self.symbols:
                if self._kline_pause_sec > 0:
                    time.sleep(self._kline_pause_sec)
                k4_by_sym[sym] = self.adapter.get_klines(sym, "4h", limit=300)
            # Align marks with fresh prices
            for sym in self.symbols:
                if sym not in marks and k1_by_sym[sym]:
                    marks[sym] = float(k1_by_sym[sym][-1]["c"])
            if hasattr(self.adapter, "on_closed_bar"):
                for sym in self.symbols:
                    if k1_by_sym.get(sym):
                        self.adapter.on_closed_bar(sym, k1_by_sym[sym][-1])
                self.reconcile(marks)
            if latest_1h_close > last_e0_1h:
                self._step_e0_closed_bar(k1_by_sym, k4_by_sym, marks, latest_1h_close)
            if latest_1h_close > last_b4_1h:
                self._step_b4_bars(k1_by_sym, k4_by_sym, marks, latest_1h_close, now_ms)

        self.last_error = ""
        self._write_heartbeat(marks)
        self._emit_notifications()

    def _emit_notifications(self) -> None:
        alerts = list(self._pending_alerts)
        self._pending_alerts.clear()
        if not self.enable_notify:
            return
        try:
            from bot import notify as N

            N.after_twobook_tick(
                self._state,
                instance_id=self.instance_id,
                runtime_dir=os.path.dirname(os.path.abspath(self.state_path)),
                extra_events=alerts,
            )
        except Exception as ex:
            self.log(f"WARN notify failed: {ex}")

    def run_forever(self) -> None:
        self.acquire_lock()
        try:
            self._run_forever_locked()
        finally:
            self.release_lock()

    def _run_forever_locked(self) -> None:
        def _handle(sig, _frame):
            self.log(f"SIGNAL {sig} received; shutting down cleanly")
            self._stop = True

        signal.signal(signal.SIGTERM, _handle)
        signal.signal(signal.SIGINT, _handle)
        def _fmt_sc(sc: SZ.SizingConfig) -> str:
            return str(sc.fixed_slot_usdc) if sc.mode == "fixed" else f"{sc.slot_frac*100:.0f}%"

        slot_desc = (
            _fmt_sc(self.e0_sizing_cfg)
            if self.e0_sizing_cfg == self.b4_sizing_cfg
            else f"E0:{_fmt_sc(self.e0_sizing_cfg)}/B4:{_fmt_sc(self.b4_sizing_cfg)}"
        )
        self.log(
            f"START TwoBookDaemon exchange={self.adapter.exchange_name} symbols={self.symbols} "
            f"preset={self.sizing_preset} slot_cfg={slot_desc} "
            f"b4_mo_roll={self.b4_mo_roll} init_per_book={self.init_equity_per_book} dry_run={self.dry_run}"
        )
        while not self._stop:
            try:
                self.tick()
            except Exception as ex:
                self.last_error = f"{type(ex).__name__}: {ex}"
                self.log(f"TICK ERROR: {self.last_error}")
                if isinstance(ex, PositionModeError) and not self._filters_installed:
                    raise
            for _ in range(self.poll_sec):
                if self._stop:
                    break
                time.sleep(1)


def _default_symbols_for_exchange(ex_name: str) -> tuple[str, ...]:
    if "bybit" in str(ex_name).lower():
        return ("BTCUSDT", "ETHUSDT")
    return ("BTCUSDC", "ETHUSDC")


def _runtime_paths(tag: str | None) -> dict[str, str]:
    clean = "".join(c for c in str(tag or "").strip() if c.isalnum() or c in "-_")
    prefix = f"twobook_{clean}" if clean else "twobook"
    return {
        "state": os.path.join(RUNTIME_DIR, f"{prefix}_state.json"),
        "heartbeat": os.path.join(RUNTIME_DIR, f"{prefix}_heartbeat.json"),
        "trades": os.path.join(RUNTIME_DIR, f"{prefix}_trades.jsonl"),
        "equity": os.path.join(RUNTIME_DIR, f"{prefix}_equity.jsonl"),
        "log": os.path.join(RUNTIME_DIR, f"{prefix}_daemon.log"),
        "ledger": os.path.join(RUNTIME_DIR, f"{prefix}_ledger.json"),
    }


def _print_compare(runtime_dir: str = RUNTIME_DIR) -> int:
    if not os.path.isdir(runtime_dir):
        print("No runtime directory found.")
        return 1
    files = sorted(
        f for f in os.listdir(runtime_dir)
        if f.startswith("twobook") and f.endswith("_heartbeat.json")
    )
    if not files:
        print("No twobook heartbeat files found.")
        return 1
    print(f"{'INSTANCE':<20} {'EXCHANGE':<12} {'PRESET':<14} {'ROLL':<5} {'E0_EQ':>10} {'B4_EQ':>10} {'TOT+VLT':>10} {'E0_SLOT':>8} {'B4_SLOT':>8} {'DD(E0/B4)':>12} {'TRADES':>7} {'ERR'}")
    for fn in files:
        p = os.path.join(runtime_dir, fn)
        try:
            with open(p, encoding="utf-8") as f:
                hb = json.load(f)
        except Exception:
            continue
        name = fn.replace("_heartbeat.json", "")
        e0 = hb.get("e0") or {}
        b4 = hb.get("b4") or {}
        tot_eq = (
            float(e0.get("equity") or 0)
            + float(b4.get("equity") or 0)
            + float(e0.get("vault") or 0)
            + float(b4.get("vault") or 0)
        )
        dd_txt = f"{float(e0.get('dd_pct') or 0)*100:.1f}%/{float(b4.get('dd_pct') or 0)*100:.1f}%"
        tr_txt = f"{int(e0.get('trades') or 0)}+{int(b4.get('trades') or 0)}"
        roll_txt = "on" if hb.get("b4_mo_roll") else "off"
        print(
            f"{name:<20} {str(hb.get('exchange') or ''):<12} {str(hb.get('sizing_preset') or ''):<14} {roll_txt:<5} "
            f"{float(e0.get('equity') or 0):10.2f} {float(b4.get('equity') or 0):10.2f} {tot_eq:10.2f} "
            f"{float(e0.get('slot_usdc') or 0):8.0f} {float(b4.get('slot_usdc') or 0):8.0f} "
            f"{dd_txt:>12} {tr_txt:>7} {hb.get('last_error') or 'ok'}"
        )
    return 0


def _print_status(state_path: str, heartbeat_path: str) -> int:
    if os.path.exists(heartbeat_path):
        with open(heartbeat_path, encoding="utf-8") as f:
            hb = json.load(f)
        print(json.dumps(hb, indent=2, ensure_ascii=False))
        return 0
    if os.path.exists(state_path) or os.path.exists(statefile.bak_path(state_path)):
        st = statefile.load_state(state_path)
        print(json.dumps(st, indent=2, ensure_ascii=False))
        return 0
    print(f"No heartbeat ({heartbeat_path}) or state ({state_path}) found yet.")
    return 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="E0 + B4 two-book forward-testing daemon (Bybit / Binance / Paper)")
    p.add_argument("--env-file", default=None, help="Path to .env file (default config/.env)")
    p.add_argument("--tag", default=None, help="Instance tag for isolated runtime files (e.g. paper5)")
    p.add_argument("--paper", action="store_true", help="Paper-only shadow mode (public market data, local ledger, zero exchange orders)")
    p.add_argument(
        "--sizing-preset",
        choices=("fixed", "conservative", "balanced", "aggressive", "aggressive_v2"),
        default=None,
        help="Override TWOBOOK_SIZING_PRESET (fixed, conservative, balanced=Scheme5, aggressive=Scheme7Base, aggressive_v2=Scheme7Upgraded)",
    )
    p.add_argument("--slot-usdc", type=float, default=None, help="Fixed slot margin USDC when sizing-preset=fixed (e.g. 1000 or 5000)")
    p.add_argument("--init-equity", type=float, default=None, help="Override initial virtual equity per book (default 10000)")
    p.add_argument(
        "--b4-mo-roll",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable/disable B4 Mo constant-leverage floating-profit rolling (+10%% move, +25%% isolated add-on, max 2 rolls); overrides TWOBOOK_B4_MO_ROLL",
    )
    p.add_argument(
        "--b4-roll-hm",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable/disable house-money guard (prior D1CH SL locked profit covers add-on SL) when --b4-mo-roll is enabled; overrides TWOBOOK_B4_ROLL_HM",
    )
    p.add_argument("--once", action="store_true", help="Run a single reconciliation + bar evaluation tick and exit")
    p.add_argument("--dry-run", action="store_true", help="Read market data without placing orders (default runtime tag: dryrun)")
    p.add_argument("--status", action="store_true", help="Print current heartbeat/state summary and exit")
    p.add_argument("--compare", action="store_true", help="Compare all running twobook instances side-by-side and exit")
    p.add_argument("--poll-sec", type=int, default=None, help="Poll interval seconds (default 15)")
    p.add_argument("--state-path", default=None, help="Override state file path")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.compare:
        return _print_compare(RUNTIME_DIR)
    env = EX.load_dotenv(args.env_file)
    dry_run = bool(args.dry_run) or str(env.get("TWOBOOK_DRY_RUN") or "0").lower() in ("1", "true", "yes")
    paths = _runtime_paths(args.tag or ("dryrun" if dry_run else None))
    state_path = args.state_path or paths["state"]
    hb_path = paths["heartbeat"]
    if args.status:
        return _print_status(state_path, hb_path)

    paper_mode = bool(args.paper) or str(env.get("TWOBOOK_PAPER") or "0").lower() in ("1", "true", "yes")
    EX.validate_trade_target(env, paper=paper_mode, dry_run=dry_run)
    adapter = EX.build_adapter(env, paper=paper_mode, dry_run=dry_run, ledger_path=paths["ledger"])
    raw_syms = env.get("TWOBOOK_SYMBOLS") or ""
    symbols = tuple(s.strip().upper() for s in raw_syms.split(",") if s.strip()) or _default_symbols_for_exchange(
        adapter.exchange_name
    )
    preset = args.sizing_preset or env.get("TWOBOOK_SIZING_PRESET") or "aggressive_v2"
    init_eq = float(args.init_equity if args.init_equity is not None else (env.get("TWOBOOK_INIT_EQUITY_PER_BOOK") or DEFAULT_INIT_EQUITY_PER_BOOK))
    poll_sec = args.poll_sec or int(env.get("TWOBOOK_POLL_SEC") or DEFAULT_POLL_SEC)
    env_mo_roll = str(env.get("TWOBOOK_B4_MO_ROLL") or "0").lower() in ("1", "true", "yes")
    env_roll_hm = str(env.get("TWOBOOK_B4_ROLL_HM") or "0").lower() in ("1", "true", "yes")
    strict_bal = str(env.get("TWOBOOK_STRICT_BALANCE") or "0").lower() in ("1", "true", "yes")
    notify_paper = str(env.get("TWOBOOK_NOTIFY_PAPER") or "0").lower() in ("1", "true", "yes")
    enable_notify = (not dry_run) and ((not paper_mode) or notify_paper)
    b4_mo_roll = env_mo_roll if args.b4_mo_roll is None else bool(args.b4_mo_roll)
    b4_roll_hm = env_roll_hm if args.b4_roll_hm is None else bool(args.b4_roll_hm)

    daemon = TwoBookDaemon(
        adapter,
        symbols=symbols,
        sizing_preset=preset,
        fixed_slot_usdc=args.slot_usdc,
        init_equity_per_book=init_eq,
        state_path=state_path,
        heartbeat_path=hb_path,
        trades_path=paths["trades"],
        equity_path=paths["equity"],
        log_path=paths["log"],
        dry_run=dry_run,
        poll_sec=poll_sec,
        b4_mo_roll=b4_mo_roll,
        b4_roll_house_money=b4_roll_hm,
        strict_balance=strict_bal,
        enable_notify=enable_notify,
    )
    if args.once:
        daemon.acquire_lock()
        try:
            daemon.tick()
        finally:
            daemon.release_lock()
        return 0
    daemon.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

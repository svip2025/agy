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
from typing import Any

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
        self.started_at = time.time()
        self.tick_count = 0
        self.last_error = ""
        self._stop = False
        self._filters_installed = False
        # Deterministic per-instance slot + jitter (3..19s past 1H close) so multi-instance VPS daemons never collide
        inst_hash = int(hashlib.md5(os.path.basename(self.state_path).encode("utf-8")).hexdigest()[:8], 16)
        self._kline_stagger_ms = (inst_hash % 5) * 3_500 + random.randint(2_500, 4_500)
        self._kline_pause_sec = 0.25
        self._state = self._load_or_init_state()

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

    def _append_trade(self, row: dict[str, Any]) -> None:
        self._equity_dirty = True
        try:
            ensure_parent(self.trades_path)
            with open(self.trades_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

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

    def bootstrap(self) -> None:
        if self._filters_installed:
            return
        filters = self.adapter.fetch_symbol_filters(self.symbols)
        EX.install_symbol_filters(filters)
        self._filters_installed = True
        desc = ", ".join(
            f"{s}(tick={f.tick},step={f.step},w={f.compress_width})" for s, f in filters.items()
        )
        self.log(f"BOOTSTRAP exchange={self.adapter.exchange_name} dry_run={self.dry_run} filters=[{desc}]")
        if not self.dry_run:
            for sym in self.symbols:
                res = self.adapter.ensure_symbol_setup(sym, R.FIXED_LEVERAGE)
                self.log(f"SETUP {sym}: {res}")
            try:
                bal = self.adapter.get_wallet_balance()
                self.log(
                    f"ACCOUNT {bal['coin']} wallet={bal['wallet']:.2f} equity={bal['equity']:.2f} "
                    f"(allocated virtual: E0={self._state['e0']['wallet']:.2f}, B4={self._state['b4']['wallet']:.2f})"
                )
            except Exception as ex:
                self.log(f"ACCOUNT wallet check warning: {ex}")

    # -- protective SL management (strict place-new-before-cancel-old) --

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
        sym = str(pos.get("symbol") or pos_key)
        tranche = str(pos.get("tranche") or bs["book"])
        side = pos["side"]
        qty = float(pos["qty"])
        # If mark already crossed new_sl, close immediately via market order
        if R.sl_through_mark(side, new_sl, mark):
            self.log(f"{tranche} {sym} {side} SL_THROUGH_MARK sl={new_sl} mark={mark} -> MARKET CLOSE ({reason})")
            if self.dry_run:
                self._finalize_closed_position(book_key, pos_key, mark, int(time.time() * 1000), f"dry_{reason}_market", 0.0)
                return True
            old_oid = pos.get("sl_order_id")
            old_cid = pos.get("sl_cid")
            bs["sl_seq"] = int(bs.get("sl_seq") or 0) + 1
            cid = _cid(f"{bs['book']}X", sym, side, bs["sl_seq"], int(time.time()) % 100000)
            r = self.adapter.close_position_market(sym, side, qty, cid)
            if r.get("ok"):
                if old_oid or old_cid:
                    self.adapter.cancel_order(sym, order_id=old_oid, client_order_id=old_cid)
                info = self.adapter.get_order_by_cid(sym, cid)
                fill_px = float(info.get("avg_price") or mark)
                fee = float(info.get("fee") or (qty * fill_px * DEFAULT_TAKER_FEE_EST))
                self._finalize_closed_position(book_key, pos_key, fill_px, int(time.time() * 1000), f"{reason}_market", fee)
                return True
            self.log(f"{tranche} {sym} ERROR market close failed: {r}")
            return False

        bs["sl_seq"] = int(bs.get("sl_seq") or 0) + 1
        new_cid = _cid(f"{bs['book']}S", sym, side, bs["sl_seq"], int(round(new_sl * 100)))
        old_oid = pos.get("sl_order_id")
        old_cid = pos.get("sl_cid")
        old_sl = pos.get("sl")

        if self.dry_run:
            self.log(f"[DRY] {tranche} {sym} {side} SL {old_sl} -> {new_sl} ({reason}) cid={new_cid}")
            pos["sl"] = float(new_sl)
            pos["sl_cid"] = new_cid
            pos["sl_order_id"] = "dry"
            pos["trail_stage"] = reason
            self._save()
            return True

        # STRICT ORDER: place new SL FIRST; only cancel old SL after new SL succeeds.
        placed = self.adapter.place_reduce_stop(sym, side, qty, new_sl, new_cid)
        if not placed.get("ok"):
            self.log(f"{tranche} {sym} ERROR place_reduce_stop failed (keeping old SL {old_sl}): {placed}")
            return False
        new_oid = placed.get("order_id") or ""
        if (old_oid or old_cid) and old_cid != new_cid:
            cres = self.adapter.cancel_order(sym, order_id=old_oid, client_order_id=old_cid)
            if not cres.get("ok"):
                self.log(f"{tranche} {sym} WARN cancel old SL ({old_oid}/{old_cid}) returned: {cres}")
        pos["sl"] = float(new_sl)
        pos["sl_cid"] = placed.get("client_order_id") or new_cid
        pos["sl_order_id"] = new_oid
        pos["trail_stage"] = reason
        self._save()
        self.log(f"{tranche} {sym} {side} SL armed {old_sl} -> {new_sl} ({reason}) oid={new_oid}")
        return True

    def _finalize_closed_position(
        self,
        book_key: str,
        pos_key: str,
        exit_px: float,
        exit_ms: int,
        reason: str,
        exit_fee: float,
    ) -> None:
        bs = self._state[book_key]
        pos = bs["positions"].pop(pos_key, None)
        if not pos:
            return
        sym = str(pos.get("symbol") or pos_key)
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
        bs["trade_count"] = int(bs["trade_count"]) + 1
        if net > 0:
            bs["wins"] = int(bs["wins"]) + 1
        if book_key == "b4" and tranche == "B4":
            bs["cooldowns"][f"{sym}:{side}"] = EB.b4_next_eligible(exit_ms)
        rec = {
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
        self._append_trade(rec)
        self._save()
        self.log(
            f"{tranche} CLOSED {sym} {side} {entry}->{exit_px} qty={qty} "
            f"net={net:+.2f} reason={reason} wallet={bs['wallet']:.2f}"
        )

    # -- reconciliation (runs on startup and every tick) --

    def reconcile(self, marks: dict[str, float]) -> None:
        if self.dry_run:
            return
        now_ms = int(time.time() * 1000)

        # 1. Reconcile E0 pending OCO entry orders
        e0_s = self._state["e0"]
        for sym in list(e0_s["pending"].keys()):
            sides = dict(e0_s["pending"].get(sym) or {})
            if not sides:
                continue
            filled_side = None
            filled_info = None
            for side, pend in list(sides.items()):
                info = self.adapter.get_order_by_cid(sym, pend["cid"])
                st = info.get("status")
                if st == "FILLED":
                    filled_side = side
                    filled_info = info
                    break
                if st in ("CANCELLED", "NOT_FOUND"):
                    self.log(f"E0 pending {sym} {side} cid={pend['cid']} became {st}; removing")
                    sides.pop(side, None)
                    e0_s["pending"][sym] = sides
                    self._save()
            if filled_side and filled_info:
                pend = sides[filled_side]
                # Cancel opposite OCO side immediately
                for opp_side, opp in sides.items():
                    if opp_side != filled_side:
                        self.adapter.cancel_order(sym, order_id=opp.get("order_id"), client_order_id=opp.get("cid"))
                        self.log(f"E0 OCO cancelled opposite {sym} {opp_side} cid={opp.get('cid')}")
                e0_s["pending"][sym] = {}
                fill_px = float(filled_info.get("avg_price") or pend["trigger"])
                qty = float(filled_info.get("filled_qty") or pend["qty"])
                fee = float(filled_info.get("fee") or (qty * fill_px * DEFAULT_TAKER_FEE_EST))
                sl = EB.apply_sl_cap(sym, filled_side, fill_px, float(pend["struct_sl"])) or float(pend["sl"])
                e0_s["wallet"] = float(e0_s["wallet"]) - fee
                e0_s["fees_paid"] = float(e0_s["fees_paid"]) + fee
                pos = {
                    "symbol": sym,
                    "side": filled_side,
                    "entry": fill_px,
                    "qty": qty,
                    "leverage": int(pend.get("leverage") or R.FIXED_LEVERAGE),
                    "sl": float(sl),
                    "initial_sl": float(sl),
                    "struct_sl": float(pend["struct_sl"]),
                    "opened_ms": int(filled_info.get("updated_ms") or now_ms),
                    "entry_fee": fee,
                    "hh_since_entry": fill_px,
                    "ll_since_entry": fill_px,
                    "sl_cid": None,
                    "sl_order_id": None,
                    "trail_stage": "initial",
                }
                e0_s["positions"][sym] = pos
                self._save()
                self.log(f"E0 FILLED {sym} {filled_side} px={fill_px} qty={qty} initial_sl={sl}")
                mark = marks.get(sym, fill_px)
                self._arm_or_amend_sl("e0", sym, pos, float(sl), mark, "initial")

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
                if sl_cid:
                    info = self.adapter.get_order_by_cid(sym, sl_cid)
                    st = info.get("status")
                    if st == "FILLED":
                        exit_px = float(info.get("avg_price") or pos["sl"])
                        exit_fee = float(info.get("fee") or (float(pos["qty"]) * exit_px * DEFAULT_TAKER_FEE_EST))
                        exit_ms = int(info.get("updated_ms") or now_ms)
                        self._finalize_closed_position(book_key, pos_key, exit_px, exit_ms, "sl_filled", exit_fee)
                        continue
                    if st == "OPEN":
                        continue
                    # CANCELLED or NOT_FOUND -> check if exchange still holds position
                    if ex_pos_qty.get((sym, side), 0.0) <= 0.0:
                        self.log(f"{tranche} {sym} {side} SL {sl_cid} is {st} and exchange pos=0 -> reconciling closed")
                        self._finalize_closed_position(book_key, pos_key, mark, now_ms, "reconciled_flat", 0.0)
                        continue
                    self.log(f"{tranche} {sym} {side} MISSING SL ({st}) while pos open -> re-arming SL={pos['sl']}")
                    self._arm_or_amend_sl(book_key, pos_key, pos, float(pos["sl"]), mark, "rearm_sl")
                else:
                    if ex_pos_qty.get((sym, side), 0.0) <= 0.0:
                        self.log(f"{tranche} {sym} {side} has no SL and exchange pos=0 -> reconciling closed")
                        self._finalize_closed_position(book_key, pos_key, mark, now_ms, "reconciled_flat", 0.0)
                        continue
                    self.log(f"{tranche} {sym} {side} UNPROTECTED position detected -> arming SL={pos['sl']}")
                    self._arm_or_amend_sl(book_key, pos_key, pos, float(pos["sl"]), mark, "recover_sl")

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
                if e0_s["pending"].get(sym):
                    for s_side, pend in list(e0_s["pending"][sym].items()):
                        if not self.dry_run:
                            self.adapter.cancel_order(sym, order_id=pend.get("order_id"), client_order_id=pend.get("cid"))
                    e0_s["pending"][sym] = {}
                    self._save()
                continue

            # B. Flat on sym: detect compression box & sync OCO conditional entries
            ref4 = float(c4[-1]["c"])
            det = (
                EB.detect_e0_compression(sym, c1[-79:], ref4, slot_usdc=slot_usdc)
                if (len(c1) >= 16 and slot_usdc > 0.0)
                else None
            )
            wanted_sides = (det or {}).get("sides") or {}
            existing = dict(e0_s["pending"].get(sym) or {})
            kept: dict[str, dict[str, Any]] = {}

            for side, plan in wanted_sides.items():
                trig = float(plan["trigger"])
                pid = f"{sym}_{side}_{plan['kind']}_{int(round(trig * 1000))}"
                prev = existing.get(side)
                if prev and prev.get("plan_id") == pid:
                    kept[side] = prev
                    continue
                if side == "short" and mark <= trig:
                    self.log(f"E0 NO_CHASE {sym} short mark={mark} <= trig={trig}")
                    continue
                if side == "long" and mark >= trig:
                    self.log(f"E0 NO_CHASE {sym} long mark={mark} >= trig={trig}")
                    continue
                # Cancel old different order on same side before placing replacement
                if prev and not self.dry_run:
                    self.adapter.cancel_order(sym, order_id=prev.get("order_id"), client_order_id=prev.get("cid"))
                qty = float(plan["qty"])
                lev = sizer.effective_leverage(qty * trig, usable_equity=dec.usable_equity)
                cid = _cid("E0E", sym, side, int(round(trig * 100)), close_1h_ms // 1000)
                if self.dry_run:
                    self.log(
                        f"[DRY] E0 ARM {sym} {side} trig={trig} sl={plan['sl']} qty={qty} lev={lev}x cid={cid}"
                    )
                    kept[side] = {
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
                self.adapter.ensure_symbol_setup(sym, lev)
                res = self.adapter.place_stop_entry(sym, side, qty, trig, cid)
                if res.get("ok"):
                    kept[side] = {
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

            # Cancel orphaned pending sides no longer in wanted_sides
            for side, prev in existing.items():
                if side not in kept:
                    if not self.dry_run:
                        self.adapter.cancel_order(sym, order_id=prev.get("order_id"), client_order_id=prev.get("cid"))
                    self.log(f"E0 ORPHAN_CANCEL {sym} {side} cid={prev.get('cid')}")
            e0_s["pending"][sym] = kept

        e0_s["last_1h_close_ms"] = close_1h_ms
        self._save()

    # -- B4 Mo constant-leverage floating-profit rolling --

    def _maybe_b4_mo_roll(self, sym: str, marks: dict[str, float], now_ms: int) -> None:
        if not self.b4_mo_roll:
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

        self.adapter.ensure_symbol_setup(sym, lev)
        res = self.adapter.place_market_entry(sym, side, qty, cid)
        if not res.get("ok"):
            self.log(f"B4_R{next_idx} ERROR place_market_entry {sym} {side}: {res}")
            return

        fill_px = mark
        fill_qty = qty
        entry_fee = qty * mark * DEFAULT_TAKER_FEE_EST
        for _ in range(3):
            info = self.adapter.get_order_by_cid(sym, cid)
            if info.get("status") == "FILLED" and float(info.get("avg_price") or 0) > 0:
                fill_px = float(info["avg_price"])
                fill_qty = float(info.get("filled_qty") or qty)
                entry_fee = float(info.get("fee") or (fill_qty * fill_px * DEFAULT_TAKER_FEE_EST))
                break
            time.sleep(0.5)

        sl_exact = EB.b4_initial_stop(sym, side, fill_px)
        b4_s["wallet"] = float(b4_s["wallet"]) - entry_fee
        b4_s["fees_paid"] = float(b4_s["fees_paid"]) + entry_fee
        roll_pos = {
            "symbol": sym,
            "tranche": f"B4_R{next_idx}",
            "side": side,
            "entry": fill_px,
            "qty": fill_qty,
            "leverage": lev,
            "sl": float(sl_exact),
            "initial_sl": float(sl_exact),
            "opened_ms": now_ms,
            "entry_fee": entry_fee,
            "hh_since_entry": fill_px,
            "ll_since_entry": fill_px,
            "sl_cid": None,
            "sl_order_id": None,
            "trail_stage": "initial",
        }
        b4_s["positions"][pos_key] = roll_pos
        core["roll_count"] = next_idx
        core["last_roll_px"] = fill_px
        self._save()
        self.log(
            f"B4_R{next_idx} ROLLED {sym} {side} px={fill_px} qty={fill_qty} sl={sl_exact} "
            f"(fav={fav_move*100:.1f}% init_lev={core_init_lev:.2f}x)"
        )
        self._arm_or_amend_sl("b4", pos_key, roll_pos, float(sl_exact), marks.get(sym, fill_px), "initial")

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
                    self.adapter.ensure_symbol_setup(sym, lev)
                    res = self.adapter.place_market_entry(sym, side, qty, cid)
                    if not res.get("ok"):
                        self.log(f"B4 ERROR place_market_entry {sym} {side}: {res}")
                        continue
                    # Fetch exact fill price & fee (retry briefly if exchange lags a few hundred ms)
                    fill_px = mark
                    fill_qty = qty
                    entry_fee = qty * mark * DEFAULT_TAKER_FEE_EST
                    for _ in range(3):
                        info = self.adapter.get_order_by_cid(sym, cid)
                        if info.get("status") == "FILLED" and float(info.get("avg_price") or 0) > 0:
                            fill_px = float(info["avg_price"])
                            fill_qty = float(info.get("filled_qty") or qty)
                            entry_fee = float(info.get("fee") or (fill_qty * fill_px * DEFAULT_TAKER_FEE_EST))
                            break
                        time.sleep(0.5)
                    sl_exact = EB.b4_initial_stop(sym, side, fill_px)
                    b4_s["wallet"] = float(b4_s["wallet"]) - entry_fee
                    b4_s["fees_paid"] = float(b4_s["fees_paid"]) + entry_fee
                    pos = {
                        "symbol": sym,
                        "tranche": "B4",
                        "side": side,
                        "entry": fill_px,
                        "qty": fill_qty,
                        "leverage": lev,
                        "sl": float(sl_exact),
                        "initial_sl": float(sl_exact),
                        "opened_ms": now_ms,
                        "entry_fee": entry_fee,
                        "hh_since_entry": fill_px,
                        "ll_since_entry": fill_px,
                        "sl_cid": None,
                        "sl_order_id": None,
                        "trail_stage": "initial",
                        "core_init_qty": fill_qty,
                        "core_init_lev": round((fill_qty * fill_px) / eq_before, 6),
                        "last_roll_px": fill_px,
                        "roll_count": 0,
                    }
                    b4_s["positions"][sym] = pos
                    self._save()
                    self.log(f"B4 ENTERED {sym} {side} px={fill_px} qty={fill_qty} sl={sl_exact} lev={lev}x")
                    self._arm_or_amend_sl("b4", sym, pos, float(sl_exact), marks.get(sym, fill_px), "initial")
            elif age_ms > B4_ENTRY_MAX_DELAY_MS:
                self.log(f"B4 STALE_4H_SKIP age={age_ms/60000:.1f}m > 15m")
            b4_s["last_4h_close_ms"] = latest_4h_close
            self._save()

        b4_s["last_1h_close_ms"] = close_1h_ms
        self._save()

    # -- single poll tick --

    def tick(self) -> None:
        self.tick_count += 1
        self.bootstrap()
        if self.adapter.backoff_remaining() > 0:
            self.log(f"BACKOFF active ({self.adapter.backoff_remaining():.1f}s remaining); skipping tick")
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

    def run_forever(self) -> None:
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
    p.add_argument("--dry-run", action="store_true", help="Read live market data and log actions without placing orders")
    p.add_argument("--status", action="store_true", help="Print current heartbeat/state summary and exit")
    p.add_argument("--compare", action="store_true", help="Compare all running twobook instances side-by-side and exit")
    p.add_argument("--poll-sec", type=int, default=None, help="Poll interval seconds (default 15)")
    p.add_argument("--state-path", default=None, help="Override state file path")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.compare:
        return _print_compare(RUNTIME_DIR)
    paths = _runtime_paths(args.tag)
    state_path = args.state_path or paths["state"]
    hb_path = paths["heartbeat"]
    if args.status:
        return _print_status(state_path, hb_path)

    env = EX.load_dotenv(args.env_file)
    paper_mode = bool(args.paper) or str(env.get("TWOBOOK_PAPER") or "0").lower() in ("1", "true", "yes")
    adapter = EX.build_adapter(env, paper=paper_mode, ledger_path=paths["ledger"])
    raw_syms = env.get("TWOBOOK_SYMBOLS") or ""
    symbols = tuple(s.strip().upper() for s in raw_syms.split(",") if s.strip()) or _default_symbols_for_exchange(
        adapter.exchange_name
    )
    preset = args.sizing_preset or env.get("TWOBOOK_SIZING_PRESET") or "aggressive_v2"
    init_eq = float(args.init_equity if args.init_equity is not None else (env.get("TWOBOOK_INIT_EQUITY_PER_BOOK") or DEFAULT_INIT_EQUITY_PER_BOOK))
    poll_sec = args.poll_sec or int(env.get("TWOBOOK_POLL_SEC") or DEFAULT_POLL_SEC)
    dry_run = bool(args.dry_run) or str(env.get("TWOBOOK_DRY_RUN") or "0").lower() in ("1", "true", "yes")
    env_mo_roll = str(env.get("TWOBOOK_B4_MO_ROLL") or "0").lower() in ("1", "true", "yes")
    env_roll_hm = str(env.get("TWOBOOK_B4_ROLL_HM") or "0").lower() in ("1", "true", "yes")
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
    )
    if args.once:
        daemon.tick()
        return 0
    daemon.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

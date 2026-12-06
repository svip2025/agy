"""Offline unit tests for bot/exchange.py (Bybit & Binance) and bot/twobook_daemon.py."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest

from bot import e0_b4 as EB
from bot import exchange as EX
from bot import rules as R
from bot import statefile
from bot import twobook_daemon as TD


class FakeAdapter:
    """In-memory deterministic exchange stub for testing TwoBookDaemon."""

    exchange_name = "bybit"

    def __init__(self, k1_map, k4_map, marks):
        self.k1_map = k1_map
        self.k4_map = k4_map
        self.marks = dict(marks)
        self.orders: dict[str, dict] = {}
        self.positions_list: list[dict] = []
        self.calls: list[tuple] = []
        self.fail_next_reduce_stop = False
        self._oid = 100

    def backoff_remaining(self):
        return 0.0

    def fetch_symbol_filters(self, symbols):
        return {
            s: EX.ExchangeFilter(
                symbol=s,
                tick=0.1 if "BTC" in s else 0.01,
                step=0.001 if "BTC" in s else 0.01,
                min_qty=0.001 if "BTC" in s else 0.01,
                min_notional=5.0,
                compress_width=0.0090 if "BTC" in s else 0.0130,
                settle_coin="USDT",
            )
            for s in symbols
        }

    def ensure_symbol_setup(self, sym, leverage, hedge_mode=None):
        self.calls.append(("setup", sym, leverage))
        return {"symbol": sym, "leverage": leverage}

    def get_wallet_balance(self, coin=None):
        return {"coin": "USDT", "wallet": 50_000.0, "equity": 50_000.0, "available": 50_000.0}

    def get_klines(self, sym, interval, limit=200):
        self.calls.append(("get_klines", sym, interval, limit))
        src = self.k1_map[sym] if interval == "1h" else self.k4_map[sym]
        return list(src[-limit:])

    def get_mark_price(self, sym):
        return float(self.marks[sym])

    def get_positions(self, symbols=None):
        return list(self.positions_list)

    def get_order_by_cid(self, sym, cid):
        o = self.orders.get(cid)
        return dict(o) if o else {"status": "NOT_FOUND", "client_order_id": cid}

    def place_stop_entry(self, sym, pos_side, qty, trigger_px, cid):
        self._oid += 1
        oid = str(self._oid)
        self.calls.append(("place_stop_entry", sym, pos_side, qty, trigger_px, cid))
        self.orders[cid] = {
            "status": "OPEN",
            "order_id": oid,
            "client_order_id": cid,
            "symbol": sym,
            "side": pos_side,
            "qty": qty,
            "trigger_price": trigger_px,
        }
        return {"ok": True, "order_id": oid, "client_order_id": cid}

    def place_market_entry(self, sym, pos_side, qty, cid):
        self._oid += 1
        oid = str(self._oid)
        px = self.marks[sym]
        self.calls.append(("place_market_entry", sym, pos_side, qty, cid))
        self.orders[cid] = {
            "status": "FILLED",
            "order_id": oid,
            "client_order_id": cid,
            "symbol": sym,
            "filled_qty": qty,
            "avg_price": px,
            "fee": qty * px * 0.0004,
            "updated_ms": int(time.time() * 1000),
        }
        self.positions_list.append({"symbol": sym, "side": pos_side, "qty": qty, "entry": px})
        return {"ok": True, "order_id": oid, "client_order_id": cid}

    def place_reduce_stop(self, sym, pos_side, qty, stop_px, cid):
        self.calls.append(("place_reduce_stop", sym, pos_side, qty, stop_px, cid))
        if self.fail_next_reduce_stop:
            self.fail_next_reduce_stop = False
            return {"ok": False, "error": {"retCode": 10001, "retMsg": "simulated fail"}}
        self._oid += 1
        oid = str(self._oid)
        self.orders[cid] = {
            "status": "OPEN",
            "order_id": oid,
            "client_order_id": cid,
            "symbol": sym,
            "qty": qty,
            "trigger_price": stop_px,
            "reduce_only": True,
        }
        return {"ok": True, "order_id": oid, "client_order_id": cid}

    def close_position_market(self, sym, pos_side, qty, cid):
        self._oid += 1
        oid = str(self._oid)
        px = self.marks[sym]
        self.calls.append(("close_position_market", sym, pos_side, qty, cid))
        self.orders[cid] = {
            "status": "FILLED",
            "order_id": oid,
            "client_order_id": cid,
            "filled_qty": qty,
            "avg_price": px,
            "fee": qty * px * 0.0004,
            "updated_ms": int(time.time() * 1000),
        }
        self.positions_list = [p for p in self.positions_list if not (p["symbol"] == sym and p["side"] == pos_side)]
        return {"ok": True, "order_id": oid, "client_order_id": cid}

    def cancel_order(self, sym, *, order_id=None, client_order_id=None):
        self.calls.append(("cancel_order", sym, order_id, client_order_id))
        for cid, o in self.orders.items():
            if (order_id and o.get("order_id") == order_id) or (client_order_id and cid == client_order_id):
                o["status"] = "CANCELLED"
        return {"ok": True}


class TestBybitAndFactory(unittest.TestCase):
    def setUp(self):
        self._orig = (dict(R.TICK), dict(R.QTY_STEP), dict(R.MIN_QTY), dict(R.MIN_NOTIONAL), dict(R.COMPRESS_MAX_WIDTH), R.SYMBOLS)

    def tearDown(self):
        R.TICK.clear(); R.TICK.update(self._orig[0])
        R.QTY_STEP.clear(); R.QTY_STEP.update(self._orig[1])
        R.MIN_QTY.clear(); R.MIN_QTY.update(self._orig[2])
        R.MIN_NOTIONAL.clear(); R.MIN_NOTIONAL.update(self._orig[3])
        R.COMPRESS_MAX_WIDTH.clear(); R.COMPRESS_MAX_WIDTH.update(self._orig[4])
        R.SYMBOLS = self._orig[5]

    def test_bybit_v5_hmac_and_payloads(self):
        ad = EX.BybitAdapter("KEY123", "SEC456", hedge_mode=True)
        expected = hmac.new(b"SEC456", b"1700000000000KEY12310000category=linear", hashlib.sha256).hexdigest()
        self.assertEqual(ad._sign_v5("1700000000000", "category=linear", "10000"), expected)
        self.assertEqual(ad.position_idx("long"), 1)
        self.assertEqual(ad.position_idx("short"), 2)

        EX.install_symbol_filters(
            {"BTCUSDT": EX.ExchangeFilter("BTCUSDT", 0.1, 0.001, 0.001, 5.0, 0.009)}
        )
        sent = []
        ad._request = lambda m, p, body=None, **kw: (sent.append((m, p, body)) or {"retCode": 0, "result": {"orderId": "1", "orderLinkId": (body or {}).get("orderLinkId", "")}})

        r1 = ad.place_stop_entry("BTCUSDT", "long", 0.1, 50000.0, "E0E_BTC_L_1")
        self.assertTrue(r1["ok"])
        self.assertEqual(sent[-1][2]["triggerDirection"], 1)
        self.assertEqual(sent[-1][2]["positionIdx"], 1)
        self.assertEqual(sent[-1][2]["triggerBy"], "LastPrice")

        r2 = ad.place_reduce_stop("BTCUSDT", "long", 0.1, 48000.0, "E0S_BTC_L_1")
        self.assertTrue(r2["ok"])
        self.assertEqual(sent[-1][2]["side"], "Sell")
        self.assertTrue(sent[-1][2]["reduceOnly"])
        self.assertTrue(sent[-1][2]["closeOnTrigger"])
        self.assertEqual(sent[-1][2]["triggerDirection"], 2)
        self.assertEqual(sent[-1][2]["triggerBy"], "MarkPrice")

    def test_bybit_klines_sorts_ascending_and_drops_forming(self):
        ad = EX.BybitAdapter("K", "S")
        # Server time is 10:30 UTC -> 10:00 bar is forming, 09:00 and 08:00 are closed
        t08 = 1700000000000 - (1700000000000 % EB.HOUR_MS)
        t09 = t08 + EB.HOUR_MS
        t10 = t09 + EB.HOUR_MS
        ad._request = lambda *a, **kw: {
            "retCode": 0,
            "time": t10 + 1800_000,
            "result": {
                "list": [
                    [str(t10), "100", "105", "99", "103", "50", "5000"],
                    [str(t09), "98", "101", "97", "100", "40", "4000"],
                    [str(t08), "95", "99", "94", "98", "30", "3000"],
                ]
            },
        }
        bars = ad.get_klines("BTCUSDT", "1h", limit=10)
        self.assertEqual([b["t"] for b in bars], [t08, t09])
        self.assertEqual(bars[-1]["c"], 100.0)

    def test_build_adapter_switches_between_bybit_and_binance(self):
        b = EX.build_adapter({"EXCHANGE": "bybit", "BYBIT_DEMO_API_KEY": "a", "BYBIT_DEMO_API_SECRET": "b"})
        self.assertIsInstance(b, EX.BybitAdapter)
        bn = EX.build_adapter({"EXCHANGE": "binance"})
        self.assertIsInstance(bn, EX.BinanceAdapter)

    def test_bybit_rate_limit_10006_retries_get_only_never_post(self):
        with tempfile.TemporaryDirectory() as td:
            bp = os.path.join(td, "backoff.json")
            ad = EX.BybitAdapter("KEY", "SEC", backoff_path=bp)
            ad._synced_at = time.time()
            sleeps: list[float] = []
            ad._rl_sleep_fn = sleeps.append

            responses = [
                json.dumps({"retCode": 10006, "retMsg": "Too many visits"}),
                json.dumps({"retCode": 10006, "retMsg": "Too many visits"}),
                json.dumps({"retCode": 0, "retMsg": "OK", "result": {"list": []}}),
            ]
            orig_urlopen = EX._urlopen_deadline
            try:
                EX._urlopen_deadline = lambda req, **kw: (responses.pop(0), {})
                res = ad._request("GET", "/v5/market/kline", {"category": "linear"}, signed=False, use_market_host=True)
                self.assertEqual(res["retCode"], 0)
                self.assertEqual(len(sleeps), 2)
                self.assertEqual(ad.backoff_remaining(), 0.0)

                # POST must NEVER auto-retry on 10006
                sleeps.clear()
                post_calls = []

                def fake_post(req, **kw):
                    post_calls.append(req.get_method())
                    return (json.dumps({"retCode": 10006, "retMsg": "Too many visits"}), {})

                EX._urlopen_deadline = fake_post
                res_post = ad._request("POST", "/v5/order/create", {"symbol": "BTCUSDT"}, signed=True)
                self.assertEqual(res_post["retCode"], 10006)
                self.assertEqual(len(post_calls), 1)
                self.assertEqual(len(sleeps), 0)
                self.assertGreater(ad.backoff_remaining(), 0.0)
            finally:
                EX._urlopen_deadline = orig_urlopen


class TestTwoBookDaemonLifecycle(unittest.TestCase):
    def setUp(self):
        self._orig = (dict(R.TICK), dict(R.QTY_STEP), dict(R.MIN_QTY), dict(R.MIN_NOTIONAL), dict(R.COMPRESS_MAX_WIDTH), R.SYMBOLS)

    def tearDown(self):
        R.TICK.clear(); R.TICK.update(self._orig[0])
        R.QTY_STEP.clear(); R.QTY_STEP.update(self._orig[1])
        R.MIN_QTY.clear(); R.MIN_QTY.update(self._orig[2])
        R.MIN_NOTIONAL.clear(); R.MIN_NOTIONAL.update(self._orig[3])
        R.COMPRESS_MAX_WIDTH.clear(); R.COMPRESS_MAX_WIDTH.update(self._orig[4])
        R.SYMBOLS = self._orig[5]

    def _make_bars_with_compression(self, now_ms):
        # 24 closed 1H bars ending right before now_ms: prior 12 wide & high vol, last 6 tight & low vol
        end_open = (now_ms // EB.HOUR_MS - 1) * EB.HOUR_MS
        k1 = []
        for idx in range(24):
            t = end_open - (23 - idx) * EB.HOUR_MS
            if idx < 18:
                k1.append({"t": t, "close_t": t + EB.HOUR_MS - 1, "o": 50000.0, "h": 50600.0, "l": 49400.0, "c": 50000.0, "v": 1000.0})
            else:
                k1.append({"t": t, "close_t": t + EB.HOUR_MS - 1, "o": 50000.0, "h": 50150.0, "l": 49850.0, "c": 50000.0, "v": 300.0})
        # 4H bars (enough for ATR14)
        end4 = (now_ms // EB.FOUR_H_MS - 1) * EB.FOUR_H_MS
        k4 = []
        for idx in range(60):
            t = end4 - (59 - idx) * EB.FOUR_H_MS
            k4.append({"t": t, "close_t": t + EB.FOUR_H_MS - 1, "o": 50000.0, "h": 50500.0, "l": 49500.0, "c": 50000.0, "v": 2000.0})
        return k1, k4

    def test_e0_oco_arm_fill_protect_and_place_new_sl_before_cancel_old(self):
        with tempfile.TemporaryDirectory() as td:
            now_ms = int(time.time() * 1000)
            k1, k4 = self._make_bars_with_compression(now_ms)
            ad = FakeAdapter({"BTCUSDT": k1}, {"BTCUSDT": k4}, {"BTCUSDT": 50000.0})
            d = TD.TwoBookDaemon(
                ad,
                symbols=("BTCUSDT",),
                sizing_preset="aggressive",
                init_equity_per_book=10_000.0,
                state_path=os.path.join(td, "state.json"),
                heartbeat_path=os.path.join(td, "hb.json"),
                trades_path=os.path.join(td, "trades.jsonl"),
                log_path=os.path.join(td, "daemon.log"),
            )
            # Tick 1: arms both long and short OCO STOP_MARKET entries using Scheme 7 slot (2000 USDC)
            d.tick()
            pend = d._state["e0"]["pending"]["BTCUSDT"]
            self.assertEqual(set(pend.keys()), {"long", "short"})
            self.assertAlmostEqual(d._state["e0"]["sizing"]["last_slot_usdc"], 2000.0)

            # Simulate LONG entry filling on exchange
            long_cid = pend["long"]["cid"]
            short_cid = pend["short"]["cid"]
            ad.orders[long_cid].update({"status": "FILLED", "avg_price": 50150.1, "filled_qty": pend["long"]["qty"], "fee": 5.0})
            ad.positions_list.append({"symbol": "BTCUSDT", "side": "long", "qty": pend["long"]["qty"], "entry": 50150.1})
            ad.marks["BTCUSDT"] = 50400.0

            # Tick 2: reconciles fill, cancels short OCO, arms initial reduce-only SL
            d.tick()
            self.assertEqual(ad.orders[short_cid]["status"], "CANCELLED")
            self.assertIn("BTCUSDT", d._state["e0"]["positions"])
            pos = d._state["e0"]["positions"]["BTCUSDT"]
            old_sl_cid = pos["sl_cid"]
            self.assertTrue(old_sl_cid)
            self.assertEqual(ad.orders[old_sl_cid]["status"], "OPEN")

            # Verify place-new-before-cancel-old: if new SL placement fails, old SL MUST remain untouched
            ad.fail_next_reduce_stop = True
            ok = d._arm_or_amend_sl("e0", "BTCUSDT", pos, 50050.0, 50800.0, "chand_m3")
            self.assertFalse(ok)
            self.assertEqual(pos["sl_cid"], old_sl_cid)
            self.assertEqual(ad.orders[old_sl_cid]["status"], "OPEN")

            # Succeeding amendment places new SL FIRST, then cancels old SL
            ad.calls.clear()
            ok2 = d._arm_or_amend_sl("e0", "BTCUSDT", pos, 50050.0, 50800.0, "chand_m3")
            self.assertTrue(ok2)
            kinds = [c[0] for c in ad.calls]
            self.assertEqual(kinds, ["place_reduce_stop", "cancel_order"])
            self.assertEqual(ad.orders[old_sl_cid]["status"], "CANCELLED")
            self.assertEqual(ad.orders[pos["sl_cid"]]["status"], "OPEN")

    def test_crash_recovery_rearms_missing_sl_and_preserves_scheme7_state(self):
        with tempfile.TemporaryDirectory() as td:
            now_ms = int(time.time() * 1000)
            k1, k4 = self._make_bars_with_compression(now_ms)
            ad = FakeAdapter({"BTCUSDT": k1}, {"BTCUSDT": k4}, {"BTCUSDT": 51000.0})
            st_path = os.path.join(td, "state.json")
            d1 = TD.TwoBookDaemon(
                ad,
                symbols=("BTCUSDT",),
                sizing_preset="aggressive",
                init_equity_per_book=10_000.0,
                state_path=st_path,
                heartbeat_path=os.path.join(td, "hb.json"),
                trades_path=os.path.join(td, "trades.jsonl"),
                log_path=os.path.join(td, "daemon.log"),
            )
            # Inject an open B4 position that crashed BEFORE sl_cid was placed + elevated peak_equity
            d1._state["b4"]["positions"]["BTCUSDT"] = {
                "symbol": "BTCUSDT",
                "side": "long",
                "entry": 50000.0,
                "qty": 0.2,
                "leverage": 10,
                "sl": 47500.0,
                "initial_sl": 47500.0,
                "opened_ms": now_ms - 1000,
                "entry_fee": 4.0,
                "hh_since_entry": 51000.0,
                "ll_since_entry": 50000.0,
                "sl_cid": None,
                "sl_order_id": None,
                "trail_stage": "initial",
            }
            d1._state["b4"]["sizing"]["peak_equity"] = 14_000.0
            d1._save()
            # Corrupt main state.json to also exercise .bak fallback recovery!
            with open(st_path, "w", encoding="utf-8") as f:
                f.write("{truncated")

            ad.positions_list.append({"symbol": "BTCUSDT", "side": "long", "qty": 0.2, "entry": 50000.0})
            # Restart daemon from disk
            d2 = TD.TwoBookDaemon(
                ad,
                symbols=("BTCUSDT",),
                sizing_preset="aggressive",
                init_equity_per_book=10_000.0,
                state_path=st_path,
                heartbeat_path=os.path.join(td, "hb.json"),
                trades_path=os.path.join(td, "trades.jsonl"),
                log_path=os.path.join(td, "daemon.log"),
            )
            self.assertAlmostEqual(d2._state["b4"]["sizing"]["peak_equity"], 14_000.0)
            d2.tick()
            pos = d2._state["b4"]["positions"]["BTCUSDT"]
            self.assertTrue(pos["sl_cid"])
            self.assertEqual(ad.orders[pos["sl_cid"]]["status"], "OPEN")
            # Main state file must be repaired and valid JSON
            reloaded = statefile.read_state_file(st_path)
            self.assertEqual(reloaded["b4"]["positions"]["BTCUSDT"]["sl_cid"], pos["sl_cid"])

    def test_paper_adapter_scheme5_full_fill_stop_and_zero_keys(self):
        with tempfile.TemporaryDirectory() as td:
            # Build PaperAdapter via factory; verify API keys are stripped even if present in env
            pa_check = EX.build_adapter(
                {"EXCHANGE": "bybit", "BYBIT_DEMO_API_KEY": "SHOULD_NOT_BE_USED", "BYBIT_DEMO_API_SECRET": "SECRET"},
                paper=True,
                ledger_path=os.path.join(td, "chk_ledger.json"),
            )
            self.assertIsInstance(pa_check, EX.PaperAdapter)
            self.assertEqual(pa_check.exchange_name, "paper:bybit")
            self.assertEqual(pa_check.market.api_key, "")
            self.assertEqual(pa_check.market.api_secret, "")

            now_ms = int(time.time() * 1000)
            k1, k4 = self._make_bars_with_compression(now_ms)
            market_stub = FakeAdapter({"BTCUSDT": k1}, {"BTCUSDT": k4}, {"BTCUSDT": 50000.0})
            ledger_path = os.path.join(td, "paper5_ledger.json")
            paper = EX.PaperAdapter(market_stub, ledger_path=ledger_path, slippage=0.0002, taker_fee=0.0004)

            d = TD.TwoBookDaemon(
                paper,
                symbols=("BTCUSDT",),
                sizing_preset="balanced",  # Scheme 5: 16%/book = 1600 initial slot
                init_equity_per_book=10_000.0,
                state_path=os.path.join(td, "paper5_state.json"),
                heartbeat_path=os.path.join(td, "paper5_hb.json"),
                trades_path=os.path.join(td, "paper5_trades.jsonl"),
                log_path=os.path.join(td, "paper5.log"),
            )
            # Tick 1: arms OCO stop entries at 1600 slot (Scheme 5)
            d.tick()
            self.assertAlmostEqual(d._state["e0"]["sizing"]["last_slot_usdc"], 1600.0)
            pend = d._state["e0"]["pending"]["BTCUSDT"]
            self.assertEqual(set(pend.keys()), {"long", "short"})
            # Zero order writes sent to underlying market_stub (only read-only get_klines)
            self.assertEqual([c for c in market_stub.calls if c[0] != "get_klines"], [])

            # Tick 2 (same hour): mid-hour kline guard skips redundant get_klines calls while still filling on mark
            market_stub.calls.clear()
            market_stub.marks["BTCUSDT"] = 50200.0
            d.tick()
            self.assertEqual([c for c in market_stub.calls if c[0] == "get_klines"], [])
            self.assertIn("BTCUSDT", d._state["e0"]["positions"])
            pos = d._state["e0"]["positions"]["BTCUSDT"]
            self.assertEqual(pos["side"], "long")
            self.assertGreater(pos["entry"], 50200.0)  # 2bp adverse slippage applied
            self.assertTrue(pos["sl_cid"])

            # Tick 3: mark drops below SL -> PaperAdapter fills SL, daemon closes position & logs trade
            market_stub.marks["BTCUSDT"] = float(pos["sl"]) - 10.0
            d.tick()
            self.assertNotIn("BTCUSDT", d._state["e0"]["positions"])
            self.assertEqual(d._state["e0"]["trade_count"], 1)
            self.assertEqual(paper.get_positions(), [])

            # Verify tag path isolation helper
            paths = TD._runtime_paths("paper5")
            self.assertTrue(paths["state"].endswith("twobook_paper5_state.json"))
            self.assertTrue(paths["ledger"].endswith("twobook_paper5_ledger.json"))

    def test_aggressive_v2_fixed_slot_and_b4_mo_rolling_lifecycle(self):
        from bot import sizing as SZ
        from web import data as WDATA

        # 1. Preset checks
        cfg_v2 = SZ.preset_config("aggressive_v2")
        self.assertEqual(cfg_v2.slot_frac, 0.20)
        self.assertEqual(cfg_v2.brake_t1_dd, 0.10)
        self.assertEqual(cfg_v2.brake_t2_dd, 0.20)
        self.assertEqual(cfg_v2.skim_step, 0.50)
        self.assertEqual(cfg_v2.skim_frac, 0.30)

        cfg_5k = SZ.preset_config("fixed", fixed_slot_usdc=5000.0)
        self.assertEqual(cfg_5k.mode, "fixed")
        self.assertEqual(cfg_5k.fixed_slot_usdc, 5000.0)

        # 2. B4 Mo rolling lifecycle (standard constant-leverage version)
        with tempfile.TemporaryDirectory() as td:
            now_ms = int(time.time() * 1000)
            k1, k4 = self._make_bars_with_compression(now_ms)
            ad = FakeAdapter({"BTCUSDT": k1}, {"BTCUSDT": k4}, {"BTCUSDT": 50000.0})
            st_path = os.path.join(td, "state.json")
            d = TD.TwoBookDaemon(
                ad,
                symbols=("BTCUSDT",),
                sizing_preset="aggressive_v2",
                init_equity_per_book=10_000.0,
                state_path=st_path,
                heartbeat_path=os.path.join(td, "hb.json"),
                trades_path=os.path.join(td, "trades.jsonl"),
                log_path=os.path.join(td, "daemon.log"),
                b4_mo_roll=True,
                b4_roll_house_money=False,
            )
            d.bootstrap()

            # Inject an open core B4 short at 50,000 (0.4 BTC -> 20,000 notional = 2.0x on 10,000 eq)
            core_sl_cid = "B4S_BTC_S_1_5250000"
            ad.orders[core_sl_cid] = {"status": "OPEN", "order_id": "201", "client_order_id": core_sl_cid, "symbol": "BTCUSDT", "qty": 0.4, "trigger_price": 52500.0}
            ad.positions_list.append({"symbol": "BTCUSDT", "side": "short", "qty": 0.4, "entry": 50000.0})
            d._state["b4"]["positions"]["BTCUSDT"] = {
                "symbol": "BTCUSDT",
                "tranche": "B4",
                "side": "short",
                "entry": 50000.0,
                "qty": 0.4,
                "leverage": 10,
                "sl": 52500.0,
                "initial_sl": 52500.0,
                "opened_ms": now_ms - 3600_000,
                "entry_fee": 8.0,
                "hh_since_entry": 50000.0,
                "ll_since_entry": 50000.0,
                "sl_cid": core_sl_cid,
                "sl_order_id": "201",
                "trail_stage": "initial",
                "core_init_qty": 0.4,
                "core_init_lev": 2.0,
                "last_roll_px": 50000.0,
                "roll_count": 0,
            }

            # Move only -5% (47,500) -> below 10% step, MUST NOT roll
            ad.marks["BTCUSDT"] = 47500.0
            d._maybe_b4_mo_roll("BTCUSDT", ad.marks, now_ms)
            self.assertNotIn("BTCUSDT#R1", d._state["b4"]["positions"])

            # Move -10% (45,000) -> triggers Roll #1 (+25% = 0.1 BTC isolated add-on, 5% SL = 47,250)
            ad.marks["BTCUSDT"] = 45000.0
            d._maybe_b4_mo_roll("BTCUSDT", ad.marks, now_ms + 1000)
            self.assertIn("BTCUSDT#R1", d._state["b4"]["positions"])
            r1 = d._state["b4"]["positions"]["BTCUSDT#R1"]
            self.assertEqual(r1["tranche"], "B4_R1")
            self.assertAlmostEqual(r1["qty"], 0.1)
            self.assertAlmostEqual(r1["sl"], 47250.0)
            self.assertTrue(r1["sl_cid"])
            self.assertEqual(ad.orders[r1["sl_cid"]]["status"], "OPEN")
            self.assertEqual(d._state["b4"]["positions"]["BTCUSDT"]["roll_count"], 1)

            # Web UI enrichment sees both core & rolled tranche with live marks
            enriched = WDATA._enrich_twobook_book(d._state["b4"], None, ad.marks)
            self.assertEqual(len(enriched["positions"]), 2)
            self.assertEqual({p["tranche"] for p in enriched["positions"]}, {"B4", "B4_R1"})

            # Simulate R1 stopout ONLY -> core stays open, NO cooldown set
            ad.orders[r1["sl_cid"]].update({"status": "FILLED", "avg_price": 47250.0, "filled_qty": 0.1, "fee": 1.9, "updated_ms": now_ms + 2000})
            ad.positions_list = [{"symbol": "BTCUSDT", "side": "short", "qty": 0.4, "entry": 50000.0}]
            ad.marks["BTCUSDT"] = 47300.0
            d.reconcile(ad.marks)
            self.assertNotIn("BTCUSDT#R1", d._state["b4"]["positions"])
            self.assertIn("BTCUSDT", d._state["b4"]["positions"])
            self.assertEqual(d._state["b4"]["cooldowns"], {})
            self.assertEqual(d._state["b4"]["trade_count"], 1)

    def test_cli_b4_mo_roll_supports_explicit_disable(self):
        p = TD.build_parser()
        a_none = p.parse_args([])
        self.assertIsNone(a_none.b4_mo_roll)
        self.assertIsNone(a_none.b4_roll_hm)
        a_on = p.parse_args(["--b4-mo-roll", "--b4-roll-hm"])
        self.assertIs(a_on.b4_mo_roll, True)
        self.assertIs(a_on.b4_roll_hm, True)
        a_off = p.parse_args(["--no-b4-mo-roll", "--no-b4-roll-hm"])
        self.assertIs(a_off.b4_mo_roll, False)
        self.assertIs(a_off.b4_roll_hm, False)

    def test_aggressive_v2_daemon_uses_per_book_a4_b4_slot(self):
        with tempfile.TemporaryDirectory() as td:
            ad = FakeAdapter({}, {}, {"BTCUSDT": 50_000.0})
            d = TD.TwoBookDaemon(
                ad,
                symbols=("BTCUSDT",),
                sizing_preset="aggressive_v2",
                init_equity_per_book=10_000.0,
                state_path=os.path.join(td, "st.json"),
                heartbeat_path=os.path.join(td, "hb.json"),
                trades_path=os.path.join(td, "tr.jsonl"),
                log_path=os.path.join(td, "log.txt"),
            )
            self.assertAlmostEqual(d._state["e0"]["sizing"]["last_slot_usdc"], 2_000.0)
            self.assertAlmostEqual(d._state["b4"]["sizing"]["last_slot_usdc"], 1_000.0)
            self.assertAlmostEqual(d._state["book_sizing_configs"]["e0"]["slot_frac"], 0.20)
            self.assertAlmostEqual(d._state["book_sizing_configs"]["b4"]["slot_frac"], 0.10)
            self.assertAlmostEqual(d._state["book_sizing_configs"]["b4"]["brake_t2_mult"], 0.50)


if __name__ == "__main__":
    unittest.main()

"""GRO-7: 418/429 backoff, weight throttle, per-cycle read cache, kline cache, notify trade gating."""
from __future__ import annotations
import copy
import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from bot import engine as e
from bot import daemon as d
from bot import planner as P
from bot import notify as N
from bot import rules as R

BAN_MSG = "Way too many requests; IP(130.176.187.77) banned until {ms}. Please use the websocket for live updates to avoid bans."


def http_err(code, body, headers=None):
    return urllib.error.HTTPError("https://x/fapi", code, "err", headers or {}, io.BytesIO(json.dumps(body).encode()))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._p = [mock.patch.object(e, "BACKOFF_PATH", os.path.join(self.tmp, "backoff.json")),
                   mock.patch.object(e, "KEY", "k"), mock.patch.object(e, "SEC", "s"),
                   # Server-time sync has its own tests (test_time_sync); keep call counts here exact.
                   mock.patch.object(e, "sync_server_time", lambda force=False: 0.0)]
        for p in self._p:
            p.start()
        e._reset_for_tests()
        d._cycle_reset()
        d._BACKOFF_LOGGED["until"] = 0.0
        P.KLINE_CACHE.clear()

    def tearDown(self):
        for p in self._p:
            p.stop()
        e._reset_for_tests()
        d._cycle_reset()
        P.KLINE_CACHE.clear()


class EngineBackoff(Base):
    def test_418_sets_backoff_from_banned_until_and_blocks_all_requests(self):
        until_ms = int((time.time() + 600) * 1000)
        err = http_err(418, {"code": -1003, "msg": BAN_MSG.format(ms=until_ms)}, {"Retry-After": "590"})
        with mock.patch.object(e, "_urlopen_deadline", side_effect=err) as m:
            out = e._req("/fapi/v2/positionRisk")
            self.assertEqual(out["ERR"], 418)
            self.assertEqual(m.call_count, 1)
            # Every later request (signed or public) is refused locally.
            for path, signed in (("/fapi/v2/positionRisk", True), ("/fapi/v1/klines", False), ("/fapi/v1/algoOrder", True)):
                r = e._req(path, signed=signed)
                self.assertEqual(r["ERR"], "BACKOFF")
            self.assertEqual(m.call_count, 1)
        self.assertGreaterEqual(e.RL["until"], until_ms / 1000.0)
        self.assertLess(e.RL["until"], until_ms / 1000.0 + 10)
        with open(e.BACKOFF_PATH, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertAlmostEqual(saved["until"], e.RL["until"], places=3)
        with self.assertRaises(RuntimeError):
            e.positions()

    def test_429_uses_retry_after(self):
        err = http_err(429, {"code": -1003, "msg": "Too many requests"}, {"Retry-After": "30"})
        with mock.patch.object(e, "_urlopen_deadline", side_effect=err):
            e._req("/fapi/v1/klines", signed=False)
        self.assertTrue(25 <= e.backoff_remaining() <= 40)

    def test_418_without_details_uses_default(self):
        err = http_err(418, {"code": -1003, "msg": "banned"})
        with mock.patch.object(e, "_urlopen_deadline", side_effect=err):
            e._req("/fapi/v1/klines", signed=False)
        self.assertTrue(e.DEFAULT_418_SEC - 5 <= e.backoff_remaining() <= e.DEFAULT_418_SEC + 10)

    def test_recovers_after_ban_expires(self):
        e.set_backoff(time.time() + 100, "test")
        ok = (json.dumps([{"symbol": "BTCUSDC", "positionAmt": "0"}]), {"X-MBX-USED-WEIGHT-1M": "12"})
        with mock.patch.object(e, "_urlopen_deadline", return_value=ok) as m:
            self.assertEqual(e._req("/fapi/v2/positionRisk")["ERR"], "BACKOFF")
            self.assertEqual(m.call_count, 0)
            real = time.time
            with mock.patch.object(e.time, "time", side_effect=lambda: real() + 200):
                out = e._req("/fapi/v2/positionRisk")
            self.assertIsInstance(out, list)
            self.assertEqual(m.call_count, 1)
        self.assertEqual(e.RL["weight_1m"], 12)

    def test_persisted_backoff_survives_restart(self):
        e.set_backoff(time.time() + 300, "persist")
        e._reset_for_tests()
        self.assertEqual(e.backoff_remaining(), 0)
        e._load_backoff()
        self.assertGreater(e.backoff_remaining(), 250)

    def test_expired_persisted_backoff_ignored(self):
        with open(e.BACKOFF_PATH, "w", encoding="utf-8") as f:
            json.dump({"until": time.time() - 5, "reason": "old"}, f)
        e._load_backoff()
        self.assertEqual(e.backoff_remaining(), 0)

    def test_bogus_far_future_capped(self):
        e.set_backoff(time.time() + 10 * 86400, "bogus")
        self.assertLessEqual(e.backoff_remaining(), e.BACKOFF_MAX_SEC + 1)

    def test_weight_soft_limit_throttles_to_next_minute(self):
        hi = ("[]", {"x-mbx-used-weight-1m": str(e.WEIGHT_SOFT_1M + 50)})
        with mock.patch.object(e, "_urlopen_deadline", return_value=hi):
            e._req("/fapi/v1/openOrders")
        rem = e.backoff_remaining()
        self.assertTrue(0 < rem <= 62, rem)
        self.assertIn("weight", e.RL["reason"])

    def test_weight_below_soft_no_throttle(self):
        lo = ("[]", {"x-mbx-used-weight-1m": "300"})
        with mock.patch.object(e, "_urlopen_deadline", return_value=lo):
            e._req("/fapi/v1/openOrders")
        self.assertEqual(e.backoff_remaining(), 0)

    def test_mutation_counter(self):
        with mock.patch.object(e, "_urlopen_deadline", return_value=("{}", {})):
            e._req("/fapi/v1/openOrders")
            self.assertEqual(e.RL["mutations"], 0)
            e._req("/fapi/v1/algoOrder", {"algoid": 1}, method="DELETE")
        self.assertEqual(e.RL["mutations"], 1)
        self.assertEqual(e.RL["requests"], 2)

    def test_plain_string_payload_still_supported(self):
        with mock.patch.object(e, "_urlopen_deadline", return_value='{"price": "1"}'):
            self.assertEqual(e._req("/fapi/v1/ticker/price", signed=False), {"price": "1"})


class DaemonBackoff(Base):
    def test_loop_does_nothing_during_backoff(self):
        e.set_backoff(time.time() + 300, "HTTP 418")
        beats = []
        with mock.patch.object(e, "_urlopen_deadline") as net, \
             mock.patch.object(d, "load") as ld, \
             mock.patch.object(d, "beat", side_effect=beats.append), \
             mock.patch.object(d, "log") as lg:
            d.loop_once()
            d.loop_once()
        net.assert_not_called()
        ld.assert_not_called()
        self.assertEqual(beats, ["backoff", "backoff"])
        self.assertEqual(lg.call_count, 1)  # logged once per ban, not every cycle

    def test_ban_on_positions_skips_cycle_quietly(self):
        until_ms = int((time.time() + 600) * 1000)
        err = http_err(418, {"code": -1003, "msg": BAN_MSG.format(ms=until_ms)})
        called, beats = [], []
        with mock.patch.object(e, "_urlopen_deadline", side_effect=err) as net, \
             mock.patch.object(d, "load", return_value={"plans": {}}), \
             mock.patch.object(d, "_protect_all", side_effect=lambda *a, **k: called.append("protect")), \
             mock.patch.object(d, "sync_entries", side_effect=lambda *a, **k: called.append("sync")), \
             mock.patch.object(d, "beat", side_effect=beats.append), \
             mock.patch.object(d, "log"):
            d.loop_once()
            d.loop_once()
        self.assertEqual(net.call_count, 1)
        self.assertEqual(called, [])
        self.assertEqual(beats[-1], "backoff")

    def test_ban_mid_cycle_stops_before_sync(self):
        positions = [{"symbol": "BTCUSDC", "positionAmt": "-0.108", "entryPrice": "68185.2"}]
        called, beats = [], []

        def protect_all(*a, **k):
            called.append("protect")
            e.set_backoff(time.time() + 300, "HTTP 418 on /fapi/v1/premiumIndex")

        with mock.patch.object(d, "load", return_value={"plans": {}}), \
             mock.patch.object(d, "strategy_positions", return_value=positions), \
             mock.patch.object(d, "_protect_all", side_effect=protect_all), \
             mock.patch.object(d.planner, "evaluate", side_effect=AssertionError("planner must not run")), \
             mock.patch.object(d, "sync_entries", side_effect=lambda *a, **k: called.append("sync")), \
             mock.patch.object(d, "beat", side_effect=beats.append), \
             mock.patch.object(d, "log"):
            d.loop_once()
        self.assertEqual(called, ["protect"])
        self.assertEqual(beats[-1], "backoff")

    def test_resume_logged_after_backoff(self):
        e.set_backoff(time.time() + 300, "x")
        logs = []
        with mock.patch.object(d, "beat"), mock.patch.object(d, "log", side_effect=logs.append):
            d.loop_once()
            e._reset_for_tests()
            with mock.patch.object(d, "_loop_once_inner") as inner:
                d.loop_once()
                inner.assert_called_once()
        self.assertTrue(any("resuming" in m for m in logs))


class FakeExchange:
    """Minimal fake for daemon reads/writes, counting requests by path."""

    def __init__(self, positions, algos):
        self.positions = positions
        self.algos = algos
        self.calls = []

    def req(self, path, params=None, signed=True, method="GET"):
        params = params or {}
        self.calls.append((method, path, dict(params)))
        e.RL["requests"] += 1
        if method != "GET":
            e.RL["mutations"] += 1
        if path == "/fapi/v2/positionRisk":
            return copy.deepcopy(self.positions)
        if path == "/fapi/v1/openAlgoOrders":
            sym = params.get("symbol")
            return [dict(o) for o in self.algos if not sym or o["symbol"] == sym]
        if path == "/fapi/v1/premiumIndex":
            return {"markPrice": "1750"}
        if path == "/fapi/v1/algoOrder" and method == "POST":
            aid = 900 + len(self.algos)
            self.algos.append({"symbol": params["symbol"], "algoId": aid, "side": params["side"],
                               "orderType": params["type"], "triggerPrice": params["triggerprice"],
                               "reduceOnly": params.get("reduceOnly") == "true", "clientAlgoId": params.get("clientalgoId", "")})
            return {"algoId": aid}
        if path == "/fapi/v1/algoOrder" and method == "DELETE":
            self.algos = [o for o in self.algos if str(o["algoId"]) != str(params.get("algoid"))]
            return {"code": "200"}
        return {}

    def count(self, path, method="GET"):
        return sum(1 for m, p, _ in self.calls if p == path and m == method)


ETH_SHORT = {"symbol": "ETHUSDC", "positionAmt": "-11.390", "entryPrice": "1756.1"}


class DaemonCache(Base):
    def test_positions_read_once_per_cycle(self):
        fx = FakeExchange([ETH_SHORT], [])
        with mock.patch.object(e, "_req", side_effect=fx.req):
            d._cycle_reset()
            for _ in range(5):
                d.pos("ETHUSDC"); d.pos("BTCUSDC"); d.strategy_positions()
        self.assertEqual(fx.count("/fapi/v2/positionRisk"), 1)

    def test_write_invalidates_algo_cache_so_no_duplicate_sl(self):
        fx = FakeExchange([ETH_SHORT], [])
        saved = {"active": {"side": "short", "sl": 1787.76, "tp": 1692.0}}
        with mock.patch.object(e, "_req", side_effect=fx.req), mock.patch.object(d, "log"):
            d._cycle_reset()
            d.protect_position("ETHUSDC", {}, saved)   # places SL + TP
            d.protect_position("ETHUSDC", {}, saved)   # second pass in the same cycle
        posts = [c for c in fx.calls if c[0] == "POST"]
        self.assertEqual(len(posts), 2, posts)  # one SL, one TP, no duplicates
        self.assertEqual(fx.count("/fapi/v1/openAlgoOrders"), 2)  # re-read after the writes

    def test_place_entry_rechecks_position_before_post(self):
        fx = FakeExchange([], [])
        plan = {"plan_id": "ETHUSDC_short_x_1", "trigger": 1700.0, "qty": 1.0, "leverage": 20}
        with mock.patch.object(e, "_req", side_effect=fx.req):
            d._cycle_reset()
            self.assertIsNone(d.pos("ETHUSDC"))  # cached as flat
            fx.positions = [ETH_SHORT]             # fill lands mid-cycle
            r = d.place_entry("ETHUSDC", "short", plan)
        self.assertEqual(r, {"skipped_inpos": True})
        self.assertEqual([c for c in fx.calls if c[0] != "GET"], [])

    def test_place_entry_existing_does_not_touch_leverage(self):
        cid = d.client_id("ETHUSDC_short_x_1")
        fx = FakeExchange([], [{"symbol": "ETHUSDC", "algoId": 5, "side": "SELL", "orderType": "STOP_MARKET",
                                "triggerPrice": "1700.0", "reduceOnly": False, "clientAlgoId": cid}])
        plan = {"plan_id": "ETHUSDC_short_x_1", "trigger": 1700.0, "qty": 1.0, "leverage": 20}
        with mock.patch.object(e, "_req", side_effect=fx.req):
            r = d.place_entry("ETHUSDC", "short", plan)
        self.assertEqual(r.get("skipped"), "exists")
        self.assertEqual([c for c in fx.calls if c[0] != "GET"], [])

    def test_place_entry_flat_places_with_margin(self):
        fx = FakeExchange([], [])
        plan = {"plan_id": "ETHUSDC_short_x_1", "trigger": 1700.0, "qty": 1.0, "leverage": 20}
        with mock.patch.object(e, "_req", side_effect=fx.req), mock.patch.object(d, "log"):
            r = d.place_entry("ETHUSDC", "short", plan)
        self.assertTrue(r.get("algoId"))
        writes = [c[1] for c in fx.calls if c[0] != "GET"]
        self.assertEqual(writes, ["/fapi/v1/marginType", "/fapi/v1/leverage", "/fapi/v1/algoOrder"])

    def test_cancel_reduce_orphans_per_symbol_and_fresh_confirm(self):
        algos = [{"symbol": "BTCUSDC", "algoId": 1, "side": "BUY", "orderType": "STOP_MARKET", "triggerPrice": "72814.3", "reduceOnly": True},
                 {"symbol": "ETHUSDC", "algoId": 2, "side": "BUY", "orderType": "STOP_MARKET", "triggerPrice": "1787.76", "reduceOnly": True}]
        fx = FakeExchange([ETH_SHORT], algos)
        with mock.patch.object(e, "_req", side_effect=fx.req), mock.patch.object(d, "log"):
            d._cycle_reset()
            d.cancel_reduce_orphans()
        # never the 40-weight all-symbols call
        self.assertTrue(all(c[2].get("symbol") for c in fx.calls if c[1] == "/fapi/v1/openAlgoOrders"))
        deleted = [c[2]["algoid"] for c in fx.calls if c[0] == "DELETE"]
        self.assertEqual(deleted, [1])  # BTC flat -> orphan; ETH in position -> kept

    def test_cancel_reduce_orphans_skips_when_fresh_read_shows_position(self):
        algos = [{"symbol": "BTCUSDC", "algoId": 1, "side": "BUY", "orderType": "STOP_MARKET", "triggerPrice": "72814.3", "reduceOnly": True}]
        fx = FakeExchange([], algos)
        with mock.patch.object(e, "_req", side_effect=fx.req), mock.patch.object(d, "log"):
            d._cycle_reset()
            d.pos("BTCUSDC")  # cached flat
            fx.positions = [{"symbol": "BTCUSDC", "positionAmt": "-0.108", "entryPrice": "68185.2"}]
            d.cancel_reduce_orphans()
        self.assertEqual([c for c in fx.calls if c[0] == "DELETE"], [])

    def test_cancel_reduce_orphans_err_is_skipped(self):
        with mock.patch.object(e, "algo_open", return_value={"ERR": "BACKOFF"}), \
             mock.patch.object(d, "cancel_algo") as ca, mock.patch.object(d, "log"):
            d.cancel_reduce_orphans()
        ca.assert_not_called()


def _load_fixture(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as f:
        return json.load(f)


class PlannerCache(Base):
    def _fake(self, fetches, close_offset=1800):
        k1 = _load_fixture("eth_1h.json")
        k4 = _load_fixture("eth_4h.json")

        def fetch(sym, interval, limit):
            fetches.append((sym, interval))
            data = [list(x) for x in (k1 if interval == "1h" else k4)]
            data[-1][6] = int((time.time() + close_offset) * 1000)
            return data
        return fetch

    def _eval(self):
        with mock.patch.object(P, "usdc_equity", return_value=6890.0), \
             mock.patch.object(P, "mark_price", return_value=1750.0), \
             mock.patch.object(e, "price", return_value=1750.0):
            return P.evaluate(positions=[], invalidated=[])

    @staticmethod
    def _strip(res):
        res = copy.deepcopy(res)
        res.pop("asof", None)
        for plan in (res.get("plans") or {}).values():
            plan.pop("created", None)
            for side in ("long", "short"):
                if side in plan:
                    plan[side].pop("expires", None)
        return res

    def test_cached_klines_give_identical_plans(self):
        fetches = []
        with mock.patch.object(P, "_klines_fetch", side_effect=self._fake(fetches)):
            fresh = self._eval()
            self.assertEqual(len(fetches), 4)
            cached = self._eval()
            self.assertEqual(len(fetches), 4)  # no new kline requests
            P.KLINE_CACHE.clear()
            fresh2 = self._eval()
        self.assertEqual(self._strip(fresh), self._strip(cached))
        self.assertEqual(self._strip(fresh), self._strip(fresh2))

    def test_cache_refreshes_after_forming_candle_closes(self):
        fetches = []
        with mock.patch.object(P, "_klines_fetch", side_effect=self._fake(fetches, close_offset=1)):
            self._eval()
            real = time.time
            with mock.patch.object(P.time, "time", side_effect=lambda: real() + 10):
                self._eval()
        self.assertEqual(len(fetches), 8)

    def test_error_dict_not_cached_and_raises_clear_error(self):
        err = {"ERR": 418, "body": {"code": -1003, "msg": "banned"}}
        ok = self._fake([])

        def fetch(sym, interval, limit):
            return err if interval == "4h" else ok(sym, interval, limit)
        with mock.patch.object(P, "_klines_fetch", side_effect=fetch):
            with self.assertRaises(RuntimeError) as cm:
                self._eval()
        self.assertNotIsInstance(cm.exception, KeyError)
        self.assertIn("4h kline err", str(cm.exception))
        self.assertNotIn(("BTCUSDC", "4h", 40), P.KLINE_CACHE)

    def test_old_bug_keyerror_reproduced_on_raw_rules(self):
        # The 09:11Z/09:17Z planner KeyError(slice(None, -1, None)) came from a 4h error dict.
        with self.assertRaises(KeyError):
            R.closed_only({"ERR": 418, "body": {}})


class NotifyTradeGating(unittest.TestCase):
    def _snap(self, amt="-11.390", algos=None):
        return {"positions": {"ETHUSDC": {"symbol": "ETHUSDC", "positionAmt": amt}},
                "algos": algos if algos is not None else [{"algoId": "1", "symbol": "ETHUSDC"}], "trade_ids": ["9"]}

    def test_first_run_fetches(self):
        self.assertTrue(N.need_trade_fetch(None, self._snap()))

    def test_unchanged_book_skips_until_sweep(self):
        now = 1_000_000.0
        prev = dict(self._snap(), trades_checked_at=now - 60)
        self.assertFalse(N.need_trade_fetch(prev, self._snap(), now_ts=now))
        prev["trades_checked_at"] = now - N.TRADE_SWEEP_SEC - 1
        self.assertTrue(N.need_trade_fetch(prev, self._snap(), now_ts=now))

    def test_position_or_algo_change_fetches(self):
        now = 1_000_000.0
        prev = dict(self._snap(), trades_checked_at=now)
        self.assertTrue(N.need_trade_fetch(prev, self._snap(amt="-5.0"), now_ts=now))
        self.assertTrue(N.need_trade_fetch(prev, self._snap(algos=[]), now_ts=now))

    def test_pending_retry_fetches(self):
        now = 1_000_000.0
        prev = dict(self._snap(), trades_checked_at=now, _pending_fp="x")
        self.assertTrue(N.need_trade_fetch(prev, self._snap(), now_ts=now))

    def test_after_cycle_skips_trades_when_unchanged_and_retries_after_failure(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "snap.json")
        state = {"positions": [{"symbol": "ETHUSDC", "positionAmt": "-11.390", "entryPrice": "1756.1"}], "algo_open": []}
        with mock.patch.object(N, "SNAPSHOT_PATH", path), mock.patch.object(N, "log"), \
             mock.patch.object(N, "post_webhook", return_value=True), mock.patch.object(N, "append_alerts"):
            with mock.patch.object(N, "fetch_new_trades", return_value=([], ["1"])) as f:
                N.after_cycle(state)          # baseline -> fetch
                N.after_cycle(state)          # unchanged -> no fetch
                self.assertEqual(f.call_count, 1)
            # Book changes but the trades read is incomplete -> forced re-read next cycle.
            state2 = {"positions": [], "algo_open": []}

            def failing(prev):
                N.FETCH_STATUS["complete"] = False
                return [], list(prev.get("trade_ids") or [])
            with mock.patch.object(N, "fetch_new_trades", side_effect=failing) as f2:
                N.after_cycle(state2)
                self.assertEqual(f2.call_count, 1)
            with open(path, encoding="utf-8") as f:
                self.assertEqual(json.load(f).get("trades_checked_at"), 0)
            with mock.patch.object(N, "fetch_new_trades", return_value=([], ["1"])) as f3:
                N.after_cycle(state2)
                self.assertEqual(f3.call_count, 1)
                N.after_cycle(state2)
                self.assertEqual(f3.call_count, 1)


if __name__ == "__main__":
    unittest.main()

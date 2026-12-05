"""Staged stop trail for RULES_v2026-11-21.2 — no exchange writes."""
from __future__ import annotations
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bot import rules as R
from bot import daemon as d


BTC_ENTRY = 58902.0
BTC_INIT_SL = 61847.1
BTC_R = R.r_distance(BTC_ENTRY, BTC_INIT_SL)  # 2945.1
ETH_ENTRY = 1626.5
ETH_INIT_SL = 1707.83


class TrailMath(unittest.TestCase):
    def test_version_enables_only_21_2(self):
        self.assertEqual(R.VERSION, "RULES_v2026-11-21.2")
        self.assertFalse(R.rules_enable_trail(None))
        self.assertFalse(R.rules_enable_trail("RULES_v2026-11-21.1"))
        self.assertTrue(R.rules_enable_trail("RULES_v2026-11-21.2"))

    def test_legacy_fingerprint_and_algo_ids(self):
        self.assertTrue(R.is_legacy_open("BTCUSDC", "short", 58896.0, 62392.6, 51920.8))
        self.assertTrue(R.is_legacy_open("ETHUSDC", "short", 1625.54, 1759.67, 1360.16))
        self.assertTrue(R.is_legacy_open("BTCUSDC", "short", algo_ids=[1000000295376202]))
        self.assertTrue(R.is_legacy_open("ETHUSDC", "short", algo_ids=[1000000295296298]))
        # A later 21.2 open at a nearby price must not match.
        self.assertFalse(R.is_legacy_open("BTCUSDC", "short", 58896.0, 61847.1, 53011.8))
        self.assertFalse(R.is_legacy_open("ETHUSDC", "short", 1625.54, 1707.83, 1463.84))

    def test_fee_buffer_and_breakeven(self):
        self.assertAlmostEqual(R.fee_buffer("BTCUSDC", 58902.0), 47.1216, places=4)
        self.assertEqual(R.breakeven_sl("BTCUSDC", "short", 58902.0), 58854.8)
        # Long ticks away from entry (up).
        self.assertEqual(R.breakeven_sl("BTCUSDC", "long", 58902.0), 58949.2)
        buf = R.fee_buffer("ETHUSDC", 1626.5)
        self.assertAlmostEqual(buf, 1.3012, places=4)
        self.assertEqual(R.breakeven_sl("ETHUSDC", "short", 1626.5), 1625.19)
        self.assertEqual(R.breakeven_sl("ETHUSDC", "long", 1626.5), 1627.81)

    def test_lock_1r_ticks_favorable(self):
        self.assertEqual(R.lock_1r_sl("BTCUSDC", "short", BTC_ENTRY, BTC_R), 55956.9)
        self.assertEqual(R.lock_1r_sl("BTCUSDC", "long", BTC_ENTRY, BTC_R), 61847.1)
        r = R.r_distance(ETH_ENTRY, ETH_INIT_SL)
        self.assertEqual(R.lock_1r_sl("ETHUSDC", "short", ETH_ENTRY, r), 1545.17)

    def test_tier1_fires_at_1r_not_before(self):
        trail = R.init_trail("short", BTC_ENTRY, BTC_INIT_SL, mark=BTC_ENTRY, day="2026-11-21")
        almost = BTC_ENTRY - 0.99 * BTC_R
        d0 = R.evaluate_trail("BTCUSDC", "short", BTC_ENTRY, BTC_INIT_SL, BTC_INIT_SL, almost, trail, day="2026-11-21")
        self.assertIsNone(d0["action"])
        at = BTC_ENTRY - 1.0 * BTC_R
        d1 = R.evaluate_trail("BTCUSDC", "short", BTC_ENTRY, BTC_INIT_SL, BTC_INIT_SL, at, trail, day="2026-11-21")
        self.assertEqual(d1["action"], "be")
        self.assertEqual(d1["desired_sl"], 58854.8)
        self.assertTrue(d1["trail"]["hit_1r"])
        # Long
        trail_l = R.init_trail("long", BTC_ENTRY, 55956.9, mark=BTC_ENTRY, day="2026-11-21")
        r = R.r_distance(BTC_ENTRY, 55956.9)
        dL = R.evaluate_trail("BTCUSDC", "long", BTC_ENTRY, 55956.9, 55956.9, BTC_ENTRY + r, trail_l, day="2026-11-21")
        self.assertEqual(dL["action"], "be")
        self.assertEqual(dL["desired_sl"], 58949.2)

    def test_tier2_1p5r_locks_and_keeps_tp_out_of_scope(self):
        trail = R.init_trail("short", BTC_ENTRY, BTC_INIT_SL, mark=BTC_ENTRY, day="2026-11-21")
        mark = BTC_ENTRY - 1.5 * BTC_R
        d = R.evaluate_trail("BTCUSDC", "short", BTC_ENTRY, BTC_INIT_SL, BTC_INIT_SL, mark, trail, day="2026-11-21")
        self.assertEqual(d["action"], "lock1r")
        self.assertEqual(d["reason"], "1.5R")
        self.assertEqual(d["desired_sl"], 55956.9)
        # Jumping past 1.0R goes straight to lock, not breakeven.
        self.assertNotEqual(d["action"], "be")

    def test_retrace_requires_day_extreme_1r_and_03r_giveback(self):
        # MFE and day low at 1.2R, then bounce 0.3R+ — lock.
        low = BTC_ENTRY - 1.2 * BTC_R
        trail = R.init_trail("short", BTC_ENTRY, BTC_INIT_SL, mark=low, day="2026-11-21")
        mark = low + 0.31 * BTC_R  # still through 1.0R (1.2-0.31=0.89R), may skip through_mark
        d = R.evaluate_trail("BTCUSDC", "short", BTC_ENTRY, BTC_INIT_SL, 58854.8, mark, trail, day="2026-11-21")
        # New SL 55956.9 is below mark (mark is only 0.89R favorable) → through_mark
        self.assertEqual(d["target"], "lock1r")
        self.assertEqual(d["skip"], "through_mark")
        self.assertIsNone(d["action"])

        # Day low 1.4R (not yet 1.5R), bounce 0.3R → mark still 1.1R, lock is valid.
        deep = BTC_ENTRY - 1.4 * BTC_R
        trail2 = R.init_trail("short", BTC_ENTRY, BTC_INIT_SL, mark=deep, day="2026-11-21")
        mark2 = deep + 0.31 * BTC_R
        d2 = R.evaluate_trail("BTCUSDC", "short", BTC_ENTRY, BTC_INIT_SL, 58854.8, mark2, trail2, day="2026-11-21")
        self.assertEqual(d2["action"], "lock1r")
        self.assertEqual(d2["reason"], "retrace_1.0R")

        # Day extreme only 0.8R, even with historical MFE 1.2R from yesterday, no retrace fire.
        trail3 = {
            "stage": "be", "r_dist": BTC_R, "mfe_r": 1.2, "mfe_px": low,
            "day": "2026-11-21", "day_ext": BTC_ENTRY - 0.8 * BTC_R,
            "hit_1r": True, "hit_15r": False,
        }
        mark3 = trail3["day_ext"] + 0.4 * BTC_R
        d3 = R.evaluate_trail("BTCUSDC", "short", BTC_ENTRY, BTC_INIT_SL, 58854.8, mark3, trail3, day="2026-11-21")
        self.assertNotEqual(d3["action"], "lock1r")

    def test_long_retrace_uses_day_high(self):
        init_sl = R.lock_1r_sl("ETHUSDC", "short", ETH_ENTRY, R.r_distance(ETH_ENTRY, ETH_INIT_SL))  # reuse dist
        # Build a long with initial sl below entry by ETH r.
        r = R.r_distance(ETH_ENTRY, ETH_INIT_SL)
        long_sl = ETH_ENTRY - r
        high = ETH_ENTRY + 1.4 * r
        trail = R.init_trail("long", ETH_ENTRY, long_sl, mark=high, day="2026-11-21")
        mark = high - 0.31 * r
        d = R.evaluate_trail("ETHUSDC", "long", ETH_ENTRY, long_sl, R.breakeven_sl("ETHUSDC", "long", ETH_ENTRY), mark, trail, day="2026-11-21")
        self.assertEqual(d["action"], "lock1r")
        self.assertEqual(d["reason"], "retrace_1.0R")

    def test_never_loosen_and_skip_if_already_there(self):
        trail = R.init_trail("short", BTC_ENTRY, BTC_INIT_SL, mark=BTC_ENTRY - 1.0 * BTC_R, day="2026-11-21")
        # Current stop already tighter than breakeven (already at lock).
        d = R.evaluate_trail("BTCUSDC", "short", BTC_ENTRY, BTC_INIT_SL, 55956.9, BTC_ENTRY - 1.0 * BTC_R, trail, day="2026-11-21")
        self.assertEqual(d["target"], "be")
        self.assertEqual(d["skip"], "not_tighter")
        self.assertIsNone(d["action"])
        # Already at breakeven.
        d2 = R.evaluate_trail("BTCUSDC", "short", BTC_ENTRY, BTC_INIT_SL, 58854.8, BTC_ENTRY - 1.0 * BTC_R, trail, day="2026-11-21")
        self.assertEqual(d2["skip"], "already_at_level")
        self.assertIsNone(d2["action"])
        self.assertEqual(d2["trail"]["stage"], "be")

    def test_day_rollover_resets_extreme_keeps_mfe(self):
        trail = R.init_trail("short", BTC_ENTRY, BTC_INIT_SL, mark=BTC_ENTRY - 1.2 * BTC_R, day="2026-11-21")
        self.assertGreaterEqual(trail["mfe_r"], 1.2 - 1e-9)
        nxt = R.update_trail_extremes(trail, "short", BTC_ENTRY, BTC_ENTRY - 0.2 * BTC_R, BTC_R, day="2026-11-22")
        self.assertEqual(nxt["day"], "2026-11-22")
        self.assertAlmostEqual(nxt["day_ext"], BTC_ENTRY - 0.2 * BTC_R, places=4)
        self.assertGreaterEqual(nxt["mfe_r"], 1.2 - 1e-9)
        self.assertTrue(nxt["hit_1r"])


class PromoteFreezesTrailOnlyForNewRules(unittest.TestCase):
    def test_legacy_open_is_not_armed(self):
        s = {"protections": {"BTCUSDC": {
            "active": {"side": "short", "sl": 62392.6, "tp": 51920.8, "entry": "58896.0"},
            "pending": {"short": {"side": "short", "sl": 62392.6, "tp": 51920.8}},
        }}}
        pos = [{"symbol": "BTCUSDC", "positionAmt": "-0.143", "entryPrice": "58896.0"}]
        d.promote_and_sweep_protections(s, plans={}, positions=pos)
        active = s["protections"]["BTCUSDC"]["active"]
        self.assertEqual(active["sl"], 62392.6)
        self.assertEqual(active["tp"], 51920.8)
        self.assertNotIn("trail", active)
        self.assertFalse(R.rules_enable_trail(active.get("rules")))

    def test_new_21_2_fill_freezes_initial_and_trail(self):
        plan = {"BTCUSDC": {"rules": "RULES_v2026-11-21.2", "short": {
            "kind": "pullback_fail", "trigger": 58902.0, "sl": 61847.1, "tp": 53011.8,
            "plan_id": "BTCUSDC_short_pullback_fail_58902000", "rules": "RULES_v2026-11-21.2",
        }}}
        s = {}
        d.remember_plan_protection(s, plan)
        pos = [{"symbol": "BTCUSDC", "positionAmt": "-0.169", "entryPrice": "58900.0"}]
        d.promote_and_sweep_protections(s, plan, pos)
        active = s["protections"]["BTCUSDC"]["active"]
        self.assertEqual(active["rules"], "RULES_v2026-11-21.2")
        self.assertEqual(active["initial_sl"], 61847.1)
        self.assertEqual(active["initial_tp"], 53011.8)
        self.assertEqual(active["sl"], 61847.1)
        self.assertIn("trail", active)
        self.assertEqual(active["trail"]["stage"], "none")

    def test_promote_does_not_backfill_running_version_onto_legacy(self):
        s = {"protections": {"ETHUSDC": {"active": {
            "side": "short", "sl": 1759.67, "tp": 1360.16, "entry": "1625.54",
        }}}}
        pos = [{"symbol": "ETHUSDC", "positionAmt": "-3.754", "entryPrice": "1625.54"}]
        # Even if a 21.2 plan were present, prefer_saved keeps the old levels and must not stamp 21.2.
        plans = {"ETHUSDC": {"rules": "RULES_v2026-11-21.2", "short": {
            "sl": 1707.83, "tp": 1463.84, "trigger": 1626.5, "rules": "RULES_v2026-11-21.2",
        }}}
        d.promote_and_sweep_protections(s, plans, pos)
        active = s["protections"]["ETHUSDC"]["active"]
        self.assertEqual(active["sl"], 1759.67)
        self.assertEqual(active["tp"], 1360.16)
        self.assertFalse(R.rules_enable_trail(active.get("rules")))
        self.assertNotIn("trail", active)


class ManageTrails(unittest.TestCase):
    def _btc_new(self, sl=61847.1, stage="none"):
        entry = 58900.0
        return {
            "side": "short",
            "sl": sl,
            "tp": 53011.8,
            "entry": entry,
            "initial_sl": 61847.1,
            "initial_tp": 53011.8,
            "rules": "RULES_v2026-11-21.2",
            "trail": R.init_trail("short", entry, 61847.1, mark=entry, day="2026-11-21"),
        }

    def _run(self, active, pos, live, mark, place_resp=None, cancel_resp=None):
        calls = {"place": [], "cancel": [], "saves": 0}
        s = {"protections": {"BTCUSDC": {"active": dict(active)}}}
        place_resp = place_resp if place_resp is not None else {"algoId": 99, "algoStatus": "NEW"}
        cancel_resp = cancel_resp if cancel_resp is not None else {"algoId": 1, "code": 200}

        def fake_req(path, params=None, signed=True, method="GET"):
            if path == "/fapi/v1/algoOrder" and method == "POST":
                calls["place"].append(params)
                return place_resp
            if path == "/fapi/v1/premiumIndexKlines":
                return []
            return {"markPrice": str(mark)}

        with mock.patch.object(d, "algo_open_sym", return_value=live), \
             mock.patch.object(d, "cancel_algo", side_effect=lambda i: calls["cancel"].append(i) or cancel_resp), \
             mock.patch.object(d, "log"), \
             mock.patch.object(d, "save", side_effect=lambda *_: calls.__setitem__("saves", calls["saves"] + 1)), \
             mock.patch.object(d.e, "_req", side_effect=fake_req), \
             mock.patch.object(R, "shanghai_day", return_value="2026-11-21"):
            d.manage_trails(s, pos, marks={"BTCUSDC": mark})
        return s, calls

    def test_legacy_manage_does_not_place_or_cancel(self):
        active = {"side": "short", "sl": 62392.6, "tp": 51920.8, "entry": "58896.0"}
        pos = [{"symbol": "BTCUSDC", "positionAmt": "-0.143", "entryPrice": "58896.0"}]
        live = [
            {"orderType": "STOP_MARKET", "reduceOnly": True, "algoId": 1000000295376202,
             "side": "BUY", "triggerPrice": "62392.6"},
            {"orderType": "TAKE_PROFIT_MARKET", "reduceOnly": True, "algoId": 1000000295376208,
             "side": "BUY", "triggerPrice": "51920.8"},
        ]
        # Even if we falsely stamped 21.2, algo ids must block.
        active["rules"] = "RULES_v2026-11-21.2"
        active["initial_sl"] = 62392.6
        s, calls = self._run(active, pos, live, mark=50000.0)
        self.assertEqual(calls["place"], [])
        self.assertEqual(calls["cancel"], [])
        self.assertEqual(s["protections"]["BTCUSDC"]["active"]["sl"], 62392.6)

    def test_place_new_stop_before_cancel_old_and_update_state(self):
        active = self._btc_new()
        pos = [{"symbol": "BTCUSDC", "positionAmt": "-0.169", "entryPrice": "58900.0"}]
        live = [
            {"orderType": "STOP_MARKET", "reduceOnly": True, "algoId": 11,
             "side": "BUY", "triggerPrice": "61847.1"},
            {"orderType": "TAKE_PROFIT_MARKET", "reduceOnly": True, "algoId": 22,
             "side": "BUY", "triggerPrice": "53011.8"},
        ]
        mark = 58900.0 - R.r_distance(58900.0, 61847.1)
        s, calls = self._run(active, pos, live, mark=mark)
        self.assertEqual(len(calls["place"]), 1)
        self.assertEqual(calls["place"][0]["type"], "STOP_MARKET")
        self.assertEqual(calls["place"][0]["reduceOnly"], "true")
        self.assertEqual(calls["place"][0]["triggerprice"], R.fmt_price(R.breakeven_sl("BTCUSDC", "short", 58900.0), "BTCUSDC"))
        self.assertEqual(calls["cancel"], [11])
        self.assertNotIn(22, calls["cancel"])
        self.assertEqual(s["protections"]["BTCUSDC"]["active"]["trail"]["stage"], "be")
        self.assertEqual(s["protections"]["BTCUSDC"]["active"]["sl"], R.breakeven_sl("BTCUSDC", "short", 58900.0))
        self.assertEqual(s["protections"]["BTCUSDC"]["active"]["tp"], 53011.8)
        self.assertGreaterEqual(calls["saves"], 1)

    def test_place_failure_does_not_cancel_or_change_state_sl(self):
        active = self._btc_new()
        pos = [{"symbol": "BTCUSDC", "positionAmt": "-0.169", "entryPrice": "58900.0"}]
        live = [{"orderType": "STOP_MARKET", "reduceOnly": True, "algoId": 11,
                 "side": "BUY", "triggerPrice": "61847.1"}]
        mark = 58900.0 - R.r_distance(58900.0, 61847.1)
        s, calls = self._run(active, pos, live, mark=mark, place_resp={"ERR": "NET"})
        self.assertEqual(len(calls["place"]), 1)
        self.assertEqual(calls["cancel"], [])
        self.assertEqual(s["protections"]["BTCUSDC"]["active"]["sl"], 61847.1)
        self.assertEqual((s["protections"]["BTCUSDC"]["active"].get("trail") or {}).get("stage"), "none")

    def test_no_repeat_amend_after_state_records_stage(self):
        be = R.breakeven_sl("BTCUSDC", "short", 58900.0)
        active = self._btc_new(sl=be, stage="be")
        active["trail"]["stage"] = "be"
        active["trail"]["hit_1r"] = True
        pos = [{"symbol": "BTCUSDC", "positionAmt": "-0.169", "entryPrice": "58900.0"}]
        live = [{"orderType": "STOP_MARKET", "reduceOnly": True, "algoId": 99,
                 "side": "BUY", "triggerPrice": str(be)}]
        mark = 58900.0 - R.r_distance(58900.0, 61847.1)
        s, calls = self._run(active, pos, live, mark=mark)
        self.assertEqual(calls["place"], [])
        self.assertEqual(calls["cancel"], [])
        self.assertEqual(s["protections"]["BTCUSDC"]["active"]["sl"], be)


class TrailMarkSampleGuard(unittest.TestCase):
    """GRO-17: _seed_trail_day must call /fapi/v1/markPriceKlines and ignore non-price samples."""

    ENTRY = 58918.0
    INIT_SL = 61868.4
    REAL_LOW = 58115.1
    PREMIUM_LOW = -0.00413236

    def _fresh(self):
        return R.init_trail("short", self.ENTRY, self.INIT_SL, day="2026-11-25")

    def test_trail_mark_usable_rejects_non_positive_and_extreme_r(self):
        r = R.r_distance(self.ENTRY, self.INIT_SL)
        self.assertTrue(R.trail_mark_usable("short", self.ENTRY, self.REAL_LOW, r))
        self.assertFalse(R.trail_mark_usable("short", self.ENTRY, 0.0, r))
        self.assertFalse(R.trail_mark_usable("short", self.ENTRY, self.PREMIUM_LOW, r))
        self.assertFalse(R.trail_mark_usable("short", self.ENTRY, 0.001, r))
        self.assertFalse(R.trail_mark_usable("short", self.ENTRY, "bad", r))

    def test_update_trail_extremes_ignores_premium_index_values(self):
        r = R.r_distance(self.ENTRY, self.INIT_SL)
        t0 = self._fresh()
        t1 = R.update_trail_extremes(t0, "short", self.ENTRY, self.PREMIUM_LOW, r, day="2026-11-25")
        self.assertEqual(t1["mfe_px"], self.ENTRY)
        self.assertFalse(t1["hit_1r"])
        self.assertFalse(t1["hit_15r"])
        self.assertIsNone(t1["day_ext"])

    def test_seed_trail_day_calls_mark_price_klines_and_guards_poisoned_data(self):
        import datetime as dt
        open_ms = int(dt.datetime(2026, 11, 25, 10, 0, tzinfo=R.SHANGHAI).timestamp() * 1000)
        mark_bar = [open_ms, "59000", "59000", str(self.REAL_LOW), "58500"]
        premium_bar = [open_ms, "-0.001", "-0.001", str(self.PREMIUM_LOW), "-0.002"]
        calls = []

        def fake_req(path, params=None, signed=True, method="GET"):
            calls.append(path)
            if path == "/fapi/v1/markPriceKlines":
                return [mark_bar]
            raise AssertionError(f"unexpected path {path}")

        r = R.r_distance(self.ENTRY, self.INIT_SL)
        with mock.patch.object(d.e, "_req", side_effect=fake_req):
            out = d._seed_trail_day("BTCUSDC", "short", self.ENTRY, r, "2026-11-25", self._fresh())
        self.assertEqual(calls, ["/fapi/v1/markPriceKlines"])
        self.assertEqual(out["mfe_px"], self.REAL_LOW)
        self.assertFalse(out["hit_1r"])
        self.assertFalse(out["hit_15r"])

        def fake_poisoned(path, params=None, signed=True, method="GET"):
            return [premium_bar]

        with mock.patch.object(d.e, "_req", side_effect=fake_poisoned):
            out2 = d._seed_trail_day("BTCUSDC", "short", self.ENTRY, r, "2026-11-25", self._fresh())
        self.assertEqual(out2["mfe_px"], self.ENTRY)
        self.assertFalse(out2["hit_1r"])
        self.assertFalse(out2["hit_15r"])


if __name__ == "__main__":
    unittest.main()

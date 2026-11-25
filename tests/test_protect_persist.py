"""Persisted SL/TP after the planner drops an in-position plan."""
from __future__ import annotations
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bot import daemon as d
from bot import notify as N


ETH_PLAN = {
    "long": {
        "kind": "pullback_fail",
        "trigger": 1810.95,
        "sl": 1793.52,
        "tp": 1845.81,
        "qty": 11.043,
        "plan_id": "ETHUSDC_long_pullback_fail_1810950",
    }
}
ETH_POS = {"symbol": "ETHUSDC", "positionAmt": "11.043", "entryPrice": "1809.78"}


class ProtectionHelpers(unittest.TestCase):
    def test_remember_and_resolve_after_plan_dropped(self):
        s = {}
        d.remember_plan_protection(s, {"ETHUSDC": ETH_PLAN})
        item, src = d.resolve_protection({}, s["protections"]["ETHUSDC"], "long")
        self.assertEqual(src, "persisted")
        self.assertEqual(item["sl"], 1793.52)
        self.assertEqual(item["tp"], 1845.81)

    def test_pending_survives_plan_drop_while_flat(self):
        s = {}
        d.remember_plan_protection(s, {"ETHUSDC": ETH_PLAN})
        d.promote_and_sweep_protections(s, plans={}, positions=[])
        pending = s["protections"]["ETHUSDC"]["pending"]["long"]
        self.assertEqual(pending["sl"], 1793.52)

    def test_unfilled_cancel_clears_pending(self):
        s = {}
        d.remember_plan_protection(s, {"ETHUSDC": ETH_PLAN})
        d.mark_pending_cancelled(s, "ETHUSDC", "long")
        self.assertNotIn("ETHUSDC", s.get("protections") or {})

    def test_cancel_looks_unfilled(self):
        self.assertTrue(d.cancel_looks_unfilled({"algoId": 1, "code": "200"}))
        self.assertTrue(d.cancel_looks_unfilled({"algoId": 1, "code": 200}))
        self.assertFalse(d.cancel_looks_unfilled({"ERR": "NET"}))
        self.assertFalse(d.cancel_looks_unfilled({"code": -2011, "msg": "Unknown order"}))
        self.assertFalse(d.cancel_looks_unfilled({}))

    def test_promote_to_active_on_fill(self):
        s = {}
        d.remember_plan_protection(s, {"ETHUSDC": ETH_PLAN})
        d.promote_and_sweep_protections(s, plans={}, positions=[ETH_POS])
        active = s["protections"]["ETHUSDC"]["active"]
        self.assertEqual(active["side"], "long")
        self.assertEqual(active["sl"], 1793.52)
        self.assertEqual(active["entry"], "1809.78")

    def test_flat_clears_active_keeps_nothing_without_pending(self):
        s = {"protections": {"ETHUSDC": {"active": {"side": "long", "sl": 1793.52}}}}
        d.promote_and_sweep_protections(s, plans={}, positions=[])
        self.assertEqual(s.get("protections"), {})

    def test_open_position_prefers_persisted_over_new_plan(self):
        saved = {"active": {"side": "short", "sl": 62392.6, "tp": 51920.8}}
        new_plan = {"short": {"sl": 61847.1, "tp": 53011.8, "trigger": 58902.0}}
        item, src = d.resolve_protection(new_plan, saved, "short", prefer_saved=True)
        self.assertEqual(src, "persisted")
        self.assertEqual(item["sl"], 62392.6)
        self.assertEqual(item["tp"], 51920.8)
        # Default still prefers the live plan (flat / new entry path).
        item2, src2 = d.resolve_protection(new_plan, saved, "short")
        self.assertEqual(src2, "plan")
        self.assertEqual(item2["sl"], 61847.1)

    def test_promote_does_not_overwrite_active_with_new_plan(self):
        s = {"protections": {"BTCUSDC": {
            "active": {"side": "short", "sl": 62392.6, "tp": 51920.8},
            "pending": {"short": {"side": "short", "sl": 62392.6, "tp": 51920.8}},
        }}}
        new_plans = {"BTCUSDC": {"short": {
            "kind": "pullback_fail", "trigger": 58902.0, "sl": 61847.1, "tp": 53011.8,
        }}}
        pos = [{"symbol": "BTCUSDC", "positionAmt": "-0.143", "entryPrice": "58896.0"}]
        d.promote_and_sweep_protections(s, new_plans, pos)
        self.assertEqual(s["protections"]["BTCUSDC"]["active"]["sl"], 62392.6)
        self.assertEqual(s["protections"]["BTCUSDC"]["active"]["tp"], 51920.8)
        self.assertEqual(s["protections"]["BTCUSDC"]["pending"]["short"]["sl"], 62392.6)

    def test_remember_does_not_rewrite_pending_when_active(self):
        s = {"protections": {"BTCUSDC": {
            "active": {"side": "short", "sl": 62392.6, "tp": 51920.8},
            "pending": {"short": {"side": "short", "sl": 62392.6, "tp": 51920.8}},
        }}}
        d.remember_plan_protection(s, {"BTCUSDC": {"short": {
            "kind": "pullback_fail", "trigger": 58902.0, "sl": 61847.1, "tp": 53011.8,
        }}})
        self.assertEqual(s["protections"]["BTCUSDC"]["pending"]["short"]["sl"], 62392.6)
        self.assertEqual(s["protections"]["BTCUSDC"]["active"]["sl"], 62392.6)


class ProtectPosition(unittest.TestCase):
    def _run(self, plan, saved, mark, live=None, pos=None, symbol="ETHUSDC"):
        calls = {"sl": [], "tp": [], "market": [], "logs": [], "cancels": []}
        live = live if live is not None else []
        pos = ETH_POS if pos is None else pos
        with mock.patch.object(d, "pos", return_value=pos), \
             mock.patch.object(d, "algo_open_sym", return_value=live), \
             mock.patch.object(d, "cancel_algo", side_effect=lambda i: calls["cancels"].append(i)), \
             mock.patch.object(d, "log", side_effect=lambda m: calls["logs"].append(m)), \
             mock.patch.object(d.e, "_req", return_value={"markPrice": str(mark)}), \
             mock.patch.object(d.e, "algo_sl", side_effect=lambda *a: calls["sl"].append(a) or {"algoId": 1}), \
             mock.patch.object(d.e, "algo_tp", side_effect=lambda *a: calls["tp"].append(a) or {"algoId": 2}), \
             mock.patch.object(d.e, "market", side_effect=lambda *a, **k: calls["market"].append((a, k)) or {"orderId": 3}):
            d.protect_position(symbol, plan, saved)
        return calls

    def test_uses_persisted_levels_when_plan_missing(self):
        saved = {"pending": {"long": {"side": "long", "sl": 1793.52, "tp": 1845.81}}}
        calls = self._run({}, saved, mark=1805.0)
        self.assertEqual(calls["sl"][0][0:3], ("ETHUSDC", "SELL", 1793.52))
        self.assertEqual(calls["tp"][0][0:3], ("ETHUSDC", "SELL", 1845.81))
        self.assertEqual(calls["market"], [])
        self.assertTrue(any("src=persisted" in m for m in calls["logs"]))

    def test_live_plan_still_used_and_flatten_if_immediate(self):
        calls = self._run({"ETHUSDC": "unused"} | ETH_PLAN if False else ETH_PLAN, {}, mark=1790.0)
        self.assertEqual(calls["sl"], [])
        self.assertEqual(len(calls["market"]), 1)
        self.assertTrue(any("SL immediate flatten" in m for m in calls["logs"]))

    def test_persisted_immediate_does_not_flatten_or_place(self):
        saved = {"pending": {"long": {"side": "long", "sl": 1793.52, "tp": 1845.81}}}
        calls = self._run({}, saved, mark=1759.0)
        self.assertEqual(calls["sl"], [])
        self.assertEqual(calls["tp"], [])
        self.assertEqual(calls["market"], [])
        self.assertTrue(any("persisted immediate-trigger skipped" in m for m in calls["logs"]))

    def test_no_invented_stop_when_nothing_persisted(self):
        calls = self._run({}, {}, mark=1759.0)
        self.assertEqual(calls["sl"], [])
        self.assertEqual(calls["market"], [])
        self.assertTrue(any("protect skip" in m for m in calls["logs"]))

    def test_existing_reduce_orders_are_left_alone(self):
        live = [
            {"orderType": "STOP_MARKET", "reduceOnly": True, "algoId": 10, "side": "SELL"},
            {"orderType": "TAKE_PROFIT_MARKET", "reduceOnly": True, "algoId": 11, "side": "SELL"},
        ]
        saved = {"pending": {"long": {"side": "long", "sl": 1793.52, "tp": 1845.81}}}
        calls = self._run({}, saved, mark=1805.0, live=live)
        self.assertEqual(calls["sl"], [])
        self.assertEqual(calls["tp"], [])
        self.assertEqual(calls["market"], [])

    def test_missing_sl_uses_old_plan_not_new_five_pct(self):
        pos = {"symbol": "BTCUSDC", "positionAmt": "-0.143", "entryPrice": "58896.0"}
        saved = {"active": {"side": "short", "sl": 62392.6, "tp": 51920.8}}
        new_plan = {"short": {"kind": "pullback_fail", "trigger": 58902.0, "sl": 61847.1, "tp": 53011.8}}
        calls = self._run(new_plan, saved, mark=58901.0, live=[], pos=pos, symbol="BTCUSDC")
        self.assertEqual(calls["sl"][0][0:3], ("BTCUSDC", "BUY", 62392.6))
        self.assertEqual(calls["tp"][0][0:3], ("BTCUSDC", "BUY", 51920.8))
        self.assertEqual(calls["market"], [])
        self.assertTrue(any("src=persisted" in m for m in calls["logs"]))

    def test_existing_old_protects_not_replaced_by_new_plan(self):
        pos = {"symbol": "BTCUSDC", "positionAmt": "-0.143", "entryPrice": "58896.0"}
        live = [
            {"orderType": "STOP_MARKET", "reduceOnly": True, "algoId": 1000000295376202,
             "side": "BUY", "triggerPrice": "62392.6"},
            {"orderType": "TAKE_PROFIT_MARKET", "reduceOnly": True, "algoId": 1000000295376208,
             "side": "BUY", "triggerPrice": "51920.8"},
        ]
        saved = {"active": {"side": "short", "sl": 62392.6, "tp": 51920.8}}
        new_plan = {"short": {"sl": 61847.1, "tp": 53011.8, "trigger": 58902.0}}
        calls = self._run(new_plan, saved, mark=58901.0, live=live, pos=pos, symbol="BTCUSDC")
        self.assertEqual(calls["sl"], [])
        self.assertEqual(calls["tp"], [])
        self.assertEqual(calls["market"], [])
        self.assertEqual(calls["cancels"], [])


class LoopPersistsAcrossPlannerDrop(unittest.TestCase):
    def test_second_protect_gets_persisted_levels_after_plan_dropped(self):
        seen = []
        saved_plans = {"ETHUSDC": ETH_PLAN}
        state = {"plans": saved_plans, "protections": {}}
        positions = [ETH_POS]

        def fake_evaluate(positions=None, invalidated=None):
            return {"plans": {}, "flat_reason": "in position", "reason_detail": ["ETHUSDC in-position"]}

        def fake_protect_all(pos, plans, protections=None):
            seen.append({
                "plans": dict(plans or {}),
                "has_pending": bool(((protections or {}).get("ETHUSDC") or {}).get("pending")),
            })

        with mock.patch.object(d, "load", return_value=state), \
             mock.patch.object(d, "strategy_positions", return_value=positions), \
             mock.patch.object(d, "_protect_all", side_effect=fake_protect_all), \
             mock.patch.object(d.planner, "evaluate", side_effect=fake_evaluate), \
             mock.patch.object(d, "pos", return_value=ETH_POS), \
             mock.patch.object(d, "sync_entries"), \
             mock.patch.object(d, "cancel_reduce_orphans"), \
             mock.patch.object(d, "refresh_state_snapshot"), \
             mock.patch.object(d, "beat"), \
             mock.patch.object(d, "log"), \
             mock.patch.object(N, "after_cycle"):
            d.loop_once()

        self.assertEqual(len(seen), 2)
        # first protect still has the last-known plan
        self.assertIn("ETHUSDC", seen[0]["plans"])
        # planner dropped the plan, but persisted pending is available for the second protect
        self.assertEqual(seen[1]["plans"], {})
        self.assertTrue(seen[1]["has_pending"])
        # state kept levels after the sweep
        self.assertEqual(state["protections"]["ETHUSDC"]["active"]["sl"], 1793.52)

    def test_flat_mark_through_keeps_pending_for_next_cycle(self):
        state = {"plans": {"ETHUSDC": ETH_PLAN}, "protections": {}}
        with mock.patch.object(d, "load", return_value=state), \
             mock.patch.object(d, "strategy_positions", return_value=[]), \
             mock.patch.object(d, "_protect_all"), \
             mock.patch.object(d.planner, "evaluate", return_value={"plans": {}, "flat_reason": "no chase", "reason_detail": []}), \
             mock.patch.object(d, "pos", return_value=None), \
             mock.patch.object(d, "sync_entries"), \
             mock.patch.object(d, "cancel_reduce_orphans"), \
             mock.patch.object(d, "refresh_state_snapshot"), \
             mock.patch.object(d, "beat"), \
             mock.patch.object(d, "log"), \
             mock.patch.object(N, "after_cycle"):
            d.loop_once()
        self.assertEqual(state["protections"]["ETHUSDC"]["pending"]["long"]["sl"], 1793.52)


if __name__ == "__main__":
    unittest.main()

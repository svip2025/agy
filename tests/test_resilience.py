"""Resilience: HTTP errors must not look like empty books, and protect-before-plan."""
from __future__ import annotations
import importlib
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bot import engine as e
from bot import daemon as d
from bot import notify as N


class EngineResilience(unittest.TestCase):
    def test_req_timeout_returns_err_not_raise(self):
        with mock.patch.object(e, "_urlopen_deadline", side_effect=TimeoutError("deadline")):
            out = e._req("/fapi/v2/positionRisk", signed=False)
        self.assertIsInstance(out, dict)
        self.assertEqual(out.get("ERR"), "NET")
        self.assertIn("TimeoutError", (out.get("body") or {}).get("msg", ""))

    def test_positions_raises_on_error_dict_not_empty_list(self):
        with mock.patch.object(e, "_req", return_value={"ERR": "NET", "body": {"msg": "TimeoutError"}}):
            with self.assertRaises(RuntimeError) as cm:
                e.positions()
        self.assertIn("positions failed", str(cm.exception))

    def test_positions_raises_on_string_payload(self):
        # Old bug: iterating a dict/string produced TypeError mid-loop.
        with mock.patch.object(e, "_req", return_value={"code": -1021, "msg": "recvWindow"}):
            with self.assertRaises(RuntimeError):
                e.positions()

    def test_algo_open_sym_raises_on_err(self):
        with mock.patch.object(e, "algo_open", return_value={"ERR": "NET", "body": {"msg": "x"}}):
            with self.assertRaises(d.ExchangeFetchError):
                d.algo_open_sym("ETHUSDC")


class DaemonLoopOrder(unittest.TestCase):
    def test_loop_protects_from_state_before_planner(self):
        order = []
        saved_plans = {
            "BTCUSDC": {"short": {"sl": 75494.3, "tp": 71276.3}},
        }
        positions = [{"symbol": "BTCUSDC", "positionAmt": "-0.269", "entryPrice": "74068.4"}]

        def fake_evaluate(positions=None, invalidated=None):
            order.append("evaluate")
            return {"plans": {"BTCUSDC": {"short": {"sl": 75494.3, "tp": 71276.3}}}, "flat_reason": "ok", "reason_detail": ["ok"]}

        def fake_protect(sym, plan):
            order.append(("protect", sym, bool(plan)))

        def fake_refresh(*a, **k):
            order.append("refresh")

        with mock.patch.object(d, "load", return_value={"plans": saved_plans}), \
             mock.patch.object(d, "strategy_positions", return_value=positions), \
             mock.patch.object(d, "_protect_all", side_effect=lambda pos, plans, protections=None: order.append(("protect_all", list(plans))) ), \
             mock.patch.object(d.planner, "evaluate", side_effect=fake_evaluate), \
             mock.patch.object(d, "pos", side_effect=lambda sym: positions[0] if sym == "BTCUSDC" else None), \
             mock.patch.object(d, "sync_entries", side_effect=lambda *a, **k: order.append("sync")), \
             mock.patch.object(d, "cancel_reduce_orphans", side_effect=lambda *a, **k: order.append("cancel_orphans")), \
             mock.patch.object(d, "refresh_state_snapshot", side_effect=fake_refresh), \
             mock.patch.object(d, "manage_trails"), \
             mock.patch.object(d, "beat"), \
             mock.patch.object(d, "log"), \
             mock.patch.object(N, "after_cycle"):
            d.loop_once()

        kinds = [x[0] if isinstance(x, tuple) else x for x in order]
        self.assertEqual(kinds[0], "protect_all")
        self.assertEqual(order[0][1], ["BTCUSDC"])  # used saved plans, not empty
        self.assertIn("evaluate", kinds)
        self.assertLess(kinds.index("protect_all"), kinds.index("evaluate"))
        # second protect after plan
        self.assertEqual(kinds.count("protect_all"), 2)
        self.assertLess(kinds.index("evaluate"), [i for i,k in enumerate(kinds) if k=="protect_all"][1])
        self.assertIn("sync", kinds)
        self.assertIn("cancel_orphans", kinds)
        self.assertIn("refresh", kinds)

    def test_loop_skips_mutations_when_positions_fail(self):
        called = []
        with mock.patch.object(d, "load", return_value={"plans": {}}), \
             mock.patch.object(d, "strategy_positions", side_effect=RuntimeError("positions failed")), \
             mock.patch.object(d, "_protect_all", side_effect=lambda *a, **k: called.append("protect")), \
             mock.patch.object(d, "sync_entries", side_effect=lambda *a, **k: called.append("sync")), \
             mock.patch.object(d, "cancel_reduce_orphans", side_effect=lambda *a, **k: called.append("cancel")), \
             mock.patch.object(d, "beat"), \
             mock.patch.object(d, "log"):
            d.loop_once()
        self.assertEqual(called, [])

    def test_loop_still_protects_if_planner_fails(self):
        order = []
        positions = [{"symbol": "BTCUSDC", "positionAmt": "-0.269"}]
        plans = {"BTCUSDC": {"short": {"sl": 1, "tp": 2}}}
        with mock.patch.object(d, "load", return_value={"plans": plans, "flat_reason": "prev"}), \
             mock.patch.object(d, "strategy_positions", return_value=positions), \
             mock.patch.object(d, "_protect_all", side_effect=lambda *a, **k: order.append("protect")), \
             mock.patch.object(d.planner, "evaluate", side_effect=RuntimeError("kline")), \
             mock.patch.object(d, "pos", return_value=positions[0]), \
             mock.patch.object(d, "sync_entries", side_effect=lambda *a, **k: order.append("sync")), \
             mock.patch.object(d, "cancel_reduce_orphans", side_effect=lambda *a, **k: order.append("cancel")), \
             mock.patch.object(d, "refresh_state_snapshot", side_effect=lambda *a, **k: order.append("refresh")), \
             mock.patch.object(d, "manage_trails"), \
             mock.patch.object(d, "beat"), \
             mock.patch.object(d, "log"), \
             mock.patch.object(N, "after_cycle"):
            d.loop_once()
        self.assertEqual(order[0], "protect")
        self.assertNotIn("evaluate", order)
        self.assertIn("sync", order)
        self.assertIn("cancel", order)
        self.assertIn("refresh", order)


class UrlopenDeadline(unittest.TestCase):
    def test_deadline_kills_hanging_read(self):
        import time
        def hang(*a, **k):
            time.sleep(2)
            return "nope"
        req = object()
        t0 = time.time()
        with mock.patch.object(e, "_urlopen_read", side_effect=hang):
            with self.assertRaises(TimeoutError):
                e._urlopen_deadline(req, timeout=5, deadline=0.2)
        self.assertLess(time.time() - t0, 1.0)


if __name__ == "__main__":
    unittest.main()

"""Offline child-order evidence, conditional-stop protection and delayed OCO fills."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

if __package__:
    from .test_market_fills import MarketAdapter, PRICE, SYMBOL, report
else:
    from test_market_fills import MarketAdapter, PRICE, SYMBOL, report

from bot import exchange as EX
from bot import twobook_daemon as TD


MISSING = {"ERR": 400, "body": {"code": -2013}}


class BinanceConditionalTests(unittest.TestCase):
    def setUp(self):
        self.adapter = object.__new__(EX.BinanceAdapter)
        self.adapter.E = Mock()
        self.parent = {"algoId": 42, "clientAlgoId": "entry", "symbol": SYMBOL, "algoStatus": "TRIGGERED",
                       "actualOrderId": 234, "triggerPrice": "50000", "quantity": ".4", "actualQty": ".4"}
        self.child = {"orderId": 234, "symbol": SYMBOL, "clientOrderId": "child", "origQty": ".4"}

    def lookup(self, *responses):
        self.adapter.E.req.side_effect = responses
        return self.adapter.get_order_by_cid(SYMBOL, "entry")

    def test_unconfirmed_parent_never_supplies_child_price_or_quantity(self):
        for status in ("TRIGGERING", "TRIGGERED", "FINISHED"):
            parent = {**self.parent, "algoStatus": status}
            with self.subTest(parent=status):
                got = self.lookup({**parent, "actualOrderId": ""})
                self.assertIn(got["status"], ("TRIGGERED", "UNKNOWN"))
                self.assertIsNone(got["filled_qty"])
                self.assertEqual(got["avg_price"], 0)
            for child in (MISSING, {"ERR": "NET"}, {"ERR": 429}, {}, {**self.child, "orderId": 333},
                          {**self.child, "symbol": "OTHER"}):
                with self.subTest(parent=status, child=child):
                    got = self.lookup(parent, child)
                    self.assertEqual(got["status"], "UNKNOWN")
                    self.assertTrue(got["triggered"])
                    self.assertIsNone(got.get("filled_qty"))
                    self.assertFalse(got.get("avg_price"))

    def test_nested_child_controls_execution_price_quantity_and_status(self):
        for raw, qty, price, status in (("NEW", "0", "0", "TRIGGERED"),
                                        ("PARTIALLY_FILLED", ".1", "50005", "TRIGGERED"),
                                        ("EXPIRED", "0", "0", "CANCELLED"),
                                        ("EXPIRED", ".1", "49998", "CANCELLED"),
                                        ("FILLED", ".4", "51050", "FILLED")):
            with self.subTest(raw=raw, qty=qty):
                got = self.lookup(self.parent, {**self.child, "status": raw, "executedQty": qty, "avgPrice": price})
                self.assertEqual((got["status"], got["filled_qty"], got["avg_price"]), (status, float(qty), float(price)))
                self.assertEqual((got["client_order_id"], got["order_id"]), ("entry", "42"))
        missing_quantity = self.lookup(self.parent, {**self.child, "status": "EXPIRED"})
        self.assertIsNone(missing_quantity["filled_qty"])

    def test_ambiguous_errors_and_unrelated_results_are_unknown(self):
        regular = {**self.child, "clientOrderId": "entry", "status": "NEW", "type": "MARKET"}
        for parent, child in (({}, MISSING), ({**self.parent, "clientAlgoId": "other"}, MISSING),
                              ({"ERR": 400}, MISSING), ({"ERR": 400, "body": {"code": -1102}}, MISSING),
                              (MISSING, {}), (MISSING, {**regular, "symbol": "OTHER"}),
                              (MISSING, {**regular, "clientOrderId": "other"})):
            with self.subTest(parent=parent, child=child):
                self.assertEqual(self.lookup(parent, child)["status"], "UNKNOWN")
        self.assertEqual(self.lookup(MISSING, MISSING)["status"], "NOT_FOUND")
        got = self.lookup({"ERR": "NET"}, regular)
        self.assertEqual(got["status"], "OPEN")
        self.assertFalse(got["working_stop"])

    def test_cancel_triggering_parent_never_sends_its_id_to_regular_order(self):
        self.adapter.E.cancel_algo.return_value = {"ERR": 400, "body": {"code": -4117}}
        got = self.adapter.cancel_order(SYMBOL, order_id="42", client_order_id="entry")
        self.assertTrue(got["triggered"])
        self.assertFalse(got["ok"])
        self.adapter.E.cancel_regular_order.assert_not_called()
        self.adapter.E.cancel_algo.return_value = MISSING
        self.adapter.E.cancel_regular_order.return_value = MISSING
        self.assertFalse(self.adapter.cancel_order(SYMBOL, order_id="42")["ok"])
        self.adapter.E.cancel_regular_order.assert_not_called()
        self.adapter.cancel_order(SYMBOL, order_id="42", client_order_id="entry")
        self.adapter.E.cancel_regular_order.assert_called_once_with(SYMBOL, order_id=None, client_order_id="entry")

    def test_reduce_only_tracks_trade_direction_in_hedge_mode(self):
        for leg, side, expected in (("LONG", "BUY", False), ("LONG", "SELL", True),
                                    ("SHORT", "SELL", False), ("SHORT", "BUY", True),
                                    ("BOTH", "BUY", False)):
            with self.subTest(leg=leg, side=side):
                order = {"positionSide": leg, "side": side, "reduceOnly": "false"}
                self.assertIs(self.adapter._normalize_regular_order(order)["reduce_only"], expected)
                self.assertTrue(self.adapter._normalize_regular_order({**order, "reduceOnly": "true"})["reduce_only"])


class ConditionalLifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.adapter = MarketAdapter()
        self.restart()
        sleep = patch.object(TD.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def restart(self):
        self.daemon = TD.TwoBookDaemon(self.adapter, symbols=(SYMBOL,),
                                       state_path=str(self.root / "state.json"), trades_path=str(self.root / "trades"),
                                       heartbeat_path=str(self.root / "heartbeat"), log_path=str(self.root / "log"))
        self.book = self.daemon._state["e0"]

    def pending(self, *sides):
        self.book["pending"][SYMBOL] = {}
        for side in sides:
            sl = PRICE - 500 if side == "long" else PRICE + 500
            self.book["pending"][SYMBOL][side] = {"cid": "entry-" + side, "qty": .4, "sl": sl,
                                                   "struct_sl": sl, "trigger": PRICE}
        self.daemon._save()

    def reconcile(self):
        self.daemon.reconcile(self.adapter.marks)

    def test_delayed_trigger_survives_hourly_replan_and_partial_fill_restart(self):
        self.pending("long")
        cid = "entry-long"
        self.adapter.reports[cid] = [{"status": "UNKNOWN", "triggered": True}]
        self.reconcile()
        self.restart()
        self.adapter.reports[cid] = [{"status": "NOT_FOUND"}]
        self.reconcile()
        bar = {"h": PRICE + 1, "l": PRICE - 1, "c": PRICE}
        self.daemon._step_e0_closed_bar({SYMBOL: [bar]}, {SYMBOL: [bar]}, self.adapter.marks, 1)
        self.assertEqual(self.book["pending"][SYMBOL]["long"]["cid"], cid)
        self.assertFalse(self.book["positions"])
        self.assertEqual(self.book["fees_paid"], 0)
        self.assertFalse(self.adapter.calls_to("cancel_order"))
        self.adapter.reports[cid] = [report("TRIGGERED", .1, PRICE + 50, .3)]
        self.adapter.positions_list = [{"symbol": SYMBOL, "side": "long", "qty": .1}]
        self.reconcile()
        pos = self.book["positions"][SYMBOL]
        self.assertEqual((pos["qty"], pos["entry"], pos["entry_fee"]), (.1, PRICE + 50, .3))
        self.assertEqual(self.adapter.orders[pos["sl_cid"]]["qty"], .1)
        self.restart()
        self.adapter.reports[cid] = [report("FILLED", .4, PRICE + 125, 1.6)]
        self.adapter.positions_list[0]["qty"] = .4
        self.reconcile()
        self.reconcile()
        pos = self.book["positions"][SYMBOL]
        self.assertAlmostEqual(pos["qty"], .4)
        self.assertAlmostEqual(pos["entry"], PRICE + 125)
        self.assertAlmostEqual(self.book["fees_paid"], 1.6)
        self.assertAlmostEqual(self.adapter.orders[pos["sl_cid"]]["qty"], .4)
        self.assertFalse(self.book["market_orders"])

    def test_hourly_orphan_cancel_racing_child_fill_keeps_execution_across_restart(self):
        self.pending("long")
        cid = "entry-long"
        self.adapter.reports[cid] = [report("OPEN")]
        self.reconcile()
        bar = {"h": PRICE + 1, "l": PRICE - 1, "c": PRICE}
        self.adapter.reports[cid] = [report("CANCELLED", .12, PRICE + 170, .45)]
        self.daemon._step_e0_closed_bar({SYMBOL: [bar]}, {SYMBOL: [bar]}, self.adapter.marks, 1)
        self.assertEqual(self.book["pending"][SYMBOL]["long"]["cid"], cid)
        self.adapter.reports[cid] = [{"status": "UNKNOWN"}]
        self.restart()
        self.adapter.positions_list = [{"symbol": SYMBOL, "side": "long", "qty": .12}]
        self.reconcile()
        pos = self.book["positions"][SYMBOL]
        self.assertAlmostEqual(pos["qty"], .12)
        self.assertAlmostEqual(pos["entry"], PRICE + 170)
        self.assertAlmostEqual(pos["entry_fee"], .45)
        self.assertTrue(pos["sl_cid"])
        self.assertFalse(self.book["market_orders"])

    def test_hourly_cancel_in_triggering_state_keeps_cid_after_stale_parent(self):
        self.pending("short")
        cid = "entry-short"
        stale_cancel = {"status": "CANCELLED", "filled_qty": 0.0, "parent_only": True}
        self.adapter.reports[cid] = [stale_cancel]
        bar = {"h": PRICE + 1, "l": PRICE - 1, "c": PRICE}
        with patch.object(self.adapter, "cancel_order", return_value={"ok": False, "triggered": True}):
            self.daemon._step_e0_closed_bar({SYMBOL: [bar]}, {SYMBOL: [bar]}, self.adapter.marks, 1)
        self.restart()
        self.reconcile()
        self.assertEqual(self.book["pending"][SYMBOL]["short"]["cid"], cid)
        self.assertFalse(self.book["positions"])
        self.adapter.reports[cid] = [report("CANCELLED")]
        self.reconcile()
        self.assertFalse(self.book["pending"][SYMBOL])
        self.assertEqual(self.book["fees_paid"], 0)

    def test_opposite_cid_unknown_when_primary_fills_is_reconciled_after_restart(self):
        self.pending("long", "short")
        self.adapter.reports["entry-long"] = [report("FILLED", .4, PRICE, 1)]
        self.adapter.reports["entry-short"] = [{"status": "UNKNOWN", "triggered": True}]
        self.adapter.positions_list = [{"symbol": SYMBOL, "side": "long", "qty": .4}]
        self.reconcile()
        self.assertEqual(set(self.book["positions"]), {SYMBOL})
        self.assertIn("entry-short", self.book["market_orders"])
        self.assertTrue(self.book["positions"][SYMBOL]["sl_cid"])
        self.restart()
        self.adapter.reports["entry-short"] = [report("CANCELLED", .07, PRICE - 175, .2)]
        self.adapter.next_reports = [report("FILLED", .07, PRICE, .1)]
        self.reconcile()
        self.reconcile()
        self.assertEqual(set(self.book["positions"]), {SYMBOL})
        (close,) = self.adapter.calls_to("close_position_market")
        self.assertEqual((close[2], close[3]), ("short", .07))
        self.assertAlmostEqual(self.book["fees_paid"], 1.3)
        self.assertEqual(self.book["trade_count"], 1)

    def test_replacement_triggered_and_partial_never_retires_old_stop(self):
        self.pending("short")
        self.adapter.reports["entry-short"] = [report("FILLED", .4, PRICE, 1)]
        self.adapter.set_position(.4)
        self.reconcile()
        pos = self.book["positions"][SYMBOL]
        old_cid = pos["sl_cid"]
        place = self.adapter.place_reduce_stop

        def trigger(sym, side, qty, stop_px, cid):
            ack = place(sym, side, qty, stop_px, cid)
            self.adapter.reports[cid] = [{"status": "OPEN", "working_stop": False}]
            return ack

        with patch.object(self.adapter, "place_reduce_stop", side_effect=trigger):
            result = self.daemon._arm_or_amend_sl("e0", SYMBOL, pos, PRICE + 250, PRICE, "trail")
        self.assertFalse(result)
        replacement = pos["sl_replacement"]["cid"]
        self.adapter.reports[replacement] = [{"status": "UNKNOWN", "triggered": True}]
        self.reconcile()
        self.assertTrue(pos["sl_replacement"]["triggered"])
        self.restart()
        pos = self.book["positions"][SYMBOL]
        self.adapter.reports[replacement] = [report("OPEN")]
        self.reconcile()
        self.assertEqual(pos["sl_cid"], old_cid)
        self.assertIn("sl_replacement", pos)
        partial = EX.BybitAdapter._normalize_order({"orderStatus": "PartiallyFilled", "cumExecQty": ".12",
                                                      "avgPrice": str(PRICE + 50), "triggerPrice": str(PRICE + 250)})
        self.adapter.reports[replacement] = [partial]
        self.adapter.set_position(.28)
        self.reconcile()
        self.reconcile()
        self.assertAlmostEqual(pos["qty"], .28)
        self.assertEqual(pos["sl_cid"], old_cid)
        self.assertEqual(self.adapter.orders[old_cid]["status"], "OPEN")
        self.assertFalse(self.adapter.calls_to("cancel_order"))
        self.assertFalse(self.daemon._arm_or_amend_sl("e0", SYMBOL, pos, PRICE + 250, PRICE + 300, "trail"))
        self.assertFalse(self.adapter.calls_to("close_position_market"))
        self.adapter.reports[replacement] = [report("FILLED", .4, PRICE + 100, 1.6)]
        self.adapter.set_position(0)
        self.reconcile()
        self.assertFalse(self.book["positions"])
        self.assertEqual(self.book["trade_count"], 1)
        self.assertEqual(self.adapter.orders[old_cid]["status"], "CANCELLED")


if __name__ == "__main__":
    unittest.main()

"""Regression tests for asynchronous B4 entries and crossed-stop market exits."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if __package__:
    from .test_twobook_daemon import FakeAdapter
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from test_twobook_daemon import FakeAdapter

from bot import e0_b4 as EB
from bot import exchange as EX
from bot import twobook_daemon as TD

SYMBOL = "BTCUSDC"
PRICE = 50_000.0
NOW = 2_000 * EB.FOUR_H_MS  # just after an aligned 4H close


def report(status, qty=0.0, price=0.0, fee=0.0):
    return {"status": status, "filled_qty": qty, "avg_price": price, "fee": fee}


class MarketAdapter(FakeAdapter):
    """Submit returns an ACK. Queries return cumulative fills independent of the ACK."""
    def __init__(self):
        super().__init__({}, {}, {SYMBOL: PRICE})
        self.next_reports = [report("OPEN")]
        self.reports = {}
        self.after_submit = None

    def _ack(self, method, sym, side, qty, cid):
        self.calls.append((method, sym, side, qty, cid))
        self.reports[cid] = list(self.next_reports)
        if self.after_submit:
            self.after_submit()
        return {"ok": True, "order_id": str(len(self.reports)), "client_order_id": cid}

    def place_market_entry(self, sym, pos_side, qty, cid):
        return self._ack("place_market_entry", sym, pos_side, qty, cid)

    def close_position_market(self, sym, pos_side, qty, cid):
        return self._ack("close_position_market", sym, pos_side, qty, cid)

    def get_order_by_cid(self, sym, cid):
        if cid not in self.reports:
            return super().get_order_by_cid(sym, cid)
        self.calls.append(("query_market", cid))
        replies = self.reports[cid]
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        if isinstance(reply, BaseException):
            raise reply
        return {**reply, "client_order_id": cid, "symbol": sym}

    def cancel_order(self, sym, *, order_id=None, client_order_id=None):
        if self.orders.get(client_order_id, {}).get("status") == "FILLED":
            self.calls.append(("cancel_order", sym, order_id, client_order_id))
            return {"ok": False}
        return super().cancel_order(sym, order_id=order_id, client_order_id=client_order_id)

    def set_position(self, qty, entry=PRICE):
        self.positions_list = ([{"symbol": SYMBOL, "side": "short", "qty": qty,
                                 "entry": entry}] if qty else [])

    def calls_to(self, method):
        return [call for call in self.calls if call[0] == method]


class MarketFillTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.adapter = MarketAdapter()
        delay = patch.object(TD.time, "sleep")
        delay.start()
        self.addCleanup(delay.stop)
        self.restart()

    def restart(self):
        self.daemon = TD.TwoBookDaemon(
            self.adapter, symbols=(SYMBOL,), sizing_preset="fixed", b4_mo_roll=True,
            state_path=str(self.directory / "state.json"), log_path=str(self.directory / "daemon.log"),
            trades_path=str(self.directory / "trades.jsonl"), heartbeat_path=str(self.directory / "hb.json"),
        )
        self.book = self.daemon._state["b4"]

    def signal_core(self, now=NOW):
        price = self.adapter.marks[SYMBOL]
        bar = {"t": now - EB.FOUR_H_MS, "close_t": now - 1,
               "o": price, "c": price, "h": price + 1, "l": price - 1, "v": 10}
        with patch.object(EB.B4MarketContext, "signal_b4", return_value=-1):
            self.daemon._step_b4_bars({}, {SYMBOL: [bar]}, self.adapter.marks, now - 1, now)

    def seed_short(self, book_key="b4"):
        """Open 0.4 short at 50,000, pay 8 entry fee, and arm the original stop."""
        book = self.daemon._state[book_key]
        pos = {
            "symbol": SYMBOL, "side": "short", "entry": PRICE, "qty": 0.4,
            "tranche": book_key.upper(), "leverage": 10, "sl": 52_500, "initial_sl": 52_500,
            "opened_ms": NOW - EB.FOUR_H_MS, "entry_fee": 8.0, "hh_since_entry": PRICE,
            "ll_since_entry": PRICE, "sl_cid": None, "sl_order_id": None, "trail_stage": "initial",
            "core_init_qty": 0.4, "core_init_lev": 2.0, "roll_count": 0, "last_roll_px": PRICE,
        }
        book["positions"][SYMBOL] = pos
        book["fees_paid"] = 8.0
        book["wallet"] -= 8.0
        self.adapter.set_position(0.4)
        self.daemon._arm_or_amend_sl(book_key, SYMBOL, pos, pos["sl"], PRICE, "initial")
        self.adapter.calls.clear()
        return pos

    def roll(self):
        self.adapter.marks[SYMBOL] = 45_000
        self.daemon._maybe_b4_mo_roll(SYMBOL, self.adapter.marks, NOW)

    def cross_stop(self):
        self.adapter.marks[SYMBOL] = 51_000
        return self.daemon._arm_or_amend_sl(
            "b4", SYMBOL, self.book["positions"][SYMBOL], 50_500, 51_000, "D1CH")

    def test_recovery_after_trade_written_before_outbox_ack_deduplicates_row(self):
        self.seed_short()
        self.adapter.next_reports = [report("FILLED", 0.4, 51_000, 3.0)]
        path = self.directory / "trades.jsonl"
        save = self.daemon._save

        def interrupt_ack():
            if path.exists() and not self.daemon._state.get("trade_outbox"):
                raise SystemExit("interrupted before committing trade delivery")
            save()

        with patch.object(self.daemon, "_save", side_effect=interrupt_ack):
            with self.assertRaises(SystemExit):
                self.cross_stop()
        original = path.read_bytes()
        self.assertEqual(len(original.splitlines()), 1)
        disk = json.loads((self.directory / "state.json").read_text())
        self.assertEqual(disk["trade_outbox"][0]["trade_id"], json.loads(original)["trade_id"])
        self.assertEqual(disk["b4"]["trade_count"], 1)

        self.restart()
        self.daemon.reconcile(self.adapter.marks)
        self.assertEqual(original, path.read_bytes())
        self.assertEqual(self.daemon._state["trade_outbox"], [])
        self.assertEqual(self.book["trade_count"], 1)
        self.assertAlmostEqual(self.book["wallet"], 10_000 - 8 - 400 - 3)

    def test_completed_protective_stop_does_not_receive_cancel(self):
        pos = self.seed_short()
        cid = pos["sl_cid"]
        self.adapter.orders[cid].update(report("FILLED", 0.4, 52_501, 2.0))
        self.adapter.set_position(0.0)
        self.daemon.reconcile(self.adapter.marks)
        self.assertFalse(self.adapter.calls_to("cancel_order"))
        self.assertEqual(self.book.get("retired_stops", {}), {})
        self.assertEqual(self.book["positions"], {})
        self.assertEqual(self.book["trade_count"], 1)

    def test_rejected_core_has_no_position_charge_or_stop(self):
        self.adapter.next_reports = [report("CANCELLED")]
        self.signal_core()
        self.assertEqual(len(self.adapter.calls_to("place_market_entry")), 1)
        self.assertEqual(self.book["positions"], {})
        self.assertEqual(self.book["wallet"], 10_000)
        self.assertEqual(self.book["fees_paid"], 0)
        self.assertEqual(self.adapter.calls_to("place_reduce_stop"), [])

    def test_delayed_terminal_partial_core_uses_reported_fee_price_and_qty(self):
        self.adapter.next_reports = [report("OPEN"), report("CANCELLED", 0.075, 49_975, 0.83)]
        self.signal_core()
        pos = self.book["positions"][SYMBOL]
        self.assertGreater(self.adapter.calls_to("place_market_entry")[0][3], 0.075)
        self.assertEqual((pos["qty"], pos["entry"], pos["entry_fee"]), (0.075, 49_975, 0.83))
        self.assertAlmostEqual(self.book["wallet"], 10_000 - 0.83)
        self.assertEqual(self.book["fees_paid"], 0.83)
        self.assertEqual(self.adapter.orders[pos["sl_cid"]]["qty"], 0.075)

    def test_terminal_fee_corrects_estimated_partial_entry_without_another_fill(self):
        qty, price, actual_fee = 0.075, 49_975, 0.83
        self.adapter.next_reports = [report("OPEN", qty, price, fee=None)]
        self.signal_core()
        pos = self.book["positions"][SYMBOL]
        original_stop = pos["sl_cid"]
        self.assertAlmostEqual(pos["entry_fee"], qty * price * TD.DEFAULT_TAKER_FEE_EST)
        (entry,) = self.adapter.calls_to("place_market_entry")
        self.adapter.set_position(qty, price)
        self.adapter.reports[entry[-1]] = [report("CANCELLED", qty, price, actual_fee)]

        self.restart()
        for _ in range(2):
            self.daemon.reconcile(self.adapter.marks)
        pos = self.book["positions"][SYMBOL]
        self.assertEqual((pos["qty"], pos["sl_cid"]), (qty, original_stop))
        self.assertAlmostEqual(pos["entry_fee"], actual_fee)
        self.assertAlmostEqual(self.book["fees_paid"], actual_fee)
        self.assertAlmostEqual(self.book["wallet"], 10_000 - actual_fee)
        self.assertEqual(len(self.adapter.calls_to("place_market_entry")), 1)

    def test_rejected_roll_leaves_core_and_roll_budget_untouched(self):
        core = self.seed_short()
        self.adapter.next_reports = [report("CANCELLED")]
        self.roll()
        self.assertEqual(len(self.adapter.calls_to("place_market_entry")), 1)
        self.assertEqual(set(self.book["positions"]), {SYMBOL})
        self.assertEqual(core["roll_count"], 0)
        self.assertEqual(core["last_roll_px"], PRICE)
        self.assertEqual(self.book["wallet"], 9_992)
        self.assertEqual(self.adapter.calls_to("place_reduce_stop"), [])

    def test_roll_partial_then_full_after_restart_uses_cumulative_fills_once(self):
        self.seed_short()
        self.adapter.next_reports = [report("OPEN", 0.04, 45_010, 0.7)]
        self.roll()
        roll_key = SYMBOL + "#R1"
        roll = self.book["positions"][roll_key]
        self.assertEqual(roll["qty"], 0.04)
        self.assertEqual(self.adapter.orders[roll["sl_cid"]]["qty"], 0.04)
        self.assertAlmostEqual(self.book["wallet"], 9_992 - 0.7)
        self.assertEqual(self.book["positions"][SYMBOL]["roll_count"], 1)

        (entry_call,) = self.adapter.calls_to("place_market_entry")
        qty, cid = entry_call[3:]
        self.assertAlmostEqual(qty, 0.1)
        self.adapter.set_position(0.4 + qty)
        self.adapter.reports[cid] = [report("FILLED", qty, 45_020, 1.8)]
        self.restart()
        for _ in range(2):
            self.daemon.reconcile(self.adapter.marks)
        roll = self.book["positions"][roll_key]
        self.assertAlmostEqual(roll["entry"], 45_020)
        self.assertAlmostEqual(roll["qty"], qty)
        self.assertAlmostEqual(roll["entry_fee"], 1.8)
        self.assertAlmostEqual(self.adapter.orders[roll["sl_cid"]]["qty"], qty)
        self.assertAlmostEqual(self.book["wallet"], 9_992 - 1.8)
        self.assertEqual(self.book["positions"][SYMBOL]["roll_count"], 1)
        self.assertEqual(len(self.adapter.calls_to("place_market_entry")), 1)

    def test_restart_after_execution_before_ack_recovers_original_core_order(self):
        def interrupt_after_exchange_accepts():
            raise SystemExit("simulated crash before client receives acknowledgement")

        self.adapter.after_submit = interrupt_after_exchange_accepts
        with self.assertRaises(SystemExit):
            self.signal_core()
        (entry,) = self.adapter.calls_to("place_market_entry")
        qty, cid = entry[3:]
        self.adapter.after_submit = None
        self.adapter.set_position(qty, 49_980)
        self.adapter.reports[cid] = [report("FILLED", qty, 49_980, 1.25)]
        self.restart()
        self.daemon.reconcile(self.adapter.marks)
        self.signal_core()
        pos = self.book["positions"][SYMBOL]
        self.assertAlmostEqual(pos["qty"], qty)
        self.assertEqual(pos["entry"], 49_980)
        self.assertAlmostEqual(self.book["wallet"], 9_998.75)
        self.assertAlmostEqual(self.adapter.orders[pos["sl_cid"]]["qty"], qty)
        self.assertEqual(len(self.adapter.calls_to("place_market_entry")), 1)

    def test_shared_position_change_during_timeout_does_not_create_b4_fill(self):
        self.seed_short(book_key="e0")
        self.adapter.next_reports = [TimeoutError("order query timeout")]
        self.adapter.after_submit = lambda: self.adapter.set_position(0.45)
        self.signal_core()
        self.restart()
        self.daemon.reconcile(self.adapter.marks)
        self.signal_core(NOW + EB.FOUR_H_MS)
        self.assertFalse(self.book["positions"])
        self.assertEqual(self.book["wallet"], 10_000)
        self.assertEqual(len(self.adapter.calls_to("place_market_entry")), 1)
        self.assertEqual(self.adapter.calls_to("place_reduce_stop"), [])

    def test_unknown_order_uses_only_its_deduplicated_execution_fills(self):
        self.adapter.next_reports = [TimeoutError("order query timeout")]
        self.adapter.after_submit = lambda: self.adapter.set_position(0.2, 49_995)
        bybit = EX.BybitAdapter("", "", backoff_path=str(self.directory / "backoff.json"))

        def execution_page(method, endpoint, params):
            self.assertEqual((method, endpoint), ("GET", "/v5/execution/list"))
            cid = self.adapter.calls_to("place_market_entry")[0][-1]
            self.assertEqual((params["symbol"], params["orderLinkId"]), (SYMBOL, cid))
            first = {"symbol": SYMBOL, "execType": "Trade", "orderLinkId": cid, "execId": "a",
                     "execQty": "0.08", "execPrice": "50010", "execFee": "0", "execTime": str(NOW)}
            if "cursor" not in params:
                rows = [first, {**first, "orderLinkId": "another-order", "execId": "ignored"}]
                return {"retCode": 0, "result": {"list": rows, "nextPageCursor": "page-2"}}
            self.assertEqual(params["cursor"], "page-2")
            second = {**first, "execQty": "0.12", "execPrice": "49985", "execId": "b"}
            return {"retCode": 0, "result": {"list": [first, second], "nextPageCursor": ""}}

        with patch.object(bybit, "_request", side_effect=execution_page):
            self.adapter.get_market_executions = bybit.get_market_executions
            self.signal_core()
        pos = self.book["positions"][SYMBOL]
        self.assertAlmostEqual(pos["qty"], 0.2)
        self.assertAlmostEqual(pos["entry"], 49_995)
        self.assertAlmostEqual(self.adapter.orders[pos["sl_cid"]]["qty"], 0.2)
        self.assertEqual(self.book["fees_paid"], 0)
        self.assertEqual(self.book["wallet"], 10_000)

    def test_zero_fill_close_keeps_original_position_and_stop(self):
        pos = self.seed_short()
        original = pos["sl_cid"]
        self.adapter.next_reports = [report("CANCELLED")]
        self.assertFalse(self.cross_stop())
        self.assertEqual(self.adapter.orders[original]["status"], "OPEN")
        self.assertEqual(self.book["positions"][SYMBOL]["qty"], 0.4)
        self.assertEqual(self.book["trade_count"], 0)
        self.assertEqual(self.book["wallet"], 9_992)
        self.assertEqual(self.adapter.calls_to("cancel_order"), [])

    def test_active_stop_waits_through_stale_parent_and_flat_position_after_restart(self):
        old = self.seed_short()["sl_cid"]
        self.adapter.set_position(0)
        self.adapter.reports[old] = [{"status": "UNKNOWN", "triggered": True}]
        self.daemon.reconcile(self.adapter.marks)
        self.restart()
        for stale in ({"status": "NOT_FOUND"}, {"status": "CANCELLED", "filled_qty": 0, "parent_only": True}):
            self.adapter.reports[old] = [stale]
            self.daemon.reconcile(self.adapter.marks)
            self.assertEqual(self.book["positions"][SYMBOL]["sl_cid"], old)
            self.assertTrue(self.daemon._market_symbol_pending(SYMBOL))
            self.assertFalse(self.cross_stop())
        self.assertFalse(self.adapter.calls_to("close_position_market"))
        self.assertFalse(self.adapter.calls_to("cancel_order"))
        self.assertEqual(self.book["trade_count"], 0)
        self.adapter.reports[old] = [report("FILLED", 0.4, 53_000, 4)]
        self.daemon.reconcile(self.adapter.marks)
        self.assertEqual(self.book["positions"], {})
        self.assertAlmostEqual(self.book["wallet"], 10_000 - 8 - 1_200 - 4)

    def test_unpriced_stop_uses_only_its_own_executions(self):
        old = self.seed_short()["sl_cid"]
        self.adapter.reports[old] = [report("FILLED", 0.4, 0, None)]
        self.adapter.set_position(0)
        fills = dict(report("UNKNOWN", 0.4, 52_600, 2), symbol=SYMBOL)
        miss = dict(fills, client_order_id="other")
        match = dict(fills, client_order_id=old)
        with patch.object(self.adapter, "get_market_executions", create=True, side_effect=[miss, match]) as lookup:
            self.daemon.reconcile(self.adapter.marks)
            self.assertEqual(self.book["positions"][SYMBOL]["qty"], 0.4)
            self.assertEqual(self.book["trade_count"], 0)
            self.daemon.reconcile(self.adapter.marks)
            self.assertEqual(lookup.call_args.args, (SYMBOL, old))
        self.assertFalse(self.book["positions"])
        self.assertEqual(self.book["trade_count"], 1)
        self.assertAlmostEqual(self.book["wallet"], 10_000 - 8 - 1_040 - 2)

    def test_triggered_active_stop_rearms_after_child_confirms_zero_fill(self):
        pos = self.seed_short()
        old = pos["sl_cid"]
        self.adapter.reports[old] = [{"status": "TRIGGERED", "filled_qty": None}]
        self.daemon.reconcile(self.adapter.marks)
        self.assertEqual(pos["sl_triggered_cid"], old)
        self.adapter.reports[old] = [report("CANCELLED", 0)]
        self.daemon.reconcile(self.adapter.marks)
        self.assertNotIn("sl_triggered_cid", pos)
        self.assertNotEqual(pos["sl_cid"], old)
        self.assertEqual(self.adapter.orders[pos["sl_cid"]]["qty"], 0.4)
        self.assertEqual(self.book["trade_count"], 0)

    def test_unknown_close_is_not_reissued_and_finishes_on_late_report(self):
        original = self.seed_short()["sl_cid"]
        self.adapter.next_reports = [report("NOT_FOUND")]
        self.assertFalse(self.cross_stop())
        self.restart()
        self.daemon.reconcile(self.adapter.marks)
        self.assertFalse(self.cross_stop())
        self.assertEqual(self.adapter.orders[original]["status"], "OPEN")
        (close_call,) = self.adapter.calls_to("close_position_market")
        cid = close_call[-1]
        self.adapter.reports[cid] = [report("FILLED", 0.4, 50_950, 3.25)]
        self.adapter.set_position(0)
        for _ in range(2):
            self.daemon.reconcile(self.adapter.marks)
        self.assertFalse(self.book["positions"])
        self.assertEqual(self.book["trade_count"], 1)
        self.assertAlmostEqual(self.book["wallet"], 9_992 - 380 - 3.25)
        self.assertEqual(self.adapter.orders[original]["status"], "CANCELLED")
        self.assertEqual(len(self.adapter.calls_to("close_position_market")), 1)

    def test_old_stop_fills_during_unconfirmed_market_close(self):
        original = self.seed_short()["sl_cid"]
        self.adapter.next_reports = [report("OPEN")]
        self.assertFalse(self.cross_stop())
        (close_call,) = self.adapter.calls_to("close_position_market")
        self.adapter.orders[original].update(report("FILLED", 0.4, 52_550, 4.1))
        self.adapter.reports[close_call[-1]] = [report("CANCELLED")]
        self.adapter.set_position(0)
        self.restart()
        for _ in range(2):
            self.daemon.reconcile(self.adapter.marks)
        self.assertFalse(self.book["positions"])
        self.assertEqual(self.book["trade_count"], 1)
        self.assertAlmostEqual(self.book["wallet"], 9_992 - 1_020 - 4.1)
        self.assertEqual(len(self.adapter.calls_to("close_position_market")), 1)

    def test_concurrent_partial_stop_and_market_reports_settle_each_fill_once(self):
        original = self.seed_short()["sl_cid"]
        self.adapter.next_reports = [report("OPEN")]
        self.assertFalse(self.cross_stop())
        (close_call,) = self.adapter.calls_to("close_position_market")
        self.adapter.orders[original].update(report("CANCELLED", 0.1, 52_550, 1.1))
        self.adapter.reports[close_call[-1]] = [report("CANCELLED", 0.3, 51_000, 3.0)]
        self.adapter.set_position(0)
        self.restart()
        for _ in range(2):
            self.daemon.reconcile(self.adapter.marks)
        self.assertFalse(self.book["positions"])
        self.assertEqual(self.book["trade_count"], 1)
        self.assertAlmostEqual(self.book["wallet"], 9_992 - 255 - 1.1 - 300 - 3.0)
        self.assertEqual(len(self.adapter.calls_to("close_position_market")), 1)

    def test_old_stop_fill_at_cancel_is_settled_on_its_own_leg_before_retry(self):
        self.seed_short("e0")
        old = self.seed_short()["sl_cid"]
        self.adapter.set_position(0.8)  # E0 and B4 each own 0.4 on the same side.
        self.adapter.next_reports = [report("CANCELLED", 0.15, 51_100, 1.5)]
        self.adapter.after_submit = lambda: self.adapter.set_position(0.65)
        cancel = self.adapter.cancel_order

        def fill_old_stop_at_cancel(sym, *, order_id=None, client_order_id=None):
            result = cancel(sym, order_id=order_id, client_order_id=client_order_id)
            if client_order_id == old:
                self.adapter.orders[old].update(report("CANCELLED", 0.05, 52_540, 0.55))
                self.adapter.set_position(0.6)
            return result

        with patch.object(self.adapter, "cancel_order", side_effect=fill_old_stop_at_cancel):
            self.cross_stop()
        self.adapter.after_submit = None
        self.adapter.next_reports = [report("OPEN")]
        self.restart()
        for _ in range(3):
            self.daemon.reconcile(self.adapter.marks)
        self.assertAlmostEqual(self.book["positions"][SYMBOL]["qty"], 0.2)
        self.assertAlmostEqual(self.book["positions"][SYMBOL]["entry_fee"], 4.0)
        self.assertAlmostEqual(self.book["wallet"], 9_992 - 165 - 127 - 2.05)
        self.assertAlmostEqual(self.book["realized_pnl"], -165 - 127 - 4 - 2.05)
        self.assertAlmostEqual(self.book["fees_paid"], 8 + 2.05)
        first, retry = self.adapter.calls_to("close_position_market")
        self.assertAlmostEqual(first[3], 0.4)
        self.assertAlmostEqual(retry[3], 0.2)

        self.adapter.reports[retry[-1]] = [report("FILLED", 0.2, 51_050, 2.0)]
        self.adapter.set_position(0.4)
        self.restart()
        for _ in range(2):
            self.daemon.reconcile(self.adapter.marks)
        self.assertFalse(self.book["positions"])
        self.assertEqual(self.book["trade_count"], 1)
        self.assertEqual(self.daemon._state["e0"]["positions"][SYMBOL]["qty"], 0.4)
        self.assertAlmostEqual(self.book["realized_pnl"], -165 - 127 - 210 - 8 - 4.05)
        self.assertAlmostEqual(self.book["wallet"], 10_000 + self.book["realized_pnl"])
        self.assertEqual(len(self.adapter.calls_to("close_position_market")), 2)

    def test_partial_close_settles_only_fill_and_reprotects_before_cancel(self):
        pos = self.seed_short()
        old = pos["sl_cid"]
        self.adapter.next_reports = [report("CANCELLED", 0.15, 51_100, 1.5)]
        self.adapter.after_submit = lambda: self.adapter.set_position(0.25)
        self.cross_stop()
        self.assertIn(SYMBOL, self.book["positions"])
        self.assertAlmostEqual(pos["qty"], 0.25)
        self.assertAlmostEqual(self.book["wallet"], 9_992 - 165 - 1.5)
        self.assertAlmostEqual(self.book["fees_paid"], 8 + 1.5)
        self.assertEqual(self.book["trade_count"], 0)
        self.assertAlmostEqual(self.book["realized_pnl"], -165 - 3 - 1.5)
        protection = self.adapter.orders[pos["sl_cid"]]
        self.assertAlmostEqual(protection["qty"], 0.25)
        self.assertGreater(protection["trigger_price"], 51_000)
        self.assertEqual(self.adapter.orders[old]["status"], "CANCELLED")
        sequence = [call[0] for call in self.adapter.calls]
        self.assertLess(sequence.index("query_market"), sequence.index("cancel_order"))
        self.assertLess(sequence.index("place_reduce_stop"), sequence.index("cancel_order"))

        self.restart()
        self.adapter.next_reports = [report("FILLED", 0.25, 51_000, 2.5)]
        self.adapter.after_submit = lambda: self.adapter.set_position(0)
        self.daemon.reconcile(self.adapter.marks)
        self.assertFalse(self.book["positions"])
        self.assertEqual(self.book["trade_count"], 1)
        self.assertAlmostEqual(self.book["realized_pnl"], -165 - 250 - 8 - 1.5 - 2.5)
        self.assertAlmostEqual(self.book["wallet"], 10_000 + self.book["realized_pnl"])
        rows = [json.loads(line) for line in (self.directory / "trades.jsonl").read_text().splitlines()]
        self.assertAlmostEqual(sum(row["qty"] for row in rows), 0.4)
        self.assertAlmostEqual(sum(row["net_pnl"] for row in rows), self.book["realized_pnl"])

    def test_new_crossed_stop_survives_unconfirmed_initial_stop_and_restart(self):
        qty = 0.2
        self.adapter.next_reports = [report("FILLED", qty, PRICE, 4.0)]
        query = self.adapter.get_order_by_cid

        def lagging_stop_query(sym, cid):
            if self.adapter.orders.get(cid, {}).get("reduce_only"):
                return {"status": "NOT_FOUND", "client_order_id": cid}
            return query(sym, cid)

        with patch.object(self.adapter, "get_order_by_cid", side_effect=lagging_stop_query):
            self.signal_core()
            self.adapter.set_position(qty)
            self.assertGreater(self.book["positions"][SYMBOL]["sl"], 51_000)
            self.adapter.next_reports = [report("OPEN")]
            self.cross_stop()  # D1CH at 50,500 is through the current mark of 51,000.

        self.restart()
        for _ in range(3):
            self.daemon.reconcile(self.adapter.marks)
        (close,) = self.adapter.calls_to("close_position_market")
        self.assertEqual(close[3], qty)
        self.adapter.reports[close[-1]] = [report("FILLED", qty, 51_010, 4.1)]
        self.adapter.set_position(0)
        self.daemon.reconcile(self.adapter.marks)
        self.assertEqual(self.book["positions"], {})
        self.assertEqual(self.book["trade_count"], 1)
        self.assertEqual(len(self.adapter.calls_to("close_position_market")), 1)
        row = json.loads((self.directory / "trades.jsonl").read_text())
        self.assertEqual(row["reason"], "D1CH_market")

    def test_unconfirmed_replacement_stop_keeps_old_stop_across_restart(self):
        pos = self.seed_short()
        old = pos["sl_cid"]
        self.adapter.next_reports = [report("CANCELLED", 0.1, 51_000, 1.0)]
        self.adapter.after_submit = lambda: self.adapter.set_position(0.3)
        query = self.adapter.get_order_by_cid

        def lagging_stop_query(sym, cid):
            if cid != old and self.adapter.orders.get(cid, {}).get("reduce_only"):
                return {"status": "NOT_FOUND", "client_order_id": cid}
            return query(sym, cid)

        with patch.object(self.adapter, "get_order_by_cid", side_effect=lagging_stop_query):
            self.cross_stop()
        (replacement,) = self.adapter.calls_to("place_reduce_stop")
        self.assertAlmostEqual(replacement[3], 0.3)
        self.assertEqual(self.adapter.orders[old]["status"], "OPEN")
        self.assertEqual(self.adapter.calls_to("cancel_order"), [])
        self.assertEqual(pos["sl_cid"], old)

        self.restart()
        self.adapter.next_reports = [report("OPEN")]
        self.daemon.reconcile(self.adapter.marks)
        self.assertEqual(self.adapter.orders[old]["status"], "CANCELLED")
        self.assertEqual(self.book["positions"][SYMBOL]["sl_cid"], replacement[-1])
        self.assertEqual(len(self.adapter.calls_to("place_reduce_stop")), 1)

    def test_partial_close_resize_failure_keeps_old_stop(self):
        pos = self.seed_short()
        old = pos["sl_cid"]
        self.adapter.next_reports = [report("CANCELLED", 0.1, 51_000, 1.0)]
        self.adapter.after_submit = lambda: self.adapter.set_position(0.3)
        self.adapter.fail_next_reduce_stop = True
        self.cross_stop()
        self.assertEqual(self.adapter.orders[old]["status"], "OPEN")
        self.assertEqual(self.adapter.calls_to("cancel_order"), [])
        self.assertAlmostEqual(self.book["positions"][SYMBOL]["qty"], 0.3)
        self.assertAlmostEqual(self.book["wallet"], 9_992 - 100 - 1)


if __name__ == "__main__":
    unittest.main()

"""Offline checks for market and stop placement outcomes."""
from __future__ import annotations

import io
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

if __package__:
    from . import test_market_fills as fills
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import test_market_fills as fills

from bot import exchange as EX
from bot import twobook_daemon as TD


SYMBOL = fills.SYMBOL
PRICE = fills.PRICE


class AdapterOutcomeTests(unittest.TestCase):
    def test_bybit_local_backoff_and_http_429_have_distinct_outcomes(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = EX.BybitAdapter("test", "test", backoff_path=str(Path(tmp) / "backoff.json"))
            http_429 = urllib.error.HTTPError("https://exchange.invalid", 429, "busy", {}, io.BytesIO(b"busy"))
            with patch.object(EX, "_urlopen_deadline", side_effect=http_429) as send, patch.object(adapter, "sync_server_time"):
                adapter._backoff_until = time.time() + 60
                local = adapter.place_market_entry(SYMBOL, "short", 0.2, "local")
                send.assert_not_called()
                adapter._backoff_until = 0
                remote = adapter.place_market_entry(SYMBOL, "short", 0.2, "remote")
                self.assertEqual(send.call_count, 1)
            self.assertEqual(local["error"]["retCode"], remote["error"]["retCode"])
            self.assertEqual(EX.order_submission_outcome(local), "not_sent")
            self.assertEqual(EX.order_submission_outcome(remote), "unknown")

    def test_binance_sync_refusal_requires_specific_error_on_client_response(self):
        adapter = EX.BinanceAdapter(public_only=True)
        adapter.E = Mock()
        cases = [
            ({"ERR": "BACKOFF"}, "not_sent"), ({"ERR": "CONFIG"}, "not_sent"),
            ({"ERR": "NET"}, "unknown"), ({"ERR": 400}, "unknown"),
            ({"ERR": 429, "body": {"code": -1003}}, "unknown"),
            ({"ERR": 503, "body": {"code": -2019}}, "unknown"),
        ]
        for code in (-1106, -1110, -2019, -2022, -4061, -4164):
            cases.append(({"ERR": 400, "body": {"code": code}}, "rejected"))
        for code in (-4116, -4117, -1007, -2010, -9999):
            cases.append(({"ERR": 400, "body": {"code": code}}, "unknown"))
        for raw, expected in cases:
            with self.subTest(raw=raw):
                adapter.E.market.return_value = adapter.E.place_algo.return_value = raw
                market = adapter.place_market_entry(SYMBOL, "short", 0.2, "market")
                stop = adapter.place_reduce_stop(SYMBOL, "short", 0.2, 52_000, "stop")
                self.assertEqual(EX.order_submission_outcome(market), expected)
                self.assertEqual(EX.order_submission_outcome(stop), expected)


class OrderJournalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.adapter = fills.MarketAdapter()
        sleep = patch.object(TD.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        self.restart()

    def restart(self):
        self.daemon = TD.TwoBookDaemon(
            self.adapter, symbols=(SYMBOL,), sizing_preset="fixed",
            state_path=str(self.root / "state.json"), log_path=str(self.root / "daemon.log"),
            trades_path=str(self.root / "trades.jsonl"), heartbeat_path=str(self.root / "hb.json"),
        )
        self.book = self.daemon._state["b4"]

    def submit_entry(self, cid):
        order = {"kind": "entry", "cid": cid, "symbol": SYMBOL, "side": "short", "qty": 0.2,
                 "pos_key": SYMBOL, "opened_ms": fills.NOW, "leverage": 10, "equity_before": 10_000}
        return self.daemon._submit_market_order("b4", order, PRICE)

    def seed_position(self):
        self.adapter.next_reports = [fills.report("FILLED", 0.2, PRICE, 4.0)]
        self.adapter.set_position(0.2)
        self.assertTrue(self.submit_entry("initial-entry"))
        self.adapter.calls.clear()
        return self.book["positions"][SYMBOL]

    def test_local_and_definite_failures_release_entries_across_restart(self):
        errors = [{"ERR": "BACKOFF"}, {"retCode": -429, "request_sent": False},
                  *({"ERR": 400, "body": {"code": c}} for c in (-2019, -2022, -4061, -4164))]
        for i, error in enumerate(errors):
            with self.subTest(error=error):
                with patch.object(self.adapter, "place_market_entry", return_value={"ok": False, "error": error}):
                    self.assertFalse(self.submit_entry(f"entry-{i}"))
                self.restart()
                self.assertFalse(self.daemon._market_symbol_pending(SYMBOL))
                self.assertEqual(self.book["positions"], {})
        self.seed_position()
        self.assertEqual(self.book["positions"][SYMBOL]["qty"], 0.2)

    def test_unsent_close_preserves_stop_and_retries_after_restart(self):
        pos = self.seed_position()
        old_stop = pos["sl_cid"]
        self.adapter.marks[SYMBOL] = 51_000
        with patch.object(self.adapter, "close_position_market", return_value={"ok": False, "error": {"ERR": "BACKOFF"}}):
            self.assertFalse(self.daemon._arm_or_amend_sl("b4", SYMBOL, pos, 50_500, 51_000, "D1CH"))
        self.assertTrue(pos["market_close_retry"])
        self.assertFalse(self.book["market_orders"])
        self.assertEqual(self.adapter.orders[old_stop]["status"], "OPEN")
        self.restart()
        self.adapter.next_reports = [fills.report("FILLED", 0.2, 51_001, 0)]
        self.adapter.after_submit = lambda: self.adapter.set_position(0)
        self.daemon.reconcile(self.adapter.marks)
        self.assertEqual(len(self.adapter.calls_to("close_position_market")), 1)
        self.assertEqual(self.book["trade_count"], 1)
        self.assertEqual(self.book["positions"], {})

    def test_local_backoff_allows_the_same_signal_id_after_recovery(self):
        with patch.object(self.adapter, "place_market_entry", return_value={"ok": False, "error": {"ERR": "BACKOFF"}}):
            self.assertFalse(self.submit_entry("same-signal"))
        self.restart()
        self.adapter.next_reports = [fills.report("FILLED", 0.2, PRICE, 4)]
        self.adapter.set_position(0.2)
        self.assertTrue(self.submit_entry("same-signal"))
        self.assertEqual(self.book["positions"][SYMBOL]["entry_cid"], "same-signal")

    def test_stop_transport_exception_keeps_old_stop_and_candidate_id(self):
        pos = self.seed_position()
        old = pos["sl_cid"]
        with patch.object(self.adapter, "place_reduce_stop", side_effect=TimeoutError("lost reply")) as send:
            self.assertFalse(self.daemon._arm_or_amend_sl("b4", SYMBOL, pos, 52_000, PRICE, "D1CH"))
            self.assertEqual(send.call_count, 1)
            candidate = pos["sl_replacement"]["cid"]
            self.restart()
            self.daemon.reconcile(self.adapter.marks)
            self.assertEqual(send.call_count, 1)
        self.assertEqual(self.book["positions"][SYMBOL]["sl_replacement"]["cid"], candidate)
        self.assertEqual(self.adapter.orders[old]["status"], "OPEN")

    def test_unknown_market_waits_for_original_cid(self):
        with patch.object(self.adapter, "place_market_entry", return_value={
                "ok": False, "error": {"ERR": 400, "body": {"code": -4116}}}) as send:
            self.assertFalse(self.submit_entry("unknown"))
            self.restart()
            self.daemon.reconcile(self.adapter.marks)
            self.assertFalse(self.submit_entry("second"))
            self.assertEqual(send.call_count, 1)
        self.assertIn("unknown", self.book["market_orders"])
        self.adapter.reports["unknown"] = [fills.report("FILLED", 0.2, PRICE, 4)]
        self.adapter.set_position(0.2)
        self.daemon.reconcile(self.adapter.marks)
        self.assertFalse(self.book["market_orders"])
        self.assertEqual(self.book["positions"][SYMBOL]["qty"], 0.2)

    def test_failed_first_stop_post_releases_candidate_and_keeps_prior_protection(self):
        pos = self.seed_position()
        old = pos["sl_cid"]
        for error in ({"ERR": 400, "body": {"code": -4164}}, {"ERR": "BACKOFF"}, {"retCode": -429, "request_sent": False}):
            with self.subTest(error=error), patch.object(self.adapter, "place_reduce_stop", return_value={"ok": False, "error": error}):
                self.assertFalse(self.daemon._arm_or_amend_sl("b4", SYMBOL, pos, 52_000, PRICE, "D1CH"))
                self.assertNotIn("sl_replacement", pos)
                self.assertEqual(pos["sl_cid"], old)
                self.assertEqual(self.adapter.orders[old]["status"], "OPEN")
        self.assertTrue(self.daemon._arm_or_amend_sl("b4", SYMBOL, pos, 52_000, PRICE, "D1CH"))
        self.assertEqual(self.adapter.orders[old]["status"], "CANCELLED")

    def test_unknown_stop_and_legacy_intent_are_queried_without_a_second_post(self):
        pos = self.seed_position()
        old = pos["sl_cid"]
        with patch.object(self.adapter, "place_reduce_stop", return_value={"ok": False, "error": {"ERR": "NET"}}) as send:
            self.assertFalse(self.daemon._arm_or_amend_sl("b4", SYMBOL, pos, 52_000, PRICE, "D1CH"))
            self.assertEqual(send.call_count, 1)
        replacement = pos["sl_replacement"]["cid"]
        self.restart()
        pos = self.book["positions"][SYMBOL]
        with patch.object(self.adapter, "place_reduce_stop", return_value={"ok": False, "error": {"ERR": "BACKOFF"}}) as resend:
            self.daemon.reconcile(self.adapter.marks)
            self.assertEqual(pos["sl_replacement"]["cid"], replacement)
            self.assertEqual(self.adapter.orders[old]["status"], "OPEN")
            self.adapter.orders[replacement] = {"status": "OPEN", "client_order_id": replacement, "order_id": "late",
                                                "symbol": SYMBOL, "qty": 0.2, "trigger_price": 52_000, "reduce_only": True}
            self.daemon.reconcile(self.adapter.marks)
            resend.assert_not_called()
        self.assertEqual(pos["sl_cid"], replacement)
        self.assertEqual(self.adapter.orders[old]["status"], "CANCELLED")


if __name__ == "__main__":
    unittest.main()

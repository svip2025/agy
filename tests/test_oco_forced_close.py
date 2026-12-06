"""E0 must flatten only the spare leg of a double-filled OCO, across ticks and restarts."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if __package__:
    from .test_market_fills import MarketAdapter, PRICE, SYMBOL, report
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from test_market_fills import MarketAdapter, PRICE, SYMBOL, report

from bot import twobook_daemon as TD


class OcoForcedCloseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.adapter = MarketAdapter()
        self.adapter.k1_map[SYMBOL] = []
        # BTCUSDC is already registered. Keep fake exchange filters local to these tests.
        filters = patch.object(TD.EX, "install_symbol_filters")
        filters.start()
        self.addCleanup(filters.stop)
        sleep = patch.object(TD.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        self.restart()

    def restart(self):
        self.daemon = TD.TwoBookDaemon(
            self.adapter, symbols=(SYMBOL,),
            state_path=str(self.root / "state.json"), trades_path=str(self.root / "trades.jsonl"),
            heartbeat_path=str(self.root / "hb.json"), log_path=str(self.root / "daemon.log"),
        )
        self.book = self.daemon._state["e0"]

    def double_fill(self, secondary):
        pending = {}
        for side in ("long", "short"):
            cid = "entry-" + side
            sl = PRICE - 500 if side == "long" else PRICE + 500
            pending[side] = {"cid": cid, "trigger": PRICE, "sl": sl, "struct_sl": sl, "qty": 0.2}
            self.adapter.orders[cid] = {
                **report("FILLED", 0.2, PRICE, 1.0), "symbol": SYMBOL, "client_order_id": cid,
                "updated_ms": 2 if side == secondary else 1,
            }
            self.adapter.positions_list.append({"symbol": SYMBOL, "side": side, "qty": 0.2, "entry": PRICE})
        self.book["pending"][SYMBOL] = pending
        self.daemon._save()
        return f"{SYMBOL}#OCO_{secondary}"

    def exchange_qty(self, side, qty):
        others = [p for p in self.adapter.positions_list if p["side"] != side]
        if qty:
            others.append({"symbol": SYMBOL, "side": side, "qty": qty, "entry": PRICE})
        self.adapter.positions_list = others

    def closes(self):
        return self.adapter.calls_to("close_position_market")

    def test_terminal_zero_then_favorable_gap_retries_short_after_restart(self):
        secondary = self.double_fill("short")
        self.adapter.next_reports = [report("CANCELLED")]
        self.daemon.tick()
        self.assertEqual(len(self.closes()), 1)
        self.assertEqual(self.book["positions"][secondary]["qty"], 0.2)
        self.adapter.marks[SYMBOL] = PRICE - 2
        self.restart()
        self.adapter.next_reports = [report("FILLED", 0.2, PRICE - 2, 1.0)]
        self.adapter.after_submit = lambda: self.exchange_qty("short", 0)
        self.daemon.tick()
        self.daemon.tick()
        self.assertEqual([(c[2], c[3]) for c in self.closes()], [("short", 0.2), ("short", 0.2)])
        self.assertEqual(set(self.book["positions"]), {SYMBOL})
        self.assertEqual(self.book["positions"][SYMBOL]["side"], "long")
        self.assertEqual(self.book["trade_count"], 1)
        trade = json.loads((self.root / "trades.jsonl").read_text())
        self.assertEqual(trade["reason"], "oco_whipsaw_market")

    def test_unknown_partial_long_waits_for_original_then_retries_only_remaining(self):
        secondary = self.double_fill("long")
        self.adapter.next_reports = [report("OPEN", 0.07, PRICE, 0.3)]
        self.adapter.after_submit = lambda: self.exchange_qty("long", 0.13)
        self.daemon.tick()
        cid = self.closes()[0][-1]
        self.assertAlmostEqual(self.book["positions"][secondary]["qty"], 0.13)
        self.adapter.marks[SYMBOL] = PRICE + 7
        self.adapter.reports[cid] = [report("NOT_FOUND")]
        self.restart()
        self.daemon.tick()
        self.daemon.tick()
        self.assertEqual(len(self.closes()), 1)
        self.adapter.reports[cid] = [report("CANCELLED", 0.07, PRICE, 0.3)]
        self.daemon.tick()
        self.assertEqual(len(self.closes()), 1)
        self.adapter.next_reports = [report("FILLED", 0.13, PRICE + 7, 0.6)]
        self.adapter.after_submit = lambda: self.exchange_qty("long", 0)
        self.daemon.tick()
        self.assertEqual(len(self.closes()), 2)
        self.assertAlmostEqual(self.closes()[-1][3], 0.13)
        self.assertEqual(set(self.book["positions"]), {SYMBOL})
        self.assertEqual(self.book["trade_count"], 1)
        trade = json.loads((self.root / "trades.jsonl").read_text())
        self.assertAlmostEqual(trade["qty"], 0.2)
        self.assertAlmostEqual(trade["exit_fee"], 0.9)

    def test_recovers_old_price_retry_and_then_old_stop_with_retry_cleared(self):
        secondary = self.double_fill("short")
        self.adapter.next_reports = [report("CANCELLED")]
        self.daemon.tick()
        lot = self.book["positions"][secondary]
        lot["market_close_retry"] = {"sl": PRICE - 1, "reason": "oco_whipsaw"}
        self.daemon._save()
        self.adapter.marks[SYMBOL] = PRICE - 4
        self.restart()
        self.daemon.tick()
        self.assertEqual(len(self.closes()), 2)

        # An older daemon may also have adopted an ordinary stop and cleared the exit flag.
        lot = self.book["positions"][secondary]
        old = self.adapter.place_reduce_stop(SYMBOL, "short", 0.2, PRICE - 1, "legacy-stop")
        lot.pop("market_close_retry", None)
        lot.update(sl=PRICE - 1, sl_cid="legacy-stop", sl_order_id=old["order_id"], sl_qty=0.2)
        self.adapter.orders["legacy-stop"]["filled_qty"] = 0.0
        self.daemon._save()
        self.restart()
        self.adapter.next_reports = [report("OPEN")]
        self.daemon.tick()
        self.daemon.tick()
        self.assertEqual(len(self.closes()), 3)
        self.assertEqual(self.adapter.orders["legacy-stop"]["status"], "OPEN")
        self.assertAlmostEqual(self.book["positions"][secondary]["qty"], 0.2)
        self.adapter.reports[self.closes()[-1][-1]] = [report("FILLED", 0.2, PRICE - 4, 0.8)]
        self.exchange_qty("short", 0)
        self.daemon.tick()
        self.assertEqual(self.adapter.orders["legacy-stop"]["status"], "CANCELLED")
        self.assertEqual(set(self.book["positions"]), {SYMBOL})
        self.assertEqual(self.book["trade_count"], 1)

    def test_restart_after_primary_stop_interruption_preserves_both_fill_records(self):
        secondary = self.double_fill("short")
        with patch.object(self.adapter, "place_reduce_stop", side_effect=SystemExit("interrupted")):
            with self.assertRaisesRegex(SystemExit, "interrupted"):
                self.daemon.tick()
        self.restart()
        self.assertIn(secondary, self.book["positions"])
        self.assertAlmostEqual(self.book["fees_paid"], 2.0)
        self.adapter.next_reports = [report("FILLED", 0.2, PRICE, 0.7)]
        self.adapter.after_submit = lambda: self.exchange_qty("short", 0)
        self.daemon.tick()
        self.assertEqual(len(self.closes()), 1)
        self.assertEqual(set(self.book["positions"]), {SYMBOL})
        self.assertAlmostEqual(self.book["fees_paid"], 2.7)


if __name__ == "__main__":
    unittest.main()

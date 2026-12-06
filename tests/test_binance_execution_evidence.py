"""Only executions attributable to the requested Binance order enter the journal."""
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot.exchange import BinanceAdapter


class BinanceExecutionEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.adapter = BinanceAdapter(public_only=True)
        self.adapter.E = Mock()
        self.sym = "BTCUSDC"
        self.cid = "entry-1"
        self.order = {"symbol": self.sym, "clientOrderId": self.cid, "orderId": 123}
        self.parent = {"symbol": self.sym, "clientAlgoId": self.cid, "actualOrderId": "123"}
        self.fill = {"id": 0, "symbol": self.sym, "orderId": 123, "qty": "0.02",
                     "price": "61000", "commission": "0.1", "commissionAsset": "USDC", "time": 12345}

    def test_other_orders_and_symbols_cannot_supply_execution_evidence(self):
        for regular, parent in (
            (dict(self.order, clientOrderId="other"), dict(self.parent, clientAlgoId="other")),
            (dict(self.order, symbol="ETHUSDC"), dict(self.parent, symbol="ETHUSDC")),
            ({}, dict(self.parent, actualOrderId="0")),
        ):
            with self.subTest(regular=regular, parent=parent):
                self.adapter.E.req.reset_mock()
                self.adapter.E.req.side_effect = [regular, parent]
                self.assertEqual(self.adapter.get_market_executions(self.sym, self.cid), {})
                self.assertEqual(self.adapter.E.req.call_count, 2)

    def test_complete_history_uses_actual_trades_and_rejects_a_possibly_truncated_page(self):
        self.adapter.E.req.side_effect = [self.order, [self.fill, dict(self.fill)]]
        report = self.adapter.get_market_executions(self.sym, self.cid)
        self.assertEqual((report["filled_qty"], report["avg_price"], report["fee"]), (0.02, 61000, 0.1))
        page = [dict(self.fill, id=i) for i in range(1000)]
        for qty in (None, "22"):
            with self.subTest(reported_qty=qty):
                self.adapter.E.req.side_effect = [dict(self.order, executedQty=qty), page]
                self.assertEqual(self.adapter.get_market_executions(self.sym, self.cid), {})
        self.adapter.E.req.side_effect = [dict(self.order, executedQty="20"), page]
        self.assertEqual(self.adapter.get_market_executions(self.sym, self.cid)["filled_qty"], 20)


if __name__ == "__main__":
    unittest.main()

"""Offline Bybit execution lookup and fee normalization contract tests."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bot.exchange import BybitAdapter


class BybitExecutionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.adapter = BybitAdapter("", "", backoff_path=os.path.join(tmp.name, "backoff.json"))

    @staticmethod
    def fill(exec_id, qty, price, fee="0", **fields):
        return {
            "execId": exec_id, "symbol": "BTCUSDT", "orderLinkId": "market-1", "execType": "Trade",
            "execQty": str(qty), "execPrice": str(price), "execFee": fee, "execTime": "1000", **fields,
        }

    @staticmethod
    def page(rows, cursor=""):
        return {"retCode": 0, "result": {"list": rows, "nextPageCursor": cursor}}

    def test_execution_pages_only_count_unique_trades_for_requested_order(self):
        first = self.fill("a", 1, 100)
        second = self.fill("b", 2, 112, "-0.01", execValue="224", execTime="2000", feeCurrency="USDT")
        extra = [self.fill("x1", 9, 99, orderLinkId="another"),
                 self.fill("x2", 9, 99, symbol="ETHUSDT"),
                 self.fill("x3", 9, 99, execType="Funding")]
        self.adapter._request = Mock(side_effect=[self.page([second, *extra], "next"), self.page([second, first])])
        actual = self.adapter.get_market_executions("BTCUSDT", "market-1")
        self.assertEqual(actual["filled_qty"], 3)
        self.assertEqual(actual["filled_value"], 324)
        self.assertEqual(actual["avg_price"], 108)
        self.assertEqual(actual["fee"], -0.01)
        self.assertEqual(actual["updated_ms"], 2000)
        self.assertEqual(actual["status"], "UNKNOWN")
        first_query, next_query = self.adapter._request.call_args_list
        self.assertEqual(first_query.args[:2], ("GET", "/v5/execution/list"))
        self.assertEqual(first_query.args[2], {"category": "linear", "symbol": "BTCUSDT", "orderLinkId": "market-1", "limit": 100})
        self.assertEqual(next_query.args[2]["cursor"], "next")

    def test_unfinished_or_inconsistent_pages_never_return_partial_evidence(self):
        fill = self.fill("a", 1, 100)
        for bad_page in ({"retCode": 10006}, self.page([], "next"), self.page([{**fill, "execQty": "bad"}]),
                         self.page([{**fill, "execQty": "9"}]), {"retCode": 0, "result": {}}):
            with self.subTest(bad_page=bad_page):
                self.adapter._request = Mock(side_effect=[self.page([fill], "next"), bad_page])
                self.assertEqual(self.adapter.get_market_executions("BTCUSDT", "market-1"), {})

    def test_aggregate_fee_preserves_zero_and_unknown_currency(self):
        for fee, currency, expected in (("0", "USDT", 0), ("", "USDT", None), ("3", "MNT", None)):
            with self.subTest(fee=fee, currency=currency):
                item = self.fill("a", 1, 100, fee=fee, feeCurrency=currency)
                self.adapter._request = Mock(return_value=self.page([item]))
                info = self.adapter.get_market_executions("BTCUSDT", "market-1")
                self.assertEqual(info["filled_qty"], 1)
                self.assertEqual(info["fee"], expected)

    def test_order_fee_prefers_settle_currency_and_preserves_zero_or_missing(self):
        cases = (
            ({"cumFeeDetail": {"USDC": "0"}, "cumExecFee": "9"}, 0.0),
            ({"cumFeeDetail": {"USDC": "-1.25"}}, -1.25),
            ({"cumExecFee": "0.75"}, 0.75),
            ({"cumFeeDetail": {"MNT": "12"}, "cumExecFee": "0"}, None),
            ({}, None),
        )
        for fields, expected in cases:
            with self.subTest(fields=fields):
                got = self.adapter._normalize_order({"orderStatus": "PartiallyFilledCanceled", **fields}, "USDC")
                self.assertEqual(got["status"], "CANCELLED")
                self.assertEqual(got["fee"], expected)
                self.assertIsNone(got["filled_qty"])
        cancelled = self.adapter._normalize_order({"orderStatus": "Cancelled", "cumExecQty": "0"})
        self.assertEqual(cancelled["filled_qty"], 0)
        self.assertIsNone(cancelled["filled_value"])
        filled = self.adapter._normalize_order({"orderStatus": "Filled", "cumExecQty": "3", "cumExecValue": "321.23456789"})
        self.assertEqual(filled["filled_value"], 321.23456789)

    def test_order_lookup_requires_matching_symbol_and_client_id(self):
        requested = {"symbol": "BTCUSDT", "orderLinkId": "stop-1", "orderStatus": "Cancelled", "cumExecQty": "0"}
        unrelated = [{**requested, "symbol": "ETHUSDT"}, {**requested, "orderLinkId": "stop-2"}]
        self.adapter._request = Mock(side_effect=[self.page(unrelated), self.page([]), self.page([*unrelated, requested])])
        info = self.adapter.get_order_by_cid("BTCUSDT", "stop-1")
        self.assertEqual((info["symbol"], info["client_order_id"], info["status"]), ("BTCUSDT", "stop-1", "CANCELLED"))
        self.assertEqual(self.adapter._request.call_count, 3)

    def test_order_lookup_queries_stop_order_history_and_normalizes_deactivated_qty(self):
        deactivated = {"symbol": "BTCUSDT", "orderLinkId": "stop-deact", "orderStatus": "Deactivated", "cumExecQty": ""}
        # realtime StopOrder -> empty, realtime Order -> empty, history Order -> empty, history StopOrder -> hit
        self.adapter._request = Mock(side_effect=[self.page([]), self.page([]), self.page([]), self.page([deactivated])])
        info = self.adapter.get_order_by_cid("BTCUSDT", "stop-deact")
        self.assertEqual(info["status"], "CANCELLED")
        self.assertEqual(info["raw_status"], "Deactivated")
        self.assertEqual(info["filled_qty"], 0.0)
        self.assertEqual(self.adapter._request.call_count, 4)
        self.assertEqual(self.adapter._request.call_args_list[2].args[2]["orderFilter"], "Order")
        self.assertEqual(self.adapter._request.call_args_list[3].args[2]["orderFilter"], "StopOrder")


if __name__ == "__main__":
    unittest.main()

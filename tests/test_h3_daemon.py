#!/usr/bin/env python3
"""Offline unit tests for Book C (1H H3_crowded_exhaustion, PaperAdapter GTX, H3Daemon, Web API)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot import exchange as EX
from bot import h3_daemon as HD
from bot import h3_exhaustion as H3
from bot import rules as R
from web import data as WD


class _StubMarketAdapter:
    """Offline public market stub (zero network)."""

    exchange_name = "binance"
    settle_coin = "USDT"

    def __init__(self) -> None:
        self.marks: dict[str, float] = {"SOLUSDT": 100.0, "ILLIQUSDT": 50.0}
        self.funding_by_sym: dict[str, list[dict]] = {}
        self.scan_calls = 0

    def backoff_remaining(self) -> float:
        return 0.0

    def get_mark_price(self, sym: str) -> float:
        return float(self.marks[sym])

    def get_all_mark_prices(self) -> dict[str, float]:
        return dict(self.marks)

    def get_funding_rates(self, sym: str, limit: int = 200) -> list[dict]:
        return list(self.funding_by_sym.get(sym, []))[-limit:]


def _make_crowded_long_snapshot(bar_close_ms: int, *, quote_vol_per_bar: float = 2_000_000.0) -> dict:
    """Construct 40 closed 1H bars ending in an overextended bearish unwind candle + extreme positive funding."""
    bars = []
    px = 90.0
    for idx in range(40):
        c_ms = bar_close_ms - (39 - idx) * H3.HOUR_MS
        o_ms = c_ms - H3.HOUR_MS + 1
        if idx < 27:
            o = px
            c = px + 0.05
            h = c + 0.40
            l = o - 0.40
            tbq = quote_vol_per_bar * 0.52
        elif idx < 39:
            # Strong 12-bar run-up pushing ret12_z >> 1.2
            o = px
            c = px + 0.90
            h = c + 0.50
            l = o - 0.20
            tbq = quote_vol_per_bar * 0.60
        else:
            # Exhaustion bearish reversal bar with aggressive taker sell (tbr = 0.35 <= 0.46)
            o = px + 0.40
            c = px - 0.30
            h = o + 0.30
            l = c - 0.20
            tbq = quote_vol_per_bar * 0.35
        px = c
        bars.append(
            {
                "t": o_ms,
                "close_t": c_ms,
                "o": round(o, 4),
                "h": round(h, 4),
                "l": round(l, 4),
                "c": round(c, 4),
                "v": round(quote_vol_per_bar / c, 2),
                "qv": float(quote_vol_per_bar),
                "tbq": float(tbq),
            }
        )

    # 30 days of normal 0.01% funding followed by an extreme +0.08% spike at bar_close_ms - 60_000
    funding = []
    for k in range(95, 0, -1):
        fts = bar_close_ms - k * 8 * H3.HOUR_MS
        rate = 0.0001 + (0.00002 if k % 2 == 0 else -0.00001)
        funding.append({"ts": fts, "rate": rate})
    funding.append({"ts": bar_close_ms - 60_000, "rate": 0.00085})

    oi = [
        {"ts": bar_close_ms - 2 * H3.HOUR_MS, "oi": 1_000_000.0},
        {"ts": bar_close_ms - H3.HOUR_MS, "oi": 1_020_000.0},
        {"ts": bar_close_ms - 1000, "oi": 995_000.0},  # -2.45% OI unwind
    ]
    return {"bars": bars, "funding": funding, "oi": oi}


class H3ExhaustionAndDaemonTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = os.path.join(self.tmp.name, "runtime")
        os.makedirs(self.runtime, exist_ok=True)
        EX.install_symbol_filters(
            {
                "SOLUSDT": EX.ExchangeFilter("SOLUSDT", tick=0.01, step=0.1, min_qty=0.1, min_notional=5.0),
                "ILLIQUSDT": EX.ExchangeFilter("ILLIQUSDT", tick=0.01, step=0.1, min_qty=0.1, min_notional=5.0),
            }
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_cross_section_filters_illiquid_and_triggers_crowded_exhaustion(self) -> None:
        bar_close = 1_765_000_800_000 - 1
        snaps = {
            "SOLUSDT": _make_crowded_long_snapshot(bar_close, quote_vol_per_bar=2_000_000.0),   # 24h = 48M >= 10M
            "ILLIQUSDT": _make_crowded_long_snapshot(bar_close, quote_vol_per_bar=100_000.0),   # 24h = 2.4M < 10M
        }
        res = H3.evaluate_h3_cross_section(snaps, top_n=50, min_24h_vol=10_000_000.0, max_per_bar=2)
        self.assertEqual(res["universe_count"], 2)
        self.assertEqual(res["pit_eligible_count"], 1)
        self.assertEqual(len(res["signals"]), 1)
        sig = res["signals"][0]
        self.assertEqual(sig["symbol"], "SOLUSDT")
        self.assertEqual(sig["signal"], "short")
        self.assertEqual(sig["tag"], "crowded_long_exhaust")
        self.assertGreaterEqual(sig["funding_z"], 1.6)
        self.assertGreaterEqual(sig["ret12_z"], 1.2)
        self.assertLess(sig["oi_chg_pct"], -0.10)

    def test_dynamic_volatility_leverage_cap(self) -> None:
        # 1x always stays 1x
        self.assertEqual(H3.compute_effective_leverage(1, 0.04, max_slot_loss_pct=0.20), 1)
        # Normal 1.5*ATR = 4.5% => 3x * 4.5% = 13.5% <= 20% => full 3x
        self.assertEqual(H3.compute_effective_leverage(3, 0.045, max_slot_loss_pct=0.20), 3)
        # High vol 1.5*ATR = 9.0% => floor(0.20 / 0.09) = 2x
        self.assertEqual(H3.compute_effective_leverage(3, 0.09, max_slot_loss_pct=0.20), 2)
        # Extreme parabolic vol 1.5*ATR = 18.0% => floor(0.20 / 0.18) = 1x (prevents 3x liquidation)
        self.assertEqual(H3.compute_effective_leverage(3, 0.18, max_slot_loss_pct=0.20), 1)

    def test_paper_post_only_rejection_and_spread_penetration(self) -> None:
        stub = _StubMarketAdapter()
        paper = EX.PaperAdapter(
            stub,
            ledger_path=os.path.join(self.runtime, "po_ledger.json"),
            maker_fee=0.0002,
            taker_fee=0.0005,
            initial_wallet=50_000.0,
        )
        paper.on_tick({"SOLUSDT": 100.0})

        # Short Post-Only at 99.90 <= mark 100.00 must be rejected (-5022)
        rej = paper.place_post_only_entry("SOLUSDT", "short", 10.0, 99.90, "CID_REJ", half_spread_frac=0.001)
        self.assertFalse(rej["ok"])
        self.assertTrue(rej.get("post_only_rejected"))

        # Short Post-Only at 101.00 > mark 100.00 rests in book
        acc = paper.place_post_only_entry("SOLUSDT", "short", 10.0, 101.00, "CID_OK", half_spread_frac=0.001)
        self.assertTrue(acc["ok"])

        # Mere touch at 101.00 must NOT fill (anti-optimistic queue rule requires >= 101.00 * 1.001 = 101.101)
        paper.on_tick({"SOLUSDT": 101.00})
        self.assertEqual(paper.get_order_by_cid("SOLUSDT", "CID_OK")["status"], "OPEN")

        # Penetration to 101.15 fills at limit 101.00 with 2 bps Maker fee
        paper.on_tick({"SOLUSDT": 101.15})
        filled = paper.get_order_by_cid("SOLUSDT", "CID_OK")
        self.assertEqual(filled["status"], "FILLED")
        self.assertAlmostEqual(filled["avg_price"], 101.00)
        self.assertAlmostEqual(filled["fee"], round(10.0 * 101.00 * 0.0002, 8))

    def test_parallel_1x_and_3x_daemons_share_hourly_scan_and_expose_web_api(self) -> None:
        bar_close = (1_765_004_400_000 // H3.HOUR_MS) * H3.HOUR_MS - 1
        snap = _make_crowded_long_snapshot(bar_close, quote_vol_per_bar=2_500_000.0)
        last_close = snap["bars"][-1]["c"]

        stub1 = _StubMarketAdapter()
        stub3 = _StubMarketAdapter()
        stub1.marks["SOLUSDT"] = last_close
        stub3.marks["SOLUSDT"] = last_close

        fetch_counter = {"calls": 0}

        def _fake_fetcher(adapter, **kwargs):
            fetch_counter["calls"] += 1
            res = H3.evaluate_h3_cross_section({"SOLUSDT": snap}, top_n=50, min_24h_vol=10_000_000.0, max_per_bar=2)
            return {
                "fetched_at": "2026-12-08T12:00:08+08:00",
                "fetched_ms": bar_close + 8_000,
                "symbol_filters": {"SOLUSDT": {"tick": 0.01, "step": 0.1, "min_qty": 0.1, "min_notional": 5.0}},
                "latest_bars": {"SOLUSDT": snap["bars"][-1]},
                **res,
            }

        p1 = EX.PaperAdapter(stub1, ledger_path=os.path.join(self.runtime, "h3_paper1x_ledger.json"), initial_wallet=50_000.0)
        p3 = EX.PaperAdapter(stub3, ledger_path=os.path.join(self.runtime, "h3_paper3x_ledger.json"), initial_wallet=50_000.0)

        d1 = HD.H3Daemon(p1, tag="paper1x", max_leverage=1, init_equity=50_000.0, runtime_dir=self.runtime, scan_fetcher=_fake_fetcher)
        d3 = HD.H3Daemon(p3, tag="paper3x", max_leverage=3, init_equity=50_000.0, runtime_dir=self.runtime, scan_fetcher=_fake_fetcher)
        d1.load_or_init_state()
        d3.load_or_init_state()

        # Tick 1 (8s after 1H close): d1 runs scan & arms 1x Post-Only; d3 reuses cached scan (0 extra fetch!) & arms 3x
        t_scan = bar_close + 8_000
        d1.step(now_ms=t_scan)
        d3.step(now_ms=t_scan)
        self.assertEqual(fetch_counter["calls"], 1)

        pend1 = d1.state["h3"]["pending"]["SOLUSDT"]
        pend3 = d3.state["h3"]["pending"]["SOLUSDT"]
        self.assertEqual(pend1["leverage"], 1)
        self.assertEqual(pend3["leverage"], 3)
        self.assertAlmostEqual(pend3["qty"] / pend1["qty"], 3.0, delta=0.15)

        # Price rallies through Post-Only short limit -> both fill & arm SL + TP
        limit_px = pend1["limit_px"]
        stub1.marks["SOLUSDT"] = limit_px * 1.003
        stub3.marks["SOLUSDT"] = limit_px * 1.003
        d1.step(now_ms=t_scan + 30_000)
        d3.step(now_ms=t_scan + 30_000)

        self.assertIn("SOLUSDT", d1.state["h3"]["positions"])
        self.assertIn("SOLUSDT", d3.state["h3"]["positions"])

        # Price mean-reverts down through 3.0 ATR Take-Profit -> both close at TP with ~3x PnL ratio!
        tp_px = d1.state["h3"]["positions"]["SOLUSDT"]["tp"]
        stub1.marks["SOLUSDT"] = tp_px * 0.995
        stub3.marks["SOLUSDT"] = tp_px * 0.995
        d1.step(now_ms=t_scan + 120_000)
        d3.step(now_ms=t_scan + 120_000)

        self.assertEqual(d1.state["h3"]["trade_count"], 1)
        self.assertEqual(d3.state["h3"]["trade_count"], 1)
        pnl1 = d1.state["h3"]["realized_pnl"]
        pnl3 = d3.state["h3"]["realized_pnl"]
        self.assertGreater(pnl1, 0.0)
        self.assertAlmostEqual(pnl3 / pnl1, 3.0, delta=0.15)

        # Verify read-only Web Data layer discovers both h3_paper1x and h3_paper3x without breaking twobook
        status = WD.get_system_status(runtime_dir=self.runtime)
        self.assertTrue(status["features"]["h3"])
        self.assertEqual(len(status["processes"]["h3_instances"]), 2)

        h3_live = WD.get_h3_live_data(runtime_dir=self.runtime)
        self.assertEqual(len(h3_live["h3_instances"]), 2)
        self.assertIsNotNone(h3_live["hourly_scan"])

        eq_series = WD.get_h3_equity_series(runtime_dir=self.runtime)
        self.assertEqual(len(eq_series["instances"]), 2)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Offline unit and replay tests for the E0 + B4 two-book scheme."""
from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot import e0_b4 as EB
from bot import rules as R
from backtest import twobook as TB

H = EB.HOUR_MS
FOUR = EB.FOUR_H_MS
DAY = EB.DAY_MS


def make_4h_bar(i: int, price: float, *, spread: float = 1.0) -> dict:
    return {
        "t": i * FOUR,
        "close_t": (i + 1) * FOUR - 1,
        "o": price,
        "h": price + spread,
        "l": price - spread,
        "c": price,
        "v": 100.0,
    }


def make_1h_rows_from_prices(start_ms: int, rows: list[tuple[float, float, float, float, float]]) -> list[list]:
    out = []
    t = start_ms
    for o, h, l, c, v in rows:
        out.append([t, o, h, l, c, v, t + H - 1])
        t += H
    return out


class TestE0Rules(unittest.TestCase):
    def test_compression_struct_sl_cap_and_no_fixed_tp(self):
        # 6 prior high-vol bars + 6 tight low-vol box bars around 2000 (width 0.5% <= 1.30%).
        candles = []
        t = 0
        for _ in range(6):
            candles.append(R.bar(2000, 2020, 1980, 2000, 500, t))
            t += H
        for _ in range(6):
            candles.append(R.bar(2000, 2005, 1995, 2000, 100, t))
            t += H
        det = EB.detect_e0_compression("ETHUSDC", candles, ref_4h_close=2000.0)
        self.assertIsNotNone(det)
        sides = det["sides"]
        self.assertIn("long", sides)
        self.assertIn("short", sides)
        self.assertEqual(sides["long"]["trigger"], 2005.01)
        self.assertEqual(sides["long"]["sl"], 1994.99)
        self.assertIsNone(sides["long"]["tp"])
        self.assertEqual(sides["short"]["trigger"], 1994.99)
        self.assertEqual(sides["short"]["sl"], 2005.01)
        self.assertIsNone(sides["short"]["tp"])

    def test_sl_cap_clips_at_5pct(self):
        self.assertEqual(EB.apply_sl_cap("ETHUSDC", "long", 2000.0, 1800.0), 1900.0)
        self.assertEqual(EB.apply_sl_cap("ETHUSDC", "short", 2000.0, 2200.0), 2100.0)
        self.assertEqual(EB.apply_sl_cap("ETHUSDC", "long", 2000.0, 1950.0), 1950.0)
        self.assertIsNone(EB.apply_sl_cap("ETHUSDC", "long", 2000.0, 2000.0))

    def test_chandelier_4h_monotonic_and_respects_mark(self):
        # Long: hh=2200, atr=30 -> 2200 - 90 = 2110. Tighter than 2000 and below mark 2150.
        sl, label = EB.compute_e0_chandelier_sl("ETHUSDC", "long", 2000.0, 2150.0, 2200.0, 2000.0, 30.0)
        self.assertEqual(sl, 2110.0)
        self.assertEqual(label, "chand_m3")
        # Never loosens.
        sl2, _ = EB.compute_e0_chandelier_sl("ETHUSDC", "long", 2120.0, 2150.0, 2200.0, 2000.0, 30.0)
        self.assertIsNone(sl2)
        # Skip if already through mark.
        sl3, _ = EB.compute_e0_chandelier_sl("ETHUSDC", "long", 2000.0, 2105.0, 2200.0, 2000.0, 30.0)
        self.assertIsNone(sl3)


class TestB4Rules(unittest.TestCase):
    def test_dir_is_strictly_causal(self):
        for d in (1, -1):
            history = [make_4h_bar(i, 1000.0 + d * i * 2.0) for i in range(210)]
            cut = history[-1]["close_t"]
            frozen = EB.B4MarketContext(history)
            future = EB.B4MarketContext(
                history + [make_4h_bar(i, 1000.0 - d * (i - 209) * 50.0) for i in range(210, 260)]
            )
            self.assertEqual(frozen.direction_dir(cut), d)
            self.assertEqual(future.direction_dir(cut), d)
            # Insufficient 1D warmup (< 20 complete days = 120 4H bars) returns 0;
            # once 20 complete days exist, DIR activates immediately without 5-day slope lag.
            self.assertEqual(frozen.direction_dir(19 * DAY - 1), 0)
            self.assertEqual(frozen.direction_dir(20 * DAY - 1), d)

    def test_dir_flips_on_1d_ema20_reclaim_without_5d_lag_and_requires_4h_alignment(self):
        # 25 days downtrend (150 4H bars), then sharp V-rebound above EMA20(1D) & EMA50(4H)
        bars = [make_4h_bar(i, 2000.0 - i * 4.0) for i in range(150)]
        # Add 1 full day (6 4H bars) rebounding sharply to 1900 (above EMA20(1D), while EMA20(1D) is still < 5d ago)
        bars.extend(make_4h_bar(150 + k, 1900.0) for k in range(6))
        ctx = EB.B4MarketContext(bars)
        cut = bars[-1]["close_t"]
        j = ctx.asof_1d_index(cut)
        self.assertLess(ctx.ema20_1d[j], ctx.ema20_1d[j - 5])
        self.assertEqual(ctx.direction_dir(cut), 1)
        # If 4H pulls back below EMA50(4H) while 1D stays above EMA20(1D), DIR must return 0.
        bars_conflict = bars + [make_4h_bar(156, 1200.0)]
        ctx_conflict = EB.B4MarketContext(bars_conflict)
        self.assertEqual(ctx_conflict.direction_dir(bars_conflict[-1]["close_t"]), 0)

    def test_pb_trigger_both_directions(self):
        for d in (1, -1):
            rows = [make_4h_bar(i, 100.0) for i in range(19)]
            rows[-1]["c"] = 100.0 + d  # equals prev extreme, not strictly beyond
            self.assertFalse(EB.pb_trigger(rows, [100.0] * 19, 18, d))
            rows[-1]["c"] += d
            emas = [100.0 - 3.0 * d] * 19  # never touched
            self.assertFalse(EB.pb_trigger(rows, emas, 18, d))
            emas[12] = 100.0  # outside 6-bar window (13..18)
            self.assertFalse(EB.pb_trigger(rows, emas, 18, d))
            emas[13] = 100.0 - d  # exact touch at window boundary
            self.assertTrue(EB.pb_trigger(rows, emas, 18, d))

    def test_b4_initial_stop_fixed_5pct_outward(self):
        self.assertEqual(EB.b4_initial_stop("ETHUSDC", "long", 2000.0), 1900.0)
        self.assertEqual(EB.b4_initial_stop("ETHUSDC", "short", 2000.0), 2100.0)
        self.assertEqual(EB.b4_initial_stop("BTCUSDC", "long", 50000.1), 47500.0)
        self.assertEqual(EB.b4_initial_stop("BTCUSDC", "short", 50000.1), 52500.2)

    def test_d1ch_updates_only_on_daily_close_and_gaps_at_next_open(self):
        ctx = EB.B4MarketContext([make_4h_bar(i, 100.0) for i in range(120)])
        cfg = TB.TwoBookConfig(symbols=("ETHUSDC",), use_funding=False)
        book = TB.B4Book(cfg, {"ETHUSDC": ctx})
        pos = TB.BookPosition(
            symbol="ETHUSDC", side="long", kind="B4", entry=100.0, qty=1.0,
            leverage=10, sl=90.0, initial_sl=90.0, opened_ms=0, plan_id="u", rules="B4",
            hh_since_entry=110.0, ll_since_entry=100.0,
        )
        book.positions["ETHUSDC"] = pos
        now = 20 * DAY
        # Not a daily close boundary -> unchanged.
        book._update_protection(pos, ctx, now - 2)
        self.assertEqual(pos.sl, 90.0)
        # Daily close at now-1 -> ATR14(1D)=2.0 -> 110 - 6 = 104.0 -> next open 101 gaps through -> exits at 101.
        book.step_hour("ETHUSDC", {"t": now, "close_t": now + H - 1, "o": 101.0, "h": 103.0, "l": 100.0, "c": 102.0})
        self.assertEqual(len(book.trades), 1)
        self.assertEqual(book.trades[0].final_sl, 104.0)
        self.assertEqual((book.trades[0].exit_ms, book.trades[0].exit_px), (now, 101.0))

    def test_cooldown_is_six_full_4h_bars_same_symbol_side_only(self):
        bound = EB.b4_next_eligible(2 * H)
        self.assertEqual(bound, 7 * FOUR)
        ctx = EB.B4MarketContext([make_4h_bar(i, 100.0) for i in range(30)])
        cfg = TB.TwoBookConfig(symbols=("ETHUSDC",), use_funding=False)
        book = TB.B4Book(cfg, {"ETHUSDC": ctx})
        pos = TB.BookPosition(
            symbol="ETHUSDC", side="long", kind="B4", entry=100.0, qty=1.0,
            leverage=10, sl=95.0, initial_sl=95.0, opened_ms=0, plan_id="u", rules="B4",
        )
        book.positions["ETHUSDC"] = pos
        book._close(pos, 100.0, 2 * H, "sl")
        # Before bound: long blocked, short allowed.
        book._open_signal("ETHUSDC", {"t": bound - FOUR, "o": 100.0}, 1)
        self.assertNotIn("ETHUSDC", book.positions)
        book._open_signal("ETHUSDC", {"t": bound - FOUR, "o": 100.0}, -1)
        self.assertIn("ETHUSDC", book.positions)
        book.positions.pop("ETHUSDC")
        # At bound: long allowed again.
        book._open_signal("ETHUSDC", {"t": bound, "o": 100.0}, 1)
        self.assertIn("ETHUSDC", book.positions)


class TestB4OpeningEquity(unittest.TestCase):
    ETH = "ETHUSDC"
    BTC = "BTCUSDC"

    def replay(self, eth_bars, *, btc_hour=1, reverse=False, funding=None, sizing=None):
        symbols = (self.BTC, self.ETH) if reverse else (self.ETH, self.BTC)
        cfg = TB.TwoBookConfig(symbols=symbols, starting_equity_per_book=10_000, slot_usdc=1000,
                               taker_fee=0.0004, use_funding=bool(funding), b4_sizing=sizing)
        k1 = {self.ETH: make_1h_rows_from_prices(0, eth_bars),
              self.BTC: make_1h_rows_from_prices(btc_hour * H, [(50_000, 50_010, 49_990, 50_000, 1)])}
        with patch.object(EB.B4MarketContext, "signal_b4", return_value=1):
            result = TB.run_e0_b4_backtest(k1, {}, funding=funding, config=cfg).b4
        btc = next(pos for pos in result.open_positions if pos["symbol"] == self.BTC)
        return result, btc

    def test_all_opening_decisions_precede_other_symbols_intrabar_exits(self):
        first = (100, 101, 99, 100, 1)
        # Both paths open at 110. Only the second goes on to hit the ETH stop.
        for later in ((110, 150, 109, 145, 1), (110, 111, 93, 94, 1)):
            for reverse in (False, True):
                with self.subTest(later=later, reverse=reverse):
                    book, btc = self.replay([first, later], reverse=reverse)
                    self.assertEqual(len(book.trades), int(later[2] == 93))
                    # Before BTC pays its fee, the ETH long has a 1,000 open profit and a 4 entry fee.
                    self.assertEqual(btc["core_init_lev"], round(10_000 / 10_996, 6))

    def test_compound_slot_is_independent_of_future_close(self):
        config = TB.SZ.preset_config("balanced", use_brake=False, skim_step=0)
        first = (100, 100, 100, 100, 1)
        _, lower = self.replay([first, (110, 140, 98, 98, 1)], sizing=config)
        _, higher = self.replay([first, (110, 140, 98, 140, 1)], sizing=config)
        self.assertEqual((lower["qty"], lower["core_init_lev"]), (higher["qty"], higher["core_init_lev"]))

    def test_missing_bar_uses_latest_known_price_for_open_and_final_equity(self):
        result, btc = self.replay([(100, 101, 99, 100, 1), (110, 111, 107, 108, 1)], btc_hour=2)
        self.assertEqual(btc["core_init_lev"], round(10_000 / 10_796, 6))
        self.assertAlmostEqual(result.ending_equity, result.equity_curve[-1]["equity"])
        self.assertAlmostEqual(result.ending_equity, 10_792)

    def test_only_funding_settled_at_open_counts_toward_new_core(self):
        bars = [(100, 101, 99, 100, 1), (110, 111, 109, 110, 1)]
        for offset, opening_equity in ((0, 10_886), (5, 10_996)):
            with self.subTest(offset=offset):
                funding = {self.ETH: [{"fundingTime": H + offset, "fundingRate": 0.01, "markPrice": 110}]}
                result, btc = self.replay(bars, funding=funding)
                self.assertEqual(btc["core_init_lev"], round(10_000 / opening_equity, 6))
                self.assertAlmostEqual(result.funding, -110)


class TestTwoBookIntegration(unittest.TestCase):
    def test_combine_books_sums_pnl_and_equity(self):
        cfg = TB.TwoBookConfig(symbols=("ETHUSDC",), starting_equity_per_book=1000.0, use_funding=False)
        e0 = TB.BookResult(
            book="E0", config={}, starting_equity=1000.0, ending_wallet=1050.0, ending_equity=1050.0,
            net_pnl=50.0, closed_pnl=50.0, open_adjustment=0.0, fees=1.0, funding=0.0,
            trades=[{"book": "E0", "symbol": "ETHUSDC", "entry_ms": 0, "exit_ms": H, "net_pnl": 50.0,
                     "exit_reason": "sl", "initial_sl": 95.0, "final_sl": 105.0}],
            equity_curve=[{"ms": H - 1, "time": "t1", "wallet": 1050.0, "equity": 1050.0, "gross_notional": 0.0}],
            events=[], open_positions=[], stats={},
        )
        b4 = TB.BookResult(
            book="B4", config={}, starting_equity=1000.0, ending_wallet=980.0, ending_equity=980.0,
            net_pnl=-20.0, closed_pnl=-20.0, open_adjustment=0.0, fees=1.0, funding=0.0,
            trades=[{"book": "B4", "symbol": "ETHUSDC", "entry_ms": 0, "exit_ms": H, "net_pnl": -20.0,
                     "exit_reason": "sl", "initial_sl": 95.0, "final_sl": 95.0}],
            equity_curve=[{"ms": H - 1, "time": "t1", "wallet": 980.0, "equity": 980.0, "gross_notional": 0.0}],
            events=[], open_positions=[], stats={},
        )
        comb = TB.combine_book_results(e0, b4, cfg)
        self.assertEqual(comb.starting_equity, 2000.0)
        self.assertEqual(comb.ending_equity, 2030.0)
        self.assertAlmostEqual(comb.net_pnl, 30.0, places=6)
        self.assertAlmostEqual(comb.closed_pnl, 30.0, places=6)
        self.assertEqual(len(comb.trades), 2)
        self.assertEqual(comb.equity_curve[0]["equity"], 2030.0)

    def test_end_to_end_synthetic_run_and_half_risk(self):
        # Build 30 days of 4H bars + matching 1H bars for ETHUSDC.
        n_days = 32
        k4 = []
        k1 = []
        for i in range(n_days * 6):
            px = 2000.0 + i * 1.5
            t4 = i * FOUR
            k4.append([t4, px, px + 5.0, px - 5.0, px + 1.0, 500.0, t4 + FOUR - 1])
            for h in range(4):
                t1 = t4 + h * H
                p = px + h * 0.25
                k1.append([t1, p, p + 2.0, p - 2.0, p + 0.2, 100.0, t1 + H - 1])
        start_ms = 26 * DAY
        end_ms = (n_days - 1) * DAY
        cfg_full = TB.TwoBookConfig(
            symbols=("ETHUSDC",), starting_equity_per_book=100_000.0, slot_usdc=1000.0,
            use_funding=False, trade_from_ms=start_ms, end_open_ms=end_ms,
        )
        cfg_half = TB.TwoBookConfig(
            symbols=("ETHUSDC",), starting_equity_per_book=100_000.0, slot_usdc=500.0,
            use_funding=False, trade_from_ms=start_ms, end_open_ms=end_ms,
        )
        r_full = TB.run_e0_b4_backtest({"ETHUSDC": k1}, {"ETHUSDC": k4}, config=cfg_full)
        r_half = TB.run_e0_b4_backtest({"ETHUSDC": k1}, {"ETHUSDC": k4}, config=cfg_half)
        self.assertEqual(len(r_full.combined.equity_curve), len(r_half.combined.equity_curve))
        self.assertGreater(len(r_full.combined.equity_curve), 0)
        self.assertAlmostEqual(
            r_full.e0.net_pnl + r_full.b4.net_pnl, r_full.combined.net_pnl, places=5
        )

    def test_foreign_symbol_spec_overlay_and_restores_rules(self):
        from backtest import specs as S

        n_days = 32
        k4, k1 = [], []
        for i in range(n_days * 6):
            px = 400.0 + i * 0.5
            t4 = i * FOUR
            k4.append([t4, px, px + 2.0, px - 2.0, px + 0.4, 500.0, t4 + FOUR - 1])
            for h in range(4):
                t1 = t4 + h * H
                p = px + h * 0.1
                k1.append([t1, p, p + 0.5, p - 0.5, p + 0.1, 100.0, t1 + H - 1])
        spec = S.SymbolSpec(
            symbol="ZECUSDT", tick=0.01, step=0.001, min_qty=0.001,
            min_notional=5.0, compress_width=0.025, status="TRADING",
        )
        cfg = TB.TwoBookConfig(
            symbols=("ZECUSDT",), starting_equity_per_book=100_000.0, slot_usdc=1000.0,
            use_funding=False, trade_from_ms=26 * DAY, end_open_ms=(n_days - 1) * DAY,
        )
        res = TB.run_e0_b4_backtest(
            {"ZECUSDT": k1}, {"ZECUSDT": k4}, config=cfg, symbol_specs={"ZECUSDT": spec},
        )
        self.assertGreater(len(res.combined.equity_curve), 0)
        self.assertIn("ZECUSDT", res.config["symbol_specs"])
        self.assertNotIn("ZECUSDT", R.TICK)
        self.assertNotIn("ZECUSDT", R.COMPRESS_MAX_WIDTH)


if __name__ == "__main__":
    unittest.main()

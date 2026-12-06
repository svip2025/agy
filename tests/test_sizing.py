"""Unit tests for bot/sizing.py and compounding integration in backtest/twobook.py."""
from __future__ import annotations

import json
import unittest

from bot import sizing as SZ
from backtest import twobook as TB


class TestSizingPresetsAndMath(unittest.TestCase):
    def test_aggressive_preset_is_scheme_7(self):
        cfg = SZ.preset_config("aggressive")
        self.assertEqual(cfg.mode, "compound")
        self.assertAlmostEqual(cfg.slot_frac, 0.20)
        self.assertTrue(cfg.use_brake)
        self.assertAlmostEqual(cfg.brake_t1_dd, 0.15)
        self.assertAlmostEqual(cfg.brake_t1_mult, 0.50)
        self.assertAlmostEqual(cfg.brake_t2_dd, 0.25)
        self.assertAlmostEqual(cfg.brake_t2_mult, 0.25)
        self.assertAlmostEqual(cfg.skim_step, 0.0)

    def test_conservative_and_balanced_presets(self):
        c = SZ.preset_config("conservative")
        b = SZ.preset_config("balanced")
        self.assertAlmostEqual(c.slot_frac, 0.10)
        self.assertAlmostEqual(c.skim_step, 0.50)
        self.assertAlmostEqual(c.skim_frac, 0.30)
        self.assertAlmostEqual(b.slot_frac, 0.16)
        self.assertAlmostEqual(b.skim_step, 0.0)

    def test_compound_uses_conservative_min_wallet_equity(self):
        cfg = SZ.preset_config("aggressive")
        sizer = SZ.BookSizer(cfg, initial_equity=10_000.0)
        # Unrealized profit pushes equity above wallet -> slot stays anchored to wallet
        dec = sizer.update(wallet=10_000.0, equity=12_000.0, has_open_positions=True)
        self.assertAlmostEqual(dec.usable_equity, 10_000.0)
        self.assertAlmostEqual(dec.slot_usdc, 2_000.0)
        self.assertAlmostEqual(sizer.state.peak_equity, 12_000.0)

        # Unrealized loss drops equity below wallet -> slot shrinks with equity
        dec2 = sizer.update(wallet=10_000.0, equity=9_000.0, has_open_positions=True)
        # DD = (12000 - 9000) / 12000 = 25% -> Tier 2 brake (0.25x)!
        self.assertAlmostEqual(dec2.drawdown_pct, 0.25)
        self.assertAlmostEqual(dec2.brake_mult, 0.25)
        self.assertAlmostEqual(dec2.slot_usdc, 9_000.0 * 0.20 * 0.25)

    def test_two_tier_drawdown_brake_and_recovery(self):
        cfg = SZ.preset_config("aggressive")
        sizer = SZ.BookSizer(cfg, initial_equity=10_000.0)

        d0 = sizer.update(10_000.0, 10_000.0)
        self.assertEqual(d0.brake_mult, 1.0)
        self.assertAlmostEqual(d0.slot_usdc, 2_000.0)

        # 14.9% DD -> no brake yet
        d1 = sizer.update(8_510.0, 8_510.0)
        self.assertEqual(d1.brake_mult, 1.0)

        # 15% DD -> Tier 1 (0.5x)
        d2 = sizer.update(8_500.0, 8_500.0)
        self.assertEqual(d2.brake_mult, 0.50)
        self.assertAlmostEqual(d2.slot_usdc, 850.0)

        # 25% DD -> Tier 2 (0.25x)
        d3 = sizer.update(7_500.0, 7_500.0)
        self.assertEqual(d3.brake_mult, 0.25)
        self.assertAlmostEqual(d3.slot_usdc, 375.0)

        # Recover back to 9,000 (10% DD) -> brake releases smoothly to 1.0x
        d4 = sizer.update(9_000.0, 9_000.0)
        self.assertEqual(d4.brake_mult, 1.0)
        self.assertAlmostEqual(d4.slot_usdc, 1_800.0)

    def test_bounds_and_zero_slot_below_min(self):
        cfg = SZ.preset_config("aggressive", min_slot_usdc=200.0, max_slot_usdc=5_000.0)
        sizer = SZ.BookSizer(cfg, initial_equity=100_000.0)
        d_hi = sizer.update(100_000.0, 100_000.0)
        self.assertAlmostEqual(d_hi.slot_usdc, 5_000.0)

        # Usable below min_slot -> slot_usdc = 0 (halt new entries)
        d_low = sizer.update(150.0, 150.0)
        self.assertAlmostEqual(d_low.slot_usdc, 0.0)

        # Usable >= min_slot but raw < min_slot -> floors at min_slot
        d_mid = sizer.update(500.0, 500.0)
        self.assertAlmostEqual(d_mid.slot_usdc, 200.0)

    def test_profit_skim_only_when_flat_and_withdrawal_tracking(self):
        cfg = SZ.preset_config("conservative")  # skim_step=0.50, skim_frac=0.30
        sizer = SZ.BookSizer(cfg, initial_equity=10_000.0)

        # Hit 15,000 while still in a position -> must NOT skim yet
        d_open = sizer.update(15_000.0, 15_000.0, has_open_positions=True)
        self.assertAlmostEqual(d_open.skimmed, 0.0)
        self.assertAlmostEqual(sizer.state.vault_reserved, 0.0)

        # Once flat at 15,000 -> skim 30% of +5,000 gain = 1,500
        d_flat = sizer.update(15_000.0, 15_000.0, has_open_positions=False)
        self.assertAlmostEqual(d_flat.skimmed, 1_500.0)
        self.assertAlmostEqual(sizer.state.vault_reserved, 1_500.0)
        self.assertEqual(sizer.state.skim_count, 1)
        self.assertAlmostEqual(d_flat.usable_equity, 13_500.0)
        self.assertAlmostEqual(sizer.state.next_skim_equity, 13_500.0 * 1.50)

        # Recording an external withdrawal deducts vault_reserved cleanly
        taken = sizer.record_external_withdrawal(1_000.0)
        self.assertAlmostEqual(taken, 1_000.0)
        self.assertAlmostEqual(sizer.state.vault_reserved, 500.0)

    def test_effective_leverage_step_down_with_margin_guard(self):
        cfg = SZ.preset_config("aggressive")
        sizer = SZ.BookSizer(cfg, initial_equity=100_000.0)
        self.assertEqual(sizer.effective_leverage(100_000.0), 10)
        self.assertEqual(sizer.effective_leverage(800_000.0), 5)
        self.assertEqual(sizer.effective_leverage(3_000_000.0), 3)
        # Margin guard prevents leverage from dropping so low that notional/lev > 45% equity
        # notional=800k, usable_equity=250k -> max_margin=112.5k -> min lev = ceil(800/112.5)=8
        self.assertEqual(sizer.effective_leverage(800_000.0, usable_equity=250_000.0), 8)

    def test_state_and_config_json_roundtrip(self):
        cfg = SZ.preset_config("aggressive")
        d_cfg = cfg.to_dict()
        # Must be strict JSON (no Infinity)
        encoded = json.dumps(d_cfg, allow_nan=False)
        self.assertIn('"aggressive"' if False else '"compound"', encoded)

        sizer = SZ.BookSizer(cfg, initial_equity=10_000.0)
        sizer.update(8_400.0, 8_400.0)
        raw = json.dumps(sizer.state.to_dict(), allow_nan=False)
        restored = SZ.SizingState.from_dict(json.loads(raw), default_equity=10_000.0)
        self.assertAlmostEqual(restored.peak_equity, 10_000.0)
        self.assertAlmostEqual(restored.last_brake_mult, 0.50)
        self.assertEqual(restored.brake_t1_steps, 1)

    def test_aggressive_v2_book_configs_apply_a4_b4_tuning(self):
        cfgs = SZ.preset_book_configs("aggressive_v2")
        e0, b4 = cfgs["e0"], cfgs["b4"]
        # E0 keeps 20% + 10/20 (0.50/0.25) + 50%->30% skim
        self.assertAlmostEqual(e0.slot_frac, 0.20)
        self.assertAlmostEqual(e0.brake_t1_dd, 0.10)
        self.assertAlmostEqual(e0.brake_t1_mult, 0.50)
        self.assertAlmostEqual(e0.brake_t2_dd, 0.20)
        self.assertAlmostEqual(e0.brake_t2_mult, 0.25)
        self.assertAlmostEqual(e0.skim_step, 0.50)
        self.assertAlmostEqual(e0.skim_frac, 0.30)
        # B4 applies A4: 10% + 15/25 (0.75/0.50) + 50%->30% skim
        self.assertAlmostEqual(b4.slot_frac, 0.10)
        self.assertAlmostEqual(b4.brake_t1_dd, 0.15)
        self.assertAlmostEqual(b4.brake_t1_mult, 0.75)
        self.assertAlmostEqual(b4.brake_t2_dd, 0.25)
        self.assertAlmostEqual(b4.brake_t2_mult, 0.50)
        self.assertAlmostEqual(b4.skim_step, 0.50)
        self.assertAlmostEqual(b4.skim_frac, 0.30)
        # B4 brake transitions smoothly at 15% and 25%
        s_b4 = SZ.BookSizer(b4, initial_equity=10_000.0)
        self.assertAlmostEqual(s_b4.update(10_000.0, 10_000.0).slot_usdc, 1_000.0)
        d1 = s_b4.update(8_400.0, 8_400.0)
        self.assertAlmostEqual(d1.brake_mult, 0.75)
        self.assertAlmostEqual(d1.slot_usdc, 630.0)
        d2 = s_b4.update(7_400.0, 7_400.0)
        self.assertAlmostEqual(d2.brake_mult, 0.50)
        self.assertAlmostEqual(d2.slot_usdc, 370.0)
        # Other presets remain symmetric between E0 and B4
        for p in ("fixed", "conservative", "balanced", "aggressive"):
            pc = SZ.preset_book_configs(p)
            self.assertEqual(pc["e0"], pc["b4"])


class TestTwoBookSizingIntegration(unittest.TestCase):
    def test_twobook_runs_aggressive_preset_and_serializes_strict_json(self):
        h_ms = 3_600_000
        four_ms = 4 * h_ms
        day_ms = 24 * h_ms
        n_days = 32
        k4, k1 = [], []
        for i in range(n_days * 6):
            px = 2000.0 + i * 1.5
            t4 = i * four_ms
            k4.append([t4, px, px + 5.0, px - 5.0, px + 1.0, 500.0, t4 + four_ms - 1])
            for h in range(4):
                t1 = t4 + h * h_ms
                p = px + h * 0.25
                k1.append([t1, p, p + 2.0, p - 2.0, p + 0.2, 100.0, t1 + h_ms - 1])
        cfg = TB.TwoBookConfig(
            symbols=("ETHUSDC",),
            starting_equity_per_book=10_000.0,
            use_funding=False,
            trade_from_ms=26 * day_ms,
            end_open_ms=(n_days - 1) * day_ms,
            sizing=SZ.preset_config("aggressive"),
        )
        res = TB.run_e0_b4_backtest({"ETHUSDC": k1}, {"ETHUSDC": k4}, config=cfg)
        self.assertIn("sizing", res.e0.stats)
        self.assertIn("sizing", res.b4.stats)
        self.assertEqual(res.e0.stats["sizing"]["mode"], "compound")
        self.assertAlmostEqual(res.e0.stats["sizing"]["slot_frac"], 0.20)
        # Strict JSON serialization check (allow_nan=False catches inf/nan)
        json.dumps(res.config, allow_nan=False)
        json.dumps(res.e0.stats, allow_nan=False)
        json.dumps(res.combined.stats, allow_nan=False)


if __name__ == "__main__":
    unittest.main()

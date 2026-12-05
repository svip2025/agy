"""Tests for agy hardening fixes: atomic state IO, rule version parsing, plan expiry, fingerprint, scripts."""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from bot import daemon as d
from bot import engine as E
from bot import notify as N
from bot import planner as P
from bot import rules as R


class RuleVersionTrailTests(unittest.TestCase):
    def test_future_dates_months_years_and_double_digit_patch_enable_trail(self):
        for v in (
            "RULES_v2026-11-21.2",
            "RULES_v2026-11-21.3",
            "RULES_v2026-11-21.10",
            "RULES_v2026-11-22.0",
            "RULES_v2026-12-01.1",
            "RULES_v2027-01-01.0",
        ):
            self.assertTrue(R.rules_enable_trail(v), f"expected True for {v}")

    def test_older_missing_or_malformed_versions_disable_trail(self):
        for v in (
            None,
            "",
            "RULES_v2026-11-09.1",
            "RULES_v2026-11-09.2",
            "RULES_v2026-11-21.1",
            "RULES_v2026-11-20.9",
            "v2026-11-22.1",
            "garbage",
        ):
            self.assertFalse(R.rules_enable_trail(v), f"expected False for {v!r}")


class AtomicStateIOTests(unittest.TestCase):
    def test_daemon_save_is_atomic_and_cleans_tmp_on_error(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "state.json")
            with mock.patch.object(d, "STATE", path):
                d.save({"equity": 5000.0, "protections": {"BTCUSDC": {"active": {"sl": 61000}}}})
                self.assertEqual(d.load()["equity"], 5000.0)
                self.assertEqual(sorted(os.listdir(td)), ["state.json", "state.json.bak"])

                # Serialization failure must not corrupt existing state.json or leave .tmp behind.
                with self.assertRaises(TypeError):
                    d.save({"bad": object()})
                self.assertEqual(d.load()["equity"], 5000.0)
                self.assertEqual(sorted(os.listdir(td)), ["state.json", "state.json.bak"])

    def test_planner_write_state_merge_is_atomic(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "state.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"protections": {"ETHUSDC": {"active": {"sl": 1700.0}}}}, f)
            res = {
                "plans": {},
                "flat_reason": "no structure",
                "equity": 5123.45,
                "mark": {"ETHUSDC": 1800.0},
                "spot": {"ETHUSDC": 1800.1},
                "asof": "2026-11-26T04:00:00+08:00",
                "slots_used": 0,
                "reason_detail": ["none"],
            }
            with mock.patch.object(P, "STATE", path):
                merged = P.write_state_merge(res)
            self.assertEqual(merged["protections"]["ETHUSDC"]["active"]["sl"], 1700.0)
            self.assertEqual(merged["equity"], 5123.45)
            self.assertEqual(sorted(os.listdir(td)), ["state.json", "state.json.bak"])

    def test_engine_market_passes_optional_client_order_id_capped_at_36(self):
        sent = []

        def fake_req(path, params=None, signed=True, method="GET"):
            sent.append((path, dict(params or {}), method))
            return {"orderId": 1}

        with mock.patch.object(E, "_req", side_effect=fake_req):
            E.market("BTCUSDC", "BUY", 0.123, reduce=False)
            E.market("BTCUSDC", "SELL", 0.123, reduce=True, client_order_id="b4_BTCUSDC_short_1795795200000_extra_chars")
        self.assertEqual(len(sent), 2)
        self.assertNotIn("newClientOrderId", sent[0][1])
        self.assertEqual(sent[1][1]["reduceOnly"], "true")
        cid = sent[1][1]["newClientOrderId"]
        self.assertEqual(len(cid), 36)
        self.assertTrue(cid.startswith("b4_BTCUSDC_short_"))


class PlanExpiryPreservationTests(unittest.TestCase):
    def test_preserve_plan_expiries_keeps_original_for_same_plan_id(self):
        prior = {
            "BTCUSDC": {
                "created": "2026-11-26T00:00:00+08:00",
                "long": {"plan_id": "BTCUSDC_long_compression_60000000", "expires": "2026-11-26T12:00:00+08:00"},
                "short": {"plan_id": "BTCUSDC_short_compression_59000000", "expires": "2026-11-26T12:00:00+08:00"},
            }
        }
        fresh = {
            "BTCUSDC": {
                "created": "2026-11-26T03:00:00+08:00",
                "long": {"plan_id": "BTCUSDC_long_compression_60000000", "expires": "2026-11-26T15:00:00+08:00"},
                "short": {"plan_id": "BTCUSDC_short_compression_58500000", "expires": "2026-11-26T15:00:00+08:00"},
            }
        }
        out = P.preserve_plan_expiries(fresh, prior)
        self.assertEqual(out["BTCUSDC"]["long"]["expires"], "2026-11-26T12:00:00+08:00")
        self.assertEqual(out["BTCUSDC"]["short"]["expires"], "2026-11-26T15:00:00+08:00")
        self.assertEqual(out["BTCUSDC"]["created"], "2026-11-26T00:00:00+08:00")

    def test_sync_entries_cancels_resting_expired_order(self):
        past = (dt.datetime.now().astimezone() - dt.timedelta(minutes=5)).isoformat(timespec="seconds")
        pid = "BTCUSDC_short_compression_59000000"
        plans = {
            "BTCUSDC": {
                "short": {
                    "plan_id": pid,
                    "trigger": 59000.0,
                    "qty": 0.169,
                    "sl": 61950.0,
                    "tp": 53100.0,
                    "expires": past,
                    "status": "armed",
                    "algoId": 777,
                }
            }
        }
        open_algos = [
            {
                "symbol": "BTCUSDC",
                "algoId": 777,
                "side": "SELL",
                "orderType": "STOP_MARKET",
                "triggerPrice": "59000.0",
                "reduceOnly": False,
                "clientAlgoId": d.client_id(pid),
            }
        ]
        cancelled = []
        s = {"protections": {"BTCUSDC": {"pending": {"short": {"side": "short", "sl": 61950.0}}}}}
        with mock.patch.object(d, "pos", return_value=None), \
             mock.patch.object(d, "algo_open_sym", side_effect=lambda sym: open_algos if sym == "BTCUSDC" else []), \
             mock.patch.object(d, "cancel_algo", side_effect=lambda aid: cancelled.append(aid) or {"code": "200"}), \
             mock.patch.object(d, "log"):
            d.sync_entries(s, plans)
        self.assertEqual(cancelled, [777])
        self.assertNotIn("BTCUSDC", s.get("protections") or {})


class NotifyFingerprintAndScriptsTests(unittest.TestCase):
    def test_event_fingerprint_is_deterministic_sha256_hex(self):
        ev_a = [{"kind": "position_opened", "symbol": "BTCUSDC", "after": {"amt": "0.1", "side": "long"}}]
        ev_b = [{"symbol": "BTCUSDC", "after": {"side": "long", "amt": "0.1"}, "kind": "position_opened"}]
        fp_a = N.event_fingerprint(ev_a)
        fp_b = N.event_fingerprint(ev_b)
        self.assertEqual(fp_a, fp_b)
        self.assertEqual(len(fp_a), 32)
        int(fp_a, 16)  # valid hex

    def test_start_observe_script_has_no_hardcoded_ops_path(self):
        with open(os.path.join(ROOT, "scripts", "start_observe.sh"), encoding="utf-8") as f:
            txt = f.read()
        self.assertNotIn("/home/ops/paper-watch-local", txt)
        self.assertIn("$SCRIPT_DIR/supervise_observe.sh", txt)

    def test_package_paths_point_to_rules_and_runtime(self):
        from bot import paths
        self.assertTrue(os.path.isfile(R.RULES_PATH), R.RULES_PATH)
        self.assertEqual(os.path.dirname(d.STATE), paths.RUNTIME_DIR)
        self.assertEqual(os.path.dirname(P.STATE), paths.RUNTIME_DIR)
        self.assertEqual(os.path.dirname(N.SNAPSHOT_PATH), paths.RUNTIME_DIR)

    def test_backtest_funding_matches_millisecond_jitter(self):
        from backtest import sim as S
        cfg = S.BacktestConfig(symbols=("BTCUSDC",), use_funding=True)
        sim = S.Simulator(cfg)
        hour_ms = 1767196800000
        sim.positions["BTCUSDC"] = S.Position(
            symbol="BTCUSDC", side="short", kind="pullback_fail", entry=90000.0,
            qty=0.1, leverage=10, sl=94500.0, initial_sl=94500.0, tp=81000.0,
            opened_ms=hour_ms - 3600_000, plan_id="p1",
        )
        # Real Binance fundingTime often lands +1..+16ms past the hour.
        sim.set_funding({"BTCUSDC": [{"fundingTime": hour_ms + 15, "fundingRate": "0.0001", "markPrice": "90000"}]})
        sim._apply_funding("BTCUSDC", hour_ms, 90000.0)
        self.assertAlmostEqual(sim.funding_paid, 0.9, places=6)

    def test_4h_volatility_regime_filter_blocks_extreme_vol_only(self):
        # Quiet 4H bars (~1.0% ATR): allowed
        quiet_4h = [R.bar(100, 100.5, 99.5, 100, 10, i * 14400000) for i in range(20)]
        ok_q, note_q = R.regime_allows_entry(quiet_4h)
        self.assertTrue(ok_q)
        self.assertEqual(note_q, "")
        self.assertAlmostEqual(R.atr_pct_4h(quiet_4h), 0.01, places=4)

        # Extreme 4H bars (~4.0% ATR > 3.0% cap): blocked
        wild_4h = [R.bar(100, 102.0, 98.0, 100, 10, i * 14400000) for i in range(20)]
        ok_w, note_w = R.regime_allows_entry(wild_4h)
        self.assertFalse(ok_w)
        self.assertIn("4H ATR14=", note_w)

        # build_plans_for_symbol returns empty with regime reason when 4H is extreme
        k1 = [[i * 3600000, 100, 100.2, 99.8, 100, 10, i * 3600000 + 3599999] for i in range(30)]
        k4_wild = [[i * 14400000, 100, 102.0, 98.0, 100, 10, i * 14400000 + 14399999] for i in range(21)]
        sides, reason = R.build_plans_for_symbol("ETHUSDC", k1, k4_wild, 100.0)
        self.assertEqual(sides, {})
        self.assertIn("regime blocked", reason)

    def test_dynamic_slot_one_fifth_balance_sizing(self):
        self.assertAlmostEqual(R.slot_usdc_for_balance(5000.0), 1000.0)
        self.assertAlmostEqual(R.slot_usdc_for_balance(2500.0), 500.0)
        self.assertAlmostEqual(R.slot_usdc_for_balance(10000.0), 2000.0)
        self.assertEqual(R.slot_usdc_for_balance(0.0), 0.0)
        self.assertEqual(R.slot_usdc_for_balance(None), R.SLOT_USDC)

        sl, _ = R.stops_from_trigger("ETHUSDC", "short", 2000.0)
        sz_half = R.size_order("ETHUSDC", 2000.0, sl, slot_usdc=R.slot_usdc_for_balance(2500.0))
        self.assertIsNotNone(sz_half)
        self.assertEqual(sz_half["slot_usdc"], 500.0)
        self.assertEqual(sz_half["loss_cap"], 250.0)
        self.assertLessEqual(sz_half["risk_usd"], 250.0)
        self.assertAlmostEqual(sz_half["qty"], 2.5, places=3)

        sz_double = R.size_order("ETHUSDC", 2000.0, sl, slot_usdc=R.slot_usdc_for_balance(10000.0))
        self.assertIsNotNone(sz_double)
        self.assertEqual(sz_double["slot_usdc"], 2000.0)
        self.assertEqual(sz_double["loss_cap"], 1000.0)
        self.assertLessEqual(sz_double["risk_usd"], 1000.0)
        self.assertAlmostEqual(sz_double["qty"], 10.0, places=3)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Backtest unit tests for RULES_v2026-11-21.2 — synthetic bars, no network."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot import rules as R
from bot import structure_guard as G
from backtest import sim as S
from backtest import data as D

# A fixed UTC grid so shanghai_day is deterministic.
# 2026-11-01 00:00 UTC = 2026-11-01 08:00 Asia/Shanghai.
T0 = 1793491200000  # 2026-11-01 00:00:00 UTC
HOUR = 3_600_000


def kline(i, o, h, l, c, v=100.0, t0=T0):
    t = t0 + i * HOUR
    return [t, float(o), float(h), float(l), float(c), float(v), t + HOUR - 1]


def k4_flat(n=20, px=10000.0, t0=T0, v=100.0):
    rows = []
    for i in range(n):
        t = t0 + i * 4 * HOUR
        rows.append([t, px, px + 20, px - 20, px, v, t + 4 * HOUR - 1])
    return rows


class SizingAndStops(unittest.TestCase):
    """The simulator must use the live sizing/stop helpers, not a second formula."""

    def test_stops_from_trigger_paper_examples(self):
        sl, tp = R.stops_from_trigger("BTCUSDC", "short", 58902.0)
        self.assertEqual(sl, 61847.1)
        self.assertEqual(tp, 53011.8)
        sz = R.size_order("BTCUSDC", 58902.0, sl)
        self.assertEqual(sz["qty"], 0.169)
        self.assertEqual(sz["leverage"], 10)
        self.assertLessEqual(sz["risk_usd"], 500)

        sl, tp = R.stops_from_trigger("ETHUSDC", "short", 1626.5)
        self.assertEqual(sl, 1707.83)
        self.assertEqual(tp, 1463.84)
        sz = R.size_order("ETHUSDC", 1626.5, sl)
        self.assertEqual(sz["qty"], 6.147)
        self.assertLessEqual(sz["qty"] * abs(1626.5 - sl), 500)

    def test_qty_shrinks_when_tick_rounding_breaks_cap(self):
        entry = 1626.5
        sl, _ = R.stops_from_trigger("ETHUSDC", "short", entry)
        q0 = R.floor_qty(R.SLOT_USDC * R.FIXED_LEVERAGE / entry, "ETHUSDC")
        self.assertEqual(q0, 6.148)
        self.assertGreater(q0 * abs(entry - sl), 500)
        r = R.size_order("ETHUSDC", entry, sl)
        self.assertEqual(r["qty"], 6.147)

    def test_long_stops(self):
        sl, tp = R.stops_from_trigger("ETHUSDC", "long", 1626.5)
        self.assertEqual(sl, 1545.17)
        self.assertEqual(tp, 1789.16)


class TrailTiers(unittest.TestCase):
    def test_tier1_and_tier2_helpers(self):
        entry, sl = 58902.0, 61847.1
        r = R.r_distance(entry, sl)
        self.assertEqual(R.breakeven_sl("BTCUSDC", "short", entry), 58854.8)
        self.assertEqual(R.lock_1r_sl("BTCUSDC", "short", entry, r), 55956.9)
        trail = R.init_trail("short", entry, sl, mark=entry, day="2026-11-21")
        d0 = R.evaluate_trail("BTCUSDC", "short", entry, sl, sl, entry - 0.99 * r, trail, day="2026-11-21")
        self.assertIsNone(d0["action"])
        d1 = R.evaluate_trail("BTCUSDC", "short", entry, sl, sl, entry - 1.0 * r, trail, day="2026-11-21")
        self.assertEqual(d1["action"], "be")
        d2 = R.evaluate_trail("BTCUSDC", "short", entry, sl, sl, entry - 1.5 * r, trail, day="2026-11-21")
        self.assertEqual(d2["action"], "lock1r")
        self.assertEqual(d2["reason"], "1.5R")

    def test_skip_through_mark_and_never_loosen(self):
        entry, sl = 58902.0, 61847.1
        r = R.r_distance(entry, sl)
        low = entry - 1.2 * r
        trail = R.init_trail("short", entry, sl, mark=low, day="2026-11-21")
        mark = low + 0.31 * r
        d = R.evaluate_trail("BTCUSDC", "short", entry, sl, 58854.8, mark, trail, day="2026-11-21")
        self.assertEqual(d["target"], "lock1r")
        self.assertEqual(d["skip"], "through_mark")
        # Already at lock: a later 1.0R mark must not loosen back to breakeven.
        d2 = R.evaluate_trail("BTCUSDC", "short", entry, sl, 55956.9, entry - 1.0 * r, trail, day="2026-11-21")
        self.assertEqual(d2["skip"], "not_tighter")


def _swing_prefix(start_i=0, px=10000.0, n_swing=12):
    """Quiet 1H bars that form an 8-bar swing around px."""
    rows = []
    for j in range(n_swing):
        i = start_i + j
        rows.append(kline(i, px, px + 15, px - 15, px, 200))
    return rows, start_i + n_swing


def pullback_fail_short_series():
    """Closed bars + forming-ready raw klines that arm a BTC short pullback_fail.

    Pattern mirrors tests/test_rules.py::test_pullback_fail_short_and_no_chase
    at 10000, then continues with fill / trail / exit bars.
    """
    rows, i = _swing_prefix(0, 10000.0, 12)
    # breakdown, rebound, retest, fail
    rows.append(kline(i, 9990, 9995, 9900, 9910, 400)); i += 1      # break
    rows.append(kline(i, 9910, 9970, 9905, 9960, 150)); i += 1
    rows.append(kline(i, 9960, 9988, 9950, 9975, 150)); i += 1      # retest
    rows.append(kline(i, 9975, 9980, 9930, 9935, 180)); i += 1      # fail close
    fail_i = i - 1
    c1 = R.closed_only(rows + [kline(i, 9935, 9936, 9934, 9935, 50)])
    # Use a mark still above the future trigger so the plan arms.
    pf = R.detect_pullback_fail("BTCUSDC", c1, mark=9940)
    assert pf and "short" in pf["sides"], pf
    plan = pf["sides"]["short"]
    trig = plan["trigger"]
    sl, tp = plan["sl"], plan["tp"]
    r_dist = abs(trig - sl)
    # Next bar fills the short (low through trigger), stays near trigger (no trail yet).
    rows.append(kline(i, 9940, 9945, trig - 1.0, 9935, 200)); i += 1
    fill_i = i - 1
    # 1.0R favorable (low at 1.05R) — tier 1. High must stay below the fee-buffer BE stop
    # or favorable-first would lock BE and then stop out on the same bar.
    be_px = trig - 1.05 * r_dist
    be_stop = R.breakeven_sl("BTCUSDC", "short", trig)
    rows.append(kline(i, 9935, be_stop - 2, be_px, trig - 1.02 * r_dist, 200)); i += 1
    t1_i = i - 1
    # 1.5R favorable — tier 2 lock 1.0R. High stays below the lock so we are not stopped.
    lock_px = trig - r_dist
    deep = trig - 1.55 * r_dist
    rows.append(kline(i, trig - 1.02 * r_dist, lock_px - 5, deep, trig - 1.52 * r_dist, 200)); i += 1
    t2_i = i - 1
    # Reverse through the lock 1.0R stop (not the original 5% stop).
    rows.append(kline(i, trig - 1.52 * r_dist, lock_px + 20, trig - 1.53 * r_dist, lock_px + 10, 200)); i += 1
    exit_i = i - 1
    # After exit, another fail on the SAME swing/break (new confirm bar) — must not re-arm.
    rows.append(kline(i, 9960, 9988, 9950, 9975, 150)); i += 1   # retest again
    rows.append(kline(i, 9975, 9980, 9930, 9935, 180)); i += 1   # same-structure fail
    return {
        "rows": rows,
        "plan": plan,
        "trigger": trig,
        "sl": sl,
        "tp": tp,
        "r_dist": r_dist,
        "fail_i": fail_i,
        "fill_i": fill_i,
        "t1_i": t1_i,
        "t2_i": t2_i,
        "exit_i": exit_i,
    }


class SyntheticReplay(unittest.TestCase):
    def setUp(self):
        self.fx = pullback_fail_short_series()
        self.rows = self.fx["rows"]
        # 4H covering the same span, mid near 10000 so compression does not steal the signal.
        last_t = self.rows[-1][0]
        hours = int((last_t - T0) / HOUR) + 8
        self.k4 = k4_flat(n=max(20, hours // 4 + 2), px=10000.0)

    def _run(self, path="favorable-first", expire_mode=S.EXPIRE_REFRESH, fee=0.0004):
        cfg = S.BacktestConfig(
            symbols=("BTCUSDC",),
            starting_equity=5000.0,
            taker_fee=fee,
            use_funding=False,
            path=path,
            expire_mode=expire_mode,
            trade_from_ms=T0,
        )
        return S.run_backtest({"BTCUSDC": self.rows}, {"BTCUSDC": self.k4}, config=cfg)

    def test_fill_trail_exit_and_no_rearm(self):
        fx = self.fx
        result = self._run()
        fills = [e for e in result.events if e["kind"] == "fill"]
        self.assertEqual(len(fills), 1, result.events)
        self.assertEqual(fills[0]["side"], "short")
        self.assertAlmostEqual(fills[0]["px"], fx["trigger"], places=8)
        self.assertEqual(fills[0]["sl"], fx["sl"])
        self.assertEqual(fills[0]["tp"], fx["tp"])

        trail_ev = [e for e in result.events if e["kind"] == "trail"]
        actions = [e["action"] for e in trail_ev]
        self.assertIn("be", actions, trail_ev)
        self.assertIn("lock1r", actions, trail_ev)
        # Persist: lock must not be followed by a loosen back to be.
        lock_at = actions.index("lock1r")
        self.assertNotIn("be", actions[lock_at + 1 :], actions)

        self.assertEqual(len(result.trades), 1, result.trades)
        tr = result.trades[0]
        self.assertEqual(tr["exit_reason"], "sl")
        # Exit at the locked 1.0R stop (R from fill vs frozen initial_sl), not the original 5% stop.
        lock_sl = R.lock_1r_sl("BTCUSDC", "short", tr["entry_px"], abs(tr["entry_px"] - tr["initial_sl"]))
        self.assertAlmostEqual(tr["exit_px"], lock_sl, places=6)
        self.assertEqual(tr["final_sl"], lock_sl)
        self.assertLess(tr["final_sl"], tr["initial_sl"])
        self.assertEqual(tr["trail_stage"], "lock1r")
        self.assertGreaterEqual(tr["mfe_r"], 1.5 - 1e-6)

        # Fees charged both sides at the default taker rate.
        self.assertGreater(tr["entry_fee"], 0)
        self.assertGreater(tr["exit_fee"], 0)
        self.assertAlmostEqual(tr["entry_fee"], tr["qty"] * tr["entry_px"] * 0.0004, places=8)
        self.assertAlmostEqual(tr["exit_fee"], tr["qty"] * tr["exit_px"] * 0.0004, places=8)
        # ~1R winner after fees should still be clearly positive.
        self.assertGreater(tr["net_pnl"], 0)

        # Structure voided; the later same-break fail must not re-arm a fill.
        self.assertTrue(result.invalidated)
        rec = result.invalidated[0]
        self.assertEqual(rec["symbol"], "BTCUSDC")
        self.assertEqual(rec["side"], "short")
        self.assertEqual(rec["break_t"], fx["plan"]["break_t"])
        blocked = [e for e in result.events if e["kind"] == "blocked_invalidated"]
        self.assertTrue(blocked, "same swing/break should be rejected after the exit")
        self.assertEqual(len(result.trades), 1)
        self.assertFalse(result.open_positions)

    def test_without_invalidation_same_fail_would_detect(self):
        """Sanity: the trailing same-break confirm is a real Entry B, not a missed pattern."""
        rows = self.rows
        # Last two closed bars are retest + fail (plus we pass a dummy forming via closed_only).
        forming = kline(len(rows), 9935, 9936, 9934, 9935, 50)
        c1 = R.closed_only(rows + [forming])
        pf = R.detect_pullback_fail("BTCUSDC", c1, mark=9940)
        self.assertIsNotNone(pf)
        self.assertIn("short", pf["sides"])
        # Same break_t as the original plan — this is what invalidation must block.
        self.assertEqual(pf["sides"]["short"]["break_t"], self.fx["plan"]["break_t"])
        hit = G.is_invalidated("BTCUSDC", "short", pf["sides"]["short"], [])
        self.assertIsNone(hit)

    def test_adverse_first_can_stop_before_trail_upgrade(self):
        """A bar that tags 1.5R and also the original stop: adverse-first takes the 5% SL."""
        rows, i = _swing_prefix(0, 10000.0, 12)
        rows.append(kline(i, 9990, 9995, 9900, 9910, 400)); i += 1
        rows.append(kline(i, 9910, 9970, 9905, 9960, 150)); i += 1
        rows.append(kline(i, 9960, 9988, 9950, 9975, 150)); i += 1
        rows.append(kline(i, 9975, 9980, 9930, 9935, 180)); i += 1
        c1 = R.closed_only(rows + [kline(i, 9935, 9936, 9934, 9935, 50)])
        plan = R.detect_pullback_fail("BTCUSDC", c1, mark=9940)["sides"]["short"]
        trig, sl = plan["trigger"], plan["sl"]
        r_dist = abs(trig - sl)
        rows.append(kline(i, 9940, 9945, trig - 1.0, 9935, 200)); i += 1  # fill
        # One wide bar: favorable 1.6R and adverse through the original SL.
        rows.append(kline(i, 9935, sl + 10, trig - 1.6 * r_dist, sl + 5, 200)); i += 1
        last_t = rows[-1][0]
        k4 = k4_flat(n=20, px=10000.0)
        cfg = S.BacktestConfig(symbols=("BTCUSDC",), path="adverse-first", trade_from_ms=T0, use_funding=False)
        result = S.run_backtest({"BTCUSDC": rows}, {"BTCUSDC": k4}, config=cfg)
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.trades[0]["exit_reason"], "sl")
        self.assertAlmostEqual(result.trades[0]["exit_px"], sl, places=6)
        self.assertEqual(result.trades[0]["final_sl"], sl)
        # favorable-first on the same bars should lock and exit at 1.0R instead.
        cfg2 = S.BacktestConfig(symbols=("BTCUSDC",), path="favorable-first", trade_from_ms=T0, use_funding=False)
        alt = S.run_backtest({"BTCUSDC": rows}, {"BTCUSDC": k4}, config=cfg2)
        self.assertEqual(len(alt.trades), 1)
        alt_tr = alt.trades[0]
        lock_sl = R.lock_1r_sl("BTCUSDC", "short", alt_tr["entry_px"], abs(alt_tr["entry_px"] - alt_tr["initial_sl"]))
        self.assertAlmostEqual(alt_tr["exit_px"], lock_sl, places=6)
        self.assertEqual(alt.trades[0]["trail_stage"], "lock1r")


class OrphanCancelAndExpire(unittest.TestCase):
    def test_orphan_cancel_when_structure_disappears(self):
        rows, i = _swing_prefix(0, 10000.0, 12)
        rows.append(kline(i, 9990, 9995, 9900, 9910, 400)); i += 1
        rows.append(kline(i, 9910, 9970, 9905, 9960, 150)); i += 1
        rows.append(kline(i, 9960, 9988, 9950, 9975, 150)); i += 1
        rows.append(kline(i, 9975, 9980, 9930, 9935, 180)); i += 1  # fail → arm
        # Structure gone: a wide bar that does not break the trigger, then noise.
        rows.append(kline(i, 9935, 10100, 9934, 10050, 800)); i += 1
        rows.append(kline(i, 10050, 10080, 10020, 10040, 400)); i += 1
        k4 = k4_flat(n=24, px=10000.0)
        cfg = S.BacktestConfig(symbols=("BTCUSDC",), trade_from_ms=T0, use_funding=False)
        result = S.run_backtest({"BTCUSDC": rows}, {"BTCUSDC": k4}, config=cfg)
        arms = [e for e in result.events if e["kind"] == "arm"]
        cancels = [e for e in result.events if e["kind"] == "orphan_cancel"]
        fills = [e for e in result.events if e["kind"] == "fill"]
        self.assertTrue(arms, result.events)
        self.assertTrue(cancels, result.events)
        self.assertFalse(fills)
        self.assertFalse(result.trades)
        self.assertFalse(result.pending_entries)

    def test_from_arm_expiry_helper(self):
        """PF plans are usually orphaned on the next non-fail close (no backfill),
        so 8h expiry is tested on the PendingEntry clock itself."""
        pend = S.PendingEntry(
            symbol="BTCUSDC", side="short", kind="pullback_fail",
            trigger=9929.9, sl=10426.4, tp=8936.9, qty=1.007, leverage=10,
            plan_id="BTCUSDC_short_pullback_fail_9929900",
            created_ms=T0, expire_h=8,
        )
        arm = S.Simulator(S.BacktestConfig(symbols=("BTCUSDC",), expire_mode=S.EXPIRE_FROM_ARM))
        self.assertFalse(arm._expire_or_keep(pend, T0 + 7 * HOUR + 3_599_000))
        self.assertTrue(arm._expire_or_keep(pend, T0 + 8 * HOUR))
        refresh = S.Simulator(S.BacktestConfig(symbols=("BTCUSDC",), expire_mode=S.EXPIRE_REFRESH))
        self.assertFalse(refresh._expire_or_keep(pend, T0 + 24 * HOUR))
        # from-arm also honours compression 12h.
        comp = S.PendingEntry(
            symbol="ETHUSDC", side="long", kind="compression",
            trigger=2000.01, sl=1900.0, tp=2200.0, qty=5.0, leverage=10,
            plan_id="ETHUSDC_long_compression_2000010",
            created_ms=T0, expire_h=12,
        )
        self.assertFalse(arm._expire_or_keep(comp, T0 + 11 * HOUR))
        self.assertTrue(arm._expire_or_keep(comp, T0 + 12 * HOUR))


class CompressionOcoAndFees(unittest.TestCase):
    def _compress_bars(self):
        # Ported from tests/test_rules.py::test_compression_arms_both_sides (ETH).
        rows = []
        t = T0
        px = 2000.0
        def add(o, h, l, c, v, hours=1):
            nonlocal t
            rows.append([t, o, h, l, c, v, t + hours * HOUR - 1])
            t += hours * HOUR
        for _ in range(10):
            add(px, px + 5, px - 5, px - 8, 5000); px -= 8
        for _ in range(6):
            add(px, px + 3, px - 3, px + 0.5, 800); px += 0.5
        return rows, t, px

    def test_compression_arms_and_long_breakout_cancels_short(self):
        rows, t, px = self._compress_bars()
        # Confirm arm at the last compression close with a dummy already handled by sim.
        k4 = k4_flat(n=16, px=1950.0, t0=T0)
        # After the box is closed, the next bar breaks the high (long trigger).
        # We need the evaluate at the box close first; the following bar is the breakout.
        # Add a quiet forming-close already in rows; then a breakout bar.
        box_high = max(r[2] for r in rows[-6:])
        box_low = min(r[3] for r in rows[-6:])
        rows.append([t, px, px + 0.2, px - 0.2, px, 800, t + HOUR - 1]); t += HOUR
        # Breakout up, without tagging the short trigger.
        brk = box_high + 1.0
        rows.append([t, px, brk, px - 0.1, brk - 0.2, 2000, t + HOUR - 1])
        cfg = S.BacktestConfig(symbols=("ETHUSDC",), trade_from_ms=T0, use_funding=False, taker_fee=0.0004)
        result = S.run_backtest({"ETHUSDC": rows}, {"ETHUSDC": k4}, config=cfg)
        arms = [e for e in result.events if e["kind"] == "arm"]
        sides_armed = {e["side"] for e in arms}
        self.assertEqual(sides_armed, {"long", "short"}, arms)
        fills = [e for e in result.events if e["kind"] == "fill"]
        self.assertEqual(len(fills), 1, result.events)
        self.assertEqual(fills[0]["side"], "long")
        # Short entry must not also fill (OCO).
        self.assertFalse(result.pending_entries)
        self.assertEqual(len(result.open_positions) + len(result.trades), 1)

    def test_funding_applied_when_provided(self):
        rows, i = _swing_prefix(0, 10000.0, 12)
        rows.append(kline(i, 9990, 9995, 9900, 9910, 400)); i += 1
        rows.append(kline(i, 9910, 9970, 9905, 9960, 150)); i += 1
        rows.append(kline(i, 9960, 9988, 9950, 9975, 150)); i += 1
        rows.append(kline(i, 9975, 9980, 9930, 9935, 180)); i += 1
        c1 = R.closed_only(rows + [kline(i, 9935, 9936, 9934, 9935, 50)])
        trig = R.detect_pullback_fail("BTCUSDC", c1, mark=9940)["sides"]["short"]["trigger"]
        rows.append(kline(i, 9940, 9945, trig - 1.0, 9935, 200)); i += 1  # fill (typically 16:00 UTC)
        # Funding is applied at the bar open to positions already open, so skip the
        # fill bar itself and hold through the next 00:00 UTC funding.
        next_fund = T0 + 24 * HOUR
        while rows[-1][0] < next_fund:
            i = int((rows[-1][0] - T0) // HOUR) + 1
            rows.append(kline(i, 9935, 9940, 9930, 9935, 100))
        k4 = k4_flat(n=40, px=10000.0)
        fund_t = next_fund if any(r[0] == next_fund for r in rows) else None
        if fund_t is None:
            self.skipTest("constructed bars did not land on 00:00 UTC funding")
        funding = {"BTCUSDC": [{"fundingTime": fund_t, "fundingRate": 0.0001, "markPrice": 9935}]}
        cfg = S.BacktestConfig(symbols=("BTCUSDC",), trade_from_ms=T0, use_funding=True)
        result = S.run_backtest({"BTCUSDC": rows}, {"BTCUSDC": k4}, funding=funding, config=cfg)
        ev = [e for e in result.events if e["kind"] == "funding"]
        self.assertTrue(ev, "expected a funding event on the short")
        # Short receives a positive rate: cash > 0.
        self.assertGreater(ev[0]["cash"], 0)
        self.assertGreater(result.funding, 0)


class CacheHelpersNoNetwork(unittest.TestCase):
    def test_merge_and_gap_helpers(self):
        a = [kline(0, 1, 1, 1, 1), kline(2, 1, 1, 1, 1)]
        b = [kline(1, 2, 2, 2, 2)]
        m = D._merge_klines(a, b)
        self.assertEqual([r[0] for r in m], [T0, T0 + HOUR, T0 + 2 * HOUR])
        have = {r[0] for r in m}
        gaps = D._gaps(have, T0, T0 + 4 * HOUR, HOUR)
        self.assertEqual(gaps, [(T0 + 3 * HOUR, T0 + 4 * HOUR)])

    def test_official_host_only(self):
        self.assertEqual(D.FAPI_BASE, "https://fapi.binance.com")
        self.assertNotIn("demo-fapi", D.FAPI_BASE)



class SymbolFlagAndForeignSpecs(unittest.TestCase):
    def test_resolve_symbols_default_and_dash_t(self):
        from backtest import cli as B
        self.assertEqual(B.resolve_symbols(None, None), ("BTCUSDC", "ETHUSDC"))
        self.assertEqual(B.resolve_symbols(["NVDAUSDT"], None), ("NVDAUSDT",))
        self.assertEqual(B.resolve_symbols(["nvdaUSDT", "BTCUSDC"], None), ("NVDAUSDT", "BTCUSDC"))
        self.assertEqual(B.resolve_symbols(["NVDAUSDT,TSLAUSDT"], None), ("NVDAUSDT", "TSLAUSDT"))
        self.assertEqual(B.resolve_symbols(["ETHUSDC"], "BTCUSDC"), ("BTCUSDC", "ETHUSDC"))
        # de-dupe, first wins
        self.assertEqual(B.resolve_symbols(["BTCUSDC", "BTCUSDC"], None), ("BTCUSDC",))

    def test_parser_dash_t_and_default(self):
        from backtest import cli as B
        p = B.build_parser()
        a = p.parse_args(["--start", "2026-10-01", "--end", "2026-11-25"])
        self.assertIsNone(a.t_symbols)
        self.assertIsNone(a.symbols)
        self.assertEqual(B.resolve_symbols(a.t_symbols, a.symbols), ("BTCUSDC", "ETHUSDC"))
        b = p.parse_args(["--start", "2026-10-01", "--end", "2026-11-25", "-t", "NVDAUSDT"])
        self.assertEqual(B.resolve_symbols(b.t_symbols, b.symbols), ("NVDAUSDT",))
        c = p.parse_args(["--start", "2026-10-01", "--end", "2026-11-25", "-t", "NVDAUSDT", "-t", "TSLAUSDT"])
        self.assertEqual(B.resolve_symbols(c.t_symbols, c.symbols), ("NVDAUSDT", "TSLAUSDT"))
        d = p.parse_args(["--start", "2026-10-01", "--end", "2026-11-25", "--symbols", "ETHUSDC"])
        self.assertEqual(B.resolve_symbols(d.t_symbols, d.symbols), ("ETHUSDC",))
        self.assertIsNone(b.compress_width)
        e = p.parse_args(["--start", "2026-10-01", "--end", "2026-11-25", "-t", "NVDAUSDT", "--compress-width", "0.90"])
        self.assertAlmostEqual(e.compress_width, 0.90)

    def test_overlay_restores_live_rules_tables(self):
        before_sym = R.SYMBOLS
        before_tick = dict(R.TICK)
        sp = S.SymbolSpec(
            symbol="NVDAUSDT", tick=0.01, step=0.01, min_qty=0.01, min_notional=5.0,
            compress_width=None, quote="USDT", source="test",
        )
        with S.overlay_rules({"NVDAUSDT": sp}):
            self.assertEqual(R.SYMBOLS, ("NVDAUSDT",))
            self.assertEqual(R.TICK["NVDAUSDT"], 0.01)
            sl, tp = R.stops_from_trigger("NVDAUSDT", "short", 148.09)
            self.assertGreater(sl, 148.09)
            self.assertLess(tp, 148.09)
            sz = R.size_order("NVDAUSDT", 148.09, sl)
            self.assertIsNotNone(sz)
            self.assertEqual(sz["leverage"], 10)
            self.assertLessEqual(sz["risk_usd"], 500)
        self.assertEqual(R.SYMBOLS, before_sym)
        self.assertEqual(R.TICK, before_tick)
        self.assertNotIn("NVDAUSDT", R.TICK)

    def test_foreign_symbol_skips_compression_without_width(self):
        # Tight box that would arm ETH compression, reused on a fake equity spec.
        rows = []
        t0 = T0
        px = 200.0
        def add(o, h, l, c, v, hours=1):
            nonlocal t0
            rows.append([t0, o, h, l, c, v, t0 + hours * HOUR - 1])
            t0 += hours * HOUR
        for _ in range(10):
            add(px, px + 0.5, px - 0.5, px - 0.8, 5000); px -= 0.8
        for _ in range(6):
            add(px, px + 0.3, px - 0.3, px + 0.05, 800); px += 0.05
        k4 = k4_flat(n=16, px=195.0, t0=T0)
        spec_off = S.SymbolSpec("NVDAUSDT", 0.01, 0.01, 0.01, 5.0, None, quote="USDT", source="test")
        cfg = S.BacktestConfig(
            symbols=("NVDAUSDT",), trade_from_ms=T0, use_funding=False,
            symbol_specs={"NVDAUSDT": spec_off},
        )
        off = S.run_backtest({"NVDAUSDT": rows}, {"NVDAUSDT": k4}, config=cfg)
        self.assertFalse(any(e["kind"] == "arm" and e.get("entry_kind") == "compression" for e in off.events), off.events)
        self.assertEqual(R.SYMBOLS, ("BTCUSDC", "ETHUSDC"))  # restored

        spec_on = S.SymbolSpec("NVDAUSDT", 0.01, 0.01, 0.01, 5.0, 0.0090, quote="USDT", source="test")
        cfg2 = S.BacktestConfig(
            symbols=("NVDAUSDT",), trade_from_ms=T0, use_funding=False,
            symbol_specs={"NVDAUSDT": spec_on},
        )
        on = S.run_backtest({"NVDAUSDT": rows}, {"NVDAUSDT": k4}, config=cfg2)
        arms = [e for e in on.events if e["kind"] == "arm" and e.get("entry_kind") == "compression"]
        self.assertTrue(arms, on.events)
        self.assertEqual(on.config["symbol_specs"]["NVDAUSDT"]["compress_width"], 0.0090)
        self.assertEqual(R.SYMBOLS, ("BTCUSDC", "ETHUSDC"))
        self.assertNotIn("NVDAUSDT", R.TICK)

    def test_foreign_sizing_uses_injected_tick_not_btc_tables(self):
        sp = S.SymbolSpec("NVDAUSDT", 0.01, 0.01, 0.01, 5.0, 0.0090, source="test")
        with S.overlay_rules({"NVDAUSDT": sp}):
            sl, tp = R.stops_from_trigger("NVDAUSDT", "short", 148.09)
            raw = 148.09 * 1.05
            self.assertEqual(sl, float(R.fmt_price(R.round_tick(raw, "NVDAUSDT", "up"), "NVDAUSDT")))
            self.assertGreater(sl, raw - 0.01 + 1e-12)  # tick size is 0.01, not BTC's 0.1
            sz = R.size_order("NVDAUSDT", 148.09, sl)
            expected_q0 = R.floor_qty(R.SLOT_USDC * R.FIXED_LEVERAGE / 148.09, "NVDAUSDT")
            self.assertLessEqual(sz["qty"], expected_q0)
            self.assertEqual(round(sz["qty"] / 0.01) * 0.01, sz["qty"])
            self.assertLessEqual(sz["qty"] * abs(148.09 - sl), 500 + 1e-6)


if __name__ == "__main__":
    unittest.main()

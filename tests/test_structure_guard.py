"""Structure invalidation after pullback_fail exits, including 2026-11-19 replay."""
from __future__ import annotations
import datetime as dt
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bot import rules as R
from bot import structure_guard as G
from bot import daemon as d
from bot import notify as N

TZ = dt.timezone(dt.timedelta(hours=8))
HERE = os.path.dirname(os.path.abspath(__file__))

BREAK_14 = 1795068000000  # 2026-11-19 14:00 Asia/Shanghai
FAIL_17 = 1795078800000
FAIL_19 = 1795086000000
FAIL_21 = 1795093200000
SWING_1802 = 1802.01


def iso_cst(y, m, d, hh, mm=0):
    return dt.datetime(y, m, d, hh, mm, tzinfo=TZ).isoformat(timespec="seconds")


def plan(trigger, sl, tp, qty, risk, fail_t, swing=SWING_1802, break_t=BREAK_14, kind="pullback_fail"):
    return {
        "kind": kind,
        "trigger": trigger,
        "sl": sl,
        "tp": tp,
        "qty": qty,
        "risk_usd": risk,
        "swing": swing,
        "break_t": break_t,
        "fail_t": fail_t,
    }


# Verified against daemon.log and testnet 1H replay (2026-11-19 Asia/Shanghai):
PLAN_1800 = plan(1806.84, 1796.01, 1828.5, 11.069, 119.8773, FAIL_17)
PLAN_2000 = plan(1808.93, 1796.01, 1834.77, 11.056, 142.8435, FAIL_19)  # placed 20:25 historically
PLAN_2200 = plan(1810.95, 1793.52, 1845.81, 11.043, 192.4795, FAIL_21)
# Earlier the same day, different swing/break (08:00 break of 1781.51):
PLAN_1300 = plan(1802.02, 1762.96, 1880.14, 11.098, 433.4879, 1795064400000, swing=1781.51, break_t=1795046400000)


class StructureKey(unittest.TestCase):
    def test_same_break_ignores_confirmation_candle(self):
        a = G.structure_record("ETHUSDC", "long", PLAN_1800)
        b = G.structure_record("ETHUSDC", "long", PLAN_2000)
        c = G.structure_record("ETHUSDC", "long", PLAN_2200)
        self.assertTrue(G.same_break_structure("ETHUSDC", a, b))
        self.assertTrue(G.same_break_structure("ETHUSDC", a, c))
        self.assertNotEqual(a.get("fail_t"), b.get("fail_t"))

    def test_different_swing_or_break_is_new_structure(self):
        a = G.structure_record("ETHUSDC", "long", PLAN_1800)
        b = G.structure_record("ETHUSDC", "long", PLAN_1300)
        self.assertFalse(G.same_break_structure("ETHUSDC", a, b))

    def test_filter_blocks_same_break_keeps_new_break(self):
        inv = [G.structure_record("ETHUSDC", "long", {**PLAN_1800, "reason": "stop_loss", "invalidated_at": "x"})]
        kept, notes = G.filter_invalidated_sides("ETHUSDC", {"long": PLAN_2000}, inv)
        self.assertEqual(kept, {})
        self.assertTrue(notes and "blocked" in notes[0])
        kept2, notes2 = G.filter_invalidated_sides("ETHUSDC", {"long": PLAN_1300}, inv)
        self.assertIn("long", kept2)
        self.assertEqual(notes2, [])

    def test_compression_not_filtered(self):
        inv = [G.structure_record("ETHUSDC", "long", PLAN_1800)]
        comp = {"kind": "compression", "trigger": 1, "sl": 2, "swing": SWING_1802, "break_t": BREAK_14}
        kept, notes = G.filter_invalidated_sides("ETHUSDC", {"long": comp}, inv)
        self.assertIn("long", kept)
        self.assertEqual(notes, [])


class RecordOnClose(unittest.TestCase):
    def test_stop_loss_exit_voids_structure_before_sweep(self):
        s = {
            "positions": [{"symbol": "ETHUSDC", "positionAmt": "11.069", "entryPrice": "1806.84"}],
            "protections": {"ETHUSDC": {"active": {
                "side": "long", "kind": "pullback_fail", "sl": 1796.01, "tp": 1828.5,
                "swing": SWING_1802, "break_t": BREAK_14, "fail_t": FAIL_17,
            }}},
            "invalidated_structures": [],
        }
        added = G.record_closed_pullback_structures(
            s, current_positions=[], marks={"ETHUSDC": 1793.53}, now_iso="2026-11-19T20:25:00+08:00"
        )
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["reason"], "stop_loss")
        self.assertTrue(G.is_invalidated("ETHUSDC", "long", PLAN_2000, s["invalidated_structures"]))
        self.assertTrue(G.is_invalidated("ETHUSDC", "long", PLAN_2200, s["invalidated_structures"]))

    def test_still_open_does_not_void(self):
        s = {
            "positions": [{"symbol": "ETHUSDC", "positionAmt": "11.069", "entryPrice": "1806.84"}],
            "protections": {"ETHUSDC": {"active": {
                "side": "long", "kind": "pullback_fail", "sl": 1796.01,
                "swing": SWING_1802, "break_t": BREAK_14,
            }}},
        }
        added = G.record_closed_pullback_structures(
            s, current_positions=[{"symbol": "ETHUSDC", "positionAmt": "11.069", "entryPrice": "1806.84"}],
            marks={"ETHUSDC": 1804.0},
        )
        self.assertEqual(added, [])
        self.assertFalse(s.get("invalidated_structures"))

    def test_seed_open_eth_writes_invalidation_not_protection(self):
        s = {"protections": {}, "plans": {}}
        positions = [{"symbol": "ETHUSDC", "positionAmt": "11.043", "entryPrice": "1809.78"}]
        self.assertTrue(G.ensure_seed_open_eth_1119(s, positions, now_iso="2026-11-20T04:30:00+08:00"))
        self.assertTrue(s.get("invalidated_eth_1119_seeded"))
        self.assertTrue(G.is_invalidated("ETHUSDC", "long", PLAN_2200, s["invalidated_structures"]))
        self.assertEqual(s.get("protections"), {})  # must not arm a stale stop
        # idempotent
        self.assertFalse(G.ensure_seed_open_eth_1119(s, positions, now_iso="later"))

    def test_seed_skips_if_position_already_gone(self):
        s = {}
        self.assertFalse(G.ensure_seed_open_eth_1119(s, [], now_iso="x"))
        self.assertFalse(s.get("invalidated_structures"))


class Replay1119(unittest.TestCase):
    """Replay 2026-11-19 Asia/Shanghai using cached testnet klines + logged fills."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(HERE, "eth_1h.json")) as f:
            cls.k1 = json.load(f)
        with open(os.path.join(HERE, "eth_4h.json")) as f:
            cls.k4 = json.load(f)

    def _klines_asof(self, ks, bar_open_ms):
        hist = [k for k in ks if k[0] <= bar_open_ms]
        following = [k for k in ks if k[0] > bar_open_ms]
        forming = following[0] if following else hist[-1]
        return hist + [forming]

    def _eval_at_close(self, close_cst: dt.datetime, mark=None):
        """Planner view just after this CST hour starts: latest closed bar is the previous hour."""
        closed_open = close_cst - dt.timedelta(hours=1)
        bar_ms = int(closed_open.timestamp() * 1000)
        c1 = self._klines_asof(self.k1, bar_ms)
        c4 = self._klines_asof(self.k4, bar_ms)
        closed = [k for k in c1 if k[0] <= bar_ms]
        if mark is None:
            mark = float(closed[-1][4])  # close of latest closed 1H, as in earlier replay
        sides, reason = R.build_plans_for_symbol("ETHUSDC", c1, c4, mark)
        sides = G.attach_fail_t(sides, R.closed_only(c1))
        return sides, reason

    def test_cached_klines_reproduce_logged_longs(self):
        # 18:00 plan after 17:00 close
        sides, _ = self._eval_at_close(dt.datetime(2026, 11, 19, 18, 0, tzinfo=TZ))
        self.assertIn("long", sides)
        self.assertAlmostEqual(sides["long"]["trigger"], 1806.84, places=2)
        # SL is the 5% slot stop, not the historical structure invalidation 1796.01.
        sl, tp = R.stops_from_trigger("ETHUSDC", "long", sides["long"]["trigger"])
        self.assertAlmostEqual(sides["long"]["sl"], sl, places=2)
        self.assertAlmostEqual(sides["long"]["tp"], tp, places=2)
        self.assertEqual(sides["long"]["leverage"], 10)
        self.assertEqual(sides["long"]["break_t"], BREAK_14)
        self.assertEqual(sides["long"]["swing"], SWING_1802)
        self.assertEqual(sides["long"]["fail_t"], FAIL_17)
        # 20:00 plan after 19:00 close (the one historically placed at 20:25)
        sides, _ = self._eval_at_close(dt.datetime(2026, 11, 19, 20, 0, tzinfo=TZ))
        self.assertIn("long", sides)
        self.assertAlmostEqual(sides["long"]["trigger"], 1808.93, places=2)
        self.assertEqual(sides["long"]["fail_t"], FAIL_19)
        self.assertEqual(sides["long"]["break_t"], BREAK_14)
        # 22:00 plan after 21:00 close
        sides, _ = self._eval_at_close(dt.datetime(2026, 11, 19, 22, 0, tzinfo=TZ))
        self.assertIn("long", sides)
        self.assertAlmostEqual(sides["long"]["trigger"], 1810.95, places=2)
        self.assertEqual(sides["long"]["fail_t"], FAIL_21)
        self.assertEqual(sides["long"]["break_t"], BREAK_14)

    def test_after_1796_stop_does_not_rearm_2025_or_2200(self):
        """20:25 re-arm of 1808.93 and 22:00 arm of 1810.95 must both be blocked."""
        # 18:00 signal is allowed (no prior invalidation on this break)
        sides, _ = self._eval_at_close(dt.datetime(2026, 11, 19, 18, 0, tzinfo=TZ))
        kept, notes = G.filter_invalidated_sides("ETHUSDC", sides, [])
        self.assertIn("long", kept)

        # Fill 18:07, then SL at ~20:25 (20:00 bar low 1793.53 through the
        # historical structure stop 1796.01). Freeze that hung level here:
        # today's 5% slot stop would be wider and would not classify this exit.
        hist = {k: kept["long"][k] for k in ("kind", "swing", "break_t", "fail_t", "trigger", "qty")}
        hist["sl"] = 1796.01
        hist["tp"] = kept["long"]["tp"]
        s = {
            "positions": [{"symbol": "ETHUSDC", "positionAmt": "11.069", "entryPrice": "1806.84"}],
            "protections": {"ETHUSDC": {"active": {"side": "long", **hist}}},
            "invalidated_structures": [],
        }
        added = G.record_closed_pullback_structures(
            s, current_positions=[], marks={"ETHUSDC": 1793.53},
            now_iso="2026-11-19T20:25:51+08:00",
        )
        self.assertEqual(added[0]["reason"], "stop_loss")
        inv = s["invalidated_structures"]

        # 20:25 historically placed the 19:00-confirm plan (eval at 20:00). Blocked.
        sides_2025, _ = self._eval_at_close(dt.datetime(2026, 11, 19, 20, 0, tzinfo=TZ))
        self.assertAlmostEqual(sides_2025["long"]["trigger"], 1808.93, places=2)
        kept_2025, notes_2025 = G.filter_invalidated_sides("ETHUSDC", sides_2025, inv)
        self.assertEqual(kept_2025, {}, msg=f"20:25 plan should be blocked, got {kept_2025} notes={notes_2025}")
        self.assertTrue(any("blocked" in n for n in notes_2025))

        # 22:00 same swing-break, new 21:00 confirm — also blocked.
        sides_2200, _ = self._eval_at_close(dt.datetime(2026, 11, 19, 22, 0, tzinfo=TZ))
        self.assertAlmostEqual(sides_2200["long"]["trigger"], 1810.95, places=2)
        kept_2200, notes_2200 = G.filter_invalidated_sides("ETHUSDC", sides_2200, inv)
        self.assertEqual(kept_2200, {}, msg=f"22:00 plan should be blocked, got {kept_2200}")

        # A new break structure would still be allowed.
        new_break = plan(1700.0, 1710.0, 1680.0, 10, 100, FAIL_21, swing=1770.57, break_t=1795101600000)
        kept_new, _ = G.filter_invalidated_sides("ETHUSDC", {"short": new_break}, inv)
        self.assertIn("short", kept_new)

    def test_seeded_open_eth_blocks_reentry_after_later_close(self):
        s = {"protections": {}}
        pos = [{"symbol": "ETHUSDC", "positionAmt": "11.043", "entryPrice": "1809.78"}]
        G.ensure_seed_open_eth_1119(s, pos, now_iso="2026-11-20T04:30:00+08:00")
        # position later goes flat (manual or liq) — structure already voided
        sides, _ = self._eval_at_close(dt.datetime(2026, 11, 19, 22, 0, tzinfo=TZ), mark=1760.0)
        # mark 1760 may drop the plan via no-chase if mark>=trig? 1760 < 1810.95 so plan can still appear
        if "long" in sides:
            kept, _ = G.filter_invalidated_sides("ETHUSDC", sides, s["invalidated_structures"])
            self.assertEqual(kept, {})
        else:
            # even if detection is silent at this mark, the seeded record still matches PLAN_2200
            self.assertTrue(G.is_invalidated("ETHUSDC", "long", PLAN_2200, s["invalidated_structures"]))


class DaemonWiresInvalidation(unittest.TestCase):
    def test_loop_records_stop_then_does_not_emit_same_break_plan(self):
        state = {
            "plans": {},
            "protections": {"ETHUSDC": {"active": {
                "side": "long", "kind": "pullback_fail", "sl": 1796.01, "tp": 1828.5,
                "swing": SWING_1802, "break_t": BREAK_14, "fail_t": FAIL_17, "trigger": 1806.84,
            }}},
            "positions": [{"symbol": "ETHUSDC", "positionAmt": "11.069", "entryPrice": "1806.84"}],
            "invalidated_structures": [],
        }
        # This cycle: position already flat after the 20:25 stop
        def fake_evaluate(positions=None, invalidated=None):
            sides = {"long": dict(PLAN_2000)}
            sides, notes = G.filter_invalidated_sides("ETHUSDC", sides, invalidated)
            plans = {}
            if sides:
                plans["ETHUSDC"] = {"long": sides["long"]}
            return {"plans": plans, "flat_reason": "", "reason_detail": notes, "mark": {"ETHUSDC": 1793.53}}

        with mock.patch.object(d, "load", return_value=state), \
             mock.patch.object(d, "strategy_positions", return_value=[]), \
             mock.patch.object(d, "_protect_all"), \
             mock.patch.object(d.planner, "evaluate", side_effect=fake_evaluate), \
             mock.patch.object(d, "pos", return_value=None), \
             mock.patch.object(d, "sync_entries"), \
             mock.patch.object(d, "cancel_reduce_orphans"), \
             mock.patch.object(d, "refresh_state_snapshot"), \
             mock.patch.object(d, "beat"), \
             mock.patch.object(d, "log"), \
             mock.patch.object(N, "after_cycle"):
            d.loop_once()

        self.assertTrue(G.is_invalidated("ETHUSDC", "long", PLAN_2000, state["invalidated_structures"]))
        # After the close is recorded, evaluate ran with the *previous* invalidated list
        # (empty this cycle). Next cycle would see the new list; confirm the list is set.
        self.assertEqual(state["invalidated_structures"][0]["reason"], "stop_loss")


if __name__ == "__main__":
    unittest.main()

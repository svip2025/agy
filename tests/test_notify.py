"""Unit tests for paper notify change detection. No network."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bot import notify as N


def _state(positions=None, algos=None):
    return {"positions": positions or [], "algo_open": algos or []}


class DiffTests(unittest.TestCase):
    def test_mark_price_ignored(self):
        pos = {"symbol": "BTCUSDC", "positionAmt": "-0.280", "entryPrice": "71271.6", "unRealizedProfit": "10"}
        a = N.snapshot_from_state(_state([pos]))
        pos2 = dict(pos)
        pos2["unRealizedProfit"] = "80"
        b = N.snapshot_from_state(_state([pos2]))
        self.assertEqual(N.diff_snapshots(a, b), [])

    def test_position_open_close_change(self):
        empty = N.snapshot_from_state(_state())
        opened = N.snapshot_from_state(_state([
            {"symbol": "ETHUSDC", "positionAmt": "-9.939", "entryPrice": "2013.43"},
        ]))
        ev = N.diff_snapshots(empty, opened)
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["kind"], "position_opened")
        ev2 = N.diff_snapshots(opened, empty)
        self.assertEqual(ev2[0]["kind"], "position_closed")
        changed = N.snapshot_from_state(_state([
            {"symbol": "ETHUSDC", "positionAmt": "-9.939", "entryPrice": "2014.00"},
        ]))
        ev3 = N.diff_snapshots(opened, changed)
        self.assertEqual(ev3[0]["kind"], "position_changed")

    def test_algo_place_cancel_and_price_change(self):
        before = N.snapshot_from_state(_state(algos=[{
            "algoId": 1, "symbol": "BTCUSDC", "side": "BUY",
            "orderType": "STOP_MARKET", "triggerPrice": "72814.3",
            "quantity": "0.280", "reduceOnly": True, "clientAlgoId": "sl",
        }]))
        after_new = N.snapshot_from_state(_state(algos=[{
            "algoId": 1, "symbol": "BTCUSDC", "side": "BUY",
            "orderType": "STOP_MARKET", "triggerPrice": "72814.3",
            "quantity": "0.280", "reduceOnly": True, "clientAlgoId": "sl",
        }, {
            "algoId": 2, "symbol": "BTCUSDC", "side": "SELL",
            "orderType": "STOP_MARKET", "triggerPrice": "71000",
            "quantity": "0.280", "reduceOnly": False, "clientAlgoId": "entry",
        }]))
        ev = N.diff_snapshots(before, after_new)
        self.assertEqual(ev[0]["kind"], "algo_placed")
        self.assertEqual(ev[0]["role"], "entry")
        cancelled = N.snapshot_from_state(_state())
        ev2 = N.diff_snapshots(before, cancelled)
        # Without exchange history, do not assume a cancel.
        self.assertEqual(ev2[0]["kind"], "algo_removed")
        self.assertEqual(ev2[0]["algoStatus"], "UNKNOWN")
        self.assertEqual(ev2[0]["role"], "protect")
        ev2b = N.diff_snapshots(before, cancelled, {"1": {"algoStatus": "CANCELED"}})
        self.assertEqual(ev2b[0]["kind"], "algo_cancelled")
        self.assertEqual(ev2b[0]["algoStatus"], "CANCELED")
        repriced = N.snapshot_from_state(_state(algos=[{
            "algoId": 1, "symbol": "BTCUSDC", "side": "BUY",
            "orderType": "STOP_MARKET", "triggerPrice": "73000",
            "quantity": "0.280", "reduceOnly": True, "clientAlgoId": "sl",
        }]))
        ev3 = N.diff_snapshots(before, repriced)
        self.assertEqual(ev3[0]["kind"], "algo_changed")

    def test_new_fill_only_when_id_is_new(self):
        prev = {"positions": {}, "algos": [], "trade_ids": ["10"]}
        cur = {"positions": {}, "algos": [], "trade_ids": ["10", "11"], "_new_trades": [
            {"id": 11, "symbol": "BTCUSDC", "side": "SELL", "price": "71271.6", "qty": "0.280"},
        ]}
        ev = N.diff_snapshots(prev, cur)
        self.assertEqual(ev[0]["kind"], "fill")
        self.assertEqual(ev[0]["id"], "11")
        cur2 = {"positions": {}, "algos": [], "trade_ids": ["10"], "_new_trades": []}
        self.assertEqual(N.diff_snapshots(prev, cur2), [])


    def test_finished_algo_is_not_cancelled(self):
        before = N.snapshot_from_state(_state(algos=[{
            "algoId": 1000000293852059, "symbol": "ETHUSDC", "side": "SELL",
            "orderType": "STOP_MARKET", "triggerPrice": "1755.84",
            "quantity": "11.390", "reduceOnly": False,
            "clientAlgoId": "paper2_ETHUSDC_short_pullback_fail_1",
        }]))
        after = N.snapshot_from_state(_state())
        ev = N.diff_snapshots(before, after, {
            "1000000293852059": {
                "algoStatus": "FINISHED",
                "actualOrderId": "1053824883",
                "actualPrice": "1756.10000",
                "actualQty": "11.390",
            }
        })
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["kind"], "algo_finished")
        self.assertEqual(ev[0]["role"], "entry")
        self.assertEqual(ev[0]["algoStatus"], "FINISHED")
        self.assertEqual(ev[0]["actualOrderId"], "1053824883")
        self.assertNotEqual(ev[0]["kind"], "algo_cancelled")

    def test_incident_fill_payload_uses_finished_not_cancelled(self):
        """Replay of 2026-11-20 05:01 Asia/Shanghai ETHUSDC entry fill."""
        prev = N.snapshot_from_state(_state(algos=[{
            "algoId": 1000000293852059, "symbol": "ETHUSDC", "side": "SELL",
            "orderType": "STOP_MARKET", "triggerPrice": "1755.84",
            "quantity": "11.390", "reduceOnly": False,
            "clientAlgoId": "paper2_ETHUSDC_short_pullback_fail_1",
        }]))
        cur = N.snapshot_from_state(_state(
            positions=[{
                "symbol": "ETHUSDC", "positionAmt": "-11.390", "entryPrice": "1756.1",
            }],
            algos=[{
                "algoId": 1000000293852990, "symbol": "ETHUSDC", "side": "BUY",
                "orderType": "STOP_MARKET", "triggerPrice": "1787.76",
                "quantity": "11.390", "reduceOnly": True, "clientAlgoId": "sl",
            }, {
                "algoId": 1000000293852995, "symbol": "ETHUSDC", "side": "BUY",
                "orderType": "TAKE_PROFIT_MARKET", "triggerPrice": "1692.00",
                "quantity": "11.390", "reduceOnly": True, "clientAlgoId": "tp",
            }],
        ))
        cur["trade_ids"] = ["133571999"]
        cur["_new_trades"] = [{
            "id": 133571999, "symbol": "ETHUSDC", "side": "SELL",
            "price": "1756.10", "qty": "11.390",
        }]
        ev = N.diff_snapshots(prev, cur, {
            "1000000293852059": {
                "algoStatus": "FINISHED",
                "actualOrderId": "1053824883",
                "actualPrice": "1756.10000",
                "actualQty": "11.390",
            }
        })
        kinds = [x["kind"] for x in ev]
        self.assertEqual(kinds.count("algo_cancelled"), 0)
        self.assertIn("algo_finished", kinds)
        self.assertIn("position_opened", kinds)
        self.assertIn("fill", kinds)
        self.assertEqual(kinds.count("algo_placed"), 2)

    def test_triggered_status_counts_as_finished(self):
        before = N.snapshot_from_state(_state(algos=[{
            "algoId": 9, "symbol": "BTCUSDC", "side": "SELL",
            "orderType": "STOP_MARKET", "triggerPrice": "1",
            "quantity": "1", "reduceOnly": False, "clientAlgoId": "e",
        }]))
        after = N.snapshot_from_state(_state())
        ev = N.diff_snapshots(before, after, {"9": {"algoStatus": "TRIGGERED"}})
        self.assertEqual(ev[0]["kind"], "algo_finished")

    def test_unknown_status_is_removed_not_cancelled(self):
        before = N.snapshot_from_state(_state(algos=[{
            "algoId": 9, "symbol": "BTCUSDC", "side": "SELL",
            "orderType": "STOP_MARKET", "triggerPrice": "1",
            "quantity": "1", "reduceOnly": False, "clientAlgoId": "e",
        }]))
        after = N.snapshot_from_state(_state())
        ev = N.diff_snapshots(before, after, {})
        self.assertEqual(ev[0]["kind"], "algo_removed")
        ev2 = N.diff_snapshots(before, after, {"9": {"ERR": 400}})
        self.assertEqual(ev2[0]["kind"], "algo_removed")


class AfterCycleStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = self.tmpdir.name
        self.paths = {
            "WEBHOOK_PATH": os.path.join(self.root, "webhook.json"),
            "SNAPSHOT_PATH": os.path.join(self.root, "notify_snapshot.json"),
            "ALERTS_PATH": os.path.join(self.root, "notify_alerts.jsonl"),
            "ROOT": self.root,
        }
        for k, v in self.paths.items():
            p = mock.patch.object(N, k, v)
            p.start()
            self.addCleanup(p.stop)

    def test_after_cycle_looks_up_finished_status(self):
        posted = []
        def capture(events, snapshot):
            posted.append(events)
            return True
        entry = {
            "algoId": 1000000293852059, "symbol": "ETHUSDC", "side": "SELL",
            "orderType": "STOP_MARKET", "triggerPrice": "1755.84",
            "quantity": "11.390", "reduceOnly": False,
            "clientAlgoId": "paper2_ETHUSDC_short_pullback_fail_1",
        }
        with mock.patch.object(N, "fetch_new_trades", return_value=([], [])), \
             mock.patch.object(N, "fetch_algo_statuses", return_value={
                 "1000000293852059": {"algoStatus": "FINISHED", "actualOrderId": "1053824883"}
             }) as fetch, \
             mock.patch.object(N, "post_webhook", side_effect=capture):
            N._after_cycle_inner(_state(algos=[entry]))
            N._after_cycle_inner(_state(positions=[
                {"symbol": "ETHUSDC", "positionAmt": "-11.390", "entryPrice": "1756.1"},
            ]))
        fetch.assert_called()
        kinds = [x["kind"] for ev in posted for x in ev]
        self.assertIn("algo_finished", kinds)
        self.assertNotIn("algo_cancelled", kinds)
        self.assertIn("position_opened", kinds)

class AfterCycleTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = self.tmpdir.name
        self.paths = {
            "WEBHOOK_PATH": os.path.join(self.root, "webhook.json"),
            "SNAPSHOT_PATH": os.path.join(self.root, "notify_snapshot.json"),
            "ALERTS_PATH": os.path.join(self.root, "notify_alerts.jsonl"),
            "ROOT": self.root,
        }
        self.patches = [
            mock.patch.object(N, k, v) for k, v in self.paths.items()
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_first_cycle_saves_baseline_without_webhook(self):
        posted = []
        with mock.patch.object(N, "fetch_new_trades", return_value=([], [])), \
             mock.patch.object(N, "post_webhook", side_effect=lambda *a, **k: posted.append(1) or True):
            N._after_cycle_inner(_state([
                {"symbol": "BTCUSDC", "positionAmt": "-0.280", "entryPrice": "71271.6"},
            ]))
        self.assertTrue(os.path.exists(self.paths["SNAPSHOT_PATH"]))
        self.assertEqual(posted, [])

    def test_change_posts_and_updates_snapshot(self):
        with mock.patch.object(N, "fetch_new_trades", return_value=([], [])), \
             mock.patch.object(N, "post_webhook", return_value=True):
            N._after_cycle_inner(_state())
            N._after_cycle_inner(_state([
                {"symbol": "BTCUSDC", "positionAmt": "-0.280", "entryPrice": "71271.6"},
            ]))
        snap = N._load_json(self.paths["SNAPSHOT_PATH"], {})
        self.assertIn("BTCUSDC", snap.get("positions") or {})
        with open(self.paths["ALERTS_PATH"], encoding="utf-8") as f:
            line = f.readline()
        self.assertIn("position_opened", line)

    def test_failed_webhook_retries_same_event(self):
        posts = []
        def fail(*a, **k):
            posts.append(1)
            return False
        with mock.patch.object(N, "fetch_new_trades", return_value=([], [])), \
             mock.patch.object(N, "post_webhook", side_effect=fail), \
             mock.patch.object(N, "RETRY_SEC", 0):
            N._after_cycle_inner(_state())
            N._after_cycle_inner(_state([
                {"symbol": "BTCUSDC", "positionAmt": "-0.280", "entryPrice": "71271.6"},
            ]))
            # snapshot should still be the empty baseline plus pending markers
            snap = N._load_json(self.paths["SNAPSHOT_PATH"], {})
            self.assertNotIn("BTCUSDC", snap.get("positions") or {})
            N._after_cycle_inner(_state([
                {"symbol": "BTCUSDC", "positionAmt": "-0.280", "entryPrice": "71271.6"},
            ]))
        self.assertEqual(len(posts), 2)

    def test_notify_exception_does_not_raise(self):
        with mock.patch.object(N, "_after_cycle_inner", side_effect=RuntimeError("boom")):
            N.after_cycle(_state())  # must not raise


class TwoBookNotifyTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = self.tmpdir.name
        for k, v in {
            "WEBHOOK_PATH": os.path.join(self.root, "webhook.json"),
            "SNAPSHOT_PATH": os.path.join(self.root, "notify_snapshot.json"),
            "ALERTS_PATH": os.path.join(self.root, "notify_alerts.jsonl"),
            "ROOT": self.root,
        }.items():
            p = mock.patch.object(N, k, v)
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def _tb_state(e0_pos=None, b4_pos=None, e0_pend=None, skim=0, brake=1.0):
        return {
            "exchange": "bybit",
            "e0": {
                "positions": e0_pos or {},
                "pending": e0_pend or {},
                "sizing": {"skim_count": skim, "vault_reserved": skim * 1500.0, "last_brake_mult": brake},
                "retired_stops": {},
            },
            "b4": {
                "positions": b4_pos or {},
                "pending": {},
                "sizing": {"skim_count": 0, "vault_reserved": 0.0, "last_brake_mult": 1.0},
                "retired_stops": {},
            },
        }

    def test_placeholder_webhook_treated_as_unconfigured(self):
        with open(os.path.join(self.root, "webhook.json"), "w", encoding="utf-8") as f:
            f.write('{"url": "PASTE_WEBHOOK_URL", "key": "PASTE_SENDER_KEY"}')
        self.assertEqual(N.load_webhook(), ("", ""))

    def test_local_only_advances_positions_and_reports_mismatch_once_per_occurrence(self):
        empty = self._tb_state()
        opened = self._tb_state(b4_pos={"BTCUSDT": {"side": "long", "qty": 0.1, "entry": 50_000}})
        mismatch = {"kind": "reconcile_mismatch", "symbol": "BTCUSDT", "virtual_qty": 0.1, "exchange_qty": 0.2}
        with mock.patch.object(N, "post_webhook") as post:
            N.after_twobook_tick(empty, runtime_dir=self.root)
            for _ in range(65):
                N.after_twobook_tick(opened, runtime_dir=self.root, extra_events=[mismatch])
            snap = N._load_json(N.SNAPSHOT_PATH, {})
            self.assertIn("BTCUSDT", snap["books"]["b4"]["positions"])
            self.assertFalse(any(key.startswith("_pending") for key in snap))
            N.after_twobook_tick(empty, runtime_dir=self.root)
            N.after_twobook_tick(empty, runtime_dir=self.root, extra_events=[mismatch])
        post.assert_not_called()
        with open(N.ALERTS_PATH, encoding="utf-8") as f:
            rows = [json.loads(line) for line in f]
        self.assertEqual([row["status"] for row in rows], ["local_only"] * 3)
        self.assertEqual([[ev["kind"] for ev in row["events"]] for row in rows], [
            ["position_opened", "reconcile_mismatch"], ["position_closed"], ["reconcile_mismatch"],
        ])

    def test_removing_webhook_drains_legacy_pending_even_during_backoff(self):
        event = {"kind": "reconcile_mismatch", "symbol": "ETHUSDT"}
        state = self._tb_state()
        old = N.twobook_snapshot_from_state(state)
        old.update(_pending_extra=[event] * 256, _pending_try=N.time.time(), _pending_fp=N.event_fingerprint([event]))
        N._atomic_write(N.SNAPSHOT_PATH, old)
        with mock.patch.object(N, "post_webhook") as post:
            N.after_twobook_tick(state, runtime_dir=self.root, extra_events=[event])
            with mock.patch.object(N, "load_webhook", return_value=("endpoint", "key")):
                N.after_twobook_tick(state, runtime_dir=self.root, extra_events=[event])
        post.assert_not_called()
        snap = N._load_json(N.SNAPSHOT_PATH, {})
        self.assertFalse(any(key.startswith("_pending") for key in snap))
        with open(N.ALERTS_PATH, encoding="utf-8") as f:
            row, = [json.loads(line) for line in f]
        self.assertEqual((row["status"], row["events"]), ("local_only", [event]))

    def test_failed_delivery_keeps_bounded_unique_extras_until_recovery(self):
        state = self._tb_state()
        events = [{"kind": "oco_whipsaw", "entry_px": i} for i in range(60)]
        mismatch = {"kind": "reconcile_mismatch", "symbol": "BTCUSDT"}
        with mock.patch.object(N, "load_webhook", return_value=("endpoint", "key")), \
             mock.patch.object(N, "post_webhook", side_effect=[False, False, True]) as post, \
             mock.patch.object(N.time, "time", return_value=1_000) as clock:
            N.after_twobook_tick(state, runtime_dir=self.root, extra_events=events + [mismatch] * 100)
            retained = (events + [mismatch])[-50:]
            self.assertEqual(N._load_json(N.SNAPSHOT_PATH, {})["_pending_extra"], retained)
            N.after_twobook_tick(state, runtime_dir=self.root, extra_events=[mismatch])
            self.assertEqual(post.call_count, 1)
            new_event = {"kind": "account_underfunded", "wallet": 100}
            N.after_twobook_tick(state, runtime_dir=self.root, extra_events=[new_event, mismatch])
            retained = (retained + [new_event])[-50:]
            self.assertEqual(N._load_json(N.SNAPSHOT_PATH, {})["_pending_extra"], retained)
            clock.return_value += N.RETRY_SEC
            N.after_twobook_tick(state, runtime_dir=self.root, extra_events=[mismatch])
            self.assertEqual(post.call_args.args[0], retained)
            self.assertNotIn("_pending_extra", N._load_json(N.SNAPSHOT_PATH, {}))
            N.after_twobook_tick(state, runtime_dir=self.root, extra_events=[mismatch])
            self.assertEqual(post.call_count, 3)

    def test_twobook_tick_diff_and_extra_event_retry(self):
        posted = []

        def fake_post(events, snap, **kwargs):
            posted.append(list(events))
            return len(posted) >= 2  # Fail first attempt, succeed on second!

        with mock.patch.object(N, "load_webhook", return_value=("endpoint", "key")), \
             mock.patch.object(N, "post_webhook", side_effect=fake_post), mock.patch.object(N, "RETRY_SEC", 0):
            # 1. Baseline with bootstrap anomaly (extra_events) -> attempts post immediately, fails, persists _pending_extra
            N.after_twobook_tick(
                self._tb_state(),
                instance_id="twobook",
                runtime_dir=self.root,
                extra_events=[{"kind": "account_underfunded", "wallet": 5000.0}],
            )
            self.assertEqual(len(posted), 1)
            self.assertEqual(posted[0][0]["kind"], "account_underfunded")

            # 2. Next tick also opens an E0 position -> retries carried account_underfunded + new position_opened and succeeds!
            st2 = self._tb_state(
                e0_pos={
                    "BTCUSDT": {
                        "symbol": "BTCUSDT",
                        "tranche": "E0",
                        "side": "long",
                        "qty": 0.1,
                        "entry": 60000.0,
                        "sl": 58500.0,
                        "trail_stage": "initial",
                    }
                }
            )
            N.after_twobook_tick(st2, instance_id="twobook", runtime_dir=self.root)
            self.assertEqual(len(posted), 2)
            kinds = [e["kind"] for e in posted[1]]
            self.assertIn("account_underfunded", kinds)
            self.assertIn("position_opened", kinds)

            # 3. Tightening SL emits sl_updated (not position_changed)
            st3 = self._tb_state(
                e0_pos={
                    "BTCUSDT": {
                        "symbol": "BTCUSDT",
                        "tranche": "E0",
                        "side": "long",
                        "qty": 0.1,
                        "entry": 60000.0,
                        "sl": 59200.0,
                        "trail_stage": "chand_m3",
                    }
                }
            )
            N.after_twobook_tick(st3, instance_id="twobook", runtime_dir=self.root)
            self.assertEqual(posted[-1][0]["kind"], "sl_updated")


if __name__ == "__main__":
    unittest.main()

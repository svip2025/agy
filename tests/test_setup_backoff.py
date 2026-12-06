"""Offline setup-mode and host-scoped Binance backoff regressions."""
import json
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot import engine as E
from bot import exchange as EX
from bot import twobook_daemon as TD


DEMO = "https://demo-fapi.binance.com"
TESTNET = "https://testnet.binancefuture.com"
SYMBOL = "BTCUSDT"


def publish_ban(path, deadline, start):
    E.configure_trade_base(DEMO, path)
    start.wait(10)
    E.set_backoff(deadline, str(deadline))


class SetupAndBackoffTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.root = Path(self.tempdir.name)
        for attr in ("RL", "TS", "ENV"):
            patcher = patch.dict(getattr(E, attr))
            patcher.start()
            self.addCleanup(patcher.stop)
        E.ENV.pop("PAPER_BACKOFF_PATH", None)
        patcher = patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("PAPER_BACKOFF_PATH", None)
        patcher = patch.multiple(E, ROOT=str(self.root), BASE=TESTNET, KEY="", SEC="",
                                 BACKOFF_PATH=str(self.root / "backoff.json"))
        patcher.start()
        self.addCleanup(patcher.stop)
        E._reset_for_tests()

    def test_daemon_startup_failure_releases_locks_and_next_attempt_checks_again(self):
        for ex in ("bybit", "binance"):
            with self.subTest(ex=ex):
                adapter = (EX.BybitAdapter("test", "test", backoff_path=str(self.root / "bybit-ban"))
                           if ex == "bybit" else EX.BinanceAdapter("test", "test", trade_base=DEMO))
                d = TD.TwoBookDaemon(adapter, symbols=(SYMBOL,), state_path=str(self.root / f"{ex}.json"),
                                     log_path=str(self.root / f"{ex}.log"))
                responses = [{"retCode": 110024}, {"retCode": 110025}] if ex == "bybit" else [
                    {"ERR": 400, "body": {"code": -4068}}, {"ERR": 400, "body": {"code": -4059}},
                ]
                if ex == "bybit":
                    def request(method, path, params):
                        return responses.pop(0) if path.endswith("switch-mode") else {"retCode": 0}
                    transport = patch.object(adapter, "_request", side_effect=request)
                else:
                    def request(path, *args, **kwargs):
                        return responses.pop(0) if path.endswith("positionSide/dual") else {"code": 200}
                    transport = patch.object(E, "_req", side_effect=request)
                with transport, patch.object(adapter, "fetch_symbol_filters", return_value={}), \
                     patch.object(adapter, "get_wallet_balance", return_value={"coin": "USDT", "wallet": 20000, "equity": 20000}) as wallet, \
                     patch.object(adapter, "get_mark_price") as market:
                    with patch.object(TD.signal, "signal"), \
                         patch.object(TD.time, "sleep", side_effect=AssertionError("unexpected startup retry")), \
                         self.assertRaisesRegex(TD.PositionModeError, "position mode was not confirmed"):
                        d.run_forever()
                    self.assertFalse(d._filters_installed)
                    self.assertFalse(d._lock_fds)
                    market.assert_not_called()
                    wallet.assert_not_called()
                    d.bootstrap()
                    self.assertTrue(d._filters_installed)
                    self.assertEqual(responses, [])
                    wallet.assert_called_once()
                    d.bootstrap()
                    wallet.assert_called_once()

    def test_runtime_mode_failure_leaves_daemon_available_for_next_tick(self):
        adapter = EX.BinanceAdapter("test", "test", trade_base=DEMO)
        d = TD.TwoBookDaemon(adapter, symbols=(SYMBOL,), state_path=str(self.root / "state.json"),
                             log_path=str(self.root / "daemon.log"))
        d._filters_installed = True
        attempts = []

        def tick():
            attempts.append(True)
            if len(attempts) == 1:
                d._ensure_symbol_setup(SYMBOL, 5)
            d._stop = True

        with patch.object(TD.signal, "signal"), patch.object(TD.time, "sleep"), \
             patch.object(d, "tick", side_effect=tick), \
             patch.object(adapter, "ensure_symbol_setup", return_value={"mode_ok": False, "mode_err": -4067}):
            d.run_forever()
        self.assertEqual(len(attempts), 2)
        self.assertIn("PositionModeError", d.last_error)
        self.assertFalse(d._lock_fds)

    def test_missing_or_conflicting_mode_ack_stops_other_setup_writes(self):
        for reply in ({}, {"msg": "unknown"}, {"code": -4067}, {"ERR": 400, "body": {"code": -4067}}):
            with self.subTest(reply=reply), patch.object(E, "_req", return_value=reply) as api:
                self.assertEqual(E.set_isolated_leverage(SYMBOL, 5), {"mode_ok": False, "mode_err": reply})
                self.assertEqual([call.args[0] for call in api.call_args_list], ["/fapi/v1/positionSide/dual"])

    def test_margin_switch_optional_for_binance_and_paper(self):
        adapter = EX.BinanceAdapter("test", "test", trade_base=DEMO)
        with patch.object(E, "_req", return_value={"code": 200}) as api:
            res = adapter.ensure_symbol_setup(SYMBOL, 5, isolate_margin=False)
            self.assertTrue(res["mode_ok"])
            self.assertNotIn("margin_ok", res["res"])
            self.assertEqual([c.args[0] for c in api.call_args_list],
                             ["/fapi/v1/positionSide/dual", "/fapi/v1/leverage"])
        paper = EX.PaperAdapter(adapter, ledger_path=str(self.root / "paper.json"))
        with patch.object(E, "_req") as api:
            self.assertTrue(paper.ensure_symbol_setup(SYMBOL, 5, isolate_margin=False)["mode_ok"])
            api.assert_not_called()

    def test_switch_base_loads_new_deadline_and_removes_old_host_state(self):
        now = time.time()
        demo_path = Path(E.backoff_path_for(DEMO))
        demo_path.write_text(json.dumps({"until": now + 90, "reason": "demo"}))
        E.set_backoff(now + 800, "testnet")
        E.RL.update(weight_1m=1000)
        E.TS.update(synced_at=now)
        demo = EX.BinanceAdapter("test", "test", trade_base=DEMO)
        self.assertEqual(E.BACKOFF_PATH, str(demo_path))
        self.assertEqual(E.RL["until"], now + 90)
        self.assertLess(demo.backoff_remaining(), 91)
        self.assertIsNone(E.RL["weight_1m"])
        self.assertEqual(E.TS["synced_at"], 0)
        E.set_backoff(now + 120, "new demo")
        self.assertEqual(json.loads(demo_path.read_text())["until"], now + 120)
        EX.BinanceAdapter("test", "test", trade_base=TESTNET)
        self.assertEqual(E.RL["reason"], "testnet")
        self.assertEqual(E.RL["until"], now + 800)

    def test_backoff_override_and_active_worker_reads_later_publication(self):
        override = str(self.root / "custom.json")
        with patch.dict(os.environ, {"PAPER_BACKOFF_PATH": override}):
            EX.BinanceAdapter("test", "test", trade_base=DEMO)
            self.assertEqual(E.BACKOFF_PATH, override)
            now = time.time()
            Path(override).write_text(json.dumps({"until": now + 600, "reason": "another worker"}))
            info = E.backoff_info()
            self.assertEqual(info["until"], now + 600)
            self.assertEqual(info["reason"], "another worker")
            self.assertGreater(info["remaining"], 595)
            EX.BinanceAdapter("test", "test", trade_base=TESTNET)
            self.assertEqual(E.RL["until"], now + 600)
        other = str(self.root / "profile.json")
        EX.build_adapter({"EXCHANGE": "binance", "BASE": DEMO, "PAPER_BACKOFF_PATH": other})
        self.assertEqual(E.BACKOFF_PATH, other)
        self.assertEqual(E.backoff_remaining(), 0)

    def test_competing_workers_persist_longest_ban(self):
        path = str(self.root / "shared.json")
        now = time.time()
        deadlines = [now + seconds for seconds in (30, 600, 60, 120)]
        ctx = multiprocessing.get_context()
        start = ctx.Event()
        processes = [ctx.Process(target=publish_ban, args=(path, deadline, start)) for deadline in deadlines]
        for proc in processes:
            proc.start()
        start.set()
        for proc in processes:
            proc.join(10)
            self.assertEqual(proc.exitcode, 0)
        expected = max(deadlines)
        self.assertEqual(json.loads(Path(path).read_text()), {"until": expected, "reason": str(expected)})
        self.assertFalse(list(self.root.glob("*.tmp")))


if __name__ == "__main__":
    unittest.main()

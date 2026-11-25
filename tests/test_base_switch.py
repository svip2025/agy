"""GRO-7c: per-host backoff files and .env-driven weight limits for the demo-fapi switch."""
from __future__ import annotations
import importlib
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
import engine as E
import observe as O


class BackoffPathPerHost(unittest.TestCase):
    def test_testnet_keeps_legacy_name(self):
        self.assertEqual(os.path.basename(E.backoff_path_for("https://testnet.binancefuture.com")), "backoff.json")
        self.assertEqual(os.path.basename(E.backoff_path_for("")), "backoff.json")

    def test_demo_gets_own_file(self):
        p = E.backoff_path_for("https://demo-fapi.binance.com")
        self.assertEqual(os.path.basename(p), "backoff.demo-fapi.binance.com.json")
        self.assertEqual(os.path.dirname(p), E.ROOT)

    def test_host_sanitised(self):
        self.assertEqual(os.path.basename(E.backoff_path_for("https://EVIL/../x")), "backoff.evil.json")

    def test_observe_follows_its_own_base_not_engine(self):
        saved = (O.BACKOFF_PATH, O.WEIGHT_SOFT_1M, list(O.SHARED_READ_PATHS))
        try:
            with mock.patch.object(E, "WEIGHT_SOFT_1M", 4500):
                O.configure_for_base("https://testnet.binancefuture.com")
                self.assertEqual(os.path.basename(O.BACKOFF_PATH), "backoff.json")
                self.assertEqual(O.SHARED_READ_PATHS, [])
                self.assertEqual(O.WEIGHT_SOFT_1M, 1800)
                O.configure_for_base("https://demo-fapi.binance.com")
                self.assertEqual(os.path.basename(O.BACKOFF_PATH), "backoff.observe.demo-fapi.binance.com.json")
                self.assertEqual([os.path.basename(x) for x in O.SHARED_READ_PATHS],
                                 ["backoff.demo-fapi.binance.com.json"])
                self.assertEqual(O.WEIGHT_SOFT_1M, 4500)
        finally:
            O.BACKOFF_PATH, O.WEIGHT_SOFT_1M, O.SHARED_READ_PATHS = saved

    def test_observe_defaults_to_demo_and_ignores_daemon_base_env(self):
        self.assertEqual(O.DEFAULT_BASE, "https://demo-fapi.binance.com")
        with mock.patch.dict(os.environ, {"BASE": "https://testnet.binancefuture.com"}, clear=False):
            os.environ.pop("OBSERVE_BASE", None)
            self.assertEqual(O.parse_args([]).base, "https://demo-fapi.binance.com")
        with mock.patch.dict(os.environ, {"OBSERVE_BASE": "https://x.example"}):
            self.assertEqual(O.parse_args([]).base, "https://x.example")

    def test_observe_honours_daemon_file_but_never_writes_it(self):
        import json as _j, tempfile as _tf, time as _t
        d = _tf.mkdtemp()
        own, dae = os.path.join(d, "own.json"), os.path.join(d, "dae.json")
        with open(dae, "w") as f:
            _j.dump({"until": _t.time() + 120, "reason": "HTTP 418"}, f)
        saved = (O.BACKOFF_PATH, list(O.SHARED_READ_PATHS), dict(O.BACKOFF))
        try:
            O.BACKOFF_PATH, O.SHARED_READ_PATHS = own, [dae]
            O.BACKOFF.update(until=0.0, reason="", logged_until=0.0, ban=False)
            self.assertGreater(O.backoff_remaining(), 100)
            O.set_backoff(_t.time() + 300, "observe 418")
            with open(dae) as f:
                self.assertEqual(_j.load(f)["reason"], "HTTP 418")
            with open(own) as f:
                self.assertIn("observe 418", _j.load(f)["reason"])
        finally:
            O.BACKOFF_PATH, O.SHARED_READ_PATHS = saved[0], saved[1]
            O.BACKOFF.clear(); O.BACKOFF.update(saved[2])


class EngineConfigFromDotenv(unittest.TestCase):
    """Load a fresh engine copy from a temp dir with a fake .env (no real keys)."""

    def _load(self, env_text, environ=None):
        tmp = tempfile.mkdtemp()
        for f in ("engine.py", "rules.py"):
            shutil.copy(os.path.join(ROOT, f), tmp)
        for f in os.listdir(ROOT):
            if f.startswith("RULES_") and f.endswith(".md"):
                shutil.copy(os.path.join(ROOT, f), tmp)
        with open(os.path.join(tmp, ".env"), "w") as f:
            f.write(env_text)
        spec = importlib.util.spec_from_file_location("engine_cfgtest", os.path.join(tmp, "engine.py"))
        mod = importlib.util.module_from_spec(spec)
        clean = {k: v for k, v in os.environ.items() if not k.startswith("PAPER_") and k not in ("BASE",)}
        clean.update(environ or {})
        with mock.patch.dict(os.environ, clean, clear=True):
            spec.loader.exec_module(mod)
        return mod, tmp

    def test_demo_base_and_weights_from_dotenv(self):
        m, tmp = self._load("BASE=https://demo-fapi.binance.com\nBINANCE_API_KEY=k\nBINANCE_API_SECRET=s\n"
                            "PAPER_WEIGHT_LIMIT_1M=6000\nPAPER_WEIGHT_SOFT_1M=4500\n")
        self.assertEqual(m.BASE, "https://demo-fapi.binance.com")
        self.assertEqual(m.WEIGHT_LIMIT_1M, 6000)
        self.assertEqual(m.WEIGHT_SOFT_1M, 4500)
        self.assertEqual(m.BACKOFF_PATH, os.path.join(tmp, "backoff.demo-fapi.binance.com.json"))

    def test_testnet_ban_file_not_loaded_on_demo(self):
        tmp_env = "BASE=https://demo-fapi.binance.com\nBINANCE_API_KEY=k\nBINANCE_API_SECRET=s\n"
        m, tmp = self._load(tmp_env)
        # Simulate the live situation: testnet ban recorded in backoff.json.
        with open(os.path.join(tmp, "backoff.json"), "w") as f:
            json.dump({"until": time.time() + 1800, "reason": "testnet 418"}, f)
        m._reset_for_tests()
        m._load_backoff()
        self.assertEqual(m.backoff_remaining(), 0)

    def test_defaults_without_dotenv_values(self):
        m, tmp = self._load("BINANCE_API_KEY=k\nBINANCE_API_SECRET=s\n")
        self.assertEqual(m.BASE, "https://testnet.binancefuture.com")
        self.assertEqual((m.WEIGHT_LIMIT_1M, m.WEIGHT_SOFT_1M), (2400, 1800))
        self.assertEqual(os.path.basename(m.BACKOFF_PATH), "backoff.json")

    def test_process_env_overrides_dotenv(self):
        m, tmp = self._load("BASE=https://demo-fapi.binance.com\nPAPER_WEIGHT_SOFT_1M=4500\n",
                            {"PAPER_WEIGHT_SOFT_1M": "3000", "PAPER_BACKOFF_PATH": "/tmp/x-backoff.json"})
        self.assertEqual(m.WEIGHT_SOFT_1M, 3000)
        self.assertEqual(m.BACKOFF_PATH, "/tmp/x-backoff.json")


if __name__ == "__main__":
    unittest.main()

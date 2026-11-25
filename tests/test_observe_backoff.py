"""GRO-7: observe.py honours and shares backoff.json with the daemon."""
from __future__ import annotations
import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bot import engine as E
from bot import observe as O

BAN = "Way too many requests; IP(130.176.187.77) banned until {ms}. Please use the websocket for live updates to avoid bans."


def http_err(code, body, headers=None):
    return urllib.error.HTTPError("https://x/fapi", code, "I'm a teapot", headers or {}, io.BytesIO(json.dumps(body).encode()))


class ObserveBackoff(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "backoff.json")
        self.p = [mock.patch.object(E, "BACKOFF_PATH", self.path), mock.patch.object(O, "BACKOFF_PATH", self.path),
                  mock.patch.object(O, "configure_for_base", lambda base: None),
                  mock.patch.object(O, "LOG", os.path.join(self.tmp, "observe.log")),
                  mock.patch.object(O, "HEARTBEAT", os.path.join(self.tmp, "hb")),
                  mock.patch.object(O, "HEARTBEAT_LOCAL", os.path.join(self.tmp, "hbl"))]
        for p in self.p:
            p.start()
        O.BACKOFF.update(until=0.0, reason="", logged_until=0.0, ban=False)
        self.logs = []
        self.lp = mock.patch.object(O, "log", side_effect=self.logs.append)
        self.lp.start()

    def tearDown(self):
        self.lp.stop()
        for p in self.p:
            p.stop()
        O.BACKOFF.update(until=0.0, reason="", logged_until=0.0, ban=False)

    def _write(self, until, reason="daemon"):
        with open(self.path, "w") as f:
            json.dump({"until": until, "reason": reason}, f)

    def _read(self):
        with open(self.path) as f:
            return json.load(f)

    def test_daemon_backoff_file_blocks_requests(self):
        self._write(time.time() + 300)
        with mock.patch.object(O, "_urlopen_deadline") as net:
            r = O.public_get("https://x", "/fapi/v1/klines", {"symbol": "BTCUSDC"})
        net.assert_not_called()
        self.assertFalse(r["ok"])
        self.assertTrue(r.get("skipped"))
        self.assertEqual(r["kind"], "error")

    def test_expired_file_allows_requests(self):
        self._write(time.time() - 5)
        with mock.patch.object(O, "_urlopen_deadline", return_value=('{"price": "1"}', {})) as net:
            r = O.public_get("https://x", "/fapi/v1/ticker/price", {"symbol": "BTCUSDC"})
        self.assertEqual(net.call_count, 1)
        self.assertTrue(r["ok"])
        self.assertEqual(r["data"], {"price": "1"})

    def test_own_418_sets_and_persists_backoff_same_as_engine(self):
        until_ms = int((time.time() + 900) * 1000)
        body = {"code": -1003, "msg": BAN.format(ms=until_ms)}
        hdr = {"Retry-After": "880"}
        with mock.patch.object(O, "_urlopen_deadline", side_effect=http_err(418, body, hdr)) as net:
            r1 = O.public_get("https://x", "/fapi/v1/klines", {})
            r2 = O.public_get("https://x", "/fapi/v1/klines", {})
        self.assertEqual(net.call_count, 1)
        # error text unchanged from the old format
        self.assertEqual(r1["error"], "error:HTTPError: HTTP Error 418: I'm a teapot")
        self.assertTrue(r2.get("skipped"))
        expect = E._ban_until_from(418, body, hdr)
        self.assertAlmostEqual(O.BACKOFF["until"], expect, delta=2)
        self.assertAlmostEqual(self._read()["until"], expect, delta=2)
        self.assertTrue(self._read()["reason"].startswith("observe:"))

    def test_429_retry_after(self):
        with mock.patch.object(O, "_urlopen_deadline", side_effect=http_err(429, {"code": -1003, "msg": "Too many"}, {"Retry-After": "40"})):
            O.public_get("https://x", "/fapi/v1/klines", {})
        self.assertTrue(35 <= O.backoff_remaining() <= 50)

    def test_never_shortens_later_daemon_backoff(self):
        later = time.time() + 3600
        self._write(later, "daemon ban")
        O.set_backoff(time.time() + 60, "own shorter")
        self.assertAlmostEqual(self._read()["until"], later, places=3)
        self.assertEqual(self._read()["reason"], "daemon ban")
        self.assertGreater(O.backoff_remaining(), 3500)

    def test_extends_earlier_daemon_backoff(self):
        self._write(time.time() + 30)
        later = time.time() + 600
        O.set_backoff(later, "own longer")
        self.assertAlmostEqual(self._read()["until"], later, places=3)
        leftovers = [f for f in os.listdir(self.tmp) if f.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_engine_can_read_file_written_by_observe(self):
        O.set_backoff(time.time() + 500, "x")
        saved = dict(E.RL)
        try:
            E._reset_for_tests()
            E._load_backoff()
            self.assertGreater(E.backoff_remaining(), 450)
        finally:
            E.RL.clear(); E.RL.update(saved)

    def test_corrupt_file_ignored(self):
        with open(self.path, "w") as f:
            f.write("{not json")
        self.assertEqual(O.backoff_remaining(), 0)

    def test_weight_throttle_in_memory_only_and_not_logged(self):
        with mock.patch.object(O, "_urlopen_deadline", return_value=("[]", {"x-mbx-used-weight-1m": "3000"})):
            O.public_get("https://x", "/fapi/v1/klines", {})
        self.assertGreater(O.backoff_remaining(), 0)
        self.assertFalse(os.path.exists(self.path))
        O.log_backoff_once()
        self.assertEqual(self.logs, [])

    def test_main_skips_cycles_during_ban_logs_once(self):
        self._write(time.time() + 300, "daemon ban")
        sleeps = []

        def fake_sleep(s):
            sleeps.append(s)
            if len(sleeps) >= 3:
                raise KeyboardInterrupt
        with mock.patch.object(O, "_urlopen_deadline") as net, mock.patch.object(O.time, "sleep", side_effect=fake_sleep):
            O.main(["--cycles", "1", "--base", "https://x"])
        net.assert_not_called()
        backoff_lines = [m for m in self.logs if "rate-limit backoff:" in m]
        self.assertEqual(len(backoff_lines), 1)
        self.assertFalse(any(m.startswith("cycle=") for m in self.logs))
        self.assertTrue(any(m.startswith("SUMMARY cycles=0") for m in self.logs))

    def test_normal_cycle_output_format_unchanged(self):
        def fake(req, *a, **k):
            url = req.full_url
            if "klines" in url:
                return ("[[1,2,3,4,5,6,7]]", {"x-mbx-used-weight-1m": "10"})
            if "premiumIndex" in url:
                return ('{"markPrice": "1"}', {})
            return ('{"price": "1"}', {})
        with mock.patch.object(O, "_urlopen_deadline", side_effect=fake):
            O.main(["--cycles", "1", "--base", "https://x", "--interval", "0"])
        line = [m for m in self.logs if m.startswith("cycle=")][0]
        self.assertRegex(line, r"^cycle=1 status=ok elapsed=\d+ms BTCUSDC/ticker=ok:\d+ms BTCUSDC/mark=ok:\d+ms "
                               r"BTCUSDC/klines_1h=ok:\d+ms ETHUSDC/ticker=ok:\d+ms ETHUSDC/mark=ok:\d+ms ETHUSDC/klines_1h=ok:\d+ms$")
        self.assertTrue(self.logs[0].startswith("START observe pid="))
        self.assertTrue(self.logs[-1].startswith("SUMMARY cycles=1 ok=1 timeout=0 error=0"))

    def test_mid_cycle_ban_marks_rest_skipped(self):
        until_ms = int((time.time() + 300) * 1000)
        calls = []

        def fake(req, *a, **k):
            calls.append(req.full_url)
            if len(calls) == 2:
                raise http_err(418, {"code": -1003, "msg": BAN.format(ms=until_ms)})
            return ('{"price": "1"}', {})
        with mock.patch.object(O, "_urlopen_deadline", side_effect=fake):
            O.main(["--cycles", "1", "--base", "https://x", "--interval", "0"])
        self.assertEqual(len(calls), 2)
        line = [m for m in self.logs if m.startswith("cycle=")][0]
        self.assertIn("status=error", line)
        self.assertIn("BTCUSDC/mark=error:", line)
        self.assertIn("Backoff: skipped", line)
        self.assertEqual(len([m for m in self.logs if "rate-limit backoff:" in m]), 1)

    def test_timeout_classification_unchanged(self):
        with mock.patch.object(O, "_urlopen_deadline", side_effect=TimeoutError("urlopen exceeded 10s deadline")):
            r = O.public_get("https://x", "/fapi/v1/klines", {})
        self.assertEqual(r["kind"], "timeout")
        self.assertEqual(O.backoff_remaining(), 0)


if __name__ == "__main__":
    unittest.main()

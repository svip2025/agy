"""-1021 hardening: server-time offset for signed requests, recvWindow, resync."""
from __future__ import annotations
import json
import os
import sys
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bot import engine as E


def _q(url):
    return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))


class TimeSync(unittest.TestCase):
    def setUp(self):
        E._reset_for_tests()
        self.saved_ts = dict(E.TS)
        E.TS.update(offset_ms=0.0, synced_at=0.0, rtt_ms=None, syncs=0, fails=0, resyncs_1021=0)
        self.p = [mock.patch.object(E, "KEY", "k"), mock.patch.object(E, "SEC", "s"),
                  mock.patch.object(E, "_save_backoff", lambda: None)]
        for p in self.p:
            p.start()
        self.urls = []

    def tearDown(self):
        for p in self.p:
            p.stop()
        E.TS.clear(); E.TS.update(self.saved_ts)
        E._reset_for_tests()

    def _net(self, server_ms, responses=None, clock=None):
        responses = list(responses or [])

        def fake(req, *a, **k):
            url = req.full_url
            self.urls.append((req.get_method(), url))
            if "/fapi/v1/time" in url:
                return json.dumps({"serverTime": server_ms}), {}
            if responses:
                r = responses.pop(0)
                if isinstance(r, Exception):
                    raise r
                return json.dumps(r), {}
            return json.dumps([]), {}
        return fake

    def test_recv_window_default_10000(self):
        self.assertEqual(E.RECV_WINDOW_MS, 10000)

    def test_signed_timestamp_applies_server_offset(self):
        with mock.patch.object(E, "_now_ms", return_value=1_000_000.0), \
             mock.patch.object(E, "_urlopen_deadline", side_effect=self._net(1_000_250)):
            E._req("/fapi/v2/positionRisk")
        signed = [u for m, u in self.urls if "positionRisk" in u][0]
        q = _q(signed)
        self.assertEqual(int(q["timestamp"]), 1_000_250)
        self.assertEqual(int(q["recvWindow"]), 10000)
        self.assertIn("signature=", signed)
        self.assertEqual(E.TS["offset_ms"], 250.0)

    def test_offset_cached_until_interval(self):
        with mock.patch.object(E, "_now_ms", return_value=1_000_000.0), \
             mock.patch.object(E, "_urlopen_deadline", side_effect=self._net(1_000_100)):
            E._req("/fapi/v2/positionRisk")
            E._req("/fapi/v2/positionRisk")
        self.assertEqual(sum(1 for _, u in self.urls if "/fapi/v1/time" in u), 1)
        with mock.patch.object(E.time, "time", return_value=E.TS["synced_at"] + E.TIME_SYNC_SEC + 1), \
             mock.patch.object(E, "_now_ms", return_value=1_000_000.0), \
             mock.patch.object(E, "_urlopen_deadline", side_effect=self._net(1_000_100)):
            E._req("/fapi/v2/positionRisk")
        self.assertEqual(sum(1 for _, u in self.urls if "/fapi/v1/time" in u), 2)

    def test_sync_failure_keeps_previous_offset(self):
        E.TS.update(offset_ms=80.0, synced_at=0.0)
        with mock.patch.object(E, "_urlopen_deadline", side_effect=TimeoutError("x")):
            off = E.sync_server_time(force=True)
        self.assertEqual(off, 80.0)
        self.assertEqual(E.TS["fails"], 1)

    def test_slow_sync_sample_rejected(self):
        E.TS.update(offset_ms=70.0)
        seq = iter([0.0, 5000.0])
        with mock.patch.object(E, "_now_ms", side_effect=lambda: next(seq)), \
             mock.patch.object(E, "_urlopen_deadline", side_effect=self._net(99_999)):
            E.sync_server_time(force=True)
        self.assertEqual(E.TS["offset_ms"], 70.0)

    def test_1021_forces_resync_and_retries_get_once(self):
        err = {"code": -1021, "msg": "Timestamp for this request is outside of the recvWindow."}
        import io, urllib.error
        http = urllib.error.HTTPError("u", 400, "bad", {}, io.BytesIO(json.dumps(err).encode()))
        with mock.patch.object(E, "_now_ms", return_value=1_000_000.0), \
             mock.patch.object(E, "_urlopen_deadline", side_effect=self._net(1_000_050, [http, [{"symbol": "BTCUSDC"}]])):
            r = E._req("/fapi/v1/openAlgoOrders", {"symbol": "BTCUSDC"})
        self.assertEqual(r, [{"symbol": "BTCUSDC"}])
        self.assertEqual(E.TS["resyncs_1021"], 1)
        self.assertEqual(sum(1 for _, u in self.urls if "/fapi/v1/time" in u), 2)
        self.assertEqual(sum(1 for _, u in self.urls if "openAlgoOrders" in u), 2)

    def test_1021_never_resends_a_write(self):
        err = {"code": -1021, "msg": "Timestamp for this request is outside of the recvWindow."}
        import io, urllib.error
        http = urllib.error.HTTPError("u", 400, "bad", {}, io.BytesIO(json.dumps(err).encode()))
        with mock.patch.object(E, "_now_ms", return_value=1_000_000.0), \
             mock.patch.object(E, "_urlopen_deadline", side_effect=self._net(1_000_050, [http, {"algoId": 1}])):
            r = E._req("/fapi/v1/algoOrder", {"symbol": "BTCUSDC"}, method="POST")
        self.assertEqual(r.get("ERR"), 400)
        self.assertEqual(sum(1 for m, u in self.urls if "algoOrder" in u and m == "POST"), 1)

    def test_unsigned_requests_never_sync(self):
        with mock.patch.object(E, "_urlopen_deadline", side_effect=self._net(1)):
            E._req("/fapi/v1/premiumIndex", {"symbol": "BTCUSDC"}, signed=False)
        self.assertFalse(any("/fapi/v1/time" in u for _, u in self.urls))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Unit tests for the read-only web dashboard (no network, no runtime/ writes)."""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from web import data as D
from web.server import create_server


class WebDashboardTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = self.tmp.name
        self.runtime = os.path.join(self.base, "runtime")
        self.config = os.path.join(self.base, "config")
        self.data = os.path.join(self.base, "backtest_data")
        self.docs = os.path.join(self.base, "docs")
        os.makedirs(self.runtime, exist_ok=True)
        os.makedirs(self.config, exist_ok=True)
        os.makedirs(os.path.join(self.data, "runs", "e0_b4_demo", "e0"), exist_ok=True)
        os.makedirs(os.path.join(self.data, "runs", "e0_b4_demo", "b4"), exist_ok=True)
        os.makedirs(os.path.join(self.data, "klines"), exist_ok=True)
        os.makedirs(os.path.join(self.docs, "rules"), exist_ok=True)

        # Fake secrets in config/ — must NEVER appear in any API response
        with open(os.path.join(self.config, ".env"), "w", encoding="utf-8") as f:
            f.write(
                "EXCHANGE=bybit\n"
                "TWOBOOK_SYMBOLS=BTCUSDT,ETHUSDT\n"
                "BYBIT_DEMO_API_KEY=SUPER_SECRET_KEY_12345\n"
                "BYBIT_DEMO_API_SECRET=SUPER_SECRET_TOKEN_99999\n"
            )
        with open(os.path.join(self.config, "webhook.json"), "w", encoding="utf-8") as f:
            json.dump({"url": "https://secret.example.invalid/hook/xyz", "key": "HOOK_SECRET_ABC"}, f)

        # Corrupted primary twobook_state.json with valid .bak recovery
        with open(os.path.join(self.runtime, "twobook_state.json"), "w", encoding="utf-8") as f:
            f.write("{truncated")
        bak_state = {
            "version": "E0+B4",
            "exchange": "bybit",
            "symbols": ["BTCUSDT"],
            "sizing_preset": "aggressive",
            "updated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "e0": {
                "book": "E0",
                "starting_equity": 10000.0,
                "wallet": 10420.5,
                "realized_pnl": 420.5,
                "fees_paid": 12.3,
                "trade_count": 4,
                "wins": 2,
                "positions": {
                    "BTCUSDT": {
                        "side": "long",
                        "entry": 90000.0,
                        "qty": 0.1,
                        "sl": 88000.0,
                        "initial_sl": 85500.0,
                        "trail_stage": "4H_CH",
                        "leverage": 10,
                    }
                },
                "pending": {},
                "cooldowns": {},
                "sizing": {
                    "vault_reserved": 100.0,
                    "peak_equity": 10800.0,
                    "last_slot_usdc": 2000.0,
                    "last_drawdown_pct": 0.035,
                    "last_brake_mult": 1.0,
                },
            },
            "b4": {
                "book": "B4",
                "starting_equity": 10000.0,
                "wallet": 9800.0,
                "realized_pnl": -200.0,
                "fees_paid": 8.0,
                "trade_count": 2,
                "wins": 0,
                "positions": {},
                "pending": {},
                "cooldowns": {"BTCUSDT:short": int((time.time() + 3600) * 1000)},
                "sizing": {
                    "vault_reserved": 0.0,
                    "peak_equity": 10000.0,
                    "last_slot_usdc": 1000.0,
                    "last_drawdown_pct": 0.16,
                    "last_brake_mult": 0.5,
                },
            },
        }
        with open(os.path.join(self.runtime, "twobook_state.json.bak"), "w", encoding="utf-8") as f:
            json.dump(bak_state, f)

        # Fresh heartbeat
        with open(os.path.join(self.runtime, "twobook_heartbeat.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "time": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                    "uptime_sec": 1234.5,
                    "ticks": 82,
                    "exchange": "bybit",
                    "dry_run": True,
                    "symbols": ["BTCUSDT"],
                    "sizing_preset": "aggressive",
                    "marks": {"BTCUSDT": 92000.0},
                    "last_error": "",
                },
                f,
            )

        # Log file
        self.log_path = os.path.join(self.runtime, "twobook_daemon.log")
        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write(
                "2026-12-05T10:00:00+08:00 | START TwoBookDaemon\n"
                "2026-12-05T10:05:00+08:00 | E0 ENTERED BTCUSDT long px=90000\n"
                "2026-12-05T10:06:00+08:00 | BACKOFF active 30s\n"
                "2026-12-05T10:07:00+08:00 | TICK ERROR: TimeoutError\n"
            )

        # Backtest run fixture
        run_dir = os.path.join(self.data, "runs", "e0_b4_demo")
        summary = {
            "rules": "E0+B4",
            "config": {"symbols": ["BTCUSDT"], "path": "adverse-first", "use_funding": True, "slippage": 0.0002},
            "e0": {"starting_equity": 10000.0, "ending_equity": 11000.0, "net_pnl": 1000.0, "fees": 20.0, "funding": 5.0, "stats": {"trades": 3, "wins": 2, "losses": 1, "win_rate": 0.6667, "profit_factor": 2.5, "max_drawdown": 300.0, "max_drawdown_pct": 0.03}},
            "b4": {"starting_equity": 10000.0, "ending_equity": 12000.0, "net_pnl": 2000.0, "fees": 30.0, "funding": -10.0, "stats": {"trades": 4, "wins": 2, "losses": 2, "win_rate": 0.5, "profit_factor": 3.0, "max_drawdown": 400.0, "max_drawdown_pct": 0.04}},
            "combined": {"starting_equity": 20000.0, "ending_equity": 23000.0, "net_pnl": 3000.0, "fees": 50.0, "funding": -5.0, "stats": {"trades": 7, "wins": 4, "losses": 3, "win_rate": 0.5714, "profit_factor": 2.8, "max_drawdown": 500.0, "max_drawdown_pct": 0.025}},
        }
        with open(os.path.join(run_dir, "summary.json"), "w", encoding="utf-8") as f:
            json.dump(summary, f)
        eq_pts = [
            {"time": f"2026-01-01T{i:02d}:00:00+08:00", "ms": 1767200000000 + i * 3600000, "wallet": 20000 + i * 50, "equity": 20000 + i * 60}
            for i in range(24)
        ]
        for sub in (run_dir, os.path.join(run_dir, "e0"), os.path.join(run_dir, "b4")):
            with open(os.path.join(sub, "equity.json"), "w", encoding="utf-8") as f:
                json.dump(eq_pts, f)
            with open(os.path.join(sub, "trades.json"), "w", encoding="utf-8") as f:
                json.dump([{"book": "E0", "symbol": "BTCUSDT", "side": "long", "entry_ms": 1767203600000, "exit_ms": 1767210800000, "entry_px": 90000, "exit_px": 91000, "net_pnl": 100.0}], f)

        # Cached klines stored as BTCUSDC_1h.json to verify USDT->USDC fallback too
        kl = [
            [1767200000000 + i * 3600000, str(90000 + i * 10), str(90100 + i * 10), str(89900 + i * 10), str(90050 + i * 10), "12.5"]
            for i in range(20)
        ]
        with open(os.path.join(self.data, "klines", "BTCUSDC_1h.json"), "w", encoding="utf-8") as f:
            json.dump(kl, f)

        self.server = create_server(
            "127.0.0.1",
            0,
            runtime_dir=self.runtime,
            config_dir=self.config,
            data_dir=self.data,
            docs_dir=self.docs,
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def _get(self, path: str) -> tuple[int, dict]:
        url = f"http://127.0.0.1:{self.port}{path}"
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_strict_read_only_rejects_mutations(self) -> None:
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/status", method=method)
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 405)

    def test_status_and_no_secret_leakage(self) -> None:
        code, body = self._get("/api/status")
        self.assertEqual(code, 200)
        self.assertEqual(body["mode"], "read-only")
        self.assertEqual(body["overall"], "online")
        self.assertEqual(body["processes"]["twobook"]["status"], "online")
        self.assertTrue(body["notify"]["webhook_configured"])
        raw = json.dumps(body)
        for secret in ("SUPER_SECRET_KEY_12345", "SUPER_SECRET_TOKEN_99999", "HOOK_SECRET_ABC", "secret.example.invalid"):
            self.assertNotIn(secret, raw)

    def test_live_bak_recovery_and_unrealized_calc(self) -> None:
        code, body = self._get("/api/live")
        self.assertEqual(code, 200)
        tb = body["twobook"]
        self.assertTrue(tb["available"])
        self.assertTrue(tb["meta"]["recovered_from_bak"])
        # Entry 90000, mark 92000, qty 0.1 -> +200 unrealized
        self.assertAlmostEqual(tb["e0"]["unrealized_pnl"], 200.0, places=2)
        self.assertEqual(tb["e0"]["positions"][0]["symbol"], "BTCUSDT")
        self.assertEqual(tb["b4"]["brake_mult"], 0.5)

    def test_log_tail_filters_and_path_traversal_blocked(self) -> None:
        code, body = self._get("/api/logs/tail?file=twobook_daemon.log&level=error")
        self.assertEqual(code, 200)
        self.assertEqual(len(body["entries"]), 1)
        self.assertIn("TimeoutError", body["entries"][0]["text"])

        code2, body2 = self._get("/api/logs/tail?file=../config/.env")
        self.assertEqual(code2, 404)
        self.assertIn("error", body2)

    def test_sse_log_stream_receives_appended_line(self) -> None:
        url = f"http://127.0.0.1:{self.port}/api/logs/stream?file=twobook_daemon.log"
        received: list[str] = []

        def writer() -> None:
            time.sleep(0.35)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write("2026-12-05T10:08:00+08:00 | E0 CLOSED BTCUSDT net=+150.0\n")
                f.flush()

        t = threading.Thread(target=writer, daemon=True)
        t.start()
        with urllib.request.urlopen(url, timeout=5) as resp:
            for _ in range(12):
                line = resp.readline().decode("utf-8", errors="replace").strip()
                if line:
                    received.append(line)
                if any("CLOSED BTCUSDT" in x for x in received):
                    break
        t.join(timeout=2)
        self.assertTrue(any("event: connected" in x for x in received))
        self.assertTrue(any("CLOSED BTCUSDT" in x for x in received))

    def test_backtests_klines_and_downsampling(self) -> None:
        code, runs = self._get("/api/backtests")
        self.assertEqual(code, 200)
        self.assertEqual(runs["count"], 1)
        self.assertEqual(runs["runs"][0]["id"], "e0_b4_demo")

        code_d, det = self._get("/api/backtests/e0_b4_demo?book=e0")
        self.assertEqual(code_d, 200)
        self.assertEqual(det["book"], "e0")
        self.assertEqual(len(det["equity"]), 24)

        # Kline lookup with USDT->USDC fallback
        code_k, kl = self._get("/api/klines?symbol=BTCUSDT&interval=1h&start_ms=1767203600000&end_ms=1767210800000")
        self.assertEqual(code_k, 200)
        self.assertEqual(kl["source"], "BTCUSDC_1h.json")
        self.assertGreater(kl["count"], 0)

        # Downsampling preserves endpoints and extrema
        pts = [{"time": str(i), "ms": i * 1000, "wallet": 100.0, "equity": 100.0 + (50.0 if i == 500 else (-30.0 if i == 750 else 0.0))} for i in range(1000)]
        ds = D.downsample_equity(pts, max_points=60)
        self.assertLessEqual(len(ds), 62)
        self.assertEqual(ds[0]["ms"], 0)
        self.assertEqual(ds[-1]["ms"], 999000)
        vals = [p["equity"] for p in ds]
        self.assertIn(150.0, vals)
        self.assertIn(70.0, vals)

    def test_multi_instance_discovery_scheme7_and_paper5(self) -> None:
        # Add a second tagged instance (twobook_paper5) simulating Scheme 5 paper shadow
        p5_state = {
            "version": "E0+B4",
            "exchange": "paper:bybit",
            "symbols": ["BTCUSDT", "ETHUSDT"],
            "sizing_preset": "balanced",
            "updated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "e0": {
                "book": "E0",
                "starting_equity": 10000.0,
                "wallet": 10120.0,
                "realized_pnl": 120.0,
                "fees_paid": 4.0,
                "trade_count": 1,
                "wins": 1,
                "positions": {},
                "pending": {
                    "BTCUSDT": {
                        "long": {
                            "trigger": 93000.0,
                            "sl": 91000.0,
                            "qty": 0.17,
                            "created_ms": 1767200000000,
                            "order_id": "PAPER-1",
                        }
                    }
                },
                "cooldowns": {},
                "sizing": {"vault_reserved": 0.0, "peak_equity": 10120.0, "last_slot_usdc": 1619.2, "last_drawdown_pct": 0.0, "last_brake_mult": 1.0},
            },
            "b4": {
                "book": "B4",
                "starting_equity": 10000.0,
                "wallet": 10000.0,
                "realized_pnl": 0.0,
                "fees_paid": 0.0,
                "trade_count": 0,
                "wins": 0,
                "positions": {},
                "pending": {},
                "cooldowns": {},
                "sizing": {"vault_reserved": 0.0, "peak_equity": 10000.0, "last_slot_usdc": 1600.0, "last_drawdown_pct": 0.0, "last_brake_mult": 1.0},
            },
        }
        with open(os.path.join(self.runtime, "twobook_paper5_state.json"), "w", encoding="utf-8") as f:
            json.dump(p5_state, f)
        with open(os.path.join(self.runtime, "twobook_paper5_heartbeat.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "time": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                    "uptime_sec": 300.0,
                    "ticks": 20,
                    "exchange": "paper:bybit",
                    "dry_run": False,
                    "symbols": ["BTCUSDT", "ETHUSDT"],
                    "sizing_preset": "balanced",
                    "marks": {"BTCUSDT": 92000.0, "ETHUSDT": 1500.0},
                    "last_error": "",
                },
                f,
            )

        code_s, st = self._get("/api/status")
        self.assertEqual(code_s, 200)
        inst_ids = [x["id"] for x in st["processes"]["twobook_instances"]]
        self.assertEqual(inst_ids, ["twobook", "twobook_paper5"])

        code_l, lv = self._get("/api/live")
        self.assertEqual(code_l, 200)
        by_id = {x["id"]: x for x in lv["twobook_instances"]}
        self.assertIn("twobook", by_id)
        self.assertIn("twobook_paper5", by_id)
        self.assertEqual(by_id["twobook_paper5"]["sizing_preset"], "balanced")
        self.assertEqual(by_id["twobook_paper5"]["exchange"], "paper:bybit")
        self.assertEqual(by_id["twobook_paper5"]["e0"]["pending"][0]["created_ms"], 1767200000000)

    def test_live_equity_series_and_backtests_feature_flag(self) -> None:
        # Write real equity.jsonl history for primary instance
        now_ms = int(time.time() * 1000)
        eq_path = os.path.join(self.runtime, "twobook_equity.jsonl")
        with open(eq_path, "w", encoding="utf-8") as f:
            for idx, delta in enumerate((0.0, 250.0, -100.0, 420.5)):
                row = {
                    "ms": now_ms - (4 - idx) * 600_000,
                    "t": dt.datetime.fromtimestamp((now_ms - (4 - idx) * 600_000) / 1000).astimezone().isoformat(timespec="seconds"),
                    "e0_wal": 10000.0 + delta,
                    "e0_eq": 10000.0 + delta,
                    "e0_vault": 0.0,
                    "b4_wal": 10000.0,
                    "b4_eq": 10000.0,
                    "b4_vault": 0.0,
                    "wallet": 20000.0 + delta,
                    "equity": 20000.0 + delta,
                    "vault": 0.0,
                    "total_eq": 20000.0 + delta,
                    "open_pos": 1 if idx == 3 else 0,
                }
                f.write(json.dumps(row) + "\n")

        code, eq = self._get("/api/live/equity?instance=twobook&range=24h")
        self.assertEqual(code, 200)
        self.assertEqual(len(eq["instances"]), 1)
        inst = eq["instances"][0]
        self.assertEqual(inst["source"], "equity_jsonl")
        self.assertGreaterEqual(len(inst["points"]), 4)
        self.assertTrue(any(p["dd_pct"] < 0 for p in inst["points"]))

        # Manifest served cleanly for PWA
        code_m, manifest = self._get("/manifest.json")
        self.assertEqual(code_m, 200)
        self.assertEqual(manifest["display"], "standalone")

        # Backtests feature flag: auto-shown when runs exist, auto-hidden when empty, force-hidden via override
        st_with = D.get_system_status(runtime_dir=self.runtime, config_dir=self.config, data_dir=self.data)
        self.assertTrue(st_with["features"]["backtests"])

        st_forced_hide = D.get_system_status(
            runtime_dir=self.runtime, config_dir=self.config, data_dir=self.data, hide_backtests=True
        )
        self.assertFalse(st_forced_hide["features"]["backtests"])

        empty_data = os.path.join(self.base, "empty_backtest_data")
        os.makedirs(empty_data, exist_ok=True)
        st_empty = D.get_system_status(runtime_dir=self.runtime, config_dir=self.config, data_dir=empty_data)
        self.assertFalse(st_empty["features"]["backtests"])

    def test_local_only_and_disabled_delivery_are_excluded_from_pending_alerts(self) -> None:
        with open(os.path.join(self.runtime, "notify_alerts.jsonl"), "w", encoding="utf-8") as f:
            for record in (
                {"instance": "twobook", "status": "pending", "webhook_ok": False},
                {"instance": "twobook", "status": "local_only", "webhook_ok": None},
                {"instance": "paper", "status": "pending", "webhook_ok": False},
                {"instance": "paper", "status": "pending", "webhook_ok": False},
            ):
                f.write(json.dumps(record) + "\n")
        configured = D._read_notify_status(self.runtime, self.config)
        self.assertEqual(configured["recent_alerts_count"], 4)
        self.assertEqual(configured["pending_alerts_count"], 1)
        os.remove(os.path.join(self.config, "webhook.json"))
        disabled = D._read_notify_status(self.runtime, self.config)
        self.assertEqual(disabled["recent_alerts_count"], 4)
        self.assertEqual(disabled["pending_alerts_count"], 0)

    def test_csp_auth_token_notify_pending_and_large_jsonl_tail(self) -> None:
        # 1. Verify CSP header on main responses
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/health", timeout=5) as resp:
            csp = resp.headers.get("Content-Security-Policy") or ""
            self.assertIn("default-src 'self'", csp)
            self.assertIn("frame-ancestors 'none'", csp)

        # 2. Verify notify pending count honors webhook_ok=True and status="sent"
        alerts_path = os.path.join(self.runtime, "notify_alerts.jsonl")
        with open(alerts_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"time_beijing": "2026-12-06 10:00:00", "webhook_ok": True, "events": []}) + "\n")
            f.write(json.dumps({"time_beijing": "2026-12-06 10:05:00", "webhook_ok": False, "status": "pending", "events": []}) + "\n")
        st = D.get_system_status(runtime_dir=self.runtime, config_dir=self.config, data_dir=self.data)
        self.assertEqual(st["notify"]["recent_alerts_count"], 2)
        self.assertEqual(st["notify"]["pending_alerts_count"], 1)

        # 3. Verify _read_jsonl_tail seeks cleanly on multi-hundred-KB files
        big_jsonl = os.path.join(self.runtime, "big_trades.jsonl")
        with open(big_jsonl, "w", encoding="utf-8") as f:
            for idx in range(3000):
                f.write(json.dumps({"seq": idx, "pad": "x" * 120}) + "\n")
        tail5 = D._read_jsonl_tail(big_jsonl, limit=5)
        self.assertEqual([r["seq"] for r in tail5], [2995, 2996, 2997, 2998, 2999])

        # 4. Verify optional WEB_AUTH_TOKEN blocks unauthenticated requests and accepts Bearer & Basic
        import base64

        auth_srv = create_server(
            "127.0.0.1",
            0,
            runtime_dir=self.runtime,
            config_dir=self.config,
            data_dir=self.data,
            docs_dir=self.docs,
            auth_token="DEMO_GUARD_TOKEN_42",
        )
        auth_port = auth_srv.server_address[1]
        t = threading.Thread(target=auth_srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        t.start()
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{auth_port}/api/status", timeout=5)
            self.assertEqual(ctx.exception.code, 401)
            self.assertIn("Basic", ctx.exception.headers.get("WWW-Authenticate") or "")

            req_bearer = urllib.request.Request(
                f"http://127.0.0.1:{auth_port}/api/health",
                headers={"Authorization": "Bearer DEMO_GUARD_TOKEN_42"},
            )
            with urllib.request.urlopen(req_bearer, timeout=5) as r_ok:
                self.assertEqual(r_ok.status, 200)

            b64 = base64.b64encode(b"agy:DEMO_GUARD_TOKEN_42").decode("ascii")
            req_basic = urllib.request.Request(
                f"http://127.0.0.1:{auth_port}/api/health",
                headers={"Authorization": f"Basic {b64}"},
            )
            with urllib.request.urlopen(req_basic, timeout=5) as r_basic:
                self.assertEqual(r_basic.status, 200)
        finally:
            auth_srv.shutdown()
            auth_srv.server_close()
            t.join(timeout=2)


if __name__ == "__main__":
    unittest.main()

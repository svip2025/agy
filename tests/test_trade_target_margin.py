"""Offline coverage for trading endpoint selection and Bybit margin setup."""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot import exchange as EX
from bot import twobook_daemon as TD


class TradeTargetTests(unittest.TestCase):
    def test_status_resolves_the_same_instance_as_startup_without_building_an_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp, "config", ".env")
            config.parent.mkdir()
            config.write_text("TWOBOOK_DRY_RUN=1\n")
            for prefix in ("twobook", "twobook_dryrun", "twobook_custom"):
                Path(tmp, f"{prefix}_heartbeat.json").write_text(json.dumps({"instance": prefix}))
            cases = [
                ([], {}, "twobook_dryrun"),
                ([], {"TWOBOOK_DRY_RUN": "0"}, "twobook"),
                (["--dry-run"], {"TWOBOOK_DRY_RUN": "0"}, "twobook_dryrun"),
                (["--tag", "custom"], {}, "twobook_custom"),
            ]
            for args, env, expected in cases:
                with self.subTest(args=args, env=env), patch.dict(os.environ, env, clear=True), \
                     patch.object(TD, "RUNTIME_DIR", tmp), patch.object(EX, "resolve_config_file", return_value=str(config)), \
                     patch.object(EX, "build_adapter") as build, patch("sys.stdout", new_callable=io.StringIO) as out:
                    self.assertEqual(TD.main(["--status", *args]), 0)
                    self.assertEqual(json.loads(out.getvalue())["instance"], expected)
                    build.assert_not_called()

    def test_live_confirmation_uses_hostname(self):
        for base in ("https://api.bybit.com/demo", "https://FAPI.BINANCE.COM.:443?mode=testnet",
                     "https://api.bytick.com", "https://remote-trading-proxy.example"):
            with self.subTest(base=base):
                self.assertTrue(EX.is_mainnet_trade_url(base))
        for base in ("https://api-demo.bybit.com", "https://api-testnet.bybit.com",
                     "https://demo-fapi.binance.com", "https://testnet.binancefuture.com",
                     "http://localhost:1234", "http://127.0.0.1", "http://[::1]"):
            with self.subTest(base=base):
                self.assertFalse(EX.is_mainnet_trade_url(base))

    def test_factory_and_validator_require_confirmation_for_trading(self):
        configs = ({"EXCHANGE": "bybit", "BYBIT_BASE": "https://api.bybit.com/demo",
                    "BYBIT_API_KEY": "test", "BYBIT_API_SECRET": "test"},
                   {"EXCHANGE": "binance", "BASE": "https://fapi.binance.com",
                    "BINANCE_API_KEY": "test", "BINANCE_API_SECRET": "test"})
        with patch.dict(os.environ, {"LIVE_TRADE_CONFIRM": ""}):
            for cfg in configs:
                for check in (EX.validate_trade_target, EX.build_adapter):
                    with self.subTest(exchange=cfg["EXCHANGE"], check=check.__name__):
                        with self.assertRaisesRegex(RuntimeError, "LIVE_TRADE_CONFIRM"):
                            check(cfg)
                        check(cfg, dry_run=True)
                EX.validate_trade_target(dict(cfg, LIVE_TRADE_CONFIRM="YES"))

    def test_whitespace_trade_base_uses_demo_even_after_binance_live_configuration(self):
        from bot import engine

        with patch.object(engine, "BASE", "https://fapi.binance.com"), \
             patch.object(engine, "KEY", "test"), patch.object(engine, "SEC", "test"):
            binance = EX.build_adapter({"EXCHANGE": "binance", "BASE": "  "})
            self.assertEqual(binance.trade_base, "https://demo-fapi.binance.com")
            self.assertEqual(engine.BASE, binance.trade_base)
        bybit = EX.build_adapter({"BYBIT_BASE": "  "})
        self.assertEqual(bybit.trade_base, "https://api-demo.bybit.com")

    def test_mainnet_dry_run_completes_one_tick_with_only_public_market_reads(self):
        symbol = "BTCUSDC"
        replies = {
            "/v5/market/instruments-info": {"retCode": 0, "result": {"list": [{
                "priceFilter": {"tickSize": "0.1"}, "lotSizeFilter": {"qtyStep": "0.001", "minOrderQty": "0.001"},
            }]}},
            "/v5/market/tickers": {"retCode": 0, "result": {"list": [{"markPrice": "10000"}]}},
            "/v5/market/kline": {"retCode": 0, "result": {"list": []}},
            "/fapi/v1/exchangeInfo": {"symbols": [{"symbol": symbol, "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
            ]}]},
            "/fapi/v1/premiumIndex": {"markPrice": "10000"},
            "/fapi/v1/klines": [],
        }

        def public_market_response(request):
            self.assertEqual(request.get_method(), "GET")
            self.assertFalse(any("key" in header.lower() or "sign" in header.lower() for header in request.headers))
            return json.dumps(replies[urlsplit(request.full_url).path]), {}

        for exchange, base_line, flags, prefix in (
            ("bybit", "BYBIT_BASE=https://api.bybit.com", ["--dry-run"], "twobook_dryrun"),
            ("binance", "BASE=https://fapi.binance.com\nTWOBOOK_DRY_RUN=1", [], "twobook_dryrun"),
            ("bybit", "BYBIT_BASE=https://api.bybit.com", ["--dry-run", "--tag", "rehearsal"], "twobook_rehearsal"),
        ):
            with self.subTest(exchange=exchange, prefix=prefix), tempfile.TemporaryDirectory() as tmp:
                env_file = Path(tmp) / "settings.env"
                env_file.write_text(f"EXCHANGE={exchange}\n{base_line}\nTWOBOOK_SYMBOLS={symbol}\n")
                live_files = [Path(tmp) / f"twobook_{name}" for name in
                              ("state.json", "heartbeat.json", "equity.jsonl", "trades.jsonl", "daemon.log")]
                for path in live_files:
                    path.write_text('{"existing_live_file": true}\n')
                with patch.dict(os.environ, {}, clear=True), patch.object(TD, "RUNTIME_DIR", tmp), \
                     patch.object(EX, "RUNTIME_DIR", tmp), patch.object(EX, "install_symbol_filters"), \
                     patch.object(EX, "_urlopen_deadline", side_effect=public_market_response) as transport:
                    self.assertEqual(TD.main(["--env-file", str(env_file), "--once", *flags]), 0)
                    self.assertEqual(transport.call_count, 3)
                    self.assertTrue((Path(tmp) / f"{prefix}_state.json").exists())
                    heartbeat = json.loads((Path(tmp) / f"{prefix}_heartbeat.json").read_text())
                    self.assertTrue(heartbeat["dry_run"])
                    for path in live_files:
                        self.assertEqual(path.read_text(), '{"existing_live_file": true}\n')

    def test_dry_adapters_cannot_submit_using_configured_credentials(self):
        bybit = EX.build_adapter({"BYBIT_API_KEY": "test", "BYBIT_API_SECRET": "test"}, dry_run=True)
        binance = EX.build_adapter({"EXCHANGE": "binance", "BINANCE_API_KEY": "test",
                                    "BINANCE_API_SECRET": "test"}, dry_run=True)
        self.assertEqual(bybit.account_identity(), "")
        self.assertEqual(binance.account_identity(), "")
        with patch.object(EX, "_urlopen_deadline") as transport:
            self.assertFalse(bybit.place_market_entry("BTCUSDC", "long", 1, "test")["ok"])
            with self.assertRaisesRegex(RuntimeError, "no trading credentials"):
                binance.place_market_entry("BTCUSDC", "long", 1, "test")
            transport.assert_not_called()


class BybitMarginTests(unittest.TestCase):
    SYMBOL_MODE = "/v5/position/switch-isolated"
    ACCOUNT_MODE = "/v5/account/set-margin-mode"

    def test_uta_failure_is_reported_until_retry_then_success_is_cached_across_symbols(self):
        for failure in ({"retCode": 0, "result": {"reasons": [{"reasonCode": "test-rejection"}]}},
                        {"retCode": 3400045, "retMsg": "margin change rejected"}):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                adapter = EX.BybitAdapter("test", "test", backoff_path=str(Path(tmp) / "backoff"))
                account_results = iter([failure, {"retCode": 0, "result": {"reasons": []}}])

                def reply(method, path, params):
                    if path == self.SYMBOL_MODE:
                        return {"retCode": 100028}
                    if path == self.ACCOUNT_MODE:
                        self.assertEqual(params, {"setMarginMode": "ISOLATED_MARGIN"})
                        return next(account_results)
                    return {"retCode": 0}

                with patch.object(adapter, "_request", side_effect=reply) as api, \
                     patch.object(EX.time, "monotonic", return_value=10) as clock:
                    for symbol in ("BTCUSDT", "ETHUSDT"):
                        result = adapter.ensure_symbol_setup(symbol, 5)
                        self.assertEqual(result["margin_warn"], failure)
                        self.assertNotIn("margin_mode", result)
                    clock.return_value += adapter._UTA_MARGIN_RETRY_SEC
                    for symbol in ("ETHUSDT", "BTCUSDT"):
                        result = adapter.ensure_symbol_setup(symbol, 5)
                        self.assertEqual(result["margin_mode"], "ISOLATED_UTA")
                        self.assertNotIn("margin_warn", result)
                    paths = [call.args[1] for call in api.call_args_list]
                    self.assertEqual(paths.count(self.SYMBOL_MODE), 1)
                    self.assertEqual(paths.count(self.ACCOUNT_MODE), 2)

    def test_classic_isolated_mode_remains_per_symbol_and_optional(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = EX.BybitAdapter("test", "test", backoff_path=str(Path(tmp) / "backoff"))

            def reply(method, path, params):
                return {"retCode": 110026 if path == self.SYMBOL_MODE else 0}

            with patch.object(adapter, "_request", side_effect=reply) as api:
                for sym in ("BTCUSDT", "ETHUSDT"):
                    self.assertEqual(adapter.ensure_symbol_setup(sym, 5)["margin_mode"], "ISOLATED")
                self.assertNotIn("margin_mode", adapter.ensure_symbol_setup("BTCUSDT", 5, isolate_margin=False))
                iso_symbols = [call.args[2]["symbol"] for call in api.call_args_list if call.args[1] == self.SYMBOL_MODE]
                self.assertEqual(iso_symbols, ["BTCUSDT", "ETHUSDT"])
                self.assertNotIn(self.ACCOUNT_MODE, [call.args[1] for call in api.call_args_list])


if __name__ == "__main__":
    unittest.main()

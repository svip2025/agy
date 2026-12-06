"""CLI entrypoint: python3 -m web [--host 127.0.0.1] [--port 8765]."""
from __future__ import annotations

import argparse
import os
import signal
import sys

from bot.paths import CONFIG_DIR, DATA_DIR, DOCS_DIR, RUNTIME_DIR
from web.server import create_server


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python3 -m web",
        description="Read-only monitoring & backtest analysis web dashboard for agy.",
    )
    p.add_argument(
        "--host",
        default=os.environ.get("WEB_HOST", "127.0.0.1"),
        help="Bind host (default 127.0.0.1; localhost only for safety)",
    )
    p.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("WEB_PORT", "8765")),
        help="Bind port (default 8765)",
    )
    p.add_argument("--runtime-dir", default=RUNTIME_DIR, help="Override runtime/ directory")
    p.add_argument("--config-dir", default=CONFIG_DIR, help="Override config/ directory")
    p.add_argument("--data-dir", default=DATA_DIR, help="Override backtest_data/ directory")
    p.add_argument("--docs-dir", default=DOCS_DIR, help="Override docs/ directory")
    p.add_argument(
        "--hide-backtests",
        action="store_true",
        default=None,
        help="Force hide the Backtests tab (default: auto-hide when backtest_data/runs has 0 runs; env WEB_HIDE_BACKTESTS=1)",
    )
    return p


def _resolve_hide_backtests(cli_flag: bool | None) -> bool | None:
    if cli_flag is True:
        return True
    env_val = os.environ.get("WEB_HIDE_BACKTESTS")
    if env_val is None or env_val.strip() == "":
        return None
    low = env_val.strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    return None


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    server = create_server(
        args.host,
        args.port,
        runtime_dir=args.runtime_dir,
        config_dir=args.config_dir,
        data_dir=args.data_dir,
        docs_dir=args.docs_dir,
        hide_backtests=_resolve_hide_backtests(args.hide_backtests),
    )

    def _shutdown(_sig, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    url = f"http://{args.host}:{args.port}"
    if args.host not in ("127.0.0.1", "localhost", "::1") and not server.auth_token:
        print(
            f"[agy-web] WARNING: Binding to non-loopback host '{args.host}' without WEB_AUTH_TOKEN! "
            "Set WEB_AUTH_TOKEN or use SSH port-forwarding.",
            file=sys.stderr,
            flush=True,
        )
    print(f"[agy-web] Read-only dashboard listening on {url} (auth={'on' if server.auth_token else 'off'})", flush=True)
    print(f"[agy-web] runtime={args.runtime_dir} | backtest_data={args.data_dir}", flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\n[agy-web] Shutting down cleanly.", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Allow `python3 -m backtest ...` invocation (runs E0 + B4 two-book backtest CLI)."""
from backtest.twobook import main

if __name__ == "__main__":
    raise SystemExit(main())

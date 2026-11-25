"""Allow `python3 -m backtest ...` invocation."""
from backtest.cli import main

if __name__ == "__main__":
    raise SystemExit(main())

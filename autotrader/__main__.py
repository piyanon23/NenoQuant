"""Package entry point: `python3 -m autotrader` launches the Rich TUI."""
from __future__ import annotations

from autotrader.tui import main

if __name__ == "__main__":
    raise SystemExit(main())

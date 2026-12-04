"""Unit tests for the Hyperliquid strategy backtest engine."""
from __future__ import annotations

import math
import unittest

from autotrader.backtest import STRATEGIES, precompute_indicators, run_strategy_backtest


def _synthetic_wave_candles(n: int = 300) -> list[dict[str, float]]:
    candles: list[dict[str, float]] = []
    px = 100.0
    for i in range(n):
        drift = 0.25 if (i // 40) % 2 == 0 else -0.22
        wave = math.sin(i / 4.0) * 0.6
        o = px
        c = max(10.0, px + drift + wave)
        h = max(o, c) + 0.5
        l = max(1.0, min(o, c) - 0.5)
        v = 1000.0 * (2.2 if i % 15 == 0 else 1.0)
        candles.append({"t": float(i * 3600_000), "o": o, "h": h, "l": l, "c": c, "v": v})
        px = c
    return candles


class TestBacktestEngine(unittest.TestCase):
    def test_all_strategies_run_cleanly(self) -> None:
        data = {"SOL": _synthetic_wave_candles(320), "BTC": _synthetic_wave_candles(320)}
        ind = precompute_indicators(data["SOL"])
        self.assertEqual(len(ind["supertrend"]), 320)
        self.assertEqual(len(ind["ewo"]), 320)

        for name in STRATEGIES:
            report = run_strategy_backtest(name, data, round_trip_cost_pct=0.10)
            self.assertEqual(report.strategy, name)
            self.assertGreaterEqual(report.trades, 0)
            self.assertGreaterEqual(report.max_drawdown_pct, 0.0)


if __name__ == "__main__":
    unittest.main()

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

    def test_next_bar_open_execution_funding_and_single_position_chronology(self) -> None:
        # Bar 50 emits a long signal; bar 51 opens at 105.0 (different from bar 50 close 100.0)
        # Bar 52 emits a signal exit; bar 53 opens at 110.0
        bars_a = [{"t": float(i * 3600_000), "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 100.0} for i in range(60)]
        bars_a[51]["o"] = 105.0
        bars_a[51]["h"] = 106.0
        bars_a[51]["l"] = 104.0
        bars_a[53]["o"] = 110.0
        bars_b = [{"t": float(i * 3600_000), "o": 50.0, "h": 51.0, "l": 49.0, "c": 50.0, "v": 100.0} for i in range(60)]

        def entry_fn(ind, idx):
            return ("long", 10.0, 20.0) if idx == 50 else (None, 10.0, 20.0)

        def exit_fn(ind, idx, side):
            return idx == 52

        funding = {"A": [(52 * 3600_000, 0.001)]}  # -0.10% funding cost on long
        report = run_strategy_backtest(
            "custom",
            {"A": bars_a, "B": bars_b},
            round_trip_cost_pct=0.13,
            funding_by_coin=funding,
            max_concurrent_positions=1,
            strategy_pair=(entry_fn, exit_fn),
        )
        # Single position constraint: only coin A opens at bar 51 (B is blocked while A is open)
        self.assertEqual(report.trades, 1)
        t = report.trade_log[0]
        self.assertEqual(t.coin, "A")
        self.assertAlmostEqual(t.entry_px, 105.0)
        self.assertAlmostEqual(t.exit_px, 110.0)
        self.assertAlmostEqual(t.funding_pct, -0.10, places=4)
        expected_raw = (110.0 - 105.0) / 105.0 * 100.0
        self.assertAlmostEqual(t.pnl_pct, round(expected_raw - 0.10 - 0.13, 3), places=3)

    def test_train_holdout_split_has_zero_future_leakage(self) -> None:
        from autotrader.strategy_research import evaluate_train_holdout

        base = _synthetic_wave_candles(500)
        modified = [dict(row) for row in base]
        # Perturb only the second half (holdout) drastically
        for row in modified[250:]:
            row["o"] *= 3.0
            row["h"] *= 3.0
            row["l"] *= 3.0
            row["c"] *= 3.0

        r1 = evaluate_train_holdout("hma_slope_pullback", {"BTC": base})
        r2 = evaluate_train_holdout("hma_slope_pullback", {"BTC": modified})
        self.assertEqual(r1["train"], r2["train"])


if __name__ == "__main__":
    unittest.main()

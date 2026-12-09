"""Unit tests for Local Multi-12 Paper runner (#9-#20)."""
from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from autotrader import local_multi12_paper as m12


def _make_bars(n: int = 240, start_px: float = 100.0, step: float = 0.2, interval_s: int = 900) -> list[dict]:
    bars = []
    t0 = 1_700_000_000
    px = start_px
    for i in range(n):
        o = px
        c = px + step
        h = max(o, c) + abs(step) * 0.5 + 0.1
        l = min(o, c) - abs(step) * 0.5 - 0.1
        bars.append({
            "t": (t0 + i * interval_s) * 1000,
            "T": (t0 + (i + 1) * interval_s) * 1000 - 1,
            "o": o, "h": h, "l": l, "c": c, "v": 1000.0 + (i % 5) * 100.0,
        })
        px = c
    return bars


class TestLocalMulti12Paper(unittest.TestCase):
    def test_specs_count_and_btc_fast_bot(self) -> None:
        self.assertEqual(len(m12.SPECS), 12)
        nums = [s.num for s in m12.SPECS]
        self.assertEqual(nums, list(range(9, 21)))
        slugs = [s.slug for s in m12.SPECS]
        self.assertEqual(len(set(slugs)), 12)
        btc_spec = m12.SPECS[0]
        self.assertEqual(btc_spec.slug, "btc_fast_dualthrust")
        self.assertEqual(btc_spec.coins, ("BTC",))
        self.assertEqual(btc_spec.interval, "5m")

    def test_all_12_signals_evaluate_without_error(self) -> None:
        bars = _make_bars(240, 100.0, 0.15)
        ind = m12.compute_indicators(bars)
        for spec in m12.SPECS:
            sig = m12.evaluate_signal(spec.slug, bars, ind, allow_long=True, allow_short=True, funding_hourly=0.0)
            self.assertIn(sig, (None, "LONG", "SHORT"))

    def test_funding_crowd_fade_short_trigger(self) -> None:
        bars = _make_bars(240, 100.0, 0.5)
        # Make last bar a red exhaustion reversal while RSI is high
        prev_c = bars[-2]["c"]
        bars[-1]["o"] = prev_c + 0.2
        bars[-1]["c"] = prev_c - 0.3
        bars[-1]["h"] = prev_c + 0.4
        bars[-1]["l"] = prev_c - 0.4
        ind = m12.compute_indicators(bars)
        sig = m12.evaluate_signal("funding_crowd_fade", bars, ind, allow_long=True, allow_short=True, funding_hourly=0.0002)
        self.assertEqual(sig, "SHORT")

    def test_open_close_sl_first_and_costs(self) -> None:
        spec = m12.SPECS[0]
        state = m12.new_state()
        bar0 = {"t": 1_700_000_000_000, "T": 1_700_000_299_999, "o": 50000.0, "h": 50100.0, "l": 49900.0, "c": 50000.0, "v": 100.0}
        pos = m12.open_position(state, spec, "BTC", "LONG", bar0)
        self.assertIsNotNone(pos)
        assert pos is not None
        # Bar hits both SL and TP -> must trigger stop_loss first
        bar1 = {
            "t": 1_700_000_300_000, "T": 1_700_000_599_999,
            "o": 50000.0, "h": pos["target_price"] + 50.0, "l": pos["stop_price"] - 50.0, "c": 50000.0, "v": 100.0,
        }
        trig = m12.exit_trigger(pos, bar1, spec.max_hold_seconds)
        self.assertIsNotNone(trig)
        assert trig is not None
        self.assertEqual(trig[0], "stop_loss")
        trade = m12.close_position(state, spec, "BTC", bar1, trig[0], trig[1])
        self.assertLess(trade["net_pnl_usd"], 0.0)
        self.assertAlmostEqual(trade["total_cost_usd"], spec.notional_usd * 0.0019, places=4)


if __name__ == "__main__":
    unittest.main()

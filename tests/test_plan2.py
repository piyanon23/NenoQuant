"""Unit tests for Plan 2 signal engine (RS Leader/Laggard, Ensemble HMA, CHOP, OBI gate)."""
from __future__ import annotations

import unittest

from autotrader.plan2_signals import (
    check_obi_gate,
    choppiness_index,
    compute_rs_leaders_laggards,
    score_plan2_signals,
)
from tests.fixtures import (
    make_account,
    make_config,
    make_markets_list,
    make_regime,
    make_squeeze_long_market,
)


def _uptrend_with_pullback_candles(n: int = 80) -> list[dict[str, float]]:
    candles: list[dict[str, float]] = []
    px = 100.0
    for i in range(n - 1):
        o = px
        c = px + 0.45
        candles.append({"o": o, "h": c + 0.25, "l": o - 0.15, "c": c, "v": 1500.0})
        px = c
    # Final bar dips down to touch EMA20 (~px - 4.0) then rebounds strongly above EMA20
    candles.append({"o": px, "h": px + 0.6, "l": px - 5.0, "c": px + 0.4, "v": 2200.0})
    return candles


def _flat_chop_candles(n: int = 80) -> list[dict[str, float]]:
    candles: list[dict[str, float]] = []
    for i in range(n):
        px = 100.0 + (0.2 if i % 2 == 0 else -0.2)
        candles.append({"o": px, "h": 100.5, "l": 99.5, "c": px, "v": 500.0})
    return candles


class TestPlan2Signals(unittest.TestCase):
    def test_choppiness_separates_trend_from_chop(self) -> None:
        up = _uptrend_with_pullback_candles(60)
        flat = _flat_chop_candles(60)
        chop_up = choppiness_index([x["h"] for x in up], [x["l"] for x in up], [x["c"] for x in up])[-1]
        chop_flat = choppiness_index([x["h"] for x in flat], [x["l"] for x in flat], [x["c"] for x in flat])[-1]
        self.assertLess(chop_up, 45.0)
        self.assertGreater(chop_flat, 60.0)

    def test_rs_leaders_and_laggards_ranking(self) -> None:
        markets = make_markets_list()
        leaders, laggards = compute_rs_leaders_laggards(markets, top_k=2, min_volume_usdm=3.0)
        # HYPE (+11.4%) passes Anti-Chase (<= 12%), while MEME (-27%) is filtered out as overextended
        self.assertIn("HYPE", leaders)
        self.assertNotIn("MEME", laggards)
        self.assertIn("BTC", laggards)
        self.assertNotIn("xyz:NVDA", leaders)

    def test_score_plan2_emits_rs_leader_and_skips_heavy_chop(self) -> None:
        mkt = make_squeeze_long_market("HYPE")
        acc = make_account(equity_usd=1000.0, free_margin_usd=1000.0)
        reg = make_regime("RISK_ON", 82.0)
        cfg = make_config()

        up_1h = _uptrend_with_pullback_candles(80)
        up_4h = _uptrend_with_pullback_candles(40)
        setup = score_plan2_signals(
            mkt, up_1h, up_4h, acc, reg, cfg, rs_leaders={"HYPE"}, rs_laggards={"MEME"}
        )
        self.assertIsNotNone(setup)
        assert setup is not None
        self.assertEqual(setup.side, "long")
        self.assertEqual(setup.playbook, "rs_leader_laggard")
        self.assertGreaterEqual(setup.score, 85.0)

        flat_1h = _flat_chop_candles(80)
        self.assertIsNone(
            score_plan2_signals(mkt, flat_1h, up_4h, acc, reg, cfg, rs_leaders={"HYPE"})
        )

    def test_obi_gate_blocks_opposing_wall(self) -> None:
        ok_long, _ = check_obi_gate("long", 0.35, threshold=0.25)
        self.assertTrue(ok_long)
        bad_long, note = check_obi_gate("long", -0.42, threshold=0.25)
        self.assertFalse(bad_long)
        self.assertIn("ask wall", note)

        bad_short, note_s = check_obi_gate("short", 0.50, threshold=0.25)
        self.assertFalse(bad_short)
        self.assertIn("bid wall", note_s)

        ok_none, _ = check_obi_gate("long", None, threshold=0.25)
        self.assertTrue(ok_none)


if __name__ == "__main__":
    unittest.main()

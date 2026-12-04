"""Unit tests for SQLite PaperPortfolio P/L tracking."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from autotrader.paper_broker import PaperPortfolio


class TestPaperPortfolio(unittest.TestCase):
    def test_open_mark_to_market_and_tp_auto_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paper = PaperPortfolio(Path(tmp) / "paper.db", starting_balance_usd=100.0)
            res = paper.open_position(
                coin="SOL",
                side="long",
                size_usd=200.0,
                leverage=10,
                entry_px=100.0,
                stop_loss_pct=2.0,
                take_profit_pct=5.0,
                reason="test breakout",
            )
            self.assertTrue(res["ok"])
            self.assertAlmostEqual(res["stopLossPx"], 98.0)
            self.assertAlmostEqual(res["takeProfitPx"], 105.0)

            # Mark to market +3% -> unrealized P/L = +$6.00 (30% ROE on $20 margin)
            closed = paper.mark_to_market({"SOL": 103.0})
            self.assertEqual(closed, [])
            acc = paper.to_account_state({"SOL": 103.0})
            self.assertEqual(len(acc.positions), 1)
            self.assertAlmostEqual(acc.positions[0].unrealizedPnlUsd, 6.0, places=2)
            self.assertAlmostEqual(acc.positions[0].returnOnMarginPct, 30.0, places=1)

            # Hit TP at $106 -> auto-closes at $105 (+$10 gross minus $0.07 close fee)
            closed2 = paper.mark_to_market({"SOL": 106.0})
            self.assertEqual(len(closed2), 1)
            self.assertEqual(closed2[0]["closedBy"], "TP")
            self.assertGreater(closed2[0]["pnlUsd"], 9.5)

            summary = paper.pnl_summary()
            self.assertEqual(summary["open_positions"], 0)
            self.assertEqual(summary["closed_trades"], 1)
            self.assertEqual(summary["wins"], 1)
            self.assertEqual(summary["win_rate_pct"], 100.0)
            self.assertGreater(summary["equity_usd"], 109.5)

    def test_short_sl_hit_and_partial_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paper = PaperPortfolio(Path(tmp) / "paper.db", starting_balance_usd=100.0)
            paper.open_position(
                coin="BTC",
                side="short",
                size_usd=100.0,
                leverage=10,
                entry_px=50000.0,
                stop_loss_pct=2.0,
                take_profit_pct=4.0,
            )
            # Partial close 50% in profit at $49,000 (+2% on $50 = +$1 gross)
            part = paper.close_position(coin="BTC", exit_px=49000.0, fraction=0.5, closed_by="SIGNAL")
            self.assertTrue(part["ok"])
            self.assertGreater(part["pnlUsd"], 0.9)

            # Remaining 50% hits SL at $51,200 (closes at $51,000 -> -2% on $50 = -$1)
            auto = paper.mark_to_market({"BTC": 51200.0})
            self.assertEqual(len(auto), 1)
            self.assertEqual(auto[0]["closedBy"], "SL")
            self.assertLess(auto[0]["pnlUsd"], -0.9)

            summary = paper.pnl_summary()
            self.assertEqual(summary["closed_trades"], 2)
            self.assertEqual(summary["wins"], 1)
            self.assertEqual(summary["losses"], 1)
            self.assertEqual(summary["win_rate_pct"], 50.0)


if __name__ == "__main__":
    unittest.main()

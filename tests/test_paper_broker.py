"""Offline regression tests for PaperPortfolio accounting, migration, slippage, and 24h P/L."""
from __future__ import annotations

import csv
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from autotrader.paper_broker import PaperPortfolio
from autotrader.scalp_paper import export_positions


class TestPaperBroker(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_open_close_reconciles_account_db_and_csv_with_both_fees(self) -> None:
        db = self.root / "paper.db"
        csv_path = self.root / "positions.csv"
        p = PaperPortfolio(db, starting_balance_usd=1000.0, taker_fee_pct=0.05, slippage_pct=0.02)
        opened = p.open_position(
            coin="BTC", side="long", size_usd=500.0, leverage=10,
            entry_px=100.0, stop_loss_pct=2.0, take_profit_pct=4.0, reason="test",
        )
        self.assertTrue(opened["ok"])
        self.assertAlmostEqual(opened["entryPx"], 100.02, places=6)
        self.assertAlmostEqual(opened["openFeeUsd"], 0.25, places=4)

        closed = p.close_position(coin="BTC", exit_px=102.0, fraction=1.0, closed_by="SIGNAL")
        self.assertTrue(closed["ok"])
        self.assertAlmostEqual(closed["exitPx"], 102.0 * 0.9998, places=6)
        self.assertAlmostEqual(closed["entryFeeUsd"], 0.25, places=4)
        self.assertAlmostEqual(closed["exitFeeUsd"], 0.25, places=4)

        summary = p.pnl_summary()
        trades = p.get_closed_trades()
        self.assertEqual(len(trades), 1)
        self.assertAlmostEqual(summary["realized_pnl_usd"], trades[0]["pnl_usd"], places=2)

        export_positions(p, csv_path)
        with csv_path.open(newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(float(rows[0]["net_pnl_usd"]), summary["realized_pnl_usd"], places=2)
        self.assertAlmostEqual(float(rows[0]["entry_fee_usd"]), 0.25, places=4)
        self.assertAlmostEqual(float(rows[0]["exit_fee_usd"]), 0.25, places=4)

    def test_partial_close_splits_entry_fee_and_reconciles(self) -> None:
        db = self.root / "partial.db"
        p = PaperPortfolio(db, starting_balance_usd=1000.0, taker_fee_pct=0.1, slippage_pct=0.0)
        p.open_position(
            coin="ETH", side="short", size_usd=400.0, leverage=5,
            entry_px=2000.0, stop_loss_pct=5.0, take_profit_pct=5.0,
        )
        c1 = p.close_position(coin="ETH", exit_px=1900.0, fraction=0.5, closed_by="SIGNAL")
        c2 = p.close_position(coin="ETH", exit_px=1950.0, fraction=1.0, closed_by="SIGNAL")
        self.assertAlmostEqual(c1["entryFeeUsd"], 0.2, places=4)
        self.assertAlmostEqual(c2["entryFeeUsd"], 0.2, places=4)
        summary = p.pnl_summary()
        total_trades_pnl = sum(t["pnl_usd"] for t in p.get_closed_trades())
        self.assertAlmostEqual(summary["realized_pnl_usd"], total_trades_pnl, places=2)

    def test_gap_sl_fills_at_worse_market_price_plus_slippage_and_tp_at_limit(self) -> None:
        db = self.root / "gap.db"
        p = PaperPortfolio(db, starting_balance_usd=1000.0, taker_fee_pct=0.05, slippage_pct=0.1)
        p.open_position(
            coin="SOL", side="long", size_usd=200.0, leverage=5,
            entry_px=100.0, stop_loss_pct=2.0, take_profit_pct=3.0,
        )
        # Entry fills at 100.1, SL is ~98.098. Market gaps down to 90.0!
        closed = p.mark_to_market({"SOL": 90.0})
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["closedBy"], "SL")
        # Must fill at 90.0 * (1 - 0.001) = 89.91, NOT at 98.098
        self.assertAlmostEqual(closed[0]["exitPx"], 89.91, places=4)

        p.open_position(
            coin="BTC", side="long", size_usd=200.0, leverage=5,
            entry_px=100.0, stop_loss_pct=2.0, take_profit_pct=3.0,
        )
        # Entry fills at 100.1, TP is 103.103. Market gaps up to 110.0 -> fills at TP limit (103.103), no windfall.
        closed_tp = p.mark_to_market({"BTC": 110.0})
        self.assertEqual(len(closed_tp), 1)
        self.assertEqual(closed_tp[0]["closedBy"], "TP")
        self.assertAlmostEqual(closed_tp[0]["exitPx"], 100.1 * 1.03, places=4)

    def test_legacy_db_migration_reconciles_and_is_idempotent(self) -> None:
        db = self.root / "legacy.db"
        now = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(db) as conn:
            conn.executescript(
                """
                CREATE TABLE paper_account (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    starting_balance_usd REAL NOT NULL,
                    realized_balance_usd REAL NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE paper_positions (
                    coin TEXT PRIMARY KEY, side TEXT NOT NULL, size_usd REAL NOT NULL,
                    margin_usd REAL NOT NULL, leverage INTEGER NOT NULL, entry_px REAL NOT NULL,
                    mark_px REAL NOT NULL, stop_loss_px REAL NOT NULL, take_profit_px REAL,
                    stop_loss_pct REAL NOT NULL, take_profit_pct REAL, opened_at TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE paper_trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, coin TEXT NOT NULL, side TEXT NOT NULL,
                    leverage INTEGER NOT NULL, size_usd REAL NOT NULL, margin_usd REAL NOT NULL,
                    entry_px REAL NOT NULL, exit_px REAL NOT NULL, pnl_usd REAL NOT NULL,
                    roe_pct REAL NOT NULL, fee_usd REAL NOT NULL, closed_by TEXT NOT NULL,
                    opened_at TEXT NOT NULL, closed_at TEXT NOT NULL, reason TEXT NOT NULL DEFAULT ''
                );
                """
            )
            # Legacy trade: raw_pnl=+10, open_fee=0.5 (already deducted from realized), close_fee=0.5
            # Legacy paper_trades stored pnl_usd = 10 - 0.5 = 9.5, fee_usd = 0.5; realized_balance = 1009.0
            conn.execute(
                "INSERT INTO paper_account VALUES (1, 1000.0, 1009.0, ?)", (now,)
            )
            conn.execute(
                "INSERT INTO paper_trades (coin, side, leverage, size_usd, margin_usd, entry_px, exit_px, "
                "pnl_usd, roe_pct, fee_usd, closed_by, opened_at, closed_at, reason) "
                "VALUES ('BTC', 'long', 10, 1000.0, 100.0, 100.0, 101.0, 9.5, 9.5, 0.5, 'TP', ?, ?, 'legacy')",
                (now, now),
            )

        p1 = PaperPortfolio(db, starting_balance_usd=1000.0, taker_fee_pct=0.05)
        trades1 = p1.get_closed_trades()
        self.assertAlmostEqual(trades1[0]["pnl_usd"], 9.0, places=4)
        self.assertAlmostEqual(trades1[0]["entry_fee_usd"], 0.5, places=4)
        self.assertAlmostEqual(trades1[0]["exit_fee_usd"], 0.5, places=4)
        self.assertAlmostEqual(trades1[0]["fee_usd"], 1.0, places=4)
        self.assertAlmostEqual(p1.pnl_summary()["realized_pnl_usd"], 9.0, places=2)

        # Opening a second time must be idempotent (does not subtract entry fee twice)
        p2 = PaperPortfolio(db, starting_balance_usd=1000.0, taker_fee_pct=0.05)
        trades2 = p2.get_closed_trades()
        self.assertAlmostEqual(trades2[0]["pnl_usd"], 9.0, places=4)

    def test_pnl24h_filters_by_time_across_more_than_15_trades(self) -> None:
        db = self.root / "pnl24h.db"
        p = PaperPortfolio(db, starting_balance_usd=1000.0, taker_fee_pct=0.0, slippage_pct=0.0)
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
        recent_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        with sqlite3.connect(db) as conn:
            # 1 old trade (-50.0) should NOT be included in pnl24h
            conn.execute(
                "INSERT INTO paper_trades (coin, side, leverage, size_usd, margin_usd, entry_px, exit_px, "
                "pnl_usd, roe_pct, fee_usd, closed_by, opened_at, closed_at, reason, "
                "entry_fee_usd, exit_fee_usd, pnl_includes_entry_fee) "
                "VALUES ('BTC', 'long', 1, 100, 100, 100, 50, -50.0, -50.0, 0, 'SL', ?, ?, '', 0, 0, 1)",
                (old_ts, old_ts),
            )
            # 20 recent trades (-1.0 each) -> ALL 20 must be summed (-20.0), not capped at LIMIT 15
            for _ in range(20):
                conn.execute(
                    "INSERT INTO paper_trades (coin, side, leverage, size_usd, margin_usd, entry_px, exit_px, "
                    "pnl_usd, roe_pct, fee_usd, closed_by, opened_at, closed_at, reason, "
                    "entry_fee_usd, exit_fee_usd, pnl_includes_entry_fee) "
                    "VALUES ('ETH', 'long', 1, 100, 100, 100, 99, -1.0, -1.0, 0, 'SL', ?, ?, '', 0, 0, 1)",
                    (recent_ts, recent_ts),
                )
        acc = p.to_account_state()
        self.assertAlmostEqual(acc.agent.pnl24hUsd, -20.0, places=2)


if __name__ == "__main__":
    unittest.main()

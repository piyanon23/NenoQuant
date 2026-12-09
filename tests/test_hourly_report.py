"""Offline regression tests for DB-backed hourly_report, Privyn playbook attribution, and health checks."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from autotrader.hourly_report import (
    check_runner_health,
    playbook_stats,
    privyn_closed_from_account,
    read_mm_db_state,
    read_scalp_db_net,
)
from autotrader.mm_paper import BookTop, MarketMakerConfig, PaperMarketMaker
from autotrader.paper_broker import PaperPortfolio


class TestHourlyReport(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_reads_scalp_and_mm_net_from_sqlite_databases(self) -> None:
        now = datetime.now(timezone.utc)
        scalp_db = self.root / "scalp.db"
        p = PaperPortfolio(scalp_db, starting_balance_usd=1000.0, taker_fee_pct=0.05, slippage_pct=0.0)
        p.open_position(coin="BTC", side="long", size_usd=200.0, leverage=5, entry_px=100.0, stop_loss_pct=2.0)
        p.mark_to_market({"BTC": 105.0})  # unrealized +10.0, open_fee -0.10 -> net +9.90
        net, status = read_scalp_db_net(scalp_db, None, now)
        self.assertEqual(status, "processed")
        self.assertAlmostEqual(net, 9.9, places=2)

        mm_db = self.root / "mm.sqlite3"
        mm_csv = self.root / "mm.csv"
        mm = PaperMarketMaker(MarketMakerConfig(
            csv_path=mm_csv, state_db=mm_db, equity=1000.0, leverage=40,
            order_usd=1000.0, max_inventory_usd=4000.0,
        ))
        mm.on_book(BookTop(99.99, 100.01, 100, 100, timestamp_ms=1000, mark_price=100.0))
        mm.on_book(BookTop(99.88, 99.89, 100, 100, timestamp_ms=2000, mark_price=100.0))
        mm_res = read_mm_db_state(mm_db, now)
        self.assertIsNotNone(mm_res)
        self.assertEqual(mm_res[1], "processed")
        self.assertAlmostEqual(mm_res[0], mm.total_pnl_usd, places=2)

    def test_privyn_closed_trades_attribute_win_rate_by_playbook(self) -> None:
        opened = datetime(2026, 12, 5, 10, 0, 0, tzinfo=timezone.utc)
        closed = opened + timedelta(minutes=30)
        decisions = [
            {
                "phase": "new_entry",
                "coin": "BTC",
                "action": "open",
                "executed": True,
                "timestamp": opened.isoformat(),
                "decision": {"playbook": "supertrend_ema"},
            },
            {
                "phase": "new_entry",
                "coin": "ETH",
                "action": "open",
                "executed": True,
                "timestamp": (opened + timedelta(hours=1)).isoformat(),
                "decision": {"playbook": "trend_pullback"},
            },
        ]
        account = {
            "recentTrades": [
                {"coin": "BTC", "closedAt": closed.isoformat(), "heldMinutes": 30.0, "pnlUsd": 12.5},
                {"coin": "ETH", "closedAt": (opened + timedelta(hours=1, minutes=15)).isoformat(),
                 "heldMinutes": 15.0, "pnlUsd": -4.0},
            ]
        }
        closed_tuples = privyn_closed_from_account(account)
        parts = playbook_stats(decisions, closed_tuples, tolerance_sec=180.0)
        self.assertTrue(any("Supertrend/EMA" in p and "100% (1/1)" in p for p in parts))
        self.assertTrue(any("Trend Pullback" in p and "0% (0/1)" in p for p in parts))

    def test_check_runner_health_detects_stale_and_halted_runners(self) -> None:
        now = datetime.now(timezone.utc)
        stale_ts = (now - timedelta(minutes=20)).isoformat()
        fresh_ts = now.isoformat()
        (self.root / "logs" / "local_strategies").mkdir(parents=True)
        (self.root / "logs" / "research_paper").mkdir(parents=True)
        (self.root / "logs" / "sell_absorption").mkdir(parents=True)

        (self.root / "logs" / "local_strategies" / "health.json").write_text(json.dumps({
            "updated_utc": fresh_ts, "feeds": {},
            "strategies": {"bollinger_reversion": {"status": "halted: daily_loss"}},
        }))
        (self.root / "logs" / "research_paper" / "health.json").write_text(json.dumps({
            "updated_utc": stale_ts, "market_error": None, "strategies": {},
        }))
        (self.root / "logs" / "sell_absorption" / "health.json").write_text(json.dumps({
            "updated_utc": fresh_ts, "status": "processed", "error": "",
        }))

        checks = {item["runner"]: item for item in check_runner_health(self.root, now)}
        self.assertEqual(checks["local_paper"]["status"], "halted")
        self.assertEqual(checks["research_paper"]["status"], "stale")
        self.assertEqual(checks["sell_absorption"]["status"], "ok")


if __name__ == "__main__":
    unittest.main()

"""Unit tests for the SQLite and JSONL decision audit trail."""
from __future__ import annotations

import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from autotrader.schemas import DecisionRecord, GuardrailResult, TradeDecision
from autotrader.storage import DecisionStore
from tests.fixtures import make_regime


class TestDecisionStore(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.sqlite_path = root / "data" / "trades.db"
        self.jsonl_path = root / "logs" / "decisions.jsonl"
        self.store = DecisionStore(self.sqlite_path, self.jsonl_path)

    def make_record(
        self,
        timestamp: str = "2026-12-03T14:00:00Z",
        *,
        coin: str = "SOL",
        action: Literal["open", "close", "set_protection", "hold"] = "open",
        approved: bool = True,
        executed: bool = False,
        dry_run: bool = True,
    ) -> DecisionRecord:
        regime = make_regime()
        decision = TradeDecision(
            action=action,
            coin=coin,
            confidence=0.8,
            bull_summary="แรงซื้อเพิ่มขึ้น\nVolume is rising.",
            bear_summary="Funding remains elevated.",
            risk_notes="Check margin before execution.",
        )
        return DecisionRecord(
            timestamp=timestamp,
            run_id="test-run",
            dry_run=dry_run,
            phase="position_manage" if action in ("close", "set_protection") else "new_entry",
            coin=coin,
            action=action,
            approved=approved,
            executed=executed,
            decision=decision,
            guardrail=GuardrailResult(
                approved=approved,
                decision=decision,
                violations=[] if approved else ["Insufficient free margin"],
            ),
            execution_response={"result": {"filled": True}} if executed else None,
            regime_score=regime.score,
            regime_zone=regime.zone,
        )

    def test_persists_full_records_in_both_stores(self) -> None:
        records = [
            self.make_record(executed=True, dry_run=False),
            self.make_record("2026-12-03T14:05:00Z", approved=False),
            self.make_record("2026-12-03T14:10:00Z", action="hold"),
        ]
        for record in records:
            self.store.save_record(record)

        reopened = DecisionStore(str(self.sqlite_path), str(self.jsonl_path))
        self.assertEqual(reopened.get_recent_records(), records[::-1])
        log_lines = self.jsonl_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual([DecisionRecord.model_validate_json(line) for line in log_lines], records)

    def test_recent_records_sort_by_instant_and_respect_limit(self) -> None:
        newest = self.make_record("2026-12-03T14:10:00Z")
        oldest = self.make_record("2026-12-03T16:00:00+02:00")
        tied_newest = self.make_record("2026-12-03T14:10:00.000Z", coin="BTC")
        for record in (newest, oldest, tied_newest):
            self.store.save_record(record)

        self.assertEqual(self.store.get_recent_records(limit=2), [tied_newest, newest])
        self.assertEqual(self.store.get_recent_records(limit=0), [])

    def test_cooldown_uses_latest_executed_open_or_close_for_coin(self) -> None:
        now = datetime(2026, 12, 3, 14, 30, tzinfo=timezone.utc).timestamp()
        records = [
            self.make_record("2026-12-03T14:15:00Z", action="close", executed=True, dry_run=False),
            self.make_record(executed=True, dry_run=False),
            self.make_record("2026-12-03T14:20:00Z", approved=False),
            self.make_record("2026-12-03T14:25:00Z", action="set_protection", executed=True),
            self.make_record("2026-12-03T14:29:30Z", coin="BTC", executed=True, dry_run=False),
        ]
        for record in records:
            self.store.save_record(record)

        self.assertEqual(self.store.last_coin_action_minutes_ago("SOL", now), 15.0)
        self.assertEqual(self.store.last_coin_action_minutes_ago("BTC", now), 0.5)
        self.assertIsNone(self.store.last_coin_action_minutes_ago("ETH", now))

    def test_summary_counts_actions_modes_and_outcomes(self) -> None:
        for record in (
            self.make_record(executed=True, dry_run=False),
            self.make_record(approved=False),
            self.make_record(action="hold"),
            self.make_record(action="close", dry_run=False),
        ):
            self.store.save_record(record)

        self.assertEqual(self.store.summary_stats(), {
            "total": 4,
            "by_action": {"open": 2, "hold": 1, "close": 1},
            "approved": 3,
            "rejected": 1,
            "executed": 1,
            "approved_rate": 0.75,
            "rejected_rate": 0.25,
            "executed_rate": 0.25,
            "dry_run": 2,
            "live": 2,
        })

    def test_empty_store(self) -> None:
        self.assertEqual(self.store.get_recent_records(), [])
        self.assertIsNone(self.store.last_coin_action_minutes_ago("SOL"))
        stats = self.store.summary_stats()
        self.assertEqual(stats["by_action"], {})
        for key in ("total", "approved_rate", "rejected_rate", "executed_rate", "dry_run", "live"):
            with self.subTest(key=key):
                self.assertEqual(stats[key], 0)

    def test_failed_jsonl_append_rolls_back_sqlite_insert(self) -> None:
        self.jsonl_path.mkdir()
        with self.assertRaises(IsADirectoryError):
            self.store.save_record(self.make_record())
        self.assertEqual(self.store.get_recent_records(), [])

        self.jsonl_path.rmdir()
        record = self.make_record()
        self.store.save_record(record)
        self.assertEqual(self.store.get_recent_records(), [record])
        self.assertEqual(self.jsonl_path.read_text(encoding="utf-8"), record.model_dump_json() + "\n")

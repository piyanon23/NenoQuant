"""Persist and query the autotrader's decision audit trail."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from time import time
from typing import Any

from autotrader.schemas import DecisionRecord


class DecisionStore:
    def __init__(
        self,
        sqlite_path: str | Path = "data/trades.db",
        jsonl_path: str | Path = "logs/decisions.jsonl",
    ) -> None:
        self.sqlite_path = Path(sqlite_path)
        self.jsonl_path = Path(jsonl_path)
        self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)

        with closing(sqlite3.connect(self.sqlite_path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS decisions (
                    id INTEGER PRIMARY KEY,
                    timestamp_epoch REAL NOT NULL,
                    coin TEXT NOT NULL,
                    action TEXT NOT NULL,
                    approved INTEGER NOT NULL,
                    executed INTEGER NOT NULL,
                    dry_run INTEGER NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS decisions_recent
                    ON decisions (timestamp_epoch DESC, id DESC);
                CREATE INDEX IF NOT EXISTS decisions_coin_execution
                    ON decisions (coin, timestamp_epoch DESC)
                    WHERE executed = 1 AND action IN ('open', 'close');
            """)

    def save_record(self, record: DecisionRecord) -> None:
        """Store the full record in SQLite and append it to the JSONL audit log."""
        timestamp_text = record.timestamp
        if timestamp_text.endswith("Z"):
            timestamp_text = timestamp_text[:-1] + "+00:00"
        timestamp = datetime.fromisoformat(timestamp_text)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        payload = record.model_dump_json()
        line = (payload + "\n").encode("utf-8")

        # Keep the SQLite write lock through the append so writers sharing the
        # database cannot interleave with an append or its rollback.
        with closing(sqlite3.connect(self.sqlite_path)) as db, db:
            db.execute("""
                INSERT INTO decisions
                    (timestamp_epoch, coin, action, approved, executed, dry_run, payload)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                timestamp.timestamp(), record.coin, record.action, record.approved,
                record.executed, record.dry_run, payload,
            ))
            with self.jsonl_path.open("ab", buffering=0) as audit_log:
                previous_size = audit_log.tell()
                try:
                    if audit_log.write(line) != len(line):
                        raise OSError("Incomplete decision audit log write")
                    db.commit()
                except BaseException:
                    audit_log.truncate(previous_size)
                    raise

    def get_recent_records(self, limit: int = 50) -> list[DecisionRecord]:
        """Return the newest records first, using insertion order to break ties."""
        with closing(sqlite3.connect(self.sqlite_path)) as db:
            rows = db.execute("""
                SELECT payload FROM decisions
                ORDER BY timestamp_epoch DESC, id DESC
                LIMIT ?
            """, (max(0, limit),)).fetchall()
        return [DecisionRecord.model_validate_json(payload) for (payload,) in rows]

    def last_coin_action_minutes_ago(
        self, coin: str, now_ts: float | None = None,
    ) -> float | None:
        """Return minutes since the latest executed open or close for this coin."""
        with closing(sqlite3.connect(self.sqlite_path)) as db:
            row = db.execute("""
                SELECT timestamp_epoch FROM decisions
                WHERE coin = ? AND executed = 1 AND action IN ('open', 'close')
                ORDER BY timestamp_epoch DESC
                LIMIT 1
            """, (coin,)).fetchone()
        if row is None:
            return None
        if now_ts is None:
            now_ts = time()
        return max(0.0, (now_ts - row[0]) / 60)

    def summary_stats(self) -> dict[str, Any]:
        """Count records by action and mode and report rates across all records."""
        with closing(sqlite3.connect(self.sqlite_path)) as db:
            rows = db.execute("""
                SELECT action, COUNT(*), SUM(approved), SUM(executed), SUM(dry_run)
                FROM decisions GROUP BY action
            """).fetchall()
        by_action = {action: count for action, count, *_ in rows}
        total = sum(by_action.values())
        approved = sum(row[2] for row in rows)
        executed = sum(row[3] for row in rows)
        dry_run = sum(row[4] for row in rows)
        rejected = total - approved
        return {
            "total": total,
            "by_action": by_action,
            "approved": approved,
            "rejected": rejected,
            "executed": executed,
            "approved_rate": approved / total if total else 0.0,
            "rejected_rate": rejected / total if total else 0.0,
            "executed_rate": executed / total if total else 0.0,
            "dry_run": dry_run,
            "live": total - dry_run,
        }

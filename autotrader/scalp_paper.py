"""Run the Scalp profile locally and export its position history as CSV."""

from __future__ import annotations

import argparse
import csv
import fcntl
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile

from autotrader.hyperliquid_client import HyperliquidDirectClient
from autotrader.paper_broker import PaperPortfolio
from autotrader.runner import run_cycle
from autotrader.schemas import RegimeSnapshot, load_config
from autotrader.storage import DecisionStore


def export_positions(portfolio: PaperPortfolio, path: Path) -> None:
    """Write one row per closed portion or still-open balance from a consistent snapshot."""
    entry_fee_rate = portfolio.taker_fee_pct / 100
    with closing(sqlite3.connect(portfolio.db_path)) as conn:
        pos_cols = {r[1] for r in conn.execute("PRAGMA table_info(paper_positions)").fetchall()}
        trade_cols = {r[1] for r in conn.execute("PRAGMA table_info(paper_trades)").fetchall()}
        open_fee_expr = (
            "ROUND(open_fee_usd, 4)"
            if "open_fee_usd" in pos_cols
            else "ROUND(size_usd * :entry_fee_rate, 4)"
        )
        if {"entry_fee_usd", "exit_fee_usd", "pnl_includes_entry_fee"} <= trade_cols:
            closed_entry_fee = "ROUND(entry_fee_usd, 4)"
            closed_exit_fee = "ROUND(exit_fee_usd, 4)"
            closed_net_pnl = (
                "ROUND(CASE WHEN pnl_includes_entry_fee = 1 THEN pnl_usd "
                "ELSE pnl_usd - entry_fee_usd END, 4)"
            )
        else:
            closed_entry_fee = "ROUND(size_usd * :entry_fee_rate, 4)"
            closed_exit_fee = "fee_usd"
            closed_net_pnl = "ROUND(pnl_usd - size_usd * :entry_fee_rate, 4)"
        result = conn.execute(
            f"""
            SELECT 'OPEN' AS status, opened_at AS opened_at_utc, NULL AS closed_at_utc,
                   coin, side, leverage, size_usd, margin_usd, entry_px, NULL AS exit_px,
                   {open_fee_expr} AS entry_fee_usd,
                   NULL AS exit_fee_usd, NULL AS net_pnl_usd, NULL AS closed_by
            FROM paper_positions
            UNION ALL
            SELECT 'CLOSED', opened_at, closed_at, coin, side, leverage, size_usd,
                   margin_usd, entry_px, exit_px, {closed_entry_fee},
                   {closed_exit_fee}, {closed_net_pnl}, closed_by
            FROM paper_trades
            ORDER BY opened_at_utc, closed_at_utc, coin
            """,
            {"entry_fee_rate": entry_fee_rate},
        )
        columns = [column[0] for column in result.description]
        rows = result.fetchall()

    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w", dir=path.parent, encoding="utf-8", newline="", delete=False
    ) as output:
        temp = Path(output.name)
        try:
            writer = csv.writer(output)
            writer.writerow(columns)
            writer.writerows(rows)
            output.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--equity", type=float, default=1000.0, help="Starting USD for a new simulation")
    parser.add_argument("--csv-path", type=Path, default=Path("logs/scalp_positions.csv"))
    parser.add_argument("--once", action="store_true", help="Run one market scan")
    args = parser.parse_args()
    if not 0 < args.equity < float("inf"):
        parser.error("--equity must be a finite positive amount")

    config = load_config(Path(__file__).with_name("configs") / "scalp.yaml")
    db_path = Path(config.storage.paper_db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with db_path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("The local Scalp portfolio is already running")

        client = HyperliquidDirectClient(dry_run=True, paper_equity_usd=args.equity, paper_db_path=db_path)
        portfolio = client.paper
        assert portfolio is not None
        portfolio.taker_fee_pct = 0.045
        store = DecisionStore(
            sqlite_path=config.storage.sqlite_path, jsonl_path=config.storage.jsonl_path
        )
        regime = RegimeSnapshot(
            score=50, zone="NEUTRAL", guidance="Scalp uses Hyperliquid market data only",
            available=False,
        )
        export_positions(portfolio, args.csv_path)
        interval_sec = max(60, config.schedule_interval_minutes * 60)
        while True:
            started = time.monotonic()
            try:
                run_cycle(client, config, store, regime=regime, enable_telegram=False)
            except Exception as error:
                if args.once:
                    raise
                print(f"Scalp scan failed. Retrying next cycle. {error}", flush=True)
            finally:
                export_positions(portfolio, args.csv_path)
            if args.once:
                return 0
            time.sleep(max(1, interval_sec - (time.monotonic() - started)))


if __name__ == "__main__":
    raise SystemExit(main())

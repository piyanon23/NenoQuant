"""SQLite-backed Paper Portfolio & P/L Tracker for Dry-Run / Hyperliquid Paper Trading.

Tracks simulated balance, open positions, intracycle SL/TP triggers, taker fees,
realized/unrealized P/L, Win Rate, and Profit Factor across `--loop` restarts.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from autotrader.schemas import AccountState, Position, RecentTrade

DEFAULT_PAPER_DB = Path(__file__).resolve().parent.parent / "data" / "paper_portfolio.db"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class PaperPortfolio:
    """Persistent simulated perpetuals portfolio stored in SQLite."""

    def __init__(
        self,
        db_path: str | Path = DEFAULT_PAPER_DB,
        *,
        starting_balance_usd: float = 100.0,
        taker_fee_pct: float = 0.035,
        slippage_pct: float = 0.02,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.taker_fee_pct = taker_fee_pct
        self.slippage_pct = max(0.0, float(slippage_pct))
        self._init_db(starting_balance_usd)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self, starting_balance_usd: float) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS paper_account (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    starting_balance_usd REAL NOT NULL,
                    realized_balance_usd REAL NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS paper_positions (
                    coin TEXT PRIMARY KEY,
                    side TEXT NOT NULL,
                    size_usd REAL NOT NULL,
                    margin_usd REAL NOT NULL,
                    leverage INTEGER NOT NULL,
                    entry_px REAL NOT NULL,
                    mark_px REAL NOT NULL,
                    stop_loss_px REAL NOT NULL,
                    take_profit_px REAL,
                    stop_loss_pct REAL NOT NULL,
                    take_profit_pct REAL,
                    opened_at TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    open_fee_usd REAL NOT NULL DEFAULT 0.0
                );
                CREATE TABLE IF NOT EXISTS paper_trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    coin TEXT NOT NULL,
                    side TEXT NOT NULL,
                    leverage INTEGER NOT NULL,
                    size_usd REAL NOT NULL,
                    margin_usd REAL NOT NULL,
                    entry_px REAL NOT NULL,
                    exit_px REAL NOT NULL,
                    pnl_usd REAL NOT NULL,
                    roe_pct REAL NOT NULL,
                    fee_usd REAL NOT NULL,
                    closed_by TEXT NOT NULL,
                    opened_at TEXT NOT NULL,
                    closed_at TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    entry_fee_usd REAL NOT NULL DEFAULT 0.0,
                    exit_fee_usd REAL NOT NULL DEFAULT 0.0,
                    pnl_includes_entry_fee INTEGER NOT NULL DEFAULT 1
                );
                """
            )
            self._migrate_schema(conn)
            row = conn.execute("SELECT id FROM paper_account WHERE id = 1").fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO paper_account (id, starting_balance_usd, realized_balance_usd, updated_at) "
                    "VALUES (1, ?, ?, ?)",
                    (float(starting_balance_usd), float(starting_balance_usd), _utc_now()),
                )

    def _migrate_schema(self, conn: sqlite3.Connection) -> None:
        trade_cols = {r[1] for r in conn.execute("PRAGMA table_info(paper_trades)").fetchall()}
        added_flag = False
        if "entry_fee_usd" not in trade_cols:
            conn.execute("ALTER TABLE paper_trades ADD COLUMN entry_fee_usd REAL NOT NULL DEFAULT 0.0")
        if "exit_fee_usd" not in trade_cols:
            conn.execute("ALTER TABLE paper_trades ADD COLUMN exit_fee_usd REAL NOT NULL DEFAULT 0.0")
        if "pnl_includes_entry_fee" not in trade_cols:
            conn.execute(
                "ALTER TABLE paper_trades ADD COLUMN pnl_includes_entry_fee INTEGER NOT NULL DEFAULT 0"
            )
            added_flag = True

        legacy_rows = conn.execute(
            "SELECT id, size_usd, margin_usd, pnl_usd, fee_usd FROM paper_trades WHERE pnl_includes_entry_fee = 0"
        ).fetchall()
        inferred_legacy_fees = None
        if legacy_rows and conn.execute("SELECT COUNT(*) FROM paper_positions").fetchone()[0] == 0:
            account = conn.execute(
                "SELECT starting_balance_usd, realized_balance_usd FROM paper_account WHERE id = 1"
            ).fetchone()
            if account is not None:
                recorded_pnl = conn.execute("SELECT COALESCE(SUM(pnl_usd), 0) FROM paper_trades").fetchone()[0]
                gap = float(account["starting_balance_usd"]) + float(recorded_pnl) - float(account["realized_balance_usd"])
                if gap >= 0:
                    inferred_legacy_fees = gap
        legacy_size = sum(float(row["size_usd"]) for row in legacy_rows)
        if legacy_rows or added_flag:
            for row in legacy_rows:
                size_usd = float(row["size_usd"])
                margin_usd = float(row["margin_usd"])
                exit_fee = float(row["fee_usd"])
                entry_fee = (
                    inferred_legacy_fees * size_usd / legacy_size
                    if inferred_legacy_fees is not None and legacy_size > 0
                    else exit_fee if exit_fee > 0 else round(size_usd * (self.taker_fee_pct / 100.0), 4)
                )
                net_pnl = round(float(row["pnl_usd"]) - entry_fee, 4)
                total_fee = round(entry_fee + exit_fee, 4)
                roe_pct = round((net_pnl / margin_usd * 100.0) if margin_usd > 0 else 0.0, 2)
                conn.execute(
                    """
                    UPDATE paper_trades
                    SET pnl_usd = ?, roe_pct = ?, fee_usd = ?,
                        entry_fee_usd = ?, exit_fee_usd = ?, pnl_includes_entry_fee = 1
                    WHERE id = ?
                    """,
                    (net_pnl, roe_pct, total_fee, round(entry_fee, 4), round(exit_fee, 4), row["id"]),
                )

        pos_cols = {r[1] for r in conn.execute("PRAGMA table_info(paper_positions)").fetchall()}
        if "open_fee_usd" not in pos_cols:
            conn.execute("ALTER TABLE paper_positions ADD COLUMN open_fee_usd REAL NOT NULL DEFAULT 0.0")
            open_rows = conn.execute("SELECT coin, size_usd FROM paper_positions").fetchall()
            if open_rows:
                acc = conn.execute(
                    "SELECT starting_balance_usd, realized_balance_usd FROM paper_account WHERE id = 1"
                ).fetchone()
                total_open_size = sum(float(r["size_usd"]) for r in open_rows)
                inferred_total_open_fee = None
                if acc is not None and total_open_size > 0:
                    sum_trades_pnl = float(
                        conn.execute("SELECT COALESCE(SUM(pnl_usd), 0.0) FROM paper_trades").fetchone()[0]
                    )
                    residual = (float(acc["starting_balance_usd"]) + sum_trades_pnl) - float(acc["realized_balance_usd"])
                    if residual >= 0:
                        inferred_total_open_fee = residual
                for row in open_rows:
                    size_usd = float(row["size_usd"])
                    if inferred_total_open_fee is not None and total_open_size > 0:
                        open_fee = inferred_total_open_fee * (size_usd / total_open_size)
                    else:
                        open_fee = size_usd * (self.taker_fee_pct / 100.0)
                    conn.execute(
                        "UPDATE paper_positions SET open_fee_usd = ? WHERE coin = ?",
                        (round(open_fee, 6), row["coin"]),
                    )

    def reset(self, starting_balance_usd: float = 100.0) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM paper_positions")
            conn.execute("DELETE FROM paper_trades")
            conn.execute(
                "UPDATE paper_account SET starting_balance_usd = ?, realized_balance_usd = ?, updated_at = ? WHERE id = 1",
                (float(starting_balance_usd), float(starting_balance_usd), _utc_now()),
            )

    def _get_balances(self, conn: sqlite3.Connection) -> tuple[float, float]:
        row = conn.execute(
            "SELECT starting_balance_usd, realized_balance_usd FROM paper_account WHERE id = 1"
        ).fetchone()
        return float(row["starting_balance_usd"]), float(row["realized_balance_usd"])

    def open_position(
        self,
        *,
        coin: str,
        side: str,
        size_usd: float,
        leverage: int,
        entry_px: float,
        stop_loss_pct: float,
        take_profit_pct: float | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        if entry_px <= 0 or size_usd <= 0 or leverage < 1:
            return {"ok": False, "error": "invalid_order_params"}

        margin_usd = size_usd / leverage
        open_fee = size_usd * (self.taker_fee_pct / 100.0)
        slip = self.slippage_pct / 100.0
        fill_px = entry_px * (1.0 + slip) if side == "long" else entry_px * (1.0 - slip)
        if side == "long":
            sl_px = fill_px * (1.0 - stop_loss_pct / 100.0)
            tp_px = fill_px * (1.0 + take_profit_pct / 100.0) if take_profit_pct else None
        else:
            sl_px = fill_px * (1.0 + stop_loss_pct / 100.0)
            tp_px = fill_px * (1.0 - take_profit_pct / 100.0) if take_profit_pct else None

        with self._connect() as conn:
            existing = conn.execute("SELECT coin FROM paper_positions WHERE coin = ?", (coin,)).fetchone()
            if existing is not None:
                return {"ok": False, "error": "position_already_exists", "coin": coin}

            _, realized = self._get_balances(conn)
            used_margin = float(
                conn.execute("SELECT COALESCE(SUM(margin_usd), 0.0) FROM paper_positions").fetchone()[0]
            )
            free_margin = realized - used_margin
            if margin_usd + open_fee > free_margin:
                return {"ok": False, "error": "not_enough_margin", "freeMarginUsd": round(free_margin, 2)}

            now = _utc_now()
            conn.execute(
                "UPDATE paper_account SET realized_balance_usd = ?, updated_at = ? WHERE id = 1",
                (realized - open_fee, now),
            )
            conn.execute(
                """
                INSERT INTO paper_positions (
                    coin, side, size_usd, margin_usd, leverage, entry_px, mark_px,
                    stop_loss_px, take_profit_px, stop_loss_pct, take_profit_pct, opened_at, reason, open_fee_usd
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    coin,
                    side,
                    round(size_usd, 2),
                    round(margin_usd, 4),
                    int(leverage),
                    float(fill_px),
                    float(entry_px),
                    float(sl_px),
                    float(tp_px) if tp_px is not None else None,
                    float(stop_loss_pct),
                    float(take_profit_pct) if take_profit_pct is not None else None,
                    now,
                    reason[:300],
                    round(open_fee, 4),
                ),
            )
        return {
            "ok": True,
            "paper": True,
            "tool": "open_position",
            "coin": coin,
            "side": side,
            "entryPx": fill_px,
            "sizeUsd": round(size_usd, 2),
            "marginUsd": round(margin_usd, 2),
            "stopLossPx": round(sl_px, 6),
            "takeProfitPx": round(tp_px, 6) if tp_px is not None else None,
            "openFeeUsd": round(open_fee, 4),
        }

    def set_protection(
        self,
        *,
        coin: str,
        current_px: float,
        stop_loss_pct: float,
        take_profit_pct: float | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        with self._connect() as conn:
            pos = conn.execute("SELECT * FROM paper_positions WHERE coin = ?", (coin,)).fetchone()
            if pos is None:
                return {"ok": False, "error": "position_not_found", "coin": coin}
            side = pos["side"]
            px = current_px if current_px > 0 else float(pos["mark_px"])
            if side == "long":
                sl_px = px * (1.0 - stop_loss_pct / 100.0)
                tp_px = px * (1.0 + take_profit_pct / 100.0) if take_profit_pct else pos["take_profit_px"]
            else:
                sl_px = px * (1.0 + stop_loss_pct / 100.0)
                tp_px = px * (1.0 - take_profit_pct / 100.0) if take_profit_pct else pos["take_profit_px"]
            conn.execute(
                """
                UPDATE paper_positions
                SET mark_px = ?, stop_loss_px = ?, take_profit_px = ?,
                    stop_loss_pct = ?, take_profit_pct = ?
                WHERE coin = ?
                """,
                (
                    px,
                    sl_px,
                    tp_px,
                    stop_loss_pct,
                    take_profit_pct if take_profit_pct is not None else pos["take_profit_pct"],
                    coin,
                ),
            )
        return {
            "ok": True,
            "paper": True,
            "tool": "set_protection",
            "coin": coin,
            "stopLossPx": round(sl_px, 6),
            "takeProfitPx": round(tp_px, 6) if tp_px is not None else None,
            "reason": reason[:300],
        }

    def close_position(
        self,
        *,
        coin: str,
        exit_px: float,
        fraction: float = 1.0,
        closed_by: str = "SIGNAL",
        reason: str = "",
        apply_slippage: bool = True,
    ) -> dict[str, Any]:
        frac = max(0.1, min(1.0, float(fraction)))
        with self._connect() as conn:
            pos = conn.execute("SELECT * FROM paper_positions WHERE coin = ?", (coin,)).fetchone()
            if pos is None:
                return {"ok": False, "error": "position_not_found", "coin": coin}

            entry_px = float(pos["entry_px"])
            raw_px = exit_px if exit_px > 0 else float(pos["mark_px"])
            side = pos["side"]
            slip = (self.slippage_pct / 100.0) if apply_slippage else 0.0
            px = raw_px * (1.0 - slip) if side == "long" else raw_px * (1.0 + slip)

            size_closed = float(pos["size_usd"]) * frac
            margin_closed = float(pos["margin_usd"]) * frac
            open_fee_total = float(pos["open_fee_usd"]) if "open_fee_usd" in pos.keys() else 0.0
            entry_fee_closed = open_fee_total * frac

            raw_pnl = (
                ((px - entry_px) / entry_px) * size_closed
                if side == "long"
                else ((entry_px - px) / entry_px) * size_closed
            )
            close_fee = size_closed * (self.taker_fee_pct / 100.0)
            # realized_balance_usd already deducted open_fee on open_position; credit raw_pnl - close_fee.
            balance_delta = raw_pnl - close_fee
            # Trade-level net_pnl includes both entry and exit fees for exact reconciliation.
            net_pnl = raw_pnl - entry_fee_closed - close_fee
            total_fee = entry_fee_closed + close_fee
            roe_pct = (net_pnl / margin_closed * 100.0) if margin_closed > 0 else 0.0

            _, realized = self._get_balances(conn)
            now = _utc_now()
            conn.execute(
                "UPDATE paper_account SET realized_balance_usd = ?, updated_at = ? WHERE id = 1",
                (realized + balance_delta, now),
            )
            conn.execute(
                """
                INSERT INTO paper_trades (
                    coin, side, leverage, size_usd, margin_usd, entry_px, exit_px,
                    pnl_usd, roe_pct, fee_usd, closed_by, opened_at, closed_at, reason,
                    entry_fee_usd, exit_fee_usd, pnl_includes_entry_fee
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    coin,
                    side,
                    int(pos["leverage"]),
                    round(size_closed, 2),
                    round(margin_closed, 4),
                    entry_px,
                    px,
                    round(net_pnl, 4),
                    round(roe_pct, 2),
                    round(total_fee, 4),
                    closed_by,
                    pos["opened_at"],
                    now,
                    reason[:300],
                    round(entry_fee_closed, 4),
                    round(close_fee, 4),
                ),
            )
            if frac >= 0.999:
                conn.execute("DELETE FROM paper_positions WHERE coin = ?", (coin,))
            else:
                conn.execute(
                    """
                    UPDATE paper_positions
                    SET size_usd = ?, margin_usd = ?, mark_px = ?, open_fee_usd = ?
                    WHERE coin = ?
                    """,
                    (
                        round(float(pos["size_usd"]) - size_closed, 2),
                        round(float(pos["margin_usd"]) - margin_closed, 4),
                        raw_px,
                        round(max(0.0, open_fee_total - entry_fee_closed), 4),
                        coin,
                    ),
                )

        return {
            "ok": True,
            "paper": True,
            "tool": "close_position",
            "coin": coin,
            "side": side,
            "entryPx": entry_px,
            "exitPx": px,
            "pnlUsd": round(net_pnl, 4),
            "roePct": round(roe_pct, 2),
            "entryFeeUsd": round(entry_fee_closed, 4),
            "exitFeeUsd": round(close_fee, 4),
            "closedBy": closed_by,
            "reason": reason[:300],
        }

    def mark_to_market(self, prices: dict[str, float]) -> list[dict[str, Any]]:
        """Update mark prices and auto-close any open positions hitting SL or TP."""
        auto_closed: list[dict[str, Any]] = []
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM paper_positions").fetchall()

        for pos in rows:
            coin = pos["coin"]
            px = prices.get(coin)
            if px is None or px <= 0:
                continue
            side = pos["side"]
            sl_px = float(pos["stop_loss_px"])
            tp_px = float(pos["take_profit_px"]) if pos["take_profit_px"] is not None else None

            hit: tuple[float, str, bool] | None = None
            if side == "long":
                if px <= sl_px:
                    # Stop-market fills at the gapped market price (<= sl_px) plus adverse slippage.
                    hit = (min(sl_px, px), "SL", True)
                elif tp_px is not None and px >= tp_px:
                    # Take-profit limit fills at tp_px (no gap windfall).
                    hit = (tp_px, "TP", False)
            else:
                if px >= sl_px:
                    hit = (max(sl_px, px), "SL", True)
                elif tp_px is not None and px <= tp_px:
                    hit = (tp_px, "TP", False)

            if hit is not None:
                res = self.close_position(
                    coin=coin,
                    exit_px=hit[0],
                    fraction=1.0,
                    closed_by=hit[1],
                    reason=f"Auto-closed on {hit[1]} (mark=${px:.4f})",
                    apply_slippage=hit[2],
                )
                auto_closed.append(res)
            else:
                with self._connect() as conn:
                    conn.execute("UPDATE paper_positions SET mark_px = ? WHERE coin = ?", (px, coin))
        return auto_closed

    def to_account_state(self, prices: dict[str, float] | None = None) -> AccountState:
        with self._connect() as conn:
            starting, realized = self._get_balances(conn)
            pos_rows = conn.execute("SELECT * FROM paper_positions ORDER BY opened_at ASC").fetchall()
            trade_rows = conn.execute(
                "SELECT * FROM paper_trades ORDER BY id DESC LIMIT 15"
            ).fetchall()
            all_closed = conn.execute(
                "SELECT pnl_usd, closed_at FROM paper_trades"
            ).fetchall()

        positions: list[Position] = []
        total_upnl = 0.0
        total_margin = 0.0
        for row in pos_rows:
            coin = row["coin"]
            entry_px = float(row["entry_px"])
            mark_px = float((prices or {}).get(coin) or row["mark_px"] or entry_px)
            size_usd = float(row["size_usd"])
            margin_usd = float(row["margin_usd"])
            side = row["side"]
            upnl = (
                ((mark_px - entry_px) / entry_px) * size_usd
                if side == "long"
                else ((entry_px - mark_px) / entry_px) * size_usd
            )
            roe = (upnl / margin_usd * 100.0) if margin_usd > 0 else 0.0
            total_upnl += upnl
            total_margin += margin_usd
            positions.append(
                Position(
                    coin=coin,
                    side=side,
                    sizeUsd=size_usd,
                    marginUsd=margin_usd,
                    leverage=int(row["leverage"]),
                    entryPx=entry_px,
                    markPx=mark_px,
                    unrealizedPnlUsd=round(upnl, 4),
                    returnOnMarginPct=round(roe, 2),
                    stopLossPx=float(row["stop_loss_px"]),
                    takeProfitPx=float(row["take_profit_px"]) if row["take_profit_px"] is not None else None,
                    stopLossPct=float(row["stop_loss_pct"]),
                    takeProfitPct=float(row["take_profit_pct"]) if row["take_profit_pct"] is not None else None,
                )
            )

        equity = realized + total_upnl
        free_margin = max(0.0, equity - total_margin)
        recent = [
            RecentTrade(
                coin=t["coin"],
                side=t["side"],
                heldMinutes=0.0,
                closedAt=t["closed_at"],
                pnlUsd=float(t["pnl_usd"]),
                closedBy=t["closed_by"],
            )
            for t in trade_rows
        ]
        cutoff_24h = datetime.now(timezone.utc) - timedelta(hours=24)
        pnl_24h = 0.0
        for t in all_closed:
            closed_dt = _parse_iso(t["closed_at"])
            if closed_dt is not None and closed_dt >= cutoff_24h:
                pnl_24h += float(t["pnl_usd"])

        return AccountState.model_validate(
            {
                "mode": "paper",
                "equityUsd": round(equity, 2),
                "freeMarginUsd": round(free_margin, 2),
                "agent": {
                    "name": "hyperliquid-paper",
                    "style": "balanced",
                    "budgetUsd": starting,
                    "marginInUseUsd": round(total_margin, 2),
                    "maxTradeMarginUsd": round(max(starting, equity) * 0.5, 2),
                    "maxLeverage": 50,
                    "dailyLossLimitUsd": round(max(10.0, starting * 0.2), 2),
                    "pnl24hUsd": round(pnl_24h, 2),
                    "marketMode": "auto",
                    "markets": None,
                },
                "positions": [p.model_dump() for p in positions],
                "unavailableMarkets": [],
                "recentTrades": [r.model_dump() for r in recent],
                "cooldownMarkets": [],
                "rules": {
                    "maxActionsPerCall": 3,
                    "maxPositions": 5,
                    "stopLossPct": {"min": 0.5, "max": 25.0},
                    "takeProfitPct": {"min": 0.5, "max": 300.0},
                    "minOrderUsd": 11.0,
                },
            }
        )

    def get_closed_trades(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM paper_trades ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def pnl_summary(self, prices: dict[str, float] | None = None) -> dict[str, Any]:
        acc = self.to_account_state(prices)
        with self._connect() as conn:
            starting, realized = self._get_balances(conn)
            pnls = [
                float(r["pnl_usd"])
                for r in conn.execute("SELECT pnl_usd FROM paper_trades").fetchall()
            ]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        gross_win = sum(wins)
        gross_loss = abs(sum(losses))
        pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
        unrealized = sum(p.unrealizedPnlUsd for p in acc.positions)
        realized_pnl = realized - starting
        total_pnl = acc.equityUsd - starting
        total_pnl_pct = (total_pnl / starting * 100.0) if starting > 0 else 0.0
        win_rate = (len(wins) / len(pnls) * 100.0) if pnls else 0.0
        return {
            "starting_balance_usd": round(starting, 2),
            "realized_balance_usd": round(realized, 2),
            "equity_usd": round(acc.equityUsd, 2),
            "unrealized_pnl_usd": round(unrealized, 2),
            "realized_pnl_usd": round(realized_pnl, 2),
            "total_pnl_usd": round(total_pnl, 2),
            "total_pnl_pct": round(total_pnl_pct, 2),
            "open_positions": len(acc.positions),
            "closed_trades": len(pnls),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate_pct": round(win_rate, 1),
            "profit_factor": pf,
        }

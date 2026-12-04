"""SQLite-backed Paper Portfolio & P/L Tracker for Dry-Run / Hyperliquid Paper Trading.

Tracks simulated balance, open positions, intracycle SL/TP triggers, taker fees,
realized/unrealized P/L, Win Rate, and Profit Factor across `--loop` restarts.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from autotrader.schemas import AccountState, Position, RecentTrade

DEFAULT_PAPER_DB = Path(__file__).resolve().parent.parent / "data" / "paper_portfolio.db"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class PaperPortfolio:
    """Persistent simulated perpetuals portfolio stored in SQLite."""

    def __init__(
        self,
        db_path: str | Path = DEFAULT_PAPER_DB,
        *,
        starting_balance_usd: float = 100.0,
        taker_fee_pct: float = 0.035,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.taker_fee_pct = taker_fee_pct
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
                    reason TEXT NOT NULL DEFAULT ''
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
                    reason TEXT NOT NULL DEFAULT ''
                );
                """
            )
            row = conn.execute("SELECT id FROM paper_account WHERE id = 1").fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO paper_account (id, starting_balance_usd, realized_balance_usd, updated_at) "
                    "VALUES (1, ?, ?, ?)",
                    (float(starting_balance_usd), float(starting_balance_usd), _utc_now()),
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
        if side == "long":
            sl_px = entry_px * (1.0 - stop_loss_pct / 100.0)
            tp_px = entry_px * (1.0 + take_profit_pct / 100.0) if take_profit_pct else None
        else:
            sl_px = entry_px * (1.0 + stop_loss_pct / 100.0)
            tp_px = entry_px * (1.0 - take_profit_pct / 100.0) if take_profit_pct else None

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
                    stop_loss_px, take_profit_px, stop_loss_pct, take_profit_pct, opened_at, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    coin,
                    side,
                    round(size_usd, 2),
                    round(margin_usd, 4),
                    int(leverage),
                    float(entry_px),
                    float(entry_px),
                    float(sl_px),
                    float(tp_px) if tp_px is not None else None,
                    float(stop_loss_pct),
                    float(take_profit_pct) if take_profit_pct is not None else None,
                    now,
                    reason[:300],
                ),
            )
        return {
            "ok": True,
            "paper": True,
            "tool": "open_position",
            "coin": coin,
            "side": side,
            "entryPx": entry_px,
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
    ) -> dict[str, Any]:
        frac = max(0.1, min(1.0, float(fraction)))
        with self._connect() as conn:
            pos = conn.execute("SELECT * FROM paper_positions WHERE coin = ?", (coin,)).fetchone()
            if pos is None:
                return {"ok": False, "error": "position_not_found", "coin": coin}

            entry_px = float(pos["entry_px"])
            px = exit_px if exit_px > 0 else float(pos["mark_px"])
            size_closed = float(pos["size_usd"]) * frac
            margin_closed = float(pos["margin_usd"]) * frac
            side = pos["side"]

            raw_pnl = (
                ((px - entry_px) / entry_px) * size_closed
                if side == "long"
                else ((entry_px - px) / entry_px) * size_closed
            )
            close_fee = size_closed * (self.taker_fee_pct / 100.0)
            net_pnl = raw_pnl - close_fee
            roe_pct = (net_pnl / margin_closed * 100.0) if margin_closed > 0 else 0.0

            _, realized = self._get_balances(conn)
            now = _utc_now()
            conn.execute(
                "UPDATE paper_account SET realized_balance_usd = ?, updated_at = ? WHERE id = 1",
                (realized + net_pnl, now),
            )
            conn.execute(
                """
                INSERT INTO paper_trades (
                    coin, side, leverage, size_usd, margin_usd, entry_px, exit_px,
                    pnl_usd, roe_pct, fee_usd, closed_by, opened_at, closed_at, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    round(close_fee, 4),
                    closed_by,
                    pos["opened_at"],
                    now,
                    reason[:300],
                ),
            )
            if frac >= 0.999:
                conn.execute("DELETE FROM paper_positions WHERE coin = ?", (coin,))
            else:
                conn.execute(
                    "UPDATE paper_positions SET size_usd = ?, margin_usd = ?, mark_px = ? WHERE coin = ?",
                    (
                        round(float(pos["size_usd"]) - size_closed, 2),
                        round(float(pos["margin_usd"]) - margin_closed, 4),
                        px,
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

            hit: tuple[float, str] | None = None
            if side == "long":
                if px <= sl_px:
                    hit = (sl_px, "SL")
                elif tp_px is not None and px >= tp_px:
                    hit = (tp_px, "TP")
            else:
                if px >= sl_px:
                    hit = (sl_px, "SL")
                elif tp_px is not None and px <= tp_px:
                    hit = (tp_px, "TP")

            if hit is not None:
                res = self.close_position(
                    coin=coin,
                    exit_px=hit[0],
                    fraction=1.0,
                    closed_by=hit[1],
                    reason=f"Auto-closed on {hit[1]} (mark=${px:.4f})",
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
        pnl_24h = sum(float(t["pnl_usd"]) for t in trade_rows)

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

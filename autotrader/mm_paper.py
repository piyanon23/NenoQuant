"""Paper market maker driven by Hyperliquid public L2 snapshots."""
from __future__ import annotations

import argparse
import csv
import fcntl
import json
import math
import shutil
import sqlite3
import statistics
import sys
import time
import urllib.error
import urllib.request
from collections import deque
from contextlib import closing, nullcontext
from dataclasses import astuple, dataclass, fields
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from typing import Callable, Literal, TextIO
from uuid import uuid4

from autotrader.hyperliquid_client import HYPERLIQUID_INFO_URL
from autotrader.mcp_client import _ssl_context

DEFAULT_CSV_PATH = Path("logs/mm_fills.csv")
LEVERAGED_CSV_PATH = Path("logs/mm_leveraged_fills.csv")
LEVERAGED_POSITIONS_PATH = Path("logs/mm_leveraged_positions.csv")
_BPS = 10_000.0
_MAX_HALF_SPREAD_BPS = 4_999.0
Side = Literal["buy", "sell"]


def normalize_coin(coin: str) -> str:
    """Match MarketMakerConfig's coin normalization so path scoping is stable."""
    coin = coin.strip()
    namespace, separator, symbol = coin.rpartition(":")
    return namespace + separator + symbol.upper()


def coin_scoped_path(base: Path, coin: str) -> Path:
    """Return a per-coin state/lock path while preserving the legacy BTC path.

    BTC keeps the exact path it has always used. Other coins get a reversible
    symbol suffix before the file extension so that two different coin names
    can never share one SQLite state row (or one runner lock), even when the
    caller passes a single `--state-db`/`--lock-path` for several processes.
    """
    coin = normalize_coin(coin)
    if not coin or not all(c.isascii() and (c.isalnum() or c in ":_-") for c in coin):
        raise ValueError(
            f"Invalid coin {coin!r}: use a Hyperliquid perpetual name "
            "such as BTC or xyz:XYZ."
        )
    if coin == "BTC":
        return base
    # Reversible encoding: ':' -> '_c' and literal '_' -> '__'. A plain
    # '-' replacement would make XYZ:ABC and XYZ-ABC collide on one file.
    safe = coin.replace("_", "__").replace(":", "_c")
    suffix = f".{safe}"
    if base.stem.upper().endswith((suffix.upper(), f"_{safe.upper()}")):
        return base
    return base.with_name(f"{base.stem}{suffix}{base.suffix}")


@dataclass(frozen=True)
class MarketMakerConfig:
    coin: str = "BTC"
    order_usd: float = 25.0
    base_spread_bps: float = 10.0  # Half-spread.
    max_inventory_usd: float = 100.0
    interval_sec: float = 3.0
    maker_fee_bps: float = 1.5
    equity: float = 100.0
    csv_path: Path = DEFAULT_CSV_PATH
    position_events_csv: Path | None = None
    leverage: int = 1
    maintenance_margin_pct: float = 1.25  # Hyperliquid BTC, lowest notional tier.
    liquidation_taker_fee_bps: float = 4.5
    state_db: Path | None = None
    lock_path: Path | None = None
    max_book_age_ms: int = 15_000
    max_drawdown_stop_pct: float | None = None
    bootstrap_from_csv: bool = True

    def __post_init__(self) -> None:
        coin = self.coin.strip()
        namespace, separator, symbol = coin.rpartition(":")
        if not symbol or not all(c.isascii() and (c.isalnum() or c in ":_-") for c in coin):
            raise ValueError("Coin must be a Hyperliquid perpetual symbol (e.g. BTC or xyz:XYZ).")
        object.__setattr__(self, "coin", namespace + separator + symbol.upper())
        for name in ("order_usd", "base_spread_bps", "max_inventory_usd", "interval_sec", "equity"):
            value = getattr(self, name)
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be finite and greater than zero.")
        if self.base_spread_bps > _MAX_HALF_SPREAD_BPS:
            raise ValueError(f"base_spread_bps must be at most {_MAX_HALF_SPREAD_BPS:g}.")
        if not math.isfinite(self.maker_fee_bps) or self.maker_fee_bps < 0:
            raise ValueError("maker_fee_bps must be finite and non-negative.")
        if not isinstance(self.leverage, int) or not 1 <= self.leverage <= 40:
            raise ValueError("leverage must be an integer from 1 to 40.")
        if self.leverage > 1 and (self.coin != "BTC" or self.max_inventory_usd > 150_000_000):
            raise ValueError("Leveraged paper mode uses the lowest BTC margin tier.")
        if not 0 < self.maintenance_margin_pct < 100 / self.leverage:
            raise ValueError("Maintenance margin must be positive and less than initial margin.")
        if not math.isfinite(self.liquidation_taker_fee_bps) or self.liquidation_taker_fee_bps < 0:
            raise ValueError("Liquidation taker fee must be finite and non-negative.")
        if self.position_events_csv is not None:
            events_path = self.position_events_csv.resolve()
            fill_path = self.csv_path.resolve()
            if (events_path == fill_path or
                    (events_path.exists() and fill_path.exists() and events_path.samefile(fill_path))):
                raise ValueError("Position events and fills must use separate CSV files.")


@dataclass(frozen=True)
class BookTop:
    bid: float
    ask: float
    bid_qty: float
    ask_qty: float
    timestamp_ms: int | None = None
    mark_price: float | None = None

    def __post_init__(self) -> None:
        if any(not math.isfinite(value) or value <= 0 for value in
               (self.bid, self.ask, self.bid_qty, self.ask_qty)) or self.bid >= self.ask:
            raise ValueError("Expected a positive, uncrossed two-sided order book.")
        if self.mark_price is not None and (not math.isfinite(self.mark_price) or self.mark_price <= 0):
            raise ValueError("Expected a positive perpetual mark price.")

    @property
    def mid(self) -> float:
        return self.bid + (self.ask - self.bid) / 2


def _fetch_public_info(payload: dict) -> object:
    request = urllib.request.Request(
        HYPERLIQUID_INFO_URL,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5.0, context=_ssl_context()) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise


def fetch_book(coin: str) -> BookTop:
    """Read prices and sizes from the public Hyperliquid Info endpoint."""
    raw = _fetch_public_info({"type": "l2Book", "coin": coin})
    try:
        bids, asks = raw["levels"]
        bid, ask = bids[0], asks[0]
        return BookTop(float(bid["px"]), float(ask["px"]), float(bid["sz"]),
                       float(ask["sz"]), int(raw["time"]))
    except (KeyError, IndexError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"No usable L2 book for {coin}") from exc


def fetch_leveraged_book(coin: str) -> BookTop:
    book = fetch_book(coin)
    try:
        meta, contexts = _fetch_public_info({"type": "metaAndAssetCtxs"})
        index = next(i for i, asset in enumerate(meta["universe"]) if asset["name"] == coin)
        mark_price = float(contexts[index]["markPx"])
        return BookTop(book.bid, book.ask, book.bid_qty, book.ask_qty, book.timestamp_ms, mark_price)
    except (KeyError, IndexError, TypeError, ValueError, StopIteration, OverflowError) as exc:
        raise ValueError(f"No usable perpetual mark price for {coin}") from exc


def fetch_funding_history(coin: str, start_ms: int, end_ms: int) -> list[tuple[int, float]]:
    """Read settled perpetual funding rates for `coin` in (start_ms, end_ms]."""
    raw = _fetch_public_info(
        {"type": "fundingHistory", "coin": coin, "startTime": int(start_ms) + 1, "endTime": int(end_ms)}
    )
    if not isinstance(raw, list):
        raise ValueError(f"Unexpected fundingHistory response for {coin}")
    unique: dict[int, float] = {}
    for row in raw:
        stamp = int(row["time"])
        rate = float(row["fundingRate"])
        if start_ms < stamp <= end_ms and math.isfinite(rate):
            unique[stamp] = rate
    return sorted(unique.items())


@dataclass(frozen=True)
class Quote:
    price: float
    qty: float
    spread_bps: float


@dataclass(frozen=True)
class Fill:
    timestamp: str
    coin: str
    side: Side
    price: float
    qty: float
    notional_usd: float
    fee_usd: float
    spread_bps: float
    inventory_after: float
    inventory_usd_after: float
    realized_pnl_usd: float
    unrealized_pnl_usd: float
    total_pnl_usd: float
    max_drawdown_pct: float


CSV_COLUMNS = tuple(field.name for field in fields(Fill))
POSITION_EVENT_COLUMNS = (
    "timestamp", "session_id", "fill_number", "coin", "position_side", "action", "price", "qty",
    "fee_usd", "gross_realized_pnl_usd", "net_realized_delta_usd", "inventory_after",
)
LEVERAGED_EVENT_COLUMNS = (
    "leverage", "mark_price", "equity_after_fill_usd", "initial_margin_after_fill_usd",
    "maintenance_margin_after_fill_usd", "free_margin_after_fill_usd", "max_drawdown_pct",
)


def _append_fill(path: Path, fill: Fill) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", newline="", encoding="utf-8") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        writer = csv.writer(stream)
        if stream.seek(0, 2) == 0:
            writer.writerow(CSV_COLUMNS)
        writer.writerow(astuple(fill))


def recent_fills(path: Path = DEFAULT_CSV_PATH, limit: int = 10) -> list[dict[str, str]]:
    """Return the most recent logged fill snapshots, newest first."""
    try:
        with path.open(newline="", encoding="utf-8") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            rows = csv.DictReader(stream)
            if rows.fieldnames is None:
                return []
            if tuple(rows.fieldnames) != CSV_COLUMNS:
                raise ValueError("Unexpected market maker CSV header.")
            return list(reversed(deque(rows, maxlen=limit)))
    except FileNotFoundError:
        return []


def _append_position_events(
    path: Path, fill: Fill, session_id: str, fill_number: int,
    previous: float, matched: float, gross_pnl: float,
    *, liquidated: bool = False, margin_snapshot: tuple = (),
) -> None:
    prefix = (fill.timestamp, session_id, fill_number, fill.coin)
    rows = []
    close_fee = fill.fee_usd * (matched / fill.qty)
    if matched:
        position_side = "LONG" if previous > 0 else "SHORT"
        before_new_position = previous - matched if previous > 0 else previous + matched
        action = "LIQUIDATION" if liquidated else ("REDUCE" if before_new_position else "CLOSE")
        rows.append((*prefix, position_side, action, fill.price, matched, close_fee,
                     gross_pnl, gross_pnl - close_fee, before_new_position, *margin_snapshot))
    opening_qty = fill.qty - matched
    if opening_qty > 0:
        position_side = "LONG" if fill.side == "buy" else "SHORT"
        action = "OPEN" if matched or not previous else "ADD"
        open_fee = fill.fee_usd - close_fee
        rows.append((*prefix, position_side, action, fill.price, opening_qty, open_fee,
                     0.0, -open_fee, fill.inventory_after, *margin_snapshot))

    columns = POSITION_EVENT_COLUMNS + LEVERAGED_EVENT_COLUMNS if margin_snapshot else POSITION_EVENT_COLUMNS
    _write_position_events(path, columns, rows)


def _write_position_events(path: Path, columns: tuple[str, ...], rows: list[tuple]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", newline="", encoding="utf-8") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0)
        header = next(csv.reader(stream), None)
        if header is not None and tuple(header) != columns:
            raise ValueError("Unexpected position events CSV header.")
        stream.seek(0, 2)
        writer = csv.writer(stream)
        if header is None:
            writer.writerow(columns)
        writer.writerows(rows)
        stream.flush()


def _parse_iso_ms(value: str) -> int:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def reconstruct_state_from_csv(
    *,
    coin: str,
    starting_equity: float,
    fills_csv: Path | None = None,
    position_events_csv: Path | None = None,
) -> dict[str, object] | None:
    """Reconstruct verified Market Maker state from legacy CSVs (supports partial fills & reversals).

    Prefers `position_events_csv` (scoped to the latest `session_id` for `coin`),
    and falls back to `fills_csv`. Fails closed with ValueError if reconstructed
    inventory, realized P/L, or average_entry-implied equity disagrees with the CSV.
    """
    pos_rows: list[dict[str, str]] = []
    if position_events_csv is not None and position_events_csv.exists():
        with position_events_csv.open(newline="", encoding="utf-8") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            all_rows = [r for r in csv.DictReader(stream) if r.get("coin") == coin]
        if all_rows:
            latest_session = all_rows[-1]["session_id"]
            pos_rows = [r for r in all_rows if r["session_id"] == latest_session]

    fill_rows: list[dict[str, str]] = []
    if fills_csv is not None and fills_csv.exists():
        with fills_csv.open(newline="", encoding="utf-8") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            fill_rows = [r for r in csv.DictReader(stream) if r.get("coin") == coin]

    if not pos_rows and not fill_rows:
        return None

    inv = 0.0
    avg_entry = 0.0
    realized = 0.0
    matched_gross = 0.0
    matched_notional = 0.0
    buy_fills = 0
    sell_fills = 0
    peak_equity = float(starting_equity)
    max_dd = 0.0
    liquidated = False
    session_id = ""
    last_ts_ms = 0
    last_mark = 0.0

    if pos_rows:
        session_id = pos_rows[-1]["session_id"]
        seen_fill_sides: dict[str, int] = {}
        for row in pos_rows:
            action = row["action"]
            pos_side = row["position_side"]
            price = float(row["price"])
            qty = float(row["qty"])
            fee = float(row["fee_usd"])
            # LONG OPEN/ADD or SHORT REDUCE/CLOSE/LIQUIDATION => buy (+1); opposite => sell (-1)
            is_buy = (pos_side == "LONG" and action in ("OPEN", "ADD")) or (
                pos_side == "SHORT" and action in ("REDUCE", "CLOSE", "LIQUIDATION")
            )
            direction = 1 if is_buy else -1
            prev = inv
            inv += direction * qty
            if abs(inv) < 1e-12:
                inv = 0.0
            if direction * prev < 0:
                matched = min(abs(prev), qty)
                gross = (avg_entry - price) * direction * matched
                realized += gross
                matched_gross += gross
                matched_notional += avg_entry * matched
                if inv == 0.0 or direction * inv > 0:
                    avg_entry = price if inv else 0.0
            else:
                avg_entry = (abs(prev) * avg_entry + qty * price) / abs(inv) if inv else 0.0
            realized -= fee
            if action == "LIQUIDATION":
                liquidated = True
            fnum = row.get("fill_number", "")
            if fnum and fnum not in seen_fill_sides:
                seen_fill_sides[fnum] = direction
                if direction == 1:
                    buy_fills += 1
                else:
                    sell_fills += 1
            if row.get("mark_price"):
                last_mark = float(row["mark_price"])
            if row.get("equity_after_fill_usd"):
                peak_equity = max(peak_equity, float(row["equity_after_fill_usd"]))
            if row.get("max_drawdown_pct"):
                max_dd = max(max_dd, float(row["max_drawdown_pct"]))
            last_ts_ms = max(last_ts_ms, _parse_iso_ms(row["timestamp"]))

        last = pos_rows[-1]
        expected_inv = float(last["inventory_after"])
        expected_realized = sum(float(r["net_realized_delta_usd"]) for r in pos_rows)
        if not math.isclose(inv, expected_inv, rel_tol=1e-7, abs_tol=1e-9):
            raise ValueError(f"Legacy CSV inventory mismatch: reconstructed={inv} csv={expected_inv}")
        if not math.isclose(realized, expected_realized, rel_tol=1e-6, abs_tol=1e-4):
            raise ValueError(f"Legacy CSV realized P/L mismatch: reconstructed={realized} csv={expected_realized}")
        if last.get("equity_after_fill_usd") and last_mark > 0:
            expected_eq = float(last["equity_after_fill_usd"])
            implied_eq = starting_equity + realized + inv * (last_mark - avg_entry)
            if not math.isclose(implied_eq, expected_eq, rel_tol=1e-5, abs_tol=1e-3):
                raise ValueError(
                    f"Legacy CSV equity/average_entry mismatch: implied={implied_eq:.6f} csv={expected_eq:.6f}"
                )
    else:
        session_id = uuid4().hex
        for row in fill_rows:
            direction = 1 if row["side"] == "buy" else -1
            price = float(row["price"])
            qty = float(row["qty"])
            fee = float(row["fee_usd"])
            prev = inv
            inv += direction * qty
            if abs(inv) < 1e-12:
                inv = 0.0
            if direction * prev < 0:
                matched = min(abs(prev), qty)
                gross = (avg_entry - price) * direction * matched
                realized += gross
                matched_gross += gross
                matched_notional += avg_entry * matched
                if inv == 0.0 or direction * inv > 0:
                    avg_entry = price if inv else 0.0
            else:
                avg_entry = (abs(prev) * avg_entry + qty * price) / abs(inv) if inv else 0.0
            realized -= fee
            if direction == 1:
                buy_fills += 1
            else:
                sell_fills += 1
            eq = starting_equity + float(row["total_pnl_usd"])
            peak_equity = max(peak_equity, eq)
            max_dd = max(max_dd, float(row["max_drawdown_pct"]))
            last_ts_ms = max(last_ts_ms, _parse_iso_ms(row["timestamp"]))
            if abs(inv) > 1e-12:
                last_mark = abs(float(row["inventory_usd_after"]) / inv)
            else:
                last_mark = price

        last = fill_rows[-1]
        expected_inv = float(last["inventory_after"])
        expected_realized = float(last["realized_pnl_usd"])
        if not math.isclose(inv, expected_inv, rel_tol=1e-7, abs_tol=1e-9):
            raise ValueError(f"Legacy fills CSV inventory mismatch: reconstructed={inv} csv={expected_inv}")
        if not math.isclose(realized, expected_realized, rel_tol=1e-6, abs_tol=1e-4):
            raise ValueError(f"Legacy fills CSV realized P/L mismatch: reconstructed={realized} csv={expected_realized}")
        expected_upnl = float(last["unrealized_pnl_usd"])
        implied_upnl = inv * (last_mark - avg_entry) if abs(inv) > 1e-12 else 0.0
        if not math.isclose(implied_upnl, expected_upnl, rel_tol=1e-5, abs_tol=1e-3):
            raise ValueError(
                f"Legacy fills CSV unrealized/average_entry mismatch: implied={implied_upnl:.6f} csv={expected_upnl:.6f}"
            )

    return {
        "session_id": session_id,
        "inventory": inv,
        "average_entry": avg_entry,
        "liquidated": liquidated,
        "realized_pnl_usd": realized,
        "funding_pnl_usd": 0.0,
        "peak_equity_usd": peak_equity,
        "max_drawdown_pct": max_dd,
        "buy_fills": buy_fills,
        "sell_fills": sell_fills,
        "matched_gross_pnl": matched_gross,
        "matched_entry_notional": matched_notional,
        "last_book_ts_ms": last_ts_ms,
        "last_funding_ms": last_ts_ms,
        "last_valuation_price": last_mark,
    }


class PaperMarketMaker:
    """Single-session or SQLite-backed simulator with weighted-average accounting and funding."""

    def __init__(self, config: MarketMakerConfig) -> None:
        self.config = config
        self.session_id = uuid4().hex if (config.position_events_csv is not None or config.state_db is not None) else ""
        self.book: BookTop | None = None
        self.bid_quote: Quote | None = None
        self.ask_quote: Quote | None = None
        self.inventory = 0.0
        self.average_entry = 0.0
        self.liquidated = False
        self.halted = False
        self.realized_pnl_usd = 0.0
        self.funding_pnl_usd = 0.0
        self.peak_equity_usd = config.equity
        self.max_drawdown_pct = 0.0
        self.buy_fills = 0
        self.sell_fills = 0
        self.volatility_bps = 0.0
        self.spread_bps = 2 * config.base_spread_bps
        self._returns: deque[float] = deque(maxlen=30)
        self._previous_mid: float | None = None
        self._matched_gross_pnl = 0.0
        self._matched_entry_notional = 0.0
        self._last_book_ts_ms: int | None = None
        self._last_funding_ms: int = 0
        self._last_valuation_price: float = 0.0
        self._inventory_history: list[tuple[int, float]] = []
        self._pending_inventory_history: list[tuple[int, float]] = []
        if config.state_db is not None:
            self._init_state_db(config.state_db)
            self._load_state(config.state_db)

    @staticmethod
    def _init_state_db(path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS mm_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    session_id TEXT NOT NULL,
                    coin TEXT NOT NULL,
                    starting_equity_usd REAL NOT NULL,
                    inventory REAL NOT NULL,
                    average_entry REAL NOT NULL,
                    liquidated INTEGER NOT NULL,
                    halted INTEGER NOT NULL DEFAULT 0,
                    realized_pnl_usd REAL NOT NULL,
                    funding_pnl_usd REAL NOT NULL DEFAULT 0.0,
                    unrealized_pnl_usd REAL NOT NULL DEFAULT 0.0,
                    equity_usd REAL NOT NULL,
                    peak_equity_usd REAL NOT NULL,
                    max_drawdown_pct REAL NOT NULL,
                    buy_fills INTEGER NOT NULL,
                    sell_fills INTEGER NOT NULL,
                    matched_gross_pnl REAL NOT NULL,
                    matched_entry_notional REAL NOT NULL,
                    last_book_ts_ms INTEGER,
                    last_funding_ms INTEGER NOT NULL DEFAULT 0,
                    last_valuation_price REAL NOT NULL DEFAULT 0.0,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS mm_inventory_history (book_time_ms INTEGER PRIMARY KEY, inventory REAL NOT NULL)"
            )

    def _load_state(self, path: Path) -> None:
        with closing(sqlite3.connect(path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM mm_state WHERE id = 1").fetchone()
            history = []
            # Never read another coin's inventory history: funding at a
            # settlement timestamp is charged against the inventory held at
            # that time, so mixing histories silently moves P/L between coins.
            if row is not None and row["coin"] == self.config.coin:
                history = [
                    (int(item[0]), float(item[1])) for item in conn.execute(
                        "SELECT book_time_ms, inventory FROM mm_inventory_history ORDER BY book_time_ms"
                    )
                ]
        if row is not None and row["coin"] != self.config.coin:
            raise ValueError(
                f"State DB {path} belongs to {row['coin']}, not {self.config.coin}. "
                "Use one state DB per coin, e.g. "
                f"{coin_scoped_path(path, self.config.coin)}."
            )
        self._inventory_history = history
        if row is not None:
            self.session_id = str(row["session_id"])
            self.inventory = float(row["inventory"])
            self.average_entry = float(row["average_entry"])
            self.liquidated = bool(row["liquidated"])
            self.halted = bool(row["halted"])
            self.realized_pnl_usd = float(row["realized_pnl_usd"])
            self.funding_pnl_usd = float(row["funding_pnl_usd"])
            self.peak_equity_usd = float(row["peak_equity_usd"])
            self.max_drawdown_pct = float(row["max_drawdown_pct"])
            self.buy_fills = int(row["buy_fills"])
            self.sell_fills = int(row["sell_fills"])
            self._matched_gross_pnl = float(row["matched_gross_pnl"])
            self._matched_entry_notional = float(row["matched_entry_notional"])
            self._last_book_ts_ms = int(row["last_book_ts_ms"]) if row["last_book_ts_ms"] is not None else None
            self._last_funding_ms = int(row["last_funding_ms"] or 0)
            self._last_valuation_price = float(row["last_valuation_price"] or 0.0)
            if not self._inventory_history and self._last_book_ts_ms is not None:
                item = (self._last_book_ts_ms, self.inventory)
                self._inventory_history.append(item)
                self._pending_inventory_history.append(item)
            return

        if self.config.bootstrap_from_csv:
            migrated = reconstruct_state_from_csv(
                coin=self.config.coin,
                starting_equity=self.config.equity,
                fills_csv=Path(self.config.csv_path),
                position_events_csv=self.config.position_events_csv,
            )
            if migrated is not None:
                self.session_id = str(migrated["session_id"])
                self.inventory = float(migrated["inventory"])
                self.average_entry = float(migrated["average_entry"])
                self.liquidated = bool(migrated["liquidated"])
                self.realized_pnl_usd = float(migrated["realized_pnl_usd"])
                self.funding_pnl_usd = float(migrated["funding_pnl_usd"])
                self.peak_equity_usd = float(migrated["peak_equity_usd"])
                self.max_drawdown_pct = float(migrated["max_drawdown_pct"])
                self.buy_fills = int(migrated["buy_fills"])
                self.sell_fills = int(migrated["sell_fills"])
                self._matched_gross_pnl = float(migrated["matched_gross_pnl"])
                self._matched_entry_notional = float(migrated["matched_entry_notional"])
                self._last_book_ts_ms = int(migrated["last_book_ts_ms"])
                self._last_funding_ms = int(migrated["last_funding_ms"])
                self._last_valuation_price = float(migrated["last_valuation_price"])
                item = (self._last_book_ts_ms, self.inventory)
                self._inventory_history.append(item)
                self._pending_inventory_history.append(item)
                self.save_state()

    def save_state(self) -> None:
        if self.config.state_db is None:
            return
        now = datetime.now(timezone.utc).isoformat()
        with closing(sqlite3.connect(self.config.state_db)) as conn, conn:
            conn.executemany(
                "INSERT OR REPLACE INTO mm_inventory_history VALUES (?, ?)",
                self._pending_inventory_history,
            )
            conn.execute(
                """
                INSERT INTO mm_state (
                    id, session_id, coin, starting_equity_usd, inventory, average_entry,
                    liquidated, halted, realized_pnl_usd, funding_pnl_usd, unrealized_pnl_usd,
                    equity_usd, peak_equity_usd, max_drawdown_pct, buy_fills, sell_fills,
                    matched_gross_pnl, matched_entry_notional, last_book_ts_ms, last_funding_ms,
                    last_valuation_price, updated_at
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    session_id=excluded.session_id,
                    coin=excluded.coin,
                    starting_equity_usd=excluded.starting_equity_usd,
                    inventory=excluded.inventory,
                    average_entry=excluded.average_entry,
                    liquidated=excluded.liquidated,
                    halted=excluded.halted,
                    realized_pnl_usd=excluded.realized_pnl_usd,
                    funding_pnl_usd=excluded.funding_pnl_usd,
                    unrealized_pnl_usd=excluded.unrealized_pnl_usd,
                    equity_usd=excluded.equity_usd,
                    peak_equity_usd=excluded.peak_equity_usd,
                    max_drawdown_pct=excluded.max_drawdown_pct,
                    buy_fills=excluded.buy_fills,
                    sell_fills=excluded.sell_fills,
                    matched_gross_pnl=excluded.matched_gross_pnl,
                    matched_entry_notional=excluded.matched_entry_notional,
                    last_book_ts_ms=excluded.last_book_ts_ms,
                    last_funding_ms=excluded.last_funding_ms,
                    last_valuation_price=excluded.last_valuation_price,
                    updated_at=excluded.updated_at
                """,
                (
                    self.session_id,
                    self.config.coin,
                    self.config.equity,
                    self.inventory,
                    self.average_entry,
                    int(self.liquidated),
                    int(self.halted),
                    self.realized_pnl_usd,
                    self.funding_pnl_usd,
                    self.unrealized_pnl_usd,
                    self.equity_usd,
                    self.peak_equity_usd,
                    self.max_drawdown_pct,
                    self.buy_fills,
                    self.sell_fills,
                    self._matched_gross_pnl,
                    self._matched_entry_notional,
                    self._last_book_ts_ms,
                    self._last_funding_ms,
                    self.valuation_price or self._last_valuation_price,
                    now,
                ),
            )
        self._pending_inventory_history.clear()

    @property
    def valuation_price(self) -> float:
        if self.book is None:
            return self._last_valuation_price
        if self.config.leverage > 1 and self.book.mark_price is not None:
            return self.book.mark_price
        return self.book.mid

    @property
    def inventory_usd(self) -> float:
        return self.inventory * self.valuation_price

    @property
    def unrealized_pnl_usd(self) -> float:
        px = self.valuation_price
        return self.inventory * (px - self.average_entry) if px > 0 and self.inventory else 0.0

    @property
    def total_pnl_usd(self) -> float:
        return self.realized_pnl_usd + self.unrealized_pnl_usd

    @property
    def equity_usd(self) -> float:
        return self.config.equity + self.total_pnl_usd

    @property
    def initial_margin_usd(self) -> float:
        return abs(self.inventory_usd) / self.config.leverage

    @property
    def maintenance_margin_usd(self) -> float:
        return abs(self.inventory_usd) * self.config.maintenance_margin_pct / 100

    @property
    def free_margin_usd(self) -> float:
        return max(0.0, self.equity_usd - self.initial_margin_usd)

    @property
    def avg_spread_captured_bps(self) -> float:
        """Gross round-trip price edge per dollar of matched entry notional."""
        if self._matched_entry_notional:
            return self._matched_gross_pnl / self._matched_entry_notional * _BPS
        return 0.0

    def cancel_quotes(self) -> None:
        self.bid_quote = self.ask_quote = None
        self._previous_mid = None

    def _observe_book(self, book: BookTop) -> bool:
        previous_time = self.book.timestamp_ms if self.book and self.book.timestamp_ms is not None else self._last_book_ts_ms
        if previous_time is not None and book.timestamp_ms is not None:
            if book.timestamp_ms <= previous_time:
                return False

        self.book = book
        if book.timestamp_ms is not None:
            self._last_book_ts_ms = book.timestamp_ms
        self._last_valuation_price = self.valuation_price
        if self._previous_mid is not None:
            self._returns.append(book.mid / self._previous_mid - 1)
        self._previous_mid = book.mid
        self.volatility_bps = statistics.pstdev(self._returns) * _BPS if len(self._returns) >= 2 else 0.0
        return True

    def apply_funding(self, funding_events: list[tuple[int, float]], mark_price: float | None = None) -> float:
        """Apply settled perpetual funding payments to realized PnL and check liquidation."""
        if self.liquidated:
            if funding_events:
                self._last_funding_ms = max(self._last_funding_ms, max(ts for ts, _ in funding_events))
            return 0.0
        px = mark_price if (mark_price is not None and mark_price > 0) else self.valuation_price
        if px <= 0:
            return 0.0
        total_delta = 0.0
        for stamp, rate in sorted(funding_events):
            if stamp <= self._last_funding_ms or not math.isfinite(rate):
                continue
            inventory_at_settlement = next(
                (inventory for fill_time, inventory in reversed(self._inventory_history)
                 if fill_time <= stamp),
                0.0,
            )
            payment = -inventory_at_settlement * px * rate
            self.realized_pnl_usd += payment
            self.funding_pnl_usd += payment
            total_delta += payment
            self._last_funding_ms = stamp
        if total_delta != 0.0:
            self._update_drawdown()
            if (
                self.config.max_drawdown_stop_pct is not None
                and self.max_drawdown_pct >= self.config.max_drawdown_stop_pct
            ):
                self.halted = True
                self.cancel_quotes()
            if self.book is not None:
                self._liquidate_if_needed(self.book)
            self.save_state()
        return total_delta

    def quotes_for_position(self, book: BookTop, inventory: float) -> tuple[Quote | None, Quote | None]:
        """Quote against observed inventory without simulating fills or accounting."""
        if not self._observe_book(book):
            return None, None
        self.inventory = inventory
        self._refresh_quotes(book.mid)
        return self.bid_quote, self.ask_quote

    def on_book(self, book: BookTop) -> Fill | None:
        """Test resting quotes against a fresh book before replacing them."""
        if self.liquidated:
            return None
        if self.config.leverage > 1 and book.mark_price is None:
            raise ValueError("Leveraged paper mode requires a perpetual mark price.")
        if not self._observe_book(book):
            return None

        forced_close = self._liquidate_if_needed(book)
        if forced_close is not None:
            self.save_state()
            return forced_close
        fill = None
        if self.bid_quote and book.ask <= self.bid_quote.price:
            fill = self._fill("buy", self.bid_quote, book.ask_qty, book.mid)
        elif self.ask_quote and book.bid >= self.ask_quote.price:
            fill = self._fill("sell", self.ask_quote, book.bid_qty, book.mid)
        if fill is None:
            self._update_drawdown()
        else:
            forced_close = self._liquidate_if_needed(book)
            if forced_close is not None:
                self.save_state()
                return forced_close
        if self.config.max_drawdown_stop_pct is not None and self.max_drawdown_pct >= self.config.max_drawdown_stop_pct:
            self.halted = True
        if self.halted:
            self.cancel_quotes()
        else:
            self._refresh_quotes(book.mid)
        self.save_state()
        return fill

    def _liquidate_if_needed(self, book: BookTop) -> Fill | None:
        if (self.config.leverage == 1 or not self.inventory
                or self.equity_usd > self.maintenance_margin_usd):
            return None
        self.liquidated = True
        self._update_drawdown()
        side = "sell" if self.inventory > 0 else "buy"
        price = book.bid if side == "sell" else book.ask
        self.cancel_quotes()
        return self._record_fill(side, price, abs(self.inventory), self.spread_bps, liquidated=True)

    def _capacity(self, direction: int, mid: float, price: float) -> float:
        mark = self.valuation_price if self.config.leverage > 1 else mid
        cap_qty = self.config.max_inventory_usd / mark
        remaining = cap_qty - direction * self.inventory
        if self.config.leverage > 1:
            # A reduction stays possible below initial margin. A new exposure must
            # reserve initial margin, fees and any adverse difference to the mark.
            reducible = max(0.0, -direction * self.inventory)
            unit_margin = mark / self.config.leverage
            fee_per_unit = price * self.config.maker_fee_bps / _BPS
            adverse_mark = max(0.0, direction * (price - mark))
            required_per_unit = unit_margin + fee_per_unit + adverse_mark
            budget = self.equity_usd - direction * self.inventory * unit_margin
            remaining = min(remaining, max(reducible, budget / required_per_unit))
        # Suppress floating-point residues at the cap.
        return remaining if remaining > cap_qty * 1e-12 else 0.0

    def _refresh_quotes(self, mid: float) -> None:
        half_spread_bps = min(_MAX_HALF_SPREAD_BPS, self.config.base_spread_bps + self.volatility_bps)
        inventory_ratio = max(-1.0, min(1.0, self.inventory_usd / self.config.max_inventory_usd))
        half_spread = mid * half_spread_bps / _BPS
        center = mid - half_spread * 0.75 * inventory_ratio
        self.spread_bps = 2 * half_spread_bps
        self.bid_quote = self._quote(center - half_spread, 1, mid)
        self.ask_quote = self._quote(center + half_spread, -1, mid)

    def _quote(self, price: float, direction: int, mid: float) -> Quote | None:
        qty = min(self.config.order_usd / price, self._capacity(direction, mid, price))
        return Quote(price, qty, self.spread_bps) if qty > 0 else None

    def _fill(self, side: Side, quote: Quote, depth: float, mid: float) -> Fill | None:
        direction = 1 if side == "buy" else -1
        qty = min(quote.qty, depth, self._capacity(direction, mid, quote.price))
        if qty <= 0:
            return None
        return self._record_fill(side, quote.price, qty, quote.spread_bps)

    def _record_fill(self, side: Side, price: float, qty: float, spread_bps: float,
                     *, liquidated: bool = False) -> Fill:
        direction = 1 if side == "buy" else -1
        previous = self.inventory
        matched = 0.0
        gross_pnl = 0.0
        self.inventory += direction * qty
        if direction * previous < 0:
            matched = min(abs(previous), qty)
            gross_pnl = (self.average_entry - price) * direction * matched
            self.realized_pnl_usd += gross_pnl
            self._matched_gross_pnl += gross_pnl
            self._matched_entry_notional += self.average_entry * matched
            if self.inventory == 0 or direction * self.inventory > 0:
                self.average_entry = price if self.inventory else 0.0
        else:
            self.average_entry = (abs(previous) * self.average_entry + qty * price) / abs(self.inventory)
        if previous == 0.0 and self.inventory != 0.0 and self._last_book_ts_ms is not None:
            self._last_funding_ms = max(self._last_funding_ms, self._last_book_ts_ms)

        self.buy_fills += int(side == "buy")
        self.sell_fills += int(side == "sell")
        notional = price * qty
        fee_bps = self.config.liquidation_taker_fee_bps if liquidated else self.config.maker_fee_bps
        fee = notional * fee_bps / _BPS
        self.realized_pnl_usd -= fee
        self._update_drawdown()
        fill = Fill(
            timestamp=datetime.now(timezone.utc).isoformat(), coin=self.config.coin, side=side,
            price=price, qty=qty, notional_usd=notional, fee_usd=fee, spread_bps=spread_bps,
            inventory_after=self.inventory, inventory_usd_after=self.inventory_usd,
            realized_pnl_usd=self.realized_pnl_usd, unrealized_pnl_usd=self.unrealized_pnl_usd,
            total_pnl_usd=self.total_pnl_usd, max_drawdown_pct=self.max_drawdown_pct,
        )
        _append_fill(Path(self.config.csv_path), fill)
        if self.config.position_events_csv is not None:
            margin_snapshot = ()
            if self.config.leverage > 1:
                margin_snapshot = (self.config.leverage, self.valuation_price, self.equity_usd,
                                   self.initial_margin_usd, self.maintenance_margin_usd,
                                   self.free_margin_usd, self.max_drawdown_pct)
            _append_position_events(self.config.position_events_csv, fill, self.session_id,
                                    self.buy_fills + self.sell_fills, previous, matched, gross_pnl,
                                    liquidated=liquidated, margin_snapshot=margin_snapshot)
        if self._last_book_ts_ms is not None:
            item = (self._last_book_ts_ms, self.inventory)
            self._inventory_history.append(item)
            if self.config.state_db is not None:
                self._pending_inventory_history.append(item)
        return fill

    def _update_drawdown(self) -> None:
        equity = self.equity_usd
        self.peak_equity_usd = max(self.peak_equity_usd, equity)
        drawdown = (self.peak_equity_usd - equity) / self.peak_equity_usd * 100
        self.max_drawdown_pct = max(self.max_drawdown_pct, drawdown)

    def status(self) -> str:
        mid = f"{self.book.mid:.8g}" if self.book else "—"
        bid = f"{self.bid_quote.price:.8g}" if self.bid_quote else "—"
        ask = f"{self.ask_quote.price:.8g}" if self.ask_quote else "—"
        status = (
            f"{self.config.coin} Mid {mid} | Bid/Ask {bid}/{ask} | Spread {self.spread_bps:.1f} bps "
            f"| Vol {self.volatility_bps:.1f} bps | Inv {self.inventory:+.6g} (${self.inventory_usd:+.2f}) "
            f"| Fills B/S {self.buy_fills}/{self.sell_fills} | Net PnL ${self.total_pnl_usd:+.4f} "
            f"| Max DD {self.max_drawdown_pct:.3f}%"
        )
        if self.config.leverage > 1:
            status += (f" | {self.config.leverage}x | Mark {self.valuation_price:.8g}"
                       f" | Equity ${self.equity_usd:.4f} | Margin ${self.initial_margin_usd:.4f}"
                       f" | Free ${self.free_margin_usd:.4f}")
        return status + " | LIQUIDATED" if self.liquidated else status

    def summary(self) -> str:
        return (
            f"{self.config.coin} paper session | Fills B/S {self.buy_fills}/{self.sell_fills} "
            f"| Inventory {self.inventory:+.6g} (${self.inventory_usd:+.2f}) "
            f"| Realized ${self.realized_pnl_usd:+.4f} | Unrealized ${self.unrealized_pnl_usd:+.4f} "
            f"| Net PnL ${self.total_pnl_usd:+.4f} | Equity ${self.equity_usd:.4f} "
            f"| Peak ${self.peak_equity_usd:.4f} | Max DD {self.max_drawdown_pct:.3f}% "
            f"| Avg spread captured {self.avg_spread_captured_bps:+.2f} bps"
        )


def run_market_maker(
    config: MarketMakerConfig,
    *,
    max_ticks: int | None = None,
    book_source: Callable[[str], BookTop] | None = None,
    funding_source: Callable[[str, int, int], list[tuple[int, float]]] | None = None,
    output: TextIO | None = None,
) -> PaperMarketMaker:
    """Run until interrupted or until max_ticks poll attempts have been made."""
    if max_ticks is not None and max_ticks < 0:
        raise ValueError("max_ticks must be non-negative.")

    lock_cm = nullcontext()
    if config.lock_path is not None and max_ticks != 0:
        config.lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = config.lock_path.open("a", encoding="utf-8")
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            lock_file.close()
            raise RuntimeError(f"Market maker already running ({config.lock_path})") from exc
        lock_cm = lock_file

    with lock_cm:
        engine = PaperMarketMaker(config)
        if book_source is None:
            book_source = fetch_leveraged_book if config.leverage > 1 else fetch_book
        if funding_source is None and config.leverage > 1:
            funding_source = fetch_funding_history
        if config.leverage > 1 and config.position_events_csv is not None:
            _write_position_events(config.position_events_csv, POSITION_EVENT_COLUMNS + LEVERAGED_EVENT_COLUMNS, [])
        output = sys.stdout if output is None else output
        is_terminal = output.isatty()
        line_active = False
        ticks = 0
        last_funding_poll = 0.0
        if engine._last_funding_ms == 0:
            engine._last_funding_ms = int(time.time() * 1000)
        print(f"Market Maker (Paper Trade) — {config.coin}. Ctrl+C to stop.", file=output, flush=True)
        try:
            while max_ticks is None or ticks < max_ticks:
                started = time.monotonic()
                ticks += 1
                try:
                    book = book_source(config.coin)
                    if (
                        book.timestamp_ms is not None
                        and book.timestamp_ms > 1_000_000_000_000
                        and abs(int(time.time() * 1000) - book.timestamp_ms) > config.max_book_age_ms
                    ):
                        raise ValueError("Stale L2 order book snapshot")
                except (OSError, HTTPException, ValueError) as exc:
                    engine.cancel_quotes()
                    status = f"{config.coin} market data unavailable. Retrying next poll. ({exc})"
                else:
                    engine.on_book(book)
                    now_mono = time.monotonic()
                    if funding_source is not None and (now_mono - last_funding_poll) >= 60.0:
                        now_ms = int(time.time() * 1000)
                        try:
                            events = funding_source(config.coin, engine._last_funding_ms, now_ms)
                            engine.apply_funding(events, mark_price=book.mark_price)
                            last_funding_poll = now_mono
                        except (OSError, HTTPException, ValueError):
                            pass
                    status = engine.status()
                width = shutil.get_terminal_size().columns if is_terminal else 0
                if line_active:
                    output.write("\r\x1b[K")
                line_active = width > len(status)
                print(status, end="" if line_active else "\n", file=output, flush=True)
                if engine.liquidated:
                    break
                if max_ticks is None or ticks < max_ticks:
                    time.sleep(max(0.0, config.interval_sec - (time.monotonic() - started)))
        except KeyboardInterrupt:
            pass
        finally:
            engine.cancel_quotes()
            engine.save_state()
            if line_active:
                print(file=output)
            print(engine.summary(), file=output, flush=True)
        return engine


def main(argv: list[str] | None = None) -> int:
    defaults = MarketMakerConfig()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--coin", default=defaults.coin)
    parser.add_argument("--order-usd", type=float, default=defaults.order_usd)
    parser.add_argument("--base-spread-bps", type=float, default=defaults.base_spread_bps,
                        help="base half-spread in basis points")
    parser.add_argument("--max-inventory-usd", type=float, default=defaults.max_inventory_usd)
    parser.add_argument("--interval-sec", type=float, default=defaults.interval_sec)
    parser.add_argument("--maker-fee-bps", type=float, default=defaults.maker_fee_bps)
    parser.add_argument("--equity", type=float, default=defaults.equity)
    parser.add_argument("--csv-path", type=Path)
    parser.add_argument("--position-events-csv", type=Path, help="Optional CSV for simulated Long/Short position events")
    parser.add_argument("--state-db", type=Path, help="SQLite file for persistent state recovery across restarts")
    parser.add_argument("--lock-path", type=Path, help="Lock file to prevent duplicate runner processes")
    parser.add_argument("--leverage", type=int, default=defaults.leverage,
                        help="Enable leveraged BTC paper mode with a value from 2 to 40")
    parser.add_argument("--max-drawdown-stop-pct", type=float, default=None,
                        help="Optional drawdown circuit breaker percentage")
    parser.add_argument("--verify-csv-migration", action="store_true",
                        help="Read-only check: reconstruct and verify state from legacy CSVs, then exit")
    parser.add_argument("--max-ticks", type=int, help="stop after this many poll attempts")
    args = vars(parser.parse_args(argv))
    verify_only = args.pop("verify_csv_migration")
    max_ticks = args.pop("max_ticks")
    leveraged = args["leverage"] > 1
    args["csv_path"] = args["csv_path"] or (LEVERAGED_CSV_PATH if leveraged else DEFAULT_CSV_PATH)
    if leveraged:
        args["position_events_csv"] = args["position_events_csv"] or LEVERAGED_POSITIONS_PATH
    if verify_only:
        try:
            migrated = reconstruct_state_from_csv(
                coin=args["coin"].strip().upper(),
                starting_equity=args["equity"],
                fills_csv=args["csv_path"],
                position_events_csv=args["position_events_csv"],
            )
        except (OSError, ValueError) as exc:
            print(f"CSV migration verification failed: {exc}", file=sys.stderr)
            return 1
        if migrated is None:
            print("CSV migration verification failed: no matching CSV rows found.", file=sys.stderr)
            return 1
        print(json.dumps(migrated, indent=2))
        return 0
    coin = normalize_coin(args["coin"])
    # A single --state-db/--lock-path shared by several coin processes is
    # split per coin even for --max-ticks 0. BTC keeps the legacy path
    # byte-for-byte. Default files are only created for a real run.
    state_base = args["state_db"]
    lock_base = args["lock_path"]
    if max_ticks != 0:
        state_base = state_base or args["csv_path"].with_suffix(".sqlite3")
        lock_base = lock_base or args["csv_path"].with_suffix(".lock")
    try:
        if state_base is not None:
            args["state_db"] = coin_scoped_path(state_base, coin)
        if lock_base is not None:
            args["lock_path"] = coin_scoped_path(lock_base, coin)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        config = MarketMakerConfig(**args)
        if max_ticks is not None and max_ticks < 0:
            raise ValueError("--max-ticks must be non-negative.")
    except ValueError as exc:
        parser.error(str(exc))
    try:
        run_market_maker(config, max_ticks=max_ticks)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Market maker stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

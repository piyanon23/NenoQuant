"""Test BTC sell-pressure absorption locally using public trades and L2 snapshots."""

from __future__ import annotations

import argparse
import csv
import fcntl
import json
import math
import sqlite3
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from statistics import median

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from autotrader.local_market_data import Book, MarketData
from autotrader.local_paper import (
    SLIPPAGE,
    STARTING_EQUITY,
    TAKER_FEE,
    PortfolioBook,
    accrue_funding,
    atomic_text,
    check_circuit_breaker,
    close_trade,
    open_trade,
    portfolio_equity,
    utc,
)
from autotrader.local_strategies import Signal
from autotrader.mcp_client import _ssl_context


STRATEGY = "sell_absorption"
COIN = "BTC"
WS_URL = "wss://api.hyperliquid.xyz/ws"
WINDOW_MS = 30_000
EARLY_MS = 20_000
BASELINE_WINDOWS = 12
BOOK_DELAY_MS = 1_500
FRESH_MS = 4_000
HORIZONS = (60, 180, 300)
STOP = 0.003
TARGET = 0.0045
HOLD_SECONDS = 180
COOLDOWN_SECONDS = 60


@dataclass(frozen=True)
class Trade:
    stamp: int
    side: str
    usd: float


@dataclass(frozen=True)
class Snapshot:
    stamp: int
    bids: tuple[tuple[float, float], ...]
    ask: float

    @property
    def bid(self) -> float:
        return self.bids[0][0]

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    def bid_depth(self, low: float, high: float) -> float:
        return sum(size for price, size in self.bids if low <= price <= high)


@dataclass(frozen=True)
class Observation:
    sell_usd: float
    sell_share: float
    threshold_usd: float | None
    late_sell_ratio: float
    rebound_bps: float
    depth_recovery: float | None
    cohort: str | None


def evaluate_window(start: int, trades: list[Trade], books: list[Snapshot],
                    previous_sells: deque[float]) -> Observation | None:
    cut = start + EARLY_MS
    end = start + WINDOW_MS
    early_book = [book for book in books if start <= book.stamp < cut]
    late_book = [book for book in books if cut <= book.stamp < end]
    if (len(early_book) < 3 or len(late_book) < 3 or early_book[0].stamp - start > FRESH_MS
            or end - late_book[-1].stamp > FRESH_MS):
        return None

    early_sell = sum(trade.usd for trade in trades if start <= trade.stamp < cut and trade.side == "A")
    early_buy = sum(trade.usd for trade in trades if start <= trade.stamp < cut and trade.side == "B")
    late_sell = sum(trade.usd for trade in trades if cut <= trade.stamp < end and trade.side == "A")
    flow = early_sell + early_buy
    sell_share = early_sell / flow if flow > 0 else 0.0
    late_ratio = late_sell / (early_sell / 2) if early_sell > 0 else 0.0
    lowest = min(early_book, key=lambda book: book.mid)
    latest = late_book[-1]
    rebound_bps = (latest.mid / lowest.mid - 1) * 10_000
    # Compare outstanding BTC bid size in the same price band at both observations.
    floor, ceiling = lowest.mid * 0.9995, lowest.mid * 1.0002
    low_depth = lowest.bid_depth(floor, ceiling)
    recovered_depth = latest.bid_depth(floor, ceiling)
    depth_ratio = recovered_depth / low_depth if low_depth > 0 else None
    gate = max(15_000, 2 * median(previous_sells)) if len(previous_sells) >= BASELINE_WINDOWS else None
    cohort = None
    if gate is not None and early_sell >= gate and sell_share >= 0.65:
        stabilizes = min(book.mid for book in late_book) >= lowest.mid * 0.9999
        rebound = rebound_bps >= 2 and depth_ratio is not None and depth_ratio >= 1.25
        cohort = "absorption" if late_ratio <= 0.55 and stabilizes and rebound else "heavy_sell_control"
    return Observation(early_sell, sell_share, gate, late_ratio, rebound_bps, depth_ratio, cohort)


class OutcomeStudy:
    """Track both qualified and control events to identical forward exit times."""

    def __init__(self, directory: Path) -> None:
        self.path = directory / "study.sqlite3"
        self.csv_path = directory / "sell_absorption_study.csv"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS outcomes (
                    window_ms INTEGER, cohort TEXT, entry_ms INTEGER, horizon_sec INTEGER,
                    entry_px REAL, sell_usd REAL, sell_share REAL, threshold_usd REAL,
                    late_sell_ratio REAL, rebound_bps REAL, depth_recovery REAL,
                    exit_ms INTEGER, exit_px REAL, net_bps REAL, status TEXT,
                    PRIMARY KEY(window_ms, horizon_sec)
                )
            """)

    def add(self, window: int, sample: Observation, book: Snapshot) -> None:
        rows = [(window, sample.cohort, book.stamp, horizon, book.ask * (1 + SLIPPAGE),
                 sample.sell_usd, sample.sell_share, sample.threshold_usd, sample.late_sell_ratio,
                 sample.rebound_bps, sample.depth_recovery, None, None, None, "PENDING")
                for horizon in HORIZONS]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executemany("INSERT OR IGNORE INTO outcomes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           rows)

    def finish(self, book: Snapshot) -> bool:
        with closing(sqlite3.connect(self.path)) as db, db:
            due = db.execute(
                """SELECT window_ms, horizon_sec, entry_ms, entry_px FROM outcomes
                   WHERE status='PENDING' AND entry_ms + horizon_sec * 1000 <= ?""",
                (book.stamp,),
            ).fetchall()
            for window, horizon, entry_ms, entry_px in due:
                observed = book.stamp - (entry_ms + horizon * 1000) <= 8_000
                exit_px = book.bid * (1 - SLIPPAGE) if observed else None
                net = ((exit_px - entry_px - (entry_px + exit_px) * TAKER_FEE)
                       / entry_px * 10_000) if exit_px is not None else None
                db.execute(
                    """UPDATE outcomes SET exit_ms=?, exit_px=?, net_bps=?, status=?
                       WHERE window_ms=? AND horizon_sec=?""",
                    (book.stamp if observed else None, exit_px, net,
                     "OBSERVED" if observed else "MISSED_QUOTE", window, horizon),
                )
        return bool(due)

    def export(self) -> None:
        with closing(sqlite3.connect(self.path)) as db, atomic_text(self.csv_path) as file:
            writer = csv.writer(file)
            rows = db.execute("SELECT * FROM outcomes ORDER BY window_ms, horizon_sec")
            writer.writerow(column[0] for column in rows.description)
            writer.writerows(rows)


def positive(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError("Non-positive price or size")
    return number


class Trial:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.portfolio = PortfolioBook(directory, strategies=(STRATEGY,))
        self.portfolio.export(STRATEGY)
        self.state = self.portfolio.load(STRATEGY)
        self.study = OutcomeStudy(directory)
        self.study.export()
        self.feed = MarketData()
        self.windows = 0
        self.books_received = 0
        self.execution_quotes = 0
        self.trades_received = 0
        self.reconnects = 0
        self.last_heartbeat = 0
        self.last_study_settlement = 0
        self.reset_feed(int(time.time() * 1000))

    def reset_feed(self, clock: int) -> None:
        self.books: deque[Snapshot] = deque()
        self.trades: deque[Trade] = deque()
        self.seen: dict[tuple[int, int], int] = {}
        self.baseline: deque[float] = deque(maxlen=BASELINE_WINDOWS * 4)
        self.pending: list[tuple[int, int, Observation]] = []
        self.latest_depth: Snapshot | None = None
        # Skip the partial bucket in which the connection was opened.
        self.next_end = (clock // WINDOW_MS + 2) * WINDOW_MS
        self.connected_since = clock
        self.last_execution_quote = 0

    def receive(self, message: dict, clock: int) -> None:
        if message.get("channel") == "l2Book":
            data = message["data"]
            stamp = int(data["time"])
            if data["coin"] != COIN or not self.connected_since <= stamp <= clock + 1000:
                return
            if self.latest_depth and stamp <= self.latest_depth.stamp:
                return
            bid, ask = data["levels"]
            snapshot = Snapshot(stamp, tuple((positive(level["px"]), positive(level["sz"])) for level in bid),
                                positive(ask[0]["px"]))
            if snapshot.bid >= snapshot.ask:
                return
            self.latest_depth = snapshot
            self.books.append(snapshot)
            self.books_received += 1
            if abs(clock - stamp) <= FRESH_MS:
                self.use_execution_quote(snapshot, clock)
        elif message.get("channel") == "bbo":
            data = message["data"]
            bid, ask = data["bbo"]
            stamp = int(data["time"])
            if (data["coin"] == COIN and bid and ask and stamp >= self.connected_since
                    and abs(clock - stamp) <= FRESH_MS):
                snapshot = Snapshot(stamp, ((positive(bid["px"]), 0),), positive(ask["px"]))
                self.use_execution_quote(snapshot, clock)
        elif message.get("channel") == "trades":
            for row in message["data"]:
                stamp = int(row["time"])
                key = (stamp, int(row["tid"]))
                if (row["coin"] != COIN or row["side"] not in ("A", "B") or key in self.seen
                        or not max(self.connected_since, self.next_end - WINDOW_MS) <= stamp <= clock + 1000):
                    continue
                usd = positive(row["px"]) * positive(row["sz"])
                self.trades.append(Trade(stamp, row["side"], usd))
                self.seen[key] = stamp
                self.trades_received += 1

    def use_execution_quote(self, quote: Snapshot, clock: int) -> None:
        if quote.stamp <= self.last_execution_quote or quote.bid >= quote.ask:
            return
        self.last_execution_quote = quote.stamp
        self.execution_quotes += 1
        self.use_book(quote, clock)

    def use_book(self, quote: Snapshot, clock: int) -> None:
        now = clock // 1000
        self.feed.book = Book(quote.stamp, quote.bid, quote.ask, 0)
        self.feed.marks[COIN] = quote.mid
        events: list[tuple] = []
        active = self.state["active"]
        if active:
            accrue_funding(active, self.state, self.feed, now, events)
            entry = active["legs"][0]["entry"]
            bid_move = quote.bid / entry - 1
            if bid_move <= -STOP or bid_move >= TARGET or now - active["opened"] >= HOLD_SECONDS:
                reason = ("BTC absorption stop" if bid_move <= -STOP else
                          "BTC absorption target" if bid_move >= TARGET else "BTC absorption 3-minute exit")
                close_trade(self.state, self.feed, now, events, reason)
                self.state["closed_at"] = now
        halt = check_circuit_breaker(self.state, portfolio_equity(self.state, self.feed.marks), now)
        remaining = []
        changed_study = False
        for window, decision, sample in self.pending:
            if clock - decision > 8_000:
                continue
            if quote.stamp <= decision:
                remaining.append((window, decision, sample))
                continue
            self.study.add(window, sample, quote)
            changed_study = True
            cooled = now - self.state.get("closed_at", 0) >= COOLDOWN_SECONDS
            if sample.cohort == "absorption" and not self.state["active"] and cooled and not halt:
                open_trade(self.state, Signal(window, ((COIN, 1, 1),), "BTC sell pressure absorbed"),
                           self.feed, now, events)
        self.pending = remaining
        if events:
            self.portfolio.save(STRATEGY, self.state, events)
            self.portfolio.export(STRATEGY)
        elif halt:
            self.portfolio.save(STRATEGY, self.state, [])
        if now > self.last_study_settlement:
            changed_study = self.study.finish(quote) or changed_study
            self.last_study_settlement = now
        if changed_study:
            self.study.export()

    def tick(self, clock: int) -> None:
        while self.next_end + BOOK_DELAY_MS <= clock:
            start = self.next_end - WINDOW_MS
            sample = evaluate_window(start, list(self.trades), list(self.books), self.baseline)
            if sample is not None:
                self.baseline.append(sample.sell_usd)
                self.windows += 1
                if sample.cohort and clock - self.next_end <= FRESH_MS:
                    self.pending.append((start, clock, sample))
                    print(f"{utc(clock / 1000)} {sample.cohort}, sell USD {sample.sell_usd:.0f}", flush=True)
            self.next_end += WINDOW_MS
            self.books = deque(book for book in self.books if book.stamp >= start + WINDOW_MS)
            self.trades = deque(trade for trade in self.trades if trade.stamp >= start + WINDOW_MS)
            self.seen = {key: stamp for key, stamp in self.seen.items() if stamp >= start + WINDOW_MS}
        if clock - self.last_heartbeat >= 5000:
            self.heartbeat(clock)

    def heartbeat(self, clock: int, error: str = "") -> None:
        last = self.latest_depth
        fresh = bool(last and abs(clock - last.stamp) <= FRESH_MS)
        halt = (self.state.get("risk") or {}).get("halted_reason")
        status = ("reconnecting" if error else "waiting for BTC book" if not fresh else
                  f"halted: {halt}" if (halt and not self.state["active"]) else
                  "warming up" if len(self.baseline) < BASELINE_WINDOWS else "processed")
        active = self.state["active"]
        legs = active["legs"] if active else []
        equity = self.state["balance"]
        if legs and fresh and last:
            equity += sum((last.mid - leg["entry"]) * leg["side"] * leg["qty"] for leg in legs)
        with atomic_text(self.directory / "health.json") as file:
            json.dump({"updated_utc": utc(clock / 1000), "status": status,
                       "book_messages": self.books_received, "execution_quotes": self.execution_quotes,
                       "trades": self.trades_received,
                       "completed_windows": self.windows, "baseline_windows": len(self.baseline),
                       "required_windows": BASELINE_WINDOWS, "reconnects": self.reconnects,
                       "last_book_utc": utc(last.stamp / 1000) if last else None,
                       "equity_usd": equity if fresh or not legs else None,
                       "positions": legs, "error": error}, file, indent=2)
        self.last_heartbeat = clock


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("logs/sell_absorption"))
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with (args.output / ".runner.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("The BTC sell-absorption trial already has a runner")
        trial = Trial(args.output)
        while True:
            try:
                with ThreadPoolExecutor(max_workers=1) as public_requests, connect(
                    WS_URL, ssl=_ssl_context(), open_timeout=8, ping_interval=20, ping_timeout=10,
                    close_timeout=3,
                ) as ws:
                    next_receive = int(time.time() * 1000)
                    trial.reset_feed(next_receive)
                    for kind in ("bbo", "trades"):
                        ws.send(json.dumps({"method": "subscribe",
                                            "subscription": {"type": kind, "coin": COIN}}))
                    print(f"{utc(next_receive / 1000)} public BTC trades and quotes subscribed", flush=True)
                    book_request = None
                    next_poll = 0.0
                    while True:
                        try:
                            data = ws.recv(timeout=0.5)
                        except TimeoutError:
                            data = None
                        clock = int(time.time() * 1000)
                        if data is not None:
                            trial.receive(json.loads(data), clock)
                        if book_request is not None and book_request.done():
                            try:
                                raw = book_request.result()
                                trial.receive({"channel": "l2Book", "data": raw}, clock)
                            except (OSError, ValueError, KeyError, TypeError, IndexError):
                                # Keep the streaming feed connected during an isolated snapshot failure.
                                pass
                            book_request = None
                        if book_request is None and time.monotonic() >= next_poll:
                            book_request = public_requests.submit(trial.feed._hyper, type="l2Book", coin=COIN)
                            next_poll = time.monotonic() + 2
                        last_book = trial.latest_depth.stamp if trial.latest_depth else trial.connected_since
                        if clock - last_book > 20_000:
                            raise TimeoutError("No fresh BTC order book")
                        trial.tick(clock)
            except (OSError, WebSocketException) as error:
                trial.reconnects += 1
                trial.heartbeat(int(time.time() * 1000), type(error).__name__)
                print(f"Public feed disconnected ({type(error).__name__}); retrying", flush=True)
                time.sleep(5)


if __name__ == "__main__":
    raise SystemExit(main())

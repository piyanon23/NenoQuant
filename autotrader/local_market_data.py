"""Read-only, shared public market data for the local paper portfolios."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from math import isfinite

from autotrader.hyperliquid_client import HYPERLIQUID_INFO_URL
from autotrader.local_strategies import (
    COINS,
    FUNDING_ALT,
    MIN_DAILY_VOLUME_USD,
    Candle,
)
from autotrader.mcp_client import _ssl_context


BYBIT_URL = "https://api.bybit.com/v5/market/"
CANDLE_INTERVALS = {300: "5m", 3600: "1h"}
CANDLE_TTL_SEC = {300: 600, 3600: 900}
CANDLE_BARS = {300: 60, 3600: 130}
CANDLE_MIN_BARS = {300: 22, 3600: 25}
MAX_CANDLE_REQUESTS_PER_POLL = 12
CANDLE_RETRY_SEC = 60
RATE_LIMIT_BACKOFF_SEC = (30, 60, 120, 300)


@dataclass(frozen=True)
class Book:
    timestamp: int
    bid: float
    ask: float
    imbalance: float

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2


class MarketData:
    def __init__(self, *, min_volume_usd: float = MIN_DAILY_VOLUME_USD) -> None:
        self.context = _ssl_context()
        self.min_volume_usd = float(min_volume_usd)
        self.candles: dict[tuple[str, int], list[Candle]] = {}
        self.candle_slots: dict[int, int] = {}
        self.candle_updated: dict[tuple[str, int], int] = {}
        self.candle_retry_after: dict[tuple[str, int], int] = {}
        self.candle_errors: dict[tuple[str, int], str] = {}
        self.candle_requests_this_poll = 0
        self.market: dict[str, dict[str, float]] = {}
        self.pool: tuple[str, ...] = ()
        self.universe_updated = 0
        self.marks: dict[str, float] = {}
        self.funding_quotes: tuple[float, float, float] | None = None
        self.bybit_book: Book | None = None
        self.bybit_books: dict[str, Book] = {}
        self.bybit_marks: dict[str, float] = {}
        self.bybit_funding: dict[str, tuple[float, float]] = {}
        self.book: Book | None = None
        self.trades: list[dict] = []
        self.errors: dict[str, str] = {}
        self.rate_limited_until = 0
        self.rate_limit_strikes = 0

    def _request(self, url: str, payload: dict | None = None):
        request = urllib.request.Request(url, headers={"Content-Type": "application/json"},
                                         data=json.dumps(payload).encode() if payload is not None else None)
        try:
            with urllib.request.urlopen(request, context=self.context, timeout=6) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code == 429:
                self._back_off()
            raise

    def _back_off(self) -> None:
        delay = RATE_LIMIT_BACKOFF_SEC[min(self.rate_limit_strikes, len(RATE_LIMIT_BACKOFF_SEC) - 1)]
        self.rate_limit_strikes += 1
        self.rate_limited_until = int(time.time()) + delay
        self.errors["rate_limit"] = f"429 backoff {delay}s"

    def _hyper(self, **params):
        return self._request(HYPERLIQUID_INFO_URL, params)

    def _bybit(self, path: str) -> dict:
        data = self._request(BYBIT_URL + path)
        if data.get("retCode") != 0:
            raise ValueError("Bybit market response failed")
        return data

    def _run(self, feed: str, operation, *args) -> bool:
        try:
            operation(*args)
        except (OSError, ValueError, TypeError, ArithmeticError, IndexError, KeyError) as error:
            self.errors[feed] = type(error).__name__
            return False
        self.errors.pop(feed, None)
        return True

    def _prices(self) -> None:
        meta, contexts = self._hyper(type="metaAndAssetCtxs")
        market: dict[str, dict[str, float]] = {}
        for asset, ctx in zip(meta["universe"], contexts):
            name = asset["name"]
            try:
                mark = _positive(ctx["markPx"])
            except (KeyError, TypeError, ValueError):
                continue
            market[name] = {
                "mark": mark,
                "volume_24h": _nonnegative(ctx.get("dayNtlVlm")),
                "funding": _finite(ctx.get("funding")),
            }
        if not market:
            raise ValueError("No usable perpetual markets")
        self.market = market
        self.marks = {coin: row["mark"] for coin, row in market.items()}
        pool = tuple(sorted(
            (coin for coin, row in market.items() if row["volume_24h"] >= self.min_volume_usd),
            key=lambda coin: market[coin]["volume_24h"], reverse=True,
        ))
        # Keep a usable fallback if every market is temporarily below the filter.
        self.pool = pool or tuple(coin for coin in COINS if coin in market)
        self.universe_updated = int(time.time())

    def _bybit_prices(self) -> None:
        data = self._bybit("tickers?category=linear")
        timestamp = int(data["time"]) // 1000
        if not 0 <= int(time.time()) - timestamp <= 45:
            raise ValueError("Stale Bybit quotes")
        marks: dict[str, float] = {}
        books: dict[str, Book] = {}
        funding: dict[str, tuple[float, float]] = {}
        for ticker in data["result"]["list"]:
            symbol = str(ticker.get("symbol", ""))
            if not symbol.endswith("USDT"):
                continue
            coin = symbol[:-4]
            try:
                mark = _positive(ticker.get("markPrice") or ticker.get("lastPrice"))
                bid = _positive(ticker.get("bid1Price") or ticker.get("lastPrice"))
                ask = _positive(ticker.get("ask1Price") or ticker.get("lastPrice"))
            except (TypeError, ValueError):
                continue
            if ask < bid:
                continue
            marks[coin] = mark
            books[coin] = Book(timestamp, bid, ask, 0)
            funding[coin] = (_finite(ticker.get("fundingRate")),
                             _positive(ticker.get("fundingIntervalHour") or 8))
        if "BTC" not in marks:
            raise ValueError("Bybit BTC quote unavailable")
        self.bybit_marks = marks
        self.bybit_books = books
        self.bybit_funding = funding
        self.bybit_book = books["BTC"]
        self.marks.update({f"BYBIT:{coin}": mark for coin, mark in marks.items()})
        rate, hours = funding["BTC"]
        self.funding_quotes = (self.market.get("BTC", {}).get("funding", 0.0), rate, hours)

    def _order_book(self) -> None:
        raw = self._hyper(type="l2Book", coin="BTC")
        bid_levels, ask_levels = raw["levels"]
        bid, ask = _positive(bid_levels[0]["px"]), _positive(ask_levels[0]["px"])
        timestamp = int(raw["time"])
        if ask < bid or not 0 <= time.time() * 1000 - timestamp <= 45000:
            raise ValueError("Stale or crossed Hyperliquid book")
        bid_size = sum(_positive(level["sz"]) for level in bid_levels[:5])
        ask_size = sum(_positive(level["sz"]) for level in ask_levels[:5])
        self.book = Book(timestamp, bid, ask, (bid_size - ask_size) / (bid_size + ask_size))
        self.marks["BTC"] = self.book.mid

    def _recent_trades(self) -> None:
        raw = self._hyper(type="recentTrades", coin="BTC")
        if not isinstance(raw, list):
            raise ValueError("Unexpected Hyperliquid trade response")
        self.trades = sorted(raw, key=lambda row: int(row["time"]))

    def _candle_coins(self, active_coins: tuple[str, ...]) -> tuple[str, ...]:
        base = tuple(dict.fromkeys((*active_coins, *self.pool, *COINS)))
        return tuple(coin for coin in base if coin in self.marks)

    def _due_candles(self, now: int, active_coins: tuple[str, ...]) -> list[tuple]:
        due = []
        active = set(active_coins)
        for coin in self._candle_coins(active_coins):
            for period, ttl in CANDLE_TTL_SEC.items():
                key = (coin, period)
                if now < self.candle_retry_after.get(key, 0):
                    continue
                age = now - self.candle_updated.get(key, 0)
                if age < ttl:
                    continue
                # Active positions first, then the longest-stale coin.
                due.append((0 if coin in active else 1, -age, coin, period))
        due.sort()
        return due

    def _candles_batch(self, now: int, active_coins: tuple[str, ...]) -> None:
        budget = MAX_CANDLE_REQUESTS_PER_POLL
        if now < self.rate_limited_until:
            self.candle_requests_this_poll = 0
            self._refresh_candle_errors(active_coins)
            return
        for _, _, coin, period in self._due_candles(now, active_coins):
            if budget <= 0 or now < self.rate_limited_until:
                break
            budget -= 1
            key = (coin, period)
            slot = now // period
            try:
                bars = self._hyper(type="candleSnapshot", req={
                    "coin": coin, "interval": CANDLE_INTERVALS[period],
                    "startTime": (slot - CANDLE_BARS[period]) * period * 1000,
                    "endTime": now * 1000,
                })
                closed = [
                    Candle(int(bar["t"]) // 1000, _positive(bar["h"]), _positive(bar["l"]),
                           _positive(bar["c"]))
                    for bar in bars if int(bar["T"]) < now * 1000
                ]
                if (len(closed) < CANDLE_MIN_BARS[period]
                        or closed[-1].opened != (slot - 1) * period):
                    raise ValueError("Missing closed candles")
            except urllib.error.HTTPError as error:
                self.candle_errors[key] = f"http_{error.code}"
                if error.code == 429:
                    self.candle_retry_after[key] = max(
                        now + CANDLE_RETRY_SEC, self.rate_limited_until
                    )
                    break
                self.candle_retry_after[(coin, period)] = now + CANDLE_RETRY_SEC
                continue
            except (OSError, ValueError, TypeError, ArithmeticError, IndexError, KeyError) as error:
                self.candle_errors[key] = (
                    "missing_closed_candles"
                    if isinstance(error, ValueError) and str(error) == "Missing closed candles"
                    else type(error).__name__
                )
                self.candle_retry_after[(coin, period)] = now + CANDLE_RETRY_SEC
                continue
            self.candles[(coin, period)] = closed
            self.candle_updated[(coin, period)] = now
            self.candle_retry_after.pop((coin, period), None)
            self.candle_errors.pop(key, None)
        self.candle_requests_this_poll = MAX_CANDLE_REQUESTS_PER_POLL - budget
        self._refresh_candle_errors(active_coins)

    def _refresh_candle_errors(self, active_coins: tuple[str, ...]) -> None:
        if self.marks:
            relevant = set(self._candle_coins(active_coins))
            self.candle_errors = {
                key: error for key, error in self.candle_errors.items() if key[0] in relevant
            }
        for period in CANDLE_INTERVALS:
            key = f"candles_{period}"
            failures = sorted(
                (coin, error)
                for (coin, failed_period), error in self.candle_errors.items()
                if failed_period == period
            )
            if failures:
                details = ", ".join(f"{coin}:{error}" for coin, error in failures[:5])
                remainder = len(failures) - 5
                suffix = f", +{remainder} more" if remainder > 0 else ""
                self.errors[key] = f"{len(failures)} coin(s): {details}{suffix}"
            else:
                self.errors.pop(key, None)

    def poll(self, now: int, active_coins: tuple[str, ...] = ()) -> None:
        self.marks.clear()
        self.bybit_book = None
        self.bybit_books = {}
        self.bybit_marks = {}
        self.bybit_funding = {}
        self.funding_quotes = self.book = None
        self.trades.clear()
        self._run("perp_quotes", self._prices)
        self._run("bybit_quotes", self._bybit_prices)
        if self._run("book", self._order_book):
            self._run("trades", self._recent_trades)
        self._candles_batch(now, active_coins)

    def pool_rows(self) -> list[dict]:
        """Current liquid universe with mark, 24h volume and Hyperliquid funding."""
        return [
            {"coin": coin, **self.market[coin]}
            for coin in self.pool if coin in self.market
        ]

    def funding_candidates(self) -> list[tuple[str, float, float, float]]:
        """(coin, hyper_rate, bybit_rate, bybit_interval_hours) for matched markets."""
        rows = []
        for coin in self.pool:
            if coin not in self.market or coin not in self.bybit_funding:
                continue
            rate, hours = self.bybit_funding[coin]
            rows.append((coin, self.market[coin]["funding"], rate, hours))
        return rows

    def funding_history(self, symbol: str, after: int, through: int) -> list[tuple[int, float]]:
        if symbol.startswith("BYBIT:"):
            coin = symbol.split(":", 1)[1]
            raw = self._bybit(
                "funding/history?category=linear&symbol=" + coin + "USDT&limit=100"
                f"&startTime={after + 1}&endTime={through}"
            )["result"]["list"]
            entries = [(int(row["fundingRateTimestamp"]), float(row["fundingRate"])) for row in raw]
        else:
            raw = self._hyper(type="fundingHistory", coin=symbol, startTime=after + 1, endTime=through)
            entries = [(int(row["time"]), float(row["fundingRate"])) for row in raw]
        unique = {stamp: rate for stamp, rate in entries if after < stamp <= through and isfinite(rate)}
        return sorted(unique.items())


def _positive(value) -> float:
    number = float(value)
    if not isfinite(number) or number <= 0:
        raise ValueError("Missing positive market value")
    return number


def _nonnegative(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if isfinite(number) and number > 0 else 0.0


def _finite(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if isfinite(number) else 0.0

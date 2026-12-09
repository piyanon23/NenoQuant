"""Run seven independent local paper portfolios on a shared public market feed."""

from __future__ import annotations

import argparse
import csv
import fcntl
import json
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from autotrader.local_market_data import MarketData
from autotrader.local_strategies import (
    COINS,
    FUNDING_ALT,
    STRATEGIES,
    Signal,
    bybit_alt,
    bollinger,
    candle_turn,
    funding,
    momentum,
    opening_range,
    pairs,
)


STARTING_EQUITY = 1000.0
POLL_SECONDS = 15
TAKER_FEE = 0.00045
ALT_TAKER_FEE = 0.0006
MAKER_FEE = 0.00015
SLIPPAGE = 0.0002
DAILY_LOSS_LIMIT_PCT = 5.0
MAX_DRAWDOWN_LIMIT_PCT = 15.0
FILE_FIELDS = ("time_utc", "event", "symbol", "side", "quantity", "price", "notional_usd",
               "fee_usd", "realized_pnl_usd", "reason")
CANDLE_PERIODS = {
    "bollinger_reversion": 300,
    "ny_opening_range": 300,
    "pairs_trading": 3600,
    "cross_sectional_momentum": 3600,
}


def utc(stamp: int | float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="seconds")


def portfolio_equity(state: dict, marks: dict[str, float]) -> float | None:
    legs = state["active"]["legs"] if state.get("active") else []
    if not all(leg["symbol"] in marks for leg in legs):
        return None
    unrealized = sum((marks[leg["symbol"]] - leg["entry"]) * leg["side"] * leg["qty"] for leg in legs)
    return float(state["balance"]) + unrealized


def check_circuit_breaker(
    state: dict,
    equity: float | None,
    now: int,
    *,
    daily_loss_pct: float = DAILY_LOSS_LIMIT_PCT,
    max_drawdown_pct: float = MAX_DRAWDOWN_LIMIT_PCT,
) -> str | None:
    """Update persistent peak/daily equity in `state['risk']` and return halt reason if breached."""
    day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
    base = float(state.get("balance", STARTING_EQUITY)) if equity is None else float(equity)
    risk = state.setdefault(
        "risk",
        {
            "peak_equity": max(STARTING_EQUITY, base),
            "day_utc": day,
            "day_start_equity": base,
            "last_equity": base if equity is not None else None,
            "halted_reason": None,
            "halted_day": None,
        },
    )
    if risk.get("day_utc") != day:
        risk["day_utc"] = day
        prev_eq = risk.get("last_equity")
        risk["day_start_equity"] = float(prev_eq) if prev_eq is not None else base
        if risk.get("halted_reason") == "daily_loss":
            risk["halted_reason"] = None
            risk["halted_day"] = None
    if equity is not None:
        risk["last_equity"] = float(equity)
        risk["peak_equity"] = max(float(risk.get("peak_equity", STARTING_EQUITY)), equity)
        peak = float(risk["peak_equity"])
        day_start = float(risk.get("day_start_equity", equity))
        if peak > 0 and (peak - equity) / peak * 100.0 >= max_drawdown_pct:
            risk["halted_reason"] = "max_drawdown"
            risk["halted_day"] = day
        elif risk.get("halted_reason") is None and day_start > 0 and (day_start - equity) / day_start * 100.0 >= daily_loss_pct:
            risk["halted_reason"] = "daily_loss"
            risk["halted_day"] = day
    return risk.get("halted_reason")


@contextmanager
def atomic_text(path: Path):
    temp = NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=path.parent, delete=False)
    try:
        with temp:
            yield temp
        Path(temp.name).replace(path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


class PortfolioBook:
    def __init__(self, directory: Path, *, strategies: tuple[str, ...] = STRATEGIES) -> None:
        self.directory = directory
        self.db_path = directory / "portfolios.sqlite3"
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS portfolios (
                    strategy TEXT PRIMARY KEY, state TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    strategy TEXT NOT NULL, payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_strategy_id ON events (strategy, id);
            """)
            empty = json.dumps({"balance": STARTING_EQUITY, "active": None, "last_key": None})
            db.executemany("INSERT OR IGNORE INTO portfolios VALUES (?, ?)",
                           [(name, empty) for name in strategies])

    def load(self, name: str) -> dict:
        with closing(sqlite3.connect(self.db_path)) as db:
            return json.loads(db.execute("SELECT state FROM portfolios WHERE strategy=?", (name,)).fetchone()[0])

    def save(self, name: str, state: dict, events: list[tuple]) -> None:
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("UPDATE portfolios SET state=? WHERE strategy=?", (json.dumps(state), name))
            db.executemany("INSERT INTO events (strategy, payload) VALUES (?, ?)",
                           [(name, json.dumps(event)) for event in events])

    def export(self, name: str) -> None:
        with closing(sqlite3.connect(self.db_path)) as db:
            rows = db.execute("SELECT payload FROM events WHERE strategy=? ORDER BY id", (name,))
            with atomic_text(self.directory / f"{name}.csv") as file:
                writer = csv.writer(file)
                writer.writerow(FILE_FIELDS)
                writer.writerows(json.loads(row[0]) for row in rows)


def execution_price(feed: MarketData, symbol: str, direction: int) -> float:
    if symbol.startswith("BYBIT:"):
        base = symbol.split(":", 1)[1]
        book = getattr(feed, "bybit_books", {}).get(base) or (
            feed.bybit_book if base == "BTC" else None)
    else:
        book = feed.book if symbol == "BTC" else None
    price = (book.ask if direction == 1 else book.bid) if book else feed.marks[symbol]
    return price * (1 + direction * SLIPPAGE)


def fee_rate(symbol: str, maker: bool) -> float:
    if maker:
        return MAKER_FEE
    return ALT_TAKER_FEE if symbol.startswith("BYBIT:") else TAKER_FEE


def event(now: int, kind: str, leg: dict, price: float, fee: float, pnl: float, reason: str) -> tuple:
    return (utc(now), kind, leg["symbol"], "LONG" if leg["side"] == 1 else "SHORT",
            round(leg["qty"], 10), round(price, 8), round(leg["qty"] * price, 4),
            round(fee, 6), round(pnl, 6), reason)


def open_trade(state: dict, signal: Signal, feed: MarketData, now: int,
               events: list[tuple], *, maker_price: float | None = None) -> None:
    allocation = min(state["balance"] * 0.2, 200) if maker_price is None else min(state["balance"] * 0.1, 100)
    if allocation <= 0 or not signal.legs:
        return
    legs = []
    total_weight = sum(weight for _, _, weight in signal.legs)
    for symbol, side, weight in signal.legs:
        price = maker_price if maker_price is not None else execution_price(feed, symbol, side)
        notional = allocation * weight / total_weight
        fee = notional * fee_rate(symbol, maker_price is not None)
        leg = {"symbol": symbol, "side": side, "qty": notional / price, "entry": price,
               "funding_after": now * 1000}
        legs.append(leg)
        state["balance"] -= fee
        events.append(event(now, "OPEN", leg, price, fee, -fee, signal.reason))
    state["active"] = {"opened": now, "funding_check": now, "legs": legs, "data": signal.data or {}}


def close_trade(state: dict, feed: MarketData, now: int, events: list[tuple], reason: str,
                *, maker_price: float | None = None) -> None:
    for leg in state["active"]["legs"]:
        symbol, side, qty = leg["symbol"], leg["side"], leg["qty"]
        price = maker_price if maker_price is not None else execution_price(feed, symbol, -side)
        fee = qty * price * fee_rate(symbol, maker_price is not None)
        pnl = qty * side * (price - leg["entry"]) - fee
        state["balance"] += pnl
        events.append(event(now, "CLOSE", leg, price, fee, pnl, reason))
    state["active"] = None


def accrue_funding(active: dict, state: dict, feed: MarketData, now: int, events: list[tuple],
                   *, force: bool = False) -> bool:
    last_check = active.get("funding_check", active.get("opened", 0))
    if not force and now - last_check < 60:
        return True
    histories = []
    for leg in active["legs"]:
        if leg["symbol"] not in feed.marks:
            return False
        try:
            history = feed.funding_history(leg["symbol"], leg["funding_after"], now * 1000)
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            return False
        histories.append((leg, history))
    for leg, history in histories:
        price = feed.marks[leg["symbol"]]
        for stamp, rate in history:
            changes = -leg["side"] * leg["qty"] * price * rate
            state["balance"] += changes
            events.append(event(stamp // 1000, "FUNDING", leg, price, 0, changes,
                                "Reported settlement rate; position value estimated at current mark"))
            leg["funding_after"] = stamp
    active["funding_check"] = now
    return True


def maker(state: dict, feed: MarketData, now: int, events: list[tuple]) -> str:
    book = feed.book
    before = state.pop("quote", None)
    active = state["active"]
    if book is None or "trades" in feed.errors:
        return "waiting for BTC book or public trades"
    if active:
        accrue_funding(active, state, feed, now, events)
        leg = active["legs"][0]
        move = leg["side"] * (book.mid / leg["entry"] - 1)
        if now - active["opened"] >= 900 or move <= -0.01:
            close_trade(state, feed, now, events, "Maker time exit or inventory stop")
            return "processed"
    halt = check_circuit_breaker(state, portfolio_equity(state, feed.marks), now)
    if halt and not active:
        return f"halted: {halt}"

    if before:
        # Require a later reported trade strictly through our price with enough size.
        # At most one fill per poll; no first-in-queue assumption at equal prices.
        for trade in feed.trades:
            stamp, price, quantity = int(trade["time"]), float(trade["px"]), float(trade["sz"])
            if not before["started"] < stamp <= before["expiry"]:
                continue
            if trade["side"] == "A" and price < before["bid"]:
                direction, simulated = 1, before["bid"]
            elif trade["side"] == "B" and price > before["ask"]:
                direction, simulated = -1, before["ask"]
            else:
                continue
            minimum = active["legs"][0]["qty"] if active else min(state["balance"] * 0.1, 100) / simulated
            if quantity < minimum:
                continue
            if not active:
                signal = Signal(now, (("BTC", direction, 1),), "Traded through imbalance quote")
                open_trade(state, signal, feed, now, events, maker_price=simulated)
                break
            if direction == -active["legs"][0]["side"]:
                close_trade(state, feed, now, events, "Traded through opposite imbalance quote",
                            maker_price=simulated)
                break

    center = book.mid * (1 + 0.00015 * book.imbalance)
    half_width = (book.ask - book.bid) / 2 + book.mid * 0.00010
    # Quotes are presumed placed after our market observations, not at an earlier exchange timestamp.
    placed = int(time.time() * 1000)
    state["quote"] = {"bid": min(book.bid, center - half_width),
                      "ask": max(book.ask, center + half_width), "started": placed, "expiry": placed + 30000}
    return "processed"


def liquid_universe(feed: MarketData) -> tuple[str, ...]:
    pool = tuple(getattr(feed, "pool", ()) or ())
    if pool:
        return pool
    return tuple(coin for coin in feed.marks if not coin.startswith("BYBIT:")) or COINS


def _candles(feed: MarketData, coin: str, period: int) -> list:
    return feed.candles.get((coin, period), [])


def _candle_freshness(name: str, feed: MarketData, now: int,
                      active: dict | None) -> dict | None:
    """Describe whether a strategy's last closed candle is current for this poll."""
    period = CANDLE_PERIODS.get(name)
    if period is None:
        return None
    if active and name != "cross_sectional_momentum":
        coins = tuple(dict.fromkeys(leg["symbol"] for leg in active["legs"]
                                    if not leg["symbol"].startswith("BYBIT:")))
    else:
        coins = tuple(sorted(set(liquid_universe(feed))))
    expected_open = (now // period - 1) * period
    stale = []
    fresh = []
    known_ages = []
    for coin in coins:
        bars = _candles(feed, coin, period)
        latest = max(bars, key=lambda bar: bar.opened) if bars else None
        updated = feed.candle_updated.get((coin, period))
        cache_age = max(0, now - updated) if updated is not None else None
        if latest is None:
            stale.append({"coin": coin, "reason": "missing", "last_closed_utc": None,
                          "age_seconds": None, "lag_bars": None,
                          "cache_age_seconds": cache_age})
            continue
        closed_at = int(latest.opened) + period
        age = max(0, now - closed_at)
        known_ages.append(age)
        lag = max(0, (expected_open - int(latest.opened)) // period)
        if int(latest.opened) == expected_open:
            fresh.append(coin)
        else:
            stale.append({"coin": coin, "reason": "last_closed_bar_lags",
                          "last_closed_utc": utc(closed_at), "age_seconds": age,
                          "lag_bars": lag, "cache_age_seconds": cache_age})
    return {
        "status": "fresh" if not stale else "stale",
        "period_seconds": period,
        "checked_utc": utc(now),
        "expected_last_closed_open_utc": utc(expected_open),
        "expected_last_closed_utc": utc(expected_open + period),
        "fresh_coin_count": len(fresh),
        "coin_count": len(coins),
        "stale_coin_count": len(stale),
        "oldest_closed_age_seconds": max(known_ages) if known_ages else None,
        "fresh_coins": fresh,
        "stale_coins": stale,
    }


def _freshness_status(status: str, freshness: dict | None) -> str:
    if not freshness or freshness["status"] == "fresh":
        return status
    period = freshness["period_seconds"]
    period_label = f"{period // 3600}h" if period % 3600 == 0 else f"{period // 60}m"
    age = freshness["oldest_closed_age_seconds"]
    age_detail = f"oldest bar age {age}s" if age is not None else "bar age unavailable"
    waiting = (f"waiting: stale {period_label} candles "
               f"({freshness['fresh_coin_count']}/{freshness['coin_count']} current; {age_detail})")
    if status.startswith(("halted:", "error:")):
        return f"{waiting}; {status}"
    if status.startswith("waiting"):
        return f"{status}; {waiting}"
    return waiting


def _best_bollinger(feed: MarketData) -> Signal | None:
    best = None
    for coin in liquid_universe(feed):
        candidate = bollinger(_candles(feed, coin, 300), None, coin)
        if candidate and candidate.legs and (
                best is None or candidate.data["score"] > best.data["score"]):
            best = candidate
    return best


def _best_opening_range(feed: MarketData, now: int) -> Signal | None:
    best = None
    for coin in liquid_universe(feed):
        candidate = opening_range(_candles(feed, coin, 300), now, None, coin)
        if candidate and candidate.legs and (
                best is None or candidate.data["score"] > best.data["score"]):
            best = candidate
    return best


def _aligned_closes(first: list, second: list) -> tuple[list[float], list[float]] | None:
    a = {bar.opened: bar.close for bar in first}
    b = {bar.opened: bar.close for bar in second}
    times = sorted(set(a) & set(b))[-121:]
    if len(times) < 100:
        return None
    return [a[stamp] for stamp in times], [b[stamp] for stamp in times]


def _correlation(first: list[float], second: list[float]) -> float:
    first_returns = [first[i] / first[i - 1] - 1 for i in range(1, len(first))]
    second_returns = [second[i] / second[i - 1] - 1 for i in range(1, len(second))]
    a_mean = sum(first_returns) / len(first_returns)
    b_mean = sum(second_returns) / len(second_returns)
    covariance = sum((a - a_mean) * (b - b_mean)
                     for a, b in zip(first_returns, second_returns))
    a_var = sum((a - a_mean) ** 2 for a in first_returns)
    b_var = sum((b - b_mean) ** 2 for b in second_returns)
    if a_var <= 0 or b_var <= 0:
        return -2.0
    return covariance / (a_var * b_var) ** 0.5


def _best_pairs(feed: MarketData, active: dict | None) -> Signal | None:
    if active:
        y_coin = active["legs"][0]["symbol"]
        x_coin = active["legs"][1]["symbol"]
        return pairs(_candles(feed, y_coin, 3600), _candles(feed, x_coin, 3600),
                     feed.marks, active, y_coin=y_coin, x_coin=x_coin)

    coins = [coin for coin in liquid_universe(feed) if len(_candles(feed, coin, 3600)) >= 121]
    scored = []
    for index, first in enumerate(coins):
        for second in coins[index + 1:]:
            closes = _aligned_closes(_candles(feed, first, 3600), _candles(feed, second, 3600))
            if closes is None:
                continue
            scored.append((_correlation(*closes), first, second))
    scored.sort(reverse=True)
    for _, first, second in scored[:10]:
        for y_coin, x_coin in ((first, second), (second, first)):
            signal = pairs(_candles(feed, y_coin, 3600), _candles(feed, x_coin, 3600),
                           feed.marks, None, y_coin=y_coin, x_coin=x_coin)
            if signal and signal.legs:
                return signal
    # Fallback to the legacy pair only when the broader scan produced nothing.
    if {"BTC", "ETH"} <= feed.marks.keys():
        return pairs(_candles(feed, "ETH", 3600), _candles(feed, "BTC", 3600), feed.marks, None)
    return None


def _funding_signal(feed: MarketData, active: dict | None, now: int) -> tuple[Signal | None, str]:
    if active:
        coin = active["legs"][0]["symbol"]
        alt = active["legs"][1]["symbol"]
        base = alt.split(":", 1)[1] if alt.startswith("BYBIT:") else "BTC"
        rates = feed.bybit_funding.get(base)
        hyper_rate = feed.market.get(coin, {}).get("funding")
        if rates is None and base == "BTC" and feed.funding_quotes is not None:
            hyper_rate = hyper_rate if hyper_rate is not None else feed.funding_quotes[0]
            rates = feed.funding_quotes[1:]
        if rates is None or hyper_rate is None:
            return None, "waiting for active funding quote"
        return funding(hyper_rate, *rates, now, active, coin=coin, alt_symbol=alt), "processed"

    best = None
    for coin, hyper_rate, alt_rate, hours in feed.funding_candidates():
        differential = abs(hyper_rate - alt_rate / hours) if hours > 0 else 0.0
        if best is None or differential > best[0]:
            best = (differential, coin, hyper_rate, alt_rate, hours)
    if best is not None:
        _, coin, hyper_rate, alt_rate, hours = best
        return funding(hyper_rate, alt_rate, hours, now, None,
                       coin=coin, alt_symbol=bybit_alt(coin)), "processed"
    # Default BTC/Bybit pair when the matched scan has no usable candidate.
    if feed.funding_quotes is not None:
        return funding(*feed.funding_quotes, now, None), "processed"
    return None, "waiting for fresh Hyperliquid and Bybit quotes"


def select_signal(name: str, active: dict | None, feed: MarketData, now: int) -> tuple[Signal | None, str]:
    if name == "bollinger_reversion":
        if active:
            coin = active["legs"][0]["symbol"]
            return bollinger(_candles(feed, coin, 300), active, coin), "processed"
        if not any(_candles(feed, coin, 300) for coin in liquid_universe(feed)):
            return None, "waiting for 5m candles and quotes"
        return _best_bollinger(feed), "processed"
    if name == "ny_opening_range":
        if active:
            coin = active["legs"][0]["symbol"]
            return opening_range(_candles(feed, coin, 300), now, active, coin), "processed"
        if not any(_candles(feed, coin, 300) for coin in liquid_universe(feed)):
            return None, "waiting for session candles and quotes"
        return _best_opening_range(feed, now), "processed"
    if name == "pairs_trading":
        if active:
            return _best_pairs(feed, active), "processed"
        if not any(len(_candles(feed, coin, 3600)) >= 121 for coin in liquid_universe(feed)):
            return None, "waiting for synchronized hourly data"
        return _best_pairs(feed, None), "processed"
    if name == "cross_sectional_momentum":
        coins = tuple(coin for coin in liquid_universe(feed) if len(_candles(feed, coin, 3600)) >= 25)
        if len(coins) < 2:
            return None, "waiting for hourly markets"
        hourly = {coin: _candles(feed, coin, 3600) for coin in coins}
        return momentum(hourly, coins), "processed"
    if name == "funding_arbitrage":
        return _funding_signal(feed, active, now)
    if name == "btc_candle_turn":
        if feed.book is None:
            return None, "waiting for fresh BTC bid and ask"
        return candle_turn(now, active), "processed"
    raise ValueError(f"Unknown strategy {name}")


MAX_HOLD = {"bollinger_reversion": 3600, "ny_opening_range": 21600, "pairs_trading": 48 * 3600,
            "funding_arbitrage": 48 * 3600}


def run_strategy(name: str, state: dict, feed: MarketData, now: int,
                 events: list[tuple], *, freshness: dict | None = None) -> str:
    if name == "book_imbalance_maker":
        return maker(state, feed, now, events)

    active = state["active"]
    if freshness is None:
        freshness = _candle_freshness(name, feed, now, active)
    stale_candles = bool(freshness and freshness["status"] == "stale")
    if not active and stale_candles:
        halt = check_circuit_breaker(state, portfolio_equity(state, feed.marks), now)
        return _freshness_status(f"halted: {halt}" if halt else "processed", freshness)
    if (active and name == "cross_sectional_momentum" and feed.pool
            and any(leg["symbol"] not in feed.pool for leg in active["legs"])
            and all(leg["symbol"] in feed.marks for leg in active["legs"])):
        accrue_funding(active, state, feed, now, events)
        close_trade(state, feed, now, events, "Left liquid universe")
        return _freshness_status("processed", freshness)
    signal, status = select_signal(name, active, feed, now)
    if active and not all(leg["symbol"] in feed.marks for leg in active["legs"]):
        check_circuit_breaker(state, None, now)
        return _freshness_status("waiting for active position marks", freshness)
    if active:
        funded = accrue_funding(active, state, feed, now, events,
                                force=name == "funding_arbitrage" and signal is not None and not signal.legs)
        halt = check_circuit_breaker(state, portfolio_equity(state, feed.marks), now)
        if name == "funding_arbitrage" and (status != "processed" or not funded):
            return "waiting for both funding histories"
    else:
        halt = check_circuit_breaker(state, portfolio_equity(state, feed.marks), now)
    if active and name in MAX_HOLD and now - active["opened"] >= MAX_HOLD[name]:
        close_trade(state, feed, now, events, "Maximum holding time")
        return _freshness_status(status, freshness)
    if status != "processed" or signal is None:
        result = f"halted: {halt}" if (halt and not state["active"]) else status
        return _freshness_status(result, freshness)

    if name == "cross_sectional_momentum":
        if state["last_key"] != signal.key:
            held = tuple(leg["symbol"] for leg in active["legs"]) if active else ()
            ranked = tuple(symbol for symbol, _, _ in signal.legs)
            if set(held) != set(ranked):
                if active:
                    close_trade(state, feed, now, events, "Hourly basket rebalance")
                if not halt and not stale_candles:
                    open_trade(state, signal, feed, now, events)
            if not stale_candles:
                state["last_key"] = signal.key
    elif active and not signal.legs:
        close_trade(state, feed, now, events, signal.reason)
    elif not active and signal.legs and state["last_key"] != signal.key:
        if halt:
            return f"halted: {halt}"
        open_trade(state, signal, feed, now, events)
        state["last_key"] = signal.key
    result = f"halted: {halt}" if (halt and not state["active"]) else status
    return _freshness_status(result, freshness)


def scan(book: PortfolioBook, feed: MarketData) -> None:
    now = int(time.time())
    previous_states = {name: book.load(name) for name in STRATEGIES}
    active_coins = tuple(dict.fromkeys(
        leg["symbol"] for state in previous_states.values() if state.get("active")
        for leg in state["active"]["legs"] if not leg["symbol"].startswith("BYBIT:")
    ))
    feed.poll(now, active_coins=active_coins)
    health = {}
    for name in STRATEGIES:
        previous = previous_states[name]
        freshness = _candle_freshness(name, feed, now, previous.get("active"))
        state = json.loads(json.dumps(previous))
        events: list[tuple] = []
        try:
            status = run_strategy(name, state, feed, now, events, freshness=freshness)
            if state != previous or events:
                book.save(name, state, events)
            # Refresh from the committed journal, including after errors or restarts.
            book.export(name)
        except (OSError, sqlite3.Error, ValueError, TypeError, ArithmeticError, KeyError) as error:
            status = f"error: {type(error).__name__}"
            state = book.load(name)
            events.clear()
        legs = state["active"]["legs"] if state["active"] else []
        marks_available = all(leg["symbol"] in feed.marks for leg in legs)
        unrealized = (sum((feed.marks[leg["symbol"]] - leg["entry"]) * leg["side"] * leg["qty"]
                          for leg in legs) if marks_available else None)
        health[name] = {"status": status, "events_this_cycle": len(events),
                        "positions": [{**leg} for leg in legs],
                        "equity_usd": round(state["balance"] + unrealized, 4) if unrealized is not None else None}
        if freshness is not None:
            health[name]["data_freshness"] = freshness
    with atomic_text(book.directory / "health.json") as output:
        json.dump({
            "updated_utc": utc(now),
            "universe": {
                "coin_count": len(feed.pool),
                "updated_utc": utc(feed.universe_updated) if feed.universe_updated else None,
                "candle_requests_last_poll": feed.candle_requests_this_poll,
                "rate_limited_until_utc": (utc(feed.rate_limited_until)
                                           if feed.rate_limited_until > now else None),
            },
            "feeds": feed.errors,
            "strategies": health,
        }, output, indent=2)
    print(f"{utc(now)} scan complete: " + "; ".join(f"{name}={value['status']}"
                                                   for name, value in health.items()), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("logs/local_strategies"))
    parser.add_argument("--once", action="store_true", help="Fetch data and process one scan")
    parser.add_argument("--min-volume-usd", type=float, default=10_000_000.0,
                        help="Only quote coins with at least this 24h volume")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with (args.output / ".runner.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("These local portfolios already have a runner")
        book = PortfolioBook(args.output)
        feed = MarketData(min_volume_usd=args.min_volume_usd)
        for name in STRATEGIES:
            book.export(name)
        while True:
            scan(book, feed)
            if args.once:
                return 0
            clock = time.time()
            next_poll = (int(clock - 1) // POLL_SECONDS + 1) * POLL_SECONDS + 1
            time.sleep(max(0.25, next_poll - clock))


if __name__ == "__main__":
    raise SystemExit(main())

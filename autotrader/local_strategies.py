"""Signal rules for the seven local cryptocurrency paper portfolios."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timezone
from math import log
from statistics import fmean, pstdev
from zoneinfo import ZoneInfo


STRATEGIES = (
    "bollinger_reversion",
    "ny_opening_range",
    "pairs_trading",
    "cross_sectional_momentum",
    "funding_arbitrage",
)
# Legacy fallback list, still used when the live universe is unavailable.
COINS = ("BTC", "ETH", "SOL", "XRP", "HYPE")
FIVE_MINUTES = 300
NEW_YORK = ZoneInfo("America/New_York")
FUNDING_ALT = "BYBIT:BTC"
MIN_DAILY_VOLUME_USD = 10_000_000.0


def bybit_alt(coin: str) -> str:
    return f"BYBIT:{coin}"


@dataclass(frozen=True)
class Candle:
    opened: int
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class Signal:
    key: int
    legs: tuple[tuple[str, int, float], ...] = ()
    reason: str = ""
    data: dict[str, float] | None = None


def bollinger(candles: list[Candle], active: dict | None, coin: str = "BTC") -> Signal | None:
    if len(candles) < 22:
        return None
    prior, now = candles[-2:]
    closes = [bar.close for bar in candles[-22:-2]]
    center = fmean(closes)
    width = 2 * pstdev(closes)
    if active:
        side = active["legs"][0]["side"]
        target = active["data"]["target"]
        stop = active["data"]["stop"]
        if side * (now.close - target) >= 0 or side * (now.close - stop) <= 0:
            return Signal(now.opened, reason="Bollinger target or stop")
    elif width / center >= 0.003:
        if prior.close < center - width < now.close < center:
            return Signal(now.opened, ((coin, 1, 1),), "Returned inside lower band",
                          {"target": center, "stop": prior.low - width / 4,
                           "score": abs(prior.close - center) / width})
        if prior.close > center + width > now.close > center:
            return Signal(now.opened, ((coin, -1, 1),), "Returned inside upper band",
                          {"target": center, "stop": prior.high + width / 4,
                           "score": abs(prior.close - center) / width})
    return None


def opening_range(candles: list[Candle], now: int, active: dict | None,
                  coin: str = "BTC") -> Signal | None:
    local = datetime.fromtimestamp(now, NEW_YORK)
    if local.weekday() >= 5:
        return None
    start = int(datetime.combine(local.date(), time(9, 30), NEW_YORK).timestamp())
    elapsed = now - start
    if active and elapsed >= 6 * 3600:
        return Signal(start, reason="New York session time exit")
    opening = {bar.opened: bar for bar in candles if start <= bar.opened < start + 900}
    if len(opening) != 3 or len(candles) < 2:
        return None
    high = max(bar.high for bar in opening.values())
    low = min(bar.low for bar in opening.values())
    width = high - low
    prior, latest = candles[-2:]
    if active:
        side = active["legs"][0]["side"]
        target = active["data"]["target"]
        stop = active["data"]["stop"]
        if side * (latest.close - target) >= 0 or side * (latest.close - stop) <= 0:
            return Signal(start, reason="Opening-range stop or target")
    elif 900 <= elapsed < 3 * 3600 and latest.opened >= start + 900 and width > 0:
        if prior.close <= high < latest.close:
            return Signal(start, ((coin, 1, 1),), "Above New York opening range",
                          {"target": latest.close + width, "stop": high,
                           "score": (latest.close - high) / width})
        if prior.close >= low > latest.close:
            return Signal(start, ((coin, -1, 1),), "Below New York opening range",
                          {"target": latest.close - width, "stop": low,
                           "score": (low - latest.close) / width})
    return None


def pairs(y_candles: list[Candle], x_candles: list[Candle], marks: dict[str, float],
          active: dict | None, *, y_coin: str = "ETH", x_coin: str = "BTC") -> Signal | None:
    # Fit log(y) against log(x) on earlier aligned closes. A residual AR(1)
    # filter rejects slow or unstable spreads. This is not a cointegration test.
    if not y_candles or x_coin not in marks or y_coin not in marks:
        return None
    if active:
        model = active["data"]
        z = (log(marks[y_coin]) - model["beta"] * log(marks[x_coin])
             - model["center"]) / model["scale"]
        side = active["legs"][0]["side"]
        if side * z >= -0.25 or side * z <= -4:
            return Signal(y_candles[-1].opened, reason="Pairs convergence or residual stop")
        return None

    x_by_time = {bar.opened: bar.close for bar in x_candles}
    aligned = [(log(x_by_time[bar.opened]), log(bar.close))
               for bar in y_candles if bar.opened in x_by_time]
    if len(aligned) < 121:
        return None
    xs, ys = zip(*aligned[-121:-1])
    x_mean, y_mean = fmean(xs), fmean(ys)
    variance = sum((x - x_mean) ** 2 for x in xs)
    if variance <= 0:
        return None
    beta = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys)) / variance
    if not 0.25 <= beta <= 3:
        return None
    residual = [y - beta * x for x, y in zip(xs, ys)]
    center = fmean(residual)
    scale = pstdev(residual)
    lagged = [value - center for value in residual[:-1]]
    lag_variance = sum(value ** 2 for value in lagged)
    if scale < 0.001 or lag_variance <= 0:
        return None
    persistence = sum(x * (y - center) for x, y in zip(lagged, residual[1:])) / lag_variance
    if not 0 <= persistence <= 0.94:
        return None
    current_x, current_y = aligned[-1]
    z = (current_y - beta * current_x - center) / scale
    if 2 <= abs(z) < 4:
        side = -1 if z > 0 else 1
        model = {"beta": beta, "center": center, "scale": scale,
                 "y_coin": y_coin, "x_coin": x_coin}
        return Signal(y_candles[-1].opened, ((y_coin, side, 1), (x_coin, -side, beta)),
                      "Pairs spread deviation", model)
    return None


def momentum(candles: dict[str, list[Candle]], coins: tuple[str, ...] | None = None) -> Signal | None:
    coins = tuple(coins or COINS)
    usable = [coin for coin in coins if len(candles.get(coin, ())) >= 25]
    if len(usable) < 2:
        return None
    latest = max(candles[coin][-1].opened for coin in usable)
    # Rolling candle batches can leave a coin one bar behind; keep only the
    # current hour so the ranking compares the same period.
    usable = [coin for coin in usable if candles[coin][-1].opened == latest]
    if len(usable) < 2:
        return None
    rank = sorted(usable, key=lambda coin: candles[coin][-1].close / candles[coin][-25].close,
                  reverse=True)
    longs = [coin for coin in rank[:2] if candles[coin][-1].close > candles[coin][-25].close]
    return Signal(latest, tuple((coin, 1, 1) for coin in longs), "Hourly momentum ranking")


def funding(hyper_rate: float, other_rate: float, other_hours: float, now: int,
            active: dict | None, *, coin: str = "BTC",
            alt_symbol: str = FUNDING_ALT) -> Signal | None:
    if other_hours <= 0:
        return None
    differential = hyper_rate - other_rate / other_hours
    side = -1 if differential > 0 else 1
    if active:
        if abs(differential) <= 0.00002 or side != active["legs"][0]["side"]:
            return Signal(now // 300, reason="Funding spread closed or reversed")
    # Require projected 48h difference to exceed modeled fees and execution costs.
    elif abs(differential) * 48 > 0.0035:
        return Signal(now // 300, ((coin, side, 1), (alt_symbol, -side, 1)),
                      "Cross-venue hourly funding differential")
    return None


def candle_turn(now: int, active: dict | None) -> Signal | None:
    boundary = now // 900 * 900
    if active:
        if now >= active["opened"] + 60:
            return Signal(boundary, reason="One-minute time exit")
    elif now - boundary <= 15:
        return Signal(boundary, (("BTC", 1, 1),), "BTC quarter-hour timing experiment")
    return None

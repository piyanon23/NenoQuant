"""Deterministic exits and protective stops for existing positions."""
from __future__ import annotations

from math import isclose, isfinite

from autotrader.schemas import (
    AccountRules,
    AccountState,
    AutotraderConfig,
    MarketDetail,
    Position,
    PositionAction,
    RiskConfig,
)


def _reversal_reason(position: Position, market: MarketDetail) -> str | None:
    short_term = market.timeframes.get("15m")
    if short_term is None:
        return None

    hourly = market.timeframes.get("1h")
    is_long = position.side == "long"
    adverse_trend = "down" if is_long else "up"
    if (
        position.unrealizedPnlUsd < 0
        and short_term.trend == adverse_trend
        and hourly is not None
        and hourly.trend == adverse_trend
    ):
        return "15m and 1h trends reversed against a losing position."

    rsi = short_term.rsi14
    macd = short_term.macd
    if rsi is None:
        return None
    if is_long:
        adverse_rsi = rsi <= 35
        adverse_macd = macd.cross == "down" or (
            macd.histPct is not None and macd.histPct < 0 and macd.histRising is False
        )
    else:
        adverse_rsi = rsi >= 65
        adverse_macd = macd.cross == "up" or (
            macd.histPct is not None and macd.histPct > 0 and macd.histRising is True
        )
    if adverse_rsi and adverse_macd:
        return "15m RSI and MACD confirm a strong reversal against the position."
    return None


def _current_stop_price(position: Position) -> float | None:
    prices = []
    if position.stopLossPx is not None and isfinite(position.stopLossPx) and position.stopLossPx > 0:
        prices.append(position.stopLossPx)
    protection = (position.model_extra or {}).get("protection")
    if isinstance(protection, list):
        for order in protection:
            if not isinstance(order, dict) or order.get("kind") != "sl":
                continue
            raw_price = order.get("price")
            if isinstance(raw_price, bool) or not isinstance(raw_price, (int, float, str)):
                continue
            try:
                price = float(raw_price)
            except (ValueError, OverflowError):
                continue
            if isfinite(price) and price > 0:
                prices.append(price)
    # If the representations disagree, do not replace the tighter reported stop.
    tightest = max if position.side == "long" else min
    return tightest(prices, default=None)


def _breakeven_action(
    position: Position,
    market: MarketDetail,
    rules: AccountRules,
    risk: RiskConfig,
) -> PositionAction | None:
    if not position.returnOnMarginPct >= risk.breakeven_trigger_roe_pct:
        return None
    price = market.price
    entry = position.entryPx
    if not (isfinite(price) and price > 0 and isfinite(entry) and entry > 0):
        return None

    direction = 1 if position.side == "long" else -1
    target_stop = entry * (1 + direction * risk.breakeven_lock_buffer_pct / 100)
    current_stop = _current_stop_price(position)
    if current_stop is not None and (
        direction * (current_stop - target_stop) >= 0
        or isclose(current_stop, target_stop, rel_tol=1e-12)
    ):
        return None

    distance = direction * (price - target_stop) / price * 100
    market_limit = market.max_sl_for_leverage(position.leverage)
    if distance <= 0 or market_limit is None or not isfinite(market_limit):
        return None
    min_stop = max(0.5, rules.stopLossPct.min)
    max_stop = min(25.0, rules.stopLossPct.max, market_limit)
    if max_stop < min_stop:
        return None

    stop_pct = min(max(distance, min_stop), max_stop)
    new_stop = price * (1 - direction * stop_pct / 100)
    if direction * (new_stop - entry) < 0:
        return None
    if current_stop is not None and (
        direction * (new_stop - current_stop) <= 0
        or isclose(new_stop, current_stop, rel_tol=1e-12)
    ):
        return None
    return PositionAction(
        action="set_protection",
        coin=position.coin,
        stopLossPct=stop_pct,
        reason="Move the stop toward the buffered breakeven level after the ROE trigger.",
    )


def evaluate_positions(
    account: AccountState,
    markets_by_coin: dict[str, MarketDetail],
    config: AutotraderConfig,
) -> list[PositionAction]:
    """Return actionable changes, with closes prioritized within the batch limit."""
    limit = min(3, account.rules.maxActionsPerCall)
    if limit <= 0:
        return []
    risk = config.risk
    target = risk.equity_target_usd
    if target is not None and account.equityUsd >= target:
        return [
            PositionAction(
                action="close",
                coin=position.coin,
                fraction=1.0,
                urgency="high",
                reason="Account equity target reached.",
            )
            for position in account.positions[:limit]
        ]

    closes: list[PositionAction] = []
    stops: list[PositionAction] = []
    for position in account.positions:
        market = markets_by_coin.get(position.coin)
        if market is None or market.coin != position.coin:
            continue
        reason = _reversal_reason(position, market)
        if reason is not None:
            closes.append(
                PositionAction(action="close", coin=position.coin, fraction=1.0, reason=reason)
            )
        else:
            action = _breakeven_action(position, market, account.rules, risk)
            if action is not None:
                stops.append(action)
    return (closes + stops)[:limit]

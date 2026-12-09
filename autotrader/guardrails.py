"""Deterministic validation before a trade decision is sent to Privyn."""
from __future__ import annotations

from math import isfinite

from autotrader.schemas import (
    AccountRules,
    AccountState,
    AutotraderConfig,
    GuardrailResult,
    MarketDetail,
    TradeDecision,
)


def _protection_violations(
    decision: TradeDecision,
    rules: AccountRules,
    market: MarketDetail | None,
    leverage: int | None,
) -> list[str]:
    violations: list[str] = []
    stop = decision.stopLossPct
    if stop is not None:
        min_stop = max(0.5, rules.stopLossPct.min)
        max_stop = min(25.0, rules.stopLossPct.max)
        if not min_stop <= stop <= max_stop:
            violations.append(f"stopLossPct must be between {min_stop:g} and {max_stop:g}.")
        if market is not None and leverage is not None:
            market_limit = market.max_sl_for_leverage(leverage)
            if market_limit is None or not isfinite(market_limit):
                violations.append("Market stop-loss limit is unavailable for the leverage.")
            elif stop > market_limit:
                violations.append(f"stopLossPct exceeds the market limit of {market_limit:g}.")

    take_profit = decision.takeProfitPct
    if take_profit is not None:
        min_tp = max(0.5, rules.takeProfitPct.min)
        max_tp = min(300.0, rules.takeProfitPct.max)
        if not min_tp <= take_profit <= max_tp:
            violations.append(f"takeProfitPct must be between {min_tp:g} and {max_tp:g}.")
    return violations


def _entry_violations(
    decision: TradeDecision,
    account: AccountState,
    market: MarketDetail | None,
    config: AutotraderConfig,
    last_coin_action_minutes_ago: float | None,
) -> list[str]:
    risk = config.risk
    agent = account.agent
    violations: list[str] = []
    if agent.dailyLossLimitUsd > 0 and agent.pnl24hUsd <= -(
        agent.dailyLossLimitUsd * risk.daily_loss_stop_pct_of_limit
    ):
        violations.append("Daily loss stop has been reached.")
    if risk.equity_target_usd is not None and account.equityUsd >= risk.equity_target_usd:
        violations.append("Equity target has been reached.")
    caps = [c for c in (risk.max_open_positions, account.rules.maxPositions) if c is not None and c > 0]
    if caps and len(account.positions) >= min(caps):
        violations.append("Maximum open positions has been reached.")
    if decision.coin in account.unavailableMarkets:
        violations.append(f"{decision.coin} is unavailable for entry.")
    if decision.coin in account.cooldown_coins():
        violations.append(f"{decision.coin} is on platform cooldown.")
    if (
        last_coin_action_minutes_ago is not None
        and last_coin_action_minutes_ago < risk.per_coin_cooldown_minutes
    ):
        violations.append(f"{decision.coin} is within the per-coin cooldown.")

    if decision.side not in ("long", "short"):
        violations.append("A long or short side is required to open a position.")
    if market is None:
        violations.append("Matching market data is required to open a position.")

    size = decision.sizeUsd
    if size is None or not isfinite(size) or size <= 0 or size < account.rules.minOrderUsd:
        violations.append(f"sizeUsd must meet the minimum order of {account.rules.minOrderUsd:g}.")
    leverage = decision.leverage
    max_leverage = min(50, risk.max_leverage_cap, agent.maxLeverage)
    if market is not None:
        max_leverage = min(max_leverage, market.maxLeverage)
    if leverage is None or not 1 <= leverage <= max_leverage:
        violations.append(f"Leverage must be between 1x and {max_leverage}x.")
    elif size is not None and isfinite(size):
        margin = min(account.freeMarginUsd, account.freeMarginUsd * risk.margin_allocation_pct)
        if agent.maxTradeMarginUsd > 0:
            margin = min(margin, agent.maxTradeMarginUsd)
        if agent.budgetUsd > 0:
            margin = min(margin, agent.budgetUsd - agent.marginInUseUsd)
        if size > margin * leverage:
            violations.append("sizeUsd exceeds the allowed margin at the requested leverage.")

    stop = decision.stopLossPct
    take_profit = decision.takeProfitPct
    if stop is None or take_profit is None:
        violations.append("Both stopLossPct and takeProfitPct are required to open a position.")
    elif stop > 0 and (take_profit / stop) + 1e-3 < risk.min_rr_ratio:
        violations.append(f"Reward-to-risk ratio is below {risk.min_rr_ratio:g}.")
    violations.extend(_protection_violations(decision, account.rules, market, leverage))

    if market is not None and leverage is not None and 1 <= leverage <= max_leverage:
        indicators = market.timeframes.get("15m")
        market_limit = market.max_sl_for_leverage(leverage)
        if indicators is None or not isfinite(indicators.atrPct) or indicators.atrPct < 0:
            violations.append("Valid 15m ATR is required to open a position.")
        elif market_limit is not None and isfinite(market_limit):
            max_stop = min(25.0, account.rules.stopLossPct.max, market_limit)
            if indicators.atrPct * risk.max_atr_to_sl_ratio > max_stop:
                violations.append("15m ATR exceeds the stop-loss capacity at this leverage.")
    return violations


def validate_decision(
    decision: TradeDecision,
    account: AccountState,
    market: MarketDetail | None,
    config: AutotraderConfig,
    last_coin_action_minutes_ago: float | None = None,
) -> GuardrailResult:
    """Validate an action and return the decision with a Privyn-safe reason."""
    if len(decision.reason) > 300:
        decision = decision.model_copy(update={"reason": decision.reason[:300]})
    if decision.action == "hold":
        return GuardrailResult(approved=True, decision=decision)

    violations: list[str] = []
    if not config.risk.min_confidence <= decision.confidence <= 1.0:
        violations.append(
            f"Confidence must be at least {config.risk.min_confidence:g} and at most 1."
        )
    if account.rules.maxActionsPerCall < 1:
        violations.append("Platform action limit does not allow an action.")
    if market is not None and market.coin != decision.coin:
        market = None

    if decision.action == "open":
        violations.extend(
            _entry_violations(decision, account, market, config, last_coin_action_minutes_ago)
        )
    elif decision.action in ("close", "set_protection"):
        position = next((p for p in account.positions if p.coin == decision.coin), None)
        if position is None:
            violations.append(f"No open position for {decision.coin}.")
        if decision.action == "close":
            fraction = decision.fraction
            if fraction is None or not 0.1 <= fraction <= 1.0:
                violations.append("Close fraction must be between 0.1 and 1.0.")
        else:
            if decision.stopLossPct is None and decision.takeProfitPct is None:
                violations.append("A stop-loss or take-profit percentage is required.")
            if decision.stopLossPct is not None and market is None:
                violations.append("Matching market data is required to update the stop loss.")
            leverage = position.leverage if position is not None else None
            violations.extend(_protection_violations(decision, account.rules, market, leverage))
    else:
        violations.append("Unsupported trade action.")
    return GuardrailResult(approved=not violations, decision=decision, violations=violations)

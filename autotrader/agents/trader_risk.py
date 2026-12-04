"""Deep-model trade proposal and account-aware risk review."""

import json
from collections.abc import Mapping
from math import isfinite
from typing import Any

from autotrader.schemas import RiskConfig, TradeDecision

from .state import ModelResponseError, TradingState, invoke_model


_DECISION_FORMAT = (
    "Return one JSON object matching the TradeDecision schema. "
    "An open requires side, leverage, sizeUsd (USD notional), stopLossPct and takeProfitPct. "
    "A close requires fraction. For set_protection, give at least one percentage distance "
    "from current price. For hold, omit order fields. Keep reason within 300 characters "
    "and leave bull_summary and bear_summary to the graph.\n"
    + json.dumps(TradeDecision.model_json_schema(), separators=(",", ":"))
)


def _ask_for_decision(llm: Any, prompt: str, coin: str) -> TradeDecision:
    response = invoke_model(llm, f"{prompt}\n{_DECISION_FORMAT}")
    try:
        if isinstance(response, TradeDecision):
            response = response.model_dump()
        if isinstance(response, str):
            response = response.strip()
            if response.startswith("```") and response.endswith("```"):
                response = response.partition("\n")[2][:-3]
            response = json.loads(response)
        if not isinstance(response, Mapping):
            raise ValueError("Expected a trade decision object.")
        data = dict(response)
        if isinstance(data.get("reason"), str):
            data["reason"] = data["reason"][:300]
        decision = TradeDecision.model_validate(data)
        if decision.coin != coin:
            raise ValueError("Decision coin does not match the candidate.")
    except ValueError as exc:
        raise ModelResponseError("Model returned an invalid trade decision.") from exc
    return decision


def hold_decision(state: TradingState, reason: str, risk_notes: str = "") -> TradeDecision:
    candidate = state["candidate"]
    return TradeDecision(
        action="hold",
        coin=candidate.coin,
        playbook=candidate.playbook,
        reason=reason[:300],
        bull_summary=state.get("bull_summary", ""),
        bear_summary=state.get("bear_summary", ""),
        risk_notes=risk_notes or reason or "No trade was approved.",
    )


def trader_agent(state: TradingState, llm: Any) -> dict[str, TradeDecision]:
    candidate = state["candidate"]
    prompt = (
        f"Trader Agent for {candidate.coin} crypto perpetuals. Propose a trade or hold "
        "based on the evidence. Reconcile both sides and explain the setup.\n"
        f"Screened {candidate.side} {candidate.playbook} (score {candidate.score}/100), "
        f"suggested leverage {candidate.suggested_leverage}x, "
        f"stop {candidate.suggested_sl_pct}%, target {candidate.suggested_tp_pct}%. "
        f"Free margin USD {state['account'].freeMarginUsd}.\n"
        f"Technical report: {state['technical_report']}\n"
        f"Derivatives and regime report: {state['derivatives_report']}\n"
        f"Bull case: {state.get('bull_summary', '')}\n"
        f"Bear case: {state.get('bear_summary', '')}"
    )
    try:
        return {"proposal": _ask_for_decision(llm, prompt, candidate.coin)}
    except ModelResponseError as exc:
        return {"proposal": hold_decision(state, f"Trader Agent: {exc}")}


def _check_order(state: TradingState, decision: TradeDecision, risk: RiskConfig) -> str:
    account = state["account"]
    rules = account.rules
    coin = decision.coin
    if decision.action == "open":
        if coin in account.open_position_coins():
            return "The account already has a position in this coin."
        if len(account.positions) >= min(rules.maxPositions, risk.max_open_positions):
            return "The account has reached its open position limit."

        leverage = decision.leverage
        size = decision.sizeUsd
        if (
            decision.side is None or leverage is None or size is None
            or decision.stopLossPct is None or decision.takeProfitPct is None
        ):
            return "The entry is missing required order fields."
        market = state["candidate"].market
        if leverage > min(market.maxLeverage, risk.max_leverage_cap, account.agent.maxLeverage):
            return "The entry exceeds the allowed leverage."
        margin_limit = account.freeMarginUsd * min(risk.margin_allocation_pct, 1.0)
        if account.agent.maxTradeMarginUsd > 0:
            margin_limit = min(margin_limit, account.agent.maxTradeMarginUsd)
        if not isfinite(size) or not rules.minOrderUsd <= size <= margin_limit * leverage:
            return "The order size is outside the account's available range."
        stop_cap = market.max_sl_for_leverage(leverage)
        if stop_cap is not None and decision.stopLossPct > stop_cap:
            return "The stop exceeds the market cap at the selected leverage."
    elif coin not in account.open_position_coins():
        return "The account has no position in this coin to manage."
    elif decision.action == "close" and decision.fraction is None:
        return "The close order is missing its fraction."
    elif (
        decision.action == "set_protection"
        and decision.stopLossPct is None
        and decision.takeProfitPct is None
    ):
        return "The protection order has no stop or target."

    for value, bounds in (
        (decision.stopLossPct, rules.stopLossPct),
        (decision.takeProfitPct, rules.takeProfitPct),
    ):
        if value is not None and not bounds.min <= value <= bounds.max:
            return "The protection distances are outside the account's allowed range."
    return ""


def risk_manager(state: TradingState, llm: Any, settings: RiskConfig) -> dict[str, TradeDecision]:
    candidate = state["candidate"]
    market = candidate.market
    account = state["account"]
    proposal = state["proposal"]
    if proposal.action == "hold":
        return {"decision": hold_decision(state, proposal.reason, proposal.risk_notes)}

    positions = [
        position.model_dump(include={"coin", "side", "sizeUsd", "marginUsd", "leverage"})
        for position in account.positions
    ]
    prompt = (
        f"Risk Manager for {candidate.coin} crypto perpetuals. Review the proposed order "
        "against the account snapshot and risk settings. Return a complete reviewed decision "
        "with risk_notes. Use hold if the trade is unsuitable. If retaining the trade, "
        "keep its coin, action and entry side.\n"
        f"Proposal: {proposal.model_dump_json(exclude={'bull_summary', 'bear_summary'})}\n"
        f"Free margin USD {account.freeMarginUsd}, max trade margin USD "
        f"{account.agent.maxTradeMarginUsd}, 24h PnL USD {account.agent.pnl24hUsd}, "
        f"daily loss limit USD {account.agent.dailyLossLimitUsd}.\n"
        f"Open positions: {json.dumps(positions)}\n"
        f"Unavailable: {candidate.coin in account.unavailableMarkets}, "
        f"cooldown: {candidate.coin in account.cooldown_coins()}.\n"
        f"Current price {market.price}, market max leverage {market.maxLeverage}x, "
        f"stop caps by leverage: {json.dumps(market.maxStopLossPctAt)}.\n"
        f"Account rules: {account.rules.model_dump_json()}\n"
        f"Risk settings: {settings.model_dump_json()}"
    )
    try:
        reviewed = _ask_for_decision(llm, prompt, candidate.coin)
    except ModelResponseError as exc:
        return {"decision": hold_decision(state, f"Risk Manager: {exc}")}

    if reviewed.action == "hold":
        return {"decision": hold_decision(state, reviewed.reason, reviewed.risk_notes)}
    if reviewed.action != proposal.action or (
        reviewed.action == "open" and reviewed.side != proposal.side
    ):
        return {"decision": hold_decision(state, "Risk review changed the proposed action or entry side.")}
    issue = _check_order(state, reviewed, settings)
    if issue:
        notes = f"{reviewed.risk_notes}\n{issue}" if reviewed.risk_notes else issue
        return {"decision": hold_decision(state, issue, notes)}
    return {
        "decision": reviewed.model_copy(
            update={
                "playbook": reviewed.playbook or proposal.playbook or candidate.playbook,
                "bull_summary": state.get("bull_summary", ""),
                "bear_summary": state.get("bear_summary", ""),
                "risk_notes": reviewed.risk_notes or reviewed.reason or "Risk review accepted the order.",
            },
        )
    }

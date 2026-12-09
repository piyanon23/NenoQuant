"""Unified Decision Engine supporting `rule_only`, `single_veto`, and `multi_agent`.

Also provides live `supertrend_ema` signal detection (the #1 backtest champion
on Hyperliquid 1h [PF 1.76] and 15m [PF 1.55]).
"""
from __future__ import annotations

import json
import re
from typing import Any

from autotrader.agents.graph import run_trading_agents
from autotrader.agents.state import invoke_model
from autotrader.backtest import _strat_supertrend_ema, precompute_indicators
from autotrader.schemas import (
    AccountState,
    AutotraderConfig,
    CandidateSetup,
    MarketDetail,
    RegimeSnapshot,
    TradeDecision,
)


def _compute_order_size_usd(
    account: AccountState,
    leverage: int,
    config: AutotraderConfig,
) -> float:
    alloc_margin = account.freeMarginUsd * config.risk.margin_allocation_pct
    if account.agent.maxTradeMarginUsd > 0:
        alloc_margin = min(alloc_margin, account.agent.maxTradeMarginUsd)
    size_usd = alloc_margin * leverage
    if config.risk.fixed_notional_usd is not None and config.risk.fixed_notional_usd > 0:
        size_usd = min(size_usd, config.risk.fixed_notional_usd)
    return round(max(0.0, size_usd), 2)


def _rule_based_decision(
    candidate: CandidateSetup,
    account: AccountState,
    config: AutotraderConfig,
) -> TradeDecision:
    if candidate.score < config.rule_min_score:
        return TradeDecision(
            action="hold",
            coin=candidate.coin,
            confidence=round(min(0.99, candidate.score / 100.0), 2),
            playbook=candidate.playbook,
            reason=(
                f"Score {candidate.score:.1f} below rule_min_score "
                f"({config.rule_min_score:.1f})."
            ),
        )

    size_usd = _compute_order_size_usd(account, candidate.suggested_leverage, config)
    if size_usd < account.rules.minOrderUsd:
        return TradeDecision(
            action="hold",
            coin=candidate.coin,
            confidence=round(min(0.99, candidate.score / 100.0), 2),
            playbook=candidate.playbook,
            reason=(
                f"Computed order size ${size_usd:.2f} below minOrderUsd "
                f"(${account.rules.minOrderUsd:.2f})."
            ),
        )

    conf = round(max(config.risk.min_confidence, min(0.95, candidate.score / 100.0)), 2)
    reason = (
        f"{candidate.coin} {candidate.suggested_leverage}x {candidate.side.upper()} "
        f"[{candidate.playbook}] score={candidate.score:.0f}: "
        + "; ".join(candidate.reasons[:3])
    )[:300]

    return TradeDecision(
        action="open",
        coin=candidate.coin,
        side=candidate.side,
        leverage=candidate.suggested_leverage,
        sizeUsd=size_usd,
        stopLossPct=candidate.suggested_sl_pct,
        takeProfitPct=candidate.suggested_tp_pct,
        confidence=conf,
        playbook=candidate.playbook,
        reason=reason,
    )


def _parse_veto_json(raw_text: str) -> tuple[bool, str]:
    text = raw_text.strip()
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match:
        try:
            data = json.loads(match.group(0))
            approve = bool(data.get("approve", False))
            reason = str(data.get("reason", "")).strip() or ("Approved by single_veto" if approve else "Vetoed by single_veto")
            return approve, reason[:280]
        except json.JSONDecodeError:
            pass
    upper = text.upper()
    if "APPROVE" in upper and "VETO" not in upper and "HOLD" not in upper:
        return True, text[:280]
    return False, (text[:280] or "Vetoed due to unparseable LLM response.")


def _single_veto_decision(
    candidate: CandidateSetup,
    account: AccountState,
    regime: RegimeSnapshot,
    config: AutotraderConfig,
    llm: Any,
) -> TradeDecision:
    base = _rule_based_decision(candidate, account, config)
    if base.action != "open":
        return base
    if llm is None:
        return TradeDecision(
            action="hold",
            coin=candidate.coin,
            confidence=0.0,
            playbook=candidate.playbook,
            reason="single_veto mode requires an active LLM (or switch to rule_only).",
        )

    mkt = candidate.market
    prompt = (
        f"You are a strict crypto perpetuals Risk Veto filter for {candidate.coin}.\n"
        f"Proposed trade: {candidate.side.upper()} {candidate.suggested_leverage}x "
        f"[{candidate.playbook}] score={candidate.score:.1f}, "
        f"entry=${mkt.price}, SL={candidate.suggested_sl_pct}%, TP={candidate.suggested_tp_pct}%.\n"
        f"Support={mkt.support}, Resistance={mkt.resistance}, VWAP dist={mkt.vwap24hDistPct}%, "
        f"Funding={mkt.fundingHourlyPct}%/h, 24h RangePos={mkt.range24h.positionPct}%.\n"
        f"Regime={regime.zone} ({regime.score:.1f}/100). Reasons={candidate.reasons}.\n"
        "Check ONLY for obvious structural traps (e.g., SL placed inside support/resistance, "
        "entering directly into a major S/R wall, extreme crowding against the trade).\n"
        'Reply ONLY with compact JSON: {"approve": true|false, "reason": "one short line"}'
    )
    try:
        raw = invoke_model(llm, prompt)
        approve, note = _parse_veto_json(str(raw))
    except Exception as exc:
        return TradeDecision(
            action="hold",
            coin=candidate.coin,
            confidence=0.0,
            playbook=candidate.playbook,
            reason=f"single_veto LLM error: {exc}"[:300],
            risk_notes=str(exc)[:280],
        )

    if approve:
        base.risk_notes = f"single_veto APPROVED: {note}"
        return base

    return TradeDecision(
        action="hold",
        coin=candidate.coin,
        confidence=base.confidence,
        playbook=candidate.playbook,
        reason=f"Vetoed: {note}"[:300],
        risk_notes=f"single_veto REJECTED: {note}",
    )


def decide_for_candidate(
    candidate: CandidateSetup,
    account: AccountState,
    regime: RegimeSnapshot,
    config: AutotraderConfig,
    *,
    quick_llm: Any = None,
    deep_llm: Any = None,
) -> TradeDecision:
    """Route candidate through `rule_only`, `single_veto`, or `multi_agent`."""
    mode = config.decision_mode
    if mode == "rule_only":
        return _rule_based_decision(candidate, account, config)
    if mode == "single_veto":
        return _single_veto_decision(
            candidate,
            account,
            regime,
            config,
            llm=quick_llm or deep_llm,
        )
    return run_trading_agents(
        candidate,
        account,
        regime,
        config,
        quick_llm=quick_llm,
        deep_llm=deep_llm,
    )


def score_supertrend_ema(
    market: MarketDetail,
    candles: list[dict[str, float]],
    account: AccountState,
    regime: RegimeSnapshot,
    config: AutotraderConfig,
    *,
    bucket: str = "momentum",
) -> CandidateSetup | None:
    """Evaluate the backtest-proven `supertrend_ema` strategy on live candles."""
    if len(candles) < 60:
        return None
    ind = precompute_indicators(candles)
    i = len(candles) - 1
    side, sl_pct, tp_pct = _strat_supertrend_ema(ind, i)
    if side not in ("long", "short"):
        return None

    # Fit leverage and SL inside Privyn's maxStopLossPctAt + ATR limits
    max_lev = min(market.maxLeverage, config.risk.max_leverage_cap, account.agent.maxLeverage or 50)
    chosen_lev = 0
    chosen_sl = sl_pct
    for lev in range(max_lev, 0, -1):
        max_sl = market.max_sl_for_leverage(lev)
        if max_sl is None:
            continue
        if sl_pct <= max_sl:
            viable = account.freeMarginUsd * lev * 0.90
            if viable >= account.rules.minOrderUsd:
                chosen_lev = lev
                chosen_sl = round(max(account.rules.stopLossPct.min, min(sl_pct, max_sl)), 3)
                break
    if chosen_lev <= 0:
        return None

    chosen_tp = round(
        min(account.rules.takeProfitPct.max, max(tp_pct, chosen_sl * config.risk.min_rr_ratio)),
        3,
    )
    score = 82.0
    reasons = [
        f"Supertrend(10,3) flipped {side.upper()} aligned with EMA200",
        f"RSI14={ind['rsi14'][i]:.1f}",
    ]
    if regime.zone == "RISK_ON":
        score += 6.0 if side == "long" else -8.0
    elif regime.zone == "RISK_OFF":
        score += 6.0 if side == "short" else -8.0
    score = max(0.0, min(100.0, score))
    if score < config.screener.min_screener_score:
        return None

    return CandidateSetup(
        coin=market.coin,
        side=side,  # type: ignore[arg-type]
        playbook="supertrend_ema",
        score=score,
        bucket=bucket,  # type: ignore[arg-type]
        reasons=reasons,
        market=market,
        suggested_leverage=chosen_lev,
        suggested_sl_pct=chosen_sl,
        suggested_tp_pct=chosen_tp,
    )

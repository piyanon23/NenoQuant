"""Quick-model analysts for structure and crypto derivatives."""

import json
from typing import Any

from .state import TradingState, model_report


def technical_analyst(state: TradingState, llm: Any) -> dict[str, str]:
    candidate = state["candidate"]
    market = candidate.market
    data = {
        "price": market.price,
        "dataAgeSec": market.dataAgeSec,
        "timeframes": {
            timeframe: market.timeframes[timeframe].model_dump(exclude_none=True)
            for timeframe in ("5m", "15m", "1h", "4h")
            if timeframe in market.timeframes
        },
        "vwap24hDistPct": market.vwap24hDistPct,
        "support": market.support,
        "resistance": market.resistance,
        "maxStopLossPctAt": market.maxStopLossPctAt,
    }
    prompt = (
        f"Technical & Structure Analyst for {candidate.coin} crypto perpetuals. "
        f"Assess the {candidate.side} {candidate.playbook} at "
        f"{candidate.suggested_leverage}x with a {candidate.suggested_sl_pct}% stop. "
        "Summarize 5m/15m/1h/4h structure, VWAP, support and resistance, "
        "and how 15m ATR compares to the allowed stop at this leverage. "
        "Flag missing data and the price level that invalidates the setup.\n"
        f"{json.dumps(data)}"
    )
    return {"technical_report": model_report(llm, prompt)}


def derivatives_analyst(state: TradingState, llm: Any) -> dict[str, str]:
    candidate = state["candidate"]
    market = candidate.market
    regime = state["regime"]
    prompt = (
        f"Derivatives & Regime Analyst for {candidate.coin} crypto perpetuals. "
        f"Assess the {candidate.side} setup for funding cost, crowding and squeeze risk. "
        f"Hourly funding {market.fundingHourlyPct}%, open interest "
        f"${market.openInterestUsdM}M, 24h volume ${market.volume24hUsdM}M, "
        f"24h change {market.change24hPct}%, 24h range position {market.range24h.positionPct}%.\n"
        f"Macro regime: {regime.zone}, score {regime.score}/100, available={regime.available}. "
        f"Guidance: {regime.guidance}\n"
        "Summarize the implications without inferring changes from a single snapshot."
    )
    return {"derivatives_report": model_report(llm, prompt)}

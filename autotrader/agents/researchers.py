"""Deep-model bull and bear debate over the analyst reports."""

from typing import Any

from .state import TradingState, model_report


def _debate_context(state: TradingState) -> str:
    candidate = state["candidate"]
    round_number = state.get("debate_rounds", 0) + 1
    return (
        f"Round {round_number} for {candidate.coin} crypto perpetuals. "
        f"Evaluate what your case implies for the screened {candidate.side} "
        f"{candidate.playbook} (score {candidate.score}/100).\n"
        f"Screener evidence: {'; '.join(candidate.reasons)}\n"
        f"Technical report: {state['technical_report']}\n"
        f"Derivatives and regime report: {state['derivatives_report']}\n"
    )


def bull_researcher(state: TradingState, llm: Any) -> dict[str, str]:
    prompt = (
        "Bull Researcher. Make the strongest evidence-based case for upside "
        "and name what would invalidate it. Address the prior bear case when present.\n"
        f"{_debate_context(state)}"
        f"Prior bear case: {state.get('bear_summary', '')}"
    )
    return {"bull_summary": model_report(llm, prompt)}


def bear_researcher(state: TradingState, llm: Any) -> dict[str, str | int]:
    prompt = (
        "Bear Researcher. Make the strongest evidence-based case for downside. "
        "Challenge the bull case and consider invalidation, fakeouts, and liquidity sweeps.\n"
        f"{_debate_context(state)}"
        f"Bull case: {state['bull_summary']}"
    )
    return {
        "bear_summary": model_report(llm, prompt),
        "debate_rounds": state.get("debate_rounds", 0) + 1,
    }

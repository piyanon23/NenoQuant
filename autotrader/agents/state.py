"""Graph state and a small adapter for injected chat models."""

from collections.abc import Mapping
from typing import Any, TypedDict

from autotrader.schemas import AccountState, CandidateSetup, RegimeSnapshot, TradeDecision


class GraphInputs(TypedDict):
    candidate: CandidateSetup
    account: AccountState
    regime: RegimeSnapshot


class TradingState(GraphInputs, total=False):
    technical_report: str
    derivatives_report: str
    bull_summary: str
    bear_summary: str
    debate_rounds: int
    proposal: TradeDecision
    decision: TradeDecision


class ModelResponseError(RuntimeError):
    """An injected model could not supply a usable response."""


def invoke_model(llm: Any, prompt: str) -> Any:
    try:
        response = llm.invoke(prompt)
    except Exception as exc:
        raise ModelResponseError("Model invocation failed.") from exc

    content = getattr(response, "content", response)
    if isinstance(content, list):
        content = "".join(
            block if isinstance(block, str) else block["text"]
            for block in content
            if isinstance(block, str)
            or (isinstance(block, Mapping) and isinstance(block.get("text"), str))
        )
    return content


def model_report(llm: Any, prompt: str) -> str:
    content = invoke_model(llm, prompt)
    if not isinstance(content, str) or not content.strip():
        raise ModelResponseError("Model returned an empty or non-text report.")
    return content.strip()

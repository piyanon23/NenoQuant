"""LangGraph wiring and an in-process fallback for minimal installations."""

from functools import partial
from typing import Any, Callable

from autotrader.schemas import AccountState, AutotraderConfig, CandidateSetup, RegimeSnapshot, TradeDecision

from .analysts import derivatives_analyst, technical_analyst
from .researchers import bear_researcher, bull_researcher
from .state import ModelResponseError, TradingState
from .trader_risk import hold_decision, risk_manager, trader_agent


class _FallbackGraph:
    def __init__(self, nodes: dict[str, Callable], rounds: int) -> None:
        self._nodes = nodes
        self._rounds = rounds

    def invoke(self, initial_state: TradingState, config: dict[str, Any] | None = None) -> TradingState:
        state = initial_state.copy()
        state.update(self._nodes["technical_analyst"](state))
        state.update(self._nodes["derivatives_analyst"](state))
        while state.get("debate_rounds", 0) < self._rounds:
            state.update(self._nodes["bull_researcher"](state))
            state.update(self._nodes["bear_researcher"](state))
        state.update(self._nodes["trader_agent"](state))
        state.update(self._nodes["risk_manager"](state))
        return state


def build_trading_graph(quick_llm: Any, deep_llm: Any, config: AutotraderConfig) -> Any:
    """Build a synchronous graph whose nodes use the supplied chat models."""
    rounds = max(0, config.llm.max_debate_rounds)
    nodes = {
        "technical_analyst": partial(technical_analyst, llm=quick_llm),
        "derivatives_analyst": partial(derivatives_analyst, llm=quick_llm),
        "bull_researcher": partial(bull_researcher, llm=deep_llm),
        "bear_researcher": partial(bear_researcher, llm=deep_llm),
        "trader_agent": partial(trader_agent, llm=deep_llm),
        "risk_manager": partial(risk_manager, llm=deep_llm, settings=config.risk),
    }
    try:
        from langgraph.graph import END, START, StateGraph
    except ModuleNotFoundError as exc:
        if exc.name not in {"langgraph", "langgraph.graph"}:
            raise
        return _FallbackGraph(nodes, rounds)

    graph = StateGraph(TradingState)
    for name, node in nodes.items():
        graph.add_node(name, node)

    analysts = ["technical_analyst", "derivatives_analyst"]
    for name in analysts:
        graph.add_edge(START, name)
    graph.add_edge(analysts, "bull_researcher" if rounds else "trader_agent")
    graph.add_edge("bull_researcher", "bear_researcher")

    def after_bear(state: TradingState) -> str:
        return "bull_researcher" if state["debate_rounds"] < rounds else "trader_agent"

    graph.add_conditional_edges("bear_researcher", after_bear, ["bull_researcher", "trader_agent"])
    graph.add_edge("trader_agent", "risk_manager")
    graph.add_edge("risk_manager", END)
    return graph.compile()


def run_trading_agents(
    candidate: CandidateSetup,
    account: AccountState,
    regime: RegimeSnapshot,
    config: AutotraderConfig,
    quick_llm: Any = None,
    deep_llm: Any = None,
) -> TradeDecision:
    """Review a candidate using injected models, or hold if analysis is unavailable."""
    state: TradingState = {"candidate": candidate, "account": account, "regime": regime}
    if quick_llm is None or deep_llm is None:
        return hold_decision(state, "Trading analysis requires both quick and deep models.")

    graph = build_trading_graph(quick_llm, deep_llm, config)
    try:
        result = graph.invoke(
            state,
            config={"recursion_limit": 2 * max(0, config.llm.max_debate_rounds) + 5},
        )
    except ModelResponseError as exc:
        return hold_decision(state, f"Trading analysis stopped: {exc}")
    return result["decision"]

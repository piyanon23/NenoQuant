# AGENTS.md — Privyn Hybrid Crypto Auto-Trader Collaboration Guide

This repository hosts a hybrid Crypto Perpetuals Auto-Trade system combining:
- **Rule-based Screener** (NFI + moon-dev + `privyn-trading` playbooks)
- **Macro Regime Filter** (`skills/crypto-regime-analyzer`)
- **LangGraph Multi-Agent Debate** (inspired by `TauricResearch/TradingAgents`)
- **Deterministic Hard Guardrails & Privyn MCP Execution**

Full architectural specification: `AUTO_TRADE_PLAN.md`.

---

## 1. Non-Negotiable Rules for All Agents

1. **Import shared types from `autotrader/schemas.py`** — NEVER redefine duplicate dataclasses/dicts for Privyn payloads, `TradeDecision`, `CandidateSetup`, `PositionAction`, `GuardrailResult`, `DecisionRecord`, or `AutotraderConfig`.
2. **Do NOT edit files outside your assigned task scope** (see Section 2 below). Keep changes strictly isolated so Antigravity and Codex can work in parallel with zero merge conflicts.
3. **Never call live exchange/MCP APIs inside unit tests.** Always use helpers in `tests/fixtures.py` and mock LLMs/clients.
4. **Python & Test Compatibility:** Target Python 3.10+ (tested on Python 3.14). Write tests using `unittest.TestCase` (so they run with BOTH `python3 -m unittest discover -s tests` AND `pytest`).
5. **Respect Privyn Platform Constraints:**
   - `open_position`: `stopLossPct` in `[0.5, 25.0]`, `takeProfitPct` in `[0.5, 300.0]`, `sizeUsd >= rules.minOrderUsd ($11)`, `stopLossPct <= market.max_sl_for_leverage(leverage)`, `reason` max 300 chars.
   - `set_protection`: `stopLossPct` and `takeProfitPct` are **percentage distances from CURRENT market price**, NOT entry price!
   - `close_position`: `fraction` in `[0.1, 1.0]`.
   - `rules.maxActionsPerCall <= 3`.

---

## 2. File Ownership & Expected Public Interfaces

### Owned by Antigravity (Do NOT modify from Codex tasks)
- `AGENTS.md`, `AUTO_TRADE_PLAN.md`
- `autotrader/__init__.py`, `autotrader/schemas.py`, `autotrader/config.yaml`
- `autotrader/mcp_client.py`, `autotrader/regime.py`, `autotrader/notifier.py`, `autotrader/runner.py`
- `tests/fixtures.py`, `tests/test_schemas.py`

### Codex Task 1 — Screener & Playbooks
- **Files:** `autotrader/screener.py`, `tests/test_screener.py`
- **Required exports:**
  - `select_batch_coins(markets: list[MarketSummary], account: AccountState, config: AutotraderConfig) -> tuple[list[str], list[str]]`
    - Filter `kind == config.screener.asset_kind`, `volume24hUsdM >= min_volume_24h_usdm`, exclude `unavailableMarkets`, `cooldown_coins()`, `open_position_coins()`, and coins where max viable order (`freeMarginUsd * min(maxLeverage, config.risk.max_leverage_cap) * 0.90 < account.rules.minOrderUsd`).
    - Return `(batch1_coins, batch2_coins)` using the 3-bucket strategy (momentum, funding extremes, majors) deduplicated in order.
  - `score_market(market: MarketDetail, account: AccountState, regime: RegimeSnapshot, config: AutotraderConfig, bucket: str = "momentum") -> CandidateSetup | None`
    - Implement Anti-Chop filter, Anti-Pump filter, and score Playbook A (`squeeze_breakout`), Playbook B (`trend_pullback`), Playbook C (`funding_squeeze`).
    - Factor in `regime.zone` (`RISK_ON` boosts longs / penalizes counter-trend shorts; `RISK_OFF` boosts shorts / penalizes longs).
    - Compute realistic `suggested_leverage` (capped by `min(market.maxLeverage, config.risk.max_leverage_cap)`), `suggested_sl_pct` (within `max_sl_for_leverage`), and `suggested_tp_pct` (`>= min_rr_ratio * suggested_sl_pct`).
    - Return `None` if score `< config.screener.min_screener_score` or filtered out.
  - `rank_candidates(candidates: list[CandidateSetup], top_n: int) -> list[CandidateSetup]`

### Codex Task 2 — Hard Guardrails & Position Manager
- **Files:** `autotrader/guardrails.py`, `autotrader/position_manager.py`, `tests/test_guardrails.py`, `tests/test_position_manager.py`
- **Required exports in `autotrader/guardrails.py`:**
  - `validate_decision(decision: TradeDecision, account: AccountState, market: MarketDetail | None, config: AutotraderConfig, last_coin_action_minutes_ago: float | None = None) -> GuardrailResult`
    - Enforce: `confidence >= min_confidence`, `dailyLossLimitUsd` stop (`pnl24hUsd <= -(dailyLossLimitUsd * daily_loss_stop_pct_of_limit)`), `max_open_positions` & `account.rules.maxPositions`, `unavailableMarkets` / `cooldown_coins()` / `per_coin_cooldown_minutes`, `minOrderUsd ($11)`, `max_leverage_cap` & `market.maxLeverage`, `stopLossPct <= max_sl_for_leverage(leverage)`, ATR sanity check (`15m atrPct * max_atr_to_sl_ratio <= maxAllowedSl`), `min_rr_ratio`, `reason` truncation to 300 chars.
    - Always approve `"hold"` cleanly without violations.
- **Required exports in `autotrader/position_manager.py`:**
  - `evaluate_positions(account: AccountState, markets_by_coin: dict[str, MarketDetail], config: AutotraderConfig) -> list[PositionAction]`
    - Check `equity_target_usd`: if set and `account.equityUsd >= equity_target_usd`, emit `close` (`fraction=1.0`, `urgency="high"`) for all open positions.
    - Check Hit-and-Lock Breakeven: if `returnOnMarginPct >= breakeven_trigger_roe_pct` and current stop isn't already locking breakeven, compute `stopLossPct` **from CURRENT `market.price`** so the new stop lands at `entryPx * (1 + buffer)` (Long) or `entryPx * (1 - buffer)` (Short), clamped within `[0.5, maxAllowedSl]`.
    - Check Stagnant / Reversal Exit: if `15m` and `1h` trends both flipped against `position.side` with negative PnL or heavy reversal RSI/MACD, emit `close` action.
    - Respect `account.rules.maxActionsPerCall` (cap emitted non-hold actions).

### Codex Task 3 — Multi-Agent LangGraph Brain (TradingAgents Crypto)
- **Files:** `autotrader/agents/__init__.py`, `autotrader/agents/state.py`, `autotrader/agents/analysts.py`, `autotrader/agents/researchers.py`, `autotrader/agents/trader_risk.py`, `autotrader/agents/graph.py`, `tests/test_graph.py`
- **Required exports in `autotrader/agents/graph.py`:**
  - `build_trading_graph(quick_llm: Any, deep_llm: Any, config: AutotraderConfig) -> Any`
  - `run_trading_agents(candidate: CandidateSetup, account: AccountState, regime: RegimeSnapshot, config: AutotraderConfig, quick_llm: Any = None, deep_llm: Any = None) -> TradeDecision`
- **Design notes:**
  - Build a LangGraph StateGraph (or graceful fallback runner if `langgraph` is not installed in the test environment — keep graph wiring clean so unit tests pass with mock LLMs even in minimal environments, AND use real `langgraph.graph.StateGraph` when `langgraph` is installed).
  - Nodes: `technical_analyst` + `derivatives_analyst` (using `quick_llm`) -> `bull_researcher` <-> `bear_researcher` (`max_debate_rounds`, using `deep_llm`) -> `trader_agent` -> `risk_manager` (outputs validated `TradeDecision`).
  - Keep prompts concise, Crypto-Perp native (NO stock P/E or earnings prompts), and include `bull_summary`, `bear_summary`, `risk_notes` on the returned `TradeDecision`.

### Codex Task 4 — Storage & Decision Logger
- **Files:** `autotrader/storage.py`, `tests/test_storage.py`
- **Required exports in `autotrader/storage.py`:**
  - `class DecisionStore`:
    - `__init__(self, sqlite_path: str | Path = "data/trades.db", jsonl_path: str | Path = "logs/decisions.jsonl")` (auto-create parent directories)
    - `save_record(self, record: DecisionRecord) -> None` (writes to both SQLite and appends one JSON line to JSONL)
    - `get_recent_records(self, limit: int = 50) -> list[DecisionRecord]`
    - `last_coin_action_minutes_ago(self, coin: str, now_ts: float | None = None) -> float | None` (returns minutes since last executed `open`/`close` on `coin`)
    - `summary_stats(self) -> dict[str, Any]` (counts by action, approved/rejected/executed rates, dry_run vs live)

---

## 3. Running Tests

Run all tests without external dependencies:
```bash
python3 -m unittest discover -s tests -v
```
Or if `pytest` is installed in a virtualenv:
```bash
pytest -v
```

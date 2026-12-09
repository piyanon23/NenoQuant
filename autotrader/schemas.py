"""Shared Pydantic v2 data contracts for the Privyn Auto-Trader.

All modules (both Antigravity-owned and Codex-owned) MUST import types from
here so data flows cleanly across MCP client, screener, LangGraph agents,
position manager, guardrails, storage, and runner.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field


# ---------------------------------------------------------------------------
# 1. Privyn MCP Schemas (matching real live JSON from `privyn` MCP tools)
# ---------------------------------------------------------------------------

class PctBounds(BaseModel):
    model_config = ConfigDict(extra="allow")

    min: float = 0.5
    max: float = 25.0


class AccountRules(BaseModel):
    model_config = ConfigDict(extra="allow")

    maxActionsPerCall: int = 3
    maxPositions: int | None = None
    stopLossPct: PctBounds = Field(default_factory=lambda: PctBounds(min=0.5, max=25.0))
    takeProfitPct: PctBounds = Field(default_factory=lambda: PctBounds(min=0.5, max=300.0))
    minOrderUsd: float = 11.0
    note: str | None = None


class AgentInfo(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str = ""
    style: str = "balanced"
    budgetUsd: float = 0.0
    marginInUseUsd: float = 0.0
    maxTradeMarginUsd: float = 0.0
    maxLeverage: int = 50
    dailyLossLimitUsd: float = 0.0
    pnl24hUsd: float = 0.0
    marketMode: str = "auto"
    markets: list[str] | None = None


class Position(BaseModel):
    """An open Privyn position returned inside `get_account().positions`."""

    model_config = ConfigDict(extra="allow")

    coin: str
    side: Literal["long", "short"]
    sizeUsd: float = 0.0
    marginUsd: float = 0.0
    leverage: int = 1
    entryPx: float = 0.0
    markPx: float | None = None
    unrealizedPnlUsd: float = 0.0
    returnOnMarginPct: float = 0.0
    stopLossPx: float | None = None
    takeProfitPx: float | None = None
    stopLossPct: float | None = None
    takeProfitPct: float | None = None
    liquidationPx: float | None = None


class RecentTrade(BaseModel):
    model_config = ConfigDict(extra="allow")

    coin: str
    side: Literal["long", "short"]
    heldMinutes: float = 0.0
    closedAt: str = ""
    pnlUsd: float = 0.0
    closedBy: str = ""


class AccountState(BaseModel):
    """Exact response shape of `privyn.get_account`."""

    model_config = ConfigDict(extra="allow")

    mode: Literal["real", "paper"] = "real"
    equityUsd: float = 0.0
    freeMarginUsd: float = 0.0
    agent: AgentInfo = Field(default_factory=AgentInfo)
    instructions: str | None = None
    positions: list[Position] = Field(default_factory=list)
    unavailableMarkets: list[str] = Field(default_factory=list)
    recentTrades: list[RecentTrade] = Field(default_factory=list)
    cooldownMarkets: list[str | dict[str, Any]] = Field(default_factory=list)
    rules: AccountRules = Field(default_factory=AccountRules)

    def cooldown_coins(self) -> set[str]:
        coins: set[str] = set()
        for item in self.cooldownMarkets:
            if isinstance(item, str):
                coins.add(item)
            elif isinstance(item, dict) and item.get("coin"):
                coins.add(str(item["coin"]))
        return coins

    def open_position_coins(self) -> set[str]:
        return {p.coin for p in self.positions}


class MarketSummary(BaseModel):
    """Single item in `privyn.list_markets().markets`."""

    model_config = ConfigDict(extra="allow")

    coin: str
    kind: str = "crypto"
    price: float
    change24hPct: float = 0.0
    fundingHourlyPct: float = 0.0
    volume24hUsdM: float = 0.0
    maxLeverage: int = 1


class EmaDistPct(BaseModel):
    model_config = ConfigDict(extra="allow")

    ema7: float | None = None
    ema14: float | None = None
    ema28: float | None = None
    ema50: float | None = None
    ema200: float | None = None


class MacdData(BaseModel):
    model_config = ConfigDict(extra="allow")

    histPct: float | None = None
    histRising: bool | None = None
    cross: Literal["up", "down"] | None = None


class BollingerData(BaseModel):
    model_config = ConfigDict(extra="allow")

    pctB: float | None = None
    widthPct: float | None = None
    squeeze: bool = False


class TimeframeIndicators(BaseModel):
    model_config = ConfigDict(extra="allow")

    changePct: float = 0.0
    trend: Literal["up", "down", "mixed"] = "mixed"
    emaDistPct: EmaDistPct = Field(default_factory=EmaDistPct)
    rsi14: float | None = None
    macd: MacdData = Field(default_factory=MacdData)
    bollinger: BollingerData = Field(default_factory=BollingerData)
    atrPct: float = 0.0
    volumeRatio: float = 1.0


class Range24h(BaseModel):
    model_config = ConfigDict(extra="allow")

    high: float = 0.0
    low: float = 0.0
    positionPct: float = 50.0


class MarketDetail(BaseModel):
    """Exact response shape of `privyn.get_market(coin)`."""

    model_config = ConfigDict(extra="allow")

    coin: str
    kind: str = "crypto"
    price: float
    dataAgeSec: float = 0.0
    timeframes: dict[str, TimeframeIndicators] = Field(default_factory=dict)
    vwap24hDistPct: float = 0.0
    support: list[float] = Field(default_factory=list)
    resistance: list[float] = Field(default_factory=list)
    range24h: Range24h = Field(default_factory=Range24h)
    change24hPct: float = 0.0
    fundingHourlyPct: float = 0.0
    volume24hUsdM: float = 0.0
    openInterestUsdM: float = 0.0
    maxLeverage: int = 1
    maxStopLossPctAt: dict[str, float] = Field(default_factory=dict)
    recentCloses1m: list[float] = Field(default_factory=list)
    recentCloses5m: list[float] = Field(default_factory=list)

    def max_sl_for_leverage(self, leverage: int) -> float | None:
        """Return max allowed stopLossPct for `leverage`, or closest higher tier."""
        key = f"{leverage}x"
        if key in self.maxStopLossPctAt:
            return float(self.maxStopLossPctAt[key])
        # Fallback: pick the smallest key >= leverage (conservative)
        tiers: list[tuple[int, float]] = []
        for k, v in self.maxStopLossPctAt.items():
            if k.endswith("x") and k[:-1].isdigit():
                tiers.append((int(k[:-1]), float(v)))
        tiers.sort()
        for tier_lev, max_sl in tiers:
            if tier_lev >= leverage:
                return max_sl
        return tiers[-1][1] if tiers else None


# ---------------------------------------------------------------------------
# 2. Internal Pipeline Schemas (Regime -> Screener -> Agents -> Guardrails)
# ---------------------------------------------------------------------------

class RegimeSnapshot(BaseModel):
    """Normalized output from `skills/crypto-regime-analyzer`."""

    model_config = ConfigDict(extra="allow")

    score: float = 50.0
    zone: Literal["RISK_ON", "NEUTRAL", "RISK_OFF"] = "NEUTRAL"
    guidance: str = ""
    components: dict[str, Any] = Field(default_factory=dict)
    timestamp: str = ""
    available: bool = True


PlaybookName = Literal[
    "squeeze_breakout",
    "trend_pullback",
    "funding_squeeze",
    "supertrend_ema",
    "rs_leader_laggard",
    "ensemble_st_hma",
    "hull_keltner_pullback",
]


class CandidateSetup(BaseModel):
    """Scored setup produced by `screener.py` and fed to `agents/graph.py`."""

    coin: str
    side: Literal["long", "short"]
    playbook: PlaybookName
    score: float = Field(ge=0.0, le=100.0)
    bucket: Literal["momentum", "funding", "major", "batch2"] = "momentum"
    reasons: list[str] = Field(default_factory=list)
    market: MarketDetail
    suggested_leverage: int = Field(ge=1, le=50)
    suggested_sl_pct: float = Field(ge=0.5, le=25.0)
    suggested_tp_pct: float = Field(ge=0.5, le=300.0)


class PositionAction(BaseModel):
    """Management action emitted by `position_manager.py` for an open trade."""

    action: Literal["set_protection", "close", "hold"]
    coin: str
    stopLossPct: float | None = None
    takeProfitPct: float | None = None
    fraction: float | None = Field(default=None, ge=0.1, le=1.0)
    reason: str = Field(default="", max_length=300)
    urgency: Literal["normal", "high"] = "normal"


class TradeDecision(BaseModel):
    """Final structured output of the LangGraph TradingAgents pipeline."""

    action: Literal["open", "close", "set_protection", "hold"]
    coin: str
    side: Literal["long", "short"] | None = None
    leverage: int | None = Field(default=None, ge=1, le=50)
    sizeUsd: float | None = Field(default=None, gt=0)
    stopLossPct: float | None = Field(default=None, ge=0.5, le=25.0)
    takeProfitPct: float | None = Field(default=None, ge=0.5, le=300.0)
    fraction: float | None = Field(default=None, ge=0.1, le=1.0)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    playbook: str | None = None
    reason: str = Field(default="", max_length=300)
    bull_summary: str = ""
    bear_summary: str = ""
    risk_notes: str = ""


class GuardrailResult(BaseModel):
    """Deterministic validation result from `guardrails.py`."""

    approved: bool
    decision: TradeDecision
    adjusted_size_usd: float | None = None
    adjusted_sl_pct: float | None = None
    adjusted_tp_pct: float | None = None
    violations: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class DecisionRecord(BaseModel):
    """Audit row persisted by `storage.py` (SQLite + JSONL)."""

    timestamp: str
    run_id: str
    dry_run: bool
    phase: Literal["position_manage", "new_entry"]
    coin: str
    action: str
    approved: bool
    executed: bool
    decision: TradeDecision
    guardrail: GuardrailResult | None = None
    execution_response: dict[str, Any] | None = None
    regime_score: float | None = None
    regime_zone: str | None = None


# ---------------------------------------------------------------------------
# 3. Configuration Schema (`autotrader/config.yaml`)
# ---------------------------------------------------------------------------

class LlmConfig(BaseModel):
    provider: str = "openai"
    quick_model: str = "gpt-4o-mini"
    deep_model: str = "gpt-4o"
    temperature: float = 0.2
    max_debate_rounds: int = 1


class ScreenerConfig(BaseModel):
    asset_kind: str = "crypto"
    whitelist_coins: list[str] = Field(default_factory=list)
    min_volume_24h_usdm: float = 3.0
    batch1_momentum_count: int = 4
    batch1_funding_count: int = 3
    batch1_majors: list[str] = Field(default_factory=lambda: ["BTC", "ETH", "SOL", "XRP"])
    batch1_majors_count: int = 3
    max_batch2_coins: int = 10
    top_candidates_for_llm: int = 2
    min_screener_score: float = 60.0
    request_delay_sec: float = 0.4


class RiskConfig(BaseModel):
    profile: Literal["conservative", "balanced", "aggressive"] = "balanced"
    max_leverage_cap: int = 20
    margin_allocation_pct: float = 0.30
    fixed_notional_usd: float | None = None
    max_open_positions: int = 3
    min_confidence: float = 0.70
    min_rr_ratio: float = 2.0
    max_atr_to_sl_ratio: float = 1.3
    per_coin_cooldown_minutes: int = 60
    daily_loss_stop_pct_of_limit: float = 0.85
    equity_target_usd: float | None = None
    breakeven_trigger_roe_pct: float = 30.0
    breakeven_lock_buffer_pct: float = 0.15


class StorageConfig(BaseModel):
    sqlite_path: str = "data/trades.db"
    jsonl_path: str = "logs/decisions.jsonl"
    paper_db_path: str = "data/paper_portfolio.db"


class AutotraderConfig(BaseModel):
    dry_run: bool = True
    language: Literal["en", "th"] = "th"
    decision_mode: Literal["rule_only", "single_veto", "multi_agent"] = "rule_only"
    rule_min_score: float = 72.0
    enable_supertrend_ema: bool = True
    enable_plan2_signals: bool = True
    enable_legacy_screener: bool = False
    enable_obi_gate: bool = True
    obi_block_threshold: float = 0.25
    schedule_interval_minutes: int = 15
    notify_on_hold: bool = False
    llm: LlmConfig = Field(default_factory=LlmConfig)
    screener: ScreenerConfig = Field(default_factory=ScreenerConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)


def load_config(path: str | Path = "autotrader/config.yaml") -> AutotraderConfig:
    """Load `config.yaml` and return a validated `AutotraderConfig`."""
    p = Path(path)
    if not p.exists():
        return AutotraderConfig()
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return AutotraderConfig.model_validate(raw)

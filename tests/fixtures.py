"""Reusable test fixtures modeled on real live `privyn` MCP JSON payloads."""
from __future__ import annotations

from typing import Any

from autotrader.schemas import (
    AccountState,
    AutotraderConfig,
    MarketDetail,
    MarketSummary,
    Position,
    RegimeSnapshot,
)


def make_account(
    *,
    equity_usd: float = 100.0,
    free_margin_usd: float = 100.0,
    pnl_24h_usd: float = 0.0,
    daily_loss_limit_usd: float = 20.0,
    positions: list[dict[str, Any]] | None = None,
    unavailable_markets: list[str] | None = None,
    cooldown_markets: list[str] | None = None,
) -> AccountState:
    return AccountState.model_validate(
        {
            "mode": "real",
            "equityUsd": equity_usd,
            "freeMarginUsd": free_margin_usd,
            "agent": {
                "name": "privyn-autotrader",
                "style": "balanced",
                "budgetUsd": 100.0,
                "marginInUseUsd": max(0.0, equity_usd - free_margin_usd),
                "maxTradeMarginUsd": 50.0,
                "maxLeverage": 50,
                "dailyLossLimitUsd": daily_loss_limit_usd,
                "pnl24hUsd": pnl_24h_usd,
                "marketMode": "auto",
                "markets": None,
            },
            "instructions": None,
            "positions": positions or [],
            "unavailableMarkets": unavailable_markets or [],
            "recentTrades": [],
            "cooldownMarkets": cooldown_markets or [],
            "rules": {
                "maxActionsPerCall": 3,
                "maxPositions": 5,
                "stopLossPct": {"min": 0.5, "max": 25.0},
                "takeProfitPct": {"min": 0.5, "max": 300.0},
                "minOrderUsd": 11.0,
                "note": "Every new position needs a stop loss.",
            },
        }
    )


def make_position(
    *,
    coin: str = "SOL",
    side: str = "long",
    size_usd: float = 100.0,
    margin_usd: float = 10.0,
    leverage: int = 10,
    entry_px: float = 100.0,
    mark_px: float = 104.0,
    return_on_margin_pct: float = 40.0,
    stop_loss_px: float | None = 96.0,
    take_profit_px: float | None = 112.0,
) -> Position:
    return Position.model_validate(
        {
            "coin": coin,
            "side": side,
            "sizeUsd": size_usd,
            "marginUsd": margin_usd,
            "leverage": leverage,
            "entryPx": entry_px,
            "markPx": mark_px,
            "unrealizedPnlUsd": margin_usd * (return_on_margin_pct / 100.0),
            "returnOnMarginPct": return_on_margin_pct,
            "stopLossPx": stop_loss_px,
            "takeProfitPx": take_profit_px,
        }
    )


def make_markets_list() -> list[MarketSummary]:
    raw = [
        {"coin": "BTC", "kind": "crypto", "price": 53136.0, "change24hPct": -4.2, "fundingHourlyPct": 0.00125, "volume24hUsdM": 10582.2, "maxLeverage": 40},
        {"coin": "ETH", "kind": "crypto", "price": 1569.3, "change24hPct": -3.1, "fundingHourlyPct": 0.00125, "volume24hUsdM": 2243.7, "maxLeverage": 25},
        {"coin": "SOL", "kind": "crypto", "price": 66.26, "change24hPct": 8.5, "fundingHourlyPct": 0.0011, "volume24hUsdM": 634.0, "maxLeverage": 20},
        {"coin": "HYPE", "kind": "crypto", "price": 61.94, "change24hPct": 11.4, "fundingHourlyPct": -0.0085, "volume24hUsdM": 997.9, "maxLeverage": 10},
        {"coin": "xyz:NVDA", "kind": "stock", "price": 146.74, "change24hPct": 9.8, "fundingHourlyPct": 0.0016, "volume24hUsdM": 205.8, "maxLeverage": 10},
        {"coin": "NEAR", "kind": "crypto", "price": 3.35, "change24hPct": 9.2, "fundingHourlyPct": 0.0012, "volume24hUsdM": 213.7, "maxLeverage": 10},
        {"coin": "XRP", "kind": "crypto", "price": 0.88, "change24hPct": 2.4, "fundingHourlyPct": 0.00125, "volume24hUsdM": 74.8, "maxLeverage": 20},
        {"coin": "MEME", "kind": "crypto", "price": 0.00045, "change24hPct": -27.0, "fundingHourlyPct": -0.025, "volume24hUsdM": 14.7, "maxLeverage": 3},
        {"coin": "DOGE", "kind": "crypto", "price": 0.055, "change24hPct": 6.1, "fundingHourlyPct": 0.015, "volume24hUsdM": 18.6, "maxLeverage": 10},
        {"coin": "ILLIQ", "kind": "crypto", "price": 1.2, "change24hPct": 40.0, "fundingHourlyPct": -0.05, "volume24hUsdM": 0.8, "maxLeverage": 5},
    ]
    return [MarketSummary.model_validate(item) for item in raw]


def make_squeeze_long_market(coin: str = "SOL") -> MarketDetail:
    """Clean Playbook A (Volatility Squeeze Breakout Long) market snapshot."""
    return MarketDetail.model_validate(
        {
            "coin": coin,
            "kind": "crypto",
            "price": 100.0,
            "dataAgeSec": 12,
            "timeframes": {
                "1m": {"changePct": 0.4, "trend": "up", "emaDistPct": {"ema7": 0.2, "ema14": 0.4, "ema28": 0.7, "ema50": 1.0, "ema200": None}, "rsi14": 62.0, "macd": {"histPct": 0.08, "histRising": True, "cross": "up"}, "bollinger": {"pctB": 82, "widthPct": 1.2, "squeeze": False}, "atrPct": 0.35, "volumeRatio": 2.1},
                "5m": {"changePct": 0.9, "trend": "up", "emaDistPct": {"ema7": 0.4, "ema14": 0.8, "ema28": 1.1, "ema50": 1.5, "ema200": 2.0}, "rsi14": 64.0, "macd": {"histPct": 0.14, "histRising": True, "cross": "up"}, "bollinger": {"pctB": 88, "widthPct": 2.1, "squeeze": False}, "atrPct": 0.65, "volumeRatio": 2.2},
                "15m": {"changePct": 1.5, "trend": "up", "emaDistPct": {"ema7": 0.5, "ema14": 0.9, "ema28": 1.4, "ema50": 2.1, "ema200": None}, "rsi14": 61.5, "macd": {"histPct": 0.21, "histRising": True, "cross": "up"}, "bollinger": {"pctB": 85, "widthPct": 2.4, "squeeze": True}, "atrPct": 1.1, "volumeRatio": 1.9},
                "1h": {"changePct": 2.3, "trend": "up", "emaDistPct": {"ema7": 0.8, "ema14": 1.5, "ema28": 2.3, "ema50": 3.0, "ema200": 4.2}, "rsi14": 60.0, "macd": {"histPct": 0.35, "histRising": True, "cross": None}, "bollinger": {"pctB": 78, "widthPct": 3.5, "squeeze": True}, "atrPct": 1.6, "volumeRatio": 1.7},
                "4h": {"changePct": 4.0, "trend": "up", "emaDistPct": {"ema7": 1.5, "ema14": 2.5, "ema28": 3.8, "ema50": 5.0, "ema200": None}, "rsi14": 58.0, "macd": {"histPct": 0.5, "histRising": True, "cross": None}, "bollinger": {"pctB": 72, "widthPct": 6.0, "squeeze": False}, "atrPct": 2.4, "volumeRatio": 1.4},
            },
            "vwap24hDistPct": 1.2,
            "support": [98.2, 96.5],
            "resistance": [106.5, 110.0],
            "range24h": {"high": 103.0, "low": 94.0, "positionPct": 66.7},
            "change24hPct": 5.2,
            "fundingHourlyPct": 0.001,
            "volume24hUsdM": 620.0,
            "openInterestUsdM": 310.0,
            "maxLeverage": 20,
            "maxStopLossPctAt": {"1x": 25.0, "2x": 25.0, "3x": 20.0, "5x": 12.0, "10x": 6.0, "15x": 4.0, "20x": 2.7},
            "recentCloses1m": [99.1, 99.3, 99.4, 99.6, 99.8, 100.0],
            "recentCloses5m": [98.4, 98.6, 98.9, 99.2, 99.7, 100.0],
        }
    )


def make_chop_market(coin: str = "CHOP") -> MarketDetail:
    """Low-volume, mixed-trend choppy market that screener must skip."""
    return MarketDetail.model_validate(
        {
            "coin": coin,
            "kind": "crypto",
            "price": 10.0,
            "dataAgeSec": 15,
            "timeframes": {
                "5m": {"changePct": 0.01, "trend": "mixed", "rsi14": 50.0, "macd": {"histPct": 0.0, "histRising": False, "cross": None}, "bollinger": {"pctB": 50, "widthPct": 5.0, "squeeze": False}, "atrPct": 0.9, "volumeRatio": 0.35},
                "15m": {"changePct": -0.02, "trend": "mixed", "rsi14": 49.5, "macd": {"histPct": 0.0, "histRising": False, "cross": None}, "bollinger": {"pctB": 51, "widthPct": 5.5, "squeeze": False}, "atrPct": 1.2, "volumeRatio": 0.40},
                "1h": {"changePct": 0.05, "trend": "mixed", "rsi14": 51.0, "macd": {"histPct": 0.0, "histRising": False, "cross": None}, "bollinger": {"pctB": 49, "widthPct": 6.0, "squeeze": False}, "atrPct": 1.8, "volumeRatio": 0.42},
                "4h": {"changePct": 0.1, "trend": "mixed", "rsi14": 50.2, "macd": {"histPct": 0.0, "histRising": False, "cross": None}, "bollinger": {"pctB": 50, "widthPct": 7.0, "squeeze": False}, "atrPct": 2.5, "volumeRatio": 0.45},
            },
            "vwap24hDistPct": 0.05,
            "support": [9.8],
            "resistance": [10.2],
            "range24h": {"high": 10.2, "low": 9.8, "positionPct": 50.0},
            "change24hPct": 0.1,
            "fundingHourlyPct": 0.001,
            "volume24hUsdM": 12.0,
            "openInterestUsdM": 4.0,
            "maxLeverage": 10,
            "maxStopLossPctAt": {"5x": 12.0, "10x": 6.0},
            "recentCloses1m": [10.0, 9.99, 10.01, 10.0, 9.99, 10.0],
            "recentCloses5m": [10.01, 9.99, 10.01, 9.99, 10.0, 10.0],
        }
    )


def make_regime(zone: str = "NEUTRAL", score: float = 55.0) -> RegimeSnapshot:
    return RegimeSnapshot(
        score=score,
        zone=zone,  # type: ignore[arg-type]
        guidance="Test regime snapshot",
        components={},
        timestamp="2026-12-03T14:00:00Z",
        available=True,
    )


def make_config(**overrides: Any) -> AutotraderConfig:
    cfg = AutotraderConfig()
    if overrides:
        data = cfg.model_dump()
        data.update(overrides)
        return AutotraderConfig.model_validate(data)
    return cfg

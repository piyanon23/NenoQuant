"""Select liquid markets and score rule-based crypto perpetual setups."""
from __future__ import annotations

from typing import Literal

from .schemas import (
    AccountState,
    AutotraderConfig,
    CandidateSetup,
    MarketDetail,
    MarketSummary,
    PlaybookName,
    RegimeSnapshot,
    TimeframeIndicators,
)

_NEAR_LEVEL_PCT = 1.0
_EXTREME_FUNDING_HOURLY_PCT = 0.005
_BREAKOUT_VOLUME_RATIO = 1.5
_EXTREME_RSI_DISTANCE = 30.0  # RSI of at least 80 for longs or at most 20 for shorts.
_REGIME_SCORE_ADJUSTMENT = 8.0


def _is_eligible(
    market: MarketSummary | MarketDetail,
    account: AccountState,
    config: AutotraderConfig,
    excluded: set[str],
) -> bool:
    leverage = min(market.maxLeverage, config.risk.max_leverage_cap)
    whitelist = set(config.screener.whitelist_coins)
    return (
        market.kind == config.screener.asset_kind
        and (not whitelist or market.coin in whitelist)
        and market.volume24hUsdM >= config.screener.min_volume_24h_usdm
        and market.coin not in excluded
        and leverage >= 1
        and account.freeMarginUsd * leverage * 0.90 >= account.rules.minOrderUsd
    )


def _excluded_coins(account: AccountState) -> set[str]:
    return set(account.unavailableMarkets) | account.cooldown_coins() | account.open_position_coins()


def select_batch_coins(
    markets: list[MarketSummary], account: AccountState, config: AutotraderConfig
) -> tuple[list[str], list[str]]:
    """Fill each first-pass bucket from eligible coins, then rank the remainder by momentum."""
    excluded = _excluded_coins(account)
    eligible = {
        market.coin: market for market in markets if _is_eligible(market, account, config, excluded)
    }
    momentum = sorted(
        eligible,
        key=lambda coin: (abs(eligible[coin].change24hPct), eligible[coin].volume24hUsdM),
        reverse=True,
    )
    funding = sorted(
        eligible,
        key=lambda coin: (abs(eligible[coin].fundingHourlyPct), eligible[coin].volume24hUsdM),
        reverse=True,
    )

    screener = config.screener
    batch1: list[str] = []
    for coins, count in (
        (momentum, screener.batch1_momentum_count),
        (funding, screener.batch1_funding_count),
        (screener.batch1_majors, screener.batch1_majors_count),
    ):
        remaining = [coin for coin in dict.fromkeys(coins) if coin in eligible and coin not in batch1]
        batch1.extend(remaining[:max(0, count)])
    batch2 = [coin for coin in momentum if coin not in batch1]
    return batch1, batch2[:max(0, screener.max_batch2_coins)]


def _near_level(price: float, levels: list[float], direction: int) -> bool:
    return any(0 <= direction * (price - level) / price * 100 <= _NEAR_LEVEL_PCT for level in levels)


def _playbook_scores(
    market: MarketDetail, frames: list[TimeframeIndicators], direction: int
) -> list[tuple[float, PlaybookName, list[str]]]:
    trend = "up" if direction > 0 else "down"
    supporting_levels = market.support if direction > 0 else market.resistance
    opposing_levels = market.resistance if direction > 0 else market.support
    near_supporting_level = _near_level(market.price, supporting_levels, direction)
    volume_confirms = any(frame.volumeRatio >= _BREAKOUT_VOLUME_RATIO for frame in frames)
    funding_extreme = direction * market.fundingHourlyPct <= -_EXTREME_FUNDING_HOURLY_PCT
    short_term = market.timeframes.get("15m")
    reversal = short_term is not None and (
        short_term.macd.cross == trend
        or (
            short_term.macd.histRising is (direction > 0)
            and direction * short_term.changePct > 0
        )
    )
    funding_squeeze = funding_extreme and near_supporting_level and reversal
    extreme_rsi = any(
        frame.rsi14 is not None and direction * (frame.rsi14 - 50) >= _EXTREME_RSI_DISTANCE
        for frame in frames
    )
    if (
        extreme_rsi
        and _near_level(market.price, opposing_levels, -direction)
        and not (volume_confirms or funding_squeeze)
    ):
        return []

    scores: list[tuple[float, PlaybookName, list[str]]] = []
    breakout_frames = [
        frame for frame in frames
        if frame.bollinger.squeeze
        and frame.volumeRatio >= _BREAKOUT_VOLUME_RATIO
        and (
            frame.macd.cross == trend
            or (frame.macd.cross is None and direction * (frame.macd.histPct or 0) > 0)
        )
    ]
    if breakout_frames and direction * market.vwap24hDistPct > 0:
        score = 76.0 + 4.0 * len(breakout_frames)
        reasons = ["Bollinger squeeze with volume, MACD and VWAP confirmation"]
        scores.append((score, "squeeze_breakout", reasons))

    if short_term is not None and len(frames) == 2 and all(frame.trend == trend for frame in frames):
        ema = short_term.emaDistPct
        near_ema = any(
            distance is not None and abs(distance) <= _NEAR_LEVEL_PCT
            for distance in (ema.ema7, ema.ema14, ema.ema28, ema.ema50, ema.ema200)
        )
        near_vwap = abs(market.vwap24hDistPct) <= _NEAR_LEVEL_PCT
        rsi = short_term.rsi14
        if rsi is not None and 2 <= direction * (rsi - 50) <= 22:
            pullback_confirmations = sum((near_ema, near_vwap, near_supporting_level))
            if pullback_confirmations:
                score = 66.0 + 3.0 * pullback_confirmations
                reasons = ["Aligned 15m and 1h trends with a pullback and RSI confirmation"]
                scores.append((score, "trend_pullback", reasons))

    if funding_squeeze:
        score = 72.0 + 5.0 * volume_confirms
        reasons = ["Extreme opposing funding with a momentum reversal at support or resistance"]
        scores.append((score, "funding_squeeze", reasons))
    return scores


def _suggest_protection(
    market: MarketDetail, account: AccountState, config: AutotraderConfig
) -> tuple[int, float, float] | None:
    risk = config.risk
    rules = account.rules
    atr_frame = market.timeframes.get("15m") or market.timeframes["1h"]
    atr_stop = atr_frame.atrPct * risk.max_atr_to_sl_ratio
    stop = max(0.5, rules.stopLossPct.min, atr_stop)
    target = max(0.5, rules.takeProfitPct.min, stop * risk.min_rr_ratio)
    if stop > min(25.0, rules.stopLossPct.max) or target > min(300.0, rules.takeProfitPct.max):
        return None

    cap = min(50, market.maxLeverage, risk.max_leverage_cap)
    for leverage in range(cap, 0, -1):
        if account.freeMarginUsd * leverage * 0.90 < rules.minOrderUsd:
            break
        market_max_stop = market.max_sl_for_leverage(leverage)
        if market_max_stop is None or stop <= market_max_stop:
            return leverage, stop, target
    return None


def score_market(
    market: MarketDetail,
    account: AccountState,
    regime: RegimeSnapshot,
    config: AutotraderConfig,
    bucket: str = "momentum",
) -> CandidateSetup | None:
    """Return the strongest eligible setup across both directions."""
    if not _is_eligible(market, account, config, _excluded_coins(account)) or market.price <= 0:
        return None
    frames = [market.timeframes[tf] for tf in ("15m", "1h") if tf in market.timeframes]
    if (
        not frames
        or any(frame.volumeRatio < 0.5 for frame in frames)
        or all(frame.trend == "mixed" for frame in market.timeframes.values())
    ):
        return None

    setups = []
    directions: tuple[tuple[Literal["long", "short"], int], ...] = (("long", 1), ("short", -1))
    for side, direction in directions:
        for score, playbook, reasons in _playbook_scores(market, frames, direction):
            if regime.zone != "NEUTRAL":
                favored_side = "long" if regime.zone == "RISK_ON" else "short"
                adjustment = _REGIME_SCORE_ADJUSTMENT if side == favored_side else -_REGIME_SCORE_ADJUSTMENT
                score += adjustment
                reasons.append(f"{regime.zone} regime ({adjustment:+g} points)")
            setups.append((score, side, playbook, reasons))
    if not setups:
        return None

    score, side, playbook, reasons = max(setups, key=lambda setup: setup[0])
    if score < config.screener.min_screener_score:
        return None
    protection = _suggest_protection(market, account, config)
    if protection is None:
        return None
    leverage, stop, target = protection
    return CandidateSetup(
        coin=market.coin,
        side=side,
        playbook=playbook,
        score=score,
        bucket=bucket,
        reasons=reasons,
        market=market,
        suggested_leverage=leverage,
        suggested_sl_pct=stop,
        suggested_tp_pct=target,
    )


def rank_candidates(candidates: list[CandidateSetup], top_n: int) -> list[CandidateSetup]:
    """Return the top scores in descending order, preserving input order for ties."""
    return sorted(candidates, key=lambda candidate: candidate.score, reverse=True)[:max(0, top_n)]

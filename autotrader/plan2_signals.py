"""Plan 2 Quantitative Signal Engine (Empirically Verified on Hyperliquid).

Implements the top 3 winners from our 22-strategy Hyperliquid benchmark:
1. `rs_leader_laggard`     — 4H Supertrend + Cross-Sectional 24h RS Leader/Laggard
                             (15m PF 1.56, Max DD -9.06% | 1h PF 1.44, DD -11.35%)
2. `ensemble_st_hma`       — Supertrend + EMA200 + HMA(21) slope + EMA20 Pullback + CHOP < 54
                             (1h Win Rate 65.1%, Max DD -6.14% | 15m WR 60.0%)
3. `hull_keltner_pullback` — EMA50/200 + HMA(21) + ADX >= 22 + Keltner Mid Pullback
                             (15m Win Rate 64.3% | 1h WR 58.4%, PF 1.32)

Also includes:
- `choppiness_index()` (`CHOP(14)` regime filter to sit flat during heavy chop)
- `check_obi_gate()` (Hyperliquid L2 Orderbook Imbalance microstructure filter)
"""
from __future__ import annotations

import math
from typing import Any

from autotrader.backtest import (
    _adx_arr,
    _atr_arr,
    _ema_arr,
    _hma_arr,
    _rsi_arr,
    _supertrend_arr,
)
from autotrader.schemas import (
    AccountState,
    AutotraderConfig,
    CandidateSetup,
    MarketDetail,
    MarketSummary,
    RegimeSnapshot,
)


def choppiness_index(
    highs: list[float],
    lows: list[float],
    closes: list[float],
    period: int = 14,
) -> list[float]:
    """Choppiness Index (0-100): < 38.2 strong trend, > 61.8 heavy sideways chop."""
    n = len(closes)
    out = [50.0] * n
    if n <= period + 1:
        return out
    tr = [highs[0] - lows[0]]
    for i in range(1, n):
        tr.append(
            max(
                highs[i] - lows[i],
                abs(highs[i] - closes[i - 1]),
                abs(lows[i] - closes[i - 1]),
            )
        )
    log_p = math.log10(period)
    for i in range(period, n):
        atr_sum = sum(tr[i - period + 1 : i + 1])
        hh = max(highs[i - period + 1 : i + 1])
        ll = min(lows[i - period + 1 : i + 1])
        rng = hh - ll
        if rng > 0 and atr_sum > 0:
            out[i] = 100.0 * math.log10(atr_sum / rng) / log_p
    return out


def compute_rs_leaders_laggards(
    markets: list[MarketSummary],
    *,
    top_k: int = 3,
    min_volume_usdm: float = 5.0,
    min_abs_change_pct: float = 1.5,
    max_abs_change_pct: float = 12.0,
) -> tuple[set[str], set[str]]:
    """Return `(leaders, laggards)` ranked by 24h change with Anti-Chase cap (`<= 12%`)."""
    liquid = [
        m for m in markets if m.kind == "crypto" and m.volume24hUsdM >= min_volume_usdm
    ]
    if len(liquid) < 4:
        return set(), set()
    fresh_up = sorted(
        [m for m in liquid if min_abs_change_pct <= m.change24hPct <= max_abs_change_pct],
        key=lambda m: m.change24hPct,
        reverse=True,
    )
    fresh_dn = sorted(
        [m for m in liquid if -max_abs_change_pct <= m.change24hPct <= -min_abs_change_pct],
        key=lambda m: m.change24hPct,
    )
    k = max(1, min(top_k, len(liquid) // 3))
    leaders = {m.coin for m in fresh_up[:k]}
    laggards = {m.coin for m in fresh_dn[:k]}
    return leaders, laggards


def _fit_leverage_and_stops(
    market: MarketDetail,
    account: AccountState,
    config: AutotraderConfig,
    sl_pct: float,
    tp_mult: float,
) -> tuple[int, float, float] | None:
    max_lev = min(
        market.maxLeverage,
        config.risk.max_leverage_cap,
        account.agent.maxLeverage or 50,
    )
    for lev in range(max_lev, 0, -1):
        max_sl = market.max_sl_for_leverage(lev)
        if max_sl is None:
            continue
        if sl_pct <= max_sl:
            viable = account.freeMarginUsd * lev * 0.90
            if viable >= account.rules.minOrderUsd:
                chosen_sl = round(max(account.rules.stopLossPct.min, min(sl_pct, max_sl)), 3)
                chosen_tp = round(
                    min(
                        account.rules.takeProfitPct.max,
                        max(chosen_sl * tp_mult, chosen_sl * config.risk.min_rr_ratio),
                    ),
                    3,
                )
                return lev, chosen_sl, chosen_tp
    return None


def _normalize_candles(raw: list[dict[str, Any]]) -> tuple[list[float], list[float], list[float]]:
    h = [float(c["h"]) for c in raw]
    l = [float(c["l"]) for c in raw]
    c = [float(c["c"]) for c in raw]
    return h, l, c


def score_plan2_signals(
    market: MarketDetail,
    candles_1h: list[dict[str, Any]],
    candles_4h: list[dict[str, Any]],
    account: AccountState,
    regime: RegimeSnapshot,
    config: AutotraderConfig,
    *,
    rs_leaders: set[str] | None = None,
    rs_laggards: set[str] | None = None,
    bucket: str = "momentum",
) -> CandidateSetup | None:
    """Evaluate Plan 2 signals on live 1h + 4h candles and return the highest-scoring setup."""
    if len(candles_1h) < 60:
        return None

    h, l, c = _normalize_candles(candles_1h)
    i = len(c) - 1
    px = c[i]
    if px <= 0:
        return None

    atr14 = _atr_arr(h, l, c, 14)
    atr_pct = (atr14[i] / px) * 100.0
    chop = choppiness_index(h, l, c, 14)[i]
    # Hard Chop Gate: sit flat in heavy sideways chop (> 58)
    if chop > 58.0:
        return None

    adx = _adx_arr(h, l, c, 14)[i]
    rsi = _rsi_arr(c, 14)[i]
    ema20 = _ema_arr(c, 20)
    ema50 = _ema_arr(c, 50)
    ema200 = _ema_arr(c, 200)
    hma21 = _hma_arr(c, 21)
    st_1h = _supertrend_arr(h, l, c, 10, 3.0)

    # 4H Supertrend bias (use completed bar index -2 if >= 20 bars, else -1)
    htf_dir = 0
    if len(candles_4h) >= 20:
        h4, l4, c4 = _normalize_candles(candles_4h)
        st_4h = _supertrend_arr(h4, l4, c4, 10, 3.0)
        htf_dir = st_4h[-2]

    hma_up = hma21[i] > hma21[i - 1]
    hma_dn = hma21[i] < hma21[i - 1]

    candidates: list[CandidateSetup] = []

    def _emit(
        side: str,
        playbook: str,
        base_score: float,
        sl_mult: float,
        tp_mult: float,
        reasons: list[str],
    ) -> None:
        # Minimum 1.8% SL floor prevents routine 5m/15m stop-hunt wicks
        sl_pct = max(1.8, min(5.5, atr_pct * sl_mult))
        fitted = _fit_leverage_and_stops(market, account, config, sl_pct, tp_mult)
        if fitted is None:
            return
        lev, chosen_sl, chosen_tp = fitted
        score = base_score
        if regime.zone == "RISK_ON":
            score += 5.0 if side == "long" else -6.0
        elif regime.zone == "RISK_OFF":
            score += 5.0 if side == "short" else -6.0
        score = max(0.0, min(100.0, round(score, 1)))
        if score < config.screener.min_screener_score:
            return
        candidates.append(
            CandidateSetup(
                coin=market.coin,
                side=side,  # type: ignore[arg-type]
                playbook=playbook,  # type: ignore[arg-type]
                score=score,
                bucket=bucket,  # type: ignore[arg-type]
                reasons=reasons,
                market=market,
                suggested_leverage=lev,
                suggested_sl_pct=chosen_sl,
                suggested_tp_pct=chosen_tp,
            )
        )

    # 1. Cross-Sectional RS Leader / Laggard Rotation (PF 1.56, Max DD -9.06%)
    leaders = rs_leaders or set()
    laggards = rs_laggards or set()
    st_flip_up = st_1h[i] == 1 and st_1h[i - 1] == -1
    st_flip_dn = st_1h[i] == -1 and st_1h[i - 1] == 1
    pullback_up = st_1h[i] == 1 and l[i] <= ema20[i] <= px
    pullback_dn = st_1h[i] == -1 and h[i] >= ema20[i] >= px

    if market.coin in leaders and htf_dir == 1 and (st_flip_up or pullback_up):
        _emit(
            "long",
            "rs_leader_laggard",
            85.0,
            2.0,
            3.0,
            [
                f"RS Leader (+{market.change24hPct:.1f}% 24h) aligned with 4H Bull Supertrend",
                f"CHOP={chop:.1f}, RSI14={rsi:.1f}",
            ],
        )
    elif market.coin in laggards and htf_dir == -1 and (st_flip_dn or pullback_dn):
        _emit(
            "short",
            "rs_leader_laggard",
            85.0,
            2.0,
            3.0,
            [
                f"RS Laggard ({market.change24hPct:.1f}% 24h) aligned with 4H Bear Supertrend",
                f"CHOP={chop:.1f}, RSI14={rsi:.1f}",
            ],
        )

    # 2. High-WinRate Ensemble Sniper (Supertrend + EMA200 + HMA21 + EMA20 Pullback + CHOP < 54)
    if chop < 54.0 and adx >= 20.0:
        if st_1h[i] == 1 and px > ema200[i] and hma_up and l[i] <= ema20[i] <= px and 44.0 <= rsi <= 62.0:
            _emit(
                "long",
                "ensemble_st_hma",
                83.0,
                2.0,
                2.2,
                [
                    "Ensemble Sniper Long: Supertrend+EMA200+HMA21 up, EMA20 pullback bounce",
                    f"ADX={adx:.1f}, CHOP={chop:.1f}, RSI14={rsi:.1f}",
                ],
            )
        elif st_1h[i] == -1 and px < ema200[i] and hma_dn and h[i] >= ema20[i] >= px and 38.0 <= rsi <= 56.0:
            _emit(
                "short",
                "ensemble_st_hma",
                83.0,
                2.0,
                2.2,
                [
                    "Ensemble Sniper Short: Supertrend+EMA200+HMA21 down, EMA20 rejection",
                    f"ADX={adx:.1f}, CHOP={chop:.1f}, RSI14={rsi:.1f}",
                ],
            )

    # 3. Hull + Keltner Mid Pullback Sniper (Win Rate 58-64%, DD -12.5%)
    if adx >= 22.0:
        if ema50[i] > ema200[i] and hma_up and l[i] <= ema20[i] <= px and 42.0 <= rsi <= 58.0:
            _emit(
                "long",
                "hull_keltner_pullback",
                80.0,
                2.0,
                2.0,
                [
                    "Hull+Keltner Long Pullback: EMA50>200, HMA21 rising, Keltner mid bounce",
                    f"ADX={adx:.1f}, RSI14={rsi:.1f}",
                ],
            )
        elif ema50[i] < ema200[i] and hma_dn and h[i] >= ema20[i] >= px and 42.0 <= rsi <= 58.0:
            _emit(
                "short",
                "hull_keltner_pullback",
                80.0,
                2.0,
                2.0,
                [
                    "Hull+Keltner Short Pullback: EMA50<200, HMA21 falling, Keltner mid reject",
                    f"ADX={adx:.1f}, RSI14={rsi:.1f}",
                ],
            )

    if not candidates:
        return None
    candidates.sort(key=lambda s: s.score, reverse=True)
    return candidates[0]


def check_obi_gate(
    side: str,
    obi: float | None,
    *,
    threshold: float = 0.25,
) -> tuple[bool, str]:
    """Check Hyperliquid L2 Orderbook Imbalance (`[-1, +1]`) before execution.

    Blocks Longs when heavy ask wall dominates (`obi < -threshold`) and blocks
    Shorts when heavy bid wall dominates (`obi > +threshold`).
    """
    if obi is None:
        return True, "OBI unavailable (skipped)"
    if side == "long" and obi < -threshold:
        return False, f"OBI gate blocked LONG: heavy ask wall (OBI={obi:+.2f} < -{threshold:.2f})"
    if side == "short" and obi > threshold:
        return False, f"OBI gate blocked SHORT: heavy bid wall (OBI={obi:+.2f} > +{threshold:.2f})"
    return True, f"OBI aligned (OBI={obi:+.2f})"

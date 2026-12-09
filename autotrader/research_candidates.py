"""Ten research-only signal hypotheses, each tested with the same execution model."""
from __future__ import annotations


def exit_after_band(ind, i, side):
    return ind['c'][i] >= ind['bb_mid'][i] if side == 'long' else ind['c'][i] <= ind['bb_mid'][i]


def exit_after_ema(ind, i, side):
    return ind['c'][i] >= ind['ema50'][i] if side == 'long' else ind['c'][i] <= ind['ema50'][i]


def exit_after_vwap(ind, i, side):
    return ind['c'][i] < ind['vwap24'][i] if side == 'long' else ind['c'][i] > ind['vwap24'][i]


def exit_after_trend(ind, i, side):
    return ind['c'][i] < ind['ema50'][i] if side == 'long' else ind['c'][i] > ind['ema50'][i]


def ema_rsi_reclaim(ind, i):
    c, rsi = ind['c'][i], ind['rsi14'][i]
    if ind['ema50'][i] > ind['ema200'][i] and ind['l'][i] <= ind['ema50'][i] < c and 45 <= rsi <= 60:
        return 'long', 1.2, 1.8
    return None, 1.2, 1.8


def ema_rsi_reject(ind, i):
    c, rsi = ind['c'][i], ind['rsi14'][i]
    if ind['ema50'][i] < ind['ema200'][i] and ind['h'][i] >= ind['ema50'][i] > c and 40 <= rsi <= 55:
        return 'short', 1.2, 1.8
    return None, 1.2, 1.8


def bollinger_reentry(ind, i):
    c, p = ind['c'][i], ind['c'][i - 1]
    if p < ind['bb_lo'][i - 1] and c > ind['bb_lo'][i] and ind['rsi14'][i] < 45:
        return 'long', 1.0, 1.5
    if p > ind['bb_up'][i - 1] and c < ind['bb_up'][i] and ind['rsi14'][i] > 55:
        return 'short', 1.0, 1.5
    return None, 1.0, 1.5


def keltner_breakout(ind, i):
    c, p = ind['c'][i], ind['c'][i - 1]
    if p <= ind['kc_up'][i - 1] < c and ind['adx14'][i] > 25:
        return 'long', 1.4, 2.1
    if p >= ind['kc_lo'][i - 1] > c and ind['adx14'][i] > 25:
        return 'short', 1.4, 2.1
    return None, 1.4, 2.1


def macd_zero_cross(ind, i):
    h, old = ind['macd_hist'][i], ind['macd_hist'][i - 1]
    if old <= 0 < h and ind['ema50'][i] > ind['ema200'][i]:
        return 'long', 1.3, 1.95
    if old >= 0 > h and ind['ema50'][i] < ind['ema200'][i]:
        return 'short', 1.3, 1.95
    return None, 1.3, 1.95


def vwap_reclaim(ind, i):
    c, p, v = ind['c'][i], ind['c'][i - 1], ind['vwap24'][i]
    if p < ind['vwap24'][i - 1] and c > v and ind['ema50'][i] > ind['ema200'][i]:
        return 'long', 1.0, 1.5
    if p > ind['vwap24'][i - 1] and c < v and ind['ema50'][i] < ind['ema200'][i]:
        return 'short', 1.0, 1.5
    return None, 1.0, 1.5


def rsi_pullback(ind, i):
    r, old = ind['rsi14'][i], ind['rsi14'][i - 1]
    if old <= 35 < r and ind['ema50'][i] > ind['ema200'][i]:
        return 'long', 1.3, 1.95
    if old >= 65 > r and ind['ema50'][i] < ind['ema200'][i]:
        return 'short', 1.3, 1.95
    return None, 1.3, 1.95


def donchian_10_break(ind, i):
    high, low = max(ind['h'][i - 10:i]), min(ind['l'][i - 10:i])
    if ind['c'][i] > high and ind['v'][i] > ind['vol_sma20'][i]:
        return 'long', 1.5, 2.25
    if ind['c'][i] < low and ind['v'][i] > ind['vol_sma20'][i]:
        return 'short', 1.5, 2.25
    return None, 1.5, 2.25


def hma_slope_pullback(ind, i):
    c = ind['c'][i]
    if ind['hma21'][i] > ind['hma21'][i - 1] and ind['l'][i] <= ind['hma21'][i] < c and ind['adx14'][i] > 20:
        return 'long', 1.2, 1.8
    if ind['hma21'][i] < ind['hma21'][i - 1] and ind['h'][i] >= ind['hma21'][i] > c and ind['adx14'][i] > 20:
        return 'short', 1.2, 1.8
    return None, 1.2, 1.8


def adx_trend_continuation(ind, i):
    c = ind['c'][i]
    if ind['adx14'][i] > 30 and ind['ema50'][i] > ind['ema200'][i] and c > ind['ema50'][i] and ind['rsi14'][i] > 55:
        return 'long', 1.5, 2.25
    if ind['adx14'][i] > 30 and ind['ema50'][i] < ind['ema200'][i] and c < ind['ema50'][i] and ind['rsi14'][i] < 45:
        return 'short', 1.5, 2.25
    return None, 1.5, 2.25


def volatility_squeeze_release(ind, i):
    c, p = ind['c'][i], ind['c'][i - 1]
    narrow = ind['bb_w'][i - 1] < 2.5
    if narrow and p <= ind['bb_up'][i - 1] < c and ind['v'][i] > ind['vol_sma20'][i]:
        return 'long', 1.5, 2.25
    if narrow and p >= ind['bb_lo'][i - 1] > c and ind['v'][i] > ind['vol_sma20'][i]:
        return 'short', 1.5, 2.25
    return None, 1.5, 2.25


EXTRA_STRATEGIES = {
    'ema_rsi_reclaim': (ema_rsi_reclaim, exit_after_trend),
    'ema_rsi_reject': (ema_rsi_reject, exit_after_trend),
    'bollinger_reentry': (bollinger_reentry, exit_after_band),
    'keltner_breakout': (keltner_breakout, exit_after_trend),
    'macd_zero_cross': (macd_zero_cross, exit_after_trend),
    'vwap_reclaim': (vwap_reclaim, exit_after_vwap),
    'rsi_pullback': (rsi_pullback, exit_after_ema),
    'donchian_10_break': (donchian_10_break, exit_after_trend),
    'hma_slope_pullback': (hma_slope_pullback, exit_after_trend),
    'adx_trend_continuation': (adx_trend_continuation, exit_after_trend),
}

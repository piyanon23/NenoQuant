"""Hyperliquid Perpetuals Strategy Backtest Arena.

Fetches real historical candles from Hyperliquid Public Info API (`candleSnapshot`,
free & keyless), caches them locally under `data/candles/`, and benchmarks 5
classic open-source crypto perpetual strategies apples-to-apples with realistic
taker fees + slippage and zero lookahead bias:

1. `supertrend_ema`   — Freqtrade Supertrend (ATR 10, mult 3.0) + EMA200 filter
2. `nfi_ewo_pullback` — NostalgiaForInfinity / EWO (EMA5-EMA35) momentum dip-bounce
3. `donchian_turtle`  — Classic 20/10 Donchian Channel Turtle Breakout + trailing exit
4. `bb_rsi_meanrev`   — Freqtrade Bollinger Band + RSI(14) mean reversion (ADX-filtered)
5. `privyn_squeeze`   — Current Playbook A (BB Squeeze Breakout + Volume + MACD)

Usage:
    python3 -m autotrader.backtest --coins BTC,ETH,SOL,HYPE,DOGE --interval 1h --days 60
    python3 -m autotrader.backtest --coins BTC,ETH,SOL,HYPE --interval 15m --days 30
"""
from __future__ import annotations

import argparse
import json
import math
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from rich import box
from rich.console import Console
from rich.table import Table

from autotrader.hyperliquid_client import HYPERLIQUID_INFO_URL, _INTERVAL_MS
from autotrader.mcp_client import _ssl_context

REPO_ROOT = Path(__file__).resolve().parent.parent
CANDLE_CACHE_DIR = REPO_ROOT / "data" / "candles"


# ---------------------------------------------------------------------------
# Historical Candle Fetcher with Local Disk Cache
# ---------------------------------------------------------------------------

def fetch_hyperliquid_candles(
    coin: str,
    interval: str = "1h",
    days: int = 60,
    *,
    cache_dir: Path = CANDLE_CACHE_DIR,
    use_cache: bool = True,
) -> list[dict[str, float]]:
    """Fetch OHLCV candles from Hyperliquid Public Info API (cached per day)."""
    if interval not in _INTERVAL_MS:
        raise ValueError(f"Unsupported interval: {interval}")

    cache_dir.mkdir(parents=True, exist_ok=True)
    day_tag = time.strftime("%Y%m%d", time.gmtime())
    cache_file = cache_dir / f"{coin}_{interval}_{days}d_{day_tag}.json"
    if use_cache and cache_file.exists():
        return json.loads(cache_file.read_text(encoding="utf-8"))

    now_ms = int(time.time() * 1000)
    total_bars = int((days * 86_400_000) / _INTERVAL_MS[interval])
    # Hyperliquid returns up to ~5000 bars per call; paginate if needed
    start_ms = now_ms - total_bars * _INTERVAL_MS[interval]
    all_raw: list[dict[str, Any]] = []
    cursor = start_ms
    chunk_ms = 4500 * _INTERVAL_MS[interval]

    while cursor < now_ms:
        end_chunk = min(now_ms, cursor + chunk_ms)
        payload = {
            "type": "candleSnapshot",
            "req": {
                "coin": coin,
                "interval": interval,
                "startTime": cursor,
                "endTime": end_chunk,
            },
        }
        req = urllib.request.Request(
            HYPERLIQUID_INFO_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=25.0, context=_ssl_context()) as resp:
            chunk = json.loads(resp.read().decode("utf-8"))
        if isinstance(chunk, list) and chunk:
            all_raw.extend(
                candle for candle in chunk
                if int(candle.get("T", int(candle["t"]) + _INTERVAL_MS[interval] - 1)) < now_ms
            )
        cursor = end_chunk + 1
        if cursor < now_ms:
            time.sleep(0.15)

    # Deduplicate & sort by timestamp
    by_ts: dict[int, dict[str, float]] = {}
    for c in all_raw:
        ts = int(c["t"])
        by_ts[ts] = {
            "t": float(ts),
            "o": float(c["o"]),
            "h": float(c["h"]),
            "l": float(c["l"]),
            "c": float(c["c"]),
            "v": float(c["v"]),
        }
    candles = [by_ts[k] for k in sorted(by_ts.keys())]
    if use_cache and candles:
        cache_file.write_text(json.dumps(candles), encoding="utf-8")
    return candles


# ---------------------------------------------------------------------------
# Precomputed Indicator Arrays (Zero-Lookahead, Pure Python)
# ---------------------------------------------------------------------------

def _ema_arr(vals: list[float], period: int) -> list[float]:
    if not vals:
        return []
    k = 2.0 / (period + 1)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def _sma_arr(vals: list[float], period: int) -> list[float]:
    out: list[float] = []
    running = 0.0
    for i, v in enumerate(vals):
        running += v
        if i >= period:
            running -= vals[i - period]
        denom = period if i >= period - 1 else (i + 1)
        out.append(running / denom)
    return out


def _rsi_arr(closes: list[float], period: int = 14) -> list[float]:
    n = len(closes)
    if n == 0:
        return []
    out = [50.0] * n
    if n <= period:
        return out
    gains = [0.0] * n
    losses = [0.0] * n
    for i in range(1, n):
        d = closes[i] - closes[i - 1]
        gains[i] = max(d, 0.0)
        losses[i] = max(-d, 0.0)
    avg_g = sum(gains[1 : period + 1]) / period
    avg_l = sum(losses[1 : period + 1]) / period
    out[period] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    for i in range(period + 1, n):
        avg_g = (avg_g * (period - 1) + gains[i]) / period
        avg_l = (avg_l * (period - 1) + losses[i]) / period
        out[i] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    return out


def _atr_arr(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> list[float]:
    n = len(closes)
    if n == 0:
        return []
    trs = [highs[0] - lows[0]]
    for i in range(1, n):
        trs.append(
            max(
                highs[i] - lows[i],
                abs(highs[i] - closes[i - 1]),
                abs(lows[i] - closes[i - 1]),
            )
        )
    out = [trs[0]] * n
    if n <= period:
        return out
    atr = sum(trs[:period]) / period
    out[period - 1] = atr
    for i in range(period, n):
        atr = (atr * (period - 1) + trs[i]) / period
        out[i] = atr
    return out


def _adx_arr(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> list[float]:
    n = len(closes)
    out = [20.0] * n
    if n <= period * 2:
        return out
    tr = [0.0] * n
    plus_dm = [0.0] * n
    minus_dm = [0.0] * n
    for i in range(1, n):
        tr[i] = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        plus_dm[i] = up if (up > dn and up > 0) else 0.0
        minus_dm[i] = dn if (dn > up and dn > 0) else 0.0
    sm_tr = sum(tr[1 : period + 1])
    sm_p = sum(plus_dm[1 : period + 1])
    sm_m = sum(minus_dm[1 : period + 1])
    dx_list: list[float] = []
    for i in range(period, n):
        if i > period:
            sm_tr = sm_tr - sm_tr / period + tr[i]
            sm_p = sm_p - sm_p / period + plus_dm[i]
            sm_m = sm_m - sm_m / period + minus_dm[i]
        pdi = (100.0 * sm_p / sm_tr) if sm_tr > 0 else 0.0
        mdi = (100.0 * sm_m / sm_tr) if sm_tr > 0 else 0.0
        dx = (100.0 * abs(pdi - mdi) / (pdi + mdi)) if (pdi + mdi) > 0 else 0.0
        dx_list.append(dx)
        if len(dx_list) == period:
            out[i] = sum(dx_list) / period
        elif len(dx_list) > period:
            out[i] = (out[i - 1] * (period - 1) + dx) / period
    return out


def _supertrend_arr(
    highs: list[float],
    lows: list[float],
    closes: list[float],
    period: int = 10,
    mult: float = 3.0,
) -> list[int]:
    """Return +1 for bullish Supertrend, -1 for bearish Supertrend."""
    n = len(closes)
    atr = _atr_arr(highs, lows, closes, period)
    upper = [0.0] * n
    lower = [0.0] * n
    direction = [1] * n
    for i in range(n):
        hl2 = (highs[i] + lows[i]) / 2.0
        bu = hl2 + mult * atr[i]
        bl = hl2 - mult * atr[i]
        if i == 0:
            upper[i] = bu
            lower[i] = bl
            continue
        upper[i] = bu if (bu < upper[i - 1] or closes[i - 1] > upper[i - 1]) else upper[i - 1]
        lower[i] = bl if (bl > lower[i - 1] or closes[i - 1] < lower[i - 1]) else lower[i - 1]
        if direction[i - 1] == 1:
            direction[i] = -1 if closes[i] < lower[i] else 1
        else:
            direction[i] = 1 if closes[i] > upper[i] else -1
    return direction


def _bb_arr(closes: list[float], period: int = 20, mult: float = 2.0) -> tuple[list[float], list[float], list[float], list[float]]:
    n = len(closes)
    mid = _sma_arr(closes, period)
    upper = [0.0] * n
    lower = [0.0] * n
    width = [0.0] * n
    for i in range(n):
        start = max(0, i - period + 1)
        w = closes[start : i + 1]
        m = mid[i]
        var = sum((x - m) ** 2 for x in w) / len(w)
        std = math.sqrt(var)
        upper[i] = m + mult * std
        lower[i] = m - mult * std
        width[i] = ((upper[i] - lower[i]) / m * 100.0) if m > 0 else 0.0
    return upper, mid, lower, width


def _wma_arr(vals: list[float], period: int) -> list[float]:
    n = len(vals)
    out = [vals[0]] * n if n else []
    denom = period * (period + 1) / 2.0
    for i in range(n):
        if i < period - 1:
            out[i] = sum(vals[: i + 1]) / (i + 1)
        else:
            wsum = 0.0
            for j in range(period):
                wsum += vals[i - period + 1 + j] * (j + 1)
            out[i] = wsum / denom
    return out


def _hma_arr(vals: list[float], period: int = 21) -> list[float]:
    if not vals:
        return []
    half = max(1, period // 2)
    sqrt_p = max(1, int(round(math.sqrt(period))))
    wma_half = _wma_arr(vals, half)
    wma_full = _wma_arr(vals, period)
    diff = [2.0 * a - b for a, b in zip(wma_half, wma_full)]
    return _wma_arr(diff, sqrt_p)


def _ut_bot_arr(
    highs: list[float],
    lows: list[float],
    closes: list[float],
    sensitivity: float = 2.0,
    atr_period: int = 10,
) -> tuple[list[int], list[float]]:
    """QuantNomad UT Bot Alerts ATR trailing stop (+1 long, -1 short)."""
    n = len(closes)
    atr = _atr_arr(highs, lows, closes, atr_period)
    stop = [closes[0]] * n if n else []
    pos = [1] * n
    for i in range(1, n):
        n_loss = sensitivity * atr[i]
        c = closes[i]
        pc = closes[i - 1]
        ps = stop[i - 1]
        if c > ps and pc > ps:
            stop[i] = max(ps, c - n_loss)
        elif c < ps and pc < ps:
            stop[i] = min(ps, c + n_loss)
        elif c > ps:
            stop[i] = c - n_loss
        else:
            stop[i] = c + n_loss
        if pc < ps and c > stop[i]:
            pos[i] = 1
        elif pc > ps and c < stop[i]:
            pos[i] = -1
        else:
            pos[i] = pos[i - 1]
    return pos, stop


def _chandelier_arr(
    highs: list[float],
    lows: list[float],
    closes: list[float],
    period: int = 22,
    mult: float = 3.0,
) -> tuple[list[float], list[float]]:
    n = len(closes)
    atr = _atr_arr(highs, lows, closes, period)
    ch_long = [0.0] * n
    ch_short = [0.0] * n
    for i in range(n):
        start = max(0, i - period + 1)
        ch_long[i] = max(highs[start : i + 1]) - mult * atr[i]
        ch_short[i] = min(lows[start : i + 1]) + mult * atr[i]
    return ch_long, ch_short


def _rolling_vwap_arr(
    highs: list[float],
    lows: list[float],
    closes: list[float],
    vols: list[float],
    window: int = 24,
) -> list[float]:
    n = len(closes)
    out = [closes[0]] * n if n else []
    for i in range(n):
        start = max(0, i - window + 1)
        pv = 0.0
        vs = 0.0
        for j in range(start, i + 1):
            tp = (highs[j] + lows[j] + closes[j]) / 3.0
            pv += tp * vols[j]
            vs += vols[j]
        out[i] = (pv / vs) if vs > 0 else closes[i]
    return out


def _ichimoku_arr(highs: list[float], lows: list[float]) -> tuple[list[float], list[float], list[float], list[float]]:
    n = len(highs)
    tenkan = [0.0] * n
    kijun = [0.0] * n
    span_a = [0.0] * n
    span_b = [0.0] * n
    for i in range(n):
        t_s = max(0, i - 8)
        k_s = max(0, i - 25)
        b_s = max(0, i - 51)
        tenkan[i] = (max(highs[t_s : i + 1]) + min(lows[t_s : i + 1])) / 2.0
        kijun[i] = (max(highs[k_s : i + 1]) + min(lows[k_s : i + 1])) / 2.0
        span_a[i] = (tenkan[i] + kijun[i]) / 2.0
        span_b[i] = (max(highs[b_s : i + 1]) + min(lows[b_s : i + 1])) / 2.0
    return tenkan, kijun, span_a, span_b


def precompute_indicators(candles: list[dict[str, float]]) -> dict[str, list[Any]]:
    highs = [c["h"] for c in candles]
    lows = [c["l"] for c in candles]
    closes = [c["c"] for c in candles]
    vols = [c["v"] for c in candles]

    ema5 = _ema_arr(closes, 5)
    ema12 = _ema_arr(closes, 12)
    ema16 = _ema_arr(closes, 16)
    ema26 = _ema_arr(closes, 26)
    ema35 = _ema_arr(closes, 35)
    ema50 = _ema_arr(closes, 50)
    ema200 = _ema_arr(closes, 200)
    macd_line = [a - b for a, b in zip(ema12, ema26)]
    macd_sig = _ema_arr(macd_line, 9)
    macd_hist = [m - s for m, s in zip(macd_line, macd_sig)]
    ewo = [((a - b) / c * 100.0) if c > 0 else 0.0 for a, b, c in zip(ema5, ema35, closes)]
    bb_up, bb_mid, bb_lo, bb_w = _bb_arr(closes, 20, 2.0)
    atr14 = _atr_arr(highs, lows, closes, 14)
    kc_mid = _ema_arr(closes, 20)
    kc_up = [m + 1.5 * a for m, a in zip(kc_mid, atr14)]
    kc_lo = [m - 1.5 * a for m, a in zip(kc_mid, atr14)]
    ut_dir, ut_stop = _ut_bot_arr(highs, lows, closes, sensitivity=2.0, atr_period=10)
    ch_long, ch_short = _chandelier_arr(highs, lows, closes, period=22, mult=3.0)
    tenkan, kijun, span_a, span_b = _ichimoku_arr(highs, lows)

    return {
        "o": [c["o"] for c in candles],
        "h": highs,
        "l": lows,
        "c": closes,
        "v": vols,
        "vol_sma20": _sma_arr(vols, 20),
        "ema16": ema16,
        "ema50": ema50,
        "ema200": ema200,
        "hma21": _hma_arr(closes, 21),
        "rsi14": _rsi_arr(closes, 14),
        "atr14": atr14,
        "adx14": _adx_arr(highs, lows, closes, 14),
        "supertrend": _supertrend_arr(highs, lows, closes, 10, 3.0),
        "ewo": ewo,
        "macd_hist": macd_hist,
        "bb_up": bb_up,
        "bb_mid": bb_mid,
        "bb_lo": bb_lo,
        "bb_w": bb_w,
        "kc_mid": kc_mid,
        "kc_up": kc_up,
        "kc_lo": kc_lo,
        "ut_dir": ut_dir,
        "ut_stop": ut_stop,
        "ch_long": ch_long,
        "ch_short": ch_short,
        "vwap24": _rolling_vwap_arr(highs, lows, closes, vols, 24),
        "tenkan": tenkan,
        "kijun": kijun,
        "span_a": span_a,
        "span_b": span_b,
    }


# ---------------------------------------------------------------------------
# Strategy Signal Definitions
# Returns: ("long" | "short" | None, sl_pct, tp_pct) on entry; bool on exit
# ---------------------------------------------------------------------------

@dataclass
class TradeResult:
    coin: str
    side: str
    entry_px: float
    exit_px: float
    pnl_pct: float  # net % return on notional (after fee + slippage + funding)
    exit_reason: str
    bars_held: int
    entry_ts: float = 0.0
    exit_ts: float = 0.0
    funding_pct: float = 0.0


@dataclass
class BacktestReport:
    strategy: str
    trades: int = 0
    wins: int = 0
    losses: int = 0
    win_rate_pct: float = 0.0
    net_return_pct: float = 0.0
    profit_factor: float = 0.0
    max_drawdown_pct: float = 0.0
    avg_trade_pct: float = 0.0
    sharpe_like: float = 0.0
    trade_log: list[TradeResult] = field(default_factory=list)


def _strat_supertrend_ema(ind: dict[str, list[Any]], i: int) -> tuple[str | None, float, float]:
    st_now, st_prev = ind["supertrend"][i], ind["supertrend"][i - 1]
    c = ind["c"][i]
    atr_pct = (ind["atr14"][i] / c * 100.0) if c > 0 else 1.5
    sl = max(1.0, min(6.0, atr_pct * 2.2))
    tp = sl * 3.0
    if st_now == 1 and st_prev == -1 and c > ind["ema200"][i] and ind["rsi14"][i] < 72:
        return "long", sl, tp
    if st_now == -1 and st_prev == 1 and c < ind["ema200"][i] and ind["rsi14"][i] > 28:
        return "short", sl, tp
    return None, sl, tp


def _exit_supertrend_ema(ind: dict[str, list[Any]], i: int, side: str) -> bool:
    return (side == "long" and ind["supertrend"][i] == -1) or (side == "short" and ind["supertrend"][i] == 1)


def _strat_nfi_ewo_pullback(ind: dict[str, list[Any]], i: int) -> tuple[str | None, float, float]:
    c = ind["c"][i]
    ema16 = ind["ema16"][i]
    ema200 = ind["ema200"][i]
    ewo = ind["ewo"][i]
    rsi = ind["rsi14"][i]
    atr_pct = (ind["atr14"][i] / c * 100.0) if c > 0 else 1.5
    sl = max(1.2, min(5.5, atr_pct * 2.0))
    tp = sl * 2.5
    if c > ema200 and c < ema16 * 0.992 and ewo > 1.2 and rsi < 44:
        return "long", sl, tp
    if c < ema200 and c > ema16 * 1.008 and ewo < -1.2 and rsi > 56:
        return "short", sl, tp
    return None, sl, tp


def _exit_nfi_ewo_pullback(ind: dict[str, list[Any]], i: int, side: str) -> bool:
    c = ind["c"][i]
    ema16 = ind["ema16"][i]
    rsi = ind["rsi14"][i]
    if side == "long" and c > ema16 * 1.006 and rsi > 62:
        return True
    if side == "short" and c < ema16 * 0.994 and rsi < 38:
        return True
    return False


def _strat_donchian_turtle(ind: dict[str, list[Any]], i: int) -> tuple[str | None, float, float]:
    if i < 25:
        return None, 2.0, 6.0
    c = ind["c"][i]
    hh20 = max(ind["h"][i - 20 : i])
    ll20 = min(ind["l"][i - 20 : i])
    vol_ok = ind["v"][i] >= ind["vol_sma20"][i] * 1.1
    atr_pct = (ind["atr14"][i] / c * 100.0) if c > 0 else 1.5
    sl = max(1.2, min(6.0, atr_pct * 2.0))
    tp = sl * 4.0  # let turtle winners run; 10-bar channel exit trails
    if c > hh20 and c > ind["ema50"][i] and vol_ok:
        return "long", sl, tp
    if c < ll20 and c < ind["ema50"][i] and vol_ok:
        return "short", sl, tp
    return None, sl, tp


def _exit_donchian_turtle(ind: dict[str, list[Any]], i: int, side: str) -> bool:
    if i < 12:
        return False
    c = ind["c"][i]
    if side == "long" and c < min(ind["l"][i - 10 : i]):
        return True
    if side == "short" and c > max(ind["h"][i - 10 : i]):
        return True
    return False


def _strat_bb_rsi_meanrev(ind: dict[str, list[Any]], i: int) -> tuple[str | None, float, float]:
    c = ind["c"][i]
    rsi = ind["rsi14"][i]
    adx = ind["adx14"][i]
    atr_pct = (ind["atr14"][i] / c * 100.0) if c > 0 else 1.5
    sl = max(1.0, min(4.5, atr_pct * 1.8))
    tp = sl * 2.0
    if adx < 28:
        if c < ind["bb_lo"][i] and rsi < 30:
            return "long", sl, tp
        if c > ind["bb_up"][i] and rsi > 70:
            return "short", sl, tp
    return None, sl, tp


def _exit_bb_rsi_meanrev(ind: dict[str, list[Any]], i: int, side: str) -> bool:
    c = ind["c"][i]
    mid = ind["bb_mid"][i]
    return (side == "long" and c >= mid) or (side == "short" and c <= mid)


def _strat_privyn_squeeze(ind: dict[str, list[Any]], i: int) -> tuple[str | None, float, float]:
    if i < 35:
        return None, 2.0, 5.0
    c = ind["c"][i]
    recent_w = sorted(ind["bb_w"][i - 15 : i])
    med_w = recent_w[len(recent_w) // 2]
    squeezed = ind["bb_w"][i - 1] <= med_w * 0.85 or ind["bb_w"][i - 1] <= 3.0
    vol_spike = ind["v"][i] >= ind["vol_sma20"][i] * 1.4
    hist_rising = ind["macd_hist"][i] > ind["macd_hist"][i - 1]
    atr_pct = (ind["atr14"][i] / c * 100.0) if c > 0 else 1.5
    sl = max(1.0, min(5.0, atr_pct * 1.5))
    tp = sl * 3.0
    if squeezed and vol_spike:
        if c > ind["bb_mid"][i] and hist_rising and ind["macd_hist"][i] > 0:
            return "long", sl, tp
        if c < ind["bb_mid"][i] and not hist_rising and ind["macd_hist"][i] < 0:
            return "short", sl, tp
    return None, sl, tp


def _exit_privyn_squeeze(ind: dict[str, list[Any]], i: int, side: str) -> bool:
    return False  # exits purely on SL/TP


def _strat_ut_bot_chandelier(ind: dict[str, list[Any]], i: int) -> tuple[str | None, float, float]:
    """UT Bot Alerts (ATR trailing crossover) + EMA200 + ADX > 20 + Chandelier Exit."""
    c = ind["c"][i]
    atr_pct = (ind["atr14"][i] / c * 100.0) if c > 0 else 1.5
    sl = max(1.0, min(5.5, atr_pct * 2.0))
    tp = sl * 2.5
    if ind["adx14"][i] < 20:
        return None, sl, tp
    if ind["ut_dir"][i] == 1 and ind["ut_dir"][i - 1] == -1 and c > ind["ema200"][i] and c > ind["vwap24"][i]:
        return "long", sl, tp
    if ind["ut_dir"][i] == -1 and ind["ut_dir"][i - 1] == 1 and c < ind["ema200"][i] and c < ind["vwap24"][i]:
        return "short", sl, tp
    return None, sl, tp


def _exit_ut_bot_chandelier(ind: dict[str, list[Any]], i: int, side: str) -> bool:
    c = ind["c"][i]
    if side == "long" and (c < ind["ch_long"][i] or ind["ut_dir"][i] == -1):
        return True
    if side == "short" and (c > ind["ch_short"][i] or ind["ut_dir"][i] == 1):
        return True
    return False


def _strat_lazybear_squeeze_vwap(ind: dict[str, list[Any]], i: int) -> tuple[str | None, float, float]:
    """LazyBear BB-inside-Keltner Squeeze Release + Rolling VWAP + Momentum."""
    c = ind["c"][i]
    atr_pct = (ind["atr14"][i] / c * 100.0) if c > 0 else 1.5
    sl = max(1.0, min(5.0, atr_pct * 1.8))
    tp = sl * 2.2
    prev_sq = ind["bb_up"][i - 1] < ind["kc_up"][i - 1] and ind["bb_lo"][i - 1] > ind["kc_lo"][i - 1]
    now_sq = ind["bb_up"][i] < ind["kc_up"][i] and ind["bb_lo"][i] > ind["kc_lo"][i]
    released = prev_sq and not now_sq
    if not released:
        return None, sl, tp
    hist_rising = ind["macd_hist"][i] > ind["macd_hist"][i - 1]
    if c > ind["vwap24"][i] and hist_rising and ind["macd_hist"][i] > 0:
        return "long", sl, tp
    if c < ind["vwap24"][i] and not hist_rising and ind["macd_hist"][i] < 0:
        return "short", sl, tp
    return None, sl, tp


def _exit_lazybear_squeeze_vwap(ind: dict[str, list[Any]], i: int, side: str) -> bool:
    if side == "long" and ind["macd_hist"][i] < 0 and ind["c"][i] < ind["vwap24"][i]:
        return True
    if side == "short" and ind["macd_hist"][i] > 0 and ind["c"][i] > ind["vwap24"][i]:
        return True
    return False


def _strat_hull_keltner_pullback(ind: dict[str, list[Any]], i: int) -> tuple[str | None, float, float]:
    """High-WinRate Hull MA(21) + EMA50/200 Trend + Keltner Mid Pullback + RSI Power Zone."""
    c = ind["c"][i]
    atr_pct = (ind["atr14"][i] / c * 100.0) if c > 0 else 1.5
    sl = max(1.2, min(5.0, atr_pct * 2.0))
    tp = sl * 1.8  # tighter R:R aimed at higher win rate
    hma_up = ind["hma21"][i] > ind["hma21"][i - 1]
    hma_dn = ind["hma21"][i] < ind["hma21"][i - 1]
    rsi = ind["rsi14"][i]
    if ind["adx14"][i] < 22:
        return None, sl, tp
    if (
        ind["ema50"][i] > ind["ema200"][i]
        and hma_up
        and ind["l"][i] <= ind["kc_mid"][i] <= c
        and 42 <= rsi <= 58
    ):
        return "long", sl, tp
    if (
        ind["ema50"][i] < ind["ema200"][i]
        and hma_dn
        and ind["h"][i] >= ind["kc_mid"][i] >= c
        and 42 <= rsi <= 58
    ):
        return "short", sl, tp
    return None, sl, tp


def _exit_hull_keltner_pullback(ind: dict[str, list[Any]], i: int, side: str) -> bool:
    if side == "long" and ind["c"][i] >= ind["kc_up"][i]:
        return True
    if side == "short" and ind["c"][i] <= ind["kc_lo"][i]:
        return True
    return False


def _strat_ichimoku_rsi_trend(ind: dict[str, list[Any]], i: int) -> tuple[str | None, float, float]:
    """Ichimoku Cloud Breakout + Tenkan/Kijun Cross + RSI Trend Zone."""
    c = ind["c"][i]
    atr_pct = (ind["atr14"][i] / c * 100.0) if c > 0 else 1.5
    sl = max(1.2, min(5.5, atr_pct * 2.2))
    tp = sl * 2.8
    cloud_top = max(ind["span_a"][i], ind["span_b"][i])
    cloud_bot = min(ind["span_a"][i], ind["span_b"][i])
    tk_cross_up = ind["tenkan"][i] > ind["kijun"][i] and ind["tenkan"][i - 1] <= ind["kijun"][i - 1]
    tk_cross_dn = ind["tenkan"][i] < ind["kijun"][i] and ind["tenkan"][i - 1] >= ind["kijun"][i - 1]
    rsi = ind["rsi14"][i]
    if tk_cross_up and c > cloud_top and 48 <= rsi <= 68:
        return "long", sl, tp
    if tk_cross_dn and c < cloud_bot and 32 <= rsi <= 52:
        return "short", sl, tp
    return None, sl, tp


def _exit_ichimoku_rsi_trend(ind: dict[str, list[Any]], i: int, side: str) -> bool:
    c = ind["c"][i]
    if side == "long" and c < ind["kijun"][i]:
        return True
    if side == "short" and c > ind["kijun"][i]:
        return True
    return False


STRATEGIES: dict[str, tuple[Callable, Callable]] = {
    "supertrend_ema": (_strat_supertrend_ema, _exit_supertrend_ema),
    "ut_bot_chandelier": (_strat_ut_bot_chandelier, _exit_ut_bot_chandelier),
    "lazybear_squeeze_vwap": (_strat_lazybear_squeeze_vwap, _exit_lazybear_squeeze_vwap),
    "hull_keltner_pullback": (_strat_hull_keltner_pullback, _exit_hull_keltner_pullback),
    "ichimoku_rsi_trend": (_strat_ichimoku_rsi_trend, _exit_ichimoku_rsi_trend),
    "nfi_ewo_pullback": (_strat_nfi_ewo_pullback, _exit_nfi_ewo_pullback),
    "donchian_turtle": (_strat_donchian_turtle, _exit_donchian_turtle),
    "bb_rsi_meanrev": (_strat_bb_rsi_meanrev, _exit_bb_rsi_meanrev),
    "privyn_squeeze": (_strat_privyn_squeeze, _exit_privyn_squeeze),
}


# ---------------------------------------------------------------------------
# Backtest Engine
# ---------------------------------------------------------------------------

def run_strategy_backtest(
    strategy_name: str,
    candles_by_coin: dict[str, list[dict[str, float]]],
    *,
    round_trip_cost_pct: float = 0.13,
    leverage: float = 1.0,
    funding_rate_per_hour_pct: float = 0.00125,
    funding_by_coin: dict[str, list[tuple[int, float]]] | None = None,
    max_concurrent_positions: int | None = 1,
    min_eval_ts: float | None = None,
    strategy_pair: tuple[Callable, Callable] | None = None,
    warmup_bars: int = 50,
) -> BacktestReport:
    """Chronological, zero-lookahead portfolio backtest with next-bar execution & funding.

    Signals evaluated on closed bar `i` execute at the next bar's open (`i + 1`).
    SL/TP are evaluated intrabar with worst-case SL-first tie-break and gap-open fills.
    Equity and max drawdown are computed in strict chronological exit order.
    """
    if strategy_pair is not None:
        entry_fn, exit_fn = strategy_pair
    else:
        if strategy_name not in STRATEGIES:
            raise ValueError(f"Unknown strategy: {strategy_name}")
        entry_fn, exit_fn = STRATEGIES[strategy_name]

    coins = [c for c, rows in candles_by_coin.items() if len(rows) > warmup_bars + 1]
    ind_by_coin: dict[str, dict[str, list[Any]]] = {}
    ts_index_by_coin: dict[str, dict[float, int]] = {}
    all_ts_set: set[float] = set()

    for coin in coins:
        rows = candles_by_coin[coin]
        ind_by_coin[coin] = precompute_indicators(rows)
        idx_map: dict[float, int] = {}
        for i, bar in enumerate(rows):
            ts = float(bar["t"])
            idx_map[ts] = i
            if i >= warmup_bars:
                all_ts_set.add(ts)
        ts_index_by_coin[coin] = idx_map

    timeline = sorted(all_ts_set)
    open_positions: dict[str, dict[str, Any]] = {}
    reserved_until: dict[str, float] = {}
    pending_entries: dict[str, tuple[str, float, float]] = {}
    pending_exits: set[str] = set()
    trades: list[TradeResult] = []

    def _funding_pnl_pct(coin: str, side: str, entry_ts: float, exit_ts: float) -> float:
        sign = 1.0 if side == "long" else -1.0
        if funding_by_coin is not None and coin in funding_by_coin:
            total = 0.0
            for f_ts, rate in funding_by_coin[coin]:
                if entry_ts < float(f_ts) <= exit_ts:
                    total += -sign * float(rate) * 100.0
            return total
        held_hours = max(0.0, (exit_ts - entry_ts) / 3_600_000.0)
        return -sign * funding_rate_per_hour_pct * held_hours

    for ts in timeline:
        reserved_until = {coin: end for coin, end in reserved_until.items() if end > ts}
        # 1. Execute pending next-bar exits at current bar open
        for coin in list(pending_exits):
            pos = open_positions.get(coin)
            if pos is None:
                pending_exits.discard(coin)
                continue
            idx = ts_index_by_coin.get(coin, {}).get(ts)
            if idx is None:
                # Keep pending exit until this coin's next bar arrives
                continue
            o = ind_by_coin[coin]["o"][idx]
            side = pos["side"]
            entry_px = pos["entry_px"]
            raw_pct = ((o - entry_px) / entry_px * 100.0) if side == "long" else ((entry_px - o) / entry_px * 100.0)
            fund_pct = _funding_pnl_pct(coin, side, pos["entry_ts"], ts)
            net_pct = (raw_pct + fund_pct - round_trip_cost_pct) * leverage
            trades.append(
                TradeResult(
                    coin=coin,
                    side=side,
                    entry_px=entry_px,
                    exit_px=o,
                    pnl_pct=round(net_pct, 3),
                    exit_reason="SIGNAL",
                    bars_held=idx - pos["entry_idx"],
                    entry_ts=pos["entry_ts"],
                    exit_ts=ts,
                    funding_pct=round(fund_pct, 4),
                )
            )
            del open_positions[coin]
            pending_exits.discard(coin)

        # 2. Execute pending next-bar entries at current bar open (respecting max_concurrent_positions)
        for coin in coins:
            if coin not in pending_entries:
                continue
            idx = ts_index_by_coin[coin].get(ts)
            if idx is None:
                # Keep pending entry until this coin's next bar arrives
                continue
            side_sig, sl_pct, tp_pct = pending_entries.pop(coin)
            if coin in open_positions or coin in reserved_until:
                continue
            if max_concurrent_positions is not None and len(open_positions) + len(reserved_until) >= max_concurrent_positions:
                continue
            o = ind_by_coin[coin]["o"][idx]
            if o <= 0:
                continue
            sl_px = o * (1.0 - sl_pct / 100.0) if side_sig == "long" else o * (1.0 + sl_pct / 100.0)
            tp_px = o * (1.0 + tp_pct / 100.0) if side_sig == "long" else o * (1.0 - tp_pct / 100.0)
            open_positions[coin] = {
                "side": side_sig,
                "entry_px": o,
                "sl_px": sl_px,
                "tp_px": tp_px,
                "entry_idx": idx,
                "entry_ts": ts,
            }

        # 3. Check intrabar SL/TP on open positions, then evaluate closed-bar signals for next bar
        for coin in coins:
            idx = ts_index_by_coin[coin].get(ts)
            if idx is None:
                continue
            ind = ind_by_coin[coin]
            o = ind["o"][idx]
            h = ind["h"][idx]
            l = ind["l"][idx]

            pos = open_positions.get(coin)
            if pos is not None:
                side = pos["side"]
                entry_px = pos["entry_px"]
                sl_px = pos["sl_px"]
                tp_px = pos["tp_px"]
                exit_px: float | None = None
                reason = ""

                # Conservative worst-case intrabar check: SL checked before TP, gap-open respected
                if side == "long":
                    if l <= sl_px:
                        exit_px, reason = min(sl_px, o), "SL"
                    elif h >= tp_px:
                        exit_px, reason = tp_px, "TP"
                else:
                    if h >= sl_px:
                        exit_px, reason = max(sl_px, o), "SL"
                    elif l <= tp_px:
                        exit_px, reason = tp_px, "TP"

                if exit_px is not None:
                    rows = candles_by_coin[coin]
                    bar_end = float(rows[idx + 1]["t"]) if idx + 1 < len(rows) else ts + float(rows[idx]["t"] - rows[idx - 1]["t"])
                    raw_pct = (
                        ((exit_px - entry_px) / entry_px * 100.0)
                        if side == "long"
                        else ((entry_px - exit_px) / entry_px * 100.0)
                    )
                    fund_pct = _funding_pnl_pct(coin, side, pos["entry_ts"], bar_end)
                    net_pct = (raw_pct + fund_pct - round_trip_cost_pct) * leverage
                    trades.append(
                        TradeResult(
                            coin=coin,
                            side=side,
                            entry_px=entry_px,
                            exit_px=exit_px,
                            pnl_pct=round(net_pct, 3),
                            exit_reason=reason,
                            bars_held=idx - pos["entry_idx"],
                            entry_ts=pos["entry_ts"],
                            exit_ts=bar_end,
                            funding_pct=round(fund_pct, 4),
                        )
                    )
                    del open_positions[coin]
                    reserved_until[coin] = bar_end
                elif exit_fn(ind, idx, side):
                    pending_exits.add(coin)
                continue

            if min_eval_ts is not None and ts < min_eval_ts:
                continue
            side_sig, sl_pct, tp_pct = entry_fn(ind, idx)
            if side_sig in ("long", "short"):
                pending_entries[coin] = (side_sig, sl_pct, tp_pct)

    trades.sort(key=lambda t: (t.exit_ts, t.entry_ts))

    # Aggregate statistics
    report = BacktestReport(strategy=strategy_name, trade_log=trades)
    if not trades:
        return report

    report.trades = len(trades)
    wins = [t.pnl_pct for t in trades if t.pnl_pct > 0]
    losses = [t.pnl_pct for t in trades if t.pnl_pct <= 0]
    report.wins = len(wins)
    report.losses = len(losses)
    report.win_rate_pct = round(len(wins) / len(trades) * 100.0, 1)

    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    report.profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)

    # Chronological equity curve (1x notional compounding per closed trade)
    equity = 100.0
    peak = 100.0
    max_dd = 0.0
    for t in trades:
        equity *= 1.0 + (t.pnl_pct / 100.0)
        peak = max(peak, equity)
        dd = ((peak - equity) / peak * 100.0) if peak > 0 else 0.0
        max_dd = max(max_dd, dd)

    report.net_return_pct = round(equity - 100.0, 2)
    report.max_drawdown_pct = round(max_dd, 2)
    pnls = [t.pnl_pct for t in trades]
    mean_pnl = sum(pnls) / len(pnls)
    report.avg_trade_pct = round(mean_pnl, 3)
    var = sum((x - mean_pnl) ** 2 for x in pnls) / len(pnls)
    std = math.sqrt(var)
    report.sharpe_like = round((mean_pnl / std) * math.sqrt(len(pnls)), 2) if std > 0 else 0.0
    return report


def render_leaderboard(reports: list[BacktestReport], *, title: str) -> None:
    console = Console()
    ranked = sorted(reports, key=lambda r: (r.profit_factor, r.net_return_pct), reverse=True)
    tbl = Table(title=title, box=box.ROUNDED, border_style="cyan", expand=True)
    tbl.add_column("Rank", justify="center", style="dim")
    tbl.add_column("Strategy", style="bold")
    tbl.add_column("Trades", justify="right")
    tbl.add_column("Win Rate", justify="right")
    tbl.add_column("Profit Factor", justify="right")
    tbl.add_column("Net Return (1x)", justify="right")
    tbl.add_column("Max DD", justify="right")
    tbl.add_column("Avg Trade", justify="right")

    for idx, r in enumerate(ranked, 1):
        pf_color = "bold green" if r.profit_factor >= 1.2 else ("yellow" if r.profit_factor >= 1.0 else "red")
        ret_color = "bold green" if r.net_return_pct > 0 else "red"
        tbl.add_row(
            str(idx),
            r.strategy,
            str(r.trades),
            f"{r.win_rate_pct:.1f}%",
            f"[{pf_color}]{r.profit_factor:.2f}[/]",
            f"[{ret_color}]{r.net_return_pct:+.2f}%[/]",
            f"[red]-{r.max_drawdown_pct:.2f}%[/]",
            f"{r.avg_trade_pct:+.3f}%",
        )
    console.print(tbl)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Hyperliquid Strategy Backtest Arena")
    parser.add_argument("--coins", default="BTC,ETH,SOL,HYPE,DOGE", help="Comma-separated coins")
    parser.add_argument("--interval", default="1h", choices=["5m", "15m", "1h", "4h"])
    parser.add_argument("--days", type=int, default=60, help="Historical lookback days")
    parser.add_argument("--cost-pct", type=float, default=0.10, help="Round-trip fee+slippage percent")
    parser.add_argument("--no-cache", action="store_true", help="Force re-fetch candles from Hyperliquid")
    args = parser.parse_args(argv)

    coins = [c.strip() for c in args.coins.split(",") if c.strip()]
    console = Console()
    console.print(f"[cyan]Fetching {args.days}d of {args.interval} candles from Hyperliquid for {coins}...[/]")
    candles_by_coin: dict[str, list[dict[str, float]]] = {}
    for coin in coins:
        candles = fetch_hyperliquid_candles(
            coin,
            interval=args.interval,
            days=args.days,
            use_cache=not args.no_cache,
        )
        candles_by_coin[coin] = candles
        console.print(f"  [dim]{coin}: {len(candles)} bars[/]")

    reports = [
        run_strategy_backtest(name, candles_by_coin, round_trip_cost_pct=args.cost_pct)
        for name in STRATEGIES
    ]
    render_leaderboard(
        reports,
        title=f"Hyperliquid Backtest Arena ({args.interval} | {args.days}d | {', '.join(coins)} | fee+slip={args.cost_pct}%)",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

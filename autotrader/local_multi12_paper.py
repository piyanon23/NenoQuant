"""Multi-strategy Local Paper runner for Local #9 through Local #20 (12 distinct researched strategies).

Runs all 12 bots in a single rate-limit-friendly process sharing one Hyperliquid
candle + funding fetch per cycle, while keeping isolated $1,000 equity, CSV trade logs,
state JSON, and health JSON per strategy under `logs/local_multi12/<slug>/`.
"""

from __future__ import annotations

import argparse
import csv
import fcntl
import json
import math
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

INFO_URL = "https://api.hyperliquid.xyz/info"
CORE_10_COINS = ("BTC", "ETH", "SOL", "HYPE", "DOGE", "XRP", "SUI", "AVAX", "LINK", "LTC")
STARTING_EQUITY_USD = 1_000.0
TAKER_FEE_PER_SIDE = 0.00045
SLIPPAGE_PER_SIDE = 0.0005
REQUEST_TIMEOUT_SECONDS = 8
REQUEST_PACING_SECONDS = 0.10
MAX_SIGNAL_AGE_SECONDS = 120
CANDLE_COUNT = 260
MIN_CANDLES = 205

TRADE_FIELDS = (
    "trade_id", "coin", "side", "opened_utc", "closed_utc", "entry_bar_utc",
    "exit_bar_utc", "entry_price", "exit_price", "quantity", "notional_usd",
    "leverage", "gross_pnl_usd", "fee_cost_usd", "slippage_cost_usd",
    "total_cost_usd", "net_pnl_usd", "exit_reason",
)


@dataclass(frozen=True)
class StrategySpec:
    num: int
    slug: str
    label: str
    interval: str  # "5m" or "15m"
    coins: tuple[str, ...]
    notional_usd: float
    leverage: float
    tp_pct: float
    sl_pct: float
    max_hold_seconds: int
    max_positions: int
    cooldown_seconds: int
    note: str


SPECS: tuple[StrategySpec, ...] = (
    StrategySpec(
        num=9, slug="btc_fast_dualthrust", label="Local #9 BTC Fast DualThrust",
        interval="5m", coins=("BTC",), notional_usd=2_000.0, leverage=20.0,
        tp_pct=0.014, sl_pct=0.009, max_hold_seconds=2 * 3600, max_positions=1,
        cooldown_seconds=15 * 60, note="BTC-only 5m DualThrust fast profit (20x, TP1.4/SL0.9)",
    ),
    StrategySpec(
        num=10, slug="nr7_breakout_15m", label="Local #10 NR7 Breakout 15m",
        interval="15m", coins=CORE_10_COINS, notional_usd=1_000.0, leverage=10.0,
        tp_pct=0.024, sl_pct=0.014, max_hold_seconds=5 * 3600, max_positions=2,
        cooldown_seconds=30 * 60, note="Crabel NR7 compression breakout + VWAP + BTC Gate",
    ),
    StrategySpec(
        num=11, slug="keltner_break_15m", label="Local #11 Keltner Break 15m",
        interval="15m", coins=CORE_10_COINS, notional_usd=1_000.0, leverage=10.0,
        tp_pct=0.024, sl_pct=0.014, max_hold_seconds=6 * 3600, max_positions=2,
        cooldown_seconds=30 * 60, note="Keltner EMA20±1.8ATR breakout + ADX22 + BTC Gate",
    ),
    StrategySpec(
        num=12, slug="ttm_squeeze_15m", label="Local #12 TTM Squeeze 15m",
        interval="15m", coins=CORE_10_COINS, notional_usd=1_000.0, leverage=10.0,
        tp_pct=0.026, sl_pct=0.015, max_hold_seconds=6 * 3600, max_positions=2,
        cooldown_seconds=30 * 60, note="TTM BB-inside-Keltner squeeze release + MACD + BTC Gate",
    ),
    StrategySpec(
        num=13, slug="donchian20_adx_15m", label="Local #13 Donchian20 ADX 15m",
        interval="15m", coins=CORE_10_COINS, notional_usd=1_000.0, leverage=10.0,
        tp_pct=0.024, sl_pct=0.015, max_hold_seconds=6 * 3600, max_positions=2,
        cooldown_seconds=30 * 60, note="Donchian 20-bar breakout + EMA50/200 + ADX22 + BTC Gate",
    ),
    StrategySpec(
        num=14, slug="hma_slope_pb_15m", label="Local #14 HMA Slope PB 15m",
        interval="15m", coins=CORE_10_COINS, notional_usd=1_000.0, leverage=10.0,
        tp_pct=0.020, sl_pct=0.012, max_hold_seconds=5 * 3600, max_positions=2,
        cooldown_seconds=30 * 60, note="Hull MA20 slope flip + EMA100 + BTC Gate",
    ),
    StrategySpec(
        num=15, slug="vwap_trend_pb_15m", label="Local #15 VWAP Trend PB 15m",
        interval="15m", coins=CORE_10_COINS, notional_usd=1_000.0, leverage=10.0,
        tp_pct=0.022, sl_pct=0.013, max_hold_seconds=5 * 3600, max_positions=2,
        cooldown_seconds=30 * 60, note="Rolling VWAP pullback in EMA20/50/200 trend + BTC Gate",
    ),
    StrategySpec(
        num=16, slug="atr_channel_15m", label="Local #16 ATR Channel 15m",
        interval="15m", coins=CORE_10_COINS, notional_usd=1_000.0, leverage=10.0,
        tp_pct=0.026, sl_pct=0.015, max_hold_seconds=6 * 3600, max_positions=2,
        cooldown_seconds=30 * 60, note="1.5x ATR impulse breakout + ADX24 + EMA50/200 + BTC Gate",
    ),
    StrategySpec(
        num=17, slug="rsi_midline_15m", label="Local #17 RSI Midline 15m",
        interval="15m", coins=CORE_10_COINS, notional_usd=1_000.0, leverage=10.0,
        tp_pct=0.022, sl_pct=0.013, max_hold_seconds=5 * 3600, max_positions=2,
        cooldown_seconds=30 * 60, note="Constance Brown RSI14 50-midline bounce + VWAP + BTC Gate",
    ),
    StrategySpec(
        num=18, slug="session_orb_15m", label="Local #18 Session ORB 15m",
        interval="15m", coins=CORE_10_COINS, notional_usd=1_000.0, leverage=10.0,
        tp_pct=0.022, sl_pct=0.013, max_hold_seconds=4 * 3600, max_positions=2,
        cooldown_seconds=30 * 60, note="Asia/London/NY session opening range breakout + BTC Gate",
    ),
    StrategySpec(
        num=19, slug="bb_rsi_snap_15m", label="Local #19 BB+RSI Snap 15m",
        interval="15m", coins=CORE_10_COINS, notional_usd=1_000.0, leverage=10.0,
        tp_pct=0.018, sl_pct=0.012, max_hold_seconds=4 * 3600, max_positions=2,
        cooldown_seconds=30 * 60, note="Bollinger(20,2) + RSI14 band reclaim snapback + BTC Gate",
    ),
    StrategySpec(
        num=20, slug="funding_crowd_fade", label="Local #20 Funding Crowd Fade",
        interval="15m", coins=CORE_10_COINS, notional_usd=1_000.0, leverage=10.0,
        tp_pct=0.022, sl_pct=0.013, max_hold_seconds=6 * 3600, max_positions=2,
        cooldown_seconds=45 * 60, note="Perp extreme funding rate + RSI exhaustion reversal fade",
    ),
)


def utc(seconds: int | float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


def candle_close_seconds(bar: dict) -> int:
    return (int(bar["T"]) + 1) // 1000


def atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        json.dump(payload, tmp, indent=2, sort_keys=True)
        tmp.write("\n")
        tmp_path = Path(tmp.name)
    tmp_path.replace(path)


def append_trade_csv(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    exists = path.exists() and path.stat().st_size > 0
    with path.open("a", newline="", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        w = csv.DictWriter(f, fieldnames=TRADE_FIELDS)
        if not exists:
            w.writeheader()
        w.writerow({k: row[k] for k in TRADE_FIELDS})


# --- Indicators ---

def ema_series(vals: list[float], p: int) -> list[float]:
    if not vals:
        return []
    k = 2.0 / (p + 1)
    out = [float(vals[0])]
    for v in vals[1:]:
        out.append(float(v) * k + out[-1] * (1.0 - k))
    return out


def sma_series(vals: list[float], p: int) -> list[float]:
    out = [0.0] * len(vals)
    s = 0.0
    for i, v in enumerate(vals):
        s += float(v)
        if i >= p:
            s -= float(vals[i - p])
        out[i] = s / min(i + 1, p)
    return out


def wma_series(vals: list[float], p: int) -> list[float]:
    if not vals:
        return []
    out = [float(vals[0])] * len(vals)
    denom = p * (p + 1) / 2.0
    for i in range(p - 1, len(vals)):
        acc = 0.0
        for j in range(p):
            acc += float(vals[i - p + 1 + j]) * (j + 1)
        out[i] = acc / denom
    return out


def hma_series(vals: list[float], p: int = 20) -> list[float]:
    half = max(1, p // 2)
    sq = max(1, int(math.sqrt(p)))
    w1 = wma_series(vals, half)
    w2 = wma_series(vals, p)
    diff = [2.0 * a - b for a, b in zip(w1, w2)]
    return wma_series(diff, sq)


def rsi_series(vals: list[float], p: int = 14) -> list[float]:
    out = [50.0] * len(vals)
    if len(vals) <= p:
        return out
    gains, losses = [], []
    for i in range(1, len(vals)):
        d = float(vals[i]) - float(vals[i - 1])
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    ag = sum(gains[:p]) / p
    al = sum(losses[:p]) / p
    out[p] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    for i in range(p + 1, len(vals)):
        ag = (ag * (p - 1) + gains[i - 1]) / p
        al = (al * (p - 1) + losses[i - 1]) / p
        out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


def atr_series(bars: list[dict], p: int = 14) -> list[float]:
    n = len(bars)
    out = [0.0] * n
    if n <= p:
        return out
    trs = [0.0] * n
    for i in range(1, n):
        h, l, pc = float(bars[i]["h"]), float(bars[i]["l"]), float(bars[i - 1]["c"])
        trs[i] = max(h - l, abs(h - pc), abs(l - pc))
    val = sum(trs[1:p + 1]) / p
    out[p] = val
    for i in range(p + 1, n):
        val = (val * (p - 1) + trs[i]) / p
        out[i] = val
    return out


def adx_series(bars: list[dict], p: int = 14) -> list[float]:
    n = len(bars)
    out = [0.0] * n
    if n <= 2 * p:
        return out
    tr, pdm, mdm = [0.0] * n, [0.0] * n, [0.0] * n
    for i in range(1, n):
        h, l = float(bars[i]["h"]), float(bars[i]["l"])
        ph, pl, pc = float(bars[i - 1]["h"]), float(bars[i - 1]["l"]), float(bars[i - 1]["c"])
        tr[i] = max(h - l, abs(h - pc), abs(l - pc))
        up, dn = h - ph, pl - l
        pdm[i] = up if up > dn and up > 0 else 0.0
        mdm[i] = dn if dn > up and dn > 0 else 0.0
    atr_s = sum(tr[1:p + 1])
    p_s = sum(pdm[1:p + 1])
    m_s = sum(mdm[1:p + 1])
    dxs = [0.0] * n
    for i in range(p, n):
        if i > p:
            atr_s = atr_s - atr_s / p + tr[i]
            p_s = p_s - p_s / p + pdm[i]
            m_s = m_s - m_s / p + mdm[i]
        pdi = 100.0 * p_s / atr_s if atr_s > 0 else 0.0
        mdi = 100.0 * m_s / atr_s if atr_s > 0 else 0.0
        dxs[i] = 100.0 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) > 0 else 0.0
    val = sum(dxs[p:2 * p]) / p
    out[2 * p - 1] = val
    for i in range(2 * p, n):
        val = (val * (p - 1) + dxs[i]) / p
        out[i] = val
    return out


def rolling_vwap_last(bars: list[dict], window: int = 48) -> float:
    chunk = bars[-window:]
    pv = 0.0
    vv = 0.0
    for b in chunk:
        tp = (float(b["h"]) + float(b["l"]) + float(b["c"])) / 3.0
        v = max(float(b["v"]), 1e-9)
        pv += tp * v
        vv += v
    return pv / vv if vv > 0 else float(bars[-1]["c"])


def compute_indicators(bars: list[dict]) -> dict:
    c = [float(b["c"]) for b in bars]
    v = [float(b["v"]) for b in bars]
    e12 = ema_series(c, 12)
    e20 = ema_series(c, 20)
    e26 = ema_series(c, 26)
    e50 = ema_series(c, 50)
    e100 = ema_series(c, 100)
    e200 = ema_series(c, 200)
    macd = [a - b for a, b in zip(e12, e26)]
    macd_sig = ema_series(macd, 9)
    macd_hist = [a - b for a, b in zip(macd, macd_sig)]
    r14 = rsi_series(c, 14)
    at14 = atr_series(bars, 14)
    ax14 = adx_series(bars, 14)
    vsma20 = sma_series(v, 20)
    hm20 = hma_series(c, 20)
    s20 = sma_series(c, 20)
    bb_sd = [0.0] * len(c)
    for i in range(max(19, len(c) - 3), len(c)):
        m = s20[i]
        bb_sd[i] = math.sqrt(sum((c[j] - m) ** 2 for j in range(i - 19, i + 1)) / 20.0)
    vw = rolling_vwap_last(bars, 48)
    return {
        "c": c, "v": v, "e20": e20, "e50": e50, "e100": e100, "e200": e200,
        "macd_hist": macd_hist, "r14": r14, "atr": at14, "adx": ax14,
        "vsma20": vsma20, "hma20": hm20, "s20": s20, "bb_sd": bb_sd, "vw": vw,
    }


def btc_gate_15m(btc_bars: list[dict] | None) -> tuple[bool, bool]:
    if not btc_bars or len(btc_bars) < 55:
        return True, True
    closes = [float(b["c"]) for b in btc_bars]
    e50 = ema_series(closes, 50)[-1]
    c = closes[-1]
    return c >= e50, c <= e50


def evaluate_signal(
    slug: str,
    bars: list[dict],
    ind: dict,
    *,
    allow_long: bool,
    allow_short: bool,
    funding_hourly: float = 0.0,
) -> str | None:
    if len(bars) < MIN_CANDLES:
        return None
    i = len(bars) - 1
    b = bars[i]
    o, h, l, c, vol = float(b["o"]), float(b["h"]), float(b["l"]), float(b["c"]), float(b["v"])
    if c <= 0:
        return None

    if slug == "btc_fast_dualthrust":
        hh = max(float(bars[j]["h"]) for j in range(i - 12, i))
        ll = min(float(bars[j]["l"]) for j in range(i - 12, i))
        hc = max(float(bars[j]["c"]) for j in range(i - 12, i))
        lc = min(float(bars[j]["c"]) for j in range(i - 12, i))
        rng = max(hh - lc, hc - ll)
        if rng <= 0 or ind["adx"][i] < 20:
            return None
        if c > o + 0.6 * rng and c > ind["e50"][i]:
            return "LONG"
        if c < o - 0.6 * rng and c < ind["e50"][i]:
            return "SHORT"
        return None

    if slug == "nr7_breakout_15m":
        prev = bars[i - 1]
        r_prev = float(prev["h"]) - float(prev["l"])
        min_r = min(float(bars[j]["h"]) - float(bars[j]["l"]) for j in range(i - 7, i))
        if r_prev > min_r * 1.001 or vol < 1.2 * ind["vsma20"][i]:
            return None
        if allow_long and c > float(prev["h"]) and ind["e20"][i] > ind["e50"][i] and c > ind["vw"]:
            return "LONG"
        if allow_short and c < float(prev["l"]) and ind["e20"][i] < ind["e50"][i] and c < ind["vw"]:
            return "SHORT"
        return None

    if slug == "keltner_break_15m":
        if ind["adx"][i] < 22:
            return None
        ku = ind["e20"][i] + 1.8 * ind["atr"][i]
        kl = ind["e20"][i] - 1.8 * ind["atr"][i]
        ku_p = ind["e20"][i - 1] + 1.8 * ind["atr"][i - 1]
        kl_p = ind["e20"][i - 1] - 1.8 * ind["atr"][i - 1]
        if allow_long and c > ku and float(bars[i - 1]["c"]) <= ku_p and c > ind["e100"][i]:
            return "LONG"
        if allow_short and c < kl and float(bars[i - 1]["c"]) >= kl_p and c < ind["e100"][i]:
            return "SHORT"
        return None

    if slug == "ttm_squeeze_15m":
        if 2.0 * ind["bb_sd"][i - 1] >= 1.5 * ind["atr"][i - 1]:
            return None
        if vol < 1.2 * ind["vsma20"][i]:
            return None
        if allow_long and c > ind["s20"][i] + 2.0 * ind["bb_sd"][i] and ind["macd_hist"][i] > 0:
            return "LONG"
        if allow_short and c < ind["s20"][i] - 2.0 * ind["bb_sd"][i] and ind["macd_hist"][i] < 0:
            return "SHORT"
        return None

    if slug == "donchian20_adx_15m":
        if ind["adx"][i] < 22 or vol < 1.2 * ind["vsma20"][i]:
            return None
        hh = max(float(bars[j]["h"]) for j in range(i - 20, i))
        ll = min(float(bars[j]["l"]) for j in range(i - 20, i))
        if allow_long and c > hh and ind["e50"][i] > ind["e200"][i]:
            return "LONG"
        if allow_short and c < ll and ind["e50"][i] < ind["e200"][i]:
            return "SHORT"
        return None

    if slug == "hma_slope_pb_15m":
        hm = ind["hma20"]
        if allow_long and hm[i] > hm[i - 1] and hm[i - 1] <= hm[i - 2] and c > ind["e100"][i]:
            return "LONG"
        if allow_short and hm[i] < hm[i - 1] and hm[i - 1] >= hm[i - 2] and c < ind["e100"][i]:
            return "SHORT"
        return None

    if slug == "vwap_trend_pb_15m":
        if ind["adx"][i] < 18:
            return None
        if allow_long and ind["e20"][i] > ind["e50"][i] > ind["e200"][i] and l <= ind["vw"] and c > ind["vw"] and c > o:
            return "LONG"
        if allow_short and ind["e20"][i] < ind["e50"][i] < ind["e200"][i] and h >= ind["vw"] and c < ind["vw"] and c < o:
            return "SHORT"
        return None

    if slug == "atr_channel_15m":
        if ind["adx"][i] < 24:
            return None
        prev_c = float(bars[i - 1]["c"])
        if allow_long and c > prev_c + 1.5 * ind["atr"][i] and ind["e50"][i] > ind["e200"][i]:
            return "LONG"
        if allow_short and c < prev_c - 1.5 * ind["atr"][i] and ind["e50"][i] < ind["e200"][i]:
            return "SHORT"
        return None

    if slug == "rsi_midline_15m":
        if ind["adx"][i] < 20:
            return None
        r = ind["r14"]
        if allow_long and ind["e20"][i] > ind["e50"][i] > ind["e200"][i] and r[i - 1] <= 50 and r[i] > 53 and c > ind["vw"] and c > o:
            return "LONG"
        if allow_short and ind["e20"][i] < ind["e50"][i] < ind["e200"][i] and r[i - 1] >= 50 and r[i] < 47 and c < ind["vw"] and c < o:
            return "SHORT"
        return None

    if slug == "session_orb_15m":
        dt = datetime.fromtimestamp(int(b["t"]) / 1000.0, timezone.utc)
        if dt.hour not in (0, 1, 8, 9, 13, 14) or vol < 1.2 * ind["vsma20"][i]:
            return None
        prev_h = max(float(bars[j]["h"]) for j in range(i - 4, i))
        prev_l = min(float(bars[j]["l"]) for j in range(i - 4, i))
        if allow_long and c > prev_h and c > ind["vw"] and ind["e20"][i] > ind["e50"][i]:
            return "LONG"
        if allow_short and c < prev_l and c < ind["vw"] and ind["e20"][i] < ind["e50"][i]:
            return "SHORT"
        return None

    if slug == "bb_rsi_snap_15m":
        lo = ind["s20"][i] - 2.0 * ind["bb_sd"][i]
        hi = ind["s20"][i] + 2.0 * ind["bb_sd"][i]
        if allow_long and l < lo and c > lo and ind["r14"][i] < 35 and c > o:
            return "LONG"
        if allow_short and h > hi and c < hi and ind["r14"][i] > 65 and c < o:
            return "SHORT"
        return None

    if slug == "funding_crowd_fade":
        # Fade overcrowded perp funding (>= 0.00012/hr ~ 105% APR) when momentum stalls
        r = ind["r14"][i]
        if funding_hourly >= 0.00012 and r >= 65 and c < o and c < float(bars[i - 1]["c"]):
            return "SHORT"
        if funding_hourly <= -0.00012 and r <= 35 and c > o and c > float(bars[i - 1]["c"]):
            return "LONG"
        return None

    return None


# --- Position / State Management ---

def new_state() -> dict:
    return {
        "balance_usd": STARTING_EQUITY_USD,
        "positions": {},
        "cooldown_until": {},
        "last_processed_bar_ms": {},
    }


def load_state(path: Path) -> dict:
    if not path.exists():
        return new_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        for k, v in new_state().items():
            data.setdefault(k, v)
        return data
    except (OSError, ValueError):
        return new_state()


def _used_margin(state: dict) -> float:
    return sum(float(p["notional_usd"]) / float(p["leverage"]) for p in state["positions"].values())


def exit_trigger(position: dict, bar: dict, max_hold_seconds: int) -> tuple[str, float] | None:
    side = 1 if position["side"] == "LONG" else -1
    o, h, l, c = float(bar["o"]), float(bar["h"]), float(bar["l"]), float(bar["c"])
    stop = float(position["stop_price"])
    target = float(position["target_price"])
    if side == 1:
        if l <= stop:
            return "stop_loss", min(o, stop)
        if h >= target:
            return "take_profit", target
    else:
        if h >= stop:
            return "stop_loss", max(o, stop)
        if l <= target:
            return "take_profit", target
    if candle_close_seconds(bar) - int(position["opened_at"]) >= max_hold_seconds:
        return "time_stop", c
    return None


def open_position(state: dict, spec: StrategySpec, coin: str, side: str, bar: dict) -> dict | None:
    if coin in state["positions"] or len(state["positions"]) >= spec.max_positions:
        return None
    ref = float(bar["c"])
    if ref <= 0:
        return None
    # Cap leverage safely inside liquidation
    sl_cap = max(1, int(0.70 / max(spec.sl_pct, 0.001)))
    lev = float(min(int(spec.leverage), sl_cap))
    req_margin = spec.notional_usd / lev
    if state["balance_usd"] - _used_margin(state) < req_margin:
        return None
    entry_px = ref * (1.0 + SLIPPAGE_PER_SIDE) if side == "LONG" else ref * (1.0 - SLIPPAGE_PER_SIDE)
    stop_px = entry_px * (1.0 - spec.sl_pct) if side == "LONG" else entry_px * (1.0 + spec.sl_pct)
    target_px = entry_px * (1.0 + spec.tp_pct) if side == "LONG" else entry_px * (1.0 - spec.tp_pct)
    opened_at = candle_close_seconds(bar)
    pos = {
        "trade_id": f"{spec.slug}-{coin}-{opened_at}",
        "coin": coin,
        "side": side,
        "opened_at": opened_at,
        "opened_utc": utc(opened_at),
        "entry_bar_utc": utc(int(bar["t"]) // 1000),
        "entry_price": round(entry_px, 6),
        "ref_entry_price": round(ref, 6),
        "quantity": round(spec.notional_usd / entry_px, 8),
        "notional_usd": spec.notional_usd,
        "leverage": lev,
        "stop_price": round(stop_px, 6),
        "target_price": round(target_px, 6),
    }
    state["positions"][coin] = pos
    return pos


def close_position(state: dict, spec: StrategySpec, coin: str, bar: dict, reason: str, ref_exit: float) -> dict:
    pos = state["positions"].pop(coin)
    side = 1 if pos["side"] == "LONG" else -1
    exit_px = ref_exit * (1.0 - SLIPPAGE_PER_SIDE) if side == 1 else ref_exit * (1.0 + SLIPPAGE_PER_SIDE)
    entry_px = float(pos["entry_price"])
    notional = float(pos["notional_usd"])
    gross_pnl = notional * side * ((ref_exit - float(pos["ref_entry_price"])) / float(pos["ref_entry_price"]))
    fee_cost = notional * TAKER_FEE_PER_SIDE * 2.0
    slippage_cost = notional * SLIPPAGE_PER_SIDE * 2.0
    total_cost = fee_cost + slippage_cost
    net_pnl = gross_pnl - total_cost
    state["balance_usd"] = round(float(state["balance_usd"]) + net_pnl, 4)
    closed_at = candle_close_seconds(bar)
    state["cooldown_until"][coin] = closed_at + spec.cooldown_seconds
    return {
        "trade_id": pos["trade_id"],
        "coin": coin,
        "side": pos["side"],
        "opened_utc": pos["opened_utc"],
        "closed_utc": utc(closed_at),
        "entry_bar_utc": pos["entry_bar_utc"],
        "exit_bar_utc": utc(int(bar["t"]) // 1000),
        "entry_price": round(entry_px, 6),
        "exit_price": round(exit_px, 6),
        "quantity": pos["quantity"],
        "notional_usd": notional,
        "leverage": pos["leverage"],
        "gross_pnl_usd": round(gross_pnl, 4),
        "fee_cost_usd": round(fee_cost, 4),
        "slippage_cost_usd": round(slippage_cost, 4),
        "total_cost_usd": round(total_cost, 4),
        "net_pnl_usd": round(net_pnl, 4),
        "exit_reason": reason,
    }


# --- Hyperliquid Network ---

def _post_info(payload: dict) -> object:
    ctx = ssl.create_default_context()
    req = urllib.request.Request(
        INFO_URL,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS, context=ctx) as resp:
        return json.load(resp)


def fetch_closed_candles(coin: str, interval: str, now_seconds: float) -> list[dict]:
    step_ms = 300_000 if interval == "5m" else 900_000
    end_ms = int(now_seconds * 1000)
    start_ms = end_ms - CANDLE_COUNT * step_ms
    raw = _post_info({
        "type": "candleSnapshot",
        "req": {"coin": coin, "interval": interval, "startTime": start_ms, "endTime": end_ms},
    })
    if not isinstance(raw, list):
        return []
    closed = [b for b in raw if int(b.get("T", 0)) < end_ms]
    closed.sort(key=lambda b: int(b["t"]))
    return closed


def fetch_funding_map() -> dict[str, float]:
    try:
        raw = _post_info({"type": "metaAndAssetCtxs"})
        if not isinstance(raw, list) or len(raw) < 2:
            return {}
        universe = raw[0].get("universe", [])
        ctxs = raw[1]
        out: dict[str, float] = {}
        for meta, ctx in zip(universe, ctxs):
            name = str(meta.get("name", ""))
            if name:
                out[name] = float(ctx.get("funding", 0.0) or 0.0)
        return out
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def send_telegram_alert(token_file: Path | None, dest_file: Path | None, text: str) -> None:
    if not token_file or not dest_file or not token_file.exists() or not dest_file.exists():
        return
    try:
        token = token_file.read_text(encoding="utf-8").strip()
        chat_id = json.loads(dest_file.read_text(encoding="utf-8")).get("chat_id")
        if not token or chat_id is None:
            return
        ctx = ssl.create_default_context()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=json.dumps({"chat_id": chat_id, "text": text}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=8, context=ctx):
            pass
    except (OSError, ValueError):
        pass


def process_strategy(
    spec: StrategySpec,
    base_dir: Path,
    bars_by_coin: dict[str, list[dict]],
    ind_by_coin: dict[str, dict],
    btc_allow_long: bool,
    btc_allow_short: bool,
    funding_map: dict[str, float],
    now_s: float,
    token_file: Path | None,
    dest_file: Path | None,
) -> dict:
    sdir = base_dir / spec.slug
    state_path = sdir / "state.json"
    csv_path = sdir / "trades.csv"
    health_path = sdir / "health.json"
    state = load_state(state_path)

    opened_events: list[dict] = []
    closed_events: list[dict] = []

    # 1) Exits first
    for coin in list(state["positions"].keys()):
        bars = bars_by_coin.get(coin)
        if not bars:
            continue
        last_ms = int(state["last_processed_bar_ms"].get(coin, 0))
        for bar in bars:
            b_ms = int(bar["t"])
            if b_ms <= last_ms:
                continue
            if coin in state["positions"]:
                trig = exit_trigger(state["positions"][coin], bar, spec.max_hold_seconds)
                if trig is not None:
                    reason, ref_px = trig
                    trade = close_position(state, spec, coin, bar, reason, ref_px)
                    append_trade_csv(csv_path, trade)
                    closed_events.append(trade)
            state["last_processed_bar_ms"][coin] = b_ms

    # 2) Entries on newest closed bar
    for coin in spec.coins:
        bars = bars_by_coin.get(coin)
        ind = ind_by_coin.get(coin)
        if not bars or not ind:
            continue
        latest = bars[-1]
        b_ms = int(latest["t"])
        state["last_processed_bar_ms"][coin] = max(int(state["last_processed_bar_ms"].get(coin, 0)), b_ms)
        if coin in state["positions"] or len(state["positions"]) >= spec.max_positions:
            continue
        close_s = candle_close_seconds(latest)
        if now_s - close_s > MAX_SIGNAL_AGE_SECONDS:
            continue
        if int(state["cooldown_until"].get(coin, 0)) > close_s:
            continue
        sig = evaluate_signal(
            spec.slug, bars, ind,
            allow_long=btc_allow_long,
            allow_short=btc_allow_short,
            funding_hourly=funding_map.get(coin, 0.0),
        )
        if sig in ("LONG", "SHORT"):
            pos = open_position(state, spec, coin, sig, latest)
            if pos is not None:
                opened_events.append(pos)

    atomic_write_json(state_path, state)
    health = {
        "status": "ok",
        "num": spec.num,
        "slug": spec.slug,
        "label": spec.label,
        "interval": spec.interval,
        "updated_utc": utc(now_s),
        "balance_usd": state["balance_usd"],
        "open_positions": len(state["positions"]),
        "universe_count": len(spec.coins),
        "btc_gate": {"allow_long": btc_allow_long, "allow_short": btc_allow_short},
    }
    atomic_write_json(health_path, health)

    for ev in opened_events:
        send_telegram_alert(
            token_file, dest_file,
            f"🟢 [{spec.label}] OPEN {ev['coin']} {ev['side']} ${ev['notional_usd']:,.0f}@{int(ev['leverage'])}x\n"
            f"Entry {ev['entry_price']} | TP {ev['target_price']} | SL {ev['stop_price']}",
        )
    for tr in closed_events:
        icon = "✅" if float(tr["net_pnl_usd"]) > 0 else "🔴"
        send_telegram_alert(
            token_file, dest_file,
            f"{icon} [{spec.label}] CLOSE {tr['coin']} {tr['side']} ({tr['exit_reason']})\n"
            f"{tr['entry_price']}→{tr['exit_price']} | Net {float(tr['net_pnl_usd']):+.2f}$ | Bal ${state['balance_usd']:,.2f}",
        )
    return health


def run_cycle(base_dir: Path, token_file: Path | None, dest_file: Path | None) -> None:
    now_s = time.time()
    bars_5m: dict[str, list[dict]] = {}
    ind_5m: dict[str, dict] = {}
    bars_15m: dict[str, list[dict]] = {}
    ind_15m: dict[str, dict] = {}

    # Fetch BTC 5m once
    try:
        b5 = fetch_closed_candles("BTC", "5m", now_s)
        if len(b5) >= MIN_CANDLES:
            bars_5m["BTC"] = b5
            ind_5m["BTC"] = compute_indicators(b5)
    except (OSError, ValueError, urllib.error.URLError):
        pass
    time.sleep(REQUEST_PACING_SECONDS)

    # Fetch 15m for CORE_10_COINS once
    for coin in CORE_10_COINS:
        try:
            b15 = fetch_closed_candles(coin, "15m", now_s)
            if len(b15) >= MIN_CANDLES:
                bars_15m[coin] = b15
                ind_15m[coin] = compute_indicators(b15)
        except (OSError, ValueError, urllib.error.URLError):
            pass
        time.sleep(REQUEST_PACING_SECONDS)

    funding_map = fetch_funding_map()
    allow_long, allow_short = btc_gate_15m(bars_15m.get("BTC"))

    summary = []
    for spec in SPECS:
        if spec.interval == "5m":
            h = process_strategy(spec, base_dir, bars_5m, ind_5m, True, True, funding_map, now_s, token_file, dest_file)
        else:
            h = process_strategy(spec, base_dir, bars_15m, ind_15m, allow_long, allow_short, funding_map, now_s, token_file, dest_file)
        summary.append(h)

    atomic_write_json(base_dir / "suite_health.json", {
        "status": "ok",
        "updated_utc": utc(now_s),
        "strategy_count": len(SPECS),
        "btc_gate_15m": {"allow_long": allow_long, "allow_short": allow_short},
        "strategies": summary,
    })


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("logs/local_multi12"))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--telegram-token-file", type=Path, default=None)
    parser.add_argument("--telegram-destination", type=Path, default=None)
    args = parser.parse_args()

    args.data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = args.data_dir / ".runner.lock"
    lock_file = lock_path.open("w", encoding="utf-8")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("local_multi12_paper is already running (lock held).")
        return 1
    lock_file.write(f"{utc(time.time())}\n")
    lock_file.flush()

    print(f"[{utc(time.time())}] Starting Local Multi-12 Paper runner ({len(SPECS)} strategies) -> {args.data_dir}")
    while True:
        try:
            run_cycle(args.data_dir, args.telegram_token_file, args.telegram_destination)
            print(f"[{utc(time.time())}] Cycle complete ({len(SPECS)} strategies updated)")
        except Exception as exc:
            print(f"[{utc(time.time())}] Cycle error: {type(exc).__name__}: {exc}")
        if args.once:
            break
        # Align wake-up to ~8 seconds after the next 5m boundary
        now = time.time()
        next_5m = (int(now) // 300 + 1) * 300 + 8
        time.sleep(max(10.0, next_5m - now))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

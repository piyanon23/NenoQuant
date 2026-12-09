"""100 distinct crypto perpetual strategies across 10 Alpha Families (A-J) for Local Arena 100."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone

CORE_10_COINS: tuple[str, ...] = ("BTC", "ETH", "SOL", "HYPE", "DOGE", "XRP", "SUI", "AVAX", "LINK", "LTC")
ALT_9_COINS: tuple[str, ...] = ("ETH", "SOL", "HYPE", "DOGE", "XRP", "SUI", "AVAX", "LINK", "LTC")

FAMILY_NAMES: dict[str, str] = {
    "A": "A_Pairs_RS",
    "B": "B_Derivatives",
    "C": "C_Liquidity_Sweep",
    "D": "D_Vol_Regime",
    "E": "E_MTF_Confluence",
    "F": "F_Stat_MeanRev",
    "G": "G_BTC_Lead_Lag",
    "H": "H_Dynamic_Exit",
    "I": "I_BTC_HighLev",
    "J": "J_Regime_Control",
    "K": "K_Meta_Ensemble",
    "L": "L_30USD_Challenge",
}

MAJOR_3_COINS: tuple[str, ...] = ("BTC", "ETH", "SOL")


@dataclass(frozen=True)
class ArenaSpec:
    sid: str          # e.g. "A01" .. "J10"
    family: str       # "A" .. "J"
    name: str         # Short readable name
    interval: str     # "5m" | "15m" | "1h"
    coins: tuple[str, ...]
    notional_usd: float
    leverage: float
    tp_pct: float
    sl_pct: float
    max_hold_seconds: int
    max_positions: int
    cooldown_seconds: int
    exit_mode: str    # "fixed" | "breakeven" | "atr_trail" | "partial_50"
    rule: str         # Dispatch key for evaluate_signal
    params: tuple[tuple[str, float], ...] = ()
    starting_equity_usd: float = 1_000.0
    margin_pct: float = 0.0  # >0 enables compounding: notional = balance * margin_pct * leverage

    def p(self, key: str, default: float = 0.0) -> float:
        for k, v in self.params:
            if k == key:
                return v
        return default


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
    return wma_series([2.0 * a - b for a, b in zip(w1, w2)], sq)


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


def supertrend_dir(bars: list[dict], period: int = 10, mult: float = 3.0) -> list[int]:
    n = len(bars)
    at = atr_series(bars, period)
    out = [0] * n
    ub = [0.0] * n
    lb = [0.0] * n
    for i in range(period, n):
        hl2 = (float(bars[i]["h"]) + float(bars[i]["l"])) / 2.0
        bub = hl2 + mult * at[i]
        blb = hl2 - mult * at[i]
        if i == period:
            ub[i], lb[i], out[i] = bub, blb, 1
            continue
        pc = float(bars[i - 1]["c"])
        c = float(bars[i]["c"])
        ub[i] = bub if (bub < ub[i - 1] or pc > ub[i - 1]) else ub[i - 1]
        lb[i] = blb if (blb > lb[i - 1] or pc < lb[i - 1]) else lb[i - 1]
        if out[i - 1] == -1 and c > ub[i - 1]:
            out[i] = 1
        elif out[i - 1] == 1 and c < lb[i - 1]:
            out[i] = -1
        else:
            out[i] = out[i - 1]
    return out


def rolling_vwap_stats(bars: list[dict], window: int = 48) -> tuple[float, float]:
    chunk = bars[-window:]
    pv, vv = 0.0, 0.0
    tps = []
    for b in chunk:
        tp = (float(b["h"]) + float(b["l"]) + float(b["c"])) / 3.0
        v = max(float(b["v"]), 1e-9)
        pv += tp * v
        vv += v
        tps.append((tp, v))
    m = pv / vv if vv > 0 else float(bars[-1]["c"])
    var = sum(v * (tp - m) ** 2 for tp, v in tps) / vv if vv > 0 else 0.0
    return m, math.sqrt(max(var, 0.0))


def compute_indicators(bars: list[dict]) -> dict:
    c = [float(b["c"]) for b in bars]
    v = [float(b["v"]) for b in bars]
    e9 = ema_series(c, 9)
    e12 = ema_series(c, 12)
    e20 = ema_series(c, 20)
    e26 = ema_series(c, 26)
    e50 = ema_series(c, 50)
    e100 = ema_series(c, 100)
    e200 = ema_series(c, 200)
    macd = [a - b for a, b in zip(e12, e26)]
    macd_sig = ema_series(macd, 9)
    macd_hist = [a - b for a, b in zip(macd, macd_sig)]
    r2 = rsi_series(c, 2)
    r7 = rsi_series(c, 7)
    r14 = rsi_series(c, 14)
    at5 = atr_series(bars, 5)
    at14 = atr_series(bars, 14)
    at20 = atr_series(bars, 20)
    ax14 = adx_series(bars, 14)
    vsma20 = sma_series(v, 20)
    hm20 = hma_series(c, 20)
    st = supertrend_dir(bars, 10, 3.0)
    s20 = sma_series(c, 20)
    bb_sd = [0.0] * len(c)
    for i in range(max(19, len(c) - 4), len(c)):
        m = s20[i]
        bb_sd[i] = math.sqrt(sum((c[j] - m) ** 2 for j in range(i - 19, i + 1)) / 20.0)
    vw, vwsd = rolling_vwap_stats(bars, 48)
    return {
        "c": c, "v": v, "e9": e9, "e20": e20, "e50": e50, "e100": e100, "e200": e200,
        "macd_hist": macd_hist, "r2": r2, "r7": r7, "r14": r14,
        "atr5": at5, "atr14": at14, "atr20": at20, "adx": ax14,
        "vsma20": vsma20, "hma20": hm20, "st": st, "s20": s20, "bb_sd": bb_sd,
        "vw": vw, "vwsd": vwsd,
    }


def _build_specs() -> tuple[ArenaSpec, ...]:
    specs: list[ArenaSpec] = []

    # Family A: Pairs & Relative Strength vs BTC (10)
    a_cfg = [
        ("A01", "RS Leader 15m 12b", "15m", 0.024, 0.014, 5, "fixed", (("lb", 12), ("thr", 0.012))),
        ("A02", "RS Leader 15m 24b", "15m", 0.028, 0.015, 6, "breakeven", (("lb", 24), ("thr", 0.018))),
        ("A03", "RS Leader 15m Tight", "15m", 0.018, 0.011, 4, "fixed", (("lb", 8), ("thr", 0.010))),
        ("A04", "RS Leader 1h Swing", "1h", 0.040, 0.020, 12, "atr_trail", (("lb", 12), ("thr", 0.025))),
        ("A05", "RS Laggard Reversion", "15m", 0.020, 0.012, 4, "fixed", (("lb", 16), ("thr", 0.025), ("rev", 1))),
        ("A06", "RS Pair Spread 15m", "15m", 0.022, 0.013, 5, "partial_50", (("lb", 12), ("thr", 0.015))),
        ("A07", "RS Top-1 Rotation", "15m", 0.026, 0.014, 6, "breakeven", (("lb", 20), ("thr", 0.014), ("top_only", 1))),
        ("A08", "RS 5m Fast Momentum", "5m", 0.016, 0.010, 3, "fixed", (("lb", 18), ("thr", 0.012))),
        ("A09", "RS + VWAP Confirm", "15m", 0.024, 0.014, 5, "partial_50", (("lb", 12), ("thr", 0.010), ("vwap", 1))),
        ("A10", "RS + ADX Trend", "15m", 0.030, 0.015, 6, "atr_trail", (("lb", 16), ("thr", 0.014), ("adx", 22))),
    ]
    for sid, name, tf, tp, sl, hrs, em, prm in a_cfg:
        specs.append(ArenaSpec(sid, "A", name, tf, ALT_9_COINS, 1000.0, 10.0, tp, sl, hrs * 3600, 2, 1800, em, "rel_strength", prm))

    # Family B: Derivatives Microstructure — Funding, OI, Basis (10)
    b_cfg = [
        ("B01", "Funding Extreme Fade", "15m", 0.022, 0.013, 6, "fixed", "funding_fade", (("fthr", 0.00010), ("rhi", 62))),
        ("B02", "Funding Hyper Fade", "15m", 0.028, 0.015, 8, "breakeven", "funding_fade", (("fthr", 0.00018), ("rhi", 68))),
        ("B03", "Funding Carry Trend", "15m", 0.024, 0.014, 6, "partial_50", "funding_carry", (("fthr", 0.00004),)),
        ("B04", "Funding Carry 1h", "1h", 0.038, 0.018, 12, "atr_trail", "funding_carry", (("fthr", 0.00005),)),
        ("B05", "Basis Premium Fade", "15m", 0.018, 0.011, 4, "fixed", "basis_rev", (("bthr", 0.0008),)),
        ("B06", "Basis Extreme Fade", "15m", 0.024, 0.013, 5, "breakeven", "basis_rev", (("bthr", 0.0014),)),
        ("B07", "OI Surge Breakout", "15m", 0.026, 0.014, 6, "partial_50", "oi_surge", (("oithr", 0.004),)),
        ("B08", "OI Surge 5m Fast", "5m", 0.016, 0.010, 3, "fixed", "oi_surge", (("oithr", 0.003),)),
        ("B09", "OI Exhaustion Fade", "15m", 0.022, 0.013, 5, "breakeven", "oi_fade", (("oithr", 0.005),)),
        ("B10", "Funding+Basis Combo", "15m", 0.025, 0.014, 6, "atr_trail", "funding_basis", (("fthr", 0.00008), ("bthr", 0.0006))),
    ]
    for sid, name, tf, tp, sl, hrs, em, rule, prm in b_cfg:
        specs.append(ArenaSpec(sid, "B", name, tf, CORE_10_COINS, 1000.0, 10.0, tp, sl, hrs * 3600, 2, 2400, em, rule, prm))

    # Family C: Liquidity Sweep & Stop-Hunt Reversal (10)
    c_cfg = [
        ("C01", "PDH/PDL Sweep 15m", "15m", 0.024, 0.013, 5, "breakeven", (("lb", 96), ("vmult", 1.2))),
        ("C02", "Swing16 Sweep 15m", "15m", 0.020, 0.012, 4, "fixed", (("lb", 16), ("vmult", 1.25))),
        ("C03", "Swing24 Sweep 15m", "15m", 0.024, 0.013, 5, "partial_50", (("lb", 24), ("vmult", 1.25))),
        ("C04", "Swing36 Sweep 15m", "15m", 0.028, 0.014, 6, "atr_trail", (("lb", 36), ("vmult", 1.2))),
        ("C05", "Sweep+VWAP Reclaim", "15m", 0.022, 0.012, 5, "breakeven", (("lb", 20), ("vmult", 1.2), ("vwap", 1))),
        ("C06", "Sweep+Trend Align", "15m", 0.025, 0.013, 5, "partial_50", (("lb", 16), ("vmult", 1.15), ("trend", 1))),
        ("C07", "Sweep 5m Quick", "5m", 0.015, 0.010, 2, "fixed", (("lb", 24), ("vmult", 1.4))),
        ("C08", "Sweep 1h Macro", "1h", 0.036, 0.018, 12, "atr_trail", (("lb", 24), ("vmult", 1.2))),
        ("C09", "Pinbar Wick Sweep", "15m", 0.022, 0.012, 4, "breakeven", (("lb", 16), ("vmult", 1.2), ("wick", 0.55))),
        ("C10", "Sweep+RSI Extreme", "15m", 0.024, 0.013, 5, "fixed", (("lb", 20), ("vmult", 1.15), ("rsi", 1))),
    ]
    for sid, name, tf, tp, sl, hrs, em, prm in c_cfg:
        specs.append(ArenaSpec(sid, "C", name, tf, CORE_10_COINS, 1000.0, 10.0, tp, sl, hrs * 3600, 2, 1800, em, "liq_sweep", prm))

    # Family D: Volatility Regime & Expansion (10)
    d_cfg = [
        ("D01", "NR7 Breakout 15m", "15m", 0.024, 0.014, 5, "fixed", "nr_break", (("nr", 7),)),
        ("D02", "NR7 Trail 15m", "15m", 0.032, 0.014, 6, "atr_trail", "nr_break", (("nr", 7),)),
        ("D03", "NR4 Breakout 15m", "15m", 0.022, 0.013, 4, "breakeven", "nr_break", (("nr", 4),)),
        ("D04", "TTM Squeeze 15m", "15m", 0.026, 0.015, 6, "fixed", "ttm_squeeze", (("kc", 1.5),)),
        ("D05", "TTM Squeeze Partial", "15m", 0.030, 0.015, 6, "partial_50", "ttm_squeeze", (("kc", 1.5),)),
        ("D06", "Keltner Break 15m", "15m", 0.024, 0.014, 6, "fixed", "keltner_break", (("mult", 1.8), ("adx", 22))),
        ("D07", "Keltner Break 1h", "1h", 0.040, 0.020, 12, "atr_trail", "keltner_break", (("mult", 1.6), ("adx", 20))),
        ("D08", "ATR5/ATR20 Surge", "15m", 0.026, 0.014, 5, "breakeven", "atr_ratio", (("ratio", 1.35),)),
        ("D09", "Donchian20 ADX 15m", "15m", 0.024, 0.015, 6, "fixed", "donchian_adx", (("lb", 20), ("adx", 22))),
        ("D10", "ATR Impulse 1.5x", "15m", 0.028, 0.015, 6, "partial_50", "atr_impulse", (("mult", 1.5), ("adx", 22))),
    ]
    for sid, name, tf, tp, sl, hrs, em, rule, prm in d_cfg:
        specs.append(ArenaSpec(sid, "D", name, tf, CORE_10_COINS, 1000.0, 10.0, tp, sl, hrs * 3600, 2, 1800, em, rule, prm))

    # Family E: Multi-Timeframe (1h Bias + 15m/5m Entry) Confluence (10)
    e_cfg = [
        ("E01", "1hEMA+15m VWAP PB", "15m", 0.024, 0.013, 5, "breakeven", "mtf_vwap_pb", (("adx", 18),)),
        ("E02", "1hEMA+15m HMA Flip", "15m", 0.022, 0.012, 5, "partial_50", "mtf_hma", ()),
        ("E03", "1hEMA+15m RSI50", "15m", 0.024, 0.013, 5, "fixed", "mtf_rsi50", (("adx", 18),)),
        ("E04", "1hST+15m Pullback", "15m", 0.026, 0.014, 6, "atr_trail", "mtf_st_pb", ()),
        ("E05", "1hST+5m Fast PB", "5m", 0.018, 0.011, 3, "breakeven", "mtf_st_pb", ()),
        ("E06", "1hEMA+5m EMA20 PB", "5m", 0.020, 0.012, 3, "partial_50", "mtf_ema20_pb", ()),
        ("E07", "1hEMA+15m Donchian", "15m", 0.028, 0.015, 6, "atr_trail", "mtf_donch", (("lb", 16),)),
        ("E08", "1hEMA+15m NR7", "15m", 0.026, 0.014, 5, "breakeven", "mtf_nr7", ()),
        ("E09", "1hST+15m Keltner", "15m", 0.028, 0.014, 6, "partial_50", "mtf_keltner", (("mult", 1.6),)),
        ("E10", "1hEMA+15m MACD", "15m", 0.024, 0.013, 5, "fixed", "mtf_macd", (("adx", 20),)),
    ]
    for sid, name, tf, tp, sl, hrs, em, rule, prm in e_cfg:
        specs.append(ArenaSpec(sid, "E", name, tf, CORE_10_COINS, 1000.0, 10.0, tp, sl, hrs * 3600, 2, 1800, em, rule, prm))

    # Family F: Statistical Mean-Reversion (Hard SL + Short Time-Stop) (10)
    f_cfg = [
        ("F01", "ZScore VWAP 2.0", "15m", 0.016, 0.011, 3, "fixed", "zscore_vwap", (("z", 2.0), ("adxmax", 22))),
        ("F02", "ZScore VWAP 2.4", "15m", 0.020, 0.012, 3, "breakeven", "zscore_vwap", (("z", 2.4), ("adxmax", 24))),
        ("F03", "ZScore SMA20 2.1", "15m", 0.016, 0.011, 3, "fixed", "zscore_sma", (("z", 2.1), ("adxmax", 20))),
        ("F04", "BB+RSI Snap 15m", "15m", 0.018, 0.012, 3, "fixed", "bb_rsi_snap", (("rlo", 35), ("rhi", 65))),
        ("F05", "BB+RSI Tight 15m", "15m", 0.015, 0.010, 2, "fixed", "bb_rsi_snap", (("rlo", 30), ("rhi", 70))),
        ("F06", "Connors RSI2 Trend", "15m", 0.018, 0.012, 3, "breakeven", "rsi2_trend", (("rlo", 8), ("rhi", 92))),
        ("F07", "Connors RSI2 1h", "1h", 0.028, 0.016, 8, "breakeven", "rsi2_trend", (("rlo", 10), ("rhi", 90))),
        ("F08", "ZScore 5m Range", "5m", 0.013, 0.010, 2, "fixed", "zscore_vwap", (("z", 2.3), ("adxmax", 20))),
        ("F09", "Overextended Fade", "15m", 0.018, 0.012, 3, "fixed", "ema_ext_fade", (("ext", 0.032),)),
        ("F10", "VWAP Band+RSI", "15m", 0.018, 0.011, 3, "partial_50", "zscore_vwap", (("z", 1.9), ("adxmax", 25), ("rsi", 1))),
    ]
    for sid, name, tf, tp, sl, hrs, em, rule, prm in f_cfg:
        specs.append(ArenaSpec(sid, "F", name, tf, CORE_10_COINS, 1000.0, 10.0, tp, sl, hrs * 3600, 2, 1800, em, rule, prm))

    # Family G: BTC Lead -> Altcoin Lag (SL >= 0.9%, ATR floor) (10)
    g_cfg = [
        ("G01", "BTC Lead 5m 0.45%", "5m", 0.016, 0.010, 2, "fixed", (("btcm", 0.0045), ("lag", 0.0020))),
        ("G02", "BTC Lead 5m 0.65%", "5m", 0.020, 0.011, 2, "breakeven", (("btcm", 0.0065), ("lag", 0.0030))),
        ("G03", "BTC Lead 15m 0.7%", "15m", 0.022, 0.012, 4, "fixed", (("btcm", 0.0070), ("lag", 0.0035))),
        ("G04", "BTC Lead 15m 1.0%", "15m", 0.028, 0.014, 5, "partial_50", (("btcm", 0.0100), ("lag", 0.0045))),
        ("G05", "BTC Lead 15m Trail", "15m", 0.032, 0.014, 5, "atr_trail", (("btcm", 0.0080), ("lag", 0.0035))),
        ("G06", "BTC 3Bar Surge 5m", "5m", 0.018, 0.010, 2, "breakeven", (("btcm", 0.0070), ("lag", 0.0030), ("bars", 3))),
        ("G07", "BTC 3Bar Surge 15m", "15m", 0.026, 0.013, 5, "partial_50", (("btcm", 0.0120), ("lag", 0.0050), ("bars", 3))),
        ("G08", "BTC Lead+Vol 15m", "15m", 0.024, 0.013, 4, "fixed", (("btcm", 0.0075), ("lag", 0.0030), ("vol", 1))),
        ("G09", "BTC Lead+VWAP 15m", "15m", 0.024, 0.013, 4, "breakeven", (("btcm", 0.0070), ("lag", 0.0030), ("vwap", 1))),
        ("G10", "BTC Lead 1h Macro", "1h", 0.036, 0.018, 10, "atr_trail", (("btcm", 0.0150), ("lag", 0.0070))),
    ]
    for sid, name, tf, tp, sl, hrs, em, prm in g_cfg:
        specs.append(ArenaSpec(sid, "G", name, tf, ALT_9_COINS, 1000.0, 10.0, tp, sl, hrs * 3600, 2, 1800, em, "btc_lead_lag", prm))

    # Family H: Dynamic Exit & Trailing Specialists (10)
    h_cfg = [
        ("H01", "EMA20 PB Breakeven", "5m", 0.026, 0.012, 4, "breakeven", "ema20_pb", ()),
        ("H02", "EMA20 PB Partial50", "5m", 0.028, 0.012, 4, "partial_50", "ema20_pb", ()),
        ("H03", "EMA20 PB ATR-Trail", "5m", 0.035, 0.013, 5, "atr_trail", "ema20_pb", ()),
        ("H04", "Donchian Partial50", "15m", 0.032, 0.014, 6, "partial_50", "donchian_adx", (("lb", 20), ("adx", 20))),
        ("H05", "Donchian ATR-Trail", "15m", 0.040, 0.015, 8, "atr_trail", "donchian_adx", (("lb", 20), ("adx", 20))),
        ("H06", "Keltner Breakeven", "15m", 0.028, 0.013, 6, "breakeven", "keltner_break", (("mult", 1.7), ("adx", 20))),
        ("H07", "Keltner Partial50", "15m", 0.032, 0.014, 6, "partial_50", "keltner_break", (("mult", 1.7), ("adx", 20))),
        ("H08", "HMA Slope Trail", "15m", 0.030, 0.012, 6, "atr_trail", "mtf_hma", ()),
        ("H09", "VWAP PB Partial50", "15m", 0.028, 0.013, 5, "partial_50", "mtf_vwap_pb", (("adx", 18),)),
        ("H10", "Session ORB BE", "15m", 0.026, 0.013, 4, "breakeven", "session_orb", ()),
    ]
    for sid, name, tf, tp, sl, hrs, em, rule, prm in h_cfg:
        specs.append(ArenaSpec(sid, "H", name, tf, CORE_10_COINS, 1000.0, 12.0, tp, sl, hrs * 3600, 2, 1800, em, rule, prm))

    # Family I: BTC-Only High-Leverage Fast Profit (15x-40x, SL >= 0.9%) (10)
    i_cfg = [
        ("I01", "BTC DualThrust 20x", "5m", 2000.0, 20.0, 0.014, 0.009, 2, "fixed", "btc_dualthrust", (("k", 0.60),)),
        ("I02", "BTC DualThrust 35x", "5m", 2500.0, 35.0, 0.016, 0.009, 2, "breakeven", "btc_dualthrust", (("k", 0.65),)),
        ("I03", "BTC DualThr 15m 25x", "15m", 2000.0, 25.0, 0.018, 0.010, 3, "partial_50", "btc_dualthrust", (("k", 0.55),)),
        ("I04", "BTC Session ORB 25x", "15m", 2000.0, 25.0, 0.016, 0.010, 3, "breakeven", "session_orb", ()),
        ("I05", "BTC VWAP Scalp 20x", "5m", 2000.0, 20.0, 0.014, 0.009, 2, "fixed", "mtf_vwap_pb", (("adx", 18),)),
        ("I06", "BTC Keltner 30x", "5m", 2000.0, 30.0, 0.016, 0.009, 2, "partial_50", "keltner_break", (("mult", 1.8), ("adx", 22))),
        ("I07", "BTC NR7 Fast 25x", "15m", 2000.0, 25.0, 0.018, 0.010, 3, "breakeven", "nr_break", (("nr", 7),)),
        ("I08", "BTC Sweep 20x", "15m", 2000.0, 20.0, 0.016, 0.010, 3, "fixed", "liq_sweep", (("lb", 16), ("vmult", 1.25))),
        ("I09", "BTC FundingFade 20x", "15m", 2000.0, 20.0, 0.018, 0.010, 4, "breakeven", "funding_fade", (("fthr", 0.00009), ("rhi", 62))),
        ("I10", "BTC ATR Trail 35x", "15m", 2500.0, 35.0, 0.024, 0.010, 4, "atr_trail", "atr_impulse", (("mult", 1.4), ("adx", 22))),
    ]
    for sid, name, tf, notl, lev, tp, sl, hrs, em, rule, prm in i_cfg:
        specs.append(ArenaSpec(sid, "I", name, tf, ("BTC",), notl, lev, tp, sl, hrs * 3600, 1, 900, em, rule, prm))

    # Family J: Regime-Switching Meta + Inverse Control (10)
    j_cfg = [
        ("J01", "Regime Switch 15m", "15m", 0.022, 0.013, 5, "breakeven", "regime_switch", (("adx_t", 25), ("adx_r", 18))),
        ("J02", "Regime Switch Partial", "15m", 0.026, 0.013, 5, "partial_50", "regime_switch", (("adx_t", 24), ("adx_r", 19))),
        ("J03", "Regime Switch 1h", "1h", 0.036, 0.018, 10, "atr_trail", "regime_switch", (("adx_t", 24), ("adx_r", 18))),
        ("J04", "Session ORB 15m", "15m", 0.022, 0.013, 4, "fixed", "session_orb", ()),
        ("J05", "Supertrend Flip 15m", "15m", 0.026, 0.014, 6, "breakeven", "supertrend_flip", ()),
        ("J06", "Ichimoku TK 15m", "15m", 0.024, 0.014, 6, "partial_50", "ichimoku_tk", ()),
        ("J07", "CTRL Inverse NR7", "15m", 0.024, 0.014, 5, "fixed", "inv_nr7", ()),
        ("J08", "CTRL Inverse Keltner", "15m", 0.024, 0.014, 6, "fixed", "inv_keltner", ()),
        ("J09", "CTRL Inverse EMA20PB", "5m", 0.022, 0.013, 4, "fixed", "inv_ema20_pb", ()),
        ("J10", "CTRL Inverse Sweep", "15m", 0.020, 0.012, 4, "fixed", "inv_sweep", ()),
    ]
    for sid, name, tf, tp, sl, hrs, em, rule, prm in j_cfg:
        specs.append(ArenaSpec(sid, "J", name, tf, CORE_10_COINS, 1000.0, 10.0, tp, sl, hrs * 3600, 2, 1800, em, rule, prm))

    # Family K: Solution #101 — Jane-Street-inspired Cross-Asset Online-Weighted Meta-Ensemble (1)
    specs.append(ArenaSpec(
        "K01", "K", "JS Meta-Ensemble", "15m", CORE_10_COINS,
        1000.0, 12.0, 0.026, 0.013, 5 * 3600, 2, 1800, "partial_50",
        "meta_ensemble", (("min_fams", 3), ("breadth", 0.60)),
    ))

    # Family L: $30 High-Risk / High-Return Compounding Challenge (3)
    specs.append(ArenaSpec(
        "L01", "L", "$30 Sniper 30x Trail", "15m", MAJOR_3_COINS,
        300.0, 30.0, 0.060, 0.010, 8 * 3600, 1, 1800, "partial_trail",
        "sniper_30_break", (), starting_equity_usd=30.0, margin_pct=0.40,
    ))
    specs.append(ArenaSpec(
        "L02", "L", "$30 AltBreak 20x", "15m", CORE_10_COINS,
        300.0, 20.0, 0.038, 0.013, 6 * 3600, 1, 1800, "breakeven",
        "alt_break_20", (), starting_equity_usd=30.0, margin_pct=0.50,
    ))
    specs.append(ArenaSpec(
        "L03", "L", "$30->300 Consensus", "15m", MAJOR_3_COINS,
        500.0, 30.0, 0.045, 0.012, 8 * 3600, 1, 2400, "breakeven",
        "meta_ensemble", (("min_fams", 3), ("breadth", 0.60), ("require_1h", 1)),
        starting_equity_usd=30.0, margin_pct=0.60,
    ))

    assert len(specs) == 104, f"Expected 104 specs, got {len(specs)}"
    return tuple(specs)


SPECS: tuple[ArenaSpec, ...] = _build_specs()


def _flip(sig: str | None) -> str | None:
    if sig == "LONG":
        return "SHORT"
    if sig == "SHORT":
        return "LONG"
    return None


def evaluate_signal(spec: ArenaSpec, coin: str, ctx: dict) -> str | None:
    """Evaluate one strategy on one coin using shared multi-timeframe & derivatives context."""
    tf = spec.interval
    bars = ctx["bars"][tf].get(coin)
    ind = ctx["ind"][tf].get(coin)
    if not bars or not ind or len(bars) < 205:
        return None

    i = len(bars) - 1
    b = bars[i]
    o, h, l, c, vol = float(b["o"]), float(b["h"]), float(b["l"]), float(b["c"]), float(b["v"])
    if c <= 0:
        return None

    btc_al, btc_as = ctx["btc_gate"][tf]
    h1_bars = ctx["bars"]["1h"].get(coin)
    h1_ind = ctx["ind"]["1h"].get(coin)
    h1_up = bool(h1_bars and h1_ind and float(h1_bars[-1]["c"]) > h1_ind["e50"][-1])
    h1_dn = bool(h1_bars and h1_ind and float(h1_bars[-1]["c"]) < h1_ind["e50"][-1])
    h1_st = h1_ind["st"][-1] if (h1_ind and h1_ind.get("st")) else 0

    deriv = ctx["deriv"].get(coin, {})
    funding = float(deriv.get("funding", 0.0))
    basis = float(deriv.get("basis", 0.0))
    oi_chg = float(deriv.get("oi_chg", 0.0))

    rule = spec.rule

    # --- A: Relative Strength ---
    if rule == "rel_strength":
        btc_bars = ctx["bars"][tf].get("BTC")
        if not btc_bars or len(btc_bars) < 50:
            return None
        lb = int(spec.p("lb", 12))
        thr = spec.p("thr", 0.012)
        if i < lb or len(btc_bars) <= lb:
            return None
        ret_c = (c - float(bars[i - lb]["c"])) / max(float(bars[i - lb]["c"]), 1e-9)
        ret_b = (float(btc_bars[-1]["c"]) - float(btc_bars[-1 - lb]["c"])) / max(float(btc_bars[-1 - lb]["c"]), 1e-9)
        rs = ret_c - ret_b
        if spec.p("adx", 0) > 0 and ind["adx"][i] < spec.p("adx", 0):
            return None
        if spec.p("top_only", 0) > 0:
            ranks = ctx.get("rs_ranks", {}).get((tf, lb), {})
            if ranks:
                if coin == ranks.get("top") and btc_al and rs > thr and c > o:
                    return "LONG"
                if coin == ranks.get("bottom") and btc_as and rs < -thr and c < o:
                    return "SHORT"
                return None
        if spec.p("rev", 0) > 0:
            if rs < -thr and c > o and ind["r14"][i] < 38:
                return "LONG"
            if rs > thr and c < o and ind["r14"][i] > 62:
                return "SHORT"
            return None
        vw_ok_l = (c > ind["vw"]) if spec.p("vwap", 0) > 0 else True
        vw_ok_s = (c < ind["vw"]) if spec.p("vwap", 0) > 0 else True
        if btc_al and rs > thr and vw_ok_l and ind["e20"][i] > ind["e50"][i] and c > o:
            return "LONG"
        if btc_as and rs < -thr and vw_ok_s and ind["e20"][i] < ind["e50"][i] and c < o:
            return "SHORT"
        return None

    # --- B: Derivatives ---
    if rule == "funding_fade":
        fthr = spec.p("fthr", 0.00010)
        rhi = spec.p("rhi", 62.0)
        rlo = 100.0 - rhi
        if funding >= fthr and ind["r14"][i] >= rhi and c < o and c < float(bars[i - 1]["c"]):
            return "SHORT"
        if funding <= -fthr and ind["r14"][i] <= rlo and c > o and c > float(bars[i - 1]["c"]):
            return "LONG"
        return None

    if rule == "funding_carry":
        fthr = spec.p("fthr", 0.00004)
        if btc_as and funding >= fthr and c < ind["e20"][i] and ind["e20"][i] < ind["e50"][i] and c < o:
            return "SHORT"
        if btc_al and funding <= -fthr and c > ind["e20"][i] and ind["e20"][i] > ind["e50"][i] and c > o:
            return "LONG"
        return None

    if rule == "basis_rev":
        bthr = spec.p("bthr", 0.0008)
        if basis >= bthr and c < o and ind["r14"][i] > 58:
            return "SHORT"
        if basis <= -bthr and c > o and ind["r14"][i] < 42:
            return "LONG"
        return None

    if rule == "oi_surge":
        oithr = spec.p("oithr", 0.004)
        if oi_chg < oithr:
            return None
        if btc_al and c > o and c > ind["vw"] and ind["e20"][i] > ind["e50"][i]:
            return "LONG"
        if btc_as and c < o and c < ind["vw"] and ind["e20"][i] < ind["e50"][i]:
            return "SHORT"
        return None

    if rule == "oi_fade":
        oithr = spec.p("oithr", 0.005)
        if oi_chg < oithr:
            return None
        if ind["r14"][i] > 68 and c < o:
            return "SHORT"
        if ind["r14"][i] < 32 and c > o:
            return "LONG"
        return None

    if rule == "funding_basis":
        fthr = spec.p("fthr", 0.00008)
        bthr = spec.p("bthr", 0.0006)
        if funding >= fthr and basis >= bthr and c < o:
            return "SHORT"
        if funding <= -fthr and basis <= -bthr and c > o:
            return "LONG"
        return None

    # --- C: Liquidity Sweep ---
    if rule in ("liq_sweep", "inv_sweep"):
        lb = int(spec.p("lb", 16))
        vmult = spec.p("vmult", 1.2)
        if i <= lb or vol < vmult * ind["vsma20"][i]:
            return None
        ll = min(float(bars[j]["l"]) for j in range(i - lb, i))
        hh = max(float(bars[j]["h"]) for j in range(i - lb, i))
        rng = max(h - l, 1e-9)
        wick_min = spec.p("wick", 0.0)
        sig = None
        if l < ll and c > ll and c > o:
            if wick_min <= 0 or (min(o, c) - l) / rng >= wick_min:
                if (spec.p("vwap", 0) <= 0 or c > ind["vw"]) and (spec.p("trend", 0) <= 0 or c > ind["e100"][i]) and (spec.p("rsi", 0) <= 0 or ind["r14"][i] < 40):
                    if btc_al or spec.family == "I":
                        sig = "LONG"
        elif h > hh and c < hh and c < o:
            if wick_min <= 0 or (h - max(o, c)) / rng >= wick_min:
                if (spec.p("vwap", 0) <= 0 or c < ind["vw"]) and (spec.p("trend", 0) <= 0 or c < ind["e100"][i]) and (spec.p("rsi", 0) <= 0 or ind["r14"][i] > 60):
                    if btc_as or spec.family == "I":
                        sig = "SHORT"
        return _flip(sig) if rule == "inv_sweep" else sig

    # --- D: Volatility Regime ---
    if rule in ("nr_break", "inv_nr7", "mtf_nr7"):
        nr = int(spec.p("nr", 7))
        prev = bars[i - 1]
        r_prev = float(prev["h"]) - float(prev["l"])
        min_r = min(float(bars[j]["h"]) - float(bars[j]["l"]) for j in range(i - nr, i))
        if r_prev > min_r * 1.001 or vol < 1.15 * ind["vsma20"][i]:
            return None
        sig = None
        if (btc_al or spec.family == "I") and c > float(prev["h"]) and ind["e20"][i] > ind["e50"][i] and c > ind["vw"]:
            if rule != "mtf_nr7" or h1_up:
                sig = "LONG"
        elif (btc_as or spec.family == "I") and c < float(prev["l"]) and ind["e20"][i] < ind["e50"][i] and c < ind["vw"]:
            if rule != "mtf_nr7" or h1_dn:
                sig = "SHORT"
        return _flip(sig) if rule == "inv_nr7" else sig

    if rule == "ttm_squeeze":
        kc = spec.p("kc", 1.5)
        if 2.0 * ind["bb_sd"][i - 1] >= kc * ind["atr14"][i - 1] or vol < 1.15 * ind["vsma20"][i]:
            return None
        if btc_al and c > ind["s20"][i] + 2.0 * ind["bb_sd"][i] and ind["macd_hist"][i] > 0:
            return "LONG"
        if btc_as and c < ind["s20"][i] - 2.0 * ind["bb_sd"][i] and ind["macd_hist"][i] < 0:
            return "SHORT"
        return None

    if rule in ("keltner_break", "inv_keltner", "mtf_keltner"):
        mult = spec.p("mult", 1.8)
        adx_min = spec.p("adx", 20)
        if ind["adx"][i] < adx_min:
            return None
        ku = ind["e20"][i] + mult * ind["atr14"][i]
        kl = ind["e20"][i] - mult * ind["atr14"][i]
        ku_p = ind["e20"][i - 1] + mult * ind["atr14"][i - 1]
        kl_p = ind["e20"][i - 1] - mult * ind["atr14"][i - 1]
        sig = None
        if (btc_al or spec.family == "I") and c > ku and float(bars[i - 1]["c"]) <= ku_p and c > ind["e100"][i]:
            if rule != "mtf_keltner" or h1_st == 1:
                sig = "LONG"
        elif (btc_as or spec.family == "I") and c < kl and float(bars[i - 1]["c"]) >= kl_p and c < ind["e100"][i]:
            if rule != "mtf_keltner" or h1_st == -1:
                sig = "SHORT"
        return _flip(sig) if rule == "inv_keltner" else sig

    if rule == "atr_ratio":
        ratio = spec.p("ratio", 1.35)
        if ind["atr20"][i] <= 0 or ind["atr5"][i] / ind["atr20"][i] < ratio or vol < 1.2 * ind["vsma20"][i]:
            return None
        if btc_al and c > o and c > ind["e20"][i] > ind["e50"][i]:
            return "LONG"
        if btc_as and c < o and c < ind["e20"][i] < ind["e50"][i]:
            return "SHORT"
        return None

    if rule in ("donchian_adx", "mtf_donch"):
        lb = int(spec.p("lb", 20))
        adx_min = spec.p("adx", 20)
        if ind["adx"][i] < adx_min or vol < 1.15 * ind["vsma20"][i]:
            return None
        hh = max(float(bars[j]["h"]) for j in range(i - lb, i))
        ll = min(float(bars[j]["l"]) for j in range(i - lb, i))
        if btc_al and c > hh and ind["e50"][i] > ind["e200"][i] and (rule != "mtf_donch" or h1_up):
            return "LONG"
        if btc_as and c < ll and ind["e50"][i] < ind["e200"][i] and (rule != "mtf_donch" or h1_dn):
            return "SHORT"
        return None

    if rule == "atr_impulse":
        mult = spec.p("mult", 1.5)
        adx_min = spec.p("adx", 22)
        if ind["adx"][i] < adx_min:
            return None
        pc = float(bars[i - 1]["c"])
        if (btc_al or spec.family == "I") and c > pc + mult * ind["atr14"][i] and ind["e50"][i] > ind["e200"][i]:
            return "LONG"
        if (btc_as or spec.family == "I") and c < pc - mult * ind["atr14"][i] and ind["e50"][i] < ind["e200"][i]:
            return "SHORT"
        return None

    # --- E: MTF Confluence ---
    if rule == "mtf_vwap_pb":
        if ind["adx"][i] < spec.p("adx", 18):
            return None
        if (btc_al or spec.family == "I") and (h1_up or spec.family == "I") and ind["e20"][i] > ind["e50"][i] and l <= ind["vw"] and c > ind["vw"] and c > o:
            return "LONG"
        if (btc_as or spec.family == "I") and (h1_dn or spec.family == "I") and ind["e20"][i] < ind["e50"][i] and h >= ind["vw"] and c < ind["vw"] and c < o:
            return "SHORT"
        return None

    if rule == "mtf_hma":
        hm = ind["hma20"]
        if btc_al and h1_up and hm[i] > hm[i - 1] and hm[i - 1] <= hm[i - 2] and c > ind["e100"][i]:
            return "LONG"
        if btc_as and h1_dn and hm[i] < hm[i - 1] and hm[i - 1] >= hm[i - 2] and c < ind["e100"][i]:
            return "SHORT"
        return None

    if rule == "mtf_rsi50":
        if ind["adx"][i] < spec.p("adx", 18):
            return None
        r = ind["r14"]
        if btc_al and h1_up and ind["e20"][i] > ind["e50"][i] and r[i - 1] <= 50 and r[i] > 53 and c > o:
            return "LONG"
        if btc_as and h1_dn and ind["e20"][i] < ind["e50"][i] and r[i - 1] >= 50 and r[i] < 47 and c < o:
            return "SHORT"
        return None

    if rule == "mtf_st_pb":
        if btc_al and h1_st == 1 and l <= ind["e20"][i] and c > ind["e20"][i] and c > o:
            return "LONG"
        if btc_as and h1_st == -1 and h >= ind["e20"][i] and c < ind["e20"][i] and c < o:
            return "SHORT"
        return None

    if rule in ("ema20_pb", "mtf_ema20_pb", "inv_ema20_pb"):
        if ind["e200"][i] <= 0 or abs(c - ind["e200"][i]) / ind["e200"][i] > 0.03:
            return None
        sig = None
        if btc_al and ind["e20"][i] > ind["e50"][i] > ind["e200"][i] and l <= ind["e20"][i] and c > ind["e20"][i] and c > o:
            if rule != "mtf_ema20_pb" or h1_up:
                sig = "LONG"
        elif btc_as and ind["e20"][i] < ind["e50"][i] < ind["e200"][i] and h >= ind["e20"][i] and c < ind["e20"][i] and c < o:
            if rule != "mtf_ema20_pb" or h1_dn:
                sig = "SHORT"
        return _flip(sig) if rule == "inv_ema20_pb" else sig

    if rule == "mtf_macd":
        if ind["adx"][i] < spec.p("adx", 20):
            return None
        mh = ind["macd_hist"]
        if btc_al and h1_up and mh[i] > 0 and mh[i - 1] <= 0 and c > ind["vw"]:
            return "LONG"
        if btc_as and h1_dn and mh[i] < 0 and mh[i - 1] >= 0 and c < ind["vw"]:
            return "SHORT"
        return None

    # --- F: Statistical Mean-Reversion ---
    if rule == "zscore_vwap":
        if ind["adx"][i] > spec.p("adxmax", 22) or ind["vwsd"] <= 0:
            return None
        z = (c - ind["vw"]) / ind["vwsd"]
        zt = spec.p("z", 2.0)
        use_r = spec.p("rsi", 0) > 0
        if z < -zt and c > o and (not use_r or ind["r14"][i] < 38):
            return "LONG"
        if z > zt and c < o and (not use_r or ind["r14"][i] > 62):
            return "SHORT"
        return None

    if rule == "zscore_sma":
        if ind["adx"][i] > spec.p("adxmax", 20) or ind["bb_sd"][i] <= 0:
            return None
        z = (c - ind["s20"][i]) / ind["bb_sd"][i]
        zt = spec.p("z", 2.1)
        if z < -zt and c > o:
            return "LONG"
        if z > zt and c < o:
            return "SHORT"
        return None

    if rule == "bb_rsi_snap":
        lo = ind["s20"][i] - 2.0 * ind["bb_sd"][i]
        hi = ind["s20"][i] + 2.0 * ind["bb_sd"][i]
        if btc_al and l < lo and c > lo and ind["r14"][i] < spec.p("rlo", 35) and c > o:
            return "LONG"
        if btc_as and h > hi and c < hi and ind["r14"][i] > spec.p("rhi", 65) and c < o:
            return "SHORT"
        return None

    if rule == "rsi2_trend":
        if btc_al and ind["r2"][i] < spec.p("rlo", 8) and c > ind["e200"][i] and ind["e50"][i] > ind["e200"][i]:
            return "LONG"
        if btc_as and ind["r2"][i] > spec.p("rhi", 92) and c < ind["e200"][i] and ind["e50"][i] < ind["e200"][i]:
            return "SHORT"
        return None

    if rule == "ema_ext_fade":
        ext = spec.p("ext", 0.032)
        if ind["e50"][i] <= 0 or ind["adx"][i] > 28:
            return None
        dist = (c - ind["e50"][i]) / ind["e50"][i]
        if dist > ext and c < o and ind["r14"][i] > 68:
            return "SHORT"
        if dist < -ext and c > o and ind["r14"][i] < 32:
            return "LONG"
        return None

    # --- G: BTC Lead -> Altcoin Lag ---
    if rule == "btc_lead_lag":
        btc_bars = ctx["bars"][tf].get("BTC")
        if not btc_bars or len(btc_bars) < 10:
            return None
        # Volatility floor so we don't trade dead chop
        if ind["atr14"][i] / c < 0.0020:
            return None
        nb = int(spec.p("bars", 1))
        btcm = spec.p("btcm", 0.006)
        lag = spec.p("lag", 0.003)
        b_ret = (float(btc_bars[-1]["c"]) - float(btc_bars[-1 - nb]["o"])) / max(float(btc_bars[-1 - nb]["o"]), 1e-9)
        c_ret = (c - float(bars[i - nb]["o"])) / max(float(bars[i - nb]["o"]), 1e-9)
        if spec.p("vol", 0) > 0 and vol < 1.15 * ind["vsma20"][i]:
            return None
        if b_ret >= btcm and c_ret <= lag and (spec.p("vwap", 0) <= 0 or c >= ind["vw"]):
            return "LONG"
        if b_ret <= -btcm and c_ret >= -lag and (spec.p("vwap", 0) <= 0 or c <= ind["vw"]):
            return "SHORT"
        return None

    # --- I: BTC DualThrust ---
    if rule == "btc_dualthrust":
        if ind["atr14"][i] / c < 0.0012 or ind["adx"][i] < 20:
            return None
        k = spec.p("k", 0.60)
        hh = max(float(bars[j]["h"]) for j in range(i - 12, i))
        ll = min(float(bars[j]["l"]) for j in range(i - 12, i))
        hc = max(float(bars[j]["c"]) for j in range(i - 12, i))
        lc = min(float(bars[j]["c"]) for j in range(i - 12, i))
        rng = max(hh - lc, hc - ll)
        if rng <= 0:
            return None
        if c > o + k * rng and c > ind["e50"][i]:
            return "LONG"
        if c < o - k * rng and c < ind["e50"][i]:
            return "SHORT"
        return None

    # --- J: Regime-Switching, Session ORB, Supertrend, Ichimoku ---
    if rule == "session_orb":
        dt = datetime.fromtimestamp(int(b["t"]) / 1000.0, timezone.utc)
        if dt.hour not in (0, 1, 8, 9, 13, 14) or vol < 1.2 * ind["vsma20"][i]:
            return None
        ph = max(float(bars[j]["h"]) for j in range(i - 4, i))
        pl = min(float(bars[j]["l"]) for j in range(i - 4, i))
        if (btc_al or spec.family == "I") and c > ph and c > ind["vw"] and ind["e20"][i] > ind["e50"][i]:
            return "LONG"
        if (btc_as or spec.family == "I") and c < pl and c < ind["vw"] and ind["e20"][i] < ind["e50"][i]:
            return "SHORT"
        return None

    if rule == "regime_switch":
        adx_t = spec.p("adx_t", 25)
        adx_r = spec.p("adx_r", 18)
        if ind["adx"][i] >= adx_t:
            hh = max(float(bars[j]["h"]) for j in range(i - 16, i))
            ll = min(float(bars[j]["l"]) for j in range(i - 16, i))
            if btc_al and c > hh and ind["e20"][i] > ind["e50"][i]:
                return "LONG"
            if btc_as and c < ll and ind["e20"][i] < ind["e50"][i]:
                return "SHORT"
        elif ind["adx"][i] <= adx_r and ind["vwsd"] > 0:
            z = (c - ind["vw"]) / ind["vwsd"]
            if z < -2.0 and c > o:
                return "LONG"
            if z > 2.0 and c < o:
                return "SHORT"
        return None

    if rule == "supertrend_flip":
        st = ind["st"]
        if btc_al and st[i] == 1 and st[i - 1] == -1 and c > ind["e200"][i]:
            return "LONG"
        if btc_as and st[i] == -1 and st[i - 1] == 1 and c < ind["e200"][i]:
            return "SHORT"
        return None

    if rule == "ichimoku_tk":
        t_now = (max(float(bars[j]["h"]) for j in range(i - 8, i + 1)) + min(float(bars[j]["l"]) for j in range(i - 8, i + 1))) / 2.0
        k_now = (max(float(bars[j]["h"]) for j in range(i - 25, i + 1)) + min(float(bars[j]["l"]) for j in range(i - 25, i + 1))) / 2.0
        t_prv = (max(float(bars[j]["h"]) for j in range(i - 9, i)) + min(float(bars[j]["l"]) for j in range(i - 9, i))) / 2.0
        k_prv = (max(float(bars[j]["h"]) for j in range(i - 26, i)) + min(float(bars[j]["l"]) for j in range(i - 26, i))) / 2.0
        if btc_al and t_now > k_now and t_prv <= k_prv and c > ind["e100"][i]:
            return "LONG"
        if btc_as and t_now < k_now and t_prv >= k_prv and c < ind["e100"][i]:
            return "SHORT"
        return None

    if rule == "sniper_30_break":
        # High-conviction breakout on BTC/ETH/SOL aligned with 1h trend + volume + ADX
        if ind["adx"][i] < 22 or vol < 1.25 * ind["vsma20"][i]:
            return None
        prev = bars[i - 1]
        r_prev = float(prev["h"]) - float(prev["l"])
        min_r7 = min(float(bars[j]["h"]) - float(bars[j]["l"]) for j in range(i - 7, i))
        ku = ind["e20"][i] + 1.6 * ind["atr14"][i]
        kl = ind["e20"][i] - 1.6 * ind["atr14"][i]
        if btc_al and h1_up and c > ind["vw"] and (c > ku or (r_prev <= min_r7 * 1.01 and c > float(prev["h"]))):
            return "LONG"
        if btc_as and h1_dn and c < ind["vw"] and (c < kl or (r_prev <= min_r7 * 1.01 and c < float(prev["l"]))):
            return "SHORT"
        return None

    if rule == "alt_break_20":
        # High-momentum Donchian16 / Keltner breakout with volume surge + BTC Gate
        if ind["adx"][i] < 22 or vol < 1.3 * ind["vsma20"][i]:
            return None
        hh16 = max(float(bars[j]["h"]) for j in range(i - 16, i))
        ll16 = min(float(bars[j]["l"]) for j in range(i - 16, i))
        if btc_al and c > hh16 and ind["e20"][i] > ind["e50"][i] and c > ind["vw"]:
            return "LONG"
        if btc_as and c < ll16 and ind["e20"][i] < ind["e50"][i] and c < ind["vw"]:
            return "SHORT"
        return None

    if rule == "meta_ensemble":
        votes = ctx.get("votes", {}).get(coin, [])
        if not votes:
            return None
        weights = ctx.get("online_weights", {})
        breadth = float(ctx.get("cross_breadth_15m", 0.5))
        min_fams = int(spec.p("min_fams", 3))
        b_thr = spec.p("breadth", 0.60)
        req_1h = spec.p("require_1h", 0) > 0
        long_w, short_w = 0.0, 0.0
        long_fams: set[str] = set()
        short_fams: set[str] = set()
        for sid, fam, vsig in votes:
            w = float(weights.get(sid, 1.0))
            if vsig == "LONG":
                long_w += w
                long_fams.add(fam)
            elif vsig == "SHORT":
                short_w += w
                short_fams.add(fam)
        if len(long_fams) >= min_fams and long_w >= max(2.5, short_w * 1.5) and breadth >= b_thr and (not req_1h or h1_up):
            return "LONG"
        if len(short_fams) >= min_fams and short_w >= max(2.5, long_w * 1.5) and breadth <= (1.0 - b_thr) and (not req_1h or h1_dn):
            return "SHORT"
        return None

    return None

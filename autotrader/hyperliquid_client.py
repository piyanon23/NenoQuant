"""Direct Hyperliquid Public Info API client (free, keyless, zero extra deps).

Fetches live perpetual market metadata, funding, open interest, and OHLCV candles
directly from `https://api.hyperliquid.xyz/info`, computes the full `MarketDetail`
indicator set (5m/15m/1h/4h EMA, RSI14, MACD, Bollinger + squeeze, ATR, volumeRatio,
24h VWAP, support/resistance, maxStopLossPctAt), and returns standard `autotrader.schemas`
models compatible with the entire screener -> TradingAgents -> guardrails pipeline.

Execution methods (`open_position`, `set_protection`, `close_position`) either run
in safe paper/dry-run mode OR delegate to an attached `PrivynHttpMcpClient`.
"""
from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from autotrader.mcp_client import BasePrivynClient, _ssl_context
from autotrader.paper_broker import DEFAULT_PAPER_DB, PaperPortfolio
from autotrader.schemas import (
    AccountState,
    BollingerData,
    EmaDistPct,
    MacdData,
    MarketDetail,
    MarketSummary,
    Range24h,
    TimeframeIndicators,
)

HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"
LIVE_CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "live_cache"

_INTERVAL_MS: dict[str, int] = {
    "1m": 60_000,
    "5m": 5 * 60_000,
    "15m": 15 * 60_000,
    "1h": 60 * 60_000,
    "4h": 4 * 60 * 60_000,
}


# ---------------------------------------------------------------------------
# Pure-Python Technical Indicator Helpers
# ---------------------------------------------------------------------------

def _ema_series(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    k = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def _ema_last(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    return _ema_series(values, period)[-1]


def _rsi14(closes: list[float], period: int = 14) -> float | None:
    if len(closes) < period + 1:
        return None
    gains: list[float] = []
    losses: list[float] = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def _macd(closes: list[float]) -> MacdData:
    if len(closes) < 35 or closes[-1] <= 0:
        return MacdData()
    ema12 = _ema_series(closes, 12)
    ema26 = _ema_series(closes, 26)
    macd_line = [a - b for a, b in zip(ema12, ema26)]
    signal = _ema_series(macd_line, 9)
    hist = [m - s for m, s in zip(macd_line, signal)]
    hist_pct = round((hist[-1] / closes[-1]) * 100.0, 5)
    hist_rising = hist[-1] > hist[-2]
    cross = None
    if hist[-2] <= 0 < hist[-1]:
        cross = "up"
    elif hist[-2] >= 0 > hist[-1]:
        cross = "down"
    return MacdData(histPct=hist_pct, histRising=hist_rising, cross=cross)


def _bollinger(closes: list[float], period: int = 20) -> BollingerData:
    if len(closes) < period:
        return BollingerData()
    window = closes[-period:]
    mean = sum(window) / period
    if mean <= 0:
        return BollingerData()
    var = sum((x - mean) ** 2 for x in window) / period
    std = math.sqrt(var)
    upper = mean + 2.0 * std
    lower = mean - 2.0 * std
    width_pct = ((upper - lower) / mean) * 100.0
    pct_b = ((closes[-1] - lower) / (upper - lower) * 100.0) if upper > lower else 50.0

    # Detect squeeze by comparing current width to recent 20-bar width median
    squeeze = False
    if len(closes) >= period + 15:
        past_widths: list[float] = []
        for idx in range(len(closes) - 15, len(closes)):
            w = closes[idx - period + 1 : idx + 1]
            m = sum(w) / period
            if m > 0:
                s = math.sqrt(sum((x - m) ** 2 for x in w) / period)
                past_widths.append((4.0 * s / m) * 100.0)
        if past_widths:
            past_widths.sort()
            median_w = past_widths[len(past_widths) // 2]
            squeeze = width_pct <= median_w * 0.80 or width_pct <= 2.8

    return BollingerData(
        pctB=round(pct_b, 1),
        widthPct=round(width_pct, 3),
        squeeze=squeeze,
    )


def _atr_pct(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> float:
    if len(closes) < period + 1 or closes[-1] <= 0:
        return 0.0
    trs: list[float] = []
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)
    atr = sum(trs[-period:]) / period
    return round((atr / closes[-1]) * 100.0, 3)


def _compute_tf_indicators(candles: list[dict[str, Any]]) -> TimeframeIndicators:
    if len(candles) < 5:
        return TimeframeIndicators()
    opens = [float(c["o"]) for c in candles]
    highs = [float(c["h"]) for c in candles]
    lows = [float(c["l"]) for c in candles]
    closes = [float(c["c"]) for c in candles]
    vols = [float(c["v"]) for c in candles]
    price = closes[-1]

    change_pct = ((price - opens[-1]) / opens[-1] * 100.0) if opens[-1] > 0 else 0.0

    def dist(ema_val: float | None) -> float | None:
        if ema_val is None or ema_val <= 0:
            return None
        return round(((price - ema_val) / ema_val) * 100.0, 3)

    e7 = _ema_last(closes, 7)
    e14 = _ema_last(closes, 14)
    e28 = _ema_last(closes, 28)
    e50 = _ema_last(closes, 50)
    e200 = _ema_last(closes, 200)

    trend = "mixed"
    if e7 is not None and e14 is not None and e28 is not None:
        if e7 > e14 > e28 and price >= e14:
            trend = "up"
        elif e7 < e14 < e28 and price <= e14:
            trend = "down"

    avg_vol = sum(vols[-21:-1]) / max(1, len(vols[-21:-1])) if len(vols) > 2 else (vols[-1] or 1.0)
    vol_ratio = round(vols[-1] / avg_vol, 2) if avg_vol > 0 else 1.0

    return TimeframeIndicators(
        changePct=round(change_pct, 3),
        trend=trend,  # type: ignore[arg-type]
        emaDistPct=EmaDistPct(
            ema7=dist(e7),
            ema14=dist(e14),
            ema28=dist(e28),
            ema50=dist(e50),
            ema200=dist(e200),
        ),
        rsi14=_rsi14(closes),
        macd=_macd(closes),
        bollinger=_bollinger(closes),
        atrPct=_atr_pct(highs, lows, closes),
        volumeRatio=vol_ratio,
    )


def _support_resistance(candles_1h: list[dict[str, Any]], price: float) -> tuple[list[float], list[float]]:
    if len(candles_1h) < 5:
        return [], []
    lows = [float(c["l"]) for c in candles_1h]
    highs = [float(c["h"]) for c in candles_1h]
    supports: list[float] = []
    resistances: list[float] = []
    for i in range(2, len(candles_1h) - 2):
        if lows[i] <= min(lows[i - 2], lows[i - 1], lows[i + 1], lows[i + 2]) and lows[i] < price:
            supports.append(lows[i])
        if highs[i] >= max(highs[i - 2], highs[i - 1], highs[i + 1], highs[i + 2]) and highs[i] > price:
            resistances.append(highs[i])
    supports = sorted(set(supports), reverse=True)[:3]
    resistances = sorted(set(resistances))[:3]
    if not supports:
        min_l = min(lows[-24:])
        if min_l < price:
            supports = [min_l]
    if not resistances:
        max_h = max(highs[-24:])
        if max_h > price:
            resistances = [max_h]
    return supports, resistances


def _max_sl_table(max_leverage: int) -> dict[str, float]:
    """Conservative liquidation-safe maxStopLossPctAt table matching Privyn tiers."""
    base_tiers = [1, 2, 3, 5, 10, 15, 20, 25, 30, 40, 50]
    table: dict[str, float] = {}
    for lev in base_tiers:
        if lev > max_leverage:
            continue
        if lev <= 2:
            table[f"{lev}x"] = 25.0
        elif lev == 3:
            table["3x"] = 20.0
        else:
            # ~60% of 100/lev (matches Privyn's 10x=6%, 20x=2.7-3%, 40x=0.9-1.5%)
            est = round(min(25.0, max(0.7, (60.0 / lev) * (0.9 if lev >= 20 else 1.0))), 2)
            table[f"{lev}x"] = est
    if f"{max_leverage}x" not in table and max_leverage >= 1:
        table[f"{max_leverage}x"] = round(min(25.0, max(0.7, 55.0 / max_leverage)), 2)
    return table


# ---------------------------------------------------------------------------
# Direct Hyperliquid Info Client
# ---------------------------------------------------------------------------

class HyperliquidDirectClient(BasePrivynClient):
    """Pulls market data directly from Hyperliquid Public Info API.

    - `list_markets()` and `get_market(coin)` hit `https://api.hyperliquid.xyz/info`.
    - If `execution_client` is provided, account & order tools delegate to it.
    - Otherwise, returns a simulated paper `AccountState` (`paper_equity_usd`)
      and simulates writes safely (dry-run).
    """

    def __init__(
        self,
        *,
        dry_run: bool = True,
        paper_equity_usd: float = 100.0,
        paper_db_path: Any = DEFAULT_PAPER_DB,
        execution_client: BasePrivynClient | None = None,
        info_url: str = HYPERLIQUID_INFO_URL,
        request_delay_sec: float = 0.15,
        timeout_sec: float = 20.0,
    ) -> None:
        super().__init__(dry_run=dry_run, request_delay_sec=request_delay_sec)
        self.paper_equity_usd = paper_equity_usd
        self.execution_client = execution_client
        self.paper = (
            PaperPortfolio(db_path=paper_db_path, starting_balance_usd=paper_equity_usd)
            if execution_client is None
            else None
        )
        self.last_auto_closed: list[dict[str, Any]] = []
        self._last_candles_1h: dict[str, list[dict[str, Any]]] = {}
        self._last_candles_4h: dict[str, list[dict[str, Any]]] = {}
        self.info_url = info_url
        self.timeout_sec = timeout_sec
        self._meta_cache: dict[str, dict[str, Any]] = {}
        self._meta_cache_ts: float = 0.0
        self.cache_ttl_sec: float = 120.0
        self.cache_dir: Path = LIVE_CACHE_DIR
        self.max_meta_age_sec: float = 30.0
        self.flat_account_cache_ttl_sec: float = 900.0
        self._account_cache: AccountState | None = None
        self._account_cache_ts: float = 0.0
        self.last_account_from_cache: bool = False
        self._last_candle_age_sec: float = 0.0

    def _post_info(self, payload: dict[str, Any], *, max_retries: int = 3) -> Any:
        body = json.dumps(payload).encode("utf-8")
        last_exc: Exception | None = None
        for attempt in range(max_retries + 1):
            req = urllib.request.Request(
                self.info_url,
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_sec, context=_ssl_context()) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and attempt < max_retries:
                    time.sleep(1.2 * (2**attempt))
                    last_exc = exc
                    continue
                detail = exc.read().decode("utf-8", errors="replace")[:250]
                raise RuntimeError(f"Hyperliquid API HTTP {exc.code}: {detail}") from exc
        raise RuntimeError(f"Hyperliquid API HTTP 429 after {max_retries} retries: {last_exc}")

    def _refresh_meta(self, force: bool = False) -> dict[str, dict[str, Any]]:
        if not force and self._meta_cache and (time.monotonic() - self._meta_cache_ts) < self.max_meta_age_sec:
            return self._meta_cache
        raw = self._post_info({"type": "metaAndAssetCtxs"})
        if not isinstance(raw, list) or len(raw) < 2:
            raise RuntimeError("Unexpected metaAndAssetCtxs response from Hyperliquid.")
        universe = raw[0].get("universe", [])
        ctxs = raw[1]
        by_coin: dict[str, dict[str, Any]] = {}
        for meta, ctx in zip(universe, ctxs):
            coin = str(meta.get("name", ""))
            if not coin or meta.get("isDelisted"):
                continue
            mark_px = float(ctx.get("markPx") or ctx.get("midPx") or 0.0)
            prev_day_px = float(ctx.get("prevDayPx") or mark_px or 1.0)
            change_24h = ((mark_px - prev_day_px) / prev_day_px * 100.0) if prev_day_px > 0 else 0.0
            funding_hourly_pct = float(ctx.get("funding") or 0.0) * 100.0
            vol_usdm = float(ctx.get("dayNtlVlm") or 0.0) / 1_000_000.0
            oi_coins = float(ctx.get("openInterest") or 0.0)
            oi_usdm = (oi_coins * mark_px) / 1_000_000.0
            max_lev = int(meta.get("maxLeverage") or 1)
            by_coin[coin] = {
                "coin": coin,
                "kind": "crypto",
                "price": mark_px,
                "change24hPct": round(change_24h, 2),
                "fundingHourlyPct": round(funding_hourly_pct, 5),
                "volume24hUsdM": round(vol_usdm, 2),
                "openInterestUsdM": round(oi_usdm, 2),
                "maxLeverage": max_lev,
            }
        self._meta_cache = by_coin
        self._meta_cache_ts = time.monotonic()
        return by_coin

    def _effective_cache_ttl(self, interval: str) -> float:
        if self.cache_ttl_sec <= 0:
            return 0.0
        caps = {"1m": 15.0, "5m": 30.0, "15m": 60.0, "1h": 120.0, "4h": 180.0}
        return min(self.cache_ttl_sec, caps.get(interval, self.cache_ttl_sec))

    @staticmethod
    def _filter_closed_candles(candles: list[dict[str, Any]], now_ms: int, interval: str) -> list[dict[str, Any]]:
        interval_ms = _INTERVAL_MS.get(interval, 300_000)
        closed = [
            c for c in candles
            if ("T" in c and int(c["T"]) < now_ms)
            or ("T" not in c and "t" in c and int(c["t"]) + interval_ms - 1 < now_ms)
        ]
        if closed and "T" in closed[-1]:
            last_close_ms = int(closed[-1]["T"])
            if last_close_ms > 1_000_000_000_000:
                max_lag_ms = 2 * _INTERVAL_MS.get(interval, 300_000) + 60_000
                if now_ms - last_close_ms > max_lag_ms:
                    raise RuntimeError(f"Stale {interval} candle feed (lag {(now_ms - last_close_ms) / 1000:.0f}s)")
        return closed

    def _atomic_write_json(self, path: Path, payload: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
            tmp_path = Path(tmp.name)
            try:
                json.dump(payload, tmp)
                tmp.flush()
                tmp.close()
                tmp_path.replace(path)
            finally:
                tmp_path.unlink(missing_ok=True)

    def _fetch_candles(self, coin: str, interval: str, bars: int = 80) -> list[dict[str, Any]]:
        # Bounded, atomic cross-process disk cache (prevents HTTP 429 and partial reads)
        now_ms = int(time.time() * 1000)
        ttl = self._effective_cache_ttl(interval)
        cache_file = self.cache_dir / f"{coin}_{interval}_{bars}.json"
        if ttl > 0 and cache_file.exists():
            try:
                age = max(0.0, time.time() - cache_file.stat().st_mtime)
                if age < ttl:
                    cached = json.loads(cache_file.read_text(encoding="utf-8"))
                    if isinstance(cached, list) and cached:
                        closed = self._filter_closed_candles(cached, now_ms, interval)
                        if closed:
                            self._last_candle_age_sec = max(self._last_candle_age_sec, age)
                            return closed
            except Exception:
                # Stale or unreadable disk cache falls through to live API refresh
                pass

        start_ms = now_ms - (bars + 1) * _INTERVAL_MS[interval]
        raw = self._post_info(
            {
                "type": "candleSnapshot",
                "req": {
                    "coin": coin,
                    "interval": interval,
                    "startTime": start_ms,
                    "endTime": now_ms,
                },
            }
        )
        candles = raw if isinstance(raw, list) else []
        closed = self._filter_closed_candles(candles, now_ms, interval)
        if ttl > 0 and closed:
            try:
                self._atomic_write_json(cache_file, closed)
            except Exception:
                pass
        return closed

    def _call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if self.execution_client is not None:
            return self.execution_client._call_tool(name, arguments)
        return {"dry_run": True, "tool": name, "arguments": arguments}

    def invalidate_account_cache(self) -> None:
        self._account_cache = None
        self._account_cache_ts = 0.0
        self.last_account_from_cache = False

    def get_account(self, *, force_refresh: bool = False) -> AccountState:
        if self.execution_client is not None:
            now = time.monotonic()
            if (
                not force_refresh
                and self._account_cache is not None
                and len(self._account_cache.positions) == 0
                and (now - self._account_cache_ts) < self.flat_account_cache_ttl_sec
            ):
                self.last_account_from_cache = True
                return self._account_cache
            acc = self.execution_client.get_account()
            self._account_cache = acc
            self._account_cache_ts = time.monotonic()
            self.last_account_from_cache = False
            return acc
        assert self.paper is not None
        self.last_account_from_cache = False
        prices: dict[str, float] = {}
        try:
            by_coin = self._refresh_meta()
            prices = {coin: float(m["price"]) for coin, m in by_coin.items() if m.get("price")}
        except Exception:
            prices = {}
        self.last_auto_closed = self.paper.mark_to_market(prices) if prices else []
        return self.paper.to_account_state(prices)

    def open_position(
        self,
        *,
        coin: str,
        side: str,
        size_usd: float,
        leverage: int,
        stop_loss_pct: float,
        take_profit_pct: float | None = None,
        reason: str = "",
        retry_on_margin: bool = True,
    ) -> dict[str, Any]:
        if self.execution_client is not None:
            self.invalidate_account_cache()
            return self.execution_client.open_position(
                coin=coin,
                side=side,
                size_usd=size_usd,
                leverage=leverage,
                stop_loss_pct=stop_loss_pct,
                take_profit_pct=take_profit_pct,
                reason=reason,
                retry_on_margin=retry_on_margin,
            )
        assert self.paper is not None
        by_coin = self._refresh_meta()
        px = float(by_coin.get(coin, {}).get("price") or 0.0)
        return self.paper.open_position(
            coin=coin,
            side=side,
            size_usd=size_usd,
            leverage=leverage,
            entry_px=px,
            stop_loss_pct=stop_loss_pct,
            take_profit_pct=take_profit_pct,
            reason=reason,
        )

    def set_protection(
        self,
        *,
        coin: str,
        stop_loss_pct: float,
        take_profit_pct: float | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        if self.execution_client is not None:
            self.invalidate_account_cache()
            return self.execution_client.set_protection(
                coin=coin,
                stop_loss_pct=stop_loss_pct,
                take_profit_pct=take_profit_pct,
                reason=reason,
            )
        assert self.paper is not None
        by_coin = self._refresh_meta()
        px = float(by_coin.get(coin, {}).get("price") or 0.0)
        return self.paper.set_protection(
            coin=coin,
            current_px=px,
            stop_loss_pct=stop_loss_pct,
            take_profit_pct=take_profit_pct,
            reason=reason,
        )

    def close_position(
        self,
        *,
        coin: str,
        fraction: float = 1.0,
        reason: str = "",
    ) -> dict[str, Any]:
        if self.execution_client is not None:
            self.invalidate_account_cache()
            return self.execution_client.close_position(
                coin=coin,
                fraction=fraction,
                reason=reason,
            )
        assert self.paper is not None
        by_coin = self._refresh_meta()
        px = float(by_coin.get(coin, {}).get("price") or 0.0)
        return self.paper.close_position(
            coin=coin,
            exit_px=px,
            fraction=fraction,
            closed_by="SIGNAL",
            reason=reason,
        )

    def list_markets(self) -> list[MarketSummary]:
        by_coin = self._refresh_meta()
        summaries = [
            MarketSummary(
                coin=m["coin"],
                kind="crypto",
                price=m["price"],
                change24hPct=m["change24hPct"],
                fundingHourlyPct=m["fundingHourlyPct"],
                volume24hUsdM=m["volume24hUsdM"],
                maxLeverage=m["maxLeverage"],
            )
            for m in by_coin.values()
            if m["price"] > 0
        ]
        summaries.sort(key=lambda m: m.volume24hUsdM, reverse=True)
        return summaries

    def get_market(self, coin: str) -> MarketDetail:
        self._respect_rate_limit()
        by_coin = self._refresh_meta()
        meta = by_coin.get(coin)
        if not meta:
            raise KeyError(f"Coin '{coin}' not found on Hyperliquid.")

        self._last_candle_age_sec = 0.0
        candles_5m = self._fetch_candles(coin, "5m", bars=70)
        candles_15m = self._fetch_candles(coin, "15m", bars=70)
        candles_1h = self._fetch_candles(coin, "1h", bars=210)
        candles_4h = self._fetch_candles(coin, "4h", bars=70)
        if not candles_5m or not candles_15m or not candles_1h or not candles_4h:
            raise RuntimeError(f"Empty candle data for {coin}")
        self._last_candles_1h[coin] = candles_1h
        self._last_candles_4h[coin] = candles_4h

        # Prefer live perpetual mark price; fall back to latest closed 5m candle only if missing
        price = meta["price"]
        if price <= 0 and candles_5m:
            price = float(candles_5m[-1]["c"])
        meta_age = max(0.0, time.monotonic() - self._meta_cache_ts) if self._meta_cache_ts > 0 else 0.0
        data_age_sec = round(max(meta_age, self._last_candle_age_sec), 2)

        # 24h VWAP & 24h range from last 24 hourly candles
        last_24h = candles_1h[-24:] if candles_1h else []
        vwap_dist_pct = 0.0
        high_24h = price
        low_24h = price
        pos_pct = 50.0
        if last_24h:
            high_24h = max(float(c["h"]) for c in last_24h)
            low_24h = min(float(c["l"]) for c in last_24h)
            if high_24h > low_24h:
                pos_pct = round(((price - low_24h) / (high_24h - low_24h)) * 100.0, 1)
            pv_sum = 0.0
            v_sum = 0.0
            for c in last_24h:
                typical = (float(c["h"]) + float(c["l"]) + float(c["c"])) / 3.0
                vol = float(c["v"])
                pv_sum += typical * vol
                v_sum += vol
            if v_sum > 0:
                vwap = pv_sum / v_sum
                vwap_dist_pct = round(((price - vwap) / vwap) * 100.0, 3)

        supports, resistances = _support_resistance(candles_1h, price)
        recent_5m = [float(c["c"]) for c in candles_5m[-12:]]

        return MarketDetail(
            coin=coin,
            kind="crypto",
            price=price,
            dataAgeSec=data_age_sec,
            timeframes={
                "5m": _compute_tf_indicators(candles_5m),
                "15m": _compute_tf_indicators(candles_15m),
                "1h": _compute_tf_indicators(candles_1h),
                "4h": _compute_tf_indicators(candles_4h),
            },
            vwap24hDistPct=vwap_dist_pct,
            support=supports,
            resistance=resistances,
            range24h=Range24h(high=high_24h, low=low_24h, positionPct=pos_pct),
            change24hPct=meta["change24hPct"],
            fundingHourlyPct=meta["fundingHourlyPct"],
            volume24hUsdM=meta["volume24hUsdM"],
            openInterestUsdM=meta["openInterestUsdM"],
            maxLeverage=meta["maxLeverage"],
            maxStopLossPctAt=_max_sl_table(meta["maxLeverage"]),
            recentCloses1m=[],
            recentCloses5m=recent_5m,
        )

    def get_orderbook_imbalance(self, coin: str, levels: int = 5) -> float | None:
        """Fetch Hyperliquid L2 orderbook (`l2Book`) and compute top-N OBI in [-1, +1]."""
        try:
            raw = self._post_info({"type": "l2Book", "coin": coin})
            book_levels = raw.get("levels") if isinstance(raw, dict) else None
            if not isinstance(book_levels, list) or len(book_levels) < 2:
                return None
            bids = book_levels[0][:levels]
            asks = book_levels[1][:levels]
            bid_vol = sum(float(lv.get("sz", 0.0)) for lv in bids if isinstance(lv, dict))
            ask_vol = sum(float(lv.get("sz", 0.0)) for lv in asks if isinstance(lv, dict))
            total = bid_vol + ask_vol
            if total <= 0:
                return 0.0
            return round((bid_vol - ask_vol) / total, 3)
        except Exception:
            return None

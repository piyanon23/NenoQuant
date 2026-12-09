"""Run an isolated EMA20 trend-pullback 5m (+10% net ROE) strategy as local paper trading."""

from __future__ import annotations

import argparse
import csv
import fcntl
import json
import math
import sqlite3
import ssl
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile


INFO_URL = "https://api.hyperliquid.xyz/info"
STRATEGY = "ema20_pullback_5m"
COINS = ("BTC", "ETH", "SOL", "HYPE", "DOGE")
INTERVAL = "5m"
INTERVAL_SECONDS = 300
INTERVAL_MS = INTERVAL_SECONDS * 1000
CANDLE_COUNT = 260
MIN_CANDLES = 205
EMA_FAST = 20
EMA_PERIOD = 50
EMA_SLOW = 200
ATR_PERIOD = 14
MIN_TREND_GAP_PCT = 0.0025
MAX_ATR_PCT = 0.006
MAX_EMA200_EXT_PCT = 0.025
BTC_DUMP_3BAR_PCT = 0.0035
MAX_CONCURRENT_POSITIONS = 2
MIN_LIQUID_VOLUME_24H_USD = 10_000_000.0
MAX_LIQUID_COINS = 30
REQUEST_PACING_SECONDS = 0.12
NOTIONAL_USD = 1_000.0
LEVERAGE = 5.0
STARTING_EQUITY_USD = 1_000.0
TAKER_FEE_PER_SIDE = 0.00045
SLIPPAGE_PER_SIDE = 0.0005
TAKE_PROFIT_PCT = 0.022
STOP_LOSS_PCT = 0.013
TIME_STOP_SECONDS = 4 * 60 * 60
COOLDOWN_SECONDS = 15 * 60
MAX_SIGNAL_AGE_SECONDS = 90
REQUEST_TIMEOUT_SECONDS = 8

TRADE_FIELDS = (
    "trade_id", "coin", "side", "opened_utc", "closed_utc", "entry_bar_utc",
    "exit_bar_utc", "entry_price", "exit_price", "quantity", "notional_usd",
    "leverage", "gross_pnl_usd", "fee_cost_usd", "slippage_cost_usd",
    "total_cost_usd", "net_pnl_usd", "exit_reason",
)


def utc(seconds: int | float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


def candle_close_seconds(bar: dict) -> int:
    """Return the first second after the candle's inclusive close millisecond."""
    return (int(bar["T"]) + 1) // 1000


def ema_series(values: list[float], period: int = EMA_PERIOD) -> list[float]:
    if not values:
        return []
    factor = 2.0 / (period + 1)
    result = [float(values[0])]
    for value in values[1:]:
        result.append(float(value) * factor + result[-1] * (1.0 - factor))
    return result


def atr_pct_series(bars: list[dict], period: int = ATR_PERIOD) -> list[float]:
    if not bars:
        return []
    trs = [0.0]
    for i in range(1, len(bars)):
        h, l, pc = float(bars[i]["h"]), float(bars[i]["l"]), float(bars[i - 1]["c"])
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atrs = [0.0] * len(bars)
    if len(bars) > period:
        val = sum(trs[1:period + 1]) / period
        c0 = float(bars[period]["c"])
        atrs[period] = val / c0 if c0 > 0 else 0.0
        for i in range(period + 1, len(bars)):
            val = (val * (period - 1) + trs[i]) / period
            ci = float(bars[i]["c"])
            atrs[i] = val / ci if ci > 0 else 0.0
    return atrs


def btc_regime_flags(btc_bars: list[dict] | None) -> tuple[bool, bool]:
    """Return (allow_long, allow_short) based on BTC EMA20 trend and 15m (3-bar) momentum."""
    if not btc_bars or len(btc_bars) < max(EMA_FAST + 1, 5):
        return True, True
    closes = [float(b["c"]) for b in btc_bars]
    e20 = ema_series(closes, EMA_FAST)[-1]
    c = closes[-1]
    c_prev3 = closes[-4]
    if c <= 0 or c_prev3 <= 0:
        return True, True
    mom3 = (c - c_prev3) / c_prev3
    allow_long = (c >= e20) and (mom3 > -BTC_DUMP_3BAR_PCT)
    allow_short = (c <= e20) and (mom3 < BTC_DUMP_3BAR_PCT)
    return allow_long, allow_short


def entry_signal(
    bars: list[dict],
    *,
    allow_long: bool = True,
    allow_short: bool = True,
    max_ext_pct: float = MAX_EMA200_EXT_PCT,
) -> str | None:
    """EMA20/50/200 aligned trend pullback with trend-gap, ATR, extension, and BTC regime filters."""
    if len(bars) < MIN_CANDLES:
        return None
    closes = [float(bar["c"]) for bar in bars]
    e20 = ema_series(closes, EMA_FAST)[-1]
    e50 = ema_series(closes, EMA_PERIOD)[-1]
    e200 = ema_series(closes, EMA_SLOW)[-1]
    atrp = atr_pct_series(bars, ATR_PERIOD)[-1]
    if atrp <= 0 or atrp > MAX_ATR_PCT:
        return None
    current = bars[-1]
    o = float(current["o"])
    h = float(current["h"])
    l = float(current["l"])
    c = float(current["c"])
    if c <= 0 or e200 <= 0 or abs(e20 - e50) / c < MIN_TREND_GAP_PCT:
        return None
    if max_ext_pct > 0 and abs(c - e200) / e200 > max_ext_pct:
        return None
    if allow_long and e20 > e50 > e200 and l <= e20 and c > e20 and c > o:
        return "LONG"
    if allow_short and e20 < e50 < e200 and h >= e20 and c < e20 and c < o:
        return "SHORT"
    return None


def exit_trigger(position: dict, bar: dict, ema50: float | None = None) -> tuple[str, float] | None:
    """Return (reason, reference fill); if both brackets hit, assume the stop first."""
    side = 1 if position["side"] == "LONG" else -1
    open_price = float(bar["o"])
    high = float(bar["h"])
    low = float(bar["l"])
    close = float(bar["c"])
    stop = float(position["stop_price"])
    target = float(position["target_price"])

    if side == 1:
        if low <= stop:
            return "stop_loss", min(open_price, stop)
        if high >= target:
            return "take_profit", target
    else:
        if high >= stop:
            return "stop_loss", max(open_price, stop)
        if low <= target:
            return "take_profit", target

    if candle_close_seconds(bar) - int(position["opened_at"]) >= TIME_STOP_SECONDS:
        return "time_stop_4h", close
    return None


def new_state() -> dict:
    return {
        "balance_usd": STARTING_EQUITY_USD,
        "positions": {},
        "cooldown_until": {},
        "last_processed_bar_ms": {},
    }


def _used_margin(state: dict) -> float:
    return sum(float(row["notional_usd"]) / float(row["leverage"])
               for row in state["positions"].values())


def safe_max_leverage(coin_max_leverage: float | int, stop_loss_pct: float = STOP_LOSS_PCT) -> float:
    """Cap leverage so stop-loss stays safely inside liquidation (~70% margin buffer)."""
    sl_cap = max(1, int(0.70 / max(stop_loss_pct, 0.001)))
    return float(max(1, min(int(coin_max_leverage), sl_cap)))


def open_position(
    state: dict,
    coin: str,
    side: str,
    bar: dict,
    *,
    leverage: float = LEVERAGE,
    notional_usd: float = NOTIONAL_USD,
    max_positions: int = MAX_CONCURRENT_POSITIONS,
    stop_loss_pct: float = STOP_LOSS_PCT,
    take_profit_pct: float = TAKE_PROFIT_PCT,
) -> bool:
    if coin in state["positions"] or side not in ("LONG", "SHORT"):
        return False
    if len(state["positions"]) >= max_positions:
        return False
    lev = max(1.0, float(leverage))
    notional = round(float(notional_usd), 2)
    if notional < 11.0:
        return False
    margin = notional / lev
    if float(state["balance_usd"]) - _used_margin(state) < margin:
        return False
    entry = float(bar["c"])
    direction = 1 if side == "LONG" else -1
    close_time = candle_close_seconds(bar)
    state["positions"][coin] = {
        "side": side,
        "opened_at": close_time,
        "entry_bar_ms": int(bar["t"]),
        "entry_price": entry,
        "quantity": notional / entry,
        "notional_usd": notional,
        "leverage": lev,
        "stop_price": entry * (1.0 - direction * stop_loss_pct),
        "target_price": entry * (1.0 + direction * take_profit_pct),
    }
    return True


def close_position(state: dict, coin: str, bar: dict, reason: str, exit_price: float) -> dict:
    position = state["positions"].pop(coin)
    side = 1 if position["side"] == "LONG" else -1
    entry = float(position["entry_price"])
    exit_price = float(exit_price)
    quantity = float(position["quantity"])
    entry_notional = float(position["notional_usd"])
    exit_notional = quantity * exit_price
    gross = side * quantity * (exit_price - entry)
    fee_cost = (entry_notional + exit_notional) * TAKER_FEE_PER_SIDE
    slippage_cost = (entry_notional + exit_notional) * SLIPPAGE_PER_SIDE
    total_cost = fee_cost + slippage_cost
    net = gross - total_cost
    closed_at = candle_close_seconds(bar)
    state["balance_usd"] = float(state["balance_usd"]) + net
    state["cooldown_until"][coin] = closed_at + COOLDOWN_SECONDS
    return {
        "trade_id": f"{coin}:{position['entry_bar_ms']}:{int(bar['t'])}",
        "coin": coin,
        "side": position["side"],
        "opened_utc": utc(position["opened_at"]),
        "closed_utc": utc(closed_at),
        "entry_bar_utc": utc(int(position["entry_bar_ms"]) // 1000),
        "exit_bar_utc": utc(int(bar["t"]) // 1000),
        "entry_price": round(entry, 10),
        "exit_price": round(exit_price, 10),
        "quantity": round(quantity, 10),
        "notional_usd": round(entry_notional, 6),
        "leverage": float(position["leverage"]),
        "gross_pnl_usd": round(gross, 6),
        "fee_cost_usd": round(fee_cost, 6),
        "slippage_cost_usd": round(slippage_cost, 6),
        "total_cost_usd": round(total_cost, 6),
        "net_pnl_usd": round(net, 6),
        "exit_reason": reason,
    }


def process_symbol(
    state: dict,
    coin: str,
    bars: list[dict],
    now: int | float,
    *,
    leverage: float = LEVERAGE,
    notional_usd: float = NOTIONAL_USD,
    max_positions: int = MAX_CONCURRENT_POSITIONS,
    stop_loss_pct: float = STOP_LOSS_PCT,
    take_profit_pct: float = TAKE_PROFIT_PCT,
    allow_long: bool = True,
    allow_short: bool = True,
) -> tuple[str, list[dict]]:
    """Manage all unseen closed bars, but only open from the current fresh bar."""
    if len(bars) < MIN_CANDLES:
        return f"waiting: need {MIN_CANDLES} closed 5m candles", []
    ordered = sorted(bars, key=lambda bar: int(bar["t"]))
    close_values = [float(bar["c"]) for bar in ordered]
    emas = ema_series(close_values)
    last_seen = state["last_processed_bar_ms"].get(coin)
    new_indices = [i for i, bar in enumerate(ordered)
                   if last_seen is None or int(bar["t"]) > int(last_seen)]
    if not new_indices:
        latest = ordered[-1]
        age = float(now) - candle_close_seconds(latest)
        return f"waiting: no new 5m candle (age {max(0, int(age))}s)", []

    trades = []
    position = state["positions"].get(coin)
    for index in new_indices:
        bar = ordered[index]
        if position is not None:
            ema50 = emas[index] if index >= EMA_PERIOD - 1 else None
            decision = exit_trigger(position, bar, ema50)
            if decision is not None:
                reason, price = decision
                trades.append(close_position(state, coin, bar, reason, price))
                position = None
        state["last_processed_bar_ms"][coin] = int(bar["t"])

    latest = ordered[new_indices[-1]]
    age = float(now) - candle_close_seconds(latest)
    if age < -5:
        return f"waiting: future candle timestamp (age {int(age)}s)", trades
    if age > MAX_SIGNAL_AGE_SECONDS:
        return f"waiting: stale 5m candle (age {int(age)}s; limit {MAX_SIGNAL_AGE_SECONDS}s)", trades
    if coin in state["positions"]:
        return f"holding {state['positions'][coin]['side']}", trades
    if float(now) < float(state["cooldown_until"].get(coin, 0)):
        remaining = max(0, int(float(state["cooldown_until"][coin]) - float(now)))
        return f"waiting: cooldown ({remaining}s left)", trades

    signal = entry_signal(
        ordered[:new_indices[-1] + 1],
        allow_long=allow_long,
        allow_short=allow_short,
    )
    if signal is None:
        return "processed: no pullback setup", trades
    if len(state["positions"]) >= max_positions:
        return f"waiting: max {max_positions} open positions reached", trades
    if not open_position(
        state, coin, signal, latest,
        leverage=leverage, notional_usd=notional_usd, max_positions=max_positions,
        stop_loss_pct=stop_loss_pct, take_profit_pct=take_profit_pct,
    ):
        return "waiting: insufficient free margin", trades
    return f"opened {signal} paper position", trades


class HyperliquidPublicFeed:
    """Keyless public candle reader; it makes one request per coin per 5m cycle."""

    def __init__(self, timeout: float = REQUEST_TIMEOUT_SECONDS) -> None:
        self.timeout = timeout
        self.context = ssl.create_default_context()

    def fetch_liquid_universe(
        self,
        min_volume_usd: float = MIN_LIQUID_VOLUME_24H_USD,
        max_coins: int = MAX_LIQUID_COINS,
    ) -> list[tuple[str, float]]:
        """Return [(coin, max_leverage), ...] sorted by 24h volume desc."""
        request = urllib.request.Request(
            INFO_URL,
            data=json.dumps({"type": "metaAndAssetCtxs"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "fast10-local-paper/1"},
            method="POST",
        )
        with urllib.request.urlopen(request, context=self.context, timeout=self.timeout) as response:
            raw = json.load(response)
        if not isinstance(raw, list) or len(raw) < 2 or not isinstance(raw[0], dict):
            raise ValueError("unexpected metaAndAssetCtxs response")
        universe = raw[0].get("universe") or []
        ctxs = raw[1] if isinstance(raw[1], list) else []
        ranked: list[tuple[float, str, float]] = []
        for meta, ctx in zip(universe, ctxs):
            if not isinstance(meta, dict) or not isinstance(ctx, dict):
                continue
            if meta.get("isDelisted"):
                continue
            name = str(meta.get("name") or "").strip()
            if not name or ":" in name:
                continue
            try:
                vol = float(ctx.get("dayNtlVlm") or 0.0)
                max_lev = float(meta.get("maxLeverage") or LEVERAGE)
            except (TypeError, ValueError):
                continue
            if vol >= min_volume_usd and max_lev >= 1.0:
                ranked.append((vol, name, max_lev))
        ranked.sort(key=lambda item: item[0], reverse=True)
        return [(name, max_lev) for _, name, max_lev in ranked[:max_coins]]

    def fetch_closed(self, coin: str, requested_at_ms: int) -> list[dict]:
        expected_start = requested_at_ms // INTERVAL_MS * INTERVAL_MS - INTERVAL_MS
        payload = {
            "type": "candleSnapshot",
            "req": {
                "coin": coin,
                "interval": INTERVAL,
                "startTime": expected_start - CANDLE_COUNT * INTERVAL_MS,
                "endTime": requested_at_ms,
            },
        }
        request = urllib.request.Request(
            INFO_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "fast10-local-paper/1"},
            method="POST",
        )
        with urllib.request.urlopen(request, context=self.context, timeout=self.timeout) as response:
            raw = json.load(response)
        if not isinstance(raw, list):
            raise ValueError("unexpected candle response")

        bars = []
        seen = set()
        for row in raw:
            start_ms, close_ms = int(row["t"]), int(row["T"])
            if close_ms >= requested_at_ms or start_ms in seen:
                continue
            values = {name: float(row[name]) for name in ("o", "h", "l", "c", "v")}
            if (not all(math.isfinite(value) for value in values.values())
                    or min(values[name] for name in ("o", "h", "l", "c")) <= 0
                    or values["v"] < 0 or values["h"] < values["l"]):
                continue
            bars.append({"t": start_ms, "T": close_ms, **values})
            seen.add(start_ms)
        bars.sort(key=lambda bar: int(bar["t"]))
        if len(bars) < MIN_CANDLES or not bars or int(bars[-1]["t"]) != expected_start:
            raise ValueError("latest closed 5m candles unavailable")
        return bars


class PaperBook:
    """Persist local state and closed trades in an isolated SQLite database."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.db_path = directory / "paper.sqlite3"
        directory.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS trades (trade_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO state (id, payload) VALUES (1, ?)",
                       (json.dumps(new_state()),))
        self.export_csv()

    def load(self) -> dict:
        with sqlite3.connect(self.db_path) as db:
            row = db.execute("SELECT payload FROM state WHERE id=1").fetchone()
        state = json.loads(row[0])
        for key in ("balance_usd", "positions", "cooldown_until", "last_processed_bar_ms"):
            if key not in state:
                raise ValueError("paper state is incomplete")
        return state

    def commit(self, state: dict, trades: list[dict]) -> None:
        with sqlite3.connect(self.db_path) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE state SET payload=? WHERE id=1",
                       (json.dumps(state, allow_nan=False),))
            db.executemany(
                "INSERT OR IGNORE INTO trades (trade_id, payload) VALUES (?, ?)",
                [(row["trade_id"], json.dumps(row, allow_nan=False)) for row in trades],
            )
        self.export_csv()

    def export_csv(self) -> None:
        with sqlite3.connect(self.db_path) as db:
            rows = [json.loads(row[0]) for row in db.execute(
                "SELECT payload FROM trades ORDER BY rowid").fetchall()]
        with NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=self.directory,
                                delete=False) as output:
            temp_path = Path(output.name)
            writer = csv.DictWriter(output, fieldnames=TRADE_FIELDS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        try:
            temp_path.replace(self.directory / "trades.csv")
        finally:
            temp_path.unlink(missing_ok=True)

    def write_health(self, health: dict) -> None:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.directory,
                                delete=False) as output:
            temp_path = Path(output.name)
            json.dump(health, output, indent=2, allow_nan=False)
        try:
            temp_path.replace(self.directory / "health.json")
        finally:
            temp_path.unlink(missing_ok=True)


def safe_error(error: Exception) -> str:
    if isinstance(error, urllib.error.HTTPError):
        return f"http_{error.code}"
    if isinstance(error, urllib.error.URLError):
        return "network_error"
    return type(error).__name__


class TelegramNotifier:
    """Send live Local Paper open/close alerts to a paired private Telegram chat."""

    def __init__(self, token_file: Path, destination_file: Path, timeout: float = 8.0) -> None:
        self.token_file = token_file
        self.destination_file = destination_file
        self.timeout = timeout
        self.context = ssl.create_default_context()

    def _api(self, token: str, method: str, params: dict) -> dict | list:
        body = json.dumps(params).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/{method}",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, context=self.context, timeout=self.timeout) as resp:
            payload = json.load(resp)
        if not isinstance(payload, dict) or not payload.get("ok"):
            raise RuntimeError("telegram_api_error")
        return payload.get("result", {})

    def _resolve_chat_id(self, token: str) -> int | None:
        state: dict = {}
        if self.destination_file.is_file():
            try:
                loaded = json.loads(self.destination_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state = loaded
            except (OSError, ValueError):
                state = {}
        if "chat_id" in state:
            try:
                return int(state["chat_id"])
            except (TypeError, ValueError):
                pass
        updates = self._api(token, "getUpdates", {"limit": 20})
        if isinstance(updates, list):
            for upd in reversed(updates):
                msg = (upd.get("message") or {}) if isinstance(upd, dict) else {}
                chat = msg.get("chat") or {}
                if chat.get("type") == "private" and "id" in chat:
                    chat_id = int(chat["id"])
                    state["chat_id"] = chat_id
                    self.destination_file.parent.mkdir(parents=True, exist_ok=True)
                    self.destination_file.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
                    return chat_id
        return None

    def send(self, text: str) -> bool:
        try:
            token = self.token_file.read_text(encoding="utf-8").strip()
            if not token:
                return False
            chat_id = self._resolve_chat_id(token)
            if chat_id is None:
                return False
            self._api(token, "sendMessage", {"chat_id": chat_id, "text": text})
            return True
        except Exception:
            return False


def _fmt_signed_usd(val: float) -> str:
    return f"+${val:,.2f}" if val >= 0 else f"-${abs(val):,.2f}"


def run_cycle(
    book: PaperBook,
    feed: HyperliquidPublicFeed,
    notifier: TelegramNotifier | None = None,
    *,
    label: str = f"Local #6 {STRATEGY}",
    all_liquid_coins: bool = False,
    use_max_leverage: bool = False,
    margin_per_trade_usd: float | None = None,
    notional_usd: float = NOTIONAL_USD,
    max_positions: int = MAX_CONCURRENT_POSITIONS,
    stop_loss_pct: float = STOP_LOSS_PCT,
    take_profit_pct: float = TAKE_PROFIT_PCT,
) -> dict:
    state = book.load()
    statuses = {}
    market_errors = {}
    trades = []
    opened_events: list[tuple[str, dict]] = []

    coin_lev_map: dict[str, float] = {c: LEVERAGE for c in COINS}
    if all_liquid_coins:
        try:
            universe = feed.fetch_liquid_universe()
            if universe:
                coin_lev_map = {c: (safe_max_leverage(lv, stop_loss_pct) if use_max_leverage else LEVERAGE) for c, lv in universe}
        except (OSError, ValueError, TypeError) as error:
            market_errors["_universe"] = safe_error(error)
    # Always include any currently open positions so they keep being managed.
    for open_coin, open_pos in state["positions"].items():
        coin_lev_map.setdefault(open_coin, float(open_pos.get("leverage", LEVERAGE)))

    # Fetch BTC closed bars first for market-wide BTC Regime Gate (reused when scanning BTC).
    btc_bars_cache: list[dict] | None = None
    try:
        btc_bars_cache = feed.fetch_closed("BTC", int(time.time() * 1000))
    except (OSError, ValueError, TypeError, ArithmeticError, KeyError, IndexError):
        btc_bars_cache = None
    allow_long, allow_short = btc_regime_flags(btc_bars_cache)

    for idx, (coin, coin_lev) in enumerate(coin_lev_map.items()):
        if all_liquid_coins and idx > 0:
            time.sleep(REQUEST_PACING_SECONDS)
        requested_at_ms = int(time.time() * 1000)
        had_pos = coin in state["positions"]
        coin_notional = (
            round(float(margin_per_trade_usd) * coin_lev, 2)
            if margin_per_trade_usd is not None and margin_per_trade_usd > 0
            else float(notional_usd)
        )
        try:
            bars = btc_bars_cache if (coin == "BTC" and btc_bars_cache is not None) else feed.fetch_closed(coin, requested_at_ms)
            status, closed_trades = process_symbol(
                state, coin, bars, time.time(),
                leverage=coin_lev,
                notional_usd=coin_notional,
                max_positions=max_positions,
                stop_loss_pct=stop_loss_pct,
                take_profit_pct=take_profit_pct,
                allow_long=allow_long,
                allow_short=allow_short,
            )
            statuses[coin] = {
                "status": status,
                "last_closed_bar_utc": utc(candle_close_seconds(bars[-1])),
                "age_seconds": max(0, int(time.time() - candle_close_seconds(bars[-1]))),
                "position": state["positions"].get(coin),
            }
            trades.extend(closed_trades)
            if not had_pos and coin in state["positions"]:
                opened_events.append((coin, dict(state["positions"][coin])))
        except (OSError, ValueError, TypeError, ArithmeticError, KeyError, IndexError) as error:
            market_errors[coin] = safe_error(error)
            statuses[coin] = {"status": "waiting: market data unavailable",
                              "position": state["positions"].get(coin)}
    book.commit(state, trades)
    if notifier is not None:
        for t in trades:
            msg = (
                f"[{label}] CLOSE {t['coin']} {t['side']}\n"
                f"${float(t['notional_usd']):,.0f} @{float(t['leverage']):g}x | "
                f"{float(t['entry_price']):g}→{float(t['exit_price']):g}\n"
                f"Net {_fmt_signed_usd(float(t['net_pnl_usd']))} ({t['exit_reason']}) | "
                f"Balance ${float(state['balance_usd']):,.2f}"
            )
            notifier.send(msg)
        for coin, pos in opened_events:
            msg = (
                f"[{label}] OPEN {coin} {pos['side']}\n"
                f"${float(pos['notional_usd']):,.0f} @{float(pos['leverage']):g}x | "
                f"Entry {float(pos['entry_price']):g}\n"
                f"SL {float(pos['stop_price']):g} (-{stop_loss_pct*100:.2g}%) | "
                f"TP {float(pos['target_price']):g} (+{take_profit_pct*100:.2g}%)"
            )
            notifier.send(msg)
    health = {
        "updated_utc": utc(time.time()),
        "mode": "LOCAL_PAPER",
        "label": label,
        "strategy": STRATEGY,
        "interval": INTERVAL,
        "universe_size": len(coin_lev_map),
        "use_max_leverage": use_max_leverage,
        "margin_per_trade_usd": margin_per_trade_usd,
        "notional_usd": notional_usd,
        "leverage": "max" if use_max_leverage else LEVERAGE,
        "btc_regime": {"allow_long": allow_long, "allow_short": allow_short},
        "starting_equity_usd": STARTING_EQUITY_USD,
        "balance_usd": round(float(state["balance_usd"]), 6),
        "market_errors": market_errors,
        "coins": statuses,
        "closed_trades_this_cycle": len(trades),
    }
    book.write_health(health)
    active_count = len(state["positions"])
    print(
        f"{health['updated_utc']} {label} cycle: scanned={len(coin_lev_map)} "
        f"open={active_count} closed={len(trades)} errors={len(market_errors)}",
        flush=True,
    )
    return health


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("logs/fast10_local_paper"))
    parser.add_argument("--once", action="store_true", help="Run one public-data cycle and exit")
    parser.add_argument("--label", default=f"Local #6 {STRATEGY}")
    parser.add_argument("--all-liquid-coins", action="store_true", help="Scan all Hyperliquid coins with >= $10M 24h vol")
    parser.add_argument("--use-max-leverage", action="store_true", help="Use each coin's safe max leverage")
    parser.add_argument("--margin-per-trade", type=float, default=None, help="Fixed margin USD per trade (notional = margin * leverage)")
    parser.add_argument("--notional-usd", type=float, default=NOTIONAL_USD)
    parser.add_argument("--max-positions", type=int, default=MAX_CONCURRENT_POSITIONS)
    parser.add_argument("--tp-pct", type=float, default=TAKE_PROFIT_PCT)
    parser.add_argument("--sl-pct", type=float, default=STOP_LOSS_PCT)
    parser.add_argument("--telegram-token-file", type=Path, default=None)
    parser.add_argument("--telegram-destination", type=Path, default=None)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    notifier = (
        TelegramNotifier(args.telegram_token_file, args.telegram_destination)
        if args.telegram_token_file and args.telegram_destination
        else None
    )
    with (args.output / ".runner.lock").open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("fast10 Local Paper runner is already active")
        print(f"starting {args.label} in LOCAL_PAPER; output={args.output.resolve()}", flush=True)
        book = PaperBook(args.output)
        feed = HyperliquidPublicFeed()
        while True:
            try:
                run_cycle(
                    book, feed, notifier=notifier,
                    label=args.label,
                    all_liquid_coins=args.all_liquid_coins,
                    use_max_leverage=args.use_max_leverage,
                    margin_per_trade_usd=args.margin_per_trade,
                    notional_usd=args.notional_usd,
                    max_positions=args.max_positions,
                    stop_loss_pct=args.sl_pct,
                    take_profit_pct=args.tp_pct,
                )
            except (OSError, ValueError, TypeError, ArithmeticError, sqlite3.Error) as error:
                print(f"cycle error: {safe_error(error)}", flush=True)
            if args.once:
                return 0
            now = time.time()
            next_bar_boundary = (int(now) // INTERVAL_SECONDS + 1) * INTERVAL_SECONDS + 1
            time.sleep(max(1.0, next_bar_boundary - now))


if __name__ == "__main__":
    raise SystemExit(main())

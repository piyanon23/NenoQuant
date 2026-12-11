"""Isolated live-account combo runner for I05 + J01 + F01 on Privyn.

Strictly locked to the single user-approved live agent (`อีโตโย่พาซิ่ง`) and
reuses the exact Arena 100 evaluators:
  - I05 BTC VWAP Scalp (BTC 5m, 15x, 80% margin, SL 0.9% / TP 1.4%, breakeven at +0.6%, max hold 2h)
  - J01 Regime Switch 15m (10 coins 15m, 10x, 80% margin, initial SL 1.3% / TP 2.2%, max hold 5h)
  - F01 ZScore VWAP 2.0 (10 coins 15m, 10x, 80% margin, SL 1.1% / TP 1.6%, max hold 3h)
Strictly holds at most 1 open position at a time (first valid signal wins).
"""
from __future__ import annotations

import argparse
import csv
import fcntl
import json
import os
import signal
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from typing import Any, Callable, Protocol

from autotrader.hl_ws_price import HyperliquidPriceStream
from autotrader.live_settings import get_active_preset
from autotrader.arena100_strategies import (
    CORE_10_COINS,
    SPECS,
    compute_indicators,
    ema_series,
    evaluate_signal,
)
from autotrader.local_arena100 import _post_info, fetch_closed_candles, fetch_derivatives
from autotrader.mcp_client import PrivynHttpMcpClient, _load_dotenv
from autotrader.privyn_paper_suite import (
    REPORT_BOT_USERNAME,
    REPORT_DESTINATION_FILE,
    TelegramGateway,
    choose_leverage,
    matched_close_trade,
    response_confirmed,
)
from autotrader.schemas import AccountState, MarketDetail, Position

EXPECTED_MODE = "real"
EXPECTED_AGENT_NAME = "อีโตโย่พาซิ่ง"
STRATEGY_ID = "I05+J01+F01"
STRATEGY_LABEL = "Live Combo I05+J01+F01"
TARGET_COIN = "BTC"

# Shared risk rules (approved by user: 1 position max, 80% margin)
MARGIN_FRACTION = 0.80
COOLDOWN_SECONDS = 900
MIN_EQUITY_FLOOR_USD = 2.50
FLOOR_CONFIRM_POLLS = 2
SIGNAL_WINDOW_SECONDS = 240
DEFAULT_POLL_SECONDS = 30

# Per-strategy parameters (backward-compatible constants kept for tests)
STOP_LOSS_PCT = 0.9
TAKE_PROFIT_PCT = 1.4
TARGET_LEVERAGE = 15
MAX_HOLD_SECONDS = 7200
BAR_SECONDS = 300
BAR_SECONDS_15M = 900

STRATEGY_PARAMS: dict[str, dict[str, Any]] = {
    "I05": {
        "label": "I05 BTC VWAP Scalp",
        "interval": "5m",
        "bar_seconds": 300,
        "coins": ("BTC",),
        "target_leverage": 15,
        "stop_loss_pct": 0.9,
        "take_profit_pct": 1.4,
        "breakeven_trigger_pct": 0.6,
        "max_hold_seconds": 7200,
        "exit_mode": "fixed",
    },
    "J01": {
        "label": "J01 Regime Switch 15m",
        "interval": "15m",
        "bar_seconds": 900,
        "coins": tuple(CORE_10_COINS),
        "target_leverage": 10,
        "stop_loss_pct": 1.3,
        "take_profit_pct": 2.2,
        "max_hold_seconds": 18000,
        "exit_mode": "breakeven",
        "be_trigger_pct": 1.3,
        "be_lock_sl_pct": 0.5,
        "target_step_pct": 0.6,
        "target_cap_pct": 4.0,
        "breakout_lookback": 4,
    },
    "F01": {
        "label": "F01 ZScore VWAP 2.0",
        "interval": "15m",
        "bar_seconds": 900,
        "coins": tuple(CORE_10_COINS),
        "target_leverage": 10,
        "stop_loss_pct": 1.1,
        "take_profit_pct": 1.6,
        "max_hold_seconds": 10800,
        "exit_mode": "fixed",
    },
    "B05": {
        "label": "B05 Basis Premium Fade",
        "interval": "15m",
        "bar_seconds": 900,
        "coins": tuple(CORE_10_COINS),
        "target_leverage": 10,
        "stop_loss_pct": 1.1,
        "take_profit_pct": 1.8,
        "max_hold_seconds": 14400,
        "exit_mode": "fixed",
    },
}

VAULT_DIR = Path(
    "/Users/piya/Library/Application Support/OpenBot/agent-api-keys/.vault/"
    "agent-99922666-fea7-40e7-9a37-89da762f3e31"
)
LIVE_TOKEN_FILE = VAULT_DIR / "PRIVYN_NEW_MCP_TOKEN"
REPORT_TOKEN_FILE = VAULT_DIR / "REPORTNENO_TELEGRAM_BOT_TOKEN"
DEFAULT_OUTPUT_DIR = Path("logs/privyn_live_i05")

CSV_FIELDS = (
    "timestamp_utc",
    "event",
    "status",
    "signal_id",
    "coin",
    "side",
    "leverage",
    "size_usd",
    "entry_px",
    "exit_px",
    "stop_loss_pct",
    "take_profit_pct",
    "pnl_usd",
    "equity_usd",
    "reason",
)


class LiveRunnerError(RuntimeError):
    """Raised when live runner preflight or identity verification fails."""


class UncertainLiveWrite(LiveRunnerError):
    """Raised when a live write outcome is uncertain; never blindly retry."""


class LiveClient(Protocol):
    def get_account(self) -> AccountState: ...
    def get_market(self, coin: str) -> MarketDetail: ...
    def open_position(self, **kwargs: Any) -> dict[str, Any]: ...
    def close_position(self, **kwargs: Any) -> dict[str, Any]: ...
    def set_protection(self, **kwargs: Any) -> dict[str, Any]: ...


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_iso(stamp: float | int | datetime | None = None) -> str:
    if stamp is None:
        return utc_now().isoformat()
    if isinstance(stamp, datetime):
        return stamp.astimezone(timezone.utc).isoformat()
    return datetime.fromtimestamp(float(stamp), tz=timezone.utc).isoformat()


def validate_live_account(account: AccountState) -> None:
    if account.mode != EXPECTED_MODE:
        raise LiveRunnerError(
            f"refusing account mode={account.mode!r}; expected {EXPECTED_MODE!r}"
        )
    if account.agent.name != EXPECTED_AGENT_NAME:
        raise LiveRunnerError(
            f"refusing agent={account.agent.name!r}; expected {EXPECTED_AGENT_NAME!r}"
        )


class LockedLiveMcpClient(PrivynHttpMcpClient):
    """Privyn MCP client locked strictly to the approved live agent."""

    def __init__(self, *, url: str, token: str, timeout_sec: float = 25.0):
        if not url.strip() or not token.strip():
            raise LiveRunnerError("missing live Privyn MCP URL or token")
        super().__init__(url=url.strip(), token=token.strip(), dry_run=False, timeout_sec=timeout_sec)

    def get_account(self) -> AccountState:
        account = super().get_account()
        validate_live_account(account)
        return account

    def open_position(self, **kwargs: Any) -> dict[str, Any]:
        self.get_account()
        return super().open_position(**kwargs)

    def close_position(self, **kwargs: Any) -> dict[str, Any]:
        self.get_account()
        return super().close_position(**kwargs)

    def set_protection(self, **kwargs: Any) -> dict[str, Any]:
        self.get_account()
        return super().set_protection(**kwargs)


@dataclass(frozen=True)
class LiveSignal:
    signal_id: str
    coin: str
    side: str
    bar_open_ms: int
    price: float
    stop_loss_pct: float
    take_profit_pct: float
    reason: str
    strategy_id: str = "I05"
    target_leverage: int = TARGET_LEVERAGE
    max_hold_seconds: int = MAX_HOLD_SECONDS
    exit_mode: str = "fixed"


def _btc_gate_from_bars(bars: list[dict[str, Any]] | None) -> tuple[bool, bool]:
    if not bars or len(bars) < 55:
        return True, True
    closes = [float(b["c"]) for b in bars]
    e50 = ema_series(closes, 50)[-1]
    return closes[-1] >= e50, closes[-1] <= e50


def evaluate_i05_signal(
    now_ts: int,
    *,
    candle_fetcher: Callable[[str, str, float], list[dict[str, Any]]] = fetch_closed_candles,
) -> LiveSignal | None:
    """Evaluate exact Arena 100 I05 BTC VWAP Scalp on closed 5m BTC candles."""
    specs = {s.sid: s for s in SPECS}
    spec = specs["I05"]
    cfg = STRATEGY_PARAMS["I05"]
    btc_5m = candle_fetcher("BTC", "5m", float(now_ts))
    if len(btc_5m) < 205:
        return None
    ctx = {
        "bars": {"5m": {"BTC": btc_5m}, "15m": {}, "1h": {}},
        "ind": {"5m": {"BTC": compute_indicators(btc_5m)}, "15m": {}, "1h": {}},
        "btc_gate": {"5m": _btc_gate_from_bars(btc_5m), "15m": (True, True), "1h": (True, True)},
        "deriv": {},
        "rs_ranks": {},
    }
    raw_side = evaluate_signal(spec, "BTC", ctx)
    if raw_side not in ("LONG", "SHORT"):
        return None
    side = raw_side.lower()
    stamp = int(btc_5m[-1]["t"])
    px = float(btc_5m[-1]["c"])
    return LiveSignal(
        signal_id=f"I05:BTC:{stamp}:{side}",
        coin="BTC",
        side=side,
        bar_open_ms=stamp,
        price=px,
        stop_loss_pct=float(cfg["stop_loss_pct"]),
        take_profit_pct=float(cfg["take_profit_pct"]),
        reason="I05 BTC VWAP Scalp 5m live signal",
        strategy_id="I05",
        target_leverage=int(cfg["target_leverage"]),
        max_hold_seconds=int(cfg["max_hold_seconds"]),
        exit_mode=str(cfg["exit_mode"]),
    )


def _evaluate_15m_signal(
    strategy_id: str,
    now_ts: int,
    *,
    candle_fetcher: Callable[[str, str, float], list[dict[str, Any]]] = fetch_closed_candles,
    sleep_fn: Callable[[float], None] = time.sleep,
    deriv: dict[str, dict[str, Any]] | None = None,
) -> LiveSignal | None:
    """Evaluate an Arena 100 15m strategy across CORE_10_COINS."""
    specs = {s.sid: s for s in SPECS}
    spec = specs[strategy_id]
    cfg = STRATEGY_PARAMS[strategy_id]
    bars_15m: dict[str, list[dict[str, Any]]] = {}
    ind_15m: dict[str, dict[str, Any]] = {}
    for coin in cfg["coins"]:
        try:
            b15 = candle_fetcher(coin, "15m", float(now_ts))
            if len(b15) >= 205:
                bars_15m[coin] = b15
                ind_15m[coin] = compute_indicators(b15)
        except Exception:
            continue
        sleep_fn(0.05)
    if not bars_15m:
        return None
    ctx = {
        "bars": {"5m": {}, "15m": bars_15m, "1h": {}},
        "ind": {"5m": {}, "15m": ind_15m, "1h": {}},
        "btc_gate": {"5m": (True, True), "15m": _btc_gate_from_bars(bars_15m.get("BTC")), "1h": (True, True)},
        "deriv": deriv or {},
        "rs_ranks": {},
    }
    for coin in cfg["coins"]:
        if coin not in bars_15m:
            continue
        raw_side = evaluate_signal(spec, coin, ctx)
        if raw_side not in ("LONG", "SHORT"):
            continue
        side = raw_side.lower()
        stamp = int(bars_15m[coin][-1]["t"])
        px = float(bars_15m[coin][-1]["c"])
        return LiveSignal(
            signal_id=f"{strategy_id}:{coin}:{stamp}:{side}",
            coin=coin,
            side=side,
            bar_open_ms=stamp,
            price=px,
            stop_loss_pct=float(cfg["stop_loss_pct"]),
            take_profit_pct=float(cfg["take_profit_pct"]),
            reason=f"{cfg['label']} {coin} live signal",
            strategy_id=strategy_id,
            target_leverage=int(cfg["target_leverage"]),
            max_hold_seconds=int(cfg["max_hold_seconds"]),
            exit_mode=str(cfg["exit_mode"]),
        )
    return None


def evaluate_j01_signal(
    now_ts: int,
    *,
    candle_fetcher: Callable[[str, str, float], list[dict[str, Any]]] = fetch_closed_candles,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> LiveSignal | None:
    """Evaluate exact Arena 100 J01 Regime Switch 15m across CORE_10_COINS."""
    return _evaluate_15m_signal("J01", now_ts, candle_fetcher=candle_fetcher, sleep_fn=sleep_fn)


def evaluate_f01_signal(
    now_ts: int,
    *,
    candle_fetcher: Callable[[str, str, float], list[dict[str, Any]]] = fetch_closed_candles,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> LiveSignal | None:
    """Evaluate exact Arena 100 F01 ZScore VWAP 2.0 across CORE_10_COINS."""
    return _evaluate_15m_signal("F01", now_ts, candle_fetcher=candle_fetcher, sleep_fn=sleep_fn)


def evaluate_b05_signal(
    now_ts: int,
    *,
    candle_fetcher: Callable[[str, str, float], list[dict[str, Any]]] = fetch_closed_candles,
    sleep_fn: Callable[[float], None] = time.sleep,
    deriv_fetcher: Callable[[dict[str, float]], tuple[dict[str, dict[str, Any]], dict[str, float]]] = fetch_derivatives,
) -> LiveSignal | None:
    """Evaluate exact Arena 100 B05 Basis Premium Fade across CORE_10_COINS."""
    try:
        deriv, _ = deriv_fetcher({})
    except Exception:
        return None
    if not deriv:
        return None
    return _evaluate_15m_signal("B05", now_ts, candle_fetcher=candle_fetcher, sleep_fn=sleep_fn, deriv=deriv)


def compute_live_order_params(
    account: AccountState,
    market: MarketDetail,
    *,
    target_leverage: int = TARGET_LEVERAGE,
    margin_fraction: float = MARGIN_FRACTION,
    stop_loss_pct: float = STOP_LOSS_PCT,
    min_equity_floor: float = MIN_EQUITY_FLOOR_USD,
) -> tuple[int, float] | tuple[None, str]:
    """Compute safe (leverage, size_usd) for the live $10 account."""
    if account.equityUsd < min_equity_floor:
        return None, f"equity ${account.equityUsd:.2f} below safety floor ${min_equity_floor:.2f}"
    if account.freeMarginUsd <= 0:
        return None, "no free margin available"
    lev = choose_leverage(
        account,
        market,
        stop_loss_pct,
        max_leverage=target_leverage,
    )
    if lev is None or lev < 1:
        return None, "no leverage satisfies market SL rules"
    usable_margin = min(
        account.freeMarginUsd * margin_fraction,
        account.agent.maxTradeMarginUsd,
    )
    size_usd = round(usable_margin * lev, 2)
    min_order = max(float(account.rules.minOrderUsd or 11.0), 11.0)
    if size_usd < min_order:
        max_safe_size = round(min(account.freeMarginUsd * 0.85, account.agent.maxTradeMarginUsd) * lev, 2)
        if max_safe_size >= min_order:
            size_usd = min_order
        else:
            return None, f"size ${size_usd:.2f} below minOrderUsd ${min_order:.2f}"
    return int(lev), float(size_usd)


def _protection_prices(position: Position) -> tuple[tuple[float, ...], tuple[float, ...]]:
    """Read stop and target prices, including split targets."""
    orders = (position.model_extra or {}).get("protection")
    if not isinstance(orders, list):
        stop = (position.stopLossPx,) if position.stopLossPx is not None else ()
        target = (position.takeProfitPx,) if position.takeProfitPx is not None else ()
        return stop, target

    stops: list[float] = []
    targets: list[float] = []
    for order in orders:
        if not isinstance(order, dict):
            continue
        kind = order.get("kind")
        if kind not in ("sl", "stop_loss", "tp", "take_profit"):
            continue
        try:
            price = float(order["price"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return (), ()
        if not isfinite(price) or price <= 0:
            return (), ()
        (stops if kind in ("sl", "stop_loss") else targets).append(price)
    return tuple(sorted(stops)), tuple(sorted(targets))


def _single_protection_prices(position: Position) -> tuple[float | None, float | None]:
    stops, targets = _protection_prices(position)
    return (stops[0] if len(stops) == 1 else None,
            targets[0] if len(targets) == 1 else None)


def fetch_mid_price(coin: str) -> float:
    prices = _post_info({"type": "allMids"})
    return float(prices[coin]) if isinstance(prices, dict) and coin in prices else 0.0


class LiveI05Runner:
    def __init__(
        self,
        client: LiveClient,
        *,
        output_dir: Path = DEFAULT_OUTPUT_DIR,
        notifier: TelegramGateway | None = None,
        candle_fetcher: Callable[[str, str, float], list[dict[str, Any]]] = fetch_closed_candles,
        mid_price_fetcher: Callable[[str], float] = fetch_mid_price,
        wall_time: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
        poll_seconds: int = DEFAULT_POLL_SECONDS,
        price_stream: HyperliquidPriceStream | None = None,
    ):
        self.client = client
        self.output_dir = output_dir
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.output_dir / "state.json"
        self.csv_path = self.output_dir / "trades.csv"
        self.notifier = notifier
        self.candle_fetcher = candle_fetcher
        self.mid_price_fetcher = mid_price_fetcher
        self.wall_time = wall_time
        self.sleep_fn = sleep_fn
        self.poll_seconds = poll_seconds
        self.price_stream = price_stream
        self.state: dict[str, Any] = self._load_state()
        self._stop = False
        self._floor_streak = 0

    def _get_live_price(self, coin: str) -> float:
        if self.price_stream is not None:
            ws_px = self.price_stream.get_price(coin)
            if ws_px is not None and isfinite(ws_px) and ws_px > 0:
                return ws_px
        return self.mid_price_fetcher(coin)

    def _load_state(self) -> dict[str, Any]:
        default: dict[str, Any] = {
            "strategy": STRATEGY_ID,
            "agent_name": EXPECTED_AGENT_NAME,
            "started_utc": utc_iso(),
            "last_5m_slot": 0,
            "last_15m_slot": 0,
            "last_close_ts": 0,
            "seen_signals": [],
            "open_position": None,
            "floor_alerted": False,
            "cycles": 0,
            "last_equity_usd": 0.0,
            "last_poll_utc": "",
        }
        if not self.state_path.is_file():
            return default
        try:
            loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                default.update(loaded)
        except (OSError, ValueError):
            pass
        default["strategy"] = STRATEGY_ID
        return default

    def _save_state(self) -> None:
        seen = list(self.state.get("seen_signals", []))
        if len(seen) > 200:
            self.state["seen_signals"] = seen[-200:]
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)

    def _append_csv(self, *, event: str, status: str, **fields: Any) -> None:
        exists = self.csv_path.is_file()
        row = {k: "" for k in CSV_FIELDS}
        row["timestamp_utc"] = utc_iso(self.wall_time())
        row["event"] = event
        row["status"] = status
        for key, val in fields.items():
            if key in row and val is not None:
                row[key] = val
        with self.csv_path.open("a", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            if not exists:
                writer.writeheader()
            writer.writerow(row)

    def _notify(self, text: str) -> None:
        if self.notifier is None:
            return
        try:
            self.notifier.send_confirmed(text)
        except Exception:
            pass

    def preflight(self, *, retries: int = 6) -> dict[str, Any]:
        last_err: Exception | None = None
        account: AccountState | None = None
        market: MarketDetail | None = None
        for attempt in range(max(1, retries)):
            try:
                account = self.client.get_account()
                validate_live_account(account)
                market = self.client.get_market("BTC")
                break
            except LiveRunnerError:
                raise
            except Exception as exc:
                last_err = exc
                if attempt + 1 < retries:
                    self.sleep_fn(6.0)
        if account is None or market is None:
            raise LiveRunnerError(f"preflight failed after retries: {last_err}")
        if market.coin != "BTC" or not isfinite(market.price) or market.price <= 0:
            raise LiveRunnerError("BTC market data unavailable")
        lev_i05, size_i05 = compute_live_order_params(
            account, market,
            target_leverage=int(STRATEGY_PARAMS["I05"]["target_leverage"]),
            stop_loss_pct=float(STRATEGY_PARAMS["I05"]["stop_loss_pct"]),
        )
        if lev_i05 is None:
            raise LiveRunnerError(f"I05 order sizing preflight failed: {size_i05}")
        lev_j01, size_j01 = compute_live_order_params(
            account, market,
            target_leverage=int(STRATEGY_PARAMS["J01"]["target_leverage"]),
            stop_loss_pct=float(STRATEGY_PARAMS["J01"]["stop_loss_pct"]),
        )
        if lev_j01 is None:
            raise LiveRunnerError(f"J01 order sizing preflight failed: {size_j01}")
        lev_f01, size_f01 = compute_live_order_params(
            account, market,
            target_leverage=int(STRATEGY_PARAMS["F01"]["target_leverage"]),
            stop_loss_pct=float(STRATEGY_PARAMS["F01"]["stop_loss_pct"]),
        )
        if lev_f01 is None:
            raise LiveRunnerError(f"F01 order sizing preflight failed: {size_f01}")

        if account.positions and self.state.get("open_position") is None:
            pos = account.positions[0]
            self.state["open_position"] = self._build_adopted_position(pos, int(self.wall_time()))
        self.state["last_equity_usd"] = account.equityUsd
        self._save_state()
        return {
            "status": "ready",
            "mode": account.mode,
            "agent": account.agent.name,
            "strategies": ["I05", "J01", "F01"],
            "equity_usd": account.equityUsd,
            "free_margin_usd": account.freeMarginUsd,
            "btc_price": market.price,
            "planned_leverage": lev_i05,
            "planned_size_usd": size_i05,
            "j01_planned_leverage": lev_j01,
            "j01_planned_size_usd": size_j01,
            "f01_planned_leverage": lev_f01,
            "f01_planned_size_usd": size_f01,
            "margin_fraction": MARGIN_FRACTION,
            "open_positions": len(account.positions),
        }

    def _reconcile_open(self, account: AccountState, now_ts: int) -> Position | None:
        tracked = self.state.get("open_position")
        active_pos: Position | None = None
        if tracked is not None:
            active_pos = next((p for p in account.positions if p.coin == tracked.get("coin")), None)
        if active_pos is None and account.positions:
            active_pos = account.positions[0]

        if tracked is not None and active_pos is None:
            strat = str(tracked.get("strategy_id") or "LIVE")
            coin = str(tracked.get("coin") or TARGET_COIN)
            opened_row = {
                "coin": coin,
                "side": tracked.get("side", ""),
                "timestamp_utc": utc_iso(tracked.get("opened_ts", now_ts)),
            }
            trade = matched_close_trade(opened_row, account)
            pnl = getattr(trade, "pnlUsd", None) if trade is not None else None
            exit_px = getattr(trade, "exitPx", None) if trade is not None else None
            close_reason = getattr(trade, "closeReason", None) or "SL/TP closed"
            self._append_csv(
                event="close",
                status="auto_closed",
                signal_id=tracked.get("signal_id", ""),
                coin=coin,
                side=tracked.get("side", ""),
                leverage=tracked.get("leverage", ""),
                size_usd=tracked.get("size_usd", ""),
                entry_px=tracked.get("entry_px", ""),
                exit_px=exit_px,
                pnl_usd=pnl,
                equity_usd=account.equityUsd,
                reason=f"[{strat}] {close_reason}",
            )
            pnl_str = f"{pnl:+.2f} USD" if isinstance(pnl, (int, float)) else "N/A"
            self._notify(
                f"[LIVE 💰 {EXPECTED_AGENT_NAME} | {strat}] CLOSED {coin} "
                f"{str(tracked.get('side', '')).upper()}\n"
                f"Reason: {close_reason} | P/L: {pnl_str}\n"
                f"Equity: ${account.equityUsd:.2f}"
            )
            self.state["open_position"] = None
            is_loss = (pnl < 0) if isinstance(pnl, (int, float)) else True
            self.state["last_close_ts"] = now_ts if is_loss else 0
            self._save_state()
            return None

        if active_pos is not None and tracked is None:
            self.state["open_position"] = self._build_adopted_position(active_pos, now_ts)
            self._save_state()
        return active_pos

    def _build_adopted_position(self, pos: Position, now_ts: int) -> dict[str, Any]:
        seen = self.state.get("seen_signals") or []
        matched_strat: str | None = None
        matched_sig: str | None = None
        for sig_id in reversed(seen):
            parts = str(sig_id).split(":")
            if len(parts) == 4:
                strat, coin, _bar_ms, side = parts
                if strat in STRATEGY_PARAMS and coin == pos.coin and side == pos.side:
                    matched_strat = strat
                    matched_sig = str(sig_id)
                    break

        if matched_strat is not None:
            cfg = STRATEGY_PARAMS[matched_strat]
            return {
                "strategy_id": matched_strat,
                "coin": pos.coin,
                "side": pos.side,
                "entry_px": pos.entryPx,
                "size_usd": pos.sizeUsd,
                "leverage": pos.leverage,
                "opened_ts": now_ts,
                "max_hold_seconds": int(cfg["max_hold_seconds"]),
                "exit_mode": str(cfg["exit_mode"]),
                "be_done": False,
                "signal_id": matched_sig or "adopted",
            }

        fallback_max_hold = (
            int(STRATEGY_PARAMS["J01"]["max_hold_seconds"])
            if (pos.coin != TARGET_COIN or pos.leverage <= 10)
            else MAX_HOLD_SECONDS
        )
        return {
            "strategy_id": "adopted",
            "coin": pos.coin,
            "side": pos.side,
            "entry_px": pos.entryPx,
            "size_usd": pos.sizeUsd,
            "leverage": pos.leverage,
            "opened_ts": now_ts,
            "max_hold_seconds": fallback_max_hold,
            "exit_mode": "fixed",
            "be_done": False,
            "signal_id": "adopted",
        }

    def _manage_i05_breakeven(self, pos: Position, account: AccountState) -> None:
        tracked = self.state.get("open_position")
        if not tracked or tracked.get("strategy_id") != "I05" or tracked.get("i05_stop_requested"):
            return
        entry = pos.entryPx
        if (pos.coin != TARGET_COIN or tracked.get("coin") != pos.coin
                or tracked.get("side") != pos.side or tracked.get("entry_px") != entry
                or not isfinite(entry) or entry <= 0):
            return
        stops, targets = _protection_prices(pos)
        if len(stops) != 1 or not isfinite(stops[0]) or stops[0] <= 0:
            return
        direction = 1 if pos.side == "long" else -1
        if direction * (entry - stops[0]) <= 0:
            return

        price = self._get_live_price(pos.coin)
        if not isfinite(price) or price <= 0:
            return
        move_pct = direction * (price - entry) / entry * 100
        trigger_pct = float(STRATEGY_PARAMS["I05"]["breakeven_trigger_pct"])
        if move_pct + 1e-9 < trigger_pct:
            return
        # The MCP takes distance from the current price, while the stop should
        # land near entry. Send only SL so Privyn retains any attached TPs.
        stop_pct = round(direction * (price - entry) / price * 100, 4)
        if not account.rules.stopLossPct.min <= stop_pct <= account.rules.stopLossPct.max:
            return
        market = self.client.get_market(pos.coin)
        stop_limit = market.max_sl_for_leverage(pos.leverage)
        if market.coin != pos.coin or (stop_limit is not None and stop_pct > stop_limit):
            return

        tracked["i05_stop_requested"] = True
        self._save_state()
        status = "i05_stop_uncertain"
        actual_stop = None
        try:
            result = self.client.set_protection(
                coin=pos.coin, stop_loss_pct=stop_pct, reason=f"I05 breakeven SL near {entry:.8g}",
            )
            if not response_confirmed(result):
                status = "i05_stop_refused"
            else:
                after = self.client.get_account()
                current = next(
                    (p for p in after.positions
                     if p.coin == pos.coin and p.side == pos.side and p.entryPx == entry),
                    None,
                )
                if current is not None:
                    actual_stops, actual_targets = _protection_prices(current)
                    if (len(actual_stops) == 1 and actual_targets == targets
                            and direction * (actual_stops[0] - stops[0]) > 0
                            and abs(actual_stops[0] - entry) <= entry * 0.001):
                        actual_stop = actual_stops[0]
                        status = "i05_stop_verified"
        except Exception:
            pass
        self._append_csv(
            event="protect", status=status, signal_id=tracked.get("signal_id", ""),
            coin=pos.coin, side=pos.side, stop_loss_pct=stop_pct,
            equity_usd=account.equityUsd, reason=f"I05 requested SL near {entry:.8g}",
        )
        if actual_stop is not None:
            self._notify(f"[LIVE {EXPECTED_AGENT_NAME} | I05] {pos.coin} SL: {actual_stop:.8g}")

    def _manage_j01_protection(self, pos: Position, account: AccountState, now_ts: int) -> None:
        tracked = self.state.get("open_position")
        if not tracked or tracked.get("strategy_id") != "J01":
            return
        if (account.rules.model_extra or {}).get("takeProfit") != "on":
            return

        stop, target = _single_protection_prices(pos)
        entry = pos.entryPx
        if any(value is None or not isfinite(value) or value <= 0
               for value in (stop, target, entry)):
            return
        config = STRATEGY_PARAMS["J01"]
        lookback = int(config["breakout_lookback"])
        bar_seconds = int(config["bar_seconds"])
        expected_bar = (now_ts // bar_seconds - 1) * bar_seconds * 1000
        if expected_bar <= tracked.get("last_protection_bar_ms", 0):
            return

        bars = self.candle_fetcher(pos.coin, "15m", float(now_ts))
        if len(bars) < lookback + 1 or int(bars[-1]["t"]) != expected_bar:
            return
        if expected_bar // 1000 + bar_seconds <= tracked["opened_ts"]:
            return
        close = float(bars[-1]["c"])
        if not isfinite(close) or close <= 0:
            return

        direction = 1 if pos.side == "long" else -1
        move_pct = direction * (close / entry - 1) * 100
        if move_pct < float(config["be_trigger_pct"]):
            return
        trail_pct = float(config["be_lock_sl_pct"])
        desired_stop = close * (1 - direction * trail_pct / 100)
        if direction * (desired_stop - stop) <= 0:
            return

        desired_target = target
        current_target_pct = direction * (target / entry - 1) * 100
        target_step_pct = float(config["target_step_pct"])
        target_cap_pct = float(config["target_cap_pct"])
        prior_bars = bars[-lookback - 1:-1]
        extreme = "h" if direction == 1 else "l"
        contiguous = all(
            int(bar["t"]) == expected_bar - offset * bar_seconds * 1000
            for offset, bar in enumerate(reversed(prior_bars), start=1)
        )
        breakout = contiguous and all(
            direction * (close - float(bar[extreme])) > 0 for bar in prior_bars
        )
        if breakout and current_target_pct - target_step_pct <= move_pct < current_target_pct:
            extended_pct = min(current_target_pct + target_step_pct, target_cap_pct)
            if extended_pct > current_target_pct:
                desired_target = entry * (1 + direction * extended_pct / 100)

        market = self.client.get_market(pos.coin)
        price = market.price
        if market.coin != pos.coin or market.dataAgeSec > 60 or not isfinite(price) or price <= 0:
            return
        if direction * (target - price) <= 0:
            return
        # Privyn takes percentages from the current price. Omit TP when it
        # stays in place, so a stop-only adjustment leaves that order intact.
        stop_pct = round(direction * (1 - desired_stop / price) * 100, 4)
        target_pct = None
        if desired_target != target:
            target_pct = round(direction * (desired_target / price - 1) * 100, 4)
            if not account.rules.takeProfitPct.min <= target_pct <= account.rules.takeProfitPct.max:
                return
        market_stop_limit = market.max_sl_for_leverage(pos.leverage)
        if not account.rules.stopLossPct.min <= stop_pct <= account.rules.stopLossPct.max:
            return
        if market_stop_limit is not None and stop_pct > market_stop_limit:
            return

        # Reserve the candle before the remote write. After a timeout the next
        # eligible candle starts from the protection actually on the exchange.
        tracked["last_protection_bar_ms"] = expected_bar
        self._save_state()
        status = "protection_uncertain"
        try:
            response = self.client.set_protection(
                coin=pos.coin,
                stop_loss_pct=stop_pct,
                reason=f"J01 15m trail SL to {desired_stop:.8g}, TP to {desired_target:.8g}",
                **({"take_profit_pct": target_pct} if target_pct is not None else {}),
            )
            if not response_confirmed(response):
                status = "protection_refused"
            else:
                after = self.client.get_account()
                current = next(
                    (p for p in after.positions
                     if p.coin == pos.coin and p.side == pos.side and p.entryPx == entry),
                    None,
                )
                if current is not None:
                    actual_stop, actual_target = _single_protection_prices(current)
                    if (actual_stop is not None and actual_target is not None
                            and direction * (actual_stop - stop) > 0
                            and abs(actual_stop - desired_stop) <= price * 0.001
                            and abs(actual_target - desired_target) <= price * 0.001):
                        status = "protection_verified"
        except Exception:
            pass
        self._append_csv(
            event="protect",
            status=status,
            signal_id=tracked.get("signal_id", ""),
            coin=pos.coin,
            side=pos.side,
            stop_loss_pct=stop_pct,
            take_profit_pct=target_pct,
            equity_usd=account.equityUsd,
            reason=f"J01 requested SL {desired_stop:.8g}, TP {desired_target:.8g}",
        )
        if status == "protection_verified":
            self._notify(
                f"[LIVE {EXPECTED_AGENT_NAME} | J01] {pos.coin} {pos.side.upper()}\n"
                f"SL: {actual_stop:.8g} | TP: {actual_target:.8g}"
            )

    def _check_max_hold(self, pos: Position, account: AccountState, now_ts: int) -> bool:
        tracked = self.state.get("open_position")
        if not tracked:
            return False
        opened_ts = int(tracked.get("opened_ts", now_ts))
        max_hold = int(tracked.get("max_hold_seconds", MAX_HOLD_SECONDS))
        if now_ts - opened_ts < max_hold:
            return False
        strat = str(tracked.get("strategy_id") or "LIVE")
        hrs = max_hold // 3600
        try:
            resp = self.client.close_position(
                coin=pos.coin,
                fraction=1.0,
                reason=f"{strat} max hold {hrs}h reached",
            )
        except Exception:
            self._append_csv(
                event="close",
                status="uncertain",
                signal_id=tracked.get("signal_id", ""),
                coin=pos.coin,
                side=pos.side,
                equity_usd=account.equityUsd,
                reason="max hold close write uncertain",
            )
            raise UncertainLiveWrite("close_position uncertain; not retrying") from None
        if response_confirmed(resp):
            after = self.client.get_account()
            self._append_csv(
                event="close",
                status="max_hold_closed",
                signal_id=tracked.get("signal_id", ""),
                coin=pos.coin,
                side=pos.side,
                leverage=pos.leverage,
                size_usd=pos.sizeUsd,
                entry_px=pos.entryPx,
                pnl_usd=pos.unrealizedPnlUsd,
                equity_usd=after.equityUsd,
                reason=f"[{strat}] max hold {hrs}h reached",
            )
            self._notify(
                f"[LIVE 💰 {EXPECTED_AGENT_NAME} | {strat}] MAX-HOLD CLOSE {pos.coin} "
                f"{pos.side.upper()}\n"
                f"Est P/L: {pos.unrealizedPnlUsd:+.2f} USD | Equity: ${after.equityUsd:.2f}"
            )
            self.state["open_position"] = None
            self.state["last_close_ts"] = now_ts if pos.unrealizedPnlUsd < 0 else 0
            self.state["last_equity_usd"] = after.equityUsd
            self._save_state()
            return True
        return False

    def _record_activity(self, msg: str, now_ts: int | None = None) -> None:
        ts = now_ts if now_ts is not None else int(time.time())
        stamp = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        feed = list(self.state.get("recent_activity") or [])
        feed.append({"ts": stamp, "msg": msg})
        self.state["recent_activity"] = feed[-15:]

    def _open_from_signal(self, sig: LiveSignal, account: AccountState, now_ts: int) -> bool:
        seen = set(self.state.get("seen_signals", []))
        if sig.signal_id in seen:
            return False
        seen.add(sig.signal_id)
        self.state["seen_signals"] = list(seen)

        if account.positions:
            return False
        if sig.coin in account.unavailableMarkets or sig.coin in account.cooldown_coins():
            return False

        market = self.client.get_market(sig.coin)
        if market.coin != sig.coin or not isfinite(market.price) or market.price <= 0:
            return False

        lev, size_or_err = compute_live_order_params(
            account,
            market,
            target_leverage=sig.target_leverage,
            stop_loss_pct=sig.stop_loss_pct,
        )
        if lev is None:
            self._append_csv(
                event="open",
                status="rejected",
                signal_id=sig.signal_id,
                coin=sig.coin,
                side=sig.side,
                equity_usd=account.equityUsd,
                reason=str(size_or_err),
            )
            return False

        size_usd = float(size_or_err)
        try:
            resp = self.client.open_position(
                coin=sig.coin,
                side=sig.side,
                size_usd=size_usd,
                leverage=lev,
                stop_loss_pct=sig.stop_loss_pct,
                take_profit_pct=sig.take_profit_pct,
                reason=sig.reason,
            )
        except Exception:
            self._append_csv(
                event="open",
                status="uncertain",
                signal_id=sig.signal_id,
                coin=sig.coin,
                side=sig.side,
                leverage=lev,
                size_usd=size_usd,
                stop_loss_pct=sig.stop_loss_pct,
                take_profit_pct=sig.take_profit_pct,
                equity_usd=account.equityUsd,
                reason="open write response unavailable",
            )
            self._save_state()
            raise UncertainLiveWrite("open_position uncertain; not retrying") from None

        if not response_confirmed(resp):
            self._append_csv(
                event="open",
                status="refused",
                signal_id=sig.signal_id,
                coin=sig.coin,
                side=sig.side,
                leverage=lev,
                size_usd=size_usd,
                stop_loss_pct=sig.stop_loss_pct,
                take_profit_pct=sig.take_profit_pct,
                equity_usd=account.equityUsd,
                reason="Privyn refused live open",
            )
            return False

        after = self.client.get_account()
        opened = next((p for p in after.positions if p.coin == sig.coin and p.side == sig.side), None)
        if opened is None:
            self._append_csv(
                event="open",
                status="uncertain",
                signal_id=sig.signal_id,
                coin=sig.coin,
                side=sig.side,
                leverage=lev,
                size_usd=size_usd,
                equity_usd=after.equityUsd,
                reason="confirmed but position missing on recheck",
            )
            return False

        self.state["open_position"] = {
            "strategy_id": sig.strategy_id,
            "coin": opened.coin,
            "side": opened.side,
            "entry_px": opened.entryPx,
            "size_usd": opened.sizeUsd,
            "leverage": opened.leverage,
            "opened_ts": now_ts,
            "max_hold_seconds": sig.max_hold_seconds,
            "exit_mode": sig.exit_mode,
            "be_done": False,
            "signal_id": sig.signal_id,
        }
        self.state["last_equity_usd"] = after.equityUsd
        self._append_csv(
            event="open",
            status="confirmed",
            signal_id=sig.signal_id,
            coin=opened.coin,
            side=opened.side,
            leverage=opened.leverage,
            size_usd=opened.sizeUsd,
            entry_px=opened.entryPx,
            stop_loss_pct=sig.stop_loss_pct,
            take_profit_pct=sig.take_profit_pct,
            equity_usd=after.equityUsd,
            reason=sig.reason,
        )
        self._notify(
            f"[LIVE 💰 {EXPECTED_AGENT_NAME} | {sig.strategy_id}] OPEN {opened.coin} {opened.side.upper()}\n"
            f"Entry: ${opened.entryPx:,.4g} | Size: ${opened.sizeUsd:.2f} ({opened.leverage}x)\n"
            f"SL: {sig.stop_loss_pct}% | TP: {sig.take_profit_pct}% | Equity: ${after.equityUsd:.2f}"
        )
        return True

    def _get_account_with_retry(self, retries: int = 1, delay_seconds: float = 2.0) -> AccountState:
        attempt = 0
        while True:
            try:
                return self.client.get_account()
            except (LiveRunnerError, UncertainLiveWrite):
                raise
            except Exception:
                if attempt >= retries:
                    raise
                attempt += 1
                self.sleep_fn(delay_seconds)

    def step(self) -> None:
        now_ts = int(self.wall_time())
        account = self._get_account_with_retry()
        self.state["cycles"] = int(self.state.get("cycles", 0)) + 1
        self.state["last_equity_usd"] = account.equityUsd
        self.state["last_poll_utc"] = utc_iso(now_ts)

        active_pos = self._reconcile_open(account, now_ts)
        if active_pos is not None:
            if not self._check_max_hold(active_pos, account, now_ts):
                self._manage_i05_breakeven(active_pos, account)
                self._manage_j01_protection(active_pos, account, now_ts)
            self._save_state()
            return

        # Safety floor check (require 2 consecutive polls to ignore transient $0.0 glitches)
        if account.equityUsd < MIN_EQUITY_FLOOR_USD:
            self._floor_streak += 1
            if self._floor_streak >= FLOOR_CONFIRM_POLLS and not self.state.get("floor_alerted"):
                self.state["floor_alerted"] = True
                self._append_csv(
                    event="guard",
                    status="paused_floor",
                    coin=TARGET_COIN,
                    equity_usd=account.equityUsd,
                    reason=f"equity below floor ${MIN_EQUITY_FLOOR_USD:.2f}",
                )
                self._notify(
                    f"[LIVE 💰 {EXPECTED_AGENT_NAME} | {STRATEGY_ID}] PAUSED\n"
                    f"Equity ${account.equityUsd:.2f} ต่ำกว่าเกณฑ์หยุดปลอดภัย (${MIN_EQUITY_FLOOR_USD:.2f})"
                )
            self._save_state()
            return
        self._floor_streak = 0
        self.state["floor_alerted"] = False

        # Load active preset dynamically from config/live_settings.json
        preset_id, preset = get_active_preset()
        active_strats = set(preset.get("strategies") or ["I05", "J01", "F01"])
        cooldown_sec = int(preset.get("cooldown_seconds", COOLDOWN_SECONDS))
        self.state["active_preset"] = preset_id
        self.state["strategy"] = "+".join(preset.get("strategies") or ["I05", "J01", "F01"])

        # Cooldown check
        last_close = int(self.state.get("last_close_ts", 0))
        if last_close > 0 and (now_ts - last_close) < cooldown_sec:
            rem_min = max(1, (cooldown_sec - (now_ts - last_close)) // 60)
            self._record_activity(f"Cooldown active ({rem_min}m left) | Eq ${account.equityUsd:.2f}", now_ts)
            self._save_state()
            return

        did_scan = False
        # 1) Check I05 on 5m bar close
        slot_5m = now_ts // BAR_SECONDS
        if slot_5m != int(self.state.get("last_5m_slot", 0)):
            self.state["last_5m_slot"] = slot_5m
            if "I05" in active_strats and (now_ts - slot_5m * BAR_SECONDS) <= SIGNAL_WINDOW_SECONDS:
                did_scan = True
                sig_i05 = evaluate_i05_signal(now_ts, candle_fetcher=self.candle_fetcher)
                if sig_i05 is not None:
                    self._record_activity(f"SIGNAL I05: {sig_i05.coin} {sig_i05.side.upper()} -> opening", now_ts)
                    if self._open_from_signal(sig_i05, account, now_ts):
                        self._save_state()
                        return
                else:
                    self._record_activity("Scan I05 (BTC 5m) -> no signal", now_ts)

        # 2) Check J01 then F01 on 15m bar close (only if still 0 open positions)
        slot_15m = now_ts // BAR_SECONDS_15M
        if slot_15m != int(self.state.get("last_15m_slot", 0)):
            self.state["last_15m_slot"] = slot_15m
            if (now_ts - slot_15m * BAR_SECONDS_15M) <= SIGNAL_WINDOW_SECONDS:
                if "J01" in active_strats:
                    did_scan = True
                    sig_j01 = evaluate_j01_signal(
                        now_ts,
                        candle_fetcher=self.candle_fetcher,
                        sleep_fn=self.sleep_fn,
                    )
                    if sig_j01 is not None:
                        self._record_activity(f"SIGNAL J01: {sig_j01.coin} {sig_j01.side.upper()} -> opening", now_ts)
                        if self._open_from_signal(sig_j01, account, now_ts):
                            self._save_state()
                            return
                    else:
                        self._record_activity("Scan J01 (10 coins 15m) -> no signal", now_ts)
                if "F01" in active_strats:
                    did_scan = True
                    sig_f01 = evaluate_f01_signal(
                        now_ts,
                        candle_fetcher=self.candle_fetcher,
                        sleep_fn=self.sleep_fn,
                    )
                    if sig_f01 is not None:
                        self._record_activity(f"SIGNAL F01: {sig_f01.coin} {sig_f01.side.upper()} -> opening", now_ts)
                        if self._open_from_signal(sig_f01, account, now_ts):
                            self._save_state()
                            return
                    else:
                        self._record_activity("Scan F01 (10 coins 15m) -> no signal", now_ts)
                if "B05" in active_strats:
                    did_scan = True
                    sig_b05 = evaluate_b05_signal(
                        now_ts,
                        candle_fetcher=self.candle_fetcher,
                        sleep_fn=self.sleep_fn,
                    )
                    if sig_b05 is not None:
                        self._record_activity(f"SIGNAL B05: {sig_b05.coin} {sig_b05.side.upper()} -> opening", now_ts)
                        self._open_from_signal(sig_b05, account, now_ts)
                    else:
                        self._record_activity("Scan B05 (10 coins 15m basis) -> no signal", now_ts)

        if not did_scan:
            self._record_activity(
                f"Poll #{self.state['cycles']} | Eq ${account.equityUsd:.2f} | FLAT (waiting next bar)",
                now_ts,
            )

        self._save_state()

    def _wait_next_cycle(self) -> None:
        tracked = self.state.get("open_position")
        if (
            self.price_stream is not None
            and isinstance(tracked, dict)
            and tracked.get("strategy_id") == "I05"
            and not tracked.get("i05_stop_requested")
        ):
            coin = str(tracked.get("coin") or "")
            side = str(tracked.get("side") or "")
            entry = float(tracked.get("entry_px") or 0.0)
            if coin and side in ("long", "short") and isfinite(entry) and entry > 0:
                trigger_pct = float(STRATEGY_PARAMS["I05"]["breakeven_trigger_pct"])
                target_px = entry * (1.0 + trigger_pct / 100.0) if side == "long" else entry * (1.0 - trigger_pct / 100.0)
                self.price_stream.wait_for_trigger(coin, side, target_px, timeout=float(self.poll_seconds))
                return
        self.sleep_fn(self.poll_seconds)

    def run_forever(self) -> None:
        def _handle_stop(_signum: int, _frame: Any) -> None:
            self._stop = True
            if self.price_stream is not None:
                self.price_stream.stop()

        signal.signal(signal.SIGTERM, _handle_stop)
        signal.signal(signal.SIGINT, _handle_stop)

        owns_stream = False
        if self.price_stream is None:
            self.price_stream = HyperliquidPriceStream()
            owns_stream = True
        self.price_stream.start()

        info = self.preflight()
        self._notify(
            f"[LIVE 💰 {EXPECTED_AGENT_NAME} | {STRATEGY_ID}] STARTED\n"
            f"Equity: ${info['equity_usd']:.2f} | Margin 80% | 1 pos max\n"
            f"• I05 (BTC 5m): ~${info['planned_size_usd']:.2f} ({info['planned_leverage']}x) SL 0.9%/TP 1.4%, breakeven at +0.6% (WS)\n"
            f"• J01 (10 coins 15m): ~${info['j01_planned_size_usd']:.2f} ({info['j01_planned_leverage']}x) initial SL 1.3%/TP 2.2%, adaptive protection\n"
            f"• F01 (10 coins 15m): ~${info['f01_planned_size_usd']:.2f} ({info['f01_planned_leverage']}x) SL 1.1%/TP 1.6%"
        )
        try:
            while not self._stop:
                try:
                    self.step()
                except UncertainLiveWrite:
                    self.sleep_fn(max(self.poll_seconds, 30))
                    continue
                except LiveRunnerError as exc:
                    self._append_csv(event="error", status="stopped", reason=str(exc)[:200])
                    self._notify(f"[LIVE 💰 {EXPECTED_AGENT_NAME} | {STRATEGY_ID}] STOPPED: {exc}")
                    raise
                except Exception as exc:
                    msg = " ".join(str(exc).split())
                    detail = f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__
                    self._append_csv(event="error", status="transient", reason=detail[:240])
                self._wait_next_cycle()
        finally:
            if owns_stream and self.price_stream is not None:
                self.price_stream.stop()


def _build_runtime() -> tuple[LockedLiveMcpClient, TelegramGateway | None]:
    dotenv = _load_dotenv()
    env = {**dotenv, **os.environ}
    url = env.get("PRIVYN_MCP_URL", "").strip()
    token = ""
    if LIVE_TOKEN_FILE.is_file():
        token = LIVE_TOKEN_FILE.read_text(encoding="utf-8").strip()
    if not token:
        token = env.get("PRIVYN_NEW_MCP_TOKEN", "").strip()
    client = LockedLiveMcpClient(url=url, token=token)

    notifier: TelegramGateway | None = None
    try:
        tg_token = REPORT_TOKEN_FILE.read_text(encoding="utf-8").strip() if REPORT_TOKEN_FILE.is_file() else ""
        dest = json.loads(REPORT_DESTINATION_FILE.read_text(encoding="utf-8"))
        chat_id = str(dest.get("chat_id", "")).strip()
        if tg_token and chat_id:
            notifier = TelegramGateway(tg_token, chat_id, REPORT_BOT_USERNAME, require_private=True)
    except (OSError, ValueError, KeyError, TypeError):
        notifier = None
    return client, notifier


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight-only", action="store_true", help="Read-only preflight check")
    mode.add_argument("--run", action="store_true", help="Run live combo I05+J01 loop continuously")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--poll-seconds", type=int, default=DEFAULT_POLL_SECONDS)
    args = parser.parse_args(argv)

    try:
        client, notifier = _build_runtime()
        if args.preflight_only:
            runner = LiveI05Runner(client, output_dir=args.output_dir, notifier=None)
            result = runner.preflight()
            print(json.dumps(result, ensure_ascii=False))
            return 0

        args.output_dir.mkdir(parents=True, exist_ok=True)
        lock_path = args.output_dir / "runner.lock"
        with lock_path.open("a+") as lock_file:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("LOCKED: another privyn_live_i05 instance is already running", file=sys.stderr)
                return 4
            lock_file.seek(0)
            lock_file.truncate()
            lock_file.write(str(os.getpid()))
            lock_file.flush()
            runner = LiveI05Runner(
                client,
                output_dir=args.output_dir,
                notifier=notifier,
                poll_seconds=args.poll_seconds,
            )
            runner.run_forever()
            return 0
    except LiveRunnerError as exc:
        print(f"LIVE_RUNNER_ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

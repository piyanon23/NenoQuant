"""Fail-closed coordinator for a 24-hour, five-agent Privyn Paper cohort.

This module has no live-account fallback.  Runtime writes are permitted only
through :class:`PaperOnlyMcpClient`, which re-reads the account and verifies
Paper mode immediately before every write.
"""
from __future__ import annotations

import argparse
import csv
import fcntl
import json
import os
import time
import urllib.request
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from math import isclose, isfinite
from pathlib import Path
from typing import Any, Callable, Protocol

from autotrader.backtest import precompute_indicators
from autotrader.guardrails import validate_decision
from autotrader.local_market_data import MarketData
from autotrader.local_strategies import Candle, bollinger
from autotrader.mcp_client import PrivynHttpMcpClient, _load_dotenv, _ssl_context
from autotrader.position_manager import _breakeven_action, _current_stop_price
from autotrader.research_candidates import EXTRA_STRATEGIES
from autotrader.research_paper import COINS as RESEARCH_COINS, INTERVAL, SIGNAL_WINDOW_SECONDS, closed_candles
from autotrader.schemas import (
    AccountState,
    AutotraderConfig,
    MarketDetail,
    Position,
    RegimeSnapshot,
    RiskConfig,
    TradeDecision,
    load_config,
)
from autotrader.storage import DecisionStore


STRATEGIES = (
    "vwap_reclaim",
    "ema_rsi_reject",
    "bollinger_reversion",
    "adx_trend_continuation",
    "paper",
)
STRATEGY_TOKEN_ENV = {
    "vwap_reclaim": "PRIVYN_VWAP_RECLAIM_TOKEN",
    "ema_rsi_reject": "PRIVYN_EMA_RSI_REJECT_TOKEN",
    "bollinger_reversion": "PRIVYN_BOLLINGER_REVERSION_TOKEN",
    "adx_trend_continuation": "PRIVYN_ADX_TREND_CONTINUATION_TOKEN",
    "paper": "PRIVYN_PAPER_TOKEN",
}
STRATEGY_DISPLAY_NAMES = {
    "vwap_reclaim": "I05 BTC VWAP Scalp",
    "ema_rsi_reject": "I01 BTC DualThrust",
    "bollinger_reversion": "J08 Inverse Keltner",
    "adx_trend_continuation": "J01 Regime Switch 15m",
    "paper": "B05 Basis Premium Fade",
}
ARENA_SLOT_MAP = {
    "vwap_reclaim": "I05",
    "ema_rsi_reject": "I01",
    "bollinger_reversion": "J08",
    "adx_trend_continuation": "J01",
    "paper": "B05",
}
REQUIRED_TOOLS = frozenset({
    "get_account", "get_market", "list_markets", "open_position",
    "close_position", "set_protection",
})
WRITE_TOOLS = frozenset({"open_position", "close_position", "set_protection"})
RUN_SECONDS = 24 * 60 * 60
DEFAULT_POLL_SECONDS = 60
ACCOUNT_READ_ATTEMPTS = 5
ACCOUNT_READ_RETRY_DELAY_SEC = 0.5
EXPECTED_BUDGET_USD = 1000.0
MAX_LEVERAGE = 50
MAX_POSITIONS = 0
FIXED_NOTIONAL_USD = 1000.0
PROTECTION_DISTANCE_TOL_PCT = 0.25
STRATEGY_RISK_PROFILES: dict[str, dict[str, float | int]] = {
    "vwap_reclaim": {"notional_usd": 2000.0, "max_leverage": 20, "min_rr_ratio": 1.5},
    "ema_rsi_reject": {"notional_usd": 2000.0, "max_leverage": 20, "min_rr_ratio": 1.5},
    "bollinger_reversion": {"notional_usd": 1500.0, "max_leverage": 10, "min_rr_ratio": 1.5},
    "adx_trend_continuation": {"notional_usd": 1500.0, "max_leverage": 10, "min_rr_ratio": 1.5},
    "paper": {"notional_usd": 1500.0, "max_leverage": 10, "min_rr_ratio": 1.5},
}
TRADE_BOT_USERNAME = "nenotrade_bot"
REPORT_BOT_USERNAME = "reportneno_bot"
REPORT_DESTINATION_FILE = Path(
    "/Users/piya/OpenBot/Agents/agent-99922666-fea7-40e7-9a37-89da762f3e31/.reportneno_destination.json"
)

CSV_FIELDS = (
    "timestamp", "run_id", "strategy", "event", "status", "signal_id",
    "coin", "side", "entry_px", "exit_px", "leverage", "size_usd",
    "pnl_usd", "stop_loss_pct", "take_profit_pct", "roe_pct", "reason",
)


class SuiteError(RuntimeError):
    """A fail-closed suite error.  Messages never include credential values."""


class PreflightError(SuiteError):
    def __init__(self, failures: list[str]):
        self.failures = failures
        super().__init__("Paper suite preflight failed: " + "; ".join(failures))


class UncertainWrite(SuiteError):
    """A write may have reached Privyn; halt instead of retrying it."""


class TransientReadError(SuiteError):
    """A read-only Privyn check failed transiently; skip this cycle without writes."""


class PaperClient(Protocol):
    dry_run: bool

    def list_tool_names(self) -> set[str]: ...
    def get_account(self) -> AccountState: ...
    def get_market(self, coin: str) -> MarketDetail: ...
    def list_markets(self) -> list[Any]: ...
    def open_position(self, **kwargs: Any) -> dict[str, Any]: ...
    def close_position(self, **kwargs: Any) -> dict[str, Any]: ...
    def set_protection(self, **kwargs: Any) -> dict[str, Any]: ...


@dataclass(frozen=True)
class StrategySignal:
    strategy: str
    signal_id: str
    coin: str
    side: str
    bar_open_utc: str
    price: float
    stop_loss_pct: float
    take_profit_pct: float
    reason: str
    max_age_seconds: int = SIGNAL_WINDOW_SECONDS


@dataclass
class ScanSnapshot:
    signals: dict[str, StrategySignal] = field(default_factory=dict)
    signals_list: dict[str, list[StrategySignal]] = field(default_factory=dict)
    exits: dict[str, str] = field(default_factory=dict)
    exits_by_coin: dict[str, dict[str, str]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


@dataclass
class PreflightResult:
    accounts: dict[str, AccountState]
    identities: dict[str, str]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_iso(stamp: float | int | datetime) -> str:
    if isinstance(stamp, datetime):
        value = stamp
    else:
        value = datetime.fromtimestamp(stamp, timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _identity(account: AccountState) -> str:
    extras = account.agent.model_extra or {}
    for key in ("id", "agentId", "agent_id", "uuid"):
        value = extras.get(key)
        if value not in (None, ""):
            return f"{key}:{value}"
    name = account.agent.name.strip()
    return f"name:{name}" if name else ""


def validate_paper_account(
    strategy: str,
    account: AccountState,
    *,
    require_empty: bool = True,
) -> list[str]:
    errors: list[str] = []
    if account.mode != "paper":
        errors.append(f"{strategy}: account mode is not Paper")
    if not isfinite(account.agent.budgetUsd) or account.agent.budgetUsd <= 0:
        errors.append(f"{strategy}: agent budget must be positive")
    if (account.rules.maxPositions is not None and account.rules.maxPositions > 0
            and len(account.positions) > account.rules.maxPositions):
        errors.append(f"{strategy}: account already exceeds platform position limit")
    if require_empty and account.positions:
        errors.append(f"{strategy}: account is not empty at cohort start")
    if not _identity(account):
        errors.append(f"{strategy}: account identity is unavailable")
    return errors


def preflight_suite(
    clients: dict[str, PaperClient],
    destinations: dict[str, "TelegramGateway"],
    *,
    require_empty: bool = True,
) -> PreflightResult:
    """Read-only, all-or-nothing account, permission, and destination check."""
    failures: list[str] = []
    accounts: dict[str, AccountState] = {}
    identities: dict[str, str] = {}
    if set(clients) != set(STRATEGIES):
        failures.append("all five strategy-specific clients are required")
    for strategy in STRATEGIES:
        client = clients.get(strategy)
        if client is None:
            continue
        if getattr(client, "dry_run", False):
            failures.append(f"{strategy}: client is dry-run, not an account-bound Paper client")
        if not getattr(client, "credentials_configured", True):
            failures.append(f"{strategy}: account credentials are missing")
        try:
            tools = client.list_tool_names()
            missing = REQUIRED_TOOLS - tools
            if missing:
                failures.append(f"{strategy}: required Privyn permissions are missing")
            account = client.get_account()
            accounts[strategy] = account
            failures.extend(validate_paper_account(strategy, account, require_empty=require_empty))
            identity = _identity(account)
            if identity:
                identities[strategy] = identity
        except Exception:
            failures.append(f"{strategy}: account or permission check failed")
    if len(set(identities.values())) != len(identities):
        failures.append("strategy credentials resolve to a duplicate account; no fallback is allowed")
    if set(destinations) != {"trade", "report"}:
        failures.append("both Telegram destinations are required")
    for name in ("trade", "report"):
        gateway = destinations.get(name)
        if gateway is None:
            continue
        try:
            if not gateway.verify_destination():
                failures.append(f"{name}: Telegram bot or destination does not match")
        except Exception:
            failures.append(f"{name}: Telegram destination check failed")
    if failures:
        raise PreflightError(failures)
    return PreflightResult(accounts=accounts, identities=identities)


class PaperOnlyMcpClient(PrivynHttpMcpClient):
    """Explicit-token client that refuses real mode and rechecks before writes."""

    credentials_configured: bool

    def __init__(self, *, url: str, token: str, timeout_sec: float = 25.0):
        self.credentials_configured = bool(url.strip() and token.strip())
        if not self.credentials_configured:
            raise SuiteError("Paper account credentials are missing")
        # dry_run=False is required for the Paper endpoint's write calls; mode is
        # independently checked before every write below.  This class has no live fallback.
        super().__init__(url=url, token=token, dry_run=False, timeout_sec=timeout_sec)

    def list_tool_names(self) -> set[str]:
        self._ensure_initialized()
        result = self._rpc("tools/list", {})
        rows = result.get("tools", []) if isinstance(result, dict) else []
        return {str(item.get("name")) for item in rows if isinstance(item, dict) and item.get("name")}

    def _checked_account(self) -> AccountState:
        for attempt in range(ACCOUNT_READ_ATTEMPTS):
            # Explicit non-Paper mode fails immediately. Incomplete/malformed payloads
            # and transient transport errors are retried, then raised as TransientReadError
            # so a read-only cycle can skip safely without killing the suite.
            try:
                raw = super()._call_tool("get_account", {})
            except SuiteError:
                raise
            except Exception:
                if attempt + 1 < ACCOUNT_READ_ATTEMPTS:
                    time.sleep(min(4.0, ACCOUNT_READ_RETRY_DELAY_SEC * (2 ** attempt)))
                    continue
                raise TransientReadError("Transient: Privyn account transport error; skipping cycle") from None
            mode = raw.get("mode") if isinstance(raw, dict) else None
            if isinstance(mode, str) and mode.strip() and mode != "paper":
                raise SuiteError("Stopped: Privyn did not confirm Paper account mode")
            if not isinstance(raw, dict) or mode != "paper":
                if attempt + 1 < ACCOUNT_READ_ATTEMPTS:
                    time.sleep(min(4.0, ACCOUNT_READ_RETRY_DELAY_SEC * (2 ** attempt)))
                    continue
                raise TransientReadError("Stopped: Privyn account response was incomplete; Paper mode not confirmed")
            try:
                account = AccountState.model_validate(raw)
            except Exception:
                if attempt + 1 < ACCOUNT_READ_ATTEMPTS:
                    time.sleep(min(4.0, ACCOUNT_READ_RETRY_DELAY_SEC * (2 ** attempt)))
                    continue
                raise TransientReadError("Stopped: Privyn account response was malformed; Paper mode not confirmed") from None
            return account
        raise TransientReadError("Stopped: Privyn account response was incomplete; Paper mode not confirmed")

    def _call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "get_account":
            return self._checked_account().model_dump(by_alias=True)
        if name not in REQUIRED_TOOLS:
            raise SuiteError("Stopped: unsupported Privyn tool")
        if name in WRITE_TOOLS:
            account = self._checked_account()
            coin = str(arguments.get("coin", ""))
            if name == "open_position" and any(p.coin == coin for p in account.positions):
                raise SuiteError(f"Stopped: position already open for {coin}")
            if name in {"close_position", "set_protection"}:
                if not any(p.coin == coin for p in account.positions):
                    raise SuiteError("Stopped: requested position is not open in this Paper account")
        return super()._call_tool(name, arguments)


class TelegramGateway:
    """Telegram adapter with bot/destination verification and delivery readback."""

    def __init__(
        self,
        token: str,
        chat_id: str,
        expected_username: str,
        *,
        require_private: bool = False,
        request: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
    ):
        self._token = token
        self._chat_id = chat_id
        self.expected_username = expected_username.lstrip("@").casefold()
        self.require_private = require_private
        self._request = request or self._http_request

    def _http_request(self, token: str, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/{method}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15, context=_ssl_context()) as response:
                body = json.load(response)
        except Exception:
            raise SuiteError(f"Telegram {method} request failed") from None
        if not isinstance(body, dict) or not body.get("ok"):
            raise SuiteError(f"Telegram {method} was not accepted")
        return body.get("result", {})

    def verify_destination(self) -> bool:
        if not self._token or not self._chat_id:
            return False
        bot = self._request(self._token, "getMe", {})
        chat = self._request(self._token, "getChat", {"chat_id": self._chat_id})
        return (
            str(bot.get("username", "")).casefold() == self.expected_username
            and str(chat.get("id", "")) == str(self._chat_id)
            and (not self.require_private or chat.get("type") == "private")
        )

    def send_confirmed(self, message: str) -> bool:
        if not message.strip():
            return False
        result = self._request(self._token, "sendMessage", {
            "chat_id": self._chat_id,
            "text": message,
        })
        return (
            str((result.get("chat") or {}).get("id", "")) == str(self._chat_id)
            and result.get("message_id") is not None
        )


def response_confirmed(response: Any) -> bool:
    """True only for an explicit successful result; an empty ``done`` is failure."""
    if not isinstance(response, dict) or response.get("dry_run"):
        return False
    if response.get("ok") is False or response.get("error"):
        return False
    done = response.get("done")
    if isinstance(done, list):
        # A mixed response can contain both completed and refused items.  The
        # caller still has to verify its own postcondition before alerting.
        return any(
            isinstance(item, dict)
            and str(item.get("status", "")).casefold() in {"done", "ok", "success", "executed"}
            for item in done
        )
    if response.get("refused"):
        return False
    return str(response.get("status", "")).casefold() in {"done", "ok", "success", "executed"}


def _position_take_profit(position: Position) -> tuple[float, ...]:
    values: list[float] = []
    if position.takeProfitPx is not None and isfinite(position.takeProfitPx):
        values.append(float(position.takeProfitPx))
    extras = position.model_extra or {}
    orders = extras.get("protection")
    if isinstance(orders, list):
        for order in orders:
            if not isinstance(order, dict) or order.get("kind") != "take_profit":
                continue
            try:
                value = float(order.get("price"))
            except (TypeError, ValueError, OverflowError):
                continue
            if isfinite(value) and value > 0:
                values.append(value)
    return tuple(sorted(values))


def _protection_price(position: Position, kind: str) -> float | None:
    scalar = position.stopLossPx if kind == "sl" else position.takeProfitPx
    if scalar is not None and isfinite(scalar) and scalar > 0:
        return float(scalar)
    extras = position.model_extra or {}
    orders = extras.get("protection")
    if isinstance(orders, list):
        values: list[float] = []
        for order in orders:
            if not isinstance(order, dict) or order.get("kind") != kind:
                continue
            try:
                price = float(order.get("price"))
            except (TypeError, ValueError, OverflowError):
                continue
            if isfinite(price) and price > 0:
                values.append(price)
        if values:
            use_max = (
                (kind == "sl" and position.side == "long")
                or (kind == "take_profit" and position.side == "short")
            )
            return max(values) if use_max else min(values)
    return None


def _protection_distance_pct(position: Position, kind: str) -> float | None:
    price = _protection_price(position, kind)
    if price is not None and isfinite(position.entryPx) and position.entryPx > 0:
        direction = 1 if position.side == "long" else -1
        distance = (direction * (position.entryPx - price) if kind == "sl"
                    else direction * (price - position.entryPx))
        if distance > 0:
            return distance / position.entryPx * 100
    direct = position.stopLossPct if kind == "sl" else position.takeProfitPct
    if direct is not None and isfinite(direct) and direct > 0:
        return float(direct)
    return None


def _opened_protection_matches(position: Position, signal: StrategySignal) -> bool:
    actual_stop_pct = _protection_distance_pct(position, "sl")
    actual_target_pct = _protection_distance_pct(position, "take_profit")
    return (
        actual_stop_pct is not None
        and actual_target_pct is not None
        and isclose(actual_stop_pct, signal.stop_loss_pct, rel_tol=0, abs_tol=PROTECTION_DISTANCE_TOL_PCT)
        and isclose(actual_target_pct, signal.take_profit_pct, rel_tol=0, abs_tol=PROTECTION_DISTANCE_TOL_PCT)
    )


def choose_leverage(account: AccountState, market: MarketDetail, stop_loss_pct: float,
                    *, max_leverage: int = MAX_LEVERAGE) -> int | None:
    """Choose the highest leverage allowed by the strategy profile, agent, market, and stop limits."""
    cap = min(max_leverage, MAX_LEVERAGE, account.agent.maxLeverage, market.maxLeverage)
    for leverage in range(cap, 0, -1):
        max_stop = market.max_sl_for_leverage(leverage)
        if max_stop is not None and isfinite(max_stop) and stop_loss_pct <= max_stop:
            return leverage
    return None


def custom_strategy_config(config: AutotraderConfig) -> AutotraderConfig:
    """Apply cohort limits while leaving each strategy's TP formula untouched."""
    result = config.model_copy(deep=True)
    result.dry_run = False
    result.risk.max_leverage_cap = MAX_LEVERAGE
    result.risk.max_open_positions = MAX_POSITIONS
    result.risk.fixed_notional_usd = FIXED_NOTIONAL_USD
    result.risk.breakeven_trigger_roe_pct = 12.0
    result.risk.breakeven_lock_buffer_pct = 0.15
    # Existing research entries use a 1.5:1 TP/SL ratio; do not rewrite their TP.
    result.risk.min_rr_ratio = 1.5
    return result


class ExistingStrategyScanner:
    """Scan all 5 Privyn Paper slots using the live Arena Top 5 strategy specs."""

    def __init__(self, feed: MarketData | None = None):
        self.feed = feed or MarketData()
        self._15m_slot: int | None = None
        self._5m_slot: int | None = None
        self._prev_oi: dict[str, float] = {}

    def scan(self, now: int, active: dict[str, Any]) -> ScanSnapshot:
        from autotrader.arena100_strategies import CORE_10_COINS, SPECS, compute_indicators, ema_series, evaluate_signal
        from autotrader.local_arena100 import fetch_closed_candles, fetch_derivatives

        spec_by_id = {s.sid: s for s in SPECS}

        def _positions_for(name: str) -> list[Position]:
            raw = active.get(name)
            if raw is None:
                return []
            if isinstance(raw, list):
                return [p for p in raw if p is not None]
            return [raw]

        def _btc_gate(bars: list[dict] | None) -> tuple[bool, bool]:
            if not bars or len(bars) < 55:
                return True, True
            closes = [float(b["c"]) for b in bars]
            e50 = ema_series(closes, 50)[-1]
            return closes[-1] >= e50, closes[-1] <= e50

        result = ScanSnapshot()

        # 5m slots: I05 (vwap_reclaim) and I01 (ema_rsi_reject) — BTC-only fast profit
        slot_5m = now // 300
        if slot_5m != self._5m_slot and now - slot_5m * 300 <= SIGNAL_WINDOW_SECONDS:
            self._5m_slot = slot_5m
            try:
                btc_5m = fetch_closed_candles("BTC", "5m", float(now))
                if len(btc_5m) >= 205:
                    ind_5m = {"BTC": compute_indicators(btc_5m)}
                    ctx_5m = {
                        "bars": {"5m": {"BTC": btc_5m}, "15m": {}, "1h": {}},
                        "ind": {"5m": ind_5m, "15m": {}, "1h": {}},
                        "btc_gate": {"5m": _btc_gate(btc_5m), "15m": (True, True), "1h": (True, True)},
                        "deriv": {},
                        "rs_ranks": {},
                    }
                    stamp = int(btc_5m[-1]["t"])
                    px = float(btc_5m[-1]["c"])
                    for slot_key in ("vwap_reclaim", "ema_rsi_reject"):
                        spec = spec_by_id[ARENA_SLOT_MAP[slot_key]]
                        open_positions = _positions_for(slot_key)
                        if len(open_positions) >= spec.max_positions or any(p.coin == "BTC" for p in open_positions):
                            continue
                        raw_side = evaluate_signal(spec, "BTC", ctx_5m)
                        if raw_side not in ("LONG", "SHORT"):
                            continue
                        side = raw_side.lower()
                        sig = StrategySignal(
                            strategy=slot_key,
                            signal_id=f"{slot_key}:BTC:{stamp}:{side}",
                            coin="BTC",
                            side=side,
                            bar_open_utc=utc_iso(stamp // 1000),
                            price=px,
                            stop_loss_pct=round(spec.sl_pct * 100.0, 4),
                            take_profit_pct=round(spec.tp_pct * 100.0, 4),
                            reason=f"{spec.sid} {spec.name} 5m signal",
                        )
                        result.signals_list.setdefault(slot_key, []).append(sig)
                        result.signals.setdefault(slot_key, sig)
            except (OSError, ValueError, TypeError, KeyError, IndexError, ArithmeticError):
                result.errors.append("5m market snapshot unavailable")

        # 15m slots: J08 (bollinger_reversion), J01 (adx_trend_continuation), B05 (paper)
        slot_15m = now // INTERVAL
        if slot_15m != self._15m_slot and now - slot_15m * INTERVAL <= SIGNAL_WINDOW_SECONDS:
            self._15m_slot = slot_15m
            try:
                bars_15m: dict[str, list[dict]] = {}
                ind_15m: dict[str, dict] = {}
                for coin in CORE_10_COINS:
                    b15 = fetch_closed_candles(coin, "15m", float(now))
                    if len(b15) >= 205:
                        bars_15m[coin] = b15
                        ind_15m[coin] = compute_indicators(b15)
                    time.sleep(0.06)
                deriv_map, self._prev_oi = fetch_derivatives(self._prev_oi)
                ctx_15m = {
                    "bars": {"5m": {}, "15m": bars_15m, "1h": {}},
                    "ind": {"5m": {}, "15m": ind_15m, "1h": {}},
                    "btc_gate": {"5m": (True, True), "15m": _btc_gate(bars_15m.get("BTC")), "1h": (True, True)},
                    "deriv": deriv_map,
                    "rs_ranks": {},
                }
                for slot_key in ("bollinger_reversion", "adx_trend_continuation", "paper"):
                    spec = spec_by_id[ARENA_SLOT_MAP[slot_key]]
                    open_positions = _positions_for(slot_key)
                    if len(open_positions) >= spec.max_positions:
                        continue
                    open_coins = {p.coin for p in open_positions}
                    for coin in spec.coins:
                        if coin in open_coins or coin not in bars_15m:
                            continue
                        raw_side = evaluate_signal(spec, coin, ctx_15m)
                        if raw_side not in ("LONG", "SHORT"):
                            continue
                        side = raw_side.lower()
                        stamp = int(bars_15m[coin][-1]["t"])
                        sig = StrategySignal(
                            strategy=slot_key,
                            signal_id=f"{slot_key}:{coin}:{stamp}:{side}",
                            coin=coin,
                            side=side,
                            bar_open_utc=utc_iso(stamp // 1000),
                            price=float(bars_15m[coin][-1]["c"]),
                            stop_loss_pct=round(spec.sl_pct * 100.0, 4),
                            take_profit_pct=round(spec.tp_pct * 100.0, 4),
                            reason=f"{spec.sid} {spec.name} 15m signal",
                        )
                        result.signals_list.setdefault(slot_key, []).append(sig)
                        result.signals.setdefault(slot_key, sig)
            except (OSError, ValueError, TypeError, KeyError, IndexError, ArithmeticError):
                result.errors.append("15m market snapshot unavailable")

        return result


class SuiteCsv:
    def __init__(self, run_directory: Path, run_id: str,
                 wall_time: Callable[[], float] = time.time):
        self.run_directory = run_directory
        self.run_id = run_id
        self.wall_time = wall_time
        self.run_directory.mkdir(parents=True, exist_ok=True)
        for strategy in STRATEGIES:
            path = self.run_directory / f"{strategy}.csv"
            with path.open("x", newline="", encoding="utf-8") as file:
                csv.DictWriter(file, fieldnames=CSV_FIELDS).writeheader()

    def append(self, strategy: str, *, event: str, status: str, **fields: Any) -> dict[str, Any]:
        row = {key: "" for key in CSV_FIELDS}
        row.update({
            "timestamp": utc_iso(self.wall_time()),
            "run_id": self.run_id,
            "strategy": strategy,
            "event": event,
            "status": status,
        })
        row.update({key: value for key, value in fields.items() if key in row})
        path = self.run_directory / f"{strategy}.csv"
        with path.open("a+", newline="", encoding="utf-8") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            file.seek(0, 2)
            writer = csv.DictWriter(file, fieldnames=CSV_FIELDS)
            if file.tell() == 0:
                writer.writeheader()
            writer.writerow(row)
            file.flush()
            os.fsync(file.fileno())
        return row

    def rows(self, strategy: str) -> list[dict[str, str]]:
        path = self.run_directory / f"{strategy}.csv"
        if not path.exists():
            return []
        with path.open(newline="", encoding="utf-8") as file:
            fcntl.flock(file, fcntl.LOCK_SH)
            return list(csv.DictReader(file))


def matched_closed_pnls(
    rows: list[dict[str, Any]],
    account: AccountState,
    *,
    tolerance_seconds: float = 180.0,
    run_started_at: str | None = None,
) -> list[float]:
    """Use hourly_report's coin + estimated-open-time matching on this run only."""
    from autotrader.hourly_report import privyn_closed_from_account

    entries: dict[str, list[datetime]] = {}
    for row in rows:
        if row.get("event") != "open" or row.get("status") != "confirmed":
            continue
        try:
            stamp = datetime.fromisoformat(str(row["timestamp"]).replace("Z", "+00:00"))
            entries.setdefault(str(row["coin"]), []).append(stamp)
        except (KeyError, TypeError, ValueError):
            continue
    run_start = None
    if run_started_at:
        run_start = datetime.fromisoformat(run_started_at.replace("Z", "+00:00"))
    payload = account.model_dump(by_alias=True)
    matched: list[float] = []
    for coin, opened_at, pnl in privyn_closed_from_account(payload):
        start = datetime.fromisoformat(opened_at)
        if run_start is not None and start < run_start:
            continue
        matches = [entry for entry in entries.get(coin, [])
                   if abs((entry - start).total_seconds()) <= tolerance_seconds]
        if len(matches) == 1:
            matched.append(float(pnl))
    return matched


def matched_close_trade(opened_row: dict[str, Any] | None, account: AccountState) -> Any | None:
    """Return the unique recent close matching a confirmed CSV open, if available."""
    if opened_row is None:
        return None
    try:
        opened_at = datetime.fromisoformat(str(opened_row["timestamp"]).replace("Z", "+00:00"))
        coin = str(opened_row["coin"])
        side = str(opened_row["side"])
    except (KeyError, TypeError, ValueError):
        return None
    is_adopted = str(opened_row.get("signal_id", "")).startswith("adopted:")
    matches = []
    for trade in account.recentTrades:
        try:
            closed_at = datetime.fromisoformat(trade.closedAt.replace("Z", "+00:00"))
            estimated_open = closed_at - timedelta(minutes=float(trade.heldMinutes or 0))
            if trade.coin != coin or trade.side != side:
                continue
            if is_adopted:
                if (closed_at >= opened_at - timedelta(seconds=60)
                        and estimated_open <= opened_at + timedelta(seconds=180)):
                    matches.append(trade)
            elif abs((estimated_open - opened_at).total_seconds()) <= 180:
                matches.append(trade)
        except (AttributeError, TypeError, ValueError):
            continue
    return matches[0] if len(matches) == 1 else None


def hourly_report_text(
    rows_by_strategy: dict[str, list[dict[str, Any]]],
    accounts: dict[str, AccountState],
    now: datetime,
    *,
    run_started_at: str | None = None,
) -> str:
    from autotrader.hourly_report import Summary

    labels = STRATEGY_DISPLAY_NAMES
    lines = [now.astimezone(timezone.utc).strftime("Privyn Paper 24h | %Y-%m-%d %H:%M UTC")]
    for strategy in STRATEGIES:
        outcomes = matched_closed_pnls(
            rows_by_strategy.get(strategy, []), accounts[strategy], run_started_at=run_started_at,
        )
        win_rate = Summary(labels[strategy], outcomes=outcomes).win_rate()
        lines.append(f"{labels[strategy]}: {win_rate if outcomes else 'ยังไม่มีไม้ปิดในรอบนี้'}")
    return "\n".join(lines)


def _has_position(account: AccountState, coin: str, side: str | None = None) -> bool:
    return any(pos.coin == coin and (side is None or pos.side == side) for pos in account.positions)


def _response_is_refused(response: Any) -> bool:
    if not isinstance(response, dict):
        return True
    if response.get("ok") is False or response.get("error") or response.get("refused"):
        return True
    done = response.get("done")
    if isinstance(done, list) and not any(
        isinstance(item, dict)
        and str(item.get("status", "")).casefold() in {"done", "ok", "success", "executed"}
        for item in done
    ):
        return True
    return not response_confirmed(response)


class PrivynPaperSuite:
    """Testable cohort runner.  All network clients and clocks are injectable."""

    def __init__(
        self,
        clients: dict[str, PaperClient],
        destinations: dict[str, TelegramGateway],
        *,
        scanner: ExistingStrategyScanner | Any,
        config: AutotraderConfig,
        output_root: Path,
        legacy_cycle: Callable[..., Any] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        wall_time: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        poll_seconds: int = DEFAULT_POLL_SECONDS,
        adopt_existing: bool = False,
    ):
        self.clients = clients
        self.destinations = destinations
        self.scanner = scanner
        self.config = custom_strategy_config(config)
        self.output_root = output_root
        self.legacy_cycle = legacy_cycle
        self.monotonic = monotonic
        self.wall_time = wall_time
        self.sleep = sleep
        self.poll_seconds = max(1, int(poll_seconds))
        self.adopt_existing = adopt_existing
        self.seen_signals: set[str] = set()
        self.seen_actions: set[str] = set()
        self.owned_positions: dict[str, dict[str, tuple[str, str, str]]] = {}
        self.last_accounts: dict[str, AccountState] = {}
        self.account_identities: dict[str, str] = {}
        self.run_started_utc: str | None = None
        self.run_id = uuid.uuid4().hex
        self.csv: SuiteCsv | None = None
        self.legacy_store: DecisionStore | None = None
        self.legacy_config: AutotraderConfig | None = None

    def preflight(self) -> PreflightResult:
        result = preflight_suite(
            self.clients,
            self.destinations,
            require_empty=not self.adopt_existing,
        )
        self.last_accounts = result.accounts.copy()
        self.account_identities = result.identities.copy()
        return result

    def _fresh_paper_account(self, strategy: str) -> AccountState:
        account = self.clients[strategy].get_account()
        errors = validate_paper_account(strategy, account, require_empty=False)
        if errors:
            raise SuiteError("; ".join(errors))
        expected_identity = self.account_identities.get(strategy)
        if expected_identity and _identity(account) != expected_identity:
            raise SuiteError(f"{strategy}: account identity changed after preflight; refusing fallback")
        return account

    def _notify(self, destination: str, text: str) -> None:
        gateway = self.destinations[destination]
        if not gateway.send_confirmed(text):
            raise SuiteError(f"{destination} Telegram delivery was not confirmed")

    def _append(self, strategy: str, **kwargs: Any) -> None:
        if self.csv is None:
            raise SuiteError("run output is not initialized")
        self.csv.append(strategy, **kwargs)

    def _managed_positions(self, strategy: str, account: AccountState) -> list[Position]:
        if not account.positions:
            return []
        owned_map = self.owned_positions.get(strategy, {})
        rows = self.csv.rows(strategy) if self.csv else []
        managed: list[Position] = []
        for position in account.positions:
            owned = owned_map.get(position.coin)
            if owned is None or owned[:2] != (position.coin, position.side):
                raise SuiteError(f"{strategy}: an unowned Paper position appeared; stopping without touching it")
            opened = next((row for row in reversed(rows)
                           if row.get("event") == "open" and row.get("status") == "confirmed"
                           and row.get("signal_id") == owned[2]), None)
            try:
                entry_px = float(opened["entry_px"]) if opened else 0.0
                size_usd = float(opened["size_usd"]) if opened else 0.0
                leverage = int(float(opened["leverage"])) if opened else 0
            except (TypeError, ValueError, KeyError):
                entry_px, size_usd, leverage = 0.0, 0.0, 0
            if (opened is None or not isclose(position.entryPx, entry_px, rel_tol=0, abs_tol=max(1e-8, entry_px * 0.002))
                    or position.leverage != leverage):
                raise SuiteError(f"{strategy}: position no longer matches the run's open record; refusing to manage it")
            managed.append(position)
        return managed

    def _reconcile_automatic_close(self, strategy: str, account: AccountState) -> None:
        owned_map = self.owned_positions.get(strategy)
        if not owned_map:
            return
        open_coins = {p.coin for p in account.positions}
        rows = self.csv.rows(strategy) if self.csv else []
        for coin_key, owned in list(owned_map.items()):
            if coin_key in open_coins:
                continue
            coin, side, signal_id = owned
            opened_row = next((row for row in reversed(rows)
                               if row.get("event") == "open" and row.get("status") == "confirmed"
                               and row.get("signal_id") == signal_id), None)
            trade = matched_close_trade(opened_row, account) if opened_row is not None else None
            if trade is not None:
                self._append(
                    strategy, event="close", status="confirmed", coin=coin, side=side,
                    size_usd=opened_row.get("size_usd", ""), leverage=opened_row.get("leverage", ""),
                    pnl_usd=trade.pnlUsd,
                    reason=f"Privyn account confirmed close ({trade.closedBy or 'server-side'})",
                )
                self._send_confirmed_trade_event(strategy, "close", coin, side,
                                                 f"Privyn account confirmed close; P/L ${trade.pnlUsd:+.2f}")
            else:
                self._append(
                    strategy, event="close", status="observed", coin=coin, side=side,
                    size_usd=(opened_row.get("size_usd", "") if opened_row else ""),
                    leverage=(opened_row.get("leverage", "") if opened_row else ""),
                    reason="position closed on Privyn; recentTrades match unavailable",
                )
                self._send_confirmed_trade_event(strategy, "close", coin, side,
                                                 "Position closed on Privyn (P/L pending recentTrades)")
            owned_map.pop(coin_key, None)

    def _confirmed_open_row(self, strategy: str, coin: str, side: str) -> dict[str, Any] | None:
        rows = self.csv.rows(strategy) if self.csv else []
        owned = self.owned_positions.get(strategy, {}).get(coin)
        signal_id = owned[2] if owned and owned[:2] == (coin, side) else None
        for row in reversed(rows):
            if (row.get("event") == "open" and row.get("status") == "confirmed"
                    and row.get("coin") == coin and row.get("side") == side
                    and (signal_id is None or row.get("signal_id") == signal_id)):
                return row
        return None

    def _send_confirmed_trade_event(self, strategy: str, event: str, coin: str, side: str,
                                    reason: str) -> None:
        label = STRATEGY_DISPLAY_NAMES.get(strategy, strategy)
        self._notify("trade", f"[{label}] {event.upper()} {coin} {side.upper()}\n{reason}")

    def _execute_exit(self, strategy: str, position: Position, reason: str, now: int) -> None:
        action_id = f"{strategy}:close:{position.coin}:{now // INTERVAL}"
        if action_id in self.seen_actions:
            return
        self.seen_actions.add(action_id)
        self._fresh_paper_account(strategy)
        response: dict[str, Any]
        try:
            response = self.clients[strategy].close_position(
                coin=position.coin, fraction=1.0, reason=reason[:300],
            )
        except Exception:
            self._append(strategy, event="close", status="uncertain", coin=position.coin,
                         side=position.side, reason="write response unavailable")
            raise UncertainWrite(f"{strategy}: close result uncertain; no retry will be sent") from None
        if not response_confirmed(response):
            self._append(strategy, event="close", status="refused", coin=position.coin,
                         side=position.side, reason="Privyn did not confirm close")
            return
        after = self._fresh_paper_account(strategy)
        if _has_position(after, position.coin):
            self._append(strategy, event="close", status="uncertain", coin=position.coin,
                         side=position.side, reason="position still visible after close")
            raise UncertainWrite(f"{strategy}: close postcondition is uncertain; stopping")
        opened_row = self._confirmed_open_row(strategy, position.coin, position.side)
        closed_trade = matched_close_trade(opened_row, after)
        self.owned_positions.get(strategy, {}).pop(position.coin, None)
        close_details: dict[str, Any] = {
            "size_usd": position.sizeUsd,
            "leverage": position.leverage,
            "reason": reason,
        }
        if closed_trade is not None:
            close_details["pnl_usd"] = closed_trade.pnlUsd
        self._append(strategy, event="close", status="confirmed", coin=position.coin,
                     side=position.side, **close_details)
        self._send_confirmed_trade_event(strategy, "close", position.coin, position.side, reason)

    def _manage_stop(self, strategy: str, position: Position, market: MarketDetail,
                     account: AccountState) -> None:
        action = _breakeven_action(position, market, account.rules, self.config.risk)
        if action is None or action.stopLossPct is None:
            return
        direction = 1 if position.side == "long" else -1
        target_stop = position.entryPx * (1 + direction * 0.15 / 100)
        action_id = f"{strategy}:sl:{position.coin}:{target_stop:.10g}"
        if action_id in self.seen_actions:
            return
        self.seen_actions.add(action_id)
        old_tp = _position_take_profit(position)
        old_stop = _current_stop_price(position)
        self._fresh_paper_account(strategy)
        try:
            # Deliberately omit take_profit_pct; the existing TP is not rewritten.
            response = self.clients[strategy].set_protection(
                coin=position.coin,
                stop_loss_pct=action.stopLossPct,
                reason=action.reason[:300],
            )
        except Exception:
            self._append(strategy, event="stop_move", status="uncertain", coin=position.coin,
                         side=position.side, stop_loss_pct=action.stopLossPct,
                         reason="write response unavailable")
            raise UncertainWrite(f"{strategy}: stop update result uncertain; no retry will be sent") from None
        if not response_confirmed(response):
            self._append(strategy, event="stop_move", status="refused", coin=position.coin,
                         side=position.side, stop_loss_pct=action.stopLossPct,
                         reason="Privyn did not confirm stop update")
            return
        after = self._fresh_paper_account(strategy)
        updated = next((item for item in after.positions if item.coin == position.coin), None)
        new_stop = _current_stop_price(updated) if updated else None
        improved = (
            new_stop is not None
            and direction * (new_stop - target_stop) >= -max(1e-9, market.price * 1e-8)
            and (old_stop is None or direction * (new_stop - old_stop) > 0)
        )
        if updated is None or not improved or _position_take_profit(updated) != old_tp:
            self._append(strategy, event="stop_move", status="uncertain", coin=position.coin,
                         side=position.side, stop_loss_pct=action.stopLossPct,
                         reason="stop improvement or unchanged TP not verified")
            raise UncertainWrite(f"{strategy}: stop/TP postcondition failed; stopping")
        self._append(strategy, event="stop_move", status="confirmed", coin=position.coin,
                     side=position.side, stop_loss_pct=action.stopLossPct,
                     roe_pct=position.returnOnMarginPct, reason=action.reason)
        self._send_confirmed_trade_event(strategy, "stop moved", position.coin, position.side,
                                         f"ROE {position.returnOnMarginPct:.2f}% | SL improved; TP unchanged")

    def _strategy_config(self, strategy: str) -> AutotraderConfig:
        profile = STRATEGY_RISK_PROFILES.get(strategy)
        if not profile:
            return self.config
        cfg = self.config.model_copy(deep=True)
        cfg.risk.max_leverage_cap = int(profile["max_leverage"])
        cfg.risk.fixed_notional_usd = float(profile["notional_usd"])
        cfg.risk.min_rr_ratio = float(profile["min_rr_ratio"])
        return cfg

    def _entry_size(self, account: AccountState, leverage: int, *, strategy: str | None = None) -> float:
        # Use per-strategy fixed notional capped by available margin and per-order limits.
        margin_caps = [account.freeMarginUsd * self.config.risk.margin_allocation_pct]
        if account.agent.maxTradeMarginUsd > 0:
            margin_caps.append(account.agent.maxTradeMarginUsd)
        if account.agent.budgetUsd > 0:
            margin_caps.append(max(0.0, account.agent.budgetUsd - account.agent.marginInUseUsd))
        allowed_margin = max(0.0, min(margin_caps))
        max_notional = round(allowed_margin * leverage, 2)
        profile = STRATEGY_RISK_PROFILES.get(strategy or "")
        target_notional = (
            float(profile["notional_usd"]) if profile
            else (self.config.risk.fixed_notional_usd or FIXED_NOTIONAL_USD)
        )
        if target_notional and target_notional > 0:
            return round(min(max_notional, target_notional), 2)
        return max_notional

    def _open_signal(self, strategy: str, signal: StrategySignal, now: int) -> None:
        if signal.signal_id in self.seen_signals:
            return
        self.seen_signals.add(signal.signal_id)
        age = now - int(datetime.fromisoformat(signal.bar_open_utc).timestamp()) - (
            300 if strategy == "bollinger_reversion" else INTERVAL
        )
        if age < 0 or age > signal.max_age_seconds:
            self._append(strategy, event="signal", status="stale", signal_id=signal.signal_id,
                         coin=signal.coin, side=signal.side, reason="closed bar exceeded signal window")
            return
        self._append(strategy, event="signal", status="confirmed", signal_id=signal.signal_id,
                     coin=signal.coin, side=signal.side, stop_loss_pct=signal.stop_loss_pct,
                     take_profit_pct=signal.take_profit_pct, reason=signal.reason)
        label = STRATEGY_DISPLAY_NAMES.get(strategy, strategy)
        self._notify("trade", f"[{label}] SIGNAL {signal.coin} {signal.side.upper()}\n{signal.reason}")
        account = self._fresh_paper_account(strategy)
        if any(p.coin == signal.coin for p in account.positions):
            return
        market = self.clients[strategy].get_market(signal.coin)
        if market.coin != signal.coin or not isfinite(market.price) or market.price <= 0:
            return
        strat_cfg = self._strategy_config(strategy)
        leverage = choose_leverage(
            account, market, signal.stop_loss_pct,
            max_leverage=strat_cfg.risk.max_leverage_cap,
        )
        if leverage is None:
            self._append(strategy, event="open", status="rejected", signal_id=signal.signal_id,
                         coin=signal.coin, side=signal.side, reason="no leverage satisfies market SL rules")
            return
        size = self._entry_size(account, leverage, strategy=strategy)
        decision = TradeDecision(
            action="open", coin=signal.coin, side=signal.side, leverage=leverage,
            sizeUsd=size, stopLossPct=signal.stop_loss_pct,
            takeProfitPct=signal.take_profit_pct, confidence=1.0,
            reason=signal.reason[:300],
        )
        guardrail = validate_decision(decision, account, market, strat_cfg)
        if not guardrail.approved:
            self._append(strategy, event="open", status="rejected", signal_id=signal.signal_id,
                         coin=signal.coin, side=signal.side, leverage=leverage,
                         size_usd=size, stop_loss_pct=signal.stop_loss_pct,
                         take_profit_pct=signal.take_profit_pct,
                         reason="; ".join(guardrail.violations)[:300])
            return
        self._fresh_paper_account(strategy)
        try:
            response = self.clients[strategy].open_position(
                coin=signal.coin,
                side=signal.side,
                size_usd=size,
                leverage=leverage,
                stop_loss_pct=signal.stop_loss_pct,
                take_profit_pct=signal.take_profit_pct,
                reason=signal.reason[:300],
            )
        except Exception:
            self._append(strategy, event="open", status="uncertain", signal_id=signal.signal_id,
                         coin=signal.coin, side=signal.side, leverage=leverage, size_usd=size,
                         stop_loss_pct=signal.stop_loss_pct, take_profit_pct=signal.take_profit_pct,
                         reason="write response unavailable")
            raise UncertainWrite(f"{strategy}: open result uncertain; no retry will be sent") from None
        if not response_confirmed(response):
            self._append(strategy, event="open", status="refused", signal_id=signal.signal_id,
                         coin=signal.coin, side=signal.side, leverage=leverage, size_usd=size,
                         stop_loss_pct=signal.stop_loss_pct, take_profit_pct=signal.take_profit_pct,
                         reason="Privyn did not confirm open")
            return
        after = self._fresh_paper_account(strategy)
        opened = next((p for p in after.positions if p.coin == signal.coin and p.side == signal.side), None)
        if opened is None:
            self._append(strategy, event="open", status="uncertain", signal_id=signal.signal_id,
                         coin=signal.coin, side=signal.side, leverage=leverage, size_usd=size,
                         stop_loss_pct=signal.stop_loss_pct, take_profit_pct=signal.take_profit_pct,
                         reason="open response confirmed but position was not observed")
            raise UncertainWrite(f"{strategy}: open postcondition is uncertain; stopping")
        if not _opened_protection_matches(opened, signal):
            self._append(strategy, event="open", status="uncertain", signal_id=signal.signal_id,
                         coin=signal.coin, side=signal.side, leverage=leverage, size_usd=size,
                         stop_loss_pct=signal.stop_loss_pct, take_profit_pct=signal.take_profit_pct,
                         reason="the single stop/target did not match the strategy formula")
            raise UncertainWrite(f"{strategy}: open protections do not match; stopping")
        self.owned_positions.setdefault(strategy, {})[opened.coin] = (opened.coin, opened.side, signal.signal_id)
        self._append(strategy, event="open", status="confirmed", signal_id=signal.signal_id,
                     coin=signal.coin, side=signal.side, entry_px=opened.entryPx,
                     leverage=opened.leverage, size_usd=opened.sizeUsd,
                     stop_loss_pct=signal.stop_loss_pct, take_profit_pct=signal.take_profit_pct,
                     reason=signal.reason)
        self._send_confirmed_trade_event(strategy, "open", opened.coin, opened.side,
                                         f"{opened.leverage}x | ${opened.sizeUsd:.2f} | "
                                         f"SL {signal.stop_loss_pct:.4g}% | TP {signal.take_profit_pct:.4g}%")

    def _adopt_unowned_after_uncertain(self, strategy: str) -> None:
        """Read-only reconciliation after an uncertain write; never retries the write."""
        try:
            account = self._fresh_paper_account(strategy)
        except Exception:
            return
        owned_map = self.owned_positions.setdefault(strategy, {})
        for pos in account.positions:
            if pos.coin in owned_map:
                continue
            signal_id = f"adopted:{strategy}:{pos.coin}:{pos.side}"
            owned_map[pos.coin] = (pos.coin, pos.side, signal_id)
            self._append(
                strategy,
                event="open",
                status="confirmed",
                signal_id=signal_id,
                coin=pos.coin,
                side=pos.side,
                entry_px=pos.entryPx,
                leverage=pos.leverage,
                size_usd=pos.sizeUsd,
                stop_loss_pct=_protection_distance_pct(pos, "sl") or "",
                take_profit_pct=_protection_distance_pct(pos, "take_profit") or "",
                reason="adopted position observed after uncertain write",
            )

    def _cycle_custom(self, now: int, snapshot: ScanSnapshot,
                      accounts: dict[str, AccountState] | None = None) -> None:
        for strategy in STRATEGIES:
            if strategy not in self.clients:
                continue
            try:
                account = (accounts or {}).get(strategy) or self._fresh_paper_account(strategy)
                self._reconcile_automatic_close(strategy, account)
                positions = self._managed_positions(strategy, account)
                exits_for_strategy = snapshot.exits_by_coin.get(strategy, {})
                for position in positions:
                    exit_reason = exits_for_strategy.get(position.coin) or (
                        snapshot.exits.get(strategy) if len(positions) == 1 else None
                    )
                    if exit_reason:
                        self._execute_exit(strategy, position, exit_reason, now)
                        continue
                    market = self.clients[strategy].get_market(position.coin)
                    if market.coin != position.coin or market.dataAgeSec > 30:
                        continue
                    self._manage_stop(strategy, position, market, account)
                signals = snapshot.signals_list.get(strategy)
                if not signals and strategy in snapshot.signals:
                    signals = [snapshot.signals[strategy]]
                for signal in signals or []:
                    self._open_signal(strategy, signal, now)
            except UncertainWrite as err:
                print(f"[{utc_iso(self.wall_time())}] WARN {strategy} uncertain write (no retry): {err}", flush=True)
                self._adopt_unowned_after_uncertain(strategy)
            except (TransientReadError, OSError, ValueError) as err:
                print(f"[{utc_iso(self.wall_time())}] WARN {strategy} skipped cycle: {type(err).__name__}", flush=True)

    def _legacy_cycle(self, now: int) -> None:
        if self.legacy_cycle is None or self.legacy_store is None or self.legacy_config is None:
            raise SuiteError("legacy Privyn Paper runner is not configured")
        before = self._fresh_paper_account("paper")
        self._reconcile_automatic_close("paper", before)
        if before.positions:
            self._managed_positions("paper", before)
        before_records = {r.run_id + ":" + r.timestamp + ":" + r.action + ":" + r.coin
                          for r in self.legacy_store.get_recent_records(1000)}
        cycle_result = self.legacy_cycle(
            self.clients["paper"], self.legacy_config, self.legacy_store,
            regime=RegimeSnapshot(zone="NEUTRAL", guidance="fixed neutral for isolated Paper cohort",
                                 available=False),
            enable_telegram=False,
        )
        run_id = str(cycle_result.get("run_id", "")) if isinstance(cycle_result, dict) else ""
        after_records = self.legacy_store.get_recent_records(1000)
        after = self._fresh_paper_account("paper")
        for record in reversed(after_records):
            key = record.run_id + ":" + record.timestamp + ":" + record.action + ":" + record.coin
            if key in before_records or (run_id and record.run_id != run_id):
                continue
            is_signal = record.phase == "new_entry" and record.action == "open"
            signal_approved = bool(record.guardrail and record.guardrail.approved and is_signal)
            details = {
                "signal_id": record.run_id,
                "coin": record.coin,
                "side": record.decision.side or "",
                "leverage": record.decision.leverage or "",
                "size_usd": record.decision.sizeUsd or "",
                "stop_loss_pct": record.decision.stopLossPct or "",
                "take_profit_pct": record.decision.takeProfitPct or "",
                "reason": record.decision.reason[:300],
            }
            if signal_approved:
                self._append("paper", event="signal", status="confirmed", **details)
                self._send_confirmed_trade_event("paper", "signal", record.coin,
                                                 record.decision.side or "position",
                                                 record.decision.reason or "Guardrails approved")

            action_confirmed = bool(record.executed and response_confirmed(record.execution_response))
            action_status = "confirmed" if action_confirmed else "rejected"
            prior = next((p for p in before.positions if p.coin == record.coin), None)
            current = next((p for p in after.positions if p.coin == record.coin), None)
            if action_confirmed and record.action == "open":
                if current is None or current.side != record.decision.side:
                    action_status = "uncertain"
                else:
                    expected_sl = ((record.guardrail.adjusted_sl_pct if record.guardrail else None)
                                   or record.decision.stopLossPct)
                    expected_tp = ((record.guardrail.adjusted_tp_pct if record.guardrail else None)
                                   or record.decision.takeProfitPct)
                    actual_sl = _protection_distance_pct(current, "sl")
                    actual_tp = _protection_distance_pct(current, "take_profit")
                    if (expected_sl is None or expected_tp is None or actual_sl is None or actual_tp is None
                            or not isclose(actual_sl, expected_sl, rel_tol=0, abs_tol=PROTECTION_DISTANCE_TOL_PCT)
                            or not isclose(actual_tp, expected_tp, rel_tol=0, abs_tol=PROTECTION_DISTANCE_TOL_PCT)):
                        action_status = "uncertain"
            elif action_confirmed and record.action == "close" and current is not None:
                action_status = "uncertain"
            elif action_confirmed and record.action == "set_protection":
                direction = 1 if prior and prior.side == "long" else -1
                target = prior.entryPx * (1 + direction * 0.15 / 100) if prior else None
                current_stop = _current_stop_price(current) if current else None
                prior_stop = _current_stop_price(prior) if prior else None
                improved = (current_stop is not None and target is not None
                            and direction * (current_stop - target) >= -1e-8
                            and (prior_stop is None or direction * (current_stop - prior_stop) > 0)
                            and prior is not None and prior.returnOnMarginPct >= 12.0)
                if (prior is None or current is None or not improved
                        or _position_take_profit(prior) != _position_take_profit(current)):
                    action_status = "uncertain"
            if action_status == "confirmed" and record.action == "open" and current is not None:
                details["entry_px"] = current.entryPx
                details["size_usd"] = current.sizeUsd
                details["leverage"] = current.leverage
            if action_status == "confirmed" and record.action == "close" and prior is not None:
                details["size_usd"] = prior.sizeUsd
                details["leverage"] = prior.leverage
                opened_row = self._confirmed_open_row("paper", record.coin, prior.side)
                closed_trade = matched_close_trade(opened_row, after)
                if closed_trade is not None:
                    details["pnl_usd"] = closed_trade.pnlUsd
            if record.action in {"open", "close", "set_protection"} and (record.executed or not is_signal):
                event = "open" if is_signal else record.action
                self._append("paper", event=event, status=action_status, **details)
            if action_status == "uncertain":
                raise UncertainWrite("paper: legacy runner action postcondition is uncertain")
            if action_status == "confirmed" and record.action == "open":
                opened = next(p for p in after.positions if p.coin == record.coin)
                self.owned_positions.setdefault("paper", {})[opened.coin] = (opened.coin, opened.side, record.run_id)
            elif action_status == "confirmed" and record.action == "close":
                self.owned_positions.get("paper", {}).pop(record.coin, None)
            if action_status == "confirmed" and record.action in {"open", "close", "set_protection"}:
                self._send_confirmed_trade_event("paper", record.action, record.coin,
                                                 record.decision.side or "position",
                                                 record.decision.reason or "Privyn confirmed")

    def _send_hourly_report(self, now: datetime) -> None:
        accounts = {strategy: self._fresh_paper_account(strategy) for strategy in STRATEGIES}
        rows = {strategy: self.csv.rows(strategy) if self.csv else [] for strategy in STRATEGIES}
        self._notify("report", hourly_report_text(
            rows, accounts, now, run_started_at=self.run_started_utc,
        ))

    def _finish(self) -> dict[str, list[dict[str, Any]]]:
        remaining: dict[str, list[dict[str, Any]]] = {}
        unverified: list[str] = []
        for strategy in STRATEGIES:
            try:
                account = self._fresh_paper_account(strategy)
                remaining[strategy] = [p.model_dump(by_alias=True) for p in account.positions]
            except Exception:
                remaining[strategy] = []
                unverified.append(strategy)
        if self.csv is not None:
            handoff = self.csv.run_directory / "open_positions_at_deadline.json"
            payload = {
                "run_id": self.run_id,
                "disposition": "leave existing Paper positions protected; do not force-close",
                "positions_by_strategy": remaining,
                "unverified_accounts": unverified,
            }
            handoff.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if unverified:
            raise SuiteError("final Paper positions could not be verified for: " + ", ".join(unverified))
        return remaining

    @contextmanager
    def _lock(self):
        self.output_root.mkdir(parents=True, exist_ok=True)
        path = self.output_root / ".runner.lock"
        with path.open("a") as lock_file:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SuiteError("another Privyn Paper suite already holds the lock") from None
            yield

    def run_for(self, duration_seconds: int = RUN_SECONDS) -> dict[str, list[dict[str, Any]]]:
        if duration_seconds <= 0:
            raise ValueError("duration must be positive")
        config_path = Path("logs/runner_patched_paper/autotrader/privyn_paper.yaml")
        if not config_path.is_file():
            raise SuiteError("the existing Privyn Paper runner config is missing")
        base_config = load_config(config_path)
        with self._lock():
            self.preflight()
            self.run_id = uuid.uuid4().hex
            run_directory = self.output_root / "runs" / (utc_iso(self.wall_time()).replace(":", "-") + "-" + self.run_id[:8])
            self.csv = SuiteCsv(run_directory, self.run_id, wall_time=self.wall_time)
            if self.adopt_existing:
                for strategy, account in self.last_accounts.items():
                    for pos in account.positions:
                        signal_id = f"adopted:{strategy}:{pos.coin}:{pos.side}"
                        self.owned_positions.setdefault(strategy, {})[pos.coin] = (pos.coin, pos.side, signal_id)
                        self._append(
                            strategy,
                            event="open",
                            status="confirmed",
                            signal_id=signal_id,
                            coin=pos.coin,
                            side=pos.side,
                            entry_px=pos.entryPx,
                            leverage=pos.leverage,
                            size_usd=pos.sizeUsd,
                            stop_loss_pct=_protection_distance_pct(pos, "sl") or "",
                            take_profit_pct=_protection_distance_pct(pos, "take_profit") or "",
                            reason="adopted existing open Paper position at startup",
                        )
            self.legacy_store = DecisionStore(
                sqlite_path=run_directory / "paper_decisions.sqlite3",
                jsonl_path=run_directory / "paper_decisions.jsonl",
            )
            self.legacy_config = custom_strategy_config(base_config)
            paper_profile = STRATEGY_RISK_PROFILES["paper"]
            self.legacy_config.risk.max_leverage_cap = int(paper_profile["max_leverage"])
            self.legacy_config.risk.fixed_notional_usd = float(paper_profile["notional_usd"])
            self.legacy_config.risk.min_rr_ratio = float(paper_profile["min_rr_ratio"])
            self.legacy_config.rule_min_score = max(base_config.rule_min_score, 72.0)
            self.legacy_config.screener.min_screener_score = max(base_config.screener.min_screener_score, 62.0)
            self.legacy_config.schedule_interval_minutes = max(1, base_config.schedule_interval_minutes)
            self.legacy_config.storage.sqlite_path = str(run_directory / "paper_decisions.sqlite3")
            self.legacy_config.storage.jsonl_path = str(run_directory / "paper_decisions.jsonl")
            self.legacy_config.storage.paper_db_path = str(run_directory / "paper_portfolio.sqlite3")
            started = self.monotonic()
            deadline = started + duration_seconds
            self.run_started_utc = utc_iso(self.wall_time())
            next_legacy = started
            next_report_slot = int(self.wall_time() // 3600) + 1
            try:
                while self.monotonic() < deadline:
                    now = int(self.wall_time())
                    try:
                        active: dict[str, list[Position]] = {}
                        accounts: dict[str, AccountState] = {}
                        for strategy in STRATEGIES:
                            account = self._fresh_paper_account(strategy)
                            accounts[strategy] = account
                            active[strategy] = list(account.positions)
                        snapshot = self.scanner.scan(now, active)
                        self._cycle_custom(now, snapshot, accounts)
                    except (TransientReadError, OSError, ValueError) as err:
                        print(f"[{utc_iso(self.wall_time())}] WARN custom cycle skipped: {type(err).__name__}", flush=True)
                    if int(self.wall_time() // 3600) >= next_report_slot:
                        try:
                            self._send_hourly_report(utc_now())
                        except (TransientReadError, OSError, ValueError) as err:
                            print(f"[{utc_iso(self.wall_time())}] WARN hourly report skipped: {type(err).__name__}", flush=True)
                        next_report_slot = int(self.wall_time() // 3600) + 1
                    remaining = deadline - self.monotonic()
                    if remaining > 0:
                        self.sleep(min(self.poll_seconds, remaining))
            except BaseException:
                try:
                    self._finish()
                except Exception:
                    pass
                # No raw exception is emitted because transport errors may contain account data.
                raise
            return self._finish()


def _runtime_configuration() -> tuple[dict[str, PaperOnlyMcpClient], dict[str, TelegramGateway]]:
    dotenv = _load_dotenv()
    env = {**dotenv, **os.environ}
    url = env.get("PRIVYN_MCP_URL", "").strip()
    missing: list[str] = []
    clients: dict[str, PaperOnlyMcpClient] = {}
    for strategy, key_name in STRATEGY_TOKEN_ENV.items():
        token = env.get(key_name, "").strip()
        if not token:
            missing.append(key_name)
        elif url:
            clients[strategy] = PaperOnlyMcpClient(url=url, token=token)
    if not url:
        missing.append("PRIVYN_MCP_URL")
    if missing:
        raise PreflightError(["missing explicit configuration: " + ", ".join(missing)])
    report_destination_file = Path(env.get("REPORTNENO_DESTINATION_FILE", str(REPORT_DESTINATION_FILE)))
    try:
        report_destination = json.loads(report_destination_file.read_text(encoding="utf-8"))
        report_chat_id = str(report_destination["chat_id"])
    except (OSError, ValueError, KeyError, TypeError):
        report_chat_id = ""
    configured_report_chat = env.get("REPORTNENO_TELEGRAM_CHAT_ID", "").strip()
    if configured_report_chat and configured_report_chat != report_chat_id:
        raise PreflightError(["report destination does not match the paired private chat"])
    destinations = {
        "trade": TelegramGateway(
            env.get("TELEGRAM_BOT_TOKEN", "").strip(),
            env.get("TELEGRAM_CHAT_ID", "").strip(),
            TRADE_BOT_USERNAME,
        ),
        "report": TelegramGateway(
            env.get("REPORTNENO_TELEGRAM_BOT_TOKEN", "").strip(),
            report_chat_id,
            REPORT_BOT_USERNAME,
            require_private=True,
        ),
    }
    return clients, destinations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight-only", action="store_true",
                      help="Read-only checks; never submit Paper writes")
    mode.add_argument("--start-paper-24h", action="store_true",
                      help="Explicitly start the isolated 24-hour Paper cohort")
    parser.add_argument("--output-root", type=Path, default=Path("logs/privyn_paper_suite"))
    parser.add_argument("--poll-seconds", type=int, default=DEFAULT_POLL_SECONDS)
    parser.add_argument("--adopt-existing", action="store_true",
                        help="Adopt existing open Paper positions (within 1-per-strategy cap) instead of failing preflight")
    args = parser.parse_args(argv)
    try:
        clients, destinations = _runtime_configuration()
        scanner = ExistingStrategyScanner()
        config_path = Path("logs/runner_patched_paper/autotrader/privyn_paper.yaml")
        if not config_path.is_file():
            raise SuiteError("the existing Privyn Paper runner config is missing")
        config = load_config(config_path)
        from autotrader import runner
        if args.preflight_only:
            result = preflight_suite(clients, destinations, require_empty=not args.adopt_existing)
            print(json.dumps({"status": "ready", "accounts": list(result.accounts)}, ensure_ascii=False))
            return 0
        suite = PrivynPaperSuite(
            clients, destinations, scanner=scanner, config=config,
            output_root=args.output_root,
            legacy_cycle=runner.run_cycle,
            poll_seconds=args.poll_seconds,
            adopt_existing=args.adopt_existing,
        )
        remaining = suite.run_for(RUN_SECONDS)
        print(json.dumps({"status": "completed", "remaining_positions": remaining}, ensure_ascii=False))
        return 0
    except PreflightError as error:
        print(str(error))
        return 2
    except SuiteError as error:
        print(str(error))
        return 3


if __name__ == "__main__":
    raise SystemExit(main())

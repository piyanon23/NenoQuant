"""Scan nenoQuant signals and record account checks without submitting orders."""

from __future__ import annotations

import argparse
import csv
import fcntl
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from autotrader.backtest import precompute_indicators
from autotrader.local_market_data import MarketData
from autotrader.local_paper import utc
from autotrader.local_strategies import Candle, bollinger
from autotrader.mcp_client import PrivynHttpMcpClient
from autotrader.notifier import _tg_api
from autotrader.position_manager import _breakeven_action
from autotrader.research_candidates import EXTRA_STRATEGIES
from autotrader.research_paper import COINS, INTERVAL, SIGNAL_WINDOW_SECONDS, closed_candles
from autotrader.schemas import AccountState, RiskConfig


STRATEGIES = (
    "vwap_reclaim", "ema_rsi_reject", "bollinger_reversion", "adx_trend_continuation", "paper"
)
FIELDS = ("time_utc", "strategy", "event", "scan", "coin", "side", "bar_open_utc",
          "action", "account_mode", "budget_usd", "max_leverage", "reason")
ENDPOINT = "https://api.privynapp.com/v1/mcp"
PROFIT_PROTECTION = RiskConfig(breakeven_trigger_roe_pct=12.0, breakeven_lock_buffer_pct=0.15)


def account_rows(strategy: str, vault: Path, protection_preview: bool = False) -> list[dict]:
    key = (vault / f"PRIVYN_{strategy.upper()}_TOKEN").read_text().strip()
    if not key:
        raise ValueError("Missing token")
    client = PrivynHttpMcpClient(url=ENDPOINT, token=key, dry_run=True, timeout_sec=10)
    account = client._call_tool("get_account", {})
    mode = account.get("mode")
    if mode not in ("paper", "live", "real"):
        raise ValueError("Account mode unavailable")
    agent = account["agent"]
    rows = [{"event": "account_checked", "account_mode": mode, "action": "read_only",
             "budget_usd": float(agent["budgetUsd"]), "max_leverage": int(agent["maxLeverage"])}]
    if protection_preview and account.get("positions"):
        state = AccountState.model_validate(account)
        for position in state.positions:
            if position.returnOnMarginPct < PROFIT_PROTECTION.breakeven_trigger_roe_pct:
                continue
            market = client.get_market(position.coin)
            action = _breakeven_action(position, market, state.rules, PROFIT_PROTECTION)
            if action is None or action.stopLossPct is None:
                continue
            distance_pct = round(action.stopLossPct, 4)
            direction = 1 if position.side == "long" else -1
            stop_price = market.price * (1 - direction * distance_pct / 100)
            if direction * (stop_price - position.entryPx) <= 0:
                continue
            rows.append({"event": "protection_preview", "account_mode": mode,
                         "action": "no_order", "coin": position.coin, "side": position.side,
                         "reason": f"Proposed SL {distance_pct:g}% from market price "
                                   f"(estimated stop {stop_price:.8g})"})
    return rows


def signals() -> dict[str, list[dict]]:
    feed = MarketData()
    now = int(time.time())
    result = {name: [] for name in STRATEGIES}
    if now % INTERVAL <= SIGNAL_WINDOW_SECONDS:
        for coin, bars in closed_candles(feed, now).items():
            closed_at = bars[-1]["t"] // 1000 + INTERVAL
            if not 0 <= time.time() - closed_at <= SIGNAL_WINDOW_SECONDS:
                continue
            indicators = precompute_indicators(bars)
            for name in ("vwap_reclaim", "ema_rsi_reject", "adx_trend_continuation"):
                entry_rule, _ = EXTRA_STRATEGIES[name]
                side, stop, target = entry_rule(indicators, -1)
                if side:
                    result[name].append({"scan": "Hyperliquid 15m", "coin": coin, "side": side,
                                         "bar_open_utc": utc(closed_at - INTERVAL),
                                         "reason": f"SL {stop:g}% | TP {target:g}%"})

    feed._prices()
    for coin in feed.pool:
        now = int(time.time())
        boundary = now // 300 * 300
        raw = feed._hyper(type="candleSnapshot", req={
            "coin": coin, "interval": "5m", "startTime": (boundary - 22 * 300) * 1000,
            "endTime": now * 1000,
        })
        bars = [Candle(int(row["t"]) // 1000, float(row["h"]), float(row["l"]), float(row["c"]))
                for row in raw if int(row["T"]) < now * 1000]
        if not bars or bars[-1].opened != (int(time.time()) // 300 - 1) * 300:
            continue
        signal = bollinger(bars, None, coin)
        if signal:
            result["bollinger_reversion"].append({
                "scan": "Hyperliquid 5m", "coin": coin,
                "side": "long" if signal.legs[0][1] == 1 else "short",
                "bar_open_utc": utc(signal.key), "reason": signal.reason,
            })
    return result


def record(output: Path, strategy: str, row: dict) -> bool:
    with (output / f"{strategy}.csv").open("a+", newline="", encoding="utf-8") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        file.seek(0)
        reader = csv.DictReader(file)
        if row["event"] == "signal":
            identity = ("event", "coin", "side", "bar_open_utc")
            if any(all(old.get(key) == row[key] for key in identity) for old in reader):
                return False
        file.seek(0, 2)
        writer = csv.DictWriter(file, FIELDS)
        if file.tell() == 0:
            writer.writeheader()
        writer.writerow({"time_utc": utc(time.time()), "strategy": strategy, **row})
        return True


def send_signals(vault: Path, destination: Path, alerts: list[str]) -> None:
    key = (vault / "NENOQUANTROOM_TELEGRAM_BOT_TOKEN").read_text().strip()
    bot = _tg_api(key, "getMe")
    paired = json.loads(destination.read_text())
    if not bot.get("ok") or bot["result"]["username"] != "nenoquantroom_bot":
        raise ValueError("Unexpected Telegram bot")
    if paired.get("bot") != "nenoquantroom_bot" or int(paired["chat_id"]) <= 0:
        raise ValueError("Private destination unavailable")
    for start in range(0, len(alerts), 10):
        response = _tg_api(key, "sendMessage", {
            "chat_id": str(paired["chat_id"]),
            "text": "สัญญาณ nenoQuant | รอบตรวจสอบ\n" + "\n".join(alerts[start:start + 10]),
        })
        if not response.get("ok") or response["result"]["chat"]["id"] != int(paired["chat_id"]):
            raise ValueError("Telegram delivery not confirmed")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--scan", action="store_true")
    parser.add_argument("--protection-preview", action="store_true",
                        help="Log proposed Privyn-style stop improvements without submitting them")
    parser.add_argument("--telegram-destination", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    errors = 0
    with ThreadPoolExecutor() as pool:
        checks = [pool.submit(account_rows, name, args.vault, args.protection_preview)
                  for name in STRATEGIES]
        for name, check in zip(STRATEGIES, checks):
            try:
                rows = check.result()
            except Exception as error:
                rows = [{"event": "account_error", "action": "read_only",
                         "reason": type(error).__name__}]
                errors += 1
            for row in rows:
                record(args.output, name, row)
                print(name, row)
    if args.scan:
        try:
            alerts = []
            for name, rows in signals().items():
                for row in rows:
                    if record(args.output, name, {**row, "event": "signal", "action": "no_order"}):
                        alerts.append(f"{name} | {row['scan']} | {row['coin']} {row['side']} | "
                                      f"{row['reason']} | ยังไม่ได้ส่งคำสั่ง")
            if args.telegram_destination and alerts:
                send_signals(args.vault, args.telegram_destination, alerts)
            print(f"New signals: {len(alerts)}")
        except Exception as error:
            print(f"Preview failed: {type(error).__name__}")
            errors += 1
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())

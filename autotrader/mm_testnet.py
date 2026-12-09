"""Market making with real order acknowledgements and fills on Hyperliquid Testnet."""
from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN
from pathlib import Path
from typing import Callable, TextIO
from uuid import uuid4

from autotrader.mm_paper import BookTop, MarketMakerConfig, PaperMarketMaker, Quote

TESTNET_URL = "https://api.hyperliquid-testnet.xyz"
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
FILL_OVERLAP_MS = 30_000
CANCEL_AFTER_MS = 45_000


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def number(value: object) -> float:
    result = float(str(value))
    if not math.isfinite(result):
        raise ValueError("Hyperliquid returned a non-finite number.")
    return result


def round_quote(quote: Quote, buy: bool, size_decimals: int, max_order_usd: float) -> tuple[float, float]:
    price = Decimal(str(quote.price))
    places = max(0, min(6 - size_decimals, 4 - price.adjusted()))
    price = price.quantize(Decimal(1).scaleb(-places), rounding=ROUND_DOWN if buy else ROUND_CEILING)
    if not price:
        return 0.0, 0.0
    size = min(Decimal(str(quote.qty)), Decimal(str(max_order_usd)) / price)
    size = size.quantize(Decimal(1).scaleb(-size_decimals), rounding=ROUND_DOWN)
    return float(price), float(size)


def check_exchange(response: dict, action: str) -> dict:
    if response.get("status") != "ok":
        raise RuntimeError(f"{action} rejected: {response.get('response', 'unknown error')}")
    return response["response"]


@dataclass(frozen=True)
class AccountSnapshot:
    equity: float
    available: float
    inventory: float = 0.0
    unrealized: float = 0.0
    leverage: int | None = None
    margin_mode: str | None = None


class TestnetMarketMaker:
    def __init__(
        self, exchange, cloid_factory: Callable, address: str, config: MarketMakerConfig,
        leverage: int, max_loss_usd: float, log: TextIO,
    ) -> None:
        if exchange.base_url != TESTNET_URL or exchange.info.base_url != TESTNET_URL:
            raise ValueError("Both API clients must point to Hyperliquid Testnet.")
        self.exchange = exchange
        self.info = exchange.info
        self.cloid_factory = cloid_factory
        self.address = address
        self.config = config
        self.leverage = leverage
        self.max_loss_usd = max_loss_usd
        self.log = log
        self.strategy = PaperMarketMaker(config)
        self.active: list = []
        self.start_ms = now_ms()
        self.fill_cursor = self.start_ms
        self.funding_cursor = self.start_ms
        self.next_funding_poll = self.start_ms
        self.seen_fills: dict[int, int] = {}
        self.seen_funding: set[tuple[int, str]] = set()
        self.fill_count = 0
        self.fees_usdc = 0.0
        self.funding_usdc = 0.0
        self.starting_equity = 0.0
        self.peak_equity = 0.0
        self.drawdown = 0.0
        self.cancel_armed = False
        self.size_decimals = 0

    def record(self, event: str, **data) -> None:
        self.log.write(json.dumps({"time_ms": now_ms(), "event": event, **data}, allow_nan=False) + "\n")
        self.log.flush()

    def account(self) -> AccountSnapshot:
        payload = self.info.user_state(self.address)
        equity = number(payload["marginSummary"]["accountValue"])
        available = number(payload["withdrawable"])
        snapshot = AccountSnapshot(equity, available)
        for record in payload["assetPositions"]:
            position = record["position"]
            size = number(position["szi"])
            if not size:
                continue
            if position["coin"] != self.config.coin:
                raise RuntimeError("The dedicated Testnet account has a position in another market.")
            snapshot = AccountSnapshot(equity, available, size, number(position["unrealizedPnl"]),
                                       int(position["leverage"]["value"]), position["leverage"]["type"])
        return snapshot

    def prepare(self) -> None:
        market = next((item for item in self.info.meta()["universe"]
                       if item["name"] == self.config.coin and not item.get("isDelisted")), None)
        if market is None or not 1 <= self.leverage <= market["maxLeverage"]:
            raise ValueError("Choose an active Testnet market and a supported leverage.")
        self.size_decimals = int(market["szDecimals"])
        if not 0 <= self.size_decimals <= 6:
            raise ValueError("Unsupported size precision for this perpetual market.")
        account = self.account()
        if account.inventory or self.info.open_orders(self.address):
            raise RuntimeError("Start with a dedicated Testnet account with no positions or open orders.")
        if account.equity <= 0 or account.available <= 0:
            raise RuntimeError("The Testnet account has no available collateral.")
        if self.max_loss_usd >= account.equity:
            raise ValueError("The session loss limit must be below starting account equity.")
        self.starting_equity = self.peak_equity = account.equity
        self.record("session_started", coin=self.config.coin, leverage=self.leverage,
                    margin_mode="isolated", starting_equity_usd=account.equity,
                    max_loss_usd=self.max_loss_usd, order_usd=self.config.order_usd,
                    max_inventory_usd=self.config.max_inventory_usd)
        check_exchange(self.exchange.update_leverage(self.leverage, self.config.coin, is_cross=False),
                       "Set isolated leverage")

    def cancel_quotes(self) -> None:
        if self.active:
            requests = [{"coin": self.config.coin, "cloid": cloid} for cloid in self.active]
            check_exchange(self.exchange.bulk_cancel_by_cloid(requests), "Cancel quotes")
        # A cancel may report that an order already filled. Confirm the open-order set
        # on the exchange before using fresh inventory to size replacement orders.
        if self.info.open_orders(self.address):
            raise RuntimeError("Open orders remain on the dedicated account. Quoting stopped.")
        self.active.clear()

    def collect(self, *, funding: bool = False) -> None:
        start = max(self.start_ms, self.fill_cursor - FILL_OVERLAP_MS)
        fills = self.info.user_fills_by_time(self.address, start, aggregate_by_time=False)
        if len(fills) >= 2000:
            raise RuntimeError("Fill history hit the response limit. Inspect the account history before restarting.")
        newest = self.fill_cursor
        for item in sorted(fills, key=lambda item: (item["time"], item["tid"])):
            stamp, trade = item["time"], item["tid"]
            newest = max(newest, stamp)
            if item["coin"] == self.config.coin and stamp >= start and trade not in self.seen_fills:
                fee = number(item["fee"]) if item["feeToken"].strip() == "USDC" else 0.0
                self.record("fill", coin=item["coin"], exchange_time_ms=stamp, trade_id=trade,
                            order_id=item["oid"], side={"B": "buy", "A": "sell"}[item["side"]],
                            price=item["px"], quantity=item["sz"], fee=item["fee"],
                            fee_token=item["feeToken"], exchange_closed_pnl=item["closedPnl"],
                            crossed=item["crossed"])
                self.seen_fills[trade] = stamp
                self.fill_count += 1
                self.fees_usdc += fee
        self.fill_cursor = newest
        cutoff = newest - FILL_OVERLAP_MS
        self.seen_fills = {trade: stamp for trade, stamp in self.seen_fills.items() if stamp >= cutoff}

        if funding or now_ms() >= self.next_funding_poll:
            start = max(self.start_ms, self.funding_cursor - FILL_OVERLAP_MS)
            for item in self.info.user_funding_history(self.address, start):
                stamp, identity = item["time"], item["hash"]
                self.funding_cursor = max(stamp, self.funding_cursor)
                delta = item["delta"]
                if delta["coin"] == self.config.coin and stamp >= start and (stamp, identity) not in self.seen_funding:
                    amount = number(delta["usdc"])
                    self.record("funding", exchange_time_ms=stamp, funding_id=identity, **delta)
                    self.seen_funding.add((stamp, identity))
                    self.funding_usdc += amount
            self.next_funding_poll = now_ms() + 60_000

    def record_account(self, account: AccountSnapshot) -> float:
        result = account.equity - self.starting_equity
        self.peak_equity = max(self.peak_equity, account.equity)
        self.drawdown = max(self.drawdown, (self.peak_equity - account.equity) / self.peak_equity * 100)
        self.record("account", equity_usd=account.equity, equity_change_usd=result,
                    unrealized_pnl_usd=account.unrealized, inventory=account.inventory,
                    available_usd=account.available, max_drawdown_pct=self.drawdown,
                    fills=self.fill_count, fees_usdc=self.fees_usdc, funding_usdc=self.funding_usdc)
        return result

    def tick(self) -> float:
        self.cancel_quotes()
        self.collect()
        account = self.account()
        result = self.record_account(account)
        if result <= -self.max_loss_usd:
            raise RuntimeError("Session loss limit reached. Open quotes were canceled; check remaining position.")
        if account.inventory and (account.leverage != self.leverage or account.margin_mode != "isolated"):
            raise RuntimeError("The exchange position no longer uses the configured isolated leverage.")

        raw = self.info.l2_snapshot(self.config.coin)
        bid, ask = (levels[0] for levels in raw["levels"])
        book = BookTop(number(bid["px"]), number(ask["px"]), number(bid["sz"]), number(ask["sz"]), int(raw["time"]))
        if abs(now_ms() - book.timestamp_ms) > 15_000:
            raise RuntimeError("The Testnet order book is stale. Quoting stopped.")
        requests = []
        for buy, quote in zip((True, False), self.strategy.quotes_for_position(book, account.inventory)):
            if quote is None:
                continue
            price, size = round_quote(quote, buy, self.size_decimals, self.config.order_usd)
            if size > 0:
                requests.append({"coin": self.config.coin, "is_buy": buy, "sz": size, "limit_px": price,
                                 "order_type": {"limit": {"tif": "Alo"}}, "reduce_only": False,
                                 "cloid": self.cloid_factory("0x" + uuid4().hex)})
        required_margin = sum(order["sz"] * order["limit_px"] for order in requests) / self.leverage
        if requests and required_margin < account.available:
            check_exchange(self.exchange.schedule_cancel(now_ms() + CANCEL_AFTER_MS), "Arm automatic cancel")
            self.cancel_armed = True
            # Record IDs before submission so an ambiguous timeout can still be canceled.
            self.active = [order["cloid"] for order in requests]
            response = check_exchange(self.exchange.bulk_orders(requests), "Place quotes")
            statuses = response["data"]["statuses"]
            if len(statuses) != len(requests) or any(
                not isinstance(status, dict) or not {"resting", "filled"}.intersection(status)
                for status in statuses
            ):
                raise RuntimeError(f"An order was rejected or its status was ambiguous: {statuses}")
            self.record("quotes", orders=[{**order, "cloid": order["cloid"].to_raw()}
                                           for order in requests], statuses=statuses)
        elif requests:
            self.record("quotes_skipped", reason="insufficient available margin", margin_usd=required_margin)
        return result

    def close(self) -> None:
        if self.active or self.cancel_armed:
            self.cancel_quotes()
            if self.cancel_armed:
                check_exchange(self.exchange.schedule_cancel(None), "Disarm automatic cancel")
                self.cancel_armed = False
        if self.starting_equity:
            self.collect(funding=True)
            account = self.account()
            self.record_account(account)
            self.record("session_stopped", remaining_inventory=account.inventory)


def build_exchange(address: str, key: str):
    from eth_account import Account
    from hyperliquid.exchange import Exchange
    from hyperliquid.utils.types import Cloid

    try:
        wallet = Account.from_key(key)
    except (TypeError, ValueError):
        raise ValueError("Invalid Testnet API wallet key.") from None
    if wallet.address.lower() == address.lower():
        raise ValueError("Use a delegated Testnet API wallet instead of the account wallet key.")
    return Exchange(wallet, TESTNET_URL, account_address=address, timeout=4), Cloid.from_str


def run_session(args, config: MarketMakerConfig, exchange, cloid_factory, logs: Path) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = logs / f"mm_testnet_{stamp}_{uuid4().hex[:8]}.jsonl"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as report:
        bot = TestnetMarketMaker(exchange, cloid_factory, args.account, config, args.leverage,
                                 args.max_loss_usd, report)
        try:
            bot.prepare()
            print(f"Hyperliquid Testnet {config.coin} isolated {args.leverage}x | report: {path}", flush=True)
            deadline = time.monotonic() + args.minutes * 60
            while time.monotonic() < deadline:
                started = time.monotonic()
                result = bot.tick()
                print(f"Fills {bot.fill_count} | Fees {bot.fees_usdc:+.4f} | Funding {bot.funding_usdc:+.4f} "
                      f"| Equity change {result:+.4f} USDC | Max drawdown {bot.drawdown:.3f}%", flush=True)
                delay = min(deadline, started + config.interval_sec) - time.monotonic()
                time.sleep(max(0.0, delay))
        except KeyboardInterrupt:
            pass
        finally:
            bot.close()
    print(f"Session ended | report: {path} | check any remaining Testnet position", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", required=True, help="Dedicated Testnet account public address")
    parser.add_argument("--key-file", required=True, type=Path, help="Private file containing the delegated Testnet API key")
    parser.add_argument("--coin", default="BTC")
    parser.add_argument("--leverage", type=int, required=True, help="Isolated leverage for this Testnet market")
    parser.add_argument("--max-loss-usd", type=number, required=True, help="USDC session loss that stops quoting")
    parser.add_argument("--order-usd", type=number, default=25.0, help="Per-order notional in USDC")
    parser.add_argument("--base-spread-bps", type=number, default=10.0, help="Base half-spread")
    parser.add_argument("--max-inventory-usd", type=number, default=100.0, help="Limit for increasing exposure")
    parser.add_argument("--minutes", type=number, default=10.0, help="Maximum duration in minutes")
    args = parser.parse_args(argv)
    if (not ADDRESS.fullmatch(args.account) or args.leverage < 1
            or args.minutes <= 0 or args.max_loss_usd <= 0):
        parser.error("Use a valid Testnet address and positive leverage, duration and loss limit.")

    try:
        from hyperliquid.utils.error import Error as SdkError
    except ImportError:
        print("Install hyperliquid-python-sdk==0.24.1 to use the Testnet mode.", file=sys.stderr)
        return 1

    try:
        config = MarketMakerConfig(coin=args.coin, order_usd=args.order_usd, base_spread_bps=args.base_spread_bps,
                                   max_inventory_usd=args.max_inventory_usd)
        if ":" in config.coin:
            raise ValueError("This Testnet mode supports native perpetual markets only.")
        with args.key_file.open(encoding="utf-8") as secret:
            if os.fstat(secret.fileno()).st_mode & 0o077:
                raise ValueError("The Testnet API key file must be readable only by its owner.")
            exchange, cloid_factory = build_exchange(args.account, secret.read().strip())
        logs = Path("logs")
        logs.mkdir(exist_ok=True)
        with (logs / f".mm_testnet_{args.account.lower()}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            run_session(args, config, exchange, cloid_factory, logs)
    except ImportError:
        print("Install hyperliquid-python-sdk==0.24.1 to use the Testnet mode.", file=sys.stderr)
        return 1
    except (SdkError, OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError) as exc:
        print(f"Testnet Market Maker stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Unit tests for the isolated Live Combo I05 + J01 + F01 runner."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from autotrader.privyn_live_i05 import (
    COOLDOWN_SECONDS,
    EXPECTED_AGENT_NAME,
    MAX_HOLD_SECONDS,
    STOP_LOSS_PCT,
    TAKE_PROFIT_PCT,
    LiveI05Runner,
    LiveRunnerError,
    LiveSignal,
    compute_live_order_params,
    validate_live_account,
)
from autotrader.schemas import AccountRules, AccountState, AgentInfo, MarketDetail, Position, RecentTrade


def _account(
    *,
    mode: str = "real",
    agent_name: str = EXPECTED_AGENT_NAME,
    equity: float = 10.78,
    free_margin: float = 10.78,
    max_lev: int = 50,
    positions: list[Position] | None = None,
    recent_trades: list[RecentTrade] | None = None,
) -> AccountState:
    return AccountState(
        mode=mode,  # type: ignore[arg-type]
        equityUsd=equity,
        freeMarginUsd=free_margin,
        agent=AgentInfo(name=agent_name, maxLeverage=max_lev, maxTradeMarginUsd=50.0),
        positions=positions or [],
        recentTrades=recent_trades or [],
        rules=AccountRules(minOrderUsd=11.0, takeProfit="on"),
    )


def _market(coin: str = "BTC", price: float = 47000.0) -> MarketDetail:
    return MarketDetail(
        coin=coin,
        price=price,
        maxLeverage=40 if coin == "BTC" else 20,
        maxStopLossPctAt={"10x": 6.0, "15x": 4.0, "20x": 2.7},
    )


class FakeLiveClient:
    def __init__(self, account: AccountState, markets: dict[str, MarketDetail] | None = None):
        self.account = account
        self.markets = markets or {"BTC": _market("BTC", 47000.0), "SOL": _market("SOL", 60.0)}
        self.opens: list[dict[str, Any]] = []
        self.closes: list[dict[str, Any]] = []
        self.protections: list[dict[str, Any]] = []
        self.fail_get_account_times = 0

    def get_account(self) -> AccountState:
        if self.fail_get_account_times > 0:
            self.fail_get_account_times -= 1
            raise RuntimeError("hyperliquid_busy")
        validate_live_account(self.account)
        return self.account

    def get_market(self, coin: str) -> MarketDetail:
        return self.markets[coin]

    def open_position(self, **kwargs: Any) -> dict[str, Any]:
        self.opens.append(kwargs)
        m = self.markets[kwargs["coin"]]
        direction = 1 if kwargs["side"] == "long" else -1
        pos = Position(
            coin=kwargs["coin"],
            side=kwargs["side"],
            sizeUsd=kwargs["size_usd"],
            leverage=kwargs["leverage"],
            entryPx=m.price,
            markPx=m.price,
            stopLossPct=kwargs["stop_loss_pct"],
            takeProfitPct=kwargs["take_profit_pct"],
            protection=[
                {"kind": "sl", "price": m.price * (1 - direction * kwargs["stop_loss_pct"] / 100)},
                {"kind": "tp", "price": m.price * (1 + direction * kwargs["take_profit_pct"] / 100)},
            ],
        )
        self.account = self.account.model_copy(update={"positions": [pos]})
        return {"ok": True, "status": "done"}

    def close_position(self, **kwargs: Any) -> dict[str, Any]:
        self.closes.append(kwargs)
        self.account = self.account.model_copy(update={"positions": []})
        return {"ok": True, "status": "done"}

    def set_protection(self, **kwargs: Any) -> dict[str, Any]:
        self.protections.append(kwargs)
        pos = self.account.positions[0]
        market = self.markets[pos.coin]
        direction = 1 if pos.side == "long" else -1
        orders = [
            {"kind": "sl", "price": market.price * (1 - direction * kwargs["stop_loss_pct"] / 100)},
        ]
        if "take_profit_pct" in kwargs:
            orders.append(
                {"kind": "tp", "price": market.price * (1 + direction * kwargs["take_profit_pct"] / 100)}
            )
        else:
            orders.extend(order for order in pos.model_extra["protection"] if order["kind"] == "tp")
        current = pos.model_copy(update={"protection": orders})
        self.account = self.account.model_copy(update={"positions": [current]})
        return {"ok": True, "status": "done"}


class LiveComboTests(unittest.TestCase):
    def test_validate_live_account_locks_mode_and_name(self) -> None:
        validate_live_account(_account())
        with self.assertRaises(LiveRunnerError):
            validate_live_account(_account(mode="paper"))
        with self.assertRaises(LiveRunnerError):
            validate_live_account(_account(agent_name="other-live-agent"))

    def test_compute_live_order_params_80pct_for_i05_and_j01(self) -> None:
        lev_i05, size_i05 = compute_live_order_params(_account(), _market("BTC"))
        self.assertEqual(lev_i05, 15)
        self.assertGreaterEqual(float(size_i05), 125.0)
        self.assertLessEqual(float(size_i05), 135.0)

        lev_j01, size_j01 = compute_live_order_params(
            _account(), _market("SOL", 60.0), target_leverage=10, stop_loss_pct=1.3
        )
        self.assertEqual(lev_j01, 10)
        self.assertGreaterEqual(float(size_j01), 82.0)
        self.assertLessEqual(float(size_j01), 90.0)

        lev2, err = compute_live_order_params(_account(equity=2.0, free_margin=2.0), _market("BTC"))
        self.assertIsNone(lev2)
        self.assertIn("floor", str(err))

    def test_preflight_retries_transient_rate_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = FakeLiveClient(_account())
            client.fail_get_account_times = 2
            runner = LiveI05Runner(client, output_dir=Path(tmp), sleep_fn=lambda _: None)
            info = runner.preflight(retries=4)
            self.assertEqual(info["status"], "ready")
            self.assertEqual(info["strategies"], ["I05", "J01", "F01"])

    def test_open_reconcile_and_cooldown_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = FakeLiveClient(_account())
            now = [1_700_000_100]
            runner = LiveI05Runner(
                client,
                output_dir=Path(tmp),
                wall_time=lambda: float(now[0]),
                sleep_fn=lambda _: None,
            )
            info = runner.preflight()
            self.assertEqual(info["planned_leverage"], 15)

            sig = LiveSignal(
                signal_id="I05:BTC:1700000100000:long",
                coin="BTC",
                side="long",
                bar_open_ms=1_700_000_100_000,
                price=47000.0,
                stop_loss_pct=STOP_LOSS_PCT,
                take_profit_pct=TAKE_PROFIT_PCT,
                reason="test signal",
            )
            sig_j01 = LiveSignal(
                signal_id="J01:SOL:1700000100000:long",
                coin="SOL",
                side="long",
                bar_open_ms=1_700_000_100_000,
                price=60.0,
                stop_loss_pct=1.3,
                take_profit_pct=2.2,
                reason="test j01",
                strategy_id="J01",
                target_leverage=10,
                max_hold_seconds=18000,
                exit_mode="breakeven",
            )

            # Both I05 and J01 fire -> strict 1-position cap means ONLY I05 opens
            with patch("autotrader.privyn_live_i05.evaluate_i05_signal", return_value=sig), \
                 patch("autotrader.privyn_live_i05.evaluate_j01_signal", return_value=sig_j01):
                runner.step()
                self.assertEqual(len(client.opens), 1)
                self.assertEqual(client.opens[0]["coin"], "BTC")

                client.account = client.account.model_copy(
                    update={"positions": [], "equityUsd": 12.20, "freeMarginUsd": 12.20}
                )
                now[0] += 60
                runner.step()
                self.assertIsNone(runner.state["open_position"])
                self.assertEqual(runner.state["last_close_ts"], now[0])

                # During cooldown, no new open
                now[0] += 300
                runner.step()
                self.assertEqual(len(client.opens), 1)

                # After cooldown, J01 can open on next 15m bar when I05 has no signal
                now[0] = ((now[0] + COOLDOWN_SECONDS) // 900 + 1) * 900 + 30
                with patch("autotrader.privyn_live_i05.evaluate_i05_signal", return_value=None):
                    runner.step()
                    self.assertEqual(len(client.opens), 2)
                    self.assertEqual(client.opens[1]["coin"], "SOL")
                    self.assertEqual(client.opens[1]["leverage"], 10)

    def test_i05_intrabar_breakeven_preserves_split_targets(self) -> None:
        for side in ("long", "short"):
            with self.subTest(side=side), tempfile.TemporaryDirectory() as tmp:
                direction = 1 if side == "long" else -1
                targets = [{"kind": "tp", "price": 100 + direction * n} for n in (1.4, 2.4)]
                pos = Position(coin="BTC", side=side, entryPx=100, leverage=15,
                               protection=[{"kind": "sl", "price": 100 - direction * 0.9}, *targets])
                prices = [100 + direction * 0.59]
                client = FakeLiveClient(_account(positions=[pos]), {"BTC": _market("BTC", prices[0])})
                runner = LiveI05Runner(client, output_dir=Path(tmp), wall_time=lambda: 1_700_000_100,
                                       mid_price_fetcher=lambda _: prices[0])
                runner.state["open_position"] = {
                    "strategy_id": "I05", "coin": "BTC", "side": side, "entry_px": 100,
                    "opened_ts": 1_700_000_000, "max_hold_seconds": 7200,
                }
                runner.step()
                self.assertEqual(client.protections, [])
                prices[0] = 100 + direction * 0.60
                client.markets["BTC"] = _market("BTC", prices[0])
                runner.step()
                self.assertEqual(len(client.protections), 1)
                self.assertNotIn("take_profit_pct", client.protections[0])
                orders = client.account.positions[0].model_extra["protection"]
                self.assertAlmostEqual(orders[0]["price"], 100, places=4)
                self.assertEqual(orders[1:], targets)
                self.assertIn("i05_stop_verified", runner.csv_path.read_text())
                runner = LiveI05Runner(client, output_dir=Path(tmp), wall_time=lambda: 1_700_000_110,
                                       mid_price_fetcher=lambda _: prices[0])
                runner.step()
                self.assertEqual(len(client.protections), 1)

    def test_j01_repeated_protection_and_max_hold_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = FakeLiveClient(_account())
            now = [1_700_000_100]  # 100s into 15m bar
            runner = LiveI05Runner(
                client,
                output_dir=Path(tmp),
                wall_time=lambda: float(now[0]),
                sleep_fn=lambda _: None,
            )
            def candles(_coin: str, _interval: str, now_ts: float) -> list[dict[str, Any]]:
                last_bar = (int(now_ts) // 900 - 1) * 900_000
                return [
                    {"t": last_bar - n * 900_000, "c": 60.0, "h": 60.5, "l": 59.5}
                    for n in range(4, 0, -1)
                ] + [{"t": last_bar, "c": client.markets["SOL"].price}]

            runner.candle_fetcher = candles
            sig_j01 = LiveSignal(
                signal_id="J01:SOL:1700000100000:long",
                coin="SOL",
                side="long",
                bar_open_ms=1_700_000_100_000,
                price=60.0,
                stop_loss_pct=1.3,
                take_profit_pct=2.2,
                reason="test j01",
                strategy_id="J01",
                target_leverage=10,
                max_hold_seconds=18000,
                exit_mode="breakeven",
            )
            with patch("autotrader.privyn_live_i05.evaluate_i05_signal", return_value=None), \
                 patch("autotrader.privyn_live_i05.evaluate_j01_signal", return_value=sig_j01):
                runner.step()
            self.assertEqual(len(client.opens), 1)
            self.assertEqual(runner.state["open_position"]["strategy_id"], "J01")

            # Use exchange-board protection even when Privyn omits markPx.
            pos = client.account.positions[0].model_copy(update={"markPx": None})
            client.account = client.account.model_copy(update={"positions": [pos]})
            client.markets["SOL"] = _market("SOL", 60.90)
            now[0] += 900
            runner.step()
            self.assertEqual(len(client.protections), 1)
            self.assertNotIn("take_profit_pct", client.protections[0])
            first_orders = client.account.positions[0].model_extra["protection"]
            self.assertAlmostEqual(first_orders[0]["price"], 60.90 * 0.995, places=4)
            self.assertAlmostEqual(first_orders[1]["price"], 61.32, places=4)

            # A second breakout both tightens the stop and extends the TP.
            client.markets["SOL"] = _market("SOL", 61.08)
            now[0] += 900
            runner.step()
            self.assertEqual(len(client.protections), 2)
            second_orders = client.account.positions[0].model_extra["protection"]
            self.assertGreater(second_orders[0]["price"], first_orders[0]["price"])
            self.assertAlmostEqual(second_orders[1]["price"], 61.68, places=4)
            self.assertIn("protection_verified", runner.csv_path.read_text())

            # A restart cannot resend on the same bar. A pullback cannot loosen the SL.
            runner = LiveI05Runner(client, output_dir=Path(tmp), wall_time=lambda: float(now[0]),
                                   candle_fetcher=candles)
            now[0] += 30
            runner.step()
            client.markets["SOL"] = _market("SOL", 60.95)
            now[0] += 900
            runner.step()
            self.assertEqual(len(client.protections), 2)

            # Advance past 5h max hold -> forces close
            now[0] += 18000 + 10
            runner.step()
            self.assertEqual(len(client.closes), 1)
            self.assertIsNone(runner.state["open_position"])

    def test_j01_short_respects_split_targets_and_does_not_retry_uncertain_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            now = 1_700_010_100
            latest = (now // 900 - 1) * 900_000
            orders = [{"kind": "sl", "price": 101.3}, {"kind": "tp", "price": 97.8}]
            pos = Position(coin="SOL", side="short", entryPx=100.0, leverage=10,
                           protection=orders + [{"kind": "tp", "price": 96.5}])
            client = FakeLiveClient(_account(positions=[pos]), {"SOL": _market("SOL", 98.2)})
            bars = [{"t": latest - n * 900_000, "l": 99.0}
                    for n in range(4, 0, -1)] + [{"t": latest, "c": 98.2}]
            runner = LiveI05Runner(client, output_dir=Path(tmp),
                                   candle_fetcher=lambda *_: bars, wall_time=lambda: now)
            runner.state["open_position"] = {
                "strategy_id": "J01", "coin": "SOL", "opened_ts": now - 3600,
                "max_hold_seconds": 18000,
            }
            runner.step()
            self.assertEqual(client.protections, [])

            client.account.positions[0] = pos.model_copy(update={"protection": orders})
            client.account.rules = AccountRules(takeProfit="off")
            runner.step()
            self.assertEqual(client.protections, [])

            client.account.rules = AccountRules(takeProfit="on")
            with patch.object(client, "set_protection", side_effect=TimeoutError) as send:
                runner.step()
                runner.step()
            send.assert_called_once()
            self.assertEqual(send.call_args.kwargs["stop_loss_pct"], 0.5)
            self.assertAlmostEqual(send.call_args.kwargs["take_profit_pct"], (98.2 - 97.2) / 98.2 * 100,
                                   places=4)
            self.assertIn("protection_uncertain", runner.csv_path.read_text())

    def test_f01_priority_after_j01_and_max_hold_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = FakeLiveClient(_account())
            now = [1_700_000_100]  # 100s into 15m bar
            runner = LiveI05Runner(
                client,
                output_dir=Path(tmp),
                wall_time=lambda: float(now[0]),
                sleep_fn=lambda _: None,
            )
            sig_f01 = LiveSignal(
                signal_id="F01:SOL:1700000100000:short",
                coin="SOL",
                side="short",
                bar_open_ms=1_700_000_100_000,
                price=60.0,
                stop_loss_pct=1.1,
                take_profit_pct=1.6,
                reason="test f01",
                strategy_id="F01",
                target_leverage=10,
                max_hold_seconds=10800,
                exit_mode="fixed",
            )
            with patch("autotrader.privyn_live_i05.evaluate_i05_signal", return_value=None), \
                 patch("autotrader.privyn_live_i05.evaluate_j01_signal", return_value=None), \
                 patch("autotrader.privyn_live_i05.evaluate_f01_signal", return_value=sig_f01):
                runner.step()
            self.assertEqual(len(client.opens), 1)
            self.assertEqual(client.opens[0]["coin"], "SOL")
            self.assertEqual(client.opens[0]["side"], "short")
            self.assertEqual(client.opens[0]["leverage"], 10)
            self.assertEqual(client.opens[0]["stop_loss_pct"], 1.1)
            self.assertEqual(client.opens[0]["take_profit_pct"], 1.6)
            self.assertEqual(runner.state["open_position"]["strategy_id"], "F01")

            # Advance past 3h max hold -> forces close
            now[0] += 10800 + 10
            runner.step()
            self.assertEqual(len(client.closes), 1)
            self.assertIsNone(runner.state["open_position"])

    def test_adopted_position_preserves_strategy_max_hold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pos = Position(
                coin="AVAX",
                side="short",
                sizeUsd=85.0,
                entryPx=5.68,
                leverage=10,
                unrealizedPnlUsd=0.0,
                returnOnMarginPct=0.0,
                liquidationPx=6.2,
                protection=(),
            )
            client = FakeLiveClient(_account(positions=(pos,)))
            runner = LiveI05Runner(
                client,
                output_dir=Path(tmp),
                wall_time=lambda: 1_700_000_000.0,
                sleep_fn=lambda _: None,
            )
            runner.state["seen_signals"] = ["J01:AVAX:1699999500000:short"]
            runner.state["open_position"] = None
            runner._reconcile_open(client.get_account(), 1_700_000_000)
            tracked = runner.state["open_position"]
            self.assertEqual(tracked["strategy_id"], "J01")
            self.assertEqual(tracked["max_hold_seconds"], 18000)
            self.assertEqual(tracked["exit_mode"], "breakeven")

            # Without seen_signals match, non-BTC / <=10x falls back to 5h
            runner.state["seen_signals"] = []
            runner.state["open_position"] = None
            runner._reconcile_open(client.get_account(), 1_700_000_000)
            tracked2 = runner.state["open_position"]
            self.assertEqual(tracked2["strategy_id"], "adopted")
            self.assertEqual(tracked2["max_hold_seconds"], 18000)

    def test_get_account_retries_transient_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = FakeLiveClient(_account())
            calls = {"n": 0}
            orig_get = client.get_account

            def flaky_get():
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("temporary gateway 502")
                return orig_get()

            client.get_account = flaky_get  # type: ignore[method-assign]
            sleeps: list[float] = []
            runner = LiveI05Runner(
                client,
                output_dir=Path(tmp),
                wall_time=lambda: 1_700_000_000.0,
                sleep_fn=lambda s: sleeps.append(s),
            )
            acc = runner._get_account_with_retry()
            self.assertEqual(calls["n"], 2)
            self.assertEqual(sleeps, [2.0])
            self.assertEqual(acc.mode, "real")

    def test_ws_price_stream_prefers_fresh_ws_and_wakes_on_trigger(self) -> None:
        import threading
        from autotrader.hl_ws_price import HyperliquidPriceStream

        now = [1_700_000_000.0]
        stream = HyperliquidPriceStream(wall_time=lambda: now[0])
        stream.update_mids({"BTC": "50000.0"})

        with tempfile.TemporaryDirectory() as tmp:
            client = FakeLiveClient(_account())
            runner = LiveI05Runner(
                client,
                output_dir=Path(tmp),
                mid_price_fetcher=lambda _coin: 49999.0,
                wall_time=lambda: now[0],
                sleep_fn=lambda _: None,
                price_stream=stream,
            )
            # Fresh WS price is preferred over HTTP fallback
            self.assertEqual(runner._get_live_price("BTC"), 50000.0)
            # Stale WS price (>10s) falls back to HTTP
            now[0] += 15.0
            self.assertEqual(runner._get_live_price("BTC"), 49999.0)

            # Trigger wakeup fires immediately when price crosses target
            stream.update_mids({"BTC": "50000.0"})
            woke: list[bool] = []

            def waiter() -> None:
                woke.append(stream.wait_for_trigger("BTC", "long", 50300.0, timeout=2.0))

            t = threading.Thread(target=waiter)
            t.start()
            stream.update_mids({"BTC": "50310.0"})
            t.join(timeout=1.0)
            self.assertEqual(woke, [True])


if __name__ == "__main__":
    unittest.main()

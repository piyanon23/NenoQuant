from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from autotrader.privyn_paper_suite import (
    MAX_POSITIONS,
    REQUIRED_TOOLS,
    STRATEGIES,
    PreflightError,
    PaperOnlyMcpClient,
    PrivynPaperSuite,
    ScanSnapshot,
    StrategySignal,
    SuiteError,
    choose_leverage,
    custom_strategy_config,
    hourly_report_text,
    matched_closed_pnls,
    preflight_suite,
    response_confirmed,
    validate_paper_account,
)
from autotrader.schemas import AccountState, AutotraderConfig, MarketDetail, Position, RecentTrade
from tests.fixtures import make_account, make_position, make_squeeze_long_market


def paper_account(name: str) -> AccountState:
    account = make_account(equity_usd=1000, free_margin_usd=1000)
    account.mode = "paper"
    account.agent.name = name
    account.agent.budgetUsd = 1000
    account.agent.maxLeverage = 50
    account.agent.maxTradeMarginUsd = 200
    account.rules.maxPositions = 5  # suite itself imposes the one-position cap
    return account


class FakeClient:
    dry_run = False
    credentials_configured = True

    def __init__(self, name: str):
        self.account = paper_account(name)
        self.market = make_squeeze_long_market("SOL")
        self.write_calls: list[tuple[str, dict]] = []

    def list_tool_names(self) -> set[str]:
        return set(REQUIRED_TOOLS)

    def get_account(self) -> AccountState:
        return self.account

    def get_market(self, coin: str) -> MarketDetail:
        market = self.market.model_copy(deep=True)
        market.coin = coin
        return market

    def list_markets(self):
        return []

    def open_position(self, **kwargs):
        self.write_calls.append(("open_position", kwargs))
        self.account.positions = [make_position(
            coin=kwargs["coin"], side=kwargs["side"], size_usd=kwargs["size_usd"],
            margin_usd=kwargs["size_usd"] / kwargs["leverage"],
            leverage=kwargs["leverage"], entry_px=100, mark_px=100,
            return_on_margin_pct=0,
            stop_loss_px=100 * (1 - (1 if kwargs["side"] == "long" else -1) * kwargs["stop_loss_pct"] / 100),
            take_profit_px=100 * (1 + (1 if kwargs["side"] == "long" else -1) * kwargs["take_profit_pct"] / 100),
        )]
        return {"done": [{"status": "done", "coin": kwargs["coin"]}]}

    def close_position(self, **kwargs):
        self.write_calls.append(("close_position", kwargs))
        self.account.positions = []
        return {"done": [{"status": "done", "coin": kwargs["coin"]}]}

    def set_protection(self, **kwargs):
        self.write_calls.append(("set_protection", kwargs))
        position = self.account.positions[0]
        position.stopLossPx = self.market.price * (1 - kwargs["stop_loss_pct"] / 100)
        return {"done": [{"status": "done", "coin": kwargs["coin"]}]}


class FakeGateway:
    def __init__(self, valid=True):
        self.valid = valid
        self.messages: list[str] = []

    def verify_destination(self):
        return self.valid

    def send_confirmed(self, message: str):
        self.messages.append(message)
        return True


class FakeClock:
    def __init__(self, epoch: int):
        self.elapsed = 0.0
        self.epoch = float(epoch)

    def monotonic(self):
        return self.elapsed

    def wall_time(self):
        return self.epoch + self.elapsed

    def sleep(self, seconds: float):
        self.elapsed += seconds


class OneSignalScanner:
    def __init__(self, signal: StrategySignal):
        self.signal = signal
        self.sent = False

    def scan(self, now: int, active):
        if self.sent:
            return ScanSnapshot()
        self.sent = True
        return ScanSnapshot(signals={self.signal.strategy: self.signal})


def client_set() -> dict[str, FakeClient]:
    return {name: FakeClient(name) for name in STRATEGIES}


def destination_set() -> dict[str, FakeGateway]:
    return {"trade": FakeGateway(), "report": FakeGateway()}


class PrivynPaperSuiteTests(unittest.TestCase):
    def test_preflight_checks_all_accounts_permissions_and_destinations_read_only(self):
        clients = client_set()
        result = preflight_suite(clients, destination_set())
        self.assertEqual(set(result.accounts), set(STRATEGIES))
        self.assertEqual(len(set(result.identities.values())), 5)
        self.assertTrue(all(not client.write_calls for client in clients.values()))

    def test_preflight_fails_closed_for_non_paper_missing_permission_and_bad_destination(self):
        clients = client_set()
        clients["adx_trend_continuation"].account.mode = "real"
        clients["ema_rsi_reject"].list_tool_names = lambda: {"get_account"}
        destinations = destination_set()
        destinations["report"].valid = False
        with self.assertRaises(PreflightError) as caught:
            preflight_suite(clients, destinations)
        message = str(caught.exception)
        self.assertIn("not Paper", message)
        self.assertIn("permissions are missing", message)
        self.assertIn("destination does not match", message)
        self.assertTrue(all(not client.write_calls for client in clients.values()))

    def test_preflight_rejects_duplicate_accounts_and_nonempty_start(self):
        clients = client_set()
        clients["paper"].account.agent.name = clients["vwap_reclaim"].account.agent.name
        with self.assertRaises(PreflightError):
            preflight_suite(clients, destination_set())
        clients = client_set()
        clients["paper"].account.positions = [make_position()]
        self.assertIn("not empty", " ".join(validate_paper_account("paper", clients["paper"].account)))

    def test_response_confirmation_handles_empty_refused_and_partially_done(self):
        self.assertTrue(response_confirmed({
            "done": [{"status": "success", "coin": "SOL"}],
            "refused": [{"reason": "another action refused"}],
        }))
        self.assertFalse(response_confirmed({"done": [], "refused": [{"reason": "stop_only_tightens"}]}))
        self.assertFalse(response_confirmed({"status": "simulated", "dry_run": True}))
        self.assertFalse(response_confirmed({"ok": False, "status": "done"}))

    def test_paper_client_retries_only_malformed_account_reads_before_one_write(self):
        good = paper_account("retry-account").model_dump(by_alias=True)
        missing_mode = dict(good)
        missing_mode.pop("mode")
        responses = [missing_mode, good, {"done": [{"status": "done"}]}]
        calls = []

        def fake_base_call(_client, name, arguments):
            calls.append((name, arguments))
            return responses.pop(0)

        client = object.__new__(PaperOnlyMcpClient)
        with patch("autotrader.mcp_client.PrivynHttpMcpClient._call_tool", new=fake_base_call), \
             patch("autotrader.privyn_paper_suite.time.sleep"):
            result = client._call_tool("open_position", {"coin": "SOL"})
        self.assertEqual(result["done"][0]["status"], "done")
        self.assertEqual([name for name, _ in calls], ["get_account", "get_account", "open_position"])

    def test_explicit_real_mode_fails_immediately_without_retry_or_write(self):
        real = paper_account("real-account").model_dump(by_alias=True)
        real["mode"] = "real"
        calls = []

        def fake_base_call(_client, name, arguments):
            calls.append(name)
            return real

        client = object.__new__(PaperOnlyMcpClient)
        with patch("autotrader.mcp_client.PrivynHttpMcpClient._call_tool", new=fake_base_call), \
             patch("autotrader.privyn_paper_suite.time.sleep") as sleeper:
            with self.assertRaisesRegex(SuiteError, "did not confirm Paper"):
                client._call_tool("open_position", {"coin": "SOL"})
        self.assertEqual(calls, ["get_account"])
        sleeper.assert_not_called()

    def test_malformed_account_shape_stops_after_bounded_read_attempts(self):
        malformed = paper_account("bad-shape").model_dump(by_alias=True)
        malformed["positions"] = "invalid"
        calls = []

        def fake_base_call(_client, name, arguments):
            calls.append(name)
            return malformed

        client = object.__new__(PaperOnlyMcpClient)
        with patch("autotrader.mcp_client.PrivynHttpMcpClient._call_tool", new=fake_base_call), \
             patch("autotrader.privyn_paper_suite.time.sleep"):
            with self.assertRaisesRegex(SuiteError, "response was malformed"):
                client._call_tool("open_position", {"coin": "SOL"})
        self.assertEqual(calls, ["get_account"] * 5)

    def test_custom_cohort_settings_do_not_mutate_source_config(self):
        base = AutotraderConfig()
        changed = custom_strategy_config(base)
        self.assertEqual(changed.risk.max_open_positions, MAX_POSITIONS)
        self.assertEqual(changed.risk.max_leverage_cap, 50)
        self.assertEqual(changed.risk.breakeven_trigger_roe_pct, 12.0)
        self.assertEqual(changed.risk.breakeven_lock_buffer_pct, 0.15)
        self.assertEqual(base.risk.breakeven_trigger_roe_pct, 30.0)

    def test_leverage_is_reduced_until_the_market_allows_the_stop(self):
        account = paper_account("vwap")
        market = make_squeeze_long_market()
        self.assertEqual(choose_leverage(account, market, 2.8), 15)

    def test_entry_size_uses_privyn_margin_limit_and_available_margin(self):
        clients = client_set()
        account = clients["vwap_reclaim"].account
        account.agent.maxTradeMarginUsd = 500
        config = AutotraderConfig()
        config.risk.margin_allocation_pct = 0.88
        suite = PrivynPaperSuite(
            clients, destination_set(), scanner=object(), config=config,
            output_root=Path("unused"),
        )

        self.assertEqual(suite._entry_size(account, 50), 1000.0)

        account.freeMarginUsd = 10
        self.assertEqual(suite._entry_size(account, 50), 440.0)

    def test_closed_trades_match_only_to_this_run_open_rows(self):
        account = paper_account("vwap")
        opened = datetime(2026, 12, 6, 2, 0, tzinfo=timezone.utc)
        closed_at = opened.timestamp() + 600
        account.recentTrades = [RecentTrade.model_validate({
            "coin": "SOL", "side": "long", "heldMinutes": 10,
            "closedAt": datetime.fromtimestamp(closed_at, timezone.utc).isoformat(),
            "pnlUsd": 12.5,
        }), RecentTrade.model_validate({
            "coin": "SOL", "side": "long", "heldMinutes": 10,
            "closedAt": datetime.fromtimestamp(closed_at - 120, timezone.utc).isoformat(),
            "pnlUsd": -99.0,
        })]
        current_run = [{
            "event": "open", "status": "confirmed", "coin": "SOL",
            "timestamp": opened.isoformat(), "run_id": "current",
        }]
        prior_run_only = [{
            "event": "open", "status": "confirmed", "coin": "ETH",
            "timestamp": opened.isoformat(), "run_id": "current",
        }]
        self.assertEqual(matched_closed_pnls(
            current_run, account, run_started_at="2026-12-06T01:59:00+00:00",
        ), [12.5])
        self.assertEqual(matched_closed_pnls(
            prior_run_only, account, run_started_at="2026-12-06T01:59:00+00:00",
        ), [])

    def test_hourly_report_marks_each_strategy_with_no_closed_trade(self):
        accounts = {name: paper_account(name) for name in STRATEGIES}
        report = hourly_report_text({name: [] for name in STRATEGIES}, accounts, datetime.now(timezone.utc))
        self.assertEqual(report.count("ยังไม่มีไม้ปิดในรอบนี้"), 5)

    def test_paper_mode_is_rechecked_before_custom_write(self):
        clients = client_set()
        clients["vwap_reclaim"].account.mode = "real"
        suite = PrivynPaperSuite(
            clients, destination_set(), scanner=object(), config=AutotraderConfig(),
            output_root=Path("unused"),
        )
        suite.csv = type("FakeCsv", (), {"append": lambda *_args, **_kwargs: None})()
        signal = StrategySignal(
            strategy="vwap_reclaim", signal_id="vwap:SOL:bar:long", coin="SOL", side="long",
            bar_open_utc="2026-12-06T00:00:00+00:00", price=100,
            stop_loss_pct=1.5, take_profit_pct=3.0, reason="test signal",
        )
        with self.assertRaisesRegex(RuntimeError, "not Paper"):
            suite._open_signal("vwap_reclaim", signal, int(datetime(2026, 12, 6, 0, 15, tzinfo=timezone.utc).timestamp()))
        self.assertEqual(clients["vwap_reclaim"].write_calls, [])

    def test_account_identity_cannot_change_after_preflight(self):
        clients = client_set()
        suite = PrivynPaperSuite(
            clients, destination_set(), scanner=object(), config=AutotraderConfig(),
            output_root=Path("unused"),
        )
        suite.preflight()
        clients["adx_trend_continuation"].account.agent.name = "different-account"
        with self.assertRaisesRegex(RuntimeError, "identity changed"):
            suite._fresh_paper_account("adx_trend_continuation")

    def test_stop_move_only_sends_sl_and_verifies_existing_tp_unchanged(self):
        clients = client_set()
        client = clients["vwap_reclaim"]
        position = make_position(return_on_margin_pct=12, stop_loss_px=96, take_profit_px=112)
        client.account.positions = [position]
        client.market.price = 104
        suite = PrivynPaperSuite(
            clients, destination_set(), scanner=object(), config=AutotraderConfig(),
            output_root=Path("unused"),
        )
        rows = []
        suite.csv = type("FakeCsv", (), {"append": lambda _self, name, **row: rows.append((name, row))})()
        suite._manage_stop("vwap_reclaim", position, client.market, client.account)
        name, kwargs = client.write_calls[0]
        self.assertEqual(name, "set_protection")
        self.assertNotIn("take_profit_pct", kwargs)
        self.assertEqual(client.account.positions[0].takeProfitPx, 112)
        self.assertEqual(rows[-1][1]["status"], "confirmed")
        self.assertIn("TP unchanged", suite.destinations["trade"].messages[0])

    def test_deadline_leaves_confirmed_open_position_without_force_close(self):
        base = 1_800_000_000
        clock = FakeClock(base)
        clients = client_set()
        signal = StrategySignal(
            strategy="vwap_reclaim", signal_id="vwap:SOL:1800000000000:long",
            coin="SOL", side="long", bar_open_utc=datetime.fromtimestamp(
                base - 900, timezone.utc).isoformat(), price=100,
            stop_loss_pct=1.5, take_profit_pct=3.0, reason="VWAP test signal",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            suite = PrivynPaperSuite(
                clients,
                destination_set(),
                scanner=OneSignalScanner(signal),
                config=AutotraderConfig(),
                output_root=Path(temp_dir),
                legacy_cycle=lambda *_args, **_kwargs: {"run_id": "mock-legacy"},
                monotonic=clock.monotonic,
                wall_time=clock.wall_time,
                sleep=clock.sleep,
                poll_seconds=60,
            )
            remaining = suite.run_for(60)
            self.assertEqual(len(remaining["vwap_reclaim"]), 1)
            self.assertFalse(any(name == "close_position" for name, _ in clients["vwap_reclaim"].write_calls))
            run_dir = suite.csv.run_directory
            self.assertTrue((run_dir / "open_positions_at_deadline.json").exists())
            saved = json.loads((run_dir / "open_positions_at_deadline.json").read_text())
            self.assertIn("do not force-close", saved["disposition"])
            self.assertEqual(set(p.name for p in run_dir.glob("*.csv")), {f"{name}.csv" for name in STRATEGIES})
            opened = next(row for row in suite.csv.rows("vwap_reclaim") if row["event"] == "open")
            opened_at = datetime.fromisoformat(opened["timestamp"])
            clients["vwap_reclaim"].account.positions = []
            clients["vwap_reclaim"].account.recentTrades = [RecentTrade.model_validate({
                "coin": "SOL", "side": "long", "heldMinutes": 10,
                "closedAt": datetime.fromtimestamp(opened_at.timestamp() + 600, timezone.utc).isoformat(),
                "pnlUsd": 8.25, "closedBy": "take_profit",
            })]
            accounts = {name: clients[name].get_account() for name in STRATEGIES[:-1]}
            suite._cycle_custom(base + 600, ScanSnapshot(), accounts)
            closed = [row for row in suite.csv.rows("vwap_reclaim") if row["event"] == "close"]
            self.assertEqual(closed[-1]["status"], "confirmed")
            self.assertTrue(any("CLOSE SOL" in message for message in suite.destinations["trade"].messages))

    def test_short_split_tp_with_fill_slippage_matches_protection(self):
        from autotrader.privyn_paper_suite import _opened_protection_matches
        pos = Position.model_validate({
            "coin": "SOL",
            "side": "short",
            "sizeUsd": 9999.99,
            "marginUsd": 0.0,
            "leverage": 20,
            "entryPx": 58.79059,
            "unrealizedPnlUsd": -5.94,
            "returnOnMarginPct": -1.19,
            "protection": [
                {"kind": "sl", "price": 59.4082},
                {"kind": "take_profit", "price": 57.864175},
                {"kind": "take_profit", "price": 57.246565},
            ],
        })
        signal = StrategySignal(
            strategy="vwap_reclaim", coin="SOL", side="short", price=58.79,
            stop_loss_pct=1.0, take_profit_pct=1.5,
            bar_open_utc="2026-12-06T09:15:00+00:00",
            signal_id="vwap_reclaim:SOL:test:short",
            reason="vwap_reclaim 15m signal",
        )
        self.assertTrue(_opened_protection_matches(pos, signal))

    def test_adopt_existing_position_and_reconcile_close(self):
        clients = client_set()
        clients["vwap_reclaim"].account.positions = [Position.model_validate({
            "coin": "SOL", "side": "short", "sizeUsd": 9999.99, "marginUsd": 0.0,
            "leverage": 20, "entryPx": 58.79, "unrealizedPnlUsd": 0.0, "returnOnMarginPct": 0.0,
            "protection": [{"kind": "sl", "price": 59.40}, {"kind": "take_profit", "price": 57.86}],
        })]
        base = 1796550000
        clock = FakeClock(base)
        with tempfile.TemporaryDirectory() as temp_dir:
            suite = PrivynPaperSuite(
                clients, destination_set(),
                scanner=type("EmptyScanner", (), {"scan": lambda _self, _now, _active: ScanSnapshot()})(),
                config=AutotraderConfig(),
                output_root=Path(temp_dir),
                legacy_cycle=lambda *_args, **_kwargs: {"run_id": "mock-legacy"},
                monotonic=clock.monotonic,
                wall_time=clock.wall_time,
                sleep=clock.sleep,
                poll_seconds=60,
                adopt_existing=True,
            )
            remaining = suite.run_for(60)
            self.assertEqual(len(remaining["vwap_reclaim"]), 1)
            opened = [r for r in suite.csv.rows("vwap_reclaim") if r["event"] == "open"]
            self.assertEqual(len(opened), 1)
            self.assertEqual(opened[0]["status"], "confirmed")
            clients["vwap_reclaim"].account.positions = []
            clients["vwap_reclaim"].account.recentTrades = [RecentTrade.model_validate({
                "coin": "SOL", "side": "short", "heldMinutes": 25,
                "closedAt": datetime.fromtimestamp(base + 300, timezone.utc).isoformat(),
                "pnlUsd": 14.50, "closedBy": "take_profit",
            })]
            accounts = {name: clients[name].get_account() for name in STRATEGIES[:-1]}
            suite._cycle_custom(base + 300, ScanSnapshot(), accounts)
            closed = [r for r in suite.csv.rows("vwap_reclaim") if r["event"] == "close"]
            self.assertEqual(len(closed), 1)
            self.assertEqual(closed[0]["status"], "confirmed")
            self.assertEqual(float(closed[0]["pnl_usd"]), 14.50)

    def test_strategy_opens_multiple_positions_at_1000_notional_without_cap(self):
        clients = client_set()
        clients["vwap_reclaim"].account.rules.maxPositions = None
        base = 1796550000
        clock = FakeClock(base)
        sig_sol = StrategySignal(
            strategy="vwap_reclaim", coin="SOL", side="long", price=100.0,
            stop_loss_pct=1.0, take_profit_pct=1.5,
            bar_open_utc=datetime.fromtimestamp(base - 900, timezone.utc).isoformat(),
            signal_id="vwap_reclaim:SOL:multi:long", reason="vwap 15m",
        )
        sig_btc = StrategySignal(
            strategy="vwap_reclaim", coin="BTC", side="short", price=100.0,
            stop_loss_pct=1.0, take_profit_pct=1.5,
            bar_open_utc=datetime.fromtimestamp(base - 900, timezone.utc).isoformat(),
            signal_id="vwap_reclaim:BTC:multi:short", reason="vwap 15m",
        )
        class TwoSignalScanner:
            def scan(self, _now, _active):
                return ScanSnapshot(signals_list={"vwap_reclaim": [sig_sol, sig_btc]})
        # Allow FakePaperClient to keep multiple positions and return matching coin market
        orig_open = clients["vwap_reclaim"].open_position
        def multi_open(**kwargs):
            coin = kwargs["coin"]
            clients["vwap_reclaim"].market.coin = coin
            res = orig_open(**kwargs)
            return res
        clients["vwap_reclaim"].open_position = multi_open
        orig_get_market = clients["vwap_reclaim"].get_market
        def multi_market(coin):
            m = orig_get_market(coin)
            m.coin = coin
            return m
        clients["vwap_reclaim"].get_market = multi_market
        with tempfile.TemporaryDirectory() as temp_dir:
            suite = PrivynPaperSuite(
                clients, destination_set(),
                scanner=TwoSignalScanner(),
                config=AutotraderConfig(),
                output_root=Path(temp_dir),
                legacy_cycle=lambda *_args, **_kwargs: {"run_id": "mock-legacy"},
                monotonic=clock.monotonic,
                wall_time=clock.wall_time,
                sleep=clock.sleep,
                poll_seconds=60,
            )
            suite.preflight()
            suite.csv = type("TmpCsv", (), {
                "rows_by": {s: [] for s in STRATEGIES},
                "append": lambda _s, name, **r: _s.rows_by[name].append(r),
                "rows": lambda _s, name: list(_s.rows_by[name]),
            })()
            # Manually open two distinct coins in one cycle
            snap = TwoSignalScanner().scan(base, {})
            orig_open_pos = clients["vwap_reclaim"].account.positions
            def append_open(**kwargs):
                coin = kwargs["coin"]
                side = kwargs["side"]
                p = Position.model_validate({
                    "coin": coin,
                    "side": side,
                    "entryPx": 100.0,
                    "sizeUsd": kwargs["size_usd"],
                    "marginUsd": kwargs["size_usd"] / kwargs["leverage"],
                    "leverage": kwargs["leverage"],
                    "unrealizedPnlUsd": 0.0,
                    "returnOnMarginPct": 0.0,
                    "stopLossPx": 101.0 if side == "short" else 99.0,
                    "takeProfitPx": 98.5 if side == "short" else 101.5,
                })
                clients["vwap_reclaim"].account.positions.append(p)
                clients["vwap_reclaim"].write_calls.append(("open_position", kwargs))
                return {"done": [{"status": "done", "coin": coin}]}
            clients["vwap_reclaim"].open_position = append_open
            suite._cycle_custom(base, snap)
            self.assertEqual(len(clients["vwap_reclaim"].account.positions), 2)
            self.assertTrue(all(p.sizeUsd == 2000.0 for p in clients["vwap_reclaim"].account.positions))

    def test_transient_read_error_skips_cycle_without_stopping_suite(self):
        from autotrader.privyn_paper_suite import TransientReadError
        clients = client_set()
        calls = {"n": 0}
        orig_get = clients["vwap_reclaim"].get_account
        def flaky_get():
            calls["n"] += 1
            if calls["n"] == 2:
                raise TransientReadError("Transient: Privyn account read unavailable")
            return orig_get()
        clients["vwap_reclaim"].get_account = flaky_get
        base = 1796550000
        clock = FakeClock(base)
        with tempfile.TemporaryDirectory() as temp_dir:
            suite = PrivynPaperSuite(
                clients, destination_set(),
                scanner=type("EmptyScanner", (), {"scan": lambda _self, _now, _active: ScanSnapshot()})(),
                config=AutotraderConfig(),
                output_root=Path(temp_dir),
                legacy_cycle=lambda *_args, **_kwargs: {"run_id": "mock-legacy"},
                monotonic=clock.monotonic,
                wall_time=clock.wall_time,
                sleep=clock.sleep,
                poll_seconds=60,
            )
            remaining = suite.run_for(120)
            self.assertEqual(remaining["vwap_reclaim"], [])
            self.assertGreaterEqual(calls["n"], 3)


if __name__ == "__main__":
    unittest.main()

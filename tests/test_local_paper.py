"""Offline coverage for the local paper signals and accounting."""

import csv
import io
import math
import random
import unittest
from datetime import datetime
from pathlib import Path
from statistics import mean, pstdev
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError

from autotrader.local_market_data import Book, MarketData
from autotrader.local_paper import (
    PortfolioBook, close_trade, maker, open_trade, run_strategy, scan, select_signal,
)
from autotrader.local_strategies import (
    COINS, FUNDING_ALT, NEW_YORK, STRATEGIES, Candle, bollinger, candle_turn,
    funding, momentum, opening_range, pairs,
)


NOW = int(datetime(2026, 11, 30, 10, tzinfo=NEW_YORK).timestamp())


def bar(stamp, close):
    return Candle(stamp, close + 0.1, close - 0.1, close)


class LocalPaperTests(unittest.TestCase):
    def test_directional_signals_use_distinct_inputs(self):
        start = NOW - 1800
        base = [bar(start + i * 300, 100) for i in range(4)]
        for price, side in ((101, 1), (99, -1)):
            signal = opening_range([*base, bar(start + 1200, price)], NOW, None)
            self.assertEqual(signal.legs[0][1], side)
        candles = [bar(i * 300, 100 + (-1) ** i) for i in range(20)]
        self.assertEqual(bollinger([*candles, bar(6000, 96), bar(6300, 99)], None).legs[0][1], 1)
        self.assertTrue(candle_turn(NOW, None).legs)
        self.assertIsNone(candle_turn(NOW + 30, None))
        ranked = {coin: [bar(i * 3600, 100 + i * (j + 1)) for i in range(25)]
                  for j, coin in enumerate(COINS)}
        self.assertEqual(tuple(leg[0] for leg in momentum(ranked).legs), ("HYPE", "XRP"))

    def test_pairs_estimates_a_hedge_and_ignores_unaligned_history(self):
        generator = random.Random(17)
        residuals = [0]
        for _ in range(119):
            residuals.append(0.65 * residuals[-1] + generator.gauss(0, 0.005))
        shock = mean(residuals) + 2.6 * pstdev(residuals)
        btc = [bar(i * 3600, 100 + i * 0.5) for i in range(121)]
        eth = [bar(candle.opened, candle.close * math.exp(residual))
               for candle, residual in zip(btc, [*residuals, shock])]
        marks = {"BTC": btc[-1].close, "ETH": eth[-1].close}
        signal = pairs(eth, btc, marks, None)
        self.assertEqual([leg[:2] for leg in signal.legs], [("ETH", -1), ("BTC", 1)])
        self.assertIsNone(pairs(eth, btc[1:], marks, None))

    def test_funding_accounting_and_csv_survive_restart(self):
        feed = MarketData()
        feed.marks = {"BTC": 100, FUNDING_ALT: 100}
        feed.book = Book(NOW * 1000, 99.99, 100.01, 0.5)
        feed.bybit_book = Book(NOW, 99.99, 100.01, 0)
        feed.funding_quotes = (0.00013, 0.00016, 8)
        name = "funding_arbitrage"
        with TemporaryDirectory() as directory:
            root = Path(directory)
            book = PortfolioBook(root)
            for strategy in STRATEGIES:
                book.export(strategy)
            self.assertEqual(len(list(root.glob("*.csv"))), len(STRATEGIES))
            state = book.load(name)
            events = []
            signal = funding(*feed.funding_quotes, NOW, None)
            self.assertEqual(signal.legs, (("BTC", -1, 1), (FUNDING_ALT, 1, 1)))
            open_trade(state, signal, feed, NOW, events)
            book.save(name, state, events)
            state = PortfolioBook(root).load(name)
            self.assertEqual(len(state["active"]["legs"]), 2)
            events = []
            with patch.object(feed, "funding_history", return_value=[((NOW + 60) * 1000, 0.0001)]):
                self.assertEqual(run_strategy(name, state, feed, NOW + 60, events), "processed")
                self.assertEqual([row[1] for row in events], ["FUNDING", "FUNDING"])
            book.save(name, state, events)
            events = []
            with patch.object(feed, "funding_history", return_value=[]):
                run_strategy(name, state, feed, NOW + 120, events)
            self.assertEqual(events, [])
            close_trade(state, feed, NOW + 121, events, "test close")
            book.save(name, state, events)
            book.export(name)
            with (root / f"{name}.csv").open() as file:
                self.assertEqual([row["event"] for row in csv.DictReader(file)],
                                 ["OPEN", "OPEN", "FUNDING", "FUNDING", "CLOSE", "CLOSE"])

    def test_maker_requires_a_trade_through_an_active_quote(self):
        feed = MarketData()
        feed.book = Book(NOW * 1000, 99.99, 100.01, 0.5)
        feed.trades = [
            {"time": NOW * 1000 + 1, "px": "99", "sz": "5", "side": "A"},
            {"time": NOW * 1000 + 2, "px": "98.99", "sz": "5", "side": "A"},
        ]
        state = {"balance": 1000, "active": None,
                 "quote": {"bid": 99, "ask": 101, "started": NOW * 1000, "expiry": (NOW + 15) * 1000}}
        events = []
        self.assertEqual(maker(state, feed, NOW + 1, events), "processed")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][5], 99)
        self.assertEqual(state["active"]["legs"][0]["side"], 1)

    def test_all_local_strategies_accrue_funding_and_persist_circuit_breaker_across_restart(self):
        from autotrader.local_paper import check_circuit_breaker, portfolio_equity
        from autotrader.research_paper import run_once
        from autotrader.research_candidates import EXTRA_STRATEGIES

        feed = MarketData()
        feed.marks = {"BTC": 99.0}
        feed.book = Book(NOW * 1000, 98.99, 99.01, 0.0)
        feed.candles[("BTC", 300)] = [bar(i * 300, 99.0) for i in range(25)]

        with TemporaryDirectory() as directory:
            root = Path(directory)
            book = PortfolioBook(root)
            state = book.load("bollinger_reversion")
            events = []
            open_trade(state, bollinger(
                [*[bar(i * 300, 100 + (-1) ** i) for i in range(20)], bar(6000, 96), bar(6300, 99)],
                None,
            ), feed, NOW, events)
            book.save("bollinger_reversion", state, events)

            # Advance 60s -> non-funding strategy must also accrue funding
            events = []
            with patch.object(feed, "funding_history", return_value=[((NOW + 60) * 1000, 0.001)]):
                status = run_strategy("bollinger_reversion", state, feed, NOW + 60, events)
            self.assertIn("stale 5m candles", status)
            self.assertEqual([e[1] for e in events], ["FUNDING"])
            self.assertLess(events[0][8], 0)  # Long pays positive funding

            # Simulate 6% intraday drop -> triggers daily_loss halt and persists across restart
            state["balance"] = 930.0
            state["active"] = None
            halt = check_circuit_breaker(state, portfolio_equity(state, feed.marks), NOW + 120)
            self.assertEqual(halt, "daily_loss")
            book.save("bollinger_reversion", state, [])
            reloaded = PortfolioBook(root).load("bollinger_reversion")
            self.assertEqual(reloaded["risk"]["halted_reason"], "daily_loss")
            # Still halted same day -> blocks new entry
            events = []
            feed.candles[("BTC", 300)] = [*[bar(i * 300, 100 + (-1) ** i) for i in range(20)], bar(6000, 96), bar(6300, 99)]
            status2 = run_strategy("bollinger_reversion", reloaded, feed, NOW + 180, events)
            self.assertIn("waiting: stale 5m candles", status2)
            self.assertIn("halted: daily_loss", status2)
            self.assertIsNone(reloaded["active"])
            # Next UTC day clears daily_loss
            next_day = NOW + 86400
            self.assertIsNone(check_circuit_breaker(reloaded, 930.0, next_day))
            # Max drawdown (>=15% from 1000 peak -> <=850) persists even on next UTC day
            self.assertEqual(check_circuit_breaker(reloaded, 840.0, next_day), "max_drawdown")
            self.assertEqual(check_circuit_breaker(reloaded, 840.0, next_day + 86400), "max_drawdown")

            # Verify research_paper also accrues funding on active positions
            rroot = root / "research"
            rroot.mkdir()
            rbook = PortfolioBook(rroot, strategies=tuple(EXTRA_STRATEGIES))
            rname = next(iter(EXTRA_STRATEGIES))
            rstate = rbook.load(rname)
            rstate["active"] = {
                "opened": NOW,
                "funding_check": NOW,
                "legs": [{"symbol": "BTC", "side": 1, "qty": 2.0, "entry": 100.0, "funding_after": NOW * 1000}],
                "data": {"stop": 90.0, "target": 120.0},
            }
            rbook.save(rname, rstate, [])
            with patch.object(feed, "funding_history", return_value=[((NOW + 60) * 1000, 0.0005)]):
                res = run_once(rbook, feed, NOW + 60, None)
            self.assertEqual(res[rname]["events_this_cycle"], 1)
            self.assertLess(rbook.load(rname)["balance"], 1000.0)

    def test_universe_uses_meta_and_filters_by_volume_and_price(self):
        feed = MarketData(min_volume_usd=10_000_000)
        meta = {"universe": [{"name": "BIG"}, {"name": "SMALL"}, {"name": "BAD"}]}
        contexts = [
            {"markPx": "2", "dayNtlVlm": "25000000", "funding": "0.0001"},
            {"markPx": "3", "dayNtlVlm": "9000000", "funding": "0.0002"},
            {"markPx": "0", "dayNtlVlm": "50000000", "funding": "0.0003"},
        ]
        with patch.object(feed, "_hyper", return_value=(meta, contexts)):
            feed._prices()
        self.assertEqual(feed.pool, ("BIG",))
        self.assertEqual(feed.marks, {"BIG": 2.0, "SMALL": 3.0})
        self.assertEqual(feed.market["BIG"]["volume_24h"], 25_000_000)

    def test_rolling_candle_batches_stay_under_the_request_cap_and_complete_the_pool(self):
        feed = MarketData()
        coins = tuple(f"COIN{i}" for i in range(30))
        feed.marks = {coin: 1.0 for coin in coins}
        feed.pool = coins
        calls = []

        def fake(**params):
            request = params["req"]
            calls.append((request["coin"], request["interval"]))
            period = 300 if request["interval"] == "5m" else 3600
            slot = request["endTime"] // 1000 // period
            bars = []
            for offset in range(CANDLE_BARS[period], 0, -1):
                opened = (slot - offset) * period
                bars.append({"t": opened * 1000, "T": (opened + period) * 1000 - 1,
                             "h": "2", "l": "0.5", "c": "1"})
            return bars

        from autotrader.local_market_data import CANDLE_BARS
        with patch.object(feed, "_hyper", side_effect=fake):
            for step in range(12):
                before = len(calls)
                feed._candles_batch(NOW + step * 15, ())
                self.assertLessEqual(feed.candle_requests_this_poll, 12)
                self.assertLessEqual(len(calls) - before, 12)
        self.assertEqual({coin for coin, _ in feed.candle_updated}, set(coins))
        self.assertEqual({period for _, period in feed.candle_updated}, {300, 3600})

    def test_429_backs_off_keeps_old_candles_and_does_not_raise(self):
        feed = MarketData()
        feed.marks = {"BTC": 1.0}
        feed.pool = ("BTC",)
        old = [bar(i * 300, 1.0) for i in range(25)]
        feed.candles[("BTC", 300)] = old
        error = HTTPError("https://example.invalid", 429, "Limited", {}, io.BytesIO())
        with patch("autotrader.local_market_data.urllib.request.urlopen", side_effect=error):
            feed._candles_batch(NOW, ())
        self.assertEqual(feed.candles[("BTC", 300)], old)
        self.assertGreater(feed.rate_limited_until, NOW)
        self.assertIn("429", feed.errors["rate_limit"])
        with patch.object(feed, "_hyper") as request:
            feed._candles_batch(NOW + 1, ())
            request.assert_not_called()

    def test_candle_health_error_clears_when_same_coin_retry_succeeds(self):
        from autotrader.local_market_data import CANDLE_BARS

        feed = MarketData()
        feed.marks = {"BTC": 1.0}
        feed.pool = ("BTC",)
        feed.candle_updated[("BTC", 300)] = NOW
        period = 3600

        def valid_bars(**params):
            request = params["req"]
            slot = request["endTime"] // 1000 // period
            return [
                {"t": (slot - offset) * period * 1000,
                 "T": (slot - offset + 1) * period * 1000 - 1,
                 "h": "2", "l": "0.5", "c": "1"}
                for offset in range(CANDLE_BARS[period], 0, -1)
            ]

        calls = 0

        def request(**params):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ValueError("Missing closed candles")
            return valid_bars(**params)

        with patch.object(feed, "_hyper", side_effect=request):
            feed._candles_batch(NOW, ())
            self.assertIn("candles_3600", feed.errors)
            self.assertIn("BTC:missing_closed_candles", feed.errors["candles_3600"])
            feed._candles_batch(NOW + 61, ())

        self.assertNotIn("candles_3600", feed.errors)
        self.assertNotIn(("BTC", period), feed.candle_errors)
        self.assertIn(("BTC", period), feed.candle_updated)

    def test_each_strategy_selects_its_own_coin_from_the_pool(self):
        feed = MarketData()
        feed.pool = ("AAA", "BBB")
        feed.marks = {"AAA": 100.0, "BBB": 100.0}

        def reversion(prior_close):
            return [bar(i * 300, 100 + (-1) ** i) for i in range(20)] + [
                Candle(6000, prior_close + 0.2, prior_close - 0.2, prior_close),
                bar(6300, 99.5),
            ]

        feed.candles[("AAA", 300)] = reversion(90.0)
        feed.candles[("BBB", 300)] = reversion(96.0)
        signal, _ = select_signal("bollinger_reversion", None, feed, NOW)
        self.assertEqual(signal.legs[0][0], "AAA")

        start = int(datetime(2026, 11, 30, 9, 30, tzinfo=NEW_YORK).timestamp())
        def opening(last_close):
            return [
                Candle(start, 101, 99, 100), Candle(start + 300, 101, 99, 100),
                Candle(start + 600, 101, 99, 100), bar(start + 900, 100),
                bar(start + 1200, last_close),
            ]
        feed.candles[("AAA", 300)] = opening(104.0)
        feed.candles[("BBB", 300)] = opening(102.0)
        signal, _ = select_signal("ny_opening_range", None, feed,
                                  int(datetime(2026, 11, 30, 10, 0, tzinfo=NEW_YORK).timestamp()))
        self.assertEqual(signal.legs[0][0], "AAA")

        momentum_bars = {
            "AAA": [bar(i * 3600, 100 + i * 3) for i in range(25)],
            "BBB": [bar(i * 3600, 100 + i * 1) for i in range(25)],
        }
        feed.candles.update({(coin, 3600): bars for coin, bars in momentum_bars.items()})
        signal, _ = select_signal("cross_sectional_momentum", None, feed, NOW)
        self.assertEqual(tuple(leg[0] for leg in signal.legs), ("AAA", "BBB"))

        feed.market = {"AAA": {"mark": 100.0, "volume_24h": 1e8, "funding": 0.001},
                       "BBB": {"mark": 100.0, "volume_24h": 1e8, "funding": 0.0001}}
        feed.bybit_funding = {"AAA": (0.0, 8.0), "BBB": (0.0, 8.0)}
        feed.bybit_books = {"AAA": Book(NOW, 99.9, 100.1, 0)}
        signal, _ = select_signal("funding_arbitrage", None, feed, NOW)
        self.assertEqual(signal.legs, (("AAA", -1, 1), ("BYBIT:AAA", 1, 1)))

    def test_pairs_selects_the_most_correlated_pool_pair(self):
        generator = random.Random(23)
        residuals = [0]
        for _ in range(119):
            residuals.append(0.65 * residuals[-1] + generator.gauss(0, 0.005))
        shock = mean(residuals) + 2.6 * pstdev(residuals)
        btc = [bar(i * 3600, 100 + i * 0.5) for i in range(121)]
        eth = [bar(candle.opened, candle.close * math.exp(residual))
               for candle, residual in zip(btc, [*residuals, shock])]
        other = [bar(i * 3600, 50 + generator.gauss(0, 2)) for i in range(121)]
        feed = MarketData()
        feed.pool = ("ETH", "BTC", "OTHER")
        feed.marks = {"BTC": btc[-1].close, "ETH": eth[-1].close, "OTHER": other[-1].close}
        feed.candles[("BTC", 3600)] = btc
        feed.candles[("ETH", 3600)] = eth
        feed.candles[("OTHER", 3600)] = other
        signal, _ = select_signal("pairs_trading", None, feed, NOW)
        self.assertEqual({leg[0] for leg in signal.legs}, {"BTC", "ETH"})

    def test_active_position_can_close_after_leaving_the_pool(self):
        feed = MarketData()
        feed.pool = ("BTC",)
        feed.marks = {"BTC": 100.0, "OLD": 50.0}
        state = {"balance": 1000.0, "active": {
            "opened": NOW - 4000, "funding_check": NOW,
            "legs": [{"symbol": "OLD", "side": 1, "qty": 1.0, "entry": 60.0,
                      "funding_after": NOW * 1000}],
            "data": {"target": 80.0, "stop": 40.0},
        }, "last_key": None}
        events = []
        with patch.object(feed, "funding_history", return_value=[]):
            status = run_strategy("bollinger_reversion", state, feed, NOW, events)
        self.assertIn("stale 5m candles", status)
        self.assertIsNone(state["active"])
        self.assertEqual([row[1] for row in events], ["CLOSE"])

    def test_stale_last_closed_candles_block_entries_and_show_age(self):
        feed = MarketData()
        feed.pool = ("BTC",)
        feed.marks = {"BTC": 100.0}
        stale = [bar(i * 300, 100 + (-1) ** i) for i in range(20)]
        stale.extend((bar(6000, 96), bar(6300, 99)))
        feed.candles[("BTC", 300)] = stale
        self.assertIsNotNone(bollinger(stale, None).legs)

        state = {"balance": 1000.0, "active": None, "last_key": None}
        events = []
        status = run_strategy("bollinger_reversion", state, feed, NOW, events)
        self.assertIn("waiting: stale 5m candles", status)
        self.assertIsNone(state["active"])
        self.assertEqual(events, [])

        with TemporaryDirectory() as directory, patch.object(feed, "poll"):
            book = PortfolioBook(Path(directory))
            with patch("autotrader.local_paper.time.time", return_value=NOW):
                scan(book, feed)
            import json
            health = json.loads((Path(directory) / "health.json").read_text())
        result = health["strategies"]["bollinger_reversion"]
        self.assertIn("waiting: stale 5m candles", result["status"])
        freshness = result["data_freshness"]
        self.assertEqual(freshness["status"], "stale")
        self.assertGreater(freshness["oldest_closed_age_seconds"], 0)
        self.assertEqual(freshness["stale_coins"][0]["coin"], "BTC")

    def test_current_last_closed_candles_keep_entry_rules_available(self):
        feed = MarketData()
        feed.pool = ("BTC",)
        feed.marks = {"BTC": 100.0}
        bars = [bar(i * 300, 100 + (-1) ** i) for i in range(20)]
        bars.extend((bar(6000, 96), bar(6300, 99)))
        expected_open = (NOW // 300 - 1) * 300
        offset = expected_open - bars[-1].opened
        feed.candles[("BTC", 300)] = [
            Candle(item.opened + offset, item.high, item.low, item.close) for item in bars
        ]
        state = {"balance": 1000.0, "active": None, "last_key": None}
        events = []
        status = run_strategy("bollinger_reversion", state, feed, NOW, events)
        self.assertEqual(status, "processed")
        self.assertIsNotNone(state["active"])
        self.assertEqual([row[1] for row in events], ["OPEN"])

    def test_health_reports_all_strategies_and_pool_size(self):
        feed = MarketData()
        feed.pool = ("AAA", "BBB", "CCC")
        feed.universe_updated = NOW
        def fake_poll(now, active_coins=()):
            feed.marks = {"AAA": 100.0, "BBB": 100.0, "CCC": 100.0}
            feed.candle_requests_this_poll = 7
        with TemporaryDirectory() as directory, patch.object(feed, "poll", side_effect=fake_poll):
            root = Path(directory)
            book = PortfolioBook(root)
            scan(book, feed)
            import json
            health = json.loads((root / "health.json").read_text())
        self.assertEqual(set(health["strategies"]), set(STRATEGIES))
        self.assertEqual(health["universe"]["coin_count"], 3)
        self.assertEqual(health["universe"]["candle_requests_last_poll"], 7)
        self.assertEqual(health["strategies"]["pairs_trading"]["data_freshness"]["status"], "stale")

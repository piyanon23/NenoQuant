"""Offline market maker and TUI entry-point tests."""
from __future__ import annotations

import contextlib
import csv
import io
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from rich.console import Console

from autotrader.mm_paper import (
    BookTop,
    MarketMakerConfig,
    PaperMarketMaker,
    coin_scoped_path,
    fetch_book,
    fetch_leveraged_book,
    main,
    recent_fills,
    run_market_maker,
)
from autotrader.schemas import AutotraderConfig
from autotrader.tui import market_maker_menu, run_tui


def book(mid: float, *, depth: float = 10.0, timestamp_ms: int | None = None) -> BookTop:
    return BookTop(mid - 0.01, mid + 0.01, depth, depth, timestamp_ms)


class TestPaperMarketMaker(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "logs" / "mm_fills.csv"

    def engine(self, **settings) -> PaperMarketMaker:
        return PaperMarketMaker(MarketMakerConfig(csv_path=self.path, **settings))

    def test_widens_both_quotes_with_rolling_volatility(self) -> None:
        quiet = self.engine()
        volatile = self.engine()
        for mid in (100.0, 100.01, 100.0):
            self.assertIsNone(quiet.on_book(book(mid)))
        # Widen the noisy books' live spread to isolate the quote model from fills.
        for mid in (100.0, 102.0, 100.0):
            self.assertIsNone(volatile.on_book(BookTop(mid - 3, mid + 3, 10, 10)))
        self.assertGreater(volatile.volatility_bps, quiet.volatility_bps)
        self.assertAlmostEqual(volatile.spread_bps, 2 * (10 + volatile.volatility_bps))
        self.assertLess(volatile.bid_quote.price, quiet.bid_quote.price)
        self.assertGreater(volatile.ask_quote.price, quiet.ask_quote.price)
        for _ in range(31):
            volatile.on_book(book(100.0))
        self.assertAlmostEqual(volatile.spread_bps, 20)

    def test_inventory_skew_longs_lower_both_quotes_and_shorts_raise_them(self) -> None:
        for direction, move in ((1, -1), (-1, 1)):
            with self.subTest(direction=direction):
                engine = self.engine()
                engine.on_book(book(100))
                fill = engine.on_book(book(100 + move))
                self.assertGreater(direction * fill.inventory_after, 0)
                center = (engine.bid_quote.price + engine.ask_quote.price) / 2
                self.assertGreater(direction * (engine.book.mid - center), 0)
                self.assertLess(engine.bid_quote.price, engine.book.mid)
                self.assertGreater(engine.ask_quote.price, engine.book.mid)

    def test_inventory_cap_clips_resting_size_and_pauses_overloaded_side(self) -> None:
        long = self.engine(order_usd=50, max_inventory_usd=15)
        long.on_book(book(100))
        self.assertAlmostEqual(long.bid_quote.qty, 0.15)
        long.on_book(book(99))
        long.on_book(book(98))
        self.assertLess(long.inventory_usd, 15)
        # Revalue the inventory without crossing either quote.
        capped_mid = 15 / long.inventory
        self.assertIsNone(long.on_book(BookTop(capped_mid - 5, capped_mid + 5, 10, 10)))
        self.assertAlmostEqual(long.inventory_usd, 15)
        self.assertIsNone(long.bid_quote)
        self.assertIsNotNone(long.ask_quote)
        self.assertIsNone(long.on_book(BookTop(capped_mid - 4, capped_mid + 6, 10, 10)))
        self.assertGreater(long.inventory_usd, 15)
        self.assertIsNone(long.bid_quote)

        short = self.engine(order_usd=50, max_inventory_usd=15)
        short.on_book(book(100))
        fill = short.on_book(book(101))
        self.assertAlmostEqual(fill.qty, 15 / 101)
        self.assertAlmostEqual(short.inventory_usd, -15)
        self.assertIsNone(short.ask_quote)
        self.assertIsNotNone(short.bid_quote)

    def test_cross_at_resting_quote_limits_fill_to_depth_and_charges_maker_fee(self) -> None:
        engine = self.engine(maker_fee_bps=2)
        self.assertIsNone(engine.on_book(book(100, timestamp_ms=1)))
        self.assertIsNone(engine.on_book(book(99, timestamp_ms=1)))
        # The mid has crossed the buy quote, but the best ask has not.
        self.assertIsNone(engine.on_book(BookTop(99.7, 100.0, 10, 10, 2)))
        buy_price = engine.bid_quote.price
        top = BookTop(buy_price - 0.1, buy_price, 9, 0.1, 3)
        buy = engine.on_book(top)
        self.assertEqual(buy.side, "buy")
        self.assertAlmostEqual(buy.price, buy_price)
        self.assertAlmostEqual(buy.qty, 0.1)
        self.assertAlmostEqual(buy.fee_usd, buy.notional_usd * 0.0002)
        self.assertAlmostEqual(buy.realized_pnl_usd, -buy.fee_usd)
        self.assertAlmostEqual(buy.unrealized_pnl_usd, -0.005)
        self.assertAlmostEqual(engine.equity_usd, 100 + buy.total_pnl_usd)
        self.assertGreater(engine.max_drawdown_pct, 0)

        ask_price = engine.ask_quote.price
        sell = engine.on_book(BookTop(ask_price, ask_price + 0.02, 0.1, 9, 4))
        self.assertEqual(sell.side, "sell")
        self.assertAlmostEqual(sell.price, ask_price)
        self.assertAlmostEqual(sell.inventory_after, 0)
        self.assertAlmostEqual(sell.realized_pnl_usd, (ask_price - buy_price) * 0.1 - buy.fee_usd - sell.fee_usd)
        self.assertEqual(sell.unrealized_pnl_usd, 0)
        self.assertAlmostEqual(engine.avg_spread_captured_bps, (ask_price / buy_price - 1) * 10_000)
        self.assertEqual((engine.buy_fills, engine.sell_fills), (1, 1))

    def test_short_cover_and_flip_uses_weighted_cost_and_marks_new_long(self) -> None:
        engine = self.engine()
        engine.on_book(book(100))
        first = engine.on_book(book(101, depth=0.05))
        second = engine.on_book(book(102, depth=0.05))
        short_entry = (first.price + second.price) / 2
        self.assertAlmostEqual(engine.average_entry, short_entry)
        buy = engine.on_book(book(100, depth=0.15))
        self.assertAlmostEqual(engine.inventory, 0.05)
        self.assertAlmostEqual(engine.average_entry, buy.price)
        self.assertAlmostEqual(buy.realized_pnl_usd,
                               (short_entry - buy.price) * 0.1 - first.fee_usd - second.fee_usd - buy.fee_usd)
        self.assertAlmostEqual(buy.unrealized_pnl_usd, (100 - buy.price) * 0.05)

    def test_drawdown_marks_ticks_without_fills(self) -> None:
        engine = self.engine(equity=200)
        engine.on_book(book(100))
        engine.on_book(book(99))
        engine.cancel_quotes()
        self.assertIsNone(engine.on_book(book(101)))
        peak = engine.equity_usd
        self.assertGreater(peak, 200)
        self.assertEqual(engine.peak_equity_usd, peak)
        engine.cancel_quotes()
        self.assertIsNone(engine.on_book(book(97)))
        drawdown = (peak - engine.equity_usd) / peak * 100
        self.assertAlmostEqual(engine.max_drawdown_pct, drawdown)
        engine.cancel_quotes()
        engine.on_book(book(102))
        self.assertGreater(engine.peak_equity_usd, peak)
        self.assertAlmostEqual(engine.max_drawdown_pct, drawdown)

    def test_csv_appends_across_sessions_and_recent_stats_are_newest_first(self) -> None:
        self.assertEqual(recent_fills(self.path), [])
        for coin, price in (("BTC", 100), ("ETH", 200)):
            engine = self.engine(coin=coin)
            engine.on_book(book(price))
            fill = engine.on_book(book(price * 0.98))
        with self.path.open(newline="", encoding="utf-8") as stream:
            reader = csv.DictReader(stream)
            self.assertEqual(reader.fieldnames, [
                "timestamp", "coin", "side", "price", "qty", "notional_usd", "fee_usd",
                "spread_bps", "inventory_after", "inventory_usd_after", "realized_pnl_usd",
                "unrealized_pnl_usd", "total_pnl_usd", "max_drawdown_pct",
            ])
            rows = list(reader)
        self.assertEqual([row["coin"] for row in rows], ["BTC", "ETH"])
        self.assertIsNotNone(datetime.fromisoformat(rows[1]["timestamp"]).utcoffset())
        self.assertEqual(rows[1]["side"], "buy")
        self.assertAlmostEqual(float(rows[1]["notional_usd"]), fill.price * fill.qty)
        self.assertAlmostEqual(float(rows[1]["total_pnl_usd"]), fill.total_pnl_usd)
        self.assertEqual(recent_fills(self.path, limit=1), [rows[1]])

    def test_position_events_record_partial_close_and_split_a_flip(self) -> None:
        events_path = self.path.with_name("positions.csv")
        engine = self.engine(position_events_csv=events_path, order_usd=80, max_inventory_usd=200)
        engine.on_book(book(100))

        def cross(side, depth):
            if side == "buy":
                price = engine.bid_quote.price
                return engine.on_book(BookTop(price - 0.01, price, 10, depth))
            price = engine.ask_quote.price
            return engine.on_book(BookTop(price, price + 0.01, depth, 10))

        cross("sell", 0.125)
        cross("sell", 0.125)
        cross("buy", 0.0625)
        flip = cross("buy", 0.25)
        close = cross("sell", 0.0625)
        with events_path.open(newline="", encoding="utf-8") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual([(r["position_side"], r["action"]) for r in rows], [
            ("SHORT", "OPEN"), ("SHORT", "ADD"), ("SHORT", "REDUCE"), ("SHORT", "CLOSE"),
            ("LONG", "OPEN"), ("LONG", "CLOSE"),
        ])
        self.assertEqual([r["fill_number"] for r in rows], ["1", "2", "3", "4", "4", "5"])
        self.assertEqual(len({r["session_id"] for r in rows}), 1)
        self.assertTrue(all(r["timestamp"] == flip.timestamp for r in rows[3:5]))
        self.assertAlmostEqual(sum(float(r["fee_usd"]) for r in rows[3:5]), flip.fee_usd)
        self.assertAlmostEqual(sum(float(r["net_realized_delta_usd"]) for r in rows), close.realized_pnl_usd)
        self.assertEqual([float(r["inventory_after"]) for r in rows[3:]], [0.0, 0.0625, 0.0])

    def test_disallows_reusing_the_fills_file_for_events(self) -> None:
        with self.assertRaisesRegex(ValueError, "separate CSV"):
            self.engine(position_events_csv=self.path)

    def test_leverage_reserves_margin_and_marks_pnl_at_the_perpetual_mark(self) -> None:
        events = self.path.with_name("positions.csv")
        engine = self.engine(leverage=40, order_usd=5000, max_inventory_usd=5000, position_events_csv=events)
        engine.on_book(BookTop(99.99, 100.01, 100, 100, mark_price=100))
        self.assertLess(engine.bid_quote.qty, 40)  # Retain cash for fees at maximum leverage capacity.
        fill = engine.on_book(BookTop(99.88, 99.89, 100, 100, mark_price=99.95))
        self.assertGreater(fill.notional_usd, 3900)
        self.assertLessEqual(engine.initial_margin_usd, engine.equity_usd)
        self.assertAlmostEqual(engine.unrealized_pnl_usd, fill.qty * (99.95 - fill.price))
        with events.open(newline="", encoding="utf-8") as stream:
            event = next(csv.DictReader(stream))
        self.assertEqual((event["position_side"], event["action"], event["leverage"]), ("LONG", "OPEN", "40"))
        self.assertAlmostEqual(float(event["initial_margin_after_fill_usd"]), engine.initial_margin_usd)

    def test_leverage_liquidates_on_mark_for_long_and_short(self) -> None:
        for side, entry_book, liquidation_book, expected_exit in (
            ("LONG", BookTop(99.88, 99.89, 100, 100, mark_price=99.89),
             BookTop(89.99, 90.01, 100, 100, mark_price=90), 89.99),
            ("SHORT", BookTop(100.11, 100.12, 100, 100, mark_price=100.11),
             BookTop(109.99, 110.01, 100, 100, mark_price=110), 110.01),
        ):
            with self.subTest(side=side):
                events = self.path.with_name(f"{side}.csv")
                engine = self.engine(leverage=40, order_usd=1000, max_inventory_usd=4000,
                                     position_events_csv=events)
                engine.on_book(BookTop(99.99, 100.01, 100, 100, mark_price=100))
                opened = engine.on_book(entry_book)
                self.assertAlmostEqual(opened.notional_usd, 1000)
                closed = engine.on_book(liquidation_book)
                self.assertTrue(engine.liquidated)
                self.assertEqual(engine.inventory, 0)
                self.assertEqual(closed.price, expected_exit)
                self.assertAlmostEqual(closed.fee_usd, closed.notional_usd * 0.00045)
                self.assertIsNone(engine.on_book(entry_book))
                with events.open(newline="", encoding="utf-8") as stream:
                    rows = list(csv.DictReader(stream))
                self.assertEqual([(r["position_side"], r["action"]) for r in rows],
                                 [(side, "OPEN"), (side, "LIQUIDATION")])

    def test_requires_a_mark_in_leveraged_mode(self) -> None:
        with self.assertRaisesRegex(ValueError, "requires a perpetual mark"):
            self.engine(leverage=40).on_book(book(100))

    def test_state_persists_across_restart_without_resetting_equity_or_duplicating_fills(self) -> None:
        state_db = self.path.with_suffix(".sqlite3")
        events_path = self.path.with_name("pos.csv")
        e1 = self.engine(
            leverage=40, order_usd=1000, max_inventory_usd=4000, equity=1000,
            position_events_csv=events_path, state_db=state_db,
        )
        e1.on_book(BookTop(99.99, 100.01, 100, 100, timestamp_ms=1000, mark_price=100.0))
        fill1 = e1.on_book(BookTop(99.88, 99.89, 100, 100, timestamp_ms=2000, mark_price=99.90))
        self.assertIsNotNone(fill1)
        saved_session = e1.session_id
        saved_inv = e1.inventory
        saved_realized = e1.realized_pnl_usd

        # Restart from the same SQLite state DB
        e2 = self.engine(
            leverage=40, order_usd=1000, max_inventory_usd=4000, equity=1000,
            position_events_csv=events_path, state_db=state_db,
        )
        self.assertEqual(e2.session_id, saved_session)
        self.assertAlmostEqual(e2.inventory, saved_inv)
        self.assertAlmostEqual(e2.realized_pnl_usd, saved_realized)
        self.assertEqual((e2.buy_fills, e2.sell_fills), (1, 0))
        # Replaying the same book timestamp must NOT duplicate a fill
        self.assertIsNone(e2.on_book(BookTop(99.88, 99.89, 100, 100, timestamp_ms=2000, mark_price=99.90)))
        self.assertEqual((e2.buy_fills, e2.sell_fills), (1, 0))

    def test_funding_accrual_adjusts_pnl_and_can_trigger_liquidation(self) -> None:
        state_db = self.path.with_suffix(".sqlite3")
        e = self.engine(leverage=40, order_usd=1000, max_inventory_usd=4000, equity=100, state_db=state_db)
        e.on_book(BookTop(99.99, 100.01, 100, 100, timestamp_ms=1000, mark_price=100.0))
        fill = e.on_book(BookTop(99.88, 99.89, 100, 100, timestamp_ms=2000, mark_price=100.0))
        self.assertGreater(fill.inventory_after, 0)
        before = e.realized_pnl_usd
        # Long pays positive funding: -inventory * 100 * 0.001 = -$1.0
        delta = e.apply_funding([(3600_000, 0.001)], mark_price=100.0)
        self.assertLess(delta, 0)
        self.assertAlmostEqual(e.realized_pnl_usd, before + delta)
        # Replaying same funding timestamp is a no-op
        self.assertEqual(e.apply_funding([(3600_000, 0.001)], mark_price=100.0), 0.0)

    def test_lock_prevents_duplicate_runner(self) -> None:
        import fcntl
        lock_path = self.path.with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            cfg = MarketMakerConfig(csv_path=self.path, lock_path=lock_path)
            with self.assertRaisesRegex(RuntimeError, "already running"):
                run_market_maker(cfg, max_ticks=1, book_source=lambda _: book(100), output=io.StringIO())

    def test_state_paths_are_per_coin_and_btc_keeps_the_legacy_file(self) -> None:
        base = self.path.with_suffix(".sqlite3")
        self.assertEqual(coin_scoped_path(base, "BTC"), base)
        self.assertEqual(coin_scoped_path(base, "btc"), base)
        eth = coin_scoped_path(base, "ETH")
        self.assertEqual(eth, base.with_name("mm_fills.ETH.sqlite3"))
        self.assertEqual(coin_scoped_path(eth, "ETH"), eth)
        self.assertNotEqual(eth, coin_scoped_path(base, "SOL"))
        # ':' and '-' (or '_') must not collapse into the same file.
        self.assertNotEqual(coin_scoped_path(base, "XYZ:ABC"),
                            coin_scoped_path(base, "XYZ-ABC"))
        self.assertNotEqual(coin_scoped_path(base, "XYZ:ABC"),
                            coin_scoped_path(base, "XYZ_ABC"))
        self.assertIn("XYZ_cABC", coin_scoped_path(base, "XYZ:ABC").name)

    def test_orphan_inventory_history_is_ignored_when_the_state_row_is_missing(self) -> None:
        db = self.path.with_suffix(".sqlite3")
        db.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "CREATE TABLE mm_inventory_history "
                "(book_time_ms INTEGER PRIMARY KEY, inventory REAL NOT NULL)"
            )
            conn.execute("INSERT INTO mm_inventory_history VALUES (1000, 5.0)")
        engine = self.engine(coin="ETH", state_db=db)
        self.assertEqual(engine._inventory_history, [])
        self.assertEqual(engine.apply_funding([(3600_000, 0.001)], mark_price=100.0), 0.0)

    def test_flat_coin_cannot_charge_funding_from_another_coins_history(self) -> None:
        base = self.path.with_suffix(".sqlite3")
        events = self.path.with_name("positions.csv")
        btc_db = coin_scoped_path(base, "BTC")
        btc = self.engine(
            coin="BTC", leverage=40, order_usd=1000, max_inventory_usd=4000, equity=1000,
            position_events_csv=events, state_db=btc_db,
        )
        btc.on_book(BookTop(99.99, 100.01, 100, 100, timestamp_ms=1000, mark_price=100.0))
        fill = btc.on_book(BookTop(99.88, 99.89, 100, 100, timestamp_ms=2000, mark_price=99.90))
        self.assertIsNotNone(fill)
        self.assertGreater(btc.inventory, 0)

        eth = self.engine(
            coin="ETH", order_usd=1000, max_inventory_usd=4000, equity=1000,
            position_events_csv=events, state_db=coin_scoped_path(base, "ETH"),
        )
        self.assertEqual(eth.inventory, 0)
        self.assertEqual(eth._inventory_history, [])
        self.assertEqual(eth.apply_funding([(3600_000, 0.001)], mark_price=100.0), 0.0)

        # Pointing a coin at another coin's state DB must fail closed instead of
        # silently reusing its inventory history.
        with self.assertRaisesRegex(ValueError, "belongs to BTC"):
            self.engine(
                coin="ETH", order_usd=1000, max_inventory_usd=4000, equity=1000,
                state_db=btc_db,
            )

    def test_locks_and_book_dedupe_are_per_coin(self) -> None:
        import fcntl
        lock_base = self.path.with_suffix(".lock")
        btc_lock = coin_scoped_path(lock_base, "BTC")
        eth_lock = coin_scoped_path(lock_base, "ETH")
        self.assertNotEqual(btc_lock, eth_lock)
        btc_lock.parent.mkdir(parents=True, exist_ok=True)
        with btc_lock.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            eth = run_market_maker(
                MarketMakerConfig(coin="ETH", csv_path=self.path, lock_path=eth_lock),
                max_ticks=1, book_source=lambda _: book(200, timestamp_ms=1000),
                output=io.StringIO(),
            )
        self.assertEqual(eth.book.mid, 200)
        self.assertEqual(eth._last_book_ts_ms, 1000)

    def test_two_coins_run_concurrently_with_separate_state_and_funding(self) -> None:
        base = self.path.with_suffix(".sqlite3")

        def simulate(coin: str, price: float, order_usd: float) -> PaperMarketMaker:
            engine = self.engine(
                coin=coin, order_usd=order_usd, max_inventory_usd=4000,
                equity=1000, state_db=coin_scoped_path(base, coin),
            )
            engine.on_book(BookTop(price - .01, price + .01, 100, 100, timestamp_ms=1000, mark_price=price))
            engine.on_book(BookTop(price * .99, price * .99 + .01, 100, 100, timestamp_ms=2000, mark_price=price))
            engine.apply_funding([(3600_000, 0.001)], mark_price=price)
            return engine

        with ThreadPoolExecutor(max_workers=2) as pool:
            btc, eth = [f.result() for f in (pool.submit(simulate, "BTC", 100.0, 1000.0),
                                             pool.submit(simulate, "ETH", 200.0, 2000.0))]
        self.assertGreater(btc.inventory, 0)
        self.assertGreater(eth.inventory, 0)
        self.assertAlmostEqual(eth.funding_pnl_usd, 2 * btc.funding_pnl_usd, places=9)
        for coin, engine in (("BTC", btc), ("ETH", eth)):
            reloaded = self.engine(
                coin=coin, order_usd=1000, max_inventory_usd=4000,
                equity=1000, state_db=coin_scoped_path(base, coin),
            )
            self.assertAlmostEqual(reloaded.inventory, engine.inventory, places=9)
            self.assertAlmostEqual(reloaded.funding_pnl_usd, engine.funding_pnl_usd, places=9)

    def test_legacy_csv_bootstrap_handles_partial_fills_reversal_and_zero_funding(self) -> None:
        from autotrader.mm_paper import reconstruct_state_from_csv

        events_path = self.path.with_name("legacy_positions.csv")
        # 1. Run a legacy engine WITHOUT state_db through partial fills, add, reduce, and full reversal
        legacy = self.engine(
            leverage=40, order_usd=1000, max_inventory_usd=4000, equity=1000,
            position_events_csv=events_path, state_db=None,
        )
        legacy.on_book(BookTop(99.99, 100.01, 100, 100, timestamp_ms=1000, mark_price=100.0))
        # Partial buy (depth=3) -> LONG 3
        p = legacy.bid_quote.price
        legacy.on_book(BookTop(p - 0.01, p, 100, 3.0, timestamp_ms=2000, mark_price=p))
        # Add buy (depth=2) -> LONG 5
        p = legacy.bid_quote.price
        legacy.on_book(BookTop(p - 0.01, p, 100, 2.0, timestamp_ms=3000, mark_price=p))
        # Partial sell reduce (depth=2) -> LONG 3
        p = legacy.ask_quote.price
        legacy.on_book(BookTop(p, p + 0.01, 2.0, 100, timestamp_ms=4000, mark_price=p))
        # Reversal sell (depth=7) -> flips LONG 3 to SHORT 4
        p = legacy.ask_quote.price
        legacy.on_book(BookTop(p, p + 0.01, 7.0, 100, timestamp_ms=5000, mark_price=p))
        self.assertLess(legacy.inventory, 0)

        # 2. Boot new engine WITH fresh state_db -> must bootstrap from legacy CSV automatically
        state_db = self.path.with_suffix(".sqlite3")
        migrated = self.engine(
            leverage=40, order_usd=1000, max_inventory_usd=4000, equity=1000,
            position_events_csv=events_path, state_db=state_db,
        )
        self.assertEqual(migrated.session_id, legacy.session_id)
        self.assertAlmostEqual(migrated.inventory, legacy.inventory, places=9)
        self.assertAlmostEqual(migrated.average_entry, legacy.average_entry, places=6)
        self.assertAlmostEqual(migrated.realized_pnl_usd, legacy.realized_pnl_usd, places=6)
        self.assertEqual(migrated.funding_pnl_usd, 0.0)
        self.assertEqual((migrated.buy_fills, migrated.sell_fills), (legacy.buy_fills, legacy.sell_fills))

        # 3. Also verify fills-only CSV fallback (without position_events_csv)
        fills_only = reconstruct_state_from_csv(
            coin="BTC", starting_equity=1000.0, fills_csv=self.path, position_events_csv=None,
        )
        self.assertIsNotNone(fills_only)
        self.assertAlmostEqual(fills_only["inventory"], legacy.inventory, places=9)
        self.assertAlmostEqual(fills_only["average_entry"], legacy.average_entry, places=6)
        self.assertAlmostEqual(fills_only["realized_pnl_usd"], legacy.realized_pnl_usd, places=6)
        self.assertEqual(fills_only["funding_pnl_usd"], 0.0)

        # 4. Tampered CSV must fail closed with ValueError
        bad_csv = self.path.with_name("tampered.csv")
        rows = list(csv.DictReader(events_path.open(newline="", encoding="utf-8")))
        rows[-1]["inventory_after"] = "999.0"
        with bad_csv.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        with self.assertRaisesRegex(ValueError, "inventory mismatch"):
            reconstruct_state_from_csv(coin="BTC", starting_equity=1000.0, position_events_csv=bad_csv)


class TestMarketMakerEntryPoints(unittest.TestCase):
    @patch("autotrader.mm_paper._fetch_public_info")
    def test_fetches_the_mark_for_the_selected_coin(self, info) -> None:
        info.side_effect = [
            {"time": 123, "levels": [[{"px": "99", "sz": "2"}], [{"px": "101", "sz": "3"}]]},
            [{"universe": [{"name": "ETH"}, {"name": "BTC"}]}, [{"markPx": "30"}, {"markPx": "99.5"}]],
        ]
        top = fetch_leveraged_book("BTC")
        self.assertEqual((top.mid, top.mark_price), (100, 99.5))

    @patch("autotrader.mm_paper.urllib.request.urlopen")
    def test_public_book_request_parses_touch_prices_and_depth(self, urlopen) -> None:
        raw = {"time": 123, "levels": [[{"px": "99", "sz": "2"}], [{"px": "101", "sz": "3"}]]}
        urlopen.return_value = io.BytesIO(json.dumps(raw).encode())
        top = fetch_book("BTC")
        self.assertEqual(top, BookTop(99, 101, 2, 3, 123))
        self.assertEqual(top.mid, 100)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(json.loads(request.data), {"type": "l2Book", "coin": "BTC"})
        urlopen.return_value = io.BytesIO(b'{"levels":[[],[]]}')
        with self.assertRaisesRegex(ValueError, "No usable L2 book"):
            fetch_book("BTC")

    @patch("autotrader.mm_paper.time.sleep")
    def test_polling_recovers_from_http_and_timeout_and_cancels_stale_quotes(self, sleep) -> None:
        error = HTTPError("https://example.invalid", 503, "Unavailable", {}, io.BytesIO())
        self.addCleanup(error.close)
        books = iter((book(100), error, TimeoutError(), book(98)))

        def source(coin: str) -> BookTop:
            value = next(books)
            if isinstance(value, Exception):
                raise value
            return value

        output = io.StringIO()
        engine = run_market_maker(MarketMakerConfig(), max_ticks=4, book_source=source, output=output)
        self.assertEqual(engine.book.mid, 98)
        self.assertEqual(engine.buy_fills, 0)
        self.assertEqual(sleep.call_count, 3)
        self.assertEqual(output.getvalue().count("market data unavailable"), 2)
        self.assertIn("paper session", output.getvalue())

    def test_keyboard_interrupt_prints_summary_and_cli_zero_ticks_needs_no_feed(self) -> None:
        def interrupt(coin: str) -> BookTop:
            raise KeyboardInterrupt

        output = io.StringIO()
        run_market_maker(MarketMakerConfig(), book_source=interrupt, output=output)
        self.assertIn("paper session", output.getvalue())
        with patch("sys.stdout", output):
            self.assertEqual(main(["--coin", "sol", "--max-ticks", "0"]), 0)
        self.assertIn("SOL paper session", output.getvalue())

    @patch("autotrader.mm_paper.run_market_maker")
    def test_main_splits_one_state_db_and_lock_per_coin(self, run) -> None:
        with tempfile.TemporaryDirectory() as directory:
            csv_path = Path(directory) / "logs" / "mm_fills.csv"
            state = csv_path.with_suffix(".sqlite3")
            lock = csv_path.with_suffix(".lock")
            for coin in ("BTC", "ETH"):
                self.assertEqual(main([
                    "--coin", coin, "--state-db", str(state), "--lock-path", str(lock),
                    "--csv-path", str(csv_path), "--max-ticks", "1",
                ]), 0)
            btc_cfg = run.call_args_list[0].args[0]
            eth_cfg = run.call_args_list[1].args[0]
            self.assertEqual(btc_cfg.state_db, state)
            self.assertEqual(btc_cfg.lock_path, lock)
            self.assertEqual(eth_cfg.state_db, state.with_name("mm_fills.ETH.sqlite3"))
            self.assertEqual(eth_cfg.lock_path, lock.with_name("mm_fills.ETH.lock"))

            # No explicit --state-db: the default is also coin-scoped.
            self.assertEqual(main(["--coin", "SOL", "--csv-path", str(csv_path),
                                   "--max-ticks", "1"]), 0)
            sol_cfg = run.call_args_list[2].args[0]
            self.assertEqual(sol_cfg.state_db, state.with_name("mm_fills.SOL.sqlite3"))

    @patch("autotrader.mm_paper.run_market_maker")
    def test_main_scopes_explicit_state_even_with_zero_ticks(self, run) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "shared.sqlite3"
            self.assertEqual(main(["--coin", "ETH", "--state-db", str(base),
                                   "--max-ticks", "0"]), 0)
            config = run.call_args.args[0]
            self.assertEqual(config.state_db, base.with_name("shared.ETH.sqlite3"))

    def test_main_reports_an_invalid_coin_clearly(self) -> None:
        error = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(error):
            with self.assertRaises(SystemExit):
                main(["--coin", "A/B", "--state-db", str(Path(directory) / "x.sqlite3"),
                      "--max-ticks", "0"])
        self.assertIn("Invalid coin", error.getvalue())

    def test_tui_forwards_parameters_and_displays_recent_stats(self) -> None:
        console = Console(file=io.StringIO(), width=120)
        with (
            patch("autotrader.tui.arrow_select", return_value="run") as select,
            patch("autotrader.tui.Prompt.ask", side_effect=["eth", ""]),
            patch("autotrader.tui.FloatPrompt.ask", side_effect=[20, 8, 150, 5]),
            patch("autotrader.tui.run_market_maker") as run,
        ):
            market_maker_menu(console, is_th=True)
            self.assertIn("ทำตลาดจำลอง", select.call_args.args[1])
            self.assertEqual(run.call_args.args[0], MarketMakerConfig(
                coin="ETH", order_usd=20, base_spread_bps=8, max_inventory_usd=150, interval_sec=5,
            ))
        rows = [{
            "timestamp": "2026-01-01T00:00:00+00:00", "coin": "ETH", "side": "buy", "price": "200",
            "fee_usd": "0.003", "inventory_usd_after": "20", "total_pnl_usd": "-0.025",
            "max_drawdown_pct": "0.025",
        }]
        with (
            patch("autotrader.tui.arrow_select", return_value="stats"),
            patch("autotrader.tui.Prompt.ask", return_value=""),
            patch("autotrader.tui.recent_fills", return_value=rows),
        ):
            market_maker_menu(console, is_th=False)
        self.assertIn("Recent market maker fills", console.file.getvalue())
        self.assertIn("-0.0250", console.file.getvalue())

    def test_main_tui_routes_to_market_maker_in_both_languages(self) -> None:
        for language, label in (("en", "Market Maker (Paper Trade)"), ("th", "ทำตลาดจำลอง")):
            with (
                self.subTest(language=language),
                patch("autotrader.tui.load_config", return_value=AutotraderConfig(language=language)),
                patch("autotrader.tui.DecisionStore"),
                patch("autotrader.tui.Console", return_value=Console(file=io.StringIO())),
                patch("autotrader.tui.render_dashboard"),
                patch("autotrader.tui.arrow_select", side_effect=["mm_paper", "0"]) as select,
                patch("autotrader.tui.market_maker_menu") as menu,
            ):
                self.assertEqual(run_tui(), 0)
                choices = dict(select.call_args_list[0].args[2])
                self.assertIn(label, choices["mm_paper"])
                self.assertIn("loop_paper", choices)
                self.assertIn("loop_privyn", choices)
                self.assertEqual(menu.call_args.kwargs["is_th"], language == "th")


if __name__ == "__main__":
    unittest.main()

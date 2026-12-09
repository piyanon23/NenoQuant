"""Offline coverage for Research Paper candle freshness reporting."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from autotrader.local_market_data import Book, MarketData
from autotrader.local_paper import PortfolioBook
from autotrader.research_candidates import EXTRA_STRATEGIES
from autotrader.research_paper import INTERVAL, candle_freshness, run_once


class ResearchPaperFreshnessTests(unittest.TestCase):
    def test_late_closed_candles_stay_stale_without_skipping_active_checks(self):
        boundary = 1_800_000_000 // INTERVAL * INTERVAL
        poll_started = boundary + 30
        received_at = boundary + 91
        last_open = boundary - INTERVAL
        candles = []
        for index in range(220):
            opened = last_open - (219 - index) * INTERVAL
            close = 100.0 + index * 0.01
            candles.append({"t": opened * 1000, "o": close, "h": close + 1,
                            "l": close - 1, "c": close, "v": 10.0})

        feed = MarketData()
        feed.marks = {"BTC": 121.0}
        feed.book = Book(received_at * 1000, 121.0, 122.0, 0.0)
        receipt_freshness = candle_freshness({"BTC": candles}, received_at)
        with TemporaryDirectory() as directory:
            book = PortfolioBook(Path(directory), strategies=tuple(EXTRA_STRATEGIES))
            name = next(iter(EXTRA_STRATEGIES))
            state = book.load(name)
            state["active"] = {
                "opened": poll_started - 600,
                "funding_check": poll_started - 120,
                "legs": [{"symbol": "BTC", "side": 1, "qty": 1.0, "entry": 100.0,
                          "funding_after": (poll_started - 120) * 1000}],
                "data": {"stop": 90.0, "target": 120.0},
            }
            book.save(name, state, [])
            funding_stamp = (poll_started - 30) * 1000
            with patch.object(feed, "funding_history", return_value=[(funding_stamp, 0.001)]):
                result = run_once(book, feed, poll_started, {"BTC": candles},
                                  health_freshness=receipt_freshness)

            for row in result.values():
                self.assertIn("waiting: stale 15m candles", row["status"])
                self.assertEqual(row["candle_freshness"]["status"], "stale")
                self.assertEqual(row["candle_freshness"]["oldest_age_seconds_at_receipt"], 91)
                self.assertEqual(row["candle_freshness"]["stale_coins"], ["BTC"])
            self.assertEqual(result[name]["events_this_cycle"], 2)  # Funding and target close.
            self.assertIsNone(book.load(name)["active"])

            # The next 30s poll has no new candles, but carries freshness only for health.
            later = run_once(book, feed, received_at + 30, None,
                             health_freshness=result[name]["candle_freshness"])
            for row in later.values():
                self.assertIn("waiting: stale 15m candles", row["status"])
                self.assertEqual(row["candle_freshness"]["status"], "stale")
                self.assertEqual(row["candle_freshness"]["oldest_age_seconds_at_receipt"], 91)

    def test_fresh_arrival_stays_fresh_on_later_no_candle_poll(self):
        boundary = 1_800_000_000 // INTERVAL * INTERVAL
        last_open = boundary - INTERVAL
        candles = []
        for index in range(220):
            opened = last_open - (219 - index) * INTERVAL
            close = 100.0 + index * 0.01
            candles.append({"t": opened * 1000, "o": close, "h": close + 1,
                            "l": close - 1, "c": close, "v": 10.0})
        received_at = boundary + 60
        receipt_freshness = candle_freshness({"BTC": candles}, received_at)
        self.assertEqual(receipt_freshness["status"], "fresh")
        self.assertEqual(receipt_freshness["oldest_age_seconds_at_receipt"], 60)

        feed = MarketData()
        feed.marks = {"BTC": 100.0}
        with TemporaryDirectory() as directory:
            book = PortfolioBook(Path(directory), strategies=tuple(EXTRA_STRATEGIES))
            current = candles[-1]["t"]
            for name in EXTRA_STRATEGIES:
                state = book.load(name)
                state["last_key"] = current
                book.save(name, state, [])
            first = run_once(book, feed, received_at, {"BTC": candles},
                             health_freshness=receipt_freshness)
            later = run_once(book, feed, received_at + 60, None,
                             health_freshness=first[next(iter(EXTRA_STRATEGIES))]["candle_freshness"])

        for row in first.values():
            self.assertEqual(row["status"], "processed")
            self.assertEqual(row["candle_freshness"]["status"], "fresh")
        for row in later.values():
            self.assertEqual(row["status"], "processed")
            self.assertEqual(row["candle_freshness"]["status"], "fresh")
            self.assertEqual(row["candle_freshness"]["oldest_age_seconds_at_receipt"], 60)


if __name__ == "__main__":
    unittest.main()

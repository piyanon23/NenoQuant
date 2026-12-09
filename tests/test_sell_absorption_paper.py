"""Regression tests for the BTC absorption trial and its control observations."""

import csv
import json
import unittest
from collections import deque
from pathlib import Path
from tempfile import TemporaryDirectory

from autotrader.sell_absorption_paper import (
    BASELINE_WINDOWS, Observation, OutcomeStudy, Snapshot, Trade, Trial, evaluate_window,
)


START = 1_800_000_000_000


def book(offset, size=1, bid=49_998, ask=50_002):
    return Snapshot(START + offset, ((bid, size), (bid - 1, 1)), ask)


class SellAbsorptionTests(unittest.TestCase):
    def test_window_rollover_keeps_latest_book_for_health_check(self):
        with TemporaryDirectory() as directory:
            trial = Trial(Path(directory))
            trial.reset_feed(START)
            trial.next_end = START + 30_000
            latest = book(29_000)
            trial.latest_depth = latest
            trial.books.append(latest)
            trial.tick(START + 31_500)
            self.assertFalse(trial.books)
            health = json.loads((Path(directory) / "health.json").read_text())
            self.assertEqual(health["status"], "warming up")
            self.assertIs(trial.latest_depth, latest)

    def test_distinguishes_absorption_from_heavy_sell_controls(self):
        baseline = deque([15_000] * BASELINE_WINDOWS)
        snapshots = [book(i * 1000) for i in range(20)]
        snapshots += [book(i * 1000, 2, 50_009, 50_012) for i in range(20, 30)]
        heavy = [Trade(START + 5000, "A", 48_000), Trade(START + 8000, "B", 8000)]
        signal = evaluate_window(START, heavy, snapshots, baseline)
        self.assertEqual(signal.cohort, "absorption")
        self.assertEqual(signal.threshold_usd, 30_000)
        ongoing = [*heavy, Trade(START + 24_000, "A", 20_000)]
        control = evaluate_window(START, ongoing, snapshots, baseline)
        self.assertEqual(control.cohort, "heavy_sell_control")
        self.assertIsNone(evaluate_window(START, heavy, snapshots, deque()).cohort)
        self.assertIsNone(evaluate_window(START, heavy, snapshots[:-7], baseline))

    def test_study_records_net_costs_and_marks_missing_horizons(self):
        sample = Observation(48_000, 0.86, 30_000, 0.05, 2.1, 1.5, "absorption")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            study = OutcomeStudy(root)
            study.add(START, sample, book(31_000))
            study.add(START, sample, book(31_000))
            study.finish(book(91_000, bid=50_050, ask=50_052))
            study = OutcomeStudy(root)
            study.finish(book(230_000))
            study.export()
            with study.csv_path.open() as file:
                results = list(csv.DictReader(file))
            self.assertEqual(len(results), 3)
            self.assertEqual(results[0]["status"], "OBSERVED")
            self.assertLess(float(results[0]["net_bps"]), 0)
            self.assertEqual(results[1]["status"], "MISSED_QUOTE")
            self.assertEqual(results[2]["status"], "PENDING")

    def test_paper_fill_uses_next_quote_and_positions_survive_restart(self):
        sample = Observation(48_000, 0.86, 30_000, 0.05, 2.1, 1.5, "absorption")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            trial = Trial(root)
            trial.pending = [(START, START + 31_500, sample)]
            trial.use_book(book(31_000), START + 31_500)
            self.assertIsNone(trial.state["active"])
            trial.use_book(book(32_000), START + 32_000)
            trial = Trial(root)
            leg, = trial.state["active"]["legs"]
            self.assertAlmostEqual(leg["entry"], 50_002 * 1.0002)
            trial.use_book(book(33_000, bid=49_700, ask=49_702), START + 33_000)
            self.assertIsNone(trial.state["active"])
            self.assertLess(trial.state["balance"], 1000)
            with (root / "sell_absorption.csv").open() as file:
                self.assertEqual([row["event"] for row in csv.DictReader(file)], ["OPEN", "CLOSE"])

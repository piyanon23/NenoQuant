"""Unit tests for Local Arena 100 (100 strategies, dynamic exits, SQLite + single XLSX/CSV export)."""
from __future__ import annotations

import unittest
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import load_workbook

from autotrader import arena100_export as aexp
from autotrader import arena100_strategies as astrat
from autotrader import local_arena100 as arena


def _make_bars(n: int = 240, start_px: float = 100.0, step: float = 0.15, interval_s: int = 900) -> list[dict]:
    bars = []
    t0 = 1_700_000_000
    px = start_px
    for i in range(n):
        o = px
        c = px + step
        h = max(o, c) + 0.25
        l = min(o, c) - 0.25
        bars.append({
            "t": (t0 + i * interval_s) * 1000,
            "T": (t0 + (i + 1) * interval_s) * 1000 - 1,
            "o": o, "h": h, "l": l, "c": c, "v": 1000.0 + (i % 7) * 120.0,
        })
        px = c
    return bars


class TestLocalArena100(unittest.TestCase):
    def test_100_unique_specs_and_family_constraints(self) -> None:
        self.assertEqual(len(astrat.SPECS), 104)
        self.assertEqual(len({s.sid for s in astrat.SPECS}), 104)
        fam_counts = Counter(s.family for s in astrat.SPECS)
        for fam in ("A", "B", "C", "D", "E", "F", "G", "H", "I", "J"):
            self.assertEqual(fam_counts[fam], 10)
        self.assertEqual(fam_counts["K"], 1)
        self.assertEqual(fam_counts["L"], 3)
        for s in astrat.SPECS:
            if s.family == "L":
                self.assertEqual(s.starting_equity_usd, 30.0)
                self.assertGreater(s.margin_pct, 0.0)
        for s in astrat.SPECS:
            if s.family == "I":
                self.assertEqual(s.coins, ("BTC",))
                self.assertGreaterEqual(s.sl_pct, 0.009)
            if s.family == "G":
                self.assertGreaterEqual(s.sl_pct, 0.009)

    def test_all_100_signals_evaluate_cleanly(self) -> None:
        bars5 = _make_bars(240, 100.0, 0.1, 300)
        bars15 = _make_bars(240, 100.0, 0.15, 900)
        bars1h = _make_bars(240, 100.0, 0.3, 3600)
        ind5 = astrat.compute_indicators(bars5)
        ind15 = astrat.compute_indicators(bars15)
        ind1h = astrat.compute_indicators(bars1h)
        ctx = {
            "bars": {
                "5m": {c: bars5 for c in astrat.CORE_10_COINS},
                "15m": {c: bars15 for c in astrat.CORE_10_COINS},
                "1h": {c: bars1h for c in astrat.CORE_10_COINS},
            },
            "ind": {
                "5m": {c: ind5 for c in astrat.CORE_10_COINS},
                "15m": {c: ind15 for c in astrat.CORE_10_COINS},
                "1h": {c: ind1h for c in astrat.CORE_10_COINS},
            },
            "btc_gate": {"5m": (True, True), "15m": (True, True), "1h": (True, True)},
            "deriv": {c: {"funding": 0.0002, "basis": 0.001, "oi": 1e6, "oi_chg": 0.01} for c in astrat.CORE_10_COINS},
            "rs_ranks": {("15m", 20): {"top": "SOL", "bottom": "DOGE"}},
        }
        for spec in astrat.SPECS:
            sig = astrat.evaluate_signal(spec, spec.coins[0], ctx)
            self.assertIn(sig, (None, "LONG", "SHORT"))

    def test_dynamic_partial_50_and_multi_sheet_xlsx_export(self) -> None:
        with TemporaryDirectory() as td:
            base = Path(td)
            conn = arena.init_db(base / "arena100.db")
            spec = next(s for s in astrat.SPECS if s.exit_mode == "partial_50")
            bar0 = {"t": 1_700_000_000_000, "T": 1_700_000_899_999, "o": 100.0, "h": 100.2, "l": 99.8, "c": 100.0, "v": 1000.0}
            self.assertTrue(arena.try_open_position(conn, spec, spec.coins[0], "LONG", bar0))
            conn.row_factory = arena.sqlite3.Row
            pos = dict(conn.execute("SELECT * FROM open_positions WHERE sid = ?", (spec.sid,)).fetchone())
            # Hit +1R (not full TP yet) -> triggers partial_tp_1r and moves stop to breakeven
            r1 = pos["entry_price"] + pos["initial_sl_dist"] + 0.05
            bar1 = {"t": 1_700_000_900_000, "T": 1_700_001_799_999, "o": 100.5, "h": r1, "l": 100.2, "c": r1, "v": 1000.0}
            closed, _ = arena.evaluate_exit_step(conn, spec, pos, bar1, atr_val=0.4)
            self.assertFalse(closed)
            self.assertEqual(pos["partial_done"], 1)
            self.assertAlmostEqual(pos["notional_usd"], spec.notional_usd * 0.5, places=2)
            self.assertGreater(pos["stop_price"], pos["entry_price"])
            conn.commit()

            out = aexp.export_arena_files(conn, base)
            self.assertEqual(out["total_closed"], 1)
            self.assertEqual(out["total_open"], 1)
            self.assertTrue((base / "arena100_trades.csv").is_file())
            self.assertTrue((base / "arena100_report.xlsx").is_file())

            wb = load_workbook(base / "arena100_report.xlsx")
            self.assertEqual(len(wb.sheetnames), 16)
            self.assertEqual(wb.sheetnames[:4], ["Leaderboard", "Family_Summary", "Open_Positions", "All_Trades"])
            self.assertIn("K_Meta_Ensemble", wb.sheetnames)
            self.assertIn("L_30USD_Challenge", wb.sheetnames)
            self.assertEqual(wb["Leaderboard"].max_row, 105)  # header + 104 strategies
            self.assertEqual(wb["Family_Summary"].max_row, 13)  # header + 12 families
            conn.close()

    def test_30usd_compounding_and_partial_trail(self) -> None:
        with TemporaryDirectory() as td:
            base = Path(td)
            conn = arena.init_db(base / "arena100.db")
            l01 = next(s for s in astrat.SPECS if s.sid == "L01")
            bal = float(conn.execute("SELECT balance_usd FROM strategies WHERE sid = 'L01'").fetchone()[0])
            self.assertEqual(bal, 30.0)
            bar0 = {"t": 1_700_000_000_000, "T": 1_700_000_899_999, "o": 100.0, "h": 100.2, "l": 99.8, "c": 100.0, "v": 1000.0}
            self.assertTrue(arena.try_open_position(conn, l01, "BTC", "LONG", bar0))
            conn.row_factory = arena.sqlite3.Row
            pos = dict(conn.execute("SELECT * FROM open_positions WHERE sid = 'L01'").fetchone())
            # 30 * 0.40 * 30 = 360 notional
            self.assertAlmostEqual(pos["notional_usd"], 360.0, places=2)
            # Hit +1.5% -> partial 40% closes, remaining 60% = 216 notional, SL moves > entry
            bar1 = {"t": 1_700_000_900_000, "T": 1_700_001_799_999, "o": 100.5, "h": 101.6, "l": 100.4, "c": 101.6, "v": 1000.0}
            closed, _ = arena.evaluate_exit_step(conn, l01, pos, bar1, atr_val=0.3)
            self.assertFalse(closed)
            self.assertEqual(pos["partial_done"], 1)
            self.assertAlmostEqual(pos["notional_usd"], 216.0, places=2)
            self.assertGreater(pos["stop_price"], pos["entry_price"])
            conn.close()

    def test_k01_meta_ensemble_consensus_trigger(self) -> None:
        bars15 = _make_bars(240, 100.0, 0.15, 900)
        ind15 = astrat.compute_indicators(bars15)
        k01 = next(s for s in astrat.SPECS if s.sid == "K01")
        ctx = {
            "bars": {"5m": {}, "15m": {"BTC": bars15}, "1h": {}},
            "ind": {"5m": {}, "15m": {"BTC": ind15}, "1h": {}},
            "btc_gate": {"5m": (True, True), "15m": (True, True), "1h": (True, True)},
            "deriv": {},
            "online_weights": {"D01": 1.5, "E01": 1.2, "H01": 1.0},
            "cross_breadth_15m": 0.70,
            "votes": {"BTC": [("D01", "D", "LONG"), ("E01", "E", "LONG"), ("H01", "H", "LONG")]},
        }
        self.assertEqual(astrat.evaluate_signal(k01, "BTC", ctx), "LONG")
        # Low breadth blocks LONG
        ctx["cross_breadth_15m"] = 0.40
        self.assertIsNone(astrat.evaluate_signal(k01, "BTC", ctx))

    def test_top10_sl_test_specs_are_independent_copies(self) -> None:
        self.assertEqual(len(arena.SL_TEST_SPECS), 10)
        self.assertEqual(len({s.sid for s in arena.SL_TEST_SPECS}), 10)
        source_by_sid = {s.sid: s for s in astrat.SPECS}
        for clone, source_sid in zip(arena.SL_TEST_SPECS, arena.SL_TEST_SOURCE_SIDS):
            source = source_by_sid[source_sid]
            self.assertEqual(clone.rule, source.rule)
            self.assertEqual(clone.params, source.params)
            self.assertEqual(clone.interval, source.interval)
            self.assertEqual(clone.coins, source.coins)
            self.assertEqual(clone.exit_mode, "early_trail_06")
            self.assertNotEqual(clone.sid, source.sid)

        with TemporaryDirectory() as td:
            conn = arena.init_db(Path(td) / "arena100.db")
            leaderboard, _, _ = aexp.compute_strategy_metrics(conn, specs=arena.ALL_SPECS)
            self.assertEqual(len(leaderboard), len(astrat.SPECS) + 10)
            self.assertEqual(next(r for r in leaderboard if r["sid"] == "SL01")["family"], "T")
            conn.close()

    def test_early_trailing_stop_arms_and_ratchets_long_and_short(self) -> None:
        with TemporaryDirectory() as td:
            conn = arena.init_db(Path(td) / "arena100.db")
            conn.row_factory = arena.sqlite3.Row
            spec = next(s for s in arena.SL_TEST_SPECS if s.sid == "SL01")
            bar0 = {"t": 1_700_000_000_000, "T": 1_700_000_899_999,
                    "o": 100.0, "h": 100.2, "l": 99.8, "c": 100.0, "v": 1000.0}

            self.assertTrue(arena.try_open_position(conn, spec, "ETH", "LONG", bar0))
            pos = dict(conn.execute("SELECT * FROM open_positions WHERE sid = 'SL01'").fetchone())
            arm_bar = {"t": 1_700_000_900_000, "T": 1_700_001_799_999,
                       "o": 100.2, "h": 100.8, "l": 100.1, "c": 100.5, "v": 1000.0}
            closed, _ = arena.evaluate_exit_step(conn, spec, pos, arm_bar, atr_val=0.4)
            self.assertFalse(closed)
            self.assertEqual(pos["sl_armed"], 1)
            first_stop = pos["stop_price"]
            self.assertGreater(first_stop, pos["entry_price"])

            higher_bar = {"t": 1_700_001_800_000, "T": 1_700_002_699_999,
                          "o": 100.9, "h": 102.0, "l": 100.9, "c": 101.6, "v": 1000.0}
            closed, _ = arena.evaluate_exit_step(conn, spec, pos, higher_bar, atr_val=0.4)
            self.assertFalse(closed)
            self.assertGreater(pos["stop_price"], first_stop)

            short_spec = next(s for s in arena.SL_TEST_SPECS if s.sid == "SL01")
            self.assertTrue(arena.try_open_position(conn, short_spec, "BTC", "SHORT", bar0))
            short = dict(conn.execute("SELECT * FROM open_positions WHERE sid = 'SL01' AND coin = 'BTC'").fetchone())
            short_arm = {"t": 1_700_000_900_000, "T": 1_700_001_799_999,
                         "o": 99.7, "h": 99.9, "l": 99.2, "c": 99.5, "v": 1000.0}
            closed, _ = arena.evaluate_exit_step(conn, short_spec, short, short_arm, atr_val=0.4)
            self.assertFalse(closed)
            self.assertEqual(short["sl_armed"], 1)
            first_short_stop = short["stop_price"]
            self.assertLess(first_short_stop, short["entry_price"])

            lower_bar = {"t": 1_700_001_800_000, "T": 1_700_002_699_999,
                         "o": 99.2, "h": 99.4, "l": 97.9, "c": 98.1, "v": 1000.0}
            closed, _ = arena.evaluate_exit_step(conn, short_spec, short, lower_bar, atr_val=0.4)
            self.assertFalse(closed)
            self.assertLess(short["stop_price"], first_short_stop)
            conn.close()


if __name__ == "__main__":
    unittest.main()

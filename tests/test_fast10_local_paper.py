import unittest

from autotrader.fast10_local_paper import (
    COOLDOWN_SECONDS,
    MAX_CONCURRENT_POSITIONS,
    STOP_LOSS_PCT,
    TAKE_PROFIT_PCT,
    TIME_STOP_SECONDS,
    close_position,
    ema_series,
    entry_signal,
    exit_trigger,
    new_state,
    open_position,
    process_symbol,
)


def bar(index, *, opened=100.0, high=100.2, low=99.8, close=100.0, volume=100.0):
    start_ms = 1_800_000_000_000 + index * 300_000
    return {"t": start_ms, "T": start_ms + 299_999, "o": opened,
            "h": high, "l": low, "c": close, "v": volume}


def trending_bars(count=210, *, direction=1):
    bars = []
    px = 100.0
    step = 0.08 * direction
    for i in range(count):
        nxt = px + step
        bars.append(bar(
            i,
            opened=px,
            high=max(px, nxt) + 0.05,
            low=min(px, nxt) - 0.05,
            close=nxt,
            volume=100.0,
        ))
        px = nxt
    return bars


class Fast10SignalTests(unittest.TestCase):
    def test_long_pullback_in_uptrend_triggers_long(self):
        bars = trending_bars(210, direction=1)
        e20 = ema_series([b["c"] for b in bars[:-1]], 20)[-1]
        bars[-1] = bar(209, opened=e20 - 0.02, high=e20 + 0.25, low=e20 - 0.10, close=e20 + 0.15)
        self.assertEqual(entry_signal(bars, max_ext_pct=0.20), "LONG")
        self.assertIsNone(entry_signal(bars, allow_long=False, max_ext_pct=0.20))

    def test_short_pullback_in_downtrend_triggers_short(self):
        bars = trending_bars(210, direction=-1)
        e20 = ema_series([b["c"] for b in bars[:-1]], 20)[-1]
        bars[-1] = bar(209, opened=e20 + 0.02, high=e20 + 0.10, low=e20 - 0.25, close=e20 - 0.15)
        self.assertEqual(entry_signal(bars, max_ext_pct=0.20), "SHORT")
        self.assertIsNone(entry_signal(bars, allow_short=False, max_ext_pct=0.20))

    def test_btc_regime_gate_blocks_longs_during_btc_dump(self):
        from autotrader.fast10_local_paper import btc_regime_flags
        btc = [bar(i, close=100.0) for i in range(30)]
        btc[-1] = bar(29, close=99.0)  # -1% drop below EMA20
        allow_long, allow_short = btc_regime_flags(btc)
        self.assertFalse(allow_long)
        self.assertTrue(allow_short)

    def test_flat_market_or_high_atr_is_filtered_out(self):
        flat = [bar(i) for i in range(210)]
        self.assertIsNone(entry_signal(flat))

        bars = trending_bars(210, direction=1)
        for i in range(190, 210):
            bars[i]["h"] = bars[i]["c"] + 2.0
            bars[i]["l"] = bars[i]["c"] - 2.0
        self.assertIsNone(entry_signal(bars))

    def test_max_concurrent_positions_and_one_per_coin(self):
        state = new_state()
        self.assertTrue(open_position(state, "BTC", "LONG", bar(0)))
        self.assertFalse(open_position(state, "BTC", "SHORT", bar(1)))
        self.assertTrue(open_position(state, "ETH", "LONG", bar(1)))
        self.assertEqual(len(state["positions"]), MAX_CONCURRENT_POSITIONS)
        self.assertFalse(open_position(state, "SOL", "LONG", bar(2)))


class Fast10ExitAndAccountingTests(unittest.TestCase):
    def setUp(self):
        self.state = new_state()
        entry = bar(0, close=100.0)
        self.assertTrue(open_position(self.state, "BTC", "LONG", entry))
        self.position = self.state["positions"]["BTC"]

    def test_take_profit_and_stop_loss_levels(self):
        self.assertAlmostEqual(self.position["target_price"], 100.0 * (1 + TAKE_PROFIT_PCT))
        self.assertAlmostEqual(self.position["stop_price"], 100.0 * (1 - STOP_LOSS_PCT))
        self.assertEqual(exit_trigger(self.position,
                         bar(1, high=self.position["target_price"] + 0.1))[0],
                         "take_profit")
        self.assertEqual(exit_trigger(self.position,
                         bar(1, low=self.position["stop_price"] - 0.1))[0],
                         "stop_loss")

    def test_short_brackets_use_the_opposite_price_direction(self):
        state = new_state()
        self.assertTrue(open_position(state, "ETH", "SHORT", bar(0, close=100.0)))
        position = state["positions"]["ETH"]
        self.assertEqual(exit_trigger(position, bar(1, low=position["target_price"] - 0.1))[0],
                         "take_profit")
        self.assertEqual(exit_trigger(position, bar(1, high=position["stop_price"] + 0.1))[0],
                         "stop_loss")

    def test_stop_wins_if_stop_and_target_hit_in_the_same_bar(self):
        result = exit_trigger(self.position,
                              bar(1, high=self.position["target_price"] + 1,
                                  low=self.position["stop_price"] - 1))
        self.assertEqual(result[0], "stop_loss")

    def test_time_stop_triggers_at_4_hours(self):
        close_time_bar = bar(48)
        self.position["opened_at"] = (close_time_bar["T"] + 1) // 1000 - TIME_STOP_SECONDS
        self.assertEqual(exit_trigger(self.position, close_time_bar)[0], "time_stop_4h")

    def test_net_pnl_records_fees_and_slippage_then_applies_cooldown(self):
        exit_bar = bar(1, close=self.position["target_price"])
        trade = close_position(self.state, "BTC", exit_bar, "take_profit", self.position["target_price"])
        self.assertAlmostEqual(trade["gross_pnl_usd"], 22.0, places=5)
        self.assertGreater(trade["total_cost_usd"], 1.8)
        self.assertAlmostEqual(trade["net_pnl_usd"],
                               trade["gross_pnl_usd"] - trade["total_cost_usd"], places=5)
        self.assertAlmostEqual(self.state["balance_usd"], 1000.0 + trade["net_pnl_usd"], places=5)
        self.assertEqual(self.state["cooldown_until"]["BTC"],
                         (exit_bar["T"] + 1) // 1000 + COOLDOWN_SECONDS)

    def test_cooldown_and_stale_bar_block_reentry(self):
        bars = trending_bars(210, direction=1)
        e20 = ema_series([b["c"] for b in bars[:-1]], 20)[-1]
        bars[-1] = bar(209, opened=e20 - 0.02, high=e20 + 0.25, low=e20 - 0.10, close=e20 + 0.15)
        latest_close = (bars[-1]["T"] + 1) // 1000
        self.state["positions"].clear()
        self.state["cooldown_until"]["BTC"] = latest_close + COOLDOWN_SECONDS
        self.state["last_processed_bar_ms"]["BTC"] = bars[-2]["t"]
        status, _ = process_symbol(self.state, "BTC", bars, latest_close + 1)
        self.assertIn("cooldown", status)

        self.state["cooldown_until"].clear()
        self.state["last_processed_bar_ms"]["BTC"] = bars[-2]["t"]
        status, _ = process_symbol(self.state, "BTC", bars, latest_close + 91)
        self.assertIn("stale", status)


if __name__ == "__main__":
    unittest.main()

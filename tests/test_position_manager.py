import unittest

from autotrader.position_manager import evaluate_positions
from tests.fixtures import make_account, make_config, make_position, make_squeeze_long_market


class PositionManagerTests(unittest.TestCase):
    def setUp(self):
        self.config = make_config()
        self.account = make_account()
        self.market = make_squeeze_long_market()
        self.market.price = 104

    def evaluate(self):
        return evaluate_positions(self.account, {"SOL": self.market}, self.config)

    def test_equity_target_closes_positions_without_market_data_and_respects_batch_cap(self):
        self.config.risk.equity_target_usd = 100
        self.account.positions = [
            make_position(coin=coin) for coin in ("SOL", "ETH", "BTC", "XRP")
        ]
        for platform_limit, expected_count in ((0, 0), (2, 2), (3, 3), (5, 3)):
            with self.subTest(platform_limit=platform_limit):
                self.account.rules.maxActionsPerCall = platform_limit
                actions = evaluate_positions(self.account, {}, self.config)
                self.assertEqual(len(actions), expected_count)
                self.assertEqual(
                    [action.coin for action in actions],
                    [position.coin for position in self.account.positions[:expected_count]],
                )
                for action in actions:
                    self.assertEqual(action.action, "close")
                    self.assertEqual(action.fraction, 1.0)
                    self.assertEqual(action.urgency, "high")

    def test_long_stop_lands_at_buffered_entry_using_market_price(self):
        self.account.positions = [make_position(mark_px=102, return_on_margin_pct=30)]
        actions = self.evaluate()
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].action, "set_protection")
        self.assertAlmostEqual(self.market.price * (1 - actions[0].stopLossPct / 100), 100.15)
        self.assertIsNone(actions[0].takeProfitPct)

    def test_short_stop_lands_at_buffered_entry_using_market_price(self):
        self.market.price = 96
        self.account.positions = [make_position(side="short", mark_px=98, stop_loss_px=104)]
        actions = self.evaluate()
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].action, "set_protection")
        self.assertAlmostEqual(self.market.price * (1 + actions[0].stopLossPct / 100), 99.85)

    def test_updates_missing_stop_but_leaves_already_locked_stops_alone(self):
        self.account.positions = [make_position(stop_loss_px=None)]
        self.assertEqual(self.evaluate()[0].action, "set_protection")
        for side, market_price, stop in (
            ("long", 104, 100.15),
            ("long", 104, 101),
            ("short", 96, 99.85),
            ("short", 96, 99),
        ):
            with self.subTest(side=side, stop=stop):
                self.market.price = market_price
                self.account.positions = [make_position(side=side, stop_loss_px=stop)]
                self.assertEqual(self.evaluate(), [])

    def test_uses_stop_from_privyn_protection_when_scalar_is_missing(self):
        for side, market_price, stop, target in (("long", 104, 101, 110), ("short", 96, 99, 90)):
            with self.subTest(side=side):
                self.market.price = market_price
                position = make_position(side=side, stop_loss_px=None)
                position.protection = [{"kind": "take_profit", "price": target}, {"kind": "sl", "price": stop}]
                self.account.positions = [position]
                self.assertEqual(self.evaluate(), [])

    def test_ignores_take_profit_and_malformed_stop_values(self):
        position = make_position(stop_loss_px=None)
        position.protection = [
            {"kind": "take_profit", "price": 110}, {"kind": "sl", "price": "nan"}, {"kind": "sl", "price": -1},
        ]
        self.account.positions = [position]
        self.assertEqual(self.evaluate()[0].action, "set_protection")

    def test_preserves_tighter_stop_when_scalar_and_protection_disagree(self):
        position = make_position(stop_loss_px=99)
        position.protection = [{"kind": "sl", "price": "101"}]
        self.account.positions = [position]
        self.assertEqual(self.evaluate(), [])

    def test_stop_distance_is_clamped_to_platform_minimum_and_leverage_maximum(self):
        self.account.positions = [make_position()]
        self.market.price = 100.6
        self.assertEqual(self.evaluate()[0].stopLossPct, 0.5)
        self.market.price = 120
        self.assertEqual(self.evaluate()[0].stopLossPct, 6.0)

    def test_skips_update_when_clamping_would_loosen_existing_stop(self):
        self.account.positions = [make_position(stop_loss_px=100.14)]
        self.market.price = 100.62
        self.assertEqual(self.evaluate(), [])

    def test_skips_update_when_minimum_distance_cannot_lock_entry(self):
        self.account.positions = [make_position(stop_loss_px=None)]
        self.market.price = 100.3
        self.assertEqual(self.evaluate(), [])

    def test_skips_breakeven_when_target_is_on_wrong_side_of_market_price(self):
        self.account.positions = [make_position()]
        self.market.price = 100.1
        self.assertEqual(self.evaluate(), [])

    def test_skips_breakeven_with_insufficient_roe_or_missing_market(self):
        self.account.positions = [make_position(return_on_margin_pct=29.9)]
        self.assertEqual(self.evaluate(), [])
        self.account.positions = [make_position()]
        self.assertEqual(evaluate_positions(self.account, {}, self.config), [])

    def test_skips_breakeven_without_a_viable_stop_range(self):
        self.account.positions = [make_position()]
        self.market.maxStopLossPctAt["10x"] = 0.4
        self.assertEqual(self.evaluate(), [])
        self.market.maxStopLossPctAt.clear()
        self.assertEqual(self.evaluate(), [])

    def test_losing_position_closes_when_both_trends_reverse(self):
        for side, trend in (("long", "down"), ("short", "up")):
            with self.subTest(side=side):
                self.account.positions = [make_position(side=side, return_on_margin_pct=-10)]
                self.market.timeframes["15m"].trend = trend
                self.market.timeframes["1h"].trend = trend
                actions = self.evaluate()
                self.assertEqual(len(actions), 1)
                self.assertEqual(actions[0].action, "close")
                self.assertEqual(actions[0].fraction, 1.0)

    def test_one_adverse_trend_alone_does_not_close_a_losing_position(self):
        self.account.positions = [make_position(return_on_margin_pct=-10)]
        self.market.timeframes["15m"].trend = "down"
        self.assertEqual(self.evaluate(), [])

    def test_rsi_and_macd_reversal_takes_precedence_over_breakeven(self):
        for side, rsi, cross in (("long", 35, "down"), ("short", 65, "up")):
            with self.subTest(side=side):
                is_long = side == "long"
                self.market.price = 104 if is_long else 96
                self.account.positions = [
                    make_position(side=side, stop_loss_px=96 if is_long else 104)
                ]
                self.market.timeframes["15m"].rsi14 = rsi
                self.market.timeframes["15m"].macd.cross = cross
                actions = self.evaluate()
                self.assertEqual([action.action for action in actions], ["close"])

    def test_reversal_exit_has_priority_when_only_one_action_is_available(self):
        self.account.rules.maxActionsPerCall = 1
        self.account.positions = [
            make_position(),
            make_position(coin="ETH", return_on_margin_pct=-10),
        ]
        eth = make_squeeze_long_market("ETH")
        eth.timeframes["15m"].trend = "down"
        eth.timeframes["1h"].trend = "down"
        actions = evaluate_positions(self.account, {"SOL": self.market, "ETH": eth}, self.config)
        self.assertEqual([(action.action, action.coin) for action in actions], [("close", "ETH")])

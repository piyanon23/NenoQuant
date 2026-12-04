"""Offline tests for the rule-based screener."""
import unittest

from autotrader.screener import rank_candidates, score_market, select_batch_coins
from tests.fixtures import (
    make_account,
    make_chop_market,
    make_config,
    make_markets_list,
    make_position,
    make_regime,
    make_squeeze_long_market,
)


class SelectBatchCoinsTests(unittest.TestCase):
    def test_fills_buckets_in_order_and_keeps_batch_two_disjoint(self):
        config = make_config(
            screener={
                "batch1_momentum_count": 3,
                "batch1_funding_count": 1,
                "batch1_majors_count": 1,
                "max_batch2_coins": 2,
            }
        )
        markets = make_markets_list()
        batch1, batch2 = select_batch_coins(markets + [markets[0]], make_account(), config)
        self.assertEqual(batch1, ["MEME", "HYPE", "NEAR", "DOGE", "BTC"])
        self.assertEqual(batch2, ["SOL", "ETH"])

    def test_filters_kind_liquidity_account_exclusions_and_leverage(self):
        account = make_account(
            free_margin_usd=3.0,
            positions=[make_position(coin="SOL").model_dump()],
            unavailable_markets=["BTC"],
            cooldown_markets=["ETH"],
        )
        account.cooldownMarkets.append({"coin": "XRP"})
        config = make_config()
        batch1, batch2 = select_batch_coins(make_markets_list(), account, config)
        self.assertEqual(batch1, ["HYPE", "NEAR", "DOGE"])
        self.assertEqual(batch2, [])

        config.risk.max_leverage_cap = 4
        self.assertEqual(select_batch_coins(make_markets_list(), account, config), ([], []))

    def test_includes_markets_exactly_at_liquidity_and_order_minimums(self):
        config = make_config(risk={"max_leverage_cap": 2})
        account = make_account(free_margin_usd=10.0)
        account.rules.minOrderUsd = 18
        market = make_markets_list()[0]
        market.volume24hUsdM = config.screener.min_volume_24h_usdm
        self.assertEqual(select_batch_coins([market], account, config), (["BTC"], []))


class ScoreMarketTests(unittest.TestCase):
    def setUp(self):
        self.account = make_account()
        self.config = make_config()
        self.regime = make_regime()
        self.market = make_squeeze_long_market()

    def score(self, market=None, regime=None, bucket="momentum"):
        return score_market(
            self.market if market is None else market,
            self.account,
            self.regime if regime is None else regime,
            self.config,
            bucket,
        )

    def make_short_market(self):
        market = make_squeeze_long_market("SHORT")
        market.vwap24hDistPct = -1.2
        for frame in market.timeframes.values():
            frame.trend = "down"
            frame.rsi14 = 100 - frame.rsi14
            frame.changePct = -frame.changePct
            frame.macd.histPct = -frame.macd.histPct
            frame.macd.histRising = False
            if frame.macd.cross == "up":
                frame.macd.cross = "down"
        return market

    def test_scores_squeeze_and_applies_regime_in_both_directions(self):
        for market, side, favorable, unfavorable in (
            (self.market, "long", "RISK_ON", "RISK_OFF"),
            (self.make_short_market(), "short", "RISK_OFF", "RISK_ON"),
        ):
            with self.subTest(side=side):
                neutral = self.score(market, bucket="batch2")
                boosted = self.score(market, make_regime(favorable))
                penalized = self.score(market, make_regime(unfavorable))
                self.assertEqual(neutral.side, side)
                self.assertEqual(neutral.playbook, "squeeze_breakout")
                self.assertEqual(neutral.bucket, "batch2")
                self.assertGreater(boosted.score, neutral.score)
                self.assertLess(penalized.score, neutral.score)

    def test_scores_trend_pullback_with_power_zone_rsi(self):
        for side, market, edge, outside in (
            ("long", self.market, 52, 51.9),
            ("short", self.make_short_market(), 28, 27.9),
        ):
            with self.subTest(side=side):
                market.timeframes["15m"].bollinger.squeeze = False
                market.timeframes["1h"].bollinger.squeeze = False
                market.timeframes["15m"].rsi14 = edge
                candidate = self.score(market)
                self.assertEqual(candidate.side, side)
                self.assertEqual(candidate.playbook, "trend_pullback")
                market.timeframes["15m"].rsi14 = outside
                self.assertIsNone(self.score(market))

    def test_scores_funding_squeeze_only_with_reversal_at_a_level(self):
        self.market.support = [99.5]
        self.market.fundingHourlyPct = -0.0085
        short_market = self.make_short_market()
        short_market.resistance = [100.5]
        short_market.fundingHourlyPct = 0.0085
        for market, side, opposing_trend in (
            (self.market, "long", "down"),
            (short_market, "short", "up"),
        ):
            with self.subTest(side=side):
                short_term = market.timeframes["15m"]
                short_term.bollinger.squeeze = False
                market.timeframes["1h"].bollinger.squeeze = False
                market.timeframes["1h"].trend = opposing_trend
                candidate = self.score(market, bucket="funding")
                self.assertEqual(candidate.side, side)
                self.assertEqual(candidate.playbook, "funding_squeeze")
                self.assertEqual(candidate.bucket, "funding")

                short_term.macd.cross = None
                short_term.macd.histRising = side == "short"
                self.assertIsNone(self.score(market))

    def test_filters_chop_even_when_other_signals_qualify(self):
        self.assertIsNone(self.score(make_chop_market()))
        self.market.timeframes["15m"].volumeRatio = 0.49
        self.assertIsNone(self.score())
        self.market.timeframes["15m"].volumeRatio = 2
        for frame in self.market.timeframes.values():
            frame.trend = "mixed"
        self.assertIsNone(self.score())

    def test_filters_unconfirmed_extreme_rsi_near_resistance(self):
        self.market.timeframes["1h"].rsi14 = 82
        self.market.resistance = [100.5]
        self.market.timeframes["15m"].volumeRatio = 1.49
        self.market.timeframes["1h"].volumeRatio = 1.49
        self.assertIsNone(self.score())
        self.market.timeframes["15m"].volumeRatio = 1.5
        self.assertEqual(self.score().playbook, "squeeze_breakout")

    def test_requires_macd_and_vwap_confirmation_for_breakout(self):
        self.market.timeframes["15m"].rsi14 = 50  # Disable the pullback setup.
        self.market.vwap24hDistPct = -1.2
        self.assertIsNone(self.score())
        self.market.vwap24hDistPct = 1.2
        for timeframe in ("15m", "1h"):
            self.market.timeframes[timeframe].macd.cross = "down"
        self.assertIsNone(self.score())

    def test_lowers_leverage_to_fit_atr_stop_and_enforces_reward_to_risk(self):
        self.config.risk.max_leverage_cap = 18
        self.config.risk.min_rr_ratio = 2.5
        self.market.timeframes["15m"].atrPct = 3
        candidate = self.score()
        self.assertEqual(candidate.suggested_leverage, 15)
        self.assertAlmostEqual(candidate.suggested_sl_pct, 3.9)
        self.assertLessEqual(candidate.suggested_sl_pct, self.market.max_sl_for_leverage(15))
        self.assertGreaterEqual(candidate.suggested_tp_pct, 2.5 * candidate.suggested_sl_pct)
        self.account.rules.takeProfitPct.max = 9.0
        self.assertIsNone(self.score())

    def test_rejects_when_no_leverage_can_fit_the_stop_and_order_size(self):
        self.market.timeframes["15m"].atrPct = 3
        self.account.freeMarginUsd = 0.7  # Only the 18x–20x range can clear the order minimum.
        self.assertIsNone(self.score())

    def test_uses_hourly_atr_for_a_breakout_without_fifteen_minute_data(self):
        del self.market.timeframes["15m"]
        candidate = self.score()
        self.assertEqual(candidate.playbook, "squeeze_breakout")
        self.assertAlmostEqual(candidate.suggested_sl_pct, 1.6 * 1.3)

    def test_respects_minimum_score_after_regime_adjustment(self):
        neutral = self.score()
        self.config.screener.min_screener_score = neutral.score
        self.assertEqual(self.score().score, neutral.score)
        self.assertIsNone(self.score(regime=make_regime("RISK_OFF")))

    def test_rank_candidates_preserves_ties_and_input_order(self):
        first = self.score()
        second = self.score(make_squeeze_long_market("ETH"))
        high = self.score(make_squeeze_long_market("BTC"), make_regime("RISK_ON"))
        candidates = [first, second, high]
        self.assertEqual(rank_candidates(candidates, 2), [high, first])
        self.assertEqual(candidates, [first, second, high])
        self.assertEqual(rank_candidates(candidates, 0), [])
        self.assertEqual(rank_candidates(candidates, -1), [])


if __name__ == "__main__":
    unittest.main()

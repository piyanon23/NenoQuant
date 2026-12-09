import io
import json
import unittest
from unittest.mock import Mock, patch

from autotrader.mm_paper import MarketMakerConfig, Quote
from autotrader.mm_testnet import TESTNET_URL, TestnetMarketMaker, round_quote

ACCOUNT = "0x" + "1" * 40
STAMP = 1_800_000_000_000


def acknowledged(statuses=None):
    return {"status": "ok", "response": {"data": {"statuses": statuses or []}}}


class TestTestnetMarketMaker(unittest.TestCase):
    def setUp(self):
        clock = patch("autotrader.mm_testnet.now_ms", return_value=STAMP)
        self.addCleanup(clock.stop)
        clock.start()
        self.exchange = Mock(base_url=TESTNET_URL)
        self.info = self.exchange.info
        self.info.base_url = TESTNET_URL
        self.info.meta.return_value = {"universe": [{"name": "BTC", "maxLeverage": 40, "szDecimals": 5}]}
        self.info.user_state.return_value = {
            "marginSummary": {"accountValue": "100"}, "withdrawable": "100", "assetPositions": [],
        }
        self.info.open_orders.return_value = []
        self.info.l2_snapshot.return_value = {
            "levels": [[{"px": "50000", "sz": "1"}], [{"px": "50002", "sz": "1"}]], "time": STAMP,
        }
        self.info.user_fills_by_time.return_value = []
        self.info.user_funding_history.return_value = []
        self.exchange.update_leverage.return_value = acknowledged()
        self.exchange.schedule_cancel.return_value = acknowledged()
        self.exchange.bulk_cancel_by_cloid.return_value = acknowledged(["success", "success"])
        self.exchange.bulk_orders.return_value = acknowledged([{"resting": {"oid": 1}}, {"resting": {"oid": 2}}])
        self.report = io.StringIO()
        self.cloid_factory = Mock(side_effect=lambda value: Mock(**{"to_raw.return_value": value}))
        self.bot = TestnetMarketMaker(self.exchange, self.cloid_factory, ACCOUNT, MarketMakerConfig(), 3, 5, self.report)

    def test_refuses_either_client_on_mainnet(self):
        self.info.base_url = "https://api.hyperliquid.xyz"
        with self.assertRaisesRegex(ValueError, "Testnet"):
            TestnetMarketMaker(self.exchange, self.cloid_factory, ACCOUNT, MarketMakerConfig(), 3, 5, self.report)
        self.exchange.update_leverage.assert_not_called()

    def test_quotes_are_post_only_and_cancel_ahead_of_disarming(self):
        self.bot.prepare()
        self.assertEqual(0, self.bot.tick())
        self.exchange.update_leverage.assert_called_once_with(3, "BTC", is_cross=False)
        requests = self.exchange.bulk_orders.call_args.args[0]
        self.assertEqual([True, False], [order["is_buy"] for order in requests])
        self.assertTrue(all(order["order_type"] == {"limit": {"tif": "Alo"}} for order in requests))
        self.assertTrue(all(order["sz"] * order["limit_px"] <= 25 for order in requests))
        self.exchange.schedule_cancel.assert_called_once_with(STAMP + 45_000)
        self.bot.close()
        self.assertEqual([order["cloid"] for order in requests],
                         [order["cloid"] for order in self.exchange.bulk_cancel_by_cloid.call_args.args[0]])
        method_names = [call[0] for call in self.exchange.method_calls]
        self.assertLess(method_names.index("bulk_cancel_by_cloid"), len(method_names) - 1 - method_names[::-1].index("schedule_cancel"))

    def test_timeout_preserves_identifiers_for_cancellation(self):
        self.bot.prepare()
        self.exchange.bulk_orders.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.bot.tick()
        self.assertEqual(2, len(self.bot.active))
        self.bot.close()
        self.exchange.bulk_cancel_by_cloid.assert_called_once()

    def test_does_not_replace_when_open_orders_remain(self):
        self.bot.prepare()
        self.bot.tick()
        self.info.open_orders.return_value = [{"coin": "BTC", "oid": 1}]
        with self.assertRaisesRegex(RuntimeError, "Open orders remain"):
            self.bot.tick()
        self.exchange.bulk_orders.assert_called_once()
        # Preserve the exchange watchdog if cancellation cannot be confirmed.
        self.exchange.schedule_cancel.assert_called_once_with(STAMP + 45_000)

    def test_checks_loss_budget_before_submitting_orders(self):
        self.bot.prepare()
        self.info.user_state.return_value["marginSummary"]["accountValue"] = "95"
        with self.assertRaisesRegex(RuntimeError, "loss limit"):
            self.bot.tick()
        self.exchange.bulk_orders.assert_not_called()

    def test_records_exchange_fill_and_funding_once_across_polls(self):
        self.info.user_fills_by_time.return_value = [
            {"time": STAMP, "tid": 7, "oid": 1, "coin": "BTC", "side": "B", "px": "50000",
             "sz": "0.0005", "fee": "0.00375", "feeToken": "USDC", "closedPnl": "0", "crossed": False},
        ]
        self.info.user_funding_history.return_value = [
            {"time": STAMP, "hash": "event-hash", "delta": {"coin": "BTC", "usdc": "-0.01"}},
        ]
        self.bot.collect(funding=True)
        self.bot.collect(funding=True)
        events = [json.loads(line) for line in self.report.getvalue().splitlines()]
        self.assertEqual(["fill", "funding"], [event["event"] for event in events])
        self.assertEqual("0.00375", events[0]["fee"])
        self.assertEqual("-0.01", events[1]["usdc"])
        self.assertEqual(1, self.bot.fill_count)
        self.assertAlmostEqual(0.00375, self.bot.fees_usdc)
        self.assertAlmostEqual(-0.01, self.bot.funding_usdc)

    def test_rounds_prices_away_from_mid_and_size_down(self):
        quote = Quote(50123.32, 0.0004999, 20)
        self.assertEqual((50123, 0.00049), round_quote(quote, True, 5, 25))
        self.assertEqual((50124, 0.00049), round_quote(quote, False, 5, 25))
        fractional = Quote(0.04233769, 10.0, 20)
        self.assertEqual((0.042337, 10.0), round_quote(fractional, True, 0, 25))


if __name__ == "__main__":
    unittest.main()

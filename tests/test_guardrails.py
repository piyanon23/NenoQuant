import unittest

from autotrader.guardrails import validate_decision
from autotrader.schemas import TradeDecision
from tests.fixtures import make_account, make_config, make_position, make_squeeze_long_market


class GuardrailTests(unittest.TestCase):
    def setUp(self):
        self.config = make_config()
        self.account = make_account()
        self.market = make_squeeze_long_market()
        self.decision = TradeDecision(
            action="open",
            coin="SOL",
            side="long",
            leverage=10,
            sizeUsd=100,
            stopLossPct=2,
            takeProfitPct=4,
            confidence=0.70,
        )

    def assert_rejected_for(self, result, message):
        self.assertFalse(result.approved)
        self.assertTrue(any(message in violation for violation in result.violations), result)

    def test_approves_valid_entry_at_minimum_boundaries(self):
        decision = self.decision.model_copy(update={"sizeUsd": self.account.rules.minOrderUsd})
        result = validate_decision(decision, self.account, self.market, self.config, 60)
        self.assertTrue(result.approved)
        self.assertEqual(result.violations, [])
        self.assertEqual(result.decision, decision)

    def test_hold_is_approved_even_when_entry_rules_fail(self):
        self.account.rules.maxActionsPerCall = 0
        self.account.agent.pnl24hUsd = -30
        hold = TradeDecision(action="hold", coin="SOL")
        result = validate_decision(hold, self.account, None, self.config, 0)
        self.assertTrue(result.approved)
        self.assertEqual(result.violations, [])
        self.assertEqual(result.warnings, [])

    def test_truncates_reason_without_mutating_input(self):
        decision = self.decision.model_copy(update={"reason": "x" * 350})
        result = validate_decision(decision, self.account, self.market, self.config)
        self.assertTrue(result.approved)
        self.assertEqual(result.decision.reason, "x" * 300)
        self.assertEqual(len(decision.reason), 350)

    def test_entry_rejects_low_confidence_and_undersized_order(self):
        decision = self.decision.model_copy(update={"confidence": 0.69, "sizeUsd": 10.99})
        result = validate_decision(decision, self.account, self.market, self.config)
        self.assert_rejected_for(result, "Confidence")
        self.assert_rejected_for(result, "minimum order")

    def test_daily_loss_stop_includes_threshold(self):
        self.account.agent.pnl24hUsd = -16.99
        result = validate_decision(self.decision, self.account, self.market, self.config)
        self.assertTrue(result.approved)
        self.account.agent.pnl24hUsd = -17
        result = validate_decision(self.decision, self.account, self.market, self.config)
        self.assert_rejected_for(result, "Daily loss")

    def test_configured_and_platform_position_caps(self):
        self.account.positions = [make_position(coin="ETH")]
        for configured_cap, platform_cap in ((1, 5), (3, 1)):
            with self.subTest(configured_cap=configured_cap, platform_cap=platform_cap):
                self.config.risk.max_open_positions = configured_cap
                self.account.rules.maxPositions = platform_cap
                result = validate_decision(self.decision, self.account, self.market, self.config)
                self.assert_rejected_for(result, "Maximum open positions")

    def test_entry_halts_at_equity_target(self):
        self.config.risk.equity_target_usd = self.account.equityUsd
        result = validate_decision(self.decision, self.account, self.market, self.config)
        self.assert_rejected_for(result, "Equity target")

    def test_entry_rejects_unavailable_coin_and_both_cooldowns(self):
        self.account.unavailableMarkets = ["SOL"]
        self.account.cooldownMarkets = [{"coin": "SOL"}]
        result = validate_decision(self.decision, self.account, self.market, self.config, 59.9)
        for message in ("unavailable", "platform cooldown", "per-coin cooldown"):
            self.assert_rejected_for(result, message)

    def test_configured_market_and_agent_leverage_caps(self):
        decision = self.decision.model_copy(update={"leverage": 15})
        for cfg_cap, market_cap, agent_cap in ((10, 20, 50), (20, 10, 50), (20, 20, 10)):
            with self.subTest(cfg_cap=cfg_cap, market_cap=market_cap, agent_cap=agent_cap):
                self.config.risk.max_leverage_cap = cfg_cap
                self.market.maxLeverage = market_cap
                self.account.agent.maxLeverage = agent_cap
                result = validate_decision(decision, self.account, self.market, self.config)
                self.assert_rejected_for(result, "Leverage")

    def test_margin_caps_use_notional_divided_by_leverage(self):
        for allocated, trade_margin, used in ((0.09, 50, 0), (0.30, 9, 0), (0.30, 50, 91)):
            with self.subTest(allocated=allocated, trade_margin=trade_margin, used=used):
                self.config.risk.margin_allocation_pct = allocated
                self.account.agent.maxTradeMarginUsd = trade_margin
                self.account.agent.marginInUseUsd = used
                result = validate_decision(self.decision, self.account, self.market, self.config)
                self.assert_rejected_for(result, "allowed margin")

    def test_rejects_stop_above_market_tier_and_insufficient_reward_to_risk(self):
        decision = self.decision.model_copy(update={"stopLossPct": 6.1, "takeProfitPct": 12})
        result = validate_decision(decision, self.account, self.market, self.config)
        self.assert_rejected_for(result, "market limit")
        self.assert_rejected_for(result, "Reward-to-risk")

    def test_entry_respects_platform_protection_bounds(self):
        self.account.rules.stopLossPct.min = 2.5
        self.account.rules.takeProfitPct.max = 3.5
        result = validate_decision(self.decision, self.account, self.market, self.config)
        self.assert_rejected_for(result, "stopLossPct must be between")
        self.assert_rejected_for(result, "takeProfitPct must be between")

    def test_atr_checks_capacity_at_requested_leverage(self):
        self.market.timeframes["15m"].atrPct = 3
        result = validate_decision(self.decision, self.account, self.market, self.config)
        self.assertTrue(result.approved)
        decision = self.decision.model_copy(update={"leverage": 20})
        result = validate_decision(decision, self.account, self.market, self.config)
        self.assert_rejected_for(result, "15m ATR")

    def test_open_requires_matching_market_and_order_fields(self):
        decision = TradeDecision(action="open", coin="SOL", confidence=0.9)
        other_market = make_squeeze_long_market("ETH")
        result = validate_decision(decision, self.account, other_market, self.config)
        for message in ("side", "Matching market", "sizeUsd", "Leverage", "Both stopLossPct"):
            self.assert_rejected_for(result, message)

    def test_entry_rejects_missing_stop_tier_and_missing_atr_timeframe(self):
        self.market.maxStopLossPctAt.clear()
        del self.market.timeframes["15m"]
        result = validate_decision(self.decision, self.account, self.market, self.config)
        self.assert_rejected_for(result, "Market stop-loss limit")
        self.assert_rejected_for(result, "Valid 15m ATR")

    def test_close_remains_available_when_new_entries_are_halted(self):
        self.account.positions = [make_position()]
        self.account.agent.pnl24hUsd = -25
        self.account.cooldownMarkets = ["SOL"]
        self.config.risk.equity_target_usd = 90
        decision = TradeDecision(action="close", coin="SOL", fraction=1.0, confidence=0.9)
        self.assertTrue(validate_decision(decision, self.account, None, self.config, 0).approved)

    def test_close_requires_a_position_and_legal_fraction(self):
        decision = TradeDecision(action="close", coin="SOL", confidence=0.9)
        result = validate_decision(decision, self.account, None, self.config)
        self.assert_rejected_for(result, "No open position")
        self.assert_rejected_for(result, "Close fraction")

    def test_stop_update_uses_existing_position_leverage(self):
        self.account.positions = [make_position(leverage=20)]
        decision = TradeDecision(action="set_protection", coin="SOL", stopLossPct=3, confidence=0.9)
        result = validate_decision(decision, self.account, self.market, self.config)
        self.assert_rejected_for(result, "market limit")
        decision.stopLossPct = 2.7
        result = validate_decision(decision, self.account, self.market, self.config)
        self.assertTrue(result.approved)

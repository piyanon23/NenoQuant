"""Unit tests for rule_only, single_veto, and supertrend_ema decision engine."""
from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from autotrader.decision_engine import _compute_order_size_usd, decide_for_candidate
from autotrader.schemas import CandidateSetup
from tests.fixtures import make_account, make_config, make_regime, make_squeeze_long_market


def _make_candidate(score: float = 84.0) -> CandidateSetup:
    return CandidateSetup(
        coin="SOL",
        side="long",
        playbook="squeeze_breakout",
        score=score,
        bucket="momentum",
        reasons=["15m BB squeeze breakout", "5m vol 2.2x"],
        market=make_squeeze_long_market("SOL"),
        suggested_leverage=10,
        suggested_sl_pct=2.0,
        suggested_tp_pct=6.0,
    )


class TestDecisionEngine(unittest.TestCase):
    def test_order_size_uses_the_full_privyn_margin_limit(self) -> None:
        account = make_account(equity_usd=1000.0, free_margin_usd=1000.0)
        account.agent.budgetUsd = 1000.0
        account.agent.maxTradeMarginUsd = 500.0
        cfg = make_config()
        cfg.risk.margin_allocation_pct = 0.88

        self.assertEqual(_compute_order_size_usd(account, 50, cfg), 25000.0)

    def test_rule_only_opens_when_score_clears_threshold(self) -> None:
        cfg = make_config(decision_mode="rule_only", rule_min_score=75.0)
        decision = decide_for_candidate(
            _make_candidate(84.0),
            make_account(equity_usd=100.0, free_margin_usd=100.0),
            make_regime("RISK_ON", 82.0),
            cfg,
        )
        self.assertEqual(decision.action, "open")
        self.assertEqual(decision.side, "long")
        self.assertEqual(decision.leverage, 10)
        self.assertGreater(decision.sizeUsd or 0, 11.0)

    def test_rule_only_holds_when_score_below_threshold(self) -> None:
        cfg = make_config(decision_mode="rule_only", rule_min_score=90.0)
        decision = decide_for_candidate(
            _make_candidate(84.0),
            make_account(equity_usd=100.0, free_margin_usd=100.0),
            make_regime("NEUTRAL", 55.0),
            cfg,
        )
        self.assertEqual(decision.action, "hold")

    def test_single_veto_approves_and_vetoes(self) -> None:
        cfg = make_config(decision_mode="single_veto", rule_min_score=70.0)
        acc = make_account(equity_usd=100.0, free_margin_usd=100.0)
        reg = make_regime("NEUTRAL", 55.0)

        llm_ok = MagicMock()
        llm_ok.invoke.return_value = MagicMock(content='{"approve": true, "reason": "Clean breakout"}')
        approved = decide_for_candidate(_make_candidate(84.0), acc, reg, cfg, quick_llm=llm_ok)
        self.assertEqual(approved.action, "open")
        self.assertIn("APPROVED", approved.risk_notes)

        llm_no = MagicMock()
        llm_no.invoke.return_value = MagicMock(content='{"approve": false, "reason": "SL above support"}')
        vetoed = decide_for_candidate(_make_candidate(84.0), acc, reg, cfg, quick_llm=llm_no)
        self.assertEqual(vetoed.action, "hold")
        self.assertIn("SL above support", vetoed.reason)


if __name__ == "__main__":
    unittest.main()

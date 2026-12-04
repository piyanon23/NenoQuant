"""Trading graph tests with fixture snapshots and injected chat models."""

import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from autotrader.agents.graph import build_trading_graph, run_trading_agents
from autotrader.schemas import CandidateSetup, TradeDecision
from tests.fixtures import make_account, make_config, make_position, make_regime, make_squeeze_long_market


class TradingGraphTests(unittest.TestCase):
    def setUp(self):
        self.candidate = CandidateSetup(
            coin="SOL",
            side="long",
            playbook="squeeze_breakout",
            score=86,
            reasons=["15m Bollinger squeeze"],
            market=make_squeeze_long_market(),
            suggested_leverage=10,
            suggested_sl_pct=2,
            suggested_tp_pct=5,
        )
        self.account = make_account(pnl_24h_usd=-3)
        self.regime = make_regime("RISK_ON", 72)
        self.config = make_config(llm={"max_debate_rounds": 2})
        self.order = {
            "action": "open",
            "coin": "SOL",
            "side": "long",
            "leverage": 10,
            "sizeUsd": 45,
            "stopLossPct": 2,
            "takeProfitPct": 5,
            "confidence": 0.82,
            "reason": "Breakout has volume confirmation.",
        }

    def _models(self, proposal, review, rounds=2):
        quick = Mock()

        def analyst_report(prompt):
            if prompt.startswith("Technical"):
                return SimpleNamespace(content="Price broke above VWAP.")
            return SimpleNamespace(content=[{"type": "text", "text": "Funding is modest."}])

        quick.invoke.side_effect = analyst_report
        debate = [case for turn in range(1, rounds + 1) for case in (f"Bull case {turn}", f"Bear case {turn}")]
        deep = Mock()
        deep.invoke.side_effect = [*debate, proposal, review]
        return quick, deep

    def _run(self, quick=None, deep=None):
        return run_trading_agents(self.candidate, self.account, self.regime, self.config, quick, deep)

    def _assert_workflow(self, decision, quick, deep):
        self.assertIsInstance(decision, TradeDecision)
        self.assertEqual(decision.action, "open")
        self.assertEqual(decision.sizeUsd, 40)
        self.assertEqual(decision.playbook, "squeeze_breakout")
        self.assertEqual(decision.bull_summary, "Bull case 2")
        self.assertEqual(decision.bear_summary, "Bear case 2")
        self.assertEqual(decision.risk_notes, "Reduced notional after review.")
        self.assertEqual(len(decision.reason), 300)

        quick_prompts = {call.args[0].split()[0]: call.args[0] for call in quick.invoke.call_args_list}
        self.assertEqual(quick.invoke.call_count, 2)
        for item in ("5m", "15m", "1h", "4h", "vwap24hDistPct", "maxStopLossPctAt"):
            self.assertIn(item, quick_prompts["Technical"])
        self.assertIn("RISK_ON, score 72.0/100", quick_prompts["Derivatives"])
        self.assertIn("open interest $310.0M", quick_prompts["Derivatives"])

        prompts = [call.args[0] for call in deep.invoke.call_args_list]
        self.assertEqual([prompt.split()[0] for prompt in prompts], ["Bull", "Bear", "Bull", "Bear", "Trader", "Risk"])
        self.assertIn("Price broke above VWAP.", prompts[0])
        self.assertIn("Funding is modest.", prompts[0])
        self.assertIn("Bull case 1", prompts[1])
        self.assertIn("Bear case 1", prompts[2])
        self.assertIn("Bull case 2", prompts[4])
        self.assertIn("Bear case 2", prompts[4])
        self.assertIn("24h PnL USD -3.0", prompts[5])
        self.assertIn("Open positions: []", prompts[5])

    def _workflow_models(self):
        review = {
            **self.order,
            "sizeUsd": 40,
            "reason": "r" * 350,
            "risk_notes": "Reduced notional after review.",
            "bull_summary": "Model-supplied summary should be replaced.",
        }
        review_message = SimpleNamespace(content="```json\n" + json.dumps(review) + "\n```")
        return self._models(self.order, review_message)

    def test_fallback_executes_full_workflow(self):
        quick, deep = self._workflow_models()
        with patch.dict(sys.modules, {"langgraph": None, "langgraph.graph": None}):
            decision = self._run(quick, deep)
        self._assert_workflow(decision, quick, deep)

    def test_real_langgraph_executes_full_workflow_when_installed(self):
        try:
            from langgraph.graph import StateGraph
        except ModuleNotFoundError as exc:
            if exc.name not in {"langgraph", "langgraph.graph"}:
                raise
            self.skipTest("Optional LangGraph dependency is unavailable.")

        quick, deep = self._workflow_models()
        graph = build_trading_graph(quick, deep, self.config)
        self.assertIsInstance(graph.builder, StateGraph)
        result = graph.invoke({"candidate": self.candidate, "account": self.account, "regime": self.regime})
        self.assertEqual(result["debate_rounds"], 2)
        self._assert_workflow(result["decision"], quick, deep)

    def test_zero_rounds_skips_researchers(self):
        self.config = make_config(llm={"max_debate_rounds": 0})
        quick, deep = self._models(self.order, self.order, rounds=0)
        decision = self._run(quick, deep)
        self.assertEqual(decision.action, "open")
        self.assertEqual((decision.bull_summary, decision.bear_summary), ("", ""))
        self.assertEqual(deep.invoke.call_count, 2)

    def test_missing_models_return_hold(self):
        decision = self._run(quick=Mock())
        self.assertEqual(decision.action, "hold")
        self.assertEqual(decision.coin, self.candidate.coin)
        self.assertIn("quick and deep models", decision.risk_notes)

    def test_malformed_trader_reply_returns_hold_before_review(self):
        quick, deep = self._models("not JSON", self.order)
        decision = self._run(quick, deep)
        self.assertEqual(decision.action, "hold")
        self.assertEqual(decision.bear_summary, "Bear case 2")
        self.assertIn("Trader Agent", decision.risk_notes)
        self.assertEqual(deep.invoke.call_count, 5)

    def test_risk_review_can_veto_proposal(self):
        quick, deep = self._models(
            self.order,
            {"action": "hold", "coin": "SOL", "reason": "Wait for retest", "risk_notes": "Fakeout risk"},
        )
        decision = self._run(quick, deep)
        self.assertEqual(decision.action, "hold")
        self.assertEqual(decision.risk_notes, "Fakeout risk")
        self.assertIsNone(decision.sizeUsd)

    def test_invalid_risk_review_returns_hold(self):
        for review in ({**self.order, "coin": "ETH"}, {**self.order, "stopLossPct": 0.1}):
            with self.subTest(review=review):
                quick, deep = self._models(self.order, review)
                decision = self._run(quick, deep)
                self.assertEqual(decision.action, "hold")
                self.assertEqual(decision.coin, "SOL")
                self.assertIn("Risk Manager", decision.risk_notes)

    def test_review_checks_available_margin_and_open_positions(self):
        for account, notes in (
            (make_account(free_margin_usd=10), "order size"),
            (make_account(positions=[make_position().model_dump()]), "already has a position"),
        ):
            with self.subTest(notes=notes):
                self.account = account
                quick, deep = self._models(self.order, self.order)
                decision = self._run(quick, deep)
                self.assertEqual(decision.action, "hold")
                self.assertIn(notes, decision.risk_notes)

    def test_review_accepts_close_for_existing_position(self):
        self.account = make_account(positions=[make_position().model_dump()])
        close = TradeDecision(action="close", coin="SOL", fraction=0.5, confidence=0.85)
        quick, deep = self._models(close, close)
        decision = self._run(quick, deep)
        self.assertEqual(decision.action, "close")
        self.assertEqual(decision.fraction, 0.5)

    def test_model_error_returns_hold(self):
        quick, deep = self._models(self.order, self.order)
        quick.invoke.side_effect = TimeoutError("provider timeout")
        decision = self._run(quick, deep)
        self.assertEqual(decision.action, "hold")
        self.assertIn("Model invocation failed", decision.risk_notes)
        deep.invoke.assert_not_called()

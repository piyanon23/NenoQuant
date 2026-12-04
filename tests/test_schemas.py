"""Smoke tests verifying shared Pydantic schemas and config loading."""
from __future__ import annotations

import unittest

from autotrader.schemas import load_config
from tests.fixtures import (
    make_account,
    make_chop_market,
    make_markets_list,
    make_position,
    make_regime,
    make_squeeze_long_market,
)


class TestSchemasAndFixtures(unittest.TestCase):
    def test_load_default_config(self) -> None:
        cfg = load_config("autotrader/config.yaml")
        self.assertIsInstance(cfg.dry_run, bool)
        self.assertEqual(cfg.screener.asset_kind, "crypto")
        self.assertIn(cfg.risk.profile, ("conservative", "balanced", "aggressive"))

    def test_account_helpers(self) -> None:
        pos = make_position(coin="SOL").model_dump()
        acc = make_account(positions=[pos], cooldown_markets=["ETH"])
        self.assertEqual(acc.open_position_coins(), {"SOL"})
        self.assertEqual(acc.cooldown_coins(), {"ETH"})

    def test_market_max_sl_lookup(self) -> None:
        mkt = make_squeeze_long_market("SOL")
        self.assertEqual(mkt.max_sl_for_leverage(20), 2.7)
        self.assertEqual(mkt.max_sl_for_leverage(10), 6.0)
        self.assertEqual(mkt.max_sl_for_leverage(12), 4.0)  # conservative next tier (15x)

    def test_fixtures_validate(self) -> None:
        self.assertGreaterEqual(len(make_markets_list()), 5)
        self.assertEqual(make_chop_market().coin, "CHOP")
        self.assertEqual(make_regime("RISK_ON", 85.0).zone, "RISK_ON")


if __name__ == "__main__":
    unittest.main()

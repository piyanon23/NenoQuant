"""Unit tests for HyperliquidDirectClient (offline mocked HTTP)."""
from __future__ import annotations

import json
import unittest
from unittest.mock import MagicMock, patch

from autotrader.hyperliquid_client import HyperliquidDirectClient


def _make_candles(n: int = 60, start_price: float = 100.0, step: float = 0.25) -> list[dict]:
    candles = []
    px = start_price
    for i in range(n):
        o = px
        c = px + step
        h = max(o, c) + 0.3
        l = min(o, c) - 0.2
        candles.append({"o": str(o), "h": str(h), "l": str(l), "c": str(c), "v": str(1000 + i * 10)})
        px = c
    return candles


class TestHyperliquidDirectClient(unittest.TestCase):
    def test_list_markets_and_get_market_compute_indicators(self) -> None:
        meta_resp = [
            {
                "universe": [
                    {"name": "BTC", "maxLeverage": 40},
                    {"name": "SOL", "maxLeverage": 20},
                    {"name": "DEAD", "maxLeverage": 5, "isDelisted": True},
                ]
            },
            [
                {"markPx": "60000", "prevDayPx": "58000", "funding": "0.0000125", "dayNtlVlm": "5000000000", "openInterest": "40000"},
                {"markPx": "115.0", "prevDayPx": "105.0", "funding": "-0.00005", "dayNtlVlm": "450000000", "openInterest": "2500000"},
                {"markPx": "1.0", "prevDayPx": "1.0", "funding": "0", "dayNtlVlm": "100", "openInterest": "0"},
            ],
        ]
        candles = _make_candles(65, start_price=100.0, step=0.2)

        def fake_urlopen(req, **kwargs):
            body = json.loads(req.data.decode("utf-8"))
            resp = MagicMock()
            if body["type"] == "metaAndAssetCtxs":
                resp.read.return_value = json.dumps(meta_resp).encode("utf-8")
            else:
                resp.read.return_value = json.dumps(candles).encode("utf-8")
            cm = MagicMock()
            cm.__enter__.return_value = resp
            cm.__exit__.return_value = False
            return cm

        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            client = HyperliquidDirectClient(
                dry_run=True,
                paper_equity_usd=150.0,
                paper_db_path=Path(tmp) / "paper.db",
                request_delay_sec=0.0,
            )
            client.cache_ttl_sec = 0.0
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                markets = client.list_markets()
                self.assertEqual([m.coin for m in markets], ["BTC", "SOL"])
                self.assertAlmostEqual(markets[0].volume24hUsdM, 5000.0)

                detail = client.get_market("SOL")
                self.assertEqual(detail.coin, "SOL")
                self.assertIn("15m", detail.timeframes)
                self.assertEqual(detail.timeframes["15m"].trend, "up")
                self.assertIsNotNone(detail.timeframes["15m"].rsi14)
                self.assertGreater(detail.timeframes["15m"].atrPct, 0.0)
                self.assertIn("20x", detail.maxStopLossPctAt)

                acc = client.get_account()
                self.assertEqual(acc.mode, "paper")
                self.assertEqual(acc.equityUsd, 150.0)


if __name__ == "__main__":
    unittest.main()

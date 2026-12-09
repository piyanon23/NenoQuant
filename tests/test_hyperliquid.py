"""Unit tests for HyperliquidDirectClient (offline mocked HTTP)."""
from __future__ import annotations

import json
import time
import unittest
from unittest.mock import MagicMock, patch

from autotrader.hyperliquid_client import HyperliquidDirectClient


def _make_candles(n: int = 60, start_price: float = 100.0, step: float = 0.25) -> list[dict]:
    candles = []
    px = start_price
    start_ms = (int(time.time()) // 300 * 300 - n * 300) * 1000
    for i in range(n):
        o = px
        c = px + step
        h = max(o, c) + 0.3
        l = min(o, c) - 0.2
        opened = start_ms + i * 300_000
        candles.append({"t": opened, "T": opened + 299_999, "o": str(o), "h": str(h),
                        "l": str(l), "c": str(c), "v": str(1000 + i * 10)})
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

    def test_drops_unclosed_bars_detects_stale_feed_and_uses_atomic_cache_with_real_age(self) -> None:
        import tempfile
        import time
        from pathlib import Path

        now_ms = int(time.time() * 1000)
        closed_bars = []
        for i in range(60):
            close_ts = now_ms - (60 - i) * 300_000
            closed_bars.append({
                "t": close_ts - 299_999, "T": close_ts,
                "o": "100", "h": "101", "l": "99", "c": str(100 + i * 0.1), "v": "500",
            })
        # Append an unclosed in-progress bar with future T
        unclosed = {
            "t": now_ms - 10_000, "T": now_ms + 290_000,
            "o": "999", "h": "999", "l": "999", "c": "999", "v": "500",
        }
        payload_with_unclosed = closed_bars + [unclosed]

        meta_resp = [
            {"universe": [{"name": "BTC", "maxLeverage": 40}]},
            [{"markPx": "106.0", "prevDayPx": "100.0", "funding": "0.00001", "dayNtlVlm": "500000000", "openInterest": "1000"}],
        ]
        calls = {"candle": 0}

        def fake_urlopen(req, **kwargs):
            body = json.loads(req.data.decode("utf-8"))
            resp = MagicMock()
            if body["type"] == "metaAndAssetCtxs":
                resp.read.return_value = json.dumps(meta_resp).encode("utf-8")
            else:
                calls["candle"] += 1
                resp.read.return_value = json.dumps(payload_with_unclosed).encode("utf-8")
            cm = MagicMock()
            cm.__enter__.return_value = resp
            cm.__exit__.return_value = False
            return cm

        with tempfile.TemporaryDirectory() as tmp:
            client = HyperliquidDirectClient(
                dry_run=True, paper_equity_usd=100.0,
                paper_db_path=Path(tmp) / "paper.db", request_delay_sec=0.0,
            )
            client.cache_dir = Path(tmp) / "cache"
            client.cache_ttl_sec = 60.0
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                d1 = client.get_market("BTC")
                # Unclosed bar (c=999) was dropped; live markPx (106.0) used; real dataAgeSec != hardcoded 2.0
                self.assertAlmostEqual(d1.price, 106.0)
                self.assertLess(d1.dataAgeSec, 1.5)
                self.assertEqual(calls["candle"], 4)
                # Second call within TTL hits atomic disk cache (0 additional candle API calls)
                d2 = client.get_market("BTC")
                self.assertEqual(calls["candle"], 4)
                self.assertAlmostEqual(d2.price, 106.0)

            # Stale candle feed must raise RuntimeError
            stale_bars = [{"t": now_ms - 7_200_000, "T": now_ms - 3_600_000, "o": "100", "h": "101", "l": "99", "c": "100", "v": "10"}]
            with self.assertRaisesRegex(RuntimeError, "Stale 5m candle feed"):
                client._filter_closed_candles(stale_bars, now_ms, "5m")


if __name__ == "__main__":
    unittest.main()

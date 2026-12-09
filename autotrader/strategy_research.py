"""Run repeatable, cost- and funding-aware, chronological next-open strategy screening."""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from autotrader.backtest import (
    STRATEGIES,
    fetch_hyperliquid_candles,
    run_strategy_backtest,
)
from autotrader.research_candidates import EXTRA_STRATEGIES

COINS = ("BTC", "ETH", "SOL", "HYPE", "DOGE")
# Match Local Paper taker (0.045%) + slippage (0.02%) on both entry and exit = 0.13% round-trip
COST_PCT = 0.13
FUNDING_RATE_PER_HOUR_PCT = 0.00125
WARMUP_BARS = 200

RESEARCH_STRATEGIES = {**STRATEGIES, **EXTRA_STRATEGIES}


def evaluate(
    name: str,
    candles_by_coin: dict[str, list[dict[str, float]]],
    *,
    min_eval_ts: float | None = None,
    funding_by_coin: dict[str, list[tuple[int, float]]] | None = None,
) -> dict:
    """Evaluate a strategy with 1 concurrent position across coins, next-bar open fills, and funding."""
    report = run_strategy_backtest(
        name,
        candles_by_coin,
        round_trip_cost_pct=COST_PCT,
        funding_rate_per_hour_pct=FUNDING_RATE_PER_HOUR_PCT,
        funding_by_coin=funding_by_coin,
        max_concurrent_positions=1,
        min_eval_ts=min_eval_ts,
        strategy_pair=RESEARCH_STRATEGIES[name],
        warmup_bars=WARMUP_BARS,
    )
    pnls = [t.pnl_pct for t in report.trade_log]
    loss = -sum(v for v in pnls if v <= 0)
    return {
        "trades": report.trades,
        "wins": report.wins,
        "win_rate_pct": report.win_rate_pct,
        "net_sum_pct": round(sum(pnls), 2),
        "net_return_pct": report.net_return_pct,
        "max_drawdown_pct": report.max_drawdown_pct,
        "profit_factor": report.profit_factor if loss > 0 else None,
    }


def evaluate_train_holdout(
    name: str,
    candles_by_coin: dict[str, list[dict[str, float]]],
    *,
    funding_by_coin: dict[str, list[tuple[int, float]]] | None = None,
) -> dict:
    """Strict chronological train/holdout split with warmup-only history for holdout (zero future leakage)."""
    ref_rows = next((rows for rows in candles_by_coin.values() if rows), [])
    if len(ref_rows) < WARMUP_BARS + 20:
        empty = {"trades": 0, "wins": 0, "win_rate_pct": 0.0, "net_sum_pct": 0.0,
                 "net_return_pct": 0.0, "max_drawdown_pct": 0.0, "profit_factor": None}
        return {"train": empty, "holdout": empty, "candidate": False}

    split_idx = len(ref_rows) // 2
    split_ts = float(ref_rows[split_idx]["t"])

    # Train sees ONLY bars strictly before split_ts
    train_candles = {
        coin: [row for row in rows if float(row["t"]) < split_ts]
        for coin, rows in candles_by_coin.items()
    }
    # Holdout receives up to WARMUP_BARS before split_ts for indicator warmup,
    # but min_eval_ts=split_ts ensures ZERO trades are opened before split_ts.
    holdout_candles: dict[str, list[dict[str, float]]] = {}
    for coin, rows in candles_by_coin.items():
        pre = [row for row in rows if float(row["t"]) < split_ts][-WARMUP_BARS:]
        post = [row for row in rows if float(row["t"]) >= split_ts]
        holdout_candles[coin] = pre + post

    train = evaluate(name, train_candles, funding_by_coin=funding_by_coin)
    holdout = evaluate(name, holdout_candles, min_eval_ts=split_ts, funding_by_coin=funding_by_coin)
    candidate = all(
        part["trades"] >= 30 and part["win_rate_pct"] >= 60 and part["net_sum_pct"] > 0
        for part in (train, holdout)
    )
    return {"train": train, "holdout": holdout, "candidate": candidate}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("logs/research/strategy_screen.json"))
    args = parser.parse_args()
    candles = {coin: fetch_hyperliquid_candles(coin, interval="15m", days=30) for coin in COINS}
    results = {name: evaluate_train_holdout(name, candles) for name in RESEARCH_STRATEGIES}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(
            {
                "as_of_utc": datetime.now(timezone.utc).isoformat(),
                "cost_pct_round_trip": COST_PCT,
                "funding_rate_per_hour_pct": FUNDING_RATE_PER_HOUR_PCT,
                "max_concurrent_positions": 1,
                "coins": COINS,
                "interval": "15m",
                "training_days": 15,
                "holdout_days": 15,
                "results": results,
            },
            indent=2,
        )
    )
    print(json.dumps({name: row for name, row in results.items() if row["candidate"]}, indent=2))


if __name__ == "__main__":
    main()

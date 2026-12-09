"""Main Terminal CLI & Orchestrator for the Privyn Hybrid Crypto Auto-Trader.

Usage:
    python3 -m autotrader.runner --once --dry-run
    python3 -m autotrader.runner --once --mock --no-telegram
    python3 -m autotrader.runner --loop --dry-run
    python3 -m autotrader.runner --stats
"""
from __future__ import annotations

import argparse
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from autotrader.decision_engine import decide_for_candidate, score_supertrend_ema
from autotrader.guardrails import validate_decision
from autotrader.hyperliquid_client import HyperliquidDirectClient
from autotrader.llm import build_llm_pair
from autotrader.mcp_client import BasePrivynClient, MockPrivynClient, PrivynHttpMcpClient
from autotrader.notifier import format_position_alert, format_trade_alert, send_telegram
from autotrader.plan2_signals import (
    check_obi_gate,
    choppiness_index,
    compute_rs_leaders_laggards,
    score_plan2_signals,
)
from autotrader.position_manager import evaluate_positions
from autotrader.regime import get_crypto_regime
from autotrader.schemas import (
    AutotraderConfig,
    CandidateSetup,
    DecisionRecord,
    MarketDetail,
    RegimeSnapshot,
    TradeDecision,
    load_config,
)
from autotrader.screener import rank_candidates, score_market, select_batch_coins
from autotrader.storage import DecisionStore


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


_ANSI_RESET = "\033[0m"
_ANSI_GREEN = "\033[1;32m"
_ANSI_RED = "\033[1;31m"
_ANSI_YELLOW = "\033[1;33m"
_ANSI_CYAN = "\033[1;36m"
_ANSI_MAGENTA = "\033[1;35m"


def _color_signal(label: str) -> str:
    upper = label.upper()
    if any(k in upper for k in ("BUY", "LONG")):
        return f"{_ANSI_GREEN}{upper}{_ANSI_RESET}"
    if any(k in upper for k in ("SELL", "SHORT", "REJECT")):
        return f"{_ANSI_RED}{upper}{_ANSI_RESET}"
    if "HOLD" in upper:
        return f"{_ANSI_YELLOW}{upper}{_ANSI_RESET}"
    if "CLOSE" in upper:
        return f"{_ANSI_MAGENTA}{upper}{_ANSI_RESET}"
    return f"{_ANSI_CYAN}{upper}{_ANSI_RESET}"


def _log(msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def run_cycle(
    client: BasePrivynClient,
    config: AutotraderConfig,
    store: DecisionStore,
    *,
    regime: RegimeSnapshot | None = None,
    quick_llm: Any = None,
    deep_llm: Any = None,
    enable_telegram: bool = True,
) -> dict[str, Any]:
    """Execute one full Auto-Trader cycle (Manage Open Positions -> Hunt New Setups)."""
    run_id = uuid.uuid4().hex[:10]
    dry_run = client.dry_run
    mode_label = "DRY-RUN" if dry_run else "LIVE"
    _log(f"=== Starting cycle {run_id} ({mode_label}) ===")

    # 1. Account & Regime
    account = client.get_account()
    auto_closed = getattr(client, "last_auto_closed", []) or []
    for closed in auto_closed:
        pnl = float(closed.get("pnlUsd", 0.0))
        roe = float(closed.get("roePct", 0.0))
        tag = _color_signal("BUY / LONG" if pnl >= 0 else "SELL / SHORT")
        _log(
            f"  PAPER AUTO-CLOSED ({closed.get('closedBy')}): {closed.get('coin')} "
            f"{str(closed.get('side', '')).upper()} | P/L: ${pnl:+.2f} ({roe:+.1f}% ROE) [{tag}]"
        )
        send_telegram(
            f"[PAPER CLOSED — {closed.get('closedBy')}] {closed.get('coin')} "
            f"{str(closed.get('side', '')).upper()}\n"
            f"Entry: ${closed.get('entryPx')} -> Exit: ${closed.get('exitPx')}\n"
            f"Net P/L: ${pnl:+.2f} ({roe:+.1f}% ROE)",
            enabled=enable_telegram,
        )
    if regime is None:
        regime = get_crypto_regime()
    acc_cache_tag = " [cached]" if getattr(client, "last_account_from_cache", False) else ""
    max_pos_label = str(account.rules.maxPositions) if account.rules.maxPositions else "unlimited"
    _log(
        f"Account{acc_cache_tag}: equity=${account.equityUsd:.2f} free=${account.freeMarginUsd:.2f} "
        f"positions={len(account.positions)}/{max_pos_label} | "
        f"Regime: {regime.zone} ({regime.score:.1f}/100)"
    )

    actions_taken = 0
    max_actions = max(1, account.rules.maxActionsPerCall)
    summary: dict[str, Any] = {
        "run_id": run_id,
        "dry_run": dry_run,
        "regime_zone": regime.zone,
        "regime_score": regime.score,
        "position_actions": 0,
        "candidates_scored": 0,
        "entries_executed": 0,
        "entries_rejected": 0,
    }

    # 2. Phase 1: Manage existing open positions
    if account.positions:
        _log(f"Phase 1 [MANAGE]: Checking {len(account.positions)} open position(s)...")
        pos_markets: dict[str, MarketDetail] = {}
        for pos in account.positions:
            pnl_tag = _color_signal("BUY / LONG" if pos.unrealizedPnlUsd >= 0 else "SELL / SHORT")
            _log(
                f"  [POS] {pos.coin:<5} {pos.side.upper():<5} {pos.leverage}x | "
                f"uPnL: ${pos.unrealizedPnlUsd:+.2f} ({pos.returnOnMarginPct:+.1f}% ROE)"
            )
            try:
                pos_markets[pos.coin] = client.get_market(pos.coin)
            except Exception as exc:
                _log(f"  Warning: failed to fetch market for open position {pos.coin}: {exc}")

        pos_actions = evaluate_positions(account, pos_markets, config)
        for act in pos_actions:
            if act.action == "hold":
                _log(f"  [POS] {act.coin:<5} -> {_color_signal('HOLD')} ({act.reason or 'within protection bounds'})")
                continue
            if actions_taken >= max_actions:
                _log(f"  Action cap ({max_actions}) reached; deferring {act.action} on {act.coin}")
                break

            resp: dict[str, Any] | None = None
            if act.action == "close":
                resp = client.close_position(
                    coin=act.coin,
                    fraction=act.fraction or 1.0,
                    reason=act.reason,
                )
            elif act.action == "set_protection" and act.stopLossPct is not None:
                resp = client.set_protection(
                    coin=act.coin,
                    stop_loss_pct=act.stopLossPct,
                    take_profit_pct=act.takeProfitPct,
                    reason=act.reason,
                )

            actions_taken += 1
            summary["position_actions"] += 1
            _log(f"  Executed position action: {act.action.upper()} {act.coin} -> {resp}")

            td = TradeDecision(
                action=act.action,
                coin=act.coin,
                stopLossPct=act.stopLossPct,
                takeProfitPct=act.takeProfitPct,
                fraction=act.fraction,
                confidence=1.0,
                reason=act.reason,
            )
            store.save_record(
                DecisionRecord(
                    timestamp=_utc_now_iso(),
                    run_id=run_id,
                    dry_run=dry_run,
                    phase="position_manage",
                    coin=act.coin,
                    action=act.action,
                    approved=True,
                    executed=True,
                    decision=td,
                    execution_response=resp,
                    regime_score=regime.score,
                    regime_zone=regime.zone,
                )
            )
            send_telegram(format_position_alert(act, dry_run=dry_run), enabled=enable_telegram)

        # If equity target was triggered, halt new entries this cycle
        if config.risk.equity_target_usd and account.equityUsd >= config.risk.equity_target_usd:
            _log(f"Equity target ${config.risk.equity_target_usd:.2f} reached! Halting new entries.")
            return summary

    # 3. Phase 2: Screen markets for new entries
    if actions_taken >= max_actions:
        _log("Action cap already reached in Phase 1; skipping new entry scan.")
        return summary

    pos_caps = [c for c in (config.risk.max_open_positions, account.rules.maxPositions) if c is not None and c > 0]
    if pos_caps and len(account.positions) >= min(pos_caps):
        _log("Max open positions reached; skipping new entry scan.")
        return summary

    markets = client.list_markets()
    rs_leaders, rs_laggards = compute_rs_leaders_laggards(
        markets, min_volume_usdm=config.screener.min_volume_24h_usdm
    )
    batch1, batch2 = select_batch_coins(markets, account, config)
    _log(f"Phase 2: Screener selected Batch 1 ({len(batch1)} coins): {batch1}")

    candidates: list[CandidateSetup] = []
    for batch_name, coins in (("momentum", batch1), ("batch2", batch2)):
        if batch_name == "batch2" and candidates:
            break  # Already found A+ candidates in Batch 1
        if batch_name == "batch2" and coins:
            _log(f"  No A+ setups in Batch 1; scanning Batch 2 ({len(coins)} coins): {coins}")
        for coin in coins:
            try:
                detail = client.get_market(coin)
            except Exception as exc:
                _log(f"  Skipping {coin}: get_market error ({exc})")
                continue
            use_legacy = config.enable_legacy_screener or not isinstance(client, HyperliquidDirectClient)
            setup = score_market(detail, account, regime, config, bucket=batch_name) if use_legacy else None
            chop_val: float | None = None
            if isinstance(client, HyperliquidDirectClient):
                raw_1h = client._last_candles_1h.get(coin) or []
                raw_4h = client._last_candles_4h.get(coin) or []
                if len(raw_1h) >= 20:
                    try:
                        chop_val = choppiness_index(
                            [float(x["h"]) for x in raw_1h],
                            [float(x["l"]) for x in raw_1h],
                            [float(x["c"]) for x in raw_1h],
                        )[-1]
                    except Exception:
                        chop_val = None
                if config.enable_plan2_signals and raw_1h:
                    try:
                        p2_setup = score_plan2_signals(
                            detail,
                            raw_1h,
                            raw_4h,
                            account,
                            regime,
                            config,
                            rs_leaders=rs_leaders,
                            rs_laggards=rs_laggards,
                            bucket=batch_name,
                        )
                        if p2_setup is not None and (setup is None or p2_setup.score > setup.score):
                            setup = p2_setup
                    except Exception:
                        pass
                if setup is None and config.enable_supertrend_ema and raw_1h:
                    try:
                        hl_candles = [
                            {
                                "t": float(c["t"]),
                                "o": float(c["o"]),
                                "h": float(c["h"]),
                                "l": float(c["l"]),
                                "c": float(c["c"]),
                                "v": float(c["v"]),
                            }
                            for c in raw_1h
                        ]
                        setup = score_supertrend_ema(
                            detail, hl_candles, account, regime, config, bucket=batch_name
                        )
                    except Exception:
                        setup = None

            tf15 = detail.timeframes.get("15m")
            tf1h = detail.timeframes.get("1h")
            t15 = tf15.trend if tf15 else "-"
            t1h = tf1h.trend if tf1h else "-"
            rsi_str = f"{tf15.rsi14:.0f}" if (tf15 and tf15.rsi14 is not None) else "-"
            chop_str = f"{chop_val:.1f}" if chop_val is not None else "-"

            if setup is not None:
                candidates.append(setup)
                side_tag = _color_signal("BUY / LONG" if setup.side == "long" else "SELL / SHORT")
                _log(
                    f"  [SCAN] {setup.coin:<5} ${detail.price:<9.4g} | 15m:{t15:<5} 1h:{t1h:<5} "
                    f"| RSI:{rsi_str:>2} CHOP:{chop_str:>4} -> SIGNAL {side_tag} "
                    f"[{setup.playbook}] score={setup.score:.0f} {setup.suggested_leverage}x "
                    f"SL={setup.suggested_sl_pct:.2f}% TP={setup.suggested_tp_pct:.2f}%"
                )
            else:
                skip_note = "SKIP (chop > 58)" if (chop_val is not None and chop_val > 58.0) else "no setup"
                _log(
                    f"  [SCAN] {coin:<5} ${detail.price:<9.4g} | 15m:{t15:<5} 1h:{t1h:<5} "
                    f"| RSI:{rsi_str:>2} CHOP:{chop_str:>4} -> {skip_note}"
                )

    summary["candidates_scored"] = len(candidates)
    top_candidates = rank_candidates(candidates, config.screener.top_candidates_for_llm)
    if not top_candidates:
        _log("No A+ setups passed screener. Standing by (0 LLM tokens used).")
        return summary

    # Refresh live account before Phase 3/4 when using a cached flat snapshot
    if getattr(client, "last_account_from_cache", False) and isinstance(client, HyperliquidDirectClient):
        account = client.get_account(force_refresh=True)
        max_pos_label = str(account.rules.maxPositions) if account.rules.maxPositions else "unlimited"
        _log(
            f"Account [live refresh]: equity=${account.equityUsd:.2f} free=${account.freeMarginUsd:.2f} "
            f"positions={len(account.positions)}/{max_pos_label}"
        )
        pos_caps = [c for c in (config.risk.max_open_positions, account.rules.maxPositions) if c is not None and c > 0]
        if pos_caps and len(account.positions) >= min(pos_caps):
            _log("Max open positions reached after live refresh; skipping new entry.")
            return summary

    # 4. Phase 3 & 4: Decision Engine (rule_only | single_veto | multi_agent) -> Guardrails -> Execution
    if config.decision_mode != "rule_only" and (quick_llm is None or deep_llm is None):
        loaded_quick, loaded_deep = build_llm_pair(config)
        quick_llm = quick_llm or loaded_quick
        deep_llm = deep_llm or loaded_deep
        if quick_llm is not None and deep_llm is not None:
            _log(
                f"LLM ready ({config.decision_mode}): provider={config.llm.provider} "
                f"quick={config.llm.quick_model} deep={config.llm.deep_model}"
            )
        else:
            _log(
                f"LLM not configured for provider='{config.llm.provider}' "
                "(set API key in .env or switch decision_mode to 'rule_only')."
            )

    for cand in top_candidates:
        if actions_taken >= max_actions:
            break
        _log(
            f"Phase 3 [{config.decision_mode}]: Evaluating {cand.coin} "
            f"({cand.side.upper()} {cand.playbook})..."
        )
        decision = decide_for_candidate(
            cand,
            account,
            regime,
            config,
            quick_llm=quick_llm,
            deep_llm=deep_llm,
        )
        last_mins = store.last_coin_action_minutes_ago(cand.coin)
        guardrail = validate_decision(
            decision,
            account,
            cand.market,
            config,
            last_coin_action_minutes_ago=last_mins,
        )

        executed = False
        exec_resp: dict[str, Any] | None = None

        if guardrail.approved and decision.action == "open":
            # Plan 2 Microstructure Gate: Hyperliquid L2 Orderbook Imbalance (OBI)
            obi_ok = True
            if config.enable_obi_gate and isinstance(client, HyperliquidDirectClient):
                obi = client.get_orderbook_imbalance(decision.coin, levels=5)
                obi_ok, obi_note = check_obi_gate(
                    decision.side or cand.side,
                    obi,
                    threshold=config.obi_block_threshold,
                )
                if not obi_ok:
                    guardrail.approved = False
                    guardrail.violations.append(obi_note)
                    summary["entries_rejected"] += 1
                    _log(f"  {_color_signal('REJECTED')} by L2 OBI gate ({decision.coin}): {obi_note}")
                else:
                    _log(f"  L2 OBI check ({decision.coin}): {obi_note}")

            if obi_ok:
                size_usd = guardrail.adjusted_size_usd or decision.sizeUsd or 0.0
                sl_pct = guardrail.adjusted_sl_pct or decision.stopLossPct or cand.suggested_sl_pct
                tp_pct = guardrail.adjusted_tp_pct or decision.takeProfitPct or cand.suggested_tp_pct
                exec_resp = client.open_position(
                    coin=decision.coin,
                    side=decision.side or cand.side,
                    size_usd=size_usd,
                    leverage=decision.leverage or cand.suggested_leverage,
                    stop_loss_pct=sl_pct,
                    take_profit_pct=tp_pct,
                    reason=decision.reason,
                )
                done_items = exec_resp.get("done") if isinstance(exec_resp, dict) else None
                done_rejected = (
                    isinstance(done_items, list)
                    and len(done_items) > 0
                    and all(
                        isinstance(item, dict) and item.get("status") == "rejected"
                        for item in done_items
                    )
                )
                is_refused = isinstance(exec_resp, dict) and (
                    exec_resp.get("ok") is False
                    or "error" in exec_resp
                    or done_rejected
                    or ("raw_text" in exec_resp and not exec_resp.get("dry_run"))
                )
                if is_refused:
                    detail_msg = (
                        done_items[0].get("detail")
                        if done_rejected and isinstance(done_items, list) and isinstance(done_items[0], dict)
                        else None
                    )
                    err_msg = str(
                        detail_msg or exec_resp.get("raw_text") or exec_resp.get("error") or exec_resp
                    )
                    guardrail.approved = False
                    guardrail.violations.append(f"Privyn refused: {err_msg[:180]}")
                    summary["entries_rejected"] += 1
                    _log(f"  {_color_signal('REJECTED')} by Privyn ({decision.coin}): {err_msg}")
                else:
                    executed = True
                    actions_taken += 1
                    summary["entries_executed"] += 1
                    side_label = "BUY / LONG" if (decision.side or cand.side) == "long" else "SELL / SHORT"
                    _log(f"  EXECUTED ({mode_label}): {_color_signal(side_label)} {decision.coin} -> {exec_resp}")
        elif not guardrail.approved:
            summary["entries_rejected"] += 1
            _log(f"  {_color_signal('REJECTED')} by guardrails ({decision.coin}): {guardrail.violations}")
        else:
            _log(f"  {_color_signal('HOLD')} ({decision.coin}): {decision.reason}")

        store.save_record(
            DecisionRecord(
                timestamp=_utc_now_iso(),
                run_id=run_id,
                dry_run=dry_run,
                phase="new_entry",
                coin=decision.coin,
                action=decision.action,
                approved=guardrail.approved,
                executed=executed,
                decision=decision,
                guardrail=guardrail,
                execution_response=exec_resp,
                regime_score=regime.score,
                regime_zone=regime.zone,
            )
        )

        should_notify = (
            executed
            or not guardrail.approved
            or (decision.action == "hold" and config.notify_on_hold)
        )
        if should_notify:
            alert_text = format_trade_alert(
                decision,
                guardrail,
                dry_run=dry_run,
                regime_zone=regime.zone,
                regime_score=regime.score,
            )
            send_telegram(alert_text, enabled=enable_telegram)

    _log(f"=== Cycle {run_id} complete: {summary} ===")
    return summary


def _build_mock_client(dry_run: bool) -> MockPrivynClient:
    from tests.fixtures import (
        make_account,
        make_chop_market,
        make_markets_list,
        make_squeeze_long_market,
    )

    acc = make_account(equity_usd=100.0, free_margin_usd=100.0)
    markets = make_markets_list()
    details: dict[str, MarketDetail] = {
        "SOL": make_squeeze_long_market("SOL"),
        "HYPE": make_squeeze_long_market("HYPE"),
        "BTC": make_chop_market("BTC"),
        "ETH": make_chop_market("ETH"),
        "NEAR": make_chop_market("NEAR"),
        "XRP": make_chop_market("XRP"),
        "DOGE": make_chop_market("DOGE"),
        "MEME": make_chop_market("MEME"),
    }
    return MockPrivynClient(acc, markets, details, dry_run=dry_run)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Privyn Hybrid Crypto Auto-Trader CLI")
    parser.add_argument("--config", default="autotrader/config.yaml", help="Path to config.yaml")
    parser.add_argument("--once", action="store_true", help="Run a single cycle and exit")
    parser.add_argument("--loop", action="store_true", help="Run continuously on configured interval")
    parser.add_argument("--dry-run", action="store_true", help="Force DRY_RUN mode (safe)")
    parser.add_argument("--live", action="store_true", help="Enable LIVE execution (requires config dry_run: false)")
    parser.add_argument("--mock", action="store_true", help="Use offline mock Privyn markets for testing")
    parser.add_argument(
        "--hyperliquid",
        action="store_true",
        help="(Default) Fetch live markets/candles directly from Hyperliquid Public API; Privyn MCP only handles account & orders",
    )
    parser.add_argument(
        "--privyn-market-data",
        action="store_true",
        help="Use Privyn MCP for market data instead of direct Hyperliquid Public API (e.g. for xyz:* stocks)",
    )
    parser.add_argument(
        "--paper-equity",
        type=float,
        default=100.0,
        help="Simulated paper equity USD when using --hyperliquid in dry-run mode (default: 100.0)",
    )
    parser.add_argument("--skip-regime", action="store_true", help="Skip CoinGecko/Binance regime fetch")
    parser.add_argument("--no-telegram", action="store_true", help="Disable Telegram notifications")
    parser.add_argument("--stats", action="store_true", help="Print decision store statistics and exit")
    args = parser.parse_args(argv)

    config = load_config(args.config)
    store = DecisionStore(
        sqlite_path=Path(config.storage.sqlite_path),
        jsonl_path=Path(config.storage.jsonl_path),
    )

    if args.stats:
        import json

        print(json.dumps(store.summary_stats(), indent=2, ensure_ascii=False))
        return 0

    if args.live and config.dry_run:
        print(
            "Refusing --live because config.yaml still has `dry_run: true`. "
            "Set `dry_run: false` in config.yaml explicitly to trade live.",
            file=sys.stderr,
        )
        return 2

    dry_run = True if (args.dry_run or not args.live) else False
    if args.mock:
        client: BasePrivynClient = _build_mock_client(dry_run=dry_run)
    elif args.privyn_market_data:
        client = PrivynHttpMcpClient(
            dry_run=dry_run,
            request_delay_sec=config.screener.request_delay_sec,
        )
    else:
        # Default: Hyperliquid Public API for all market data & L2 OBI;
        # Privyn MCP ONLY for get_account (balance) + open/set_protection/close.
        exec_client = (
            PrivynHttpMcpClient(dry_run=False, request_delay_sec=config.screener.request_delay_sec)
            if not dry_run
            else None
        )
        client = HyperliquidDirectClient(
            dry_run=dry_run,
            paper_equity_usd=args.paper_equity,
            paper_db_path=Path(config.storage.paper_db_path),
            execution_client=exec_client,
        )

    regime_override = (
        RegimeSnapshot(score=55.0, zone="NEUTRAL", guidance="Skipped via --skip-regime", available=False)
        if (args.skip_regime or args.mock)
        else None
    )

    if args.loop and not args.once:
        interval_sec = max(60, config.schedule_interval_minutes * 60)
        _log(f"Starting continuous loop every {config.schedule_interval_minutes}m (dry_run={dry_run})")
        try:
            while True:
                try:
                    run_cycle(
                        client,
                        config,
                        store,
                        regime=regime_override,
                        enable_telegram=not args.no_telegram,
                    )
                except KeyboardInterrupt:
                    raise
                except Exception as exc:
                    err_lower = str(exc).lower()
                    retry_sec = (
                        30
                        if ("busy" in err_lower or "rate limit" in err_lower or "429" in err_lower)
                        else min(60, interval_sec)
                    )
                    _log(f"Cycle error (retrying in {retry_sec}s): {exc}")
                    time.sleep(retry_sec)
                    continue
                time.sleep(interval_sec)
        except KeyboardInterrupt:
            _log("Stopped by user.")
            return 0
    else:
        run_cycle(
            client,
            config,
            store,
            regime=regime_override,
            enable_telegram=not args.no_telegram,
        )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

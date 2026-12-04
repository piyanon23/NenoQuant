"""Direct Telegram Bot API notification module (zero external script dependency)."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from autotrader.mcp_client import _load_dotenv, _ssl_context
from autotrader.schemas import GuardrailResult, PositionAction, TradeDecision

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = REPO_ROOT / ".env"


def _tg_api(token: str, method: str, payload: dict[str, str] | None = None, timeout_sec: int = 15) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(payload).encode("utf-8") if payload else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout_sec, context=_ssl_context()) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_telegram(
    message: str,
    *,
    enabled: bool = True,
    timeout_sec: int = 15,
    env_path: Path = ENV_PATH,
) -> bool:
    """Send a Telegram alert directly via Bot API using `.env` credentials."""
    if not enabled or not message.strip():
        return False
    dotenv = _load_dotenv(env_path)
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or dotenv.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or dotenv.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token:
        return False

    try:
        if not chat_id:
            updates = _tg_api(token, "getUpdates", timeout_sec=timeout_sec)
            for item in reversed(updates.get("result", [])):
                msg = item.get("message") or item.get("edited_message") or {}
                cid = msg.get("chat", {}).get("id")
                if cid:
                    chat_id = str(cid)
                    break
        if not chat_id:
            return False

        res = _tg_api(
            token,
            "sendMessage",
            {"chat_id": chat_id, "text": message},
            timeout_sec=timeout_sec,
        )
        return bool(res.get("ok"))
    except (urllib.error.URLError, Exception):
        return False


def format_trade_alert(
    decision: TradeDecision,
    guardrail: GuardrailResult,
    *,
    dry_run: bool,
    regime_zone: str = "NEUTRAL",
    regime_score: float = 50.0,
) -> str:
    mode_tag = "[DRY-RUN]" if dry_run else "[LIVE]"
    status = "APPROVED" if guardrail.approved else "REJECTED"
    side_tag = ""
    if decision.action == "open":
        side_tag = " BUY / LONG" if decision.side == "long" else " SELL / SHORT"
    lines = [
        f"{mode_tag} {status} — {decision.action.upper()}{side_tag} {decision.coin}",
        f"Regime: {regime_zone} ({regime_score:.1f}/100) | Conf: {decision.confidence:.2f}",
    ]
    if decision.action == "open":
        size = guardrail.adjusted_size_usd or decision.sizeUsd or 0.0
        sl = guardrail.adjusted_sl_pct or decision.stopLossPct or 0.0
        tp = guardrail.adjusted_tp_pct or decision.takeProfitPct or 0.0
        lines.append(
            f"Lev: {decision.leverage}x | Size: ${size:.2f} | SL: {sl:.2f}% | TP: {tp:.2f}%"
        )
        lines.append(f"Playbook: {decision.playbook or '-'}")
    if decision.reason:
        lines.append(f"Reason: {decision.reason}")
    if decision.bull_summary:
        lines.append(f"Bull: {decision.bull_summary[:180]}")
    if decision.bear_summary:
        lines.append(f"Bear: {decision.bear_summary[:180]}")
    if guardrail.violations:
        lines.append("Violations: " + "; ".join(guardrail.violations))
    if guardrail.warnings:
        lines.append("Warnings: " + "; ".join(guardrail.warnings))
    return "\n".join(lines)


def format_position_alert(action: PositionAction, *, dry_run: bool) -> str:
    mode_tag = "[DRY-RUN]" if dry_run else "[LIVE]"
    parts = [f"{mode_tag} POS {action.action.upper()} {action.coin} ({action.urgency})"]
    if action.stopLossPct is not None:
        parts.append(f"SL: {action.stopLossPct:.2f}% (from current price)")
    if action.takeProfitPct is not None:
        parts.append(f"TP: {action.takeProfitPct:.2f}%")
    if action.fraction is not None:
        parts.append(f"Fraction: {action.fraction:.2f}")
    if action.reason:
        parts.append(f"Reason: {action.reason}")
    return "\n".join(parts)

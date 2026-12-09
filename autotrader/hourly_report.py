"""Summarize paper portfolios and send an hourly report to a paired Telegram chat."""

from __future__ import annotations

import argparse
import csv
import fcntl
import json
import re
import sqlite3
import sys
import urllib.request
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from autotrader.local_paper import atomic_text
from autotrader.local_strategies import STRATEGIES
from autotrader.research_candidates import EXTRA_STRATEGIES
from autotrader.mcp_client import _ssl_context


ROOT = Path(__file__).resolve().parent.parent
BANGKOK = ZoneInfo("Asia/Bangkok")
EXPECTED_BOT = "reportneno_bot"
NAMES = dict(zip(STRATEGIES, ("Bollinger Reversion", "NY Opening Range", "Pairs Trading",
                             "Cross-Sectional Momentum", "Funding Arbitrage")))
NAMES["sell_absorption"] = "BTC Sell Absorption"
NAMES.update({name: name.replace("_", " ").title() for name in EXTRA_STRATEGIES})
PLAYBOOKS = {"trend_pullback": "Trend Pullback", "squeeze_breakout": "Squeeze Breakout",
             "funding_squeeze": "Funding Squeeze", "supertrend_ema": "Supertrend/EMA"}


@dataclass
class Summary:
    name: str
    net: float | None = None
    realized_hour: float | None = None
    entries: int = 0
    hour_entries: int = 0
    outcomes: list[float] = field(default_factory=list)
    status: str = ""

    def record_entry(self, stamp: str, since: datetime) -> None:
        self.entries += 1
        self.hour_entries += recent(stamp, since)

    def win_rate(self) -> str:
        if not self.outcomes:
            return "ยังไม่ปิดไม้"
        wins = sum(pnl > 0.000001 for pnl in self.outcomes)
        return f"{wins / len(self.outcomes):.0%} ({wins}/{len(self.outcomes)})"


def recent(value: str, since: datetime) -> bool:
    return datetime.fromisoformat(value) >= since


def read_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as file:
        fcntl.flock(file, fcntl.LOCK_SH)
        return list(csv.DictReader(file))


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines(keepends=True)
            if line.endswith("\n") and line.strip()]


def local_summary(name: str, rows: list[dict], health: dict, since: datetime) -> Summary:
    result = Summary(NAMES[name], realized_hour=0, status=health.get("status", "ไม่มีสถานะล่าสุด"))
    equity = health.get("equity_usd")
    if equity is not None:
        result.net = equity - 1000
    active: set[str] = set()
    trade_pnl = 0.0
    for row in rows:
        kind, symbol = row["event"], row["symbol"]
        near = recent(row["time_utc"], since)
        pnl = float(row["realized_pnl_usd"])
        if kind == "OPEN":
            if not active:
                result.record_entry(row["time_utc"], since)
            active.add(symbol)
        trade_pnl += pnl
        if near:
            result.realized_hour += pnl
        if kind == "CLOSE":
            active.remove(symbol)
            if not active:
                result.outcomes.append(trade_pnl)
                trade_pnl = 0.0
    return result


def mm_summary(rows: list[dict], logged_net: float | None, since: datetime) -> Summary:
    result = Summary("BTC Market Maker 40x", logged_net, 0)
    totals: dict[str, float] = defaultdict(float)
    for row in rows:
        session = row["session_id"]
        action = row["action"]
        if action == "OPEN":
            result.record_entry(row["timestamp"], since)
        pnl = float(row["net_realized_delta_usd"])
        if recent(row["timestamp"], since):
            result.realized_hour += pnl
        totals[session] += pnl
        if action in {"CLOSE", "LIQUIDATE", "LIQUIDATION"}:
            result.outcomes.append(totals.pop(session))
    return result


def scalp_summary(rows: list[dict], logged_net: float | None, since: datetime
                  ) -> tuple[Summary, list[tuple[str, str, float]]]:
    result = Summary("Scalp Paper", logged_net, 0)
    trades = defaultdict(list)
    closed_trades = []
    for row in rows:
        trades[(row["coin"], row["opened_at_utc"])].append(row)
    for (coin, opened), parts in trades.items():
        result.record_entry(opened, since)
        still_open = False
        net = 0.0
        for part in parts:
            entry_fee = float(part["entry_fee_usd"])
            if recent(opened, since):
                result.realized_hour -= entry_fee
            if part["status"] == "OPEN":
                still_open = True
            else:
                pnl = float(part["net_pnl_usd"])
                net += pnl
                if recent(part["closed_at_utc"], since):
                    result.realized_hour += pnl + entry_fee
        if not still_open:
            result.outcomes.append(net)
            closed_trades.append((coin, opened, net))
    return result, closed_trades


def read_last_number(path: Path, pattern: str, now: datetime, max_age: int = 300) -> float | None:
    with path.open("rb") as log:
        if now.timestamp() - path.stat().st_mtime > max_age:
            return None
        log.seek(max(0, log.seek(0, 2) - 32768))
        matches = re.findall(pattern, log.read().decode(errors="replace"))
    return float(matches[-1]) if matches else None


def read_scalp_db_net(db_path: Path, log_path: Path | None, now: datetime, max_age: int = 300) -> tuple[float | None, str]:
    """Read Scalp Paper net P/L directly from SQLite (read-only) and verify log liveness."""
    if not db_path.exists():
        return None, "ไม่มีฐานข้อมูล"
    with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        acc = conn.execute("SELECT starting_balance_usd, realized_balance_usd FROM paper_account WHERE id = 1").fetchone()
        if acc is None:
            return None, "ไม่มีข้อมูลบัญชี"
        starting = float(acc["starting_balance_usd"])
        realized = float(acc["realized_balance_usd"])
        positions = conn.execute("SELECT side, size_usd, entry_px, mark_px FROM paper_positions").fetchall()
    upnl = 0.0
    for pos in positions:
        entry_px = float(pos["entry_px"])
        mark_px = float(pos["mark_px"] or entry_px)
        size_usd = float(pos["size_usd"])
        if entry_px > 0:
            upnl += ((mark_px - entry_px) / entry_px) * size_usd if pos["side"] == "long" else ((entry_px - mark_px) / entry_px) * size_usd
    net = round((realized + upnl) - starting, 4)
    if log_path is not None and log_path.exists() and (now.timestamp() - log_path.stat().st_mtime) > max_age:
        return net, "stale"
    return net, "processed"


def read_mm_db_state(db_path: Path, now: datetime, max_age: int = 300) -> tuple[float | None, str] | None:
    """Read Market Maker net P/L and real status from SQLite state DB if present."""
    if not db_path.exists():
        return None
    with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT starting_equity_usd, equity_usd, liquidated, halted, updated_at FROM mm_state WHERE id = 1"
        ).fetchone()
    if row is None:
        return None
    net = round(float(row["equity_usd"]) - float(row["starting_equity_usd"]), 4)
    if int(row["liquidated"]):
        return net, "liquidated"
    if int(row["halted"]):
        return net, "halted: max_drawdown"
    if not recent(row["updated_at"], now - timedelta(seconds=max_age)):
        return net, "stale"
    return net, "processed"


def privyn_closed_from_account(account: dict) -> list[tuple[str, str, float]]:
    """Convert Privyn recentTrades into (coin, estimated_opened_at_iso, pnl_usd) tuples."""
    closed: list[tuple[str, str, float]] = []
    for trade in account.get("recentTrades", []):
        try:
            coin = str(trade["coin"])
            closed_at = datetime.fromisoformat(str(trade["closedAt"]).replace("Z", "+00:00"))
            held_min = float(trade.get("heldMinutes") or 0.0)
            opened_at = closed_at - timedelta(minutes=held_min)
            pnl = float(trade["pnlUsd"])
        except (KeyError, TypeError, ValueError):
            continue
        closed.append((coin, opened_at.isoformat(), pnl))
    return closed


def check_runner_health(root: Path, now: datetime) -> list[dict[str, str]]:
    """Check real progress and freshness (not just PID) for all paper trading runners."""
    logs = root / "logs"
    checks: list[dict[str, str]] = []

    def _file_age_ok(path: Path, max_sec: int) -> bool:
        return path.exists() and (now.timestamp() - path.stat().st_mtime) <= max_sec

    # 1. Local strategies health.json
    ls_health = logs / "local_strategies" / "health.json"
    if ls_health.exists():
        try:
            snap = json.loads(ls_health.read_text(encoding="utf-8"))
            fresh = recent(snap["updated_utc"], now - timedelta(minutes=5))
            halted = [k for k, v in snap.get("strategies", {}).items() if str(v.get("status", "")).startswith("halted")]
            state = "stale" if not fresh else ("halted" if halted else ("degraded" if snap.get("feeds") else "ok"))
            detail = f"halted={','.join(halted)}" if halted else (f"feeds={list(snap.get('feeds', {}).keys())}" if snap.get("feeds") else "fresh")
            checks.append({"runner": "local_paper", "status": state, "detail": detail})
        except (OSError, ValueError, KeyError):
            checks.append({"runner": "local_paper", "status": "error", "detail": "unreadable health.json"})
    else:
        checks.append({"runner": "local_paper", "status": "missing", "detail": "no health.json"})

    # 2. Research paper health.json
    rp_health = logs / "research_paper" / "health.json"
    if rp_health.exists():
        try:
            snap = json.loads(rp_health.read_text(encoding="utf-8"))
            fresh = recent(snap["updated_utc"], now - timedelta(minutes=3))
            err = snap.get("market_error")
            halted = [k for k, v in snap.get("strategies", {}).items() if str(v.get("status", "")).startswith("halted")]
            state = "stale" if not fresh else ("halted" if halted else ("degraded" if err else "ok"))
            detail = f"halted={','.join(halted)}" if halted else str(err or "fresh")
            checks.append({"runner": "research_paper", "status": state, "detail": detail})
        except (OSError, ValueError, KeyError):
            checks.append({"runner": "research_paper", "status": "error", "detail": "unreadable health.json"})
    else:
        checks.append({"runner": "research_paper", "status": "missing", "detail": "no health.json"})

    # 3. Sell absorption health.json
    sa_health = logs / "sell_absorption" / "health.json"
    if sa_health.exists():
        try:
            snap = json.loads(sa_health.read_text(encoding="utf-8"))
            fresh = recent(snap["updated_utc"], now - timedelta(seconds=90))
            sa_status = str(snap.get("status", "ok"))
            state = (
                "stale" if not fresh
                else ("halted" if sa_status.startswith("halted") else
                      ("degraded" if snap.get("error") or sa_status not in ("processed", "warming up") else "ok"))
            )
            checks.append({"runner": "sell_absorption", "status": state, "detail": str(snap.get("error") or sa_status)})
        except (OSError, ValueError, KeyError):
            checks.append({"runner": "sell_absorption", "status": "error", "detail": "unreadable health.json"})
    else:
        checks.append({"runner": "sell_absorption", "status": "missing", "detail": "no health.json"})

    # 4. MM 40x (DB first, fail to error on corrupt DB, fallback log mtime if DB absent)
    mm_db_path = logs / "mm_leveraged_40x_fills.sqlite3"
    try:
        mm_db = read_mm_db_state(mm_db_path, now)
    except (sqlite3.Error, OSError, ValueError) as exc:
        checks.append({"runner": "mm_40x", "status": "error", "detail": f"corrupt sqlite: {type(exc).__name__}"})
    else:
        if mm_db is not None:
            checks.append({"runner": "mm_40x", "status": "ok" if mm_db[1] == "processed" else mm_db[1], "detail": "sqlite"})
        else:
            mm_log = logs / "mm_leveraged_40x_run.log"
            checks.append({"runner": "mm_40x", "status": "ok" if _file_age_ok(mm_log, 300) else "stale", "detail": "log_fallback"})

    # 5. Scalp paper (DB + log liveness, fail to error on corrupt DB)
    try:
        scalp_net, scalp_st = read_scalp_db_net(root / "data" / "scalp_paper.db", logs / "scalp_run.log", now)
    except (sqlite3.Error, OSError, ValueError) as exc:
        checks.append({"runner": "scalp_paper", "status": "error", "detail": f"corrupt sqlite: {type(exc).__name__}"})
    else:
        scalp_log_fresh = _file_age_ok(logs / "scalp_run.log", 300)
        scalp_status = "ok" if scalp_st == "processed" and scalp_net is not None and scalp_log_fresh else "stale"
        checks.append({"runner": "scalp_paper", "status": scalp_status, "detail": "sqlite+log"})

    # 6. Privyn paper log liveness
    pv_log = logs / "runner_patched_paper" / "privyn_paper.log"
    checks.append({"runner": "privyn_paper", "status": "ok" if _file_age_ok(pv_log, 600) else "stale", "detail": "log"})
    return checks


def playbook_stats(rows: list[dict], closed: list[tuple[str, str, float]], *, tolerance_sec: float = 5.0) -> list[str]:
    called, opened = Counter(), Counter()
    entries: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
    for row in rows:
        if row["phase"] != "new_entry":
            continue
        raw = (row.get("decision") or {}).get("playbook")
        if not raw:
            continue
        name = PLAYBOOKS.get(raw, "สูตรอื่น")
        called[name] += 1
        if row.get("action") == "open" and row.get("executed") is True:
            opened[name] += 1
            entries[row["coin"]].append((datetime.fromisoformat(row["timestamp"]), name))
    outcomes: dict[str, list[float]] = defaultdict(list)
    for coin, stamp, pnl in closed:
        start = datetime.fromisoformat(stamp)
        matches = [name for decision_time, name in entries[coin]
                   if abs((decision_time - start).total_seconds()) <= tolerance_sec]
        if len(matches) == 1:
            outcomes[matches[0]].append(pnl)
    return [f"{name} {called[name]} เรียก/{opened[name]} เปิด"
            + (f"/ชนะ {Summary(name, outcomes=outcomes[name]).win_rate()}" if outcomes[name] else "")
            for name, _ in called.most_common()]


def privyn_account() -> dict:
    sys.path.insert(0, str(ROOT / "logs/runner_patched_paper"))
    try:
        from run_privyn_paper import PaperOnlyClient
        return PaperOnlyClient(dry_run=True)._checked_account()
    finally:
        sys.path.pop(0)


def amounts(value: float | None) -> str:
    return "—" if value is None else "$" + format(value, "+,.2f")


def rank(counter: Counter) -> str:
    if not counter:
        return "ยังไม่มี"
    maximum = max(counter.values())
    return ", ".join(name for name, count in counter.items() if count == maximum) + f" ({maximum})"


def read_win_context(path: Path, now: datetime, max_age: timedelta = timedelta(minutes=20)) -> str | None:
    """Read the latest bounded Thai summary written by the trade-context analyst."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        generated = datetime.fromisoformat(str(payload["generated_at_utc"]).replace("Z", "+00:00"))
        summary = payload["summary_th"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(summary, str) or not summary.strip():
        return None
    age = now - generated.astimezone(timezone.utc)
    if age < -timedelta(minutes=2) or age > max_age:
        return None
    summary = " ".join(summary.split())
    return summary[:1400].rstrip() + ("…" if len(summary) > 1400 else "")


def privyn_paper5_report(now: datetime) -> str:
    """Report recent open/close events and recorded P/L from the five-suite CSVs."""
    from autotrader.privyn_paper_suite import STRATEGIES as PAPER_STRATEGIES, STRATEGY_DISPLAY_NAMES

    labels = STRATEGY_DISPLAY_NAMES
    runs_root = ROOT / "logs" / "privyn_paper_suite" / "runs"
    run_dirs = sorted((path for path in runs_root.iterdir() if path.is_dir()), key=lambda path: path.name) \
        if runs_root.is_dir() else []
    rows_by_strategy: dict[str, list[dict]] = {strategy: [] for strategy in PAPER_STRATEGIES}
    run_name = run_dirs[-1].name if run_dirs else None
    if run_dirs:
        latest_run = run_dirs[-1]
        for strategy in PAPER_STRATEGIES:
            try:
                rows_by_strategy[strategy] = read_csv(latest_run / f"{strategy}.csv")
            except (OSError, csv.Error):
                rows_by_strategy[strategy] = []

    since = now - timedelta(hours=24)

    def row_time(row: dict) -> datetime | None:
        try:
            stamp = datetime.fromisoformat(str(row["timestamp"]).replace("Z", "+00:00"))
            return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
        except (KeyError, TypeError, ValueError):
            return None

    def local_time(stamp: datetime | None) -> str:
        return stamp.astimezone(BANGKOK).strftime("%H:%M") if stamp else "เวลาไม่ครบ"

    def event_text(row: dict, stamp: datetime | None) -> str:
        event, status = row.get("event", ""), row.get("status", "")
        coin = str(row.get("coin") or "?")
        side = str(row.get("side") or "").upper()
        label = {
            ("open", "confirmed"): "เปิดยืนยัน",
            ("open", "uncertain"): "เปิดยังไม่ยืนยัน",
            ("open", "rejected"): "ไม่เปิด (ถูกปฏิเสธ)",
            ("close", "confirmed"): "ปิดยืนยัน",
            ("close", "uncertain"): "ปิดยังไม่ยืนยัน",
            ("close", "refused"): "ไม่ปิด (ถูกปฏิเสธ)",
            ("account_reconciliation", "position_observed"): "พบ position",
            ("account_reconciliation", "flat"): "ยืนยันว่าไม่มี position",
        }.get((event, status), f"{event} ({status})")
        detail = f"{label} {coin} {side}".rstrip()
        try:
            size_usd = float(row.get("size_usd") or 0)
        except (TypeError, ValueError):
            size_usd = 0.0
        try:
            leverage = float(row.get("leverage") or 0)
        except (TypeError, ValueError):
            leverage = 0.0
        if size_usd > 0:
            detail += f" ${size_usd:,.2f} notional"
        if leverage > 0:
            detail += f" @{leverage:g}x"
        if event == "close" and status == "confirmed":
            try:
                pnl = float(row.get("pnl_usd"))
                detail += f"; P/L {amounts(pnl)}"
            except (TypeError, ValueError):
                detail += "; P/L ไม่มีใน CSV"
        return f"{local_time(stamp)} {detail}"

    relevant_events = {"open", "close", "account_reconciliation"}
    all_stamps = [stamp for rows in rows_by_strategy.values() for row in rows
                  if (stamp := row_time(row)) is not None]
    latest_stamp = max(all_stamps) if all_stamps else None
    lines = [now.astimezone(BANGKOK).strftime("Privyn Paper 5 | CSV เปิด/ปิด และ P/L 24 ชม. | %d/%m %H:%M น.")]
    if run_name:
        lines.append(f"รอบ CSV: {run_name}")
    if latest_stamp:
        age = now.astimezone(timezone.utc) - latest_stamp.astimezone(timezone.utc)
        freshness = "ข้อมูลเก่ากว่า 1 ชม.; ไม่ใช่สถานะสด" if age > timedelta(hours=1) else "ข้อมูลล่าสุดใน CSV"
        lines.append(f"{freshness}: {latest_stamp.astimezone(BANGKOK).strftime('%d/%m %H:%M')} น.")
    else:
        lines.append("ยังไม่มีแถวข้อมูลใน CSV รอบล่าสุด")

    for strategy in PAPER_STRATEGIES:
        label = labels[strategy]
        rows = rows_by_strategy[strategy]
        ordered = sorted(((stamp, row) for row in rows if (stamp := row_time(row)) is not None),
                         key=lambda item: item[0])
        window_events = [(stamp, row) for stamp, row in ordered
                         if stamp >= since and row.get("event") in relevant_events
                         and (row.get("event") != "account_reconciliation"
                              or row.get("status") in {"position_observed", "flat"})]
        if window_events:
            activity = "; ".join(event_text(row, stamp) for stamp, row in window_events[-4:])
            if len(window_events) > 4:
                activity = f"{len(window_events) - 4} รายการก่อนหน้า; " + activity
        else:
            activity = "ไม่มีรายการเปิด/ปิดใน CSV 24 ชม."

        state: tuple[str, dict, datetime] | None = None
        for stamp, row in ordered:
            event, status = row.get("event"), row.get("status")
            if event == "open" and status == "confirmed":
                state = ("open", row, stamp)
            elif event == "open" and status == "uncertain":
                state = ("uncertain", row, stamp)
            elif event == "close" and status == "confirmed":
                state = ("flat", row, stamp)
            elif event == "close" and status in {"uncertain", "refused"}:
                state = ("uncertain", row, stamp)
            elif event == "account_reconciliation" and status == "position_observed":
                state = ("open", row, stamp)
            elif event == "account_reconciliation" and status == "flat":
                state = ("flat", row, stamp)
        if state is None:
            state_text = "CSV ไม่มีสถานะ position ที่ยืนยัน"
        elif state[0] == "open":
            state_text = "สถานะล่าสุดใน CSV: " + event_text(state[1], state[2])
        elif state[0] == "flat":
            state_text = f"สถานะล่าสุดใน CSV: ปิด/ไม่มี position {local_time(state[2])}"
        else:
            state_text = f"สถานะล่าสุดใน CSV: ยังไม่ยืนยัน {local_time(state[2])}"

        close_rows = [(stamp, row) for stamp, row in ordered
                      if stamp >= since and row.get("event") == "close" and row.get("status") == "confirmed"]
        pnl_values: list[float] = []
        missing_pnl = 0
        for _, row in close_rows:
            try:
                pnl_values.append(float(row.get("pnl_usd")))
            except (TypeError, ValueError):
                missing_pnl += 1
        if close_rows and not missing_pnl:
            pnl_text = f"P/L ปิด 24 ชม. {amounts(sum(pnl_values))}; Win rate {Summary(label, outcomes=pnl_values).win_rate()}"
        elif close_rows:
            pnl_text = f"มีปิด {len(close_rows)} ไม้; CSV ขาด P/L {missing_pnl} ไม้"
        else:
            pnl_text = "P/L ปิด 24 ชม.: ไม่มีรายการปิดใน CSV; Win rate ยังไม่มีไม้ปิด"
        lines.append(f"• {label}: {activity} | {state_text} | {pnl_text}")

    return "\n".join(lines)


def _local_bot_block(base: Path, title: str, now: datetime) -> str:
    """Summarize one Local Paper bot directory (trades.csv + health.json)."""
    def _parse_iso(raw: str) -> datetime | None:
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None

    def _to_float(val: object) -> float | None:
        try:
            f = float(val)  # type: ignore[arg-type]
            return f if f == f else None
        except (TypeError, ValueError):
            return None

    def _fmt_usd(val: float | None) -> str:
        if val is None:
            return "N/A"
        return f"+${val:,.2f}" if val >= 0 else f"-${abs(val):,.2f}"

    trades_path = base / "trades.csv"
    health_path = base / "health.json"
    since_24h = now - timedelta(hours=24)

    health = None
    if health_path.is_file():
        try:
            health = json.loads(health_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            health = None

    lines = [title]
    if isinstance(health, dict):
        updated = _parse_iso(str(health.get("updated_utc") or ""))
        updated_str = updated.astimezone(BANGKOK).strftime("%d/%m %H:%M น.") if updated else "ไม่ทราบเวลา"
        bal = _to_float(health.get("balance_usd"))
        bal_text = f"Balance ${bal:,.2f}" if bal is not None else "Balance N/A"
        uni_size = health.get("universe_size")
        uni_text = f" | สแกน {uni_size} เหรียญ" if isinstance(uni_size, int) and uni_size > 0 else ""
        open_items: list[str] = []
        coins_map = health.get("coins")
        if isinstance(coins_map, dict):
            for coin, info in coins_map.items():
                if not isinstance(info, dict):
                    continue
                pos = info.get("position")
                if isinstance(pos, dict):
                    side = str(pos.get("side") or "").upper()
                    entry = _to_float(pos.get("entry_price"))
                    notional = _to_float(pos.get("notional_usd"))
                    lev = _to_float(pos.get("leverage"))
                    entry_s = f"@{entry:g}" if entry is not None else ""
                    size_s = f" ${notional:,.0f}" if notional is not None else ""
                    lev_s = f" {lev:g}x" if lev is not None else ""
                    open_items.append(f"{coin} {side}{entry_s}{size_s}{lev_s}".strip())
        pos_text = f"เปิดอยู่ {len(open_items)} ไม้ ({'; '.join(open_items)})" if open_items else "ว่าง (0 ไม้เปิด)"
        stale_note = " [ข้อมูลเก่ากว่า 15 นาที]" if updated and (now - updated) > timedelta(minutes=15) else ""
        lines.append(f"• สถานะ: {pos_text} | {bal_text}{uni_text} (อัปเดต {updated_str}){stale_note}")
    else:
        lines.append("• สถานะ: ยังไม่พบไฟล์ health.json")

    recent_closed: list[tuple[datetime, dict]] = []
    if trades_path.is_file():
        try:
            with trades_path.open("r", encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    ts = _parse_iso(str(row.get("closed_utc") or ""))
                    if ts is not None and ts >= since_24h:
                        recent_closed.append((ts, row))
        except OSError:
            pass

    if recent_closed:
        recent_closed.sort(key=lambda item: item[0])
        net_pnls = [_to_float(r.get("net_pnl_usd")) or 0.0 for _, r in recent_closed]
        gross_pnls = [_to_float(r.get("gross_pnl_usd")) or 0.0 for _, r in recent_closed]
        costs = [_to_float(r.get("total_cost_usd")) or 0.0 for _, r in recent_closed]
        wins = sum(1 for p in net_pnls if p > 0)
        total = len(net_pnls)
        wr = wins / total * 100.0
        lines.append(
            f"• สรุป 24 ชม.: ปิด {total} ไม้ | Win rate {wr:.1f}% ({wins}/{total}) | "
            f"Net P/L {_fmt_usd(sum(net_pnls))} (Gross {_fmt_usd(sum(gross_pnls))}, ต้นทุน ${sum(costs):.2f})"
        )
        lines.append("• ไม้ปิดล่าสุด (สูงสุด 5 ไม้):")
        for ts, r in reversed(recent_closed[-5:]):
            coin = str(r.get("coin") or "")
            side = str(r.get("side") or "").upper()
            net = _to_float(r.get("net_pnl_usd"))
            ep = _to_float(r.get("entry_price"))
            xp = _to_float(r.get("exit_price"))
            notional = _to_float(r.get("notional_usd"))
            lev = _to_float(r.get("leverage"))
            reason = str(r.get("exit_reason") or "").strip()
            px_s = f" {ep:g}→{xp:g}" if ep is not None and xp is not None else ""
            sz_s = f" ${notional:,.0f}@{lev:g}x" if notional is not None and lev is not None else ""
            lines.append(f"  - {ts.astimezone(BANGKOK).strftime('%H:%M')} {coin} {side}{sz_s}{px_s} | Net {_fmt_usd(net)} ({reason})")
    else:
        lines.append("• สรุป 24 ชม.: ยังไม่มีไม้ปิดใน CSV | Win rate: ยังไม่มีไม้ปิด")
    return "\n".join(lines)


def _multi12_local_block(base: Path, now: datetime) -> str:
    """Compact 1-line-per-bot summary for Local #9..#20 so 15 bots fit cleanly under Telegram's 4096-char limit."""
    from autotrader.local_multi12_paper import SPECS

    since_24h = now - timedelta(hours=24)

    def _parse_iso(raw: str) -> datetime | None:
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None

    def _fmt_usd(val: float) -> str:
        return f"+${val:,.2f}" if val >= 0 else f"-${abs(val):,.2f}"

    lines = ["Local #9–#20 | 12 สูตรใหม่ (อัปเดตล่าสุด):"]
    suite_health_path = base / "suite_health.json"
    if suite_health_path.is_file():
        try:
            sh = json.loads(suite_health_path.read_text(encoding="utf-8"))
            upd = _parse_iso(str(sh.get("updated_utc") or ""))
            if upd:
                stale = " [เก่ากว่า 15 นาที]" if (now - upd) > timedelta(minutes=15) else ""
                lines[0] = f"Local #9–#20 | 12 สูตรใหม่ (อัปเดต {upd.astimezone(BANGKOK).strftime('%d/%m %H:%M น.')}){stale}:"
        except (OSError, ValueError):
            pass

    for spec in SPECS:
        sdir = base / spec.slug
        state_path = sdir / "state.json"
        trades_path = sdir / "trades.csv"
        bal = 1000.0
        open_txt = "ว่าง"
        if state_path.is_file():
            try:
                st = json.loads(state_path.read_text(encoding="utf-8"))
                bal = float(st.get("balance_usd", 1000.0))
                pos_map = st.get("positions", {})
                if isinstance(pos_map, dict) and pos_map:
                    parts = [f"{c} {str(p.get('side','')).upper()}" for c, p in pos_map.items() if isinstance(p, dict)]
                    open_txt = "เปิด " + ", ".join(parts)
            except (OSError, ValueError, TypeError):
                pass
        closed_pnls: list[float] = []
        if trades_path.is_file():
            try:
                with trades_path.open("r", encoding="utf-8", newline="") as f:
                    for row in csv.DictReader(f):
                        ts = _parse_iso(str(row.get("closed_utc") or ""))
                        if ts is not None and ts >= since_24h:
                            try:
                                closed_pnls.append(float(row.get("net_pnl_usd") or 0.0))
                            except ValueError:
                                pass
            except OSError:
                pass
        if closed_pnls:
            wins = sum(1 for p in closed_pnls if p > 0)
            n = len(closed_pnls)
            wr_txt = f"WR {wins / n * 100:.0f}%({wins}/{n}) Net {_fmt_usd(sum(closed_pnls))}"
        else:
            wr_txt = "24ชม. ยังไม่ปิดไม้"
        short_name = spec.label.replace("Local ", "")
        lines.append(f"• {short_name}: ${bal:,.2f} | {open_txt} | {wr_txt}")
    return "\n".join(lines)


def _arena100_local_block(base: Path, now: datetime) -> str:
    """Concise overview-only summary for Local Arena 101 + $30 Challenge."""
    from autotrader.arena100_export import compute_strategy_metrics

    db_path = base / "arena100.db"
    if not db_path.is_file():
        return "Local Arena: ยังไม่พบฐานข้อมูล arena100.db"

    def _parse_iso(raw: str) -> datetime | None:
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None

    def _fmt_usd(val: float) -> str:
        return f"+${val:,.2f}" if val >= 0 else f"-${abs(val):,.2f}"

    upd_txt = "ไม่ทราบเวลา"
    stale_txt = ""
    sh_path = base / "suite_health.json"
    if sh_path.is_file():
        try:
            sh = json.loads(sh_path.read_text(encoding="utf-8"))
            upd = _parse_iso(str(sh.get("updated_utc") or ""))
            if upd:
                upd_txt = upd.astimezone(BANGKOK).strftime("%d/%m %H:%M น.")
                if (now - upd) > timedelta(minutes=15):
                    stale_txt = " [เก่ากว่า 15 นาที]"
        except (OSError, ValueError):
            pass

    with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
        leaderboard, open_rows, trade_rows = compute_strategy_metrics(conn)

    main_lb = [r for r in leaderboard if r["family"] != "L"]
    ch30_lb = [r for r in leaderboard if r["family"] == "L"]
    grad_cnt = sum(1 for r in main_lb if r["graduated"] == "PASS")
    pos_strats = sum(1 for r in main_lb if r["net_pnl_usd"] > 0)
    neg_strats = sum(1 for r in main_lb if r["net_pnl_usd"] < 0)
    tot_net_1k = sum(r["net_pnl_usd"] for r in main_lb)

    lines = [
        f"Arena 101 ($1k) | อัปเดต {upd_txt}{stale_txt}",
        f"• เปิด {len(open_rows)} ไม้ | ปิด {len(trade_rows)} ไม้ | บวก {pos_strats} / ลบ {neg_strats} | รวม {_fmt_usd(tot_net_1k)} | ผ่านเกณฑ์: {grad_cnt}",
        "• Top 5:",
    ]
    for idx, r in enumerate(main_lb[:5], 1):
        wr_s = f"{r['win_rate_pct']:.0f}%({r['wins']}/{r['closed_trades']})" if r["closed_trades"] else "-"
        lines.append(f"  {idx}. {r['sid']} {r['name']}: ${r['balance_usd']:,.2f} ({_fmt_usd(r['net_pnl_usd'])}) WR {wr_s}")

    fam_nets = sorted(
        ((fc, sum(r["net_pnl_usd"] for r in main_lb if r["family"] == fc)) for fc in ("A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K")),
        key=lambda x: x[1],
        reverse=True,
    )
    lines.append(f"• ตระกูลนำ: {fam_nets[0][0]}({_fmt_usd(fam_nets[0][1])}), {fam_nets[1][0]}({_fmt_usd(fam_nets[1][1])}) | แย่สุด: {fam_nets[-1][0]}({_fmt_usd(fam_nets[-1][1])})")

    if ch30_lb:
        lines.append("")
        lines.append("$30 Challenge (ทบต้น):")
        for r in sorted(ch30_lb, key=lambda x: x["sid"]):
            pct = (r["balance_usd"] - 30.0) / 30.0 * 100.0
            st_s = f"เปิด {r['open_positions']}" if r["open_positions"] else "ว่าง"
            wr_s = f"WR {r['win_rate_pct']:.0f}%({r['wins']}/{r['closed_trades']})" if r["closed_trades"] else "ยังไม่ปิด"
            lines.append(f"• {r['sid']} {r['name']}: ${r['balance_usd']:,.2f} ({pct:+.1f}%) | {wr_s} | {st_s}")

    return "\n".join(lines)


def _compact_legacy_local_line(base: Path, label: str, now: datetime) -> str:
    """1-line overview for Local #6/#7/#8."""
    health_path = base / "health.json"
    trades_path = base / "trades.csv"
    since_24h = now - timedelta(hours=24)
    bal_s = "N/A"
    open_s = "ว่าง"
    if health_path.is_file():
        try:
            h = json.loads(health_path.read_text(encoding="utf-8"))
            bal = h.get("balance_usd")
            if bal is not None:
                bal_s = f"${float(bal):,.2f}"
            opens = []
            for coin, info in (h.get("coins") or {}).items():
                pos = info.get("position") if isinstance(info, dict) else None
                if isinstance(pos, dict):
                    opens.append(f"{coin} {str(pos.get('side', '')).upper()}")
            if opens:
                open_s = "เปิด " + ",".join(opens)
        except (OSError, ValueError, TypeError):
            pass
    pnls: list[float] = []
    if trades_path.is_file():
        try:
            with trades_path.open("r", encoding="utf-8", newline="") as f:
                for r in csv.DictReader(f):
                    raw = str(r.get("closed_utc") or "")
                    if not raw:
                        continue
                    try:
                        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        if dt >= since_24h:
                            pnls.append(float(r.get("net_pnl_usd") or 0.0))
                    except ValueError:
                        pass
        except OSError:
            pass
    if pnls:
        w = sum(1 for p in pnls if p > 0)
        net = sum(pnls)
        net_s = f"+${net:,.2f}" if net >= 0 else f"-${abs(net):,.2f}"
        stat_s = f"24ชม. {net_s} WR {w / len(pnls) * 100:.0f}%({w}/{len(pnls)})"
    else:
        stat_s = "24ชม. ยังไม่ปิด"
    return f"• {label}: {bal_s} | {stat_s} | {open_s}"


def fast10_local_report(now: datetime) -> str:
    """Overview-only Telegram report for Local Arena 101 + $30 Challenge (falls back to #6-#8 if no Arena DB)."""
    arena_dir = ROOT / "logs" / "local_arena100"
    if (arena_dir / "arena100.db").is_file():
        return _arena100_local_block(arena_dir, now)
    header = f"ภาพรวม Local Paper | {now.astimezone(BANGKOK).strftime('%d/%m %H:%M น.')}"
    legacy_lines = [
        header,
        _compact_legacy_local_line(ROOT / "logs" / "fast10_local_paper", "#6 EMA20-5x", now),
        _compact_legacy_local_line(ROOT / "logs" / "local_paper_7", "#7 Quick-WR", now),
        _compact_legacy_local_line(ROOT / "logs" / "local_paper_8", "#8 MaxLev50", now),
    ]
    return "\n".join(legacy_lines)



def live_i05_report(now: datetime) -> str:
    """Compact hourly status report for the single live account (I05 BTC VWAP Scalp)."""
    live_dir = ROOT / "logs" / "privyn_live_i05"
    state_path = live_dir / "state.json"
    csv_path = live_dir / "trades.csv"
    header = now.astimezone(BANGKOK).strftime("Live Combo I05+J01+F01 (อีโตโย่พาซิ่ง) | %d/%m %H:%M น.")
    if not state_path.is_file():
        return f"{header}\nสถานะ: ยังไม่พบ state.json ของ Live I05"
    try:
        st = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return f"{header}\nสถานะ: อ่าน state.json ไม่สำเร็จ"
    eq = float(st.get("last_equity_usd") or 0.0)
    cycles = int(st.get("cycles") or 0)
    pos = st.get("open_position")
    pos_line = "ไม้ค้าง: 0 ไม้ (รอสัญญาณ I05 5m / J01 15m / F01 15m)"
    if isinstance(pos, dict) and pos.get("coin"):
        pos_line = (
            f"ไม้ค้าง: {pos.get('coin')} {str(pos.get('side', '')).upper()} "
            f"@ ${float(pos.get('entry_px') or 0.0):,.2f} | "
            f"${float(pos.get('size_usd') or 0.0):.2f} ({pos.get('leverage', '')}x)"
        )
    closed_cnt = 0
    wins = 0
    net_pnl = 0.0
    if csv_path.is_file():
        try:
            with csv_path.open(encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    if row.get("event") == "close" and row.get("status") in ("auto_closed", "max_hold_closed"):
                        closed_cnt += 1
                        try:
                            pnl = float(row.get("pnl_usd") or 0.0)
                            net_pnl += pnl
                            if pnl > 0:
                                wins += 1
                        except ValueError:
                            pass
        except OSError:
            pass
    wr_str = f"{(wins / closed_cnt * 100):.0f}% ({wins}/{closed_cnt})" if closed_cnt else "ยังไม่มีไม้ปิด"
    return "\n".join([
        header,
        f"Equity: ${eq:.2f} | P/L สะสม: {net_pnl:+.2f} USD | WR: {wr_str}",
        pos_line,
        f"รอบสแกน: {cycles} | Margin 80% | I05 15x / J01 10x / F01 10x | ถือสูงสุด 1 ไม้",
    ])


def report(now: datetime, scope: str = "all") -> str:
    if scope == "live-i05":
        return live_i05_report(now)
    if scope == "privyn-paper5":
        return privyn_paper5_report(now)
    if scope == "fast10-local":
        return fast10_local_report(now)
    if scope == "privyn-paper5-plus-fast10":
        return privyn_paper5_report(now) + "\n\n" + fast10_local_report(now)
    logs = ROOT / "logs"
    suite = logs / "local_strategies"
    since = now - timedelta(hours=1)
    lines = [now.astimezone(BANGKOK).strftime("สรุป Paper %d/%m เวลา %H:%M น."),
             "Local: P/L รวม | รับรู้ 1 ชม. | เปิด 1 ชม./รวม | Win rate"]
    summaries = []
    scalp_closed = []
    try:
        mm_db = read_mm_db_state(logs / "mm_leveraged_40x_fills.sqlite3", now)
        if mm_db is not None:
            mm_net, mm_status = mm_db
        else:
            mm_net = read_last_number(logs / "mm_leveraged_40x_run.log", r"Net PnL \$([+-]?\d+\.\d+)", now)
            mm_status = "processed" if mm_net is not None else "stale"
        mm = mm_summary(read_csv(logs / "mm_leveraged_40x_positions.csv"), mm_net, since)
        mm.status = mm_status
        summaries.append(mm)
    except (OSError, ValueError, KeyError, sqlite3.Error):
        lines.append("• BTC Market Maker 40x: อ่านข้อมูลไม่ได้")
    try:
        scalp_net, scalp_status = read_scalp_db_net(ROOT / "data" / "scalp_paper.db", logs / "scalp_run.log", now)
        if scalp_net is None:
            equity = read_last_number(logs / "scalp_run.log", r"Account: equity=\$(\d+\.\d+)", now)
            scalp_net = equity - 1000 if equity is not None else None
        scalp, scalp_closed = scalp_summary(read_csv(logs / "scalp_positions.csv"), scalp_net, since)
        scalp.status = scalp_status
        summaries.append(scalp)
    except (OSError, ValueError, KeyError, sqlite3.Error):
        lines.append("• Scalp Paper: อ่านข้อมูลไม่ได้")

    try:
        snapshot = json.loads((suite / "health.json").read_text())
        health = (snapshot["strategies"] if recent(snapshot["updated_utc"], now - timedelta(minutes=5))
                  else {})
    except (OSError, ValueError, KeyError):
        health = {}
    for name in STRATEGIES:
        try:
            summaries.append(local_summary(name, read_csv(suite / f"{name}.csv"), health.get(name, {}), since))
        except (OSError, ValueError, TypeError, KeyError):
            lines.append(f"• {NAMES[name]}: อ่านข้อมูลไม่ได้")
    research = logs / "research_paper"
    try:
        research_snapshot = json.loads((research / "health.json").read_text())
        research_health = (research_snapshot["strategies"]
                           if recent(research_snapshot["updated_utc"], now - timedelta(minutes=3)) else {})
    except (OSError, ValueError, KeyError):
        research_health = {}
    for name in EXTRA_STRATEGIES:
        try:
            summaries.append(local_summary(name, read_csv(research / f"{name}.csv"),
                                           research_health.get(name, {}), since))
        except (OSError, ValueError, TypeError, KeyError):
            lines.append(f"• {NAMES[name]}: อ่านข้อมูลไม่ได้")
    absorption = logs / "sell_absorption"
    try:
        status = json.loads((absorption / "health.json").read_text())
        if not recent(status["updated_utc"], now - timedelta(seconds=90)):
            status = {}
        summaries.append(local_summary("sell_absorption", read_csv(absorption / "sell_absorption.csv"),
                                       status, since))
    except (OSError, ValueError, TypeError, KeyError):
        lines.append("• BTC Sell Absorption: อ่านข้อมูลไม่ได้")
    for row in summaries:
        if row.status == "warming up":
            marker = " • กำลังสะสมข้อมูลตั้งต้น"
        elif row.status.startswith("halted:"):
            marker = f" • หยุดเปิดไม้ใหม่ ({row.status.split(':', 1)[1].strip()})"
        elif row.status == "liquidated":
            marker = " • ถูกล้างพอร์ต"
        else:
            marker = " • ข้อมูลตลาดล่าช้าหรือไม่พร้อม" if row.net is None or row.status not in ("", "processed") else ""
        lines.append(f"• {row.name}: {amounts(row.net)} | {amounts(row.realized_hour)} | "
                     f"{row.hour_entries}/{row.entries} | {row.win_rate()}{marker}")

    frequency = Counter({row.name: row.hour_entries for row in summaries if row.hour_entries})
    lines.extend(["", f"Local เปิดบ่อยสุดใน 1 ชม.: {rank(frequency)}"])
    try:
        cohorts = defaultdict(list)
        for row in read_csv(absorption / "sell_absorption_study.csv"):
            if row["status"] == "OBSERVED" and row["horizon_sec"] == "180":
                cohorts[row["cohort"]].append(float(row["net_bps"]))
        if any(cohorts.values()):
            comparison = []
            for cohort, label in (("absorption", "เข้าเงื่อนไข"), ("heavy_sell_control", "แรงขายหนักทั่วไป")):
                values = cohorts[cohort]
                comparison.append(f"{label} {sum(values) / len(values):+.1f} bps ({len(values)})"
                                  if values else f"{label} ยังไม่มีตัวอย่าง")
            lines.append("Absorption ผลสุทธิเฉลี่ยหลัง 3 นาที: " + " | ".join(comparison))
    except (OSError, ValueError, KeyError):
        lines.append("Absorption: อ่านข้อมูลเปรียบเทียบไม่ได้")

    privyn_acc: dict | None = None
    try:
        privyn_acc = privyn_account()
    except (Exception, SystemExit):
        privyn_acc = None
    privyn_closed = privyn_closed_from_account(privyn_acc) if privyn_acc is not None else []

    for label, path, closed, tol in (
        ("Scalp", logs / "scalp_decisions.jsonl", scalp_closed, 5.0),
        ("Privyn", logs / "runner_patched_paper/logs/privyn_paper_decisions.jsonl", privyn_closed, 180.0),
    ):
        try:
            parts = playbook_stats(read_jsonl(path), closed, tolerance_sec=tol)
            lines.append(f"{label} สูตรที่ถูกเรียก (สะสม): " + ("; ".join(parts) if parts else "ยังไม่มี"))
        except (OSError, ValueError, TypeError, KeyError):
            lines.append(f"{label}: อ่านประวัติสูตรไม่ได้")

    lines.append("")
    if privyn_acc is not None:
        trades = privyn_acc.get("recentTrades", [])
        recent_trades = Summary("Privyn", outcomes=[float(trade["pnlUsd"]) for trade in trades])
        agent_pnl = privyn_acc["agent"]["pnl24hUsd"]
        unrealized = sum(float(position["unrealizedPnlUsd"]) for position in privyn_acc.get("positions", []))
        lines.append(f"Privyn Paper (บัญชีบน Privyn): P/L 24 ชม. {amounts(agent_pnl)} | "
                     f"กำไรค้าง {amounts(unrealized)} | Win rate จากรายการล่าสุด {recent_trades.win_rate()}")
    else:
        lines.append("Privyn Paper: ยืนยันข้อมูลบัญชีรอบนี้ไม่ได้")
    health_issues = [item for item in check_runner_health(ROOT, now) if item["status"] != "ok"]
    if health_issues:
        lines.append("สถานะโปรเซสผิดปกติ: " + ", ".join(f"{i['runner']}={i['status']}" for i in health_issues))
    lines.append("Win rate นับเฉพาะไม้ที่ปิดครบ กลยุทธ์หลายขานับเป็นหนึ่งชุด")
    lines.append("P/L ของ Scalp/MM อ่านจากฐานข้อมูลเป็นหลัก (fallback log หากยังไม่มี DB)")
    win_context = read_win_context(logs / "win_context_analysis.json", now)
    lines.extend(["", "บริบทไม้ชนะจาก Privyn Analyst:"])
    lines.append(win_context or "ไม่มีสรุปล่าสุดจาก agent ในรอบนี้")
    return "\n".join(lines)


def telegram(token: str, method: str, params: dict) -> dict | list:
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}", data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=15, context=_ssl_context()) as response:
            payload = json.load(response)
    except (OSError, ValueError) as error:
        raise RuntimeError(f"Telegram {method} failed ({getattr(error, 'code', type(error).__name__)})") from None
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram {method} rejected the request")
    return payload["result"]


def paired_destination(token: str, state: dict) -> int | None:
    if (chat_id := state.get("chat_id")) is not None:
        return int(chat_id)
    code = state.get("pair_code")
    if not code:
        return None
    updates = telegram(token, "getUpdates", {"allowed_updates": ["message"]})
    candidates = set()
    for update in updates:
        message = update.get("message", {})
        chat = message.get("chat", {})
        sender = message.get("from", {})
        if (message.get("text") == f"/start {code}" and chat.get("type") == "private"
                and chat.get("id") is not None and sender.get("id") == chat["id"]):
            candidates.add(chat["id"])
    if len(candidates) > 1:
        raise RuntimeError("Pairing link was used in more than one private chat")
    return candidates.pop() if candidates else None


def save_destination(path: Path, state: dict) -> None:
    with atomic_text(path) as file:
        json.dump(state, file)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_mutually_exclusive_group(required=True)
    commands.add_argument("--preview", action="store_true")
    commands.add_argument("--health", action="store_true")
    commands.add_argument("--pair", action="store_true")
    commands.add_argument("--send", action="store_true")
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--destination", type=Path)
    parser.add_argument("--scope", choices=("all", "live-i05", "privyn-paper5", "fast10-local", "privyn-paper5-plus-fast10"), default="all")
    parser.add_argument("--bot-username", default=EXPECTED_BOT)
    args = parser.parse_args()
    if args.health:
        checks = check_runner_health(ROOT, datetime.now(timezone.utc))
        print(json.dumps(checks, indent=2, ensure_ascii=False))
        return 0 if all(item["status"] == "ok" for item in checks) else 1
    if args.preview:
        print(report(datetime.now(timezone.utc), scope=args.scope))
        return 0
    if not args.token_file or not args.destination:
        parser.error("--token-file and --destination are required for Telegram")
    try:
        token = args.token_file.read_text().strip()
        with args.destination.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = json.loads(args.destination.read_text())
            bot = telegram(token, "getMe", {})
            expected_bot = str(args.bot_username or EXPECTED_BOT).lstrip("@").casefold()
            if str(bot.get("username", "")).casefold() != expected_bot:
                raise RuntimeError("The token does not match the configured report bot")
            chat_id = paired_destination(token, state)
            if chat_id is None:
                print("WAITING_FOR_TELEGRAM_START")
                return 3
            if "chat_id" not in state:
                state = {"chat_id": chat_id}
                save_destination(args.destination, state)
            if args.pair:
                print("TELEGRAM_CHAT_PAIRED")
                return 0
            now = datetime.now(timezone.utc)
            slot = (now.astimezone(BANGKOK) - timedelta(minutes=35)).strftime("%Y-%m-%d %H")
            if state.get("attempted_slot") == slot:
                if state.get("sent_slot") == slot:
                    print("TELEGRAM_SLOT_ALREADY_SENT")
                    return 0
                raise RuntimeError("Delivery for this hour is uncertain; duplicate send prevented")
            message = report(now, scope=args.scope)
            if len(message) > 4096:
                raise RuntimeError("Telegram report exceeds its message limit")
            state["attempted_slot"] = slot
            save_destination(args.destination, state)
            delivery = telegram(token, "sendMessage", {"chat_id": chat_id, "text": message})
            if delivery.get("chat", {}).get("id") != chat_id or not delivery.get("message_id"):
                raise RuntimeError("Telegram did not confirm delivery to the paired chat")
            state["sent_slot"] = slot
            save_destination(args.destination, state)
            print("TELEGRAM_REPORT_SENT")
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        message = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        print(f"TELEGRAM_REPORT_ERROR: {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Export Local Arena 100 SQLite data to one unified CSV and one multi-sheet XLSX workbook."""

from __future__ import annotations

import csv
import sqlite3
from collections import defaultdict
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Sequence

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from autotrader.arena100_strategies import FAMILY_NAMES, SPECS

TRADE_CSV_FIELDS = (
    "trade_id", "sid", "family", "strategy_name", "coin", "side",
    "opened_utc", "closed_utc", "entry_price", "exit_price", "notional_usd",
    "leverage", "gross_pnl_usd", "total_cost_usd", "net_pnl_usd", "exit_reason",
)


def compute_strategy_metrics(
    conn: sqlite3.Connection,
    specs: Sequence | None = None,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Compute Leaderboard rows (100), Open Positions, and All Closed Trades from SQLite."""
    specs = tuple(SPECS if specs is None else specs)
    family_names = dict(FAMILY_NAMES)
    if any(spec.sid.startswith("SL") for spec in specs):
        family_names["T"] = "Top_10_SL_Test"
    for spec in specs:
        family = "T" if spec.sid.startswith("SL") else spec.family
        if family not in family_names:
            family_names[family] = "Top_10_SL_Test"
    conn.row_factory = sqlite3.Row
    balances = {r["sid"]: float(r["balance_usd"]) for r in conn.execute("SELECT sid, balance_usd FROM strategies")}
    open_rows = [dict(r) for r in conn.execute("SELECT * FROM open_positions ORDER BY sid, coin")]
    trade_rows = [dict(r) for r in conn.execute("SELECT * FROM trades ORDER BY closed_utc DESC, id DESC")]

    open_by_sid: dict[str, list[dict]] = defaultdict(list)
    for row in open_rows:
        open_by_sid[row["sid"]].append(row)

    trades_by_sid: dict[str, list[dict]] = defaultdict(list)
    for row in reversed(trade_rows):  # chronological for drawdown
        trades_by_sid[row["sid"]].append(row)

    spec_map = {s.sid: s for s in specs}
    leaderboard: list[dict] = []
    for spec in specs:
        sid = spec.sid
        tlist = trades_by_sid.get(sid, [])
        pnls = [float(t["net_pnl_usd"]) for t in tlist]
        closed = len(pnls)
        wins = sum(1 for p in pnls if p > 0)
        wr = (wins / closed * 100.0) if closed > 0 else 0.0
        gross_win = sum(p for p in pnls if p > 0)
        gross_loss = -sum(p for p in pnls if p < 0)
        pf = (gross_win / gross_loss) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
        net_pnl = sum(pnls)
        start_eq = float(spec.starting_equity_usd)
        bal = balances.get(sid, start_eq)

        # Max drawdown %
        eq = start_eq
        peak = start_eq
        max_dd_pct = 0.0
        for p in pnls:
            eq += p
            if eq > peak:
                peak = eq
            dd_pct = (peak - eq) / peak * 100.0 if peak > 0 else 0.0
            if dd_pct > max_dd_pct:
                max_dd_pct = dd_pct

        # Top-2 trimmed P/L (anti-luck check)
        if closed > 2:
            top2_trimmed = sum(sorted(pnls)[:-2])
        else:
            top2_trimmed = 0.0

        graduated = (
            closed >= 50
            and net_pnl > 0.0
            and pf >= 1.35
            and max_dd_pct < 15.0
            and top2_trimmed > 0.0
        )
        opens = open_by_sid.get(sid, [])
        open_desc = ", ".join(f"{o['coin']} {o['side']}" for o in opens) if opens else ""
        family = "T" if spec.sid.startswith("SL") else spec.family
        leaderboard.append({
            "sid": sid,
            "family": family,
            "family_name": family_names[family],
            "name": spec.name,
            "interval": spec.interval,
            "leverage": spec.leverage,
            "exit_mode": spec.exit_mode,
            "balance_usd": round(bal, 2),
            "net_pnl_usd": round(net_pnl, 2),
            "closed_trades": closed,
            "wins": wins,
            "win_rate_pct": round(wr, 1),
            "profit_factor": round(pf, 2),
            "max_dd_pct": round(max_dd_pct, 2),
            "top2_trimmed_pnl": round(top2_trimmed, 2),
            "graduated": "PASS" if graduated else "",
            "open_count": len(opens),
            "open_positions": open_desc,
        })

    leaderboard.sort(key=lambda r: (r["net_pnl_usd"], r["balance_usd"], r["sid"]), reverse=True)
    for idx, row in enumerate(leaderboard, 1):
        row["rank"] = idx

    # Attach readable strategy_name to open_rows & trade_rows
    for r in open_rows:
        s = spec_map.get(r["sid"])
        r["family"] = ("T" if s.sid.startswith("SL") else s.family) if s else ""
        r["strategy_name"] = s.name if s else r["sid"]
    for r in trade_rows:
        s = spec_map.get(r["sid"])
        r["family"] = ("T" if s.sid.startswith("SL") else s.family) if s else ""
        r["strategy_name"] = s.name if s else r["sid"]

    return leaderboard, open_rows, trade_rows


def _style_header(ws) -> None:
    fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    font = Font(color="FFFFFF", bold=True)
    for cell in ws[1]:
        cell.fill = fill
        cell.font = font
    ws.freeze_panes = "A2"


def export_arena_files(
    conn: sqlite3.Connection,
    base_dir: Path,
    specs: Sequence | None = None,
) -> dict:
    """Atomically write arena100_trades.csv (1 file) and arena100_report.xlsx (1 workbook, 14 sheets)."""
    specs = tuple(SPECS if specs is None else specs)
    leaderboard, open_rows, trade_rows = compute_strategy_metrics(conn, specs=specs)
    family_names = dict(FAMILY_NAMES)
    if any(spec.sid.startswith("SL") for spec in specs):
        family_names["T"] = "Top_10_SL_Test"
    for spec in specs:
        family = "T" if spec.sid.startswith("SL") else spec.family
        if family not in family_names:
            family_names[family] = "Top_10_SL_Test"

    # 1) Single unified CSV for all closed trades
    csv_path = base_dir / "arena100_trades.csv"
    with NamedTemporaryFile("w", encoding="utf-8", newline="", dir=base_dir, delete=False) as tmp_csv:
        w = csv.DictWriter(tmp_csv, fieldnames=TRADE_CSV_FIELDS)
        w.writeheader()
        for r in trade_rows:
            w.writerow({k: r.get(k, "") for k in TRADE_CSV_FIELDS})
        tmp_csv_path = Path(tmp_csv.name)
    tmp_csv_path.replace(csv_path)

    # 2) Single Excel workbook with separated sheets
    wb = Workbook()

    # Sheet 1: Leaderboard
    ws_lb = wb.active
    ws_lb.title = "Leaderboard"
    lb_headers = [
        "Rank", "ID", "Family", "Strategy", "TF", "Lev", "Exit_Mode",
        "Balance_USD", "Net_PnL_USD", "Closed", "Wins", "WR_%", "PF",
        "MaxDD_%", "Top2_Trim_PnL", "Graduated", "Open_Cnt", "Open_Positions",
    ]
    ws_lb.append(lb_headers)
    for r in leaderboard:
        ws_lb.append([
            r["rank"], r["sid"], r["family_name"], r["name"], r["interval"], r["leverage"],
            r["exit_mode"], r["balance_usd"], r["net_pnl_usd"], r["closed_trades"], r["wins"],
            r["win_rate_pct"], r["profit_factor"], r["max_dd_pct"], r["top2_trimmed_pnl"],
            r["graduated"], r["open_count"], r["open_positions"],
        ])
    _style_header(ws_lb)

    # Sheet 2: Family_Summary
    ws_fam = wb.create_sheet("Family_Summary")
    ws_fam.append([
        "Family", "Strategies", "Total_Net_PnL", "Avg_Net_PnL", "Total_Closed",
        "Avg_WR_%", "Open_Positions", "Graduated", "Best_Strategy", "Best_Net_PnL",
    ])
    fam_summary_out: list[dict] = []
    for fcode, fname in family_names.items():
        frows = [r for r in leaderboard if r["family"] == fcode]
        tot_net = round(sum(r["net_pnl_usd"] for r in frows), 2)
        avg_net = round(tot_net / len(frows), 2) if frows else 0.0
        tot_closed = sum(r["closed_trades"] for r in frows)
        tot_wins = sum(r["wins"] for r in frows)
        avg_wr = round(tot_wins / tot_closed * 100.0, 1) if tot_closed > 0 else 0.0
        tot_open = sum(r["open_count"] for r in frows)
        grad_cnt = sum(1 for r in frows if r["graduated"] == "PASS")
        best = max(frows, key=lambda r: r["net_pnl_usd"]) if frows else None
        ws_fam.append([
            fname, len(frows), tot_net, avg_net, tot_closed, avg_wr, tot_open, grad_cnt,
            f"{best['sid']} {best['name']}" if best else "", best["net_pnl_usd"] if best else 0.0,
        ])
        fam_summary_out.append({
            "family": fcode, "name": fname, "total_net_pnl": tot_net,
            "total_closed": tot_closed, "open_count": tot_open, "graduated": grad_cnt,
        })
    _style_header(ws_fam)

    # Sheet 3: Open_Positions
    ws_op = wb.create_sheet("Open_Positions")
    ws_op.append([
        "ID", "Family", "Strategy", "Coin", "Side", "Opened_UTC",
        "Entry_Px", "Notional_USD", "Leverage", "Stop_Px", "Target_Px",
        "Partial_Done", "SL_Armed", "Favorable_Px",
    ])
    for r in open_rows:
        ws_op.append([
            r["sid"], r["family"], r["strategy_name"], r["coin"], r["side"], r["opened_utc"],
            r["entry_price"], r["notional_usd"], r["leverage"], r["stop_price"],
            r["target_price"], r.get("partial_done", 0), r.get("sl_armed", 0),
            r.get("favorable_price", 0),
        ])
    _style_header(ws_op)

    # Sheet 4: All_Trades
    ws_tr = wb.create_sheet("All_Trades")
    ws_tr.append(list(TRADE_CSV_FIELDS))
    for r in trade_rows:
        ws_tr.append([r.get(k, "") for k in TRADE_CSV_FIELDS])
    _style_header(ws_tr)

    # Sheets 5..14: One dedicated sheet per Family (A..J)
    for fcode, fname in family_names.items():
        ws = wb.create_sheet(fname[:31])
        ws.append(lb_headers)
        for r in [x for x in leaderboard if x["family"] == fcode]:
            ws.append([
                r["rank"], r["sid"], r["family_name"], r["name"], r["interval"], r["leverage"],
                r["exit_mode"], r["balance_usd"], r["net_pnl_usd"], r["closed_trades"], r["wins"],
                r["win_rate_pct"], r["profit_factor"], r["max_dd_pct"], r["top2_trimmed_pnl"],
                r["graduated"], r["open_count"], r["open_positions"],
            ])
        _style_header(ws)
        ftrades = [t for t in trade_rows if t["family"] == fcode]
        if ftrades:
            ws.append([])
            ws.append(["--- Closed Trades ---"])
            ws.append(list(TRADE_CSV_FIELDS))
            for t in ftrades[:500]:
                ws.append([t.get(k, "") for k in TRADE_CSV_FIELDS])

    xlsx_path = base_dir / "arena100_report.xlsx"
    with NamedTemporaryFile("wb", dir=base_dir, delete=False, suffix=".xlsx") as tmp_xl:
        tmp_xl_path = Path(tmp_xl.name)
    wb.save(tmp_xl_path)
    tmp_xl_path.replace(xlsx_path)

    return {
        "leaderboard": leaderboard,
        "family_summary": fam_summary_out,
        "total_open": len(open_rows),
        "total_closed": len(trade_rows),
        "graduated_count": sum(1 for r in leaderboard if r["graduated"] == "PASS"),
        "csv_path": str(csv_path),
        "xlsx_path": str(xlsx_path),
    }

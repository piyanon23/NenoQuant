"""Interactive Terminal UI (TUI) for privyn-trad.

Arrow-key navigable monitor, strategy preset switcher, parameter editor & MCP configurator:
  - Tab / 1-3 : Switch tabs ([1] Monitor, [2] Presets & Params, [3] MCP Settings)
  - ↑ / ↓     : Move selection cursor
  - ← / →     : Adjust numeric/toggle parameters (or switch tabs on Monitor)
  - Enter     : Activate selected preset / toggle option / edit MCP text field
  - Esc       : Cancel inline edit
  - q         : Quit

Usage:
    python3 -m autotrader.tui
    python3 -m autotrader.tui --once
    python3 -m autotrader.tui --list-presets
    python3 -m autotrader.tui --set-preset live_combo_v1
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import select
import sqlite3
import subprocess
import sys
import termios
import time
import tty
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from rich import box
from rich.console import Console
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from autotrader.live_settings import (
    SETTINGS_PATH,
    ensure_settings_file,
    get_active_preset,
    get_mcp_config,
    load_settings,
    set_active_preset,
    update_mcp_field,
    update_preset_field,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LIVE_DIR = PROJECT_ROOT / "logs" / "privyn_live_i05"
LIVE_STATE_PATH = LIVE_DIR / "state.json"
LIVE_TRADES_PATH = LIVE_DIR / "trades.csv"
ARENA_DB_PATH = PROJECT_ROOT / "logs" / "local_arena100" / "arena100.db"

BKK_TZ = timezone(timedelta(hours=7))

WATCHED_PROCESSES = [
    ("LIVE", "autotrader.privyn_live_i05"),
    ("ARENA", "autotrader.local_arena100"),
    ("TG", "autotrader.telegram_hourly_daemon"),
]

HIGHLIGHT_SIDS = ("I05", "J01", "F01", "B05", "SL01", "SL03", "SL05")
TABS = ("8-Bit Live", "Arena", "Presets & Params", "MCP Settings")
ALL_LIVE_STRATS = ("I05", "J01", "F01", "B05")
MCP_FIELDS = (
    ("url", "MCP Endpoint URL"),
    ("agent_name", "Privyn Agent Name"),
    ("mode", "Account Mode (real / paper)"),
    ("token_source", "Token Source (vault:... or env:...)"),
)


def _fmt_bkk(iso_str: str | None) -> str:
    if not iso_str:
        return "-"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return dt.astimezone(BKK_TZ).strftime("%m-%d %H:%M")
    except Exception:
        return str(iso_str)[:16]


def _age_str(iso_str: str | None) -> str:
    if not iso_str:
        return "-"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        sec = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
        if sec < 60:
            return f"{sec}s ago"
        if sec < 3600:
            return f"{sec // 60}m ago"
        return f"{sec // 3600}h {(sec % 3600) // 60}m ago"
    except Exception:
        return "-"


def check_processes() -> list[tuple[str, bool]]:
    try:
        out = subprocess.check_output(["ps", "-ax", "-o", "command="], text=True, timeout=2)
    except Exception:
        out = ""
    lines = out.splitlines()
    return [
        (label, any(pattern in line and "grep" not in line for line in lines))
        for label, pattern in WATCHED_PROCESSES
    ]


def load_live_state() -> dict[str, Any]:
    if not LIVE_STATE_PATH.exists():
        return {}
    try:
        return json.loads(LIVE_STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def load_live_events(limit: int = 8) -> list[dict[str, str]]:
    if not LIVE_TRADES_PATH.exists():
        return []
    try:
        with LIVE_TRADES_PATH.open("r", encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        return rows[-limit:][::-1]
    except Exception:
        return []


def load_arena_snapshot() -> dict[str, Any]:
    if not ARENA_DB_PATH.exists():
        return {"rows": [], "open_count": 0, "total_trades": 0}
    try:
        conn = sqlite3.connect(f"file:{ARENA_DB_PATH}?mode=ro", uri=True, timeout=1.5)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        trade_stats: dict[str, tuple[int, int, float]] = {}
        for r in cur.execute(
            """
            SELECT sid,
                   COUNT(*) AS n,
                   SUM(CASE WHEN net_pnl_usd > 0 THEN 1 ELSE 0 END) AS wins,
                   COALESCE(SUM(net_pnl_usd), 0.0) AS net_pnl
            FROM trades
            GROUP BY sid
            """
        ):
            trade_stats[r["sid"]] = (int(r["n"]), int(r["wins"] or 0), float(r["net_pnl"]))

        open_by_sid: dict[str, int] = {}
        total_open = 0
        for r in cur.execute("SELECT sid, COUNT(*) AS n FROM open_positions GROUP BY sid"):
            cnt = int(r["n"])
            open_by_sid[r["sid"]] = cnt
            total_open += cnt

        total_trades = int(cur.execute("SELECT COUNT(*) FROM trades").fetchone()[0])

        all_strats = [
            dict(r)
            for r in cur.execute(
                "SELECT sid, name, balance_usd FROM strategies ORDER BY balance_usd DESC"
            )
        ]
        conn.close()

        by_sid = {s["sid"]: s for s in all_strats}
        selected_sids: list[str] = []
        for sid in HIGHLIGHT_SIDS:
            if sid in by_sid:
                selected_sids.append(sid)
        for s in all_strats[:5]:
            if s["sid"] not in selected_sids:
                selected_sids.append(s["sid"])

        rows = []
        for sid in selected_sids:
            s = by_sid[sid]
            n, wins, net_pnl = trade_stats.get(sid, (0, 0, 0.0))
            win_pct = (wins / n * 100.0) if n > 0 else 0.0
            rows.append(
                {
                    "sid": sid,
                    "name": s["name"],
                    "balance": float(s["balance_usd"]),
                    "net_pnl": net_pnl,
                    "trades": n,
                    "wins": wins,
                    "win_pct": win_pct,
                    "open": open_by_sid.get(sid, 0),
                    "is_live": sid in ALL_LIVE_STRATS,
                }
            )
        return {"rows": rows, "open_count": total_open, "total_trades": total_trades}
    except Exception as exc:
        return {"rows": [], "open_count": 0, "total_trades": 0, "error": str(exc)}


def build_header(procs: list[tuple[str, bool]], active_tab: int) -> Panel:
    now_bkk = datetime.now(BKK_TZ).strftime("%H:%M:%S ICT")
    line = Text()
    line.append("PRIVYN-TRAD ", style="bold cyan")
    for idx, tab_name in enumerate(TABS):
        if idx == active_tab:
            line.append(f" [{idx+1}] {tab_name} ", style="bold black on cyan")
        else:
            line.append(f" [{idx+1}] {tab_name} ", style="dim")
        line.append(" ")
    line.append(" | ", style="dim")
    for label, alive in procs:
        if alive:
            line.append(f" ● {label} ", style="bold black on green")
        else:
            line.append(f" ○ {label} ", style="bold white on red")
        line.append(" ")
    line.append(f" {now_bkk}", style="dim")
    return Panel(line, box=box.ROUNDED, border_style="cyan", padding=(0, 1))


def build_live_panel(state: dict[str, Any]) -> Panel:
    preset_id, preset = get_active_preset()
    mcp = get_mcp_config()
    preset_strats = "+".join(preset.get("strategies") or list(ALL_LIVE_STRATS))
    margin_pct = int(round(float(preset.get("margin_fraction", 0.80)) * 100))
    cd_min = int(round(float(preset.get("cooldown_seconds", 900)) / 60))
    cd_mode = "loss-only" if preset.get("cooldown_loss_only", True) else "always"

    grid = Table.grid(expand=True, padding=(0, 1))
    grid.add_column(style="dim", width=12)
    grid.add_column()

    eq = state.get("last_equity_usd")
    eq_str = f"${eq:,.2f}" if isinstance(eq, (int, float)) else "-"
    cycles = state.get("cycles", 0)
    poll_iso = state.get("last_poll_utc")
    pos = state.get("open_position")

    grid.add_row("Equity:", Text(eq_str, style="bold green"))
    grid.add_row("Preset:", Text(f"{preset_id} ({preset_strats})", style="bold cyan"))
    grid.add_row("Risk:", Text(f"Margin {margin_pct}% | CD {cd_min}m ({cd_mode})"))
    grid.add_row("MCP:", Text(f"{mcp.get('agent_name')} [{mcp.get('mode')}]", style="dim"))
    grid.add_row("Last Poll:", Text(f"{_fmt_bkk(poll_iso)} ({_age_str(poll_iso)}) | #{cycles:,}"))

    grid.add_row("", "")
    if isinstance(pos, dict) and pos:
        coin = pos.get("coin", "?")
        side = str(pos.get("side", "?")).upper()
        side_style = "bold green" if side == "LONG" else "bold red"
        lev = pos.get("leverage", "?")
        size_usd = pos.get("size_usd")
        entry_px = pos.get("entry_px")
        grid.add_row("Position:", Text(f"{coin} {side} ({lev}x)", style=side_style))
        if isinstance(size_usd, (int, float)) and isinstance(entry_px, (int, float)):
            grid.add_row("Size/Entry:", Text(f"${size_usd:,.2f} @ ${entry_px:,.4f}"))
    else:
        grid.add_row("Position:", Text(f"FLAT — Scanning {preset_strats}", style="bold yellow"))

    return Panel(
        grid,
        title=f"[bold green]Real Money ({mcp.get('agent_name')})[/bold green]",
        border_style="green",
        box=box.ROUNDED,
    )


def build_events_panel(events: list[dict[str, str]], state: dict[str, Any] | None = None) -> Panel:
    tbl = Table(box=box.SIMPLE_HEAD, expand=True, padding=(0, 1))
    tbl.add_column("Time", style="dim", width=11)
    tbl.add_column("Type", width=8)
    tbl.add_column("Detail", overflow="fold")

    combined: list[tuple[str, str, str, str]] = []
    for item in (state or {}).get("recent_activity") or []:
        ts = str(item.get("ts") or "")
        msg = str(item.get("msg") or "")
        tag = "SIGNAL" if "SIGNAL" in msg else ("SCAN" if "Scan " in msg else "LIVE")
        style = "bold green" if tag == "SIGNAL" else ("cyan" if tag == "SCAN" else "dim white")
        combined.append((ts, tag, style, msg))

    for ev in events:
        ts = str(ev.get("timestamp_utc") or "")
        etype = (ev.get("event") or "").strip().upper() or "EVENT"
        style = {
            "OPEN": "bold cyan",
            "CLOSE": "bold green",
            "PROTECT": "blue",
            "ERROR": "yellow",
        }.get(etype, "white")
        coin = ev.get("coin") or ""
        side = ev.get("side") or ""
        eq = ev.get("equity_usd") or ""
        reason = (ev.get("reason") or ev.get("status") or "").strip()
        parts = [p for p in [f"{coin} {side}".strip(), f"Eq ${eq}" if eq else "", reason] if p]
        detail = " | ".join(parts)
        if len(detail) > 64:
            detail = detail[:61] + "..."
        combined.append((ts, etype, style, detail))

    combined.sort(key=lambda x: x[0], reverse=True)
    for ts, tag, style, detail in combined[:10]:
        tbl.add_row(_fmt_bkk(ts), Text(tag, style=style), detail)

    return Panel(
        tbl,
        title="[bold cyan]Live Action Feed (Scans + Trades)[/bold cyan]",
        border_style="cyan",
        box=box.ROUNDED,
    )


def build_arena_panel(arena: dict[str, Any]) -> Panel:
    tbl = Table(box=box.SIMPLE_HEAD, expand=True, padding=(0, 1))
    tbl.add_column("SID", width=6)
    tbl.add_column("Strategy", overflow="ellipsis")
    tbl.add_column("Balance", justify="right", width=10)
    tbl.add_column("Net PnL", justify="right", width=10)
    tbl.add_column("Trades", justify="right", width=7)
    tbl.add_column("Win%", justify="right", width=7)
    tbl.add_column("Open", justify="right", width=5)

    for r in arena.get("rows", []):
        sid_style = "bold cyan" if r["is_live"] else "white"
        pnl = r["net_pnl"]
        pnl_style = "green" if pnl > 0 else ("red" if pnl < 0 else "dim")
        tbl.add_row(
            Text(r["sid"], style=sid_style),
            r["name"],
            f"${r['balance']:,.2f}",
            Text(f"{pnl:+,.2f}", style=pnl_style),
            str(r["trades"]),
            f"{r['win_pct']:.0f}%" if r["trades"] > 0 else "-",
            str(r["open"]) if r["open"] > 0 else "-",
        )

    subtitle = (
        f"Total closed: {arena.get('total_trades', 0)} | "
        f"Open positions: {arena.get('open_count', 0)}"
    )
    if arena.get("error"):
        subtitle = f"DB read error: {arena['error']}"

    return Panel(
        tbl,
        title="[bold magenta]Local Arena (Live Trio + SL Clones + Top 5)[/bold magenta]",
        subtitle=f"[dim]{subtitle}[/dim]",
        border_style="magenta",
        box=box.ROUNDED,
    )


def _preset_menu_items() -> list[tuple[str, str]]:
    """Return ordered selectable rows for Tab 2: presets + editable params of active preset."""
    data = load_settings()
    items: list[tuple[str, str]] = []
    for pid in (data.get("presets") or {}).keys():
        items.append(("preset", pid))
    items.extend(
        [
            ("param", "margin_fraction"),
            ("param", "cooldown_seconds"),
            ("param", "cooldown_loss_only"),
            ("param", "poll_seconds"),
            ("strat", "I05"),
            ("strat", "J01"),
            ("strat", "F01"),
            ("strat", "B05"),
        ]
    )
    return items


def build_presets_and_params_panel(cursor: int) -> Panel:
    data = load_settings()
    active_id = data.get("active_preset", "live_combo_v1")
    presets = data.get("presets", {})
    active_cfg = presets.get(active_id, {})
    items = _preset_menu_items()
    cursor = max(0, min(cursor, len(items) - 1))

    tbl = Table(box=box.SIMPLE_HEAD, expand=True, padding=(0, 1))
    tbl.add_column("", width=2)
    tbl.add_column("Section / Item", width=24)
    tbl.add_column("Value", width=22)
    tbl.add_column("Hint / Description", overflow="fold")

    for idx, (kind, key) in enumerate(items):
        sel = idx == cursor
        ptr = "▶" if sel else " "
        row_style = "bold black on yellow" if sel else ""

        if kind == "preset":
            cfg = presets[key]
            is_active = key == active_id
            star = "★ " if is_active else "  "
            strats = "+".join(cfg.get("strategies") or [])
            margin = f"{int(round(float(cfg.get('margin_fraction', 0.8)) * 100))}%"
            cd = f"{int(round(float(cfg.get('cooldown_seconds', 900)) / 60))}m"
            tbl.add_row(
                ptr,
                f"{star}{key}",
                f"{strats} | {margin} | {cd}",
                str(cfg.get("name") or ""),
                style=row_style or ("bold green" if is_active else ""),
            )
        elif kind == "param":
            if key == "margin_fraction":
                val = f"{int(round(float(active_cfg.get(key, 0.8)) * 100))}%"
                hint = "← / → adjust ±5% (10%–90%)"
            elif key == "cooldown_seconds":
                val = f"{int(round(float(active_cfg.get(key, 900)) / 60))} min"
                hint = "← / → adjust ±5 min (0–120m)"
            elif key == "cooldown_loss_only":
                val = "ON (loss only)" if active_cfg.get(key, True) else "OFF (every trade)"
                hint = "← / → / Enter toggle"
            else:
                val = f"{int(active_cfg.get(key, 30))} sec"
                hint = "← / → adjust ±5s (10–120s)"
            tbl.add_row(ptr, f"  Param: {key}", val, hint, style=row_style or "cyan")
        else:
            enabled = key in (active_cfg.get("strategies") or [])
            val = "ENABLED" if enabled else "DISABLED"
            tbl.add_row(
                ptr,
                f"  Strategy: {key}",
                val,
                "← / → / Enter toggle ON/OFF in active preset",
                style=row_style or ("green" if enabled else "dim"),
            )

    return Panel(
        tbl,
        title=f"[bold yellow]Presets & Parameters (Active: {active_id})[/bold yellow]",
        subtitle="[dim]↑/↓ select | Enter activate preset | ←/→ adjust value | saved to config/live_settings.json[/dim]",
        border_style="yellow",
        box=box.ROUNDED,
    )


def build_mcp_panel(cursor: int, editing: bool, edit_buf: str) -> Panel:
    mcp = get_mcp_config()
    cursor = max(0, min(cursor, len(MCP_FIELDS) - 1))

    tbl = Table(box=box.SIMPLE_HEAD, expand=True, padding=(0, 1))
    tbl.add_column("", width=2)
    tbl.add_column("MCP Setting", width=26)
    tbl.add_column("Current Value", overflow="fold")

    for idx, (field, label) in enumerate(MCP_FIELDS):
        sel = idx == cursor
        ptr = "▶" if sel else " "
        val = str(mcp.get(field, ""))
        if sel and editing:
            val_display = Text(f"{edit_buf}▌", style="bold black on cyan")
            row_style = "bold white"
        else:
            val_display = Text(val, style="bold black on yellow" if sel else "white")
            row_style = "bold black on yellow" if sel else ""
        tbl.add_row(ptr, label, val_display, style=row_style)

    subtitle = (
        "Typing... Press Enter to SAVE, Esc to CANCEL"
        if editing
        else "↑/↓ select field | Enter to edit value | saved to config/live_settings.json"
    )
    return Panel(
        tbl,
        title="[bold cyan]MCP Configuration (config/live_settings.json)[/bold cyan]",
        subtitle=f"[bold cyan]{subtitle}[/bold cyan]",
        border_style="cyan",
        box=box.ROUNDED,
    )


def build_footer(active_tab: int, editing: bool, status_msg: str = "") -> Panel:
    txt = Text()
    if editing:
        txt.append(" [Enter] ", style="bold black on green")
        txt.append(" Save   ", style="white")
        txt.append(" [Esc] ", style="bold white on red")
        txt.append(" Cancel", style="white")
    else:
        txt.append(" [Tab / 1-4] ", style="bold black on cyan")
        txt.append(" Switch Tab   ", style="white")
        txt.append(" [↑/↓] ", style="bold black on yellow")
        txt.append(" Move   ", style="white")
        if active_tab == 2:
            txt.append(" [←/→/Enter] ", style="bold black on green")
            txt.append(" Edit/Select   ", style="white")
        elif active_tab == 3:
            txt.append(" [Enter] ", style="bold black on green")
            txt.append(" Edit Field   ", style="white")
        txt.append(" [q] ", style="bold white on red")
        txt.append(" Quit", style="white")
    if status_msg:
        txt.append(f"   |   {status_msg}", style="bold green")
    return Panel(txt, box=box.ROUNDED, border_style="dim", padding=(0, 1))


def _pixel_bot_card(
    name: str,
    role: str,
    color: str,
    status_text: str,
    status_style: str,
    frame: int,
    active_trade: bool = False,
) -> Panel:
    """Render a 2-frame animated 8-bit Unicode pixel-art bot sprite."""
    if active_trade:
        # Battle / Holding position pose (arms up!)
        art_frames = [
            [
                "  ▄▄▄▄▄  ",
                "▀█■███■█▀",
                " ███████ ",
                "  █▀ ▀█  ",
            ],
            [
                "▀ ▄▄▄▄▄ ▀",
                " █■███■█ ",
                " ███████ ",
                " ▄█   █▄ ",
            ],
        ]
    else:
        # Idle / Scanning bounce pose
        art_frames = [
            [
                "  ▄▄▄▄▄  ",
                " █■███■█ ",
                " ███████ ",
                "  █   █  ",
            ],
            [
                "         ",
                "  ▄▄▄▄▄  ",
                " █■███■█ ",
                " ▀█▀▀▀█▀ ",
            ],
        ]

    lines = art_frames[frame % 2]
    body = Text(justify="center")
    for ln in lines:
        body.append(ln + "\n", style=f"bold {color}")
    body.append(f"{name}\n", style="bold white")
    body.append(f"{role}\n", style="dim")
    body.append(f"[ {status_text} ]", style=status_style)
    border = "bold yellow" if active_trade else color
    return Panel(body, box=box.SQUARE, border_style=border, padding=(0, 1))


def build_8bit_squad_panel(state: dict[str, Any], frame: int) -> Panel:
    preset_id, preset = get_active_preset()
    enabled = set(preset.get("strategies") or list(ALL_LIVE_STRATS))
    pos = state.get("open_position")
    holding_sid = ""
    holding_label = ""
    if isinstance(pos, dict) and pos:
        holding_sid = str(pos.get("strategy_id") or "")
        coin = pos.get("coin", "?")
        side = str(pos.get("side", "")).upper()
        holding_label = f"IN {coin} {side}!"

    now_bkk = datetime.now(BKK_TZ)
    next_5m = ((now_bkk.minute // 5) + 1) * 5
    next_5m_str = f"{(now_bkk.hour + next_5m // 60) % 24:02d}:{next_5m % 60:02d}"
    next_15m = ((now_bkk.minute // 15) + 1) * 15
    next_15m_str = f"{(now_bkk.hour + next_15m // 60) % 24:02d}:{next_15m % 60:02d}"

    def _bot_status(sid: str, next_bar: str) -> tuple[str, str, bool]:
        if sid not in enabled:
            return ("OFF", "dim", False)
        if holding_sid == sid:
            return (holding_label, "bold black on yellow", True)
        if holding_sid:
            return ("WAIT 1-POS", "dim yellow", False)
        return (f"SCAN {next_bar}", "bold green", False)

    s_i05, st_i05, tr_i05 = _bot_status("I05", next_5m_str)
    s_j01, st_j01, tr_j01 = _bot_status("J01", next_15m_str)
    s_f01, st_f01, tr_f01 = _bot_status("F01", next_15m_str)
    s_b05, st_b05, tr_b05 = _bot_status("B05", next_15m_str)

    grid = Table.grid(expand=True, padding=(0, 1))
    grid.add_column(ratio=1)
    grid.add_column(ratio=1)
    grid.add_column(ratio=1)
    grid.add_column(ratio=1)
    grid.add_row(
        _pixel_bot_card("I05 SCOUT", "BTC 5m • 15x", "cyan", s_i05, st_i05, frame, tr_i05),
        _pixel_bot_card("J01 KNIGHT", "10c 15m • 10x", "green", s_j01, st_j01, frame + 1, tr_j01),
        _pixel_bot_card("F01 MAGE", "10c 15m • 10x", "magenta", s_f01, st_f01, frame, tr_f01),
        _pixel_bot_card("B05 ROGUE", "Basis 15m • 10x", "yellow", s_b05, st_b05, frame + 1, tr_b05),
    )

    dots = "." * ((frame % 3) + 1)
    title_status = f"HOLDING {holding_label}" if holding_sid else f"SCANNING{dots:<3}"
    return Panel(
        grid,
        title=f"[bold green]👾 8-BIT REAL MONEY SQUAD — {title_status}[/bold green]",
        subtitle=f"[dim]Preset: {preset_id} | 1 Position Max | Press [2] Arena [3] Presets [4] MCP[/dim]",
        border_style="green",
        box=box.DOUBLE,
    )


def build_layout(
    active_tab: int = 0,
    cursor: int = 0,
    editing: bool = False,
    edit_buf: str = "",
    status_msg: str = "",
    frame: int = 0,
) -> Layout:
    procs = check_processes()
    layout = Layout()
    layout.split_column(
        Layout(name="header", size=3),
        Layout(name="body", ratio=1),
        Layout(name="footer", size=3),
    )
    layout["header"].update(build_header(procs, active_tab))

    if active_tab == 0:
        state = load_live_state()
        body = Layout()
        body.split_column(Layout(name="squad", size=11), Layout(name="bottom", ratio=1))
        body["bottom"].split_row(Layout(name="live", ratio=4), Layout(name="events", ratio=6))
        body["squad"].update(build_8bit_squad_panel(state, frame))
        body["live"].update(build_live_panel(state))
        body["events"].update(build_events_panel(load_live_events(limit=8), state))
        layout["body"].update(body)
    elif active_tab == 1:
        layout["body"].update(build_arena_panel(load_arena_snapshot()))
    elif active_tab == 2:
        layout["body"].update(build_presets_and_params_panel(cursor))
    else:
        layout["body"].update(build_mcp_panel(cursor, editing, edit_buf))

    layout["footer"].update(build_footer(active_tab, editing, status_msg))
    return layout


def _read_key(timeout: float) -> str | None:
    """Read a single key or ANSI arrow escape sequence without blocking."""
    if not sys.stdin.isatty():
        time.sleep(timeout)
        return None
    fd = sys.stdin.fileno()
    rlist, _, _ = select.select([fd], [], [], timeout)
    if not rlist:
        return None
    ch = os.read(fd, 1).decode("utf-8", errors="ignore")
    if ch == "\x1b":
        # Check for escape sequence (arrow keys: \x1b[A, \x1b[B, \x1b[C, \x1b[D)
        r2, _, _ = select.select([fd], [], [], 0.03)
        if not r2:
            return "ESC"
        seq = os.read(fd, 2).decode("utf-8", errors="ignore")
        return {
            "[A": "UP",
            "[B": "DOWN",
            "[C": "RIGHT",
            "[D": "LEFT",
        }.get(seq, "ESC")
    if ch in ("\r", "\n"):
        return "ENTER"
    if ch == "\t":
        return "TAB"
    if ch in ("\x7f", "\x08"):
        return "BACKSPACE"
    return ch


def _adjust_preset_item(kind: str, key: str, delta: int) -> str:
    active_id, cfg = get_active_preset()
    if kind == "preset":
        if delta == 0:
            set_active_preset(key)
            return f"Activated preset '{key}'"
        return ""
    if kind == "param":
        if key == "margin_fraction":
            cur = float(cfg.get(key, 0.80))
            nxt = round(max(0.10, min(0.90, cur + delta * 0.05)), 2)
            update_preset_field(active_id, key, nxt)
            return f"margin_fraction -> {int(nxt * 100)}%"
        if key == "cooldown_seconds":
            cur = int(cfg.get(key, 900))
            nxt = max(0, min(7200, cur + delta * 300))
            update_preset_field(active_id, key, nxt)
            return f"cooldown_seconds -> {nxt // 60}m"
        if key == "cooldown_loss_only":
            nxt = not bool(cfg.get(key, True))
            update_preset_field(active_id, key, nxt)
            return f"cooldown_loss_only -> {nxt}"
        if key == "poll_seconds":
            cur = int(cfg.get(key, 30))
            nxt = max(10, min(120, cur + delta * 5))
            update_preset_field(active_id, key, nxt)
            return f"poll_seconds -> {nxt}s"
    if kind == "strat":
        strats = list(cfg.get("strategies") or [])
        if key in strats:
            if len(strats) > 1:
                strats.remove(key)
            else:
                return "Keep at least 1 strategy enabled"
        else:
            strats.append(key)
        ordered = [s for s in ALL_LIVE_STRATS if s in strats]
        update_preset_field(active_id, "strategies", ordered)
        return f"strategies -> {'+'.join(ordered)}"
    return ""


def main() -> None:
    ensure_settings_file()
    parser = argparse.ArgumentParser(description="Interactive TUI for privyn-trad")
    parser.add_argument("--once", action="store_true", help="Render once and exit")
    parser.add_argument("--list-presets", action="store_true", help="List available strategy presets")
    parser.add_argument("--set-preset", type=str, default=None, help="Switch active strategy preset by ID")
    parser.add_argument("--interval", type=float, default=2.0, help="Refresh interval in seconds")
    args = parser.parse_args()

    console = Console()

    if args.list_presets:
        console.print(build_presets_and_params_panel(0))
        return

    if args.set_preset:
        try:
            chosen = set_active_preset(args.set_preset)
            console.print(
                f"[bold green]Switched active preset to '{args.set_preset}'[/bold green] "
                f"({chosen.get('name')})"
            )
        except KeyError as exc:
            console.print(f"[bold red]{exc}[/bold red]")
            sys.exit(1)
        return

    if args.once:
        console.print(build_layout(active_tab=0))
        return

    active_tab = 0
    cursor = 0
    editing = False
    edit_buf = ""
    status_msg = ""
    frame = 0

    is_tty = sys.stdin.isatty()
    old_settings = termios.tcgetattr(sys.stdin) if is_tty else None
    try:
        if is_tty:
            tty.setcbreak(sys.stdin.fileno())
        with Live(
            build_layout(active_tab, cursor, editing, edit_buf, status_msg, frame),
            console=console,
            refresh_per_second=6,
            screen=True,
        ) as live:
            last_refresh = time.monotonic()
            last_anim = time.monotonic()
            while True:
                key = _read_key(0.15)
                if key:
                    if editing:
                        if key == "ESC":
                            editing = False
                            edit_buf = ""
                            status_msg = "Cancelled"
                        elif key == "ENTER":
                            field, _ = MCP_FIELDS[cursor]
                            update_mcp_field(field, edit_buf.strip())
                            editing = False
                            status_msg = f"Saved MCP {field}"
                        elif key == "BACKSPACE":
                            edit_buf = edit_buf[:-1]
                        elif len(key) == 1 and key.isprintable():
                            edit_buf += key
                    else:
                        if key.lower() == "q":
                            break
                        elif key == "TAB":
                            active_tab = (active_tab + 1) % len(TABS)
                            cursor = 0
                            status_msg = ""
                        elif key in ("1", "2", "3", "4"):
                            active_tab = int(key) - 1
                            cursor = 0
                            status_msg = ""
                        elif active_tab in (0, 1):
                            if key == "RIGHT":
                                active_tab = (active_tab + 1) % len(TABS)
                                cursor = 0
                            elif key == "LEFT":
                                active_tab = (active_tab - 1) % len(TABS)
                                cursor = 0
                        elif active_tab == 2:
                            items = _preset_menu_items()
                            if key == "UP":
                                cursor = (cursor - 1) % len(items)
                            elif key == "DOWN":
                                cursor = (cursor + 1) % len(items)
                            elif key == "ENTER":
                                kind, k = items[cursor]
                                status_msg = _adjust_preset_item(kind, k, 0)
                            elif key == "LEFT":
                                kind, k = items[cursor]
                                status_msg = _adjust_preset_item(kind, k, -1)
                            elif key == "RIGHT":
                                kind, k = items[cursor]
                                status_msg = _adjust_preset_item(kind, k, 1)
                        elif active_tab == 3:
                            if key == "UP":
                                cursor = (cursor - 1) % len(MCP_FIELDS)
                            elif key == "DOWN":
                                cursor = (cursor + 1) % len(MCP_FIELDS)
                            elif key == "ENTER":
                                field, _ = MCP_FIELDS[cursor]
                                edit_buf = str(get_mcp_config().get(field, ""))
                                editing = True
                                status_msg = ""

                    live.update(build_layout(active_tab, cursor, editing, edit_buf, status_msg, frame))
                    last_refresh = time.monotonic()
                    continue

                now = time.monotonic()
                if active_tab == 0 and (now - last_anim >= 0.65):
                    frame += 1
                    last_anim = now
                    live.update(build_layout(active_tab, cursor, editing, edit_buf, status_msg, frame))
                elif now - last_refresh >= max(0.5, args.interval):
                    live.update(build_layout(active_tab, cursor, editing, edit_buf, status_msg, frame))
                    last_refresh = now
    except KeyboardInterrupt:
        pass
    finally:
        if is_tty and old_settings is not None:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old_settings)


if __name__ == "__main__":
    main()

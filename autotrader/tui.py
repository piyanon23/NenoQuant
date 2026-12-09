"""Interactive Rich Terminal UI (TUI) & Settings Setup for Privyn Auto-Trader.

Launch with:
    python3 -m autotrader
    python3 -m autotrader.tui
    python3 -m autotrader.tui --snapshot   # print dashboard once and exit
"""
from __future__ import annotations

import argparse
import os
import select
import shutil
import sys
import termios
import time
import tty
from pathlib import Path
from typing import Any

import yaml
from rich import box
from rich.columns import Columns
from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.prompt import Confirm, FloatPrompt, IntPrompt, Prompt
from rich.table import Table
from rich.text import Text

from autotrader.hyperliquid_client import HyperliquidDirectClient
from autotrader.mcp_client import _load_dotenv
from autotrader.mm_paper import MarketMakerConfig, recent_fills, run_market_maker
from autotrader.notifier import send_telegram
from autotrader.paper_broker import PaperPortfolio
from autotrader.runner import _build_mock_client, run_cycle
from autotrader.schemas import AutotraderConfig, RegimeSnapshot, load_config
from autotrader.storage import DecisionStore

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "autotrader" / "config.yaml"
DEFAULT_ENV_PATH = REPO_ROOT / ".env"

LLM_PRESETS: dict[str, tuple[str, str, str]] = {
    "codex_cli": ("gpt-6.2-sol", "gpt-6.2-sol", ""),
    "openai": ("gpt-4o-mini", "gpt-4o", "OPENAI_API_KEY"),
    "google_genai": ("gemini-2.5-flash", "gemini-2.5-pro", "GEMINI_API_KEY"),
    "anthropic": ("claude-3-5-haiku-latest", "claude-sonnet-4-20250514", "ANTHROPIC_API_KEY"),
    "deepseek": ("deepseek-chat", "deepseek-reasoner", "DEEPSEEK_API_KEY"),
    "ollama": ("qwen2.5:14b", "qwen2.5:32b", ""),
}

RISK_PRESETS: dict[str, dict[str, Any]] = {
    "conservative": {
        "rule_min_score": 78.0,
        "risk": {
            "profile": "conservative",
            "max_leverage_cap": 5,
            "margin_allocation_pct": 0.20,
            "max_open_positions": 2,
            "min_confidence": 0.75,
            "min_rr_ratio": 2.5,
            "breakeven_trigger_roe_pct": 20.0,
        },
        "screener": {
            "whitelist_coins": ["BTC", "ETH", "SOL", "HYPE", "XRP"],
            "min_volume_24h_usdm": 30.0,
            "min_screener_score": 70.0,
        },
    },
    "balanced": {
        "rule_min_score": 74.0,
        "risk": {
            "profile": "balanced",
            "max_leverage_cap": 10,
            "margin_allocation_pct": 0.25,
            "max_open_positions": 2,
            "min_confidence": 0.70,
            "min_rr_ratio": 2.2,
            "breakeven_trigger_roe_pct": 25.0,
        },
        "screener": {
            "whitelist_coins": ["BTC", "ETH", "SOL", "HYPE", "DOGE", "XRP", "SUI", "AVAX", "LINK", "NEAR"],
            "min_volume_24h_usdm": 10.0,
            "min_screener_score": 62.0,
        },
    },
    "aggressive": {
        "rule_min_score": 70.0,
        "risk": {
            "profile": "aggressive",
            "max_leverage_cap": 40,
            "margin_allocation_pct": 0.88,
            "max_open_positions": 1,
            "min_confidence": 0.72,
            "min_rr_ratio": 2.5,
            "breakeven_trigger_roe_pct": 30.0,
        },
        "screener": {
            "whitelist_coins": [],
            "min_volume_24h_usdm": 5.0,
            "min_screener_score": 60.0,
        },
    },
}

I18N: dict[str, dict[str, str]] = {
    "en": {
        "panel_risk": "Risk & Sizing",
        "panel_brain": "Brain & Screener",
        "panel_status": "Status & Stats",
        "panel_control": "Control Center",
        "recent_title": "Recent Decisions (last {limit})",
        "no_records": "No records yet. Run a Dry-Run cycle first.",
        "col_time": "Time (UTC)",
        "col_mode": "Mode",
        "col_coin": "Coin",
        "col_action": "Action",
        "col_conf": "Conf",
        "col_status": "Status",
        "col_reason": "Reason",
        "m1": "Run 1 Cycle (Offline Mock Dry-Run Demo)",
        "m2": "Run 1 Cycle (Hyperliquid Live Market — Paper $100 Dry-Run)",
        "m3": "Run 1 Cycle (Privyn MCP Live Data)",
        "m4": "View Recent Decisions & Performance Stats",
        "m5": "Setup / Edit Settings (config.yaml)",
        "m6": "Setup API Keys & Connections (.env)",
        "m7": "Send Test Telegram Alert",
        "m8": "Run Hyperliquid Backtest Arena (1h / 60d)",
        "ml": "Switch Language (Current: EN -> TH)",
        "m0": "Exit",
        "choose_action": "Choose action",
        "press_enter": "\nPress Enter to continue",
        "goodbye": "Goodbye.",
        "settings_title": "Setup & Settings (config.yaml)",
        "s1": "Mode, Engine & Schedule (Dry-Run / Live / rule_only / Interval)",
        "s2": "Risk Profile & Sizing (Balanced / Aggressive / Custom)",
        "s3": "LLM & Multi-Agent Debate (Provider / Models / Rounds)",
        "s4": "Screener Thresholds (Volume / Min Score / Top-N)",
        "s0": "Back to Main Menu",
        "select_cat": "Select category",
        "saved": "Saved settings to",
        "env_title": "API Keys & Connections (.env)",
        "env_back": "Back",
        "tg_ok": "Telegram test alert sent!",
        "tg_fail": "Failed to send Telegram alert. Check TELEGRAM_BOT_TOKEN in .env.",
    },
    "th": {
        "panel_risk": "ความเสี่ยง & ขนาดไม้ (Risk & Sizing)",
        "panel_brain": "สมอง AI & ตัวสแกน (Brain & Screener)",
        "panel_status": "สถานะ & สถิติ (Status & Stats)",
        "panel_control": "ศูนย์ควบคุม (Control Center)",
        "recent_title": "ประวัติการตัดสินใจล่าสุด ({limit} รายการ)",
        "no_records": "ยังไม่มีประวัติ ลองกดรัน Dry-Run ดูก่อนครับ",
        "col_time": "เวลา (UTC)",
        "col_mode": "โหมด",
        "col_coin": "เหรียญ",
        "col_action": "สัญญาณ",
        "col_conf": "มั่นใจ",
        "col_status": "สถานะ",
        "col_reason": "เหตุผล",
        "m1": "รันทดสอบ 1 รอบ (ข้อมูลจำลอง Offline Mock Dry-Run)",
        "m2": "รันทดสอบ 1 รอบ (กราฟสด Hyperliquid — พอร์ตจำลอง $100)",
        "m3": "รัน 1 รอบ (ดึงข้อมูลจริงจาก Privyn MCP)",
        "m4": "ดูประวัติการตัดสินใจ & สถิติรวม",
        "m5": "ตั้งค่าระบบ (config.yaml — โหมด / ความเสี่ยง / LLM)",
        "m6": "ตั้งค่า API Keys & การเชื่อมต่อ (.env)",
        "m7": "ส่งข้อความทดสอบเข้า Telegram",
        "m8": "รัน Backtest เทียบ 5 กลยุทธ์ (Hyperliquid 1h / 60 วัน)",
        "ml": "เปลี่ยนภาษา / Switch Language (ตอนนี้: TH -> EN)",
        "m0": "ออกจากโปรแกรม",
        "choose_action": "เลือกเมนู",
        "press_enter": "\nกด Enter เพื่อกลับหน้าหลัก",
        "goodbye": "ออกจากระบบเรียบร้อยครับ",
        "settings_title": "ตั้งค่าระบบ (config.yaml)",
        "s1": "โหมดการทำงาน & ความถี่ (Dry-Run / Live / rule_only / รอบเวลา)",
        "s2": "ระดับความเสี่ยง & ขนาดไม้ (Balanced / Aggressive / Custom)",
        "s3": "ตั้งค่า LLM & Multi-Agent (Provider / โมเดล / รอบโต้แย้ง)",
        "s4": "เกณฑ์สแกนเหรียญ (Volume ขั้นต่ำ / คะแนนขั้นต่ำ / จำนวนส่ง LLM)",
        "s0": "กลับหน้าหลัก",
        "select_cat": "เลือกหมวดที่ต้องการแก้ไข",
        "saved": "บันทึกการตั้งค่าลงไฟล์แล้ว:",
        "env_title": "ตั้งค่า API Keys & การเชื่อมต่อ (.env)",
        "env_back": "ย้อนกลับ",
        "tg_ok": "ส่งข้อความทดสอบเข้า Telegram สำเร็จแล้ว!",
        "tg_fail": "ส่ง Telegram ไม่สำเร็จ กรุณาตรวจ TELEGRAM_BOT_TOKEN ใน .env",
    },
}


def _tr(config: AutotraderConfig, key: str, **kwargs: Any) -> str:
    lang = config.language if config.language in I18N else "en"
    template = I18N[lang].get(key, I18N["en"].get(key, key))
    return template.format(**kwargs) if kwargs else template


# ---------------------------------------------------------------------------
# Arrow-Key (↑ / ↓ + Enter) Selector (Zero Extra Dependencies)
# ---------------------------------------------------------------------------

def _read_key() -> str:
    """Read a single keypress in raw terminal mode (supports ↑, ↓, Enter, Esc)."""
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = os.read(fd, 1).decode("utf-8", errors="ignore")
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch in ("\r", "\n"):
            return "ENTER"
        if ch == "\x1b":
            # Check for ANSI escape sequence (e.g. \x1b[A / \x1b[B or \x1bOA / \x1bOB)
            ready, _, _ = select.select([fd], [], [], 0.04)
            if not ready:
                return "ESC"
            seq = os.read(fd, 2).decode("utf-8", errors="ignore")
            if seq in ("[A", "OA"):
                return "UP"
            if seq in ("[B", "OB"):
                return "DOWN"
            return "ESC"
        if ch in ("k", "K"):
            return "UP"
        if ch in ("j", "J"):
            return "DOWN"
        if ch in ("q", "Q"):
            return "ESC"
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def _is_separator(val: str) -> bool:
    return val.startswith("__SEP__")


def _render_arrow_panel(
    title: str,
    options: list[tuple[str, str]],
    selected_idx: int,
    *,
    border_style: str = "cyan",
    hint: str = "↑/↓ เลื่อน   Enter เลือก   Esc/q กลับ",
) -> Panel:
    lines: list[str] = []
    for idx, (val, label) in enumerate(options):
        if _is_separator(val):
            if lines:
                lines.append("")
            lines.append(f"[bold dim]{label}[/]")
        elif idx == selected_idx:
            lines.append(f"[bold black on cyan] ❯ {label} [/]")
        else:
            lines.append(f"   [white]{label}[/]")
    lines.append("")
    lines.append(f"[dim]{hint}[/]")
    return Panel(
        "\n".join(lines),
        title=title,
        border_style=border_style,
        box=box.ROUNDED,
        padding=(0, 2),
    )


def arrow_select(
    console: Console,
    title: str,
    options: list[tuple[str, str]],
    *,
    default_value: str | None = None,
    border_style: str = "cyan",
    hint: str = "↑/↓ Move   Enter Select   Esc/q Back",
) -> str:
    """Interactive ↑/↓ + Enter selector supporting visual section separators."""
    selectable = [i for i, (val, _) in enumerate(options) if not _is_separator(val)]
    if not selectable:
        return ""
    pos = 0
    if default_value is not None:
        for s_pos, opt_idx in enumerate(selectable):
            if options[opt_idx][0] == default_value:
                pos = s_pos
                break

    if not sys.stdin.isatty():
        choices = [options[i][0] for i in selectable]
        return Prompt.ask(title, choices=choices, default=options[selectable[pos]][0])

    with Live(
        _render_arrow_panel(title, options, selectable[pos], border_style=border_style, hint=hint),
        console=console,
        auto_refresh=False,
        transient=False,
    ) as live:
        while True:
            try:
                key = _read_key()
            except KeyboardInterrupt:
                return options[selectable[-1]][0]
            if key == "UP":
                pos = (pos - 1) % len(selectable)
                live.update(
                    _render_arrow_panel(title, options, selectable[pos], border_style=border_style, hint=hint),
                    refresh=True,
                )
            elif key == "DOWN":
                pos = (pos + 1) % len(selectable)
                live.update(
                    _render_arrow_panel(title, options, selectable[pos], border_style=border_style, hint=hint),
                    refresh=True,
                )
            elif key == "ENTER":
                return options[selectable[pos]][0]
            elif key == "ESC":
                return options[selectable[-1]][0]


# ---------------------------------------------------------------------------
# Persistence Helpers (config.yaml & .env)
# ---------------------------------------------------------------------------

def save_config(config: AutotraderConfig, path: Path = DEFAULT_CONFIG_PATH) -> None:
    """Validate and persist `AutotraderConfig` cleanly to YAML."""
    validated = AutotraderConfig.model_validate(config.model_dump())
    path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# Privyn Hybrid Crypto Auto-Trader Configuration\n"
        "# Edited via `python3 -m autotrader` interactive TUI.\n\n"
    )
    dumped = yaml.safe_dump(
        validated.model_dump(mode="json"),
        sort_keys=False,
        allow_unicode=True,
    )
    path.write_text(header + dumped, encoding="utf-8")


def upsert_env_key(key: str, value: str, env_path: Path = DEFAULT_ENV_PATH) -> None:
    """Update or append a single KEY=VALUE entry in `.env` without touching other keys."""
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    new_lines: list[str] = []
    updated = False
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            existing_key = stripped.split("=", 1)[0].strip()
            if existing_key == key:
                new_lines.append(f"{key}={value}")
                updated = True
                continue
        new_lines.append(line)
    if not updated:
        new_lines.append(f"{key}={value}")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def get_env_status(env_path: Path = DEFAULT_ENV_PATH) -> dict[str, bool]:
    """Return presence flags for required/optional `.env` keys (never exposes values)."""
    dotenv = _load_dotenv(env_path)
    keys = [
        "PRIVYN_MCP_URL",
        "PRIVYN_MCP_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "ANTHROPIC_API_KEY",
        "DEEPSEEK_API_KEY",
    ]
    return {k: bool(os.environ.get(k) or dotenv.get(k)) for k in keys}


def apply_risk_preset(config: AutotraderConfig, preset_name: str) -> AutotraderConfig:
    """Return a copy of `config` updated with a full trading mode preset (risk + coin scope)."""
    if preset_name not in RISK_PRESETS:
        raise ValueError(f"Unknown risk preset: {preset_name}")
    preset = RISK_PRESETS[preset_name]
    data = config.model_dump()
    data["rule_min_score"] = preset["rule_min_score"]
    data["risk"].update(preset["risk"])
    data["screener"].update(preset["screener"])
    return AutotraderConfig.model_validate(data)


# ---------------------------------------------------------------------------
# Rendering Helpers
# ---------------------------------------------------------------------------

def _badge(ok: bool, yes_label: str = "SET", no_label: str = "MISSING") -> str:
    return f"[bold green]✓ {yes_label}[/]" if ok else f"[yellow]✗ {no_label}[/]"


def render_dashboard(
    console: Console,
    config: AutotraderConfig,
    store: DecisionStore,
    *,
    env_path: Path = DEFAULT_ENV_PATH,
    clear: bool = False,
) -> None:
    """Render a sleek, responsive Rich trading dashboard (fits 80+ col terminals)."""
    if clear:
        console.clear()

    paper_summary = PaperPortfolio(db_path=Path(config.storage.paper_db_path)).pnl_summary()
    pnl_val = paper_summary["total_pnl_usd"]
    pnl_pct = paper_summary["total_pnl_pct"]
    pnl_style = "bold green" if pnl_val >= 0 else "bold red"

    mode_badge = (
        "[bold black on yellow] DRY-RUN [/]"
        if config.dry_run
        else "[bold white on red] LIVE [/]"
    )
    profile_colors = {
        "conservative": "bold cyan",
        "balanced": "bold blue",
        "aggressive": "bold red",
    }
    p_style = profile_colors.get(config.risk.profile, "bold magenta")
    engine_colors = {
        "rule_only": "bold green",
        "single_veto": "bold yellow",
        "multi_agent": "bold magenta",
    }
    e_style = engine_colors.get(config.decision_mode, "bold cyan")

    header_grid = Table.grid(expand=True)
    header_grid.add_column(justify="left")
    header_grid.add_column(justify="right")
    header_grid.add_row(
        f"{mode_badge}  [{e_style}]{config.decision_mode.upper()}[/]  [dim]•[/]  "
        f"[{p_style}]{config.risk.profile.upper()}[/]  [dim]•[/]  [bold]{config.schedule_interval_minutes}m[/]",
        f"[dim]Paper Equity:[/] [bold white]${paper_summary['equity_usd']:.2f}[/] "
        f"[{pnl_style}]({pnl_val:+.2f} / {pnl_pct:+.1f}%)[/]  "
        f"[dim]W/L:[/] [green]{paper_summary['wins']}[/]/[red]{paper_summary['losses']}[/]",
    )
    title = Text.assemble(
        ("⚡ NENOQUANT", "bold cyan"),
        ("  •  ", "dim"),
        ("Hyperliquid + Privyn MCP", "white"),
    )
    console.print(
        Panel(
            header_grid,
            title=title,
            border_style="cyan",
            box=box.ROUNDED,
            padding=(0, 2),
        )
    )

    # Left Card: Strategy, Risk & Coin Scope
    left_tbl = Table.grid(padding=(0, 2), expand=True)
    left_tbl.add_column(style="dim", ratio=1)
    left_tbl.add_column(style="bold", justify="right", ratio=1)
    scope_str = (
        f"Whitelist ({len(config.screener.whitelist_coins)})"
        if config.screener.whitelist_coins
        else f"All (>=$ {config.screener.min_volume_24h_usdm:.0f}M)"
    )
    left_tbl.add_row("Coin Scope", scope_str)
    left_tbl.add_row("Lev / Margin", f"{config.risk.max_leverage_cap}x / {config.risk.margin_allocation_pct * 100:.0f}%")
    left_tbl.add_row("Max Pos / R:R", f"{config.risk.max_open_positions} / 1:{config.risk.min_rr_ratio:.1f}")
    left_tbl.add_row("Score / Rule", f"{config.screener.min_screener_score:.0f} / {config.rule_min_score:.0f}")
    left_tbl.add_row("BE Lock / CD", f"+{config.risk.breakeven_trigger_roe_pct:.0f}% / {config.risk.per_coin_cooldown_minutes}m")
    p2_badge = "Plan2+OBI" if (config.enable_plan2_signals and config.enable_obi_gate) else ("Plan2" if config.enable_plan2_signals else "Legacy")
    left_tbl.add_row("Signals", p2_badge)

    # Right Card: Connections, LLM & Stats
    env_status = get_env_status(env_path)
    stats = store.summary_stats()
    expected_llm_key = LLM_PRESETS.get(config.llm.provider, ("", "", "OPENAI_API_KEY"))[2]
    if config.llm.provider == "codex_cli":
        llm_key_ok = bool(shutil.which("codex"))
    elif not expected_llm_key:
        llm_key_ok = True
    else:
        llm_key_ok = env_status.get(expected_llm_key, False)

    right_tbl = Table.grid(padding=(0, 2), expand=True)
    right_tbl.add_column(style="dim", ratio=1)
    right_tbl.add_column(justify="right", ratio=1)
    right_tbl.add_row("Privyn MCP", _badge(env_status["PRIVYN_MCP_URL"], "OK", "MISS"))
    right_tbl.add_row("Telegram Bot", _badge(env_status["TELEGRAM_BOT_TOKEN"], "OK", "MISS"))
    right_tbl.add_row(f"LLM ({config.llm.provider})", _badge(llm_key_ok, "READY", "MISS"))
    right_tbl.add_row("Open Paper Pos", f"[bold cyan]{paper_summary['open_positions']}[/]")
    right_tbl.add_row(
        "Win Rate / PF",
        f"[bold]{paper_summary['win_rate_pct']:.0f}%[/]  /  [bold]{paper_summary['profit_factor']:.2f}[/]",
    )
    right_tbl.add_row(
        "Logs (Exec/Rej)",
        f"{stats.get('total', 0)} ([green]{stats.get('executed', 0)}[/]/[red]{stats.get('rejected', 0)}[/])",
    )

    body = Table.grid(expand=True, padding=(0, 1))
    body.add_column(ratio=1)
    body.add_column(ratio=1)
    body.add_row(
        Panel(left_tbl, title=f"[{p_style}]{_tr(config, 'panel_risk')}[/]", border_style="blue", box=box.ROUNDED),
        Panel(right_tbl, title=f"[bold green]{_tr(config, 'panel_status')}[/]", border_style="green", box=box.ROUNDED),
    )
    console.print(body)


def _format_action_badge(action: str, side: str | None = None) -> str:
    act = action.lower()
    s = (side or "").lower()
    if act in ("buy", "long") or (act == "open" and s == "long"):
        return "[bold green]BUY / LONG[/]"
    if act in ("sell", "short") or (act == "open" and s == "short"):
        return "[bold red]SELL / SHORT[/]"
    if act == "open":
        return "[bold green]OPEN[/]"
    if act == "close":
        return "[bold magenta]CLOSE[/]"
    if act == "set_protection":
        return "[bold cyan]PROTECT[/]"
    if act == "hold":
        return "[bold yellow]HOLD[/]"
    return f"[white]{action.upper()}[/]"


def render_privyn_pnl(console: Console) -> None:
    """Fetch and render live/paper Privyn account Equity, Open Positions & Recent Trades."""
    from autotrader.mcp_client import PrivynHttpMcpClient

    try:
        acc = PrivynHttpMcpClient(dry_run=True).get_account()
    except Exception as exc:
        console.print(Panel(f"[dim]Privyn account unavailable: {exc}[/]", title="Privyn Account P/L", border_style="yellow"))
        return

    pnl24 = acc.agent.pnl24hUsd
    pnl_style = "bold green" if pnl24 >= 0 else "bold red"
    tbl = Table(
        title=(
            f"Privyn Account [{acc.mode.upper()}] — {acc.agent.name} | "
            f"Equity: ${acc.equityUsd:.2f} | Free: ${acc.freeMarginUsd:.2f} | "
            f"24h P/L: [{pnl_style}]${pnl24:+.2f}[/]"
        ),
        box=box.ROUNDED,
        border_style="cyan",
        expand=True,
    )
    tbl.add_column("Coin", style="bold")
    tbl.add_column("Side")
    tbl.add_column("Lev", justify="right")
    tbl.add_column("Size", justify="right")
    tbl.add_column("Entry", justify="right")
    tbl.add_column("Unrealized P/L", justify="right")

    if not acc.positions:
        tbl.add_row("-", "-", "-", "-", "-", "No open positions on Privyn")
    else:
        for pos in acc.positions:
            p_color = "bold green" if pos.unrealizedPnlUsd >= 0 else "bold red"
            tbl.add_row(
                pos.coin,
                _format_action_badge("open", pos.side),
                f"{pos.leverage}x",
                f"${pos.sizeUsd:.2f}",
                f"${pos.entryPx:.4f}",
                f"[{p_color}]${pos.unrealizedPnlUsd:+.2f} ({pos.returnOnMarginPct:+.1f}%)[/]",
            )
    console.print(tbl)

    if acc.recentTrades:
        rec_tbl = Table(title="Privyn Recent Closed Trades", box=box.ROUNDED, border_style="green", expand=True)
        rec_tbl.add_column("Closed At", style="dim")
        rec_tbl.add_column("Coin", style="bold")
        rec_tbl.add_column("Side")
        rec_tbl.add_column("Held (m)", justify="right")
        rec_tbl.add_column("P/L ($)", justify="right")
        rec_tbl.add_column("By")
        for t in acc.recentTrades[:10]:
            c = "bold green" if t.pnlUsd >= 0 else "bold red"
            rec_tbl.add_row(
                t.closedAt[:19],
                t.coin,
                _format_action_badge("open", t.side),
                f"{t.heldMinutes:.0f}",
                f"[{c}]${t.pnlUsd:+.2f}[/]",
                t.closedBy,
            )
        console.print(rec_tbl)


def render_paper_pnl(console: Console, paper: PaperPortfolio | None = None) -> None:
    """Render Paper Portfolio Open Positions and Closed Per-Trade P/L tables."""
    p = paper or PaperPortfolio()
    acc = p.to_account_state()
    summary = p.pnl_summary()
    closed = p.get_closed_trades(limit=15)

    # Open Positions Table
    open_tbl = Table(
        title=(
            f"Paper Open Positions ({len(acc.positions)}) | "
            f"Equity: ${summary['equity_usd']:.2f} | "
            f"Total P/L: ${summary['total_pnl_usd']:+.2f} ({summary['total_pnl_pct']:+.2f}%)"
        ),
        box=box.ROUNDED,
        border_style="magenta",
        expand=True,
    )
    open_tbl.add_column("Coin", style="bold")
    open_tbl.add_column("Side")
    open_tbl.add_column("Lev", justify="right")
    open_tbl.add_column("Size", justify="right")
    open_tbl.add_column("Entry", justify="right")
    open_tbl.add_column("Mark", justify="right")
    open_tbl.add_column("SL / TP", justify="right")
    open_tbl.add_column("Unrealized P/L", justify="right")

    if not acc.positions:
        open_tbl.add_row("-", "-", "-", "-", "-", "-", "-", "No open paper positions")
    else:
        for pos in acc.positions:
            side_badge = _format_action_badge("open", pos.side)
            pnl_color = "bold green" if pos.unrealizedPnlUsd >= 0 else "bold red"
            tp_str = f"{pos.takeProfitPx:.4f}" if pos.takeProfitPx else "-"
            sl_str = f"{pos.stopLossPx:.4f}" if pos.stopLossPx else "-"
            open_tbl.add_row(
                pos.coin,
                side_badge,
                f"{pos.leverage}x",
                f"${pos.sizeUsd:.2f}",
                f"${pos.entryPx:.4f}",
                f"${(pos.markPx or pos.entryPx):.4f}",
                f"{sl_str} / {tp_str}",
                f"[{pnl_color}]${pos.unrealizedPnlUsd:+.2f} ({pos.returnOnMarginPct:+.1f}%)[/]",
            )
    console.print(open_tbl)

    # Closed Trades Per-Trade P/L Table
    closed_tbl = Table(
        title=(
            f"Paper Closed Trades P/L ({summary['closed_trades']} trades | "
            f"Win Rate {summary['win_rate_pct']:.1f}% | PF {summary['profit_factor']:.2f})"
        ),
        box=box.ROUNDED,
        border_style="green",
        expand=True,
    )
    closed_tbl.add_column("Time (UTC)", style="dim", no_wrap=True)
    closed_tbl.add_column("Coin", style="bold")
    closed_tbl.add_column("Side")
    closed_tbl.add_column("Entry -> Exit", justify="right")
    closed_tbl.add_column("Size", justify="right")
    closed_tbl.add_column("Fee", justify="right")
    closed_tbl.add_column("Net P/L", justify="right")
    closed_tbl.add_column("By")

    if not closed:
        closed_tbl.add_row("-", "-", "-", "-", "-", "-", "-", "No closed paper trades yet")
    else:
        for t in closed:
            ts = str(t["closed_at"])[11:19]
            pnl = float(t["pnl_usd"])
            roe = float(t["roe_pct"])
            pnl_color = "bold green" if pnl >= 0 else "bold red"
            closed_tbl.add_row(
                ts,
                str(t["coin"]),
                _format_action_badge("open", str(t["side"])),
                f"${float(t['entry_px']):.4f} -> ${float(t['exit_px']):.4f}",
                f"${float(t['size_usd']):.2f}",
                f"${float(t['fee_usd']):.3f}",
                f"[{pnl_color}]${pnl:+.2f} ({roe:+.1f}%)[/]",
                str(t["closed_by"]),
            )
    console.print(closed_tbl)


def render_recent_decisions(
    console: Console,
    store: DecisionStore,
    limit: int = 12,
    *,
    config: AutotraderConfig | None = None,
) -> None:
    cfg = config or AutotraderConfig()
    records = store.get_recent_records(limit=limit)
    tbl = Table(
        title=_tr(cfg, "recent_title", limit=limit),
        box=box.ROUNDED,
        border_style="cyan",
        expand=True,
    )
    tbl.add_column(_tr(cfg, "col_time"), style="dim", no_wrap=True)
    tbl.add_column(_tr(cfg, "col_mode"), no_wrap=True)
    tbl.add_column(_tr(cfg, "col_coin"), style="bold")
    tbl.add_column(_tr(cfg, "col_action"), no_wrap=True)
    tbl.add_column(_tr(cfg, "col_conf"), justify="right")
    tbl.add_column(_tr(cfg, "col_status"))
    tbl.add_column(_tr(cfg, "col_reason"), overflow="fold")

    if not records:
        tbl.add_row("-", "-", "-", "-", "-", "-", _tr(cfg, "no_records"))
    else:
        for r in records:
            ts = r.timestamp[11:19] if len(r.timestamp) >= 19 else r.timestamp
            mode = "[yellow]DRY[/]" if r.dry_run else "[red]LIVE[/]"
            status = (
                "[bold green]EXEC[/]"
                if r.executed
                else ("[green]OK[/]" if r.approved else "[bold red]REJECT[/]")
            )
            tbl.add_row(
                ts,
                mode,
                r.coin,
                _format_action_badge(r.action, r.decision.side),
                f"{r.decision.confidence:.2f}",
                status,
                r.decision.reason[:70],
            )
    console.print(tbl)


# ---------------------------------------------------------------------------
# Interactive Setup Wizards
# ---------------------------------------------------------------------------

def edit_settings_menu(
    console: Console,
    config: AutotraderConfig,
    config_path: Path,
) -> AutotraderConfig:
    """Interactive arrow-key settings editor that validates and saves to `config.yaml`."""
    while True:
        console.print()
        hint = "↑/↓ เลื่อน   Enter เลือก   Esc กลับ" if config.language == "th" else "↑/↓ Move   Enter Select   Esc Back"
        choice = arrow_select(
            console,
            f"[bold yellow]{_tr(config, 'settings_title')}[/]",
            [
                ("1", _tr(config, "s1")),
                ("2", _tr(config, "s2")),
                ("3", _tr(config, "s3")),
                ("4", _tr(config, "s4")),
                ("0", _tr(config, "s0")),
            ],
            border_style="yellow",
            hint=hint,
        )
        if choice == "0":
            return config

        if choice == "1":
            dry_run = Confirm.ask("Keep DRY_RUN enabled (safe simulation)?", default=config.dry_run)
            if not dry_run:
                confirm_live = Confirm.ask(
                    "[bold red]WARNING:[/] Enable LIVE trading with real orders?",
                    default=False,
                )
                dry_run = not confirm_live
            decision_mode = arrow_select(
                console,
                "[bold cyan]Decision Mode[/]",
                [
                    ("rule_only", "rule_only   — โค้ดล้วน 0 LLM (เร็วสุด 2 วิ, Backtest ได้)"),
                    ("single_veto", "single_veto — โค้ด + LLM เช็คกับดัก 1 รอบ"),
                    ("multi_agent", "multi_agent — TradingAgents เต็มรูปแบบ (Bull vs Bear)"),
                ],
                default_value=config.decision_mode,
                hint=hint,
            )
            interval = IntPrompt.ask(
                "Schedule interval (minutes)",
                default=config.schedule_interval_minutes,
            )
            notify_hold = Confirm.ask("Send Telegram alert on HOLD?", default=config.notify_on_hold)
            config.dry_run = dry_run
            config.decision_mode = decision_mode  # type: ignore[assignment]
            config.schedule_interval_minutes = max(1, interval)
            config.notify_on_hold = notify_hold

        elif choice == "2":
            preset = arrow_select(
                console,
                "[bold magenta]Trading Mode Preset[/]",
                [
                    ("conservative", "Conservative (เสี่ยงต่ำ) — 5 เหรียญหลัก | Max 5x | 20% margin"),
                    ("balanced", "Balanced     (สมดุล)   — 10 เหรียญใหญ่ | Max 10x | 25% margin"),
                    ("aggressive", "Aggressive   (เสี่ยงสูง) — ทั้งตลาด >=$5M | Max 40x | 88% margin"),
                    ("custom", "Custom       (ปรับเองทีละค่า)"),
                ],
                default_value=config.risk.profile,
                border_style="magenta",
                hint=hint,
            )
            if preset in RISK_PRESETS:
                config = apply_risk_preset(config, preset)
                console.print(f"[green]Applied '{preset}' preset.[/]")
            if preset == "custom" or Confirm.ask("Fine-tune individual risk numbers?", default=False):
                config.risk.max_leverage_cap = max(
                    1, min(50, IntPrompt.ask("Max leverage cap (1-50)", default=config.risk.max_leverage_cap))
                )
                alloc_pct = FloatPrompt.ask(
                    "Margin allocation per trade (% of free margin, e.g. 30)",
                    default=round(config.risk.margin_allocation_pct * 100, 1),
                )
                config.risk.margin_allocation_pct = max(0.05, min(0.95, alloc_pct / 100.0))
                config.risk.max_open_positions = max(
                    1, min(5, IntPrompt.ask("Max open positions (1-5)", default=config.risk.max_open_positions))
                )
                config.risk.min_confidence = max(
                    0.1, min(0.99, FloatPrompt.ask("Min LLM confidence (0.1-0.99)", default=config.risk.min_confidence))
                )
                config.risk.min_rr_ratio = max(
                    1.0, FloatPrompt.ask("Min Risk:Reward ratio", default=config.risk.min_rr_ratio)
                )
                config.risk.breakeven_trigger_roe_pct = max(
                    5.0,
                    FloatPrompt.ask(
                        "Breakeven lock trigger ROE (%)",
                        default=config.risk.breakeven_trigger_roe_pct,
                    ),
                )
                target_raw = Prompt.ask(
                    "Equity target USD to close all & pause (blank or 'none' to disable)",
                    default="" if config.risk.equity_target_usd is None else str(config.risk.equity_target_usd),
                ).strip()
                if not target_raw or target_raw.lower() in ("none", "null", "off"):
                    config.risk.equity_target_usd = None
                else:
                    config.risk.equity_target_usd = max(1.0, float(target_raw))

        elif choice == "3":
            provider = Prompt.ask(
                "LLM provider",
                choices=list(LLM_PRESETS.keys()),
                default=config.llm.provider if config.llm.provider in LLM_PRESETS else "openai",
            )
            default_quick, default_deep, _ = LLM_PRESETS[provider]
            config.llm.provider = provider
            config.llm.quick_model = Prompt.ask("Quick-thinking model", default=default_quick)
            config.llm.deep_model = Prompt.ask("Deep-thinking model", default=default_deep)
            config.llm.max_debate_rounds = max(
                0, min(3, IntPrompt.ask("Bull/Bear debate rounds (0-3)", default=config.llm.max_debate_rounds))
            )

        elif choice == "4":
            wl_default = ",".join(config.screener.whitelist_coins)
            wl_raw = Prompt.ask(
                "Whitelist coins comma-separated (e.g. BTC,ETH,SOL or 'all' for whole market)",
                default=wl_default if wl_default else "all",
            ).strip()
            if not wl_raw or wl_raw.lower() in ("all", "none", "*"):
                config.screener.whitelist_coins = []
            else:
                config.screener.whitelist_coins = [
                    c.strip().upper() for c in wl_raw.split(",") if c.strip()
                ]
            config.screener.min_volume_24h_usdm = max(
                0.5, FloatPrompt.ask("Min 24h Volume ($M)", default=config.screener.min_volume_24h_usdm)
            )
            config.screener.min_screener_score = max(
                10.0, min(95.0, FloatPrompt.ask("Min Screener Score (0-100)", default=config.screener.min_screener_score))
            )
            config.rule_min_score = max(
                10.0, min(95.0, FloatPrompt.ask("Rule-Only Min Score (0-100)", default=config.rule_min_score))
            )
            config.enable_plan2_signals = Confirm.ask(
                "Enable Plan 2 Signals (RS Leader/Laggard, Ensemble HMA, Hull-Keltner, CHOP)?",
                default=config.enable_plan2_signals,
            )
            config.enable_obi_gate = Confirm.ask(
                "Enable Hyperliquid L2 Orderbook Imbalance (OBI) Gate?",
                default=config.enable_obi_gate,
            )
            config.screener.top_candidates_for_llm = max(
                1, min(5, IntPrompt.ask("Max candidates evaluated per cycle", default=config.screener.top_candidates_for_llm))
            )

        save_config(config, config_path)
        console.print(f"[bold green]Saved settings to {config_path}[/]")


def edit_env_menu(console: Console, env_path: Path = DEFAULT_ENV_PATH) -> None:
    """Interactive `.env` credentials setup using arrow keys."""
    status = get_env_status(env_path)
    key_options = [
        ("PRIVYN_MCP_URL", f"PRIVYN_MCP_URL      ({'SET' if status['PRIVYN_MCP_URL'] else 'MISSING'})"),
        ("PRIVYN_MCP_TOKEN", f"PRIVYN_MCP_TOKEN    ({'SET' if status['PRIVYN_MCP_TOKEN'] else 'MISSING'})"),
        ("OPENAI_API_KEY", f"OPENAI_API_KEY      ({'SET' if status['OPENAI_API_KEY'] else 'MISSING'})"),
        ("GEMINI_API_KEY", f"GEMINI_API_KEY      ({'SET' if status['GEMINI_API_KEY'] else 'MISSING'})"),
        ("ANTHROPIC_API_KEY", f"ANTHROPIC_API_KEY   ({'SET' if status['ANTHROPIC_API_KEY'] else 'MISSING'})"),
        ("DEEPSEEK_API_KEY", f"DEEPSEEK_API_KEY    ({'SET' if status['DEEPSEEK_API_KEY'] else 'MISSING'})"),
        ("TELEGRAM_BOT_TOKEN", f"TELEGRAM_BOT_TOKEN  ({'SET' if status['TELEGRAM_BOT_TOKEN'] else 'MISSING'})"),
        ("BACK", "← Back / ย้อนกลับ"),
    ]
    key_name = arrow_select(
        console,
        "[bold green]API Keys & Connections (.env)[/]",
        key_options,
        border_style="green",
    )
    if key_name == "BACK":
        return
    val = Prompt.ask(f"Paste/enter value for {key_name} (leave empty to cancel)", default="")
    if val.strip():
        upsert_env_key(key_name, val.strip(), env_path)
        console.print(f"[bold green]Updated {key_name} in {env_path}[/]")
    else:
        console.print("[dim]Cancelled (no changes written).[/]")


def close_position_menu(console: Console, *, is_th: bool = True) -> None:
    """Interactive emergency position closer for open Privyn positions."""
    from autotrader.mcp_client import PrivynHttpMcpClient

    client = PrivynHttpMcpClient(dry_run=False)
    try:
        acc = client.get_account()
    except Exception as exc:
        console.print(Panel(str(exc), title="[red]Privyn Error[/]", border_style="red"))
        return

    if not acc.positions:
        msg = "ไม่มีไม้ที่เปิดอยู่บน Privyn ตอนนี้ครับ" if is_th else "No open positions on Privyn."
        console.print(Panel(f"[dim]{msg}[/]", title="[yellow]Close Position[/]", border_style="yellow"))
        return

    opts: list[tuple[str, str]] = []
    for p in acc.positions:
        opts.append(
            (
                p.coin,
                f"{p.coin} {p.side.upper()} {p.leverage}x | Size ${p.sizeUsd:.2f} | "
                f"uPnL ${p.unrealizedPnlUsd:+.2f} ({p.returnOnMarginPct:+.1f}%)",
            )
        )
    if len(acc.positions) > 1:
        opts.append(("__ALL__", "🛑 ปิดทั้งหมด (CLOSE ALL POSITIONS)" if is_th else "🛑 CLOSE ALL POSITIONS"))
    opts.append(("__BACK__", "← ยกเลิก / Back"))

    selected = arrow_select(
        console,
        "[bold red]🛑 เลือกไม้ที่ต้องการปิดบน Privyn[/]" if is_th else "[bold red]🛑 Close Position on Privyn[/]",
        opts,
        border_style="red",
    )
    if selected == "__BACK__":
        return

    targets = [p.coin for p in acc.positions] if selected == "__ALL__" else [selected]
    if not Confirm.ask(f"[bold red]ยืนยันปิดไม้ {', '.join(targets)} (100%)?[/]", default=False):
        console.print("[dim]Cancelled.[/]")
        return

    for coin in targets:
        try:
            res = client.close_position(coin=coin, fraction=1.0, reason="Manual close via NenoQuant TUI")
            console.print(f"[bold green]Closed {coin}:[/] {res}")
        except Exception as exc:
            console.print(f"[bold red]Failed to close {coin}:[/] {exc}")


# ---------------------------------------------------------------------------
# Main Interactive Loop
# ---------------------------------------------------------------------------

def market_maker_menu(console: Console, *, is_th: bool) -> None:
    title = "ทำตลาดจำลอง (Paper Trade)" if is_th else "Market Maker (Paper Trade)"
    choice = arrow_select(console, title, [
        ("run", "เริ่มทำตลาดจำลอง" if is_th else "Start paper session"),
        ("stats", "ดูสถิติการจับคู่ล่าสุด" if is_th else "View recent fill stats"),
        ("0", "← ย้อนกลับ" if is_th else "← Back"),
    ])
    defaults = MarketMakerConfig()
    if choice == "run":
        try:
            config = MarketMakerConfig(
                coin=Prompt.ask("เหรียญ (เช่น BTC, ETH, SOL)" if is_th else "Coin (e.g. BTC, ETH, SOL)",
                                default=defaults.coin, console=console),
                order_usd=FloatPrompt.ask("ขนาดคำสั่ง (USD)" if is_th else "Order size (USD)",
                                          default=defaults.order_usd, console=console),
                base_spread_bps=FloatPrompt.ask("ครึ่งสเปรดพื้นฐาน (bps)" if is_th else "Base half-spread (bps)",
                                                default=defaults.base_spread_bps, console=console),
                max_inventory_usd=FloatPrompt.ask("เพดานสถานะสุทธิ (USD)" if is_th else "Max inventory (USD)",
                                                  default=defaults.max_inventory_usd, console=console),
                interval_sec=FloatPrompt.ask("ช่วงดึงข้อมูล (วินาที)" if is_th else "Poll interval (seconds)",
                                             default=defaults.interval_sec, console=console),
            )
            run_market_maker(config, output=console.file)
        except KeyboardInterrupt:
            return
        except (ValueError, OSError) as exc:
            console.print(Text(str(exc), style="red"))
    elif choice == "stats":
        try:
            rows = recent_fills(defaults.csv_path)
            if rows:
                table = Table(title="การจับคู่จำลองล่าสุด" if is_th else "Recent market maker fills")
                labels = ("เวลา (UTC)", "เหรียญ", "ฝั่ง", "ราคา", "ค่าธรรมเนียม", "สถานะ (USD)", "P/L สุทธิ", "Max DD") if is_th else (
                    "Time (UTC)", "Coin", "Side", "Price", "Fee (USD)", "Inv (USD)", "Net P/L", "Max DD",
                )
                for label in labels:
                    table.add_column(label)
                for row in rows:
                    table.add_row(
                        Text(row["timestamp"][:19].replace("T", " ")), Text(row["coin"]), Text(row["side"]),
                        f'{float(row["price"]):.8g}', f'{float(row["fee_usd"]):.4f}',
                        f'{float(row["inventory_usd_after"]):+.2f}', f'{float(row["total_pnl_usd"]):+.4f}',
                        f'{float(row["max_drawdown_pct"]):.3f}%',
                    )
                console.print(table)
            else:
                console.print("ยังไม่มีประวัติการจับคู่จำลอง" if is_th else "No market maker fills logged yet.")
        except (ValueError, OSError, TypeError) as exc:
            console.print(Text(str(exc), style="red"))
    else:
        return
    Prompt.ask("กด Enter เพื่อกลับ" if is_th else "Press Enter to return", default="", console=console)


def run_tui(
    config_path: Path = DEFAULT_CONFIG_PATH,
    env_path: Path = DEFAULT_ENV_PATH,
    *,
    snapshot: bool = False,
) -> int:
    console = Console()
    config = load_config(config_path)
    store = DecisionStore(
        sqlite_path=Path(config.storage.sqlite_path),
        jsonl_path=Path(config.storage.jsonl_path),
    )

    if snapshot:
        render_dashboard(console, config, store, env_path=env_path, clear=False)
        render_recent_decisions(console, store, limit=5, config=config)
        return 0

    last_choice = "loop_paper"
    while True:
        config = load_config(config_path)
        render_dashboard(console, config, store, env_path=env_path, clear=True)
        is_th = config.language == "th"
        hint = "↑/↓ เลื่อน   Enter เลือก   Esc/q ออก" if is_th else "↑/↓ Move   Enter Select   Esc/q Exit"
        privyn_mode_tag = "DRY-RUN" if config.dry_run else "LIVE เงินจริง!"
        menu_options = (
            [
                ("__SEP__1", "── ▶ เทรดอัตโนมัติ (AUTO-TRADE) ──────────────────────"),
                ("loop_privyn", f"🔁 Auto-Loop: Hyperliquid + Privyn [{privyn_mode_tag}] (ทุก {config.schedule_interval_minutes}m)"),
                ("loop_paper", f"🔁 Auto-Loop: Local Paper $100 (ทุก {config.schedule_interval_minutes}m)"),
                ("3", f"▶ สแกน 1 รอบ: Hyperliquid + Privyn [{privyn_mode_tag}]"),
                ("2", "▶ สแกน 1 รอบ: Local Paper $100"),
                ("mm_paper", "▶ ทำตลาดจำลอง (Market Maker — Paper Trade)"),
                ("__SEP__2", "── 📊 พอร์ต & ควบคุมไม้ (PORTFOLIO) ───────────────────"),
                ("4", "📊 ดูพอร์ต Privyn + Paper P/L & ประวัติไม้"),
                ("close_pos", "🛑 ปิดไม้ฉุกเฉินบน Privyn (เลือกเหรียญ / ปิดทั้งหมด)"),
                ("__SEP__3", "── ⚙ ตั้งค่า & เครื่องมือ (SETUP & TOOLS) ──────────────"),
                ("s", f"⚡ สลับโหมดเร็ว (ตอนนี้: {config.risk.profile.upper()})"),
                ("5", "⚙ ตั้งค่าระบบละเอียด (Risk / Whitelist / Plan 2 / OBI)"),
                ("6", "🔑 ตั้งค่า API Keys & Token (.env)"),
                ("8", "🧪 Backtest Arena (เทียบ 9 กลยุทธ์บน Hyperliquid)"),
                ("7", "📨 ทดสอบส่ง Telegram"),
                ("1", "🧩 ทดสอบ Mock จำลอง (Offline)"),
                ("l", "🌐 เปลี่ยนภาษา / Switch Language (TH → EN)"),
                ("0", "✖ ออกจากโปรแกรม"),
            ]
            if is_th
            else [
                ("__SEP__1", "── ▶ AUTO-TRADE & SCAN ──────────────────────────────"),
                ("loop_privyn", f"🔁 Auto-Loop: Hyperliquid + Privyn [{'DRY-RUN' if config.dry_run else 'LIVE!'}] ({config.schedule_interval_minutes}m)"),
                ("loop_paper", f"🔁 Auto-Loop: Local Paper $100 ({config.schedule_interval_minutes}m)"),
                ("3", f"▶ Scan 1 Cycle: Hyperliquid + Privyn [{'DRY-RUN' if config.dry_run else 'LIVE!'}]"),
                ("2", "▶ Scan 1 Cycle: Local Paper $100"),
                ("mm_paper", "▶ Market Maker (Paper Trade)"),
                ("__SEP__2", "── 📊 PORTFOLIO & ORDERS ────────────────────────────"),
                ("4", "📊 View Privyn + Paper P/L & Trade History"),
                ("close_pos", "🛑 Emergency Close Position / Close All (Privyn)"),
                ("__SEP__3", "── ⚙ SETUP & TOOLS ──────────────────────────────────"),
                ("s", f"⚡ Quick Trading Mode (Current: {config.risk.profile.upper()})"),
                ("5", "⚙ Full Settings (Risk / Whitelist / Plan 2 / OBI)"),
                ("6", "🔑 API Keys & Tokens (.env)"),
                ("8", "🧪 Backtest Arena (9 Strategies on Hyperliquid)"),
                ("7", "📨 Test Telegram Alert"),
                ("1", "🧩 Offline Mock Demo"),
                ("l", "🌐 Switch Language / เปลี่ยนภาษา (EN → TH)"),
                ("0", "✖ Exit"),
            ]
        )
        choice = arrow_select(
            console,
            f"[bold white]{_tr(config, 'panel_control')}[/]",
            menu_options,
            default_value=last_choice,
            border_style="cyan",
            hint=hint,
        )
        last_choice = choice

        if choice == "0":
            console.print(f"[dim]{_tr(config, 'goodbye')}[/]")
            return 0

        if choice == "mm_paper":
            market_maker_menu(console, is_th=is_th)
            continue

        if choice == "close_pos":
            console.print()
            close_position_menu(console, is_th=is_th)
            Prompt.ask(_tr(config, "press_enter"), default="")
            continue

        if choice in ("loop_paper", "loop_privyn"):
            if choice == "loop_privyn" and not config.dry_run:
                ok_live = Confirm.ask(
                    "[bold red]WARNING:[/] Start LIVE Auto-Loop (Hyperliquid Data + Privyn Execution)?",
                    default=False,
                )
                if not ok_live:
                    continue

            if choice == "loop_paper":
                client: Any = HyperliquidDirectClient(
                    dry_run=True,
                    paper_equity_usd=100.0,
                    paper_db_path=Path(config.storage.paper_db_path),
                )
                loop_label = "Hyperliquid Local Paper $100 (DRY-RUN)"
            else:
                from autotrader.mcp_client import PrivynHttpMcpClient

                exec_mcp = PrivynHttpMcpClient(
                    dry_run=config.dry_run,
                    request_delay_sec=config.screener.request_delay_sec,
                )
                client = HyperliquidDirectClient(
                    dry_run=config.dry_run,
                    execution_client=exec_mcp,
                )
                loop_label = f"Hyperliquid Data + Privyn Execution ({'DRY-RUN' if config.dry_run else 'LIVE'})"

            console.print(
                Panel(
                    f"[bold cyan]Running Auto-Loop:[/] {loop_label}\n"
                    f"Interval: [bold]{config.schedule_interval_minutes} min[/]  |  "
                    f"Engine: [bold]{config.decision_mode.upper()}[/]  |  "
                    f"Profile: [bold]{config.risk.profile.upper()}[/]\n"
                    "[dim]Press Ctrl+C anytime to stop and return to the menu.[/]",
                    border_style="cyan",
                    box=box.ROUNDED,
                )
            )
            try:
                while True:
                    # Reload config each cycle so external edits take effect immediately
                    live_cfg = load_config(config_path)
                    run_cycle(client, live_cfg, store, enable_telegram=True)
                    console.print(
                        f"[dim]Sleeping {live_cfg.schedule_interval_minutes}m... (Ctrl+C to return to menu)[/]"
                    )
                    time.sleep(max(60, live_cfg.schedule_interval_minutes * 60))
            except KeyboardInterrupt:
                console.print("\n[yellow]Auto-Loop stopped. Returning to menu...[/]")
                time.sleep(0.8)
            except Exception as exc:
                console.print(Panel(str(exc), title="[red]Auto-Loop Error[/]", border_style="red"))
                Prompt.ask(_tr(config, "press_enter"), default="")
            continue

        if choice == "s":
            preset = arrow_select(
                console,
                "[bold yellow]⚡ เลือกโหมดการเทรดเร็ว[/]" if is_th else "[bold yellow]⚡ Select Quick Trading Mode[/]",
                [
                    ("conservative", "Conservative (เสี่ยงต่ำ) — 5 เหรียญหลัก | Max 5x | 20% margin"),
                    ("balanced", "Balanced     (สมดุล)   — 10 เหรียญใหญ่ | Max 10x | 25% margin"),
                    ("aggressive", "Aggressive   (เสี่ยงสูง) — ทั้งตลาด >=$5M | Max 40x | 88% margin"),
                    ("cancel", "← ยกเลิก / Cancel"),
                ],
                default_value=config.risk.profile,
                border_style="yellow",
                hint=hint,
            )
            if preset in RISK_PRESETS:
                config = apply_risk_preset(config, preset)
                save_config(config, config_path)
            continue

        if choice == "l":
            config.language = "en" if config.language == "th" else "th"
            save_config(config, config_path)
            continue

        if choice == "1":
            console.print("\n[bold cyan]Running 1 offline Mock Dry-Run cycle...[/]")
            client = _build_mock_client(dry_run=True)
            regime = RegimeSnapshot(score=55.0, zone="NEUTRAL", guidance="Mock demo", available=False)
            summary = run_cycle(client, config, store, regime=regime, enable_telegram=False)
            console.print(Panel(str(summary), title="[green]Mock Cycle Result[/]", border_style="green"))
            Prompt.ask("\nPress Enter to continue", default="")

        elif choice == "2":
            console.print("\n[bold cyan]Fetching live markets directly from Hyperliquid Public API (Paper $100 Dry-Run)...[/]")
            try:
                client = HyperliquidDirectClient(
                    dry_run=True,
                    paper_equity_usd=100.0,
                    paper_db_path=Path(config.storage.paper_db_path),
                )
                summary = run_cycle(client, config, store, enable_telegram=True)
                console.print(Panel(str(summary), title="[green]Hyperliquid Live Dry-Run Result[/]", border_style="green"))
            except Exception as exc:
                console.print(Panel(str(exc), title="[red]Hyperliquid Error[/]", border_style="red"))
            Prompt.ask("\nPress Enter to continue", default="")

        elif choice == "3":
            from autotrader.mcp_client import PrivynHttpMcpClient

            console.print(
                f"\n[bold cyan]Running 1 cycle: Hyperliquid Data + Privyn Execution (dry_run={config.dry_run})...[/]"
            )
            try:
                exec_mcp = PrivynHttpMcpClient(
                    dry_run=config.dry_run,
                    request_delay_sec=config.screener.request_delay_sec,
                )
                client = HyperliquidDirectClient(
                    dry_run=config.dry_run,
                    execution_client=exec_mcp,
                )
                summary = run_cycle(client, config, store, enable_telegram=True)
                console.print(Panel(str(summary), title="[green]Cycle Result[/]", border_style="green"))
            except Exception as exc:
                console.print(Panel(str(exc), title="[red]Execution Error[/]", border_style="red"))
            Prompt.ask("\nPress Enter to continue", default="")

        elif choice == "4":
            console.print()
            render_privyn_pnl(console)
            render_paper_pnl(console, PaperPortfolio(db_path=Path(config.storage.paper_db_path)))
            render_recent_decisions(console, store, limit=15, config=config)
            Prompt.ask(_tr(config, "press_enter"), default="")

        elif choice == "5":
            config = edit_settings_menu(console, config, config_path)

        elif choice == "6":
            edit_env_menu(console, env_path)
            Prompt.ask("\nPress Enter to continue", default="")

        elif choice == "7":
            ok = send_telegram("Privyn Auto-Trader TUI: Test alert OK!")
            if ok:
                console.print("[bold green]Telegram test alert sent![/]")
            else:
                console.print("[bold red]Failed to send Telegram alert. Check TELEGRAM_BOT_TOKEN in .env.[/]")
            Prompt.ask("\nPress Enter to continue", default="")

        elif choice == "8":
            from autotrader.backtest import main as backtest_main

            console.print()
            backtest_main(["--coins", "BTC,ETH,SOL,HYPE,DOGE", "--interval", "1h", "--days", "60"])
            Prompt.ask("\nPress Enter to continue", default="")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Privyn Hybrid Auto-Trader Interactive TUI")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config.yaml")
    parser.add_argument("--env", default=str(DEFAULT_ENV_PATH), help="Path to .env")
    parser.add_argument("--snapshot", action="store_true", help="Render dashboard snapshot once and exit")
    args = parser.parse_args(argv)
    return run_tui(Path(args.config), Path(args.env), snapshot=args.snapshot)


if __name__ == "__main__":
    raise SystemExit(main())

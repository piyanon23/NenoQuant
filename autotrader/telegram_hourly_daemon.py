"""Pure-Python hourly Telegram report sender (0 AI usage) for Live I05 and Local Arena (62 active)."""

from __future__ import annotations

import argparse
import fcntl
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

BANGKOK = ZoneInfo("Asia/Bangkok")
ROOT = Path(__file__).resolve().parent.parent
VAULT_DIR = Path(
    "/Users/piya/Library/Application Support/OpenBot/agent-api-keys/.vault/"
    "agent-99922666-fea7-40e7-9a37-89da762f3e31"
)
AGENT_DIR = Path("/Users/piya/OpenBot/Agents/agent-99922666-fea7-40e7-9a37-89da762f3e31")

JOBS = (
    (
        "live-i05",
        "reportneno_bot",
        VAULT_DIR / "REPORTNENO_TELEGRAM_BOT_TOKEN",
        AGENT_DIR / ".reportneno_destination.json",
    ),
    (
        "fast10-local",
        "localpaper_bot",
        VAULT_DIR / "LOCALPAPER_TELEGRAM_BOT_TOKEN",
        AGENT_DIR / ".localpaper_destination.json",
    ),
)


def now_bkk() -> datetime:
    return datetime.now(BANGKOK)


def seconds_until_next_slot(minute: int = 40) -> float:
    now = now_bkk()
    target = now.replace(minute=minute, second=5, microsecond=0)
    if target <= now:
        target += timedelta(hours=1)
    return max(5.0, (target - now).total_seconds())


def run_once() -> None:
    stamp = now_bkk().strftime("%Y-%m-%d %H:%M:%S %Z")
    for scope, bot_username, token_file, dest_file in JOBS:
        cmd = [
            sys.executable, "-B", "-m", "autotrader.hourly_report",
            "--send",
            "--scope", scope,
            "--bot-username", bot_username,
            "--token-file", str(token_file),
            "--destination", str(dest_file),
        ]
        try:
            res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=60)
            out = (res.stdout or res.stderr or "").strip().splitlines()
            summary = out[-1] if out else f"rc={res.returncode}"
            print(f"[{stamp}] {scope} -> {summary}", flush=True)
        except Exception as exc:
            print(f"[{stamp}] {scope} -> ERROR: {type(exc).__name__}: {exc}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("logs/telegram_hourly_daemon"))
    parser.add_argument("--minute", type=int, default=40)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()

    args.data_dir.mkdir(parents=True, exist_ok=True)
    lock_file = (args.data_dir / ".runner.lock").open("w", encoding="utf-8")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("telegram_hourly_daemon is already running (lock held).", flush=True)
        return 1
    lock_file.write(f"{now_bkk().isoformat()}\n")
    lock_file.flush()

    print(f"[{now_bkk().strftime('%Y-%m-%d %H:%M:%S %Z')}] Starting pure-Python hourly Telegram daemon (minute=:{args.minute:02d})", flush=True)
    if args.once:
        run_once()
        return 0

    while True:
        wait_s = seconds_until_next_slot(args.minute)
        next_at = (now_bkk() + timedelta(seconds=wait_s)).strftime("%Y-%m-%d %H:%M:%S %Z")
        print(f"[{now_bkk().strftime('%Y-%m-%d %H:%M:%S %Z')}] Sleeping {wait_s:.0f}s until {next_at}", flush=True)
        time.sleep(wait_s)
        run_once()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Local Arena 100 Paper Trading Engine: 100 strategies (10 families x 10), 1 shared feed, SQLite + XLSX/CSV."""

from __future__ import annotations

import argparse
import fcntl
import json
import sqlite3
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from autotrader.arena100_export import export_arena_files
from autotrader.arena100_strategies import (
    ALT_9_COINS,
    CORE_10_COINS,
    SPECS,
    ArenaSpec,
    compute_indicators,
    ema_series,
    evaluate_signal,
)

INFO_URL = "https://api.hyperliquid.xyz/info"
STARTING_EQUITY_USD = 1_000.0
TAKER_FEE_PER_SIDE = 0.00045
SLIPPAGE_PER_SIDE = 0.0005
REQUEST_TIMEOUT_SECONDS = 8
REQUEST_PACING_SECONDS = 0.08
CANDLE_COUNT = 260
MIN_CANDLES = 205
MAX_SIGNAL_AGE_SECONDS = 150

# Retired underperforming families/strategies (history preserved in DB; no new entries)
RETIRED_FAMILIES: frozenset[str] = frozenset({"A", "E", "G", "H"})
RETIRED_SIDS: frozenset[str] = frozenset({
    "B07", "B08",
    "C03", "C04",
    "D06", "D09",
    "F06", "F08",
    "I06", "I08",
    "J05",
})


def is_retired(spec: ArenaSpec) -> bool:
    return spec.family in RETIRED_FAMILIES or spec.sid in RETIRED_SIDS


ACTIVE_SPECS: tuple[ArenaSpec, ...] = tuple(s for s in SPECS if not is_retired(s))

# Paper-only copies of the current top 10. These preserve the source entry
# rules and risk sizing while comparing an earlier, ratcheting stop policy.
SL_TEST_SOURCE_SIDS: tuple[str, ...] = (
    "J01", "I10", "I05", "I01", "F01", "D02", "F02", "J02", "B05", "C08",
)
SL_TEST_ACTIVATION_PCT = 0.006  # 0.6% favorable move from entry
SL_TEST_LOCK_PCT = 0.003       # first stop locks +0.3% from entry
SL_TEST_TRAIL_GAP_PCT = 0.015  # then trails the best price by 1.5%
_SPEC_BY_SID = {spec.sid: spec for spec in SPECS}
SL_TEST_SPECS: tuple[ArenaSpec, ...] = tuple(
    replace(
        _SPEC_BY_SID[source_sid],
        sid=f"SL{index:02d}",
        name=f"SL Trail Test | {source_sid} {_SPEC_BY_SID[source_sid].name}",
        exit_mode="early_trail_06",
    )
    for index, source_sid in enumerate(SL_TEST_SOURCE_SIDS, start=1)
)
SL_TEST_SOURCE_BY_CLONE = {
    spec.sid: source_sid
    for spec, source_sid in zip(SL_TEST_SPECS, SL_TEST_SOURCE_SIDS)
}
ALL_SPECS: tuple[ArenaSpec, ...] = SPECS + SL_TEST_SPECS


def utc(seconds: int | float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


def candle_close_seconds(bar: dict) -> int:
    return (int(bar["T"]) + 1) // 1000


def atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        json.dump(payload, tmp, indent=2, sort_keys=True)
        tmp.write("\n")
        tmp_path = Path(tmp.name)
    tmp_path.replace(path)


# --- SQLite Schema ---

def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS strategies (
            sid TEXT PRIMARY KEY,
            family TEXT NOT NULL,
            name TEXT NOT NULL,
            balance_usd REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS open_positions (
            sid TEXT NOT NULL,
            coin TEXT NOT NULL,
            trade_id TEXT NOT NULL,
            side TEXT NOT NULL,
            opened_at INTEGER NOT NULL,
            opened_utc TEXT NOT NULL,
            entry_price REAL NOT NULL,
            ref_entry_price REAL NOT NULL,
            notional_usd REAL NOT NULL,
            leverage REAL NOT NULL,
            stop_price REAL NOT NULL,
            target_price REAL NOT NULL,
            initial_sl_dist REAL NOT NULL,
            partial_done INTEGER NOT NULL DEFAULT 0,
            sl_armed INTEGER NOT NULL DEFAULT 0,
            favorable_price REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (sid, coin)
        );
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id TEXT NOT NULL,
            sid TEXT NOT NULL,
            coin TEXT NOT NULL,
            side TEXT NOT NULL,
            opened_utc TEXT NOT NULL,
            closed_utc TEXT NOT NULL,
            entry_price REAL NOT NULL,
            exit_price REAL NOT NULL,
            notional_usd REAL NOT NULL,
            leverage REAL NOT NULL,
            gross_pnl_usd REAL NOT NULL,
            total_cost_usd REAL NOT NULL,
            net_pnl_usd REAL NOT NULL,
            exit_reason TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS kv_state (
            k TEXT PRIMARY KEY,
            v TEXT NOT NULL
        );
    """)
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(open_positions)")}
    if "sl_armed" not in columns:
        conn.execute("ALTER TABLE open_positions ADD COLUMN sl_armed INTEGER NOT NULL DEFAULT 0")
    if "favorable_price" not in columns:
        conn.execute("ALTER TABLE open_positions ADD COLUMN favorable_price REAL NOT NULL DEFAULT 0")
    for spec in ALL_SPECS:
        conn.execute(
            "INSERT OR IGNORE INTO strategies (sid, family, name, balance_usd) VALUES (?, ?, ?, ?)",
            (spec.sid, spec.family, spec.name, spec.starting_equity_usd),
        )
    conn.commit()
    return conn


def _kv_get(conn: sqlite3.Connection, key: str, default: dict) -> dict:
    row = conn.execute("SELECT v FROM kv_state WHERE k = ?", (key,)).fetchone()
    if not row:
        return dict(default)
    try:
        return json.loads(row[0])
    except ValueError:
        return dict(default)


def _kv_set(conn: sqlite3.Connection, key: str, value: dict) -> None:
    conn.execute(
        "INSERT INTO kv_state (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
        (key, json.dumps(value)),
    )


# --- Dynamic Exit & Position Accounting ---

def _record_closed_trade(
    conn: sqlite3.Connection,
    pos: dict,
    notional: float,
    ref_exit: float,
    closed_at: int,
    reason: str,
) -> float:
    side = 1 if pos["side"] == "LONG" else -1
    exit_px = ref_exit * (1.0 - SLIPPAGE_PER_SIDE) if side == 1 else ref_exit * (1.0 + SLIPPAGE_PER_SIDE)
    ref_entry = float(pos["ref_entry_price"])
    gross = notional * side * ((ref_exit - ref_entry) / max(ref_entry, 1e-9))
    total_cost = notional * (TAKER_FEE_PER_SIDE + SLIPPAGE_PER_SIDE) * 2.0
    net = gross - total_cost
    conn.execute(
        "UPDATE strategies SET balance_usd = ROUND(balance_usd + ?, 4) WHERE sid = ?",
        (net, pos["sid"]),
    )
    conn.execute(
        """INSERT INTO trades (
            trade_id, sid, coin, side, opened_utc, closed_utc,
            entry_price, exit_price, notional_usd, leverage,
            gross_pnl_usd, total_cost_usd, net_pnl_usd, exit_reason
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            pos["trade_id"], pos["sid"], pos["coin"], pos["side"],
            pos["opened_utc"], utc(closed_at),
            round(float(pos["entry_price"]), 6), round(exit_px, 6),
            round(notional, 2), float(pos["leverage"]),
            round(gross, 4), round(total_cost, 4), round(net, 4), reason,
        ),
    )
    return net


def evaluate_exit_step(
    conn: sqlite3.Connection,
    spec: ArenaSpec,
    pos: dict,
    bar: dict,
    atr_val: float,
) -> tuple[bool, int]:
    """Process one closed bar for an open position (SL-first, Dynamic BE/Trail/Partial50, Time-stop).

    Returns (fully_closed, closed_at_seconds).
    """
    side = 1 if pos["side"] == "LONG" else -1
    o, h, l, c = float(bar["o"]), float(bar["h"]), float(bar["l"]), float(bar["c"])
    stop = float(pos["stop_price"])
    target = float(pos["target_price"])
    entry = float(pos["entry_price"])
    sl_dist = float(pos["initial_sl_dist"])
    notional = float(pos["notional_usd"])
    closed_at = candle_close_seconds(bar)

    # 1) Hard SL first
    if side == 1 and l <= stop:
        _record_closed_trade(conn, pos, notional, min(o, stop), closed_at, "stop_loss")
        conn.execute("DELETE FROM open_positions WHERE sid = ? AND coin = ?", (pos["sid"], pos["coin"]))
        return True, closed_at
    if side == -1 and h >= stop:
        _record_closed_trade(conn, pos, notional, max(o, stop), closed_at, "stop_loss")
        conn.execute("DELETE FROM open_positions WHERE sid = ? AND coin = ?", (pos["sid"], pos["coin"]))
        return True, closed_at

    # 2) Full TP
    if side == 1 and h >= target:
        _record_closed_trade(conn, pos, notional, target, closed_at, "take_profit")
        conn.execute("DELETE FROM open_positions WHERE sid = ? AND coin = ?", (pos["sid"], pos["coin"]))
        return True, closed_at
    if side == -1 and l <= target:
        _record_closed_trade(conn, pos, notional, target, closed_at, "take_profit")
        conn.execute("DELETE FROM open_positions WHERE sid = ? AND coin = ?", (pos["sid"], pos["coin"]))
        return True, closed_at

    # 3) Dynamic Exit adjustments (Breakeven / Partial 50% / ATR Trailing)
    mode = spec.exit_mode
    base_mode = (
        _SPEC_BY_SID[SL_TEST_SOURCE_BY_CLONE[spec.sid]].exit_mode
        if spec.sid in SL_TEST_SOURCE_BY_CLONE else mode
    )
    new_stop = stop
    partial_done = int(pos.get("partial_done", 0))
    new_notional = notional
    sl_armed = int(pos.get("sl_armed", 0))
    favorable_price = float(pos.get("favorable_price", 0.0) or 0.0)
    next_sl_armed = sl_armed
    next_favorable_price = favorable_price

    if base_mode == "partial_50" and partial_done == 0 and sl_dist > 0:
        r1_px = entry + sl_dist if side == 1 else entry - sl_dist
        hit_r1 = (side == 1 and h >= r1_px) or (side == -1 and l <= r1_px)
        if hit_r1:
            half = notional * 0.5
            _record_closed_trade(conn, pos, half, r1_px, closed_at, "partial_tp_1r")
            new_notional = notional - half
            partial_done = 1
            be_px = entry * (1.0 + 0.0022) if side == 1 else entry * (1.0 - 0.0022)
            new_stop = max(new_stop, be_px) if side == 1 else min(new_stop, be_px)

    if base_mode == "breakeven" and sl_dist > 0:
        r1_px = entry + sl_dist if side == 1 else entry - sl_dist
        if (side == 1 and h >= r1_px) or (side == -1 and l <= r1_px):
            be_px = entry * (1.0 + 0.0022) if side == 1 else entry * (1.0 - 0.0022)
            new_stop = max(new_stop, be_px) if side == 1 else min(new_stop, be_px)

    if base_mode == "partial_trail" and partial_done == 0:
        tp1_px = entry * 1.015 if side == 1 else entry * 0.985
        if (side == 1 and h >= tp1_px) or (side == -1 and l <= tp1_px):
            part = notional * 0.40
            _record_closed_trade(conn, pos, part, tp1_px, closed_at, "partial_tp_40pct")
            new_notional = notional - part
            partial_done = 1
            be_px = entry * (1.0 + 0.0022) if side == 1 else entry * (1.0 - 0.0022)
            new_stop = max(new_stop, be_px) if side == 1 else min(new_stop, be_px)

    if base_mode in ("atr_trail", "partial_trail") and atr_val > 0:
        if base_mode == "atr_trail" or partial_done == 1:
            if side == 1 and c > entry + 0.5 * sl_dist:
                new_stop = max(new_stop, c - 2.0 * atr_val)
            elif side == -1 and c < entry - 0.5 * sl_dist:
                new_stop = min(new_stop, c + 2.0 * atr_val)

    if mode == "early_trail_06":
        favorable = h if side == 1 else l
        favorable_move = side * (favorable / max(entry, 1e-9) - 1.0)
        if not sl_armed and favorable_move >= SL_TEST_ACTIVATION_PCT:
            next_sl_armed = 1
            next_favorable_price = favorable
        elif sl_armed:
            if favorable_price <= 0:
                next_favorable_price = favorable
            elif side == 1:
                next_favorable_price = max(favorable_price, favorable)
            else:
                next_favorable_price = min(favorable_price, favorable)

        if next_sl_armed:
            lock_price = entry * (1.0 + side * SL_TEST_LOCK_PCT)
            trail_price = next_favorable_price * (1.0 - side * SL_TEST_TRAIL_GAP_PCT)
            if side == 1:
                new_stop = max(new_stop, lock_price, trail_price)
            else:
                new_stop = min(new_stop, lock_price, trail_price)

    if (new_stop != stop
            or partial_done != int(pos.get("partial_done", 0))
            or next_sl_armed != sl_armed
            or next_favorable_price != favorable_price):
        conn.execute(
            """UPDATE open_positions SET stop_price = ?, notional_usd = ?, partial_done = ?,
               sl_armed = ?, favorable_price = ? WHERE sid = ? AND coin = ?""",
            (round(new_stop, 6), round(new_notional, 2), partial_done,
             next_sl_armed, round(next_favorable_price, 6), pos["sid"], pos["coin"]),
        )
        pos["stop_price"] = round(new_stop, 6)
        pos["notional_usd"] = round(new_notional, 2)
        pos["partial_done"] = partial_done
        pos["sl_armed"] = next_sl_armed
        pos["favorable_price"] = round(next_favorable_price, 6)

    # 4) Time stop
    if closed_at - int(pos["opened_at"]) >= spec.max_hold_seconds:
        _record_closed_trade(conn, pos, float(pos["notional_usd"]), c, closed_at, "time_stop")
        conn.execute("DELETE FROM open_positions WHERE sid = ? AND coin = ?", (pos["sid"], pos["coin"]))
        return True, closed_at

    return False, 0


def try_open_position(conn: sqlite3.Connection, spec: ArenaSpec, coin: str, side: str, bar: dict) -> bool:
    cur_rows = conn.execute(
        "SELECT coin, notional_usd, leverage FROM open_positions WHERE sid = ?", (spec.sid,)
    ).fetchall()
    if len(cur_rows) >= spec.max_positions or any(r[0] == coin for r in cur_rows):
        return False
    bal = float(conn.execute("SELECT balance_usd FROM strategies WHERE sid = ?", (spec.sid,)).fetchone()[0])
    used_margin = sum(float(r[1]) / float(r[2]) for r in cur_rows)
    # Safe leverage cap inside liquidation (~70% margin buffer)
    sl_cap = max(1, int(0.70 / max(spec.sl_pct, 0.001)))
    lev = float(min(int(spec.leverage), sl_cap))
    if spec.margin_pct > 0:
        if bal < 5.0:
            return False
        notional = round(bal * spec.margin_pct * lev, 2)
        if notional < 11.0:
            return False
    else:
        notional = spec.notional_usd
    req_margin = notional / lev
    if bal - used_margin < req_margin:
        return False
    ref = float(bar["c"])
    if ref <= 0:
        return False
    entry_px = ref * (1.0 + SLIPPAGE_PER_SIDE) if side == "LONG" else ref * (1.0 - SLIPPAGE_PER_SIDE)
    stop_px = entry_px * (1.0 - spec.sl_pct) if side == "LONG" else entry_px * (1.0 + spec.sl_pct)
    target_px = entry_px * (1.0 + spec.tp_pct) if side == "LONG" else entry_px * (1.0 - spec.tp_pct)
    opened_at = candle_close_seconds(bar)
    conn.execute(
        """INSERT INTO open_positions (
            sid, coin, trade_id, side, opened_at, opened_utc,
            entry_price, ref_entry_price, notional_usd, leverage,
            stop_price, target_price, initial_sl_dist, partial_done
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
        (
            spec.sid, coin, f"{spec.sid}-{coin}-{opened_at}", side, opened_at, utc(opened_at),
            round(entry_px, 6), round(ref, 6), notional, lev,
            round(stop_px, 6), round(target_px, 6), round(abs(entry_px - stop_px), 6),
        ),
    )
    return True


# --- Hyperliquid Shared Feed ---

def _post_info(payload: dict) -> object:
    ctx = ssl.create_default_context()
    req = urllib.request.Request(
        INFO_URL,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS, context=ctx) as resp:
        return json.load(resp)


def fetch_closed_candles(coin: str, interval: str, now_s: float) -> list[dict]:
    step_ms = {"5m": 300_000, "15m": 900_000, "1h": 3_600_000}[interval]
    end_ms = int(now_s * 1000)
    start_ms = end_ms - CANDLE_COUNT * step_ms
    raw = _post_info({
        "type": "candleSnapshot",
        "req": {"coin": coin, "interval": interval, "startTime": start_ms, "endTime": end_ms},
    })
    if not isinstance(raw, list):
        return []
    closed = [b for b in raw if int(b.get("T", 0)) < end_ms]
    closed.sort(key=lambda b: int(b["t"]))
    return closed


def fetch_derivatives(prev_oi: dict[str, float]) -> tuple[dict[str, dict], dict[str, float]]:
    try:
        raw = _post_info({"type": "metaAndAssetCtxs"})
        if not isinstance(raw, list) or len(raw) < 2:
            return {}, prev_oi
        universe = raw[0].get("universe", [])
        ctxs = raw[1]
        out: dict[str, dict] = {}
        new_oi: dict[str, float] = {}
        for meta, c in zip(universe, ctxs):
            name = str(meta.get("name", ""))
            if name not in CORE_10_COINS:
                continue
            funding = float(c.get("funding", 0.0) or 0.0)
            mark = float(c.get("markPx", 0.0) or 0.0)
            oracle = float(c.get("oraclePx", 0.0) or 0.0)
            oi = float(c.get("openInterest", 0.0) or 0.0)
            basis = (mark - oracle) / oracle if oracle > 0 else 0.0
            p_oi = prev_oi.get(name, 0.0)
            oi_chg = (oi - p_oi) / p_oi if p_oi > 0 else 0.0
            out[name] = {"funding": funding, "basis": basis, "oi": oi, "oi_chg": oi_chg}
            new_oi[name] = oi
        return out, new_oi
    except (OSError, ValueError, KeyError, TypeError):
        return {}, prev_oi


def _btc_gate_for_bars(bars: list[dict] | None) -> tuple[bool, bool]:
    if not bars or len(bars) < 55:
        return True, True
    closes = [float(b["c"]) for b in bars]
    e50 = ema_series(closes, 50)[-1]
    c = closes[-1]
    return c >= e50, c <= e50


def run_cycle(conn: sqlite3.Connection, base_dir: Path) -> dict:
    now_s = time.time()
    prev_oi = _kv_get(conn, "prev_oi", {})
    last_bar_ms = _kv_get(conn, "last_bar_ms", {})
    cooldowns = _kv_get(conn, "cooldowns", {})

    bars_map: dict[str, dict[str, list[dict]]] = {"5m": {}, "15m": {}, "1h": {}}
    ind_map: dict[str, dict[str, dict]] = {"5m": {}, "15m": {}, "1h": {}}

    for tf in ("5m", "15m", "1h"):
        for coin in CORE_10_COINS:
            try:
                b = fetch_closed_candles(coin, tf, now_s)
                if len(b) >= MIN_CANDLES:
                    bars_map[tf][coin] = b
                    ind_map[tf][coin] = compute_indicators(b)
            except (OSError, ValueError, urllib.error.URLError):
                pass
            time.sleep(REQUEST_PACING_SECONDS)

    deriv_map, new_oi = fetch_derivatives(prev_oi)
    btc_gate = {tf: _btc_gate_for_bars(bars_map[tf].get("BTC")) for tf in ("5m", "15m", "1h")}

    # Precompute cross-sectional RS ranks for top/bottom selection
    rs_ranks: dict[tuple[str, int], dict[str, str]] = {}
    for tf, lb in (("15m", 20), ("15m", 12)):
        btc_b = bars_map[tf].get("BTC")
        if btc_b and len(btc_b) > lb:
            b_ret = (float(btc_b[-1]["c"]) - float(btc_b[-1 - lb]["c"])) / max(float(btc_b[-1 - lb]["c"]), 1e-9)
            scores = []
            for coin in ALT_9_COINS:
                cb = bars_map[tf].get(coin)
                if cb and len(cb) > lb:
                    c_ret = (float(cb[-1]["c"]) - float(cb[-1 - lb]["c"])) / max(float(cb[-1 - lb]["c"]), 1e-9)
                    scores.append((c_ret - b_ret, coin))
            if len(scores) >= 2:
                scores.sort()
                rs_ranks[(tf, lb)] = {"bottom": scores[0][1], "top": scores[-1][1]}

    # Compute online rolling performance weights (last 10 closed trades per strategy) for K01 Meta-Ensemble
    online_weights: dict[str, float] = {}
    for spec in ALL_SPECS:
        if spec.family == "K":
            continue
        rec = conn.execute(
            "SELECT net_pnl_usd FROM trades WHERE sid = ? ORDER BY id DESC LIMIT 10",
            (spec.sid,),
        ).fetchall()
        if rec:
            recent_net = sum(float(r[0]) for r in rec)
            w = 1.0 + max(-0.75, min(1.5, recent_net / 40.0))
        else:
            w = 1.0
        online_weights[spec.sid] = round(w, 3)

    # Cross-asset breadth across CORE_10_COINS on 15m
    bull_cnt, tot_cnt = 0, 0
    for coin in CORE_10_COINS:
        cb = bars_map["15m"].get(coin)
        ci = ind_map["15m"].get(coin)
        if cb and ci:
            tot_cnt += 1
            c_last = float(cb[-1]["c"])
            if c_last > ci["vw"] and c_last > ci["e20"][-1]:
                bull_cnt += 1
    cross_breadth_15m = (bull_cnt / tot_cnt) if tot_cnt > 0 else 0.5

    votes_by_coin: dict[str, list[tuple[str, str, str]]] = {c: [] for c in CORE_10_COINS}
    ctx = {
        "bars": bars_map,
        "ind": ind_map,
        "btc_gate": btc_gate,
        "deriv": deriv_map,
        "rs_ranks": rs_ranks,
        "online_weights": online_weights,
        "cross_breadth_15m": cross_breadth_15m,
        "votes": votes_by_coin,
    }

    opened_cnt = 0
    closed_cnt = 0
    conn.row_factory = sqlite3.Row

    for spec in ALL_SPECS:
        tf = spec.interval
        # 1) Exits on open positions for this strategy
        open_rows = [dict(r) for r in conn.execute("SELECT * FROM open_positions WHERE sid = ?", (spec.sid,))]
        if is_retired(spec):
            for pos in open_rows:
                coin = pos["coin"]
                bars = bars_map[tf].get(coin) or bars_map["15m"].get(coin)
                close_px = float(bars[-1]["c"]) if bars else float(pos["entry_price"])
                _record_closed_trade(conn, pos, float(pos["notional_usd"]), close_px, now_s, "retired")
                conn.execute("DELETE FROM open_positions WHERE sid = ? AND coin = ?", (pos["sid"], pos["coin"]))
                closed_cnt += 1
            continue
        for pos in open_rows:
            coin = pos["coin"]
            bars = bars_map[tf].get(coin)
            ind = ind_map[tf].get(coin)
            if not bars or not ind:
                continue
            lkey = f"{spec.sid}:{coin}"
            last_ms = int(last_bar_ms.get(lkey, 0))
            atr_val = float(ind["atr14"][-1]) if ind["atr14"] else 0.0
            for bar in bars:
                b_ms = int(bar["t"])
                if b_ms <= last_ms:
                    continue
                closed, closed_at = evaluate_exit_step(conn, spec, pos, bar, atr_val)
                last_bar_ms[lkey] = b_ms
                if closed:
                    closed_cnt += 1
                    cooldowns[lkey] = closed_at + spec.cooldown_seconds
                    break

        # 2) Entries on newest closed bar
        for coin in spec.coins:
            bars = bars_map[tf].get(coin)
            if not bars:
                continue
            latest = bars[-1]
            b_ms = int(latest["t"])
            lkey = f"{spec.sid}:{coin}"
            prev_ms = int(last_bar_ms.get(lkey, 0))
            last_bar_ms[lkey] = max(prev_ms, b_ms)
            close_s = candle_close_seconds(latest)
            sig = evaluate_signal(spec, coin, ctx)
            if (sig in ("LONG", "SHORT") and spec.family not in ("K", "L")
                    and not spec.sid.startswith("SL")
                    and not spec.rule.startswith("inv_")):
                votes_by_coin[coin].append((spec.sid, spec.family, sig))
            if now_s - close_s > MAX_SIGNAL_AGE_SECONDS:
                continue
            if int(cooldowns.get(lkey, 0)) > close_s:
                continue
            if sig in ("LONG", "SHORT"):
                if try_open_position(conn, spec, coin, sig, latest):
                    opened_cnt += 1

    _kv_set(conn, "prev_oi", new_oi)
    _kv_set(conn, "last_bar_ms", last_bar_ms)
    _kv_set(conn, "cooldowns", cooldowns)
    conn.commit()

    exp = export_arena_files(conn, base_dir, specs=ALL_SPECS)
    health = {
        "status": "ok",
        "updated_utc": utc(now_s),
        "strategy_count": len(ACTIVE_SPECS),
        "sl_test_strategy_count": len(SL_TEST_SPECS),
        "total_running_count": len(ACTIVE_SPECS) + len(SL_TEST_SPECS),
        "sl_test_policy": {
            "activation_pct": SL_TEST_ACTIVATION_PCT * 100,
            "minimum_lock_pct": SL_TEST_LOCK_PCT * 100,
            "trail_gap_pct": SL_TEST_TRAIL_GAP_PCT * 100,
            "sources": list(SL_TEST_SOURCE_SIDS),
        },
        "retired_count": len(SPECS) - len(ACTIVE_SPECS),
        "opened_this_cycle": opened_cnt,
        "closed_this_cycle": closed_cnt,
        "total_open": exp["total_open"],
        "total_closed": exp["total_closed"],
        "graduated_count": exp["graduated_count"],
        "btc_gate_15m": {"allow_long": btc_gate["15m"][0], "allow_short": btc_gate["15m"][1]},
        "top5": [
            {"sid": r["sid"], "name": r["name"], "net": r["net_pnl_usd"], "bal": r["balance_usd"], "n": r["closed_trades"]}
            for r in exp["leaderboard"][:5]
        ],
    }
    atomic_write_json(base_dir / "suite_health.json", health)
    return health


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("logs/local_arena100"))
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()

    args.data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = args.data_dir / ".runner.lock"
    lock_file = lock_path.open("w", encoding="utf-8")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("local_arena100 is already running (lock held).")
        return 1
    lock_file.write(f"{utc(time.time())}\n")
    lock_file.flush()

    conn = init_db(args.data_dir / "arena100.db")
    print(
        f"[{utc(time.time())}] Starting Local Arena ({len(ACTIVE_SPECS)} base active + "
        f"{len(SL_TEST_SPECS)} SL tests / {len(SPECS) - len(ACTIVE_SPECS)} retired) -> {args.data_dir}"
    )
    while True:
        try:
            h = run_cycle(conn, args.data_dir)
            print(
                f"[{utc(time.time())}] Cycle OK | open={h['total_open']} closed={h['total_closed']} "
                f"(+{h['opened_this_cycle']} open / +{h['closed_this_cycle']} close)"
            )
        except Exception as exc:
            print(f"[{utc(time.time())}] Cycle error: {type(exc).__name__}: {exc}")
        if args.once:
            break
        now = time.time()
        next_5m = (int(now) // 300 + 1) * 300 + 10
        time.sleep(max(10.0, next_5m - now))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

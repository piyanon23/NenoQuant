"""Lightweight Hyperliquid WebSocket mid-price stream with trigger wakeup.

Subscribes to `allMids` on `wss://api.hyperliquid.xyz/ws` in a daemon thread.
Provides:
- `get_price(coin, max_age_seconds=10.0)` for fresh real-time mid price
- `wait_for_trigger(coin, side, target_price, timeout)` so the live runner
  wakes up in milliseconds when an open position hits its breakeven threshold
  instead of waiting for the full 30-second poll interval.
"""
from __future__ import annotations

import json
import threading
import time
from math import isfinite
from typing import Callable

HL_WS_URL = "wss://api.hyperliquid.xyz/ws"


class HyperliquidPriceStream:
    def __init__(
        self,
        url: str = HL_WS_URL,
        wall_time: Callable[[], float] = time.time,
    ) -> None:
        self.url = url
        self.wall_time = wall_time
        self._lock = threading.Lock()
        self._mids: dict[str, tuple[float, float]] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # Optional single active trigger watch: (coin, side, target_price, event)
        self._watch: tuple[str, str, float, threading.Event] | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="hl-ws-allmids",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            if self._watch is not None:
                self._watch[3].set()
                self._watch = None

    def update_mids(self, mids: dict[str, object], now_ts: float | None = None) -> None:
        ts = self.wall_time() if now_ts is None else now_ts
        with self._lock:
            for coin, raw in mids.items():
                try:
                    px = float(raw)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    continue
                if isfinite(px) and px > 0:
                    self._mids[str(coin)] = (px, ts)
            if self._watch is not None:
                w_coin, w_side, w_target, w_event = self._watch
                entry = self._mids.get(w_coin)
                if entry is not None:
                    px = entry[0]
                    hit = (px >= w_target) if w_side == "long" else (px <= w_target)
                    if hit:
                        w_event.set()

    def get_price(self, coin: str, max_age_seconds: float = 10.0) -> float | None:
        now = self.wall_time()
        with self._lock:
            entry = self._mids.get(coin)
        if entry is None:
            return None
        px, ts = entry
        if (now - ts) > max_age_seconds:
            return None
        return px

    def wait_for_trigger(
        self,
        coin: str,
        side: str,
        target_price: float,
        timeout: float,
    ) -> bool:
        """Wait up to `timeout` seconds; return True immediately if price crosses target."""
        if timeout <= 0 or not isfinite(target_price) or target_price <= 0:
            return False
        ev = threading.Event()
        with self._lock:
            entry = self._mids.get(coin)
            if entry is not None and (self.wall_time() - entry[1]) <= 10.0:
                px = entry[0]
                if (px >= target_price) if side == "long" else (px <= target_price):
                    return True
            self._watch = (coin, side, target_price, ev)
        try:
            return ev.wait(timeout=timeout)
        finally:
            with self._lock:
                if self._watch is not None and self._watch[3] is ev:
                    self._watch = None

    def _run_loop(self) -> None:
        from websockets.sync.client import connect

        backoff = 1.0
        while not self._stop.is_set():
            try:
                with connect(
                    self.url,
                    open_timeout=10,
                    close_timeout=2,
                    ping_interval=20,
                    ping_timeout=10,
                ) as ws:
                    ws.send(json.dumps({
                        "method": "subscribe",
                        "subscription": {"type": "allMids"},
                    }))
                    backoff = 1.0
                    while not self._stop.is_set():
                        try:
                            raw = ws.recv(timeout=5)
                        except TimeoutError:
                            continue
                        try:
                            msg = json.loads(raw)
                        except (TypeError, ValueError):
                            continue
                        if isinstance(msg, dict) and msg.get("channel") == "allMids":
                            data = msg.get("data")
                            if isinstance(data, dict) and isinstance(data.get("mids"), dict):
                                self.update_mids(data["mids"])
            except Exception:
                if self._stop.is_set():
                    break
                self._stop.wait(backoff)
                backoff = min(backoff * 2.0, 15.0)

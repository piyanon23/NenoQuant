"""Privyn MCP Client Adapter with sequential rate-limiting and DRY_RUN safety.

Supports:
1. Streamable HTTP MCP servers via `PRIVYN_MCP_URL` (and optional `PRIVYN_MCP_TOKEN`).
   Uses stdlib `urllib` JSON-RPC 2.0 by default (zero extra deps required) and
   supports MCP session headers (`Mcp-Session-Id`).
2. Stdio MCP servers via `PRIVYN_MCP_COMMAND` when the `mcp` Python SDK is installed.
3. `MockPrivynClient` for offline dry-runs and unit tests.
"""
from __future__ import annotations

import json
import os
import ssl
import time
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from autotrader.schemas import AccountState, MarketDetail, MarketSummary


def _ssl_context() -> ssl.SSLContext:
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _load_dotenv(env_path: Path | None = None) -> dict[str, str]:
    path = env_path or (Path(__file__).resolve().parent.parent / ".env")
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip().strip('"').strip("'")
    return values


class BasePrivynClient(ABC):
    """Common interface for live and mock Privyn clients."""

    def __init__(self, *, dry_run: bool = True, request_delay_sec: float = 0.4) -> None:
        self.dry_run = dry_run
        self.request_delay_sec = request_delay_sec
        self._last_market_call_ts: float = 0.0

    def _respect_rate_limit(self) -> None:
        if self.request_delay_sec <= 0:
            return
        elapsed = time.monotonic() - self._last_market_call_ts
        if elapsed < self.request_delay_sec:
            time.sleep(self.request_delay_sec - elapsed)
        self._last_market_call_ts = time.monotonic()

    @abstractmethod
    def _call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Invoke a Privyn MCP tool and return parsed JSON dict."""

    # --- Read methods -------------------------------------------------------

    def get_account(self) -> AccountState:
        raw = self._call_tool("get_account", {})
        if isinstance(raw, dict) and "raw_text" in raw and "equityUsd" not in raw:
            raise RuntimeError(f"Privyn get_account error: {raw['raw_text']}")
        return AccountState.model_validate(raw)

    def list_markets(self) -> list[MarketSummary]:
        raw = self._call_tool("list_markets", {})
        items = raw.get("markets", []) if isinstance(raw, dict) else []
        return [MarketSummary.model_validate(m) for m in items]

    def get_market(self, coin: str) -> MarketDetail:
        self._respect_rate_limit()
        raw = self._call_tool("get_market", {"coin": coin})
        return MarketDetail.model_validate(raw)

    def get_activity(self) -> dict[str, Any]:
        return self._call_tool("get_activity", {})

    # --- Write methods (protected by dry_run) -------------------------------

    def open_position(
        self,
        *,
        coin: str,
        side: str,
        size_usd: float,
        leverage: int,
        stop_loss_pct: float,
        take_profit_pct: float | None = None,
        reason: str = "",
        retry_on_margin: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "coin": coin,
            "side": side,
            "sizeUsd": round(float(size_usd), 2),
            "leverage": int(leverage),
            "stopLossPct": round(float(stop_loss_pct), 4),
            "reason": reason[:300],
        }
        if take_profit_pct is not None:
            payload["takeProfitPct"] = round(float(take_profit_pct), 4)

        if self.dry_run:
            return {"dry_run": True, "tool": "open_position", "payload": payload, "status": "simulated"}

        attempts = 3 if retry_on_margin else 1
        current_size = payload["sizeUsd"]
        last_resp: dict[str, Any] = {}
        for attempt in range(attempts):
            payload["sizeUsd"] = round(current_size, 2)
            resp = self._call_tool("open_position", payload)
            last_resp = resp
            err_text = json.dumps(resp).lower()
            if "not_enough_margin" in err_text and attempt < attempts - 1:
                current_size *= 0.92
                continue
            return resp
        return last_resp

    def set_protection(
        self,
        *,
        coin: str,
        stop_loss_pct: float,
        take_profit_pct: float | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "coin": coin,
            "stopLossPct": round(float(stop_loss_pct), 4),
            "reason": reason[:300],
        }
        if take_profit_pct is not None:
            payload["takeProfitPct"] = round(float(take_profit_pct), 4)

        if self.dry_run:
            return {"dry_run": True, "tool": "set_protection", "payload": payload, "status": "simulated"}
        return self._call_tool("set_protection", payload)

    def close_position(
        self,
        *,
        coin: str,
        fraction: float = 1.0,
        reason: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "coin": coin,
            "fraction": round(float(fraction), 4),
            "reason": reason[:300],
        }
        if self.dry_run:
            return {"dry_run": True, "tool": "close_position", "payload": payload, "status": "simulated"}
        return self._call_tool("close_position", payload)


class PrivynHttpMcpClient(BasePrivynClient):
    """Connects to a Privyn Streamable-HTTP MCP endpoint using JSON-RPC 2.0."""

    def __init__(
        self,
        url: str | None = None,
        token: str | None = None,
        *,
        dry_run: bool = True,
        request_delay_sec: float = 0.4,
        timeout_sec: float = 25.0,
    ) -> None:
        super().__init__(dry_run=dry_run, request_delay_sec=request_delay_sec)
        dotenv = _load_dotenv()
        self.url = url or os.environ.get("PRIVYN_MCP_URL") or dotenv.get("PRIVYN_MCP_URL", "")
        self.token = token or os.environ.get("PRIVYN_MCP_TOKEN") or dotenv.get("PRIVYN_MCP_TOKEN", "")
        self.timeout_sec = timeout_sec
        self._req_id = 0
        self._session_id: str | None = None
        self._initialized = False

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.url:
            raise RuntimeError(
                "PRIVYN_MCP_URL is not configured. Set PRIVYN_MCP_URL in .env or run with --mock."
            )
        self._req_id += 1
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": self._req_id, "method": method}
        if params is not None:
            body["params"] = params

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id

        req = urllib.request.Request(
            self.url,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec, context=_ssl_context()) as resp:
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    self._session_id = sid
                raw_text = resp.read().decode("utf-8").strip()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Privyn MCP HTTP {exc.code}: {detail}") from exc

        # Handle both plain JSON and SSE-wrapped JSON-RPC responses
        if raw_text.startswith("event:") or "\ndata:" in raw_text or raw_text.startswith("data:"):
            data_lines = [
                line[len("data:") :].strip()
                for line in raw_text.splitlines()
                if line.startswith("data:")
            ]
            parsed = json.loads(data_lines[-1]) if data_lines else {}
        else:
            parsed = json.loads(raw_text) if raw_text else {}

        if "error" in parsed:
            raise RuntimeError(f"Privyn MCP error: {parsed['error']}")
        return parsed.get("result", parsed)

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "privyn-autotrader", "version": "0.1.0"},
            },
        )
        self._initialized = True

    def _call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self._ensure_initialized()
        result = self._rpc("tools/call", {"name": name, "arguments": arguments})
        if isinstance(result, dict) and "content" in result:
            for block in result.get("content", []):
                if isinstance(block, dict) and block.get("type") == "text":
                    text = block.get("text", "")
                    try:
                        return json.loads(text)
                    except json.JSONDecodeError:
                        return {"raw_text": text}
        return result if isinstance(result, dict) else {"result": result}


class MockPrivynClient(BasePrivynClient):
    """Offline mock client for dry-run demos and integration tests."""

    def __init__(
        self,
        account: AccountState,
        markets: list[MarketSummary],
        market_details: dict[str, MarketDetail],
        *,
        dry_run: bool = True,
    ) -> None:
        super().__init__(dry_run=dry_run, request_delay_sec=0.0)
        self._account = account
        self._markets = markets
        self._details = market_details
        self.write_calls: list[tuple[str, dict[str, Any]]] = []

    def _call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "get_account":
            return self._account.model_dump()
        if name == "list_markets":
            return {"markets": [m.model_dump() for m in self._markets]}
        if name == "get_market":
            coin = arguments["coin"]
            if coin not in self._details:
                raise KeyError(f"Mock market detail not found for {coin}")
            return self._details[coin].model_dump()
        if name == "get_activity":
            return {"recentTrades": [t.model_dump() for t in self._account.recentTrades]}
        self.write_calls.append((name, dict(arguments)))
        return {"ok": True, "tool": name, "arguments": arguments}

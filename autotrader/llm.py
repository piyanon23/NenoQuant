"""Zero-dependency multi-provider LLM adapter for TradingAgents nodes.

Every adapter implements `.invoke(prompt: str) -> LlmResponse` matching
`autotrader/agents/state.py:invoke_model`.

Supported providers (configured in `autotrader/config.yaml` -> `llm.provider`):
- `openai`       (OPENAI_API_KEY)
- `deepseek`     (DEEPSEEK_API_KEY)
- `google_genai` (GEMINI_API_KEY)
- `anthropic`    (ANTHROPIC_API_KEY)
- `ollama`       (local Ollama at OLLAMA_HOST or http://localhost:11434)
- `codex_cli`    (local `codex exec` using existing `codex login` session)
"""
from __future__ import annotations

import json
import os
import shutil
import ssl
import subprocess
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from autotrader.mcp_client import _load_dotenv
from autotrader.schemas import AutotraderConfig


def _ssl_context() -> ssl.SSLContext:
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


@dataclass
class LlmResponse:
    content: str


def _post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout_sec: float = 60.0,
) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec, context=_ssl_context()) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"LLM HTTP {exc.code}: {detail}") from exc


class OpenAICompatChatModel:
    """OpenAI / DeepSeek / OpenAI-compatible Chat Completions client."""

    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        base_url: str = "https://api.openai.com/v1",
        temperature: float = 0.2,
        timeout_sec: float = 60.0,
    ) -> None:
        self.model = model
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.temperature = temperature
        self.timeout_sec = timeout_sec

    def invoke(self, prompt: str) -> LlmResponse:
        url = f"{self.base_url}/chat/completions"
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": self.temperature,
        }
        data = _post_json(
            url,
            payload,
            headers={"Authorization": f"Bearer {self.api_key}"},
            timeout_sec=self.timeout_sec,
        )
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("Empty choices from OpenAI-compatible API.")
        content = choices[0].get("message", {}).get("content", "")
        return LlmResponse(content=str(content))


class GeminiChatModel:
    """Google Gemini REST API client (`generateContent`)."""

    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        temperature: float = 0.2,
        timeout_sec: float = 60.0,
    ) -> None:
        self.model = model
        self.api_key = api_key
        self.temperature = temperature
        self.timeout_sec = timeout_sec

    def invoke(self, prompt: str) -> LlmResponse:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:generateContent?key={self.api_key}"
        )
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": self.temperature},
        }
        data = _post_json(url, payload, headers={}, timeout_sec=self.timeout_sec)
        candidates = data.get("candidates") or []
        if not candidates:
            raise RuntimeError("Empty candidates from Gemini API.")
        parts = candidates[0].get("content", {}).get("parts") or []
        text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))
        return LlmResponse(content=text)


class AnthropicChatModel:
    """Anthropic Messages API client."""

    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        temperature: float = 0.2,
        max_tokens: int = 1200,
        timeout_sec: float = 60.0,
    ) -> None:
        self.model = model
        self.api_key = api_key
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout_sec = timeout_sec

    def invoke(self, prompt: str) -> LlmResponse:
        url = "https://api.anthropic.com/v1/messages"
        payload = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "messages": [{"role": "user", "content": prompt}],
        }
        data = _post_json(
            url,
            payload,
            headers={
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
            },
            timeout_sec=self.timeout_sec,
        )
        blocks = data.get("content") or []
        text = "".join(
            str(b.get("text", ""))
            for b in blocks
            if isinstance(b, dict) and b.get("type") == "text"
        )
        return LlmResponse(content=text)


class OllamaChatModel:
    """Local Ollama chat API client."""

    def __init__(
        self,
        *,
        model: str,
        host: str = "http://localhost:11434",
        temperature: float = 0.2,
        timeout_sec: float = 120.0,
    ) -> None:
        self.model = model
        self.host = host.rstrip("/")
        self.temperature = temperature
        self.timeout_sec = timeout_sec

    def invoke(self, prompt: str) -> LlmResponse:
        url = f"{self.host}/api/chat"
        payload = {
            "model": self.model,
            "stream": False,
            "options": {"temperature": self.temperature},
            "messages": [{"role": "user", "content": prompt}],
        }
        data = _post_json(url, payload, headers={}, timeout_sec=self.timeout_sec)
        content = data.get("message", {}).get("content", "")
        return LlmResponse(content=str(content))


class CodexCliChatModel:
    """Invokes local `codex exec` (read-only, ephemeral) using user's Codex login."""

    def __init__(self, *, model: str = "", timeout_sec: float = 120.0) -> None:
        self.model = model
        self.timeout_sec = timeout_sec

    def invoke(self, prompt: str) -> LlmResponse:
        codex_bin = shutil.which("codex")
        if not codex_bin:
            raise RuntimeError("`codex` CLI not found in PATH.")

        with tempfile.NamedTemporaryFile(mode="w+", suffix=".txt", delete=False) as tf:
            out_file = Path(tf.name)
        try:
            cmd = [
                codex_bin,
                "exec",
                "--ephemeral",
                "--sandbox",
                "read-only",
                "--skip-git-repo-check",
                "-o",
                str(out_file),
            ]
            if self.model:
                cmd.extend(["-m", self.model])
            cmd.append("-")

            proc = subprocess.run(
                cmd,
                input=prompt,
                text=True,
                capture_output=True,
                timeout=self.timeout_sec,
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"codex exec failed ({proc.returncode}): {proc.stderr[:250]}")
            text = out_file.read_text(encoding="utf-8").strip() if out_file.exists() else ""
            if not text:
                text = proc.stdout.strip()
            return LlmResponse(content=text)
        finally:
            try:
                out_file.unlink(missing_ok=True)
            except OSError:
                pass


def _env_get(key: str, dotenv: dict[str, str]) -> str:
    return (os.environ.get(key) or dotenv.get(key) or "").strip()


def build_llm_pair(
    config: AutotraderConfig,
    *,
    env_path: Path | None = None,
) -> tuple[Any, Any]:
    """Instantiate `(quick_llm, deep_llm)` from `config.llm` and `.env`.

    Returns `(None, None)` if the configured provider's API key / binary is missing,
    allowing the graph to safely fall back to HOLD without crashing.
    """
    dotenv = _load_dotenv(env_path)
    provider = config.llm.provider.lower().strip()
    temp = config.llm.temperature
    quick_name = config.llm.quick_model
    deep_name = config.llm.deep_model

    if provider == "openai":
        key = _env_get("OPENAI_API_KEY", dotenv)
        if not key:
            return None, None
        base_url = _env_get("OPENAI_BASE_URL", dotenv) or "https://api.openai.com/v1"
        return (
            OpenAICompatChatModel(model=quick_name, api_key=key, base_url=base_url, temperature=temp),
            OpenAICompatChatModel(model=deep_name, api_key=key, base_url=base_url, temperature=temp),
        )

    if provider == "deepseek":
        key = _env_get("DEEPSEEK_API_KEY", dotenv)
        if not key:
            return None, None
        base_url = _env_get("DEEPSEEK_BASE_URL", dotenv) or "https://api.deepseek.com"
        return (
            OpenAICompatChatModel(model=quick_name, api_key=key, base_url=base_url, temperature=temp),
            OpenAICompatChatModel(model=deep_name, api_key=key, base_url=base_url, temperature=temp),
        )

    if provider in ("google_genai", "gemini"):
        key = _env_get("GEMINI_API_KEY", dotenv) or _env_get("GOOGLE_API_KEY", dotenv)
        if not key:
            return None, None
        return (
            GeminiChatModel(model=quick_name, api_key=key, temperature=temp),
            GeminiChatModel(model=deep_name, api_key=key, temperature=temp),
        )

    if provider == "anthropic":
        key = _env_get("ANTHROPIC_API_KEY", dotenv)
        if not key:
            return None, None
        return (
            AnthropicChatModel(model=quick_name, api_key=key, temperature=temp),
            AnthropicChatModel(model=deep_name, api_key=key, temperature=temp),
        )

    if provider == "ollama":
        host = _env_get("OLLAMA_HOST", dotenv) or "http://localhost:11434"
        return (
            OllamaChatModel(model=quick_name, host=host, temperature=temp),
            OllamaChatModel(model=deep_name, host=host, temperature=temp),
        )

    if provider == "codex_cli":
        if not shutil.which("codex"):
            return None, None
        return (
            CodexCliChatModel(model=quick_name),
            CodexCliChatModel(model=deep_name),
        )

    return None, None

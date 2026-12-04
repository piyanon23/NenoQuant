"""Unit tests for the zero-dependency multi-provider LLM adapter."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from autotrader.llm import (
    AnthropicChatModel,
    CodexCliChatModel,
    GeminiChatModel,
    OllamaChatModel,
    OpenAICompatChatModel,
    build_llm_pair,
)
from autotrader.schemas import AutotraderConfig


def _mock_urlopen_json(payload: dict) -> MagicMock:
    cm = MagicMock()
    resp = MagicMock()
    resp.read.return_value = json.dumps(payload).encode("utf-8")
    cm.__enter__.return_value = resp
    cm.__exit__.return_value = False
    return cm


class TestLlmAdapters(unittest.TestCase):
    def test_openai_compat_invoke(self) -> None:
        model = OpenAICompatChatModel(model="gpt-4o-mini", api_key="sk-test")
        with patch(
            "urllib.request.urlopen",
            return_value=_mock_urlopen_json({"choices": [{"message": {"content": "bullish setup"}}]}),
        ):
            res = model.invoke("analyze SOL")
        self.assertEqual(res.content, "bullish setup")

    def test_gemini_invoke(self) -> None:
        model = GeminiChatModel(model="gemini-2.5-flash", api_key="gem-test")
        with patch(
            "urllib.request.urlopen",
            return_value=_mock_urlopen_json(
                {"candidates": [{"content": {"parts": [{"text": "gemini reply"}]}}]}
            ),
        ):
            res = model.invoke("analyze BTC")
        self.assertEqual(res.content, "gemini reply")

    def test_anthropic_invoke(self) -> None:
        model = AnthropicChatModel(model="claude-3-5-haiku-latest", api_key="ant-test")
        with patch(
            "urllib.request.urlopen",
            return_value=_mock_urlopen_json({"content": [{"type": "text", "text": "claude reply"}]}),
        ):
            res = model.invoke("analyze ETH")
        self.assertEqual(res.content, "claude reply")

    def test_ollama_invoke(self) -> None:
        model = OllamaChatModel(model="qwen2.5:14b")
        with patch(
            "urllib.request.urlopen",
            return_value=_mock_urlopen_json({"message": {"content": "ollama reply"}}),
        ):
            res = model.invoke("analyze HYPE")
        self.assertEqual(res.content, "ollama reply")

    def test_codex_cli_invoke(self) -> None:
        model = CodexCliChatModel(model="gpt-6.2-sol")

        def fake_run(cmd, **kwargs):
            out_idx = cmd.index("-o") + 1
            Path(cmd[out_idx]).write_text("codex reply", encoding="utf-8")
            proc = MagicMock()
            proc.returncode = 0
            proc.stdout = ""
            proc.stderr = ""
            return proc

        with patch("shutil.which", return_value="/usr/local/bin/codex"), patch(
            "subprocess.run", side_effect=fake_run
        ):
            res = model.invoke("analyze SOL")
        self.assertEqual(res.content, "codex reply")

    def test_build_llm_pair_reads_dotenv_and_handles_missing_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text("GEMINI_API_KEY=test-key\n", encoding="utf-8")

            cfg = AutotraderConfig()
            cfg.llm.provider = "google_genai"
            with patch.dict("os.environ", {}, clear=True):
                q, d = build_llm_pair(cfg, env_path=env_path)
            self.assertIsInstance(q, GeminiChatModel)
            self.assertIsInstance(d, GeminiChatModel)

            cfg.llm.provider = "anthropic"
            with patch.dict("os.environ", {}, clear=True):
                q2, d2 = build_llm_pair(cfg, env_path=env_path)
            self.assertIsNone(q2)
            self.assertIsNone(d2)


if __name__ == "__main__":
    unittest.main()

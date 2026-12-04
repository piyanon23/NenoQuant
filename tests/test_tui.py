"""Unit tests for the interactive Rich TUI and settings persistence."""
from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path

from rich.console import Console

from autotrader.schemas import AutotraderConfig, load_config
from autotrader.storage import DecisionStore
from autotrader.tui import (
    apply_risk_preset,
    get_env_status,
    render_dashboard,
    render_recent_decisions,
    save_config,
    upsert_env_key,
)


class TestTuiHelpers(unittest.TestCase):
    def test_save_and_reload_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.yaml"
            cfg = apply_risk_preset(AutotraderConfig(), "aggressive")
            cfg.schedule_interval_minutes = 30
            save_config(cfg, cfg_path)

            reloaded = load_config(cfg_path)
            self.assertEqual(reloaded.risk.profile, "aggressive")
            self.assertEqual(reloaded.risk.max_leverage_cap, 40)
            self.assertEqual(reloaded.risk.margin_allocation_pct, 0.88)
            self.assertEqual(reloaded.schedule_interval_minutes, 30)

    def test_upsert_env_key_preserves_other_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text("# comment\nFOO=bar\nOPENAI_API_KEY=old\n", encoding="utf-8")

            upsert_env_key("OPENAI_API_KEY", "new-secret", env_path)
            upsert_env_key("PRIVYN_MCP_URL", "https://mcp.example/privyn", env_path)

            text = env_path.read_text(encoding="utf-8")
            self.assertIn("# comment", text)
            self.assertIn("FOO=bar", text)
            self.assertIn("OPENAI_API_KEY=new-secret", text)
            self.assertNotIn("OPENAI_API_KEY=old", text)
            self.assertIn("PRIVYN_MCP_URL=https://mcp.example/privyn", text)

            status = get_env_status(env_path)
            self.assertTrue(status["PRIVYN_MCP_URL"])
            self.assertTrue(status["OPENAI_API_KEY"])

    def test_render_dashboard_and_recent_decisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = DecisionStore(
                sqlite_path=Path(tmp) / "trades.db",
                jsonl_path=Path(tmp) / "decisions.jsonl",
            )
            buf = io.StringIO()
            console = Console(file=buf, width=110, force_terminal=False)
            en_cfg = AutotraderConfig(language="en")
            render_dashboard(console, en_cfg, store, env_path=Path(tmp) / ".env")
            render_recent_decisions(console, store, limit=5, config=en_cfg)

            rendered = buf.getvalue()
            self.assertIn("NENOQUANT", rendered)
            self.assertIn("Risk & Sizing", rendered)
            self.assertIn("Status & Stats", rendered)
            self.assertIn("Recent Decisions", rendered)

            buf_th = io.StringIO()
            console_th = Console(file=buf_th, width=110, force_terminal=False)
            th_cfg = AutotraderConfig(language="th")
            render_dashboard(console_th, th_cfg, store, env_path=Path(tmp) / ".env")
            render_recent_decisions(console_th, store, limit=5, config=th_cfg)
            rendered_th = buf_th.getvalue()
            self.assertIn("ความเสี่ยง", rendered_th)
            self.assertIn("ประวัติการตัดสินใจล่าสุด", rendered_th)


if __name__ == "__main__":
    unittest.main()

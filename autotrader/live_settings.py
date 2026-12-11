"""Persistent settings, strategy presets, and MCP config for privyn_live_i05 & TUI.

Settings live in `config/live_settings.json` at the project root.
Preset #1 (`live_combo_v1`) is always the current approved live combo:
    I05 BTC VWAP Scalp + J01 Regime Switch 15m + F01 ZScore VWAP 2.0
    (1 position max, 80% margin, 15m loss-only cooldown).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SETTINGS_PATH = PROJECT_ROOT / "config" / "live_settings.json"

DEFAULT_MCP: dict[str, Any] = {
    "url": "https://api.privyn.xyz/mcp",
    "agent_name": "อีโตโย่พาซิ่ง",
    "mode": "real",
    "token_source": "vault:PRIVYN_NEW_MCP_TOKEN",
}

DEFAULT_SETTINGS: dict[str, Any] = {
    "active_preset": "live_combo_v1",
    "mcp": dict(DEFAULT_MCP),
    "presets": {
        "live_combo_v1": {
            "name": "Current Live Combo (I05 + J01 + F01 + B05)",
            "description": "กลยุทธ์หลักปัจจุบัน: I05 (5m) + J01/F01/B05 (15m), Margin 80%, Cooldown 15m เฉพาะไม้แพ้",
            "strategies": ["I05", "J01", "F01", "B05"],
            "margin_fraction": 0.80,
            "cooldown_seconds": 900,
            "cooldown_loss_only": True,
            "max_positions": 1,
            "poll_seconds": 30,
        },
        "j01_f01_15m": {
            "name": "15m Swing Only (J01 + F01)",
            "description": "ตัด I05 5m ออก เหลือเฉพาะ 15m (J01 + F01), Margin 80%, Cooldown 15m เฉพาะไม้แพ้",
            "strategies": ["J01", "F01"],
            "margin_fraction": 0.80,
            "cooldown_seconds": 900,
            "cooldown_loss_only": True,
            "max_positions": 1,
            "poll_seconds": 30,
        },
        "i05_btc_only": {
            "name": "I05 BTC Scalp Only",
            "description": "เทรดเฉพาะ BTC 5m ด้วยสูตร I05, Margin 80%, Cooldown 15m เฉพาะไม้แพ้",
            "strategies": ["I05"],
            "margin_fraction": 0.80,
            "cooldown_seconds": 900,
            "cooldown_loss_only": True,
            "max_positions": 1,
            "poll_seconds": 30,
        },
        "conservative_50": {
            "name": "Conservative Combo (Margin 50%)",
            "description": "3 สูตรเดิม (I05 + J01 + F01) แต่ลด Margin ลงเหลือ 50% และพัก 30m เมื่อแพ้",
            "strategies": ["I05", "J01", "F01"],
            "margin_fraction": 0.50,
            "cooldown_seconds": 1800,
            "cooldown_loss_only": True,
            "max_positions": 1,
            "poll_seconds": 30,
        },
    },
}


def save_settings(data: dict[str, Any], path: Path = SETTINGS_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def ensure_settings_file(path: Path = SETTINGS_PATH) -> dict[str, Any]:
    if not path.exists():
        data = json.loads(json.dumps(DEFAULT_SETTINGS))
        save_settings(data, path)
        return data
    data = load_settings(path)
    changed = False
    if "mcp" not in data or not isinstance(data["mcp"], dict):
        data["mcp"] = dict(DEFAULT_MCP)
        changed = True
    else:
        for k, v in DEFAULT_MCP.items():
            if k not in data["mcp"]:
                data["mcp"][k] = v
                changed = True
    if changed:
        save_settings(data, path)
    return data


def load_settings(path: Path = SETTINGS_PATH) -> dict[str, Any]:
    if not path.exists():
        return json.loads(json.dumps(DEFAULT_SETTINGS))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "presets" not in data:
            return json.loads(json.dumps(DEFAULT_SETTINGS))
        if "mcp" not in data or not isinstance(data["mcp"], dict):
            data["mcp"] = dict(DEFAULT_MCP)
        return data
    except Exception:
        return json.loads(json.dumps(DEFAULT_SETTINGS))


def get_active_preset(path: Path = SETTINGS_PATH) -> tuple[str, dict[str, Any]]:
    data = load_settings(path)
    presets = data.get("presets") or DEFAULT_SETTINGS["presets"]
    active_id = str(data.get("active_preset") or "live_combo_v1")
    if active_id not in presets:
        active_id = next(iter(presets.keys()))
    return active_id, dict(presets[active_id])


def get_mcp_config(path: Path = SETTINGS_PATH) -> dict[str, Any]:
    data = load_settings(path)
    mcp = dict(DEFAULT_MCP)
    mcp.update(data.get("mcp") or {})
    return mcp


def set_active_preset(preset_id: str, path: Path = SETTINGS_PATH) -> dict[str, Any]:
    data = ensure_settings_file(path)
    presets = data.get("presets") or {}
    if preset_id not in presets:
        raise KeyError(f"Unknown preset '{preset_id}'. Available: {', '.join(presets.keys())}")
    data["active_preset"] = preset_id
    save_settings(data, path)
    return dict(presets[preset_id])


def update_preset_field(
    preset_id: str,
    field: str,
    value: Any,
    path: Path = SETTINGS_PATH,
) -> dict[str, Any]:
    data = ensure_settings_file(path)
    presets = data.get("presets") or {}
    if preset_id not in presets:
        raise KeyError(f"Unknown preset '{preset_id}'")
    presets[preset_id][field] = value
    save_settings(data, path)
    return dict(presets[preset_id])


def update_mcp_field(field: str, value: Any, path: Path = SETTINGS_PATH) -> dict[str, Any]:
    data = ensure_settings_file(path)
    mcp = data.setdefault("mcp", dict(DEFAULT_MCP))
    mcp[field] = value
    save_settings(data, path)
    return dict(mcp)

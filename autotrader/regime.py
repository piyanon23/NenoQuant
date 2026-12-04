"""Wrapper around `skills/crypto-regime-analyzer` with daily caching & safe fallback."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from autotrader.schemas import RegimeSnapshot

REPO_ROOT = Path(__file__).resolve().parent.parent
REGIME_SCRIPT = REPO_ROOT / "skills" / "crypto-regime-analyzer" / "scripts" / "crypto_regime_analyzer.py"


def get_crypto_regime(
    *,
    output_dir: Path | None = None,
    cache_dir: Path | None = None,
    top_n: int = 20,
    timeout_sec: int = 300,
    use_cached_report_if_today: bool = True,
) -> RegimeSnapshot:
    """Run (or read today's cached) crypto-regime-analyzer and return a `RegimeSnapshot`.

    Never raises on network/rate-limit failure; returns a neutral fallback snapshot
    with `available=False` so the trading loop can continue safely.
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out_dir = output_dir or (REPO_ROOT / "reports" / f"regime-{today}")
    report_json = out_dir / "crypto_regime.json"

    if use_cached_report_if_today and report_json.exists():
        try:
            return _parse_regime_json(report_json)
        except Exception:
            pass

    if not REGIME_SCRIPT.exists():
        return RegimeSnapshot(
            score=50.0,
            zone="NEUTRAL",
            guidance="crypto-regime-analyzer script not found; defaulting to NEUTRAL.",
            timestamp=datetime.now(timezone.utc).isoformat(),
            available=False,
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        str(REGIME_SCRIPT),
        "--output-dir",
        str(out_dir),
        "--top-n",
        str(top_n),
        "--quiet",
    ]
    if cache_dir is not None:
        cmd.extend(["--cache-dir", str(cache_dir)])

    try:
        subprocess.run(cmd, check=True, timeout=timeout_sec, capture_output=True, text=True)
        if report_json.exists():
            return _parse_regime_json(report_json)
    except Exception as exc:
        return RegimeSnapshot(
            score=50.0,
            zone="NEUTRAL",
            guidance=f"Regime analyzer unavailable ({exc}); defaulting to NEUTRAL.",
            timestamp=datetime.now(timezone.utc).isoformat(),
            available=False,
        )

    return RegimeSnapshot(
        score=50.0,
        zone="NEUTRAL",
        guidance="No regime report emitted; defaulting to NEUTRAL.",
        timestamp=datetime.now(timezone.utc).isoformat(),
        available=False,
    )


def _parse_regime_json(path: Path) -> RegimeSnapshot:
    data = json.loads(path.read_text(encoding="utf-8"))
    composite = data.get("composite", {})
    raw_zone = str(composite.get("zone", "NEUTRAL")).upper()
    if raw_zone not in ("RISK_ON", "NEUTRAL", "RISK_OFF"):
        raw_zone = "NEUTRAL"
    return RegimeSnapshot(
        score=float(composite.get("score", 50.0)),
        zone=raw_zone,  # type: ignore[arg-type]
        guidance=str(composite.get("guidance", "")),
        components=data.get("components", {}),
        timestamp=str(data.get("metadata", {}).get("generated_at", datetime.now(timezone.utc).isoformat())),
        available=True,
    )

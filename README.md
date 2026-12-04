# ⚡ NenoQuant

Hybrid Crypto Perpetuals Auto-Trader combining **empirically backtested quantitative strategies**, **Hyperliquid Public API + L2 Orderbook Imbalance (OBI)**, **TradingAgents Multi-Agent Debate (optional)**, **Deterministic Hard Guardrails**, and **Privyn MCP Execution**.

---

## Features

- **Direct Hyperliquid Market Data (`autotrader/hyperliquid_client.py`):** Free, keyless `metaAndAssetCtxs`, OHLCV `candleSnapshot` (`5m/15m/1h/4h`), shared cross-process disk cache, automatic HTTP 429 retry, and live `l2Book` Top-5 Orderbook Imbalance (OBI) gate.
- **Plan 2 Quantitative Signal Engine (`autotrader/plan2_signals.py`):**
  - `rs_leader_laggard` — 4H Supertrend + Cross-Sectional 24h RS Leader/Laggard rotation
  - `ensemble_st_hma` — Supertrend + EMA200 + Hull MA(21) + EMA20 pullback sniper
  - `hull_keltner_pullback` — High win-rate Hull MA + Keltner Mid pullback
  - `supertrend_ema` + `squeeze_breakout` + `CHOP(14) > 58` Hard Chop Gate
- **3 Decision Modes (`config.yaml`):**
  - `rule_only` — 0 LLM calls, deterministic, ~2s cycle time
  - `single_veto` — 1 quick LLM sanity-check call to veto structural traps
  - `multi_agent` — Full LangGraph Bull vs Bear debate (`TradingAgents` style)
- **3 Trading Risk Presets:** `conservative` (5 majors, 5x), `balanced` (10 majors, 10x), `aggressive` (high-conviction).
- **Interactive Rich Terminal UI (`python3 -m autotrader`):** Arrow-key (`↑/↓ + Enter`) control center, TH ⇄ EN language switcher, live Privyn + Local Paper P/L tables, settings editor, and 9-strategy Backtest Arena.
- **Hard Guardrails & Paper P/L Tracker:** Enforces min order size (`$11`), max leverage, ATR sanity check, R:R floor, daily loss stop, per-coin cooldown, and hit-and-lock breakeven trailing stops.

---

## Quick Start

```bash
# 1. Clone & enter repo
git clone https://github.com/piyanon23/NenoQuant.git
cd NenoQuant

# 2. Configure environment variables
cp .env.example .env
# Edit .env with your PRIVYN_MCP_URL, PRIVYN_MCP_TOKEN, and TELEGRAM_BOT_TOKEN

# 3. Install dependencies (Python 3.10+)
pip install -r requirements-autotrader.txt

# 4. Launch Interactive Terminal UI (Arrow keys + Enter)
python3 -m autotrader
```

### CLI Commands

```bash
# Run continuous Auto-Loop (Hyperliquid data + Privyn execution, prevents macOS sleep)
caffeinate -i python3 -m autotrader.runner --loop --hyperliquid --live

# Run safe local Paper $100 Dry-Run loop
python3 -m autotrader.runner --loop --hyperliquid --dry-run

# Run 9-Strategy Backtest Arena on live Hyperliquid historical candles
python3 -m autotrader.backtest --coins BTC,ETH,SOL,HYPE,DOGE --interval 1h --days 60

# Run full unit test suite (zero external API calls)
python3 -m unittest discover -s tests -v
```

---

## Documentation & Knowledge Base

- **[docs/KNOWLEDGE_BASE.md](docs/KNOWLEDGE_BASE.md)** — Complete architecture, real-world lessons & post-mortems, Privyn rules, and **New Machine / Cloud Migration Checklist**.
- **[docs/PLAN2_STRATEGY_RESEARCH.md](docs/PLAN2_STRATEGY_RESEARCH.md)** — Empirical Hyperliquid backtest benchmark across 22 GitHub & quant strategies (`1h 60d` + `15m 30d`).
- **[AUTO_TRADE_PLAN.md](AUTO_TRADE_PLAN.md)** — Original system design & Antigravity/Codex parallel workflow plan.
- **[AGENTS.md](AGENTS.md)** — Shared Pydantic contracts and collaboration rules for AI coding agents.

---

## Disclaimer

For quantitative research and educational use only. Cryptocurrency perpetual futures carry high risk of loss. Always validate with `DRY_RUN` and paper trading before deploying live capital.

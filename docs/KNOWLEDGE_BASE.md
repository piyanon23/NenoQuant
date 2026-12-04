# ⚡ NenoQuant — Complete Knowledge Base & Machine Migration Guide

เอกสารนี้รวบรวมความรู้ทั้งหมด สถาปัตยกรรม บทเรียนจากการรันจริง และคู่มือย้ายเครื่อง/ขึ้น Cloud สำหรับโปรเจกต์ **NenoQuant** (`https://github.com/piyanon23/NenoQuant.git`)

---

## 1. แผนที่โครงสร้างโค้ด (Module Map)

```text
NenoQuant/
├── README.md                       # คู่มือเริ่มใช้งานด่วน
├── AUTO_TRADE_PLAN.md              # แผนออกแบบระบบและแผนแบ่งงาน Antigravity + Codex
├── AGENTS.md                       # สัญญากลาง (Shared Contract) สำหรับ AI Agents
├── docs/
│   ├── KNOWLEDGE_BASE.md           # เอกสารนี้ (ความรู้ทั้งหมด + คู่มือย้ายเครื่อง)
│   └── PLAN2_STRATEGY_RESEARCH.md  # ผล Backtest 22 กลยุทธ์บนกราฟจริง Hyperliquid
├── requirements-autotrader.txt     # Python dependencies
├── .env.example                    # ตัวอย่างตัวแปรความลับ (ก๊อปเป็น .env เอง ห้าม commit)
├── autotrader/
│   ├── __main__.py                 # Entry point: `python3 -m autotrader` (เปิด TUI)
│   ├── config.yaml                 # ค่าตั้งต้นหลัก (แก้ผ่าน TUI หรือไฟล์ตรงได้)
│   ├── configs/                    # โปรไฟล์แยกฐานข้อมูลสำหรับรันหลายโหมดพร้อมกัน
│   │   ├── conservative.yaml       # เสี่ยงต่ำ (5 เหรียญหลัก, 5x, 20% margin)
│   │   ├── balanced.yaml           # สมดุล (10 เหรียญใหญ่, 10x, 25% margin)
│   │   └── aggressive.yaml         # เสี่ยงสูง (40x, 88% margin, 1 ไม้)
│   ├── schemas.py                  # Pydantic v2 models กลาง (ตรงกับ JSON จริงของ Privyn)
│   ├── hyperliquid_client.py       # ดึงราคา/แท่งเทียน/L2 Book ตรงจาก Hyperliquid (ฟรี, cache 2m, retry 429)
│   ├── mcp_client.py               # ต่อ Privyn MCP Server (JSON-RPC 2.0 + certifi SSL + margin retry)
│   ├── regime.py                   # เชื่อม crypto-regime-analyzer (cache รายวัน, fallback NEUTRAL)
│   ├── screener.py                 # 3-Bucket Scanner + Whitelist + Playbook A/B/C + Anti-Chop
│   ├── plan2_signals.py            # Plan 2: rs_leader_laggard, ensemble_st_hma, hull_keltner, CHOP, OBI Gate
│   ├── decision_engine.py          # ตัวเลือก 3 โหมด: rule_only / single_veto / multi_agent + supertrend_ema
│   ├── agents/                     # โครง LangGraph TradingAgents (Analysts -> Bull/Bear -> Trader -> Risk)
│   ├── llm.py                      # Zero-dep LLM adapter (codex_cli, openai, google_genai, anthropic, deepseek, ollama)
│   ├── guardrails.py               # กฎเหล็กฝั่งโค้ด (min $11, max SL, ATR sanity, R:R, cooldown, daily loss)
│   ├── position_manager.py         # ดูแลไม้เดิม (Equity Target Guard, Breakeven Lock, Reversal Exit)
│   ├── paper_broker.py             # Local SQLite Paper Portfolio + คำนวณ P/L รายไม้ (หัก fee 0.035%/ขา)
│   ├── storage.py                  # DecisionStore (SQLite + JSONL audit log + per-coin cooldown lookup)
│   ├── notifier.py                 # ส่งแจ้งเตือน Telegram ตรงผ่าน Bot API (ไม่ต้องพึ่งสคริปต์ภายนอก)
│   ├── backtest.py                 # 9-Strategy Backtest Arena บนแท่งเทียนจริงของ Hyperliquid
│   ├── runner.py                   # CLI Orchestrator (`--once`, `--loop`, `--hyperliquid`, `--dry-run`, `--live`)
│   └── tui.py                      # Interactive Rich TUI (ลูกศร ↑/↓ + Enter, สลับภาษา TH ⇄ EN, ดู Privyn+Paper P/L)
└── tests/                          # Unit tests 86 ตัว (รัน offline 100% ผ่าน `unittest`)
```

---

## 2. บทเรียนสำคัญจากการรันจริง (Real-World Lessons & Post-Mortems)

### 2.1 กฎและข้อผิดพลาดของ Privyn MCP ที่ต้องจำ
1. **ต้องใช้ Trade Token (Read & Trade) เท่านั้น:**
   - ถ้าสร้าง Token ผิดเป็น Read-only Privyn จะคืน `This token can only read. Create a trade token in Privyn to let your agent trade.`
   - ต้องเปิดสวิตช์ **AI Trade = ON** ในแอป Privyn ด้วย ไม่งั้นจะคืน `ai_trade_off`
   - `runner.py` ตรวจจับ `raw_text` refusal จาก Privyn แล้ว จะไม่ขึ้น `EXEC` หลอกตา
2. **กฎเหล็กของ `set_protection`:**
   - `stopLossPct` และ `takeProfitPct` ของ `set_protection` วัดเป็น **`%` จากราคาตลาดปัจจุบัน (CURRENT price)** ไม่ใช่จากราคาทุน (`entryPx`) — `position_manager.py` คำนวณแปลงให้แล้ว
3. **ขั้นต่ำของออเดอร์ (`minOrderUsd = $11`):**
   - ถ้า `freeMarginUsd * maxLeverage * 0.90 < $11` จะเปิดไม่ได้เลย (เช่น พอร์ตมี `$0.13` จะสแกนได้ 0 เหรียญ)
4. **Auto-Split TP ของ Privyn:**
   - Privyn แบ่งขาย TP อัตโนมัติ `50% / 30% / 20%`

### 2.2 ทำไมต้องล็อก Whitelist 10 เหรียญใหญ่ & ลด Breakeven เหลือ 12%
- **ผล Post-mortem จากการเทสคืนแรก (โหมด Aggressive เดิมที่เปิดสแกนทั้งตลาด):**
  - ไม้ที่แพ้ติดกัน (`WLFI`, `ALGO`, `ASTER`, `STRK`) ล้วนเป็น **เหรียญเล็ก `5x`** ที่ไส้เทียนสับขาหลอกกวาด SL บ่อย (`-$221.56` simulated + `-$39.87` บน `ASTER` paper)
  - ไม้ `ASTER 5x SHORT` เคยวิ่งบวกสูงสุด **`+$19.80`** แต่ยังไม่ถึงเกณฑ์ `breakeven_trigger_roe_pct: 30%` (ที่ `5x` ต้องวิ่ง `+6%` ถึงจะล็อกทุน!) เลยกลับตัวมากิน SL `-$39.87`
- **การแก้ไขที่ทำไว้แล้วใน `autotrader/config.yaml`:**
  - ล็อก **`whitelist_coins: [BTC, ETH, SOL, HYPE, DOGE, XRP, SUI, AVAX, LINK, NEAR]`** (`min_volume_24h_usdm: 10.0`) ซึ่งเป็นกลุ่มเหรียญสภาพคล่องสูงที่ผ่าน Backtest ชนะจริง (`PF 1.56–1.76`)
  - ปรับ **`breakeven_trigger_roe_pct: 12.0`** เพื่อให้พอบวก ~`+2.4%` ที่ `5x` หรือ `+1.2%` ที่ `10x` รีบเลื่อน SL บังหน้าทุนทันที

### 2.3 การแก้ปัญหาเทคนิคที่เจอระหว่างพัฒนา
- **Hyperliquid `HTTP 429` (Rate Limit ตอนรันหลายแท็บพร้อมกัน):**
  - แก้แล้วใน `hyperliquid_client.py`: เพิ่ม **Shared Disk Cache 120 วินาที** (`data/live_cache/`), ดึงแท่ง `1h` รอบเดียว (`210` แท่ง) ใช้ร่วมกันทั้ง Screener และ Plan 2, และ **Exponential Backoff Retry** (`1.2s → 2.4s → 4.8s`)
  - รอบสแกนที่เหมาะสมที่สุดคือ **`3 นาที`** (พอดีกับแท่ง `5m/15m` และไม่ชน cache 2 นาที)
- **macOS Python 3.14 `SSL: CERTIFICATE_VERIFY_FAILED`:**
  - แก้แล้วในทุก HTTP client (`mcp_client.py`, `hyperliquid_client.py`, `llm.py`, `notifier.py`) โดยใช้ `ssl.create_default_context(cafile=certifi.where())`
- **ข้อควรระวังเมื่อขึ้น Cloud / VPS:**
  - **ห้ามใช้ Server โซน US (สหรัฐอเมริกา)** เพราะ Hyperliquid มี Geo-block IP จาก US — ให้เลือก **Singapore, Tokyo, Osaka หรือ Frankfurt** เท่านั้น
  - ตัวเลือกฟรี 24/7 ที่แนะนำ: **Oracle Cloud Always Free (Singapore/Tokyo)** หรือ VPS ราคาประหยัด ~`$4–$5/เดือน` (Hetzner SG / Vultr / DigitalOcean)

### 2.4 แนวคิด Hybrid (ลดการพึ่ง LLM Agent)
- **`rule_only` (แนะนำหลัก):** โค้ดล้วน 0 LLM calls จบใน 2 วิ เสถียรและ Backtest ได้ 100%
- **`single_veto`:** โค้ดคำนวณทุกอย่างแล้วให้ LLM ตรวจกับดักแค่ 1 call (เร็วกว่า Multi-Agent 5–6 เท่า)
- **`multi_agent`:** โครง `TradingAgents` เต็มรูปแบบ (Bull vs Bear Debate 6 calls — ใช้เวลา ~1–2 นาที/เหรียญ เหมาะกับ `1h/4h` มากกว่า `5m`)

---

## 3. คู่มือย้ายไปเครื่องใหม่ (New Machine Migration Checklist)

ทำตาม 5 ขั้นนี้บนเครื่องใหม่ (macOS หรือ Linux VPS):

```bash
# 1. Clone repo จาก GitHub
git clone https://github.com/piyanon23/NenoQuant.git
cd NenoQuant

# 2. สร้าง Virtual Environment และลงแพ็กเกจ (Python 3.10+)
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-autotrader.txt

# 3. สร้างไฟล์ .env จากตัวอย่าง แล้วใส่ค่าจริง
cp .env.example .env
# แก้ไข .env ใส่:
#   PRIVYN_MCP_URL=https://mcp.privyn.ai/mcp
#   PRIVYN_MCP_TOKEN=<Trade Token จากแอป Privyn (เปิด AI Trade = ON ด้วย)>
#   TELEGRAM_BOT_TOKEN=<Token ของ @nenotrade_bot>
#   (Optional) OPENAI_API_KEY / GEMINI_API_KEY / ANTHROPIC_API_KEY / DEEPSEEK_API_KEY

# 4. รัน Unit Tests ตรวจสอบระบบ (ต้องผ่าน 85/86 หรือ 86/86)
python3 -m unittest discover -s tests -v

# 5. เปิดหน้า Terminal UI (ใช้ลูกศร ↑/↓ + Enter)
python3 -m autotrader
```

### คำสั่งรันที่ใช้งานบ่อย

```bash
# รัน Auto-Loop เฝ้าตลาด Hyperliquid + ยิงเข้า Privyn (กัน Mac หลับด้วย caffeinate -i)
caffeinate -i python3 -m autotrader.runner --loop --hyperliquid --live

# รัน Local Paper $100 Dry-Run (ไม่แตะบัญชี Privyn)
python3 -m autotrader.runner --loop --hyperliquid --dry-run

# รันแยก 3 โหมดแข่งกันพร้อมกัน (Conservative / Balanced / Aggressive)
python3 -m autotrader.runner --config autotrader/configs/conservative.yaml --loop --hyperliquid --dry-run
python3 -m autotrader.runner --config autotrader/configs/balanced.yaml --loop --hyperliquid --dry-run
python3 -m autotrader.runner --config autotrader/configs/aggressive.yaml --loop --hyperliquid --dry-run

# รัน Backtest Arena เทียบ 9 กลยุทธ์บนแท่งเทียนสด Hyperliquid
python3 -m autotrader.backtest --coins BTC,ETH,SOL,HYPE,DOGE --interval 1h --days 60

# เช็คยอดพอร์ต Privyn ไวๆ ใน 1 บรรทัด
python3 -c "from autotrader.mcp_client import PrivynHttpMcpClient; a=PrivynHttpMcpClient(dry_run=True).get_account(); print(f'Equity: \${a.equityUsd:.2f} | 24h PnL: \${a.agent.pnl24hUsd:+.2f} | Open: {len(a.positions)}')"
```

---

## 4. ข้อความส่งต่องานให้ AI Agent บนเครื่องใหม่ (Handoff Prompt)

เมื่อเปิดโปรเจกต์ `NenoQuant` ใน Antigravity / Codex / Claude บนเครื่องใหม่ สามารถพิมพ์สั่ง AI ได้เลยว่า:

> อ่าน `README.md`, `AGENTS.md`, `docs/KNOWLEDGE_BASE.md` และ `docs/PLAN2_STRATEGY_RESEARCH.md` ก่อนเริ่มงาน เพื่อเข้าใจสถาปัตยกรรม NenoQuant, กฎของ Privyn MCP, และผล Backtest ล่าสุดทั้งหมด แล้วรัน `python3 -m unittest discover -s tests` เพื่อยืนยันสภาพแวดล้อม

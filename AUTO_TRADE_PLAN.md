# แผนการสร้างระบบ Crypto Auto-Trade (TradingAgents Hybrid + Privyn MCP)

เอกสารนี้สรุปสถาปัตยกรรม โมดูล และแผนการพัฒนาแบบเป็นขั้นตอน สำหรับสร้างระบบ **Crypto Perpetuals Auto-Trade** โดยผสานจุดแข็งของ:
- **โครง Multi-Agent Debate (`TauricResearch/TradingAgents`)** บน LangGraph เพื่อลดอคติและกรองสัญญาณหลอก
- **Rule-based Screener สาย Perp** (ผสานแก่นจาก `NostalgiaForInfinity` + `moon-dev-ai-agents` + Playbooks ใน `skills/privyn-trading/SKILL.md`)
- **Macro Regime Filter** จาก `skills/crypto-regime-analyzer` ที่มีอยู่ในโปรเจกต์
- **Data & Execution Layer** ผ่าน **`Privyn MCP`** และแจ้งเตือนผ่าน `scripts/notify_telegram.py`

---

## 1. ภาพรวมสถาปัตยกรรม (System Architecture)

```mermaid
flowchart TD
    S["Scheduler (ทุก 15m / 1h)"] --> P1["Phase 1: Read State\nprivyn.get_account() + crypto-regime-analyzer"]
    P1 --> PM{"มี Open Positions อยู่ไหม?"}

    PM -- "มี" --> MAN["Position Manager\n• เช็ค Equity Target Guard\n• Lock Breakeven / Trailing SL\n• ตัดไม้ตาย / Partial TP"]
    MAN --> G1["Hard Guardrails"]
    G1 --> EX1["privyn.set_protection / close_position"]

    PM -- "ไม่มี / ยังมี Margin เหลือ" --> SCR["Phase 2: Rule-based Screener\nprivyn.list_markets() -> 3-Bucket Filter\nprivyn.get_market() (Sequential 1-2/call)"]
    SCR --> TOP{"คัดได้ Top 1-3 A+ Candidates?"}
    TOP -- "ไม่ผ่านเกณฑ์" --> HOLD["Log HOLD + รอรอบถัดไป\n(ไม่เสียค่า LLM)"]
    TOP -- "ผ่านเกณฑ์" --> AG

    subgraph AG["Phase 3: Multi-Agent Brain (LangGraph - TradingAgents Style)"]
        direction TB
        A1["Technical & Structure Analyst\n(5m/15m/1h/4h, EMA, RSI, MACD, BB, VWAP, S/R)"]
        A2["Derivatives & Regime Analyst\n(Funding, OI, Crypto Regime Score)"]
        A1 & A2 --> DB["Bull vs Bear Debate\n(1-2 รอบ หักล้างความเสี่ยง/Fakeout)"]
        DB --> TR["Trader Agent\n(สรุปแผน Entry / SL / TP / Leverage)"]
        TR --> RM["Risk Manager Agent\n(ตรวจเทียบ get_account & R:R -> Structured JSON)"]
    end

    RM --> G2["Phase 4: Deterministic Hard Guardrails\n(โค้ดตรวจกฎเหล็ก ห้าม LLM ข้าม)"]
    G2 -- "Pass & DRY_RUN=false" --> EX2["privyn.open_position()"]
    G2 -- "Pass & DRY_RUN=true" --> SIM["Shadow Trade Log (จำลองออเดอร์)"]
    G2 -- "Reject" --> REJ["Log Rejection Reason"]

    EX1 & EX2 & SIM --> TG["Decision Logger (SQLite/JSONL)\n+ Telegram Alert (scripts/notify_telegram.py)"]
```

### หลักการออกแบบสำคัญ
1. **LLM ไม่มีสิทธิ์กดยิงออเดอร์เองระหว่างคิด:** ทุก Agent เป็น Read-only ทั้งหมด ผลลัพธ์สุดท้ายต้องออกเป็น **Structured JSON (Pydantic)** ส่งต่อให้โค้ด `Hard Guardrails` ตรวจสอบก่อนเรียก `privyn` MCP
2. **ประหยัด Token & ลด Noise:** ใช้โค้ด Python คัดเหรียญด้วยเงื่อนไขชัดเจนก่อน (Screener) ให้ส่งเข้า Multi-Agent Debate เฉพาะเหรียญที่มีลุ้นจริง 1–3 ตัวต่อรอบ
3. **ปลอดภัยด้วย `DRY_RUN=true` เป็นค่าเริ่มต้น:** ทดสอบรันจริงบนข้อมูลสด เก็บ log และส่งแผนเข้า Telegram เพื่อตรวจความแม่นยำก่อนเปิดเทรดเงินจริง

---

## 2. โครงสร้างโฟลเดอร์ที่จะสร้าง

สร้างเป็นแพ็กเกจใหม่ภายใต้ `autotrader/` โดยเรียกใช้ของเดิมที่มีอยู่ใน repo ร่วมด้วย:

```text
privyn-ejungrai/
├── AUTO_TRADE_PLAN.md              # เอกสารแผนนี้
├── .env                            # API keys (LLM, Telegram, Privyn MCP config)
├── scripts/
│   └── notify_telegram.py          # (มีอยู่แล้ว) ส่งแจ้งเตือน Telegram
├── skills/
│   ├── crypto-regime-analyzer/     # (มีอยู่แล้ว) วิเคราะห์สภาวะตลาดรวม 0-100
│   └── privyn-trading/             # (มีอยู่แล้ว) กฎและ Playbooks ของ Privyn
└── autotrader/                     # [สร้างใหม่] ระบบ Auto-Trade หลัก
    ├── config.yaml                 # ตั้งค่า Risk, Leverage, Playbooks, Dry-Run, Schedule
    ├── schemas.py                  # Pydantic models (MarketSnapshot, TradeDecision, GuardrailResult)
    ├── mcp_client.py               # ตัวเชื่อมต่อ Privyn MCP (รองรับ rate-limit & dry-run)
    ├── regime.py                   # Wrapper เรียก crypto_regime_analyzer.py (cache รายวัน)
    ├── screener.py                 # 3-Bucket Scanner + Playbook A/B/C + Anti-Chop/Anti-Pump
    ├── position_manager.py         # บริหาร position เดิม (Breakeven, Trail SL, Target Guard)
    ├── agents/                     # โครง LangGraph แนว TradingAgents (Crypto Edition)
    │   ├── state.py                # LangGraph State schema
    │   ├── analysts.py             # Technical/Structure Analyst + Derivatives/Regime Analyst
    │   ├── researchers.py          # Bull Researcher vs Bear Researcher
    │   ├── trader_risk.py          # Trader Agent + Risk Manager (ออก Structured JSON)
    │   └── graph.py                # ประกอบ LangGraph workflow
    ├── guardrails.py               # กฎเหล็กฝั่งโค้ด (SL/TP, Max Loss, Cooldown, Min $11)
    ├── storage.py                  # บันทึก Decision Log & Performance ลง SQLite + JSONL
    ├── notifier.py                 # Wrapper เรียก scripts/notify_telegram.py
    └── runner.py                   # Entry point (รัน 1 รอบ หรือ Loop / Cron / launchd)
```

---

## 3. รายละเอียดแต่ละโมดูล

### 3.1 Privyn MCP Client (`autotrader/mcp_client.py`)
- เชื่อมต่อ `privyn` MCP Server เพื่อเรียกใช้ 6 tools หลัก:
  - Read: `get_account`, `list_markets`, `get_market`, `get_activity`
  - Write: `open_position`, `set_protection`, `close_position`
- **Rate-limit Safety:** บังคับเรียก `get_market` แบบ **Sequential (ทีละ 1–2 เหรียญ + delay สั้นๆ)** เพื่อเลี่ยง backend `Internal error`
- **Dry-Run Intercept:** เมื่อ `DRY_RUN=true` คำสั่ง Write ทั้งหมดจะไม่ถูกส่งไป Exchange แต่จะ log payload และจำลองผลลัพธ์แทน

### 3.2 Macro Regime Layer (`autotrader/regime.py`)
- เรียกใช้ `skills/crypto-regime-analyzer/scripts/crypto_regime_analyzer.py` (มี cache รายวัน ทำให้รันซ้ำในวันเดียวกันเสร็จทันที)
- นำ `composite.score` และ `composite.zone` มาปรับนโยบายอัตโนมัติ:
  - `RISK_ON` (80–100): เอื้อฝั่ง Long / Momentum Breakout เต็มขนาดตาม config
  - `NEUTRAL` (40–79): เทรดได้ทั้ง Long/Short เน้น A+ Setup ชัดๆ เท่านั้น
  - `RISK_OFF` (0–39): เอื้อฝั่ง Short / ลดขนาดไม้ฝั่ง Long หรือเข้มงวดเงื่อนไขขึ้น

### 3.3 Rule-based Screener (`autotrader/screener.py`)
คัดกรองเหรียญก่อนส่งเข้า LLM เพื่อลดต้นทุนและตัดตลาด Sideways/ไร้สภาพคล่อง:
1. **Account & Liquidity Filter:**
   - เอาเฉพาะ `kind == "crypto"` และ `volume24hUsdM >= 3`
   - ตัดเหรียญใน `unavailableMarkets` และ `cooldownMarkets`
   - ตัดเหรียญที่ `freeMarginUsd * maxLeverage * 0.90 < minOrderUsd ($11)`
2. **3-Bucket Selection (Batch 1 = 10 เหรียญ, Batch 2 = อีก 10 เหรียญถ้ายังไม่เจอ A+):**
   - *Momentum Leaders (4 เหรียญ):* `abs(change24hPct)` สูงสุด + volume หนา
   - *Funding Extremes (3 เหรียญ):* `fundingHourlyPct` บวก/ลบสุดโต่ง
   - *High-Leverage Majors (3 เหรียญ):* `BTC`, `ETH`, `SOL` / `XRP`
3. **Playbook Scoring (ผสานแก่น NFI + moon-dev + `privyn-trading`):**
   - **Playbook A — Volatility Squeeze Breakout:** `bollinger.squeeze == true` บน `15m`/`1h` + `volumeRatio >= 1.5` + MACD & VWAP ยืนยันทิศ
   - **Playbook B — Multi-TF Pullback Continuation (แนว NFI):** เทรนด์ `15m` + `1h` สอดคล้องกัน + ราคาย่อเข้า EMA/VWAP/S-R + RSI อยู่ใน Power Zone (Long `52–72`, Short `28–48`)
   - **Playbook C — Funding / OI Squeeze (แนว moon-dev):** Funding สุดโต่งสวนทางกับ momentum ที่เริ่มกลับตัวที่แนวรับ/แนวต้าน
   - **Anti-Chop & Anti-Pump Filter:** ตัดเหรียญที่ `volumeRatio < 0.5`, เทรนด์ `mixed` ทุก TF, หรือ RSI Overbought สุดโต่งติดแนวต้านโดยไม่มี volume/funding squeeze ยืนยัน

### 3.4 Position Manager (`autotrader/position_manager.py`)
ทำงานเป็นอันดับแรกในทุกรอบเมื่อมี Position เปิดอยู่ (ใช้โค้ดล้วน + LLM เสริมเฉพาะกรณีจำเป็น):
- **Equity Target Guard (ตั้งเปิด/ปิดใน config ได้):** เมื่อ `equityUsd` ถึงเป้าหมายที่ตั้งไว้ → ปิดล็อกกำไรทั้งหมด (`fraction: 1`) และหยุดเปิดไม้ใหม่พร้อมแจ้ง Telegram
- **Hit-and-Lock Breakeven / Trailing Stop:** เมื่อ ROE ถึงเกณฑ์ (เช่น `+25%` ถึง `+35%`) → คำนวณ `stopLossPct` **เทียบจากราคาตลาดปัจจุบัน** (ตามกฎของ `privyn.set_protection`) แล้วเลื่อน SL ไปล็อกทุน/กำไร
- **Stagnant / Reversal Exit:** ถ้าเทรนด์ `15m` พลิกสวนชัดเจนหรือติดแนวต้านใหญ่พร้อม momentum หมดแรง → พิจารณา `close_position` (บางส่วนหรือทั้งหมด)

### 3.5 Multi-Agent Brain (`autotrader/agents/` — LangGraph)
ใช้โครงสร้างแบบ `TradingAgents` ที่ตัดส่วนหุ้นออกและปรับให้เหมาะกับ Crypto Perp โดยเฉพาะ:
- **Quick-Thinking LLM** (โมเดลเร็ว/ราคาถูก):
  1. `Technical & Structure Analyst`: สรุปโครงสร้างราคา Multi-TF (`5m/15m/1h/4h`), VWAP, แนวรับ/แนวต้าน, ระยะ ATR เทียบ `maxStopLossPctAt`
  2. `Derivatives & Regime Analyst`: สรุป Funding, Open Interest, 24h Range Position และ Macro Regime Score
- **Deep-Thinking LLM** (โมเดลวิเคราะห์เก่ง):
  3. `Bull Researcher` vs `Bear Researcher`: โต้แย้งกัน 1–2 รอบ (หาเหตุผลสนับสนุน vs หาจุดตาย/Fakeout/Liquidity sweep)
  4. `Trader Agent`: เสนอแผนเทรด (Side, Playbook, SL/TP, Leverage, Reason)
  5. `Risk Manager Agent`: ตรวจแผนเทียบกับ `get_account()` (free margin, open positions, PnL 24h) แล้วส่งออกเป็น **Structured JSON (`TradeDecision`)**:
     ```json
     {
       "action": "open | close | set_protection | hold",
       "coin": "SOL",
       "side": "long",
       "leverage": 20,
       "sizeUsd": 45.0,
       "stopLossPct": 2.1,
       "takeProfitPct": 6.5,
       "confidence": 0.82,
       "playbook": "squeeze_breakout",
       "reason": "SOL 20x Long: 15m BB squeeze breakout above VWAP, 5m vol 2.3x, MACD rising"
     }
     ```

### 3.6 Deterministic Hard Guardrails (`autotrader/guardrails.py`)
โค้ดตรวจสอบครั้งสุดท้ายก่อนส่งคำสั่งไป `privyn` (LLM ไม่มีสิทธิ์ override):
- `confidence >= min_confidence` (เช่น `0.70`)
- `sizeUsd >= rules.minOrderUsd ($11)` และไม่เกินงบ/สัดส่วน margin ที่ตั้งใน `config.yaml`
- `stopLossPct` อยู่ระหว่าง `0.5%` ถึง `maxStopLossPctAt["<leverage>x"]` เสมอ และผ่าน **ATR Sanity Check** (`15m atrPct * 1.3 <= maxAllowedSl`)
- `takeProfitPct / stopLossPct >= min_rr_ratio` (เช่น `>= 2.0`)
- เช็ค `maxPositions`, `maxActionsPerCall <= 3`, `dailyLossLimitUsd`, และ per-coin cooldown
- ถ้า `open_position` ถูกปฏิเสธด้วย `not_enough_margin` → ลด `sizeUsd` ลง 5–10% แล้ว retry อัตโนมัติได้สูงสุด 2 ครั้ง

### 3.7 Logging, Audit & Telegram (`storage.py`, `notifier.py`)
- เก็บทุกการตัดสินใจ (รวมถึง `HOLD` และ `REJECT`) ลง `data/trades.db` (SQLite) + `logs/decisions.jsonl` พร้อม snapshot ข้อมูลตลาด + บทสรุป Bull/Bear เพื่อใช้วิเคราะห์ปรับปรุงระบบ
- ส่งแจ้งเตือนเข้า Telegram ผ่าน `scripts/notify_telegram.py` เมื่อ:
  - เปิด/ปิดออเดอร์ หรือขยับ SL/TP (ทั้งโหมด Dry-Run และ Live)
  - ชน Daily Loss Limit / Equity Target / เกิด Error

---

## 4. แผนการพัฒนาเป็นเฟส (Implementation Roadmap)

### Phase 1: Infrastructure & Read-Only Pipeline
- [ ] สร้างโครงสร้าง `autotrader/` + `config.yaml` + `schemas.py`
- [ ] เขียน `mcp_client.py` เชื่อม `privyn` MCP และทดสอบดึง `get_account`, `list_markets`, `get_market`
- [ ] เชื่อม `regime.py` เข้ากับ `crypto-regime-analyzer`
- [ ] เขียน `screener.py` (3-Bucket + Playbook A/B/C + Anti-Chop) และทดสอบรันสแกนตลาดจริง

### Phase 2: Multi-Agent LangGraph Brain (TradingAgents Crypto)
- [ ] สร้าง LangGraph state & nodes (`analysts`, `researchers` Bull/Bear, `trader_risk`)
- [ ] บังคับ Structured Output (`TradeDecision`) และแยก config สำหรับ `quick_llm` กับ `deep_llm`
- [ ] ทดสอบส่งข้อมูลจริงจาก Phase 1 เข้า Graph แล้วตรวจคุณภาพเหตุผลและต้นทุน Token ต่อรอบ

### Phase 3: Guardrails, Position Manager & Execution
- [ ] เขียน `guardrails.py` (พร้อม unit tests ครบทุกกรณีกันพลาด)
- [ ] เขียน `position_manager.py` (Breakeven lock, trailing SL, target guard)
- [ ] เขียน `storage.py` (SQLite/JSONL) + `notifier.py` (Telegram) + `runner.py`
- [ ] รองรับโหมด `--dry-run` และ `--once`

### Phase 4: Shadow / Dry-Run Validation (24–72 ชม.)
- [ ] รันระบบแบบ `DRY_RUN=true` บนเครื่อง (ตั้งรอบด้วย `launchd` หรือ cron ทุก 15m/1h)
- [ ] ตรวจ Telegram alert และ Decision Log เทียบกับกราฟจริง:
  - สัญญาณเข้าคมไหม? ถี่เกินไปหรือน้อยเกินไป?
  - Bull/Bear Debate ช่วยกันหลอกได้จริงไหม?
  - ค่าใช้จ่าย LLM ต่อวันคุ้มกับขนาดพอร์ตไหม?
- [ ] ปรับจูน Threshold ใน `screener.py` และ Prompt

### Phase 5: Live Auto-Trade Deployment
- [ ] สลับ `DRY_RUN=false` ด้วยงบ/ความเสี่ยงเริ่มต้นที่ควบคุมได้
- [ ] ติดตามผลจริง (Win rate, R:R, Slippage, Max Drawdown) จาก `data/trades.db` และ `privyn.get_activity()`
- [ ] ปรับปรุง/เพิ่ม Playbook ตามข้อมูลจริงที่เก็บได้

---

## 5. สิ่งที่ต้องยืนยันก่อนเริ่มเขียนโค้ด (Phase 1)

1. **การเชื่อมต่อ `privyn` MCP จาก Python:** ต้องการให้ Python script เรียก `privyn` MCP server ตรงๆ (ระบุ transport/URL/command ใน `.env`) หรืออยากรันผ่าน Antigravity `/schedule` workflow ก่อน?
2. **LLM Provider ที่จะใช้:** (เช่น Gemini, OpenAI, Anthropic, DeepSeek, หรือ Local Ollama)
3. **Risk Profile ที่ต้องการใน `config.yaml`:**
   - **Aggressive** (ตาม `skills/privyn-trading/SKILL.md`: max leverage ของเหรียญนั้น, ไม้เดียวเน้นๆ 88–90% margin, เป้า compounding)
   - **Balanced** (จำกัด leverage เช่น 3x–10x, แบ่งความเสี่ยงต่อไม้ เช่น 20–30% ของพอร์ต, เปิดได้หลายไม้)
4. **ความถี่ในการสแกน:** ทุก `15 นาที` (สายซิ่ง 15m/1h) หรือ ทุก `1 ชั่วโมง` (สาย Swing 1h/4h ประหยัดค่า LLM)

---

## 6. การแบ่งงานระหว่าง Antigravity และ Codex (ทำงานขนานกันไม่ทับไฟล์)

หลักการแบ่งงานให้ 2 AI ทำงานพร้อมกันได้ลื่นที่สุดคือ **ล็อกสัญญาข้อมูลกลาง (Shared Contract) ก่อน แล้วแยกไฟล์รับผิดชอบขาดจากกัน 100%**

### Step 0: สร้างสัญญากลางก่อน (Antigravity ทำก่อน ~5 นาที)
ก่อนปล่อยงานให้ Codex ต้องสร้าง 3 ไฟล์นี้เป็นฐานร่วมกัน:
- `AGENTS.md` — คู่มือโปรเจกต์ที่ **Codex จะอ่านอัตโนมัติ** ทุกครั้งที่เปิดงาน (บอกโครงสร้าง, กฎ, วิธีรัน test, และไฟล์ที่ห้ามแก้ข้ามฝั่ง)
- `autotrader/schemas.py` — Pydantic models กลางทุกตัว (`AccountState`, `MarketDetail`, `CandidateSetup`, `TradeDecision`, `GuardrailResult`) + ตัวอย่าง mock JSON จาก `privyn` จริง
- `autotrader/config.yaml` — ไฟล์ตั้งค่ากลาง

---

### ตารางแบ่งขอบเขตไฟล์ (Zero File Overlap)

#### ฝั่ง Antigravity (งานเชื่อมระบบจริง, MCP & End-to-End Integration)
*เหตุผล:* Antigravity เชื่อม `privyn` MCP และเทสของจริงในเครื่องนี้ได้ทันที
- `autotrader/schemas.py`, `autotrader/config.yaml`, `AGENTS.md` (Step 0)
- `autotrader/mcp_client.py` — เชื่อม `privyn` MCP จริง + rate-limit + dry-run
- `autotrader/regime.py` — เชื่อม `skills/crypto-regime-analyzer`
- `autotrader/notifier.py` — เชื่อม `scripts/notify_telegram.py`
- `autotrader/runner.py` — ประกอบทุกโมดูลเข้าด้วยกัน + ทดสอบ Dry-Run จริง + ตั้ง Scheduler

#### ฝั่ง Codex (งาน Pure Logic, LangGraph Agents & Unit Tests)
*เหตุผล:* Codex เก่งมากเรื่องเขียน Python logic ซับซ้อน + รัน `pytest` วนแก้จนผ่าน 100% โดยไม่ต้องต่อ Privyn จริง (ใช้ mock จาก `schemas.py`) แบ่งสั่งทีละ Task ได้ 4 งานอิสระ:
1. **Codex Task 1 — Screener & Playbooks:**
   - ไฟล์: `autotrader/screener.py` + `tests/test_screener.py`
   - งาน: 3-Bucket filter, คำนวณคะแนน Playbook A (BB Squeeze) / B (Multi-TF Pullback) / C (Funding Squeeze), Anti-Chop & Anti-Pump filter
2. **Codex Task 2 — Hard Guardrails & Position Manager:**
   - ไฟล์: `autotrader/guardrails.py`, `autotrader/position_manager.py` + `tests/test_guardrails.py`, `tests/test_position_manager.py`
   - งาน: เช็คกฎเหล็ก (Min `$11`, `maxStopLossPctAt`, ATR sanity check, R:R, Daily Loss, Cooldown) + คำนวณเลื่อน SL แบบ `set_protection` (คิด `%` จากราคาปัจจุบัน) + Equity Target Guard
3. **Codex Task 3 — Multi-Agent LangGraph (TradingAgents Crypto):**
   - ไฟล์: `autotrader/agents/*.py` (`state.py`, `analysts.py`, `researchers.py`, `trader_risk.py`, `graph.py`) + `tests/test_graph.py`
   - งาน: สร้างกราฟ Analysts → Bull/Bear Debate → Trader → Risk Manager ที่ออกผลเป็น `TradeDecision` JSON (พร้อม mock LLM tests)
4. **Codex Task 4 — Storage & Decision Logger:**
   - ไฟล์: `autotrader/storage.py` + `tests/test_storage.py`
   - งาน: บันทึกทุกการตัดสินใจ (Open/Close/Hold/Reject) ลง SQLite + JSONL พร้อมฟังก์ชันดึงสถิติ Win rate / PnL / Cooldown

---

### วิธีใช้งาน Codex บนโปรเจกต์นี้ (สำหรับคนยังไม่เคยใช้)

1. **เริ่มต้น Git ก่อน (แนะนำมาก เพื่อกันทับงานและดู diff ง่าย):**
   ```bash
   cd /Users/piya/Developer/privyn-ejungrai
   git init
   ```
2. **เปิด Codex บนโฟลเดอร์ `/Users/piya/Developer/privyn-ejungrai`:**
   - **ถ้าใช้ Codex Desktop App / IDE (หรือ Codex extension):** เปิดโฟลเดอร์ `/Users/piya/Developer/privyn-ejungrai` ในแอปได้เลย
   - **ถ้าจะใช้ Codex CLI ใน Terminal:**
     ```bash
     npm install -g @openai/codex
     cd /Users/piya/Developer/privyn-ejungrai
     codex
     ```
     *(รันครั้งแรกจะให้ login ด้วยบัญชี ChatGPT/OpenAI)*
3. **ก๊อป Prompt สั่ง Codex ทีละ Task (หรือเปิดหลาย thread พร้อมกันเพราะไฟล์ไม่ชนกัน):**
   - **Prompt ตัวอย่างสำหรับ Task 1:**
     > อ่าน `AGENTS.md`, `AUTO_TRADE_PLAN.md` (ข้อ 3.3) และ `autotrader/schemas.py` จากนั้นสร้าง `autotrader/screener.py` และ `tests/test_screener.py` (ใช้ `unittest` และ import fixtures จาก `tests/fixtures.py`) ห้ามแก้ไขไฟล์อื่นนอกเหนือจาก 2 ไฟล์นี้ รัน `python3 -m unittest discover -s tests -v` ให้ผ่านทั้งหมดก่อนตอบ
   - **Prompt ตัวอย่างสำหรับ Task 2:**
     > อ่าน `AGENTS.md`, `AUTO_TRADE_PLAN.md` (ข้อ 3.4 และ 3.6) และ `autotrader/schemas.py` จากนั้นสร้าง `autotrader/guardrails.py`, `autotrader/position_manager.py` พร้อม `tests/test_guardrails.py` และ `tests/test_position_manager.py` (ใช้ `unittest` และ `tests/fixtures.py`) ห้ามแก้ไขไฟล์อื่น รัน `python3 -m unittest discover -s tests -v` ให้ผ่านทั้งหมด
   - **Prompt ตัวอย่างสำหรับ Task 3:**
     > อ่าน `AGENTS.md`, `AUTO_TRADE_PLAN.md` (ข้อ 3.5) และ `autotrader/schemas.py` จากนั้นสร้าง LangGraph workflow ใน `autotrader/agents/` (`__init__.py`, `state.py`, `analysts.py`, `researchers.py`, `trader_risk.py`, `graph.py`) และ `tests/test_graph.py` (ใช้ `unittest` และ mock LLM) ห้ามแก้ไขไฟล์อื่น รัน `python3 -m unittest discover -s tests -v` ให้ผ่านทั้งหมด
   - **Prompt ตัวอย่างสำหรับ Task 4:**
     > อ่าน `AGENTS.md`, `AUTO_TRADE_PLAN.md` (ข้อ 3.7) และ `autotrader/schemas.py` จากนั้นสร้าง `autotrader/storage.py` และ `tests/test_storage.py` (ใช้ `unittest` และ `tests/fixtures.py`) ห้ามแก้ไขไฟล์อื่น รัน `python3 -m unittest discover -s tests -v` ให้ผ่านทั้งหมด
4. **กลับมาให้ Antigravity ประกอบร่าง (Integration):**
   เมื่อ Codex ทำเสร็จทีละ Task กลับมาบอกผมได้เลย เดี๋ยวผม review + เชื่อมทุกโมดูลเข้า `runner.py` แล้วทดสอบ Dry-Run กับ `privyn` MCP จริงให้ครับ


# Plan 2: Deep Strategy Research & Empirical Hyperliquid Benchmark

การทดลองทั้งหมดรันบนข้อมูลแท่งเทียนจริงของ Hyperliquid (`BTC, ETH, SOL, HYPE, DOGE` | หักค่าธรรมเนียม + Slippage `0.10%` ต่อรอบ | คิด SL ก่อน TP แบบอนุรักษนิยมสุด | ไม่มี Lookahead Bias)

---

## 1. แหล่งต้นแบบจาก GitHub & งานวิจัยสาย Crypto Perp ที่นำมาทดสอบ

จากการค้นคว้า Repo สาย Quant / Freqtrade / Hyperliquid พบ 6 แนวทางหลักที่คนใช้จริงในตลาด Perpetuals:

1. **Cross-Sectional Relative Strength Rotation (`rs_leader_laggard_4h`)**
   - *อ้างอิงแนวคิด:* `ARahimiQuant/lead-lag-portfolios`, `kaljuvee/lead-lag-portfolio`
   - *กติกา:* จัดอันดับความแข็งแกร่ง 24 ชม. ของทุกเหรียญในตะกร้า — เมื่อเทรนด์ใหญ่ `4h Supertrend` เป็นขาขึ้น **เปิด Long เฉพาะเหรียญอันดับต้นที่แข็งที่สุด** และเมื่อ `4h` เป็นขาลง **เปิด Short เฉพาะเหรียญอันดับท้ายที่อ่อนแอที่สุด** (จังหวะย่อแตะ `EMA20` หรือพลิก `Supertrend`)
2. **Ensemble Confluence + Breakeven @ 1R (`ensemble_st_hma_be1r`)**
   - *อ้างอิงแนวคิด:* `freqtrade/technical` (`Hull MA` + `Supertrend` + `Choppiness Index` + กฎล็อกทุนไว)
   - *กติกา:* เทรนด์ใหญ่ยืนเหนือ `EMA200` + `Supertrend` เขียว + ความชัน `HMA(21)` ชี้ขึ้น + ตลาดไม่ไซด์เวย์ (`CHOP(14) < 54`, `ADX > 20`) + **รอราคาย่อลงมาแตะ `EMA20`** แล้วดีดกลับ (พร้อมเลื่อน SL บังหน้าทุนไว)
3. **Hull MA + Keltner Mid Pullback (`hull_keltner_pullback`)**
   - *อ้างอิงแนวคิด:* `freqtrade/technical` (`HMA` + `Keltner Channel` + `ADX >= 22`)
   - *กติกา:* เข้าจังหวะราคาย่อแตะเส้นกลาง Keltner ในเทรนด์ `EMA50/200` + ความชัน `HMA(21)` + `RSI 42–58` และเก็บกำไรไวที่ขอบ Keltner
4. **HalfTrend + 4H Filter + Choppiness Gate (`halftrend_4h_chop`)**
   - *อ้างอิงแนวคิด:* `HalfTrend` จาก `freqtrade-strategies` คู่กับ `Choppiness Index < 55` และ `4h Supertrend`
5. **Multi-Timeframe 4H + LTF Supertrend (`mtf_4h_supertrend`) & Classic Supertrend (`supertrend_ema`)**
   - *อ้างอิงแนวคิด:* `freqtrade/freqtrade-strategies` Supertrend (`ATR(10) * 3.0`) + `EMA200`
6. **กลยุทธ์ที่ทดสอบแล้ว "ไม่ผ่าน" (ตัดทิ้ง):**
   - `connors_rsi_sniper` (Connors RSI `BB_RPB_TSL`), `ssl_channel_chop` (`CombinedBinHAndCluc`), `lazybear_squeeze_vwap`, `bb_rsi_meanrev`

---

## 2. ผลทดสอบจริงบนกราฟ Hyperliquid (22 รูปแบบเทียบกัน)

### 2.1 Timeframe `1h` (ย้อนหลัง 60 วัน — 1,441 แท่ง/เหรียญ)

| กลยุทธ์ | ไม้ | Win Rate | Profit Factor | Net Return (1x) | Max DD | สถานะ |
|---|---:|---:|---:|---:|---:|---|
| `supertrend_ema` | 87 | 39.1% | **1.76** | **+94.66%** | -16.16% | ✅ ใช้จริง |
| `halftrend_4h_chop` | 110 | 37.3% | **1.54** | **+61.87%** | **-10.42%** | 🟡 สำรอง (ดีเฉพาะ `1h`) |
| `supertrend_chop_be1r` | 74 | **50.0%** | **1.53** | **+42.64%** | -17.59% | ✅ แนวคิดใช้จริง |
| `rs_leader_laggard_4h` | 50 | 34.0% | **1.44** | **+21.49%** | **-11.35%** | ✅ ใช้จริง (Plan 2) |
| `ichimoku_rsi_trend` | 174 | 36.8% | **1.38** | +58.85% | -20.08% | 🟡 สำรอง (ดีเฉพาะ `1h`) |
| `mtf_4h_supertrend` | 62 | 30.6% | **1.35** | +23.93% | **-10.98%** | ✅ แนวคิดใช้จริง |
| `hull_keltner_pullback` | 89 | **58.4%** | **1.32** | +24.12% | -12.49% | ✅ ใช้จริง (Plan 2) |
| `ensemble_st_hma_be1r` | 43 | **65.1%** | **1.29** | +6.96% | **-6.14%** | ✅ ใช้จริง (Plan 2) |
| `donchian_turtle` | 192 | 32.3% | 1.27 | +50.87% | -26.00% | 🟡 สำรอง |
| `privyn_squeeze` | 202 | 29.7% | 1.20 | +41.22% | -19.81% | ✅ ใช้จริง |
| `lazybear_squeeze_vwap` | 148 | 31.1% | 1.01 | -1.95% | -28.73% | ❌ ตัดทิ้ง |
| `ssl_channel_chop` | 97 | 23.7% | 0.80 | -17.89% | -31.18% | ❌ ตัดทิ้ง |
| `bb_rsi_meanrev` | 84 | 39.3% | 0.66 | -28.79% | -32.07% | ❌ ตัดทิ้ง |
| `connors_rsi_sniper` | 115 | 58.3% | 0.66 | -22.79% | -29.17% | ❌ ตัดทิ้ง (กับดัก WR สูง) |

### 2.2 Timeframe `15m` (ย้อนหลัง 30 วัน — 2,881 แท่ง/เหรียญ)

| กลยุทธ์ | ไม้ | Win Rate | Profit Factor | Net Return (1x) | Max DD | สถานะ |
|---|---:|---:|---:|---:|---:|---|
| `rs_leader_laggard_4h` | 82 | 35.4% | **1.56** | **+38.26%** | **-9.06%** | ✅ แชมป์ `15m` (Plan 2) |
| `supertrend_ema` | 137 | 35.8% | **1.55** | **+61.87%** | -13.32% | ✅ ใช้จริง |
| `privyn_squeeze` | 294 | 34.0% | **1.38** | **+119.31%** | -17.92% | ✅ ใช้จริง |
| `hull_keltner_pullback` | 168 | **64.3%** | **1.20** | +16.49% | -12.58% | ✅ ใช้จริง (Plan 2) |
| `ensemble_st_hma_be1r` | 125 | **60.0%** | **1.14** | +7.38% | **-11.34%** | ✅ ใช้จริง (Plan 2) |
| `lazybear_squeeze_vwap` | 281 | 24.9% | 0.80 | -27.63% | -32.76% | ❌ ตัดทิ้ง |
| `bb_rsi_meanrev` | 140 | 43.6% | 0.64 | -29.78% | -31.80% | ❌ ตัดทิ้ง |
| `connors_rsi_sniper` | 273 | 58.6% | 0.64 | -32.94% | -35.77% | ❌ ตัดทิ้ง |

---

## 3. กับดักสำคัญ: ทำไม High Win Rate != กำไร?

ดูตัวอย่าง `connors_rsi_sniper`: **Win Rate สูงถึง `58.6%` แต่พอร์ตติดลบ `-32.9%` (`PF 0.64`)** เพราะการรับมีดสั้นๆ เก็บกำไรไม้ละ `+0.8%` แต่พอเจอแท่งเทรนด์แรงลากทะลุ 1 ครั้ง เสีย `-4%` คืนกำไรที่สะสมมา 5 ไม้รวด! ดังนั้นเกณฑ์คัดเข้าจริงต้องดู **`Profit Factor >= 1.25` + `Max DD ต่ำ`** เสมอ

---

## 4. สถาปัตยกรรม Plan 2 (ติดตั้งจริงแล้วใน `autotrader/plan2_signals.py` + `runner.py`)

```mermaid
flowchart LR
    A["Regime & 4H Trend\n• 4H Supertrend\n• Choppiness Index (CHOP14)"] --> B{"CHOP <= 58?"}
    B -- "ใช่ (มีเทรนด์)" --> C["Plan 2 Signals:\n• rs_leader_laggard (PF 1.56)\n• ensemble_st_hma (WR 65%)\n• hull_keltner_pullback (WR 64%)\n+ supertrend_ema & squeeze"]
    B -- "ไซด์เวย์หนัก (> 58)" --> E["นั่งทับมือ (SIT OUT)"]
    C --> F["Microstructure Gate (Live):\nHyperliquid l2Book Top-5 OBI\nบล็อกถ้ากำแพง Bid/Ask สวน > 0.25"]
    F --> G["Hard Guardrails\n+ Privyn Execution\n+ Breakeven Lock @ 12% ROE"]
```

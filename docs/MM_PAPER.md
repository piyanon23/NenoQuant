# Market Maker (Paper Trade) — Technical & Agent Handoff Doc

> **Module:** `autotrader/mm_paper.py`  
> **Tests:** `tests/test_mm_paper.py` (12 offline unit tests)  
> **TUI Integration:** `autotrader/tui.py` (`market_maker_menu` / `run_tui`)  
> **Output Log:** `logs/mm_fills.csv`

---

## 1. Purpose & Isolation

`autotrader/mm_paper.py` is a **standalone, paper-only Market Making simulator** driven by live **Hyperliquid Public L2 Orderbook** snapshots.

It is designed to run **independently and concurrently** with the repo's live Directional Auto-Trader (`autotrader/runner.py`):

- **Zero Privyn MCP calls:** Polls Hyperliquid's public `/info` endpoint (`{"type": "l2Book", "coin": ...}`) directly. Never touches Privyn account/order endpoints or Privyn rate limits.
- **Zero shared state:** Writes exclusively to `logs/mm_fills.csv` (or `--csv-path`) using `fcntl.flock` file locking. Does not touch `data/trades.db`, `logs/decisions.jsonl`, or `data/paper_portfolio.db`.
- **100% Paper Simulation:** No real orders are submitted; no private keys are required.

---

## 2. Core Execution Loop

Entry point: `run_market_maker(config, max_ticks=None, book_source=fetch_book)`

On every poll tick (default every `3.0` seconds):

1. **Fetch L2 Top-of-Book (`fetch_book`):**
   - `POST https://api.hyperliquid.xyz/info` with `{"type": "l2Book", "coin": coin}` (5s timeout).
   - Extracts `best_bid`, `best_ask`, `bid_qty`, `ask_qty`, and `timestamp_ms`.
   - Validates `bid > 0`, `ask > 0`, `bid_qty > 0`, `ask_qty > 0`, and `bid < ask`.
   - **Error Recovery:** On `OSError`, `HTTPException`, or `ValueError`, calls `engine.cancel_quotes()` (clearing stale quotes and `_previous_mid` so no stale fills occur on reconnect) and retries on the next interval without crashing.
2. **Stale Snapshot Guard (`on_book`):**
   - Ignores snapshots where `book.timestamp_ms <= previous_timestamp_ms`.
3. **Volatility Update:**
   - Computes mid price: `mid = bid + (ask - bid) / 2`.
   - Appends simple tick-to-tick return `mid / prev_mid - 1` to a rolling window (`deque(maxlen=30)`).
   - `volatility_bps = pstdev(returns) * 10_000` (0.0 until at least 2 returns exist).
4. **Passive Fill Check (against quotes placed on the previous tick):**
   - **Buy Fill:** triggers if `bid_quote` exists and `book.ask <= bid_quote.price`.
   - **Sell Fill:** triggers if `ask_quote` exists and `book.bid >= ask_quote.price`.
   - Fill quantity is capped by `min(quote.qty, visible_top_of_book_depth, remaining_inventory_capacity)`.
   - Only one side can fill per tick (`if` / `elif`).
5. **Quote Refresh (`_refresh_quotes`):**
   - Cancels/replaces both quotes around the new `mid` using the dynamic spread and inventory skew formulas below.

---

## 3. Quoting & Risk Formulas

| Concept | Formula / Rule |
|---|---|
| **Half-Spread (bps)** | `half_spread_bps = min(4999.0, base_spread_bps + volatility_bps)` |
| **Total Quoted Spread** | `spread_bps = 2 * half_spread_bps` |
| **Inventory Ratio** | `inventory_ratio = clamp(inventory_usd / max_inventory_usd, -1.0, 1.0)` |
| **Skewed Center Price** | `center = mid - half_spread * 0.75 * inventory_ratio` |
| **Virtual Bid / Ask** | `bid = center - half_spread`, `ask = center + half_spread` |
| **Hard Inventory Cap** | `cap_qty = max_inventory_usd / mid`; `remaining = cap_qty - direction * inventory`. When `remaining <= cap_qty * 1e-12`, quoting on that overloaded side is **paused** (`None`). |
| **Order Quantity** | `qty = min(order_usd / quote_price, remaining_capacity)` |

**How Inventory Skew behaves:**
- When **Long** (`inventory_ratio > 0`), `center` shifts **down** → Ask moves closer to market (easier to sell/flatten) and Bid moves further away (harder to buy more).
- When **Short** (`inventory_ratio < 0`), `center` shifts **up** → Bid moves closer to market (easier to cover) and Ask moves further away.

---

## 4. Accounting & Metrics

`PaperMarketMaker` uses **weighted-average-cost** position accounting:

- **Increasing / Opening position** (same direction as current inventory):
  - Updates `average_entry` as the weighted average of existing inventory and new fill.
- **Reducing / Flipping position** (opposite direction to current inventory):
  - `matched = min(abs(previous_inventory), fill_qty)`
  - `gross_pnl = (average_entry - fill_price) * direction * matched`
  - Added to `realized_pnl_usd` and `_matched_gross_pnl` (used for `avg_spread_captured_bps`).
- **Maker Fee Deduction (every fill):**
  - `fee_usd = (fill_price * fill_qty) * (maker_fee_bps / 10_000)` (default `1.5 bps` = `0.015%` Hyperliquid Maker fee).
  - Deducted immediately from `realized_pnl_usd`.
- **Mark-to-Market & Drawdown:**
  - `unrealized_pnl_usd = inventory * (mid - average_entry)`
  - `total_pnl_usd = realized_pnl_usd + unrealized_pnl_usd`
  - `equity_usd = starting_equity + total_pnl_usd`
  - `peak_equity_usd = max(peak_equity_usd, equity_usd)`
  - `max_drawdown_pct = max(max_drawdown_pct, (peak_equity_usd - equity_usd) / peak_equity_usd * 100)`

---

## 5. CSV Output Schema (`logs/mm_fills.csv`)

Every fill appends one row (locked via `fcntl.flock`) with header:

```csv
timestamp,coin,side,price,qty,notional_usd,fee_usd,spread_bps,inventory_after,inventory_usd_after,realized_pnl_usd,unrealized_pnl_usd,total_pnl_usd,max_drawdown_pct
```

- `timestamp`: ISO-8601 UTC timestamp.
- `inventory_after` / `inventory_usd_after`: signed net position (`+` Long, `-` Short).
- `realized_pnl_usd`: cumulative realized PnL **net of all maker fees**.
- `total_pnl_usd`: cumulative `realized + unrealized` PnL.
- `recent_fills(path, limit=10)` reads the newest rows safely with a shared lock (`LOCK_SH`).

---

## 6. CLI & TUI Usage

### Direct CLI
```bash
python3 -m autotrader.mm_paper \
  --coin BTC \
  --order-usd 25 \
  --base-spread-bps 10 \
  --max-inventory-usd 100 \
  --interval-sec 3 \
  --maker-fee-bps 1.5 \
  --equity 100 \
  --csv-path logs/mm_fills.csv
```
Optional flag: `--max-ticks N` for bounded runs.

To record simulated Long/Short openings and closings in a separate file, use:

```bash
python3 -m autotrader.mm_paper --coin BTC \
  --csv-path logs/mm_local_fills.csv \
  --position-events-csv logs/mm_local_positions.csv
```

The position CSV records UTC time, session and fill identifiers, position side, `OPEN`/`ADD`/`REDUCE`/`CLOSE`, price, size, fees, realized PnL for the event, and remaining signed inventory. A fill that flips sides writes a close and an open with the same timestamp and fill number. Only simulated fills produce events. Ending the program doesn't close an outstanding position. This command uses the public market feed and its own files, so it can run alongside Privyn without accessing the Privyn account.

### Local BTC paper session with leverage

```bash
python3 -m autotrader.mm_paper --coin BTC --leverage 40 --equity 100 \
  --order-usd 1000 --max-inventory-usd 4000 \
  --csv-path logs/mm_leveraged_fills.csv \
  --position-events-csv logs/mm_leveraged_positions.csv
```

Order and position limits are notionals. A $1,000 order uses about $25 of initial margin at 40x. Available equity caps additional exposure after reserving fees and any adverse difference between the quote and the mark. The simulator values PnL and checks the 1.25% maintenance margin using the public perpetual mark price and pools collateral across its single net BTC position. It models forced closing at the current best opposing quote with a 0.045% taker fee, records `LIQUIDATION`, and ends the session. The position CSV adds leverage, mark, equity, margins and drawdown for each fill. Funding and order book depth during forced closure are outside this model.

### Multiple coins and state isolation

Run one process per coin, or pass the same `--state-db`/`--lock-path` base to
several processes. State and runner locks are scoped per coin automatically:

- `BTC` keeps the legacy path exactly (`--state-db` or
  `<csv-path>.sqlite3`), so the existing BTC session continues from its file.
- Any other coin appends its symbol, e.g. `logs/mm_fills.ETH.sqlite3` and
  `logs/mm_fills.ETH.lock`.
- Funding, `last_funding_ms`, and the last-book dedupe timestamp live in that
  coin's file only. A flat coin can never charge funding against another
  coin's inventory history.
- Pointing a coin at a state DB owned by a different coin fails closed with a
  clear error instead of overwriting it.

### Interactive TUI
```bash
python3 -m autotrader
```
Select **Market Maker (Paper Trade)** / **ทำตลาดจำลอง** to configure parameters, view recent fills from `logs/mm_fills.csv`, or start a paper session.

---

## 7. Known Limitations & Potential Next Improvements (For Reviewing Agents)

1. **REST Polling vs WebSocket:** Polls `l2Book` every 2–5s via HTTP REST. Intra-interval price crosses between polls are missed, and queue priority is not modeled (assumes fill whenever best bid/ask crosses quote price).
2. **No Trend / Adverse-Selection Gate:** In strong one-directional trends, passive quotes can repeatedly get filled on the wrong side before inventory skew flattens the position (e.g., buying into a downtrend and selling lower). Adding a micro-trend/OBI/toxicity pause filter or Avellaneda-Stoikov reservation pricing could improve net edge.
3. **Single-Level Quoting:** Quotes 1 Bid and 1 Ask level at a fixed `0.75` skew multiplier rather than multi-level ladder quoting.
4. **Paper Only:** Live Market Making on Hyperliquid requires direct Hyperliquid Exchange API signing (Post-Only limit orders + cancel/replace + WebSocket user fills + dead-man's-switch), as Privyn MCP only exposes market-order `open_position` / `close_position`.

---

## 8. Leveraged Market Making on Hyperliquid Testnet

`python3 -m autotrader.mm_testnet` uses the same pricing and inventory skew on a dedicated Hyperliquid Testnet account. It sets isolated leverage and submits post-only orders to the Testnet matching engine. The paper CLI and TUI remain available for the public-data simulation.

Install the optional SDK in your Python environment with `python3 -m pip install hyperliquid-python-sdk==0.24.1`. Use a funded Testnet account with no positions or open orders. The account must be reserved for the bot during the session, since the exchange's automatic cancellation applies to all of its open orders. Use a delegated Testnet API wallet key stored in an owner-only file outside the repo.

```bash
python3 -m autotrader.mm_testnet \
  --account "$MM_TESTNET_ACCOUNT" \
  --key-file "$MM_TESTNET_KEY_FILE" \
  --coin BTC \
  --leverage "$MM_TESTNET_LEVERAGE" \
  --max-loss-usd "$MM_TESTNET_MAX_LOSS_USD"
```

The default run duration is 10 minutes. `--order-usd` and `--max-inventory-usd` are position values in USDC and are independent of the leverage setting. The session stops quoting at its configured loss threshold and cancels resting orders when possible. Stopping the session can leave an open Testnet position. If cancellation cannot be confirmed after an interrupted request, the scheduled exchange cancellation remains armed.

Each session writes `logs/mm_testnet_<session>.jsonl`. The log includes exchange fills and fees, funding, and periodic account equity and drawdown. Exchange closed PnL and fees are preserved as reported. Equity change is measured from the beginning of the session, so use the dedicated account without deposits, withdrawals or manual trades during the run. Testnet validates execution and accounting with test funds. Mainnet profitability requires separate evidence.

## 9. Verification

Run offline unit tests (0 network calls):
```bash
python3 -m unittest tests/test_mm_paper.py -v
```
Run full repository suite:
```bash
python3 -m unittest discover -s tests -v
```

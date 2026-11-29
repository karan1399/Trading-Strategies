# Live MT5 Switch, SQLite Persistence & Single-File Launcher Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (Native) to implement this plan task-by-task after explicit Tier-2 user confirmation. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deliver a single-file unified production launcher (`start_live_terminal.py`) hosting both the `:3057` Legend Pro UI and the `P3` (`4H WT_LIQ_TREND_CONT` + `1H WT_LIQ_1H_CONT`) execution worker, controlled by a persistent UI Live/Dry-Run toggle switch, real-time SQLite trade/PnL database (`engine/data/live_trades.db`), and terminal execution log viewer.

**Architecture:** Extract persistent storage cleanly into a dedicated SQLite WAL repository (`engine/live_trade_store.py`) shared by `LiqFpLiveEngine` and `scripts/inhouse_liq_server.py`. On every cycle, `LiqFpLiveEngine` reads `execution_enabled` + account routing from SQLite, enforces `mt5.terminal_info().trade_allowed == True` (`PRE_TRADE_INTERLOCK_RULE.md`) before any live order, tracks live MT5 deal closes & simulated dry-run equity marks back into SQLite, and streams structured logs to the browser terminal. Running `python start_live_terminal.py` boots both the HTTP server (`:3057`) and background closed-candle engine thread in one process.

**Tech Stack:** Python 3.14 (`sqlite3` WAL, `threading`, `MetaTrader5`, `http.server`), TypeScript 5 + Tailwind v4 (`esbuild` bundle in `scripts/legend_ui/`), `pytest`.

**Spec & Risk Tier:** Tier-2 High-Stakes Change (`gravitas-highstakes`) — introduces real-money broker order routing, toggle state, and persistent PnL accounting.

## Global Constraints
- Hard Equity Cap: `<= min(1% * Equity, $25.00)` aggregate book risk across all open positions and pending orders (`mt5_order_risk.py`).
- Non-Negotiable Interlock: `mt5.terminal_info().trade_allowed == True` verified before any live order, SL/TP modify, or cancel (`PRE_TRADE_INTERLOCK_RULE §1`). No naked orders (`validate_bracket` `[PIT-18]` `spread <= 20% SL`, `TP >= 2.0R`).
- Closed-Candle Strict Causality: Never score or trade an unclosed forming candle (`close_ts <= now_ts`).
- Single-Process Coexistence: SQLite WAL mode + `threading.RLock()` guarantees concurrent safe reads by UI HTTP requests (`GET`/`POST`) and background engine cycles.
- Account Integrity Guard: Refuse live punches if connected MT5 login mismatches the operator-confirmed account or lacks the broker symbol (`SOL` absent on FundedNext `#11808165`).

## Review Focus (Top 5 Production Failure Modes Pinned by Tests)
1. **Stuck LIVE switch vs Interlock mismatch after PC reboot:** If SQLite restarts with stale state or MT5 `Algo Trading` is red (`trade_allowed=False`), zero live orders may fire and `INTERLOCK_RED_HALT` must be logged clearly.
2. **Duplicate fills across page refresh or restart:** Persisted `last_bar_ts` + `trades` ledger in SQLite must prevent re-punching the same closed `(sym, tf, setup_type, bar_ts)` after process restart.
3. **Orphaned MT5 closes / missing Realized PnL:** When an open `LIVE` position closes by SL/TP/Chandelier between restarts, `sync_mt5_deals()` must reconcile `history_deals_get` (`DEAL_ENTRY_OUT`) so closed realized `$` & `R` persist immediately without double-counting.
4. **Dry-Run (`OFF`) polluting live book or hiding simulated performance:** With UI switch `OFF`, engine must log `DRY_LOG` simulated trades into SQLite and compute simulated virtual PnL marks separately from `LIVE` realized PnL.
5. **Account/Symbol mismatch (`#11808165 FundedNext` vs `#5126976 Blueberry`):** Missing `SOL` or `0.0` weekend quotes (`ETHUSD`/`XAUUSD`) must degrade gracefully to `SKIP`/`NO_QUOTE` without crashing the engine loop or blocking `BTCUSD`.

## Adversarial Critique (Pre-Implementation Risk Review)
- *Risk 1 (Broker mismatch right now):* Live MT5 terminal is currently logged into FundedNext `#11808165` (`REAL`, `$4,667.91`, symbols `BTCUSD`/`ETHUSD`/`XAUUSD`, NO `SOL`, `trade_allowed=False`), whereas codebase currently hardcodes Blueberry `#5126976` (`.pi`/`.p`). Fix: Operator explicitly picks `#5126976`, `#11808165`, or explicit allowlisted auto-map per task below.
- *Risk 2 (Auto-arm after crash/reboot):* Accidentally re-arming `LIVE` automatically after an unexpected crash or BSOD could trade stale setups. Fix: Honor operator choice on switch persistence + pair with strict `bar_close_ts` staleness veto (`max(2*tf_sec, 7200)`) and MT5 `trade_allowed` interlock.
- *Risk 3 (Dry-run vs Live PnL commingling):* Mixing simulated DRY paper profits into LIVE equity metrics misleads risk tracking. Fix: Maintain explicit `mode IN ('LIVE', 'DRY')` column in `trades` and aggregate separate `Live Realized/Floating $` vs `Dry Sim PnL $` badges in UI.

---

### Task 1: SQLite Persistent Trade, Toggle & Log Store (`engine/live_trade_store.py`)
**Files:**
- Create: `engine/live_trade_store.py`
- Test: `tests/test_liq_fp_live_engine.py`

**Interfaces:**
- Produces:
  - `LiveTradeStore(db_path: Path = DEFAULT_DB_PATH)`
  - `get_execution_enabled() -> bool` / `set_execution_enabled(enabled: bool, actor: str = "ui") -> dict`
  - `append_log(level: str, mode: str, event_type: str, message: str, sym: str = "", tf: str = "", setup_type: str = "", payload: dict | None = None) -> None`
  - `record_trade_entry(...) -> int`
  - `mark_trade_closed(trade_id: int, exit_price: float, realized_pnl_usd: float, realized_r: float, closed_ts: int, note: str = "") -> None`
  - `update_open_marks(quotes: dict[str, dict[str, float]], mt5_positions: list[dict], mt5_deals: list[dict]) -> None`
  - `get_dashboard_snapshot(log_limit: int = 120, trade_limit: int = 120) -> dict[str, Any]`

- [ ] **Step 1:** Write failing unit tests covering SQLite persistence across fresh `LiveTradeStore` re-instantiation (settings switch persistence, log retention, live & dry PnL aggregation, idempotent MT5 deal settlement).
- [ ] **Step 2:** Run `pytest tests/test_liq_fp_live_engine.py -k live_trade_store -q` -> verify RED failure (`ImportError`).
- [ ] **Step 3:** Implement `engine/live_trade_store.py` with SQLite `WAL` mode, thread-safe `RLock`, normalized schema (`engine_settings`, `trades`, `trading_logs`, `kv_state`), and clean aggregation queries.
- [ ] **Step 4:** Re-run targeted `pytest` -> verify GREEN.

### Task 2: Integrate SQLite Store & Broker Account Routing in `LiqFpLiveEngine` & `mt5_order_risk.py`
**Files:**
- Modify: `scripts/mt5_order_risk.py` (per operator choice for `#5126976` vs `#11808165`)
- Modify: `engine/liq_fp_live_engine.py`
- Test: `tests/test_liq_fp_live_engine.py`

**Interfaces:**
- Consumes: `LiveTradeStore`
- Produces:
  - `LiqFpLiveEngine(..., store: LiveTradeStore | None = None)`
  - On `step_once(dry=None)`: checks `store.get_execution_enabled()` when `dry is None`; logs every closed scan cycle, setup detection, `DRY_LOG` paper trade, `LIVE` order punch, `CHANDELIER_35` trailing edit, or `INTERLOCK_RED_HALT` into SQLite + reconciles `mt5.history_deals_get` & live unrealized marks into `trades`.

- [ ] **Step 1:** Write failing TDD tests in `tests/test_liq_fp_live_engine.py` testing:
  - UI switch `OFF` logs `DRY_LOG` trades into SQLite without calling `order_send`;
  - UI switch `ON` + `trade_allowed=True` places bracketed MT5 order, persists `OPEN` trade in SQLite, survives engine re-instantiation, and reconciles closed deal PnL from `FakeMT5.history_deals_get`;
  - `last_bar_ts` loaded from SQLite prevents duplicate order on restart.
- [ ] **Step 2:** Run `pytest tests/test_liq_fp_live_engine.py -k sqlite_engine -q` -> verify RED.
- [ ] **Step 3:** Wire `LiveTradeStore` cleanly into `LiqFpLiveEngine` (respecting existing `state.json` parity so zero existing callers break) and configure approved MT5 account mapping.
- [ ] **Step 4:** Re-run `pytest` -> verify GREEN.

### Task 3: Server Endpoints (`GET /api/liq/live-engine`, `POST /api/liq/live-engine/toggle`) & Single-File Launcher (`start_live_terminal.py`)
**Files:**
- Modify: `scripts/inhouse_liq_server.py`
- Create: `start_live_terminal.py` (single-command entrypoint starting both `:3057` HTTP server + background `LiqFpLiveEngine` loop thread)
- Test: `tests/test_liq_fp_live_engine.py`

- [ ] **Step 1:** Write TDD test exercising `POST /api/liq/live-engine/toggle` (`{"enabled": true/false}`) and verifying `GET /api/liq/live-engine` returns `execution_enabled`, `pnl_summary`, `db_trades`, and `trading_logs`, plus smoke test for `start_live_terminal.py` loop lifecycle.
- [ ] **Step 2:** Run `pytest` -> verify RED.
- [ ] **Step 3:** Implement `do_POST` on `LiqHandler` (`scripts/inhouse_liq_server.py`) updating SQLite cleanly and create `start_live_terminal.py` (`--port 3057 --poll-sec 60`, auto-building stale UI bundle if needed, opening/printing `http://127.0.0.1:3057`, spawning daemon `LiqFpLiveEngine` worker thread sharing `LiveTradeStore`).
- [ ] **Step 4:** Run `pytest` -> verify GREEN.

### Task 4: UI Top-Bar LIVE/DRY Switch + Persistent PnL & Trading Logs View (`scripts/legend_ui/`)
**Files:**
- Modify: `scripts/legend_ui/index.html`
- Modify: `scripts/legend_ui/src/app.ts`
- Rebuild: `scripts/legend_ui/dist/app.css`, `scripts/legend_ui/dist/app.js`

- [ ] **Step 1:** Add prominent **Engine Execution Switch** (`DRY · LOG ONLY` vs `LIVE · MT5 PUNCH`) + **Live Account & PnL badge** in the Tier-1 header bar in `index.html`, with a one-click confirmation modal/prompt before arming `LIVE`.
- [ ] **Step 2:** Upgrade `renderLiveEngine()` in `src/app.ts` to render:
  - **SQLite Persistent PnL Strip**: Live Realized `$`, Live Floating `$`, Dry Sim PnL `$`, Win Rate %, Profit Factor, MT5 Interlock & Account badge;
  - **Trades History Table (`LIVE` & `DRY` filter)** survived across browser reloads and PC restarts;
  - **Live Execution & Scan Logs Panel** displaying color-coded `trading_logs` in real time.
- [ ] **Step 3:** Run `node scripts/legend_ui/build.mjs` cleanly (`exit 0`).

### Task 5: Full End-to-End Production Verification
- [ ] Run full `pytest tests/test_liq_fp_live_engine.py -q` (0 failures).
- [ ] Start single-file launcher `python start_live_terminal.py` on `:3057`.
- [ ] Verify via `browser` subagent: click UI switch ON -> OFF, verify SQLite persistence across hard browser page reload (`F5`), confirm Live Logs + PnL cards render with `0` console errors and `HTTP 200`.
- [ ] Run `python -m graphify update .`, `telemetry_16p_engine.py --verify-gate`, live MT5 readback, and `clear_cache_memory.py`.

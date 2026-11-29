# Liquidation Level & Footprint Terminal (`:3057`)

Self-contained institutional order-flow charting server, CoinGlass-parity synthetic liquidation & WaveTrend signal engine (`P3`), WAL SQLite persistence ledger, and MT5 execution terminal.

## Directory Layout

```text
liquidation_terminal/
  start_live_terminal.py        # Unified launcher (HTTP UI on :3057 + closed-candle P3 worker)
  engine/
    liq_fp_live_engine.py       # Closed-candle execution engine, 1% equity risk cap, interlock
    liq_fp_features.py          # Zero-lookahead causal features & Chandelier 3.5 ATR trail
    liq_fp_ml.py                # Ensemble v3 & 1m intrabar OOS / Monte Carlo portfolio simulator
    synth_liq_wt.py             # TF-Direct synthetic liquidation parity + LazyBear WaveTrend + P3 rules
    live_trade_store.py         # Thread-safe WAL SQLite trade/PnL/toggle/log repository
  server/
    inhouse_liq_server.py       # ThreadingHTTPServer API (:3057) + execution switch POST endpoint
    inhouse_liq_engine.py       # Binance exchange-direct Model 1/2/3 liquidation heatmap & MTF walls
    inhouse_fp_signals.py       # Footprint signals (abs, trap, exh, div, sdiv, finished auction)
  ui/                           # Tailwind CSS v4 + TypeScript 5 CoinGlass Legend Obsidian Graphite UI
    build.mjs                   # Compiles ui/input.css -> dist/app.css and src/app.ts -> dist/app.js
    index.html / src/app.ts
  models/
    liq_fp_ensemble_v1.pkl
    liq_fp_ensemble_v3.pkl
    synth_liq_tf_direct.pkl
  tests/
    test_liq_fp_live_engine.py  # Causal, SQLite persistence, HTTP API, UI bundle & parity tests
```

## Quickstart

```bash
# 1. Build UI bundle
node liquidation_terminal/ui/build.mjs

# 2. Launch unified server + P3 closed-candle engine (defaults to DRY RUN · LOG ONLY on boot)
python start_live_terminal.py --port 3057 --poll-sec 60

# 3. Run full test suite
pytest liquidation_terminal/tests/test_liq_fp_live_engine.py -q
```

## Safety & Execution Rules

- **Boot-Safe Toggle:** Execution switch in SQLite (`execution_enabled`) resets to `OFF` (`DRY RUN · LOG ONLY`) on every fresh process boot; browser refreshes preserve active toggle state.
- **Account Routing & Interlock:** Configured for Blueberry Markets MT5 `#5126976` (`HARD_CAP_USD = 25.00`, `1%` equity ceiling, `mt5.terminal_info().trade_allowed == True` mandatory before any live order or trail edit).
- **Persistent State:** Runtime SQLite WAL DB lives in `engine/data/live_trades.db` (gitignored).

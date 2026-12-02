# In-House Liquidation & Order-Flow Terminal (`:3057`)

Self-contained real-time Binance-direct liquidation heatmap, order-flow footprint, iceberg/DOM tape, and P3 closed-candle execution terminal serving at `http://127.0.0.1:3057/`. Zero dependency on external CoinGlass web cookies for core Model 1/2/3 grids, orderflow-synthesized liquidations, or live strategy execution.

## Architecture & Directory Layout

```text
liquidation_terminal/
├── start_live_terminal.py                 # Single-command HTTP UI (:3057) + P3 engine worker launcher
├── README.md
├── engine/
│   ├── liq_fp_live_engine.py              # P3 closed-candle engine (4H/1H WT + Liq + FP) & MT5 bridge
│   ├── liq_fp_features.py                 # Causal liquidation + footprint feature extraction
│   ├── liq_fp_ml.py                       # Zero-lookahead ML scoring & Be15/TP3 simulator
│   ├── live_trade_store.py                # SQLite WAL ledger (trades, mode switch, equity, logs)
│   ├── orderflow_liq_db.py                # DuckDB orderflow/liquidation research store loader
│   ├── synth_liq_orderflow.py             # Orderflow hurdle + GBDT liquidation synthesizer (M1/M2/M3)
│   └── synth_liq_wt.py                    # Structural WaveTrend + synthetic liquidation utilities
├── server/
│   ├── inhouse_liq_server.py              # Multi-threaded HTTP + API server (:3057)
│   ├── inhouse_liq_engine.py              # Model 1/2/3 liquidation heatmap + Legend key-level solver
│   ├── inhouse_whale_tracker.py           # Live Hyperliquid / Hyperdash whale resting orders & positions
│   └── inhouse_fp_signals.py              # Footprint signal detector (absorption, trap, exhaustion, div)
├── models/
│   ├── liq_fp_ensemble_v1.pkl             # P3 v1 ensemble model
│   ├── liq_fp_ensemble_v3.pkl             # P3 v3 5-model ER ensemble
│   ├── synth_liq_tf_direct.pkl            # Multi-timeframe liquidation direct predictor
│   └── synth_liq_orderflow_{btc,eth,sol,xau,xrp}.{pkl,_audit.json}
├── reports/
│   ├── p3_oos_summary.json / p3_oos_trades.csv
│   ├── exhaustion_defence_360_summary.json
│   ├── liq_htf_mr_360_summary.json
│   └── zscore_trail_compounding_summary.json
├── scripts/
│   ├── reproduce_p3_oos.py                # OOS baseline reproduction script
│   ├── research_exhaustion_defence_360.py
│   ├── research_liq_htf_mr_360.py
│   └── research_zscore_trail_compounding.py
├── tests/
│   ├── test_liq_fp_live_engine.py
│   └── test_synth_liq_orderflow.py
└── ui/                                    # React 19 + TypeScript + Tailwind v4 + LightweightCharts UI
    ├── build.mjs                          # Tailwind + tsc + Webpack bundle script -> ui/dist/
    ├── index.html
    ├── input.css
    ├── tsconfig.json
    ├── assets/liq_alert.mp3
    ├── dist/app.{css,js}
    └── src/
        ├── App.tsx
        ├── main.tsx
        ├── charts/LegendChartEngine.ts
        ├── components/{BottomAnalyticsDrawer,CommandPaletteModal,LeftToolRail,RightOrderFlowDock,WorkspaceHeader}.tsx
        ├── services/{audioAlerts,wsManager}.ts
        ├── store/terminalStore.ts
        ├── types/terminal.ts
        └── utils/formatters.ts
```

## Quick Start (PowerShell, repo root or `liquidation_terminal/`)

```powershell
# Launch interactive terminal + P3 worker (initial execution switch resets safely to DRY RUN / OFF)
python -u liquidation_terminal/start_live_terminal.py --port 3057 --poll-sec 60 --no-browser

# Or run a single synchronous dry check
python liquidation_terminal/start_live_terminal.py --dry-once

# Rebuild the React 19 UI bundle manually after ui/src edits
node liquidation_terminal/ui/build.mjs

# Run terminal + orderflow synthesizer tests
python -m pytest liquidation_terminal/tests/ -q
```

## Safety Guarantees

- Boot switch always resets `execution_mode` to `OFF` (`DRY RUN · LOG ONLY`) on restart in `LiveTradeStore`.
- Live MT5 (`#5126976`) submission requires both the UI execution toggle `ON` **and** desktop MT5 `terminal_info().trade_allowed == True`.
- Instance file lock (`.terminal_<port>.lock`) prevents duplicate engine loops from double-sizing orders.

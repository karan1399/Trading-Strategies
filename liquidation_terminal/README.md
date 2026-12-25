# In-House Liquidation & Order-Flow Terminal (`:3057`)

Self-contained real-time Binance-direct liquidation heatmap, order-flow footprint, iceberg/DOM tape, and P3 closed-candle execution terminal serving at `http://127.0.0.1:3057/`. Zero dependency on external CoinGlass web cookies for core Model 1/2/3 grids, orderflow-synthesized liquidations, or live strategy execution.

## Account HUD and initiation research

- The HUD shows only fresh, matched MT5 account data. **Daily loss room** is the engine's daily cap less measured loss, not permission to add risk; **Peak DD room** uses the separately configured engine breaker. Spread/SL is for observed open legs, not a proposed entry quote.
- Set `Z2_FUNDEDNEXT_PHASE_START_BALANCE_USD` in the terminal API process to the operator-verified Phase 2 opening balance. Until set, distance to the configured +$200 scenario is unavailable. The calculation uses realized balance and is not a firm pass confirmation.
- A+ and Legend pills come from the current server signal snapshot and match symbol, setup, side and confirmation bar. The displayed Crypto Physics score is not the archived HF score. No score is imputed for other classes or for missing signal metadata.
- Run `python -m liquidation_terminal.scripts.z2_initiation_research --output liquidation_terminal/reports/z2_initiation_2026-12-18.json` for the offline benchmark and matched 10,000-path scenarios. The report labels the Z2+BOS control as a proxy, lists unobserved data, and does not authorize promotion or change execution settings.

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
│   ├── 2026-12-06-full-audit-and-hardening.md
│   ├── 2026-12-06-reliability-review.md
│   ├── 2026-12-06-feature-verification.md
│   ├── p3_oos_summary.json / p3_oos_trades.csv
│   ├── exhaustion_defence_360_summary.json
│   ├── liq_htf_mr_360_summary.json
│   └── zscore_trail_compounding_summary.json
├── research/
│   ├── harness.py                         # Slice-isolated IS/OOS & walk-forward backtest harness
│   ├── risk_engine.py                     # Constitutional 1% ceiling, >=2R & DD circuit-breaker engine
│   ├── validate_edge.py                   # Causal multi-asset parameter & Monte Carlo validator
│   └── institutional_registry.json        # Evidence-scoped institutional address registry
├── scripts/
│   ├── reproduce_p3_oos.py                # OOS baseline reproduction script
│   ├── research_exhaustion_defence_360.py
│   ├── research_liq_htf_mr_360.py
│   └── research_zscore_trail_compounding.py
├── tests/
│   ├── test_audit_regressions.py          # Full-stack audit regression suite (equity, DRY_PENDING, stale, causal)
│   ├── test_feed_health.py / test_http_boundary.py / test_fx_and_quant.py
│   ├── test_liq_fp_live_engine.py / test_synth_liq_orderflow.py
│   ├── *.test.mjs                         # Node TypeScript transport, spike, risk & WS scaling tests
│   └── browser/{playwright.config.mjs,fixture_server.py,terminal.spec.mjs}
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

## Install and inspect safely (repo root)

Use Python 3.11+ and Node 22. The terminal has its own Python dependencies;
the repository root's gs-quant requirements are a separate application.

```sh
python -m venv .venv
# Activate .venv: Windows .venv\\Scripts\\Activate.ps1; Linux/macOS source .venv/bin/activate
python -m pip install -r liquidation_terminal/requirements.txt pytest
npm ci
npm run terminal:build

# Recommended for inspection: no execution worker, no execution-state reset,
# disabled execution controls, and a separate ledger.
python -u liquidation_terminal/start_live_terminal.py --ui-only --no-browser --db-path .cache/terminal-preview.db
```

Open `http://127.0.0.1:3057/`. Market APIs still require outbound exchange
connectivity; UI-only is **not** an offline data simulator. Missing data must
remain unavailable, not be substituted with invented prices. Model-derived
liquidation levels are estimates, not observed exchange liquidations.
Only load trusted repository model artifacts: Python pickle is executable code.

For the authorized operator on the MT5 host only:

```sh
# Starts the trading worker; execution switch initially resets to OFF.
python -u liquidation_terminal/start_live_terminal.py --port 3057 --poll-sec 60 --no-browser
# Single synchronous engine cycle without order placement:
python liquidation_terminal/start_live_terminal.py --dry-once
```

UI-only cannot be combined with `--dry-once`. UI-only is an execution-control
boundary, not a filesystem read-only mode: its ledger may be initialized and
analytics may populate caches. Use a separate `--db-path` when inspecting.

## Execution safeguards and deployment boundary

- Normal worker startup resets the execution switch to OFF; UI-only does not
  change an existing switch and never starts the worker.
- Passing a custom `--db-path` automatically isolates both the SQLite ledger
  and its companion `<db-stem>.state.json` snapshot so inspection/simulation
  runs never overwrite `engine/data/liq_fp_live_state.json`.
- Intraday drawdown breakers and `/api/liq/quant` dollar-risk sizing accept
  **verified** MT5 equity only (`connected == True`, `account_match == True`,
  non-replay scan mode). Wrong-account logins, offline `$2,500` simulation
  fallbacks, and negative-EV (`REJECT`) barrier candidates never anchor
  `dd_anchor["peak_eq"]` or recommend positive dollar risk.
- Paper (`DRY`) `LIMIT` setups open as `DRY_PENDING` and transition to
  `DRY_OPEN` only when subsequent bar range touches `entry_price` (expiring as
  `DRY_EXPIRED` after 96h if untouched); `MARKET` setups open immediately as
  `DRY_OPEN`.
- Querying `?refresh=1` on `/api/liq/chart`, `/api/liq/signals`, `/api/liq/fp`,
  `/api/liq/sweep-timing`, or `/api/liq/quant` bypasses the in-memory TTL
  cache. `/api/liq/fp` accepts `&imb=` / `&imb_ratio=` and maps `tick_mult=0`
  ("Auto") to `1.0x` base tick.
- Live MT5 submission has account/trading interlocks. The browser additionally
  requires confirmation before enabling execution and refuses to arm from
  unavailable or outdated engine status. Execution remains solely the authorized
  operator's responsibility under `desk/AUTHORITY.md`.
- Worker launches use a ledger-scoped `<database-stem>.engine.lock`, including
  dry-once launches, so different HTTP ports do not bypass that ledger's lock.
  Do not delete a lock while its process is alive. This PID-file mechanism is
  not a distributed lock or an exactly-once order-submission guarantee.
- Toggle requests require a same-origin JSON request, per-process CSRF token,
  and a literal JSON boolean. UI-only rejects toggles server-side.
- This HTTP server has **no user authentication**. Keep it loopback-only by
  default; a remote preview must be behind a trusted access-controlled proxy.
  Host/Origin checks and a CSRF token are not remote-user authentication.
- Stop any older worker before upgrading. The ledger lock filename changed
  from the old port-scoped lock; an old binary will not honor the new lock.

## Checks

```sh
npm run terminal:build
npm run terminal:test:ui
python -m pytest liquidation_terminal/tests -q
```

The terminal-specific GitHub Actions workflow runs these checks independently
of the repository's Next.js application. `playwright.config.mjs` automatically
detects `.venv/bin/python` (or `.venv/Scripts/python.exe` / `python3`) when
`TERMINAL_PYTHON` is unset. See
[`reports/2026-12-06-full-audit-and-hardening.md`](reports/2026-12-06-full-audit-and-hardening.md)
and [`reports/2026-12-06-reliability-review.md`](reports/2026-12-06-reliability-review.md)
for verified scope, ranked audit fixes, limitations, and remaining operator-host boundaries.

### Browser workflows and current acceptance status

```sh
npx playwright install --with-deps chromium
npm run terminal:test:browser
```

This starts a test-only server on port 3061 with deterministic market inputs.
It checks HTTP-to-browser calculations/rendering, query changes, settings,
replay/focus controls, populated order-flow interactions, disabled execution,
HTML gateway errors/retry and mobile navigation. It does **not** certify live
exchange/MT5 operation. No test inputs are enabled by the production launcher.
Use `TERMINAL_PYTHON` to select a virtualenv Python if it is not activated.
See the [follow-up feature verification matrix](reports/2026-12-06-feature-verification.md)
for the incomplete live acceptance and remaining blockers. A green WebSocket
badge or empty event panel is not proof that the historical-data APIs work.

### Actual-server acceptance (separate, mandatory before live-readiness claims)

With the terminal already running in **UI-only mode** on port 3057:

```sh
npm run terminal:test:live
```

This command **does not start the fixture server**. It checks the real chart,
all seven timeframe payloads, footprint/rendering, required feed inputs and
read-only controls. It performs GETs only: no execution toggle or venue order.
The default is `http://127.0.0.1:3057`; `TERMINAL_LIVE_URL` can select the actual
read-only deployment origin. Do not point it at a trading-enabled instance:
that violates the verification instance's disabled-controls requirement.
Failure traces are saved in ignored `.cache/terminal-live-results`.

For an exchange-connected operator machine with the dependencies installed,
start a separate read-only instance against a separate ledger, then run the
command above in another terminal:

```sh
python liquidation_terminal/start_live_terminal.py --ui-only --host 127.0.0.1 --port 3057 --no-browser --db-path .cache/terminal-acceptance.db
```

The fixture and actual-server commands are not interchangeable. The current
Arena sandbox disallows exchange API egress: **24 of 27 expanded actual-server
checks failed on 2026-12-06**, including the chart and all three chain monitors.
Disabled execution, registry and honest institutional unavailable-state rendering
passed; none of those passes establishes live feed connectivity. This is a blocked acceptance result, not a working-live demonstration.
A platform/runtime with exchange connectivity is required to continue actual
acceptance. Do not bypass certificate verification or substitute test data.
Passing this gate is still not sufficient for live trading: it does not
certify every venue's numerical accuracy, alert audio or any MT5/order lifecycle.

### Institutional address research (read-only)

The **Institutions** order-flow tab separates source attribution from chain
activity. Selected BlackRock/IBIT, Binance and Bitfinex BTC addresses have
original-source links, review/disclosure dates, partial-coverage caveats and a
read-only recent-transfer monitor. IBIT attribution is third-party only;
Binance/Bitfinex disclosures are historical, not proof of current control.
BlackRock's official BUIDL contract is reference-only, not a treasury wallet.
**No transfer is labelled a buy/sell or used to authorize a trade.**

See [research semantics and exclusions](research/README.md),
[the machine-readable evidence registry](research/institutional_registry.json),
and [all 121 newly installed portable skills](../skills/INSTALLED.md).
LLMQuant Data is not connected. The runtime also blocks the chain API;
initial failures return unavailable/null, not zero balances. Test fixtures
cannot establish live wallet tracking. Run the separate real-server suite
before claiming live functionality.

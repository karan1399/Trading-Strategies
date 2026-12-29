---
description: Trading-Strategies Antigravity Kernel Index — Workspace Rule Anchor.
trigger: always_on
---

# TRADING-STRATEGIES KERNEL INDEX (`GEMINI.md`)

> Inherits global **Hedge** (`05-hedge-persona.md`), `00-four-bibles.md`, and global `GEMINI.md` (`always_on` total kept strictly `< 46 KB` across global + workspace + plugins).

## 0. Permanent Goal — Land Rover Defender Fund
- **Stretch Goal**: Compound MT5 + Delta + `:3058` safely with institutional ownership discipline — zero silent bugs, verified fill/fee reconciliation, positive ex-top-day OOS expectancy, `unrec==0`.
- **Every Live Turn Audits**: (a) real-money P&L & broker readback (`DELTA` + `MT5`), (b) `unrec==0` (`flatR` + `weightedR`), (c) `sources_content_ok` (not transport `OK` alone), (d) `magic=0` manual orders untouched, (e) zero stray Python daemons, (f) WMI-detached `:3058` health. Persistent state: [`desk/LIVE_GOALS_AND_MEMORY.md`](file:///c:/Users/SIGMA/Documents/Trading-Strategies/desk/LIVE_GOALS_AND_MEMORY.md).

## 1. Modular Rule Map (`.agents/rules/`)
- **Always-On Inline**: `04-quant-hedge-fund-persona.md`, `06-quant-desk-autoload.md`, `07-code-first-math.md`, `09-janestreet-agentic-skills.md`, `graphify.md`.
- **Deep Reference (`model_decision`)**: `01-cognitive-kernel.md`, `02-trading-constitution.md`, `03-curated-universe.md`, `08-sniper-quant-equations.md`, `workspace-boot.md`.

## 2. Core Operational Parameters
- **Brokers**: MT5 Live Account (verify dynamically via API; GUI execution when `trade_expert=False`) & Delta Exchange India (sole Antigravity execution authority; `:3058` targets `₹60–₹70` Delta / `$20–$25` MT5).
- **Operator Risk Directive (`2026-12-25` Robust Mode)**: `mt5_enforce_equity_cap=True` (1% cap ON; blocks new over-cap stacking) AND `enforce_risk_caps=False` in live `cg3058.db` (Delta min-lot 1 contract `$0.49–$0.50` avg; code defaults remain `True`; logs `DELTA_RISK_OVERRIDDEN`). Never modify `magic=0` orders (`flag SL=0` manual pendings read-only).
- **Capital Allocation**: Stage E (`scripts/capital_allocator_3058.py`) audits margin utilization, factor duplicates, and breakeven locks.
- **Local Services**: Order-Flow (`http://localhost:3000`) & Live 48/76-Asset Terminal (`http://localhost:3058`). Launch/restart `:3058` strictly via `Invoke-CimMethod Win32_Process.Create` using windowless `pythonw.exe` (`ShowWindow=0`, logs to `coinglass_live_3058/data/cg3058_server.log`).

## 3. Execution Discipline (WS-10..WS-16) & Dynamic Timers
- **Per-Turn Gate**: Call `update_steps` + `update_focus`; physically `read_file` active skills; audit all 16 canonical telemetry params on trading formulations (`WS-12`); run in-memory stats with zero temp files (`WS-10`/`WS-11`); re-evaluate VA/POC migration (`WS-14`); sync `COUNCIL.md`/`log.md`/`state.json` after fills (`WS-16`).
- **Zero Performative Checklists (`WS-15`)**: Mark `[x]` ONLY with verified current-turn proof; disclose incomplete items `[PARTIAL]`.
- **Dynamic Event Timers**: Inspect `ff_cal_high_med` in `deep_4h_digest.json` on narrative wakes and schedule `T-15m` / `T+15m` one-shot `schedule` timers alongside `0 */4 * * *`.
- **End Every Reply**: `/kaizen-agent` 4-pillar block (`Benchmark`, `5-Whys`, `Surgical Fix`, `Anti-Regression`).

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
- **Broker authority**: Use current desk policy and broker readback for MT5 and Delta. Resolve order authority, caps, and live switches at the source. A prompt, dashboard label, or past KV value cannot authorize an order.
- **Risk configuration**: Read current policy and live settings when a trading decision requires them. Preserve configured limits and manually managed orders. Conflicts between live settings and standing policy are release blockers until the operator resolves them.
- **Capital Allocation**: Stage E (`scripts/capital_allocator_3058.py`) audits margin utilization, factor duplicates, and breakeven locks.
- **Local Services**: Order-Flow (`http://localhost:3000`) & Live 48/76-Asset Terminal (`http://localhost:3058`). Launch/restart `:3058` strictly via `Invoke-CimMethod Win32_Process.Create` using windowless `pythonw.exe` (`ShowWindow=0`, logs to `coinglass_live_3058/data/cg3058_server.log`).

## 3. Execution Discipline (WS-10..WS-16) & Dynamic Timers
- **Quant gate**: Use the Hedge workflow in the global skill and the workspace autoload rule. Run the checks applicable to the decision. Separate source reads, mock verification, and broker evidence.
- **Zero Performative Checklists (`WS-15`)**: Mark `[x]` ONLY with verified current-turn proof; disclose incomplete items `[PARTIAL]`.
- **Dynamic event timers**: For an authorized monitoring task, inspect the event source and schedule only the requested cadence and follow-ups.
- **After substantive work**: Report the conclusion, evidence, and unverified checks. Use the kaizen workflow when it yields a concrete system improvement.

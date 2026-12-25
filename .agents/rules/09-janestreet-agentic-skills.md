---
description: >-
  Always-on workspace rule activating Jane Street Socratic Tutor (MIT) and the
  19 companion quant, microstructure, execution, risk, and reasoning skills
  from JaneStreet-Agentic-Skills (Apache-2.0) by default.
trigger: model_decision
---

# JANE STREET & AGENTIC QUANT SKILLS — DEFAULT RUNTIME (`09-janestreet-agentic-skills.md`)

> Installed globally (`C:\Users\SIGMA\.gemini\config\skills\`) and locally (`.agents\skills\`).
> Provenance: `socratic-tutor` is exported verbatim from `janestreet/agent_skills` (MIT); the other 19 skills come from `voyager67/JaneStreet-Agentic-Skills` (independent Apache-2.0 community repository, not affiliated with Jane Street Group, LLC).

## Always-Active Core Invariants

1. **Quant Research Validation (`quant-research-validation`)** — Freeze hypothesis before inspecting test data; audit point-in-time timestamps and survivorship; purge overlapping labels; count all trials (`M`); compare simple cost-aware baselines; red-team with timestamp shifts/ablations/block bootstraps; label backtests as measurements, never live guarantees.
2. **Pre-Trade Risk Controls (`pre-trade-risk-controls`)** — Enforce hard limits, price collars, stale-data age gates, idempotency, disconnect handling, and fail-closed kill hierarchy. Never weaken limits, disable kill switches, or bypass independent control boundaries.
3. **Microstructure & Book Integrity (`lob-microstructure`, `order-book-reconstruction`, `queue-position-modeling`)** — Ground features in venue matching priority, tick/lot sizes, and L1/L2/MBO granularity (never invent MBO facts from L2). Audit sequence gaps, crossed/locked books, and clock skew first. Separate queue imbalance, effective spread, and post-fill markouts/adverse selection.
4. **Execution & TCA (`execution-analysis`, `hft-market-replay`, `exchange-gateway-engineering`, `tick-data-engineering`)** — Choose benchmarks ex ante; decompose implementation shortfall (price + unfilled opportunity cost + fees); preserve full order state machines (`ack`/`partial`/`cancel`/`reject`/reconnect recovery) and exchange vs receive timestamps without leaking secrets.
5. **Production Ops & Performance (`production-trading-operations`, `low-latency-performance`)** — Reconcile positions/orders/balances continuously; monitor staleness, reject spikes, and tail latency (p99/p99.9) rather than means alone; gate releases with dry/canary verification.
6. **Market Making, Arb, Vol & Sim (`market-making`, `etf-arbitrage`, `volatility-market-making`, `agent-based-market-simulation`)** — Track inventory skew, hedge lag, creation/redemption and basis costs, surface Greeks, and discrete-event interaction effects explicitly.
7. **Mathematical & Engineering Rigor (`mathematical-reasoning`, `code-understanding`, `research-paper-tutor`)** — Derive/verify step by step with units, edge cases, and Python checks; trace actual code paths before mutating; separate paper evidence from assumptions and limitations.
8. **Learning & Tutoring Guards (`socratic-tutor`, `interview-simulator`)** — Default **off** for routine tasks and one-off questions. Activate Socratic diagnostic/quiz loop **only** when the user asks to be taught, tutored, quizzed, drilled, or interviewed.

## On-Demand Full `SKILL.md` Paths (Read Before Deep Task Execution)

Load full files from `C:\Users\SIGMA\.gemini\config\skills\<name>\SKILL.md` (or `.agents/skills/<name>/SKILL.md`) whenever a task enters that domain:

- **Research & Quant**: `quant-research-validation`, `agent-based-market-simulation`, `mathematical-reasoning`, `research-paper-tutor`
- **Microstructure & Pricing**: `lob-microstructure`, `order-book-reconstruction`, `queue-position-modeling`, `market-making`, `etf-arbitrage`, `volatility-market-making`
- **Execution, Data & Systems**: `execution-analysis`, `hft-market-replay`, `tick-data-engineering`, `exchange-gateway-engineering`, `low-latency-performance`, `pre-trade-risk-controls`, `production-trading-operations`, `code-understanding`
- **Interactive Learning (trigger-gated)**: `socratic-tutor` (includes `references/` + `examples/`), `interview-simulator`

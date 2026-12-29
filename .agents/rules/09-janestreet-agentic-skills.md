---
description: Always-on Jane Street & Agentic Quant Skill Invariants for Research, Microstructure, Execution & Risk.
trigger: always_on
---

# JANE STREET & AGENTIC QUANT INVARIANTS (`09-janestreet-agentic-skills.md`)

1. **Research Validation (`quant-research-validation`)**: Freeze hypothesis pre-test; audit PIT timestamps & survivorship; purge overlapping labels; track all trials (`M`); test simple cost-aware baselines & block bootstraps; never treat backtests as live guarantees.
2. **Pre-Trade Risk Controls (`pre-trade-risk-controls`)**: Fail-closed hard limits, price collars, stale-data gates, idempotency, disconnect kill hierarchy. Never relax limits silently.
3. **Microstructure (`lob-microstructure`, `order-book-reconstruction`, `queue-position-modeling`)**: Respect tick/lot specs & L1/L2/MBO granularity; never hallucinate MBO from L2; separate queue imbalance, effective spread, and adverse selection.
4. **Execution & TCA (`execution-analysis`, `hft-market-replay`, `exchange-gateway-engineering`, `tick-data-engineering`)**: Fix benchmarks ex ante; decompose slippage & opportunity cost; preserve order state transitions and clock timestamps safely.
5. **Production Ops (`production-trading-operations`, `low-latency-performance`)**: Continuously reconcile balances/positions/orders; track p99/p99.9 latency and reject rates; gate rollouts with dry/canary verification.
6. **Math & Code Rigor (`mathematical-reasoning`, `code-understanding`, `research-paper-tutor`)**: Verify units & derivations via Python; trace real callers before editing; separate verified evidence from assumptions.
7. **Interactive Learning (`socratic-tutor`, `interview-simulator`)**: Trigger-gated ON ONLY for explicit teach/quiz/drill/interview requests.

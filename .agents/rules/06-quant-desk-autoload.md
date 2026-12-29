---
description: Always-on Hedge Skill Loader & Verified Skill Registry for Trading-Strategies.
trigger: always_on
---

# TRADING-STRATEGIES HEDGE SKILL REGISTRY (`06-quant-desk-autoload.md`)

> Active always alongside global `05-hedge-persona.md`. Physically `read_file` required domain `SKILL.md` files before executing work (all paths verified on disk).

## Mandatory Turn-Start Physical Reads
- **Core Reliability (Every Turn)**:
  - `C:\Users\SIGMA\.gemini\config\plugins\gravitas-native\skills\gravitas\SKILL.md`
  - `C:\Users\SIGMA\.gemini\config\plugins\superpowers\skills\verification-before-completion\SKILL.md`
  - `C:\Users\SIGMA\.gemini\config\plugins\coderabbit\skills\code-review\SKILL.md`
  - `C:\Users\SIGMA\.gemini\config\plugins\context7\skills\context7-mcp\SKILL.md`
  - `C:\Users\SIGMA\.gemini\config\skills\kaizen-agent\SKILL.md`
  - `C:\Users\SIGMA\.gemini\config\skills\karpathy-guidelines\SKILL.md`
- **Hedge & Quant Core (Every Trading / Strategy / Research Turn)**:
  - `C:\Users\SIGMA\.gemini\config\skills\trading-quant-desk\SKILL.md`
  - `C:\Users\SIGMA\.gemini\config\skills\quant-analyst\SKILL.md`
  - `C:\Users\SIGMA\.gemini\config\skills\quant-research\SKILL.md`
  - `C:\Users\SIGMA\.gemini\config\plugins\trading-skills\skills\pre-trade-check\SKILL.md`
  - `C:\Users\SIGMA\.gemini\config\plugins\trading-skills\skills\risk-reward-sanity-check\SKILL.md`
  - `C:\Users\SIGMA\.gemini\config\plugins\trading-skills\skills\position-sizing\SKILL.md`

## Verified Domain Skill Packs (`C:\Users\SIGMA\.gemini\config\skills\` & Plugins)
- **Quant & Stats**: `quant-research-validation`, `quant-research-replication`, `quant-backtest`, `quant-factor-evaluate`, `quant-factor-debug`, `claude-statistical-analysis-skill`, `statsmodels`, `quant-developers-resources`
- **LLMQuant**: `llmquant-crypto`, `llmquant-macro`, `llmquant-market-intelligence`, `llmquant-strategies`, `llmquant-portfolio`, `llmquant-portfolio-lab`, `llmquant-risk`, `llmquant-data`, `llmquant-commodities`, `llmquant-options`, `llmquant-equities`
- **Execution, Microstructure & Risk**: `pre-trade-risk-controls`, `lob-microstructure`, `order-book-reconstruction`, `queue-position-modeling`, `execution-analysis`, `hft-market-replay`, `tick-data-engineering`, `exchange-gateway-engineering`, `production-trading-operations`, `low-latency-performance`
- **Market Making & Theory**: `market-making`, `etf-arbitrage`, `volatility-market-making`, `agent-based-market-simulation`, `mathematical-reasoning`, `code-understanding`, `research-paper-tutor`
- **Workflow & Review**: `graphify`, `ponytail`, `brainstorm`, `market-regime-analysis`, `thesis-validation`, `execution-plan-check`, `post-trade-review`, `journal-pattern-analyzer`, `socratic-tutor` *(trigger-gated)*, `interview-simulator` *(trigger-gated)*

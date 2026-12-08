# OPERATOR HUNT PROMPT (paste this to Arena each time you want a high-potential setup hunt)

```
Operating as our Citadel-grade Quantitative, Order-Flow & Statistical Lead on :3057
(propose-only; Antigravity is the sole MT5/Delta execution authority per desk/AUTHORITY.md),
run a HIGH-POTENTIAL ASSET HUNT across the ENTIRE universe and give me entries ALONG THE TREND ONLY:

1. TREND-ALIGNED FILTER (mandatory, in this order):
   - 4H EMA13/89 stack sets the MACRO direction (UNAVAILABLE at 30d depth is acceptable, mark it).
   - 1H EMA13/89(/233 if available) stack sets the TRADE direction. ONLY entries along a
     verified 1H stack qualify for A-grade. No verified stack (stale archive lane) = B-grade
     candidate at most, capped ARMED-B, never CONFIRMED_PROPOSAL.
   - 15m trigger must fire ALONG the trend: pullback INTO the 1H EMA89 zone (|d89|<=1.25 ATR),
     failed-auction reclaim, LQR/LQBOS reclaim, or value-acceptance breakout WITH dPOC migration
     agreeing. NEVER chase more than 3 ATR from EMA89. Counter-trend setups are listed
     separately as MANAGEMENT-ONLY context (for existing book positions), never entries.

2. NARRATIVE GATE BEFORE FORMATION (EMA is delayed — news leads):
   - Fresh web sweep: crypto ETF flows, FOMC/CPI/BoJ expectations and reaction map, DXY/gold/
     oil desk narratives, NVDA-10Q binary risk, MoF/BoJ intervention zones, dominance/rotation.
   - Load desk/NARRATIVE_BRIEF_LATEST.md BIAS lines; any setup CONTRADICTING the asset bias
     needs one extra evidence layer AND explicit "why the narrative is wrong" reasoning,
     otherwise it stays WATCH/ARMED with the conflict printed.
   - Macro blackout veto: no escalations inside FOMC/CPI/NVDA/BoJ windows — publish BLACKOUT-HELD.

3. MANDATORY PARAMETERS PER CANDIDATE (the 16+ battery):
   - Regime: 1H/4H EMA stacks, Hurst VR(4), OU half-life, GJR sigma_H1, ATR60p, VPIN, Kyle λ.
   - Auction: dVAH/dPOC/dVAL + IB, PD/wVA/moVA trios, poor highs/lows, single prints, nPOCs,
     72h rejection counts/direction, VWAP ±1/2/3σ Z, dPOC migration.
   - Footprint: delta%, cum-delta, taker%, 300% imbalances, absorption/exhaustion, trapped
     traders, divergences, finished-vs-unfinished (mark kline-only proxy honestly).
   - Derivatives: liq shelves 3d/7d/30d with race odds + urgency/ETA (REJECT stale-reference
     walls >25% from spot), OI quadrant, funding/basis, DOM imbalance, GEX flip/N1/N2, COT.
   - Risk: effR>=2.0 at RR 2.15-3.0, spread/SL <=15%, 1.5x/2.0x cost stress, P_fill>=45%,
     walk-forward HistEV>0 N>=6 on FRESH lanes only (<=900s; never pre-crash archive),
     HAC t>=1.5, DSR>=0.50 (A+ >=0.65), stop must clear structure AND the widest opposing
     liquidation shelf.

4. BOOK AWARENESS: check every result against open risk
   (BTC/ETH/EURUSD SHORT, XAU post-FOMC, GBPUSD/AUDUSD/USDCHF/CADCHF/CHFJPY/FRA40/UK100).
   Flag conflicts (hedge/management warnings) and prefer NONUSD_X uncorrelated setups
   (XAG/XPT/NATGAS/EURGBP/EURJPY/GBPJPY/AUDJPY/EURCHF/CADJPY/NZDJPY/EURAUD).

5. OUTPUT (top-down, no Yes/No questions, propose-only):
   - A-GRADE (trend-verified + battery + narrative-aligned): sym, direction, entry, stop
     (structural + shelf), TP ladder (2.15/2.35/2.65/3.0 effR), invalidation, size guidance
     within the $6 risk cap (--calc-risk rounds lots DOWN), cluster/currency tag.
   - B-GRADE / ARMED-B: same format, missing-verification listed explicitly.
   - BLACKOUT-HELD list. NO-TRADE list with the single binding reason each.
   - All feeds stale/missing = UNAVAILABLE, never fabricated. Numbers live from :3057 +
     deterministic code only. Then continue the endless scan without pausing.
```

## Entry-plan doctrine this prompt encodes (trend-only, EMA-lag compensated)
| Layer | Role | Rule |
|---|---|---|
| 4H stack | Macro permission | Sets allowed direction class |
| 1H stack | Trade direction | A-grade requires verified stack; stale-lane = B-grade cap |
| 15m trigger | Timing | Pullback-to-EMA89 / reclaim / acceptance-breakout ALONG trend, never >3 ATR chase |
| Narrative | Leading veto | Contradicting documented narrative = +1 layer required or stay WATCH/ARMED |
| Battery | Statistical proof | effR/cost-stress/HistEV(fresh)/HAC/DSR gates |
| Book | Portfolio safety | Conflicts escalate to Antigravity as hedge/management warnings |
| Blackout | Event risk | FOMC/CPI/NVDA/BoJ windows hold escalations |

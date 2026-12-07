# Liquidation Terminal — Full-Depth Opportunity Book v2
**2026-12-07 ~18:00 UTC · Every asset class · orderflow · footprint · trend · liquidation
Sources: `/api/liq/{bos-radar,signals,footprint,sweep-timing,sweep-radar,tape,spike-feed,confluence,strategy-sleeves,chart,universe}`**

## Data-vintage matrix (what is LIVE vs stale — read first)

| Endpoint | Vintage | Note |
|---|---|---|
| sweep-timing / sweep-radar (1st pull) | ✅ LIVE klines | px anchors: BTC 47,155 · ETH 1,451 · SOL 59.95 · XAU 3,748.6 · XAG 44.71 · CL 81.91 · NVDA 130.19 · TSLA 365.29 · HYPE 58.09 |
| sweep-timing (2nd pull) | ❌ stale cache | fell back to parquet (BTC 60,613…) — **ignored** |
| bos-radar / activeBosWatches | ✅ LIVE (forming prices match live px) | window-limited: each watch shows `barsRemaining` |
| footprint `/api/liq/fp` | ✅ REAL ticks on **EURUSD, USDJPY only** (`mt5-quote-ticks+mt5-m5`) | all other syms `kline-only, coveredBars=0` → no tick footprint |
| tape | ⚠️ intermittent | 1st pull LIVE (OKX), re-pull n=0 (bridge hiccup) — use 1st |
| spike-feed default | ✅ LIVE 12-07 for BTC/ETH/SOL/XRP/HYPE/NVDA/TSLA/MSTR | XAU/XAG/CL spike-feed = 11-20 parquet ❌ |
| spike-feed `window=` override | ❌ forces parquet path | ignored |
| chart endpoint | ❌ all stale parquet (11-20/22) | trend from chart = structural only |
| confluence | ⚠️ semi-stale (lastPx = 4h close or parquet) | wall levels directional, verify live |
| strategy-sleeves telemetry | ✅ last closed 4h | gates/SIGNAL_ACTIVE are current |
| signals study/ladders | ✅ (USDJPY payload `staleAgeSec=266`) | |
| gex / icebergs / dom / deep-trades | ❌ outbound egress blocked | not used |
| /api/liq/quant | 🚫 stale archive | never cited |
| 502 on signals | BNB,SUI,ZEC,TAO,AVAX,1000PEPE,XPT,XPD,BZ,NATGAS,COPPER,PAXG,SPY,QQQ,IWM,SOXL,TQQQ,SMH,XLE,GDX,IBIT,EWY,EWJ,AAPL,MSFT,GOOGL,AMZN,META,AMD,AVGO,TSM,PLTR,COIN,HOOD,GBPUSD,AUDUSD,GBPJPY,EURJPY,USDCAD,NZDUSD,USDCHF,EURGBP | no live chart venue from container |

---

#1 · CRYPTO (24/7)

## BTC — two A+ sell watches + RED_ALERT long-wall magnet below
- **Trend:** D1 structural DOWN (parquet EMA stack bearish; live 47,155 still << sleeve ema89 59,309 / ema200 64,702). 4h sleeve close 45,474, **vwapZ −2.38, cvdZ −2.35, VPIN 0.99 (extreme toxicity), ADX 43.7**. S26+S21 **ARMED 3/3**, S19+S28 **BASKET_SHORT**.
- **Liquidation:** hottest zone = **long wall 46,761–46,996, $12.8M, RED_ALERT_IGNITED**, P(sweep 4h)=0.65 / 24h=0.84, dist 0.46%. Spike-feed LIVE: 15:00 **$295.5M shorts liquidated**, 15:30 **$250.7M** (the BOS spike), then 16:15 **LONGLIQ $13.4M CLV −0.96** = distribution. Confluence (semi-stale): 4h max-short wall 59,865 ($620M) far above; 15m/1h walls swept-heavy (hit 43–50%, rev 33–50%).
- **Orderflow:** 1st-pull tape **+55% long skew** (L $59k / S $17k; top long $29.5k @ 47,254) = retail longs under supply. Sleeve cvdZ −2.35 = CVD bears.
- **BOS watch #1 (primary):** A+ **sell**, spike 15:30, **entry 46,982.8** (retest), **inv 48,076.6 / estSl 49,018.8**, **TP2R 42,910.7**, **P=0.664, eR=0.992**, liqZ 4.82, **liqUsd $22.56M**, vwap 47,369 (vwapZ +0.21), HTF aligned ✓, ema89 ✗, choch pending, forming 47,500, **rem 40 bars**.
- **BOS watch #2 (fresh, weaker):** A+ sell, spike 17:00, entry 47,544, P=0.47, eR=0.48, liqZ 0, rem 11 — forming already at 47,544; skip (no liquidation backing).
- **Formation (primary):** **sell-limit 46,983** (needs −0.35% dip; fills into the $12.8M wall) · **SL 48,077** (inv) · **TP1 46,761** (wall top, partial) · **TP2 44,858** (2R) · runner 42,911 (estTp2r, cascade path 36%). Watch fills *as* the wall sweeps — use 1m absorption at wick to confirm (terminal's own resolve rule).

## ETH — S26 SIGNAL_ACTIVE sell (3/3) + wall $10.5M below
- **Trend:** 4h close 1,414, **vwapZ −3.26, cvdZ −2.71, CCI −179**, ema89 1,687 / ema200 1,853 above price = DOWN. **S26 Dual-Thrust SELL SIGNAL_ACTIVE 3/3** (gates: k=0.55 break px 1414 vs 1511 · 1D EMA stack aligned · daily d% −4.4% CLV −0.40). **S20 Crowded-Funding Fade ARMED 4/5 (WR 84.3, PF 3.06)**. S28 BASKET_SHORT.
- **Liquidation:** long wall **1,422–1,432, $10.5M**, P4h 0.29, NEUTRAL_DIFFUSIVE, dist 1.6%. Dual-race (stale-priced, levels only): short wall 1,727–1,740 ($44M) above vs long 1,664–1,672 below → forensic favors **short wall first 0.548** = rallies into 1,730s are supply.
- **Orderflow:** tape 1st pull **+46% long** (L $94.8k) = buyers into the active sell. Spike-feed LIVE: 16:15 CLV −0.89, 17:15 CLV −0.80 = sellers pressing; 17:00 pop +0.91 failed at 1,458.
- **Formation:** **sell rallies 1,460–1,475** (H1 VWAP rebuild) · **SL 1,490** (above 1,472.84 failed pop) · **TP1 1,427** (wall) · **TP2 1,400**. Sleeve exit rule: 68% @ +0.85R+BE, 32% trail 3.6×ATR.

## SOL — S26 SIGNAL_ACTIVE sell + B-grade BOS + long wall $5.5M
- **Trend:** 4h close 57.57–61.29, **vwapZ −3.07, cvdZ −3.52, CCI −187, ADX 34.4, smartLs −1.84**, ema89 71.26 far above = DOWN. **S26 SELL SIGNAL_ACTIVE 3/3**, S21 ARMED 3/3.
- **Liquidation:** long wall **59.07–59.36, $5.5M**, P4h 0.45, ELEVATED, dist 1.1–1.2%, ETA median 2.6h. Overhead short walls (stale-priced levels): 70.89 / 71.65 / 74.22. Confluence 15m hit-rate 81%, rev 62%.
- **Orderflow:** tape **+75% long skew** (L $70.5k / S $10.2k) = crowd long into active sell. Spike-feed LIVE: CLV negative 15:15→16:45 (−0.67…−0.84), 17:00 +0.90 failed pop to 60.37, 17:30 back −0.70.
- **BOS:** grade **B** sell, spike 17:00, **entry 59.58**, inv 60.41 / estSl 61.10, TP2R 56.55, **P=0.522, eR=0.566**, liqZ 2.47 (both sides), vwapZ −1.65, choch formed, forming 60.29, rem 46.
- **Formation:** ① **sell retest 60.30–60.80** (BOS 59.58 is below price — prefer market structure: short under 60.41 inv) · **SL 61.10** · **TP1 59.23** (wall) · **TP2 56.55**; ② after wall sweep → **buy 59.07–59.36**, SL 58.40, TP 61.30 (reversal prior 63.7%).

## XRP — tape whale vs sleeve basket-short (conflict → conditional)
- **Trend:** sleeve close 0.7351, **vwapZ −2.59, cvdZ −2.54, VPIN 0.99, ADX 49.2, smartLs +3.14**, ema89 0.930 / ema200 1.015 above = DOWN. S28 BASKET_SHORT; S26/S22/S24 ARMED 2/3.
- **Orderflow:** tape 1st pull **+72% long**, single **long $194.6k @ 0.7783** — one actor loading. Recent CVD-div **sells all lost** (12-06: fwd +1.8%/−0.6% mixed; 12-07 00:00 sell fwd4 +0.87 = stopped).
- **Liquidation:** confluence short walls 0.939 ($23M) / 0.949 / 0.972 far above; 1h wall hit-rate 66.7%, **rev 87.5%** (1h walls reverse often). No active BOS.
- **Formation:** **conditional long on reclaim 0.794** (above whale bid shelf) · SL 0.782 · TP 0.8076 (GEX flip). Until 0.794 breaks: no trade (tape long vs D1 down = unresolved).

## DOGE — S26 SIGNAL_ACTIVE sell
- Sleeve close 0.047, **vwapZ −3.98, cvdZ −4.23** (worst CVD in universe), ema89 0.0576 above = DOWN. **S26 SELL 3/3**, S04 ARMED 3/3.
- Confluence short walls 0.0555 ($9.6M, 15m+1h+4h) / 0.0566; 1h hit-rate 91.7%, rev 81.8%. Spike-feed (parquet 11-25): Z_BOT clusters.
- **Formation:** sell rallies into **0.0480–0.0485** · SL 0.0492 · TP 0.0451 → 0.0440. Lower priority (no live tape/BOS).

## HYPE — IMMINENT_SWEEP (highest urgency in universe)
- **Liquidation:** long wall **57.79–57.84** (radar 57.32–57.75), dist **0.47%**, **P1h 0.59 / P4h 0.786 / P24h 0.898**, **urgency 100, ETA 0.69h (~41 min)**, regime **IMMINENT_SWEEP**, drivers: magnetic pull +0.85, closing momentum +1.9σ, **eroded shelf (2 prior near-miss probes)**. Post-sweep base: **reversal 63.7% / cascade 36.3%**.
- **Orderflow:** spike-feed LIVE: Z_BOT/Z_TOP war every bar 16:00–17:45 (CLV ±0.9) = two-way fight *at* the wall edge. No sleeve (unavailable), no tape.
- **Formation:** **buy 57.79–57.85 limit** (the sweep itself) · **SL 57.20** (below zone, kills cascade path) · **TP1 59.50 · TP2 61.00**. Invalidation: 15m close < 57.20. Do not front-run above 58.10 — let it sweep.

---

# 2 · METALS

## XAU / Gold — bullish sleeve telemetry vs D1-down structure; range between walls
- **Trend:** sleeve close 3,789 **> ema89 3,685 > ema200 3,779** (stack supporting!), **vwapZ +2.49, cvdZ +0.47, CCI +102, ADX 22.5** = only major with **bullish 4h telemetry**. No armed sleeves. Chart-parquet D1 says DOWN (structural, 16d stale) — **trust live telemetry over parquet**.
- **Liquidation (confluence, lastPx 3,789 vs live 3,748.6):** short walls **3,827.1 ($83.6M, 15m+1h)** and **3,871.5 ($63.5M)** above; support wall **3,645.4 ($58.7M)** below; 4h max-long 3,602 ($46M). 1h wall behavior: **hit 28.6% but rev 100%** (2/2) — walls above have reversed every touch. sweep-timing LIVE: long cushion **3,709–3,737**, P4h 0.21, **DORMANT_CUSHIONED** (don't chase — it waits).
- **Orderflow:** spike-feed ❌ stale (11-20). Signals 12-05: buy-div cluster, fwd mostly flat/small-win. Tape n/a.
- **Formation (range):** **buy 3,715–3,740** (cushion) · **SL 3,694** · **TP1 3,795** · **TP2 3,827** ($83.6M wall) · **TP3 3,871**. Inverse: **fade 3,825–3,835** with SL 3,845, TP 3,760 (the 100%-rev wall). FOMC Wednesday = event risk on both.

## XAG / Silver — S20 armed 4/5, wall below, squeeze narrative
- **Trend:** sleeve close 46.19, ema89 44.44 below / ema200 46.80 above = **transition**; **vwapZ +1.76, cvdZ −1.98, smartLs +1.73**. **S20 Crowded-Funding Fade ARMED 4/5** (one gate from fire).
- **Liquidation:** LIVE sweep: long wall **44.21–44.55**, P4h 0.33, ELEVATED, dist 0.73%. Confluence (lastPx 46.19): short walls **46.33 ($38.2M)** / 46.71 ($25.6M) above; 4h max-long 43.12 ($16M). 15m hit 60%, rev 66.7%.
- **Orderflow:** web: silver **net-short positioning** = squeeze fuel (external). Spike-feed ❌ stale. No tape.
- **Formation:** **buy 44.21–44.55** (sweep) · SL 43.80 · **TP1 46.19 → TP2 46.33 wall → 46.71**. Or if S20 fires: it's a fade strategy — aligns with selling a failed push above 46.7.

## XPT / XPD / PAXG — 502, no data (not covered from container).

---

# 3 · ENERGY

## CL / WTI — A+ BOS (P=0.845) but 2R already hit; RED_ALERT wall above (stale-priced)
- **Trend:** sleeve close 82.91 **< ema89 84.61 < ema200 86.79** = DOWN; **vwapZ −1.14, cvdZ +2.05 (divergent — CVD positive while price down), CCI −74.5, smartLs +0.5**. No armed sleeves.
- **BOS:** A+ **sell**, spike 08:15, **entry 84.279**, inv 84.67 / estSl 85.03, **TP2R 82.77**, **P=0.845, eR=1.535**, liqZ 42.42 (short-side), vwapZ −2.18, HTF+ema89 ✓, choch pending, **forming 81.788 = already through TP2R**, brk=true, **rem 11**. → *Setup completed without a retest fill; only re-entry is a far retest at 84.28.*
- **Liquidation:** LIVE sweep: long wall **80.90–81.51**, P4h 0.39, ELEVATED, dist 0.76–0.88%, NY clock 1.46×. (Stale-priced 2nd pull showed short wall 85.26 RED_ALERT P4h 0.60 — level 85.26 real, regime computed on bad px; treat as *level only*.) Confluence: short 85.29 ($17.4M); 1h walls hit 88.9%, **rev 100%**; 15m max-long 81.39.
- **Orderflow:** spike-feed ❌ stale (11-20). Tape n/a. Signals: 12-06 sells flat, 12-04 buy +1.12 won.
- **Formation:** ① **buy 81.00–81.50** (wall sweep) · SL 80.40 · TP 82.90 (sleeve VWAP reversion) · TP2 84.28 (BOS retest); ② **sell retest 84.28** only if bounce is strong (remote). Prefer ① — aligns with wall + 63.7% reversal prior.

## BZ / NATGAS — 502, not covered.

---

# 4 · EQUITIES & ETFs

## TSLA — A+ BOS P=0.768, liqZ 50, armed at the level
- **BOS:** A+ **sell**, spike 15:30, **entry 365.80**, **inv 369.22 / estSl 373.35**, **TP2R 350.70**, **P=0.768, eR=1.304**, **liqZ 50.02** (short-side; longLiqZ 1.57), vwap 377.64 (vwapZ −1.02), HTF+ema89 ✓, choch pending, forming 365.92 (at the level), **rem 40**.
- **Liquidation:** LIVE sweep long wall **353.87–354.75**, P4h 0.26, NEUTRAL, dist 3.0%, ETA 10.8h — **exactly the TP2R zone (350.7–354.8)**. Confluence unavailable (502).
- **Orderflow:** spike-feed LIVE: 17:30/17:45 **CLV +0.80/+0.90 Z_TOP** at 366.5–366.7 = buyers popping into the watch level (they are the fuel). 16:45 Z_BOT −0.89.
- **Formation:** **sell 365.80** (or market under 365.5 if it breaks first) · **SL 369.22** · **TP1 354.30** (wall) · **TP2 350.70**. R from inv-SL: (365.8−354.3)/(369.22−365.8) = **3.4R to the wall**.

## NVDA — BOS window expired; wall + CLV still valid
- **BOS:** A+ watch 130.11 formed 16:30 with **rem 3 → expired** (~17:15). No active watch now (re-pull bos=0).
- **Liquidation:** LIVE sweep long wall **128.73–129.69**, P4h 0.508, **ELEVATED**, dist 0.75%, ETA 3.8h, urgency 47.7.
- **Orderflow:** spike-feed LIVE: 16:00/16:15 **CLV −0.85/−0.99 Z_BOT**, 17:15 **CLV −1.00 Z_BOT @130.28**, 17:45 +0.60 pop = sellers grinding toward the wall.
- **Trend (parquet structural):** DOWN (price < EMA20 < EMA50). Sleeve unavailable.
- **Formation:** **short 130.30–130.90** (supply under VWAP 132.53) · SL 131.60 · **TP1 129.20** (wall) · TP2 127.80. Or **buy the wall 128.75–129.70** after sweep, SL 128.10, TP 131.50 (reversal play).

## MSTR — weak tape, no formation
- Spike-feed LIVE: **CLV −1.00 Z_BOT 16:00/16:15**, 17:15 −0.91 Z_BOT, closes 63.0–64.5 grinding down. Sleeve unavailable, no BOS, confluence 502. Signals 12-05: sell +2.91 won (stale). → **monitor only**; no clean entry.

## SPY/QQQ/IWM/SOXL/TQQQ/SMH/XLE/GDX/IBIT/EWY/EWJ + AAPL/MSFT/GOOGL/AMZN/META/AMD/AVGO/TSM/PLTR/COIN/HOOD — 502 (no chart venue from container). Web context: SPX 7,297 (−1.5% Fri), NDX −2.6%, defensive week — structurally risk-off, but **no terminal formation available** for these.

---

# 5 · FOREX

## USDJPY — **highest-edge setup in the entire terminal**: A+ P=0.862, eR=1.586, real footprint confirms
- **Trend:** chart-parquet DOWN (close 158.48 < e20 158.88 < e50 159.16, RSI 29.3). BOS **HTF ✓ ema89 ✓**, htfEma233 162.61, **vwap 162.63 → vwapZ −2.43** (price 2.4σ below VWAP). Live forming **158.049**.
- **Liquidation:** **liqZ 106.49** (short-side), **longLiqZ 125.35** (!!) — the fx_stop_pool estimate shows an extreme long-stop pool being eaten; **liqUsd $594k**. Confluence: short walls **159.05 ($2.2M, 15m+1h)** + **159.98 ($7.1M, 15m+1h+4h)**; 15m hit 82.1% (rev 4.3% = mostly cascade-through, not reversal); 4h max-long 157.26 ($2.8M) below.
- **Orderflow (REAL FOOTPRINT, 180 bars, mt5 ticks):** **cumDelta −14,174** — sustained aggressive selling. Last 8 bars: mostly negative delta (−1,166, −1,729, −493…) with one +1,620 dead-cat; **stacked sell imbalances at 158.46–158.59** (two separate prints) = sellers camping the bounce shelf; POCs walking down 158.84 → 158.43. Recent ladder: POC 160.6 era rows bid 0.08/ask 0.14 (ask-heavy).
- **Signals:** 12-06 buy @159.14 fwd12 +3.99 won (that was the bounce *into* current supply); 12-06 sell @165.50 won; Finished-Auction 12-05 mixed. **BOS is the live event.**
- **BOS:** A+ **sell**, spike 13:15, **entry 159.152** (retest of spike low from below — price already broke it: brk=true, forming 158.049), **inv 163.0 / estSl 165.07**, **TP2R 147.32**, **P=0.862 (highest), eR=1.586 (highest)**, choch **formed**, **rem 31** (window to ~21:00 UTC).
- **Formation:** **sell-limit 159.15** (needs +0.7% bounce — the confluence short wall 159.05 sits right there) · **SL 163.00** (inv) or tight 160.10 (above 15m wall 158.94+buffer — then recompute R) · **TP1 157.26** (4h max-long) · **TP2 154.5** (2R from 163 inv) · runner 147.32 (estTp2r, only if JPY keeps strengthening). Footprint sell-imb shelf 158.46–158.59 = first resistance on any bounce.

## EURUSD — real footprint bearish, sitting on long wall
- **Trend:** parquet DOWN (1.0963 < e20 1.0973 < e50 1.0977, RSI 40.4). No BOS. Signals: **all sells 12-05**, small fwd wins (0.01–0.10%), ema233-aligned mixed.
- **Orderflow (REAL FOOTPRINT, 180 bars):** **cumDelta −4,544** — sellers dominant; POCs walking 1.0969 → 1.0962; earlier bar had **buy imbalance 1.0966–1.0973** (failed bid), now none; last bars delta −42…−86 with one +103.
- **Liquidation (confluence lastPx 1.09631 = parquet):** long wall **1.0956 ($5.5M, 15m+1h+4h) dist −0.07%** = price *on* the wall; short 1.1009 ($4.3M) / 1.1092 above. 15m hit 84.2%, rev 25%; 1h hit 75%, rev 33%. No sweep-radar (not in radar pack).
- **Formation:** **no chase** — price on the wall. ① **buy 1.0954–1.0958** (wall touch) with SL 1.0940, TP 1.0998 → 1.1009; ② **sell retest 1.0998–1.1010** (short wall) SL 1.1035, TP 1.0960. Footprint says trend-continuation short is favored on any bounce (cumDelta −4.5k), so prefer ② if the wall breaks: **break of 1.0954 → sell 1.0950, SL 1.0975, TP 1.0900**.

## GBPUSD / AUDUSD / GBPJPY / EURJPY / USDCAD / NZDUSD / USDCHF / EURGBP — signals 502 (no chart venue); tape n=0; confluence endpoint responds but returns empty walls. **No terminal formation — not covered.** (External context only: GBPUSD 1.2986, risk-off USD strength.)

---

# 6 · COMPLETE RANKED CHECKLIST (every formation, edge-sorted)

| # | Asset | Class | Side | Entry | SL | TP1→TP2 | Edge metrics (terminal) | Live px | Session |
|---|---|---|---|---|---|---|---|---|---|
| 1 | ~~USDJPY~~ **RETRACTED** | FX | — | — | — | — | **Data defect:** BOS formingClose 158.049 / spikeHigh 163.0 vs live MT5 160.29 (1.4% off; 163 never printed). Payload carried `stale:true, ageSec:266`. Entry 159.15 was below market = invalid sell-limit. **Demoted until fresh pull confirms forming within ~0.2% of live quote.** | 160.29 (live) | — |
| 2 | **TSLA** | Equity | SHORT | **365.80** | 369.22 | **354.30 (3.4R)** → 350.70 | **P 0.768 · eR 1.304 · liqZ 50 · wall below = TP · CLV +0.9 Z_TOP into level** | 365.3–366.7 | US ✅ |
| 3 | **CL** | Energy | LONG sweep (alt: short retest) | **81.00–81.50** | 80.40 | 82.90 → 84.28 | A+ BOS P 0.845 eR 1.535 (2R already hit @81.79 — retest-only at 84.28); wall 80.90–81.51 P4h 0.39; 1h walls rev 100% | 81.91 | NYMEX ✅ |
| 4 | **BTC** | Crypto | SHORT | **46,983** limit | 48,077 inv | 46,761 (wall) → 44,858 (run 42,911) | P 0.664 · eR 0.99 · **liqUsd $22.6M** · **$12.8M wall RED_ALERT P4h 0.65** · $546M shorts liq'd then distribution · tape +55% long · VPIN 0.99 | 47,155 | 24/7 ✅ |
| 5 | **HYPE** | Crypto | LONG sweep | **57.79–57.85** | 57.20 | 59.50 → 61.00 | **IMMINENT_SWEEP P4h 0.786 · urgency 100 · ETA 0.69h** · eroded shelf ×2 · Z-BOT/TOP war at edge · rev prior 63.7% | 58.09 | 24/7 ✅ |
| 6 | **ETH** | Crypto | SHORT | **1,460–1,475** | 1,490 | 1,427 ($10.5M wall) → 1,400 | **S26 SIGNAL_ACTIVE 3/3 · S20 armed 4/5 (WR 84)** · vwapZ −3.26 · cvdZ −2.71 · CLV −0.89/−0.80 · tape +46% long (fuel) | 1,451 | 24/7 ✅ |
| 7 | **SOL** | Crypto | SHORT (alt: buy wall after) | **60.30–60.80** (inv 60.41) | 61.10 | 59.23 (wall) → 56.55 | S26 SIGNAL_ACTIVE 3/3 · B-BOS P 0.522 eR 0.566 · tape +75% long · cvdZ −3.52 · wall $5.5M P4h 0.45 | 59.95 | 24/7 ✅ |
| 8 | **XAU** | Metal | LONG range (alt: fade 3,827) | **3,715–3,740** | 3,694 | 3,795 → **3,827 ($83.6M)** → 3,871 | Bullish sleeve stack (px>ema89>ema200, vwapZ +2.49) · cushion DORMANT P4h 0.21 · 1h walls rev 100% | 3,748.6 | Metals ✅ |
| 9 | **XAG** | Metal | LONG sweep | **44.21–44.55** | 43.80 | 46.19 → 46.33 ($38.2M) → 46.71 | S20 armed 4/5 · wall P4h 0.33 ELEVATED · net-short squeeze fuel · smartLs +1.73 | 44.71 | Metals ✅ |
| 10 | **NVDA** | Equity | SHORT (alt: buy wall) | **130.30–130.90** | 131.60 | 129.20 (wall) → 127.80 | BOS expired but wall P4h 0.51 ELEVATED ETA 3.8h · CLV −1.00 Z_BOT grind · below VWAP 132.53 | 130.19 | US ✅ |
| 11 | **EURUSD** | FX | SHORT on bounce (alt: wall touch long) | **1.0998–1.1010** (or 1.0950 on break) | 1.1035 (1.0975) | 1.0960 (1.0900) | fp **cumΔ −4.5k** · POC walk down · price ON $5.5M long wall 1.0956 · 1h hit 75% | ~1.096 | FX ✅ |
| 12 | **XRP** | Crypto | CONDITIONAL LONG | reclaim **0.794** | 0.782 | 0.8076 | tape **+72%**, $194.6k single bid · CVD shorts exhausted · vs sleeve BASKET_SHORT = conflict until 0.794 breaks | ~0.785 | 24/7 ✅ |
| 13 | **DOGE** | Crypto | SHORT | **0.0480–0.0485** | 0.0492 | 0.0451 → 0.0440 | S26 SIGNAL_ACTIVE 3/3 · cvdZ −4.23 (worst) · 1h walls rev 81.8% | ~0.047 | 24/7 ✅ |
| 14 | **MSTR** | Equity | monitor | — | — | — | CLV −1.00 Z_BOT grind, no BOS/sleeve/confluence | 63.9 | US ✅ |
| — | BNB,SUI,ZEC,TAO,AVAX,PEPE,XPT,XPD,BZ,NG,CU,PAXG,SPY,QQQ,IWM,+12 ETFs,+14 mega-caps,7 FX | — | **no data (502)** | — | — | — | no live chart venue from container | — | — |

## Cross-asset orderflow summary (LIVE pulls only)
- **Aggressive sellers (footprint/CLV):** USDJPY cumΔ −14.2k · EURUSD cumΔ −4.5k · BTC CLV −0.96/−0.94 after $546M short-liq · SOL CLV −0.7…−0.84 grind · NVDA Z_BOT −1.00 · MSTR Z_BOT −1.00 · ETH −0.89/−0.80.
- **Aggressive buyers (tape):** XRP +72% ($194.6k bid) · SOL +75% · BTC +55% · ETH +46% — all *against* active sell signals = fuel for the shorts, except XRP where the bid may win.
- **Liquidation state:** every radar hottest-zone is a **long wall below price** except (stale-priced) CL/SOL short-wall entries → default playbook: *short the approach, buy the sweep* (rev prior 63.7%). Two RED_ALERT/IMMINENT events live: **HYPE (ETA 41 min)** and **BTC wall (P4h 0.65)**.

## Execution gates (desk spec, all entries)
`comment=cg_terminal` · `magic=42001` · PIT-09 auto-BE +1R · PIT-06 cancel >1.5% away >8 bars · PIT-16/21 SL in cold zone (verify on terminal liq panels) · PIT-18 spread/stop ≤0.20 · ±2min red-news freeze (**FOMC Wed**) · ALPHA tickets hands-off · DRY RUN on.

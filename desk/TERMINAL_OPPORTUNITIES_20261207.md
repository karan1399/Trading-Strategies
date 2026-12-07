# Liquidation Terminal — Full Opportunity Book
**Generated 2026-12-07 ~17:55 UTC · sources: `/api/liq/*` live endpoints (sweep-radar, sweep-timing, bos-radar, signals, tape, spike-feed, confluence, strategy-sleeves, universe). Funded-account constraints removed per request — entries only, sizing is yours.**

## Endpoint health (what this book is built on)

| Endpoint | Status | Used for |
|---|---|---|
| sweep-radar / sweep-timing | ✅ live klines (9/10 syms; MSTR missing) | liquidity walls, sweep probabilities, hazard regimes |
| bos-radar / signals.activeBosWatches | ✅ live (10 syms scanned) | A+ structure watches: entry/invalidation/TP/probability |
| tape | ✅ OKX via browser bridge (BTC/ETH/SOL/XRP) | aggressive flow skew |
| spike-feed | ✅ synth orderflow 15m (8 syms) | liquidation prints, CLV, zero-limit bars |
| strategy-sleeves | ✅ 12-sleeve 4h ensemble (27-sym universe) | institutional strategy gates: ARMED / SIGNAL_ACTIVE |
| confluence | ⚠️ partial (walls work; BTC/ETH lastPx = last 4h close, not live) | overhead/underneath wall levels |
| gex / icebergs / dom / deep-trades | ❌ outbound exchange unreachable from container | — (not used) |
| /api/liq/live | ⚠️ 502 for most syms (bridge not pushing) | prices taken from sweep-timing `spot_price` instead |
| /api/liq/quant | 🚫 stale container archive — **never cited** | — |

**Sessions now:** US equities/cryptos/commodities OPEN · crypto 24/7 · Europe closed (16:30) · Asia closed.

---

# TIER 1 — A+ BOS Watches (terminal's highest-grade live setups)

Three active `LQR_RECLAIM_15M` watches, all grade **A+**, all **side=sell**, all HTF-aligned.

## 1. BTC — LQR reclaim SHORT · prob 0.672 · eR 1.02
- **Context:** 15:00/15:30 UTC printed **$295.5M + $250.7M short-liquidations** (spike to 48,064), then distribution (16:15 CLV −0.96, 17:15 CLV −0.94). CHoCH formed. Tape +55% long = retail buying the bounce into smart-money supply.
- **Entry (limit):** **46,991** (retest of spike low; live 47,155 — needs a −0.35% dip)
- **SL:** **48,064** (spike-high invalidation; terminal estSl 48,971 = wider option)
- **TP1:** **46,761** = long-wall zone low (magnet below, P(sweep 4h)=0.65) — take partial into the wall
- **TP2:** **44,858** (2R from invalidation SL) · runner **43,032** = terminal estTp2r (only on 36% cascade path)
- **Confluence:** hottest long-wall **46,761–46,996, $12.8M, RED_ALERT_IGNITED** (P4h 0.65 / P24h 0.84) sits exactly at/below entry → the short IS the ride into that wall. VWAP 47,357 already lost (vwapZ −0.33).
- **Bars remaining:** 41 of 48 (15m window).

## 2. TSLA — LQR reclaim SHORT · prob 0.772 (highest) · eR 1.32
- **Context:** liqZ **50.02** (extreme short-liquidation concentration), HTF + EMA89 aligned, **formingBreaksWatch=true** — forming bar 365.29 already through watch 365.8 → trigger is live/armed now.
- **Entry:** **365.80** retest (or current 365.3 if you take the break directly)
- **SL:** **369.22** (invalidation; terminal estSl 373.35 = wider)
- **TP1:** **354.30–354.80** = sweep-radar long wall below (P4h 0.26, NEUTRAL) — wall ≈ 2.9R from invalidation SL
- **TP2:** **350.70** = terminal estTp2r
- **Confluence:** long wall 353.9–354.8 is the liquidity pool the move targets; CHoCH pending → confirmation strengthens on 15m close < 365.8.

## 3. NVDA — LQR reclaim SHORT · prob 0.713 · eR 1.14
- **Context:** spike 16:30, EMA89 + HTF aligned, CHoCH pending, forming 130.19 ≈ watch level (ready).
- **Entry:** **130.11**
- **SL:** **130.99** (tight invalidation, risk 0.88) — or estSl **132.67** for 2R math
- **TP1:** **129.11–129.70** = sweep-radar long wall $0.4M, P4h 0.51 ELEVATED (magnet below)
- **TP2:** **124.99** = terminal estTp2r
- **Confluence:** sweep-radar + BOS both point down at the same 129 wall; US session open.

---

# TIER 2 — Sweep-Radar Liquidity Magnets (live hazard regimes)

All hottest zones are **long walls BELOW price** → default play: *short the approach, buy the sweep* (terminal's base rate: post-sweep **reversal 63.7% / cascade 36.3%** — resolve via 1m footprint absorption at wick contact).

| Sym | Live px | Wall (long, below) | Zone $ | dist | P(sweep 4h/24h) | Regime | Formation |
|---|---|---|---|---|---|---|---|
| **HYPE** | 58.09 | **57.54–57.75** (timing: 57.82) | $3.0M | 0.47–0.95% | **0.79 / 0.90** | **IMMINENT_SWEEP** (urgency 61.6, ETA ~2.6h median) | **Buy 57.60–57.85 limit, SL 56.90** (below zone edge), TP1 59.50, TP2 61.00. Highest sweep probability in universe. Spike-feed: ZERO_BOT/TOP alternating (clv ±0.9) = two-way fight at the edge — enter only at the wall, not market. |
| **BTC** | 47,155 | 46,761–46,996 ($12.8M) | $12.8M | 0.45% | 0.65 / 0.84 | **RED_ALERT_IGNITED** | See Tier 1 card (BOS short into this wall). |
| **NVDA** | 130.27 | 128.7–129.7 | $0.4M | 0.75% | 0.51 / 0.78 | ELEVATED | See Tier 1 card (BOS short, TP into wall). |
| **SOL** | 59.95 | 59.07–59.36 ($5.5M) | $5.5M | 1.10–1.19% | 0.45 / 0.76 | ELEVATED (ETA ~2.6h median) | **Two-step:** ① short bounce 60.80–61.20 → TP 59.40 (wall top); ② **buy 59.07–59.36 after sweep**, SL 58.40, TP 61.30 (prior base). Spike-feed CLV negative all afternoon (0.67→−0.70) = sellers in control on the way down; tape +75% long = the crowd longs into it — wall sweep likely. |
| **XAG** | 44.71 | 44.21–44.55 | $0.2M | 0.72% | 0.37 / 0.70 | ELEVATED | **Buy 44.21–44.55, SL 43.80, TP1 46.29** (1h max-short wall), **TP2 47.31** (15m max-short). Web: silver net-short squeeze fuel. |
| **CL** | 81.93 | 80.90–81.51 | $0.1M | 0.76–0.88% | 0.39 / 0.68 | ELEVATED (NY window 1.46× clock) | **Buy 80.90–81.51 after sweep, SL 80.30, TP 82.90** (sleeve close/VWAP). Alternative: short 82.20–82.50 bounce → TP wall (spike-feed 17:15 CLV −0.86, ZERO_BOT = sellers pressing). first_sweep_win prob historically 0.76 on this wall class. |
| **ETH** | 1450 | 1422–1432 ($10.5M) | $10.5M | 1.59–1.64% | 0.27–0.34 / 0.63–0.68 | NEUTRAL_DIFFUSIVE | See Tier 3 (short bias active) — wall below = TP1 magnet for the sleeve short. |
| **XAU** | 3749 | 3709–3737 ($0.4M) | cushion | 0.69% | 0.21–0.23 / 0.62–0.64 | **DORMANT_CUSHIONED** (lowest urgency) | See Tier 4 range card. |
| **TSLA** | 365.6 | 353.9–354.8 | $0.3M | 3.01% | 0.26 / 0.66 | NEUTRAL | See Tier 1 card (BOS short, TP into wall). |

**Dual-race walls (from sweep-radar detail):**
- **ETH:** short wall **1,727.5–1,740.5 ($44M)** above vs long wall 1,664–1,672 below → forensic favors **SHORT wall hit first (0.548)** → rallies into 1,730s are supply, not breakout.
- **CL:** short wall **85.26–85.69 ($13.2M)** above vs long 82.95–83.16 → **short wall first 0.76** → bounce into 85.3+ is the better short (if reached).
- **SOL:** short wall **70.88–71.23 ($3.5M)** above + **71.41–71.77 ($7.9M)** — far overhead; nothing until 70+.

---

# TIER 3 — Strategy-Sleeve Signals (12-sleeve institutional ensemble, 4h)

Portfolio meta: OOS PF 1.386 · CAGR 77% · maxDD 24.7% · MC prob loss 0%.

## ETH — **S26 SIGNAL_ACTIVE sell** + S20 ARMED 4/5 (+ S28 basket-short)
- **S26 Dual-Thrust sell, 3/3 gates:** ① Dual-Thrust k=0.55 break (px 1414 vs threshold 1511) ② 1D EMA20/100 stack aligned ③ daily orderflow **d% −4.4% · CLV −0.40**. Historical: **WR 63.4 · PF 1.488**. Exit: 68% @ +0.85R + BE, 32% trail 3.6×ATR.
- **S20 Crowded Funding Bear-Rally Fade ARMED 4/5** (needs 1 more gate): **WR 84.3 · PF 3.06** — if 5th gate trips, it reinforces the same short.
- **Telemetry:** vwap48Z **−3.26** · cvdZ −2.71 · CCI −179 · ADX 26.7 · smart-money L/S +1.78.
- **Formation:** sell rallies to **1,460–1,475** (H1 VWAP/EMA20 rebuild zone), **SL 1,490** (above 1,472.84 bounce high), **TP1 1,427** (long-wall magnet), **TP2 1,400**. Spike-feed: 16:15/17:15 CLV −0.89/−0.80 = sellers pressing.

## BTC — S26 + S21 both **ARMED 3/3** (direction-neutral triggers pending)
- S26 Dual-Thrust WR 63.4/PF 1.49 · S21 Smart-Money Breakout WR 51.8/PF 1.33.
- Telemetry: **VPIN rank 0.99** (extreme toxicity), vwap48Z −2.38, CCI −130.7, ADX 43.7 (strong trend).
- S20 Crowded Funding Fade GATED 2/5 (WR 84.3 waiting).
- → No sleeve fire yet; **BOS A+ sell (Tier 1) is the actionable expression**. VPIN 0.99 warns: expect violent two-way wicks — respect the 48,064 invalidation.

## XAU — all sleeves GATED (0–2/3) — but telemetry is **bullish**
- price 3,789 > ema89 3,685 > ema200 3,779 (stack supporting), **vwap48Z +2.49**, CCI +102.
- → Gold is the one asset where the ensemble says *no short* — see range card below.

## SOL / CL — all sleeves GATED (0–2/3). No sleeve confirmation → trade only the wall formations from Tier 2.

---

# TIER 4 — Confluence Walls + Spike-Feed Orderflow (targets & ranges)

## XAU range card (walls + cushion + bullish telemetry)
- **Buy zone:** **3,709–3,737** (long-wall cushion, DORMANT — place limits, don't chase). **SL 3,694** (below web support shelf).
- **TP1 3,795** (session pivot) · **TP2 3,827.82** = confluence short wall **$40.8M** (15m+1h combined) · **TP3 3,872.10** = second wall **$35.8M**.
- **Invalidate the long:** 15m CLV prints < −0.9 *with* price losing 3,709 (cascade path 36%) → stand aside, next shelf 3,602 (4h max-long).
- Spike-feed: repeated **ZERO_BOT + CLV −0.8…−1.0** (15:45–17:15) = sellers pressing into the cushion — that's *why* the buy zone is a limit zone, not a market buy.

## Tape orderflow (live OKX bridge)
| Sym | Long | Short | Skew | Read |
|---|---|---|---|---|
| **XRP** | **$451.0k** | $72.5k | **+72%** | biggest single print: **long $194.6k @ 0.7783** — one actor loading. CVD-div sells on 12-06 all lost (fwd +1.8%). **Watch: reclaim 0.794 → momentum long**, SL 0.782, TP 0.8076 (GEX flip from prior review). No active BOS/sleeve — monitor only. |
| **SOL** | $70.5k | $10.2k | **+75%** | crowd long into falling CLV — feeds the wall-sweep scenario (Tier 2). |
| **BTC** | $59.1k | $17.1k | **+55%** | biggest: long $29.5k @ 47,254 — retail longs under the BOS supply zone (46,991 entry sits below them). |
| **ETH** | $94.8k | $35.1k | **+46%** | longs buying into active S26 sell — fuel for the drop to 1,427 wall. |
| XAU/XAG/CL/NVDA/TSLA/HYPE | — | — | 0 | tape venue = OKX only; no tape coverage. |

## Spike-feed orderflow notes (last hours)
- **BTC:** $546M shorts liquidated 15:00–15:30 (squeeze done), then persistent negative CLV = distribution. BOS forms *after* the squeeze — textbook.
- **SOL:** CLV negative every bar 15:15→17:30 (−0.67…−0.90) with one +0.90 pop at 17:00 (failed reclaim) — downtrend intact into wall.
- **HYPE:** ZERO_BOT/TOP alternation at 57.9–58.8 = battle at the wall edge; sweep-timing says IMMINENT (P4h 0.79).
- **CL/XAU:** ZERO_BOT clusters = resting sellers at lows (their absorption = your wall-fill confirmation).

---

# TIER 5 — Signal-Engine Watchlist (closed signals with fwd stats; no active watch)

Recent closed signals worth tracking (fwd4/12 = % after signal):

| Sym | Signal | When | Result | Status |
|---|---|---|---|---|
| BTC | Swing CVD Div **sell** @48,750 | 12-07 09:15 | fwd12 **+2.99% won** | done; next = BOS retest |
| ETH | Swing CVD Div sell ×2 | 12-05 | fwd12 +4.81% / +0.56% won | bias confirmed short |
| XRP | Swing CVD Div sell ×2 | 12-06 | fwd12 **−3.17% / −0.61% lost** | shorts exhausted → tape flipped long |
| DOGE | Swing CVD Div sell | 12-06 | lost (−2.18%) | skip |
| ADA | Dual-TF Liq BOS sell | 12-05 | lost (−1.24%) | skip |
| APT | Swing CVD Div sell | 12-04 | won (+1.65%) | stale (3d) |
| AAVE | Dual-TF Liq BOS sell | 12-05 | won (+0.35%) | stale |
| LINK | Swing CVD Div sell | 12-06 | mixed | skip |
| ENA | Swing CVD Div buy | 12-06 | won (+1.66%) | stale |
| XAU | buy divs ×3 | 12-05 | small wins / flat | supports range-long card |
| CL | mixed divs | 12-05/06 | flat | no edge |
| NVDA | buy div 12-06 | won tiny; CVD sells mixed | → use A+ BOS instead |
| TSLA | mixed | 12-05 | flat | → use A+ BOS instead |
| MSTR | OF Breakout sell | 12-04 | won (+3.62%) | stale, no live kline venue |

BOS radar scanned 10 crypto (BTC ETH SOL DOGE XRP ADA APT AAVE LINK ENA) — **only BTC has an active crypto watch**; the other two active watches are equities (NVDA, TSLA).

---

# Complete Opportunity Checklist (every actionable item, ranked)

| # | Sym | Side | Trigger / Entry | SL | TP1 → TP2 | Terminal edge metric | Session |
|---|---|---|---|---|---|---|---|
| 1 | **TSLA** | SHORT | 365.80 retest (armed now, break forming) | 369.22 | **354.30** → 350.70 | **prob 0.772 · eR 1.32 · liqZ 50** | US ✅ |
| 2 | **NVDA** | SHORT | 130.11 | 130.99 (or 132.67) | **129.20** → 124.99 | prob 0.713 · eR 1.14 · wall P4h 0.51 | US ✅ |
| 3 | **BTC** | SHORT | 46,991 limit | 48,064 | **46,761** → 44,858 (run 43,032) | prob 0.672 · $12.8M wall P4h 0.65 RED_ALERT | 24/7 ✅ |
| 4 | **ETH** | SHORT | 1,460–1,475 rally | 1,490 | **1,427** → 1,400 | **S26 SIGNAL_ACTIVE 3/3** · S20 armed 4/5 (WR 84) | 24/7 ✅ |
| 5 | **HYPE** | LONG (sweep) | 57.60–57.85 limit | 56.90 | 59.50 → 61.00 | **IMMINENT_SWEEP P4h 0.79 / P24h 0.90** | 24/7 ✅ |
| 6 | **SOL** | SHORT→LONG | ① short 60.80–61.20 → TP 59.40 ② buy 59.07–59.36 | ① 61.80 ② 58.40 | ② 61.30 | wall $5.5M P4h 0.45 ELEVATED | 24/7 ✅ |
| 7 | **XAU** | LONG (limit range) | 3,709–3,737 buy zone | 3,694 | 3,795 → **3,828** ($40.8M wall) → 3,872 | sleeve telemetry bullish (above ema89/200) | metals ✅ |
| 8 | **XAG** | LONG (sweep) | 44.21–44.55 | 43.80 | 46.29 → 47.31 | wall P4h 0.37 ELEVATED · net-short squeeze | metals ✅ |
| 9 | **CL** | LONG (sweep) / SHORT (bounce) | buy 80.90–81.51 · or short 82.20–82.50 | 80.30 · 83.30 | 82.90 · → wall | P4h 0.39 · dual-race short-wall-first 0.76 above | NYMEX ✅ |
| 10 | **XRP** | monitor → LONG | reclaim **0.794** | 0.782 | 0.8076 (GEX flip) | tape **+72%**, $194.6k single bid, CVD shorts exhausted | 24/7 ✅ |

**Monitor-only (no formation yet):** BTC sleeve S26/S21 ARMED (await fire) · BTC VPIN 0.99 toxicity warning · ETH dual-race short-wall 1,734 ($44M) as rally supply · SOL overhead walls 70.96/71.50 · DOGE/ADA/APT/AAVE/LINK/ENA stale signals · XAU FOMC-Wednesday event risk (±2 min freeze) · GEX/iceberg/DOM unavailable this pull (outbound blocked — re-check when container egress restores).

**Standing gates (desk spec, still apply to every formation above):** `comment=cg_terminal` · `magic=42001` · PIT-09 auto-BE at +1R · PIT-06 cancel unfilled orders >1.5% away for >8 bars · PIT-16/21 SL beyond cold zone (verify against terminal liquidation panels) · PIT-18 spread/stop ≤0.20 at dispatch · ±2 min red-news freeze · never touch `ALPHA*` tickets · DRY RUN remains on.

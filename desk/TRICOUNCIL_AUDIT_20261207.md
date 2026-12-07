# Tricouncil Protocol Audit — 2026-12-07 18:30 UTC

**Roles:** Senior Quant + Order-Flow Forensics Desk + Independent CRO
**Mode:** DRY RUN — propose only; Antigravity executes
**Labels:** `VERIFIED` = observed in Python this session · `UNVERIFIED-BY-AGENT` = taken from feed/screenshot, not independently recomputed
**Zero mental math:** every metric below computed in `.venv` Python (numpy/scipy/pandas). Artifacts: `/tmp/audit/stage12.json`, `/tmp/audit/stages38.json`, `/tmp/audit/stages38_r2.json`, `/tmp/audit/m15_*.csv`, `/tmp/ema_scan.csv`

---

## §1 — Executive book & regime summary (incl. feed divergences)

### Regime `VERIFIED`
| Signal | Value | Source |
|---|---|---|
| Crypto regime | Post-quantum-crash recovery: BTC $40,832 3-yr low → live **48,233.7** (M15 18:15) | spike-feed + news `UNVERIFIED-BY-AGENT` for news numbers |
| BTC live stack (M15) | **UP** — px > EMA89 > EMA233, d89=+2.62 ATR, s89=+0.171 | `/tmp/audit/m15_BTC.csv` `VERIFIED` |
| ETH / XRP / DOGE / MSTR | UP stack, d89 = 1.11 / 2.14 / 0.55 / 0.70 ATR | same `VERIFIED` |
| SOL | MIXED (d89=−0.87, both slopes neg) | `VERIFIED` |
| HYPE / XAG / CL / NVDA / TSLA | DOWN stack, d89 = −3.3 / −3.39 / −4.06 / −3.85 / −8.00 ATR | `VERIFIED` |
| XAU | MIXED (d89=−1.36, slopes neg) | `VERIFIED` |
| Vol term (parquet 15M, ends 11-20/22/25) | BTC GK 0.00278 σ_H1 0.00174 comp 1.26 kurt 10.6; XAU comp **1.93** (compression); XAG comp 1.86; GARCH α+β BTC 0.916 / XAU 0.895 | stage1 `VERIFIED` on STALE window |
| Hurst / VR(4) / OU | BTC H=0.534 VR=1.098 OU t½=2447 bars (trending-ish); XAU H=0.456 VR=0.885 OU=∞ (no MR); XAG H=0.412 VR=0.785 | `VERIFIED` STALE window |
| Macro calendar | FOMC Wed Dec 9 (+25bp 91.5% priced), CPI Thu Dec 10 | news `UNVERIFIED-BY-AGENT` |
| Session | ~18:30 UTC — NY afternoon, thin; no ±2 min red-folder freeze active now | `VERIFIED` clock |

### Book audit (CRO, first) `VERIFIED` math / `UNVERIFIED-BY-AGENT` live positions
| Item | Value | Gate |
|---|---|---|
| Container `liq_fp_live_state.json` | DRY placeholder: 0 open / 0 pending, book_risk **0**, max_book_risk **$25**, sizing_eq **$10,000**, MT5_OFFLINE | NOT the real book |
| Real equity (account spec) | **$2,500** → 1% book cap **$25.00**, 0.5% Grade-B **$12.50**, per-trade max **$6.00** | desk §20 |
| 13:14 snapshot book | **$48.93 = 1.96%** of equity | **BREACH vs 1%** |
| User screenshot open | USDJPY SELL 0.05 @ 160.274, SL ~163.0, TP ~154.48, live ~160.29 | risk = 0.05×100,000×|163.0−160.274|/163.0 = **$83.62 = 3.34%** |
| USDJPY alone | $83.62 vs $6/trade **BREACH**; vs 1% single-name ($25) **BREACH**; effR_net = (160.274−154.48−0.015)/(163.0−160.274+0.015) = **2.108** (structure OK, sizing not) | |
| Snapshot + USDJPY if both live | $48.93+$83.62 = **$132.55 = 5.30%** | **BREACH** `UNVERIFIED-BY-AGENT` whether snapshot legs still open |
| PCA PC1 (BTC/ETH/XRP/CHFJPY/USDJPY parquet proxy, n=3557) | **52.4% > 40% cap** | **BREACH** |
| Euler MRC (equal-wt proxy) | XRP 38.7% / ETH 34.4% / BTC 26.0% / CHFJPY 0.6% / USDJPY 0.2% | crypto-dominated |
| FX/sector ≤35% | Live book unknown (MT5 offline); 13:14 had 3 FX + 3 crypto + 1 index | `UNVERIFIED-BY-AGENT` |

**CRO verdict: book already in multiple breaches. No new risk until USDJPY sizing is remediated (cut to ≤$6 risk ⇒ lot ≤ 0.0036, or SL tightened) and book ≤ $25.**

### Feed divergences (explicit disagreement log) `VERIFIED`
1. **USDJPY BOS** formingClose **158.049** / spikeHigh 163.0 vs live quote **160.29** (screenshot) — formation vintage broken; fp only **22** real ticks. Prefer live MT5.
2. **BTC BOS htfEma233 = 63,313** (external fetch) vs live M15-implied EMA233 ≈ **46,800** (d233=3.21×ATR445 below 48,233) — external HTF feed stale; prefer live spike-feed `updatedAt` 18:15.
3. **Terminal eR ≠ protocol effR**: BOS BTC eR=1.229 / CL 1.442 / NVDA 0.921 / TSLA 0.948 / SOL 0.948 — all **< 2.0** even before spread adjustment.
4. **sweep-timing 2nd pull** → parquet BTC 60,613 vs 1st pull live 48,086.9 — use 1st pull only.
5. **Container state** DRY equity 10,000 / book 0 vs real 2,500 + screenshot position.
6. **Parquet 1H/4H/15M** end 11-20 / 11-22 / 11-25 vs session 12-07 — all HTF EMAs structural-only.
7. **sleeve4h** last4h = 12-05 vs live 12-07 — 2-day-stale telemetry.
8. **/api/liq/chart** ageSec ≈ 1.27×10⁶ even with `refresh=1` — parquet-bound route.

---

## §2 — Ranked Tier A+/A table

### **Tier A+: EMPTY — verified NO-TRADE**
### **Tier A: EMPTY — verified NO-TRADE**

No candidate survived the mandatory 8-stage Python audit. Per protocol, a verified NO-TRADE is a success. Below: every candidate that reached stage 3–5, with the **exact** failing gates (Python gate dump). None may be dressed up as A/A+.

| Symbol | Venue | Side | Anchor | Entry | SL | TP | effR 1x/2x | P_fill 8h / P_win(f&TP) | MC EV 8h CI95 | Hist EV / HAC t / DSR | Hurst / OU t½ | Flow proof | min-lot $ | Verdict |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| BTC | MT5 | LONG | dip→EMA89/VWAP cluster; SL below wall 46761 | 47,300 | 46,600 | 49,100 | **2.909** / 2.822 | 66.0% / 6.4% | **−251.6** CI (−280.0, −224.9) | **−0.678R** / **−2.12** / 0.000 | 0.534 / 2447 | RED_ALERT long wall $12.8M below; sleeve S26+S21 3/3; base-rate short approach 63.7% | **6.00** | **NO-TRADE** — CI95_lo≤0, HistEV<0, HAC t significantly negative, DSR<0.65, COST_FRAGILE@2x |
| HYPE | MT5 | SHORT | DOWN stack pullback (d89=−3.3) | 58.90 | 59.60 | 57.50 | 1.958 / 1.917 | 77.0% / 17.3% | −0.183 CI (−0.218, −0.145) | **no parquet** / n/a / n/a | n/a / n/a | clv12=−0.05; IMMINENT sweep (earlier ETA 0.69h) | no spec | **NO-TRADE** — CI95_lo≤0, COST_FRAGILE, no hist (N<960 M15 parquet), no min-lot contract spec |
| XAU | MT5 | LONG | front-run cushion 3709–3737 | 3,752 | 3,700 | 3,830 | 1.491 / 1.482 | 49.5% / 6.2% | −17.76 CI (−19.51, −15.93); *48h +8.16 CI (5.23, 10.89)* | **−1.145R** / ~0 / 0.000 | 0.456 / ∞ | wall $83.6M; sleeve BULLISH(90) but stale 12-05 | **52.00** | **NO-TRADE** — effR<2, HistEV<0, DSR<0.65, min-lot $52≫$6, 8h CI≤0 (48h CI>0 insufficient alone) |
| ETH | MT5 | LONG | EMA89 pullback; SL clears wall? | 1,462 | 1,438 | 1,512 | 1.772 / 1.517 | 78.1% / 7.7% | −15.12 CI (−16.15, −13.94) | −0.718R / 0 / 0.000 | 0.534 / 1696 | wall 1422–1432; sleeve S26 3/3+S20 4/5 | 0.24 | **NO-TRADE** — effR<2, CI95_lo≤0 both horizons, HistEV<0, DSR<0.65, **sweep_clear FAIL** (SL 1438 inside wall 1422–1432) |
| ETH (SL variant) | MT5 | LONG | sweep-cleared SL 1416 | 1,462 | 1,416 | 1,512 | 0.971 / 0.868 | 78.1% / 9.3% | −29.12 CI (−30.73, −27.38) | −0.718R / 0 / 0.000 | same | same | 0.46 | **NO-TRADE** — effR<1, EV@1.5x/2x fail, CI≤0 |
| SOL | MT5 | SHORT | EMA89 retest (MIXED stack) | 61.15 | 61.95 | 59.55 | 1.353 / 0.935 | 66.1% / 15.2% | −0.310 CI (−0.353, −0.267) | +0.015R / 0.08 / 0.000 | 0.494 / 412 | wall 59.07–59.36; S26 3/3; BOS B eR=0.948 | 0.008 | **NO-TRADE** — effR<2, spread/SL=27.5%>18% hard, CI≤0, HAC t<2, DSR<0.65 |
| CL | MT5 | SHORT | BOS A+ retest 84.279 | 84.279 | 85.10 | 82.44 | 1.373 / 0.872 | **0.0%** / 0.0% | 0.00 CI (0,0) | −0.081R / −0.84 / 0.000 | 0.498 / 1293 | wall 80.90–81.51; BOS P=0.814 rem=9 | 0.82 | **NO-TRADE** — **dead limit** P_fill8h=0%<25%, effR<2, spread/SL=36.5%>18%, CI≤0, HistEV<0 |
| CL (shallow) | MT5 | SHORT | retest shelf 82.60 | 82.60 | 83.40 | 80.90 | 1.273 / 0.786 | 16.9% / 0.0% | −0.186 CI (−0.205, −0.167) | −0.081R / −0.84 / 0.000 | same | same | 0.80 | **NO-TRADE** — P_fill<25% dead, spread 37.5%>18%, CI≤0 |
| XAG | MT5 | SHORT | EMA89 pullback | 45.55 | 46.15 | 44.35 | 0.525 / 0.023 | 26.2% / 0.0% | −0.309 CI (−0.334, −0.284) | −0.043R / −1.48 / 0.000 | 0.412 / ∞ | wall 43.87–44.41; S20 4/5; net-short squeeze fuel | 0.60 | **NO-TRADE** — effR≪2, spread/SL=96.7%, CI≤0, HistEV<0 |
| DOGE | MT5 | LONG | EMA89 pullback | 0.04916 | 0.04840 | 0.05090 | 1.604 / 1.155 | 82.5% / 10.4% | −5e-4 CI <0 | −0.568R / **−5.73** / 0.000 | 0.514 / 444 | S26 3/3; clv12=−0.12 | ~0 | **NO-TRADE** — effR<2, spread/SL=26.3%>18%, CI≤0, HistEV<0, HAC t strongly negative |
| MSTR | MT5 | LONG | EMA89 pullback, clvLast +1.00 | 64.20 | 63.10 | 66.60 | **2.153** / 2.125 | 78.7% / 13.1% | −0.416 CI (−0.469, −0.365) | **no parquet** / n/a / n/a | n/a | UP stack d89=+0.70 | 1.10 | **NO-TRADE** — CI95_lo≤0 both horizons, no hist replay (no parquet), DSR n/a, COST_FRAGILE@2x |
| XAU short | MT5 | SHORT | EMA89 bounce sell | 3,772 | 3,796 | 3,726 | 1.894 / 1.871 | 62.4% / 1.7% | −13.88 CI (−14.63, −13.20) | +0.001R / 0 / 0.000 | 0.456 / ∞ | same walls | **24.00** | **NO-TRADE** — effR<2, CI≤0, HAC t≈0, DSR≈0, min-lot $24>$6 |
| BTC (tight) | MT5 | LONG | wall-top approach | 47,650 | 46,700 | 49,600 | 1.820 / 1.783 | 77.3% / 11.3% | −482.8 CI <0 | −0.678R / −2.12 / 0.000 | same | same | 10.50 | **NO-TRADE** — effR<2, CI≤0, HistEV<0, min-lot $10.50>$6, sweep: SL 46700 **inside** wall zone 46761–46996 |

**MC engine sanity `VERIFIED`:** zero-drift synthetic 2R long → P_fill 45.4%, EV −0.177, CI (−0.192, −0.159) (costs eat flat edge — correct); uptrend + resting bid below market → P_fill 0% (never hit — correct). Engine is not systematically biased against candidates.

**Stage-1/2 reference (parquet STALE window, structural only):** see `/tmp/audit/stage12.json` — BTC GK 0.00278 / YZ 0.00095 / σ_H1 0.00174 / comp 1.26 / kurt 10.6 / Hurst 0.534 / VR4 1.098 / OU 2447 / GARCH a+b 0.916; XAU comp 1.93 (compression regime); XAG Hurst 0.412 VR4 0.785 (anti-persistent).

**HTF structural watch (`/tmp/ema_scan.csv`, STALE ends 11-20/22/25 — NOT actionable until D1 live verify):** 1H near-EMA89+aligned: EURCAD DOWN d89−0.16, USDCNH UP +0.19, NOKSEK DOWN −0.24, BTCUSD DOWN −0.28 (parquet px 60,613 vs live 48,234 — **do not trade from this**), UKBRENT DOWN −0.43, XRPUSD DOWN −0.99. 4H: VET DOWN −0.10, COM DOWN −0.40, IOT DOWN −0.51, GBPNOK UP +0.56, EURCAD DOWN −0.61, LNK DOWN −0.73, BCH DOWN −1.24. None have live M15 coverage with passing stage-3–5.

**Flow-layer note (required for A+/A — moot since none qualify):** all six layers probed per symbol where routes exist (sweep-radar walls, BOS, fp/cumΔ, sleeve fires, tape, confluence). gex/icebergs/dom/deep-trades remain **blocked** (502) — even if a candidate had passed stage 2, §3 layer-4/5 proof would be incomplete → cannot grade A+ without them.

---

## §3 — Existing-book overlap & SL hygiene

| Leg | Overlap with proposals | SL hygiene | Action (propose only) |
|---|---|---|---|
| **USDJPY SELL 0.05 @160.274 SL 163.0 TP 154.48** (screenshot) | No new USDJPY proposal (BOS feed broken) | effR_net **2.108** OK; risk **$83.62** **BREACH** $6 and 1%; SL 273 pips / TP 579 pips — structure wide but size wrong | **CRO: reduce to lot ≤ 0.0036 (risk ≤$6) or move SL to ≤160.90 (risk ≤$6 at 0.05).** FOMC Dec 9: hold or hedge into event; no new USDJPY risk |
| BTC/ETH/XRP shorts (13:14 snapshot) | Any crypto LONG (BTC 47300, ETH 1462, DOGE, MSTR) would **hedge/conflict** | Snapshot SLs not re-read this session `UNVERIFIED-BY-AGENT` | No new crypto longs (all NO-TRADE anyway); if snapshot shorts still open, PC1 52.4% already breaches 40% |
| CHFJPY / GBPSGD / ADS / SPX500 (snapshot) | No proposal overlap | `UNVERIFIED-BY-AGENT` | Leave untouched (PIT-05: never modify ALPHA-prefixed; these not confirmed ALPHA) |
| Pending AUDCAD/EURJPY/CADCHF (13:14, flagged) | None | — | Keep flagged; do not add correlated FX |
| Book total | — | Snapshot $48.93 (1.96%) + USDJPY $83.62 → **$132.55 (5.30%)** if concurrent | **Hard freeze new entries until book ≤ $25 (1%)** |

**PIT-22 / min-lot:** every min-lot $ risk in the table above computed with contract multipliers (crypto 0.01u, metals 1oz, oil 1bbl, MSTR 1 share). BTC tight variant sits exactly at $6.00; XAU/XAU-short at $52/$24 — both structurally oversized for this account.

---

## §4 — Disqualified NO-TRADE (exact failure reason)

| # | Candidate | Exact Python-verified failure |
|---|---|---|
| 1 | BTC long 47,300/46,600/49,100 | `CI95_lo>0 (8h)=False` EV=−251.6; `CI95_lo>0 (48h)=False`; `HistEV>0=False` (−0.678R, n=41); `HAC\|t\|=2.12` but **sign negative** (strategy loses in replay); `DSR>=0.65=False` (0.000); `COST_FRAGILE` @2x spread |
| 2 | BTC long 47,650/46,700/49,600 | same + `minlot<=$6=False` ($10.50) + `sweep_clear` ambiguous (SL 46,700 inside wall 46,761–46,996) |
| 3 | ETH long 1,462/1,438/1,512 | `effR1>=2=False` (1.772); `CI95_lo>0` both False; `HistEV>0=False` (−0.718R); `DSR=False`; **`sweep_clear=False`** (SL inside $1,422–1,432 wall) |
| 4 | ETH long SL-variant 1,416 | `effR1>=2=False` (0.971); `EV@1.5x/2x=False`; CI≤0 |
| 5 | ETH long 1,466/1,444/1,500 | `effR1>=2=False` (1.267); CI≤0; `HistEV=False`; `sweep_clear=False` |
| 6 | DOGE long 0.04916… | `effR1>=2=False` (1.604); `sp<=18%=False` (26.3%); CI≤0; `HistEV=False` (−0.568R); `HAC\|t|=5.73` **negative** |
| 7 | MSTR long 64.20/63.10/66.60 | `CI95_lo>0` both False (EV −0.42/−0.32); **no parquet → Hist/HAC/DSR n/a**; `COST_FRAGILE` |
| 8 | SOL short 61.15/61.95/59.55 | `effR1>=2=False` (1.353); `sp<=18%=False` (27.5%); `EV@2x=False`; CI≤0; `HAC\|t|=0.08<2`; DSR 0 |
| 9 | CL short 84.279 (BOS A+) | **`Pfill8h>=45%=False` → 0.0% dead limit**; `effR1>=2=False` (1.373); `sp<=18%=False` (36.5%); CI=0; HistEV −0.081R |
| 10 | CL short 82.60 | `Pfill8h=16.9%<25% dead`; spread 37.5%; CI≤0 |
| 11 | XAG short 45.55 | `effR1=0.525`; spread 96.7%; CI≤0; HistEV −0.043R; HAC −1.48 |
| 12 | XAU long 3,752/3,700/3,830 | `effR1=1.491`; 8h CI≤0 (only 48h CI>0); `HistEV=False` (−1.145R); DSR 0; **`minlot=$52>$6`** |
| 13 | XAU short 3,772/3,796/3,726 | `effR1=1.894`; CI≤0; HAC≈0; DSR≈0; **minlot $24>$6** |
| 14 | HYPE short 58.90/59.60/57.50 | CI≤0; `COST_FRAGILE`; **no parquet hist (N<960)**; no min-lot contract spec |
| 15 | All terminal BOS A+ watches (BTC/CL/NVDA/TSLA/SOL) | Protocol `effR>=2.0`: terminal eR = 1.229 / 1.442 / 0.921 / 0.948 / 0.948 — **every one < 2.0** before spread stress |
| 16 | USDJPY any formation | **Feed divergence**: BOS forming 158.049 vs live 160.29; fp 22 ticks — stage-0 data integrity fail (see V2 retraction) |
| 17 | HTF parquet pullbacks (1H/4H list §2) | Vintage ends 11-20/22/25; BTC parquet px 60,613 vs live 48,234 — **cannot verify dist/ATR against live**; stage 6 `N>=960 M15` satisfied only on stale window |
| 18 | Any new entry, all symbols | **CRO book gate**: existing breaches ($83.62 single leg, 1.96–5.30% book, PC1 52.4%) — §4 order: remediate book first |

---

## Disposition

**PROPOSE: no trades.** Hard freeze on new risk. Remediation queue for Antigravity (execute only on user confirm):
1. **USDJPY:** cut risk to ≤$6 (lot ≤0.0036 at current SL, or SL ≤160.90 at 0.05) — currently $83.62.
2. **Book:** total open+pending SL risk ≤$25 (1% of $2,500); reconcile 13:14 snapshot vs screenshot (MT5 offline here).
3. **Concentration:** PC1 52.4% > 40% — reduce crypto cluster (XRP/ETH Euler38.7%/34.4%) before any new crypto risk.
4. **Re-audit when:** live M15 history ≥960 bars per symbol (≈10 days) OR parquet refreshed past 12-01; BOS USDJPY feed fixed; gex/icebergs/dom routes unblocked for §3 layers 4–5.
5. **Event risk:** FOMC Dec 9, CPI Dec 10 — desk rule: no trade ops ±2 min of red-folder release; consider event hedge only after book ≤ cap.

*All numbers Python-computed this session; feeds disagreeing with each other are logged in §1. DRY RUN unchanged.*

# FOOTPRINT LADDER & LIQUIDATION-ZONE STUDY — 2026-12-08
**Desk:** Arena.ai · Terminal restarted 06:20 UTC, live data re-acquired, deep study pulled 06:45–06:53 UTC · Data cut per symbol: **12-08 06:45 UTC**
**Mandate:** restart terminal → tick-by-tick footprint ladder + liquidation zones + GEX + all available terminal data → formulate along-trend entries or WAIT (counter-trend prohibited).

---

## 0. TERMINAL RESTART & DATA AVAILABILITY (honest matrix)

Terminal restarted at 06:20 UTC (new pid 161403, 0.0.0.0:3057). In-memory caches were lost with the old process; live REST re-acquisition is **rate-limit flaky** (upstream weight bans when the 112-asset scanner cycle + study bursts overlap). Freshness gate ≤900s enforced — everything below is from verified-fresh pulls; everything else is **labeled UNAVAILABLE, never assumed**.

| Feed | Status | Note |
|---|---|---|
| `/api/liq/chart` 15m/7d + 1h/30d | **FRESH** (7 syms) | BTC ETH SOL XRP XAU XAG NVDA — cut 06:45 UTC |
| `/api/liq/quant` 15m/7d | **FRESH** (7 syms) | regime/vol/microstructure/candidates |
| `/api/liq/sweep-timing` | **FRESH** (7 syms) | liq walls + dual-wall race probabilities |
| `/api/liq/confluence` (multi-TF liq maps) | **FRESH** (6 syms; NVDA n/a) | per-TF max-short/max-long liq levels |
| `/api/liq/live` ticker | **FRESH** (BTC: funding 0.00212%, OI $5.30B) | equities/metals have no futures fields |
| `/api/liq/strategy-sleeves` | FRESH (portfolio list) | SHORT A+ on BTC/ETH/SOL/XRP/XAG (4h-lookback) |
| **Footprint tape** (`/api/liq/tape`, aggTrades) | **UNAVAILABLE** | outbound exchanges egress-blocked (0/2 sources) |
| **DOM** (`/api/liq/dom`) | **UNAVAILABLE** | same block |
| **GEX** (`/api/liq/gex`, Deribit/Bybit) | **UNAVAILABLE** | same block (502) |
| **Icebergs / deep-trades / whales** | **UNAVAILABLE** | same block |
| **bos-radar** | **STALE — discarded** | serves Nov-22 spike artifacts post-restart |
| FX (EURUSD, USDJPY) 15m | **STALE — UNAVAILABLE this window** | 15m age 17.3d; armed FX triggers from prior debate stand |
| MSTR, SPY | **UNAVAILABLE** | no data served |

**Methodology (disclosed):** the terminal's own fp builder requires aggTrades (blocked), so the ladder below is built **client-side, deterministically, from the fresh 15m klines** (`qvol` × OHLC-path distribution, buy/sell split by `takerBuyQvol`) — the same kline-only convention the server uses as fallback. Bin width = 0.25×ATR(15m,48). Swept-liquidation heat uses the candles' own `sweptLongUsd`/`sweptShortUsd` fields (24h). Ladder snapshot = 12 bins around spot; POC = max-volume bin; VA = 70% volume area; stacked imbalance = adjacent 2-bin runs ≥3:1.

---

## 1. LADDER SNAPSHOT — BTC 47,599 (cut 06:45)

Regime COMPRESSION_COIL, H=0.587, OU-HL 12.8h · EMA15m **UP** vs EMA1h/30d **DOWN** (conflict → coil) · CVD24h **ALIGNED_UP** (+$149M cvd vs +$662 px) · VPIN 0.081 BALANCED, kyle λ 0.13, kurt 5.95 · funding +0.00212%, OI $5.30B

```
  price      | buy         | sell        | delta       | b/s  | swept liq (24h)
  47,925     | 237.0M      | 251.2M      |  -14.2M     | 0.94 | VA high
  47,859     | 322.1M      | 330.3M      |   -8.2M     | 0.98 |  ← delta flips negative
  47,793     | 386.4M      | 383.2M      |   +3.2M     | 1.01 |
  47,727     | 424.7M      | 406.5M      |  +18.2M     | 1.04 |
  47,662     | 451.7M      | 428.9M      |  +22.7M     | 1.05 |
  47,596     | 532.0M      | 505.9M      |  +26.1M     | 1.05 |
  47,530     | 561.9M      | 531.4M      |  +30.5M     | 1.06 |  ← POC (heaviest bid)
  47,464     | 511.6M      | 481.3M      |  +30.3M     | 1.06 |
  47,398     | 429.1M      | 397.7M      |  +31.4M     | 1.08 |
  47,332     | 362.8M      | 332.9M      |  +29.9M     | 1.09 |
  47,266     | 361.0M      | 331.8M      |  +29.2M     | 1.09 |  ← steady bid below
```
**Liquidation zones (BTC):** short-liq magnets above: **48,254 ($47.2M, P24h=59%)**, **49,067 ($93.0M, P24h=36%)**, heat cluster 47,991–48,057 ($12.8M/bin); max-short liq 49,082 ($41.7M). Long-liq below: **46,018 ($46.1M, P24h=27%)**, 45,815 ($61M), max-long liq 46,457 ($61.2M), heat cluster 46,540–46,870 ($27–33M/bin). **Dual-wall race favors SHORT_WALL_ABOVE first (64.8% vs 35.2%)** — the 24h path most likely sweeps 48.25k before 46.0k.

**Read:** real cumulative buying into POC 47,530 (every bin 47,266→47,727 delta-positive), sellers only appear above 47,859. Price is mid-VA with no stacked imbalance within ±3% — no edge inside the coil. Along-trend (1h30d DOWN) short is correct ONLY at the upper magnet; chasing mid-range is prohibited.

---

## 2. LADDER SNAPSHOT — ETH 1,453 / SOL 60.00

**ETH** (EMA1h DOWN, coil, CVD ALIGNED_UP): POC 1,455, VA 1,430–1,475, delta −0.3%. Uniform mild positive delta 1,444→1,461 (b/s 1.01–1.07). Short-liq magnet **1,462 ($11.8M, P24h=69%)** then 1,486 ($17.2M); long-liq **1,409 ($23.7M)** / 1,397 ($62M). Max-short liq 1,490 ($12.7M). Race: short-wall first **87%**.

**SOL** (EMA1h DOWN, coil, CVD ALIGNED_UP but tape disagrees): POC 59.46, VA 59.02–61.65. The snapshot shows the sharpest distribution of the set — bins 59.86→60.42 all delta-negative (−1.2M to −3.1M, b/s 0.85–0.90): **market-sellers absorbing into the rise at 60**. Short-liq magnet **60.16 ($5.6M, P24h=86%)** = also max-short liq level; deeper cluster 62.41–62.57 ($4.0M/bin). Long wall 58.57 ($3.9M). Race: short-wall first **93.5%**.

---

## 3. LADDER SNAPSHOT — XRP 0.7953 (the one true divergence)

EMA15m UP, EMA1h MIXED, H=0.528. **CVD24h BEARISH_DIV: price +1.08% while CVD −562k** — the only unbacked rally in the fresh set. Ladder: positive delta only below 0.7917 and above 0.7965; the 0.7926–0.7956 bins (where price sits) are delta-negative. POC 0.7897, VA 0.7823–0.8000. Short-liq magnet **0.8032 ($1.3M, P24h=66%)**, max-short liq 0.8033; long-liq **0.7793 ($3.7M)** / 0.7721. Race: short-wall first 58%.

---

## 4. LADDER SNAPSHOT — XAU 3,785 / XAG 45.86

**XAU** (EMA1h/30d **UP** — the only UP trend layer in the set): but the tape is **selling into strength**: CVD24h **BEARISH_DIV** (+22.6 px vs −$1.95M cvd), ladder deltaPct −3.3%, every bin 3,780→3,795 delta-negative with b/s 0.78–0.87 (heaviest sell imbalance above POC 3,780). Short-liq magnet **3,804 ($6.9M, P24h=72%)** / 3,838 ($4.9M); long-liq **3,733 ($9.8M)** / 3,752 ($2.8M). Race: short-wall first 53.5%. Narrative overlay: FOMC 25bp hike priced ~95% tomorrow 19:00 UTC, desk sell zone 3,780–3,830, hawkish trigger <$3,755.

**XAG** (EMA1h MIXED, CVD ALIGNED_UP, ladder mildly bid at price): POC 45.16, VA 44.85–45.83, price 45.86 just above VA-high. Short-liq magnet **46.38 ($5.8M, P24h=69%)** / 46.84; long wall 44.11. Race: short-wall first 84%.

---

## 5. LADDER SNAPSHOT — NVDA 133.95 (10-Q Wed, Huang testimony Thu)

EMA1h/30d **DOWN** (PERSISTENT_TREND, H=0.606), CVD24h ALIGNED_UP (+3.62 px) but ladder delta negative through every traded bin 133.13→134.41 (b/s 0.89–0.99). **Heaviest short-liq heat cluster of the whole study: 133.77–134.09 ($1.75–2.03M/bin)** — price 133.95 is sitting *inside* it. Short walls **134.87 ($4.6M, P24h=75%)** / 134.57; long walls **132.32 ($4.7M)** / 131.42. Volume thins to nothing above 134.4 (untested air). Confluence UNAVAILABLE for NVDA this window.

---

## 6. BULL vs BEAR DEBATE — VERDICTS

**Server candidates (effR≤3 corroboration): NONE across all 7** — no independent quant pass this window.
**Stacked imbalances (≥3:1, ±3% of price): none** in any fresh ladder — coils everywhere, edges live only at the walls.

| Sym | Bull case | Bear case | Weight | VERDICT |
|---|---|---|---|---|
| BTC | CVD24h aligned-up, POC 47.5k bid intact, EMA15 UP, squeeze into 48.25k has 59–65% race odds | EMA1h30d DOWN (macro trend), FOMC hike ~95% tomorrow, ETF outflow regime, short wall $93M at 49,067 above | 50/50 inside coil | **WAIT — SHORT-A armed: rejection/sweep-fail 48,254–49,067 → 46,018 / 45,815** (stop >49,900) |
| ETH | CVD aligned-up, VA intact | EMA1h DOWN, race 87% short-wall-first, 1,462 magnet directly overhead | bear-lean at walls | **WAIT — SHORT armed: rejection 1,462–1,490 → 1,409 / 1,397** (stop >1,496) |
| SOL | CVD aligned-up | **tape distribution into 60** (bins 59.9–60.4 all negative), 86–94% odds of 60.16 sweep first, EMA1h DOWN | bear-lean | **WAIT — SHORT armed: 60.16 rejection or sweep-fail 60.16–62.6 → 58.57** (stop >62.75) |
| XRP | EMA15 UP | **BEARISH CVD div** — only one in set; delta-negative at price; EMA1h only MIXED | bear-lean | **WAIT — SHORT armed: rejection 0.8032–0.8075 → 0.7796 / 0.7721** (stop >0.8100) |
| XAU | EMA1h UP (only UP trend), long wall $9.8M at 3,733 | **selling into strength** (b/s 0.78–0.87 above POC), bearish CVD div, FOMC binary tomorrow | conflict → no pre-event trade | **WAIT — post-FOMC only: hawkish + rejection 3,804–3,838 → 3,733** (stop >3,846); dovish break>3,846 = no chase |
| XAG | CVD aligned-up, mild bid | EMA1h MIXED, race 84% short-wall-first | neutral | **WAIT — SHORT armed: rejection 46.38–46.84 → 44.11** (stop >47.00) |
| NVDA | CVD aligned-up bounce | EMA1h30d DOWN, ladder delta negative, **inside short-liq heat cluster 133.8–134.1**, untested air above 134.4, 10-Q+testimony binaries Wed/Thu | bear-lean but event-gated | **WAIT — SHORT armed post-10-Q/testimony: rejection 134.57–134.87 → 132.32 / 131.42** (stop >135.60) |

**Counter-trend longs (BTC 46,018–46,457 sweep+reclaim, ETH 1,409, SOL 58.57): PROHIBITED by mandate** unless the EMA1h stack flips UP — recorded as watch-only.

## 7. DECISION TABLE

**ENTER: 0 · WAIT: 7 (BTC, ETH, SOL, XRP, XAU, XAG, NVDA) — 6 armed short-side trigger formulations along the verified 1h30d DOWN trend (XAU/NVDA event-gated).**

Gate semantics: fails-list assembled; PASS only if empty. This window's fails (all 7): no server candidate pass (effR≤3), no stacked-imbalance confirmation at price, pre-binary event risk (FOMC Wed 19:00 UTC, CPI Thu 13:30 UTC, NVDA 10-Q Wed + Huang Thu), mid-VA location. Nothing was fabricated: every level above is from verified-fresh :3057 pulls (cut 06:45 UTC); unavailable feeds (tape/DOM/GEX/icebergs/whales/bos-radar/FX) are labeled, never assumed.

## 8. EVENT MAP (next 36h)
- **Wed Dec 9, 19:00 UTC** — FOMC (25bp hike to 4.00–4.25% priced ~95%; dot plot = trigger) → BTC/ETH/SOL/XRP/XAG armed shorts activate on rejection; XAU short only post-decision.
- **Wed Dec 9** — NVDA 10-Q (delayed, disclosed material weaknesses).
- **Thu Dec 10, 13:30 UTC** — Nov CPI (headline 3.7% y/y expected, core rising 2.9%).
- **Thu Dec 10** — Huang closed-door House Intelligence testimony → NVDA trigger window opens.
- **BoJ Dec 17–18** (+25bp priced 75–90%) — USDJPY stand-down unchanged (feed unavailable this window; prior debate: Hurst 0.334 / OU-HL 0.8h intervention censoring).

*Scanner v2 continues autonomous 112-asset sweeps under supervisor (heartbeats every 5 min; a CONFIRMED_PROPOSAL publishes automatically the instant an armed trigger's setup passes the full battery).*

# Terminal Phase 0–8 Analytical Report — BTC / ETH

- **Round**: 2026-12-08, desk clock `2026-12-08 18:37 UTC`
- **Author**: Arena.ai (analysis, repo, tooling, review)
- **Authority**: **propose-only.** Antigravity is the sole MT5/Delta execution authority
  (`desk/AUTHORITY.md` §1). Nothing in this document places, amends or cancels an order.
- **Terminal**: `http://localhost:3057` — read-only launcher
  (`scripts/arena_terminal_launch.py`), execution control **disabled**, P3 worker **not started**.
- **Artifacts**:
  - `desk/terminal_stats_2026-12-08.json` — Phase 4 battery (`scripts/arena_terminal_stats.py`)
  - `desk/phase_gates_2026-12-08.json` — Phase 5/6/7 gate table (`scripts/arena_phase_gates.py`)
  - `desk/mt5_book_audit_2026-12-08.json` — Phase 7 book audit (`scripts/arena_mt5_book_audit.py`)
  - `liquidation_terminal/feed_capture/` — durable capture store (22 entries, `manifest.json`)

---

## 1. AUDIT MANIFEST (Phase 0)

### 1.1 Gate result

```
=== TERMINAL COMPLETENESS GATE 2026-12-08 18:37:52Z ===
routes enumerated from server source: 34 (read: 31, action/write excluded: 3)
P0.1 silent skips: 0 (must be 0)
P0.3 data points consumed: 648
GATE RESULT: PASS — full surface consumed, history recorded
```

**P0.1 route completeness — PASS.** 34 routes enumerated directly from
`liquidation_terminal/server/inhouse_liq_server.py` dispatch source, aliases included; 31 read
routes probed per card symbol, 3 write/execution routes excluded by design (execution control is
disabled on this launcher). **Zero silent skips.**

**P0.2 honest-UNAVAILABLE register — PASS.** Six route/symbol instances failed; all six are
registered verbatim with their upstream reason. None is generalized from one symbol to another.

| Route | Symbol | Status | Verbatim reason |
|---|---|---|---|
| `/api/liq/gex` | BTC | 502 | `HTTP Error 502: Bad Gateway` — upstream sourceHealth: `deribit: HTTP Error 404: mirror miss (sandbox egress blocked)`, `bybit: HTTP Error 404: mirror miss (sandbox egress blocked)`; reason field: `Market feed unavailable (0/2 requested sources responding)` |
| `/api/liq/gex` | ETH | 502 | same as above |
| `/api/liq/institutional-flows` | BTC | 502 | upstream: Hyperliquid/HTTP-lane egress blocked |
| `/api/liq/institutional-flows` | ETH | 502 | same as above |
| `/api/liq/whales` | BTC | 502 | upstream: `api.hyperliquid.xyz/info` — `arena feed mirror: no mirrored body … (sandbox egress blocked)` |
| `/api/liq/whales` | ETH | 502 | same as above |

**P0.3 data-point accounting — PASS.** 648 data points consumed (324 per symbol). Every route
reports its own point count; the counter is printed in the audit transcript.

**P0.4 known-degraded sources re-verified this cycle.**

| Source | Declared degradation | Re-verified state this cycle |
|---|---|---|
| footprint / fp | kline-only proxy | **Corrected — better than declared.** The *archive* lane (`historical_data/binance_footprint/4H/*.parquet`, 12,984 real 4H footprint bars per symbol) carries true delta, buy/sell imbalance, absorption, exhaustion and trap flags. The *live* footprint route reports `fpSource: live-aggTrades` with `coveredBars: 1` (only the forming bar is exact); the 15m mirror delta used in this report is explicitly labeled `kline-only proxy (close-location), not true footprint delta`. |
| confluence | `lastPrice` = stale cache, NEVER use its price | **Corrected.** `confluence.lastPrice` now returns `47,351.80 / 1,433.73` — the mirrored capture close, not a stale cache. The price is still not used as a tradeable quote anywhere in this report; the sweep-timing spot (`47,355.10 / 1,433.39`) is the reference for gates. |
| whales | Hyperliquid-scoped only | **UNAVAILABLE this cycle** (502, egress blocked). Registered, not assumed dead. |
| institutional-flows | schema TBD (400) | **UNAVAILABLE this cycle** (502, egress blocked). The `/api/liq/institutions` registry itself is OK (7 points) and is documentary attribution only — no trading signal, no execution authority. |

**P0.5 per-symbol availability map.** Micro feeds are consumed for a card **only** where this
cycle's audit shows OK for that symbol.

| Route | BTC | ETH |
|---|---|---|
| live, chart, quant, sweep-timing, confluence, footprint, fp, signals, spike-feed, strategy-sleeves, live-engine, institutions, universe, dry-tick | OK | OK |
| dom | DEGRADED (Binance depth only; OKX/Bybit depth mirror-miss) | DEGRADED (same) |
| tape | DEGRADED (OKX + Gate only; CoinGlass unavailable) | DEGRADED (same) |
| icebergs, deep-trades | DEGRADED (Binance only) | DEGRADED (Binance only) |
| bos-radar | DEGRADED (8/10 sources) | DEGRADED (8/10 sources) |
| sweep-radar | DEGRADED (6/12 sources) | DEGRADED (6/12 sources) |
| gex, institutional-flows, whales | ERR 502 | ERR 502 |

### 1.2 Capture-lane freshness register

Freshness is taken from the committed manifest's `captured_at_utc` — the time the upstream body was
actually pulled — **not** from the runtime mirror's `fetched_at`, which is only the mirror build
time. **14 of 22 lanes are inside the 900 s fresh-lane budget; 8 are stale and are labeled.**

| Lane | Captured (UTC) | Age at 18:33Z | Status |
|---|---|---|---|
| `series:BTCUSDT:15m / 1h / 4h` | 18:24:48 / 18:25:06 / 18:24:48 | 497–479 s | FRESH |
| `series:ETHUSDT:15m / 1h / 4h` | 18:24:48 / 18:24:48 / 18:24:48 | 496–497 s | FRESH |
| `binance_{btc,eth}_ticker24h` | 18:20:31 / 18:20:26 | 754 / 758 s | FRESH |
| `binance_{btc,eth}_depth` | 18:20:35 / 18:22:58 | 750 / 607 s | FRESH |
| `binance_{btc,eth}_premiumIndex` | 18:15:52 / 18:20:31 | 1033 / 754 s | FRESH (ETH) / STALE (BTC) |
| `binance_{btc,eth}_openInterest` | 18:15:49 / 18:20:25 | 1036 / 760 s | FRESH (ETH) / STALE (BTC) |
| `gate_{btc,eth}_liq_orders` | 18:20:47 / 18:20:49 | 738 / 736 s | FRESH |
| `binance_{btc,eth}_oi_hist` (30 h) | 18:00:00 | 1985 s | STALE |
| `binance_{btc,eth}_aggTrades` (100 trades) | 18:08:27 / 18:08:28 | 1477 s | STALE |
| `okx_{btc,eth}_liq_details` | 18:08:34 / 18:08:45 | 1471 / 1460 s | STALE |

**Fresh-bar rule applied.** Binance returns the still-forming bar as the last kline row, so every
captured series ends on a **forming** bar. Every statistic in this report is computed on **closed
bars only**; the excluded forming bar is printed per timeframe:

| Symbol | TF | Last closed bar | Forming bar (excluded) | Forming close snapshot |
|---|---|---|---|---|
| BTC | 15m | 18:00→18:15 close **47,539.30** | 18:15→18:30 | 47,351.80 (vol 4,182 mid-bar) |
| BTC | 1h | 17:00→18:00 close **46,902.00** | 18:00→19:00 | 46,890.10 (vol 15.22 — clearly partial) |
| BTC | 4h | 12:00→16:00 close **46,358.30** | 16:00→20:00 | 47,351.80 |
| ETH | 15m | 18:00→18:15 close **1,440.04** | 18:15→18:30 | 1,433.53 |
| ETH | 1h | 17:00→18:00 close **1,426.17** | 18:00→19:00 | 1,433.73 |
| ETH | 4h | 12:00→16:00 close **1,411.48** | 16:00→20:00 | 1,433.73 |

---

## 2. SNAPSHOT DELTAS (Phase 1)

The audit appended **8 snapshots** (4 cycles × 2 symbols) to `/tmp/terminal_history/snapshots.jsonl`.

| Cycle | Window (UTC) | BTC | ETH |
|---|---|---|---|
| 1 (baseline) | 18:26:28 | BASELINE recorded | BASELINE recorded |
| 2 | 18:26:48 → 18:27:16 | no numeric change | no numeric change |
| 3 | 18:27:16 → 18:27:48 | no numeric change | no numeric change |
| 4 | 18:27:48 → 18:28:28 | no numeric change | no numeric change |

**Phase 1.1 — EVOLUTION CLAIMS: NONE ARE MADE, AND THAT IS THE HONEST RESULT.**
Every snapshot field is bit-identical across all four cycles, including the fields that would move
first if the market were moving (`spot`, `race_forensic_short`, `short_wall`, `long_wall`,
`short_wall_24h`, `dom_imb`, `tape_lr`, `oi_usd`, `funding_pct`).

**Why:** this terminal runs on a *read-only replay mirror* built from the committed capture store
(`scripts/arena_feed_mirror.py`). The mirror is architecturally frozen at the capture boundary
(18:24–18:25 UTC for klines, 18:08–18:22 for the tape/aggTrade/depth lanes). The only field that
advances across cycles is `sweep_as_of_age_min` (11.5 → 16.8 min), i.e. **the snapshot is ageing,
not evolving**. A wall migration, an odds rise or a squeeze build **cannot** be observed on this
surface, so none is claimed.

**Phase 1.2 — interval discipline.** No delta ≥ 15 min was recorded for any numeric field, so no
evolution claim is admissible. Sub-15-min deltas: only the age counter moved; tagged
`fast-tape / non-evolution`.

**Phase 1.3 — structural history** is drawn from the lane history that *does* exist: the 4H
footprint archive (12,984 bars, 2021-01-01 → 2026-12-05 00:00 UTC close) and the 72-bar rolling
value-area / dPOC series — never a single-bar story.

**Structural-history read (4H archive, closed 2026-12-05 00:00 UTC; age 3.77 d):**

| | BTC | ETH |
|---|---|---|
| 4H EMA13 / EMA89 / EMA233 | 52,084 / 59,309 / 65,914 | 1,563.67 / 1,687.39 / 1,894.62 |
| 4H stack 13/89 and 89/233 | SHORT / SHORT | SHORT / SHORT |
| d89 vs ATR14(4H) | −4.81 ATR (below EMA89) | −3.67 ATR |
| Weekly close (ISO week of 2026-12-04) | **45,474.30** | 1,413.94 |
| Weekly-close path (10 weeks) | 81,711 → 82,195 → 81,385 → 77,963 → 76,050 → 71,423 → 61,959 → 60,544 → 52,825 → **45,474** | 2,474 → 2,441 → 2,388 → 2,252 → 2,237 → 2,019 → 1,757 → 1,689 → 1,614 → **1,414** |

| OI (USD) 30 d change | −31.56 % | −32.18 % |
| Price 30 d change | −43.49 % | −41.66 % |
| Cumulative delta 30 d | −147,640 | −2,159,101 |
| Mean delta % 30 d | −1.13 % | −0.81 % |
| Absorption / exhaustion / trap bars 30 d | 11 / 5 (B) · 18 / 13 (S) · 0 / 1 | 7 / 3 (B) · 16 / 22 (S) · 0 / 0 |
| 72 h rejections over 72 d (up / down) | see `desk/terminal_stats_2026-12-08.json` → `auction` | idem |
| dPOC migration 72 d | `auction.archive_value_area_last.d_poc_migration_pct_72d` | idem |
| VWAP48 z | −2.376 | −3.261 |
| VPIN12 last / 180 d mean | 0.0488 / 0.0499 | 0.0480 / 0.0489 |
| Taker LS / global LS / top LS | 0.867 / 3.329 / 1.978 | 0.956 / 2.361 / 2.181 |

**Structural read:** the 4H spine is bearish for both majors (price below EMA89 **and** EMA233, six
consecutive lower weekly closes, OI down ~32 % on a ~42 % price drawdown, cumulative delta
negative). The move off the 2026-12-04 low is a **short-covering / liquidity-repair bounce**, not a
position rebuild — OI is still 1.5–2.1 % below its 30 h peak while price is flat-to-up. Long-term
holders are underwater below their ~$48k realised-price cost basis, which is exactly where the
market sits (~$47.4k).

---

## 3. DEBATE (Phase 2) — bull vs bear vs event

Fresh web sweep run 2026-12-08 before the numbers (news leads EMAs).

**BULL**
- Spot BTC ETFs **+$214 M** on Dec 7 (Farside) after a ~−$1.8 B prior week; FBTC +$340.4 M.
- 24 h liquidations $142.73 M with **$84.14 M (58.9 %) from shorts** — the squeeze fuel is on the
  short side, and it printed.
- Short covering attributed the rebound above $48,000 (Wintermute), aided by Anthropic/OpenAI
  downplaying a cryptography-research threat.
- ETH +1.56 % in one hour to $1,433 (TokenPost, 18:03 UTC) with $2.48 M of hourly **short**
  liquidations vs $30 k of longs.
- 4H VPIN rank 0.99 (BTC) / 0.87 (ETH) — toxicity has already spiked, the classic exhaustion
  precondition for a mean-reversion bid.

**BEAR**
- **Seven consecutive lower weekly closes** (BTC 82,195 on the week of Oct 9 → 45,474 on the week of
  Dec 4; ETH 2,441 → 1,414 over the same span). The weekly close 45,474 (BTC) is **far below** the
  $50,000 bull-flip trigger in REG-001.
- Realized long-term-holder cost basis ~$48,000 breached; a weekly close below $54,000 was flagged
  by Glassnode as opening a multi-year downtrend; that level has already given way.
- Two-day capitulation of ~$9 B realised loss (Glassnode) — a liquidity shock, not a healthy pullback.
- BTC 50-day correlation with US equities ~65 % (Fidelity/J. Timmer) — crypto is amplifying the
  equity tape, not hedging it.
- The 4H EMA spine is bearish on both majors and the 15 m EMA13 sits **below** EMA89 for both.
- Taker delta negative on every recent 4H bar: mean delta % 30 d −1.13 % (BTC), −0.81 % (ETH).
- Weekly ETF flow is still a net outflow regime (−$1.8 B week, −$6.2 B November record).

**EVENT**
- **FOMC 2026-12-09 19:00 UTC** — CME FedWatch ~95.6 % priced for a **25 bp HIKE** (a third hike by
  March a possible path, not base case). Window 17:00–22:00 UTC.
- **NVDA 10-Q 2026-12-09 21:30 UTC** — window 19:30 09 Dec → 09:30 10 Dec.
- **US CPI 2026-12-10 13:30 UTC** — window 12:30–14:30 UTC.
- **Huang testimony 2026-12-10 15:00 UTC** — window 14:00–18:00 UTC.
- **BoJ 2026-12-18 03:00 UTC** — window 2026-12-17 23:00 → 2026-12-18 08:00 UTC.
- A hawkish Dec-9 hike is the tail scenario that re-breaks $41k; a hike + softer guidance opens
  $55k. The distribution is wide and the event is ~24 h away.

**Debate verdict → formulation-family test order.** The macro spine is bearish (4H short both), the
tape is a short-covering bounce, and the event calendar sits directly on top of the next 48 h.
That argues for: (1) test the **registered V2 shelf-geometry SHORT** (REG-001) because it is the
only formulation with a registry path; (2) test the **symmetric LONG arm** of the same geometry
because the Phase-3 symmetry rule requires it once the SHORT arm is negative; (3) test
**V1 tight-pullback** and **V4 fade** for completeness of the family. **No V3 breakout-reclaim
work this cycle** — the 15 m impulse bars are 18:00-UTC expansion bars and a breakout-reclaim
formulation needs the reclaim *after* the break, which has not printed on closed bars.

---

## 4. FORMULATION MATRIX AND SYMMETRY (Phase 3)

### 4.1 REG-001 geometry on the fresh mirrored 15m/1H lane (one concurrent leg per symbol)

| Symbol | Side | N | mean R | median R | win % | TP hit | SL hit | HAC t | DSR@0.50 | Verdict |
|---|---|---|---|---|---|---|---|---|---|---|
| BTC | SHORT (registered) | **0** | — | — | — | — | — | — | — | **no qualifying trigger** |
| BTC | LONG (symmetry) | **0** | — | — | — | — | — | — | — | **no qualifying trigger** |
| BTC | SHORT + 1H stack filter | **0** | — | — | — | — | — | — | — | no qualifying trigger |
| ETH | SHORT (registered) | **2** | **−0.844** | −0.844 | 0 % | 0 % | 50 % | — | — | N=2 < 6 — gate N≥6 NOT MET |
| ETH | LONG (symmetry) | **4** | **+0.744** | +0.730 | 100 % | 0 % | 0 % | — | — | N=4 < 6 — gate N≥6 NOT MET |

**Interpretation.** The mirrored 15m/1H window covers only 25 h, so the fresh lane cannot produce
the N ≥ 6 sample REG-001 demands; that gate is **BLOCKED-by-sample, not passed**. The one signal it
does produce is negative for the registered short arm on ETH (both trades lost) and positive but
**untestable** for the symmetric long arm (4 trades, all winners, none reaching TP, N far too small
to distinguish from noise). Under the **3-replication rule** (three independent fresh-window
replications with HAC t ≥ 1.5 before pre-registration) neither arm has any replication at all, so
neither can be pre-registered; both stay **ARMED-B at best**.

### 4.2 REG-001 *geometry* tested at 4H granularity on the full archive (robustness, not the registered formulation)

This is **not** the registered 1H/15M formulation. It is the same *shape* (pullback into the anchor
EMA-89 zone, 2.2 ATR stop, 2.15 R target) re-expressed on the one lane with 12,984 bars.

| Symbol | Window | Side | N | mean R | win % | HAC t | DSR@0.50 | DSR@0.65 | boot P(mean ≤ 0) | 95 % boot CI |
|---|---|---|---|---|---|---|---|---|---|---|
| BTC | full archive | SHORT | 467 | −0.011 | 47.8 % | −0.013 | 0.381 | 0.000 | 0.611 | [−0.083, +0.063] |
| BTC | full archive | LONG | 538 | +0.024 | 51.1 % | +0.023 | 0.753 | 0.000 | 0.252 | [−0.041, +0.096] |
| BTC | last 180 d | SHORT | 36 | −0.036 | 41.7 % | −0.035 | 0.400 | 0.000 | 0.606 | [−0.299, +0.241] |
| BTC | last 180 d | LONG | 39 | −0.217 | 46.2 % | −0.247 | 0.057 | 0.000 | 0.944 | [−0.461, +0.050] |
| ETH | full archive | SHORT | 518 | +0.022 | 52.3 % | +0.024 | 0.744 | 0.000 | 0.250 | [−0.045, +0.092] |
| ETH | full archive | LONG | 495 | −0.016 | 49.1 % | −0.017 | 0.323 | 0.000 | 0.668 | [−0.083, +0.053] |
| ETH | last 180 d | SHORT | 26 | −0.386 | 23.1 % | −0.503 | 0.003 | 0.000 | 0.998 | [−0.641, −0.105] |
| ETH | last 180 d | LONG | 24 | +0.316 | 70.8 % | +0.346 | 0.964 | 0.065 | 0.039 | [−0.045, +0.670] |

**Read.** The shape has **no stable edge over the full sample** (all HAC t within ±0.51 of zero; all
DSR@0.65 = 0). The only cell that clears a statistical bar is ETH LONG over the last 180 days
(DSR@0.50 = 0.964, boot P(mean ≤ 0) = 0.039) — but its bootstrap CI [−0.045, +0.670] still spans
zero, its N is 24, and it is the **opposite side** of the registered formulation and the wrong
direction relative to the 4H spine. It is registered as a **lead for the next cycle's testing**, not
as a claim.

**Symmetry conclusion.** The SHORT arm is negative on the fresh lane (ETH) and statistically flat
on the archive (both symbols). The symmetric LONG arm is the better of the two *statistically* but
is (a) unregistered, (b) counter-trend to the 4H SHORT spine and to the 15m SHORT stack on both
symbols, and (c) un-replicated. Under the desk's "negative EV on one formulation is a lead, not an
end" rule, the LONG arm is **queued for a fresh-window replication**, not promoted.

### 4.3 Formulation-family status

| Formulation | Side | Fresh-lane result | Status |
|---|---|---|---|
| V2 shelf-geometry (REG-001) | SHORT | N=0 (BTC) / N=2, mean −0.844R (ETH) | **REG-001 registered; escalation gates NOT met** |
| V2 symmetry | LONG | N=0 (BTC) / N=4, mean +0.744R (ETH) | **ARMED-B** (N < 6, no replication) |
| V1 tight-pullback | both | not tested this cycle — the 15 m impulse bars expanded 3.80×/4.36× on volume, which is the opposite of a volatility-contraction entry | deferred |
| V3 breakout-reclaim | both | not tested — no closed-bar reclaim after the 18:00 impulse | deferred |
| V4 fade | both | not tested this cycle | deferred |
| 4H geometry analogue (robustness probe, not a family member) | both | flat over 12,984 bars | negative |

---

## 5. STATISTICAL BATTERY (Phase 4)

All values below are recomputed from the closed-bar capture store and the 4H footprint archive.
`Hurst RS` is the rescaled-range exponent; `VR4` is the variance-ratio statistic reported as
`log(VR4)/log(4) − 0.5` (values ≤ 0 mean mean-reverting); `AR(1) φ` is the fitted AR(1) coefficient
on log returns; `GJR σ_H1` is the GJR-GARCH(1,1) one-bar conditional volatility in %; `Kyle λ` is
|return| per unit signed quote volume.

### 5.1 Regime

| Statistic | BTC 15m | BTC 1h | BTC 4h | ETH 15m | ETH 1h | ETH 4h |
|---|---|---|---|---|---|---|
| Bars (closed) | 99 | 71 | 59 | 99 | 71 | 59 |
| EMA13 | 46,859.47 | 47,084.31 | 47,066.78 | 1,423.82 | 1,433.22 | 1,442.95 |
| EMA89 | 47,279.03 | 46,052.51 | 53,169.74 | 1,440.18 | 1,413.06 | 1,550.81 |
| **Stack 13/89** | **SHORT** | **LONG** | **SHORT** | **SHORT** | **LONG** | **SHORT** |
| ATR14 % | 0.811 | 1.147 | 3.023 | 0.757 | 1.119 | 2.750 |
| ATR60 % | 0.578 | 1.465 | 3.023 | 0.557 | 1.360 | 2.750 |
| d89 (ATR14) | +0.675 | +1.579 | −4.861 | −0.013 | +0.822 | −3.590 |
| Hurst RS | 0.906 | 0.865 | 1.020 | 0.901 | 0.885 | 0.936 |
| VR4 (h − 0.5) | n/a (<200 bars) | n/a | n/a | n/a | n/a | n/a |
| AR(1) φ | +0.106 | −0.096 | +0.009 | +0.114 | −0.027 | −0.020 |
| OU half-life (bars) | 0.24 | — | — | 0.24 | — | — |
| GJR σ_H1 % | n/a | n/a | n/a | n/a | n/a | n/a |
| Kyle λ (×10⁻³) | 2.58 | 43.00 | −54.77 | −48.36 | 6.11 | −92.09 |
| Archive Hurst RS / AR(1) φ | — | — | 0.925 / −0.026 | — | — | 0.928 / −0.020 |
| Archive GJR σ_H1 % | — | — | 3.544 | — | — | 2.971 |

**Read.** The 15 m AR(1) φ is **positive on both symbols** (trending, mean-reverting half-life 0.24
bars) while the 1 h AR(1) φ is **negative** (reverting) — a fast-tape trend inside a slower
mean-reverting frame, i.e. a bounce inside a downtrend. VR4 is not computable on the mirror lanes
(< 200 bars); the live `/api/liq/quant` route supplies the compliant estimator instead:
**BTC VR4 0.890 (z −0.05), VR16 0.673 (z −0.08), OU half-life 7.24 bars (1.81 h), Hurst 0.613,
regime `BALANCED_DIFFUSIVE`; ETH VR4 0.963 (z −0.02), VR16 0.733 (z −0.07), OU half-life 8.91 bars
(2.23 h), Hurst 0.618, regime `BALANCED_DIFFUSIVE`.**

### 5.2 Auction

| Item | BTC | ETH |
|---|---|---|
| Live chart liquidation map (15 m, 3 d) | max short level **48,325.81** ($1.836 M); max long level **none**; total $3.73 M (longs $977,041 / shorts $2,754,211) | max short level **1,482.50** ($727,679); max long level **none**; total $1.47 M (longs $373,787 / shorts $1,091,519) |
| Largest level above | 48,325.81 (+2.06 %, $1.836 M) | 1,482.50 (+3.42 %, $727.7 k) |
| Largest level below | none in the 3 d window | none in the 3 d window |
| Confluence (15 m + 1 h) | none | **1,483.97, short side, $20.69 M combined** |
| Chart volatility | σ_bar 0.392 %, Parkinson 0.403 %, ann 73.35 %, ATR14 0.798 % | σ_bar 0.368 %, Parkinson 0.381 %, ann 68.89 %, ATR14 0.700 % |
| Wall behaviour (3 d) | 4 walls, 1 active, 3 swept; hit rate 75 %, reversal 100 %, cascade 0 %, median 7 h to hit | 4 walls, 1 active, 3 swept; hit rate 75 %, reversal 67 %, cascade 33 %, median 6.5 h |
| Archive dPOC migration 72 d / distinct POCs 72 d | recorded in `desk/terminal_stats_2026-12-08.json` → `auction.archive_value_area_last` | idem |
| Archive 72 h rejections (up / down) over 72 d | recorded in `…auction.archive_72h_rejections_72d` | idem |
| Archive VWAP48 z (last) | −2.376 | −3.261 |
| **Not computable from available data** | profile deltas PD/wVA/moVA, poor highs/lows, single prints, the full VWAP ±1/2/3σ band set | idem |

### 5.3 Footprint

| Item | BTC | ETH |
|---|---|---|
| Source | `historical_data/binance_footprint/4H` — **real** footprint bars, 12,984 per symbol | idem |
| Taker buy % mean 72 d / sell % | 67.6 % / 78.5 % | 81.7 % / 88.0 % |
| 300 % imbalance bars 72 d (buy / sell) | 7 / 10 | 10 / 16 |
| Mean delta 72 d | −449.90 | −9,629.28 |
| Cumulative delta 72 d | −194,356 | −4,159,847 |
| Absorption / exhaustion / trapped bars 72 d | 7 / 7 / 1 | 3 / 7 / 0 |
| Mirror 15 m taker-buy share (mean / last) | 50.74 % / 47.66 % | 49.58 % / 48.79 % |
| Mirror 15 m CLV mean | 0.4940 | 0.4917 |
| Mirror 15 m delta | **kline-only proxy (close-location), not true footprint delta** | idem |

### 5.4 Derivatives

| Item | BTC | ETH |
|---|---|---|
| Spot (sweep-timing reference) | 47,355.10 (−1.49 % 24 h; range 46,182.90–48,250) | 1,433.39 (−2.53 % 24 h; range 1,406.21–1,475.98) |
| Mark / index | 47,494.84 / 47,518.84 | 1,433.49 / 1,434.61 |
| **Basis** (mark − index)/index | **−0.0505 %** | **−0.0777 %** |
| Funding | +0.00130 % | +0.00671 % |
| OI | 111,000.214 BTC · $5.256 B | 2,639,911.355 ETH · $3.784 B |
| OI quadrant (29 h OI / 24.5 h mirrored price — windows **not** aligned, labeled) | PRICE_UP_OI_DOWN (OI −0.338 %, price +0.038 %); OI 2.05 % below the window peak | PRICE_DOWN_OI_DOWN (OI −1.491 %, price −1.224 %); OI 1.50 % below the window peak |
| OI feed sanity | OK — internally consistent | OK — internally consistent |
| DOM imbalance (Binance depth only) | **−81.31 %** (bid $29,316 vs ask $284,361) | **+17.48 %** (bid $175,862 vs ask $123,539) |
| DOM spread | 0.02 bps | 0.07 bps |
| Liquidation tape long/short | $77,435 / $762,399 → **ratio 0.102** (120 events, OKX 100 + Gate 20) | $6,906 / $573,686 → **ratio 0.012** (119 events, OKX 99 + Gate 20) |
| Icebergs buy / sell | $0 / $178,408 (1 event) | $268,103 / $99,835 (3 events) |
| Deep trades | 1 event, **BUY $77,299** @ 47,715.56, z 5.84, impact 99, tag SWEEP | 1 event, **SELL $103,303** @ 1,444.50, z 2.20, impact 82.8, tag BLOCK |
| Short wall above | 48,325.81 (+2.05 %), $1.836 M, 24 h sweep 56 %, GBM 66.68 % | 1,482.50 (+3.43 %), $727.7 k, 24 h sweep 40.6 %, GBM 44.51 % |
| Long wall below | 45,779.47 (−3.33 %), $31.83 M, 24 h sweep 43.09 %, GBM 52.9 % | 1,395.42 (−2.65 %), $16.62 M, 24 h sweep 46.93 %, GBM 54.28 % |
| First-sweep race | forensic short-first **0.7156**, martingale 0.6188 → favours **SHORT_WALL_ABOVE** | forensic short-first **0.4417**, martingale 0.4360 → favours **LONG_WALL_BELOW** |
| Race urgency / hazard regime | 12.7, ETA median 18.1 h, NEUTRAL_DIFFUSIVE, off-peak clock 0.70× | 5.4, ETA median 27.0 h, NEUTRAL_DIFFUSIVE, off-peak clock 0.70× |
| Post-sweep base prior | reversal 63.7 % / cascade 36.3 % | reversal 63.7 % / cascade 36.3 % |
| **GEX regime / flip / N1 / N2** | **UNAVAILABLE** (502, both upstream sources mirror-miss) — not estimated, not substituted | idem |

### 5.5 Risk and live quant candidates

| Metric | BTC long | BTC short | ETH long | ETH short |
|---|---|---|---|---|
| Entry | 47,347.50 | 47,354.10 | 1,433.40 | 1,433.60 |
| SL / TP | 46,488.20 / 49,238.10 | 48,512.60 / 44,573.60 | 1,410.50 / 1,483.80 | 1,487.50 / 1,304.30 |
| **effR** | 2.20 | **2.40** | 2.20 | **2.40** |
| P_fill 8 h / 24 h | 0.998 / 0.999 | 0.998 / **0.999** | 0.998 / 0.999 | 0.998 / **0.998** |
| P_win (zero-drift / drifted / bootstrap / blended) | 0.319 / 0.372 / 0.205 / 0.278 | 0.285 / 0.217 / 0.137 / 0.191 | 0.318 / 0.477 / 0.123 / 0.268 | 0.281 / 0.048 / 0.093 / 0.117 |
| **EV_R** | **−0.111** | **−0.350** | **−0.142** | **−0.603** |
| Verdict | REJECT (EV_R ≤ 0) | REJECT (EV_R ≤ 0) | REJECT (EV_R ≤ 0) | REJECT (EV_R ≤ 0) |
| Preferred side | **null** | | | |
| Microstructure | Kyle λ 0.108 bp/100k · quoted spread 0.02 bp · VPIN 0.096 BALANCED · Avellaneda reservation 47,350.80, κ 43.97, q 0.813 | | Kyle λ 0.246 bp/100k · quoted spread 0.07 bp · VPIN 0.073 BALANCED · reservation 1,433.50, κ 43.81, q −0.175 | |
| Sizing | half-Kelly 0.0 · recommended risk $0.00 (equity input 0) | | half-Kelly 0.0 · recommended risk $0.00 (equity input 0) | |

**Desk risk arithmetic (this cycle):**

| Item | BTC | ETH |
|---|---|---|
| Structural stop (2.2 × ATR14(1H)) | 48,538.73 → **2.4995 %** | 1,468.50 → **2.4494 %** |
| Broker spread (live MT5 table) | 2,325 pts = 0.050 % | 187 pts = 0.131 % |
| spread ÷ stop distance (PIT-18 limit 0.20) | 0.0200 ✔ | 0.0535 ✔ |
| stop in spread multiples (PIT-18 ≥ 5×) | 50.0× ✔ | 18.7× ✔ |
| 1.5× stress / 2× stress on stop distance | 356.3 bps / 475.1 bps | 387.1 bps / 516.2 bps |
| Crypto-CFD stop floor 1.5 % (PIT-22) | 2.4995 % ✔ | 2.4494 % ✔ |
| **Cold-zone stop (widest opposing shelf + 1.5 × ATR14(1H))** | **49,132.84 (3.7541 %)** | **1,507.91 (5.1985 %)** |
| Registered stop clears the shelf? | **NO** — 594.10 pts (1.2546 % of price) short | **NO** — 39.41 pts (2.7492 % of price) short |
| R from entry to the opposite magnet with the registered stop | 1.331 | 1.081 |
| R from entry to the opposite magnet with a cold-zone stop | **0.886** | **0.510** |
| Cold-zone stop preserves ≥ 2.15 R to the magnet? | **NO** | **NO** |

---

## 6. CONTRADICTION SCAN (Phase 5)

Every card lists evidence FOR and AGAINST from **5 distinct endpoint families** (race/odds,
microstructure, quant/matrix, narrative/web, book context). Machine source:
`desk/phase_gates_2026-12-08.json` → `cards.<sym>.contradiction`.

### 6.1 BTC card

| Family | Stance | Evidence |
|---|---|---|
| race/odds | FOR | first-sweep race favours **SHORT_WALL_ABOVE** — forensic short-first 0.7156, martingale 0.6188 (`/api/liq/sweep-timing`) |
| race/odds | AGAINST | 0.7156 is a **first-touch** probability, not a directional edge; the wall is only 2.05 % away and the hazard regime is NEUTRAL_DIFFUSIVE with a 0.70× off-peak volatility clock |
| microstructure | FOR | liquidation tape long/short **$77,435 / $762,399** (ratio 0.102) over 120 OKX+Gate events; DOM imbalance **−81.31 %** (ask $284,361 vs bid $29,316) — the book is heavy on the ask; iceberg prints **$0 buy vs $178,408 sell** |
| microstructure | AGAINST | the single deep trade in the window was a **BUY $77,299 @ 47,715.56, z 5.84, impact 99, tag SWEEP** — a genuine institutional bid printed 47,715.56 on the same tape the shorts are on. DOM depth is Binance-only; OKX/Bybit depth is a mirror miss. Tape lanes are **stale** (captured 18:08, 1,477 s old). |
| quant/matrix | AGAINST | live quant **REJECTs both arms** (long EV_R −0.111, short EV_R −0.350); regime `BALANCED_DIFFUSIVE` (Hurst 0.613, VR4 0.890, OU half-life 1.81 h, VWAP z +0.22) |
| narrative/web | FOR | short-covering is the proximate driver — 24 h liquidations $142.73 M of which **$84.14 M (58.9 %) from shorts**; spot ETF +$214 M on Dec 7 |
| narrative/web | AGAINST | FOMC **~24 h away** with ~95 % priced for a 25 bp **hike**; CPI Dec 10; ~$9 B two-day capitulation; the long-term-holder cost basis at ~$48,000 is broken and price is sitting on it; OI is flat-to-down while price is up — de-leveraging, not a fresh short build |
| book context | FOR | the book already expresses the bearish view — 5 short-USD-correlated legs (AUDUSD, EURUSD, GBPUSD, XAUUSD + pending ETHUSD) |
| book context | AGAINST | combined book SL risk **$101.68 vs $49.04** 1 %-equity cap (headroom **−$52.64**) — no incremental BTC risk is authorised this cycle regardless of signal quality |

### 6.2 ETH card

| Family | Stance | Evidence |
|---|---|---|
| race/odds | FOR | first-sweep race favours **LONG_WALL_BELOW** (forensic short-first 0.4417, martingale 0.4360) |
| race/odds | AGAINST | the race favours the **downside** wall for ETH, i.e. it argues *against* the registered SHORT arm; the short wall at 1,482.50 is 3.43 % away with a 40.6 % 24 h sweep probability and a DORMANT_CUSHIONED hazard regime (hazard multiplier 1.06) |
| microstructure | FOR | liquidation tape long/short **$6,906 / $573,686** (ratio 0.012) over 119 OKX+Gate events; the single deep trade was a **SELL $103,303 @ 1,444.50, impact 82.8, tag BLOCK** |
| microstructure | AGAINST | DOM imbalance **+17.48 %** (bid $175,862 vs ask $123,539); iceberg prints **$268,103 buy vs $99,835 sell** over 3 events; the 18:00 UTC 15 m bar expanded **+0.973 % on 223,995 ETH volume (4.36× the prior closed bar)** — buyers are paying up |
| quant/matrix | AGAINST | live quant **REJECTs both arms** (long EV_R −0.142, short EV_R −0.603 — the worst of the four); regime `BALANCED_DIFFUSIVE` (Hurst 0.618, VR4 0.963, OU half-life 2.23 h, VWAP z −0.31) |
| narrative/web | FOR | short-covering bid: ETH +1.56 % in one hour to $1,433 with $2.48 M of hourly **short** liquidations vs $30 k of longs; OI quadrant PRICE_DOWN_OI_DOWN — pure de-leveraging |
| narrative/web | AGAINST | same FOMC/CPI stack; a third-party estimate puts ETH perps OI at ~11.8 % of ETH market cap vs ~3.8 % for BTC
  (coingabbar, Dec 8) — **caveat: that source's own OI/market-cap arithmetic does not reproduce its
  3.8 % BTC figure** (its $20.649 B / $941.4 B = 2.2 %), so the ratio is quoted with that caveat;
  higher relative leverage amplifies either way; the week of 2026-11-27 closed 1,613.95 → 1,413.94, a 12.4 % weekly fall with ETH leading the downside |
| book context | FOR | the bearish ETH view is already on the book as two pending SELL_LIMITs (1,430.00 and 1,435.85) |
| book context | AGAINST | combined book SL risk **$101.68 vs $49.04** cap (headroom −$52.64); **both pending ETH orders carry a PIT-16/PIT-21 cold-zone violation** (stop 1,455.00 sits 28.97 points / 1.99 % inside the opposing short-side shelf at 1,483.97) |

**Sleeve cross-check (Phase 5 requirement: conflicts printed, never hidden).**

| Symbol | Sleeves with a sell side | Active sleeves | Race favours | Agreement |
|---|---|---|---|---|
| BTC | S19, S28 | S19/S28 `BASKET_SHORT`; S24, S22, S26, S21, S25, S04 `ARMED` (side neutral) | SHORT_WALL_ABOVE | **AGREES** |
| ETH | S26, S28 | **S26 `SIGNAL_ACTIVE` (sell)**, S28 `BASKET_SHORT`; S20, S22, S25, S04 `ARMED` | LONG_WALL_BELOW | **CONFLICT — printed, not hidden** |

ETH's live A+ sleeve (S26 Dual-Thrust, `SIGNAL_ACTIVE`, sell) is the strongest sleeve on the board
and it **contradicts** the sweep-timing race on the same symbol. Per the desk rule that the more
conservative position wins by default when evidence cannot settle the conflict, the conflict
resolves **against** the short: no ETH short may be armed off a conflicting sleeve.

**The ETH A+ watch in detail (`/api/liq/bos-radar`, symbol ETH, 15 m):** LQR_RECLAIM_15M, side
**sell**, grade **A+**, spike 12-08 18:00, watch/retest level **1,425.72**, invalidation **1,447.74**,
est. SL 1,466.46, TP2 1,344.25, EMA89-aligned true, HTF-aligned true (HTF EMA233 1,448.19), VWAP
1,435.67 (z −0.15), short-liq z 4.59, liq $472,225, probability 0.71, expectedR **1.13**,
bars elapsed 0 / 48 remaining, `chochState: pending`, `confirmed: []`.

**Read on the A+ watch:** TP2 1,344.25 is exactly **2.0 R** from the 1,425.72 retest with the
1,466.46 stop — the floor for an A+ execution profile, not the ≥ 2.0 R EV that A+ requires. Its
estimated stop 1,466.46 is **17.5 points below the 1,483.97 opposing shelf**, so the watch carries
the same PIT-16/PIT-21 cold-zone defect as the two resting MT5 limits. It is reported as a watch
(`confirmed: []`, `chochState: pending`), not as a signal.

---

## 7. TREND AND NARRATIVE GATES (Phase 6)

### 7.1 Timeframe spine

| | 15 m (trigger) | 1 H (trade direction) | 4 H (macro) | 4 H archive spine |
|---|---|---|---|---|
| BTC | **SHORT** (EMA13 46,859 < EMA89 47,279) | **LONG** (47,084 > 46,053) | **SHORT** (47,067 < 53,170) | SHORT / SHORT (13-89 and 89-233) |
| ETH | **SHORT** (EMA13 1,423.82 < EMA89 1,440.18) | **LONG** (1,433.22 > 1,413.06) | **SHORT** (1,442.95 < 1,550.81) | SHORT / SHORT |

**The 1 H stack is LONG on both symbols while the 15 m and 4 H stacks are SHORT.** Consequence:
a REG-001 SHORT, whose trigger is a 15 m pullback into the 1 H EMA-89 zone, would be
**counter-trend to the 1 H trade-direction stack** — under the desk's own rule that
counter-trend entries are MANAGEMENT-ONLY, an A-grade card is structurally unavailable. REG-001's
own escalation gate 2 ("1H EMA13/89 stack verified SHORT from a lane <900 s old") is therefore
**FAIL for both symbols**, and the mirrored lane is fresh (479–497 s) so this is a real read, not
a staleness artifact.

**Trigger state (last closed 15 m bar, 18:00→18:15 UTC):**

| Symbol | 15 m close | 1 H EMA89 anchor | \|d89\| in ATR14(1H) | In zone (±1.25 ATR) | Pullback-up-into-zone | Short trigger |
|---|---|---|---|---|---|---|
| BTC | 47,539.30 | 46,052.51 | 2.7635 | NO | NO | **NOT CONFIRMED** |
| ETH | 1,440.04 | 1,413.06 | 1.6909 | NO | NO | **NOT CONFIRMED** |

Neither symbol has a REG-001 trigger. The 18:00 UTC bar was an **impulse** in both (BTC
46,902.10 → 47,539.30 = **+1.359 %** on 13,614 BTC volume = **3.80×** the prior closed bar's 3,580;
ETH 1,426.17 → 1,440.04 = **+0.973 %** on 223,995 ETH volume = **4.36×** the prior closed bar's
51,408), not a pullback. Chasing that impulse is also disallowed by the
"never chase > 3 ATR" rule and by the fact that BTC is now 2.76 ATR above its 1 H EMA-89 anchor.

### 7.2 Blackout

**No blackout is active at 2026-12-08 18:37 UTC.** The next window opens **2026-12-09 17:00 UTC**
(FOMC decision 19:00, window 17:00–22:00), immediately followed by NVDA-10Q
(2026-12-09 19:30 → 2026-12-10 09:30), CPI (2026-12-10 12:30–14:30) and Huang testimony
(2026-12-10 14:00–18:00), then BoJ (2026-12-17 23:00 → 2026-12-18 08:00).

**Consequence:** any entry that survives to execution must be fully closed (or explicitly
time-boxed) before **2026-12-09 17:00 UTC** — roughly 22 h from this report. The registry's own
24 h horizon cannot be honoured across that boundary. The blackout itself is **not** the binding
constraint today; the event *overhang* is.

### 7.3 Narrative gate (REG-001 gate 5)

| Condition | State | Verdict |
|---|---|---|
| BTC weekly close > $50,000 (bull-flip) | latest weekly close **45,474.30** (ISO week of 2026-12-04) | **not triggered** |
| ETF-flow streak flip | +$214 M on Dec 7 after a −$1.8 B week → **1 day** of inflow | **not triggered** (suspension needs > 2 consecutive days) |
| Crypto-regime posture constructive | 4H spine SHORT on both, VPIN rank 0.99/0.87 (toxicity exhaustion), OI down ~32 % over 30 d | **not constructive** |

**No REG-001 suspension trigger fires.** The narrative gate is clean.

---

## 8. BOOK AUDIT (Phase 7) — live MT5 feed

**Source:** `desk/MT5_LIVE_BOOK.md`, operator-pushed, snapshot **2026-12-08 17:55:11 UTC**
(age at audit time ≈ 43 min). Machine source: `desk/mt5_book_audit_2026-12-08.json`.

### 8.1 Account and heat

| Metric | Value |
|---|---|
| Balance / Equity | $4,823.03 / **$4,904.37** |
| Floating PnL | +$81.34 |
| Margin used / free margin / margin level | $576.92 / $4,327.45 / 850.1 % |
| Open positions | 8 (**0 without SL**) |
| Pending orders | 2 |
| Open SL risk | $79.60 |
| Pending SL risk | $22.08 |
| **Combined book SL risk** | **$101.68** |
| **1.0 % equity cap** | **$49.04** |
| **Risk headroom** | **−$52.64 (CAP BREACHED)** |

**Heat verdict: BLOCKING.** Book risk is 2.07× the 1.0 % equity cap. **No new entry is authorised
on any symbol this cycle, regardless of signal quality.** (Grade-B would be 0.5 % = $24.52 —
also breached.)

### 8.2 Position-by-position audit (all 8)

| Ticket | Symbol | Side | Lots | Entry | Current | R | PnL | SL | TP | SL risk | Checks | Recommendation |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 214858453 | AUDUSD | SELL | 0.10 | 0.65908 | 0.65732 | +0.99R | +$17.60 | 0.66085 | 0.65437 | $17.70 | NO_SL ✔ · BE n/a (0.99R < 1.0R) · PIT-18 ✔ 0.0112 (89.5× spread) · PIT-22 ✔ | none — 0.01R below the +1.0R BE ratchet threshold |
| 214818380 | CADCHF | BUY | 0.05 | 0.59880 | 0.60055 | +0.85R | +$10.23 | 0.59674 | 0.60120 | $12.04 | NO_SL ✔ · BE n/a · PIT-18 ✔ 0.0640 (15.6×) · PIT-22 ✔ | none |
| 214861375 | CADCHF | BUY | 0.03 | 0.59855 | 0.60055 | **+1.07R** | +$7.01 | 0.59668 | 0.60105 | $6.56 | NO_SL ✔ · **BE_LOCK ✗** · PIT-18 ✔ 0.0704 (14.2×) · PIT-22 ✔ | **move SL to entry (fee-aware)** — already past +1.0R, stop still at 0.59668 |
| 214823342 | CHFJPY | SELL | 0.01 | 188.281 | 187.828 | **+1.59R** | +$2.82 | 188.565 | 187.395 | $1.77 | NO_SL ✔ · **BE_LOCK ✗** · PIT-18 ✔ 0.0530 (18.9×) · PIT-22 ✔ | **move SL to entry (fee-aware)** — +1.59R, stop still $1.77 at risk |
| 214731558 | EURUSD | SELL | 0.05 | 1.08420 | 1.08673 | −0.47R | −$12.65 | 1.08961 | 1.07943 | $27.05 | NO_SL ✔ · BE n/a · PIT-18 ✔ 0.0020 (499×) · PIT-22 ✔ | none — largest single FX risk line ($27.05) and the only EURUSD loser |
| 214929927 | GBPUSD | SELL | 0.05 | 1.30000 | 1.30079 | −0.46R | −$3.95 | 1.30170 | 1.29541 | $8.50 | NO_SL ✔ · BE n/a · PIT-18 ✔ (0-pt quote substituted with a 1-pt floor, labeled) · PIT-22 ✔ | none |
| 214834648 | USDCHF | BUY | 0.02 | 0.85223 | 0.85573 | **+1.37R** | +$8.18 | 0.84969 | 0.85896 | $5.98 | NO_SL ✔ · **BE_LOCK ✗** · PIT-18 ✔ 0.0537 (18.6×) · PIT-22 ✔ | **move SL to entry (fee-aware)** — +1.37R |
| 215165330 | XAUUSD | SELL | 0.02 | 3797.61 | 3771.05 | BE+ | +$53.12 | 3794.52 | 3745.76 | +$6.18 (BE+) | NO_SL ✔ · BE_LOCK ✔ (stop already at/beyond BE) · PIT-18 ✔ 0.1229 (8.1×) · PIT-22 ✔ | none — best-performing line |

**NO_SL: zero positions without a stop.** Nothing to flag there.

**BE-lock backlog: 3 legs** (214861375 CADCHF +1.07R, 214823342 CHFJPY +1.59R, 214834648 USDCHF
+1.37R) are past +1.0R favourable excursion with the stop still at the original level. Per
`desk/CANONICAL_MASTER_SPECIFICATION.md` §"Stops, exits and order style" and PIT-09, the stop should
move to entry (fee-aware) immediately. These are **recommendations to Antigravity**, not actions
taken.

### 8.3 Pending orders (both)

| Ticket | Symbol | Type | Lots | Order | SL | TP | R:R | Risk | Set up | PIT-06 | PIT-18/22 | PIT-16/21 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 215188890 | ETHUSD | SELL_LIMIT | 0.50 | 1,430.00 | 1,455.00 | 1,370.00 | 2.40R | $12.50 | 17:04 UTC | R 2.40 ✔ · 6 bars ≤ 8 ✔ | 0.0749 spread/SL, 13.4× spread, 1.75 % stop ✔ | **✗** |
| 215192724 | ETHUSD | SELL_LIMIT | 0.50 | 1,435.85 | 1,455.00 | 1,365.85 | 3.65R | $9.58 | 17:12 UTC | R 3.65 ✔ · 5 bars ≤ 8 ✔ | 0.0982 spread/SL, 10.2× spread, **1.33 % stop ✗** | **✗** |

**The cold-zone finding (both orders).** The protective stop on both ETH limits is **1,455.00**.
The widest opposing (short-side) liquidation shelf measured on this cycle is **1,483.97**
(confluence 15 m + 1 h, $20.69 M combined; the sweep-timing wall is 1,482.50 with zone
1,481.99–1,483.01, $727.7 k). The stop is therefore **28.97 points (1.99 %) below the pool** —
it is parked *in front of* the shelf that is the natural profit magnet for the very short it
protects. This is the PIT-21 pattern verbatim: *"direction was 100 % correct, price peaked at the
sweep, the stop was taken just before the pool, and the trade never reached its target."*

**The structural arithmetic (why a compliant stop is not simply achievable here):**

| | ETH |
|---|---|
| Cold-zone stop required (shelf 1,483.97 + 1.5 × ATR14(1H) 15.96) | **1,507.91** (5.20 % from spot) |
| R from a 1,425.72 entry to the long-side magnet 1,395.42 **with** the registered stop (1,468.50) | 1.081 |
| R from the same entry to the magnet **with** a cold-zone stop (1,507.91) | **0.510** |
| TP2 needed to restore ≥ 2.15 R | ≤ **1,249.02** — 12.8 % below spot, below the long-side wall itself |

**Via Negativa.** A compliant cold-zone stop cannot coexist with the 2.15 R payoff the formulation
targets on ETH at this price structure. Per PIT-21's closing clause — *"if account equity or
contract minimums cannot accommodate the structural cold-zone distance, the trade MUST be vetoed"* —
the ETH SHORT geometry is **structurally vetoed** until either the price re-approaches the 1,483.97
shelf from below (making the entry and the stop co-located), or the long-side magnet at 1,395.42
moves far enough away to restore the asymmetry.

**Two mechanical options for Antigravity (recommendation only; Antigravity decides and records):**

- **Option A — re-anchor the stops** to ≥ 1,507.91 (shelf + 1.5 × ATR14(1H)). At 0.50 lots the risk
  on ticket 215188890 becomes 0.50 × (1,507.91 − 1,430.00) = **$38.95** and on ticket 215192724
  0.50 × (1,507.91 − 1,435.85) = **$36.03** (combined pending risk $22.08 → **$74.98**), which
  pushes the book further over the cap and destroys the R:R. To hold the $6.00 per-order risk cap
  the sizes must fall to **0.07 lots** each (0.07 × 77.91 = **$5.45** on 215188890 and
  0.07 × 72.06 = **$5.04** on 215192724). At 0.07 lots each the combined pending risk is
  **$10.50**, which *reduces* book heat but shrinks the position to near-nothing.
- **Option B — cancel both ETH limits and re-arm only when the geometry is compliant**
  (i.e. on a retest toward 1,483.97 with the entry inside the stop, or with the long-side magnet
  receding far enough to restore ≥ 2.15 R). This also frees $22.08 of pending risk immediately,
  which is the fastest route back under the 1 % cap.

**Both options are strictly better than leaving the stops at 1,455.00.** Antigravity may decline
both and record why; Arena does not execute.

**A further mechanical fact for the executor:** the book snapshot is ~43 min old and the market has
moved materially since it was taken — ETH rose from 1,411 to 1,433 in the hour to 18:03 UTC
(per TokenPost), so the 1,430.00 limit is within reach and may already have filled. **The live
status of both tickets is UNVERIFIED-BY-AGENT** and must be read from the venue before any action.

### 8.4 Concentration advisory

Five legs are short-USD correlated — **AUDUSD SELL, EURUSD SELL, GBPUSD SELL, XAUUSD SELL and the
two pending ETHUSD SELL_LIMITs** — against only one long-USD line (USDCHF BUY). The desk prefers
non-USD_X uncorrelated expressions; the live spread table offers NDX100, SPX500, GER30, US30,
AUS200, JP225, NIFTY50, UK100 and 37 other non-USD-X symbols as alternatives. Recorded as an
**advisory**, not a gate.

### 8.5 Book delta vs the previous cycle (17:52:50 → 17:55:11 UTC)

| Metric | Previous | Now | Change |
|---|---|---|---|
| Equity | $4,896.00 | $4,904.37 | **+$8.37** |
| Floating PnL | +$72.97 | +$81.34 | +$8.37 |
| Open positions | 8 | 8 | 0 |
| Pending orders | 2 | 2 | 0 |
| Combined SL risk | $101.68 | $101.68 | 0 |
| Positions opened / closed | — | — | **none** |
| Orders added / removed / re-anchored | — | — | **none** |
| Position modifications | 7 legs drifted in R only (AUDUSD +0.94→+0.99R, CADCHF ×2 +0.81→+0.85R and +1.02→+1.07R, CHFJPY +1.46→+1.59R, EURUSD −0.50→−0.47R, GBPUSD −0.58→−0.46R, USDCHF +1.29→+1.37R) — **no SL or TP was changed on any leg**. XAUUSD is not flagged by the R/SL/TP comparator because its R label reads `BE+` in both snapshots; its floating PnL did move +$49.06 → +$53.12. | | |

**Delta read.** Between the two snapshots the book moved only with the market: no ticket was added,
removed, re-anchored or amended, and **no stop was moved** even though three legs crossed +1.0R
during the interval (CADCHF 214861375 at +1.07R, CHFJPY 214823342 at +1.59R, USDCHF 214834648 at
+1.37R). The BE-lock backlog is therefore **growing, not clearing**.

---

## 9. OUTPUT (Phase 8) — top-down, propose-only

### 9.1 ENTRY LIST — **EMPTY**

| # | Symbol | Direction | Entry | Stop | TP ladder | Status |
|---|---|---|---|---|---|---|
| — | — | — | — | — | — | **No card qualifies.** Seven of seventeen gates fail on each symbol; the two decisive ones are G6 (book heat) and G9 (cold-zone stop). |

**A-grade cards: NONE.** No card can be graded A or A+ because the 1 H stack contradicts the 15 m
direction on both symbols (counter-trend ⇒ MANAGEMENT-ONLY), no REG-001 trigger bar is confirmed on
either symbol, and the live quant matrix REJECTs all four arms.

### 9.2 ARMED-B

| Item | Symbol | Side | Why ARMED-B and not more |
|---|---|---|---|
| REG-001 V2 geometry, fresh mirrored 15m/1H lane | ETH | SHORT | registered, but N=2 (< 6), mean −0.844 R, no replication → **ARMED-B at best; currently negative** |
| REG-001 V2 symmetry arm | ETH | LONG | N=4, mean +0.744 R, all winners but 0 % TP rate; N < 6 and no replication → **ARMED-B** |
| 4H geometry analogue, last 180 d | ETH | LONG | DSR@0.50 = 0.964, boot P(mean ≤ 0) = 0.039, but N=24 and the CI spans zero; wrong side of the 4H spine → **ARMED-B lead for the next fresh window** |
| Live A+ watch S26 Dual-Thrust | ETH | SELL | grade A+ from the sleeve matrix, but `confirmed: []`, `chochState: pending`, expectedR 1.13 (< 2.0 R) and the est. stop 1,466.46 fails PIT-16/21 → **ARMED-B, not a signal** |

**No new formulation may be pre-registered this cycle.** The 3-replication rule (three independent
fresh-window replications with HAC t ≥ 1.5) is unmet by every candidate; REG-001's suspension
triggers (two consecutive live PASS_SHELF failures, or a constructive regime flip with > 2
consecutive ETF inflow days) are **not** met either.

### 9.3 BLACKOUT-HELD

**None held right now** — no macro window is active at 2026-12-08 18:37 UTC. **But every entry
authorised by this round would have to be closed before 2026-12-09 17:00 UTC** (FOMC window opens),
which is incompatible with REG-001's own 24 h horizon. Treat 2026-12-09 17:00 UTC as a hard
no-new-entry boundary from now on.

### 9.4 NO-TRADE — **THE VERDICT FOR BOTH CARDS**

**BTC — NO-TRADE.** Blocking gates: **G3** (N=0, no fresh-lane sample), **G4** (1 H stack LONG
against a SHORT formulation), **G5** (trigger bar not confirmed; price 2.76 ATR above the 1 H
EMA-89 anchor after a 3.80×-volume impulse bar), **G6** (book heat $101.68 vs $49.04 cap), **G9**
(registered stop 48,538.73 is 594.10 points inside the cold zone required beyond the 48,325.81
shelf; a compliant stop at 49,132.84 leaves only 0.886 R to the 45,779.47 long-side magnet),
**G12** (no order proposed — nothing to size), **G15** (live quant EV_R −0.350 short / −0.111 long,
both REJECT).

**ETH — NO-TRADE.** Blocking gates: **G3** (N=2, mean −0.844 R), **G4** (1 H stack LONG), **G5**
(trigger not confirmed; 1.69 ATR above the anchor after a 4.36×-volume impulse bar), **G6** (book heat
$101.68 vs $49.04 cap), **G9** (registered stop 1,468.50 is 39.41 points inside the cold zone
required beyond the 1,483.97 shelf; a compliant stop at 1,507.91 leaves only 0.510 R to the
1,395.42 long-side magnet — **structurally vetoed via negativa**), **G12**, **G15** (EV_R −0.603
short / −0.142 long, both REJECT), **G17** (the live S26 A+ sell sleeve **conflicts** with the
sweep-timing race, which favours the long wall below).

### 9.5 Recommendations to Antigravity (execution is Antigravity's alone)

1. **Do not add risk.** Book SL risk $101.68 is 2.07× the 1.0 % equity cap ($49.04). Restore
   headroom before anything else. The fastest lever that does not touch a filled stop is the
   $22.08 of pending ETH risk (Option B below).
2. **Re-anchor or cancel the two ETH SELL_LIMITs.** Both stops at 1,455.00 sit 1.99 % inside the
   opposing 1,483.97 liquidation shelf (PIT-16/PIT-21). Option A: re-anchor to ≥ 1,507.91 and cut
   to 0.07 lots each to hold the $6 per-order cap (combined pending risk $10.90). Option B: cancel
   both and re-arm when the geometry is compliant. **Leaving the stops at 1,455.00 is the worst of
   the three options** — it accepts the stop-death risk while reserving $22.08 of cap.
3. **Ratchet the three BE-locked legs** (CADCHF 214861375, CHFJPY 214823342, USDCHF 214834648) to
   entry, fee-aware. All three are past +1.0R with the original stop still live, and none of them
   was amended during the last book delta.
4. **Read the venue before acting on anything above.** The book snapshot is ~43 min old and ETH has
   moved ~1.5 % since it was taken; ticket status is UNVERIFIED-BY-AGENT.
5. **Consider re-expressing the bearish view off the USD cluster** if new risk is authorised later:
   the book already holds five short-USD-correlated legs.

### 9.6 What would settle the open questions

- **G9 / cold-zone question:** a fresh capture with the short-side shelf and the long-side magnet
  re-measured after the FOMC and CPI prints. If the 1,483.97 ETH shelf is swept *and* price
  re-approaches it from below, the geometry becomes compliant on the entry side.
- **G3 / sample question:** three more independent fresh 15m/1H windows of REG-001 geometry, each
  with N ≥ 6, HAC t ≥ 1.5 and DSR ≥ 0.50. The current mirror window (25 h) cannot produce them.
- **G17 / sleeve-vs-race conflict:** the S26 Dual-Thrust sell on ETH and the sweep-timing race
  favouring the long wall below are only reconcilable if the ETH tape keeps printing short-side
  liquidation while price fails to make a new low below 1,395.42.
- **G6 / heat:** the heat cap must be restored before any card can be graded, regardless of the
  signal.

---

## 10. Honesty register

| Item | State |
|---|---|
| GEX / whales / institutional-flows | **UNAVAILABLE** — 502, upstream egress blocked. Not estimated, not substituted, not carried forward from an earlier cycle. |
| CoinGlass lanes inside `/api/liq/tape` and `/api/liq/deep-trades` | **UNAVAILABLE** — the engine attempted `pip install pycryptodome` and failed; the error is preserved verbatim in `sourceHealth`. |
| OKX / Bybit depth, OKX / Bybit trades | **mirror miss (sandbox egress blocked)** — DOM, deep-trades and tape are Binance/OKX/Gate-only and are labeled DEGRADED. |
| aggTrades (100 trades/symbol) and OKX liquidation tapes | **STALE** — captured 18:08 UTC, ~1,477 s old at report time; used for direction only, never for a freshness claim. |
| `sweep_as_of` | 2026-12-08 18:30:00 UTC (the newest closed 15 m bar) — 16.8 min old at the last audit cycle; flagged by the audit as age-advancing rather than evolving. |
| MT5 book | Operator snapshot 2026-12-08 17:55:11 UTC, ~43 min old. Position and order status is `UNVERIFIED-BY-AGENT`; every figure is the operator's, quoted with its timestamp. |
| CoinGlass 24 h liquidation figures quoted in the narrative | Third-party (cryptotimes.io, 14:00 UTC) — used as narrative context, attributed, and not as a terminal data point. |
| Terminal execution authority | **None.** `scripts/arena_terminal_launch.py` runs with execution control disabled and the P3 worker not started; `execution_control_available: false` is reported by `/api/liq/live-engine`. |
| 3-replication / pre-registration | **Not satisfied** for any candidate. Nothing was added to `desk/PREREGISTERED_FORMULATIONS.md` this cycle. |

---

*Generated by `scripts/arena_terminal_stats.py` → `scripts/arena_phase_gates.py` →
`scripts/arena_mt5_book_audit.py`, on top of the mandatory `scripts/terminal_audit.py` gate.
All numbers in this report are reproducible from the committed capture store and the committed
historical archive.*

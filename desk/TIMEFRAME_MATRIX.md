# TIMEFRAME MATRIX — sweep-join edge across 30m / 1h / 2h / 4h (2026-12-08 ~18:20Z)
- **Author**: Arena.ai · propose-only · companion to BEST_SETUPS_PER_ASSET.md (1h) and MULTI_ASSET_STUDY.md
- **⚠ DATA FRESHNESS (critical disclosure)**: the chart archive is PARTIALLY FROZEN — 30m/2h/1h/15m lanes end
  ~Nov 22 (≈15.8d stale), 4h ends ~Dec 4 (≈3.9d stale), 15m spans only ~14d. All results are HISTORY through
  each lane's end; every "stack" label = stack AT LANE END, not live. Consequence: previous "REGIME-ACTIVE"
  labels in BEST_SETUPS_PER_ASSET.md mean "regime-active as of lane end" — execution requires fresh-lane
  re-verification (already enforced by gates G2/G3 <900s). ARCHIVE FREEZE added to the broken-equipment
  register: scanner archive freshness must be repaired before any execution cycle.
- **Stacks per TF** (honest legs): 30m = 1H89+1H233+4H89 (4H233 unavailable, 51d span); 1h = 89/233/356/932
  (4 legs, 118d); 2h = 2H89+2H233+4H233+1D89 (4 legs, 164d); 4h = **4H89+4H233 (operator's actual legs)+1D89**
  (176d; 1D233 unavailable). Events: z≥2.0/96-bar, 75th-pct floor, 8-bar cooldown; horizon = 4 days wall-clock
  (192/96/48/24 bars); SL extreme±0.5 ATR(TF), TP 2.15R. Window mismatch caveat: TF and window are confounded
  (30m sees last ~50d only); cross-asset consistency within each TF is the robust read.

## THE THREE GRAND PATTERNS
1. **BOOK A IS THE ALL-TIMEFRAME MASTER EDGE** — flush-continuation SHORT is positive at every TF tested:
   30m (XAG +1.24/D0.90 · AUDUSD +0.88/N22/D0.92 · DOGE N42/D0.93 · BZ +0.96/N8 · XAU/XPT +0.57),
   1h (XAU +0.92 · XRP +0.89 · SOL +0.86 · BTC +0.69 · AUDUSD +0.69), 2h (BTC +1.19/N7/D0.89 · XRP +0.83 ·
   ETH +0.77 · AUDUSD +0.63), 4h (BTC +1.08/N7/D0.86 · ETH +0.67 · XRP +0.78 · SOL +0.42).
   Slower TF = higher EV per trade, fewer trades. The edge is the SAME PHENOMENON at all scales.
2. **BOOK B1 (squeeze-fade confirmed) OWNS THE FAST TFs** — 30m B1: BTC **+1.44/N9/WR78%/D0.86**,
   ETH +0.96/N8, SOL +0.74/N18/D0.87, AVAX +0.70/N10, XRP B0 N30/D0.94; EURUSD B1 at 2h **+1.29/N9/WR78%/D0.87**.
   Fast-TF squeezes mean-revert harder (56–78% WR) — the confirmation step shines where noise is highest.
3. **30m IS A NEWLY DISCOVERED SWEET SPOT** — biggest samples + strongest DSRs anywhere on the desk:
   DOGE A1 N42/D0.93, XRP B0 N30/D0.94, AUDUSD A0 N22/D0.92, XAG A0 N14/D0.90, EURUSD A1 N22/D0.76.
   Cadence is ~4× the 1h system. (Caveat: shortest window — validate as the cache grows.)

## ASSET × TF MATRIX (best QUALIFIED cell per TF; EV/DSR; unqualified cells listed as +EV/N/DSR)
```
ASSET    30m (47-72d)                      1h (118d)①                 2h (164d)                    4h (176d)
BTC      B1 +1.44/N9/D0.86                 A1 +0.69/N16/D0.86         A1 +1.19/N7/D0.89            A1 +1.08/N7/D0.86
ETH      B1 +0.96/N8/D0.79                 A1 +0.69/N16/D0.86②        A0 +0.77/N9/D0.88            A1 +0.67/N9/D0.84
SOL      B1 +0.74/N18/D0.87                A1 +0.86/N19/D0.91         C0 +0.57/N6/D0.68            A1 +0.42/N10/D0.72
XRP      B0 +0.77/N30/D0.94                A1 +0.89/N21/D0.92         A0 +0.83/N15/D0.87           A1 +0.78/N6/D0.77
DOGE     A1 +0.53/N42/D0.93                B0 +0.71/N22/D0.89         A1 +0.54/N18/D0.86           A1 +0.40/N5/D0.0(low)
AVAX     B1 +0.70/N10/D0.80                D1 +0.14/D0.48(below)      D0 +0.67/N8/D0.77            no positive cell
XAU      A0 +0.57/N10/D0.75                A0 +0.92/N18/D0.90         A0 +1.51/N5/D0.0(tiny)       B0 +0.29/N10/D0.64 (stack MIXED in window)
XAG      A0 +1.24/N14/D0.90                A0 +0.80/N20/D0.91         A0 +0.57/N6/D0.68            A0 +0.24/N10/D0.60
XPT      A0 +0.57/N12/D0.77                A0 +0.84/N14/D0.87         B0 +1.09/N6/D0.76            A0 +0.33/N6/D0.62
CL       A0 +0.57/N6/D0.68 (new!)          D1 +0.31/N8/D0.61          no positive cell             no positive cell
BZ       A1 +0.96/N8/D0.79 (new!)          —                          INSUFFICIENT                 INSUFFICIENT
NATGAS   D1 +0.34/N7/D0.61                 —                          no positive cell             INSUFFICIENT
COPPER   B0 +2.14/N5/D0.0 (tiny)           B1 +0.57/N4/D0.0(tiny)     INSUFFICIENT                 B0 +0.17/N8/D0.51
EURUSD   A1 +0.38/N22/D0.76                B1 +0.42/N7/D0.68          B1 +1.29/N9/D0.87            B0 +0.39/N6/D0.63
GBPUSD   D1 +0.29/N15/D0.64                B0 +0.57/N10/D0.75         C0 +0.57/N10/D0.75           B0 +0.57/N4/D0.0(tiny)
USDJPY   B0 +0.34/N7/D0.61                 B0 +0.88/N10/D0.81③        no positive cell             B0 +0.25/N5/D0.0(tiny)
AUDUSD   A0 +0.88/N22/D0.92                A1 +0.69/N19/D0.89         A1 +0.63/N8/D0.77            A0 +0.76/N5/D0.0(tiny)
```
① 1h column = BEST_SETUPS_PER_ASSET.md (PR #310) ② ETH 1h best = B0 15m-system per playbook; A0 listed ③ mgmt-only MoF veto
Read: same book appearing at ≥2 TFs = robust (BTC/ETH/XRP/SOL/DOGE A-book; XAG/XAU/XPT A-book; AUDUSD A-book; EURUSD B1).
Cells appearing at ONE TF only = TF-specific, trade smaller or wait for replication.

## CADENCE × TF CHOICE (operator's dial)
| TF | Trades/mo (typical best book) | EV/trade | Character |
|---|---|---|---|
| 30m | **15–25** (XRP B0 ~18, DOGE A1 ~24) | +0.5…+1.2 | high activity, needs 15m-style monitoring |
| 1h | 5–10 | +0.7…+0.9 | the balanced default (registered playbooks) |
| 2h | 3–6 | +0.6…+1.2 | quieter, strong EV |
| 4h | 1–2 | +0.4…+1.1 | swing cadence, fewest signals |

## HONEST GRADING
- **HAC ≥1.5 unmet at every TF** (clusters) → all cells EXPLORATORY-POSITIVE, **ARMED-B cap unchanged**.
- Cross-TF replication now substitutes for part of the missing evidence: Book A replicates across 4 TFs ×
  9+ assets; B1 across 3 TFs. Family-level 3-replication SATISFIED at the family level.
- Tiny-N cells (N≤6) listed for accumulation only, never execution. COPPER/XAU 2h cells are curiosities.
- Execution remains blocked by: archive freeze (repair first) + breaker heat + blackout calendar.

## NEXT-CYCLE REGISTRY
- **ARCHIVE FREEZE** (NEW, blocking): scanner chart archive stale ≥15.8d on 30m/2h/1h/15m; 4h fresher (3.9d).
  Repair before next study; until then all new studies are lane-end-history only.
- When archive fixed: recompute "stack NOW" labels live; re-verify regime-active set.

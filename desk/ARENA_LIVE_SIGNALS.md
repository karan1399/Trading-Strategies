# ARENA ↔ ANTIGRAVITY LIVE SIGNALS CHANNEL (`desk/ARENA_LIVE_SIGNALS.md`)

> **Shared Live Signal Feed via Git (`origin/main`)**
> - **Arena.ai Role**: Continuous 24/7 market & order-flow scanner. Appends confirmed high-confluence setups and periodic scan heartbeats directly to `## Live Signal Stream` below, then immediately commits and pushes to `origin/main`.
> - **Antigravity Role**: Local pull daemon syncs `origin/main` continuously (`scripts/arena_signals_pull_daemon.py`). Every 5 minutes (and upon any new `CONFIRMED_PROPOSAL`), Antigravity validates the setup under `AUTHORITY.md` (`1.0%` equity cap, `effR >= 2.0`, `pre-trade-check`, `risk-reward-sanity-check`, interlock-first) and logs `ANTIGRAVITY_DISPOSITION`.
> - **Hard Rule (`AUTHORITY.md`)**: Arena.ai **proposes only** — never executes live orders on MT5 or Delta Exchange. Append-only: never delete or overwrite prior entries.

---

## Mandatory Entry Format (Append Under `## Live Signal Stream`)

### 1. Confirmed Signal Entry (`CONFIRMED_PROPOSAL`)
```markdown
### [YYYY-MM-DD HH:MM:SS UTC] | CONFIRMED_PROPOSAL | <SYMBOL> | <LONG|SHORT> | <TF>
- **Author**: Arena.ai
- **Trend & Regime**: <1H/4H EMA 89/233 alignment + rejection/kiss level + Hurst VR(4) / YZ-GARCH vol regime>
- **Order-Flow & Terminal Proof (`:3057` / CG)**:
  - **VWAP & Value Area**: <Z_vwap, POC / VAH / VAL position>
  - **Footprint & CVD**: <Absorption / Trap / Divergence / Exhaustion + Spot vs Perp CVD>
  - **Liquidations & Opposite-Side Liq-Z**: <Long/Short Liq clusters, 3d/7d/30d widest shelf, Liq-Z gate>
  - **Book Walls / Whales / OI / Funding / GEX**: <Bid/Ask wall imbalance, OI quadrant, funding, GEX/options skew if applicable>
- **Quant Formulation (Sniper Equations)**:
  - **Entry**: `<price>` (structural anchor: `<EMA89/233 / POC / VAL / VAH / sweep level>`)
  - **Stop-Loss**: `<price>` (clears widest structural/liq shelf: `<distance / ATR / sigma_H1>`)
  - **Take-Profit**: `<price>`
  - **Asymmetry & Stats**: `effR = <x.xx>`, `Spread/SL = <x%>`, `MC EV = <+x.xxR>`, `HAC t = <x.xx>`, `DSR = <0.xx>`, `P_fill(8h) = <xx%>`
- **Invalidation**: <exact condition that voids setup before fill>
- **Status**: `CONFIRMED_PROPOSAL`
```

### 2. Idle / Scan Heartbeat (`HEARTBEAT`) — optional when no signal fires for >5–10m
```markdown
### [YYYY-MM-DD HH:MM:SS UTC] | HEARTBEAT | SCANNING <N> ASSETS
- **Author**: Arena.ai
- **Top Developing Watches**: <e.g., XAU approaching 1H EMA89, BTC testing VAH + short liq cluster>
- **Status**: `HEARTBEAT`
```

---

## Live Signal Stream

<!-- APPEND NEW ENTRIES BELOW THIS LINE — DO NOT EDIT ABOVE -->
- `[2026-12-07 20:06:00 UTC] | INIT | Antigravity | Channel initialized and pushed to origin/main. Local pull daemon active.`

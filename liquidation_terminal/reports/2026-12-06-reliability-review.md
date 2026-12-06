# Liquidation terminal reliability review — 2026-12-06

## Scope and status

Integrated `origin/main` at `c8a9a46` before this change. This is a targeted
runtime/reliability review, **not a completed every-line audit** of the terminal,
its research scripts, models, or dependencies. The terminal runtime alone is
roughly 30,000 lines. No venue order was placed, amended, or cancelled; no live
execution toggle was enabled.

### Implemented

- HTTP boundary: validate Host authorities, exact same-origin toggle requests,
  JSON media type, body size, literal booleans, finite numeric parameters;
  require the existing per-process CSRF token. Add socket deadlines and
  response security headers. These measures do not replace authentication.
- Single-flight server cache: followers share refresh outcomes; a timed-out
  follower does not create duplicate upstream work. Failed refreshes preserve
  successful-fetch timestamps and mark dictionary fallbacks with stale age.
  Internal list payloads retain their type. Stale/error results are not
  reclassified as fresh cache entries.
- Do not recompute signals from a chart explicitly marked stale. Reject marked
  stale chart/spike feeds in the trade-spike monitor. Retain a visible cached
  chart warning. Remove the HTTP quant route's fabricated equity fallback.
- Frontend polls: deadlines include JSON decoding; reject HTTP/application
  errors; guard chart identity across symbol/timeframe/window/model/mode and
  protect several panel updates with request ownership. Track engine poll
  errors/age and invalidate pre-toggle polls.
- Realtime book: retain exact price levels before display binning, so removing
  one price does not erase its neighbors in the same bin. Validate numeric
  inputs; deduplicate/order aggregate trades and avoid older-bar rewinds.
  Distinguish Binance spot fallback from the primary futures stream.
- Bundle LightweightCharts with the UI instead of relying on a runtime CDN.
  Keep loading/error overlays above the chart canvases.
- Launcher: add `--ui-only` with no trading worker, no boot execution reset,
  and server-enforced disabled execution controls; scope worker locks to the
  ledger instead of HTTP port; clean up startup failures and join workers
  before closing their SQLite connection.
- Add terminal-specific install instructions, runtime dependencies, regression
  tests, and CI. Make the tape unit test use explicit local fixtures rather
  than depend on external/live data.

## VERIFIED in this environment

- `npm run terminal:build`: passed (TypeScript, CSS and production bundling).
- `npm run terminal:test:ui`: **17 passed**.
- `OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 .venv/bin/python -m pytest liquidation_terminal/tests -q`:
  **128 passed**.
- HTTP boundary tests use a fake execution store; no actual venue writes.
  Launcher tests cover UI-only isolation and startup-failure cleanup.
- Chromium smoke using an isolated UI-only ledger: desktop 1568×900 and mobile
  390×844 rendering; disabled Read-only switch; command dialog opens; chart
  canvases mount; no browser page errors in that run; no mobile horizontal
  page overflow. After the overlay correction, verified the loading overlay is
  the hit-tested top element above the canvases.
- No trading worker was started for the browser smoke. The preview command was:
  `python liquidation_terminal/start_live_terminal.py --ui-only --host 0.0.0.0 --port 3057 --no-browser --db-path .cache/terminal-preview.db`.

## UNVERIFIED-BY-AGENT / remaining work

- Live exchange data, MT5 connectivity, account identity, live fills, broker
  interlocks, and profitability. Outbound exchange endpoints are unavailable
  in this sandbox. A mounted chart is not evidence of live candle ingestion.
- The new CI workflow has not yet been observed passing remotely. Local Python
  tests used NumPy 2.2.6, pandas 2.3.3, PyArrow 19.0.1, torch 2.4.1 and
  scikit-learn 1.8.0; CI uses CPU torch and the declared dependency ranges.
- Some upstream engine functions have their own fallback caches. Full
  provenance/age propagation through every upstream fallback is unfinished.
  A fresh HTTP cache entry alone cannot prove fresh exchange observations.
- Request-ownership guards were improved for selected loaders, not proven
  exhaustively for every radar/settings/query transition.
- Existing PID-file locking still has stale-file/PID-reuse/concurrent-acquire
  limitations. It is not an OS advisory lock, distributed coordination, or
  protection against separate ledgers placing duplicate venue orders. Old
  processes must be stopped before deployment because the lock name changed.
- Full strategy risk-policy conformance, every-line engine/model review,
  order-reconciliation/idempotency, authenticated remote deployment, and
  adversarial/load/long-duration reconnect testing remain separate work.

## Operator acceptance before enabling any live worker

1. Stop previous terminal/worker processes and back up the ledger. Install and
   rebuild on the target host; run both test suites there.
2. Start UI-only against a separate ledger first. Verify actual exchange/MT5
   data and that missing/stale/error states are honest.
3. Have the authorized execution host review account identity, risk limits,
   pre-trade interlocks, duplicate-order reconciliation, and stop placement
   against the canonical desk policy. Passing these unit tests is not approval
   to enable real-money execution.

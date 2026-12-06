# Institutional on-chain research — evidence, not trade inference

Evidence review date: **2026-12-06**. Source of truth:
[`institutional_registry.json`](institutional_registry.json).

## Included and excluded

- **BlackRock / IBIT:** exact BTC address attributed by Arkham, **third-party
  only**. No issuer confirmation or cryptographic ownership proof obtained.
  Arkham's displayed transfer table was inconsistent across chains and was
  deliberately not ingested. Live chain data is requested separately from
  mempool.space. One address is not the entire ETF or BlackRock portfolio;
  ETF assets belong to the fund, not the manager's corporate treasury.
- **Binance:** exact BTC cold address from the official Binance Blog's
  2022-11-10 wallet disclosure. Documentary historical issuer disclosure is
  stronger than a third-party tag, but does not prove current control,
  complete reserves, liabilities, solvency or corporate accumulation.
- **Bitfinex:** exact BTC cold address from the issuer's GitHub wallet list,
  pinned to `83d06bdb5f5a2ce05d5ba2db5a426dd44c9f5128` (2022-12-12).
  Same custody/current-control caveats; no corporate trading inference.
- **BUIDL:** exact Ethereum contract from BlackRock's official token-address
  page. Reference only, **not a wallet**, and not monitored for transfers here.
- **Tesla / SpaceX:** an Arkham entity-cluster announcement was found; no exact
  independently supported address added. No invented cluster expansion.
- **Bitwise / BITB:** issuer retired the public address list in July 2025 in
  favor of independent proof-of-reserves. A historical wallet is not current
  ETF coverage; omitted from the active monitor.
- **Tether:** conflicting provider attribution; secondary report of ownership
  confirmation was insufficient to resolve it. Candidate omitted.

Original-source URLs, claim text, publisher, publication date (or explicit
unknown), review date and attribution tier accompany every included address.
No balances from research web pages are hardcoded as live observations.

## Monitor semantics

**Institutions** in the order-flow dock → select an address. Three BTC
addresses are monitorable; the BUIDL contract is reference-only.

- `GET /api/liq/institutions`: static, source-linked registry; no upstream call.
- `GET /api/liq/institutional-flows?id=<registry-id>`: read-only mempool.space
  Esplora address stats + recent transactions + chain tip. Unknown IDs and the
  contract return 400 before any network call. User URLs are not accepted.
- Confirmed balance and unconfirmed mempool delta are separate integer satoshi
  fields. Recent transaction net is outputs to address minus its spent UTXOs,
  **including fees**. Self-transfers and change are not purchases. Mixed-input
  economic ownership cannot be recovered from these address deltas.
- Inflow / outflow / self-transfer / mixed-input-transfer labels refer only to address UTXO movement.
  **All buy/sell conclusions are unknown.** Custody migrations, ETF creations,
  redemptions and exchange withdrawals are not automatically trades.
- Confirmation count and block timestamp shown; unconfirmed transactions may
  be replaced/dropped; no finality claim. Chain-tip lag >2h is degraded, even
  though a long Bitcoin block interval can be genuine.
- Provider-limited recent history (normally 25 confirmed plus mempool) is
  always marked incomplete, never a 24h/7d net-flow total. No pagination,
  durable archive, entity rollup or USD valuation. Requests are non-atomic;
  mempool/reorg activity can race between the three responses.
- Refresh every 60s only while panel is mounted; success cached 60s and failed
  probes cooled 15s. Failed refresh can retain a **stale, dated** prior success;
  an initial failure is HTTP 502, null balances/events, never zero activity.
- Strict address matching, finite integer money bounds, txid format, fee
  reconciliation, duplicate/unrelated transaction and history checks. This
  validates API shape/accounting, not chain consensus or address ownership.

## Acceptance boundary

Synthetic chain inputs exist only in `tests/browser/fixture_server.py` and
unit tests, explicitly marked **TEST FIXTURE**. The production launcher never
imports them. No orders, execution toggles, address signing or key access.

This runtime allows outbound GitHub/package hosts, **not mempool.space or
exchange APIs**. Actual monitor probes return HTTP 502 TLS EOF. The real UI
must therefore show unavailable, not a funded wallet, accumulated BTC, trade
signal, healthy live chart or completed live acceptance. An operator runtime
with permitted exchange/chain API connectivity is required for fresh data.
Do not disable TLS validation, tunnel or substitute fixture data to pass.

The quant-management improvement is a better evidence/research gate, not a
claimed alpha model. Without attributable current inputs and validated trade
semantics, the appropriate result is **no institutional buy/sell signal**.

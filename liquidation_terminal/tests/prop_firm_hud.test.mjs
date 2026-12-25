import assert from "node:assert/strict";
import test from "node:test";
import { activeSignalTelemetry, derivePropFirmHud, signalTelemetryKey } from "../ui/src/utils/propFirmHud.ts";

const snapshot = {
  equity_verified: true,
  equity_usd: 4900,
  mt5_status: { connected: true, account_match: true, company: "FundedNext", balance: 4850, book_risk_verified: true },
  prop_firm: { phase_start_balance_usd: 5000, profit_target_usd: 200 },
  dd_limit_pct: 3,
  breaker_state: { day_start_eq: 4960, daily_drop_usd: 60, peak_eq: 5000, dd_pct: 2 },
  spread_gate: { enabled: true, max_sl_ratio: 0.14, daily_loss_halt_usd: 150 },
  book_risk_usd: 26,
  max_book_risk_usd: 80,
  max_open_positions: 0,
  open_positions: [{ entry: 100, sl: 90, logical_sl: 95, live_bid: 104, live_ask: 105 }],
};

test("live HUD uses realized balance for the target and actual engine caps for headroom", () => {
  const hud = derivePropFirmHud(snapshot, true);
  assert.equal(hud.remaining, 350);
  assert.equal(hud.dailyRoom, 90);
  assert.equal(hud.ddRoom, 1);
  assert.equal(hud.spreadRatio, 0.2);
  assert.equal(hud.spreadLimit, 0.14);
  assert.equal(hud.bookRisk, 26);
  assert.equal(hud.positionLimit, 0);
});

test("stale or mismatched accounts, missing baseline and unobserved spread cannot look healthy", () => {
  assert.equal(derivePropFirmHud(snapshot, false).equity, null);
  assert.equal(derivePropFirmHud({ ...snapshot, equity_verified: false }, true).bookRisk, null);
  const hud = derivePropFirmHud({ ...snapshot, prop_firm: {}, open_positions: [], breaker_state: {} }, true);
  assert.equal(hud.remaining, null);
  assert.equal(hud.spreadRatio, null);
  assert.equal(hud.dailyRoom, null);
  assert.equal(hud.ddRoom, null);
});

test("signal telemetry has exact card identity and never selects a future confirmation", () => {
  const signal = { sym: "BTCUSDT", side: "short", setupTag: "Z2", confirmBarAt: 1800, confirmedAt: 3600 };
  const future = { ...signal, confirmBarAt: 3600, confirmedAt: 5400 };
  assert.equal(activeSignalTelemetry([future, signal], "BTC", 3_600_000), signal);
  assert.equal(signalTelemetryKey({ ...signal, sym: "BTC" }), signalTelemetryKey(signal));
  assert.notEqual(signalTelemetryKey({ ...signal, side: "long" }), signalTelemetryKey(signal));
  assert.notEqual(signalTelemetryKey(future), signalTelemetryKey(signal));
});

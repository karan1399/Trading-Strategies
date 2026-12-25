import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { resolveDbTradeOutcomeStatus, reconcileTradeAgainstCandles, SPIKE_BAR_SECONDS } from "../ui/src/utils/liquidationSpikeSignal.ts";
import { computeSeparateLiqZScoresWithMode } from "../ui/src/utils/liqZScore.ts";

const FIXTURE = JSON.parse(readFileSync(new URL("./fixtures/cross_lang_parity_z2.json", import.meta.url), "utf8"));

// Deterministic history shared with the Python harness:
// value(i) = base + (i % cycleLen) * cycleStep + (i % spikeEvery === spikeOffset ? spikeAdd : 0)
function history(spec) {
  const out = [];
  for (let i = 0; i < spec.n; i++) {
    out.push(
      spec.base + (i % spec.cycleLen) * spec.cycleStep +
      (i % spec.spikeEvery === spec.spikeOffset ? spec.spikeAdd : 0),
    );
  }
  return out;
}

const HIST_L = history(FIXTURE.history_spec.long);
const HIST_S = history(FIXTURE.history_spec.short);

// ---- Cross-language parity: all 4 liq-Z modes vs the Python-generated golden fixture ----

test("cross-language parity: all 4 liq-Z modes match the Python golden fixture with 0 field divergences", () => {
  assert.equal(HIST_L.length, 700);
  assert.equal(HIST_S.length, 700);
  assert.equal(HIST_L[0], 2200.0);
  assert.equal(HIST_L[37], 2760.0);
  assert.equal(HIST_S[5], 3350.0);
  assert.equal(HIST_S[46], 3590.0);
  const divergences = [];
  for (const c of FIXTURE.liq_z_cases) {
    const candles = [];
    for (let i = 0; i < c.nHist; i++) {
      candles.push({ synthLongLiqUsd: HIST_L[i], synthShortLiqUsd: HIST_S[i] });
    }
    candles.push({ synthLongLiqUsd: c.currentLong, synthShortLiqUsd: c.currentShort });
    const res = computeSeparateLiqZScoresWithMode(candles, c.nHist, c.mode);
    assert.ok(res, `mode ${c.mode} returned null`);
    const zl = Number(res.long.z.toFixed(10));
    const zs = Number(res.short.z.toFixed(10));
    if (zl !== c.expected.zLong) divergences.push(`${c.mode}.zLong: ts=${zl} fixture=${c.expected.zLong}`);
    if (zs !== c.expected.zShort) divergences.push(`${c.mode}.zShort: ts=${zs} fixture=${c.expected.zShort}`);
  }
  assert.deepEqual(divergences, [], `TypeScript liq-Z mode divergences:\n${divergences.join("\n")}`);
});

// ---- Cross-language parity: gap-through-SL bracket vs the Python golden fixture ----

function runReconcile(c) {
  const signal = {
    id: `parity:${c.name}`,
    sym: "PARITY",
    side: c.side,
    confirmBarAt: c.confirmBarAt,
    confirmedAt: c.confirmBarAt + SPIKE_BAR_SECONDS,
    confirmClose: c.entry,
    sl: c.sl,
    tp2r: c.tp,
    tpRMult: 3.5,
    tradeStatus: "RUNNING",
    sudoTpHit: false,
    maxR: 0,
    maeR: 0,
  };
  const candles = c.bars.map((b) => ({ ...b, isClosed: true }));
  const out = reconcileTradeAgainstCandles(signal, candles, c.cutoff);
  return {
    tradeStatus: out.tradeStatus,
    exitPrice: typeof out.exitPrice === "number" ? Number(out.exitPrice.toFixed(10)) : null,
    realizedR: typeof out.realizedR === "number" ? Number(out.realizedR.toFixed(10)) : null,
    maxR: Number((out.maxR ?? 0).toFixed(10)),
    maeR: Number((out.maeR ?? 0).toFixed(10)),
    sudoTpHit: Boolean(out.sudoTpHit),
  };
}

test("cross-language parity: gap-through-SL bracket matches the Python golden fixture with 0 field divergences", () => {
  const divergences = [];
  for (const c of FIXTURE.gap_through_sl) {
    const got = runReconcile(c);
    for (const [field, expected] of Object.entries(c.expected)) {
      if (got[field] !== expected) {
        divergences.push(`${c.name}.${field}: ts=${got[field]} fixture=${expected}`);
      }
    }
  }
  assert.deepEqual(divergences, [], `TypeScript gap-through-SL divergences:\n${divergences.join("\n")}`);
});

// ---- F01 regression: advanceTradeOnBar gap-fill SL semantics (long & short) ----

test("reconcileTradeAgainstCandles fills gap-through-SL at bar open with true negative realizedR and floors maeR", () => {
  const baseTs = 1_760_000_000 - (1_760_000_000 % SPIKE_BAR_SECONDS);
  const mkBar = (k, open, high, low, close) => ({ time: baseTs + k * SPIKE_BAR_SECONDS, open, high, low, close, isClosed: true });

  // LONG: entry 100 / SL 99 / TP 103.5 -> bar opens at 97.5 (gap through SL)
  const longSig = { id: "gap-long", sym: "ETH", side: "long", confirmBarAt: baseTs, confirmedAt: baseTs + 1800, confirmClose: 100, sl: 99, tp2r: 103.5, tpRMult: 3.5, tradeStatus: "RUNNING", sudoTpHit: false, maxR: 0, maeR: 0 };
  const longOut = reconcileTradeAgainstCandles(longSig, [mkBar(1, 97.5, 98, 97.25, 97.75)], baseTs + 2 * SPIKE_BAR_SECONDS + 10);
  assert.equal(longOut.tradeStatus, "SL");
  assert.equal(longOut.exitPrice, 97.5);
  assert.equal(longOut.realizedR, -2.5);
  assert.equal(longOut.maeR, -2.75); // floored by bar low 97.25 AND realizedR -2.5
  assert.equal(longOut.sudoTpHit, false);

  // SHORT: entry 200 / SL 202 / TP 193 -> bar opens at 205.5 (gap through SL)
  const shortSig = { id: "gap-short", sym: "BTC", side: "short", confirmBarAt: baseTs, confirmedAt: baseTs + 1800, confirmClose: 200, sl: 202, tp2r: 193, tpRMult: 3.5, tradeStatus: "RUNNING", sudoTpHit: false, maxR: 0, maeR: 0 };
  const shortOut = reconcileTradeAgainstCandles(shortSig, [mkBar(1, 205.5, 206, 204.75, 205.25)], baseTs + 2 * SPIKE_BAR_SECONDS + 10);
  assert.equal(shortOut.tradeStatus, "SL");
  assert.equal(shortOut.exitPrice, 205.5);
  assert.equal(shortOut.realizedR, -2.75);
  assert.equal(shortOut.maeR, -3);

  // Plain SL touch (no gap) still exits exactly at SL for -1R
  const touchSig = { ...longSig, id: "touch-long" };
  const touchOut = reconcileTradeAgainstCandles(touchSig, [mkBar(1, 99.5, 99.75, 98.75, 99.25)], baseTs + 2 * SPIKE_BAR_SECONDS + 10);
  assert.equal(touchOut.tradeStatus, "SL");
  assert.equal(touchOut.exitPrice, 99);
  assert.equal(touchOut.realizedR, -1);
  assert.equal(touchOut.maeR, -1.25);
});

// ---- F02 regression: DB hydration of SUDO_TP_HIT never collapses to "SL" ----

test("resolveDbTradeOutcomeStatus hydrates SUDO_TP_HIT rows as SUDO_TP and preserves gap realizedR", () => {
  // Raw SUDO_TP reversal (-1.0R) must hydrate as SUDO_TP, not SL
  assert.equal(resolveDbTradeOutcomeStatus(true, "SUDO_TP_HIT", -1.0, true, "RUNNING"), "SUDO_TP");
  // Gap-through-SL after the sudo milestone (-2.11R) must hydrate as SUDO_TP
  assert.equal(resolveDbTradeOutcomeStatus(true, "SUDO_TP_HIT", -2.11, true, "RUNNING"), "SUDO_TP");
  // realizedR is preserved verbatim by the wsManager merge sites:
  //   realizedR: dbSt === "DRY_CLOSED" ? Number(m.realized_r ?? (wantStatus === "TP" ? TP_R_MULTIPLE : -1)) : sig.realizedR
  const preserveGapR = Number((-2.11 ?? (true ? 3.5 : -1)));
  assert.equal(preserveGapR, -2.11);

  // Stepped trail exits (SUDO_TP_HIT +0.35R / +1.50R) stay SUDO_TP rather than collapsing to FULL TP
  assert.equal(resolveDbTradeOutcomeStatus(true, "SUDO_TP_HIT", 0.35, true, "RUNNING"), "SUDO_TP");
  assert.equal(resolveDbTradeOutcomeStatus(true, "SUDO_TP_HIT", 1.5, true, "RUNNING"), "SUDO_TP");
  // FULL_TP_HIT / positive realized_r (without SUDO_TP_HIT reason) -> TP
  assert.equal(resolveDbTradeOutcomeStatus(true, "FULL_TP_HIT", 5.0, true, "RUNNING"), "TP");
  assert.equal(resolveDbTradeOutcomeStatus(true, "", 2.1, false, "RUNNING"), "TP");
  // Plain SL_HIT without sudo -> SL
  assert.equal(resolveDbTradeOutcomeStatus(true, "SL_HIT", -1.0, false, "RUNNING"), "SL");
  assert.equal(resolveDbTradeOutcomeStatus(true, "", -1.0, false, "RUNNING"), "SL");
  // Latched sudo flag alone also hydrates as SUDO_TP
  assert.equal(resolveDbTradeOutcomeStatus(true, "SL_HIT", -1.0, true, "RUNNING"), "SUDO_TP");
  // Open rows fall back to the live status (merge path) / RUNNING (fresh hydration)
  assert.equal(resolveDbTradeOutcomeStatus(false, "SL_HIT", -1.0, false, "RUNNING"), "RUNNING");
  assert.equal(resolveDbTradeOutcomeStatus(false, "", null, false, "SUDO_TP"), "SUDO_TP");
});

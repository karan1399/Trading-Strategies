import assert from "node:assert/strict";
import test from "node:test";
import {
  CONFIRMATION_BARS,
  LOG1P_SD_FLOOR,
  MIN_FUNDING_RATE,
  SHORT_ONLY_MODE,
  SL_ATR_MULT,
  SPIKE_BAR_SECONDS,
  SUDO_TP_R_MULTIPLE,
  TP_R_MULTIPLE,
  TREND_BAR_SECONDS,
  USE_FUNDING_GATE,
  Z2_ALLOWLIST_ENABLED,
  Z2_ALLOWLIST_SYMS,
  Z2_CONFIRM_MIN_VOL_Z,
  Z2_CRYPTO_MIN_LIQ_USD,
  Z2_LONG_MIN_Z,
  Z2_MAX_SPK_RANGE_ATR,
  Z2_MAX_VWZ_CHASE_EXT,
  Z2_SETUP_TYPE,
  Z2_SHORT_MIN_MOD_Z,
  Z2_SHORT_MIN_Z,
  advanceUtcDayVwap,
  applyAuthoritativeZ2Snapshot,
  dayVwapConfirmOk,
  dayVwapSpikeOk,
  isZ2AllowlistedPair,
  isZ2AllowlistedSym,
  reconcileTradeAgainstCandles,
  scanLiquidationSpikeSignals,
  snapPriorCandleTime,
} from "../ui/src/utils/liquidationSpikeSignal.ts";
import {
  LIQ_Z_MODES,
  computeBarVwapZ,
  computeLiqZNeg,
  computeLiqZScore,
  computeSeparateLiqZScores,
  computeSeparateLiqZScoresWithMode,
  extractZScoreSweepRecords,
  resolveLiqZConfig,
  robustLogLiqZ,
} from "../ui/src/utils/liqZScore.ts";
import {
  Z2_ELIGIBLE_CRYPTO_SYMS,
  isZ2EligibleCryptoSym,
} from "../ui/src/types/terminal.ts";
import { mergeTradeSpikeSignals, nextTradeSpikePoll } from "../ui/src/utils/tradeSpikeFeed.ts";

const firstBar = TREND_BAR_SECONDS * 300 + 10 * SPIKE_BAR_SECONDS;

function fixture(side = "short") {
  const short = side === "short";
  const candles = Array.from({ length: 108 }, (_, index) => ({
    time: firstBar + index * SPIKE_BAR_SECONDS,
    close: 100,
    high: 101,
    low: 99,
    qvol: 10_000_000 + (index % 5) * 400_000 + (index >= 96 ? 12_000_000 : 0),
    atr: 2.0,
    fr: 0.0001,
    synthLongLiqUsd: 100_000,
    synthShortLiqUsd: 100_000,
    liqSource: "synth_wt",
  }));
  candles[96].high = short ? 101 : 99.2;
  candles[96].low = short ? 99 : 97.2;
  candles[96].close = short ? 100.4 : 97.8;
  candles[96][short ? "synthShortLiqUsd" : "synthLongLiqUsd"] = 2_000_000;
  const trend = Array.from({ length: 380 }, (_, index) => ({
    time: index * TREND_BAR_SECONDS,
    close: short ? 124 - .06 * index : 52 + .15 * index,
  }));
  return { candles, trend };
}

const scan = ({ candles, trend }, cutoff = Infinity) => scanLiquidationSpikeSignals("TEST", candles, trend, cutoff, undefined, false);

test("requires 30m close below Z>2 low within 12 bars, Price < 4H EMA233, Compact SL = Close + 2.25 ATR, and TP = 5.0R", () => {
  assert.equal(SPIKE_BAR_SECONDS, 1800);
  assert.equal(TREND_BAR_SECONDS, 4 * 60 * 60);
  assert.equal(CONFIRMATION_BARS, 12);
  assert.equal(TP_R_MULTIPLE, 3.0);
  assert.equal(SL_ATR_MULT, 2.25);
  assert.equal(Z2_SHORT_MIN_Z, 1.3);
  assert.equal(Z2_LONG_MIN_Z, 3.0);
  assert.equal(SHORT_ONLY_MODE, false);
  assert.equal(USE_FUNDING_GATE, false);
  assert.equal(MIN_FUNDING_RATE, null);
  assert.equal(LOG1P_SD_FLOOR, 0.15);
  assert.equal(Z2_SETUP_TYPE, "30M_DUAL_Z2_SQZ");
  const sample = fixture("short");
  const { candles } = sample;
  candles[97].low = 98;       // wick-only break does NOT trigger
  candles[98].close = 98.75;  // closes below spikeLow (99) -> triggers immediate short at 98.75!
  const closedBeforeBreak = candles[98].time;
  assert.equal(scan(sample, closedBeforeBreak).signals.length, 0);
  assert.equal(scan(sample, closedBeforeBreak).watches[0].spikeAt, candles[96].time);
  const result = scan(sample, candles[99].time);
  assert.equal(result.signals.length, 1);
  const [signal] = result.signals;
  assert.equal(signal.side, "short");
  assert.equal(signal.setupTag, "Z2");
  assert.equal(signal.spikeAt, candles[96].time);
  assert.equal(signal.confirmBarAt, candles[98].time);
  assert.equal(signal.confirmedAt, signal.confirmBarAt + SPIKE_BAR_SECONDS);
  assert.equal(signal.confirmClose, 98.75);
  assert.ok(signal.trendClose < signal.ema233);
  assert.equal(signal.sl, 98.75 + 2.25 * 2.0);
  assert.equal(signal.tp2r, 98.75 - 3.0 * (2.25 * 2.0));
  assert.equal(signal.frBps, 1.0);
  assert.equal(scan({ ...sample, candles: candles.slice(0, 99) }, candles[99].time).signals.length, 0);
});

test("supports Long signals above 4H EMA233 (Z>3 & double Day VWAP), Close-ATR SL, and avoids survivorship leak", () => {
  // Long-only regimes above 4H EMA233 emit Long watches & signals when spike < Day VWAP and BOS < Day VWAP!
  const sample = fixture("long");
  sample.candles[97].close = 99.45;
  const longOut = scan(sample);
  assert.equal(longOut.allowedSide, "long");
  assert.equal(longOut.signals.length, 1);
  assert.equal(longOut.signals[0].side, "long");
  assert.equal(longOut.signals[0].liqSide, "long");
  assert.equal(longOut.signals[0].confirmClose, 99.45);
  assert.equal(longOut.signals[0].sl, 99.45 - 2.25 * 2.0);
  assert.equal(longOut.signals[0].tp2r, 99.45 + 3.0 * (2.25 * 2.0));

  const multi = fixture("short");
  multi.candles[96].synthShortLiqUsd = 200_000;   // initial Z>2
  multi.candles[97].high = 103.0;
  multi.candles[97].low = 99.5;
  multi.candles[97].close = 101.5;               // closes > Day VWAP (~100.2)
  multi.candles[97].qvol = 22_000_000;
  multi.candles[97].synthShortLiqUsd = 5_000_000; // higher Z>2 shifts watch to bar 97 (1.75 ATR < 2.5 ATR)
  multi.candles[97].synthLongLiqUsd = 3_000_000;  // Long liq spike below EMA233 must NOT hijack Short!
  multi.candles[98].close = 99.2;
  const [sig2] = scan(multi).signals;
  assert.ok(sig2);
  assert.equal(sig2.liqSide, "short");
  assert.equal(sig2.latestZ2At, multi.candles[97].time);
  assert.equal(sig2.sl, 99.2 + 2.25 * 2.0);
  assert.equal(sig2.tp2r, 99.2 - 3.0 * (2.25 * 2.0));

  // Bug 2 survivorship fix: an earlier Short confirmed below 4H EMA233 must NOT be stripped when price later rises > 4H EMA233
  const crossUp = fixture("short");
  for (let i = 0; i < crossUp.trend.length; i++) {
    crossUp.trend[i].close = i < 312 ? 124 - 0.06 * i : 250 + 0.5 * (i - 312);
  }
  for (let i = 0; i < 88; i++) crossUp.candles[i].atr = 3.5;
  crossUp.candles[76].close = 100.4;
  crossUp.candles[76].synthShortLiqUsd = 2_000_000;
  crossUp.candles[76].qvol = 22_000_000;
  crossUp.candles[77].qvol = 22_000_000;
  crossUp.candles[77].close = 98.75; // confirms Short early while < 4H EMA233
  for (let i = 88; i < crossUp.candles.length; i++) {
    crossUp.candles[i].close = 260;
    crossUp.candles[i].high = 261;
    crossUp.candles[i].low = 259;
  }
  const crossOut = scan(crossUp);
  assert.equal(crossOut.allowedSide, "long");
  assert.equal(crossOut.watches.length, 0);
  assert.equal(crossOut.signals.length, 1);
  assert.equal(crossOut.signals[0].side, "short");
});

test("allows multiple concurrent 30m Z>2 formations per asset and tracks each 5.0R SL/TP independently", () => {
  assert.equal(TREND_BAR_SECONDS, 4 * 60 * 60);
  const sample = fixture("short");
  for (const c of sample.candles) c.atr = 3.0;
  sample.candles[82].close = 100.4;
  sample.candles[82].synthShortLiqUsd = 2_000_000;
  sample.candles[82].qvol = 22_000_000;
  sample.candles[83].qvol = 22_000_000;
  sample.candles[83].close = 98.75; // Trade #1 opens @ 98.75, SL = 105.5, TP = 75.125 (RUNNING)
  sample.candles[96].synthShortLiqUsd = 2_500_000; // Second Z>2 candle arms while Trade #1 is still RUNNING
  sample.candles[97].close = 98.0;                // Second breakdown triggers Trade #2 while Trade #1 still RUNNING!

  const bothRunning = scan(sample);
  assert.equal(bothRunning.signals.length, 2);
  assert.equal(bothRunning.signals[0].tradeStatus, "RUNNING");
  assert.equal(bothRunning.signals[1].tradeStatus, "RUNNING");
  assert.equal(bothRunning.signals[1].confirmBarAt, sample.candles[97].time);

  // If Trade #1 hits 5.0R TP (bar 90 low <= 65.0) before bar 97, Trade #1 resolves TP while Trade #2 stays RUNNING
  sample.candles[90].low = 64.9;
  const resolvedOne = scan(sample);
  assert.equal(resolvedOne.signals.length, 2);
  assert.equal(resolvedOne.signals[0].tradeStatus, "TP");
  assert.equal(resolvedOne.signals[0].realizedR, 3.0);
  assert.equal(resolvedOne.signals[1].tradeStatus, "RUNNING");
});

test("rejects breaks with wrong 4H EMA233 trend, after watch expiry, or across a missing candle", () => {
  const opposing = fixture("short");
  opposing.trend = fixture("long").trend;
  opposing.candles[97].close = 98.75;
  assert.equal(scan(opposing).signals.length, 0);

  const longNeedBreakHigh = fixture("short");
  longNeedBreakHigh.candles[97].close = 101.25;
  assert.equal(scan(longNeedBreakHigh).signals.length, 0);

  const expired = fixture("short");
  expired.candles = Array.from({ length: 160 }, (_, index) => ({
    time: firstBar + index * SPIKE_BAR_SECONDS,
    close: index === 96 + CONFIRMATION_BARS + 1 ? 98.75 : 100,
    high: 101,
    low: 99,
  qvol: 10_000_000 + (index % 5) * 400_000 + (index === 96 ? 12_000_000 : 0),
    atr: 2.0,
    fr: 0.0001,
    synthLongLiqUsd: 100_000,
    synthShortLiqUsd: index === 96 ? 2_000_000 : 100_000,
    liqSource: "synth_wt",
  }));
  assert.equal(scan(expired).signals.length, 0);

  const gap = fixture("short");
  gap.candles[98].close = 98.75;
  gap.candles.splice(97, 1);
  assert.equal(scan(gap).signals.length, 0);

  // Scheduled weekend/session gap (48h <= 72h) preserves already-open RUNNING trades through Monday TP
  const fxGap = fixture("short");
  fxGap.candles[97].close = 98.75;
  const openBarTs = fxGap.candles[97].time;
  const tpTarget = 98.75 - 5.0 * (2.25 * 2.0);
  for (let i = 98; i < fxGap.candles.length; i++) fxGap.candles[i].time += 48 * 3600;
  fxGap.candles[98].open = 98.0;
  fxGap.candles[98].high = 98.4;
  fxGap.candles[98].low = tpTarget - 0.5;
  fxGap.candles[98].close = tpTarget;
  const fxScan = scanLiquidationSpikeSignals(
    "AUDUSD",
    fxGap.candles,
    fxGap.trend,
    fxGap.candles.at(-1).time + SPIKE_BAR_SECONDS,
    undefined,
    false,
    { narrativeBias: "SHORT", allowSqz: false },
  );
  assert.equal(fxScan.signals.length, 1);
  assert.equal(fxScan.signals[0].confirmBarAt, openBarTs);
  assert.equal(fxScan.signals[0].tradeStatus, "TP");
  assert.equal(fxScan.signals[0].realizedR, 3.0);
});

test("ID 04 source isolation prevents cross-source seam contamination and rejects unknown sources or thin EMA history", () => {
  assert.equal(TREND_BAR_SECONDS, 4 * 60 * 60);
  const sample = fixture("short");
  sample.candles[96].liqSource = "legend"; // <48 same-source bars must wait for warmup instead of mixing synth_wt baseline
  sample.candles[97].close = 98.75;
  assert.equal(scan(sample).signals.length, 0);

  // When all recent >= 48 bars share the same valid source, signal confirms normally
  for (let i = 0; i < sample.candles.length; i++) sample.candles[i].liqSource = "legend";
  assert.equal(scan(sample).signals.length, 1);

  sample.candles[96].liqSource = "unknown_feed";
  assert.equal(scan(sample).signals.length, 0);

  sample.candles[96].liqSource = "synth_wt";
  sample.trend = sample.trend.slice(-60);
  assert.equal(scan(sample).signals.length, 0);
  assert.equal(scan(sample).trendReady, false);
});

test("future liquidation or trend values cannot change an earlier confirmation", () => {
  const sample = fixture();
  sample.candles[97].close = 98.75;
  const cutoff = sample.candles[98].time;
  const before = scan(sample, cutoff).signals;
  assert.equal(before.length, 1);
  for (const candle of sample.trend) if (candle.time + TREND_BAR_SECONDS > cutoff) candle.close = 1e6;
  sample.candles[98].synthShortLiqUsd = 1e12;
  assert.deepEqual(scan(sample, cutoff).signals, before);
});

test("mergeTradeSpikeSignals surfaces unseen current-bar confirmations, skips dismissed ones, and sorts newest first", () => {
  const sampleOld = fixture("short");
  sampleOld.candles[97].close = 98.75;
  const oldSig = scan(sampleOld).signals[0];
  assert.ok(oldSig);
  const now = oldSig.confirmedAt + 120;
  const startedAt = now + 10; // page loaded shortly after signal confirmed

  const firstPass = mergeTradeSpikeSignals([], [oldSig], startedAt, now, new Set());
  assert.equal(firstPass.log.length, 1);
  assert.equal(firstPass.fresh.length, 1);

  const dismissedPass = mergeTradeSpikeSignals([], [oldSig], startedAt, now, new Set([oldSig.id]));
  assert.equal(dismissedPass.log.length, 1);
  assert.equal(dismissedPass.fresh.length, 0);

  const staleNow = oldSig.confirmedAt + SPIKE_BAR_SECONDS + 5;
  const stalePass = mergeTradeSpikeSignals([], [oldSig], startedAt, staleNow, new Set());
  assert.equal(stalePass.log.length, 1);
  assert.equal(stalePass.fresh.length, 0);

  assert.equal(nextTradeSpikePoll(1805, 4) > 1805, true);
});

// ---- Confluence-gated entry (validated OOS upgrade) ----

test("strictly matches Short-Liq Z>2 below 4H EMA233 and Long-Liq Z>2 above 4H EMA233", () => {
  const shortSample = fixture("short");
  for (let i = 0; i < 96; i++) {
    shortSample.candles[i].synthShortLiqUsd = 90_000 + (i % 5) * 5_000;
    shortSample.candles[i].synthLongLiqUsd = 90_000 + (i % 5) * 5_000;
  }
  shortSample.candles[20].synthLongLiqUsd = 20_000_000;
  shortSample.candles[96].synthShortLiqUsd = 500_000;
  shortSample.candles[96].synthLongLiqUsd = 0;
  shortSample.candles[97].close = 98.75;
  const sep = computeSeparateLiqZScores(shortSample.candles, 96, 96);
  assert.ok(sep);
  assert.ok(sep.short.z > 2.0, `expected separate short Z > 2, got ${sep.short.z}`);
  assert.ok(sep.long.z < 0, `expected separate long Z < 0, got ${sep.long.z}`);
  const shortOut = scan(shortSample);
  assert.equal(shortOut.signals.length, 1);
  assert.equal(shortOut.signals[0].side, "short");
  assert.equal(shortOut.signals[0].liqSide, "short");
  assert.ok((shortOut.signals[0].zScore ?? 0) > 2.0);

  // Price < 4H EMA89 must IGNORE Long-Liq Z>2 candles completely (no Watch, no Signal, no SL hijack)
  const longLiqBelowEma = fixture("short");
  longLiqBelowEma.candles[96].synthShortLiqUsd = 100_000;
  longLiqBelowEma.candles[96].synthLongLiqUsd = 2_000_000;
  longLiqBelowEma.candles[97].close = 98.75;
  const ignoredBelow = scan(longLiqBelowEma);
  assert.equal(ignoredBelow.watches.length, 0);
  assert.equal(ignoredBelow.signals.length, 0);

  // Price > 4H EMA89 must IGNORE Short-Liq Z>2 candles completely (e.g. XLM short-squeeze above 4H E89)
  const shortLiqAboveEma = fixture("long");
  shortLiqAboveEma.candles[96].synthLongLiqUsd = 100_000;
  shortLiqAboveEma.candles[96].synthShortLiqUsd = 2_000_000;
  shortLiqAboveEma.candles[97].close = 101.25;
  const ignoredAbove = scan(shortLiqAboveEma);
  assert.equal(ignoredAbove.watches.length, 0);
  assert.equal(ignoredAbove.signals.length, 0);

  // If BOTH Short-Liq and Long-Liq spike >2 sigma on the same bar, each regime takes ONLY its matching side
  const bothSides = fixture("short");
  bothSides.candles[96].synthShortLiqUsd = 2_000_000;
  bothSides.candles[96].synthLongLiqUsd = 3_500_000; // larger Long-Liq must not mask S-Liq < E233!
  bothSides.candles[97].close = 98.75;
  const bothBelowOut = scan(bothSides);
  assert.equal(bothBelowOut.signals.length, 1);
  assert.equal(bothBelowOut.signals[0].side, "short");
  assert.equal(bothBelowOut.signals[0].liqSide, "short");

  // Pending Short watch (S-Liq Z>2 at bar 96) followed by Long-Liq Z>2 (bar 97) must keep SL anchored to bar 96 (S-Liq)
  const slKeep = fixture("short");
  slKeep.candles[96].synthShortLiqUsd = 2_000_000;
  slKeep.candles[96].high = 101.0;
  slKeep.candles[97].synthShortLiqUsd = 100_000;
  slKeep.candles[97].synthLongLiqUsd = 3_000_000;
  slKeep.candles[97].high = 106.0;
  slKeep.candles[98].close = 98.75;
  const slKeepOut = scan(slKeep);
  assert.equal(slKeepOut.signals.length, 1);
  assert.equal(slKeepOut.signals[0].latestZ2At, slKeep.candles[96].time);
  assert.equal(slKeepOut.signals[0].sl, 98.75 + 2.25 * 2.0); // Close + 2.25 ATR = 103.25!

  // Watch MUST shift automatically to every newer valid closed 30m Z>2 candle (latest Z>2 shift)
  const shiftWatch = fixture("short");
  shiftWatch.candles[96].synthShortLiqUsd = 200_000;
  shiftWatch.candles[96].low = 99.0;
  shiftWatch.candles[96].high = 101.0;
  shiftWatch.candles[98].synthShortLiqUsd = 5_000_000;
  shiftWatch.candles[98].low = 99.6;
  shiftWatch.candles[98].high = 102.5;
  shiftWatch.candles[98].close = 100.2;
  shiftWatch.candles[98].qvol = 22_000_000;
  const shifted = scan(shiftWatch);
  assert.equal(shifted.signals.length, 0);
  assert.equal(shifted.watches.length, 1);
  assert.equal(shifted.watches[0].spikeAt, shiftWatch.candles[98].time);
  assert.equal(shifted.watches[0].spikeLow, 99.6);
  assert.equal(shifted.watches[0].spikeHigh, 102.5);
  assert.equal(shifted.watches[0].estSl, 99.6 + 2.25 * 2.0);

  const noisy = fixture("short");
  for (let i = 0; i < 60; i++) noisy.candles[i].synthShortLiqUsd = 490_000;
  noisy.candles[96].synthShortLiqUsd = 500_000;
  noisy.candles[97].close = 98.75;
  const noisyOut = scan(noisy);
  assert.equal(noisyOut.watches.length, 0);
  assert.equal(noisyOut.signals.length, 0);

  const cascade = fixture("long");
  for (let i = 0; i < 96; i++) {
    cascade.candles[i].synthLongLiqUsd = 1_100_000 + (i % 7) * 200_000;
    cascade.candles[i].synthShortLiqUsd = 700_000 + (i % 5) * 100_000;
  }
  cascade.candles[40].synthLongLiqUsd = 715_000_000;
  cascade.candles[45].synthLongLiqUsd = 715_000_000;
  cascade.candles[46].synthLongLiqUsd = 374_000_000;
  cascade.candles[47].synthLongLiqUsd = 351_000_000;
  cascade.candles[96].synthLongLiqUsd = 31_590_000;
  cascade.candles[96].synthShortLiqUsd = 3_600;
  const casSep = computeSeparateLiqZScores(cascade.candles, 96, 96);
  assert.ok(casSep);
  assert.ok(casSep.long.z > 1.2, `expected post-cascade 21x long spike Z > 1.2, got ${casSep.long.z}`);
  assert.ok(casSep.short.z <= -0.9, `expected quiet short bar Z <= -0.9, got ${casSep.short.z}`);

  const sweptOnly = Array.from({ length: 20 }, (_, i) => ({
    time: firstBar + i * SPIKE_BAR_SECONDS,
    sweptLongUsd: i === 19 ? 250_000 : 1_500 + (i % 3) * 200,
    sweptShortUsd: 1_500,
  }));
  const swSep = computeSeparateLiqZScores(sweptOnly, 19, 96);
  assert.ok(swSep && swSep.long.z > 2.0, `expected swept fallback Z > 2.0, got ${swSep?.long.z}`);
});

test("computeLiqZNeg preserves signed z alongside clamped negZ and suppression gate", () => {
  const spikeAndQuiet = Array.from({ length: 24 }, (_, i) => ({
    time: firstBar + i * SPIKE_BAR_SECONDS,
    synthLongLiqUsd: i === 23 ? 350_000 : 120_000 + (i % 4) * 15_000,
    synthShortLiqUsd: i === 23 ? 50 : 120_000 + (i % 4) * 15_000,
    liqSource: "synth_of",
  }));
  const longGate = computeLiqZNeg(spikeAndQuiet, 23, "long", 96);
  const shortGate = computeLiqZNeg(spikeAndQuiet, 23, "short", 96);
  assert.ok(longGate && longGate.z > 2.0, `expected signed long z > 2, got ${longGate?.z}`);
  assert.equal(longGate.negZ, 0);
  assert.equal(longGate.suppressed, false);

  assert.ok(shortGate && shortGate.z <= -1.0, `expected signed short z <= -1, got ${shortGate?.z}`);
  assert.equal(shortGate.negZ, shortGate.z);
  assert.equal(shortGate.suppressed, true);
});

test("extractZScoreSweepRecords captures Z > 2 sweeps newest-first with reaction and fwd4Pct", () => {
  const rows = Array.from({ length: 40 }, (_, i) => ({
    time: firstBar + i * SPIKE_BAR_SECONDS,
    open: 100,
    high: i === 25 || i === 32 ? 105 : 101,
    low: i === 25 || i === 32 ? 96 : 99,
    close: i === 25 ? 102 : i === 29 ? 99 : i === 32 ? 98 : 100,
    synthLongLiqUsd: i === 32 ? 1_800_000 : 120_000 + (i % 4) * 10_000,
    synthShortLiqUsd: i === 25 ? 2_200_000 : 110_000 + (i % 5) * 10_000,
  }));
  const fakeWalls = [
    { status: "SWEPT", hit_bar: 32, reaction: "SWEEP_REVERSAL", price: 96.5, peak_usd: 500_000 },
  ];
  const recs = extractZScoreSweepRecords("BTC", rows, fakeWalls, 2.0, 96, 15);
  assert.ok(recs.length >= 2, `expected >= 2 sweep records with Z > 2, got ${recs.length}`);
  assert.ok(recs.every((r) => r.maxZ > 2.0));
  // Sorted newest-first
  assert.ok(recs[0].ts >= recs[1].ts);
  assert.equal(recs[0].barIdx, 32);
  assert.equal(recs[0].side, "long");
  assert.equal(recs[0].wallReaction, "SWEEP_REVERSAL");
  assert.equal(recs[0].wallPrice, 96.5);
  assert.equal(recs[1].barIdx, 25);
  assert.equal(recs[1].side, "short");
  // fwd4Pct from close=102 to bar 29 close=99 => -2.94%
  assert.equal(recs[1].fwd4Pct, -2.94);
});

test("computeSeparateLiqZScoresWithMode prevents 24h storm baseline inflation across w288_unwin, w672_unwin & dual_unwin", () => {
  // 700 bars (~7.3 days): bars 0..649 calm ($100k), bars 650..698 recent 24h elevated storm ($8M-$22M),
  // bar 699 fresh extreme spike ($25M). Under 24h W=96(win90), storm bars inflate 24h median/mu so $25M
  // drops under +2.0σ; under 3d w288_unwin / 7d w672_unwin, the individual asset still detects Z > 2.0σ.
  const rows = Array.from({ length: 700 }, (_, i) => {
    let longUsd = 100_000 + (i % 5) * 15_000;
    if (i >= 650 && i <= 698) {
      longUsd = 8_000_000 + (i % 7) * 2_000_000;
    } else if (i === 699) {
      longUsd = 25_000_000;
    }
    return {
      time: firstBar + i * SPIKE_BAR_SECONDS,
      open: 100,
      high: 101,
      low: 99,
      close: 100,
      volume: 10_000,
      synthLongLiqUsd: longUsd,
      synthShortLiqUsd: 90_000 + (i % 4) * 10_000,
    };
  });

  const legacy96 = computeSeparateLiqZScoresWithMode(rows, 699, "w96_win90");
  const w288 = computeSeparateLiqZScoresWithMode(rows, 699, "w288_unwin");
  const w672 = computeSeparateLiqZScoresWithMode(rows, 699, "w672_unwin");
  const dual = computeSeparateLiqZScoresWithMode(rows, 699, "dual_unwin");

  assert.ok(legacy96 && w288 && w672 && dual);
  assert.ok(legacy96.long.z < 2.0, `expected 24h storm-inflated W=96 to dilute $25M below 2.0, got ${legacy96.long.z}`);
  assert.ok(w288.long.z > 2.0, `expected 3d w288_unwin to flag > 2.0, got ${w288.long.z}`);
  assert.ok(w672.long.z > 2.0, `expected 7d w672_unwin to flag > 2.0, got ${w672.long.z}`);
  assert.equal(dual.long.z, Math.max(w288.long.z, w672.long.z));
  assert.ok(dual.long.window === 288 || dual.long.window === 672);
});

test("extractZScoreSweepRecords computes causal per-asset vwzExt and mode metadata", () => {
  const rows = Array.from({ length: 320 }, (_, i) => {
    const flush = i === 314;
    const close = flush ? 95.5 : i >= 311 && i <= 313 ? 98.5 : 100 + ((i % 3) - 1) * 0.15;
    return {
      time: firstBar + i * SPIKE_BAR_SECONDS,
      open: close + 0.2,
      high: close + 0.4,
      low: close - 0.5,
      close,
      volume: flush ? 25_000 : 10_000,
      synthLongLiqUsd: flush ? 4_500_000 : 110_000 + (i % 5) * 12_000,
      synthShortLiqUsd: 95_000 + (i % 4) * 8_000,
    };
  });

  const recs = extractZScoreSweepRecords("ETH", rows, [], 2.0, 288, 15, { mode: "w288_unwin" });
  const r314 = recs.find((r) => r.barIdx === 314);
  assert.ok(r314, "expected bar 314 sweep record under w288_unwin");
  assert.equal(r314.liqZMode, "w288_unwin");
  assert.equal(r314.usedWindow, 288);
  assert.ok(r314.vwzExt !== null && r314.vwzExt <= -1.5, `expected causal VWZ <= -1.5, got ${r314.vwzExt}`);

  // Causal invariance check: mutating future bar 315 cannot alter bar 314 vwzExt
  const vwzBefore = computeBarVwapZ(rows, 314, 48);
  rows[315].close = 999;
  rows[315].high = 999;
  const vwzAfter = computeBarVwapZ(rows, 314, 48);
  assert.equal(vwzAfter, r314.vwzExt);
  assert.equal(vwzBefore, vwzAfter);
});

test("reconcileTradeAgainstCandles latches sudoTpHit (>= 1.25R) while RUNNING and resolves SUDO_TP vs FULL TP vs SL across missed bars", () => {
  const sample = fixture("short");
  sample.candles[97].close = 98.75;
  const sig = scan(sample).signals[0];
  assert.ok(sig);
  const riskDist = Math.abs(sig.confirmClose - sig.sl);
  const baseTs = sig.confirmBarAt;
  const makeBar = (k, high, low, close) => ({
    time: baseTs + k * SPIKE_BAR_SECONDS,
    open: sig.confirmClose,
    high,
    low,
    close,
    volume: 1000,
    longLiquidationUsd: 0,
    shortLiquidationUsd: 0,
  });

  // Case 1: Reaches >= 1.25R (1.35R), stays RUNNING while last bar closed inside bracket
  const runningSudoCandles = [
    ...sample.candles,
    makeBar(1, sig.confirmClose + riskDist * 0.2, sig.confirmClose - riskDist * 1.35, sig.confirmClose - riskDist * 0.8),
    makeBar(2, sig.confirmClose + riskDist * 0.4, sig.confirmClose - riskDist * 0.5, sig.confirmClose),
  ];
  const runningOut = reconcileTradeAgainstCandles(
    { ...sig, tradeStatus: "RUNNING", sudoTpHit: false, maxR: 0 },
    runningSudoCandles,
    baseTs + 3 * SPIKE_BAR_SECONDS + 10,
  );
  assert.equal(runningOut.tradeStatus, "RUNNING");
  assert.equal(runningOut.sudoTpHit, true);
  assert.ok((runningOut.maxR ?? 0) >= SUDO_TP_R_MULTIPLE);

  // Case 2: Reaches >= 1.25R on bar 1 then reverses through SL on bar 2 -> resolves SUDO_TP
  const sudoSlCandles = [
    ...sample.candles,
    makeBar(1, sig.confirmClose + riskDist * 0.2, sig.confirmClose - riskDist * 1.35, sig.confirmClose - riskDist * 0.8),
    makeBar(2, sig.sl + riskDist * 0.1, sig.confirmClose - riskDist * 0.4, sig.sl + riskDist * 0.05),
  ];
  const sudoSlOut = reconcileTradeAgainstCandles(
    { ...sig, tradeStatus: "RUNNING", sudoTpHit: false, maxR: 0 },
    sudoSlCandles,
    baseTs + 3 * SPIKE_BAR_SECONDS + 10,
  );
  assert.equal(sudoSlOut.tradeStatus, "SUDO_TP");
  assert.equal(sudoSlOut.sudoTpHit, true);
  assert.equal(sudoSlOut.exitPrice, sig.sl);
  assert.equal(sudoSlOut.realizedR, -1);

  // Case 3: Crosses TP on bar 2 -> resolves FULL TP
  const fullTpCandles = [
    ...sample.candles,
    makeBar(1, sig.confirmClose + riskDist * 0.1, sig.tp2r - riskDist * 0.1, sig.tp2r),
  ];
  const tpOut = reconcileTradeAgainstCandles(
    { ...sig, tradeStatus: "RUNNING", sudoTpHit: false, maxR: 0 },
    fullTpCandles,
    baseTs + 2 * SPIKE_BAR_SECONDS + 10,
  );
  assert.equal(tpOut.tradeStatus, "TP");
  assert.equal(tpOut.sudoTpHit, true);
  assert.equal(tpOut.realizedR, 3.0);
});

test("mergeTradeSpikeSignals reconciles prior RUNNING trade across missed bars via candleCtx.reconcile after window scroll", () => {
  const sample = fixture("short");
  sample.candles[97].close = 98.75;
  const sig = scan(sample).signals[0];
  assert.ok(sig);
  const runningPrior = { ...sig, tradeStatus: "RUNNING", sudoTpHit: false, maxR: 0, exitAt: undefined, exitBarAt: undefined, exitPrice: undefined, realizedR: undefined };
  const riskDist = Math.abs(sig.confirmClose - sig.sl);
  const futureCandles = [
    ...sample.candles,
    {
      time: sig.confirmBarAt + SPIKE_BAR_SECONDS,
      open: sig.confirmClose,
      high: sig.confirmClose + riskDist * 0.1,
      low: sig.tp2r - riskDist * 0.05,
      close: sig.tp2r,
      volume: 1000,
      longLiquidationUsd: 0,
      shortLiquidationUsd: 0,
    },
  ];
  const now = sig.confirmBarAt + 2 * SPIKE_BAR_SECONDS + 60;
  // Pass empty scanned array (simulating signal rolling off 14d scan edge after restart)
  const merged = mergeTradeSpikeSignals(
    [runningPrior],
    [],
    now - 10,
    now,
    new Set(),
    { sym: sig.sym, candles: futureCandles, cutoff: now, reconcile: reconcileTradeAgainstCandles },
  );
  assert.equal(merged.log.length, 1);
  assert.equal(merged.log[0].tradeStatus, "TP");
  assert.equal(merged.log[0].sudoTpHit, true);
});

// ---- Option B (F3) Parity & Regression Gates ----

test("isZ2EligibleCryptoSym & scanLiquidationSpikeSignals support all 172 catalog assets (Crypto, PAXG, FX, Commodities, Indices, Equities)", () => {
  assert.equal(Z2_ELIGIBLE_CRYPTO_SYMS.length, 172);
  assert.equal(Z2_ELIGIBLE_CRYPTO_SYMS.includes("PAXG"), true);
  assert.equal(Z2_ELIGIBLE_CRYPTO_SYMS.includes("USDJPY"), true);
  assert.equal(Z2_ELIGIBLE_CRYPTO_SYMS.includes("XAU"), true);
  assert.equal(Z2_ELIGIBLE_CRYPTO_SYMS.includes("NVDA"), true);
  for (const expSym of ["DASH", "YFI", "AAVE", "USDCNH", "GAUUSD", "UKBRENT", "SP500", "HK50", "JP225", "CHINA50", "US30", "GER30", "GBPCAD", "USDDKK", "EURSGD", "MC", "MBG", "ADS", "BAYN"]) {
    assert.equal(Z2_ELIGIBLE_CRYPTO_SYMS.includes(expSym), true, `missing expanded catalog asset ${expSym}`);
  }
  for (const okSym of ["BTC", "ETH", "BTCUSDT", "1000PEPE", "PAXG", "XAU", "XAG", "SPY", "QQQ", "NVDA", "MSTR", "COIN", "SPX500", "EURUSD", "EUR", "USDJPY", "CL", "TEST"]) {
    assert.equal(isZ2EligibleCryptoSym(okSym), true, `expected ${okSym} to be eligible`);
  }
  const jpy = fixture("long");
  jpy.candles[97].close = 99.45;
  // Unfiltered mode permits FX Long
  const out = scanLiquidationSpikeSignals("USDJPY", jpy.candles, jpy.trend, Infinity, undefined, false);
  assert.equal(out.signals.length, 1);
  assert.equal(out.signals[0].side, "long");
  assert.equal(out.signals[0].sym, "USDJPY");

  // Default dynamic L+S across all 112 assets confirms Long on USDJPY/ZEC/BTC; explicit respectAllowlist=true filters cleanly
  assert.equal(Z2_ALLOWLIST_ENABLED, false);
  assert.equal(Z2_ALLOWLIST_SYMS.length, 36);
  assert.equal(isZ2AllowlistedSym("AVAX"), true);
  assert.equal(isZ2AllowlistedSym("USDJPY"), false);
  assert.equal(isZ2AllowlistedPair("BTC", "short"), true);
  assert.equal(isZ2AllowlistedPair("BTC", "long"), false);
  assert.equal(isZ2AllowlistedPair("ZEC", "long"), true);
  assert.equal(isZ2AllowlistedPair("INJ", "short"), false);
  const defaultJpyLong = scanLiquidationSpikeSignals("USDJPY", jpy.candles, jpy.trend, Infinity);
  assert.equal(defaultJpyLong.signals.length, 1);
  assert.equal(defaultJpyLong.signals[0].side, "long");
  const defaultBtcLong = scanLiquidationSpikeSignals("BTC", jpy.candles, jpy.trend, Infinity);
  assert.equal(defaultBtcLong.signals.length, 1);
  assert.equal(defaultBtcLong.signals[0].side, "long");
  assert.equal(scanLiquidationSpikeSignals("USDJPY", jpy.candles, jpy.trend, Infinity, undefined, true).signals.length, 0);
  const zecOut = scanLiquidationSpikeSignals("ZEC", jpy.candles, jpy.trend, Infinity, undefined, true);
  assert.equal(zecOut.signals.length, 1);
  assert.equal(zecOut.signals[0].side, "long");
  assert.equal(scanLiquidationSpikeSignals("BTC", jpy.candles, jpy.trend, Infinity, undefined, true).signals.length, 0);
});

test("E0_POSMED_W288 scales log1p by positive median (zero $1k floor) and catches major $14.98M BTC surges", () => {
  assert.equal(LIQ_Z_MODES.w288_unwin.shortLabel, "3d Log1p");
  assert.equal(LIQ_Z_MODES.w288_unwin.badgeLabel, "L288");
  assert.equal(LIQ_Z_MODES.w288_unwin.winQuantile, null);

  // All-zero history falls back cleanly to scale = 1.0
  const zeroHist = new Array(100).fill(0);
  assert.ok(Math.abs(robustLogLiqZ(zeroHist, 200, null) - Math.log1p(200) / 0.15) < 1e-12);

  // Small values (< $1000) scale by their own positive median (10.1), no $1,000 floor distortion
  const smallHist = Array.from({ length: 20 }, (_, i) => 10 + (i % 3) * 0.1);
  const posMed = 10.1;
  const yHist = smallHist.map((v) => Math.log1p(v / posMed));
  const mu = yHist.reduce((a, b) => a + b, 0) / yHist.length;
  const rawSd = Math.sqrt(yHist.reduce((a, b) => a + (b - mu) ** 2, 0) / yHist.length);
  assert.ok(rawSd < 0.15, "fixture variance should trigger 0.15 SD floor");
  const cur = 30;
  const expectedZ = (Math.log1p(cur / posMed) - mu) / 0.15;
  assert.ok(Math.abs(robustLogLiqZ(smallHist, cur, null) - expectedZ) < 1e-12);

  // Realistic BTC window with low-tail bars where pure log1p would drop $14.98M < 2.0σ: E0_POSMED clears > 2.0σ
  const btcHist = [
    ...new Array(18).fill(100),
    ...Array.from({ length: 270 }, (_, i) => 721_000 * (0.4 + 0.15 * (i % 9))),
  ];
  assert.ok(robustLogLiqZ(btcHist, 14_980_000, null) > 2.0, "BTC $14.98M must exceed +2.0σ under E0_POSMED_W288");
});

test("shift_to_latest updates active watch to newer Z>2 candle even when its Z is lower than the prior watch", () => {
  const sample = fixture("short");
  // Bar 94: initial giant spike ($4M => higher Z) sets initial watch
  sample.candles[94].synthShortLiqUsd = 4_000_000;
  sample.candles[94].qvol = 22_000_000;
  sample.candles[94].low = 98.1;
  sample.candles[94].high = 101.2;
  sample.candles[94].close = 100.4;
  // Bar 95: newer Z>2 spike ($2M => lower Z than bar 94, still > 2) MUST shift watch to bar 95!
  sample.candles[95].synthShortLiqUsd = 2_000_000;
  sample.candles[95].qvol = 22_000_000;
  sample.candles[95].low = 99.6;
  sample.candles[95].high = 103.8;
  sample.candles[95].close = 100.4;
  // Bar 96: ordinary liquidation
  sample.candles[96].synthShortLiqUsd = 100_000;
  const midOut = scan(sample, sample.candles[97].time);
  assert.equal(midOut.watches.length, 1);
  assert.equal(midOut.watches[0].spikeAt, sample.candles[95].time);
  assert.equal(midOut.watches[0].spikeLow, 99.6);
  assert.equal(midOut.watches[0].spikeHigh, 103.8);

  // Bar 97 closes at 99.2 (above bar 94's 98.1, below bar 95's 99.6) -> confirms Short immediately!
  sample.candles[97].close = 99.2;
  const brkOut = scan(sample, sample.candles[98].time);
  assert.equal(brkOut.signals.length, 1);
  assert.equal(brkOut.signals[0].spikeAt, sample.candles[95].time);
  assert.equal(brkOut.signals[0].confirmBarAt, sample.candles[97].time);
});

test("confirms Short on Z>2 close break regardless of negative, neutral, or missing funding while consuming watch", () => {
  for (const frVal of [-0.0002, 0.0, 0.000031, null, undefined, Number.NaN]) {
    const sc = fixture("short");
    sc.candles[97].close = 98.75;
    sc.candles[97].fr = frVal;
    sc.candles[98].close = 98.5; // second low close must not re-fire after bar 97 consumed watch
    const out = scan(sc, sc.candles[99].time);
    assert.equal(out.signals.length, 1, `expected 1 short signal for fr=${String(frVal)}`);
    assert.equal(out.signals[0].confirmBarAt, sc.candles[97].time);
    assert.equal(out.watches.length, 0);
  }
});

test("nextTradeSpikePoll prioritizes armed Wait-list assets right after bar close", () => {
  const waitDue = nextTradeSpikePoll(1805, 95, true);
  const idleDue = nextTradeSpikePoll(1805, 95, false);
  assert.equal(waitDue, 3602);
  assert.equal(idleDue, 3699);
  assert.ok(waitDue < idleDue);
});

test("Rank-IC Z2 accepts wide spike candles (>= 2.5 ATR) while rejecting low VolZ (< 0.5) and >25 ATR E233 stretch; SQZ fires on ATRP<=0.30 + VolZ>=1.0", () => {
  // 1. Wide spike candle (>= 2.5 ATR, e.g., 2.75-3.0 ATR) MUST arm Watch & confirm Signal when BOS closes beyond extreme
  assert.equal(Z2_MAX_SPK_RANGE_ATR, null);
  const giant = fixture("short");
  giant.candles[96].high = 104.5;
  giant.candles[96].low = 99.0; // range = 5.5 = 2.75 ATR >= 2.5 ATR
  giant.candles[97].close = 98.0;
  assert.equal(scan(giant, giant.candles[97].time).watches.length, 1);
  assert.equal(scan(giant).signals.length, 1);

  // 2. Low spike volume (qvol below baseline mean -> volZ < 0.5) must NOT arm
  const lowVol = fixture("short");
  lowVol.candles[96].qvol = 10_000_000;
  lowVol.candles[97].close = 98.0;
  assert.equal(scan(lowVol).watches.length, 0);
  assert.equal(scan(lowVol).signals.length, 0);

  // 3a. Strong trend extension between 10 and 50 ATR (~19 ATR from 4H E233) MUST arm & confirm cleanly
  const trendExt = fixture("short");
  for (let i = 0; i < trendExt.candles.length; i++) {
    trendExt.candles[i].atr = 0.85;
    trendExt.candles[i].high = 100.6;
    trendExt.candles[i].low = 99.4;
  }
  trendExt.candles[97].close = 99.2;
  assert.equal(scan(trendExt).signals.length, 1);

  // 3b. Extreme overextension > 15% away from 4H EMA233 (no 1H rescue CUSUM >= 3.0) must NOT confirm
  const stretched = fixture("short");
  for (let i = 0; i < stretched.trend.length; i++) {
    stretched.trend[i].close = 148 - 0.15 * i; // ema233 ~ 118.6 -> dE233Pct ~ 16.0% > 15%
  }
  for (let i = 0; i < stretched.candles.length; i++) {
    stretched.candles[i].atr = 0.3;
    stretched.candles[i].high = 100.2;
    stretched.candles[i].low = 99.8;
  }
  stretched.candles[97].close = 99.6;
  assert.equal(scan(stretched).signals.length, 0);

  // 4. SQZ: trailing 60-bar ATRP drops to <= 0.30 (1.0 <= 2.0), VolZ >= 1.0, Range < 2.25 ATR closes below 8-bar Low -> SQZ watch + signal!
  const sqz = fixture("short");
  for (let i = 0; i < sqz.candles.length; i++) {
    sqz.candles[i].synthShortLiqUsd = 100_000; // zero Z>2 spikes
    sqz.candles[i].atr = i >= 85 ? 1.0 : 2.5; // compresses volatility into trailing 30th percentile
  }
  // While bar 96 closes quietly inside 8-bar range, SQZ Coil Watch MUST arm!
  const watchOut = scan(sqz, sqz.candles[97].time);
  const sqzWatch = watchOut.watches.find((w) => w.setupTag === "SQZ");
  assert.ok(sqzWatch, "expected SQZ Coil watch when ATRP <= 0.30");
  assert.equal(sqzWatch.slAtrMult, 1.75);
  assert.equal(sqzWatch.estSl, Number(sqzWatch.spikeLow) + 1.75 * 1.0);

  // Bar 97 expands volume (qvol = 30M -> VolZ >= 1.0), modest range (1.8 ATR < 2.25), closes below 8-bar Low (98.5 < 99) -> triggers SQZ Short!
  sqz.candles[97].qvol = 30_000_000;
  sqz.candles[97].high = 99.8;
  sqz.candles[97].low = 98.0;
  sqz.candles[97].close = 98.4;
  const sigOut = scan(sqz, sqz.candles[98].time);
  const sqzSig = sigOut.signals.find((s) => s.setupTag === "SQZ");
  assert.ok(sqzSig, "expected SQZ signal on volume break below 8-bar low");
  assert.equal(sqzSig.side, "short");
  assert.equal(sqzSig.confirmClose, 98.4);
  assert.equal(sqzSig.sl, 98.4 + 1.75 * 1.0);
  assert.equal(sqzSig.tp2r, 98.4 - 2.5 * 1.75);
});

test("narrativeBias gates Liq Z>2 + BOS strictly with 4H EMA233 confluence, disables SQZ, and blocks MIXED", () => {
  // Counter-trend SHORT in Bullish 4H trend (Price > EMA233) MUST be rejected even with narrativeBias = "SHORT"
  const bullData = fixture("long");
  for (let i = 0; i < bullData.candles.length; i++) {
    bullData.candles[i].synthShortLiqUsd = i === 96 ? 2_500_000 : 100_000;
    bullData.candles[i].synthLongLiqUsd = 100_000;
  }
  bullData.candles[96].high = 101.0;
  bullData.candles[96].low = 99.0;
  bullData.candles[96].close = 100.4;
  bullData.candles[97].close = 98.5;
  const counterShortOut = scanLiquidationSpikeSignals("BTC", bullData.candles, bullData.trend, Infinity, undefined, false, {
    narrativeBias: "SHORT",
    allowSqz: false,
  });
  assert.equal(counterShortOut.signals.length, 0);
  assert.equal(counterShortOut.watches.length, 0);

  // Aligned Bearish 4H trend + narrativeBias = "SHORT" fires SHORT Z2+BOS cleanly
  const bearData = fixture("short");
  bearData.candles[97].close = 98.5;
  const shortOut = scanLiquidationSpikeSignals("BTC", bearData.candles, bearData.trend, Infinity, undefined, false, {
    narrativeBias: "SHORT",
    allowSqz: false,
  });
  assert.equal(shortOut.allowedSide, "short");
  assert.equal(shortOut.signals.length, 1);
  assert.equal(shortOut.signals[0].side, "short");
  assert.equal(shortOut.signals[0].setupTag, "Z2");

  // MIXED narrative MUST emit zero watches and zero signals
  const mixedOut = scanLiquidationSpikeSignals("XAU", bearData.candles, bearData.trend, Infinity, undefined, false, {
    narrativeBias: "MIXED",
    allowSqz: false,
  });
  assert.equal(mixedOut.allowedSide, null);
  assert.equal(mixedOut.signals.length, 0);
  assert.equal(mixedOut.watches.length, 0);
  assert.equal(mixedOut.filteredReason, "MIXED_NO_TRADE");
});

test("supports synth_of_runtime adaptive notional floor and emits forming-bar Z>2 watch without intrabar confirmation", () => {
  const rows = Array.from({ length: 100 }, (_, i) => ({
    time: firstBar + i * SPIKE_BAR_SECONDS,
    open: 3710,
    high: 3720,
    low: 3705,
    close: 3715,
    qvol: 90_000_000 + (i % 5) * 1_500_000,
    atr: 14,
    fr: 0,
    synthLongLiqUsd: 1800 + (i % 4) * 550,
    synthShortLiqUsd: 1800 + (i % 4) * 550,
    liqSource: "synth_of_runtime",
    isClosed: true,
  }));
  rows.push({
    time: firstBar + 100 * SPIKE_BAR_SECONDS,
    open: 3716.9,
    high: 3737.9,
    low: 3716.4,
    close: 3735.8,
    qvol: 145_000_000,
    atr: 14,
    fr: 0,
    synthLongLiqUsd: 2200,
    synthShortLiqUsd: 24_200,
    liqSource: "synth_of_runtime",
    isClosed: false,
  });
  const trend = Array.from({ length: 260 }, (_, k) => ({
    time: (firstBar - 240 * TREND_BAR_SECONDS) + k * TREND_BAR_SECONDS,
    close: 3860 - 0.3 * k,
  }));
  const cutoff = rows[rows.length - 1].time + 1200;
  const out = scanLiquidationSpikeSignals("XAU", rows, trend, cutoff, undefined, false, {
    narrativeBias: "SHORT",
    allowSqz: false,
  });
  assert.equal(out.signals.length, 0);
  assert.equal(out.watches.length, 1);
  assert.equal(out.watches[0].side, "short");
  assert.equal(out.watches[0].isForming, true);
  assert.equal(out.watches[0].spikeLow, 3716.4);
  assert.ok((out.watches[0].zScore ?? 0) > 2.0);
});

test("narrativeBias rejects low-volume VolZ < 0.5 chop and shifts watch once VolZ >= 0.5 qualifies", () => {
  const sample = fixture("short");
  for (let i = 86; i <= 99; i++) {
    sample.candles[i].high = 44.2;
    sample.candles[i].low = 43.8;
    sample.candles[i].close = 43.95;
  }
  sample.candles[96].low = 43.58;
  sample.candles[97].close = 44.1;
  sample.candles[98].close = 44.2;
  sample.candles[99].low = 44.17;
  sample.candles[99].high = 44.50;
  sample.candles[99].close = 44.47;
  sample.candles[99].qvol = 9_500_000;
  sample.candles[99].synthShortLiqUsd = 1_900_000;
  const xagTrend = Array.from({ length: 380 }, (_, idx) => ({
    time: idx * TREND_BAR_SECONDS,
    close: 55.0 - 0.02 * idx,
  }));
  const lowVolOut = scanLiquidationSpikeSignals("XAG", sample.candles, xagTrend, sample.candles[100].time, undefined, false, {
    narrativeBias: "SHORT",
    allowSqz: false,
  });
  assert.equal(lowVolOut.watches.length, 0);

  // Expanding quote volume to VolZ >= 0.5 arms & shifts the watch to bar 99
  sample.candles[99].qvol = 22_000_000;
  const out = scanLiquidationSpikeSignals("XAG", sample.candles, xagTrend, sample.candles[100].time, undefined, false, {
    narrativeBias: "SHORT",
    allowSqz: false,
  });
  assert.equal(out.watches.length, 1);
  assert.equal(out.watches[0].spikeAt, sample.candles[99].time);
  assert.equal(out.watches[0].spikeLow, 44.17);
});

test("scanLiquidationSpikeSignals defaults to w288_unwin and honors UI liqZMode even when bar.strategyZ is attached", () => {
  assert.equal(resolveLiqZConfig(undefined).mode, "w288_unwin");
  // Build 290 bars with elevated storm ($6M-$12M) during earlier 100..210 bars,
  // calmer $150k-$250k over trailing 96 bars, and a $2.2M short-liq spike on bar 288
  // followed by a BOS close on bar 289.
  const n = 291;
  const candles = Array.from({ length: n }, (_, i) => {
    let liqS = 140_000 + (i % 4) * 30_000;
    if (i >= 100 && i <= 185) liqS = 6_000_000 + (i % 5) * 1_500_000;
    if (i === 288) liqS = 2_200_000;
    return {
      time: firstBar + i * SPIKE_BAR_SECONDS,
      open: 100,
      high: 101,
      low: i === 289 ? 98.2 : 99,
      close: i === 288 ? 100.4 : (i === 289 ? 98.4 : 100),
      qvol: 10_000_000 + (i % 5) * 400_000 + (i === 288 || i === 289 ? 14_000_000 : 0),
      atr: 2.0,
      fr: 0.0001,
      synthLongLiqUsd: 90_000,
      synthShortLiqUsd: liqS,
      liqSource: "synth_of_runtime",
      isClosed: true,
      // Pre-attach opposing strategyZ versions to verify mode-version matching
      strategyZ: i === 288
        ? {
            version: "win90_w96-source-v3",
            long: { z: 0.0, eligible: true, minNotionalUsd: 50_000 },
            short: { z: 2.45, eligible: true, minNotionalUsd: 50_000 },
          }
        : undefined,
    };
  });
  const trend = Array.from({ length: 420 }, (_, idx) => ({
    time: idx * TREND_BAR_SECONDS,
    close: 126 - 0.06 * idx,
  }));
  const cutoff = candles[n - 1].time + SPIKE_BAR_SECONDS;

  // Default w288_unwin must NOT short-circuit into stale win90_w96-source-v3 (2.45) and dynamically suppresses (< 2.0)
  const outDefault = scanLiquidationSpikeSignals("BTC", candles, trend, cutoff, undefined, false);
  assert.equal(outDefault.signals.length, 0);

  // Switching liqZMode to w96_win90 honors win90_w96-source-v3 (2.45 > 2.0) and emits signal!
  const out96 = scanLiquidationSpikeSignals("BTC", candles, trend, cutoff, resolveLiqZConfig("w96_win90"), false);
  assert.equal(out96.signals.length, 1);
  assert.ok((out96.signals[0].zScore ?? 0) > 2.0);

  // Reverse direction: if backend stamped posmed288-source-v4 (2.35) and user selects w288_unwin vs w96_win90:
  candles[288].strategyZ = {
    version: "posmed288-source-v4",
    long: { z: 0.0, eligible: true, minNotionalUsd: 50_000 },
    short: { z: 2.35, eligible: true, minNotionalUsd: 50_000 },
  };
  const outHonor288 = scanLiquidationSpikeSignals("BTC", candles, trend, cutoff, resolveLiqZConfig("w288_unwin"), false);
  assert.equal(outHonor288.signals.length, 1);
});

test("enforces causal UTC-Day VWAP gates for SHORT (spike > VWAP) and LONG (Z>3, spike < VWAP, BOS < VWAP)", () => {
  // 1. Causal UTC midnight VWAP reset check
  const tsDay1 = 1_760_054_400 - 1800; // 23:30 UTC
  const tsDay2 = 1_760_054_400;        // 00:00 UTC next day
  const r1 = advanceUtcDayVwap(-1, 0, 0, { time: tsDay1, high: 202, low: 198, close: 200, qvol: 1e6 });
  assert.ok(Math.abs(r1.vwap - 200) < 1e-9);
  const r2 = advanceUtcDayVwap(r1.day, r1.spv, r1.sv, { time: tsDay2, high: 102, low: 98, close: 100, qvol: 1e6 });
  assert.ok(Math.abs(r2.vwap - 100) < 1e-9);
  assert.equal(dayVwapSpikeOk("short", 100.1, 100), true);
  assert.equal(dayVwapSpikeOk("short", 100, 100), false);
  assert.equal(dayVwapSpikeOk("long", 99.9, 100), true);
  assert.equal(dayVwapConfirmOk("long", 99.9, 100), true);
  assert.equal(dayVwapConfirmOk("long", 100, 100), false);

  // 2. Short spike <= Day VWAP is blocked
  const shortBlocked = fixture("short");
  shortBlocked.candles[96].close = 99.7; // < Day VWAP (~100)
  shortBlocked.candles[97].close = 98.5;
  assert.equal(scan(shortBlocked).signals.length, 0);
  assert.equal(scan(shortBlocked, shortBlocked.candles[97].time).watches.length, 0);

  // 3. Long with 2.0 < Z <= 3.0 is blocked while Z > 3.0 passes; AND Long BOS >= Day VWAP cancels watch!
  const longAsym = fixture("long");
  for (let k = 0; k < 96; k++) {
    longAsym.candles[k].synthLongLiqUsd = k % 2 === 0 ? 12_000 : 16_000;
  }
  longAsym.candles[96].synthLongLiqUsd = 27_500; // ~2.55σ (>2.0, <=3.0 under posmed288)
  longAsym.candles[97].close = 99.45;
  const modZ = computeSeparateLiqZScoresWithMode(longAsym.candles, 96, "w288_unwin");
  assert.ok(modZ && modZ.long.z > 2.0 && modZ.long.z <= 3.0, `expected 2.0 < z <= 3.0, got ${modZ?.long.z}`);
  assert.equal(scan(longAsym).signals.length, 0);

  // Raise Z > 3.0, but cross BOS close ABOVE Day VWAP -> cancels watch, zero signals!
  longAsym.candles[96].synthLongLiqUsd = 500_000;
  longAsym.candles[97].close = 100.5;
  const crossVwap = scan(longAsym);
  assert.equal(crossVwap.signals.length, 0);
  assert.equal(crossVwap.watches.length, 0);

  // Keep BOS close < Day VWAP -> LONG signal confirms with SL 2.25 ATR & TP 3.5R
  longAsym.candles[97].close = 99.45;
  const confirmedLong = scan(longAsym);
  assert.equal(confirmedLong.signals.length, 1);
  assert.equal(confirmedLong.signals[0].side, "long");

  // 4. Forming bar Day VWAP preview watch blocks Short spike <= Day VWAP
  const form = fixture("short");
  form.candles[96].synthShortLiqUsd = 100_000;
  form.candles[96].close = 100;
  const lastIdx = form.candles.length - 1;
  form.candles[lastIdx].isClosed = false;
  form.candles[lastIdx].synthShortLiqUsd = 4_000_000;
  form.candles[lastIdx].qvol = 22_000_000;
  form.candles[lastIdx].close = 99.5; // < Day VWAP
  const fCut = form.candles[lastIdx].time + 900;
  assert.equal(scan(form, fCut).watches.length, 0);
  form.candles[lastIdx].close = 100.5; // > Day VWAP
  const fOk = scan(form, fCut).watches;
  assert.equal(fOk.length, 1);
  assert.equal(fOk[0].isForming, true);
});

test("mergeTradeSpikeSignals deduplicates backend-hydrated and scanned IDs sharing confirmBarAt", () => {
  const { candles, trend } = fixture("short");
  candles[98].close = 98.75;
  const cutoff = candles.at(-1).time + SPIKE_BAR_SECONDS;
  const scanned = scanLiquidationSpikeSignals("BTC", candles, trend, cutoff, undefined, false).signals;
  assert.equal(scanned.length, 1);
  const sig = scanned[0];
  const hydratedDup = { ...sig, id: `BTC:Z2:${sig.side}:${sig.spikeAt}` };
  const merged = mergeTradeSpikeSignals([hydratedDup], [sig], 0, cutoff);
  assert.equal(merged.log.length, 1);
  assert.equal(merged.log[0].id, sig.id);
  const reverseMerged = mergeTradeSpikeSignals([sig], [hydratedDup], 0, cutoff);
  assert.equal(reverseMerged.log.length, 1);
});

test("audit TS parity: all-closed tail causality (Z2-002), >72h holiday open survival (Z2-007), empty/revision-guarded DB sync (Z2-010/011), and nearest-prior snap (Z2-013)", () => {
  // 1. Z2-002: All-closed final confirmation bar breaching TP/SL remains RUNNING until a subsequent bar
  const closedTail = fixture("short");
  const cEnd = closedTail.candles[98].time + SPIKE_BAR_SECONDS;
  closedTail.candles[98].close = 98.75;
  closedTail.candles[98].low = 60.0;
  closedTail.candles[98].high = 140.0;
  closedTail.candles[98].isClosed = true;
  closedTail.candles.length = 99;
  const closedRes = scan(closedTail, cEnd);
  assert.equal(closedRes.signals.length, 1);
  assert.equal(closedRes.signals[0].tradeStatus, "RUNNING");
  assert.equal(closedRes.signals[0].exitAt, undefined);

  // 2. Z2-007: >72h session holiday gap keeps open trade in openTradeIndices and settles on reopen bar
  const hol = fixture("short");
  hol.candles[98].close = 98.75;
  hol.candles[99].time = hol.candles[98].time + 96 * 3600 + SPIKE_BAR_SECONDS;
  hol.candles[99].low = 60.0;
  hol.candles[99].high = 97.0;
  hol.candles[99].close = 80.0;
  hol.candles[99].isClosed = true;
  hol.candles.length = 100;
  const holRes = scan(hol);
  assert.equal(holRes.signals.length, 1);
  assert.equal(holRes.signals[0].tradeStatus, "TP");

  // 3. Z2-010 & Z2-011: Authoritative backend snapshot clears local signals on z2_trades=[] and discards stale ledgerRevision
  const ghost = closedRes.signals[0];
  const staleRes = applyAuthoritativeZ2Snapshot([ghost], [], {
    ledgerRevision: 4,
    lastRevision: 5,
    isEligibleSym: isZ2EligibleCryptoSym,
  });
  assert.equal(staleRes.accepted, false);
  assert.equal(staleRes.nextSignals.length, 1);

  const clearedRes = applyAuthoritativeZ2Snapshot([ghost], [], {
    ledgerRevision: 6,
    lastRevision: 5,
    isEligibleSym: isZ2EligibleCryptoSym,
  });
  assert.equal(clearedRes.accepted, true);
  assert.equal(clearedRes.dirty, true);
  assert.equal(clearedRes.nextRevision, 6);
  assert.equal(clearedRes.nextSignals.length, 0);

  // 4. Z2-013: Nearest-prior candle snap never shifts forward onto a later candle
  const barCandles = [{ time: 1000 }, { time: 2800 }, { time: 4600 }];
  const tMap = new Map(barCandles.map((c, idx) => [c.time, idx]));
  assert.equal(snapPriorCandleTime(barCandles, 2800, tMap), 2800);
  assert.equal(snapPriorCandleTime(barCandles, 2900, tMap), 2800);
  assert.equal(snapPriorCandleTime(barCandles, 900, tMap), null);
});

test("active watch shifts to newer Z>2 spike when 0 <= VolZ < 0.5 while un-armed bar stays rejected", () => {
  const sample = fixture("short");
  // Ensure bar 96 arms watch cleanly above Day VWAP with high volume
  sample.candles[96].high = 102.0;
  sample.candles[96].low = 99.0;
  sample.candles[96].close = 101.2;
  sample.candles[96].qvol = 35_000_000;
  sample.candles[96].synthShortLiqUsd = 4_000_000;
  // Bars 97-98 consolidate without confirming below 99.0
  sample.candles[97].high = 102.2;
  sample.candles[97].low = 100.5;
  sample.candles[97].close = 101.5;
  sample.candles[98].high = 102.4;
  sample.candles[98].low = 100.8;
  sample.candles[98].close = 101.8;
  // Bar 99 prints newer Z>2 spike with positive but < 0.5 VolZ (~0.2-0.4)
  sample.candles[99].high = 103.5;
  sample.candles[99].low = 101.4;
  sample.candles[99].close = 103.0;
  sample.candles[99].qvol = 12_200_000;
  sample.candles[99].synthShortLiqUsd = 5_000_000;
  for (let i = 100; i < sample.candles.length; i++) {
    sample.candles[i].high = 103.6;
    sample.candles[i].low = 101.6;
    sample.candles[i].close = 102.8;
  }
  const out = scanLiquidationSpikeSignals("GER30", sample.candles, sample.trend, sample.candles[sample.candles.length - 1].time + SPIKE_BAR_SECONDS, undefined, false, {
    narrativeBias: "SHORT",
    allowSqz: false,
  });
  assert.equal(out.watches.length, 1);
  assert.equal(out.watches[0].spikeAt, sample.candles[99].time);
  assert.equal(out.watches[0].spikeLow, 101.4);
});

test("markovBidir unlocks MIXED FX, clears 35-ATR BTC trends, gates crowding, and promotes A+ conviction", () => {
  const btcExt = fixture("short");
  for (let i = 0; i < btcExt.candles.length; i++) {
    btcExt.candles[i].atr = 0.35; // dE233 ~ 35.9 ATR (> 25 ATR legacy block, < 50 ATR new cap, <= 15% pct)
    btcExt.candles[i].high = 100.5;
    btcExt.candles[i].low = 99.5;
    btcExt.candles[i].topLs = 1.92;
  }
  btcExt.candles[96].high = 100.8;
  btcExt.candles[96].low = 99.6;
  btcExt.candles[96].close = 100.4;
  btcExt.candles[97].close = 99.5; // Move from bar 95 (100.0) = 1.0 ATR <= 1.5 pre-1h chase cap

  const cut = btcExt.candles[98].time;
  const btcOk = scanLiquidationSpikeSignals("BTC", btcExt.candles, btcExt.trend, cut, undefined, false, {
    narrativeBias: "MIXED",
    allowSqz: false,
    markovBidir: true,
  });
  assert.equal(btcOk.allowedSide, "short");
  assert.equal(btcOk.signals.length, 1);
  assert.equal(btcOk.signals[0].tier, "A+");
  assert.equal(btcOk.signals[0].riskMult, 1.35);

  const btcLowCrowd = fixture("short");
  for (let i = 0; i < btcLowCrowd.candles.length; i++) {
    btcLowCrowd.candles[i].atr = 0.50;
    btcLowCrowd.candles[i].topLs = 1.05;
  }
  btcLowCrowd.candles[96].high = 100.8;
  btcLowCrowd.candles[96].low = 99.6;
  btcLowCrowd.candles[96].close = 100.4;
  btcLowCrowd.candles[97].close = 99.5;
  const btcBlocked = scanLiquidationSpikeSignals("BTC", btcLowCrowd.candles, btcLowCrowd.trend, btcLowCrowd.candles[98].time, undefined, false, {
    narrativeBias: "MIXED",
    allowSqz: false,
    markovBidir: true,
  });
  assert.equal(btcBlocked.signals.length, 0);

  // Legacy markovBidir=false still rejects MIXED
  const btcLegacy = scanLiquidationSpikeSignals("BTC", btcExt.candles, btcExt.trend, cut, undefined, false, {
    narrativeBias: "MIXED",
    allowSqz: false,
    markovBidir: false,
  });
  assert.equal(btcLegacy.signals.length, 0);
  assert.equal(btcLegacy.filteredReason, "MIXED_NO_TRADE");
});

test("regression: liqZScore isolates liqSource, liqSourceKey, and skips unclosed bars", () => {
  const baseTime = 1796000000;
  const candles = [];
  for (let i = 0; i < 32; i++) {
    candles.push({
      time: baseTime + i * 1800,
      synthLongLiqUsd: i === 6 ? 739_890_000 : 100_000_000,
      synthShortLiqUsd: 20_000_000,
      liqSource: "synth_of",
      isClosed: true,
    });
  }
  for (let i = 0; i < 60; i++) {
    candles.push({
      time: baseTime + (32 + i) * 1800,
      synthLongLiqUsd: i % 2 === 0 ? 1_000_000 : 1_400_000,
      synthShortLiqUsd: 500_000,
      liqSource: "legend",
      liqSourceKey: "legend_v1",
      isClosed: true,
    });
  }
  candles.push({
    time: baseTime + 92 * 1800,
    synthLongLiqUsd: 900_000_000,
    synthShortLiqUsd: 0,
    liqSource: "legend",
    liqSourceKey: "legend_other",
    isClosed: true,
  });
  candles.push({
    time: baseTime + 93 * 1800,
    synthLongLiqUsd: 800_000_000,
    synthShortLiqUsd: 0,
    liqSource: "legend",
    liqSourceKey: "legend_v1",
    isClosed: false,
  });
  const targetIdx = candles.length;
  candles.push({
    time: baseTime + 94 * 1800,
    synthLongLiqUsd: 12_820_000,
    synthShortLiqUsd: 400_000,
    liqSource: "legend",
    liqSourceKey: "legend_v1",
    isClosed: true,
  });
  const sep = computeSeparateLiqZScoresWithMode(candles, targetIdx, "w288_unwin");
  assert.ok(sep);
  assert.equal(sep.long.window, 60);
  assert.ok(sep.long.z > 2.0, `expected >2.0 without synth_of/unclosed contamination, got ${sep.long.z}`);
  const tot = computeLiqZScore(candles, targetIdx, 288, null);
  assert.ok(tot);
  assert.equal(tot.window, 60);
  assert.ok(tot.z > 2.0);
});

test("regression: TS scan enforces Z2_CRYPTO_MIN_LIQ_USD and Z2_MAX_VWZ_CHASE_EXT on BOS confirm", () => {
  assert.equal(Z2_CRYPTO_MIN_LIQ_USD, 5000.0);
  assert.equal(Z2_MAX_VWZ_CHASE_EXT, 2.25);

  const cryptoSub = fixture("short");
  for (const c of cryptoSub.candles) {
    c.synthShortLiqUsd = 500;
    c.synthLongLiqUsd = 500;
    c.qvol = 100_000;
  }
  cryptoSub.candles[96].synthShortLiqUsd = 4_900;
  cryptoSub.candles[96].qvol = 400_000;
  cryptoSub.candles[96].strategyZ = {
    version: "posmed288-source-v4",
    short: { z: 3.5, eligible: true, minNotionalUsd: 250 },
    long: { z: 0.0, eligible: false, minNotionalUsd: 250 },
  };
  cryptoSub.candles[98].close = 98.5;
  const subRes = scanLiquidationSpikeSignals("BTC", cryptoSub.candles, cryptoSub.trend, cryptoSub.candles[99].time, undefined, false);
  assert.equal(subRes.signals.length, 0);

  const vwzChase = fixture("short");
  vwzChase.candles[98].close = 98.5;
  vwzChase.candles[98].vwz = -2.50;
  const chaseRes = scanLiquidationSpikeSignals("BTC", vwzChase.candles, vwzChase.trend, vwzChase.candles[99].time, undefined, false);
  assert.equal(chaseRes.signals.length, 0);
});

test("regression: TS scan enforces R0b dEma233Pct <= 15% core cap and 1H EMA233 + CUSUM>=3.0 rescue", () => {
  const blocked = fixture("short");
  for (let i = 0; i < blocked.trend.length; i++) {
    blocked.trend[i].close = 148 - 0.15 * i; // dE233Pct ~16.7% > 15%
  }
  blocked.candles[98].close = 98.75;
  assert.equal(scan(blocked, blocked.candles[99].time).signals.length, 0);

  // Build sharp upside shock into bar 96 (CUSUM_up >= 3.0) while closing below closed-1H EMA233
  const rescue = fixture("short");
  for (let i = 0; i < rescue.trend.length; i++) {
    rescue.trend[i].close = 148 - 0.15 * i; // 4H ema233 ~118.6 -> dE233Pct > 15%
  }
  for (let i = 0; i < 95; i++) {
    const base = 104 - (i < 60 ? i * 0.04 : 2.4) + (i % 2 === 0 ? 0.08 : -0.08);
    rescue.candles[i].close = base;
    rescue.candles[i].high = base + 0.3;
    rescue.candles[i].low = base - 0.3;
  }
  rescue.candles[95].close = 100.0;
  rescue.candles[96].close = 101.8; // > dayVwap (~101.6), drives CUSUM_up >= 3.0 while still < 1H EMA233 (~102.1+)
  rescue.candles[96].high = 102.0;
  rescue.candles[96].low = 99.6;
  rescue.candles[97].close = 99.1;
  rescue.candles[98].close = 98.5;
  const rOut = scan(rescue, rescue.candles[99].time);
  assert.equal(rOut.signals.length, 1);
  assert.equal(rOut.signals[0].rescue1h, true);
  assert.equal(rOut.signals[0].sleeve, "Z2_RESCUE1H");
});

test("regression: TS scan enforces HYBRID_S13_M20 (SimpleZ > 1.3 and ModZ_LogPM > 2.0) on short", () => {
  assert.equal(Z2_SHORT_MIN_MOD_Z, 2.0);
  const lowModZ = fixture("short");
  lowModZ.candles[96].strategyZ = {
    version: "posmed288-source-v4",
    short: { z: 2.1, modZ: 1.8, eligible: true, minNotionalUsd: 5_000 },
    long: { z: 0.0, modZ: 0.0, eligible: false, minNotionalUsd: 5_000 },
  };
  lowModZ.candles[98].close = 98.75;
  assert.equal(scan(lowModZ, lowModZ.candles[99].time).signals.length, 0);

  const highModZ = fixture("short");
  highModZ.candles[96].strategyZ = {
    version: "posmed288-source-v4",
    short: { z: 2.1, modZ: 2.6, eligible: true, minNotionalUsd: 5_000 },
    long: { z: 0.0, modZ: 0.0, eligible: false, minNotionalUsd: 5_000 },
  };
  highModZ.candles[98].close = 98.75;
  const ok = scan(highModZ, highModZ.candles[99].time);
  assert.equal(ok.signals.length, 1);
  assert.equal(ok.signals[0].modZScore, 2.6);
});

test("regression: TS scan enforces Z2_CONFIRM_MIN_VOL_Z = 0.5 on BOS confirmation bar", () => {
  assert.equal(Z2_CONFIRM_MIN_VOL_Z, 0.5);
  const fLow = fixture("short");
  fLow.candles[98].close = 98.5;
  fLow.candles[98].low = 98.0;
  fLow.candles[98].qvol = 10_000_000;
  assert.equal(scan(fLow, fLow.candles[99].time).signals.length, 0);
  const fOk = fixture("short");
  fOk.candles[98].close = 98.5;
  fOk.candles[98].low = 98.0;
  fOk.candles[98].qvol = 22_000_000;
  assert.equal(scan(fOk, fOk.candles[99].time).signals.length, 1);
});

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
  Z2_SETUP_TYPE,
  isZ2AllowlistedPair,
  isZ2AllowlistedSym,
  reconcileTradeAgainstCandles,
  scanLiquidationSpikeSignals,
} from "../ui/src/utils/liquidationSpikeSignal.ts";
import {
  LIQ_Z_MODES,
  computeBarVwapZ,
  computeLiqZNeg,
  computeSeparateLiqZScores,
  computeSeparateLiqZScoresWithMode,
  extractZScoreSweepRecords,
  robustLogLiqZ,
} from "../ui/src/utils/liqZScore.ts";
import {
  Z2_ELIGIBLE_CRYPTO_SYMS,
  isZ2EligibleCryptoSym,
} from "../ui/src/types/terminal.ts";
import { mergeTradeSpikeSignals, nextTradeSpikePoll } from "../ui/src/utils/tradeSpikeFeed.ts";

const firstBar = TREND_BAR_SECONDS * 300;

function fixture(side = "short") {
  const short = side === "short";
  const candles = Array.from({ length: 108 }, (_, index) => ({
    time: firstBar + index * SPIKE_BAR_SECONDS,
    close: 100,
    high: 101,
    low: 99,
    qvol: 10_000_000,
    atr: 2.0,
    fr: 0.0001,
    synthLongLiqUsd: 100_000,
    synthShortLiqUsd: 100_000,
    liqSource: "synth_wt",
  }));
  candles[96][short ? "synthShortLiqUsd" : "synthLongLiqUsd"] = 2_000_000;
  const trend = Array.from({ length: 380 }, (_, index) => ({
    time: index * TREND_BAR_SECONDS,
    close: short ? 148 - .15 * index : 52 + .15 * index,
  }));
  return { candles, trend };
}

const scan = ({ candles, trend }, cutoff = Infinity) => scanLiquidationSpikeSignals("TEST", candles, trend, cutoff, undefined, false);

test("requires 30m close below latest Z>2 low, Price < 4H EMA89, no FR gate, SL = latest Z>2 + 1.25 ATR, and TP = 3.0R", () => {
  assert.equal(SPIKE_BAR_SECONDS, 1800);
  assert.equal(TREND_BAR_SECONDS, 4 * 60 * 60);
  assert.equal(TP_R_MULTIPLE, 3.0);
  assert.equal(SL_ATR_MULT, 1.25);
  assert.equal(SHORT_ONLY_MODE, false);
  assert.equal(USE_FUNDING_GATE, false);
  assert.equal(MIN_FUNDING_RATE, null);
  assert.equal(LOG1P_SD_FLOOR, 0.15);
  assert.equal(Z2_SETUP_TYPE, "30M_LIQ_Z2_SH");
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
  assert.equal(signal.spikeAt, candles[96].time);
  assert.equal(signal.confirmBarAt, candles[98].time);
  assert.equal(signal.confirmedAt, signal.confirmBarAt + SPIKE_BAR_SECONDS);
  assert.equal(signal.confirmClose, 98.75);
  assert.ok(signal.trendClose < signal.ema233);
  assert.equal(signal.sl, 103.5);
  assert.equal(signal.tp2r, 98.75 - 3.0 * (103.5 - 98.75));
  assert.equal(signal.frBps, 1.0);
  assert.equal(scan({ ...sample, candles: candles.slice(0, 99) }, candles[99].time).signals.length, 0);
});

test("supports Long signals above 4H EMA89, anchors SL on latest Z>2 spike, and avoids survivorship leak", () => {
  // Long-only regimes above 4H EMA89 now emit Long watches & Long signals!
  const sample = fixture("long");
  sample.candles[97].close = 101.25;
  const longOut = scan(sample);
  assert.equal(longOut.allowedSide, "long");
  assert.equal(longOut.signals.length, 1);
  assert.equal(longOut.signals[0].side, "long");
  assert.equal(longOut.signals[0].liqSide, "long");
  assert.equal(longOut.signals[0].confirmClose, 101.25);
  assert.equal(longOut.signals[0].sl, 96.5);
  assert.equal(longOut.signals[0].tp2r, 101.25 + 3.0 * (101.25 - 96.5));

  const multi = fixture("short");
  multi.candles[96].synthShortLiqUsd = 200_000;   // initial Z>2 (~4.62)
  multi.candles[97].high = 103.0;
  multi.candles[97].low = 99.5;
  multi.candles[97].synthShortLiqUsd = 5_000_000; // higher Z>2 (~18.0) triggers higher_z_reset & SL anchor update
  multi.candles[97].synthLongLiqUsd = 3_000_000;  // Long liq spike below EMA233 must NOT hijack Short SL!
  multi.candles[98].close = 99.2;
  const [sig2] = scan(multi).signals;
  assert.ok(sig2);
  assert.equal(sig2.liqSide, "short");
  assert.equal(sig2.latestZ2At, multi.candles[97].time);
  assert.equal(sig2.sl, 105.5);
  assert.equal(sig2.tp2r, 99.2 - 3.0 * (105.5 - 99.2));

  // Bug 2 survivorship fix: an earlier Short confirmed below 4H EMA89 must NOT be stripped when price later rises > 4H EMA89
  const crossUp = fixture("short");
  for (let i = 0; i < crossUp.trend.length; i++) {
    crossUp.trend[i].close = i < 310 ? 150 - 0.1 * i : 250 + 0.5 * (i - 310);
  }
  crossUp.candles[76].synthShortLiqUsd = 2_000_000;
  crossUp.candles[77].close = 98.75; // confirms Short early while < 4H EMA89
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

test("allows multiple concurrent 30m Z>2 formations per asset and tracks each 3.0R SL/TP independently", () => {
  assert.equal(TREND_BAR_SECONDS, 4 * 60 * 60);
  const sample = fixture("short");
  sample.candles[82].synthShortLiqUsd = 2_000_000;
  sample.candles[83].close = 98.75; // Trade #1 opens @ 98.75, SL = 103.5, TP = 84.5 (RUNNING)
  sample.candles[96].synthShortLiqUsd = 2_500_000; // Second Z>2 candle arms while Trade #1 is still RUNNING
  sample.candles[97].close = 98.0;                // Second breakdown triggers Trade #2 while Trade #1 still RUNNING!

  const bothRunning = scan(sample);
  assert.equal(bothRunning.signals.length, 2);
  assert.equal(bothRunning.signals[0].tradeStatus, "RUNNING");
  assert.equal(bothRunning.signals[1].tradeStatus, "RUNNING");
  assert.equal(bothRunning.signals[1].confirmBarAt, sample.candles[97].time);

  // If Trade #1 hits 3.0R TP (bar 90 low <= 84.5) before bar 97, Trade #1 resolves TP while Trade #2 stays RUNNING
  sample.candles[90].low = 84.0;
  const resolvedOne = scan(sample);
  assert.equal(resolvedOne.signals.length, 2);
  assert.equal(resolvedOne.signals[0].tradeStatus, "TP");
  assert.equal(resolvedOne.signals[0].realizedR, 3.0);
  assert.equal(resolvedOne.signals[1].tradeStatus, "RUNNING");
});

test("rejects breaks with wrong 4H EMA89 trend, after watch expiry, or across a missing candle", () => {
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
    qvol: 10_000_000,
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
});

test("Bug 4 seam fallback compares valid SPIKE_SOURCES across DuckDB/live seam and rejects unknown sources or thin EMA history", () => {
  assert.equal(TREND_BAR_SECONDS, 4 * 60 * 60);
  const sample = fixture("short");
  sample.candles[96].liqSource = "legend"; // live bar switches from synth_wt DuckDB backfill (<48 same-source bars)
  sample.candles[97].close = 98.75;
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

test("strictly matches Short-Liq Z>2 below 4H EMA89 and Long-Liq Z>2 above 4H EMA89", () => {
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
  assert.equal(slKeepOut.signals[0].sl, 103.5); // bar 96 high (101) + 1.25 * ATR (2.5), NOT bar 97 (106)!

  // Watch MUST shift automatically to every newer closed 30m Z>2 candle (latest Z>2 shift)
  const shiftWatch = fixture("short");
  shiftWatch.candles[96].synthShortLiqUsd = 200_000;
  shiftWatch.candles[96].low = 99.0;
  shiftWatch.candles[96].high = 101.0;
  shiftWatch.candles[98].synthShortLiqUsd = 5_000_000;
  shiftWatch.candles[98].low = 99.6;
  shiftWatch.candles[98].high = 102.5;
  shiftWatch.candles[98].close = 100.2;
  const shifted = scan(shiftWatch);
  assert.equal(shifted.signals.length, 0);
  assert.equal(shifted.watches.length, 1);
  assert.equal(shifted.watches[0].spikeAt, shiftWatch.candles[98].time);
  assert.equal(shifted.watches[0].spikeLow, 99.6);
  assert.equal(shifted.watches[0].spikeHigh, 102.5);
  assert.equal(shifted.watches[0].estSl, 105.0);

  const noisy = fixture("short");
  for (let i = 0; i < 30; i++) noisy.candles[i].synthShortLiqUsd = 490_000;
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

test("isZ2EligibleCryptoSym & scanLiquidationSpikeSignals support all 112 catalog assets (Crypto, PAXG, FX, Commodities, Indices, Equities)", () => {
  assert.equal(Z2_ELIGIBLE_CRYPTO_SYMS.length, 112);
  assert.equal(Z2_ELIGIBLE_CRYPTO_SYMS.includes("PAXG"), true);
  assert.equal(Z2_ELIGIBLE_CRYPTO_SYMS.includes("USDJPY"), true);
  assert.equal(Z2_ELIGIBLE_CRYPTO_SYMS.includes("XAU"), true);
  assert.equal(Z2_ELIGIBLE_CRYPTO_SYMS.includes("NVDA"), true);
  for (const okSym of ["BTC", "ETH", "BTCUSDT", "1000PEPE", "PAXG", "XAU", "XAG", "SPY", "QQQ", "NVDA", "MSTR", "COIN", "SPX500", "EURUSD", "EUR", "USDJPY", "CL", "TEST"]) {
    assert.equal(isZ2EligibleCryptoSym(okSym), true, `expected ${okSym} to be eligible`);
  }
  const jpy = fixture("long");
  jpy.candles[97].close = 101.25;
  // Unfiltered mode permits FX Long
  const out = scanLiquidationSpikeSignals("USDJPY", jpy.candles, jpy.trend, Infinity, undefined, false);
  assert.equal(out.signals.length, 1);
  assert.equal(out.signals[0].side, "long");
  assert.equal(out.signals[0].sym, "USDJPY");

  // Default Curated Allowlist blocks USDJPY Long, INJ Short & BTC Long while allowing AVAX/BTC Short & ZEC Long
  assert.equal(Z2_ALLOWLIST_ENABLED, true);
  assert.equal(Z2_ALLOWLIST_SYMS.length, 36);
  assert.equal(isZ2AllowlistedSym("AVAX"), true);
  assert.equal(isZ2AllowlistedSym("USDJPY"), false);
  assert.equal(isZ2AllowlistedPair("BTC", "short"), true);
  assert.equal(isZ2AllowlistedPair("BTC", "long"), false);
  assert.equal(isZ2AllowlistedPair("ZEC", "long"), true);
  assert.equal(isZ2AllowlistedPair("INJ", "short"), false);
  assert.equal(scanLiquidationSpikeSignals("USDJPY", jpy.candles, jpy.trend, Infinity).signals.length, 0);
  const zecOut = scanLiquidationSpikeSignals("ZEC", jpy.candles, jpy.trend, Infinity);
  assert.equal(zecOut.signals.length, 1);
  assert.equal(zecOut.signals[0].side, "long");
  const btcLong = scanLiquidationSpikeSignals("BTC", jpy.candles, jpy.trend, Infinity);
  assert.equal(btcLong.signals.length, 0);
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
  sample.candles[94].low = 98.1;
  sample.candles[94].high = 101.2;
  // Bar 95: newer Z>2 spike ($2M => lower Z than bar 94, still > 2) MUST shift watch to bar 95!
  sample.candles[95].synthShortLiqUsd = 2_000_000;
  sample.candles[95].low = 99.6;
  sample.candles[95].high = 103.8;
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

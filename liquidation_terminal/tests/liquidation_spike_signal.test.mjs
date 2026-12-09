import assert from "node:assert/strict";
import test from "node:test";
import {
  CONFIRMATION_BARS,
  SPIKE_BAR_SECONDS,
  TREND_BAR_SECONDS,
  scanLiquidationSpikeSignals,
} from "../ui/src/utils/liquidationSpikeSignal.ts";
import {
  computeBarVwapZ,
  computeLiqZNeg,
  computeSeparateLiqZScores,
  computeSeparateLiqZScoresWithMode,
  extractZScoreSweepRecords,
} from "../ui/src/utils/liqZScore.ts";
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
    synthLongLiqUsd: 100_000,
    synthShortLiqUsd: 100_000,
    liqSource: "synth_of",
  }));
  candles[96][short ? "synthShortLiqUsd" : "synthLongLiqUsd"] = 2_000_000;
  const trend = Array.from({ length: 332 }, (_, index) => ({
    time: index * TREND_BAR_SECONDS,
    close: short ? 148 - .15 * index : 52 + .15 * index,
  }));
  return { candles, trend };
}

const scan = ({ candles, trend }, cutoff = Infinity) => scanLiquidationSpikeSignals("TEST", candles, trend, cutoff);

test("requires a later closed candle, rejects wick-only breaks and uses the last closed 1h EMA89 & EMA233 stack", () => {
  const sample = fixture();
  const { candles } = sample;
  candles[97].low = 98;
  candles[98].close = 98.75;
  const closedBeforeBreak = candles[98].time;
  assert.equal(scan(sample, closedBeforeBreak).signals.length, 0);
  assert.equal(scan(sample, closedBeforeBreak).watches[0].spikeAt, candles[96].time);
  const result = scan(sample, candles[99].time);
  assert.equal(result.signals.length, 1);
  const [signal] = result.signals;
  assert.equal(signal.spikeAt, candles[96].time);
  assert.equal(signal.confirmBarAt, candles[98].time);
  assert.equal(signal.confirmedAt, signal.confirmBarAt + SPIKE_BAR_SECONDS);
  assert.ok(signal.trendCloseAt <= signal.confirmedAt);
  assert.ok(signal.trendClose < signal.ema89 && signal.ema89 < signal.ema233);
  assert.equal(signal.thresholdUsd, 300_000);
  assert.equal(scan({ ...sample, candles: candles.slice(0, 99) }, candles[99].time).signals.length, 0);
});

test("mirrors the rule for a long after a long-liquidation spike and blocks unaligned 1h EMA89/233 stacks", () => {
  const sample = fixture("long");
  sample.candles[97].close = 101.25;
  const [signal] = scan(sample).signals;
  assert.equal(signal.side, "long");
  assert.equal(signal.confirmClose, 101.25);
  assert.ok(signal.trendClose > signal.ema89 && signal.ema89 > signal.ema233);

  // If recent 1h bars bounce slightly above EMA233 while 1h EMA89 is still below 1h EMA233, long is blocked
  const mixedStack = fixture("long");
  mixedStack.trend = Array.from({ length: 332 }, (_, idx) => ({
    time: idx * TREND_BAR_SECONDS,
    close: idx < 318 ? 160 - 0.25 * idx : 115,
  }));
  mixedStack.candles[97].close = 101.25;
  assert.equal(scan(mixedStack).signals.length, 0);
});

test("rejects breaks with the wrong trend, after expiry, or across a missing candle", () => {
  const opposing = fixture();
  opposing.trend = fixture("long").trend;
  opposing.candles[97].close = 98.75;
  assert.equal(scan(opposing).signals.length, 0);

  const expired = fixture();
  expired.candles[96 + CONFIRMATION_BARS + 1].close = 98.75;
  assert.equal(scan(expired).signals.length, 0);

  const gap = fixture();
  gap.candles[98].close = 98.75;
  gap.candles.splice(97, 1);
  assert.equal(scan(gap).signals.length, 0);
});

test("compares the same feed only and rejects a spike without established EMA history", () => {
  const sample = fixture();
  sample.candles[96].liqSource = "legend";
  sample.candles[97].close = 98.75;
  assert.equal(scan(sample).signals.length, 0);
  sample.candles[96].liqSource = "synth_of";
  sample.trend = sample.trend.slice(-100);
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

function fixtureWithFeatures(side = "short", feats) {
  const sample = fixture(side);
  // Attach confluence features to every bar (history bars irrelevant to gate,
  // but the spike bar at index 96 is what the gate evaluates).
  for (const c of sample.candles) Object.assign(c, feats);
  return sample;
}

test("confluence gate is skipped when the feed carries no confirmation features (legacy behaviour)", () => {
  const sample = fixture("short");
  sample.candles[97].close = 98.75;
  const [signal] = scan(sample).signals;
  assert.ok(signal);
  assert.equal(signal.tier, "A"); // ranked by spike strength (2.0M / 0.3M -> 3)
  assert.deepEqual(signal.confluence, []);
});

test("discards a spike with fewer than two aligned confirmations", () => {
  // Only CLV aligns for a short -> 1 confirmation -> gate blocks the watch (even when ordinary atr > 0 is present).
  const sample = fixtureWithFeatures("short", { clv: -0.6, vwz: 0.0, zeroTop: false, atr: 1.5 });
  sample.candles[97].close = 98.75;
  assert.equal(scan(sample).signals.length, 0);
  assert.equal(scan(sample).watches.length, 0);
});

test("arms a watch and tiers B when exactly two confirmations align", () => {
  // CLV + VWZ align for a short -> 2 confirmations -> tier B.
  const sample = fixtureWithFeatures("short", { clv: -0.6, vwz: 1.4, zeroTop: false });
  sample.candles[97].close = 98.75;
  const result = scan(sample);
  assert.equal(result.signals.length, 1);
  const [signal] = result.signals;
  assert.equal(signal.tier, "B");
  assert.equal(signal.confluenceCount, 2);
  assert.deepEqual(signal.confluence.sort(), ["clv", "vwz"]);
});

test("tiers A and records all three confirmations when CLV + VWZ + zero-print align", () => {
  const sample = fixtureWithFeatures("short", { clv: -0.6, vwz: 1.4, zeroTop: true });
  sample.candles[97].close = 98.75;
  const [signal] = scan(sample).signals;
  assert.ok(signal);
  assert.equal(signal.tier, "A");
  assert.equal(signal.confluenceCount, 3);
  assert.deepEqual(signal.confluence.sort(), ["clv", "vwz", "zero"]);
});

test("confluence alignment is side-specific (long uses opposite CLV / VWZ / zeroBot)", () => {
  // A long spike needs clv>0.3, vwz<-1.0, zeroBot. Wrong-side features block it.
  const wrong = fixtureWithFeatures("long", { clv: -0.6, vwz: 1.4, zeroTop: true });
  wrong.candles[97].close = 101.25;
  assert.equal(scan(wrong).signals.length, 0);

  const right = fixtureWithFeatures("long", { clv: 0.6, vwz: -1.4, zeroBot: true });
  right.candles[97].close = 101.25;
  const [signal] = scan(right).signals;
  assert.ok(signal);
  assert.equal(signal.tier, "A");
  assert.deepEqual(signal.confluence.sort(), ["clv", "vwz", "zero"]);
});

test("computes separate long/short liquidation Z-scores and uses each side respectively for liq break", () => {
  // 1. Massive earlier LONG liquidation ($20M at idx 20) does NOT pollute Short-Liq Z-score:
  //    short spike ($500k) breaks lower -> triggers SHORT Liq break with short zScore > 2.
  const shortSample = fixture("short");
  for (let i = 0; i < 96; i++) {
    shortSample.candles[i].synthShortLiqUsd = 90_000 + (i % 5) * 5_000;
    shortSample.candles[i].synthLongLiqUsd = 90_000 + (i % 5) * 5_000;
  }
  shortSample.candles[20].synthLongLiqUsd = 20_000_000;
  shortSample.candles[96].synthShortLiqUsd = 500_000;
  shortSample.candles[96].synthLongLiqUsd = 0;
  shortSample.candles[97].close = 98.75; // breaks below spikeLow
  const sep = computeSeparateLiqZScores(shortSample.candles, 96, 96);
  assert.ok(sep);
  assert.ok(sep.short.z > 2.0, `expected separate short Z > 2, got ${sep.short.z}`);
  assert.ok(sep.long.z < 0, `expected separate long Z < 0, got ${sep.long.z}`);
  const shortOut = scan(shortSample);
  assert.equal(shortOut.signals.length, 1);
  assert.equal(shortOut.signals[0].side, "short");
  assert.ok((shortOut.signals[0].zScore ?? 0) > 2.0);

  // 2. When that side's own 96-bar Z-score <= 2.0 (30 prior 490k bars -> Z = 1.54), do NOT trigger even if >= P95.
  const noisy = fixture("short");
  for (let i = 0; i < 30; i++) noisy.candles[i].synthShortLiqUsd = 490_000;
  noisy.candles[96].synthShortLiqUsd = 500_000;
  noisy.candles[97].close = 98.75;
  const noisyOut = scan(noisy);
  assert.equal(noisyOut.watches.length, 0);
  assert.equal(noisyOut.signals.length, 0);

  // 3. Directional lock: short-liq spike breaking HIGHER never triggers long/short; long-liq breaking LOWER never triggers.
  const wrongBreakShort = fixture("short");
  wrongBreakShort.candles[97].close = 101.25; // breaks above spikeHigh instead of below spikeLow
  assert.equal(scan(wrongBreakShort).signals.length, 0);

  const wrongBreakLong = fixture("long");
  wrongBreakLong.candles[97].close = 98.75; // breaks below spikeLow instead of above spikeHigh
  assert.equal(scan(wrongBreakLong).signals.length, 0);

  // 4. Post-cascade tail resilience: 4 extreme cascades ($350M-$715M) in trailing 96 bars must NOT
  //    flatten a 21x surge ($31.59M vs ~$1.48M baseline) to Z ≈ 0.00σ or trigger on $100 dust.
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

  // 5. Fallback to sweptLongUsd/sweptShortUsd when synth fields are absent.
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

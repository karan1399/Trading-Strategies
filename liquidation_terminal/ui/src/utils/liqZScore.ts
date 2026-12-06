/**
 * Liquidation Z-Score utility.
 *
 * Computes the Z-score of a candle's total liquidation USD (long + short)
 * standardized against the N candles STRICTLY PRECEDING it:
 *
 *   z = (x_t - mean(window)) / std(window)
 *
 * where window = the N candles before the target candle (target excluded).
 * |z| > 2  => extreme liquidation spike
 * |z| > 1  => elevated
 *
 * Shared by the top KPI card, the chart hover HUD, and the chart overlay
 * so the value is always consistent across the terminal.
 */

export interface LiqZResult {
  z: number;
  /** Total liquidation USD (long + short) of the target candle. */
  cur: number;
  /** Number of candles actually used in the rolling window. */
  window: number;
}

/** Signed Z-score for a SINGLE liquidation side (long or short). */
export interface SideLiqZResult {
  /** Signed Z-score: negative = liquidation suppressed (below rolling mean), positive = spike. */
  z: number;
  /** Liquidation USD of the target candle for this side. */
  cur: number;
  window: number;
}

export interface SeparateLiqZResult {
  long: SideLiqZResult;
  short: SideLiqZResult;
}

/**
 * Compute SEPARATE trailing Z-scores for long liquidations and short liquidations.
 */
export function computeSeparateLiqZScores(
  candles: any[] | null | undefined,
  targetIdx: number,
  window = 96,
): SeparateLiqZResult | null {
  const long = computeSideLiqZScore(candles, targetIdx, "long", window);
  const short = computeSideLiqZScore(candles, targetIdx, "short", window);
  if (!long || !short) return null;
  return { long, short };
}

function sideLiq(c: any, side: "long" | "short"): number {
  const primary = c?.[side === "long" ? "synthLongLiqUsd" : "synthShortLiqUsd"];
  if (primary != null && Number.isFinite(Number(primary))) return Math.max(0, Number(primary));
  const fallback = c?.[side === "long" ? "sweptLongUsd" : "sweptShortUsd"];
  return fallback != null && Number.isFinite(Number(fallback)) ? Math.max(0, Number(fallback)) : 0;
}

function candleLiqTotal(c: any): number {
  return sideLiq(c, "long") + sideLiq(c, "short");
}

/**
 * Heavy-tail resilient Z-score on non-negative USD liquidations.
 * Standardizing raw linear USD causes a single prior $300M–$700M cascade to
 * inflate std above $100M, flattening subsequent 20x surges ($31.6M vs $1.5M
 * median) to Z ≈ +0.00σ. Scaling by baseline (median, or p75 if zero-heavy,
 * floored at $1k) inside log1p and winsorizing the upper tail at p90 preserves
 * scale invariance, suppresses sub-$1k dust noise, and keeps both elevated
 * cascades (>+1σ/+2σ) and quiet regimes (<-1σ) informative.
 */
export function robustLogLiqZ(history: readonly number[], cur: number): number {
  if (history.length < 5) return 0;
  const sh = history.map((v) => (Number.isFinite(v) ? Math.max(0, v) : 0)).sort((a, b) => a - b);
  const n = sh.length;
  const p50 = sh[Math.floor(n / 2)];
  const p75 = sh[Math.floor(0.75 * (n - 1))];
  const scale = Math.max(p50 > 0 ? p50 : p75, 1000);
  const yCur = Math.log1p(Math.max(0, Number.isFinite(cur) ? cur : 0) / scale);
  const yHist = sh.map((v) => Math.log1p(v / scale));
  const cap = yHist[Math.floor(0.9 * (n - 1))];
  let sum = 0;
  for (const y of yHist) sum += Math.min(y, cap);
  const mu = sum / n;
  let varSum = 0;
  for (const y of yHist) {
    const wy = Math.min(y, cap);
    varSum += (wy - mu) ** 2;
  }
  const sd = Math.sqrt(varSum / n);
  return (yCur - mu) / Math.max(sd, 0.06);
}

/**
 * Compute the signed liquidation Z-score for ONE side (long or short) of the
 * candle at `targetIdx`, standardized against the N candles STRICTLY preceding
 * it. Unlike the total Z-score, this is signed: a NEGATIVE z means liquidation
 * on this side is suppressed (below the rolling baseline) — the "quiet liquidation"
 * condition used to gate clean 15m BOS-along-HTF-trend entries.
 */
export function computeSideLiqZScore(
  candles: any[] | null | undefined,
  targetIdx: number,
  side: "long" | "short",
  window = 96,
): SideLiqZResult | null {
  if (!candles || candles.length < 2) return null;
  const idx = targetIdx >= 0 && targetIdx < candles.length ? targetIdx : candles.length - 1;
  const cur = sideLiq(candles[idx], side);
  const winStart = Math.max(0, idx - window);
  const arr: number[] = [];
  for (let i = winStart; i < idx; i++) arr.push(sideLiq(candles[i], side));
  if (arr.length < 5) return { z: 0, cur, window: arr.length };
  const z = robustLogLiqZ(arr, cur);
  return { z, cur, window: arr.length };
}

/** Negative-Z result: signed Z plus the suppressed (z < 0) magnitude for a side. */
export function computeLiqZNeg(
  candles: any[] | null | undefined,
  targetIdx: number,
  side: "long" | "short",
  window = 96,
): { z: number; negZ: number; cur: number; window: number; suppressed: boolean } | null {
  const r = computeSideLiqZScore(candles, targetIdx, side, window);
  if (!r) return null;
  const negZ = Math.min(0, r.z);
  return { z: r.z, negZ, cur: r.cur, window: r.window, suppressed: r.z <= -1.0 };
}

/**
 * Compute the liquidation Z-score for the candle at `targetIdx`.
 * Falls back to the last candle if `targetIdx` is out of range.
 */
export function computeLiqZScore(candles: any[] | null | undefined, targetIdx: number, window = 96): LiqZResult | null {
  if (!candles || candles.length < 2) return null;
  const idx = targetIdx >= 0 && targetIdx < candles.length ? targetIdx : candles.length - 1;
  const cur = candleLiqTotal(candles[idx]);
  const winStart = Math.max(0, idx - window);
  const arr: number[] = [];
  for (let i = winStart; i < idx; i++) {
    arr.push(candleLiqTotal(candles[i]));
  }
  if (cur <= 0) return { z: 0, cur, window: arr.length };
  if (arr.length < 5) return { z: 0, cur, window: arr.length };
  const z = robustLogLiqZ(arr, cur);
  return { z, cur, window: arr.length };
}

/** Compute the Z-score series for the full candle array (for chart overlays). */
export function computeLiqZSeries(candles: any[] | null | undefined, window = 96): { time: number; z: number }[] {
  if (!candles || candles.length < 2) return [];
  const out: { time: number; z: number }[] = [];
  for (let i = 0; i < candles.length; i++) {
    const r = computeLiqZScore(candles, i, window);
    out.push({ time: Number(candles[i].time), z: r?.z ?? 0 });
  }
  return out;
}

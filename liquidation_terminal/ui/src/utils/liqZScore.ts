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

function candleLiqTotal(c: any): number {
  return Number(c?.synthLongLiqUsd || 0) + Number(c?.synthShortLiqUsd || 0);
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
  let sum = 0;
  for (const v of arr) sum += v;
  const mean = sum / arr.length;
  let varSum = 0;
  for (const v of arr) varSum += (v - mean) ** 2;
  const std = Math.sqrt(varSum / arr.length);
  const z = std > 1e-9 ? (cur - mean) / std : 0;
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

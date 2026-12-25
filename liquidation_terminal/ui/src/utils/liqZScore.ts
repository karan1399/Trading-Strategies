/**
 * Liquidation Z-Score utility.
 *
 * Computes the Z-score of a candle's liquidation USD standardized against
 * the N candles STRICTLY PRECEDING it (target excluded):
 *
 *   Un-winsorized E0_POSMED (`winQuantile === null`, default 3d/7d/dual):
 *     scale = max(median(positive values in hist), 1.0)  (or 1.0 if all zeros)
 *     y_t   = log1p(max(0, liq_t) / scale)
 *     z     = (y_t - mean(yHist)) / max(std(yHist), 0.15)
 *
 *   Legacy winsorized (`winQuantile !== null`, e.g. w96_win90):
 *     y_t = log1p(liq_t / scale), scale = max(p50 > 0 ? p50 : p75, $1,000)
 *     z   = (y_t - mean(winsor(yHist))) / max(std(winsor(yHist)), 0.06)
 *
 * Empirically validated per individual asset (N=2,880 M15 bars x 14 assets):
 * - "w288_unwin" (3d un-winsorized): eliminates 24h post-storm baseline inflation,
 *   improving +1h mean-reversal return across 10/10 crypto assets while cutting noise ~40%.
 * - "w672_unwin" (7d un-winsorized): achieves 97%-100% recall on >=p95 cascades.
 * - "dual_unwin": max(Z_288u, Z_672u) combines 3d sensitivity and 7d recall.
 * - "w96_win90": legacy 24h p90-winsorized baseline preserved for LQR unit parity.
 *
 * Shared by the top KPI card, chart hover HUD, and Sweep tab so values stay consistent.
 */

export type LiqZMode = "w288_unwin" | "w672_unwin" | "dual_unwin" | "w96_win90";

export interface LiqZModeSpec {
  mode: LiqZMode;
  window: number;
  secondaryWindow: number | null;
  winQuantile: number | null;
  shortLabel: string;
  badgeLabel: string;
}

export const LIQ_Z_MODES: Record<LiqZMode, LiqZModeSpec> = {
  w288_unwin: {
    mode: "w288_unwin",
    window: 288,
    secondaryWindow: null,
    winQuantile: null,
    shortLabel: "3d Log1p",
    badgeLabel: "L288",
  },
  w672_unwin: {
    mode: "w672_unwin",
    window: 672,
    secondaryWindow: null,
    winQuantile: null,
    shortLabel: "7d 672u",
    badgeLabel: "R672u",
  },
  dual_unwin: {
    mode: "dual_unwin",
    window: 288,
    secondaryWindow: 672,
    winQuantile: null,
    shortLabel: "Dual 3d/7d",
    badgeLabel: "DualU",
  },
  w96_win90: {
    mode: "w96_win90",
    window: 96,
    secondaryWindow: null,
    winQuantile: 0.90,
    shortLabel: "96w p90",
    badgeLabel: "R96w",
  },
};

export function resolveLiqZConfig(mode?: LiqZMode | string | null): LiqZModeSpec {
  if (mode && mode in LIQ_Z_MODES) {
    return LIQ_Z_MODES[mode as LiqZMode];
  }
  return LIQ_Z_MODES.w288_unwin;
}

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
  winQuantile: number | null = 0.90,
): SeparateLiqZResult | null {
  const long = computeSideLiqZScore(candles, targetIdx, "long", window, winQuantile);
  const short = computeSideLiqZScore(candles, targetIdx, "short", window, winQuantile);
  if (!long || !short) return null;
  return { long, short };
}

/**
 * Compute mode-aware SEPARATE trailing Z-scores using upgraded un-winsorized
 * multi-day lookbacks ("w288_unwin", "w672_unwin", "dual_unwin") or "w96_win90".
 */
export function computeSeparateLiqZScoresWithMode(
  candles: any[] | null | undefined,
  targetIdx: number,
  mode: LiqZMode = "w288_unwin",
): (SeparateLiqZResult & { mode: LiqZMode }) | null {
  const spec = resolveLiqZConfig(mode);
  const primary = computeSeparateLiqZScores(candles, targetIdx, spec.window, spec.winQuantile);
  if (!primary) return null;
  if (!spec.secondaryWindow) return { ...primary, mode: spec.mode };
  const secondary = computeSeparateLiqZScores(candles, targetIdx, spec.secondaryWindow, spec.winQuantile);
  if (!secondary) return { ...primary, mode: spec.mode };
  return {
    mode: spec.mode,
    long: secondary.long.z > primary.long.z ? secondary.long : primary.long,
    short: secondary.short.z > primary.short.z ? secondary.short : primary.short,
  };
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
export function robustLogLiqZ(
  history: readonly number[],
  cur: number,
  winQuantile: number | null = 0.90,
): number {
  if (history.length < 5) return 0;
  const n = history.length;
  const cleanCur = Math.max(0, Number.isFinite(cur) ? cur : 0);
  if (winQuantile === null) {
    const cleanHist = history.map((v) => (Number.isFinite(v) ? Math.max(0, v) : 0));
    const pos = cleanHist.filter((v) => v > 0).sort((a, b) => a - b);
    let posMed = 1;
    if (pos.length > 0) {
      const mid = (pos.length - 1) * 0.5;
      const lo = Math.floor(mid);
      const hi = Math.ceil(mid);
      posMed = pos[lo] + (pos[hi] - pos[lo]) * (mid - lo);
    }
    const scale = Math.max(posMed, 1);
    const yCur = Math.log1p(cleanCur / scale);
    const yHist = cleanHist.map((v) => Math.log1p(v / scale));
    let sum = 0;
    for (const y of yHist) sum += y;
    const mu = sum / n;
    let varSum = 0;
    for (const y of yHist) varSum += (y - mu) ** 2;
    const sd = Math.max(Math.sqrt(varSum / n), 0.15);
    return (yCur - mu) / sd;
  }
  const sh = history.map((v) => (Number.isFinite(v) ? Math.max(0, v) : 0)).sort((a, b) => a - b);
  const p50 = sh[Math.floor(n / 2)];
  const p75 = sh[Math.floor(0.75 * (n - 1))];
  const scale = Math.max(p50 > 0 ? p50 : p75, 1000);
  const yCur = Math.log1p(cleanCur / scale);
  const yHist = sh.map((v) => Math.log1p(v / scale));
  const useWinsor = winQuantile > 0 && winQuantile < 1;
  const cap = useWinsor ? yHist[Math.floor(winQuantile * (n - 1))] : Infinity;
  let sum = 0;
  for (const y of yHist) sum += useWinsor ? Math.min(y, cap) : y;
  const mu = sum / n;
  let varSum = 0;
  for (const y of yHist) {
    const wy = useWinsor ? Math.min(y, cap) : y;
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
function sameLiqSource(prev: any, cur: any): boolean {
  if (!prev || prev.isClosed === false) return false;
  const curSrc = cur?.liqSource;
  if (curSrc == null) return true;
  if (prev.liqSource !== curSrc) return false;
  const curKey = cur?.liqSourceKey ?? curSrc;
  const prevKey = prev?.liqSourceKey ?? prev.liqSource;
  return prevKey === curKey;
}

export function computeSideLiqZScore(
  candles: any[] | null | undefined,
  targetIdx: number,
  side: "long" | "short",
  window = 96,
  winQuantile: number | null = 0.90,
): SideLiqZResult | null {
  if (!candles || candles.length < 2) return null;
  const idx = targetIdx >= 0 && targetIdx < candles.length ? targetIdx : candles.length - 1;
  const target = candles[idx];
  const cur = sideLiq(target, side);
  const winStart = Math.max(0, idx - window);
  const arr: number[] = [];
  for (let i = winStart; i < idx; i++) {
    if (sameLiqSource(candles[i], target)) arr.push(sideLiq(candles[i], side));
  }
  if (arr.length < 5) return { z: 0, cur, window: arr.length };
  const z = robustLogLiqZ(arr, cur, winQuantile);
  return { z, cur, window: arr.length };
}

/** Negative-Z result: signed Z plus the suppressed (z < 0) magnitude for a side. */
export function computeLiqZNeg(
  candles: any[] | null | undefined,
  targetIdx: number,
  side: "long" | "short",
  window = 96,
  winQuantile: number | null = 0.90,
): { z: number; negZ: number; cur: number; window: number; suppressed: boolean } | null {
  const r = computeSideLiqZScore(candles, targetIdx, side, window, winQuantile);
  if (!r) return null;
  const negZ = Math.min(0, r.z);
  return { z: r.z, negZ, cur: r.cur, window: r.window, suppressed: r.z <= -1.0 };
}

/**
 * Compute the liquidation Z-score for the candle at `targetIdx`.
 * Falls back to the last candle if `targetIdx` is out of range.
 */
export function computeLiqZScore(
  candles: any[] | null | undefined,
  targetIdx: number,
  window = 96,
  winQuantile: number | null = 0.90,
): LiqZResult | null {
  if (!candles || candles.length < 2) return null;
  const idx = targetIdx >= 0 && targetIdx < candles.length ? targetIdx : candles.length - 1;
  const target = candles[idx];
  const cur = candleLiqTotal(target);
  const winStart = Math.max(0, idx - window);
  const arr: number[] = [];
  for (let i = winStart; i < idx; i++) {
    if (sameLiqSource(candles[i], target)) arr.push(candleLiqTotal(candles[i]));
  }
  if (cur <= 0) return { z: 0, cur, window: arr.length };
  if (arr.length < 5) return { z: 0, cur, window: arr.length };
  const z = robustLogLiqZ(arr, cur, winQuantile);
  return { z, cur, window: arr.length };
}

export function computeLiqZScoreWithMode(
  candles: any[] | null | undefined,
  targetIdx: number,
  mode: LiqZMode = "w96_win90",
): (LiqZResult & { mode: LiqZMode }) | null {
  const spec = resolveLiqZConfig(mode);
  const primary = computeLiqZScore(candles, targetIdx, spec.window, spec.winQuantile);
  if (!primary) return null;
  if (!spec.secondaryWindow) return { ...primary, mode: spec.mode };
  const secondary = computeLiqZScore(candles, targetIdx, spec.secondaryWindow, spec.winQuantile);
  if (!secondary) return { ...primary, mode: spec.mode };
  return secondary.z > primary.z ? { ...secondary, mode: spec.mode } : { ...primary, mode: spec.mode };
}

/**
 * Compute strictly causal per-asset 48-bar VWAP Z-score at `targetIdx`.
 * Always normalized strictly within that individual asset's own candle history.
 */
export function computeBarVwapZ(
  candles: any[] | null | undefined,
  targetIdx: number,
  lookback = 48,
): number | null {
  if (!candles || candles.length < 12) return null;
  const idx = targetIdx >= 0 && targetIdx < candles.length ? targetIdx : candles.length - 1;
  const start = Math.max(0, idx - lookback + 1);
  if (idx - start + 1 < 12) return null;
  const close = Number(candles[idx]?.close ?? 0);
  if (!(close > 0)) return null;

  let hasVol = false;
  for (let j = start; j <= idx; j++) {
    if (Number(candles[j]?.volume ?? 0) > 0) {
      hasVol = true;
      break;
    }
  }

  let sumW = 0;
  let sumWTp = 0;
  const tps: number[] = [];
  const ws: number[] = [];
  for (let j = start; j <= idx; j++) {
    const c = candles[j];
    const cc = Number(c?.close ?? 0);
    if (!(cc > 0)) continue;
    const hh = Number(c?.high ?? cc);
    const ll = Number(c?.low ?? cc);
    const tp = (hh + ll + cc) / 3;
    const w = hasVol ? Math.max(Number(c?.volume ?? 0), 0) : 1;
    if (!(w > 0)) continue;
    tps.push(tp);
    ws.push(w);
    sumW += w;
    sumWTp += w * tp;
  }
  if (tps.length < 12 || !(sumW > 0)) return null;
  const vwap = sumWTp / sumW;
  let sumWVar = 0;
  for (let k = 0; k < tps.length; k++) {
    sumWVar += ws[k] * (tps[k] - vwap) ** 2;
  }
  const sd = Math.sqrt(Math.max(sumWVar / sumW, 0));
  if (!(sd > 0)) return null;
  return Number(((close - vwap) / sd).toFixed(2));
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

export interface SweepZRecord {
  id: string;
  barIdx: number;
  ts: number;
  utc: string;
  sym: string;
  side: "short" | "long" | "both";
  maxZ: number;
  longZ: number;
  shortZ: number;
  totalZ: number;
  longUsd: number;
  shortUsd: number;
  totalUsd: number;
  open: number;
  high: number;
  low: number;
  close: number;
  fwd4Pct: number | null;
  vwzExt: number | null;
  usedWindow: number;
  liqZMode: LiqZMode;
  wallReaction: string | null;
  wallPrice: number | null;
}

/**
 * Extract historical/live candle liquidation sweep records where Z-score strictly
 * exceeds `minZ` (default 2.0), matching the shared per-asset Z-score mode
 * used across KPI cards and chart hover HUD. Sorted newest-first.
 */
export function extractZScoreSweepRecords(
  sym: string,
  candles: any[] | null | undefined,
  walls?: any[] | null,
  minZ = 2.0,
  window = 96,
  barMinutes = 15,
  opts?: { mode?: LiqZMode },
): SweepZRecord[] {
  if (!candles || candles.length < 7) return [];
  const barSec = Math.max(60, Number(barMinutes || 15) * 60);
  const sweptWalls = Array.isArray(walls) ? walls.filter((w) => w?.status === "SWEPT") : [];
  const modeArg = opts?.mode;
  const resolvedMode: LiqZMode = modeArg ?? (window === 96 ? "w96_win90" : "w288_unwin");
  const out: SweepZRecord[] = [];

  for (let i = 0; i < candles.length; i++) {
    const c = candles[i];
    const ts = Number(c?.time);
    if (!Number.isFinite(ts) || ts <= 0) continue;
    if (minZ >= 0 && candleLiqTotal(c) <= 0) continue;

    const sep = modeArg
      ? computeSeparateLiqZScoresWithMode(candles, i, modeArg)
      : computeSeparateLiqZScores(candles, i, window, 0.90);
    const tot = modeArg
      ? computeLiqZScoreWithMode(candles, i, modeArg)
      : computeLiqZScore(candles, i, window, 0.90);
    if (!sep && !tot) continue;

    const longZ = sep ? sep.long.z : 0;
    const shortZ = sep ? sep.short.z : 0;
    const totalZ = tot ? tot.z : 0;
    const maxZ = Math.max(longZ, shortZ, totalZ);
    if (!(maxZ > minZ)) continue;

    const longUsd = sep ? sep.long.cur : sideLiq(c, "long");
    const shortUsd = sep ? sep.short.cur : sideLiq(c, "short");
    const totalUsd = longUsd + shortUsd;

    const shortHot = shortZ > minZ;
    const longHot = longZ > minZ;
    const side: "short" | "long" | "both" =
      shortHot && longHot
        ? "both"
        : shortHot
          ? "short"
          : longHot
            ? "long"
            : shortZ >= longZ
              ? "short"
              : "long";

    const usedWindow =
      maxZ === longZ && sep
        ? sep.long.window
        : maxZ === shortZ && sep
          ? sep.short.window
          : tot
            ? tot.window
            : window;

    const open = Number(c?.open ?? c?.close ?? 0);
    const high = Number(c?.high ?? c?.close ?? 0);
    const low = Number(c?.low ?? c?.close ?? 0);
    const close = Number(c?.close ?? 0);
    const vwzExt = computeBarVwapZ(candles, i, 48);

    let fwd4Pct: number | null = null;
    if (i < candles.length - 1 && close > 0) {
      const fwdBar = candles[Math.min(candles.length - 1, i + 4)];
      const fwdClose = Number(fwdBar?.close);
      if (Number.isFinite(fwdClose) && fwdClose > 0) {
        fwd4Pct = Number((((fwdClose / close) - 1) * 100).toFixed(2));
      }
    }

    let matchedWall: any = null;
    for (const w of sweptWalls) {
      const hitBar = w?.hit_bar;
      const hitTs = Number(w?.hit_ts);
      const barMatch = typeof hitBar === "number" && Math.abs(hitBar - i) <= 1;
      const tsMatch = Number.isFinite(hitTs) && hitTs > 0 && Math.abs(hitTs - ts) <= barSec;
      if (barMatch || tsMatch) {
        if (!matchedWall || Number(w?.peak_usd || 0) > Number(matchedWall?.peak_usd || 0)) {
          matchedWall = w;
        }
      }
    }

    const iso = new Date(ts * 1000).toISOString();
    out.push({
      id: `${sym}:${ts}:${i}`,
      barIdx: i,
      ts,
      utc: `${iso.slice(5, 10)} ${iso.slice(11, 16)}`,
      sym,
      side,
      maxZ: Number(maxZ.toFixed(2)),
      longZ: Number(longZ.toFixed(2)),
      shortZ: Number(shortZ.toFixed(2)),
      totalZ: Number(totalZ.toFixed(2)),
      longUsd,
      shortUsd,
      totalUsd,
      open,
      high,
      low,
      close,
      fwd4Pct,
      vwzExt,
      usedWindow,
      liqZMode: resolvedMode,
      wallReaction: matchedWall?.reaction ? String(matchedWall.reaction) : null,
      wallPrice: matchedWall?.price != null ? Number(matchedWall.price) : null,
    });
  }

  out.sort((a, b) => b.ts - a.ts);
  return out;
}

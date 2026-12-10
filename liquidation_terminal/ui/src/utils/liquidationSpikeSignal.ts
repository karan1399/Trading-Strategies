export const Z2_ALLOWLIST_ENABLED = true;

// Curated 36-(sym, side) Allowlist from multi-year 4H OOS (233d) + local DuckDB 30m OOS (100d):
// 21 Crypto Shorts + 5 Metals/Commodity Shorts + 6 Equity/Index Shorts + 4 Dual-Panel Proven Crypto Longs.
export const Z2_CURATED_ALLOWLIST: Record<string, readonly ("short" | "long")[]> = {
  // Crypto Short (21)
  AVAX: ["short"],
  BNB: ["short"],
  LTC: ["short"],
  ETH: ["short"],
  SOL: ["short"],
  LINK: ["short"],
  XLM: ["short"],
  AAVE: ["short"],
  DOT: ["short"],
  BTC: ["short"],
  ADA: ["short"],
  XRP: ["short"],
  DOGE: ["short"],
  "1000PEPE": ["short"],
  "1000SHIB": ["short"],
  "1000BONK": ["short"],
  APT: ["short"],
  SEI: ["short"],
  PENDLE: ["short"],
  FARTCOIN: ["short"],
  PAXG: ["short"],
  // Metals / Commodity Short (5)
  XAG: ["short"],
  XAU: ["short"],
  XPD: ["short"],
  XPT: ["short"],
  COPPER: ["short"],
  // Vetted Equity / Index Short (6)
  NVDA: ["short"],
  COIN: ["short"],
  PLTR: ["short"],
  CRCL: ["short"],
  SNDK: ["short"],
  QQQ: ["short"],
  // Dual-Panel Proven Crypto Long (4)
  ZEC: ["long"],
  UNI: ["long"],
  XMR: ["long"],
  NEAR: ["long"],
};

export const Z2_ALLOWLIST_SYMS: string[] = Object.keys(Z2_CURATED_ALLOWLIST);

function normAllowSym(sym: string): string {
  const raw = String(sym || "").trim().toUpperCase().replace(/\.[A-Z]+$/, "");
  if (raw.endsWith("USDT") && raw.length > 4) return raw.slice(0, -4);
  return raw;
}

export function isZ2AllowlistedSym(sym: string): boolean {
  const clean = normAllowSym(sym);
  return Boolean(clean && Object.hasOwn(Z2_CURATED_ALLOWLIST, clean));
}

export function isZ2AllowlistedPair(sym: string, side: string): boolean {
  const clean = normAllowSym(sym);
  const sd = String(side || "").toLowerCase().trim();
  if (!clean || (sd !== "short" && sd !== "long")) return false;
  const sides = Z2_CURATED_ALLOWLIST[clean];
  return Array.isArray(sides) && sides.includes(sd as "short" | "long");
}

export const SPIKE_BAR_SECONDS = 30 * 60;
export const TREND_BAR_SECONDS = 4 * 60 * 60;
export const SPIKE_LOOKBACK = 96;
export const CONFIRMATION_BARS = 48;
export const TREND_FAST_EMA_PERIOD = 89;
export const TREND_EMA_PERIOD = 89;
export const TP_R_MULTIPLE = 3.0;
export const SUDO_TP_R_MULTIPLE = 1.25;
export const SL_ATR_MULT = 1.25;
export const SHORT_ONLY_MODE = false;
export const USE_FUNDING_GATE = false;
export const MIN_FUNDING_RATE: number | null = null;
export const LOG1P_SD_FLOOR = 0.15;
export const ALLOWLIST_MODE = Z2_ALLOWLIST_ENABLED;
export const Z2_SETUP_TYPE = "30M_LIQ_Z2_SH";
export const TRADE_LOG_STORAGE_KEY = "liquidationSpikeTradeLog.v11";

export const CONFLUENCE_MIN = 0;
export const CLV_GATE = 0.3;
export const VWZ_GATE = 1.0;

const _FX_ALIASES: Record<string, string> = {
  EUR: "EURUSD", GBP: "GBPUSD", JPY: "USDJPY", AUD: "AUDUSD", CAD: "USDCAD", CHF: "USDCHF", NZD: "NZDUSD",
};

function isZ2CryptoEligible(sym: string): boolean {
  const raw = String(sym || "").trim().toUpperCase().replace(/\.[A-Z]+$/, "").replace(/USDT$/, "");
  if (!raw) return false;
  return Boolean(_FX_ALIASES[raw] || raw);
}

export interface PriceCandle {
  time: number;
  open?: number;
  high?: number;
  low?: number;
  close: number;
  qvol?: number;
}

export interface LiquidationCandle extends PriceCandle {
  open?: number;
  high: number;
  low: number;
  qvol: number;
  liqSource: string;
  synthLongLiqUsd: number;
  synthShortLiqUsd: number;
  // Order-flow confirmation features (server-computed, causal). Optional for
  // backward compatibility with feeds that do not yet carry them.
  clv?: number;
  atr?: number;
  vwz?: number;
  fr?: number | null;
  zeroTop?: boolean;
  zeroBot?: boolean;
}

export type SpikeSide = "long" | "short";
export type SpikePolarity = "neg" | "pos";

export function spikePolarity(side: SpikeSide): SpikePolarity {
  return side === "long" ? "neg" : "pos";
}

export const POLARITY_LABEL: Record<SpikePolarity, string> = {
  neg: "NEG",
  pos: "POS",
};
export type LiquidationSource = "legend" | "synth_mv" | "synth_of" | "synth_wt";
export type ConvictionTier = "A" | "B" | "C";

export const SPIKE_SOURCES: Record<LiquidationSource, string> = {
  legend: "CoinGlass reported",
  synth_mv: "Multi-venue estimate",
  synth_of: "Order-flow estimate",
  synth_wt: "Model estimate",
};

export interface LiquidationSpike {
  sym: string;
  side: SpikeSide;
  liqSide?: SpikeSide;
  spikeAt: number;
  spikeHigh: number;
  spikeLow: number;
  latestZ2At?: number;
  latestZ2High?: number;
  latestZ2Low?: number;
  atr?: number;
  estSl?: number;
  estTp2r?: number;
  ema233?: number;
  trendClose?: number;
  thresholdUsd: number;
  liquidationUsd: number;
  source: LiquidationSource;
  zScore?: number;
  frBps?: number | null;
  clusterRank?: number;
  clusterSize?: number;
  clusterCapped?: boolean;
  riskUsd?: number;
  estCostUsd?: number;
}

export type TradeOutcomeStatus = "RUNNING" | "TP" | "SUDO_TP" | "SL";

export interface TradeSpikeSignal extends LiquidationSpike {
  id: string;
  confirmBarAt: number;
  confirmedAt: number;
  confirmClose: number;
  sl: number;
  tp2r: number;
  riskUsdDist: number;
  atr: number;
  latestZ2At: number;
  latestZ2High: number;
  latestZ2Low: number;
  trendCloseAt: number;
  trendClose: number;
  ema89: number;
  ema233: number;
  tradeStatus: TradeOutcomeStatus;
  sudoTpHit?: boolean;
  sudoTpPrice?: number;
  sudoTpAt?: number;
  maxR?: number;
  maeR?: number;
  exitBarAt?: number;
  exitAt?: number;
  exitPrice?: number;
  realizedR?: number;
  confluenceCount: number;
  confluence: ConfluenceKey[];
  conviction: number;
  tier: ConvictionTier;
}

export type ConfluenceKey = "clv" | "vwz" | "zero" | "vpin";

function percentile(sorted: number[], fraction: number) {
  const index = (sorted.length - 1) * fraction;
  const lower = Math.floor(index);
  return sorted[lower] + (sorted[Math.ceil(index)] - sorted[lower]) * (index - lower);
}

function emaTrendSeries(candles: readonly PriceCandle[], cutoff: number) {
  const trend: { closeAt: number; close: number; ema89: number; ema: number }[] = [];
  let count = 0;
  let seed89 = 0;
  let seed233 = 0;
  let ema89 = 0;
  let ema = 0;
  for (const candle of candles) {
    const closeAt = candle.time + TREND_BAR_SECONDS;
    if (closeAt > cutoff) break;
    if (!Number.isFinite(candle.close) || candle.close <= 0) continue;
    count++;
    if (count <= TREND_FAST_EMA_PERIOD) seed89 += candle.close;
    if (count >= TREND_FAST_EMA_PERIOD) {
      ema89 = count === TREND_FAST_EMA_PERIOD
        ? seed89 / TREND_FAST_EMA_PERIOD
        : ema89 + (candle.close - ema89) * (2 / (TREND_FAST_EMA_PERIOD + 1));
    }
    if (count <= TREND_EMA_PERIOD) seed233 += candle.close;
    if (count < TREND_EMA_PERIOD) continue;
    ema = count === TREND_EMA_PERIOD
      ? seed233 / TREND_EMA_PERIOD
      : ema + (candle.close - ema) * (2 / (TREND_EMA_PERIOD + 1));
    trend.push({ closeAt, close: candle.close, ema89, ema });
  }
  return trend;
}

const liqField = {
  // A short-liquidation squeeze that fails supports a short setup. A long flush that fails supports a long setup.
  short: "synthShortLiqUsd",
  long: "synthLongLiqUsd",
} as const;

/**
 * Evaluate order-flow confluence for a candidate spike bar. Returns the list of
 * confirmations that align with the setup side, plus whether the bar carries
 * enough features to apply the confluence gate at all.
 */
function evaluateConfluence(
  bar: LiquidationCandle,
  side: SpikeSide,
): { keys: ConfluenceKey[]; hasFeatures: boolean } {
  const keys: ConfluenceKey[] = [];
  const short = side === "short";
  // CLV: closed location value aligned with the setup direction.
  if (typeof bar.clv === "number" && Number.isFinite(bar.clv)) {
    if (short ? bar.clv < -CLV_GATE : bar.clv > CLV_GATE) keys.push("clv");
  }
  // VWZ48: price extended away from the 48-bar VWAP in the setup direction.
  if (typeof bar.vwz === "number" && Number.isFinite(bar.vwz)) {
    if (short ? bar.vwz > VWZ_GATE : bar.vwz < -VWZ_GATE) keys.push("vwz");
  }
  // Finished-auction zero-print at the relevant extreme.
  if (short ? bar.zeroTop === true : bar.zeroBot === true) keys.push("zero");
  // VPIN-style informed-flow / extreme range-expansion toxicity confirmation:
  // never auto-grant on ordinary `atr > 0` candles (which would bypass CONFLUENCE_MIN=2).
  const vpinRank = (bar as { vpinRank?: unknown }).vpinRank;
  if (typeof vpinRank === "number" && Number.isFinite(vpinRank) && vpinRank >= 0.72) {
    keys.push("vpin");
  } else if (
    typeof bar.atr === "number" &&
    Number.isFinite(bar.atr) &&
    bar.atr > 0 &&
    keys.includes("clv") &&
    bar.high - bar.low >= 2.2 * bar.atr
  ) {
    keys.push("vpin");
  }
  const hasFeatures = keys.length > 0 ||
    (typeof bar.clv === "number" && Number.isFinite(bar.clv)) ||
    (typeof bar.vwz === "number" && Number.isFinite(bar.vwz)) ||
    bar.zeroTop === true || bar.zeroBot === true;
  return { keys, hasFeatures };
}

function tierFor(confluenceCount: number, hasFeatures: boolean, liquidationUsd: number, thresholdUsd: number): { conviction: number; tier: ConvictionTier } {
  if (!hasFeatures) {
    // Baseline behaviour: no confirmation features -> rank by spike strength only.
    const strength = thresholdUsd > 0 ? liquidationUsd / thresholdUsd : 1;
    const conviction = Math.min(3, Math.round(strength));
    return { conviction, tier: conviction >= 3 ? "A" : conviction >= 2 ? "B" : "C" };
  }
  const conviction = confluenceCount;
  const tier: ConvictionTier = conviction >= 3 ? "A" : conviction >= 2 ? "B" : "C";
  return { conviction, tier };
}

export interface LiqZScanSpec {
  window: number;
  secondaryWindow: number | null;
  winQuantile: number | null;
}

const DEFAULT_LIQ_Z_SPEC: LiqZScanSpec = {
  window: 288,
  secondaryWindow: null,
  winQuantile: null,
};

function computeSideRobustLogZ(
  chronologicalValues: readonly number[],
  cur: number,
  win: number,
  winQuantile: number | null,
): number {
  const slice = chronologicalValues.slice(-win).filter((v) => Number.isFinite(v) && v >= 0);
  const n = slice.length;
  if (n < 5) return 0;
  const cleanCur = Math.max(0, Number.isFinite(cur) ? cur : 0);
  if (winQuantile === null) {
    // E0_POSMED_W288: keep parity with liqZScore.ts & liq_z2_tracker.py (self-contained for Node ESM tests)
    const pos = slice.filter((v) => v > 0).sort((a, b) => a - b);
    let posMed = 1;
    if (pos.length > 0) {
      const mid = (pos.length - 1) * 0.5;
      const lo = Math.floor(mid);
      const hi = Math.ceil(mid);
      posMed = pos[lo] + (pos[hi] - pos[lo]) * (mid - lo);
    }
    const scale = Math.max(posMed, 1);
    const yCur = Math.log1p(cleanCur / scale);
    const yHist = slice.map((v) => Math.log1p(v / scale));
    let sum = 0;
    for (const y of yHist) sum += y;
    const mu = sum / n;
    let varSum = 0;
    for (const y of yHist) varSum += (y - mu) ** 2;
    const sd = Math.max(Math.sqrt(varSum / n), LOG1P_SD_FLOOR);
    return (yCur - mu) / sd;
  }
  const sh = [...slice].sort((a, b) => a - b);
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

function computeLocalAtr14(candles: readonly LiquidationCandle[]): number[] {
  const n = candles.length;
  const out = new Array<number>(n).fill(0);
  if (n === 0) return out;
  const tr = new Array<number>(n).fill(0);
  for (let i = 0; i < n; i++) {
    const hi = Number(candles[i].high || 0);
    const lo = Number(candles[i].low || 0);
    const hl = Math.max(0, hi - lo);
    if (i === 0) tr[i] = hl;
    else {
      const pc = Number(candles[i - 1].close || 0);
      tr[i] = Math.max(hl, Math.abs(hi - pc), Math.abs(lo - pc));
    }
  }
  const seedEnd = Math.min(n, 14);
  let sum = 0;
  for (let i = 0; i < seedEnd; i++) {
    sum += tr[i];
    out[i] = sum / (i + 1);
  }
  for (let i = 14; i < n; i++) {
    out[i] = (out[i - 1] * 13 + tr[i]) / 14;
  }
  return out;
}

function advanceTradeOnBar(
  active: TradeSpikeSignal,
  bar: LiquidationCandle,
  confirmAt: number,
  sudoMultiple = SUDO_TP_R_MULTIPLE,
): boolean {
  const isLong = active.side === "long";
  const dSign = isLong ? 1 : -1;
  const dist = Math.max(Math.abs(active.confirmClose - active.sl), 1e-9);
  const advPx = isLong ? bar.low : bar.high;
  const advR = Math.min(0, ((advPx - active.confirmClose) * dSign) / dist);
  active.maeR = Math.min(Number(active.maeR ?? 0), advR);

  const hitSl = isLong ? bar.low <= active.sl : bar.high >= active.sl;
  if (hitSl) {
    active.tradeStatus = active.sudoTpHit ? "SUDO_TP" : "SL";
    active.exitBarAt = bar.time;
    active.exitAt = confirmAt;
    active.exitPrice = active.sl;
    active.realizedR = -1.0;
    return true;
  }

  const favPx = isLong ? bar.high : bar.low;
  const favR = ((favPx - active.confirmClose) * dSign) / dist;
  if (favR > Number(active.maxR ?? 0)) {
    active.maxR = favR;
  }
  if (!active.sudoTpHit && Number(active.maxR ?? 0) >= sudoMultiple) {
    active.sudoTpHit = true;
    active.sudoTpAt = confirmAt;
  }

  const hitTp = isLong ? bar.high >= active.tp2r : bar.low <= active.tp2r;
  if (hitTp) {
    active.tradeStatus = "TP";
    active.sudoTpHit = true;
    if (!active.sudoTpAt) active.sudoTpAt = confirmAt;
    active.maxR = Math.max(Number(active.maxR ?? 0), TP_R_MULTIPLE);
    active.exitBarAt = bar.time;
    active.exitAt = confirmAt;
    active.exitPrice = active.tp2r;
    active.realizedR = TP_R_MULTIPLE;
    return true;
  }
  return false;
}

/**
 * Catch up a previously confirmed RUNNING signal across newer 30m bars (e.g. after localhost shutdown).
 */
export function reconcileTradeAgainstCandles(
  signal: TradeSpikeSignal,
  candles: readonly LiquidationCandle[],
  cutoff: number,
): TradeSpikeSignal {
  if (signal.tradeStatus !== "RUNNING" || !candles.length) return signal;
  const copy: TradeSpikeSignal = { ...signal };
  const lastSeenBar = Number(copy.exitBarAt ?? copy.confirmBarAt ?? 0);
  for (let i = 0; i < candles.length; i++) {
    const bar = candles[i];
    if (bar.time <= lastSeenBar || bar.time > cutoff) continue;
    const isClosed = i + 1 < candles.length && bar.time + SPIKE_BAR_SECONDS <= cutoff;
    const barTs = isClosed ? bar.time + SPIKE_BAR_SECONDS : cutoff;
    if (advanceTradeOnBar(copy, bar, barTs)) break;
  }
  return copy;
}

export function scanLiquidationSpikeSignals(
  sym: string,
  candles: readonly LiquidationCandle[],
  oneHourCandles: readonly PriceCandle[],
  cutoff: number,
  liqZSpec: LiqZScanSpec = DEFAULT_LIQ_Z_SPEC,
  respectAllowlist = ALLOWLIST_MODE,
) {
  if (!isZ2CryptoEligible(sym) || (respectAllowlist && !isZ2AllowlistedSym(sym))) {
    return {
      signals: [] as TradeSpikeSignal[],
      watches: [] as LiquidationSpike[],
      eligibleBars: 0,
      trendReady: false,
      lastClosedAt: null as number | null,
      allowedSide: null as SpikeSide | null,
      latestEma233: 0,
      latestPrice: 0,
      latestFrBps: null as number | null,
    };
  }
  const allowedScanSides = (["short", "long"] as const).filter(
    (s) => (!SHORT_ONLY_MODE || s === "short") && (!respectAllowlist || isZ2AllowlistedPair(sym, s)),
  );
  if (!allowedScanSides.length) {
    return {
      signals: [] as TradeSpikeSignal[],
      watches: [] as LiquidationSpike[],
      eligibleBars: 0,
      trendReady: false,
      lastClosedAt: null as number | null,
      allowedSide: null as SpikeSide | null,
      latestEma233: 0,
      latestPrice: 0,
      latestFrBps: null as number | null,
    };
  }
  const signals: TradeSpikeSignal[] = [];
  const watches: Partial<Record<SpikeSide, LiquidationSpike & { _conf: ConfluenceKey[]; _hasFeat: boolean }>> = {};
  const trend = emaTrendSeries(oneHourCandles, cutoff);
  const localAtr = computeLocalAtr14(candles);
  let trendIndex = -1;
  let lastClosedAt: number | null = null;
  let eligibleBars = 0;
  type Z2Bar = { ts: number; high: number; low: number; z: number; liqSide: SpikeSide; usd: number; thr: number; source: LiquidationSource };
  const latestZ2BySide: Partial<Record<SpikeSide, Z2Bar>> = {};
  let openTradeIndices: number[] = [];

  // A successor provides an additional guard against consuming the API's forming candle.
  for (let index = 0; index + 1 < candles.length; index++) {
    const bar = candles[index];
    const confirmAt = bar.time + SPIKE_BAR_SECONDS;
    if (confirmAt > cutoff) break;
    if (lastClosedAt !== null && bar.time !== lastClosedAt) {
      delete watches.short;
      delete watches.long;
      delete latestZ2BySide.short;
      delete latestZ2BySide.long;
      openTradeIndices = [];
    }
    lastClosedAt = confirmAt;
    while (trendIndex + 1 < trend.length && trend[trendIndex + 1].closeAt <= confirmAt) trendIndex++;
    const htf = trend[trendIndex];
    const hasFreshTrend = htf && confirmAt - htf.closeAt <= 2 * TREND_BAR_SECONDS;
    const isBearTrend = Boolean(hasFreshTrend && htf.close < htf.ema && bar.close < htf.ema);
    const isBullTrend = Boolean(hasFreshTrend && htf.close > htf.ema && bar.close > htf.ema);

    // Track independent SL / SUDO TP (+1.25R) / FULL TP (3.0R) outcomes for all active RUNNING positions
    // while still permitting fresh 30m Z>2 watches and entries to form concurrently.
    if (openTradeIndices.length > 0) {
      const stillOpen: number[] = [];
      for (const idxPos of openTradeIndices) {
        const active = signals[idxPos];
        if (!active) continue;
        if (!advanceTradeOnBar(active, bar, confirmAt)) {
          stillOpen.push(idxPos);
        }
      }
      openTradeIndices = stillOpen;
    }
    const barAtr = typeof bar.atr === "number" && Number.isFinite(bar.atr) && bar.atr > 0
      ? bar.atr
      : localAtr[index] > 0
      ? localAtr[index]
      : Math.max(bar.high - bar.low, bar.close * 0.002);

    // Evaluate whether THIS closed 30m bar triggers Short-Liq Z > 2.0 (F3 Short-Only)
    const curZ2BySide: Partial<Record<SpikeSide, Z2Bar>> = {};
    if (Object.hasOwn(SPIKE_SOURCES, bar.liqSource) && Number.isFinite(bar.qvol) && bar.qvol > 0) {
      const maxLookback = Math.max(SPIKE_LOOKBACK, liqZSpec.secondaryWindow ?? liqZSpec.window);
      const earliest = bar.time - maxLookback * SPIKE_BAR_SECONDS;
      const allHistory = candles.slice(Math.max(0, index - maxLookback), index)
        .filter((previous) =>
          previous.time >= earliest &&
          Object.hasOwn(SPIKE_SOURCES, previous.liqSource) &&
          Number.isFinite(previous.qvol) &&
          previous.qvol > 0);
      const sameSourceHistory = allHistory.filter((previous) => previous.liqSource === bar.liqSource);
      const recent96Earliest = bar.time - SPIKE_LOOKBACK * SPIKE_BAR_SECONDS;
      const sameRecent96 = sameSourceHistory.filter((previous) => previous.time >= recent96Earliest);
      const useSameSource = sameRecent96.length >= 48;
      const history = useSameSource ? sameSourceHistory : allHistory;
      const recent96 = useSameSource
        ? sameRecent96
        : allHistory.filter((previous) => previous.time >= recent96Earliest);
      if (recent96.length >= 48) {
        const turnover = recent96.map((previous) => previous.qvol).sort((a, b) => a - b);
        const minNotional = 0.0025 * percentile(turnover, 0.50);
        let hasBaseline = false;
        const scanSides = allowedScanSides;
        for (const sSide of scanSides) {
          const field = liqField[sSide];
          const recentVals = recent96.map((previous) => previous[field as keyof LiquidationCandle])
            .filter((value): value is number => typeof value === "number" && Number.isFinite(value) && value >= 0)
            .sort((a, b) => a - b);
          if (recentVals.length < 48 || recentVals.filter((value) => value > 0).length < 10) continue;
          hasBaseline = true;
          const thresholdUsd = Math.max(percentile(recentVals, 0.95), minNotional);
          const liquidationUsd = bar[field as keyof LiquidationCandle] as number;
          if (!Number.isFinite(liquidationUsd) || liquidationUsd < minNotional) continue;
          const rawSideVals = history.map((previous) => previous[field as keyof LiquidationCandle])
            .filter((value): value is number => typeof value === "number" && Number.isFinite(value) && value >= 0);
          const zPrimary = computeSideRobustLogZ(rawSideVals, liquidationUsd, liqZSpec.window, liqZSpec.winQuantile);
          const sideZ = liqZSpec.secondaryWindow
            ? Math.max(zPrimary, computeSideRobustLogZ(rawSideVals, liquidationUsd, liqZSpec.secondaryWindow, liqZSpec.winQuantile))
            : zPrimary;
          if (sideZ > 2.0) {
            curZ2BySide[sSide] = {
              ts: bar.time,
              high: bar.high,
              low: bar.low,
              z: sideZ,
              liqSide: sSide,
              usd: liquidationUsd,
              thr: thresholdUsd,
              source: bar.liqSource as LiquidationSource,
            };
          }
        }
        if (hasBaseline) eligibleBars++;
      }
    }

    // Step 1: Check pending watches for closed-candle breakdown entry (30m Liq Z>2 Short-Only < 4H EMA89, no FR gate)
    // SHORT: Price < 4H EMA89 AND closed below low of latest 30m Short-Liq Z>2 candle
    //        Entry = bar.close | SL = latest S-Liq Z>2 candle high + 1.25*ATR | TP = 3.0R
    const activeSides = allowedScanSides;
    for (const side of activeSides) {
      const watch = watches[side];
      if (!watch) continue;
      const isShort = side === "short";
      const barsAgo = (bar.time - watch.spikeAt) / SPIKE_BAR_SECONDS;
      const trendOk = isShort ? isBearTrend : isBullTrend;
      const broke = isShort ? bar.close < watch.spikeLow : bar.close > watch.spikeHigh;

      if (barsAgo <= CONFIRMATION_BARS && broke && trendOk) {
        const hasCausalFr = typeof bar.fr === "number" && Number.isFinite(bar.fr);
        const frBps = hasCausalFr ? Number((bar.fr! * 10000).toFixed(3)) : null;
        const frPass = !USE_FUNDING_GATE || MIN_FUNDING_RATE === null ||
          (hasCausalFr && (isShort ? bar.fr! > MIN_FUNDING_RATE : bar.fr! < -MIN_FUNDING_RATE));
        if (frPass) {
          const sideLatestZ2 = curZ2BySide[side] ?? latestZ2BySide[side];
          const slZ2At = sideLatestZ2 ? sideLatestZ2.ts : watch.spikeAt;
          const slZ2High = sideLatestZ2 ? sideLatestZ2.high : watch.spikeHigh;
          const slZ2Low = sideLatestZ2 ? sideLatestZ2.low : watch.spikeLow;
          const entry = bar.close;
          const sl = isShort ? slZ2High + SL_ATR_MULT * barAtr : slZ2Low - SL_ATR_MULT * barAtr;
          const risk = Math.abs(sl - entry);
          const dSign = isShort ? -1 : 1;
          const sudoTpPrice = entry + dSign * risk * SUDO_TP_R_MULTIPLE;
          if (risk > 0) {
            const tp2r = isShort ? entry - TP_R_MULTIPLE * risk : entry + TP_R_MULTIPLE * risk;
            const conf = evaluateConfluence(bar, side);
            const tier: ConvictionTier = (watch.zScore ?? 0) >= 3.0 ? "A" : "B";
            signals.push({
              ...watch,
              id: `${sym}:${side}:${watch.spikeAt}`,
              confirmBarAt: bar.time,
              confirmedAt: confirmAt,
              confirmClose: entry,
              sl,
              tp2r,
              sudoTpHit: false,
              sudoTpPrice,
              maxR: 0,
              maeR: 0,
              riskUsdDist: risk,
              atr: barAtr,
              latestZ2At: slZ2At,
              latestZ2High: slZ2High,
              latestZ2Low: slZ2Low,
              trendCloseAt: htf.closeAt,
              trendClose: htf.close,
              ema89: htf.ema89,
              ema233: htf.ema,
              frBps,
              tradeStatus: "RUNNING",
              confluenceCount: conf.keys.length,
              confluence: conf.keys,
              conviction: conf.keys.length,
              tier,
            } as TradeSpikeSignal);
            openTradeIndices.push(signals.length - 1);
          }
        }
        delete watches[side];
        continue;
      }

      if (!trendOk || barsAgo >= CONFIRMATION_BARS) {
        delete watches[side];
      }
    }

    // Step 2: Shift active watch to the latest closed 30m trend-aligned Z>2 candle.
    const watchFrBps = typeof bar.fr === "number" && Number.isFinite(bar.fr) ? Number((bar.fr * 10000).toFixed(3)) : null;
    if (allowedScanSides.includes("short") && isBearTrend && curZ2BySide.short) {
      const z2 = curZ2BySide.short;
      latestZ2BySide.short = z2;
      {
        const estSl = z2.high + SL_ATR_MULT * barAtr;
        const estRisk = Math.max(1e-9, estSl - z2.low);
        const conf = evaluateConfluence(bar, "short");
        watches.short = {
          sym,
          side: "short",
          liqSide: "short",
          spikeAt: z2.ts,
          spikeHigh: z2.high,
          spikeLow: z2.low,
          latestZ2At: z2.ts,
          latestZ2High: z2.high,
          latestZ2Low: z2.low,
          atr: barAtr,
          estSl,
          estTp2r: z2.low - TP_R_MULTIPLE * estRisk,
          ema233: htf.ema,
          trendClose: htf.close,
          thresholdUsd: z2.thr,
          liquidationUsd: z2.usd,
          source: z2.source,
          zScore: Number.isFinite(z2.z) ? Number(z2.z.toFixed(2)) : 99,
          frBps: watchFrBps,
          _conf: conf.keys,
          _hasFeat: conf.hasFeatures,
        };
      }
    }
    if (allowedScanSides.includes("long") && isBullTrend && curZ2BySide.long) {
      const z2 = curZ2BySide.long;
      latestZ2BySide.long = z2;
      {
        const estSl = z2.low - SL_ATR_MULT * barAtr;
        const estRisk = Math.max(1e-9, z2.high - estSl);
        const conf = evaluateConfluence(bar, "long");
        watches.long = {
          sym,
          side: "long",
          liqSide: "long",
          spikeAt: z2.ts,
          spikeHigh: z2.high,
          spikeLow: z2.low,
          latestZ2At: z2.ts,
          latestZ2High: z2.high,
          latestZ2Low: z2.low,
          atr: barAtr,
          estSl,
          estTp2r: z2.high + TP_R_MULTIPLE * estRisk,
          ema233: htf.ema,
          trendClose: htf.close,
          thresholdUsd: z2.thr,
          liquidationUsd: z2.usd,
          source: z2.source,
          zScore: Number.isFinite(z2.z) ? Number(z2.z.toFixed(2)) : 99,
          frBps: watchFrBps,
          _conf: conf.keys,
          _hasFeat: conf.hasFeatures,
        };
      }
    }
  }
  // Update still-running trades against the forming bar's intrabar range (never opening new entries intrabar)
  if (openTradeIndices.length > 0 && candles.length > 0) {
    const formingBar = candles[candles.length - 1];
    if (formingBar && formingBar.time <= cutoff) {
      for (const idxPos of openTradeIndices) {
        const active = signals[idxPos];
        if (!active) continue;
        advanceTradeOnBar(active, formingBar, cutoff);
      }
    }
  }
  const latestTrend = trend[trendIndex];
  const trendReady = latestTrend && lastClosedAt !== null && lastClosedAt - latestTrend.closeAt <= 2 * TREND_BAR_SECONDS;
  let lastEvalBar: LiquidationCandle | null = null;
  for (let i = candles.length - 1; i >= 0; i--) {
    if (candles[i].time + SPIKE_BAR_SECONDS <= cutoff) {
      lastEvalBar = candles[i];
      break;
    }
  }
  const latestEma233 = latestTrend?.ema ?? 0;
  const latestPrice = lastEvalBar?.close ?? latestTrend?.close ?? 0;
  const latestFrBps =
    typeof lastEvalBar?.fr === "number" && Number.isFinite(lastEvalBar.fr)
      ? Number((lastEvalBar.fr * 10000).toFixed(3))
      : null;
  const rawAllowedSide: SpikeSide | null =
    trendReady && latestEma233 > 0 && latestPrice > 0
      ? (latestPrice < latestEma233 ? "short" : latestPrice > latestEma233 ? "long" : null)
      : null;
  const allowedSide: SpikeSide | null =
    rawAllowedSide && allowedScanSides.includes(rawAllowedSide) ? rawAllowedSide : null;

  const cleanWatches: LiquidationSpike[] = Object.values(watches)
    .map(({ _conf: _c, _hasFeat: _f, ...w }) => w)
    .filter((w) => (!w.liqSide || w.liqSide === w.side) && allowedScanSides.includes(w.side) && (!allowedSide || w.side === allowedSide));
  const alignedSignals = signals.filter((s) => (!s.liqSide || s.liqSide === s.side) && allowedScanSides.includes(s.side));
  return {
    signals: alignedSignals,
    watches: cleanWatches,
    eligibleBars,
    trendReady: Boolean(trendReady),
    lastClosedAt,
    allowedSide,
    latestEma233,
    latestPrice,
    latestFrBps,
  };
}

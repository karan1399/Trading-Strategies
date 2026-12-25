export const Z2_ALLOWLIST_ENABLED = false;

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
export const CONFIRMATION_BARS = 12;
export const TREND_FAST_EMA_PERIOD = 89;
export const TREND_EMA_PERIOD = 233;
export const TP_R_MULTIPLE = 3.0;
export const SUDO_TP_R_MULTIPLE = 1.25;
export const STEP3_TRAIL_PARAMS = {
  beTriggerR: 1.5,
  beLockR: -0.65,
  midTriggerR: 2.0,
  midLockR: 0.35,
  runnerTriggerR: 3.0,
  runnerFloorR: 1.5,
  runnerAtrMult: 1.5,
} as const;
export const SL_ATR_MULT = 2.25;
export const Z2_SHORT_MIN_Z = 1.3;
export const Z2_SHORT_MIN_MOD_Z = 2.0;
export const Z2_LONG_MIN_Z = 3.0;
export const Z2_MAX_SPK_RANGE_ATR: number | null = null;
export const Z2_MIN_VOL_Z = 1.0;
export const Z2_CONFIRM_MIN_VOL_Z = 0.5;
export const Z2_MAX_EMA233_ATR = 50.0;
export const Z2_MAX_EMA233_PCT = 0.15;
export const Z2_CUSUM_CORE_MIN = 2.5;
export const Z2_CUSUM_RESCUE_MIN = 3.0;
export const Z2_CRYPTO_MIN_LIQ_USD = 5000.0;
export const Z2_INDEX_MIN_LIQ_USD = 5000.0;
export const Z2_MAX_PRE1H_MOVE_ATR = 1.5;
export const Z2_MAX_VWZ_CHASE_EXT = 2.25;
export const Z2_CROWDING_SHORT_TOP_LS = 1.50;
export const Z2_CROWDING_LONG_TOP_LS = 0.85;
export const Z2_A_PLUS_RISK_MULT = 1.35;
export const Z2_STD_RISK_MULT = 0.78;
export const Z2_COUNTER_EMA_RISK_MULT = 0.65;
export const Z2_MARKOV_EMA_PERIOD = 39;
export const Z2_MARKOV_ATR_PERIOD = 14;

const _CRYPTO_Z2_SET = new Set<string>([
  "BTC", "ETH", "SOL", "XRP", "BNB", "DOGE", "ADA", "AVAX", "LINK", "LTC",
  "DOT", "UNI", "AAVE", "BCH", "NEAR", "XLM", "XMR", "INJ", "SUI", "HYPE",
  "1000PEPE", "1000SHIB", "1000BONK", "WIF", "ZEC", "TAO", "TRX", "APT", "ARB", "OP",
  "TIA", "SEI", "HBAR", "WLD", "ENA", "PENDLE", "RENDER", "ONDO", "TRUMP", "FARTCOIN",
  "PAXG", "ATOM", "DASH", "FIL", "GRT", "NEO", "VET", "YFI", "ZRX",
]);

const _INDEX_Z2_SET = new Set<string>([
  "SPY", "QQQ", "IWM", "SOXL", "SOXS", "TQQQ", "SMH", "XLE", "GDX", "IBIT",
  "EWY", "EWJ", "KORU",
  "SP500", "NDX100", "US30", "GER30", "JP225", "HK50", "US2000", "UK100", "AU200", "FR40",
  "STOXX50", "SWISS20", "NETH25", "CHINA50",
]);

function pre1hConfirmOk(
  candles: readonly LiquidationCandle[],
  idx: number,
  side: SpikeSide,
  barTime: number,
  closePx: number,
  atrVal: number,
): boolean {
  if (idx < 1 || atrVal <= 0 || closePx <= 0) return true;
  let prevClose: number | null = null;
  for (const back of [2, 1] as const) {
    const j = idx - back;
    if (j >= 0) {
      const dt = barTime - Number(candles[j]?.time ?? 0);
      if (dt > 0 && dt <= 2 * SPIKE_BAR_SECONDS + 60) {
        const cPx = Number(candles[j]?.close ?? 0);
        if (Number.isFinite(cPx) && cPx > 0) {
          prevClose = cPx;
          break;
        }
      }
    }
  }
  if (prevClose === null) return true;
  const mvAtr = (side === "short" ? prevClose - closePx : closePx - prevClose) / atrVal;
  return mvAtr <= Z2_MAX_PRE1H_MOVE_ATR;
}

export const SQZ_VOL_LOOKBACK = 48;
export const SQZ_ATRP_LOOKBACK = 60;
export const SQZ_ATRP_MAX = 0.30;
export const SQZ_BREAK_LOOKBACK = 8;
export const SQZ_MIN_VOL_Z = 1.0;
export const SQZ_MAX_RANGE_ATR = 2.25;
export const SQZ_SL_ATR_MULT = 1.75;
export const SQZ_TP_R_MULTIPLE = 2.5;
export const SQZ_COOLDOWN_BARS = 8;

export const SHORT_ONLY_MODE = false;
export const USE_FUNDING_GATE = false;
export const MIN_FUNDING_RATE: number | null = null;
export const LOG1P_SD_FLOOR = 0.15;
export const ALLOWLIST_MODE = Z2_ALLOWLIST_ENABLED;
export const Z2_SETUP_TYPE = "30M_DUAL_Z2_SQZ";
export const TRADE_LOG_STORAGE_KEY = "liquidationSpikeTradeLog.v14";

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
  isClosed?: boolean;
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
  isClosed?: boolean;
  strategyZ?: {
    version: string;
    long: { z: number; modZ?: number; eligible: boolean; minNotionalUsd: number } | null;
    short: { z: number; modZ?: number; eligible: boolean; minNotionalUsd: number } | null;
  };
  // Order-flow confirmation features (server-computed, causal). Optional for
  // backward compatibility with feeds that do not yet carry them.
  clv?: number;
  atr?: number;
  vwz?: number;
  fr?: number | null;
  topLs?: number | null;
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
export type LiquidationSource = "legend" | "synth_mv" | "synth_of" | "synth_of_runtime" | "synth_wt" | "fx_swept_pools";
export type ConvictionTier = "A+" | "A" | "B" | "C";

export const SPIKE_SOURCES: Record<LiquidationSource, string> = {
  legend: "CoinGlass reported",
  synth_mv: "Multi-venue estimate",
  synth_of: "Order-flow estimate",
  synth_of_runtime: "Runtime order-flow estimate",
  synth_wt: "Model estimate",
  fx_swept_pools: "FX swept liquidity pools",
};

export type SetupTag = "Z2" | "SQZ";

export interface LiquidationSpike {
  sym: string;
  side: SpikeSide;
  liqSide?: SpikeSide;
  setupTag?: SetupTag;
  slAtrMult?: number;
  tpRMult?: number;
  atrp?: number;
  volZ?: number;
  dayVwap?: number;
  isForming?: boolean;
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
  modZScore?: number;
  frBps?: number | null;
  topLs?: number | null;
  markovState?: string | null;
  markovAligned?: boolean;
  riskMult?: number;
  tier?: ConvictionTier;
  clusterRank?: number;
  clusterSize?: number;
  clusterCapped?: boolean;
  riskUsd?: number;
  estCostUsd?: number;
}

export function tradeSpikeBracketMultipliers(spike: Pick<LiquidationSpike, "setupTag" | "slAtrMult" | "tpRMult">) {
  const isSqueeze = spike.setupTag === "SQZ";
  return {
    slAtrMult: spike.slAtrMult ?? (isSqueeze ? SQZ_SL_ATR_MULT : SL_ATR_MULT),
    tpRMult: spike.tpRMult ?? (isSqueeze ? SQZ_TP_R_MULTIPLE : TP_R_MULTIPLE),
  };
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
  trailSl?: number;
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
  kurt48?: number;
  hurst48?: number;
  physScore?: number;
  metaProb?: number;
  metaTier?: string;
  hfAligned?: boolean;
  setupScore?: number;
  dEma233Pct?: number;
  cusumUp?: number;
  rescue1h?: boolean;
  sleeve?: string;
}

export type ConfluenceKey = "clv" | "vwz" | "zero" | "vpin";

/** Visual-only marker for a Z>2 spike suppressed strictly by R0b stretch-rescue (never traded). */
export interface BlockedWatchMarker {
  sym: string;
  side: SpikeSide;
  spikeAt: number;
  spikeHigh: number;
  spikeLow: number;
  zScore: number;
  reason: string;
  dEma233Pct?: number;
  cusumUp?: number;
  isForming?: boolean;
}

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

export function advanceUtcDayVwap(
  curDay: number,
  spv: number,
  sv: number,
  bar: LiquidationCandle,
): { day: number; spv: number; sv: number; vwap: number } {
  const ts = Number(bar.time || 0);
  const day = Math.floor(ts / 86400);
  let nSpv = spv;
  let nSv = sv;
  if (day !== curDay) {
    nSpv = 0;
    nSv = 0;
  }
  const hi = Number(bar.high || bar.close || 0);
  const lo = Number(bar.low || bar.close || 0);
  const cl = Number(bar.close || 0);
  const tp = (hi + lo + cl) / 3;
  const anyBar = bar as unknown as Record<string, unknown>;
  const vb = Number(anyBar.volBase ?? anyBar.volume ?? 0);
  const qv = Number(bar.qvol || 0);
  const vu = Number(anyBar.volUsd ?? 0);
  let w = 1;
  if (Number.isFinite(vb) && vb > 0) w = vb;
  else if (Number.isFinite(qv) && qv > 0 && tp > 0) w = qv / tp;
  else if (Number.isFinite(vu) && vu > 0 && tp > 0) w = vu / tp;
  w = Math.max(w, 1e-6);
  nSpv += tp * w;
  nSv += w;
  return { day, spv: nSpv, sv: nSv, vwap: nSv > 0 ? nSpv / nSv : tp };
}

export function dayVwapSpikeOk(side: SpikeSide, closePx: number, dayVwap: number): boolean {
  if (!(dayVwap > 0 && closePx > 0)) return true;
  return side === "short" ? closePx > dayVwap : closePx < dayVwap;
}

export function dayVwapConfirmOk(side: SpikeSide, closePx: number, dayVwap: number): boolean {
  if (side !== "long" || !(dayVwap > 0 && closePx > 0)) return true;
  return closePx < dayVwap;
}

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

function computeCusumUpSeries(
  candles: readonly LiquidationCandle[],
  volWin = 48,
  kDrift = 0.5,
  resetH = 6.0,
): number[] {
  const n = candles.length;
  const out = new Array<number>(n).fill(0);
  if (n < 2) return out;
  const rets = new Array<number>(n).fill(0);
  for (let i = 1; i < n; i++) {
    const cp = Number(candles[i - 1]?.close ?? 0);
    const cc = Number(candles[i]?.close ?? 0);
    if (cp > 0 && cc > 0 && Number.isFinite(cp) && Number.isFinite(cc)) {
      rets[i] = Math.log(cc / cp);
    }
  }
  let acc = 0;
  for (let i = 1; i < n; i++) {
    if (i >= 24) {
      const lo = Math.max(1, i - volWin);
      const len = i - lo;
      let mu = 0;
      for (let k = lo; k < i; k++) mu += rets[k];
      mu /= Math.max(1, len);
      let vSum = 0;
      for (let k = lo; k < i; k++) vSum += (rets[k] - mu) ** 2;
      const sd = Math.sqrt(vSum / Math.max(1, len - 1));
      if (sd > 1e-5) {
        acc = Math.max(0, acc + rets[i] / sd - kDrift);
      }
    }
    out[i] = acc;
    if (acc > resetH) acc = 0;
  }
  return out;
}

function compute1hEma233Series(
  candles: readonly LiquidationCandle[],
  span = 233,
): (number | null)[] {
  const n = candles.length;
  const out = new Array<number | null>(n).fill(null);
  if (n === 0) return out;
  const alpha = 2 / (span + 1);
  let curBucket = -1;
  let curClose = 0;
  let emaVal: number | null = null;
  for (let i = 0; i < n; i++) {
    const ts = Number(candles[i]?.time ?? 0);
    const cl = Number(candles[i]?.close ?? 0);
    if (cl <= 0 || !Number.isFinite(cl)) {
      out[i] = emaVal;
      continue;
    }
    const bkt = Math.floor(ts / 3600) * 3600;
    if (curBucket >= 0 && bkt !== curBucket) {
      emaVal = emaVal === null ? curClose : alpha * curClose + (1 - alpha) * emaVal;
    }
    curBucket = bkt;
    curClose = cl;
    if ((ts + SPIKE_BAR_SECONDS) % 3600 === 0) {
      emaVal = emaVal === null ? cl : alpha * cl + (1 - alpha) * emaVal;
      curBucket = -1;
    }
    out[i] = emaVal;
  }
  return out;
}

function computePosmedModZLog1p(values: number[], current: number, win = 288): number | null {
  if (!Number.isFinite(current) || current < 0) return null;
  const hist = values.slice(-win).filter((v) => Number.isFinite(v) && v >= 0);
  if (hist.length < 5) return null;
  const pos = hist.filter((v) => v > 0).sort((a, b) => a - b);
  const scale = pos.length > 0 ? Math.max(1.0, percentile(pos, 0.50)) : 1.0;
  const logs = hist.map((v) => Math.log1p(v / scale));
  const sortedLogs = [...logs].sort((a, b) => a - b);
  const medY = percentile(sortedLogs, 0.50);
  const absDev = logs.map((v) => Math.abs(v - medY)).sort((a, b) => a - b);
  const madY = Math.max(LOG1P_SD_FLOOR, percentile(absDev, 0.50));
  return (0.6745 * (Math.log1p(current / scale) - medY)) / madY;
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

function barLogVolZ(
  candles: readonly LiquidationCandle[],
  idx: number,
  lookback = SQZ_VOL_LOOKBACK,
  curQvolOverride?: number,
): number | null {
  if (idx < lookback || idx >= candles.length) return null;
  const curV = Number(curQvolOverride !== undefined ? curQvolOverride : (candles[idx]?.qvol ?? 0));
  if (!Number.isFinite(curV) || curV < 0) return null;
  let sum = 0;
  const hist = new Array<number>(lookback);
  for (let k = 0; k < lookback; k++) {
    const qv = Number(candles[idx - lookback + k]?.qvol ?? 0);
    if (!Number.isFinite(qv) || qv < 0) return null;
    const lv = Math.log1p(qv);
    hist[k] = lv;
    sum += lv;
  }
  const mu = sum / lookback;
  let varSum = 0;
  for (let k = 0; k < lookback; k++) {
    varSum += (hist[k] - mu) ** 2;
  }
  const sd = Math.sqrt(varSum / lookback);
  if (sd < 1e-6) return null;
  return (Math.log1p(curV) - mu) / sd;
}

function atrPercentile(
  atrs: readonly number[],
  idx: number,
  lookback = SQZ_ATRP_LOOKBACK,
): number | null {
  if (idx < lookback - 1 || idx >= atrs.length) return null;
  const curA = Number(atrs[idx] ?? 0);
  if (!Number.isFinite(curA) || curA <= 0) return null;
  const start = idx - lookback + 1;
  let le = 0;
  for (let k = start; k <= idx; k++) {
    const v = Number(atrs[k] ?? 0);
    if (!Number.isFinite(v) || v <= 0) return null;
    if (v <= curA) le++;
  }
  return le / lookback;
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
    // Gap-through-SL parity with liq_z2_tracker.evaluate_bar_bracket_progression:
    // a bar OPENING beyond the SL fills at its open (true negative realizedR),
    // not at the SL price; a plain touch still exits at the SL for exactly -1R.
    const op = Number(bar.open || 0);
    const gapFilled = op > 0 && (isLong ? op < active.sl : op > active.sl);
    const exitPx = op > 0 ? (isLong ? Math.min(op, active.sl) : Math.max(op, active.sl)) : active.sl;
    const realR = gapFilled
      ? Number((((exitPx - active.confirmClose) * dSign) / dist).toFixed(4))
      : -1.0;
    active.tradeStatus = active.sudoTpHit ? "SUDO_TP" : "SL";
    active.exitBarAt = bar.time;
    active.exitAt = confirmAt;
    active.exitPrice = exitPx;
    active.realizedR = realR;
    active.maeR = Math.min(Number(active.maeR ?? 0), realR);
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
    const tpMult = Number(active.tpRMult || TP_R_MULTIPLE);
    active.tradeStatus = "TP";
    active.sudoTpHit = true;
    if (!active.sudoTpAt) active.sudoTpAt = confirmAt;
    active.maxR = Math.max(Number(active.maxR ?? 0), tpMult);
    active.exitBarAt = bar.time;
    active.exitAt = confirmAt;
    active.exitPrice = active.tp2r;
    active.realizedR = tpMult;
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

/**
 * Resolve a DB-hydrated z2 trade row into the UI trade outcome status.
 * Precedence (wsManager hydration fix): FULL_TP_HIT reason or positive
 * realized_r -> "TP"; SUDO_TP_HIT reason or latched sudo flag -> "SUDO_TP"
 * (even when realized_r is negative — raw SL reversal OR gap-through-SL fill);
 * otherwise "SL". Open rows fall back to `openStatus` (live signal status or
 * RUNNING) so a negative realized_r can never collapse a SUDO_TP_HIT row to SL.
 */
export function resolveDbTradeOutcomeStatus(
  dbClosed: boolean,
  dbReason: string,
  realizedR: number | null | undefined,
  sudoHit: boolean,
  openStatus: "RUNNING" | "TP" | "SUDO_TP" | "SL",
): "RUNNING" | "TP" | "SUDO_TP" | "SL" {
  if (!dbClosed) return openStatus;
  if (dbReason === "FULL_TP_HIT") return "TP";
  if (dbReason === "SUDO_TP_HIT") return "SUDO_TP";
  if (Number(realizedR || 0) > 0) return "TP";
  if (sudoHit) return "SUDO_TP";
  return "SL";
}

export interface NarrativeScanOptions {
  narrativeBias?: "SHORT" | "LONG" | "MIXED" | "NONE" | null;
  allowSqz?: boolean;
  markovBidir?: boolean;
}

const _FX_PAIR_RE = /^((EUR|GBP|JPY|AUD|CAD|CHF|NZD|USD){2}|USDCNH|USDDKK|EURHKD|USDSGD|EURSGD|SGDJPY|GBPSGD|AUDSGD|NZDSGD|USDMXN|USDZAR|USDSEK|EURNOK|USDNOK|USDHUF)$/;

function isFxPairSym(sym: string): boolean {
  const clean = normAllowSym(sym);
  if (!clean) return false;
  const canonical = _FX_ALIASES[clean] || clean;
  return _FX_PAIR_RE.test(canonical) && canonical.slice(0, 3) !== canonical.slice(3, 6);
}

function buildDailyMarkovStates(trendCandles: readonly PriceCandle[], cutoff: number) {
  const byDay = new Map<number, { day: number; high: number; low: number; close: number }>();
  for (const c of trendCandles) {
    const cTime = Number(c.time || 0);
    if (!(cTime > 0) || cTime + TREND_BAR_SECONDS > cutoff) continue;
    const cClose = Number(c.close || 0);
    if (!Number.isFinite(cClose) || cClose <= 0) continue;
    const cHigh = Number(c.high || cClose);
    const cLow = Number(c.low || cClose);
    const dayId = Math.floor(cTime / 86400);
    const prev = byDay.get(dayId);
    if (!prev) {
      byDay.set(dayId, {
        day: dayId,
        high: Number.isFinite(cHigh) && cHigh > 0 ? cHigh : cClose,
        low: Number.isFinite(cLow) && cLow > 0 ? cLow : cClose,
        close: cClose,
      });
    } else {
      if (Number.isFinite(cHigh) && cHigh > prev.high) prev.high = cHigh;
      if (Number.isFinite(cLow) && cLow > 0 && cLow < prev.low) prev.low = cLow;
      prev.close = cClose;
    }
  }
  const days = [...byDay.values()].sort((a, b) => a.day - b.day);
  const out: { day: number; state: string }[] = [];
  if (!days.length) return out;
  const emaK = 2.0 / (Z2_MARKOV_EMA_PERIOD + 1.0);
  let emaSeedSum = 0;
  let emaVal = 0;
  let trSum = 0;
  let atrVal = 0;
  let prevClose: number | null = null;
  for (let i = 0; i < days.length; i++) {
    const d = days[i];
    const close = d.close;
    const high = Math.max(d.high, close);
    const low = Math.min(d.low, close);
    const tr = prevClose === null ? (high - low) : Math.max(high - low, Math.abs(high - prevClose), Math.abs(low - prevClose));
    if (i < Z2_MARKOV_ATR_PERIOD) {
      trSum += tr;
      atrVal = trSum / (i + 1);
    } else {
      atrVal = (atrVal * (Z2_MARKOV_ATR_PERIOD - 1) + tr) / Z2_MARKOV_ATR_PERIOD;
    }
    emaSeedSum += close;
    if (i + 1 < Z2_MARKOV_EMA_PERIOD) {
      emaVal = emaSeedSum / (i + 1);
    } else if (i + 1 === Z2_MARKOV_EMA_PERIOD) {
      emaVal = emaSeedSum / Z2_MARKOV_EMA_PERIOD;
    } else {
      emaVal = emaVal + emaK * (close - emaVal);
    }
    const retAtr = prevClose === null || atrVal <= 1e-12 ? 0.0 : (close - prevClose) / atrVal;
    const isBull = close > emaVal;
    const state = isBull
      ? (retAtr < -0.25 ? "BULL_PULL" : retAtr > 0.25 ? "BULL_TREND" : "BULL_CHOP")
      : (retAtr > 0.25 ? "BEAR_BOUNCE" : retAtr < -0.25 ? "BEAR_TREND" : "BEAR_CHOP");
    out.push({ day: d.day, state });
    prevClose = close;
  }
  return out;
}

function markovEntryGateAndMult(
  symU: string,
  side: SpikeSide,
  emaAligned: boolean,
  markovBidir: boolean,
  markovState: string | null,
  topLs: number | null,
  checkCrowding = true,
) {
  const isShort = side === "short";
  const crowdShort = isShort && topLs !== null && topLs >= Z2_CROWDING_SHORT_TOP_LS;
  const crowdLong = !isShort && topLs !== null && topLs <= Z2_CROWDING_LONG_TOP_LS;
  const crowdOk = crowdShort || crowdLong;
  const markovFav = (isShort && markovState === "BEAR_BOUNCE") || (!isShort && markovState === "BULL_PULL");
  if (!markovBidir) {
    return {
      allowed: true,
      riskMult: emaAligned ? 1.0 : Z2_COUNTER_EMA_RISK_MULT,
      markovState,
      markovAligned: markovFav,
      isAPlus: false,
    };
  }
  if (isFxPairSym(symU) && !isShort && markovState !== null && markovState !== "BULL_PULL") {
    return { allowed: false, riskMult: 0, markovState, markovAligned: false, isAPlus: false };
  }
  if (checkCrowding && _CRYPTO_Z2_SET.has(symU) && topLs !== null) {
    if (isShort && topLs < Z2_CROWDING_SHORT_TOP_LS) {
      return { allowed: false, riskMult: 0, markovState, markovAligned: markovFav, isAPlus: false };
    }
    if (!isShort && topLs > Z2_CROWDING_LONG_TOP_LS) {
      return { allowed: false, riskMult: 0, markovState, markovAligned: markovFav, isAPlus: false };
    }
  }
  const isAPlus = emaAligned && (markovFav || crowdOk);
  const riskMult = isAPlus ? Z2_A_PLUS_RISK_MULT : (emaAligned ? Z2_STD_RISK_MULT : Z2_COUNTER_EMA_RISK_MULT);
  return { allowed: true, riskMult, markovState, markovAligned: markovFav, isAPlus };
}

export function scanLiquidationSpikeSignals(
  sym: string,
  candles: readonly LiquidationCandle[],
  oneHourCandles: readonly PriceCandle[],
  cutoff: number,
  liqZSpec: LiqZScanSpec = DEFAULT_LIQ_Z_SPEC,
  respectAllowlist = ALLOWLIST_MODE,
  options?: NarrativeScanOptions,
) {
  const symU = normAllowSym(sym);
  const narrRaw = options?.narrativeBias ? String(options.narrativeBias).trim().toUpperCase() : null;
  const markovBidir = Boolean(options?.markovBidir);
  if (narrRaw && (markovBidir ? narrRaw === "NONE" : (narrRaw !== "SHORT" && narrRaw !== "LONG"))) {
    return {
      signals: [] as TradeSpikeSignal[],
      watches: [] as LiquidationSpike[],
      blockedWatches: [] as BlockedWatchMarker[],
      eligibleBars: 0,
      trendReady: false,
      lastClosedAt: null as number | null,
      allowedSide: null as SpikeSide | null,
      latestEma233: 0,
      latestPrice: 0,
      latestFrBps: null as number | null,
      markovState: null as string | null,
      narrative: narrRaw,
      filteredReason: (!markovBidir && narrRaw === "MIXED") ? "MIXED_NO_TRADE" : "NOT_IN_NARRATIVE",
    };
  }
  if (!narrRaw && (!isZ2CryptoEligible(sym) || (respectAllowlist && !isZ2AllowlistedSym(sym)))) {
    return {
      signals: [] as TradeSpikeSignal[],
      watches: [] as LiquidationSpike[],
      blockedWatches: [] as BlockedWatchMarker[],
      eligibleBars: 0,
      trendReady: false,
      lastClosedAt: null as number | null,
      allowedSide: null as SpikeSide | null,
      latestEma233: 0,
      latestPrice: 0,
      latestFrBps: null as number | null,
      markovState: null as string | null,
    };
  }
  const useSqz = options?.allowSqz !== undefined ? Boolean(options.allowSqz) : !narrRaw;
  const allowedScanSides = (["short", "long"] as const).filter((s) => {
    if (narrRaw) {
      if (markovBidir) return true;
      if (narrRaw === "SHORT") return s === "short";
      if (narrRaw === "LONG") return s === "long";
      return false;
    }
    return (!SHORT_ONLY_MODE || s === "short") && (!respectAllowlist || isZ2AllowlistedPair(sym, s));
  });
  if (!allowedScanSides.length) {
    return {
      signals: [] as TradeSpikeSignal[],
      watches: [] as LiquidationSpike[],
      blockedWatches: [] as BlockedWatchMarker[],
      eligibleBars: 0,
      trendReady: false,
      lastClosedAt: null as number | null,
      allowedSide: null as SpikeSide | null,
      latestEma233: 0,
      latestPrice: 0,
      latestFrBps: null as number | null,
      markovState: null as string | null,
    };
  }
  const signals: TradeSpikeSignal[] = [];
  const watches: Partial<Record<SpikeSide, LiquidationSpike & { _conf: ConfluenceKey[]; _hasFeat: boolean; _spikeIdx?: number }>> = {};
  const blockedWatches: BlockedWatchMarker[] = [];
  const sqzWatches: Partial<Record<SpikeSide, LiquidationSpike>> = {};
  const lastSqzBar: Partial<Record<SpikeSide, number>> = {};
  const trend = emaTrendSeries(oneHourCandles, cutoff);
  const mkDays = buildDailyMarkovStates(oneHourCandles, cutoff);
  const localAtr = computeLocalAtr14(candles);
  const cusumUps = computeCusumUpSeries(candles);
  const h1Ema233s = compute1hEma233Series(candles);
  const atrs = candles.map((c, i) =>
    (typeof c.atr === "number" && Number.isFinite(c.atr) && c.atr > 0) ? c.atr : localAtr[i]);
  let trendIndex = -1;
  let mkIndex = -1;
  let lastClosedAt: number | null = null;
  let vwDay = -1;
  let vwSpv = 0;
  let vwSv = 0;
  let eligibleBars = 0;
  type Z2Bar = { ts: number; high: number; low: number; z: number; modZ?: number; liqSide: SpikeSide; usd: number; thr: number; source: LiquidationSource; dayVwap: number };
  let openTradeIndices: number[] = [];

  // Only legacy feeds need the successor heuristic.
  const closedEnd = candles.at(-1)?.isClosed === true ? candles.length : candles.length - 1;
  for (let index = 0; index < closedEnd; index++) {
    const bar = candles[index];
    const confirmAt = bar.time + SPIKE_BAR_SECONDS;
    if (confirmAt > cutoff) break;
    if (bar.isClosed === false) continue;
    if (lastClosedAt !== null && bar.time !== lastClosedAt) {
      delete watches.short;
      delete watches.long;
      delete sqzWatches.short;
      delete sqzWatches.long;
      delete lastSqzBar.short;
      delete lastSqzBar.long;
      const gapSec = bar.time - lastClosedAt;
      if (gapSec < 0) {
        openTradeIndices = [];
      }
      if (gapSec < 0 || gapSec > 72 * 3600) {
        vwDay = -1;
        vwSpv = 0;
        vwSv = 0;
      }
    }
    lastClosedAt = confirmAt;
    const vwState = advanceUtcDayVwap(vwDay, vwSpv, vwSv, bar);
    vwDay = vwState.day;
    vwSpv = vwState.spv;
    vwSv = vwState.sv;
    const barDayVwap = vwState.vwap;
    while (trendIndex + 1 < trend.length && trend[trendIndex + 1].closeAt <= confirmAt) trendIndex++;
    const htf = trend[trendIndex];
    const hasFreshTrend = htf && confirmAt - htf.closeAt <= 2 * TREND_BAR_SECONDS;
    const bDay = Math.floor(bar.time / 86400);
    while (mkIndex + 1 < mkDays.length && mkDays[mkIndex + 1].day < bDay) mkIndex++;
    const priorMkState = mkIndex >= 0 ? mkDays[mkIndex].state : null;
    const barTopLs = typeof bar.topLs === "number" && Number.isFinite(bar.topLs) ? bar.topLs : null;
    const rawBearTrend = Boolean(hasFreshTrend && htf.close < htf.ema && bar.close < htf.ema);
    const rawBullTrend = Boolean(hasFreshTrend && htf.close > htf.ema && bar.close > htf.ema);
    const useBidirHtf = !narrRaw || markovBidir;
    const isBearTrend = useBidirHtf ? rawBearTrend : (narrRaw === "SHORT" && rawBearTrend);
    const isBullTrend = useBidirHtf ? rawBullTrend : (narrRaw === "LONG" && rawBullTrend);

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
    const rawBarAtr = Number(atrs[index] ?? 0);
    const barAtr = rawBarAtr > 0 ? rawBarAtr : Math.max(bar.high - bar.low, bar.close * 0.002);
    const barRngAtr = (bar.high - bar.low) / Math.max(barAtr, 1e-12);
    const barVolZ = barLogVolZ(candles, index, SQZ_VOL_LOOKBACK);
    const dE233Atr = (htf && htf.ema > 0) ? Math.abs(bar.close - htf.ema) / Math.max(barAtr, 1e-12) : 999;
    const dE233Pct = (htf && htf.ema > 0) ? Math.abs(bar.close - htf.ema) / htf.ema : null;
    const barCusumUp = cusumUps[index] ?? 0;
    const barH1Ema233 = h1Ema233s[index] ?? null;
    const enforceLiqFloor = (_CRYPTO_Z2_SET.has(normAllowSym(sym)) || _INDEX_Z2_SET.has(normAllowSym(sym))) && bar.liqSource !== "fx_swept_pools";
    const minLiqFloorUsd = _INDEX_Z2_SET.has(normAllowSym(sym)) ? Z2_INDEX_MIN_LIQ_USD : Z2_CRYPTO_MIN_LIQ_USD;

    // Evaluate whether THIS closed 30m bar triggers PM288 Day-VWAP Z2 + BOS
    const expectedStrategyZVersion =
      liqZSpec.secondaryWindow == null && liqZSpec.window === 288 && liqZSpec.winQuantile === null
        ? "posmed288-source-v4"
        : liqZSpec.secondaryWindow == null && liqZSpec.window === 96 && liqZSpec.winQuantile === 0.90
          ? "win90_w96-source-v3"
          : null;
    const curZ2BySide: Partial<Record<SpikeSide, Z2Bar>> = {};
    if (expectedStrategyZVersion && bar.strategyZ?.version === expectedStrategyZVersion) {
      let hasBaseline = false;
      for (const side of allowedScanSides) {
        const score = bar.strategyZ[side];
        if (!score) continue;
        hasBaseline = true;
        const sideMinZ = side === "long" ? Z2_LONG_MIN_Z : Z2_SHORT_MIN_Z;
        const sideUsd = Number(bar[liqField[side] as keyof LiquidationCandle]);
        const rawModZ = typeof score.modZ === "number" && Number.isFinite(score.modZ) ? score.modZ : null;
        const modZOk = side !== "short" || rawModZ === null || rawModZ > Z2_SHORT_MIN_MOD_Z;
        if (score.eligible && (!enforceLiqFloor || sideUsd >= minLiqFloorUsd) && score.z > sideMinZ && modZOk && dayVwapSpikeOk(side, bar.close, barDayVwap)) {
          curZ2BySide[side] = {
            ts: bar.time, high: bar.high, low: bar.low, z: score.z, modZ: rawModZ ?? undefined, liqSide: side,
            usd: Number(bar[liqField[side] as keyof LiquidationCandle]),
            thr: score.minNotionalUsd, source: bar.liqSource as LiquidationSource,
            dayVwap: Number(barDayVwap.toFixed(6)),
          };
        }
      }
      if (hasBaseline) eligibleBars++;
    } else if (Object.hasOwn(SPIKE_SOURCES, bar.liqSource) && Number.isFinite(bar.qvol) && bar.qvol > 0) {
      const maxLookback = Math.max(SPIKE_LOOKBACK, liqZSpec.secondaryWindow ?? liqZSpec.window);
      const earliest = bar.time - maxLookback * SPIKE_BAR_SECONDS;
      const barSourceKey = (bar as any).liqSourceKey ?? bar.liqSource;
      const sameSourceHistory = candles.slice(Math.max(0, index - maxLookback), index)
        .filter((previous) =>
          previous.time >= earliest &&
          previous.isClosed !== false &&
          previous.liqSource === bar.liqSource &&
          (((previous as any).liqSourceKey ?? previous.liqSource) === barSourceKey) &&
          Number.isFinite(previous.qvol) &&
          previous.qvol > 0);
      const effWin = liqZSpec.winQuantile === null && liqZSpec.secondaryWindow == null ? liqZSpec.window : SPIKE_LOOKBACK;
      const recentEarliest = bar.time - effWin * SPIKE_BAR_SECONDS;
      const history = sameSourceHistory;
      const recent = sameSourceHistory.filter((previous) => previous.time >= recentEarliest);
      if (recent.length >= 48) {
        const turnover = recent.map((previous) => previous.qvol).sort((a, b) => a - b);
        const rawQ = 0.0025 * percentile(turnover, 0.50);
        let hasBaseline = false;
        const scanSides = allowedScanSides;
        for (const sSide of scanSides) {
          const field = liqField[sSide];
          const recentVals = recent.map((previous) => previous[field as keyof LiquidationCandle])
            .filter((value): value is number => typeof value === "number" && Number.isFinite(value) && value >= 0);
          if (recentVals.length < 48 || recentVals.filter((value) => value > 0).length < 10) continue;
          const sortedRecentVals = [...recentVals].sort((a, b) => a - b);
          hasBaseline = true;
          const rawSideVals = (liqZSpec.secondaryWindow ? history : recent).map((previous) => previous[field as keyof LiquidationCandle])
            .filter((value): value is number => typeof value === "number" && Number.isFinite(value) && value >= 0);
          const posSorted = recentVals.filter((value) => value > 0).sort((a, b) => a - b);
          const posMed = posSorted.length > 0 ? percentile(posSorted, 0.50) : 0;
          const minNotional = posMed > 0 ? Math.min(rawQ, Math.max(5000, 2.5 * posMed)) : rawQ;
          const thresholdUsd = Math.max(percentile(sortedRecentVals, 0.95), minNotional);
          const liquidationUsd = bar[field as keyof LiquidationCandle] as number;
          if (!Number.isFinite(liquidationUsd) || liquidationUsd < minNotional) continue;
          const zPrimary = computeSideRobustLogZ(rawSideVals, liquidationUsd, liqZSpec.window, liqZSpec.winQuantile);
          const sideZ = liqZSpec.secondaryWindow
            ? Math.max(zPrimary, computeSideRobustLogZ(rawSideVals, liquidationUsd, liqZSpec.secondaryWindow, liqZSpec.winQuantile))
            : zPrimary;
          const sideMinZ = sSide === "long" ? Z2_LONG_MIN_Z : Z2_SHORT_MIN_Z;
          const sideModZ = computePosmedModZLog1p(rawSideVals, liquidationUsd, liqZSpec.window);
          const modZOk = sSide !== "short" || sideModZ === null || sideModZ > Z2_SHORT_MIN_MOD_Z;
          if ((!enforceLiqFloor || liquidationUsd >= minLiqFloorUsd) && sideZ > sideMinZ && modZOk && dayVwapSpikeOk(sSide, bar.close, barDayVwap)) {
            curZ2BySide[sSide] = {
              ts: bar.time,
              high: bar.high,
              low: bar.low,
              z: sideZ,
              modZ: sideModZ ?? undefined,
              liqSide: sSide,
              usd: liquidationUsd,
              thr: thresholdUsd,
              source: bar.liqSource as LiquidationSource,
              dayVwap: Number(barDayVwap.toFixed(6)),
            };
          }
        }
        if (hasBaseline) eligibleBars++;
      }
    }

    // Dual Uncorrelated Strategy Loop: Edge 1 = Rank-IC Z2 (Close +- 2.0 ATR, 2.5R), Edge 2 = SQZ (Close +- 1.75 ATR, 2.5R)
    const prevAtrp = index >= 1 ? atrPercentile(atrs, index - 1, SQZ_ATRP_LOOKBACK) : null;
    const sqzLo8 = index >= SQZ_BREAK_LOOKBACK
      ? Math.min(...candles.slice(index - SQZ_BREAK_LOOKBACK, index).map((c) => Number(c.low)))
      : null;
    const sqzHi8 = index >= SQZ_BREAK_LOOKBACK
      ? Math.max(...candles.slice(index - SQZ_BREAK_LOOKBACK, index).map((c) => Number(c.high)))
      : null;
    const activeSides = allowedScanSides;
    const watchFrBps = typeof bar.fr === "number" && Number.isFinite(bar.fr) ? Number((bar.fr * 10000).toFixed(3)) : null;

    for (const side of activeSides) {
      const isShort = side === "short";
      const trendOk = isShort ? isBearTrend : isBullTrend;

      // Edge 1: Rank-IC Upgraded Z>2 (delay <= 12 bars, VolZ >= 0.5, spike range < 2.5 ATR, E233 <= 10 ATR, Close +- 2.0 ATR SL, 2.5R TP)
      let z2Confirmed = false;
      const watch = watches[side];
      if (watch) {
        const barsAgo = (bar.time - watch.spikeAt) / SPIKE_BAR_SECONDS;
        const broke = isShort ? bar.close < watch.spikeLow : bar.close > watch.spikeHigh;

        const mkGate = markovEntryGateAndMult(symU, side, true, markovBidir, priorMkState, barTopLs);

        const barVwzVal = typeof bar.vwz === "number" && Number.isFinite(bar.vwz) ? bar.vwz : null;
        const vwzConfirmOk = barVwzVal === null || (isShort ? barVwzVal >= -Z2_MAX_VWZ_CHASE_EXT : barVwzVal <= Z2_MAX_VWZ_CHASE_EXT);
        const spkCusum = (watch._spikeIdx !== undefined && watch._spikeIdx >= 0 && watch._spikeIdx < cusumUps.length)
          ? cusumUps[watch._spikeIdx]
          : barCusumUp;
        const shortRescueOk = isShort && barH1Ema233 !== null && bar.close < barH1Ema233 && spkCusum >= Z2_CUSUM_RESCUE_MIN;
        const isRescue1h = isShort && dE233Pct !== null && dE233Pct > Z2_MAX_EMA233_PCT && shortRescueOk;
        const e233ConfirmOk = isShort
          ? ((dE233Pct !== null && dE233Pct <= Z2_MAX_EMA233_PCT) || shortRescueOk)
          : (dE233Atr <= Z2_MAX_EMA233_ATR);
        if (
          barsAgo <= CONFIRMATION_BARS &&
          broke &&
          trendOk &&
          mkGate.allowed &&
          e233ConfirmOk &&
          (barVolZ === null || barVolZ >= Z2_CONFIRM_MIN_VOL_Z) &&
          dayVwapConfirmOk(side, bar.close, barDayVwap) &&
          vwzConfirmOk &&
          pre1hConfirmOk(candles, index, side, bar.time, bar.close, barAtr)
        ) {
          const entry = bar.close;
          const sl = isShort ? entry + SL_ATR_MULT * barAtr : entry - SL_ATR_MULT * barAtr;
          const risk = Math.abs(sl - entry);
          const dSign = isShort ? -1 : 1;
          const sudoTpPrice = entry + dSign * risk * SUDO_TP_R_MULTIPLE;
          if (risk > 0) {
            const tp2r = isShort ? entry - TP_R_MULTIPLE * risk : entry + TP_R_MULTIPLE * risk;
            const conf = evaluateConfluence(bar, side);
            const tier: ConvictionTier = mkGate.isAPlus ? "A+" : ((watch.zScore ?? 0) >= 3.0 ? "A" : "B");
            signals.push({
              ...watch,
              id: `${sym}:${side}:${watch.spikeAt}`,
              setupTag: "Z2",
              slAtrMult: SL_ATR_MULT,
              tpRMult: TP_R_MULTIPLE,
              dayVwap: Number(barDayVwap.toFixed(6)),
              topLs: barTopLs,
              markovState: mkGate.markovState,
              markovAligned: mkGate.markovAligned,
              riskMult: mkGate.riskMult,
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
              latestZ2At: watch.spikeAt,
              latestZ2High: watch.spikeHigh,
              latestZ2Low: watch.spikeLow,
              trendCloseAt: htf?.closeAt ?? 0,
              trendClose: htf?.close ?? 0,
              ema89: htf?.ema89 ?? 0,
              ema233: htf?.ema ?? 0,
              frBps: watchFrBps,
              tradeStatus: "RUNNING",
              confluenceCount: conf.keys.length,
              confluence: conf.keys,
              conviction: conf.keys.length,
              tier,
              dEma233Pct: dE233Pct !== null ? Number((dE233Pct * 100).toFixed(2)) : undefined,
              cusumUp: Number(spkCusum.toFixed(2)),
              rescue1h: isRescue1h,
              sleeve: isRescue1h ? "Z2_RESCUE1H" : "Z2_CORE",
            } as TradeSpikeSignal);
            openTradeIndices.push(signals.length - 1);
            z2Confirmed = true;
          }
          delete watches[side];
        } else if (!trendOk || barsAgo >= CONFIRMATION_BARS || broke) {
          delete watches[side];
        }
      }

      const z2 = curZ2BySide[side];
      const hasActiveWatch = Boolean(watches[side]);
      const minVolZ = hasActiveWatch ? 0 : Z2_MIN_VOL_Z;
      const volOk = barVolZ !== null && barVolZ >= minVolZ;
      const wMkGate = markovEntryGateAndMult(symU, side, true, markovBidir, priorMkState, barTopLs, false);
      const wE233Ok = isShort
        ? ((dE233Pct !== null && dE233Pct <= Z2_MAX_EMA233_PCT) || (barH1Ema233 !== null && bar.close < barH1Ema233 && barCusumUp >= Z2_CUSUM_RESCUE_MIN))
        : (dE233Atr <= Z2_MAX_EMA233_ATR);
      if (!z2Confirmed && trendOk && wMkGate.allowed && z2 &&
          (Z2_MAX_SPK_RANGE_ATR === null || barRngAtr < Z2_MAX_SPK_RANGE_ATR) &&
          volOk &&
          !wE233Ok) {
        const bReason = isShort && dE233Pct !== null && dE233Pct > Z2_MAX_EMA233_PCT
          ? (barH1Ema233 !== null && bar.close >= barH1Ema233
              ? "R0b: >1H E233"
              : (barCusumUp < Z2_CUSUM_RESCUE_MIN ? "R0b: CUSUM<3" : "R0b: >15% E233"))
          : "R0b: >50 ATR E233";
        blockedWatches.push({
          sym,
          side,
          spikeAt: z2.ts,
          spikeHigh: z2.high,
          spikeLow: z2.low,
          zScore: Number.isFinite(z2.z) ? Number(z2.z.toFixed(2)) : 99,
          reason: bReason,
          dEma233Pct: dE233Pct !== null ? Number((dE233Pct * 100).toFixed(2)) : undefined,
          cusumUp: Number(barCusumUp.toFixed(2)),
        });
      } else if (!z2Confirmed && trendOk && wMkGate.allowed && z2 &&
          (Z2_MAX_SPK_RANGE_ATR === null || barRngAtr < Z2_MAX_SPK_RANGE_ATR) &&
          volOk &&
          wE233Ok) {
        const brk = isShort ? z2.low : z2.high;
        const estSl = isShort ? brk + SL_ATR_MULT * barAtr : brk - SL_ATR_MULT * barAtr;
        const estRisk = Math.max(1e-9, Math.abs(brk - estSl));
        const conf = evaluateConfluence(bar, side);
        watches[side] = {
          sym,
          side,
          liqSide: side,
          setupTag: "Z2",
          slAtrMult: SL_ATR_MULT,
          tpRMult: TP_R_MULTIPLE,
          volZ: barVolZ !== null ? Number(barVolZ.toFixed(2)) : 0,
          dayVwap: z2.dayVwap,
          spikeAt: z2.ts,
          spikeHigh: z2.high,
          spikeLow: z2.low,
          latestZ2At: z2.ts,
          latestZ2High: z2.high,
          latestZ2Low: z2.low,
          atr: barAtr,
          estSl,
          estTp2r: isShort ? brk - TP_R_MULTIPLE * estRisk : brk + TP_R_MULTIPLE * estRisk,
          ema233: htf?.ema ?? 0,
          trendClose: htf?.close ?? 0,
          thresholdUsd: z2.thr,
          liquidationUsd: z2.usd,
          source: z2.source,
          zScore: Number.isFinite(z2.z) ? Number(z2.z.toFixed(2)) : 99,
          modZScore: typeof z2.modZ === "number" && Number.isFinite(z2.modZ) ? Number(z2.modZ.toFixed(2)) : undefined,
          frBps: watchFrBps,
          topLs: barTopLs,
          markovState: wMkGate.markovState,
          markovAligned: wMkGate.markovAligned,
          riskMult: wMkGate.riskMult,
          tier: wMkGate.isAPlus ? "A+" : (z2.z >= 3.0 ? "A" : "B"),
          _conf: conf.keys,
          _hasFeat: conf.hasFeatures,
          _spikeIdx: index,
        };
      }

      // Edge 2: Volatility-Compression Volume Breakout (only when useSqz enabled)
      if (!useSqz) {
        delete sqzWatches[side];
        continue;
      }
      const hasOpenSqz = openTradeIndices.some((iOp) => signals[iOp]?.setupTag === "SQZ" && signals[iOp]?.side === side);
      const coolOk = index - (lastSqzBar[side] ?? -9999) >= SQZ_COOLDOWN_BARS;
      let sqzTriggered = false;
      if (
        trendOk &&
        !hasOpenSqz &&
        coolOk &&
        prevAtrp !== null &&
        prevAtrp <= SQZ_ATRP_MAX &&
        barVolZ !== null &&
        barVolZ >= SQZ_MIN_VOL_Z &&
        barRngAtr < SQZ_MAX_RANGE_ATR &&
        sqzLo8 !== null &&
        sqzHi8 !== null
      ) {
        const sqzBroke = isShort ? bar.close < sqzLo8 : bar.close > sqzHi8;
        if (sqzBroke) {
          sqzTriggered = true;
          lastSqzBar[side] = index;
          delete sqzWatches[side];
          const entryS = bar.close;
          const slS = isShort ? entryS + SQZ_SL_ATR_MULT * barAtr : entryS - SQZ_SL_ATR_MULT * barAtr;
          const riskS = Math.abs(slS - entryS);
          if (riskS > 0) {
            const tpS = isShort ? entryS - SQZ_TP_R_MULTIPLE * riskS : entryS + SQZ_TP_R_MULTIPLE * riskS;
            const sudoS = entryS + (isShort ? -1 : 1) * riskS * SUDO_TP_R_MULTIPLE;
            const confS = evaluateConfluence(bar, side);
            signals.push({
              sym,
              side,
              liqSide: side,
              setupTag: "SQZ",
              slAtrMult: SQZ_SL_ATR_MULT,
              tpRMult: SQZ_TP_R_MULTIPLE,
              atrp: Number(prevAtrp.toFixed(3)),
              volZ: Number(barVolZ.toFixed(2)),
              id: `${sym}:SQZ:${side}:${bar.time}`,
              spikeAt: bar.time,
              spikeHigh: sqzHi8,
              spikeLow: sqzLo8,
              latestZ2At: bar.time,
              latestZ2High: sqzHi8,
              latestZ2Low: sqzLo8,
              confirmBarAt: bar.time,
              confirmedAt: confirmAt,
              confirmClose: entryS,
              sl: slS,
              tp2r: tpS,
              sudoTpHit: false,
              sudoTpPrice: sudoS,
              maxR: 0,
              maeR: 0,
              riskUsdDist: riskS,
              atr: barAtr,
              thresholdUsd: 0,
              liquidationUsd: 0,
              source: (Object.hasOwn(SPIKE_SOURCES, bar.liqSource) ? bar.liqSource : "synth_wt") as LiquidationSource,
              zScore: Number(barVolZ.toFixed(2)),
              trendCloseAt: htf?.closeAt ?? 0,
              trendClose: htf?.close ?? 0,
              ema89: htf?.ema89 ?? 0,
              ema233: htf?.ema ?? 0,
              frBps: watchFrBps,
              tradeStatus: "RUNNING",
              confluenceCount: confS.keys.length,
              confluence: confS.keys,
              conviction: confS.keys.length,
              tier: barVolZ >= 2.0 ? "A" : "B",
            } as TradeSpikeSignal);
            openTradeIndices.push(signals.length - 1);
          }
        }
      }

      if (!sqzTriggered) {
        const curAtrp = atrPercentile(atrs, index, SQZ_ATRP_LOOKBACK);
        const stillOpenSqz = openTradeIndices.some((iOp) => signals[iOp]?.setupTag === "SQZ" && signals[iOp]?.side === side);
        const nextCoolOk = (index + 1) - (lastSqzBar[side] ?? -9999) >= SQZ_COOLDOWN_BARS;
        if (trendOk && !stillOpenSqz && nextCoolOk && curAtrp !== null && curAtrp <= SQZ_ATRP_MAX && index + 1 >= SQZ_BREAK_LOOKBACK) {
          const wSlice = candles.slice(index - SQZ_BREAK_LOOKBACK + 1, index + 1);
          const wLo8 = Math.min(...wSlice.map((c) => Number(c.low)));
          const wHi8 = Math.max(...wSlice.map((c) => Number(c.high)));
          const brkS = isShort ? wLo8 : wHi8;
          const estSlS = isShort ? brkS + SQZ_SL_ATR_MULT * barAtr : brkS - SQZ_SL_ATR_MULT * barAtr;
          const estRiskS = Math.max(1e-9, Math.abs(brkS - estSlS));
          sqzWatches[side] = {
            sym,
            side,
            liqSide: side,
            setupTag: "SQZ",
            slAtrMult: SQZ_SL_ATR_MULT,
            tpRMult: SQZ_TP_R_MULTIPLE,
            atrp: Number(curAtrp.toFixed(3)),
            spikeAt: bar.time,
            spikeHigh: wHi8,
            spikeLow: wLo8,
            latestZ2At: bar.time,
            latestZ2High: wHi8,
            latestZ2Low: wLo8,
            atr: barAtr,
            estSl: estSlS,
            estTp2r: isShort ? brkS - SQZ_TP_R_MULTIPLE * estRiskS : brkS + SQZ_TP_R_MULTIPLE * estRiskS,
            ema233: htf?.ema ?? 0,
            trendClose: htf?.close ?? 0,
            thresholdUsd: 0,
            liquidationUsd: 0,
            source: (Object.hasOwn(SPIKE_SOURCES, bar.liqSource) ? bar.liqSource : "synth_wt") as LiquidationSource,
            zScore: Number((curAtrp * 100).toFixed(1)),
            frBps: watchFrBps,
          };
        } else {
          delete sqzWatches[side];
        }
      }
    }
  }
  // Update still-running trades against the forming bar's intrabar range (never opening new entries intrabar)
  if (openTradeIndices.length > 0 && candles.length > 0) {
    const formingBar = candles[candles.length - 1];
    if (formingBar && closedEnd < candles.length && formingBar.time <= cutoff) {
      for (const idxPos of openTradeIndices) {
        const active = signals[idxPos];
        if (!active) continue;
        advanceTradeOnBar(active, formingBar, cutoff);
      }
    }
  }
  // Emit forming-bar Z>2 preview watches only (never confirm BOS entries intrabar)
  if (closedEnd < candles.length) {
    const fIndex = candles.length - 1;
    const formingBar = candles[fIndex];
    if (
      formingBar &&
      formingBar.isClosed === false &&
      formingBar.time > 0 &&
      formingBar.time <= cutoff &&
      cutoff < formingBar.time + SPIKE_BAR_SECONDS &&
      Object.hasOwn(SPIKE_SOURCES, formingBar.liqSource) &&
      Number.isFinite(formingBar.qvol) &&
      formingBar.qvol > 0
    ) {
      const fHtf = trendIndex >= 0 ? trend[trendIndex] : undefined;
      const fFreshTrend = Boolean(fHtf && cutoff - fHtf.closeAt <= 2 * TREND_BAR_SECONDS);
      const rawFAtr = Number(atrs[fIndex] ?? 0);
      const fAtr = rawFAtr > 0 ? rawFAtr : Math.max(formingBar.high - formingBar.low, formingBar.close * 0.002);
      const fRngAtr = (formingBar.high - formingBar.low) / Math.max(fAtr, 1e-12);
      const elapsedFrac = Math.max(0.25, Math.min(1, (cutoff - formingBar.time) / SPIKE_BAR_SECONDS));
      const fVolZ = barLogVolZ(candles, fIndex, SQZ_VOL_LOOKBACK, formingBar.qvol / elapsedFrac);
      const fDE233Atr = (fHtf && fHtf.ema > 0) ? Math.abs(formingBar.close - fHtf.ema) / Math.max(fAtr, 1e-12) : 999;
      const fDE233Pct = (fHtf && fHtf.ema > 0) ? Math.abs(formingBar.close - fHtf.ema) / fHtf.ema : null;
      const fCusumUp = cusumUps[fIndex] ?? 0;
      const fH1Ema233 = h1Ema233s[fIndex] ?? null;
      const fDay = Math.floor(formingBar.time / 86400);
      let fMkIdx = mkIndex;
      while (fMkIdx + 1 < mkDays.length && mkDays[fMkIdx + 1].day < fDay) fMkIdx++;
      const fPriorMkState = fMkIdx >= 0 ? mkDays[fMkIdx].state : null;
      const fTopLs = typeof formingBar.topLs === "number" && Number.isFinite(formingBar.topLs) ? formingBar.topLs : null;
      const fRawBear = Boolean(fFreshTrend && fHtf && fHtf.close < fHtf.ema && formingBar.close < fHtf.ema);
      const fRawBull = Boolean(fFreshTrend && fHtf && fHtf.close > fHtf.ema && formingBar.close > fHtf.ema);
      const fUseBidir = !narrRaw || markovBidir;
      const fBear = fUseBidir ? fRawBear : (narrRaw === "SHORT" && fRawBear);
      const fBull = fUseBidir ? fRawBull : (narrRaw === "LONG" && fRawBull);
      const fEnforceLiq = (_CRYPTO_Z2_SET.has(normAllowSym(sym)) || _INDEX_Z2_SET.has(normAllowSym(sym))) && formingBar.liqSource !== "fx_swept_pools";
      const fMinLiqFloorUsd = _INDEX_Z2_SET.has(normAllowSym(sym)) ? Z2_INDEX_MIN_LIQ_USD : Z2_CRYPTO_MIN_LIQ_USD;
      const maxLookback = Math.max(SPIKE_LOOKBACK, liqZSpec.secondaryWindow ?? liqZSpec.window);
      const earliest = formingBar.time - maxLookback * SPIKE_BAR_SECONDS;
      const fSourceKey = (formingBar as any).liqSourceKey ?? formingBar.liqSource;
      const sameSourceHistory = candles.slice(Math.max(0, fIndex - maxLookback), fIndex)
        .filter((previous) =>
          previous.time >= earliest &&
          previous.isClosed !== false &&
          previous.liqSource === formingBar.liqSource &&
          (((previous as any).liqSourceKey ?? previous.liqSource) === fSourceKey) &&
          Number.isFinite(previous.qvol) &&
          previous.qvol > 0);
      const { vwap: formingDayVwap } = advanceUtcDayVwap(vwDay, vwSpv, vwSv, formingBar);
      const effWin = liqZSpec.winQuantile === null && liqZSpec.secondaryWindow == null ? liqZSpec.window : SPIKE_LOOKBACK;
      const recentEarliest = formingBar.time - effWin * SPIKE_BAR_SECONDS;
      const recent = sameSourceHistory.filter((previous) => previous.time >= recentEarliest);
      if (recent.length >= 48) {
        const turnover = recent.map((previous) => previous.qvol).sort((a, b) => a - b);
        const rawQ = 0.0025 * percentile(turnover, 0.50);
        const fFrBps = typeof formingBar.fr === "number" && Number.isFinite(formingBar.fr)
          ? Number((formingBar.fr * 10000).toFixed(3))
          : null;
        for (const side of allowedScanSides) {
          const isShort = side === "short";
          const fTrendOk = isShort ? fBear : fBull;
          if (!fTrendOk) continue;
          const field = liqField[side];
          const recentVals = recent.map((previous) => previous[field as keyof LiquidationCandle])
            .filter((value): value is number => typeof value === "number" && Number.isFinite(value) && value >= 0);
          if (recentVals.length < 48 || recentVals.filter((value) => value > 0).length < 10) continue;
          const sortedRecentVals = [...recentVals].sort((a, b) => a - b);
          const rawSideVals = (liqZSpec.secondaryWindow ? sameSourceHistory : recent).map((previous) => previous[field as keyof LiquidationCandle])
            .filter((value): value is number => typeof value === "number" && Number.isFinite(value) && value >= 0);
          const posSorted = recentVals.filter((value) => value > 0).sort((a, b) => a - b);
          const posMed = posSorted.length > 0 ? percentile(posSorted, 0.50) : 0;
          const minNotional = posMed > 0 ? Math.min(rawQ, Math.max(5000, 2.5 * posMed)) : rawQ;
          const thresholdUsd = Math.max(percentile(sortedRecentVals, 0.95), minNotional);
          const liquidationUsd = formingBar[field as keyof LiquidationCandle] as number;
          if (!Number.isFinite(liquidationUsd) || liquidationUsd < minNotional) continue;
          const zPrimary = computeSideRobustLogZ(rawSideVals, liquidationUsd, liqZSpec.window, liqZSpec.winQuantile);
          const sideZ = liqZSpec.secondaryWindow
            ? Math.max(zPrimary, computeSideRobustLogZ(rawSideVals, liquidationUsd, liqZSpec.secondaryWindow, liqZSpec.winQuantile))
            : zPrimary;
          const fMinZ = isShort ? Z2_SHORT_MIN_Z : Z2_LONG_MIN_Z;
          const fModZ = computePosmedModZLog1p(rawSideVals, liquidationUsd, liqZSpec.window);
          const fModZOk = !isShort || fModZ === null || fModZ > Z2_SHORT_MIN_MOD_Z;
          const fMinVolZ = watches[side] ? 0 : Z2_MIN_VOL_Z;
          const fVolOk = fVolZ !== null && fVolZ >= fMinVolZ;
          const fMkGate = markovEntryGateAndMult(symU, side, true, markovBidir, fPriorMkState, fTopLs, false);
          const fE233Ok = isShort
            ? ((fDE233Pct !== null && fDE233Pct <= Z2_MAX_EMA233_PCT) || (fH1Ema233 !== null && formingBar.close < fH1Ema233 && fCusumUp >= Z2_CUSUM_RESCUE_MIN))
            : (fDE233Atr <= Z2_MAX_EMA233_ATR);
          if (
            fMkGate.allowed &&
            (!fEnforceLiq || liquidationUsd >= fMinLiqFloorUsd) &&
            sideZ > fMinZ &&
            fModZOk &&
            dayVwapSpikeOk(side, formingBar.close, formingDayVwap) &&
            (Z2_MAX_SPK_RANGE_ATR === null || fRngAtr < Z2_MAX_SPK_RANGE_ATR) &&
            fVolOk &&
            !fE233Ok
          ) {
            const fbReason = isShort && fDE233Pct !== null && fDE233Pct > Z2_MAX_EMA233_PCT
              ? (fH1Ema233 !== null && formingBar.close >= fH1Ema233
                  ? "R0b: >1H E233"
                  : (fCusumUp < Z2_CUSUM_RESCUE_MIN ? "R0b: CUSUM<3" : "R0b: >15% E233"))
              : "R0b: >50 ATR E233";
            blockedWatches.push({
              sym,
              side,
              spikeAt: formingBar.time,
              spikeHigh: formingBar.high,
              spikeLow: formingBar.low,
              zScore: Number.isFinite(sideZ) ? Number(sideZ.toFixed(2)) : 99,
              reason: fbReason,
              dEma233Pct: fDE233Pct !== null ? Number((fDE233Pct * 100).toFixed(2)) : undefined,
              cusumUp: Number(fCusumUp.toFixed(2)),
              isForming: true,
            });
          } else if (
            fMkGate.allowed &&
            (!fEnforceLiq || liquidationUsd >= fMinLiqFloorUsd) &&
            sideZ > fMinZ &&
            fModZOk &&
            dayVwapSpikeOk(side, formingBar.close, formingDayVwap) &&
            (Z2_MAX_SPK_RANGE_ATR === null || fRngAtr < Z2_MAX_SPK_RANGE_ATR) &&
            fVolOk &&
            fE233Ok
          ) {
            const brk = isShort ? formingBar.low : formingBar.high;
            const estSl = isShort ? brk + SL_ATR_MULT * fAtr : brk - SL_ATR_MULT * fAtr;
            const estRisk = Math.max(1e-9, Math.abs(brk - estSl));
            const conf = evaluateConfluence(formingBar, side);
            watches[side] = {
              sym,
              side,
              liqSide: side,
              setupTag: "Z2",
              isForming: true,
              slAtrMult: SL_ATR_MULT,
              tpRMult: TP_R_MULTIPLE,
              volZ: fVolZ !== null ? Number(fVolZ.toFixed(2)) : 0,
              dayVwap: Number(formingDayVwap.toFixed(6)),
              spikeAt: formingBar.time,
              spikeHigh: formingBar.high,
              spikeLow: formingBar.low,
              latestZ2At: formingBar.time,
              latestZ2High: formingBar.high,
              latestZ2Low: formingBar.low,
              atr: fAtr,
              estSl,
              estTp2r: isShort ? brk - TP_R_MULTIPLE * estRisk : brk + TP_R_MULTIPLE * estRisk,
              ema233: fHtf?.ema ?? 0,
              trendClose: fHtf?.close ?? 0,
              thresholdUsd,
              liquidationUsd,
              source: formingBar.liqSource as LiquidationSource,
              zScore: Number.isFinite(sideZ) ? Number(sideZ.toFixed(2)) : 99,
              modZScore: fModZ !== null && Number.isFinite(fModZ) ? Number(fModZ.toFixed(2)) : undefined,
              frBps: fFrBps,
              topLs: fTopLs,
              markovState: fMkGate.markovState,
              markovAligned: fMkGate.markovAligned,
              riskMult: fMkGate.riskMult,
              tier: fMkGate.isAPlus ? "A+" : (sideZ >= 3.0 ? "A" : "B"),
              _conf: conf.keys,
              _hasFeat: conf.hasFeatures,
            };
          }
        }
      }
    }
  }
  const latestTrend = trend[trendIndex];
  const trendReady = narrRaw
    ? true
    : Boolean(latestTrend && lastClosedAt !== null && lastClosedAt - latestTrend.closeAt <= 2 * TREND_BAR_SECONDS);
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
  const useBidirOut = !narrRaw || markovBidir;
  const rawAllowedSide: SpikeSide | null = useBidirOut
    ? (
        trendReady && latestEma233 > 0 && latestPrice > 0
          ? (latestPrice < latestEma233 ? "short" : latestPrice > latestEma233 ? "long" : null)
          : null
      )
    : (narrRaw === "SHORT" ? "short" : narrRaw === "LONG" ? "long" : null);
  const allowedSide: SpikeSide | null =
    rawAllowedSide && allowedScanSides.includes(rawAllowedSide) ? rawAllowedSide : null;
  const latestMkState = mkIndex >= 0 ? mkDays[mkIndex].state : null;

  const cleanWatches: LiquidationSpike[] = [
    ...Object.values(watches).map(({ _conf: _c, _hasFeat: _f, ...w }) => w),
    ...Object.values(sqzWatches),
  ].filter((w) => (!w.liqSide || w.liqSide === w.side) && allowedScanSides.includes(w.side) && (!allowedSide || w.side === allowedSide));
  const recentBlockedWatches = blockedWatches
    .filter((bw) => allowedScanSides.includes(bw.side) && (!allowedSide || bw.side === allowedSide))
    .slice(-8)
    .reverse();
  const alignedSignals = signals.filter((s) => (!s.liqSide || s.liqSide === s.side) && allowedScanSides.includes(s.side));
  return {
    signals: alignedSignals,
    watches: cleanWatches,
    blockedWatches: recentBlockedWatches,
    eligibleBars,
    trendReady: Boolean(trendReady),
    lastClosedAt,
    allowedSide,
    latestEma233,
    latestPrice,
    latestFrBps,
    markovState: latestMkState,
    ...(narrRaw ? { narrative: narrRaw, narrativeOnly: true, markovBidir } : {}),
  };
}

/**
 * Snap a signal/trade timestamp to the exact candle time if present, otherwise to
 * the nearest prior candle timestamp (never forward onto a later bar).
 */
export function snapPriorCandleTime(
  candles: readonly { time: number }[],
  targetTs: number,
  tsToIdx?: ReadonlyMap<number, number>,
): number | null {
  if (!Number.isFinite(targetTs) || !candles.length) return null;
  if (tsToIdx ? tsToIdx.has(targetTs) : candles.some((c) => c.time === targetTs)) {
    return targetTs;
  }
  for (let k = candles.length - 1; k >= 0; k--) {
    const t = candles[k]?.time;
    if (Number.isFinite(t) && t <= targetTs) return t;
  }
  return null;
}

/**
 * Pure backend-authoritative reconciliation for Z2 + SQZ signals.
 * - Rejects out-of-order snapshots whose `ledgerRevision` precedes `lastRevision`.
 * - Replaces the local list cleanly even on empty (`[]`) or archived-removal DB snapshots.
 */
export function applyAuthoritativeZ2Snapshot(
  curSignals: readonly any[],
  z2Trades: readonly any[],
  opts: {
    ledgerRevision?: number;
    lastRevision?: number;
    narrCfg?: any;
    regMap?: Record<string, { ema233?: number }>;
    isEligibleSym: (sym: string) => boolean;
  },
): { accepted: boolean; nextRevision: number; dirty: boolean; nextSignals: any[] } {
  const prevRev = typeof opts.lastRevision === "number" && Number.isFinite(opts.lastRevision) ? opts.lastRevision : 0;
  const incRev = typeof opts.ledgerRevision === "number" && Number.isFinite(opts.ledgerRevision) ? opts.ledgerRevision : null;
  if (incRev !== null && incRev < prevRev) {
    return { accepted: false, nextRevision: prevRev, dirty: false, nextSignals: [...curSignals] };
  }
  const nextRevision = incRev !== null ? Math.max(prevRev, incRev) : prevRev;

  const narrCfg = opts.narrCfg;
  const narrOnly = Boolean(narrCfg?.mode === "NARRATIVE_JSON_Z2_BOS_ONLY");
  const markovBidir = Boolean(narrCfg?.markov_bidir);
  const narrAllowSqz = narrOnly ? Boolean(narrCfg?.allow_sqz) : true;
  const pairOk = (symStr: string, sideStr: string, tagStr: string) => {
    if (narrOnly) {
      const cleanS = symStr.toUpperCase().replace(/\.[A-Z]+$/, "").replace(/USDT$/, "");
      const entry = narrCfg?.assets?.[cleanS];
      if (entry?.enabled === false) return false;
      if (!narrAllowSqz && tagStr === "SQZ") return false;
      if (markovBidir) return Boolean(entry);
      const nav = String(entry?.narrative || "MIXED").toUpperCase();
      if (nav !== "SHORT" && nav !== "LONG") return false;
      return sideStr === nav.toLowerCase();
    }
    return !Z2_ALLOWLIST_ENABLED || isZ2AllowlistedPair(symStr, sideStr);
  };

  const byKey = new Map<string, any>();
  for (const z of z2Trades) {
    const s = String(z?.sym || "").toUpperCase();
    const sd = String(z?.side || "").toLowerCase();
    const cb = Number(z?.confirm_bar_at || 0);
    const st = String(z?.status || "");
    const rawTag = String(z?.setup_tag || z?.trail_rule || "Z2").toUpperCase();
    const tag = rawTag === "SQZ" ? "SQZ" : "Z2";
    const ePx = Number(z?.entry_price || 0);
    const sPx = Number(z?.orig_sl_price || z?.sl_price || 0);
    const tPx = Number(z?.tp_price || 0);
    const rDist = Math.abs(ePx - sPx);
    const expR = Number(z?.expected_r ?? (rDist > 0 && tPx > 0 ? Math.abs(tPx - ePx) / rDist : 0));
    if (tag === "Z2" && Math.abs(expR - 2.5) < 0.05) continue;
    if (s && opts.isEligibleSym(s) && (sd === "short" || sd === "long") && pairOk(s, sd, tag) && cb > 0 && st !== "DRY_ARCHIVED") {
      byKey.set(`${s}:${tag}:${sd}:${cb}`, z);
    }
  }

  const regMap = opts.regMap || {};
  let dirty = false;
  const seenKeys = new Set<string>();
  const next: any[] = [];

  for (const sig of curSignals) {
    const sigTag = sig?.setupTag === "SQZ" ? "SQZ" : "Z2";
    if (!opts.isEligibleSym(sig?.sym) || (sig?.side !== "short" && sig?.side !== "long") || !pairOk(sig.sym, sig.side, sigTag)) {
      dirty = true;
      continue;
    }
    const sigRiskD = Math.abs(Number(sig.confirmClose || 0) - Number(sig.sl || 0));
    const sigExpR = Number(sig.tpRMult ?? (sigRiskD > 0 ? Math.abs(Number(sig.tp2r || 0) - Number(sig.confirmClose || 0)) / sigRiskD : 0));
    if (sigTag === "Z2" && Math.abs(sigExpR - 2.5) < 0.05) {
      dirty = true;
      continue;
    }
    const k = `${sig.sym}:${sigTag}:${sig.side}:${sig.confirmBarAt}`;
    if (seenKeys.has(k)) {
      dirty = true;
      continue;
    }
    const m = byKey.get(k);
    if (!m) {
      // Backend snapshot is authoritative: unmatched local rows (including clear_dry_trades or DRY_ARCHIVED) must be removed.
      dirty = true;
      continue;
    }
    seenKeys.add(k);

    const dbSt = String(m.status || "");
    const dbReason = String(m.exit_reason || "");
    const dbMaxR = Number(m.max_r ?? 0);
    const dbSudo = Boolean(m.sudo_tp_hit) || dbReason === "SUDO_TP_HIT" || dbReason === "FULL_TP_HIT";
    const wantStatus = resolveDbTradeOutcomeStatus(dbSt === "DRY_CLOSED", dbReason, m.realized_r, dbSudo, sig.tradeStatus);
    const nextFrBps = typeof m.fr_bps === "number" && Number.isFinite(m.fr_bps) ? m.fr_bps : sig.frBps;
    const nextRiskUsd = typeof m.risk_usd === "number" && Number.isFinite(m.risk_usd) ? m.risk_usd : sig.riskUsd;
    const nextCostUsd = typeof m.est_cost_usd === "number" && Number.isFinite(m.est_cost_usd) ? m.est_cost_usd : sig.estCostUsd;
    const nextRank = typeof m.cluster_rank === "number" && Number.isFinite(m.cluster_rank) ? m.cluster_rank : sig.clusterRank;
    const nextClusterSize = typeof m.cluster_size === "number" && Number.isFinite(m.cluster_size) ? m.cluster_size : sig.clusterSize;
    const nextCapped = dbSt === "DRY_CAPPED" || Boolean(m.cluster_capped) || (typeof nextRank === "number" && nextRank > 3);
    const nextE89 = Number(sig.ema233 || 0) > 0 ? Number(sig.ema233) : Number(regMap[sig.sym]?.ema233 || 0);
    const mSl = Number(m.orig_sl_price || m.sl_price || sig.sl || 0);
    const mTrailSl = typeof m.trail_sl === "number" && Number.isFinite(m.trail_sl) && m.trail_sl > 0 ? m.trail_sl : undefined;
    const mTp = Number(m.tp_price || sig.tp2r || 0);
    const mRealizedR = dbSt === "DRY_CLOSED" ? Number(m.realized_r ?? (wantStatus === "TP" ? TP_R_MULTIPLE : -1)) : undefined;
    const mAtr = Number(m.closed_atr || sig.atr || 0);
    const mDist = Math.abs(Number(m.entry_price || sig.confirmClose || 0) - mSl);
    const nextSlAtrMult = mAtr > 0 && mDist > 0 ? Number((mDist / mAtr).toFixed(2)) : sig.slAtrMult;
    const nextTpRMult = typeof m.expected_r === "number" && Number.isFinite(m.expected_r) && m.expected_r > 0
      ? Number(m.expected_r)
      : (mDist > 0 && mTp > 0 ? Number((Math.abs(mTp - Number(m.entry_price || sig.confirmClose || 0)) / mDist).toFixed(2)) : sig.tpRMult);
    if (
      wantStatus !== sig.tradeStatus ||
      dbSudo !== Boolean(sig.sudoTpHit) ||
      dbMaxR > Number(sig.maxR ?? 0) + 0.01 ||
      nextRiskUsd !== sig.riskUsd ||
      nextCapped !== Boolean(sig.clusterCapped) ||
      nextFrBps !== sig.frBps ||
      nextE89 !== Number(sig.ema233 || 0) ||
      Math.abs(mSl - Number(sig.sl || 0)) > 1e-8 ||
      Math.abs(Number(mTrailSl || 0) - Number(sig.trailSl || 0)) > 1e-8 ||
      Math.abs(mTp - Number(sig.tp2r || 0)) > 1e-8 ||
      Math.abs(Number(mRealizedR ?? 0) - Number(sig.realizedR ?? 0)) > 1e-6 ||
      nextSlAtrMult !== sig.slAtrMult ||
      nextTpRMult !== sig.tpRMult
    ) {
      dirty = true;
      next.push({
        ...sig,
        sl: mSl || sig.sl,
        trailSl: mTrailSl ?? sig.trailSl,
        tp2r: mTp || sig.tp2r,
        atr: mAtr || sig.atr,
        slAtrMult: nextSlAtrMult,
        tpRMult: nextTpRMult,
        tradeStatus: wantStatus,
        ema89: nextE89,
        ema233: nextE89,
        sudoTpHit: dbSudo || sig.sudoTpHit,
        sudoTpAt: Number(m.sudo_tp_ts || sig.sudoTpAt || 0) || undefined,
        maxR: Math.max(Number(sig.maxR ?? 0), dbMaxR),
        maeR: Math.min(Number(sig.maeR ?? 0), Number(m.mae_r ?? 0)),
        exitAt: dbSt === "DRY_CLOSED" ? (Number(m.closed_ts || 0) || sig.exitAt) : sig.exitAt,
        exitPrice: dbSt === "DRY_CLOSED" ? (Number(m.exit_price || 0) || sig.exitPrice) : sig.exitPrice,
        realizedR: dbSt === "DRY_CLOSED" ? mRealizedR : sig.realizedR,
        frBps: nextFrBps,
        riskUsd: nextRiskUsd,
        estCostUsd: nextCostUsd,
        clusterRank: nextRank,
        clusterSize: nextClusterSize,
        clusterCapped: nextCapped,
      });
    } else {
      next.push(sig);
    }
  }

  if (next.length !== curSignals.length) dirty = true;

  for (const [k, m] of byKey) {
    if (seenKeys.has(k)) continue;
    const sym = String(m.sym || "").toUpperCase();
    const sd = String(m.side || "").toLowerCase();
    if (!opts.isEligibleSym(sym) || (sd !== "short" && sd !== "long")) continue;
    if (Z2_ALLOWLIST_ENABLED && !isZ2AllowlistedPair(sym, sd)) continue;
    const side = sd as "short" | "long";
    const cb = Number(m.confirm_bar_at || 0);
    const entry = Number(m.entry_price || 0);
    const sl = Number(m.orig_sl_price || m.sl_price || 0);
    const tp = Number(m.tp_price || 0);
    const riskDist = Math.abs(entry - sl);
    if (!sym || !(entry > 0) || !(sl > 0) || !(tp > 0) || !(riskDist > 0)) continue;
    const spikeAt = Number(m.spike_at || cb);
    const confirmedAt = Number(m.opened_ts || cb + 1800);
    const dbSt = String(m.status || "DRY_OPEN");
    const dbReason = String(m.exit_reason || "");
    const dbSudo = Boolean(m.sudo_tp_hit) || dbReason === "SUDO_TP_HIT" || dbReason === "FULL_TP_HIT";
    const tStatus = resolveDbTradeOutcomeStatus(dbSt === "DRY_CLOSED", dbReason, m.realized_r, dbSudo, "RUNNING");
    const sudoPx = Number((entry + (side === "long" ? 1 : -1) * Number(m.sudo_tp_r || 1.25) * riskDist).toFixed(8));
    const zScoreVal = Number(m.z_score || 0);
    const tierVal: "A" | "B" | "C" = zScoreVal >= 3 ? "A" : "B";
    const clusterRank = typeof m.cluster_rank === "number" && Number.isFinite(m.cluster_rank) ? m.cluster_rank : undefined;
    const clusterSize = typeof m.cluster_size === "number" && Number.isFinite(m.cluster_size) ? m.cluster_size : undefined;
    const riskUsd = typeof m.risk_usd === "number" && Number.isFinite(m.risk_usd) ? m.risk_usd : undefined;
    const estCostUsd = typeof m.est_cost_usd === "number" && Number.isFinite(m.est_cost_usd) ? m.est_cost_usd : undefined;
    const frBps = typeof m.fr_bps === "number" && Number.isFinite(m.fr_bps) ? m.fr_bps : undefined;
    const clusterCapped = dbSt === "DRY_CAPPED" || Boolean(m.cluster_capped) || (typeof clusterRank === "number" && clusterRank > 3);
    const rawTag = String(m.setup_tag || m.trail_rule || "Z2").toUpperCase();
    const setupTag: "Z2" | "SQZ" = rawTag === "SQZ" ? "SQZ" : "Z2";
    const closedAtr = Number(m.closed_atr || 0);
    const slAtrMult = closedAtr > 0 ? Number((riskDist / closedAtr).toFixed(2)) : (setupTag === "SQZ" ? SQZ_SL_ATR_MULT : SL_ATR_MULT);
    dirty = true;
    next.push({
      id: setupTag === "SQZ" ? `${sym}:SQZ:${side}:${spikeAt}` : `${sym}:${side}:${spikeAt}`,
      sym,
      side,
      liqSide: side,
      setupTag,
      slAtrMult,
      tpRMult: Number(m.expected_r || TP_R_MULTIPLE),
      spikeAt,
      spikeHigh: entry,
      spikeLow: entry,
      latestZ2At: spikeAt,
      latestZ2High: entry,
      latestZ2Low: entry,
      atr: Number(m.closed_atr || 0),
      estSl: sl,
      estTp2r: tp,
      thresholdUsd: Number(m.liq_usd || 0),
      liquidationUsd: Number(m.liq_usd || 0),
      source: "synth_mv",
      zScore: zScoreVal,
      frBps,
      clusterRank,
      clusterSize,
      clusterCapped,
      riskUsd,
      estCostUsd,
      confirmBarAt: cb,
      confirmedAt,
      confirmClose: entry,
      sl,
      tp2r: tp,
      riskUsdDist: riskDist,
      trendCloseAt: cb,
      trendClose: entry,
      ema89: Number(regMap[sym]?.ema233 || 0),
      ema233: Number(regMap[sym]?.ema233 || 0),
      tradeStatus: tStatus,
      trailSl: typeof m.trail_sl === "number" && Number.isFinite(m.trail_sl) && m.trail_sl > 0 ? m.trail_sl : undefined,
      sudoTpHit: dbSudo,
      sudoTpPrice: sudoPx,
      sudoTpAt: Number(m.sudo_tp_ts || 0) || undefined,
      maxR: Number(m.max_r ?? 0),
      maeR: Number(m.mae_r ?? 0),
      exitBarAt: dbSt === "DRY_CLOSED" ? (Number(m.closed_ts || 0) || undefined) : undefined,
      exitAt: dbSt === "DRY_CLOSED" ? (Number(m.closed_ts || 0) || undefined) : undefined,
      exitPrice: dbSt === "DRY_CLOSED" ? (Number(m.exit_price || 0) || undefined) : undefined,
      realizedR: dbSt === "DRY_CLOSED" ? (Number(m.realized_r ?? (tStatus === "TP" ? TP_R_MULTIPLE : -1))) : undefined,
      confluenceCount: 0,
      confluence: [],
      conviction: Math.min(3, Math.max(1, Math.round(zScoreVal))),
      tier: tierVal,
    });
  }

  next.sort((a, b) => Number(b.confirmedAt || 0) - Number(a.confirmedAt || 0));
  return {
    accepted: true,
    nextRevision,
    dirty,
    nextSignals: next.slice(0, 2000),
  };
}

export const SPIKE_BAR_SECONDS = 15 * 60;
export const TREND_BAR_SECONDS = 60 * 60;
export const SPIKE_LOOKBACK = 96;
export const CONFIRMATION_BARS = 6;
export const TREND_FAST_EMA_PERIOD = 89;
export const TREND_EMA_PERIOD = 233;

// Confluence-gated entry (validated OOS on the 4h footprint cache: the raw
// liquidation-spike trigger alone is net-negative after costs; requiring >=2
// order-flow confirmations flips it to a statistically significant positive
// edge). When the server omits confirmation features the scanner degrades
// gracefully to the original spike-only behaviour.
export const CONFLUENCE_MIN = 2;
export const CLV_GATE = 0.3;        // |CLV| threshold for directional alignment
export const VWZ_GATE = 1.0;        // |VWZ48| threshold for value/extension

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
  spikeAt: number;
  spikeHigh: number;
  spikeLow: number;
  thresholdUsd: number;
  liquidationUsd: number;
  source: LiquidationSource;
  zScore?: number;
}

export interface TradeSpikeSignal extends LiquidationSpike {
  id: string;
  confirmBarAt: number;
  confirmedAt: number;
  confirmClose: number;
  trendCloseAt: number;
  trendClose: number;
  ema89: number;
  ema233: number;
  /** Number of order-flow confirmations that passed (0..3). */
  confluenceCount: number;
  /** Which confirmations passed, for display. */
  confluence: ConfluenceKey[];
  /** Composite conviction 0..3 derived from confluence + spike strength. */
  conviction: number;
  /** A = highest conviction (confluence-complete), B = confluence-pass, C = baseline. */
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

export function scanLiquidationSpikeSignals(
  sym: string,
  candles: readonly LiquidationCandle[],
  oneHourCandles: readonly PriceCandle[],
  cutoff: number,
) {
  const signals: TradeSpikeSignal[] = [];
  const watches: Partial<Record<SpikeSide, LiquidationSpike & { _conf: ConfluenceKey[]; _hasFeat: boolean }>> = {};
  const trend = emaTrendSeries(oneHourCandles, cutoff);
  let trendIndex = -1;
  let lastClosedAt: number | null = null;
  let eligibleBars = 0;
  // A successor provides an additional guard against consuming the API's forming candle.
  for (let index = 0; index + 1 < candles.length; index++) {
    const bar = candles[index];
    const confirmAt = bar.time + SPIKE_BAR_SECONDS;
    if (confirmAt > cutoff) break;
    if (lastClosedAt !== null && bar.time !== lastClosedAt) {
      delete watches.short;
      delete watches.long;
    }
    lastClosedAt = confirmAt;
    while (trendIndex + 1 < trend.length && trend[trendIndex + 1].closeAt <= confirmAt) trendIndex++;
    const htf = trend[trendIndex];
    const hasFreshTrend = htf && confirmAt - htf.closeAt < TREND_BAR_SECONDS;

    for (const side of ["short", "long"] as const) {
      const watch = watches[side];
      if (!watch) continue;
      const short = side === "short";
      const barsAgo = (bar.time - watch.spikeAt) / SPIKE_BAR_SECONDS;
      const broke = short ? bar.close < watch.spikeLow : bar.close > watch.spikeHigh;
      const invalidated = short ? bar.close > watch.spikeHigh : bar.close < watch.spikeLow;
      const aligned = hasFreshTrend && (
        short
          ? (htf.close < htf.ema89 && htf.ema89 <= htf.ema * 1.0001)
          : (htf.close > htf.ema89 && htf.ema89 >= htf.ema * 0.9999)
      );
      if (barsAgo <= CONFIRMATION_BARS && broke && aligned) {
        const { conviction, tier } = tierFor(watch._conf.length, watch._hasFeat, watch.liquidationUsd, watch.thresholdUsd);
        signals.push({
          ...watch, id: `${sym}:${side}:${watch.spikeAt}`,
          confirmBarAt: bar.time, confirmedAt: confirmAt, confirmClose: bar.close,
          trendCloseAt: htf.closeAt, trendClose: htf.close, ema89: htf.ema89, ema233: htf.ema,
          confluenceCount: watch._conf.length, confluence: watch._conf, conviction, tier,
        } as TradeSpikeSignal);
      }
      if (broke || invalidated || barsAgo >= CONFIRMATION_BARS) delete watches[side];
    }

    if (!Object.hasOwn(SPIKE_SOURCES, bar.liqSource) || !Number.isFinite(bar.qvol) || bar.qvol <= 0) continue;
    const earliest = bar.time - SPIKE_LOOKBACK * SPIKE_BAR_SECONDS;
    const history = candles.slice(Math.max(0, index - SPIKE_LOOKBACK), index)
      .filter((previous) => previous.time >= earliest && previous.liqSource === bar.liqSource &&
        Number.isFinite(previous.qvol) && previous.qvol > 0);
    if (history.length < 48) continue;
    const turnover = history.map((previous) => previous.qvol).sort((a, b) => a - b);
    const minNotional = .0025 * percentile(turnover, .50);
    let hasBaseline = false;
    for (const side of ["short", "long"] as const) {
      const field = liqField[side];
      const values = history.map((previous) => previous[field as keyof LiquidationCandle])
        .filter((value): value is number => typeof value === "number" && Number.isFinite(value) && value >= 0)
        .sort((a, b) => a - b);
      if (values.length < 48 || values.filter((value) => value > 0).length < 10) continue;
      hasBaseline = true;
      const thresholdUsd = Math.max(percentile(values, .95), 3 * percentile(values, .50), minNotional);
      const liquidationUsd = bar[field as keyof LiquidationCandle] as number;
      if (!Number.isFinite(liquidationUsd) || liquidationUsd <= 0 || liquidationUsd < thresholdUsd) continue;
      // Separate per-side Z-score (96-bar rolling window of ONLY this side's liquidations):
      // baseline-scaled log1p with p90 winsorization prevents prior cascade outliers from
      // crushing subsequent real liquidation spikes down toward Z ≈ 0.
      const vn = values.length;
      const vp50 = values[Math.floor(vn / 2)];
      const vp75 = values[Math.floor(0.75 * (vn - 1))];
      const vScale = Math.max(vp50 > 0 ? vp50 : vp75, 1000);
      const yCur = Math.log1p(liquidationUsd / vScale);
      const yHist = values.map((v) => Math.log1p(v / vScale));
      const yCap = yHist[Math.floor(0.9 * (vn - 1))];
      let ySum = 0;
      for (const y of yHist) ySum += Math.min(y, yCap);
      const yMu = ySum / vn;
      let yVar = 0;
      for (const y of yHist) {
        const wy = Math.min(y, yCap);
        yVar += (wy - yMu) ** 2;
      }
      const yStd = Math.sqrt(yVar / vn);
      const sideZ = (yCur - yMu) / Math.max(yStd, 0.06);
      if (!(sideZ > 2.0)) continue;

      // Confluence gate: only arm a watch when enough order-flow confirmations
      // line up with the setup side. Without features, arm unconditionally
      // (legacy behaviour) but mark as baseline tier.
      const conf = evaluateConfluence(bar, side);
      if (conf.hasFeatures && conf.keys.length < CONFLUENCE_MIN) continue;
      watches[side] = {
        sym, side, spikeAt: bar.time, spikeHigh: bar.high, spikeLow: bar.low,
        thresholdUsd, liquidationUsd, source: bar.liqSource as LiquidationSource,
        zScore: Number.isFinite(sideZ) ? Number(sideZ.toFixed(2)) : 99,
        _conf: conf.keys, _hasFeat: conf.hasFeatures,
      };
    }
    if (hasBaseline) eligibleBars++;
  }
  const latestTrend = trend[trendIndex];
  const trendReady = latestTrend && lastClosedAt !== null && lastClosedAt - latestTrend.closeAt < TREND_BAR_SECONDS;
  const cleanWatches: LiquidationSpike[] = Object.values(watches).map(
    ({ _conf: _c, _hasFeat: _f, ...w }) => w,
  );
  return { signals, watches: cleanWatches, eligibleBars, trendReady: Boolean(trendReady), lastClosedAt };
}

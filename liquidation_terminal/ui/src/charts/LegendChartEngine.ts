import { useTerminalStore } from "../store/terminalStore";
import { FpBarEntry, FpSignal, isFxSym, isZ2EligibleCryptoSym, WallRow } from "../types/terminal";
import {
  binPriceHalfUp,
  calcEmaSeries,
  calcSessionVwapBands,
  ComputedLadderMetrics,
  computeLadderAnalytics,
  computeLiveZoneCountdownSec,
  fmtFpCell,
  fmtPx,
  fmtQtyCompact,
  fmtReverseTimer,
  fmtUsd,
  roundThrUi,
} from "../utils/formatters";
import { liveLadderMap, liveLadderStats, maybeFetchVisibleFootprint, registerChartHooks } from "../services/wsManager";
import { bosConfirmedAt, displayedBosPlan } from "../utils/bosPlan";
import { computeSeparateLiqZScoresWithMode } from "../utils/liqZScore";
import {
  isZ2AllowlistedPair,
  isZ2AllowlistedSym,
  snapPriorCandleTime,
  tradeSpikeBracketMultipliers,
  Z2_ALLOWLIST_ENABLED,
  Z2_SETUP_TYPE,
} from "../utils/liquidationSpikeSignal";
import {
  buildChartTradeBubbles,
  BubbleWallRef,
  ChartTradeBubble,
  normalizeRawBubblePrints,
} from "../utils/tradeBubbles";

import * as chartLibrary from "lightweight-charts";

// The chart controller progressively types its v4 pane/series integration.
const LightweightCharts: any = chartLibrary;

type ChartThemeKey = "obsidian" | "legend" | "emerald";

interface ThemePalette {
  bg: string;
  subBg: string;
  border: string;
  grid: string;
  text: string;
  crosshair: string;
  crosshairBg: string;
  up: string;
  down: string;
  upRgb: string;
  downRgb: string;
  poc: string;
  footBg: string;
}

const THEME_PALETTES: Record<ChartThemeKey, ThemePalette> = {
  obsidian: {
    bg: "#0b0e14",
    subBg: "#090c11",
    border: "rgba(255, 255, 255, 0.08)",
    grid: "rgba(255, 255, 255, 0.028)",
    text: "#8b94a8",
    crosshair: "rgba(255, 255, 255, 0.28)",
    crosshairBg: "#181d28",
    up: "#089981",
    down: "#f23645",
    upRgb: "8, 153, 129",
    downRgb: "242, 54, 69",
    poc: "#f8fafc",
    footBg: "rgba(11, 14, 20, 0.96)",
  },
  legend: {
    bg: "#020307",
    subBg: "#020307",
    border: "rgba(255, 255, 255, 0.12)",
    grid: "rgba(139, 61, 255, 0.045)",
    text: "#9ca3af",
    crosshair: "#8ab4f8",
    crosshairBg: "#1a2030",
    up: "#7cfc00",
    down: "#ff2a6d",
    upRgb: "124, 252, 0",
    downRgb: "255, 42, 109",
    poc: "#00f5d4",
    footBg: "rgba(2, 3, 7, 0.96)",
  },
  emerald: {
    bg: "#10141c",
    subBg: "#0d1017",
    border: "rgba(255, 255, 255, 0.09)",
    grid: "rgba(255, 255, 255, 0.03)",
    text: "#94a3b8",
    crosshair: "rgba(148, 163, 184, 0.40)",
    crosshairBg: "#1a2232",
    up: "#26a69a",
    down: "#ef5350",
    upRgb: "38, 166, 154",
    downRgb: "239, 83, 80",
    poc: "#fbbf24",
    footBg: "rgba(16, 20, 28, 0.96)",
  },
};

function getThemePalette(key?: string): ThemePalette {
  if (key === "legend" || key === "emerald") return THEME_PALETTES[key];
  return THEME_PALETTES.obsidian;
}

function bidHeatFill(t: number, th: ThemePalette): string {
  const c = Math.max(0, Math.min(1, t));
  return `rgba(${th.downRgb}, ${(0.18 + c * 0.56).toFixed(2)})`;
}

function askHeatFill(t: number, th: ThemePalette): string {
  const c = Math.max(0, Math.min(1, t));
  return `rgba(${th.upRgb}, ${(0.18 + c * 0.56).toFixed(2)})`;
}

type HeatPaletteMode = "legend" | "deepcharts" | "neon" | "classic";

function thermalRgba(t: number, alpha: number, palette: HeatPaletteMode): string {
  const c = Math.max(0, Math.min(1, t));
  if (palette === "legend") {
    // CoinGlass Legend Model 1 magma gradient sampled from live txUEEkvT:
    // #2f113d deep plum -> #903a6b magenta -> #b05a70 rose -> #e59280 coral -> #faf1be cream peak
    let r: number, g: number, b: number;
    if (c < 0.30) {
      const k = c / 0.30;
      r = 47 + k * 97; g = 17 + k * 41; b = 61 + k * 46;
    } else if (c < 0.58) {
      const k = (c - 0.30) / 0.28;
      r = 144 + k * 32; g = 58 + k * 32; b = 107 + k * 5;
    } else if (c < 0.80) {
      const k = (c - 0.58) / 0.22;
      r = 176 + k * 53; g = 90 + k * 56; b = 112 + k * 16;
    } else {
      const k = (c - 0.80) / 0.20;
      r = 229 + k * 21; g = 146 + k * 95; b = 128 + k * 62;
    }
    return `rgba(${Math.round(r)},${Math.round(g)},${Math.round(b)},${alpha})`;
  }
  if (palette === "classic") {
    let r: number, g: number, b: number;
    if (c < 0.35) { const k = c / 0.35; r = 45 + k * 75; g = 16 + k * 14; b = 72 + k * 48; }
    else if (c < 0.70) { const k = (c - 0.35) / 0.35; r = 120 + k * 105; g = 30 + k * 78; b = 120 - k * 48; }
    else { const k = (c - 0.70) / 0.30; r = 225 + k * 25; g = 108 + k * 130; b = 72 + k * 124; }
    return `rgba(${Math.round(r)},${Math.round(g)},${Math.round(b)},${alpha})`;
  }
  if (palette === "neon") {
    // DeepCharts Neon OLED Gradient: #512FEB electric violet -> #8B3DFF neon purple -> #00F5D4 cyan peak
    let r: number, g: number, b: number;
    if (c < 0.45) {
      const k = c / 0.45;
      r = 45 + k * 56; g = 24 + k * 34; b = 145 + k * 95;
    } else if (c < 0.78) {
      const k = (c - 0.45) / 0.33;
      r = 101 - k * 55; g = 58 + k * 125; b = 240 + k * 10;
    } else {
      const k = (c - 0.78) / 0.22;
      r = 46 - k * 46; g = 183 + k * 62; b = 250 - k * 38;
    }
    return `rgba(${Math.round(r)},${Math.round(g)},${Math.round(b)},${alpha})`;
  }
  // DeepCharts Thermal VolBook Gradient: Sapphire Navy -> Cobalt -> Violet -> Warm Gold -> Cream
  let r: number, g: number, b: number;
  if (c < 0.32) {
    const k = c / 0.32;
    r = 18 + k * 38; g = 46 + k * 78; b = 135 + k * 105;
  } else if (c < 0.65) {
    const k = (c - 0.32) / 0.33;
    r = 56 + k * 122; g = 124 - k * 34; b = 240 + k * 10;
  } else {
    const k = (c - 0.65) / 0.35;
    r = 178 + k * 74; g = 90 + k * 125; b = 250 - k * 185;
  }
  return `rgba(${Math.round(r)},${Math.round(g)},${Math.round(b)},${alpha})`;
}

const THERMAL_LUT_CACHE = new Map<string, string[]>();
function getThermalLut(palette: HeatPaletteMode, alpha: number): string[] {
  const aKey = alpha.toFixed(2);
  const key = `${palette}:${aKey}`;
  const hit = THERMAL_LUT_CACHE.get(key);
  if (hit) return hit;
  const arr: string[] = new Array(65);
  for (let i = 0; i <= 64; i++) {
    arr[i] = thermalRgba(i / 64, Number(aKey), palette);
  }
  THERMAL_LUT_CACHE.set(key, arr);
  return arr;
}
function thermalRgbaFast(t: number, alpha: number, palette: HeatPaletteMode): string {
  const lut = getThermalLut(palette, alpha);
  const idx = Math.max(0, Math.min(64, Math.round(t * 64)));
  return lut[idx];
}

const PILL_META: Record<string, { buyBg: string; sellBg: string; buyTxt: string; sellTxt: string; stroke: string; fill: string }> = {
  fin:  { buyBg: "rgba(34, 211, 238, 0.90)", sellBg: "rgba(168, 85, 247, 0.92)", buyTxt: "0× Bot",          sellTxt: "0× Top",          stroke: "#22d3ee", fill: "rgba(34, 211, 238, 0.14)" },
  abs:  { buyBg: "rgba(16, 185, 129, 0.94)", sellBg: "rgba(239, 68, 68, 0.94)",   buyTxt: "Absorption",      sellTxt: "Absorption",      stroke: "#10b981", fill: "rgba(16, 185, 129, 0.14)" },
  trap: { buyBg: "rgba(16, 185, 129, 0.94)", sellBg: "rgba(239, 68, 68, 0.94)",   buyTxt: "Trapped shorts",  sellTxt: "Trapped longs",   stroke: "#10b981", fill: "rgba(245, 158, 11, 0.14)" },
  exh:  { buyBg: "rgba(16, 185, 129, 0.94)", sellBg: "rgba(239, 68, 68, 0.94)",   buyTxt: "Exhaustion",      sellTxt: "Exhaustion",      stroke: "#8b5cf6", fill: "rgba(139, 92, 246, 0.14)" },
  div:  { buyBg: "rgba(16, 185, 129, 0.94)", sellBg: "rgba(239, 68, 68, 0.94)",   buyTxt: "Bar divergence",  sellTxt: "Bar divergence",  stroke: "#60a5fa", fill: "rgba(96, 165, 250, 0.14)" },
  sdiv: { buyBg: "rgba(16, 185, 129, 0.94)", sellBg: "rgba(239, 68, 68, 0.94)",   buyTxt: "Bull divergence", sellTxt: "Bear divergence", stroke: "#e879f9", fill: "rgba(232, 121, 249, 0.14)" },
  lqr:  { buyBg: "rgba(34, 211, 238, 0.92)", sellBg: "rgba(244, 114, 182, 0.92)", buyTxt: "LQR",             sellTxt: "LQR",             stroke: "#22d3ee", fill: "rgba(34, 211, 238, 0.14)" },
  krj:  { buyBg: "rgba(0, 229, 168, 0.95)",  sellBg: "rgba(245, 158, 11, 0.95)",  buyTxt: "KRJ",             sellTxt: "KRJ",             stroke: "#00e5a8", fill: "rgba(0, 229, 168, 0.14)" },
  ofb:  { buyBg: "rgba(16, 185, 129, 0.95)", sellBg: "rgba(239, 68, 68, 0.95)",   buyTxt: "OFB",             sellTxt: "OFB",             stroke: "#10b981", fill: "rgba(16, 185, 129, 0.14)" },
};

export interface HoverWallState {
  wall: WallRow | null;
  bubble?: ChartTradeBubble | null;
  x: number;
  y: number;
  atr?: number | null;
  hoverPrice?: number | null;
}

export interface HoverFpSummary {
  poc: number;
  vah: number;
  val: number;
  vol: number;
  delta: number;
  deltaPct: number;
  cumDelta: number;
  minDelta: number;
  maxDelta: number;
  imbCount: number;
  auctionTag: string | null;
}

export interface HoverHudPayload {
  ohlcHtml?: string;
  subLiqText?: string;
  fpSummary?: HoverFpSummary | null;
  atr14?: number | null;
  cursorPrice?: number | null;
}

export interface ChartController {
  resetAllScales: (fitTime?: boolean) => void;
  focusRange: (fromTs: number, toTs: number) => void;
  zoomStep: (factor: number) => void;
  panStep: (bars: number) => void;
  getPriceY: (price: number) => number | null;
  getPriceScaleWidth: () => number;
  resize: () => void;
  redraw: () => void;
  destroy: () => void;
}

export function mountLegendCharts(
  mainEl: HTMLElement,
  subEl: HTMLElement,
  wtEl: HTMLElement,
  onHoverWall: (w: HoverWallState) => void,
  onCrosshairHud: (h: HoverHudPayload | null) => void,
): ChartController {
  const initTh = getThemePalette(useTerminalStore.getState().chartTheme);
  const dcLayout = { background: { color: initTh.bg }, textColor: initTh.text, fontFamily: "Inter, system-ui, sans-serif", attributionLogo: false };
  const dcGrid = { vertLines: { visible: true, color: initTh.grid }, horzLines: { visible: true, color: initTh.grid } };
  const borderCol = initTh.border;

  const mainChart = LightweightCharts.createChart(mainEl, {
    layout: { ...dcLayout, fontSize: 12 },
    grid: dcGrid,
    crosshair: {
      mode: LightweightCharts.CrosshairMode.Normal,
      vertLine: { color: initTh.crosshair, labelBackgroundColor: initTh.crosshairBg },
      horzLine: { color: initTh.crosshair, labelBackgroundColor: initTh.crosshairBg },
    },
    handleScroll: { mouseWheel: true, pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: true },
    handleScale: { mouseWheel: true, pinch: true, axisPressedMouseMove: { time: true, price: true } },
    timeScale: { timeVisible: true, secondsVisible: false, borderColor: borderCol, rightOffset: 16, minBarSpacing: 1.5, kineticScroll: { mouse: true, touch: true } },
    rightPriceScale: {
      visible: true, autoScale: true, minimumWidth: 86, borderColor: borderCol,
      entireTextOnly: true, alignLabels: true, scaleMargins: { top: 0.14, bottom: 0.12 },
    },
  });

  const subChart = LightweightCharts.createChart(subEl, {
    layout: { background: { color: initTh.subBg }, textColor: initTh.text, fontFamily: "Inter, system-ui, sans-serif", attributionLogo: false, fontSize: 11 },
    grid: { vertLines: { visible: true, color: initTh.grid }, horzLines: { visible: false } },
    timeScale: { timeVisible: true, secondsVisible: false, borderColor: borderCol, rightOffset: 16, minBarSpacing: 1.5 },
    rightPriceScale: { visible: true, autoScale: true, minimumWidth: 80, borderColor: borderCol, entireTextOnly: true },
    leftPriceScale: { visible: false, autoScale: true, minimumWidth: 64, borderColor: borderCol },
  });

  const wtChart = LightweightCharts.createChart(wtEl, {
    layout: { background: { color: initTh.subBg }, textColor: initTh.text, fontFamily: "Inter, system-ui, sans-serif", attributionLogo: false, fontSize: 11 },
    grid: { vertLines: { visible: true, color: initTh.grid }, horzLines: { visible: false } },
    timeScale: { timeVisible: true, secondsVisible: false, borderColor: borderCol, rightOffset: 16, minBarSpacing: 1.5 },
    rightPriceScale: { visible: true, autoScale: true, minimumWidth: 80, borderColor: borderCol, entireTextOnly: true, scaleMargins: { top: 0.24, bottom: 0.14 } },
    leftPriceScale: { visible: false },
  });

  const candleSeries = mainChart.addCandlestickSeries({
    upColor: initTh.up,
    downColor: initTh.down,
    borderVisible: false,
    wickUpColor: initTh.up,
    wickDownColor: initTh.down,
  });
  const ema89Series = mainChart.addLineSeries({
    color: "rgba(56, 189, 248, 0.85)", lineWidth: 1, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false,
  });
  const ema233Series = mainChart.addLineSeries({
    color: "rgba(0, 229, 168, 0.85)", lineWidth: 1, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false,
  });
  const vwapSeries = mainChart.addLineSeries({
    color: "rgba(251, 191, 36, 0.90)", lineWidth: 1.5, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false,
  });
  const vwapUpperSeries = mainChart.addLineSeries({
    color: "rgba(34, 211, 238, 0.42)", lineWidth: 1, lineStyle: 2, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false,
  });
  const vwapLowerSeries = mainChart.addLineSeries({
    color: "rgba(34, 211, 238, 0.42)", lineWidth: 1, lineStyle: 2, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false,
  });
  const vwapUpper2Series = mainChart.addLineSeries({
    color: "rgba(255, 59, 107, 0.56)", lineWidth: 1, lineStyle: 2, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false,
  });
  const vwapLower2Series = mainChart.addLineSeries({
    color: "rgba(34, 197, 94, 0.68)", lineWidth: 1, lineStyle: 2, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false,
  });

  const sweptLongSeries = subChart.addHistogramSeries({ color: "#00e5a8", priceFormat: { type: "volume" }, priceScaleId: "liq", lastValueVisible: false, priceLineVisible: false });
  const sweptShortSeries = subChart.addHistogramSeries({ color: "#fb923c", priceFormat: { type: "volume" }, priceScaleId: "liq", lastValueVisible: false, priceLineVisible: false });
  subChart.priceScale("liq").applyOptions({ visible: true, autoScale: true, scaleMargins: { top: 0.24, bottom: 0.12 } });
  const doiSeries = subChart.addHistogramSeries({ priceFormat: { type: "volume" }, priceScaleId: "right", lastValueVisible: false, priceLineVisible: false });
  const cvdSeries = subChart.addLineSeries({ color: "#22d3ee", lineWidth: 1.5, priceFormat: { type: "volume" }, priceScaleId: "left", lastValueVisible: false, priceLineVisible: false });

  const wtHistSeries = wtChart.addHistogramSeries({ priceScaleId: "right", lastValueVisible: false, priceLineVisible: false, title: "WT1-WT2" });
  const wt1Series = wtChart.addLineSeries({ color: "#38bdf8", lineWidth: 1.5, priceScaleId: "right", lastValueVisible: false, priceLineVisible: false });
  const wt2Series = wtChart.addLineSeries({ color: "#ff3b6b", lineWidth: 1.3, priceScaleId: "right", lastValueVisible: false, priceLineVisible: false });
  wt1Series.createPriceLine({ price: 53, color: "rgba(148,163,184,0.32)", lineWidth: 1, lineStyle: 2, axisLabelVisible: false, title: "+53" });
  wt1Series.createPriceLine({ price: -53, color: "rgba(148,163,184,0.32)", lineWidth: 1, lineStyle: 2, axisLabelVisible: false, title: "-53" });

  let colHeatMap = new Map<number, [number, number][]>();
  let tsToIdx = new Map<number, number>();
  let lastBarOuterTop = new Map<number, number>();
  let lastBarOuterBot = new Map<number, number>();
  let renderedBubbles: Array<{ b: ChartTradeBubble; cx: number; cy: number; r: number }> = [];
  const enginePriceLines: any[] = [];
  let syncingRange = false;
  let fpPanTimer = 0;
  let overlayRafId = 0;
  let lastFpLiveRedrawMs = 0;
  const scheduleOverlayRedraw = () => {
    if (overlayRafId) return;
    overlayRafId = requestAnimationFrame(() => {
      overlayRafId = 0;
      mainChart.applyOptions({});
    });
  };

  // Cached computed Footprint bar analytics & grouped rows (avoids recomputing 60fps on pan/hover)
  let cachedFpDataRef: any = null;
  let cachedFpVisTick = -1;
  let cachedFpImbRatio = -1;
  const fpBarCache = new Map<number, { mRows: [number, number, number][]; metrics: ComputedLadderMetrics }>();

  // Cached Trade Bubbles clustering (avoids O(N log N) clustering on mousemove/pan)
  let cachedBubblesDeps: {
    bmRef: any;
    dtRef: any;
    candlesRef: any;
    sym: string;
    chartType: string;
    scaleMode: string;
    bubbleMinUsd: number;
    globalMinUsd: number;
    bmEx: string;
    barWKey: number;
  } | null = null;
  let cachedChartBubbles: ChartTradeBubble[] = [];

  // Zoom-gesture fast path: while the user is actively zooming/panning the overlay
  // renders a lightweight pass (no heatmap cells, no label pills, dot chevrons) and
  // one settle timer restores full detail — this keeps wheel zoom smooth instead of
  // repainting the entire canvas overlay per wheel tick.
  let lastUserRangeTs = 0;
  let overlaySettleTimer = 0;
  const markUserRange = () => {
    lastUserRangeTs = performance.now();
    if (!overlaySettleTimer) {
      overlaySettleTimer = window.setTimeout(() => {
        overlaySettleTimer = 0;
        scheduleOverlayRedraw();
      }, 170);
    }
  };

  const mapTsToChartX = (
    tsSec: number,
    candles: ReadonlyArray<{ time: number }>,
    tsApi: any,
    barW: number,
    fallbackRightX: number,
  ): number => {
    if (!candles.length) return 0;
    if (tsSec <= candles[0].time) {
      const x0 = tsApi.timeToCoordinate(candles[0].time);
      if (x0 === null) return 0;
      const stepS = candles.length > 1 ? Math.max(60, candles[1].time - candles[0].time) : 900;
      return x0 - ((candles[0].time - tsSec) / stepS) * barW;
    }
    const lastC = candles[candles.length - 1];
    if (tsSec >= lastC.time) {
      const xl = tsApi.timeToCoordinate(lastC.time);
      if (xl === null) return fallbackRightX;
      const stepS = candles.length > 1 ? Math.max(60, lastC.time - candles[candles.length - 2].time) : 900;
      return xl + ((tsSec - lastC.time) / stepS) * barW;
    }
    let lo = 0, hi = candles.length - 1;
    while (lo + 1 < hi) {
      const mid = (lo + hi) >> 1;
      if (candles[mid].time <= tsSec) lo = mid;
      else hi = mid;
    }
    const xA = tsApi.timeToCoordinate(candles[lo].time);
    const xB = tsApi.timeToCoordinate(candles[hi].time);
    if (xA === null) return 0;
    if (xB === null) return xA;
    const dt = Math.max(1, candles[hi].time - candles[lo].time);
    return xA + ((tsSec - candles[lo].time) / dt) * (xB - xA);
  };

  class DeepChartsOverlayPrimitive {
    _chart: any = null;
    _series: any = null;
    attached({ chart, series }: any) { this._chart = chart; this._series = series; }
    paneViews() {
      const self = this;
      return [{
        zOrder() { return useTerminalStore.getState().chartType === "candles" ? "bottom" : "normal"; },
        renderer() {
          return {
            draw(target: any) {
              const s = useTerminalStore.getState();
              const d = s.data;
              if (!self._chart || !self._series || !d?.candles?.length) return;
              target.useMediaCoordinateSpace((scope: any) => {
                const ctx: CanvasRenderingContext2D = scope.context;
                const W: number = scope.mediaSize.width;
                const H: number = scope.mediaSize.height;
                const tsApi = self._chart.timeScale();
                const p2y = (p: number) => self._series.priceToCoordinate(p);
                const step = d.priceStep;
                const vis = tsApi.getVisibleLogicalRange();
                const visCount = Math.max(6, vis ? vis.to - vis.from : 140);
                const barW = Math.max(2, tsApi.width() / visCount);
                const showHeat = s.chartType === "candles" && s.lens !== "walls";
                const showWalls = (s.chartType === "candles" && s.lens !== "heat") || s.chartType === "fp_liq";
                const showFootprint = s.chartType === "footprint" || s.chartType === "fp_liq";
                const interacting = performance.now() - lastUserRangeTs < 150;

                // 1. 2D High-Certainty Liquidation Heatmap (Legend magma sparsity + gamma lift)
                if (showHeat && d.heatCells?.length && !(interacting && barW < 8)) {
                  const isLegendPal = s.heatPalette === "legend";
                  const baseAlpha = s.lens === "both" ? (isLegendPal ? 0.82 : 0.48) : 0.92;
                  // Suppress low-certainty murky wash; only high-density zones glow cleanly
                  const heatFloor = isLegendPal
                    ? (s.sensitivity === "low" ? 0.44 : s.sensitivity === "high" ? 0.18 : 0.30)
                    : (s.sensitivity === "low" ? 0.36 : s.sensitivity === "high" ? 0.16 : 0.22);
                  const floorSpan = Math.max(0.15, 1.0 - heatFloor);
                  const candles = d.candles;
                  const yArr = d.yPrices;
                  const firstY = p2y(yArr[0]), secondY = p2y(yArr[1] ?? yArr[0] + step);
                  const cellH = isLegendPal
                    ? Math.max(2.0, Math.abs((firstY ?? 0) - (secondY ?? 0)) * 0.94 + 0.35)
                    : Math.max(1.8, Math.abs((firstY ?? 0) - (secondY ?? 0)) + (s.lens === "bands" ? 1.6 : 0.5));
                  const iLo = Math.max(0, Math.floor((vis?.from ?? 0) - 2));
                  const iHi = Math.min(candles.length - 1, Math.ceil((vis?.to ?? candles.length - 1) + 2));
                  const xs: (number | null)[] = new Array(candles.length).fill(null);
                  for (let i = iLo; i <= iHi; i++) xs[i] = tsApi.timeToCoordinate(candles[i].time);
                  const yRowCache: (number | null | undefined)[] = new Array(yArr.length);
                  ctx.save();
                  for (let k = 0; k < d.heatCells.length; k++) {
                    const [ci, ri, t] = d.heatCells[k];
                    if (t < heatFloor) continue;
                    if (ci < iLo || ci > iHi) continue;
                    const cx = xs[ci];
                    if (cx === null || cx < -barW || cx > W + barW) continue;
                    let yt = yRowCache[ri];
                    if (yt === undefined) {
                      yt = p2y(yArr[ri] + step);
                      yRowCache[ri] = yt;
                    }
                    if (yt === null || yt < -20 || yt > H + 20) continue;
                    const tNorm = Math.min(1, Math.max(0, (t - heatFloor) / floorSpan));
                    const tEff = isLegendPal ? Math.pow(tNorm, 0.42) : t;
                    const aQ = Math.round(baseAlpha * Math.min(1, (isLegendPal ? 0.50 + 0.55 * tEff : 0.36 + 0.78 * tEff)) * 20) / 20;
                    ctx.fillStyle = thermalRgbaFast(tEff, aQ, s.heatPalette);
                    ctx.fillRect(cx - barW * 0.52, yt, barW * 1.06, cellH);
                  }
                  ctx.restore();
                }

                // 1b. Replay Line
                if (s.replayBarIdx >= 0 && d.candles[s.replayBarIdx]) {
                  const rx = tsApi.timeToCoordinate(d.candles[s.replayBarIdx].time);
                  if (rx !== null && rx >= 0 && rx <= W) {
                    ctx.save();
                    ctx.setLineDash([4, 3]);
                    ctx.strokeStyle = "#38bdf8";
                    ctx.lineWidth = 1.5;
                    ctx.beginPath(); ctx.moveTo(rx, 0); ctx.lineTo(rx, H); ctx.stroke();
                    ctx.restore();
                  }
                }

                const th = getThemePalette(s.chartTheme);

                // 1c. Bookmap Resting Wall Heatmap Bands (drawn behind candles cleanly)
                const bmData = s.whaleBookmapData;
                const bmActive = s.chartType === "bookmap" || (s.chartType === "candles" && s.showWhaleOrders && Boolean(bmData?.supported));
                const bmWallMaxX = s.showProfile ? W - 110 : W - 12;

                let bmVisOpen: typeof bmData extends { openWalls: infer T } ? T : any[] = [];
                if (bmActive && bmData?.supported && bmData.bookmapBands?.length) {
                  const filtBands = bmData.bookmapBands.filter((w) => {
                    if (w.side === "bid" && !s.bookmapShowBids) return false;
                    if (w.side === "ask" && !s.bookmapShowAsks) return false;
                    if (!w.isOpen && !s.bookmapShowCancelled) return false;
                    if (w.usd < s.bookmapMinUsd) return false;
                    if (s.bookmapMarket === "futures" && w.marketType !== "Perp") return false;
                    if (s.bookmapMarket === "spot" && w.marketType !== "Spot") return false;
                    if (s.bookmapExchange !== "all" && w.exchange.toLowerCase() !== s.bookmapExchange.toLowerCase()) return false;
                    return true;
                  });
                  if (filtBands.length) {
                    const maxBandUsd = Math.max(s.bookmapMinUsd * 1.1, ...filtBands.map((w) => w.usd));
                    const logDen = Math.max(0.5, Math.log1p(maxBandUsd / Math.max(1, s.bookmapMinUsd)));
                    ctx.save();
                    for (const w of filtBands) {
                      const wy = p2y(w.price);
                      if (wy === null || wy < 4 || wy > H - 14) continue;
                      const isSel = s.selectedBookmapWallId === w.id;
                      const x0 = Math.max(0, mapTsToChartX(w.startAt, d.candles, tsApi, barW, bmWallMaxX));
                      const x1 = w.isOpen ? bmWallMaxX : Math.min(bmWallMaxX, mapTsToChartX(w.endAt || w.updatedAt, d.candles, tsApi, barW, bmWallMaxX));
                      if (x1 <= x0 + 1 && !w.isOpen) continue;
                      const bx0 = Math.min(x0, bmWallMaxX - 4);
                      const bx1 = w.isOpen ? bmWallMaxX : Math.max(bx0 + 3, x1);
                      const t = Math.min(1, Math.max(0, Math.log1p(w.usd / Math.max(1, s.bookmapMinUsd)) / logDen));
                      const bandH = isSel ? 9 : w.isOpen ? Math.round(3.5 + 5.5 * t) : Math.round(2 + 3.5 * t);
                      const alpha = isSel
                        ? 0.85
                        : w.isOpen
                          ? (s.chartType === "bookmap" ? 0.28 + 0.50 * t : 0.16 + 0.28 * t)
                          : (s.chartType === "bookmap" ? 0.14 + 0.24 * t : 0.08 + 0.12 * t);
                      const isBid = w.side === "bid";
                      ctx.fillStyle = isBid
                        ? `rgba(0, 229, 168, ${alpha.toFixed(2)})`
                        : `rgba(255, 77, 109, ${alpha.toFixed(2)})`;
                      ctx.fillRect(bx0, wy - bandH / 2, bx1 - bx0, bandH);
                      if (w.isOpen || isSel) {
                        ctx.strokeStyle = isSel
                          ? "#fbbf24"
                          : isBid
                            ? "rgba(0, 229, 168, 0.72)"
                            : "rgba(255, 77, 109, 0.72)";
                        ctx.lineWidth = isSel ? 1.5 : 0.8;
                        ctx.beginPath();
                        ctx.moveTo(bx0, wy);
                        ctx.lineTo(bx1, wy);
                        ctx.stroke();
                      }
                    }
                    ctx.restore();
                  }
                  bmVisOpen = bmData.openWalls.filter((w) => {
                    if (w.side === "bid" && !s.bookmapShowBids) return false;
                    if (w.side === "ask" && !s.bookmapShowAsks) return false;
                    if (w.remainingUsd < s.bookmapMinUsd) return false;
                    if (s.bookmapMarket === "futures" && w.marketType !== "Perp") return false;
                    if (s.bookmapMarket === "spot" && w.marketType !== "Spot") return false;
                    if (s.bookmapExchange !== "all" && w.exchange.toLowerCase() !== s.bookmapExchange.toLowerCase()) return false;
                    return true;
                  });
                }
                // 2. Liquidation Walls (Clean Forward High-Certainty Magnets in Compact Mode, Full Span in Detailed Mode)
                const isLegendPalW = s.heatPalette === "legend";
                const profW = s.showProfile ? Math.min(isLegendPalW ? 112 : 64, W * (isLegendPalW ? 0.105 : 0.075)) : 0;
                const wallMaxX = s.showProfile ? W - profW - 14 : W - 12;
                const detailed = s.chartLabels === "detailed";
                const labelYs: number[] = [];
                if (showWalls && d.walls?.length && s.replayBarIdx < 0) {
                  const candles = d.candles;
                  const lastC = candles[candles.length - 1];
                  const rawLastX = (tsApi.timeToCoordinate(lastC.time) ?? W * 0.78) + barW * 0.5;
                  const rightPlotX = Math.min(wallMaxX, rawLastX);
                  const sensMin = s.sensitivity === "low" ? 0.62 : s.sensitivity === "high" ? 0.30 : 0.48;
                  const compactAllowed = new Set<number>();
                  if (!detailed) {
                    const rankedActive: { idx: number; norm: number }[] = [];
                    for (let idx = 0; idx < d.walls.length; idx++) {
                      const w: WallRow = d.walls[idx];
                      if (idx === s.selectedWallIdx) { compactAllowed.add(idx); continue; }
                      if (w.status !== "ACTIVE" || w.norm < Math.max(sensMin, 0.48)) continue;
                      rankedActive.push({ idx, norm: w.norm });
                    }
                    rankedActive.sort((a, b) => b.norm - a.norm);
                    for (const item of rankedActive.slice(0, isLegendPalW ? 6 : 8)) compactAllowed.add(item.idx);
                  }
                  ctx.save();
                  ctx.font = "600 11px ui-monospace, Menlo, Consolas, monospace";
                  ctx.textBaseline = "middle";
                  for (let idx = 0; idx < d.walls.length; idx++) {
                    const w: WallRow = d.walls[idx];
                    const isSel = idx === s.selectedWallIdx;
                    if (!detailed && !compactAllowed.has(idx)) continue;
                    if (w.norm < sensMin && !isSel) continue;
                    if (s.chartType === "fp_liq" && w.status !== "ACTIVE") continue;
                    const yc = p2y(w.price);
                    if (yc === null || yc < -16 || yc > H + 16) continue;
                    const rawX0 = tsApi.timeToCoordinate(w.start_ts);
                    let x0 = rawX0 !== null ? rawX0 : w.start_ts < candles[0].time ? 0 : null;
                    if (x0 === null) continue;
                    let x1 = w.status === "ACTIVE" ? rightPlotX : (tsApi.timeToCoordinate(w.hit_ts ?? w.end_ts) ?? (w.end_ts < candles[0].time ? 0 : rightPlotX));
                    if (!detailed && !isSel && w.status === "ACTIVE") {
                      const forwardSpan = Math.min(220, Math.max(84, wallMaxX * 0.28));
                      x0 = Math.max(x0, rightPlotX - forwardSpan);
                    }
                    if (x1 <= 0 || x0 >= wallMaxX) continue;
                    x0 = Math.max(0, x0 - barW * 0.4);
                    x1 = Math.min(wallMaxX, Math.max(x0 + 6, x1));

                    const aliveAtReplay = s.replayBarIdx >= 0 && w.c0 <= s.replayBarIdx && (w.hit_bar === null || w.hit_bar >= s.replayBarIdx);
                    const h = isSel ? 3.2 : detailed ? (w.norm >= 0.72 ? 2.6 : 1.6) : (w.norm >= 0.72 ? 2.2 : 1.3);
                    const isShortWall = w.side === "short";
                    const rgb = isLegendPalW
                      ? (w.norm >= 0.72
                          ? "250, 241, 190"
                          : w.norm >= 0.56
                            ? "229, 146, 128"
                            : isShortWall ? "5, 173, 9" : "75, 123, 214")
                      : (w.norm >= 0.72
                          ? "251, 191, 36"
                          : isShortWall
                            ? "56, 189, 248"
                            : "244, 63, 94");
                    const col = `rgba(${rgb}, 0.90)`;
                    if (!detailed && !isSel && x1 - x0 > 18) {
                      const grad = ctx.createLinearGradient(x0, 0, x1, 0);
                      grad.addColorStop(0, `rgba(${rgb}, 0.04)`);
                      grad.addColorStop(0.55, `rgba(${rgb}, 0.34)`);
                      grad.addColorStop(1, `rgba(${rgb}, 0.84)`);
                      ctx.globalAlpha = s.replayBarIdx >= 0 && !aliveAtReplay ? 0.18 : 1.0;
                      ctx.fillStyle = grad;
                    } else {
                      ctx.globalAlpha = isSel ? 1.0 : s.replayBarIdx >= 0 && !aliveAtReplay ? 0.18 :
                        s.chartType === "fp_liq" ? 0.45 : w.status === "SWEPT" ? 0.58 : 0.85;
                      ctx.fillStyle = col;
                    }
                    ctx.beginPath();
                    ctx.roundRect(x0, yc - h / 2, x1 - x0, h, Math.min(3, h / 2));
                    ctx.fill();

                    if (detailed && w.status === "SWEPT" && x1 > 4 && x1 < wallMaxX - 2 && s.chartType === "candles") {
                      if (w.reaction === "SWEEP_REVERSAL") {
                        ctx.fillStyle = "#00e5a8";
                        ctx.beginPath();
                        ctx.moveTo(x1, yc - 4.5); ctx.lineTo(x1 + 4.5, yc);
                        ctx.lineTo(x1, yc + 4.5); ctx.lineTo(x1 - 4.5, yc);
                        ctx.closePath(); ctx.fill();
                      } else if (w.reaction === "CASCADE_BREAK") {
                        ctx.strokeStyle = "#f43f5e"; ctx.lineWidth = 1.8;
                        ctx.beginPath();
                        ctx.moveTo(x1 - 3.5, yc - 3.5); ctx.lineTo(x1 + 3.5, yc + 3.5);
                        ctx.moveTo(x1 + 3.5, yc - 3.5); ctx.lineTo(x1 - 3.5, yc + 3.5);
                        ctx.stroke();
                      }
                    }
                    if (isSel) { ctx.globalAlpha = 1.0; ctx.strokeStyle = "#38bdf8"; ctx.lineWidth = 1.6; ctx.stroke(); }

                    const inView = x1 >= 18 && x0 <= wallMaxX - 18;
                    const nearMaxRay = Boolean(s.showKeyLevels && d.overview && (
                      (d.overview.maxShortPrice && Math.abs((p2y(d.overview.maxShortPrice) ?? -999) - yc) < 16) ||
                      (d.overview.maxLongPrice && Math.abs((p2y(d.overview.maxLongPrice) ?? -999) - yc) < 16)
                    ));
                    const showWallPill = isSel || (!nearMaxRay && detailed && s.chartType === "candles" && ((w.is_major && w.status === "ACTIVE") || (s.replayBarIdx >= 0 && aliveAtReplay)));
                    if (inView && showWallPill) {
                      const overlap = labelYs.some((py) => Math.abs(py - yc) < 18);
                      if (!overlap || isSel) {
                        labelYs.push(yc);
                        const reactTag = w.status === "SWEPT"
                          ? w.reaction === "SWEEP_REVERSAL" ? ` · R+${w.bounce_pct}%` : w.reaction === "CASCADE_BREAK" ? ` · C${w.cascade_pct}%` : " · CHOP"
                          : "";
                        const txt = `${fmtPx(w.price, step)} · ${fmtUsd(w.peak_usd)}${reactTag}`;
                        const tw = ctx.measureText(txt).width;
                        let lx = w.status === "ACTIVE" && x1 + tw + 12 <= wallMaxX ? x1 + 4 : x1 - tw - 10;
                        lx = Math.max(4, Math.min(wallMaxX - tw - 10, lx));
                        ctx.globalAlpha = 1.0;
                        ctx.fillStyle = "rgba(8, 13, 23, 0.92)";
                        ctx.fillRect(lx, yc - 7.5, tw + 8, 15);
                        ctx.fillStyle = isSel ? "#38bdf8" : w.reaction === "SWEEP_REVERSAL" ? "#00e5a8" : w.reaction === "CASCADE_BREAK" ? "#f43f5e" : col;
                        ctx.fillText(txt, lx + 4, yc + 0.5);
                      }
                    }
                  }
                  ctx.globalAlpha = 1.0;
                  ctx.restore();
                }

                // 3. Institutional Footprint Bars (Cluster Modes, 70% VA, 300% Imbalances, Finished/Unfinished Auctions & Footer Matrix)
                const barOuterTop = new Map<number, number>();
                const barOuterBot = new Map<number, number>();
                const footerMatrixH = showFootprint && s.fpShowFooterStats && H >= 270 ? 82 : 0;
                const plotMaxY = H - footerMatrixH;
                if (showFootprint) {
                  const candles = d.candles;
                  const fpBars = s.fpData?.bars || {};
                  const baseTick = s.fpData?.fpTick || s.liveFpTick || 0.05;
                  const lastBarTs = candles[candles.length - 1]?.time;
                  const imbRatio = s.fpImbRatio || 3.0;
                  const clusterMode = s.fpClusterMode || "bid_ask";

                  interface RawFpBar {
                    ci: number;
                    cx: number;
                    c: any;
                    rows: [number, number, number][];
                    entry?: FpBarEntry;
                    isLiveForming: boolean;
                  }
                  const rawBars: RawFpBar[] = [];

                  for (let ci = 0; ci < candles.length; ci++) {
                    const c = candles[ci];
                    const cx = tsApi.timeToCoordinate(c.time);
                    if (cx === null || cx < -barW || cx > W + barW) continue;
                    const restEntry = fpBars[String(c.time)];
                    let rows: [number, number, number][] = [];
                    let isLiveForming = false;
                    if (c.time === lastBarTs && liveLadderMap.size > 0 && liveLadderStats.barTs === c.time) {
                      for (const [px, { bid, ask }] of liveLadderMap.entries()) {
                        rows.push([px, Number(bid.toFixed(4)), Number(ask.toFixed(4))]);
                      }
                      rows.sort((a, b) => a[0] - b[0]);
                      isLiveForming = true;
                    } else if (restEntry) {
                      rows = restEntry.rows || [];
                    }
                    rawBars.push({ ci, cx, c, rows, entry: restEntry, isLiveForming });
                  }

                  let refPx = s.livePrice ?? d.lastPrice ?? (candles[candles.length - 1]?.close || 1);
                  if (rawBars.length) refPx = rawBars[rawBars.length - 1].c.close;
                  const yA = p2y(refPx + baseTick), yB = p2y(refPx);
                  const rawRowPx = yA !== null && yB !== null ? Math.abs(yB - yA) : 4;
                  const cellW = Math.max(6, barW * 0.90);

                  // Smooth 4-stage Footprint tick grouping across ALL zoom widths to eliminate vertical snapping
                  let visualGroupMult = 1;
                  if (s.fpTickMult === 0) {
                    if (rawRowPx > 0.05) {
                      for (const m of [1, 2, 3, 4, 5, 8, 10, 15, 20, 25, 40, 50]) {
                        if (rawRowPx * m >= 14.5) { visualGroupMult = m; break; }
                        visualGroupMult = m;
                      }
                    }
                  } else if (rawRowPx > 0.05 && rawRowPx < 2.5) {
                    visualGroupMult = Math.max(1, Math.ceil(2.5 / rawRowPx));
                  }
                  const visTick = visualGroupMult > 1 ? roundThrUi(baseTick * visualGroupMult) : baseTick;

                  interface VisFpBar {
                    ci: number;
                    cx: number;
                    c: any;
                    rows: [number, number, number][];
                    metrics: ComputedLadderMetrics;
                    cumDelta: number;
                  }
                  const visBars: VisFpBar[] = [];
                  const sideVals: number[] = [];
                  const rowTotVals: number[] = [];
                  const rowAbsDeltas: number[] = [];

                  // Compute cumulative delta fallback if needed
                  let prevCumFromRest = 0;
                  if (rawBars.length > 0 && rawBars[0].ci > 0) {
                    for (let k = rawBars[0].ci - 1; k >= 0; k--) {
                      const ePrev = fpBars[String(candles[k].time)];
                      if (ePrev?.cumDelta !== undefined) { prevCumFromRest = ePrev.cumDelta; break; }
                    }
                  }
                  let runningCum = prevCumFromRest;

                  if (s.fpData !== cachedFpDataRef || visTick !== cachedFpVisTick || imbRatio !== cachedFpImbRatio) {
                    cachedFpDataRef = s.fpData;
                    cachedFpVisTick = visTick;
                    cachedFpImbRatio = imbRatio;
                    fpBarCache.clear();
                  }
                  for (const rb of rawBars) {
                    let mRows: [number, number, number][];
                    let metrics: ComputedLadderMetrics;
                    const cachedBar = !rb.isLiveForming ? fpBarCache.get(rb.c.time) : undefined;
                    if (cachedBar) {
                      mRows = cachedBar.mRows;
                      metrics = cachedBar.metrics;
                    } else {
                      mRows = rb.rows;
                      if (visualGroupMult > 1 && rb.rows.length > 0) {
                        const bMap = new Map<number, [number, number]>();
                        for (const [px, b, a] of rb.rows) {
                          const gp = binPriceHalfUp(px, visTick, 6);
                          const cur = bMap.get(gp) || [0, 0];
                          cur[0] += b;
                          cur[1] += a;
                          bMap.set(gp, cur);
                        }
                        mRows = [...bMap.entries()].sort((a, b) => a[0] - b[0]).map(([px, [b, a]]) => [px, b, a]);
                      }
                      const intraPair: [number, number] | null = rb.isLiveForming
                        ? [liveLadderStats.minDelta, liveLadderStats.maxDelta]
                        : rb.entry?.minDelta !== undefined && rb.entry?.maxDelta !== undefined
                        ? [rb.entry.minDelta, rb.entry.maxDelta]
                        : null;
                      metrics = computeLadderAnalytics(mRows, visTick, rb.c.close, imbRatio, 3, 0.70, intraPair);
                      if (!rb.isLiveForming && rb.entry) {
                        fpBarCache.set(rb.c.time, { mRows, metrics });
                      }
                    }
                    const cumD =
                      !rb.isLiveForming && rb.entry?.cumDelta !== undefined
                        ? rb.entry.cumDelta
                        : (runningCum + metrics.delta);
                    runningCum = cumD;

                    for (const [, b, a] of mRows) {
                      if (b > 0) sideVals.push(b);
                      if (a > 0) sideVals.push(a);
                      if (b + a > 0) rowTotVals.push(b + a);
                      const ad = Math.abs(a - b);
                      if (ad > 0) rowAbsDeltas.push(ad);
                    }
                    visBars.push({ ci: rb.ci, cx: rb.cx, c: rb.c, rows: mRows, metrics, cumDelta: cumD });
                  }

                  sideVals.sort((a, b) => a - b);
                  rowTotVals.sort((a, b) => a - b);
                  rowAbsDeltas.sort((a, b) => a - b);
                  const maxSide = sideVals.length ? sideVals[Math.min(sideVals.length - 1, Math.floor(sideVals.length * 0.96))] || sideVals[sideVals.length - 1] : 1;
                  const maxRowTot = rowTotVals.length ? rowTotVals[Math.min(rowTotVals.length - 1, Math.floor(rowTotVals.length * 0.96))] || rowTotVals[rowTotVals.length - 1] : 1;
                  const maxRowAbsD = rowAbsDeltas.length ? rowAbsDeltas[Math.min(rowAbsDeltas.length - 1, Math.floor(rowAbsDeltas.length * 0.96))] || rowAbsDeltas[rowAbsDeltas.length - 1] : 1;

                  const spineHalf = cellW >= 68 ? 3.5 : cellW >= 42 ? 2.8 : cellW >= 24 ? 2.0 : 1.25;
                  const colGap = cellW >= 42 ? 1.5 : 0.8;
                  const sideColW = Math.max(2, (cellW - spineHalf * 2 - colGap * 2) / 2);

                  const topSigLiftBars = new Set<number>();

                  ctx.save();
                  // Clip footprint clusters cleanly above Footer Statistics Matrix
                  if (footerMatrixH > 0) {
                    ctx.beginPath();
                    ctx.rect(0, 0, W, plotMaxY);
                    ctx.clip();
                  }

                  for (const vb of visBars) {
                    const { cx, c, rows, metrics } = vb;
                    const leftX = Math.round(cx - spineHalf - colGap - sideColW);
                    const rightX = Math.round(cx + spineHalf + colGap);
                    const fullW = Math.max(4, Math.round(rightX + sideColW - leftX));
                    const isUp = c.close >= c.open;
                    const yHi = p2y(c.high), yLo = p2y(c.low), yOp = p2y(c.open), yCl = p2y(c.close);

                    if (yHi !== null && yLo !== null) {
                      ctx.strokeStyle = isUp ? th.up : th.down;
                      ctx.globalAlpha = barW < 11 ? 0.95 : 0.82;
                      ctx.lineWidth = barW < 11 ? 1.3 : cellW >= 42 ? 1.6 : 1.2;
                      const crispCx = Math.round(cx) + 0.5;
                      ctx.beginPath(); ctx.moveTo(crispCx, yHi); ctx.lineTo(crispCx, yLo); ctx.stroke();
                      ctx.globalAlpha = 1.0;
                    }

                    // Stage 4 (Full Zoom-Out LOD < 11px): Collapse smoothly into crisp OHLC candles + POC line
                    if (!rows.length || barW < 11) {
                      if (yOp !== null && yCl !== null) {
                        const bw = Math.max(2, Math.min(cellW * 0.72, barW * 0.74));
                        ctx.fillStyle = isUp ? th.up : th.down;
                        ctx.globalAlpha = !rows.length ? 0.75 : 0.92;
                        ctx.fillRect(cx - bw / 2, Math.min(yOp, yCl), bw, Math.max(2, Math.abs(yCl - yOp)));
                        ctx.globalAlpha = 1.0;
                      }
                      if (rows.length > 0 && metrics.poc > 0) {
                        const yPoc = p2y(metrics.poc);
                        if (yPoc !== null) {
                          const bw = Math.max(3, Math.min(cellW * 0.85, barW * 0.82));
                          ctx.fillStyle = th.poc;
                          ctx.fillRect(cx - bw / 2, Math.round(yPoc) - 0.5, bw, 1.5);
                        }
                      }
                      continue;
                    }

                    // 3.1 Stacked Imbalance Zones (>= 3 consecutive diagonal imbalances)
                    if (s.fpShowImb && (metrics.stackedBuy.length > 0 || metrics.stackedSell.length > 0)) {
                      for (const [zLo, zHi] of metrics.stackedBuy) {
                        const yT = p2y(zHi + visTick * 0.5), yB2 = p2y(zLo - visTick * 0.5);
                        if (yT !== null && yB2 !== null) {
                          const zTop = Math.min(yT, yB2), zH = Math.max(3, Math.abs(yB2 - yT));
                          ctx.fillStyle = "rgba(0, 229, 168, 0.14)";
                          ctx.fillRect(leftX - 2, zTop, fullW + 4, zH);
                          ctx.fillStyle = "#00e5a8";
                          ctx.fillRect(leftX + fullW + 1, zTop, 2, zH);
                        }
                      }
                      for (const [zLo, zHi] of metrics.stackedSell) {
                        const yT = p2y(zHi + visTick * 0.5), yB2 = p2y(zLo - visTick * 0.5);
                        if (yT !== null && yB2 !== null) {
                          const zTop = Math.min(yT, yB2), zH = Math.max(3, Math.abs(yB2 - yT));
                          ctx.fillStyle = "rgba(255, 59, 107, 0.14)";
                          ctx.fillRect(leftX - 2, zTop, fullW + 4, zH);
                          ctx.fillStyle = "#ff3b6b";
                          ctx.fillRect(leftX - 3, zTop, 2, zH);
                        }
                      }
                    }

                    // 3.2 70% Value Area [VAL — VAH] Bracket & Subtle Institutional Tint
                    if (s.fpShowVa && rows.length >= 2) {
                      const yVah = p2y(metrics.vah + visTick * 0.5);
                      const yVal = p2y(metrics.val - visTick * 0.5);
                      if (yVah !== null && yVal !== null) {
                        const vaTop = Math.round(Math.min(yVah, yVal));
                        const vaBot = Math.round(Math.max(yVah, yVal));
                        const vaH = Math.max(2, vaBot - vaTop);
                        ctx.fillStyle = "rgba(56, 189, 248, 0.055)";
                        ctx.fillRect(leftX, vaTop, fullW, vaH);
                        if (cellW >= 18) {
                          const brkX = leftX - 2.5;
                          ctx.strokeStyle = "rgba(56, 189, 248, 0.82)";
                          ctx.lineWidth = 1.2;
                          ctx.beginPath();
                          ctx.moveTo(brkX + 3, vaTop + 0.5);
                          ctx.lineTo(brkX, vaTop + 0.5);
                          ctx.lineTo(brkX, vaBot - 0.5);
                          ctx.lineTo(brkX + 3, vaBot - 0.5);
                          ctx.stroke();
                        }
                      }
                    }

                    // 3.3 Cluster Rows (4 Institutional Modes)
                    let barTopCellY = yHi ?? Infinity, barBotCellY = yLo ?? -Infinity;
                    for (let ri = 0; ri < rows.length; ri++) {
                      const [rpx, bid, ask] = rows[ri];
                      const yTop = p2y(rpx + visTick * 0.5), yBot = p2y(rpx - visTick * 0.5);
                      if (yTop === null || yBot === null) continue;
                      const rowTop = Math.round(Math.min(yTop, yBot));
                      const rowH = Math.max(2, Math.round(Math.abs(yBot - yTop)) - 1);
                      barTopCellY = Math.min(barTopCellY, rowTop);
                      barBotCellY = Math.max(barBotCellY, rowTop + rowH);
                      if (rowTop + rowH < 0 || rowTop > plotMaxY) continue;

                      const inVa = !s.fpShowVa || (rpx >= metrics.val - visTick * 0.25 && rpx <= metrics.vah + visTick * 0.25);
                      const isPoc = Math.abs(rpx - metrics.poc) < visTick * 0.28;
                      const isBuyImb = s.fpShowImb && metrics.buyImbSet.has(rpx);
                      const isSellImb = s.fpShowImb && metrics.sellImbSet.has(rpx);
                      const rowDelta = ask - bid;
                      const rowTot = bid + ask;

                      if (clusterMode === "delta_profile") {
                        // Horizontal Delta Profile bar extending right (+) or left (-) from spine
                        ctx.fillStyle = inVa ? "rgba(15, 23, 42, 0.72)" : "rgba(15, 23, 42, 0.38)";
                        ctx.fillRect(leftX, rowTop, fullW, rowH);
                        const dFrac = Math.min(1, Math.pow(Math.abs(rowDelta) / Math.max(maxRowAbsD, 1e-9), 0.65));
                        const barLen = Math.max(1.5, Math.round(sideColW * dFrac));
                        if (rowDelta >= 0) {
                          ctx.fillStyle = isBuyImb ? "rgba(0, 245, 212, 0.86)" : "rgba(0, 229, 168, 0.62)";
                          ctx.fillRect(Math.round(cx + 1), rowTop, barLen, rowH);
                        } else {
                          ctx.fillStyle = isSellImb ? "rgba(255, 59, 107, 0.88)" : "rgba(255, 59, 107, 0.62)";
                          ctx.fillRect(Math.round(cx - 1 - barLen), rowTop, barLen, rowH);
                        }
                        if (cellW >= 28 && rowH >= 10) {
                          const fs = cellW >= 78 ? 11.2 : cellW >= 54 ? 10.5 : 9.2;
                          ctx.font = `${isBuyImb || isSellImb ? "800" : "600"} ${fs}px "JetBrains Mono", ui-monospace, monospace`;
                          ctx.textBaseline = "middle";
                          ctx.textAlign = "center";
                          ctx.fillStyle = rowDelta >= 0 ? "#a7f3d0" : "#fecdd3";
                          const dTxt = `${rowDelta >= 0 ? "+" : ""}${fmtFpCell(rowDelta, cellW < 54)}`;
                          ctx.fillText(dTxt, cx, rowTop + rowH / 2 + 0.5, fullW - 4);
                        }
                      } else if (clusterMode === "vol_delta") {
                        // Left = Total Row Volume profile, Right = Net Row Delta
                        const vFrac = Math.min(1, Math.pow(rowTot / Math.max(maxRowTot, 1e-9), 0.60));
                        const dFrac = Math.min(1, Math.pow(Math.abs(rowDelta) / Math.max(maxRowAbsD, 1e-9), 0.62));
                        ctx.fillStyle = `rgba(56, 189, 248, ${(0.18 + 0.56 * vFrac).toFixed(2)})`;
                        ctx.fillRect(leftX, rowTop, sideColW, rowH);
                        ctx.fillStyle = rowDelta >= 0
                          ? `rgba(0, 229, 168, ${(0.22 + 0.64 * dFrac).toFixed(2)})`
                          : `rgba(255, 59, 107, ${(0.22 + 0.64 * dFrac).toFixed(2)})`;
                        ctx.fillRect(rightX, rowTop, sideColW, rowH);
                        if (sideColW >= 16 && rowH >= 10) {
                          const fs = sideColW >= 42 ? 11.0 : sideColW >= 32 ? 10.2 : 8.8;
                          const tight = sideColW < 34;
                          ctx.font = `600 ${fs}px "JetBrains Mono", ui-monospace, monospace`;
                          ctx.textBaseline = "middle";
                          ctx.textAlign = "right";
                          ctx.fillStyle = "#e2e8f0";
                          ctx.fillText(fmtFpCell(rowTot, tight), leftX + sideColW - 2, rowTop + rowH / 2 + 0.5, sideColW - 3);
                          ctx.textAlign = "left";
                          ctx.fillStyle = rowDelta >= 0 ? "#6ee7b7" : "#fda4af";
                          ctx.fillText(`${rowDelta >= 0 ? "+" : ""}${fmtFpCell(rowDelta, tight)}`, rightX + 2, rowTop + rowH / 2 + 0.5, sideColW - 3);
                        }
                      } else if (clusterMode === "heat_ladder") {
                        // Thermal Volume Intensity Ladder
                        const vNorm = Math.min(1, Math.pow(rowTot / Math.max(maxRowTot, 1e-9), 0.62));
                        ctx.fillStyle = thermalRgba(vNorm, inVa ? 0.86 : 0.58, s.heatPalette);
                        ctx.fillRect(leftX, rowTop, fullW, rowH);
                        if (cellW >= 34 && rowH >= 10) {
                          ctx.font = `700 ${cellW >= 76 ? 11.0 : cellW >= 54 ? 10.2 : 9.0}px "JetBrains Mono", ui-monospace, monospace`;
                          ctx.textBaseline = "middle";
                          ctx.textAlign = "center";
                          ctx.fillStyle = vNorm > 0.65 ? "#060913" : "#f8fafc";
                          ctx.fillText(fmtFpCell(rowTot, cellW < 56), cx, rowTop + rowH / 2 + 0.5, fullW - 4);
                        }
                      } else {
                        // Default Institutional "Bid × Ask" Cluster Ladder
                        const tBid = Math.pow(Math.min(1, bid / Math.max(maxSide, 1e-9)), 0.58);
                        const tAsk = Math.pow(Math.min(1, ask / Math.max(maxSide, 1e-9)), 0.58);
                        const vaAlpha = inVa ? 1.0 : 0.72;
                        ctx.globalAlpha = vaAlpha;
                        ctx.fillStyle = isSellImb ? th.down : bidHeatFill(tBid, th);
                        ctx.fillRect(leftX, rowTop, sideColW, rowH);
                        ctx.fillStyle = isBuyImb ? th.up : askHeatFill(tAsk, th);
                        ctx.fillRect(rightX, rowTop, sideColW, rowH);
                        ctx.globalAlpha = 1.0;

                        if (cellW >= 30 && sideColW >= 15 && rowH >= 9.5) {
                          const fs = sideColW >= 48 ? 11.5 : sideColW >= 36 ? 10.5 : sideColW >= 25 ? 9.5 : 8.2;
                          const maxCellW = Math.max(8, sideColW - 3), tight = sideColW < 36;
                          ctx.textBaseline = "middle";
                          const midRowY = rowTop + rowH / 2 + 0.5;
                          const isTopBot = ri === 0 || ri === rows.length - 1;

                          ctx.font = `${isSellImb ? "800" : "600"} ${fs}px "JetBrains Mono", ui-monospace, monospace`;
                          ctx.textAlign = "right";
                          ctx.fillStyle = bid === 0 ? (isTopBot ? "#fbbf24" : "rgba(255,255,255,0.28)") : isSellImb ? "#ffffff" : "rgba(255,255,255,0.78)";
                          ctx.fillText(bid === 0 ? (isTopBot ? "0" : "·") : fmtFpCell(bid, tight), leftX + sideColW - 2, midRowY, maxCellW);

                          ctx.font = `${isBuyImb ? "800" : "600"} ${fs}px "JetBrains Mono", ui-monospace, monospace`;
                          ctx.textAlign = "left";
                          ctx.fillStyle = ask === 0 ? (isTopBot ? "#fbbf24" : "rgba(255,255,255,0.28)") : isBuyImb ? "#0b0d12" : "rgba(255,255,255,0.78)";
                          if (isBuyImb && (th.up === "#22e58a" || th.up === "#7cfc00" || th.up === "#00ff06")) ctx.fillStyle = "#02060c";
                          else if (isBuyImb) ctx.fillStyle = "#ffffff";
                          ctx.fillText(ask === 0 ? (isTopBot ? "0" : "·") : fmtFpCell(ask, tight), rightX + 2, midRowY, maxCellW);
                        }
                      }

                      // Crisp POC Frame across all cluster modes (CoinGlass Legend white frame / theme accent)
                      if (isPoc) {
                        ctx.strokeStyle = th.poc;
                        ctx.lineWidth = 1.15;
                        ctx.strokeRect(leftX + 0.5, rowTop + 0.5, fullW - 1, Math.max(1, rowH - 1));
                      }
                    }

                    if (Number.isFinite(barTopCellY)) barOuterTop.set(c.time, barTopCellY);
                    if (Number.isFinite(barBotCellY)) barOuterBot.set(c.time, barBotCellY);

                    // Open-Close Directional Candle Body inside Footprint
                    if (yOp !== null && yCl !== null) {
                      const bodyW = Math.max(3, Math.round(spineHalf * 2));
                      const bodyX = Math.round(cx - bodyW / 2);
                      const bodyTop = Math.min(yOp, yCl);
                      const bodyH = Math.max(2.5, Math.abs(yCl - yOp));
                      ctx.fillStyle = isUp ? th.up : th.down;
                      ctx.globalAlpha = 0.96;
                      ctx.fillRect(bodyX, bodyTop, bodyW, bodyH);
                      ctx.strokeStyle = "rgba(6, 9, 19, 0.78)";
                      ctx.lineWidth = 0.8;
                      ctx.strokeRect(bodyX + 0.4, bodyTop + 0.4, Math.max(1, bodyW - 0.8), Math.max(1, bodyH - 0.8));
                      ctx.globalAlpha = 1.0;
                    }

                    // 3.4 Finished (0×) vs Unfinished Auction Markers + Per-Bar Delta Header
                    const topAnchor = Math.min(yHi ?? Infinity, barTopCellY);
                    const botAnchor = Math.max(yLo ?? -Infinity, barBotCellY);
                    if (cellW >= 22 && rows.length >= 3) {
                      if (Number.isFinite(topAnchor) && topAnchor > 10) {
                        if (metrics.zeroTop) {
                          ctx.fillStyle = "#a855f7";
                          ctx.fillRect(cx - 5, topAnchor - 3.5, 10, 2);
                        } else if (metrics.unfinishedTop && cellW >= 32) {
                          ctx.fillStyle = "rgba(251, 191, 36, 0.85)";
                          ctx.fillRect(cx - 4, topAnchor - 3, 2.5, 2.5);
                          ctx.fillRect(cx + 1.5, topAnchor - 3, 2.5, 2.5);
                        }
                      }
                      if (Number.isFinite(botAnchor) && botAnchor < plotMaxY - 8) {
                        if (metrics.zeroBot) {
                          ctx.fillStyle = "#22d3ee";
                          ctx.fillRect(cx - 5, botAnchor + 1.5, 10, 2);
                        } else if (metrics.unfinishedBot && cellW >= 32) {
                          ctx.fillStyle = "rgba(251, 191, 36, 0.85)";
                          ctx.fillRect(cx - 4, botAnchor + 1.5, 2.5, 2.5);
                          ctx.fillRect(cx + 1.5, botAnchor + 1.5, 2.5, 2.5);
                        }
                      }
                    }

                    if (Number.isFinite(topAnchor) && topAnchor > 16 && cellW >= 26) {
                      const dStr = `${metrics.delta >= 0 ? "+" : ""}${fmtQtyCompact(metrics.delta)}`;
                      const liftPx = topSigLiftBars.has(c.time) ? 25 : 6;
                      if (topAnchor - liftPx > 8) {
                        ctx.font = `700 ${cellW >= 54 ? 11.0 : cellW >= 40 ? 10.2 : 9.2}px "JetBrains Mono", monospace`;
                        ctx.textAlign = "center"; ctx.textBaseline = "bottom";
                        ctx.fillStyle = metrics.delta >= 0 ? th.up : th.down;
                        ctx.fillText(dStr, cx, topAnchor - liftPx);
                      }
                    }
                  }

                  // Live Moving Horizontal Price Line over Footprint (synced 60fps with last tick)
                  const liveBar = candles[candles.length - 1];
                  const livePx = Number(s.livePrice ?? liveBar?.close ?? 0);
                  if (Number.isFinite(livePx) && livePx > 0) {
                    const yLive = p2y(livePx);
                    if (yLive !== null && yLive >= 4 && yLive <= plotMaxY - 4) {
                      const liveUp = liveBar ? livePx >= liveBar.open : true;
                      const liveCol = liveUp ? th.up : th.down;
                      const crispY = Math.round(yLive) + 0.5;
                      ctx.save();
                      ctx.strokeStyle = liveCol;
                      ctx.globalAlpha = 0.78;
                      ctx.lineWidth = 1.05;
                      ctx.setLineDash([4, 4]);
                      ctx.beginPath();
                      ctx.moveTo(0, crispY);
                      ctx.lineTo(W, crispY);
                      ctx.stroke();
                      ctx.setLineDash([]);
                      const lastCx = liveBar ? tsApi.timeToCoordinate(liveBar.time) : null;
                      if (lastCx !== null && lastCx >= 0 && lastCx <= W) {
                        ctx.globalAlpha = 1.0;
                        ctx.fillStyle = liveCol;
                        ctx.beginPath();
                        ctx.arc(lastCx, crispY, 2.8, 0, Math.PI * 2);
                        ctx.fill();
                        ctx.strokeStyle = "rgba(6, 9, 19, 0.92)";
                        ctx.lineWidth = 0.9;
                        ctx.stroke();
                      }
                      ctx.restore();
                    }
                  }
                  ctx.restore();

                  // 3.5 Synchronized Footprint Footer Statistics Matrix (Locked to X-Axis Zoom & Pan at 60fps)
                  if (footerMatrixH > 0 && visBars.length > 0) {
                    const mTop = Math.round(plotMaxY) + 0.5;
                    const hdrW = 66;
                    const rowH = (footerMatrixH - 2) / 5;
                    ctx.save();
                    ctx.fillStyle = th.footBg;
                    ctx.fillRect(0, mTop, W, footerMatrixH);
                    ctx.strokeStyle = th.border;
                    ctx.lineWidth = 1;
                    ctx.beginPath();
                    ctx.moveTo(0, mTop);
                    ctx.lineTo(W, mTop);
                    ctx.stroke();

                    for (let r = 1; r < 5; r++) {
                      const ry = Math.round(mTop + r * rowH) + 0.5;
                      ctx.strokeStyle = "rgba(56, 189, 248, 0.08)";
                      ctx.beginPath(); ctx.moveTo(0, ry); ctx.lineTo(W, ry); ctx.stroke();
                    }

                    let maxBarVol = 1e-9;
                    let maxAbsBarDelta = 1e-9;
                    for (const vb of visBars) {
                      if (vb.metrics.vol > maxBarVol) maxBarVol = vb.metrics.vol;
                      if (Math.abs(vb.metrics.delta) > maxAbsBarDelta) maxAbsBarDelta = Math.abs(vb.metrics.delta);
                    }

                    const colBoxW = Math.max(4, barW - 1);
                    const showCellText = barW >= 30;
                    const fontPx = barW >= 64 ? 10.8 : barW >= 46 ? 10.0 : 8.8;
                    ctx.font = `700 ${fontPx}px "JetBrains Mono", ui-monospace, monospace`;
                    ctx.textAlign = "center";
                    ctx.textBaseline = "middle";

                    ctx.save();
                    ctx.beginPath();
                    ctx.rect(hdrW, mTop, Math.max(0, W - hdrW), footerMatrixH);
                    ctx.clip();
                    for (const vb of visBars) {
                      const { cx, metrics, cumDelta } = vb;
                      if (cx + colBoxW / 2 < hdrW) continue;
                      const x0 = Math.round(cx - colBoxW / 2);
                      const wCol = Math.round(colBoxW);

                      // Row 0: Volume
                      const vAlpha = 0.08 + 0.28 * Math.min(1, metrics.vol / maxBarVol);
                      ctx.fillStyle = `rgba(56, 189, 248, ${vAlpha.toFixed(2)})`;
                      ctx.fillRect(x0, mTop + 1, wCol, rowH - 1);

                      // Row 1: Net Delta
                      const dAlpha = 0.12 + 0.42 * Math.min(1, Math.abs(metrics.delta) / maxAbsBarDelta);
                      ctx.fillStyle = metrics.delta >= 0
                        ? `rgba(0, 229, 168, ${dAlpha.toFixed(2)})`
                        : `rgba(255, 59, 107, ${dAlpha.toFixed(2)})`;
                      ctx.fillRect(x0, mTop + rowH, wCol, rowH - 1);

                      // Row 2: Delta %
                      const dpAlpha = 0.08 + 0.34 * Math.min(1, Math.abs(metrics.deltaPct) / 45);
                      ctx.fillStyle = metrics.deltaPct >= 0
                        ? `rgba(0, 229, 168, ${dpAlpha.toFixed(2)})`
                        : `rgba(255, 59, 107, ${dpAlpha.toFixed(2)})`;
                      ctx.fillRect(x0, mTop + rowH * 2, wCol, rowH - 1);

                      // Vertical cell separator
                      ctx.strokeStyle = "rgba(56, 189, 248, 0.07)";
                      ctx.beginPath(); ctx.moveTo(x0 + 0.5, mTop); ctx.lineTo(x0 + 0.5, H); ctx.stroke();

                      if (showCellText) {
                        const maxTxtW = Math.max(14, wCol - 3);
                        ctx.fillStyle = "#e2e8f0";
                        ctx.fillText(fmtQtyCompact(metrics.vol), cx, mTop + rowH * 0.5 + 0.5, maxTxtW);

                        ctx.fillStyle = metrics.delta >= 0 ? "#6ee7b7" : "#fda4af";
                        ctx.fillText(`${metrics.delta >= 0 ? "+" : ""}${fmtQtyCompact(metrics.delta)}`, cx, mTop + rowH * 1.5 + 0.5, maxTxtW);

                        ctx.fillStyle = metrics.deltaPct >= 0 ? "#34d399" : "#fb7185";
                        ctx.fillText(`${metrics.deltaPct >= 0 ? "+" : ""}${metrics.deltaPct.toFixed(0)}%`, cx, mTop + rowH * 2.5 + 0.5, maxTxtW);

                        ctx.fillStyle = "#cbd5e1";
                        const mmTxt = barW >= 62
                          ? `+${fmtQtyCompact(metrics.maxDelta)}/${fmtQtyCompact(metrics.minDelta)}`
                          : fmtQtyCompact(Math.abs(metrics.maxDelta) >= Math.abs(metrics.minDelta) ? metrics.maxDelta : metrics.minDelta);
                        ctx.fillText(mmTxt, cx, mTop + rowH * 3.5 + 0.5, maxTxtW);

                        ctx.fillStyle = cumDelta >= 0 ? "#38bdf8" : "#f472b6";
                        ctx.fillText(`${cumDelta >= 0 ? "+" : ""}${fmtQtyCompact(cumDelta)}`, cx, mTop + rowH * 4.5 + 0.5, maxTxtW);
                      }
                    }
                    ctx.restore();

                    // Frozen Left Matrix Header Labels
                    ctx.fillStyle = "rgba(10, 16, 29, 0.97)";
                    ctx.fillRect(0, mTop + 1, hdrW, footerMatrixH - 1);
                    ctx.strokeStyle = "rgba(56, 189, 248, 0.22)";
                    ctx.beginPath(); ctx.moveTo(hdrW + 0.5, mTop); ctx.lineTo(hdrW + 0.5, H); ctx.stroke();
                    ctx.font = '700 9.8px "Inter", ui-sans-serif, sans-serif';
                    ctx.textAlign = "left";
                    const rowLabels = ["VOL", "DELTA", "DELTA %", "MAX/MIN", "CUM Δ"];
                    const rowCols = ["#9db0d1", "#00e5a8", "#38bdf8", "#cbd5e1", "#22d3ee"];
                    for (let r = 0; r < 5; r++) {
                      ctx.fillStyle = rowCols[r];
                      ctx.fillText(rowLabels[r], 6, mTop + rowH * (r + 0.5) + 0.5);
                    }
                    ctx.restore();
                  }
                }

                lastBarOuterTop = barOuterTop;
                lastBarOuterBot = barOuterBot;

                // Shared 2D collision registry across Key Levels, PINs, Whales, Icebergs & Sweep Timers
                const usedBeamBoxes: { x0: number; x1: number; y: number; halfH?: number }[] = [];
                const boxesOverlap = (x0: number, x1: number, y: number, halfH: number, padX = 4, padY = 2) =>
                  usedBeamBoxes.some((b) => {
                    const bh = b.halfH ?? 9;
                    return !(x1 + padX < b.x0 || x0 - padX > b.x1) && Math.abs(b.y - y) < (halfH + bh + padY);
                  });

                const overlayMaxY = showFootprint && s.fpShowFooterStats && H > 260 ? H - 84 : H;
                ctx.save();
                ctx.beginPath();
                ctx.rect(0, 0, W, overlayMaxY);
                ctx.clip();

                // 4. Right-Axis Liquidation Profile Histogram
                if (s.showProfile && d.yPrices && d.tailProfile) {
                  const yArr = d.yPrices;
                  let vals = d.tailProfile;
                  let splitPx = s.livePrice ?? d.lastPrice;
                  if (s.replayBarIdx >= 0 && d.candles[s.replayBarIdx]) {
                    const snapArr = new Array(yArr.length).fill(0);
                    for (const [ri, usd] of colHeatMap.get(s.replayBarIdx) || []) snapArr[ri] = usd;
                    vals = snapArr;
                    splitPx = d.candles[s.replayBarIdx].close;
                  }
                  let pMax = 0;
                  const visibleBins: { price: number; val: number; top: number; h: number; isShort: boolean }[] = [];
                  for (let r = 0; r < yArr.length; r++) {
                    const v = vals[r];
                    if (!(v > 0)) continue;
                    const yTop = p2y(yArr[r] + step), yBot = p2y(yArr[r]);
                    if (yTop === null || yBot === null) continue;
                    const top = Math.min(yTop, yBot), bot = Math.max(yTop, yBot);
                    if (bot < 0 || top > overlayMaxY) continue;
                    if (v > pMax) pMax = v;
                    visibleBins.push({ price: yArr[r] + 0.5 * step, val: v, top, h: Math.max(2, bot - top - 0.5), isShort: yArr[r] + 0.5 * step >= splitPx });
                  }
                  if (pMax > 0 && visibleBins.length) {
                    ctx.save();
                    const isLegendProf = s.heatPalette === "legend";
                    for (const b of visibleBins) {
                      if (isLegendProf && b.val / pMax < 0.04) continue;
                      const bw = Math.max(1.5, (b.val / pMax) * profW);
                      if (isLegendProf) {
                        const bh = Math.min(2.6, Math.max(1.2, b.h));
                        const by = b.top + (b.h - bh) / 2;
                        ctx.fillStyle = b.isShort ? "rgba(5, 173, 9, 0.88)" : "rgba(66, 112, 199, 0.88)";
                        ctx.fillRect(W - bw - 1, by, bw, bh);
                        ctx.fillStyle = b.isShort ? "#22e628" : "#6c9bf2";
                        ctx.fillRect(W - bw - 1, by, 1.5, bh);
                      } else {
                        const grad = ctx.createLinearGradient(W, 0, W - bw, 0);
                        if (b.isShort) {
                          grad.addColorStop(0, `rgba(${th.upRgb}, 0.08)`);
                          grad.addColorStop(1, `rgba(${th.upRgb}, 0.56)`);
                        } else {
                          grad.addColorStop(0, `rgba(${th.downRgb}, 0.08)`);
                          grad.addColorStop(1, `rgba(${th.downRgb}, 0.56)`);
                        }
                        ctx.fillStyle = grad;
                        ctx.fillRect(W - bw - 2, b.top, bw, b.h);
                        ctx.fillStyle = b.isShort ? th.up : th.down;
                        ctx.fillRect(W - bw - 2, b.top, 1.5, b.h);
                      }
                    }
                    ctx.font = "600 10.5px ui-monospace, Menlo, Consolas, monospace";
                    ctx.textAlign = "right"; ctx.textBaseline = "middle";
                    const usedY: number[] = [];
                    for (const b of [...visibleBins].sort((a, b) => b.val - a.val).slice(0, isLegendProf ? 4 : (detailed ? 6 : 4))) {
                      const cy = b.top + b.h / 2;
                      if (cy < 28 || cy > overlayMaxY - 12 || usedY.some((py) => Math.abs(py - cy) < 18)) continue;
                      usedY.push(cy);
                      const lbl = fmtUsd(b.val);
                      const bw = Math.max(2, (b.val / pMax) * profW);
                      const tw = ctx.measureText(lbl).width;
                      ctx.fillStyle = "rgba(11, 14, 20, 0.86)";
                      ctx.beginPath(); ctx.roundRect(W - bw - tw - 11, cy - 6.5, tw + 7, 13, 3); ctx.fill();
                      ctx.fillStyle = isLegendProf ? (b.isShort ? "#22e628" : "#8ab0f7") : "#e2e8f0";
                      ctx.fillText(lbl, W - bw - 7, cy + 0.5);
                    }
                    ctx.restore();
                  }
                }

                // 5. Key Max Short / Long Liquidation Rays + Solid Right-Axis Price Pills (CoinGlass Legend Style)
                if (s.showKeyLevels && d.overview) {
                  const isLegendKey = s.heatPalette === "legend";
                  const shortCol = isLegendKey ? "#05ad09" : "#00e5a8";
                  const shortTxtCol = isLegendKey ? "#22e628" : "#00e5a8";
                  const longCol = isLegendKey ? "#4270c7" : "#ff3b6b";
                  const longTxtCol = isLegendKey ? "#6f9ef5" : "#ff3b6b";
                  const drawKeyLine = (px: number, usd: number, lineColor: string, txtColor: string, lblPrefix: string, aboveLine: boolean) => {
                    if (!px || !usd) return;
                    const yk = p2y(px);
                    if (yk === null || yk < 6 || yk > overlayMaxY - 6) return;
                    ctx.save();
                    ctx.setLineDash([5, 4]);
                    ctx.strokeStyle = lineColor;
                    ctx.lineWidth = isLegendKey ? 1.2 : 1.0;
                    ctx.beginPath(); ctx.moveTo(0, yk); ctx.lineTo(W, yk); ctx.stroke();
                    ctx.setLineDash([]);
                    // Crisp right-edge Y-axis price pill matching CoinGlass Legend
                    const pxTxt = fmtPx(px, step);
                    ctx.font = "700 10.5px ui-monospace, Menlo, Consolas, monospace";
                    const ptw = ctx.measureText(pxTxt).width;
                    const pw = ptw + 10;
                    const pxBoxX = Math.max(0, W - pw - 2);
                    const pxBoxY = Math.max(4, Math.min(overlayMaxY - 17, yk - 8.5));
                    ctx.fillStyle = lineColor;
                    ctx.beginPath(); ctx.roundRect(pxBoxX, pxBoxY, pw, 17, 2); ctx.fill();
                    ctx.fillStyle = "#08100c";
                    if (!aboveLine && isLegendKey) ctx.fillStyle = "#f8fafc";
                    ctx.textAlign = "center"; ctx.textBaseline = "middle";
                    ctx.fillText(pxTxt, pxBoxX + pw / 2, pxBoxY + 9);
                    // Left-aligned full label ray tag
                    const tag = `${lblPrefix} · ${fmtUsd(usd)}`;
                    ctx.font = "600 11px Inter, ui-monospace, monospace";
                    const tw = ctx.measureText(tag).width;
                    let boxY = aboveLine ? Math.max(6, yk - 17) : Math.min(overlayMaxY - 18, yk + 3);
                    const tx = boxY < 86 ? Math.max(280, Math.min(wallMaxX - tw - 10, wallMaxX * 0.52)) : 12;
                    if (usedBeamBoxes.some((b) => Math.abs(b.y - (boxY + 7.5)) < 16 && !(tx + tw < b.x0 || tx > b.x1))) {
                      boxY = aboveLine ? Math.min(overlayMaxY - 18, yk + 3) : Math.max(6, yk - 17);
                    }
                    usedBeamBoxes.push({ x0: tx - 4, x1: tx + tw + 4, y: boxY + 7.5, halfH: 8 });
                    ctx.fillStyle = "rgba(8, 11, 18, 0.92)";
                    ctx.beginPath(); ctx.roundRect(tx - 4, boxY, tw + 8, 15, 3); ctx.fill();
                    ctx.fillStyle = txtColor; ctx.textAlign = "left"; ctx.textBaseline = "middle";
                    ctx.fillText(tag, tx, boxY + 7.5);
                    ctx.restore();
                  };
                  drawKeyLine(d.overview.maxShortPrice, d.overview.maxShortUsd, shortCol, shortTxtCol, "Max short liquidation", true);
                  drawKeyLine(d.overview.maxLongPrice, d.overview.maxLongUsd, longCol, longTxtCol, "Max long liquidation", false);
                }

                // 6. Pinned & Live-Hit Beams
                const drawTargets: { key: string; price: number; side: string; label: string; usd: number; isHit: boolean; isPinned: boolean }[] = [];
                const seenPin = new Set<string>();
                for (const hl of s.highlightedLevels) {
                  seenPin.add(hl.key);
                  drawTargets.push({ ...hl, isHit: Boolean(s.hitLevels[hl.key]), isPinned: true });
                }
                for (const [k, hit] of Object.entries(s.hitLevels)) {
                  if (seenPin.has(k) || hit.sym !== s.sym) continue;
                  drawTargets.push({ key: k, price: hit.price, side: hit.side, label: `${hit.label} HIT ${hit.hitUtc}`, usd: hit.usd, isHit: true, isPinned: false });
                }
                if (drawTargets.length) {
                  ctx.save(); ctx.font = "700 11px ui-monospace, monospace"; ctx.textBaseline = "middle";
                  for (const t of drawTargets) {
                    const yk = p2y(t.price);
                    if (yk === null || yk < -14 || yk > overlayMaxY + 10) continue;
                    const beamCol = t.isHit ? "#fbbf24" : t.side === "short" ? "#00e5a8" : "#38bdf8";
                    ctx.setLineDash(t.isHit ? [3, 3] : [6, 4]);
                    ctx.strokeStyle = t.isHit ? "rgba(251, 191, 36, 0.42)" : beamCol;
                    ctx.lineWidth = t.isPinned ? 1.5 : 1.0;
                    ctx.beginPath(); ctx.moveTo(detailed || t.isPinned ? 0 : Math.max(0, wallMaxX - 70), yk); ctx.lineTo(wallMaxX, yk); ctx.stroke(); ctx.setLineDash([]);
                    if (!t.isPinned || !detailed || interacting) continue;
                    const tag = `PIN · ${t.label}`;
                    const tw = ctx.measureText(tag).width;
                    const tx = Math.max(12, wallMaxX - tw - 20);
                    usedBeamBoxes.push({ x0: tx, x1: tx + tw + 12, y: yk, halfH: 9 });
                    ctx.fillStyle = "rgba(6, 9, 19, 0.94)";
                    ctx.beginPath(); ctx.roundRect(tx, yk - 8.5, tw + 10, 17, 4); ctx.fill();
                    ctx.strokeStyle = beamCol; ctx.lineWidth = 1.0; ctx.stroke();
                    ctx.fillStyle = beamCol; ctx.textAlign = "left";
                    ctx.fillText(tag, tx + 5, yk + 0.5);
                  }
                  ctx.restore();
                }

                // 7. Live Hyperliquid / Hyperdash Whale Resting Orders (Viewport-Adaptive & De-Conflicted vs SDIV/EXH/Icebergs)
                if (s.showWhaleOrders && s.whalesData?.orders?.length) {
                  const filt = s.whalesData.orders.filter((w) => {
                    if (w.sym !== s.sym) return false;
                    if (w.usd < s.whalesMinUsd) return false;
                    if (w.styleTag === "TPSL") return false;
                    if (s.whalesFilter === "named" && !w.hasName) return false;
                    if (s.whalesFilter === "dir" && w.styleTag !== "DIR") return false;
                    if (s.whalesFilter === "smart" && (w.styleTag !== "DIR" || !(w.isSmartMoney || w.allTimePnlUsd > 0))) return false;
                    return true;
                  });
                  // Aggregate multiple clips at the same (side, price) so one crisp horizontal beam shows combined size
                  const aggMap = new Map<string, { price: number; side: "buy" | "sell"; usd: number; count: number; who: string; isSmart: boolean }>();
                  for (const wo of filt) {
                    const gk = `${wo.side}:${wo.price.toFixed(6)}`;
                    const cur = aggMap.get(gk);
                    if (cur) {
                      cur.usd += wo.usd;
                      cur.count += 1;
                      cur.isSmart = cur.isSmart || Boolean(wo.isSmartMoney);
                    } else {
                      aggMap.set(gk, {
                        price: wo.price,
                        side: wo.side,
                        usd: wo.usd,
                        count: 1,
                        who: wo.displayName,
                        isSmart: Boolean(wo.isSmartMoney),
                      });
                    }
                  }
                  const allAgg = Array.from(aggMap.values()).sort((a, b) => b.usd - a.usd);
                  const maxPerSide = wallMaxX < 380 ? 1 : 2;
                  const whaleBeams = [
                    ...allAgg.filter((r) => r.side === "buy").slice(0, maxPerSide),
                    ...allAgg.filter((r) => r.side === "sell").slice(0, maxPerSide),
                  ];
                  if (whaleBeams.length) {
                    ctx.save();
                    const isUltraNarrow = wallMaxX < 380;
                    const isCompactSplit = wallMaxX < 560;
                    ctx.font = `700 ${isUltraNarrow ? "10px" : "10.5px"} ui-monospace, Menlo, Consolas, monospace`;
                    ctx.textBaseline = "middle";
                    for (const wb of whaleBeams) {
                      const rawY = p2y(wb.price);
                      if (rawY === null || rawY < 10 || rawY > overlayMaxY - 10) continue;
                      const isBuy = wb.side === "buy";
                      const col = isBuy ? "#00f5d4" : "#fb7185";
                      ctx.strokeStyle = isBuy ? "rgba(0, 245, 212, 0.56)" : "rgba(251, 113, 133, 0.56)";
                      ctx.setLineDash([4, 4]);
                      ctx.lineWidth = 1.1;
                      ctx.beginPath(); ctx.moveTo(0, rawY); ctx.lineTo(wallMaxX, rawY); ctx.stroke();
                      ctx.setLineDash([]);

                      const cntTxt = wb.count > 1 && !isUltraNarrow ? ` (${wb.count}x)` : "";
                      const whoShort = isCompactSplit
                        ? (wb.who.length > 9 ? `${wb.who.slice(0, 8)}…` : wb.who)
                        : (wb.who.length > 14 ? `${wb.who.slice(0, 13)}…` : wb.who);
                      const tag = isUltraNarrow
                        ? `HL ${isBuy ? "B" : "S"} ${fmtUsd(wb.usd)}`
                        : `HL ${isBuy ? "BID" : "ASK"} ${fmtUsd(wb.usd)}${cntTxt} · ${whoShort}`;
                      const tw = ctx.measureText(tag).width;
                      const boxW = tw + 10, boxH = 15, halfH = boxH / 2 + 1;
                      const maxTx = Math.max(10, wallMaxX - boxW - 14);
                      const candXList = Array.from(
                        new Set(
                          [
                            12,
                            Math.min(maxTx, Math.max(12, Math.round(wallMaxX * 0.34))),
                            Math.min(maxTx, Math.max(12, Math.round(wallMaxX * 0.62))),
                          ].filter((xv) => xv + boxW <= wallMaxX - 6),
                        ),
                      );
                      const yOffsets = [0, -16, 16, -32, 32];
                      let chosenX: number | null = null;
                      let chosenY: number | null = null;
                      for (const dy of yOffsets) {
                        const py = rawY + dy;
                        if (py < 12 || py > overlayMaxY - 12) continue;
                        if (rawY < 86 && py < 86 && candXList[0] === 12 && candXList.length > 1) {
                          // Avoid top-left Legend HUD overlay zone when split pane is short
                          for (const cx of candXList.slice(1).concat(candXList.slice(0, 1))) {
                            if (!boxesOverlap(cx, cx + boxW, py, halfH, 5, 2)) {
                              chosenX = cx;
                              chosenY = py;
                              break;
                            }
                          }
                        } else {
                          for (const cx of candXList) {
                            if (!boxesOverlap(cx, cx + boxW, py, halfH, 5, 2)) {
                              chosenX = cx;
                              chosenY = py;
                              break;
                            }
                          }
                        }
                        if (chosenX !== null && chosenY !== null) break;
                      }
                      if (chosenX === null || chosenY === null) continue;
                      usedBeamBoxes.push({ x0: chosenX, x1: chosenX + boxW, y: chosenY, halfH });

                      if (Math.abs(chosenY - rawY) > 2) {
                        ctx.strokeStyle = col;
                        ctx.lineWidth = 0.85;
                        ctx.beginPath();
                        ctx.moveTo(Math.max(4, chosenX - 5), rawY);
                        ctx.lineTo(chosenX, chosenY);
                        ctx.stroke();
                      }
                      ctx.fillStyle = "rgba(6, 9, 19, 0.92)";
                      ctx.beginPath(); ctx.roundRect(chosenX, chosenY - boxH / 2, boxW, boxH, 4); ctx.fill();
                      ctx.strokeStyle = col; ctx.lineWidth = 0.9; ctx.stroke();
                      ctx.fillStyle = col; ctx.textAlign = "left";
                      ctx.fillText(tag, chosenX + 5, chosenY + 0.5);
                    }
                    ctx.restore();
                  }
                }

                // 7c. Open Bookmap Liquidity Wall Badges
                if (bmActive && bmData?.supported) {
                  if (bmVisOpen.length && !interacting) {
                    const lastPx = bmData.lastPrice || 0;
                    const nearAsks = bmVisOpen
                      .filter((w) => w.side === "ask")
                      .sort((a, b) => Math.abs(a.price - lastPx) - Math.abs(b.price - lastPx))
                      .slice(0, s.chartType === "bookmap" ? 4 : 2);
                    const nearBids = bmVisOpen
                      .filter((w) => w.side === "bid")
                      .sort((a, b) => Math.abs(a.price - lastPx) - Math.abs(b.price - lastPx))
                      .slice(0, s.chartType === "bookmap" ? 4 : 2);
                    const labelWalls = [...nearAsks, ...nearBids];
                    if (s.selectedBookmapWallId) {
                      const selW = bmVisOpen.find((w) => w.id === s.selectedBookmapWallId);
                      if (selW && !labelWalls.some((x) => x.id === selW.id)) labelWalls.push(selW);
                    }
                    ctx.save();
                    ctx.font = "700 10px ui-monospace, Menlo, Consolas, monospace";
                    ctx.textBaseline = "middle";
                    for (const bw of labelWalls) {
                      const wy = p2y(bw.price);
                      if (wy === null || wy < 14 || wy > overlayMaxY - 14) continue;
                      const isBid = bw.side === "bid";
                      const col = bw.id === s.selectedBookmapWallId ? "#fbbf24" : (isBid ? "#00e5a8" : "#ff6b81");
                      const exShort = bw.exchange.slice(0, 3).toUpperCase();
                      const tag = `${exShort} ${isBid ? "BID" : "ASK"} ${fmtUsd(bw.remainingUsd)}`;
                      const tw = ctx.measureText(tag).width;
                      const boxW = tw + 10, boxH = 15, halfH = boxH / 2 + 1;
                      const bx = Math.max(12, wallMaxX - boxW - 10);
                      let cyLabel: number | null = null;
                      for (const dy of [0, -16, 16, -32, 32]) {
                        const py = wy + dy;
                        if (py >= 12 && py <= overlayMaxY - 12 && !boxesOverlap(bx, bx + boxW, py, halfH, 4, 2)) {
                          cyLabel = py;
                          break;
                        }
                      }
                      if (cyLabel === null) continue;
                      usedBeamBoxes.push({ x0: bx, x1: bx + boxW, y: cyLabel, halfH });
                      ctx.fillStyle = "rgba(6, 9, 19, 0.92)";
                      ctx.beginPath(); ctx.roundRect(bx, cyLabel - boxH / 2, boxW, boxH, 4); ctx.fill();
                      ctx.strokeStyle = col; ctx.lineWidth = 0.95; ctx.stroke();
                      ctx.fillStyle = col; ctx.textAlign = "left";
                      ctx.fillText(tag, bx + 5, cyLabel + 0.5);
                    }
                    ctx.restore();
                  }
                }

                // 8. De-Conflicted Live Icebergs Overlay (Fixes overlapping badges cleanly!)
                if (s.showIcebergs && s.iceEvents.length) {
                  const rawIce = s.iceEvents.filter((e) =>
                    e.sym === s.sym &&
                    e.totalUsd >= s.iceThreshUsd &&
                    (s.iceVenue === "all" || e.venue === s.iceVenue) &&
                    (s.iceStatusFilter !== "ACTIVE" || e.status === "ACTIVE")
                  );
                  // Consolidate Icebergs sitting within same price bucket across venues so one crisp badge represents combined size
                  const clusters: { price: number; side: "buy" | "sell"; totalUsd: number; fills: number; venues: Set<string>; active: boolean; firstTs: number }[] = [];
                  for (const ice of rawIce) {
                    const yk = p2y(ice.price);
                    if (yk === null || yk < 8 || yk > overlayMaxY - 8) continue;
                    const match = clusters.find((cl) => cl.side === ice.side && Math.abs((p2y(cl.price) ?? -999) - yk) < 12);
                    if (match) {
                      match.totalUsd += ice.totalUsd;
                      match.fills += ice.fills;
                      match.venues.add(ice.venue.slice(0, 2).toUpperCase());
                      match.active = match.active || ice.status === "ACTIVE";
                      match.firstTs = Math.min(match.firstTs, ice.firstTs);
                    } else {
                      clusters.push({
                        price: ice.price,
                        side: ice.side,
                        totalUsd: ice.totalUsd,
                        fills: ice.fills,
                        venues: new Set([ice.venue.slice(0, 2).toUpperCase()]),
                        active: ice.status === "ACTIVE",
                        firstTs: ice.firstTs,
                      });
                    }
                  }
                  const visClusters = clusters.slice(0, 6);
                  if (visClusters.length) {
                    ctx.save();
                    ctx.font = "700 10.5px ui-monospace, Menlo, Consolas, monospace";
                    ctx.textBaseline = "middle";
                    for (const cl of visClusters) {
                      const rawY = p2y(cl.price);
                      if (rawY === null) continue;
                      const isBuy = cl.side === "buy";
                      const col = isBuy ? "#22d3ee" : "#e879f9";
                      const vTxt = Array.from(cl.venues).join("+");
                      const tag = `◆ ${isBuy ? "BUY" : "SELL"} ICE ${fmtUsd(cl.totalUsd)} · ${cl.fills}x [${vTxt}]`;
                      const tw = ctx.measureText(tag).width;
                      const boxW = tw + 12, boxH = 16;
                      const tx = Math.max(12, wallMaxX - boxW - 14);

                      // Subtle line at true exact execution price
                      const xStart = Math.max(0, Math.min(tx - 16, tsApi.timeToCoordinate(Math.floor(cl.firstTs / 1000)) ?? tx - 140));
                      ctx.strokeStyle = isBuy ? `rgba(34, 211, 238, ${cl.active ? "0.70" : "0.32"})` : `rgba(232, 121, 249, ${cl.active ? "0.70" : "0.32"})`;
                      ctx.setLineDash(cl.active ? [5, 3] : [2, 3]);
                      ctx.lineWidth = cl.active ? 1.3 : 0.9;
                      ctx.beginPath(); ctx.moveTo(xStart, rawY); ctx.lineTo(tx, rawY); ctx.stroke(); ctx.setLineDash([]);

                      // Vertical slot stepping so multiple icebergs never overlap each other, Whale beams, SDIV/EXH, or PIN lines!
                      let pillY = rawY;
                      for (let stepTry = 0; stepTry < 8; stepTry++) {
                        const hit = boxesOverlap(tx, tx + boxW, pillY, boxH / 2 + 1, 4, 2);
                        if (!hit) break;
                        const delta = (Math.floor(stepTry / 2) + 1) * 19;
                        pillY = stepTry % 2 === 0 ? rawY - delta : rawY + delta;
                      }
                      if (pillY < 10 || pillY > overlayMaxY - 10 || boxesOverlap(tx, tx + boxW, pillY, boxH / 2 + 1, 2, 1)) continue;
                      usedBeamBoxes.push({ x0: tx, x1: tx + boxW, y: pillY, halfH: boxH / 2 + 1 });

                      // Crisp leader connector if stepped
                      if (Math.abs(pillY - rawY) > 2) {
                        ctx.strokeStyle = col; ctx.lineWidth = 0.8;
                        ctx.beginPath(); ctx.moveTo(tx - 6, rawY); ctx.lineTo(tx, pillY); ctx.stroke();
                      }
                      ctx.fillStyle = "rgba(6, 9, 19, 0.95)";
                      ctx.beginPath(); ctx.roundRect(tx, pillY - boxH / 2, boxW, boxH, 4); ctx.fill();
                      ctx.strokeStyle = col; ctx.lineWidth = 1.0; ctx.stroke();
                      ctx.fillStyle = col; ctx.textAlign = "left";
                      ctx.fillText(tag, tx + 6, pillY + 0.5);
                    }
                    ctx.restore();
                  }
                }

                // 9. Predicted Heatmap Sweep Zones & Live Reverse Countdown Timers
                if (s.showSweepTimers && s.sweepTiming?.ok && s.replayBarIdx < 0) {
                  const stPay = s.sweepTiming;
                  const nowMs = Date.now();
                  const rankRem = (z: any) =>
                    computeLiveZoneCountdownSec(z, stPay.computed_at_ms, stPay.spot_price, s.livePrice, s.sweepTimerMode, nowMs);
                  const zoneTargets = [
                    ...[...(stPay.short_walls_above || [])].sort((a, b) => rankRem(a) - rankRem(b)).slice(0, 1),
                    ...[...(stPay.long_walls_below || [])].sort((a, b) => rankRem(a) - rankRem(b)).slice(0, 1),
                  ];
                  if (zoneTargets.length) {
                    ctx.save();
                    ctx.font = "700 10.5px ui-monospace, Menlo, Consolas, monospace";
                    ctx.textBaseline = "middle";
                    for (const z of zoneTargets) {
                      const yCent = p2y(z.wall_price);
                      if (yCent === null || yCent < 8 || yCent > overlayMaxY - 8) continue;
                      const yHi = p2y(z.zone_high) ?? yCent - 6;
                      const yLo = p2y(z.zone_low) ?? yCent + 6;
                      const bandTop = Math.max(4, Math.min(yHi, yLo));
                      const bandBot = Math.min(overlayMaxY - 4, Math.max(yHi, yLo));
                      const bandH = Math.max(5, bandBot - bandTop);
                      // Right-edge sleek zone accent instead of giant candle-covering box
                      const bandX0 = Math.max(14, wallMaxX - 36);
                      const bandW = Math.max(18, wallMaxX - bandX0);

                      const remSec = computeLiveZoneCountdownSec(
                        z,
                        stPay.computed_at_ms,
                        stPay.spot_price,
                        s.livePrice,
                        s.sweepTimerMode,
                        nowMs,
                      );
                      const isShort = z.side === "short";
                      const isUrgent = remSec <= 1800 || z.hazard_regime === "IMMINENT_SWEEP" || z.hazard_regime === "RED_ALERT_IGNITED";
                      const mainCol = remSec === 0 ? "#fbbf24" : isUrgent ? "#f59e0b" : isShort ? th.up : th.down;
                      const fillRgba = remSec === 0
                        ? "rgba(251, 191, 36, 0.16)"
                        : isShort
                          ? `rgba(${th.upRgb}, 0.08)`
                          : `rgba(${th.downRgb}, 0.08)`;
                      const borderRgba = remSec === 0
                        ? "rgba(251, 191, 36, 0.65)"
                        : isUrgent
                          ? "rgba(245, 158, 11, 0.55)"
                          : isShort
                            ? `rgba(${th.upRgb}, 0.40)`
                            : `rgba(${th.downRgb}, 0.40)`;

                      ctx.fillStyle = fillRgba;
                      ctx.fillRect(bandX0, bandTop, bandW, bandH);
                      ctx.fillStyle = borderRgba;
                      ctx.fillRect(wallMaxX - 2, bandTop, 2, bandH);

                      ctx.strokeStyle = borderRgba;
                      ctx.lineWidth = isUrgent ? 1.0 : 0.75;
                      ctx.setLineDash([4, 4]);
                      ctx.beginPath();
                      ctx.moveTo(Math.max(14, wallMaxX - 140), yCent);
                      ctx.lineTo(wallMaxX, yCent);
                      ctx.stroke();
                      ctx.setLineDash([]);

                      const cdTxt = fmtReverseTimer(remSec);
                      const p4Pct = Math.round((z.sweep_prob?.["4h"] ?? 0) * 100);
                      const pxPfx = isFxSym(useTerminalStore.getState().sym) ? "" : "$";
                      const lbl = detailed
                        ? `${isShort ? "S↑" : "L↓"} ${pxPfx}${fmtPx(z.wall_price)} · ${cdTxt} · ${p4Pct}%`
                        : `${isShort ? "S↑" : "L↓"} ${cdTxt}`;

                      const tw = ctx.measureText(lbl).width;
                      const boxW = tw + 10;
                      const boxH = 16;
                      const tx = Math.max(12, wallMaxX - boxW - 6);

                      let pillY = yCent;
                      for (let stepTry = 0; stepTry < 8; stepTry++) {
                        if (!boxesOverlap(tx, tx + boxW, pillY, boxH / 2 + 1, 4, 2)) break;
                        const delta = (Math.floor(stepTry / 2) + 1) * 19;
                        pillY = stepTry % 2 === 0 ? yCent - delta : yCent + delta;
                      }
                      if (pillY < 10 || pillY > overlayMaxY - 10) continue;
                      usedBeamBoxes.push({ x0: tx, x1: tx + boxW, y: pillY, halfH: boxH / 2 + 1 });

                      if (Math.abs(pillY - yCent) > 2) {
                        ctx.strokeStyle = mainCol;
                        ctx.lineWidth = 0.85;
                        ctx.beginPath();
                        ctx.moveTo(tx - 5, yCent);
                        ctx.lineTo(tx, pillY);
                        ctx.stroke();
                      }

                      ctx.fillStyle = "rgba(6, 9, 19, 0.96)";
                      ctx.beginPath();
                      ctx.roundRect(tx, pillY - boxH / 2, boxW, boxH, 4);
                      ctx.fill();
                      ctx.strokeStyle = mainCol;
                      ctx.lineWidth = isUrgent ? 1.35 : 1.0;
                      ctx.stroke();
                      ctx.fillStyle = mainCol;
                      ctx.textAlign = "left";
                      ctx.fillText(lbl, tx + 7, pillY + 0.5);
                    }
                    ctx.restore();
                  }
                }
                ctx.restore();
              });
            },
          };
        },
      }];
    }
  }

  // Foreground overlay for DeepCharts clustered trade bubbles so orbs stay cleanly in front of candles
  class TradeBubblesPrimitive {
    _chart: any = null;
    _series: any = null;
    attached({ chart, series }: any) { this._chart = chart; this._series = series; }
    paneViews() {
      const self = this;
      return [{
        zOrder() { return "top"; },
        renderer() {
          return {
            draw(target: any) {
              const s = useTerminalStore.getState();
              const d = s.data;
              renderedBubbles = [];
              if (!self._chart || !self._series || !d?.candles?.length || !s.showTradeBubbles) {
                return;
              }
              target.useMediaCoordinateSpace((scope: any) => {
                const ctx: CanvasRenderingContext2D = scope.context;
                const W: number = scope.mediaSize.width;
                const H: number = scope.mediaSize.height;
                const tsApi = self._chart.timeScale();
                const p2y = (p: number) => self._series.priceToCoordinate(p);
                const vis = tsApi.getVisibleLogicalRange();
                const visCount = Math.max(6, vis ? vis.to - vis.from : 140);
                const barW = Math.max(2, tsApi.width() / visCount);
                const bubblesAllowed =
                  s.chartType === "candles" ||
                  s.chartType === "fp_liq" ||
                  s.chartType === "bookmap" ||
                  (s.chartType === "footprint" && barW < 11);
                if (!bubblesAllowed) return;

                const showFootprint = s.chartType === "footprint" || s.chartType === "fp_liq";
                const overlayMaxY = showFootprint && s.fpShowFooterStats && H > 260 ? H - 84 : H;
                const profW = s.showProfile ? Math.min(64, W * 0.075) : 0;
                const wallMaxX = s.showProfile ? W - profW - 44 : W - 12;
                const interacting = performance.now() - lastUserRangeTs < 150;

                const firstT = d.candles[0]?.time ?? 0;
                const lastC = d.candles[d.candles.length - 1];
                const lastT = lastC?.time ?? firstT;
                const tfSec =
                  d.candles.length > 1
                    ? Math.max(60, Number(lastC.time) - Number(d.candles[d.candles.length - 2].time))
                    : 900;
                const curAtr = atr14Arr.length ? atr14Arr[atr14Arr.length - 1] : null;
                const bmData = s.whaleBookmapData;

                const barWKey = Math.round(barW);
                const depsMatch = cachedBubblesDeps &&
                  cachedBubblesDeps.bmRef === bmData &&
                  cachedBubblesDeps.dtRef === s.deepTrades &&
                  cachedBubblesDeps.candlesRef === d.candles &&
                  cachedBubblesDeps.sym === s.sym &&
                  cachedBubblesDeps.chartType === s.chartType &&
                  cachedBubblesDeps.scaleMode === s.bubbleScaleMode &&
                  cachedBubblesDeps.bubbleMinUsd === s.bubbleMinUsd &&
                  cachedBubblesDeps.globalMinUsd === s.globalMinUsd &&
                  cachedBubblesDeps.bmEx === s.bookmapExchange &&
                  Math.abs(cachedBubblesDeps.barWKey - barWKey) <= 2;

                let chartBubbles: ChartTradeBubble[];
                if (depsMatch) {
                  chartBubbles = cachedChartBubbles;
                } else {
                  const rawPrints = normalizeRawBubblePrints(
                    bmData?.supported ? bmData.largeTrades : null,
                    s.deepTrades,
                    s.sym,
                  );
                  if (!rawPrints.length) {
                    cachedChartBubbles = [];
                    cachedBubblesDeps = null;
                    return;
                  }
                  const wallRefs: BubbleWallRef[] = [];
                  if (bmData?.supported && bmData.bookmapBands?.length) {
                    for (const bw of bmData.bookmapBands) {
                      wallRefs.push({
                        price: bw.price,
                        side: bw.side,
                        usd: bw.usd,
                        remainingUsd: bw.remainingUsd,
                        isOpen: bw.isOpen,
                      });
                    }
                  }
                  if (d.walls?.length) {
                    for (const lw of d.walls as WallRow[]) {
                      wallRefs.push({ price: lw.price, side: lw.side, usd: lw.peak_usd });
                    }
                  }
                  const bubbleFloor =
                    s.bubbleMinUsd > 0
                      ? s.bubbleMinUsd
                      : s.globalMinUsd > 0
                        ? Math.max(10_000, Math.round(s.globalMinUsd * 0.5))
                        : Math.max(12_000, Math.min(Number(s.deepTradesMinUsd || 25_000), 25_000));
                  chartBubbles = buildChartTradeBubbles(rawPrints, wallRefs, {
                    tfSec,
                    firstBarSec: firstT,
                    lastBarSec: lastT,
                    minUsd: bubbleFloor,
                    exchangeFilter: s.chartType === "bookmap" ? s.bookmapExchange : "all",
                    priceStep: d.priceStep,
                    curAtr,
                    barW,
                    scaleMode: s.bubbleScaleMode,
                    maxBubbles: 220,
                  });
                  cachedChartBubbles = chartBubbles;
                  cachedBubblesDeps = {
                    bmRef: bmData,
                    dtRef: s.deepTrades,
                    candlesRef: d.candles,
                    sym: s.sym,
                    chartType: s.chartType,
                    scaleMode: s.bubbleScaleMode,
                    bubbleMinUsd: s.bubbleMinUsd,
                    globalMinUsd: s.globalMinUsd,
                    bmEx: s.bookmapExchange,
                    barWKey,
                  };
                }
                if (!chartBubbles.length) return;

                ctx.save();
                ctx.beginPath();
                ctx.rect(0, 0, W, overlayMaxY);
                ctx.clip();

                ctx.font = "700 9.5px ui-monospace, Menlo, Consolas, monospace";
                ctx.textAlign = "center";
                ctx.textBaseline = "middle";
                const usedLabelBoxes: { x0: number; x1: number; y: number; halfH: number }[] = [];
                const bubbleLabelOverlap = (x0: number, x1: number, y: number, halfH: number) =>
                  usedLabelBoxes.some(
                    (u) => !(x1 + 3 < u.x0 || x0 - 3 > u.x1) && Math.abs(u.y - y) < halfH + u.halfH + 2,
                  );

                for (const b of chartBubbles) {
                  const cx = mapTsToChartX(b.tsSec, d.candles, tsApi, barW, wallMaxX);
                  const cy = p2y(b.price);
                  const rad = b.radiusPx;
                  if (
                    cy === null ||
                    cx < -rad - 12 ||
                    cx > wallMaxX + rad + 8 ||
                    cy < -rad + 6 ||
                    cy > overlayMaxY + rad - 6
                  ) {
                    continue;
                  }
                  renderedBubbles.push({ b, cx, cy, r: rad });

                  const isBuyDom = b.side === "buy";
                  const minorShare = Math.min(b.buyShare, 1 - b.buyShare);
                  const isSplit = minorShare >= 0.12 && rad >= 6.0;
                  const isAbs = b.tag === "ABSORBED";
                  const isBattle = b.tag === "BATTLE";
                  const isSweep = b.tag === "SWEEP";

                  // Subtle dark contrast collar so foreground bubbles pop cleanly over bright candles
                  ctx.beginPath();
                  ctx.arc(cx, cy, rad + 0.8, 0, Math.PI * 2);
                  ctx.strokeStyle = "rgba(3, 7, 16, 0.72)";
                  ctx.lineWidth = rad >= 12 ? 2.0 : 1.3;
                  ctx.stroke();

                  // Outer Absorption / Battle Warning Halo
                  if (isAbs) {
                    ctx.save();
                    ctx.beginPath();
                    ctx.arc(cx, cy, rad + 2.8, 0, Math.PI * 2);
                    ctx.strokeStyle = "rgba(251, 191, 36, 0.92)";
                    ctx.lineWidth = rad >= 14 ? 2.1 : 1.4;
                    ctx.setLineDash([4, 2]);
                    ctx.stroke();
                    ctx.restore();
                  } else if (isBattle && rad >= 9) {
                    ctx.save();
                    ctx.beginPath();
                    ctx.arc(cx, cy, rad + 2.2, 0, Math.PI * 2);
                    ctx.strokeStyle = "rgba(192, 132, 252, 0.78)";
                    ctx.lineWidth = 1.3;
                    ctx.stroke();
                    ctx.restore();
                  }

                  // Glassy 3D Foreground Orb Fill (keeps underlying candlestick wicks/bodies readable)
                  ctx.save();
                  ctx.beginPath();
                  ctx.arc(cx, cy, rad, 0, Math.PI * 2);
                  ctx.clip();

                  const gx = cx - rad * 0.28;
                  const gy = cy - rad * 0.28;
                  const convAlpha = isSweep ? 0.62 : 0.50;

                  if (isSplit) {
                    const startAng = -Math.PI * 0.5;
                    const splitAng = startAng + Math.PI * 2 * b.buyShare;

                    const buyGrad = ctx.createRadialGradient(gx, gy, rad * 0.08, cx, cy, rad);
                    buyGrad.addColorStop(0, `rgba(110, 255, 224, ${Math.min(0.78, convAlpha + 0.16)})`);
                    buyGrad.addColorStop(0.6, `rgba(0, 229, 168, ${convAlpha})`);
                    buyGrad.addColorStop(1, "rgba(0, 148, 108, 0.26)");
                    ctx.fillStyle = buyGrad;
                    ctx.beginPath();
                    ctx.moveTo(cx, cy);
                    ctx.arc(cx, cy, rad + 1, startAng, splitAng);
                    ctx.closePath();
                    ctx.fill();

                    const sellGrad = ctx.createRadialGradient(gx, gy, rad * 0.08, cx, cy, rad);
                    sellGrad.addColorStop(0, `rgba(255, 148, 184, ${Math.min(0.78, convAlpha + 0.16)})`);
                    sellGrad.addColorStop(0.6, `rgba(255, 59, 107, ${convAlpha})`);
                    sellGrad.addColorStop(1, "rgba(176, 18, 62, 0.26)");
                    ctx.fillStyle = sellGrad;
                    ctx.beginPath();
                    ctx.moveTo(cx, cy);
                    ctx.arc(cx, cy, rad + 1, splitAng, startAng + Math.PI * 2);
                    ctx.closePath();
                    ctx.fill();

                    ctx.strokeStyle = "rgba(6, 9, 19, 0.80)";
                    ctx.lineWidth = 1.05;
                    ctx.beginPath();
                    ctx.moveTo(cx + Math.cos(startAng) * rad, cy + Math.sin(startAng) * rad);
                    ctx.lineTo(cx, cy);
                    ctx.lineTo(cx + Math.cos(splitAng) * rad, cy + Math.sin(splitAng) * rad);
                    ctx.stroke();
                  } else {
                    const orbGrad = ctx.createRadialGradient(gx, gy, rad * 0.08, cx, cy, rad);
                    if (isBuyDom) {
                      orbGrad.addColorStop(0, `rgba(130, 255, 232, ${Math.min(0.80, convAlpha + 0.18)})`);
                      orbGrad.addColorStop(0.55, `rgba(0, 229, 168, ${convAlpha})`);
                      orbGrad.addColorStop(1, "rgba(0, 148, 108, 0.22)");
                    } else {
                      orbGrad.addColorStop(0, `rgba(255, 152, 188, ${Math.min(0.80, convAlpha + 0.18)})`);
                      orbGrad.addColorStop(0.55, `rgba(255, 59, 107, ${convAlpha})`);
                      orbGrad.addColorStop(1, "rgba(176, 18, 62, 0.22)");
                    }
                    ctx.fillStyle = orbGrad;
                    ctx.fillRect(cx - rad - 1, cy - rad - 1, rad * 2 + 2, rad * 2 + 2);
                  }
                  ctx.restore();

                  // Luminous Specular Orb Rim
                  ctx.beginPath();
                  ctx.arc(cx, cy, rad, 0, Math.PI * 2);
                  ctx.strokeStyle = isAbs
                    ? "#fbbf24"
                    : isBuyDom
                      ? (isSweep && b.zScore >= 2.2 ? "#5efce0" : "#00e5a8")
                      : (isSweep && b.zScore >= 2.2 ? "#ff85aa" : "#ff4d6d");
                  ctx.lineWidth = isAbs || (isSweep && b.zScore >= 2.4) ? 1.9 : rad >= 12 ? 1.5 : 1.15;
                  ctx.stroke();

                  // Crisp Non-Overlapping Labels inside large orbs (>=16px) or above high-Z clusters (>=10.5px)
                  if (!interacting) {
                    const showInterior = rad >= 16;
                    const showExterior = !showInterior && rad >= 10.5 && (b.zScore >= 1.75 || isAbs || s.chartType === "bookmap");
                    if (showInterior || showExterior) {
                      const usdTxt = fmtUsd(b.totalUsd);
                      const lblY = showInterior ? cy - (rad >= 22 ? 4.5 : 0) : Math.max(12, cy - rad - 8);
                      const tw = Math.max(24, ctx.measureText(usdTxt).width + 6);
                      if (showInterior || !bubbleLabelOverlap(cx - tw / 2, cx + tw / 2, lblY, 7)) {
                        usedLabelBoxes.push({ x0: cx - tw / 2, x1: cx + tw / 2, y: lblY, halfH: 7 });
                        ctx.save();
                        ctx.shadowColor = "rgba(0, 0, 0, 0.94)";
                        ctx.shadowBlur = 4;
                        ctx.fillStyle = "#ffffff";
                        ctx.font = `800 ${rad >= 21 ? "10.5px" : "9.5px"} ui-monospace, Menlo, Consolas, monospace`;
                        ctx.fillText(usdTxt, cx, lblY);
                        if (showInterior && rad >= 22) {
                          const pctBuy = Math.round(b.buyShare * 100);
                          const subTxt = isAbs
                            ? `ABS ${pctBuy}%B`
                            : b.netDeltaUsd >= 0
                              ? `+${fmtUsd(Math.abs(b.netDeltaUsd))}`
                              : `-${fmtUsd(Math.abs(b.netDeltaUsd))}`;
                          ctx.font = "700 8.5px ui-monospace, Menlo, Consolas, monospace";
                          ctx.fillStyle = isAbs ? "#fde68a" : (isBuyDom ? "#a7f3d0" : "#fecdd3");
                          ctx.fillText(subTxt, cx, cy + 7.5);
                        }
                        ctx.restore();
                      }
                    }
                  }
                }
                ctx.restore();
              });
            },
          };
        },
      }];
    }
  }

  class SignalCalloutPrimitive {
    _chart: any = null;
    _series: any = null;
    attached({ chart, series }: any) { this._chart = chart; this._series = series; }
    paneViews() {
      const self = this;
      return [{
        zOrder() { return "top"; },
        renderer() {
          return {
            draw(target: any) {
              const s = useTerminalStore.getState();
              const d = s.data;
              if (!self._chart || !self._series || !d?.candles?.length) return;
              target.useMediaCoordinateSpace((scope: any) => {
                const ctx: CanvasRenderingContext2D = scope.context;
                const W: number = scope.mediaSize.width;
                const H: number = scope.mediaSize.height;
                const tsApi = self._chart.timeScale();
                const p2y = (p: number) => self._series.priceToCoordinate(p);
                const vis = tsApi.getVisibleLogicalRange();
                const visCount = Math.max(6, vis ? vis.to - vis.from : 80);
                const barW = Math.max(2, tsApi.width() / visCount);
                const interacting = performance.now() - lastUserRangeTs < 150;
                const showFootprint = s.chartType === "footprint" || s.chartType === "fp_liq";
                const overlayMaxY = showFootprint && s.fpShowFooterStats && H > 260 ? H - 84 : H;
                const profW = s.showProfile ? Math.min(96, W * 0.11) : 0;
                const wallMaxX = s.showProfile ? W - profW - 60 : W - 12;
                const chartBarSec = (d.barMinutes || 15) * 60;
                const cutoff = s.replayBarIdx >= 0 ? d.candles[s.replayBarIdx]?.time + chartBarSec : Infinity;

                ctx.save();
                ctx.beginPath();
                ctx.rect(0, 0, W, overlayMaxY);
                ctx.clip();

                // 1. Selected 30m strategy bracket projection
                const isF3Sym = Z2_ALLOWLIST_ENABLED ? isZ2AllowlistedSym(s.sym) : isZ2EligibleCryptoSym(s.sym);
                const regSym = s.tradeSpikeRegime?.[s.sym];
                const narrModeChart = s.macroNarrativeConfig?.mode === "NARRATIVE_JSON_Z2_BOS_ONLY";
                const markovBidirChart = Boolean(s.macroNarrativeConfig?.markov_bidir);
                const chartLivePx = Number(s.livePrice ?? d.candles[d.candles.length - 1]?.close ?? 0);
                const cleanChartSym = (s.sym || "").toUpperCase().replace(/\.[A-Z]+$/, "").replace(/USDT$/, "");
                const narrEntryChart = s.macroNarrativeConfig?.assets?.[cleanChartSym];
                const chartSymEnabled = narrEntryChart?.enabled !== false;
                const chartAllowedSide = !chartSymEnabled
                  ? null
                  : (narrModeChart && !markovBidirChart)
                    ? (regSym?.narrative === "SHORT" ? "short" : regSym?.narrative === "LONG" ? "long" : null)
                    : (isF3Sym && regSym?.ema233 > 0 && chartLivePx > 0
                        ? (chartLivePx < regSym.ema233 ? "short" : chartLivePx > regSym.ema233 ? "long" : null)
                        : null);
                const selectedSpike = isF3Sym && s.tf === "30m" && s.tradeSpikeSignals?.length
                  ? (s.selectedTradeSpikeId
                      ? s.tradeSpikeSignals.find((row) =>
                          row.id === s.selectedTradeSpikeId &&
                          row.sym === s.sym &&
                          (row.side === "short" || row.side === "long") &&
                          (s.replayBarIdx < 0 || row.confirmBarAt <= d.candles[s.replayBarIdx]?.time))
                      : s.tradeSpikeSignals.find((row) =>
                          row.sym === s.sym &&
                          (row.side === "short" || row.side === "long") &&
                          row.confirmBarAt <= cutoff &&
                          (row.tradeStatus === "RUNNING" || (cutoff - row.confirmBarAt) <= 16 * 1800)))
                  : null;

                let projStartTs: number | null = null;
                let projEntry: number | null = null;
                let projSl: number | null = null;
                let projSudoTp: number | null = null;
                let projTp: number | null = null;
                let projIsLong = false;
                const { slAtrMult: projSlMult, tpRMult: projTpMult } = tradeSpikeBracketMultipliers(selectedSpike ?? {});
                let projTag = "30M Liq";
                if (selectedSpike && selectedSpike.confirmClose > 0) {
                  projStartTs = selectedSpike.confirmBarAt;
                  projEntry = selectedSpike.confirmClose;
                  projSl = selectedSpike.trailSl && selectedSpike.trailSl > 0 ? selectedSpike.trailSl : (selectedSpike.sl ?? null);
                  projSudoTp = selectedSpike.sudoTpPrice ?? null;
                  projTp = selectedSpike.tp2r ?? null;
                  projIsLong = selectedSpike.side === "long";
                  const setup = selectedSpike.setupTag === "SQZ"
                    ? "SQZ"
                    : `${projIsLong ? "L-Liq" : "S-Liq"} Z+${Number(selectedSpike.zScore || 0).toFixed(1)}`;
                  projTag = `30M ${setup} · ${projTpMult.toFixed(1)}R`;
                }

                if (projStartTs != null && projEntry != null) {
                  // Snap strictly to exact or nearest prior candle time (never forward onto a later bar)
                  const snappedTs = snapPriorCandleTime(d.candles, projStartTs, tsToIdx);
                  const rawStartX = snappedTs != null ? tsApi.timeToCoordinate(snappedTs) : null;
                  if (rawStartX != null && rawStartX < W - 8) {
                    const x0 = Math.max(8, Math.min(rawStartX, W - 124));
                    const x1 = Math.min(W - 6, Math.max(rawStartX + 88, x0 + Math.max(108, Math.min(220, W * 0.22))));
                    const yEnt = p2y(projEntry);
                    const ySl = projSl != null ? p2y(projSl) : null;
                    const yTp = projTp != null ? p2y(projTp) : null;

                    if (yEnt != null) {
                      ctx.save();
                      // Reward shaded zone (Entry -> TP)
                      if (yTp != null) {
                        const rTop = Math.max(0, Math.min(yEnt, yTp));
                        const rBot = Math.min(overlayMaxY, Math.max(yEnt, yTp));
                        if (rBot > rTop + 1) {
                          ctx.fillStyle = "rgba(0, 229, 168, 0.075)";
                          ctx.fillRect(x0, rTop, x1 - x0, rBot - rTop);
                        }
                      }
                      // Risk shaded zone (Entry -> SL)
                      if (ySl != null) {
                        const sTop = Math.max(0, Math.min(yEnt, ySl));
                        const sBot = Math.min(overlayMaxY, Math.max(yEnt, ySl));
                        if (sBot > sTop + 1) {
                          ctx.fillStyle = "rgba(244, 63, 94, 0.075)";
                          ctx.fillRect(x0, sTop, x1 - x0, sBot - sTop);
                        }
                      }

                      const placedLabelYs: number[] = [];
                      const drawBracketLine = (yv: number | null, col: string, dash: number[], tag: string) => {
                        if (yv == null) return;
                        const clamped = yv < 8 || yv > overlayMaxY - 8;
                        let drawY = Math.max(11, Math.min(overlayMaxY - 11, yv));
                        for (let iter = 0; iter < 4; iter++) {
                          const hit = placedLabelYs.find((py) => Math.abs(drawY - py) < 18);
                          if (hit == null) break;
                          drawY = hit <= drawY
                            ? Math.min(overlayMaxY - 11, hit + 18)
                            : Math.max(11, hit - 18);
                        }
                        placedLabelYs.push(drawY);
                        const displayTag = yv < 8 ? `↑ ${tag}` : yv > overlayMaxY - 8 ? `↓ ${tag}` : tag;
                        if (!clamped) {
                          ctx.strokeStyle = col;
                          ctx.lineWidth = 1.35;
                          ctx.setLineDash(dash);
                          ctx.beginPath();
                          ctx.moveTo(x0, Math.round(yv) + 0.5);
                          ctx.lineTo(x1, Math.round(yv) + 0.5);
                          ctx.stroke();
                          ctx.setLineDash([]);
                        }
                        if (x1 - x0 >= 76) {
                          ctx.font = '700 10px "JetBrains Mono", ui-monospace, monospace';
                          const tw = ctx.measureText(displayTag).width;
                          const lx = Math.max(x0 + 4, x1 - tw - 10);
                          ctx.fillStyle = "rgba(7, 11, 18, 0.94)";
                          ctx.beginPath();
                          ctx.roundRect(lx, drawY - 8, tw + 10, 16, 3);
                          ctx.fill();
                          ctx.strokeStyle = col;
                          ctx.lineWidth = 0.9;
                          ctx.stroke();
                          ctx.fillStyle = col;
                          ctx.textAlign = "left";
                          ctx.textBaseline = "middle";
                          ctx.fillText(displayTag, lx + 4, drawY + 0.5);
                        }
                      };
                      const ySudo = projSudoTp != null ? p2y(projSudoTp) : null;
                      drawBracketLine(yEnt, "#38bdf8", [5, 3], `${projTag} ${projIsLong ? "LONG" : "SHORT"} ${fmtPx(projEntry, d.priceStep, d.priceDecimals)}`);
                      drawBracketLine(ySl, "#f43f5e", [3, 3], `SL (${projIsLong ? "-" : "+"}${projSlMult.toFixed(2)} ATR) ${fmtPx(projSl ?? undefined, d.priceStep, d.priceDecimals)}`);
                      drawBracketLine(yTp, "#00e5a8", [3, 3], `FULL TP (${projTpMult.toFixed(1)}R) ${fmtPx(projTp ?? undefined, d.priceStep, d.priceDecimals)}`);
                      if (ySudo != null && Math.abs(ySudo - yEnt) >= 18 && (yTp == null || Math.abs(ySudo - yTp) >= 18)) {
                        drawBracketLine(ySudo, "#fbbf24", [2, 3], `SUDO TP (1.25R) ${fmtPx(projSudoTp ?? undefined, d.priceStep, d.priceDecimals)}`);
                      }
                      ctx.restore();
                    }
                  }
                }

                // Selected 15m Spike Breakout Guide
                if (selectedSpike) {
                  const spikeX = tsApi.timeToCoordinate(selectedSpike.spikeAt);
                  const confirmX = tsApi.timeToCoordinate(selectedSpike.confirmBarAt);
                  const breakY = p2y(selectedSpike.side === "short" ? selectedSpike.spikeLow : selectedSpike.spikeHigh);
                  if (spikeX != null && confirmX != null && breakY != null) {
                    ctx.save();
                    ctx.strokeStyle = selectedSpike.side === "long" ? "#00e5a8" : "#f43f5e";
                    ctx.lineWidth = 1.5;
                    ctx.setLineDash([5, 4]);
                    ctx.beginPath();
                    ctx.moveTo(Math.max(0, spikeX), breakY);
                    ctx.lineTo(Math.min(wallMaxX, confirmX + 42), breakY);
                    ctx.stroke();
                    ctx.restore();
                  }
                }

                // Selected (or active) 30m Spike Watch Guide (Long > 4H E233 / Short < 4H E233)
                const watch = isF3Sym && s.tf === "30m"
                  ? (s.selectedTradeWatch && s.selectedTradeWatch.sym === s.sym
                      ? s.selectedTradeWatch
                      : (s.tradeSpikeWatches?.find((rw) => rw.sym === s.sym && (!chartAllowedSide || rw.side === chartAllowedSide)) ?? null))
                  : null;
                if (watch) {
                  const spikeX = tsApi.timeToCoordinate(watch.spikeAt);
                  const breakY = p2y(watch.side === "long" ? watch.spikeHigh : watch.spikeLow);
                  if (spikeX != null && breakY != null) {
                    ctx.save();
                    ctx.strokeStyle = "#fbbf24";
                    ctx.lineWidth = 1.35;
                    ctx.setLineDash([4, 4]);
                    ctx.beginPath();
                    ctx.moveTo(Math.max(0, spikeX), breakY);
                    ctx.lineTo(wallMaxX, breakY);
                    ctx.stroke();
                    ctx.setLineDash([]);
                    if (spikeX >= 8 && spikeX <= wallMaxX - 18) {
                      const zTxt = watch.setupTag === "SQZ"
                        ? ` SQZ ${Math.round(Number(watch.atrp ?? 0) * 100)}%`
                        : (Number.isFinite(watch.zScore) ? ` ${watch.side === "long" ? "L" : "S"}-Z+${Number(watch.zScore).toFixed(1)}` : "");
                      const wTag = `⏱ ${watch.setupTag === "SQZ" ? "COIL" : "WATCH"}${zTxt} · ${watch.side === "long" ? "CLOSE >" : "CLOSE <"} ${fmtPx(watch.side === "long" ? watch.spikeHigh : watch.spikeLow, d.priceStep, d.priceDecimals)}`;
                      ctx.font = '700 10.5px "JetBrains Mono", ui-monospace, monospace';
                      const tw = ctx.measureText(wTag).width;
                      const wx = Math.max(8, Math.min(wallMaxX - tw - 14, spikeX + 6));
                      const wy = Math.max(14, Math.min(overlayMaxY - 14, breakY - 13));
                      ctx.fillStyle = "rgba(18, 14, 6, 0.94)";
                      ctx.beginPath(); ctx.roundRect(wx, wy - 8, tw + 12, 16, 4); ctx.fill();
                      ctx.strokeStyle = "#fbbf24"; ctx.lineWidth = 1.0; ctx.stroke();
                      ctx.fillStyle = "#fde68a"; ctx.textAlign = "left"; ctx.textBaseline = "middle";
                      ctx.fillText(wTag, wx + 6, wy + 0.5);
                    }
                    ctx.restore();
                  }
                }

                // Visual-only muted grey markers for Z>2 spikes suppressed by R0b stretch-rescue (never traded)
                const blockedList = isF3Sym && s.tf === "30m"
                  ? (s.tradeSpikeBlockedWatches ?? []).filter((bw) =>
                      bw.sym === s.sym &&
                      (!chartAllowedSide || bw.side === chartAllowedSide) &&
                      (!watch || bw.spikeAt !== watch.spikeAt))
                  : [];
                if (blockedList.length > 0) {
                  ctx.save();
                  ctx.font = '600 9.5px "JetBrains Mono", ui-monospace, monospace';
                  const usedBlockedY: { x: number; y: number; w: number }[] = [];
                  for (const bw of blockedList.slice(0, 4)) {
                    const bx = tsApi.timeToCoordinate(bw.spikeAt);
                    const bPrice = bw.side === "long" ? bw.spikeHigh : bw.spikeLow;
                    const by = p2y(bPrice);
                    if (bx == null || by == null || bx < 4 || bx > wallMaxX - 18) continue;
                    // Subtle grey dot on the spike candle
                    ctx.fillStyle = "rgba(148, 163, 184, 0.72)";
                    ctx.beginPath(); ctx.arc(bx, by, 3, 0, Math.PI * 2); ctx.fill();
                    // Short muted stub line on the newest blocked bar only
                    if (bw === blockedList[0]) {
                      ctx.strokeStyle = "rgba(148, 163, 184, 0.50)";
                      ctx.lineWidth = 1.0;
                      ctx.setLineDash([3, 4]);
                      ctx.beginPath(); ctx.moveTo(bx, by); ctx.lineTo(Math.min(wallMaxX, bx + 110), by); ctx.stroke();
                      ctx.setLineDash([]);
                    }
                    const bTag = `⊘ ${bw.side === "long" ? "L" : "S"}-Z+${Number(bw.zScore).toFixed(1)} · ${bw.reason}`;
                    const btw = ctx.measureText(bTag).width;
                    const bwx = Math.max(8, Math.min(wallMaxX - btw - 14, bx + 6));
                    let bwy = Math.max(14, Math.min(overlayMaxY - 14, by + (bw.side === "long" ? -14 : 14)));
                    for (const prevB of usedBlockedY) {
                      if (Math.abs(prevB.x - bwx) < Math.max(prevB.w, btw) + 8 && Math.abs(prevB.y - bwy) < 17) {
                        bwy = Math.max(14, Math.min(overlayMaxY - 14, prevB.y + (bw.side === "long" ? -17 : 17)));
                      }
                    }
                    usedBlockedY.push({ x: bwx, y: bwy, w: btw });
                    ctx.fillStyle = "rgba(30, 36, 46, 0.86)";
                    ctx.beginPath(); ctx.roundRect(bwx, bwy - 7.5, btw + 10, 15, 3); ctx.fill();
                    ctx.strokeStyle = "rgba(148, 163, 184, 0.45)"; ctx.lineWidth = 0.8; ctx.stroke();
                    ctx.fillStyle = "#cbd5e1"; ctx.textAlign = "left"; ctx.textBaseline = "middle";
                    ctx.fillText(bTag, bwx + 5, bwy + 0.5);
                  }
                  ctx.restore();
                }

                // 2. Modern Institutional Trading Signal Callout Signs at Candles
                if (s.showSignals) {
                  interface CalloutItem {
                    ts: number;
                    atTs?: number;
                    isBuy: boolean;
                    isPrimaryTrade: boolean;
                    isSpikeRef?: boolean;
                    sigType?: string;
                    tag: string;
                    selected: boolean;
                    prevTs?: number;
                    prevPrice?: number;
                    sigPrice?: number;
                    zoneLow?: number;
                    zoneHigh?: number;
                  }
                  const callouts: CalloutItem[] = [];
                  const seenSlot = new Set<string>();

                  // 30m Dual Z2 + SQZ Long & Short signals on chart (no survivorship filter on historical confirmed signals)
                  if (isF3Sym && s.tf === "30m" && s.tradeSpikeSignals?.length) {
                    for (const spk of s.tradeSpikeSignals) {
                      if (spk.sym !== s.sym || (spk.side !== "short" && spk.side !== "long") || spk.confirmedAt > cutoff) continue;
                      const calloutTs = snapPriorCandleTime(d.candles, spk.confirmBarAt, tsToIdx);
                      if (calloutTs == null || !tsToIdx.has(calloutTs)) continue;
                      const isBuy = spk.side === "long";
                      const edgePrefix = spk.setupTag === "SQZ" ? "SQZ" : "Z2";
                      const slotKey = `${calloutTs}:${isBuy ? "B" : "S"}:${edgePrefix}`;
                      if (seenSlot.has(slotKey)) continue;
                      seenSlot.add(slotKey);
                      const zStr = Number(spk.zScore || 0).toFixed(1);
                      const outcomeTag = spk.tradeStatus === "TP"
                        ? "FULL TP"
                        : spk.tradeStatus === "SUDO_TP"
                        ? "SUDO TP"
                        : spk.tradeStatus === "SL"
                        ? "SL"
                        : spk.sudoTpHit
                        ? "SUDO+"
                        : "";
                      const detailed = s.chartLabels === "detailed" || spk.id === s.selectedTradeSpikeId;
                      const metricTag = spk.setupTag === "SQZ" ? `SQZ V+${zStr}` : `Z+${zStr}`;
                      const tag = outcomeTag
                        ? (detailed ? `${metricTag} · ${outcomeTag}` : (spk.setupTag === "SQZ" ? `SQZ · ${outcomeTag}` : outcomeTag))
                        : (detailed ? metricTag : (spk.setupTag === "SQZ" ? "SQZ" : ""));
                      callouts.push({
                        ts: calloutTs,
                        isBuy,
                        isPrimaryTrade: true,
                        tag,
                        selected: spk.id === s.selectedTradeSpikeId,
                      });
                    }
                  }

                  // CoinGlass Legend Footprint Badges (Exhaustion / Trapped longs & shorts / Absorption / Bar divergence / Bull & Bear divergence / 0x)
                  if (s.enabledSigTypes?.length && s.sigData?.signals?.length) {
                    const fpSet = new Set(s.enabledSigTypes);
                    for (const sig of s.sigData.signals) {
                      if (!fpSet.has(sig.t)) continue;
                      const cfmTs = sig.confirmTs ?? sig.causalConfirmTs ?? sig.ts;
                      if (sig.ts > cutoff || cfmTs > cutoff) continue;
                      const pillTargetTs = sig.t === "trap" ? (snapPriorCandleTime(d.candles, cfmTs, tsToIdx) ?? cfmTs) : (snapPriorCandleTime(d.candles, sig.ts, tsToIdx) ?? sig.ts);
                      const atTargetTs = snapPriorCandleTime(d.candles, sig.ts, tsToIdx) ?? sig.ts;
                      if (!tsToIdx.has(pillTargetTs)) continue;
                      const isBuy = sig.side === "buy";
                      const slotKey = `fp:${pillTargetTs}:${sig.t}:${isBuy ? "B" : "S"}`;
                      if (seenSlot.has(slotKey)) continue;
                      seenSlot.add(slotKey);
                      const pm = PILL_META[sig.t];
                      const tag = pm ? (isBuy ? pm.buyTxt : pm.sellTxt) : (sig.title || sig.short || sig.t.toUpperCase());
                      callouts.push({
                        ts: pillTargetTs,
                        atTs: atTargetTs,
                        isBuy,
                        isPrimaryTrade: false,
                        sigType: sig.t,
                        tag,
                        selected: s.selectedSigIdx === sig.i,
                        prevTs: sig.prevTs,
                        prevPrice: sig.prevPrice,
                        sigPrice: sig.price,
                        zoneLow: sig.zoneLow,
                        zoneHigh: sig.zoneHigh,
                      });
                    }
                  }

                  // Sort so primary trade setups claim the closest slot to the candle wick before any opt-in diagnostics
                  callouts.sort((a, b) => (Number(b.selected) - Number(a.selected)) || (Number(b.isPrimaryTrade) - Number(a.isPrimaryTrade)) || (b.ts - a.ts));

                  const topCalloutBoxes: { x0: number; x1: number; y: number; halfH: number }[] = [];
                  const botCalloutBoxes: { x0: number; x1: number; y: number; halfH: number }[] = [];
                  const hasDeltaHdr = showFootprint && Math.max(6, barW * 0.84) >= 24;

                  for (const item of callouts) {
                    const sx = tsApi.timeToCoordinate(item.ts);
                    if (sx === null || sx < -36 || sx > W + 36) continue;
                    const cIdx = tsToIdx.get(item.ts);
                    const bar = cIdx !== undefined ? d.candles[cIdx] : null;
                    if (!bar) continue;

                    if (item.prevTs && item.prevPrice && item.sigPrice) {
                      const px0 = tsApi.timeToCoordinate(item.prevTs);
                      const py0 = p2y(item.prevPrice);
                      const py1 = p2y(item.sigPrice);
                      if (px0 !== null && py0 !== null && py1 !== null) {
                        ctx.save();
                        ctx.setLineDash([4, 3]);
                        ctx.strokeStyle = item.isBuy ? "rgba(0, 229, 168, 0.78)" : "rgba(244, 63, 94, 0.78)";
                        ctx.lineWidth = 1.3;
                        ctx.beginPath(); ctx.moveTo(px0, py0); ctx.lineTo(sx, py1); ctx.stroke();
                        ctx.restore();
                      }
                    }

                    const rawWickY = p2y(item.isBuy ? bar.low : bar.high);
                    if (rawWickY === null) continue;
                    const wickY = item.isBuy
                      ? Math.max(rawWickY, lastBarOuterBot.get(item.ts) ?? -Infinity)
                      : Math.min(rawWickY, lastBarOuterTop.get(item.ts) ?? Infinity);
                    if (!Number.isFinite(wickY) || wickY < 6 || wickY > overlayMaxY - 6) continue;

                    const accentHex = item.isBuy ? "#00e5a8" : "#f43f5e";
                    const accentSoft = item.isBuy ? "rgba(0, 229, 168, 0.24)" : "rgba(244, 63, 94, 0.24)";
                    const borderCol = item.selected
                      ? "#38bdf8"
                      : item.isBuy
                        ? "rgba(0, 229, 168, 0.72)"
                        : "rgba(244, 63, 94, 0.72)";

                    // Wide-zoom macro chevron mode (> 215 visible bars)
                    if (visCount > 215 || (interacting && visCount > 90)) {
                      const dotY = item.isBuy ? wickY + 6 : wickY - 6;
                      ctx.save();
                      ctx.fillStyle = accentSoft;
                      ctx.beginPath(); ctx.arc(sx, dotY, 5.5, 0, Math.PI * 2); ctx.fill();
                      ctx.fillStyle = accentHex;
                      ctx.beginPath();
                      if (item.isBuy) {
                        ctx.moveTo(sx, dotY - 3.5);
                        ctx.lineTo(sx + 3.8, dotY + 2.8);
                        ctx.lineTo(sx - 3.8, dotY + 2.8);
                      } else {
                        ctx.moveTo(sx, dotY + 3.5);
                        ctx.lineTo(sx + 3.8, dotY - 2.8);
                        ctx.lineTo(sx - 3.8, dotY - 2.8);
                      }
                      ctx.closePath();
                      ctx.fill();
                      ctx.restore();
                      continue;
                    }

                    // CoinGlass Legend-Style At-Candle Footprint Signal Box + Attached Pill (Exhaustion / Trap / Absorption / 0x / Div)
                    if (!item.isPrimaryTrade) {
                      const pm = item.sigType ? PILL_META[item.sigType] : undefined;
                      const boxStroke = item.selected
                        ? "#38bdf8"
                        : item.sigType === "abs"
                          ? (item.isBuy ? "#00e5a8" : "#ff3b6b")
                          : (pm?.stroke ?? (item.isBuy ? "#22d3ee" : "#a855f7"));
                      const boxFill = item.sigType === "abs"
                        ? (item.isBuy ? "rgba(0, 229, 168, 0.14)" : "rgba(255, 59, 107, 0.14)")
                        : (pm?.fill ?? (item.isBuy ? "rgba(34, 211, 238, 0.14)" : "rgba(168, 85, 247, 0.14)"));
                      const pillBg = pm ? (item.isBuy ? pm.buyBg : pm.sellBg) : (item.isBuy ? "#0f766e" : "#7c3aed");

                      ctx.save();
                      // 1) CoinGlass Legend Extremum Footprint Row Highlight Rectangle / Ellipse at `atTs`
                      const cellHalfW = Math.max(6, (showFootprint ? barW * 0.90 : barW * 0.78) * 0.5);
                      const atSx = item.atTs !== undefined ? (tsApi.timeToCoordinate(item.atTs) ?? sx) : sx;
                      const hasZone = item.zoneLow !== undefined && item.zoneHigh !== undefined;
                      const zTopPx = hasZone ? p2y(item.zoneHigh!) : null;
                      const zBotPx = hasZone ? p2y(item.zoneLow!) : null;
                      const rowBandH = (zTopPx !== null && zBotPx !== null)
                        ? Math.max(4, Math.abs(zBotPx - zTopPx) + 2)
                        : (showFootprint ? Math.max(12, Math.min(20, Math.round(barW * 0.24))) : 9);
                      const anchorPxY = item.sigPrice ? (p2y(item.sigPrice) ?? wickY) : wickY;
                      const boxTopY = (zTopPx !== null && zBotPx !== null)
                        ? Math.max(4, Math.min(overlayMaxY - rowBandH - 4, Math.min(zTopPx, zBotPx) - 1))
                        : (item.isBuy
                          ? Math.max(4, Math.min(overlayMaxY - rowBandH - 4, anchorPxY - rowBandH + 2))
                          : Math.max(4, Math.min(overlayMaxY - rowBandH - 4, anchorPxY - 2)));
                      const fpBoxX = Math.round(atSx - cellHalfW);
                      const fpBoxW = Math.round(cellHalfW * 2);

                      ctx.fillStyle = boxFill;
                      if (item.sigType === "abs") {
                        ctx.beginPath();
                        ctx.ellipse(atSx, boxTopY + rowBandH / 2, cellHalfW + 2, Math.max(5, rowBandH / 2 + 2), 0, 0, Math.PI * 2);
                        ctx.fill();
                        ctx.strokeStyle = boxStroke;
                        ctx.lineWidth = item.selected ? 1.8 : 1.25;
                        ctx.stroke();
                      } else {
                        ctx.fillRect(fpBoxX, boxTopY, fpBoxW, rowBandH);
                        ctx.strokeStyle = boxStroke;
                        ctx.lineWidth = item.selected ? 1.8 : 1.25;
                        ctx.strokeRect(fpBoxX + 0.5, boxTopY + 0.5, fpBoxW - 1, rowBandH - 1);
                      }

                      // Subtle left price tick dot/stub matching Legend extremum cue when zoomed in
                      if (showFootprint && barW >= 36 && item.sigPrice) {
                        const stubY = Math.round(anchorPxY) + 0.5;
                        ctx.strokeStyle = "rgba(226, 232, 240, 0.48)";
                        ctx.lineWidth = 0.9;
                        ctx.beginPath();
                        ctx.moveTo(fpBoxX - 8, stubY);
                        ctx.lineTo(fpBoxX, stubY);
                        ctx.stroke();
                      }

                      // 2) Crisp Signal Badge (decluttered in footprint mode + strict non-overlap)
                      if (showFootprint && barW < 18 && !item.selected) {
                        ctx.restore();
                        continue;
                      }
                      ctx.font = '700 10px "Inter", system-ui, -apple-system, sans-serif';
                      const pw = Math.round(ctx.measureText(item.tag).width + 13);
                      const ph = 16;
                      const x0 = Math.max(6, Math.min(wallMaxX - pw - 4, Math.round(sx - pw / 2)));
                      const x1 = x0 + pw;
                      const boxes = item.isBuy ? botCalloutBoxes : topCalloutBoxes;
                      let py = item.isBuy ? (wickY + ph / 2 + 6) : (wickY - ph / 2 - 6);
                      let fitFound = false;
                      for (let st = 0; st < 2; st++) {
                        if (!boxes.some((b) => !(x1 + 5 < b.x0 || x0 - 5 > b.x1) && Math.abs(b.y - py) < ph / 2 + b.halfH + 4)) {
                          fitFound = true;
                          break;
                        }
                        py += item.isBuy ? ph + 4 : -(ph + 4);
                      }
                      if (fitFound && py - ph / 2 >= 4 && py + ph / 2 <= overlayMaxY - 4) {
                        boxes.push({ x0, x1, y: py, halfH: ph / 2 });
                        ctx.fillStyle = pillBg;
                        ctx.beginPath(); ctx.roundRect(x0, py - ph / 2, pw, ph, 3.5); ctx.fill();
                        ctx.strokeStyle = "rgba(255, 255, 255, 0.22)";
                        ctx.lineWidth = 0.75;
                        ctx.stroke();
                        ctx.fillStyle = "#f8fafc";
                        ctx.textAlign = "center"; ctx.textBaseline = "middle";
                        ctx.fillText(item.tag, x0 + pw / 2, py + 0.5);
                      }
                      ctx.restore();
                      continue;
                    }

                    // Clean BUY / SELL Chart Markers for 30m Liq Z>2 Strategy
                    const showTag = Boolean(item.tag) && (visCount <= 210 || callouts.length <= 10 || item.selected);
                    const sideLabel = item.isBuy ? "▲ BUY" : "▼ SELL";
                    ctx.save();
                    ctx.font = '800 11px "Inter", system-ui, -apple-system, sans-serif';
                    const sideW = ctx.measureText(sideLabel).width;
                    let tagW = 0;
                    const tagText = showTag ? item.tag : "";
                    if (tagText) {
                      ctx.font = '700 10px "JetBrains Mono", ui-monospace, monospace';
                      tagW = ctx.measureText(tagText).width + 9;
                    }
                    const ph = showTag ? 22 : 18;
                    const pw = Math.round(13 + sideW + tagW);
                    const x0 = Math.max(6, Math.min(wallMaxX - pw - 4, Math.round(sx - pw / 2)));
                    const x1 = x0 + pw;
                    const boxes = item.isBuy ? botCalloutBoxes : topCalloutBoxes;
                    const baseGap = hasDeltaHdr && !item.isBuy ? 28 : 19;
                    let py = item.isBuy ? wickY + baseGap : wickY - baseGap;
                    let placed = false;
                    for (let st = 0; st < 5; st++) {
                      const hit = boxes.some((b) => !(x1 + 5 < b.x0 || x0 - 5 > b.x1) && Math.abs(b.y - py) < ph / 2 + b.halfH + 4);
                      if (!hit) { placed = true; break; }
                      py += item.isBuy ? ph + 5 : -(ph + 5);
                    }
                    if (!placed || py - ph / 2 < 4 || py + ph / 2 > overlayMaxY - 4) {
                      ctx.restore();
                      continue;
                    }
                    boxes.push({ x0, x1, y: py, halfH: ph / 2 });

                    // 1) Luminous Wick Anchor Dot
                    const anchorDotY = item.isBuy ? wickY + 3 : wickY - 3;
                    ctx.fillStyle = accentSoft;
                    ctx.beginPath(); ctx.arc(sx, anchorDotY, 5.8, 0, Math.PI * 2); ctx.fill();
                    ctx.fillStyle = accentHex;
                    ctx.beginPath(); ctx.arc(sx, anchorDotY, 2.5, 0, Math.PI * 2); ctx.fill();

                    // 2) Pointer Stem + Speech Triangle into Pill Edge
                    const pillEdgeY = item.isBuy ? py - ph / 2 : py + ph / 2;
                    const ptrX = Math.max(x0 + 8, Math.min(x1 - 8, sx));
                    ctx.strokeStyle = item.isBuy ? "rgba(0, 229, 168, 0.58)" : "rgba(244, 63, 94, 0.58)";
                    ctx.lineWidth = 1.15;
                    ctx.beginPath();
                    ctx.moveTo(sx, anchorDotY + (item.isBuy ? 2.5 : -2.5));
                    ctx.lineTo(ptrX, pillEdgeY + (item.isBuy ? -3.5 : 3.5));
                    ctx.stroke();

                    // 3) Dark-Glass Callout Card (zero GPU shadowBlur cost)
                    ctx.fillStyle = item.isBuy ? "rgba(7, 20, 22, 0.96)" : "rgba(24, 10, 18, 0.96)";
                    ctx.beginPath();
                    ctx.roundRect(x0, py - ph / 2, pw, ph, 5);
                    ctx.fill();
                    ctx.strokeStyle = "rgba(0, 0, 0, 0.65)";
                    ctx.lineWidth = 2.0;
                    ctx.stroke();

                    // Pointer triangle attached to card edge
                    ctx.fillStyle = accentHex;
                    ctx.beginPath();
                    if (item.isBuy) {
                      ctx.moveTo(ptrX, pillEdgeY - 4);
                      ctx.lineTo(ptrX - 3.6, pillEdgeY + 0.5);
                      ctx.lineTo(ptrX + 3.6, pillEdgeY + 0.5);
                    } else {
                      ctx.moveTo(ptrX, pillEdgeY + 4);
                      ctx.lineTo(ptrX - 3.6, pillEdgeY - 0.5);
                      ctx.lineTo(ptrX + 3.6, pillEdgeY - 0.5);
                    }
                    ctx.closePath();
                    ctx.fill();

                    // 3px Solid Directional Left Accent Bar clipped inside card
                    ctx.save();
                    ctx.beginPath();
                    ctx.roundRect(x0, py - ph / 2, pw, ph, 5);
                    ctx.clip();
                    ctx.fillStyle = accentHex;
                    ctx.fillRect(x0, py - ph / 2, 3, ph);
                    ctx.restore();

                    // Crisp Card Border
                    ctx.strokeStyle = borderCol;
                    ctx.lineWidth = item.selected ? 1.5 : 1.0;
                    ctx.beginPath();
                    ctx.roundRect(x0, py - ph / 2, pw, ph, 5);
                    ctx.stroke();

                    // 4) Two-Tone Crisp Label Typography
                    const textStartX = x0 + 7.5;
                    ctx.textAlign = "left";
                    ctx.textBaseline = "middle";
                    ctx.font = '800 11px "Inter", system-ui, -apple-system, sans-serif';
                    ctx.fillStyle = item.isBuy ? "#00f5b8" : "#ff6b88";
                    ctx.fillText(sideLabel, textStartX, py + 0.5);

                    if (tagText) {
                      const sepX = Math.round(textStartX + sideW + 4.5) + 0.5;
                      ctx.strokeStyle = "rgba(148, 163, 184, 0.28)";
                      ctx.lineWidth = 1;
                      ctx.beginPath();
                      ctx.moveTo(sepX, py - 5);
                      ctx.lineTo(sepX, py + 5);
                      ctx.stroke();

                      ctx.font = '700 10px "JetBrains Mono", ui-monospace, monospace';
                      ctx.fillStyle = "#eef4ff";
                      ctx.fillText(tagText, sepX + 4.5, py + 0.5);
                    }
                    ctx.restore();
                  }
                }

                ctx.restore();
              });
            },
          };
        },
      }];
    }
  }

  candleSeries.attachPrimitive(new DeepChartsOverlayPrimitive());
  candleSeries.attachPrimitive(new TradeBubblesPrimitive());
  candleSeries.attachPrimitive(new SignalCalloutPrimitive());

  function resetAllScales(fitTime = false) {
    mainChart.priceScale("right").applyOptions({ autoScale: true, mode: 0 });
    candleSeries.priceScale().applyOptions({ autoScale: true });
    subChart.priceScale("right").applyOptions({ autoScale: true });
    subChart.priceScale("left").applyOptions({ autoScale: true });
    wtChart.priceScale("right").applyOptions({ autoScale: true });
    if (fitTime) {
      requestAnimationFrame(() => {
        mainChart.timeScale().fitContent();
        subChart.timeScale().fitContent();
        wtChart.timeScale().fitContent();
      });
    }
  }

  function applySubPaneData(d: any) {
    if (!d) return;
    const s = useTerminalStore.getState();
    const th = getThemePalette(s.chartTheme);
    const showLiqs = s.subMode === "all" || s.subMode === "liqs";
    const showOi = s.subMode === "oicvd";
    const showWt = s.subMode === "all" || s.subMode === "wt";
    sweptLongSeries.setData(showLiqs ? d.candles.map((c: any) => ({ time: c.time, value: c.synthLongLiqUsd ?? c.sweptLongUsd ?? 0, color: th.up })) : []);
    sweptShortSeries.setData(showLiqs ? d.candles.map((c: any) => ({ time: c.time, value: -(c.synthShortLiqUsd ?? c.sweptShortUsd ?? 0), color: th.down })) : []);
    doiSeries.setData(showOi ? d.candles.map((c: any) => ({
      time: c.time, value: c.doiUsd, color: c.isBirth ? "#fbbf24" : c.doiUsd >= 0 ? "rgba(56,189,248,0.45)" : "rgba(148,163,184,0.28)",
    })) : []);
    cvdSeries.setData(showOi ? d.candles.map((c: any) => ({ time: c.time, value: c.cvd })) : []);
    wtHistSeries.setData(showWt ? d.candles.map((c: any) => {
      const h = Number(c.wtHist ?? 0);
      return { time: c.time, value: h, color: h >= 0 ? `rgba(${th.upRgb}, 0.65)` : `rgba(${th.downRgb}, 0.65)` };
    }) : []);
    wt1Series.setData(showWt ? d.candles.map((c: any) => ({ time: c.time, value: Number(c.wt1 ?? 0) })) : []);
    wt2Series.setData(showWt ? d.candles.map((c: any) => ({ time: c.time, value: Number(c.wt2 ?? 0) })) : []);
  }

  function renderEnginePriceLines() {
    while (enginePriceLines.length) {
      try { candleSeries.removePriceLine(enginePriceLines.pop()); } catch {}
    }
    const s = useTerminalStore.getState();
    const d = s.data, le = s.liveEngine;
    if (!d?.candles?.length) return;
    let minLo = Infinity, maxHi = -Infinity;
    for (const c of d.candles) { if (c.low < minLo) minLo = c.low; if (c.high > maxHi) maxHi = c.high; }
    const inBand = (px: number) => Number.isFinite(px) && px >= minLo * 0.78 && px <= maxHi * 1.22;
    const detailed = s.chartLabels === "detailed";
    const addLine = (px: number, color: string, style: number, title: string, axisLabelVisible = true) => {
      if (!inBand(px)) return;
      enginePriceLines.push(candleSeries.createPriceLine({ price: px, color, lineWidth: 1, lineStyle: style, axisLabelVisible, title }));
    };

    if (le?.ok) {
      const symKey = `${s.sym}USDT`;
      const univEntry = le.universe?.[symKey];
      const coreEntry = le.core_universe?.[symKey];
      const mt5AliasSet = new Set<string>(
        [univEntry?.mt5, ...(Array.isArray(univEntry?.mt5_candidates) ? univEntry.mt5_candidates : []), coreEntry?.mt5]
          .filter((x): x is string => Boolean(x)),
      );
      const matchesChartSym = (item: any): boolean => {
        const canon = String(item?.sym || "").toUpperCase();
        if (canon && canon === String(s.sym || "").toUpperCase()) return true;
        return mt5AliasSet.has(String(item?.symbol || ""));
      };
      for (const p of le.open_positions || []) {
        if (!matchesChartSym(p)) continue;
        const scale = Number(p.proxy_scale || 1) > 0 ? Number(p.proxy_scale || 1) : 1;
        addLine(Number(p.entry) / scale, "#22d3ee", 0, `LIVE ${String(p.side || "").toUpperCase()} ${p.volume}`);
        const logicalSl = Number(p.logical_sl || 0);
        const srvSl = Number(p.sl || 0);
        if (logicalSl > 0) {
          const isTrailed = Boolean(p.sl_phase && p.sl_phase !== "INITIAL" && p.sl_phase !== "INIT" && p.sl_phase !== "MANUAL");
          addLine(logicalSl / scale, "#ff3b6b", 2, isTrailed ? "BID TRAIL (CLOSE)" : "BID SL (CLOSE)");
          if (srvSl > 0 && Math.abs(srvSl - logicalSl) > 1e-9) {
            addLine(srvSl / scale, "#fb7185", 3, "SRV SHIELD");
          }
        } else if (srvSl > 0) {
          addLine(srvSl / scale, "#ff3b6b", 2, "MT5 SL");
        }
        if (p.tp) addLine(Number(p.tp) / scale, "#00e5a8", 2, "LIVE TP");
      }
      for (const o of le.pending_orders || []) {
        if (!matchesChartSym(o)) continue;
        const scaleO = Number(o.proxy_scale || 1) > 0 ? Number(o.proxy_scale || 1) : 1;
        addLine(Number(o.entry) / scaleO, "#38bdf8", 1, `LIM ${String(o.side || "").toUpperCase()} ${o.volume}`);
        if (o.sl) addLine(Number(o.sl) / scaleO, "#fb7185", 2, "LIM SL");
        if (o.tp) addLine(Number(o.tp) / scaleO, "#00e5a8", 2, "LIM TP");
      }
      const dryActive = (le.db_trades || []).filter(
        (tr: any) =>
          tr.mode === "DRY" &&
          tr.setup_type !== "30M_LIQ_Z2_4H_E89" &&
          tr.setup_type !== Z2_SETUP_TYPE &&
          (tr.status === "DRY_OPEN" || tr.status === "DRY_PENDING") &&
          (tr.sym === symKey || tr.sym === s.sym),
      );
      for (const dt of dryActive.slice(0, 2)) {
        const isPend = dt.status === "DRY_PENDING";
        const sideLbl = String(dt.side || "").toUpperCase();
        const stTag = String(dt.setup_type || "PAPER").replace("WT_LIQ_", "WT_").slice(0, 14);
        addLine(Number(dt.entry_price), isPend ? "#fbbf24" : "#38bdf8", isPend ? 2 : 0, `${isPend ? "PAPER LIM" : "PAPER"} ${sideLbl} · ${stTag}`);
        const effSl = Number(dt.trail_sl || dt.sl_price || 0);
        if (effSl > 0) addLine(effSl, "#ff3b6b", 2, dt.trail_phase && dt.trail_phase !== "INIT" ? `PAPER TRAIL (${dt.trail_phase})` : "PAPER SL");
        if (Number(dt.tp_price) > 0) addLine(Number(dt.tp_price), "#00e5a8", 2, "PAPER TP");
      }
    }

    const seenKeys = new Set<string>();
    for (const hl of s.highlightedLevels) {
      seenKeys.add(hl.key);
      const isHit = Boolean(s.hitLevels[hl.key]);
      const col = isHit ? "#fbbf24" : hl.side === "short" ? "#00e5a8" : "#22d3ee";
      enginePriceLines.push(candleSeries.createPriceLine({ price: hl.price, color: col, lineWidth: 1, lineStyle: isHit ? 0 : 2, axisLabelVisible: true, title: detailed ? `${isHit ? "HIT" : "PIN"} ${hl.label}` : isHit ? "Hit" : "Pin" }));
    }
    for (const [k, hit] of Object.entries(s.hitLevels)) {
      if (!detailed || seenKeys.has(k) || hit.sym !== s.sym) continue;
      enginePriceLines.push(candleSeries.createPriceLine({ price: hit.price, color: "rgba(251, 191, 36, 0.55)", lineWidth: 1, lineStyle: 2, axisLabelVisible: false, title: `HIT ${hit.label}` }));
    }

    // 30m Liq Z > 2 Entry/SL/TP Price Lines (Long > 4H E233 & Short < 4H E233)
    const isF3LineSym = Z2_ALLOWLIST_ENABLED ? isZ2AllowlistedSym(s.sym) : isZ2EligibleCryptoSym(s.sym);
    if (isF3LineSym && s.showSignals && s.tf === "30m" && s.replayBarIdx < 0) {
      const regSym = s.tradeSpikeRegime?.[s.sym];
      const livePx = Number(s.livePrice ?? d.candles[d.candles.length - 1]?.close ?? 0);
      const rawSide = regSym?.ema233 > 0 && livePx > 0
        ? (livePx < regSym.ema233 ? "short" : livePx > regSym.ema233 ? "long" : null)
        : null;
      const allowedSide = rawSide && (!Z2_ALLOWLIST_ENABLED || isZ2AllowlistedPair(s.sym, rawSide)) ? rawSide : null;
      const sideAllowed = (sd: string) => (sd === "short" || sd === "long") && (!Z2_ALLOWLIST_ENABLED || isZ2AllowlistedPair(s.sym, sd));
      const runningSig = s.tradeSpikeSignals.find((r) => r.sym === s.sym && sideAllowed(r.side) && r.tradeStatus === "RUNNING");
      const selSig = s.selectedTradeSpikeId
        ? s.tradeSpikeSignals.find((r) => r.id === s.selectedTradeSpikeId && r.sym === s.sym && sideAllowed(r.side))
        : null;
      const selWatchLive = s.selectedTradeWatch && s.selectedTradeWatch.sym === s.sym && sideAllowed(s.selectedTradeWatch.side) && (!allowedSide || s.selectedTradeWatch.side === allowedSide)
        ? s.tradeSpikeWatches.find((rw) =>
            rw.sym === s.sym &&
            rw.side === s.selectedTradeWatch!.side &&
            (rw.setupTag ?? "Z2") === (s.selectedTradeWatch!.setupTag ?? "Z2") &&
            rw.spikeAt === s.selectedTradeWatch!.spikeAt)
        : null;
      const activeWatch = selWatchLive ?? s.tradeSpikeWatches.find((rw) => rw.sym === s.sym && sideAllowed(rw.side) && (!allowedSide || rw.side === allowedSide));
      const drawSig = selSig ?? (activeWatch ? null : runningSig);
      if (drawSig) {
        const isLongSig = drawSig.side === "long";
        const { slAtrMult: dSlMult, tpRMult: dTpMult } = tradeSpikeBracketMultipliers(drawSig);
        const edgeTag = drawSig.setupTag === "SQZ" ? " · SQZ" : "";
        addLine(drawSig.confirmClose, "#38bdf8", 0, `${isLongSig ? "BUY" : "SELL"}${edgeTag}${drawSig.tradeStatus === "RUNNING" ? " · LIVE" : ""}`);
        if (drawSig.sl > 0) addLine(drawSig.sl, "#ff3b6b", 2, `SL (${isLongSig ? "-" : "+"}${dSlMult.toFixed(2)} ATR)`);
        if (drawSig.trailSl && drawSig.trailSl > 0 && Math.abs(drawSig.trailSl - drawSig.sl) > 1e-8) {
          addLine(drawSig.trailSl, "#fb923c", 2, "STEP3 TRAIL SL");
        }
        if (drawSig.sudoTpPrice && drawSig.sudoTpPrice > 0) addLine(drawSig.sudoTpPrice, "#fbbf24", 3, "SUDO TP (1.25R)");
        if (drawSig.tp2r > 0) addLine(drawSig.tp2r, "#00e5a8", 2, `FULL TP (${dTpMult.toFixed(1)}R)`);
      } else if (activeWatch) {
        const isLongW = activeWatch.side === "long";
        const { slAtrMult: wSlMult, tpRMult: wTpMult } = tradeSpikeBracketMultipliers(activeWatch);
        const trigPx = isLongW ? activeWatch.spikeHigh : activeWatch.spikeLow;
        const watchUtc = new Date(activeWatch.spikeAt * 1000).toISOString().slice(11, 16);
        const wDesc = activeWatch.setupTag === "SQZ"
          ? `SQZ ${Math.round(Number(activeWatch.atrp ?? 0) * 100)}%`
          : `${isLongW ? "L" : "S"}-Liq ${watchUtc} Z>2`;
        addLine(trigPx, "#22d3ee", 0, `CLOSE ${isLongW ? ">" : "<"} ${fmtPx(trigPx)} (${wDesc})`);
        if (activeWatch.estSl && activeWatch.estSl > 0) addLine(activeWatch.estSl, "#fb7185", 2, `EST SL (${isLongW ? "-" : "+"}${wSlMult.toFixed(2)} ATR)`);
        if (activeWatch.estTp2r && activeWatch.estTp2r > 0) addLine(activeWatch.estTp2r, "#00e5a8", 3, `EST TP (${wTpMult.toFixed(1)}R)`);
      }
    }

    // Live Options GEX Levels (Flip, P1 Call Wall, N1/Abs GEX, N2, 1D +-Move, Max Pain)
    // Suppress wide canvas text in Compact mode so labels never collide with Right Liq Profile bars
    if (s.showGex && s.gexData?.available && Array.isArray(s.gexData.levels)) {
      for (const gl of s.gexData.levels) {
        if (!(gl.price > 0) || !inBand(gl.price)) continue;
        const lStyle = gl.style === "solid" ? 0 : gl.style === "dashed" ? 2 : 3;
        enginePriceLines.push(candleSeries.createPriceLine({
          price: gl.price,
          color: gl.color || "#38bdf8",
          lineWidth: detailed && (gl.key === "FLIP" || gl.key === "N1" || gl.key === "P1") ? 1.5 : 1,
          lineStyle: lStyle,
          axisLabelVisible: detailed || gl.key === "FLIP" || gl.key === "P1" || gl.key === "N1",
          title: detailed ? gl.key : "",
        }));
      }
    }
  }

  function updateChartMarkers() {
    // Foreground SignalCalloutPrimitive renders modern institutional BUY/SELL callout signs
    // with 2D anti-overlap and pointer stems directly at candle wicks; clear legacy text markers.
    candleSeries.setMarkers([]);
  }

  let lastPriceLineCol = "";

  function resolveLivePriceLineColor(s: ReturnType<typeof useTerminalStore.getState>, c?: { open: number; close: number } | null): string {
    const th = getThemePalette(s.chartTheme);
    const bar = c ?? s.data?.candles?.[s.data.candles.length - 1];
    const open = bar?.open ?? s.lastCandleOpen ?? 0;
    const close = c?.close ?? s.livePrice ?? bar?.close ?? 0;
    return close >= open ? th.up : th.down;
  }

  function applyVisibilityFlags() {
    const s = useTerminalStore.getState();
    const th = getThemePalette(s.chartTheme);
    const hideCandles = s.chartType !== "candles";
    const priceLineCol = resolveLivePriceLineColor(s);
    lastPriceLineCol = priceLineCol;
    candleSeries.applyOptions({
      visible: true,
      upColor: hideCandles ? "rgba(0,0,0,0)" : th.up,
      downColor: hideCandles ? "rgba(0,0,0,0)" : th.down,
      wickUpColor: hideCandles ? "rgba(0,0,0,0)" : th.up,
      wickDownColor: hideCandles ? "rgba(0,0,0,0)" : th.down,
      priceLineVisible: true,
      priceLineWidth: 1,
      priceLineStyle: 2,
      priceLineColor: priceLineCol,
      lastValueVisible: true,
    });
    mainChart.priceScale("right").applyOptions({
      scaleMargins: {
        top: 0.14,
        bottom: hideCandles && s.fpShowFooterStats ? 0.22 : 0.10,
      },
    });
    ema89Series.applyOptions({ visible: s.showEmaRibbon });
    ema233Series.applyOptions({ visible: s.showEmaRibbon });
    vwapSeries.applyOptions({ visible: s.showVwap });
    vwapUpperSeries.applyOptions({ visible: s.showVwap });
    vwapLowerSeries.applyOptions({ visible: s.showVwap });
    vwapUpper2Series.applyOptions({ visible: s.showVwap });
    vwapLower2Series.applyOptions({ visible: s.showVwap });
    if (s.data) applySubPaneData(s.data);
  }

  let lastRenderedBarTime: number | null = null;
  let atr14Arr: number[] = [];

  function computeAtr14Array(candles: any[]): number[] {
    const n = candles.length;
    const out = new Array<number>(n).fill(0);
    if (n === 0) return out;
    const tr = new Array<number>(n).fill(0);
    for (let i = 0; i < n; i++) {
      const hi = Number(candles[i].high || 0);
      const lo = Number(candles[i].low || 0);
      const hl = Math.max(0, hi - lo);
      if (i === 0) {
        tr[i] = hl;
      } else {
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

  registerChartHooks({
    onChartPayload: (d, fit) => {
      const prevRange = !fit ? mainChart.timeScale().getVisibleLogicalRange() : null;
      const tMap = new Map<number, number>();
      for (let i = 0; i < d.candles.length; i++) tMap.set(d.candles[i].time, i);
      tsToIdx = tMap;
      const chMap = new Map<number, [number, number][]>();
      for (const cell of d.heatCells || []) {
        let arr = chMap.get(cell[0]);
        if (!arr) { arr = []; chMap.set(cell[0], arr); }
        arr.push([cell[1], cell[3]]);
      }
      colHeatMap = chMap;

      const s = useTerminalStore.getState();
      const th = getThemePalette(s.chartTheme);
      const hideCandles = s.chartType !== "candles";
      const lp = Number(d.lastPrice || 0);
      const explicitDec = d.priceDecimals != null && d.priceDecimals !== "" ? Number(d.priceDecimals) : NaN;
      const pfPrec =
        Number.isFinite(explicitDec) && explicitDec >= 0
          ? explicitDec
          : lp >= 1000
          ? 1
          : lp >= 20
          ? 2
          : lp >= 1
          ? 4
          : lp >= 0.1
          ? 5
          : lp >= 0.01
          ? 6
          : lp >= 0.0001
          ? 7
          : 8;
      const pfMinMove = Number((10 ** -pfPrec).toFixed(pfPrec));
      const lpCol = resolveLivePriceLineColor(s);
      lastPriceLineCol = lpCol;
      candleSeries.applyOptions({
        visible: true,
        upColor: hideCandles ? "rgba(0,0,0,0)" : th.up,
        downColor: hideCandles ? "rgba(0,0,0,0)" : th.down,
        wickUpColor: hideCandles ? "rgba(0,0,0,0)" : th.up,
        wickDownColor: hideCandles ? "rgba(0,0,0,0)" : th.down,
        priceLineVisible: true,
        priceLineWidth: 1,
        priceLineStyle: 2,
        priceLineColor: lpCol,
        lastValueVisible: true,
        priceFormat: { type: "price", precision: pfPrec, minMove: pfMinMove },
      });
      candleSeries.setData(d.candles.map((c: any) => ({ time: c.time, open: c.open, high: c.high, low: c.low, close: c.close })));
      atr14Arr = computeAtr14Array(d.candles);
      lastRenderedBarTime = d.candles.length ? Number(d.candles[d.candles.length - 1].time) : null;
      const e89 = calcEmaSeries(d.candles, 89);
      const e233 = calcEmaSeries(d.candles, 233);
      const vw = calcSessionVwapBands(d.candles);
      ema89Series.setData(e89);
      ema233Series.setData(e233);
      vwapSeries.setData(vw.vwap);
      vwapUpperSeries.setData(vw.upper1);
      vwapLowerSeries.setData(vw.lower1);
      vwapUpper2Series.setData(vw.upper2);
      vwapLower2Series.setData(vw.lower2);
      useTerminalStore.setState({
        lastEma89: e89.length ? e89[e89.length - 1].value : null,
        lastEma233: e233.length ? e233[e233.length - 1].value : null,
      });
      applyVisibilityFlags();
      if (fit) {
        const visibleBars = s.chartType === "candles" ? Math.max(36, Math.floor(mainEl.clientWidth / 7)) : 10;
        mainChart.timeScale().setVisibleLogicalRange({ from: Math.max(0, d.candles.length - visibleBars), to: d.candles.length + 2.2 });
        resetAllScales(false);
      } else if (prevRange) {
        mainChart.timeScale().setVisibleLogicalRange(prevRange);
      }
      updateChartMarkers();
      renderEnginePriceLines();
      mainChart.applyOptions({});
    },
    onLiveCandle: (c) => {
      const state = useTerminalStore.getState();
      // While switching timeframe the old series can end later than the new
      // forming bucket. Never feed that bucket into the previous query's chart.
      if (!state.data?.candles?.length || state.data.sym !== state.sym || state.data.tf !== state.tf) return;
      if (!Number.isFinite(c.time) || (lastRenderedBarTime !== null && c.time < lastRenderedBarTime)) return;
      const dCandles = state.data.candles;
      const existingIdx = tsToIdx.get(c.time);
      let rolledOver = false;
      if (existingIdx !== undefined && dCandles[existingIdx]) {
        const tgt = dCandles[existingIdx];
        tgt.open = c.open;
        tgt.high = Math.max(Number(tgt.high ?? c.high), c.high);
        tgt.low = Math.min(Number(tgt.low ?? c.low), c.low);
        tgt.close = c.close;
      } else {
        const lastT = Number(dCandles[dCandles.length - 1]?.time ?? -1);
        if (c.time > lastT) {
          dCandles.push({ time: c.time, open: c.open, high: c.high, low: c.low, close: c.close, vol: 0, bvol: 0, qvol: 0, delta: 0 } as any);
          tsToIdx.set(c.time, dCandles.length - 1);
          rolledOver = true;
        }
      }
      if (rolledOver) {
        atr14Arr = computeAtr14Array(dCandles);
      } else if (atr14Arr.length === dCandles.length && dCandles.length >= 2) {
        const idx = dCandles.length - 1;
        const bar = dCandles[idx];
        const pc = Number(dCandles[idx - 1]?.close || bar.open);
        const tr = Math.max(Math.max(0, bar.high - bar.low), Math.abs(bar.high - pc), Math.abs(bar.low - pc));
        atr14Arr[idx] = dCandles.length <= 14 ? (atr14Arr[idx - 1] * idx + tr) / (idx + 1) : (atr14Arr[idx - 1] * 13 + tr) / 14;
      }
      if (dCandles.length) {
        const e89 = calcEmaSeries(dCandles, 89);
        const e233 = calcEmaSeries(dCandles, 233);
        const vw = calcSessionVwapBands(dCandles);
        if (rolledOver) {
          ema89Series.setData(e89);
          ema233Series.setData(e233);
          vwapSeries.setData(vw.vwap);
          vwapUpperSeries.setData(vw.upper1);
          vwapLowerSeries.setData(vw.lower1);
          vwapUpper2Series.setData(vw.upper2);
          vwapLower2Series.setData(vw.lower2);
          useTerminalStore.setState({
            lastEma89: e89.length ? e89[e89.length - 1].value : null,
            lastEma233: e233.length ? e233[e233.length - 1].value : null,
          });
        } else {
          if (e89.length) ema89Series.update(e89[e89.length - 1]);
          if (e233.length) ema233Series.update(e233[e233.length - 1]);
          if (vw.vwap.length) vwapSeries.update(vw.vwap[vw.vwap.length - 1]);
          if (vw.upper1.length) vwapUpperSeries.update(vw.upper1[vw.upper1.length - 1]);
          if (vw.lower1.length) vwapLowerSeries.update(vw.lower1[vw.lower1.length - 1]);
          if (vw.upper2.length) vwapUpper2Series.update(vw.upper2[vw.upper2.length - 1]);
          if (vw.lower2.length) vwapLower2Series.update(vw.lower2[vw.lower2.length - 1]);
        }
      }
      const lpCol = resolveLivePriceLineColor(state, c);
      if (lpCol !== lastPriceLineCol) {
        lastPriceLineCol = lpCol;
        candleSeries.applyOptions({ priceLineColor: lpCol });
      }
      candleSeries.update(c);
      lastRenderedBarTime = c.time;
      if (rolledOver) {
        updateChartMarkers();
        renderEnginePriceLines();
      }
      if (state.chartType !== "candles") {
        const nowMs = performance.now();
        if (rolledOver || nowMs - lastFpLiveRedrawMs >= 180) {
          lastFpLiveRedrawMs = nowMs;
          scheduleOverlayRedraw();
        }
      }
    },
    onEngineOrPinChanged: () => { updateChartMarkers(); renderEnginePriceLines(); scheduleOverlayRedraw(); },
    onRedrawOverlay: () => { scheduleOverlayRedraw(); },
  });

  // Subscribe to relevant Zustand store state updates to trigger fast chart repaints
  const unsub = useTerminalStore.subscribe((st, prev) => {
    if (st.sym !== prev.sym || (st.data === null && prev.data !== null)) {
      colHeatMap.clear();
      tsToIdx.clear();
      fpBarCache.clear();
      cachedChartBubbles = [];
      cachedBubblesDeps = null;
      atr14Arr = [];
      lastRenderedBarTime = null;
      candleSeries.setData([]);
      ema89Series.setData([]);
      ema233Series.setData([]);
      vwapSeries.setData([]);
      vwapUpperSeries.setData([]);
      vwapLowerSeries.setData([]);
      vwapUpper2Series.setData([]);
      vwapLower2Series.setData([]);
      sweptLongSeries.setData([]);
      sweptShortSeries.setData([]);
      doiSeries.setData([]);
      cvdSeries.setData([]);
      wtHistSeries.setData([]);
      wt1Series.setData([]);
      wt2Series.setData([]);
      candleSeries.setMarkers([]);
      while (enginePriceLines.length) {
        try { candleSeries.removePriceLine(enginePriceLines.pop()); } catch {}
      }
      mainChart.applyOptions({});
      return;
    }

    const flagsChanged =
      st.chartType !== prev.chartType ||
      st.fpShowFooterStats !== prev.fpShowFooterStats ||
      st.showEmaRibbon !== prev.showEmaRibbon ||
      st.showVwap !== prev.showVwap ||
      st.subMode !== prev.subMode;
    if (flagsChanged) applyVisibilityFlags();

    if (st.chartType !== prev.chartType && st.data?.candles?.length) {
      const nBars = st.data.candles.length;
      const enteringFp = prev.chartType === "candles" && (st.chartType === "footprint" || st.chartType === "fp_liq");
      const leavingFp = (prev.chartType === "footprint" || prev.chartType === "fp_liq") && st.chartType === "candles";
      if (enteringFp) {
        const vis = mainChart.timeScale().getVisibleLogicalRange();
        if (!vis || (vis.to - vis.from) > 22) {
          mainChart.timeScale().setVisibleLogicalRange({ from: Math.max(0, nBars - 10), to: nBars + 1.5 });
          resetAllScales(false);
        }
      } else if (leavingFp) {
        const vis = mainChart.timeScale().getVisibleLogicalRange();
        if (vis && (vis.to - vis.from) < 32 && nBars > 40) {
          resetAllScales(true);
        }
      }
    }

    if (st.heatPalette !== prev.heatPalette || st.chartTheme !== prev.chartTheme) {
      const th = getThemePalette(st.chartTheme);
      mainChart.applyOptions({
        layout: { background: { color: th.bg }, textColor: th.text },
        grid: { vertLines: { visible: true, color: th.grid }, horzLines: { visible: true, color: th.grid } },
        crosshair: { vertLine: { color: th.crosshair, labelBackgroundColor: th.crosshairBg }, horzLine: { color: th.crosshair, labelBackgroundColor: th.crosshairBg } },
        timeScale: { borderColor: th.border },
        rightPriceScale: { borderColor: th.border },
      });
      subChart.applyOptions({
        layout: { background: { color: th.subBg }, textColor: th.text },
        grid: { vertLines: { visible: true, color: th.grid }, horzLines: { visible: false } },
        timeScale: { borderColor: th.border },
        rightPriceScale: { borderColor: th.border },
      });
      wtChart.applyOptions({
        layout: { background: { color: th.subBg }, textColor: th.text },
        grid: { vertLines: { visible: true, color: th.grid }, horzLines: { visible: false } },
        timeScale: { borderColor: th.border },
        rightPriceScale: { borderColor: th.border },
      });
      applyVisibilityFlags();
    }

    const markersChanged =
      st.showSignals !== prev.showSignals ||
      st.enabledSigTypes !== prev.enabledSigTypes ||
      st.sigData !== prev.sigData ||
      st.strategySleeves !== prev.strategySleeves ||
      st.chartLabels !== prev.chartLabels ||
      st.replayBarIdx !== prev.replayBarIdx ||
      st.liveEngine !== prev.liveEngine ||
      st.tradeSpikeSignals !== prev.tradeSpikeSignals ||
      st.tradeSpikeWatches !== prev.tradeSpikeWatches ||
      st.tradeSpikeBlockedWatches !== prev.tradeSpikeBlockedWatches ||
      st.tradeSpikeRegime !== prev.tradeSpikeRegime ||
      st.selectedTradeSpikeId !== prev.selectedTradeSpikeId ||
      st.selectedTradeWatch !== prev.selectedTradeWatch;

    const priceLinesChanged =
      st.showKeyLevels !== prev.showKeyLevels ||
      st.showSignals !== prev.showSignals ||
      st.enabledSigTypes !== prev.enabledSigTypes ||
      st.sigData !== prev.sigData ||
      st.selectedSigIdx !== prev.selectedSigIdx ||
      st.tradeSpikeSignals !== prev.tradeSpikeSignals ||
      st.tradeSpikeWatches !== prev.tradeSpikeWatches ||
      st.tradeSpikeBlockedWatches !== prev.tradeSpikeBlockedWatches ||
      st.tradeSpikeRegime !== prev.tradeSpikeRegime ||
      st.selectedTradeSpikeId !== prev.selectedTradeSpikeId ||
      st.selectedTradeWatch !== prev.selectedTradeWatch ||
      st.highlightedLevels !== prev.highlightedLevels ||
      st.hitLevels !== prev.hitLevels ||
      st.showGex !== prev.showGex ||
      st.gexData !== prev.gexData ||
      st.chartLabels !== prev.chartLabels ||
      st.replayBarIdx !== prev.replayBarIdx ||
      st.liveEngine !== prev.liveEngine;

    if (
      flagsChanged ||
      markersChanged ||
      priceLinesChanged ||
      st.fpData !== prev.fpData ||
      st.fpClusterMode !== prev.fpClusterMode ||
      st.fpTickMult !== prev.fpTickMult ||
      st.fpShowVa !== prev.fpShowVa ||
      st.fpShowImb !== prev.fpShowImb ||
      st.lens !== prev.lens ||
      st.sensitivity !== prev.sensitivity ||
      st.heatPalette !== prev.heatPalette ||
      st.showProfile !== prev.showProfile ||
      st.showIcebergs !== prev.showIcebergs ||
      st.iceEvents !== prev.iceEvents ||
      st.showWhaleOrders !== prev.showWhaleOrders ||
      st.whalesData !== prev.whalesData ||
      st.whalesFilter !== prev.whalesFilter ||
      st.whalesMinUsd !== prev.whalesMinUsd ||
      st.whaleBookmapData !== prev.whaleBookmapData ||
      st.deepTrades !== prev.deepTrades ||
      st.showTradeBubbles !== prev.showTradeBubbles ||
      st.bubbleScaleMode !== prev.bubbleScaleMode ||
      st.bubbleMinUsd !== prev.bubbleMinUsd ||
      st.bookmapMinUsd !== prev.bookmapMinUsd ||
      st.bookmapShowBids !== prev.bookmapShowBids ||
      st.bookmapShowAsks !== prev.bookmapShowAsks ||
      st.bookmapShowTrades !== prev.bookmapShowTrades ||
      st.bookmapShowCancelled !== prev.bookmapShowCancelled ||
      st.bookmapExchange !== prev.bookmapExchange ||
      st.bookmapMarket !== prev.bookmapMarket ||
      st.selectedBookmapWallId !== prev.selectedBookmapWallId ||
      st.showSweepTimers !== prev.showSweepTimers ||
      st.sweepTiming !== prev.sweepTiming ||
      st.sweepTimerMode !== prev.sweepTimerMode ||
      st.selectedWallIdx !== prev.selectedWallIdx
    ) {
      if (markersChanged) updateChartMarkers();
      if (priceLinesChanged) renderEnginePriceLines();
      mainChart.applyOptions({});
    }
  });

  // Time-scale synchronization + Footprint backfill on pan
  let latestVisRange: any = null;
  mainChart.timeScale().subscribeVisibleLogicalRangeChange((r: any) => {
    latestVisRange = r;
    if (!syncingRange && r) markUserRange();
    const s = useTerminalStore.getState();
    if (r && s.data) {
      const showExpand = r.from < -5 && s.win !== "all";
      if (showExpand !== s.leftEdgePrompt) useTerminalStore.setState({ leftEdgePrompt: showExpand });
    }
    if ((s.chartType === "footprint" || s.chartType === "fp_liq") && r && s.data?.candles?.length) {
      if (!fpPanTimer) {
        fpPanTimer = window.setTimeout(() => {
          fpPanTimer = 0;
          const curS = useTerminalStore.getState();
          if ((curS.chartType === "footprint" || curS.chartType === "fp_liq") && latestVisRange) {
            maybeFetchVisibleFootprint(latestVisRange);
          }
        }, 280);
      }
    }
    if (syncingRange || !r) return;
    syncingRange = true;
    subChart.timeScale().setVisibleLogicalRange(r);
    wtChart.timeScale().setVisibleLogicalRange(r);
    syncingRange = false;
  });
  subChart.timeScale().subscribeVisibleLogicalRangeChange((r: any) => {
    if (syncingRange || !r) return;
    syncingRange = true; mainChart.timeScale().setVisibleLogicalRange(r); wtChart.timeScale().setVisibleLogicalRange(r); syncingRange = false;
  });
  wtChart.timeScale().subscribeVisibleLogicalRangeChange((r: any) => {
    if (syncingRange || !r) return;
    syncingRange = true; mainChart.timeScale().setVisibleLogicalRange(r); subChart.timeScale().setVisibleLogicalRange(r); syncingRange = false;
  });

  let hoverRafId = 0;
  let pendingHoverParam: any = null;
  let lastEmittedWallEmpty = true;
  let lastHudSig = "";
  mainChart.subscribeCrosshairMove((param: any) => {
    pendingHoverParam = param;
    if (hoverRafId) return;
    hoverRafId = requestAnimationFrame(() => {
      hoverRafId = 0;
      const p = pendingHoverParam;
      const s = useTerminalStore.getState();
      const d = s.data;
      if (!d || !p?.point) {
        if (s.hoverIdx !== -1) useTerminalStore.setState({ hoverIdx: -1 });
        if (!lastEmittedWallEmpty) {
          lastEmittedWallEmpty = true;
          onHoverWall({ wall: null, bubble: null, x: 0, y: 0 });
        }
        if (lastHudSig !== "") {
          lastHudSig = "";
          onCrosshairHud(null);
        }
        return;
      }
      const price = candleSeries.coordinateToPrice(p.point.y);
      const time = p.time;
      if (price === null || !Number.isFinite(price)) return;

      // Publish the hovered candle index only when it actually changes across bars.
      const hoverIdx = time ? (tsToIdx.get(time) ?? -1) : -1;
      if (s.hoverIdx !== hoverIdx) useTerminalStore.setState({ hoverIdx });
      const atrIdx = hoverIdx >= 0 && hoverIdx < atr14Arr.length ? hoverIdx : atr14Arr.length - 1;
      const rawAtr = atrIdx >= 0 ? atr14Arr[atrIdx] : 0;
      const curAtr = Number.isFinite(rawAtr) && rawAtr > 0 ? rawAtr : null;

      let near: WallRow | null = null;
      if ((s.chartType === "candles" || s.chartType === "fp_liq") && d.walls) {
        let minD = d.priceStep * 2.2;
        for (const w of d.walls as WallRow[]) {
          const dist = Math.abs(w.price - price);
          if (dist < minD && (!time || (time >= w.start_ts && time <= (w.hit_ts ?? 9e12)))) { minD = dist; near = w; }
        }
      }
      let nearBubble: ChartTradeBubble | null = null;
      if (renderedBubbles.length) {
        let bestDistSq = Infinity;
        for (let bi = renderedBubbles.length - 1; bi >= 0; bi--) {
          const rb = renderedBubbles[bi];
          const dx = p.point.x - rb.cx;
          const dy = p.point.y - rb.cy;
          const dSq = dx * dx + dy * dy;
          const hitR = rb.r + 5;
          if (dSq <= hitR * hitR && dSq < bestDistSq) {
            bestDistSq = dSq;
            nearBubble = rb.b;
          }
        }
      }
      if (near !== null || nearBubble !== null) {
        lastEmittedWallEmpty = false;
        onHoverWall({ wall: near, bubble: nearBubble, x: p.point.x, y: p.point.y, atr: curAtr, hoverPrice: price });
      } else if (!lastEmittedWallEmpty) {
        lastEmittedWallEmpty = true;
        onHoverWall({ wall: null, bubble: null, x: 0, y: 0 });
      }

      const hudSig = `${time ?? ""}:${hoverIdx}:${price.toFixed(d.priceDecimals ?? 2)}`;
      if (hudSig === lastHudSig) return;
      lastHudSig = hudSig;

      let ohlcHtml: string | undefined;
      let subLiqText: string | undefined;
      let fpSummary: HoverFpSummary | null = null;
      if (time) {
        const cIdx = tsToIdx.get(time);
        const bar = p.seriesData?.get(candleSeries) || (cIdx !== undefined ? d.candles[cIdx] : d.candles.find((c: any) => c.time === time));
        const fpB = s.fpData?.bars?.[String(time)];
        if (bar && bar.open !== undefined) {
          const chg = ((bar.close - bar.open) / Math.max(bar.open, 1e-12)) * 100;
          const amp = ((bar.high - bar.low) / Math.max(bar.low, 1e-12)) * 100;
          const col = chg >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]";
          ohlcHtml = `O ${fmtPx(bar.open)} H ${fmtPx(bar.high)} L ${fmtPx(bar.low)} C <span class="${col}">${fmtPx(bar.close)} (${chg >= 0 ? "+" : ""}${chg.toFixed(2)}%)</span> · Amp ${amp.toFixed(2)}%`;
        }
        if (fpB && fpB.rows?.length) {
          const tick = s.fpData?.fpTick || s.liveFpTick || 0.05;
          const m = computeLadderAnalytics(
            fpB.rows,
            tick,
            bar?.close || 0,
            s.fpImbRatio || 3.0,
            3,
            0.70,
            fpB.minDelta !== undefined && fpB.maxDelta !== undefined ? [fpB.minDelta, fpB.maxDelta] : null,
          );
          const auc: string[] = [];
          if (m.zeroTop) auc.push("0×TOP");
          else if (m.unfinishedTop) auc.push("UNFIN↑");
          if (m.zeroBot) auc.push("0×BOT");
          else if (m.unfinishedBot) auc.push("UNFIN↓");
          fpSummary = {
            poc: fpB.poc ?? m.poc,
            vah: fpB.vah ?? m.vah,
            val: fpB.val ?? m.val,
            vol: fpB.vol ?? m.vol,
            delta: fpB.delta ?? m.delta,
            deltaPct: fpB.deltaPct ?? m.deltaPct,
            cumDelta: fpB.cumDelta ?? m.delta,
            minDelta: fpB.minDelta ?? m.minDelta,
            maxDelta: fpB.maxDelta ?? m.maxDelta,
            imbCount: m.buyImbSet.size + m.sellImbSet.size,
            auctionTag: auc.length ? auc.join(" ") : null,
          };
        }
        const dbar = cIdx !== undefined ? d.candles[cIdx] : d.candles.find((c: any) => c.time === time);
        if (dbar) {
          const sep = computeSeparateLiqZScoresWithMode(d.candles, hoverIdx, s.liqZMode);
          const lzStr = sep ? ` (Z ${sep.long.z >= 0 ? "+" : ""}${sep.long.z.toFixed(2)}σ)` : "";
          const szStr = sep ? ` (Z ${sep.short.z >= 0 ? "+" : ""}${sep.short.z.toFixed(2)}σ)` : "";
          subLiqText = `Long ${fmtUsd(Number(dbar.synthLongLiqUsd ?? dbar.sweptLongUsd ?? 0))}${lzStr} · Short ${fmtUsd(Number(dbar.synthShortLiqUsd ?? dbar.sweptShortUsd ?? 0))}${szStr}`;
        }
      }
      onCrosshairHud({ ohlcHtml, subLiqText, fpSummary, atr14: curAtr, cursorPrice: price });
    });
  });

  mainChart.subscribeClick((param: any) => {
    const s = useTerminalStore.getState();
    const d = s.data;
    if (!d || !param.time) return;
    const idx = tsToIdx.get(param.time);
    if (idx === undefined) return;
    const nextIdx = s.replayBarIdx === idx ? -1 : idx;
    useTerminalStore.setState({ replayBarIdx: nextIdx });
    if (nextIdx >= 0) {
      const rc = d.candles[nextIdx];
      const dtStr = new Date(rc.time * 1000).toISOString().slice(0, 16).replace("T", " ");
      const fpB = s.fpData?.bars?.[String(rc.time)];
      if (fpB && fpB.rows?.length) {
        const tick = s.fpData?.fpTick || s.liveFpTick || 0.05;
        const m = computeLadderAnalytics(fpB.rows, tick, rc.close, s.fpImbRatio || 3.0);
        const rows = [...fpB.rows].reverse().map(([px, b, a]) => ({
          price: px,
          bid: b,
          ask: a,
          delta: a - b,
          total: a + b,
          buyImb: m.buyImbSet.has(px),
          sellImb: m.sellImbSet.has(px),
          inVa: px >= m.val - tick * 0.25 && px <= m.vah + tick * 0.25,
        }));
        const aucParts: string[] = [];
        if (m.zeroTop) aucParts.push("FIN TOP (0×)");
        else if (m.unfinishedTop) aucParts.push("UNFIN TOP");
        if (m.zeroBot) aucParts.push("FIN BOT (0×)");
        else if (m.unfinishedBot) aucParts.push("UNFIN BOT");
        useTerminalStore.setState({
          ladderView: {
            modeLbl: "SNAPSHOT",
            subtitle: `${dtStr} UTC · POC ${isFxSym(useTerminalStore.getState().sym) ? "" : "$"}${fmtPx(m.poc)} · Δ ${m.delta >= 0 ? "+" : ""}${m.delta.toFixed(1)}`,
            finNote: aucParts.length ? aucParts.join(" · ") : null,
            pocPrice: m.poc,
            vah: m.vah,
            val: m.val,
            rows,
          },
        });
      } else if (s.sigData?.recentLadders?.[String(rc.time)]) {
        s.showLadderPreview(s.sigData.recentLadders[String(rc.time)], `${dtStr} UTC Candle`, "SNAPSHOT", null);
      }
    }
  });

  const resize = () => {
    if (mainEl.clientWidth > 0 && mainEl.clientHeight > 0) mainChart.resize(mainEl.clientWidth, mainEl.clientHeight);
    if (subEl.clientWidth > 0 && subEl.clientHeight > 0) subChart.resize(subEl.clientWidth, subEl.clientHeight);
    if (wtEl.clientWidth > 0 && wtEl.clientHeight > 0) wtChart.resize(wtEl.clientWidth, wtEl.clientHeight);
  };
  const ro = new ResizeObserver(resize);
  ro.observe(mainEl); ro.observe(subEl); ro.observe(wtEl);

  return {
    resetAllScales,
    focusRange: (fromTs, toTs) => mainChart.timeScale().setVisibleRange({ from: fromTs, to: toTs }),
    zoomStep: (factor: number) => {
      const r = mainChart.timeScale().getVisibleLogicalRange();
      if (!r) return;
      const span = Math.max(6, r.to - r.from);
      const nextSpan = Math.max(6, Math.min(800, span * factor));
      const anchor = r.to;
      mainChart.timeScale().setVisibleLogicalRange({ from: anchor - nextSpan, to: anchor });
    },
    panStep: (bars: number) => {
      const r = mainChart.timeScale().getVisibleLogicalRange();
      if (!r) return;
      mainChart.timeScale().setVisibleLogicalRange({ from: r.from + bars, to: r.to + bars });
    },
    getPriceY: (price: number) => {
      if (!Number.isFinite(price) || price <= 0) return null;
      try {
        const y = candleSeries.priceToCoordinate(price);
        return typeof y === "number" && Number.isFinite(y) ? y : null;
      } catch {
        return null;
      }
    },
    getPriceScaleWidth: () => {
      try {
        return Number(mainChart.priceScale("right").width() || 84);
      } catch {
        return 84;
      }
    },
    resize,
    redraw: () => scheduleOverlayRedraw(),
    destroy: () => {
      unsub();
      ro.disconnect();
      if (hoverRafId) { cancelAnimationFrame(hoverRafId); hoverRafId = 0; }
      if (overlayRafId) { cancelAnimationFrame(overlayRafId); overlayRafId = 0; }
      if (overlaySettleTimer) { window.clearTimeout(overlaySettleTimer); overlaySettleTimer = 0; }
      if (fpPanTimer) { window.clearTimeout(fpPanTimer); fpPanTimer = 0; }
      registerChartHooks(null);
      try { mainChart.remove(); subChart.remove(); wtChart.remove(); } catch {}
    },
  };
}

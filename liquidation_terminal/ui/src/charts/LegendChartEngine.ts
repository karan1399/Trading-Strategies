import { useTerminalStore } from "../store/terminalStore";
import { FpSignal, WallRow } from "../types/terminal";
import { calcEmaSeries, calcSessionVwapBands, fmtFpCell, fmtPx, fmtQtyCompact, fmtUsd, roundThrUi } from "../utils/formatters";
import { liveLadderMap, maybeFetchVisibleFootprint, registerChartHooks } from "../services/wsManager";

declare const LightweightCharts: any;

function bidHeatFill(t: number): string {
  const c = Math.max(0, Math.min(1, t));
  const r = Math.round(58 + c * 185);
  const g = Math.round(16 + c * 46);
  const b = Math.round(36 + c * 70);
  return `rgba(${r},${g},${b},${(0.42 + c * 0.48).toFixed(2)})`;
}

function askHeatFill(t: number): string {
  const c = Math.max(0, Math.min(1, t));
  const r = Math.round(8 + c * 10);
  const g = Math.round(45 + c * 175);
  const b = Math.round(42 + c * 125);
  return `rgba(${r},${g},${b},${(0.42 + c * 0.48).toFixed(2)})`;
}

function thermalRgba(t: number, alpha: number, palette: "deepcharts" | "neon" | "classic"): string {
  const c = Math.max(0, Math.min(1, t));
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

const PILL_META: Record<string, { buyBg: string; sellBg: string; buyTxt: string; sellTxt: string }> = {
  fin:  { buyBg: "rgba(34, 211, 238, 0.90)", sellBg: "rgba(168, 85, 247, 0.92)", buyTxt: "0xB",  sellTxt: "0xT" },
  abs:  { buyBg: "rgba(0, 229, 168, 0.92)",  sellBg: "rgba(255, 59, 107, 0.92)", buyTxt: "Abs",  sellTxt: "Abs" },
  trap: { buyBg: "rgba(251, 191, 36, 0.94)", sellBg: "rgba(249, 115, 22, 0.94)", buyTxt: "Trap", sellTxt: "Trap" },
  exh:  { buyBg: "rgba(56, 189, 248, 0.92)", sellBg: "rgba(244, 63, 94, 0.92)",  buyTxt: "Exh",  sellTxt: "Exh" },
  div:  { buyBg: "rgba(59, 130, 246, 0.92)", sellBg: "rgba(232, 121, 249, 0.92)", buyTxt: "Div",  sellTxt: "Div" },
  sdiv: { buyBg: "rgba(0, 229, 168, 0.95)",  sellBg: "rgba(255, 59, 107, 0.95)",  buyTxt: "Bull SDiv", sellTxt: "Bear SDiv" },
};

export interface HoverWallState {
  wall: WallRow | null;
  x: number;
  y: number;
}

export interface HoverHudPayload {
  ohlcHtml?: string;
  subLiqText?: string;
}

export interface ChartController {
  resetAllScales: (fitTime?: boolean) => void;
  focusRange: (fromTs: number, toTs: number) => void;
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
  const dcLayout = { background: { color: "#060913" }, textColor: "#9db0d1", attributionLogo: false };
  const dcGrid = { vertLines: { color: "rgba(56, 189, 248, 0.04)" }, horzLines: { color: "rgba(56, 189, 248, 0.04)" } };
  const borderCol = "rgba(56, 189, 248, 0.14)";

  const mainChart = LightweightCharts.createChart(mainEl, {
    layout: { ...dcLayout, fontSize: 11 },
    grid: dcGrid,
    crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
    timeScale: { timeVisible: true, secondsVisible: false, borderColor: borderCol, rightOffset: 22 },
    rightPriceScale: {
      visible: true, autoScale: true, minimumWidth: 84, borderColor: borderCol,
      entireTextOnly: true, alignLabels: true, scaleMargins: { top: 0.14, bottom: 0.08 },
    },
  });

  const subChart = LightweightCharts.createChart(subEl, {
    layout: { ...dcLayout, fontSize: 10 },
    grid: dcGrid,
    timeScale: { timeVisible: true, secondsVisible: false, borderColor: borderCol, rightOffset: 22 },
    rightPriceScale: { visible: true, autoScale: true, minimumWidth: 84, borderColor: borderCol, entireTextOnly: true },
    leftPriceScale: { visible: false, autoScale: true, minimumWidth: 64, borderColor: borderCol },
  });

  const wtChart = LightweightCharts.createChart(wtEl, {
    layout: { ...dcLayout, fontSize: 10 },
    grid: dcGrid,
    timeScale: { timeVisible: true, secondsVisible: false, borderColor: borderCol, rightOffset: 22 },
    rightPriceScale: { visible: true, autoScale: true, minimumWidth: 84, borderColor: borderCol, entireTextOnly: true, scaleMargins: { top: 0.28, bottom: 0.14 } },
    leftPriceScale: { visible: false },
  });

  const candleSeries = mainChart.addCandlestickSeries({
    upColor: "#00e5a8",
    downColor: "#ff3b6b",
    borderVisible: false,
    wickUpColor: "#00e5a8",
    wickDownColor: "#ff3b6b",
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
  const enginePriceLines: any[] = [];
  let syncingRange = false;
  let fpPanTimer = 0;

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

                // 1. 2D Thermal VolBook Heatmap
                if (showHeat && d.heatCells?.length) {
                  const baseAlpha = s.lens === "both" ? 0.44 : 0.85;
                  const candles = d.candles;
                  const yArr = d.yPrices;
                  const firstY = p2y(yArr[0]), secondY = p2y(yArr[1] ?? yArr[0] + step);
                  const cellH = Math.max(1.8, Math.abs((firstY ?? 0) - (secondY ?? 0)) + (s.lens === "bands" ? 1.6 : 0.5));
                  const xs = candles.map((c: any) => tsApi.timeToCoordinate(c.time));
                  ctx.save();
                  for (let k = 0; k < d.heatCells.length; k++) {
                    const [ci, ri, t] = d.heatCells[k];
                    const cx = xs[ci];
                    if (cx === null || cx < -barW || cx > W + barW) continue;
                    const yt = p2y(yArr[ri] + step);
                    if (yt === null || yt < -20 || yt > H + 20) continue;
                    ctx.fillStyle = thermalRgba(t, baseAlpha * Math.min(1, 0.36 + 0.78 * t), s.heatPalette);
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

                // 2. Liquidation Walls
                const profW = s.showProfile ? Math.min(96, W * 0.11) : 0;
                const wallMaxX = s.showProfile ? W - profW - 60 : W - 12;
                const labelYs: number[] = [];
                if (showWalls && d.walls?.length) {
                  const candles = d.candles;
                  const lastC = candles[candles.length - 1];
                  const rawLastX = (tsApi.timeToCoordinate(lastC.time) ?? W * 0.78) + barW * 0.5;
                  const rightPlotX = Math.min(wallMaxX, rawLastX);
                  const sensMin = s.sensitivity === "low" ? 0.58 : s.sensitivity === "high" ? 0.28 : 0.42;
                  ctx.save();
                  ctx.font = "600 10.5px ui-monospace, Menlo, Consolas, monospace";
                  ctx.textBaseline = "middle";
                  for (let idx = 0; idx < d.walls.length; idx++) {
                    const w: WallRow = d.walls[idx];
                    const isSel = idx === s.selectedWallIdx;
                    if (w.norm < sensMin && !isSel) continue;
                    if (s.chartType === "fp_liq" && w.status !== "ACTIVE") continue;
                    const yc = p2y(w.price);
                    if (yc === null || yc < -16 || yc > H + 16) continue;
                    const rawX0 = tsApi.timeToCoordinate(w.start_ts);
                    let x0 = rawX0 !== null ? rawX0 : w.start_ts < candles[0].time ? 0 : null;
                    if (x0 === null) continue;
                    let x1 = w.status === "ACTIVE" ? rightPlotX : (tsApi.timeToCoordinate(w.hit_ts ?? w.end_ts) ?? (w.end_ts < candles[0].time ? 0 : rightPlotX));
                    if (x1 <= 0 || x0 >= wallMaxX) continue;
                    x0 = Math.max(0, x0 - barW * 0.4);
                    x1 = Math.min(wallMaxX, Math.max(x0 + 4, x1));

                    const aliveAtReplay = s.replayBarIdx >= 0 && w.c0 <= s.replayBarIdx && (w.hit_bar === null || w.hit_bar >= s.replayBarIdx);
                    const h = s.chartType === "fp_liq" ? 2.5 : isSel ? 5.5 : w.norm >= 0.72 ? 4.0 : w.norm >= 0.50 ? 2.6 : 1.8;
                    const col = w.norm >= 0.70
                      ? "rgba(251, 191, 36, 0.95)"
                      : w.norm >= 0.42
                      ? "rgba(255, 59, 107, 0.90)"
                      : "rgba(168, 85, 247, 0.85)";
                    ctx.globalAlpha = s.chartType === "fp_liq" ? 0.5 : s.replayBarIdx >= 0 && !aliveAtReplay && !isSel ? 0.28 : w.status === "SWEPT" && !isSel ? 0.80 : 1.0;
                    ctx.fillStyle = col;
                    ctx.beginPath();
                    ctx.roundRect(x0, yc - h / 2, x1 - x0, h, Math.min(3.5, h / 2));
                    ctx.fill();

                    if (w.status === "SWEPT" && x1 > 4 && x1 < wallMaxX - 2 && s.chartType === "candles") {
                      if (w.reaction === "SWEEP_REVERSAL") {
                        ctx.fillStyle = "#00e5a8";
                        ctx.beginPath();
                        ctx.moveTo(x1, yc - 4.5); ctx.lineTo(x1 + 4.5, yc);
                        ctx.lineTo(x1, yc + 4.5); ctx.lineTo(x1 - 4.5, yc);
                        ctx.closePath(); ctx.fill();
                      } else if (w.reaction === "CASCADE_BREAK") {
                        ctx.strokeStyle = "#ff3b6b"; ctx.lineWidth = 1.8;
                        ctx.beginPath();
                        ctx.moveTo(x1 - 3.5, yc - 3.5); ctx.lineTo(x1 + 3.5, yc + 3.5);
                        ctx.moveTo(x1 + 3.5, yc - 3.5); ctx.lineTo(x1 - 3.5, yc + 3.5);
                        ctx.stroke();
                      }
                    }
                    if (isSel) { ctx.globalAlpha = 1.0; ctx.strokeStyle = "#38bdf8"; ctx.lineWidth = 1.6; ctx.stroke(); }

                    const inView = x1 >= 18 && x0 <= wallMaxX - 18;
                    if (inView && (isSel || (s.chartType === "candles" && (w.is_major || aliveAtReplay || w.norm >= sensMin)))) {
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
                        ctx.fillStyle = "rgba(6, 9, 19, 0.90)";
                        ctx.fillRect(lx, yc - 7.5, tw + 8, 15);
                        ctx.fillStyle = isSel ? "#38bdf8" : w.reaction === "SWEEP_REVERSAL" ? "#00e5a8" : w.reaction === "CASCADE_BREAK" ? "#ff3b6b" : col;
                        ctx.fillText(txt, lx + 4, yc + 0.5);
                      }
                    }
                  }
                  ctx.globalAlpha = 1.0;
                  ctx.restore();
                }

                // 3. Real-Time Footprint Bars & Signal Badges
                const barOuterTop = new Map<number, number>();
                const barOuterBot = new Map<number, number>();
                if (showFootprint) {
                  const candles = d.candles;
                  const fpBars = s.fpData?.bars || {};
                  const baseTick = s.fpData?.fpTick || s.liveFpTick || 0.05;
                  const lastBarTs = candles[candles.length - 1]?.time;
                  const rawBars: { ci: number; cx: number; c: any; rows: [number, number, number][]; poc: number; delta: number }[] = [];

                  for (let ci = 0; ci < candles.length; ci++) {
                    const c = candles[ci];
                    const cx = tsApi.timeToCoordinate(c.time);
                    if (cx === null || cx < -barW || cx > W + barW) continue;
                    let rows: [number, number, number][] = [];
                    let poc = c.close, delta = 0;
                    if (c.time === lastBarTs && liveLadderMap.size > 0) {
                      let bestTot = -1, bSum = 0, aSum = 0;
                      for (const [px, { bid, ask }] of liveLadderMap.entries()) {
                        const b2 = Number(bid.toFixed(2)), a2 = Number(ask.toFixed(2));
                        rows.push([px, b2, a2]); bSum += b2; aSum += a2;
                        if (b2 + a2 > bestTot) { bestTot = b2 + a2; poc = px; }
                      }
                      rows.sort((a, b) => a[0] - b[0]);
                      delta = aSum - bSum;
                    } else if (fpBars[String(c.time)]) {
                      const entry = fpBars[String(c.time)];
                      rows = entry.rows; poc = entry.poc; delta = entry.delta;
                    }
                    rawBars.push({ ci, cx, c, rows, poc, delta });
                  }

                  let refPx = s.livePrice ?? d.lastPrice ?? (candles[candles.length - 1]?.close || 1);
                  if (rawBars.length) refPx = rawBars[rawBars.length - 1].c.close;
                  const yA = p2y(refPx + baseTick), yB = p2y(refPx);
                  const rawRowPx = yA !== null && yB !== null ? Math.abs(yB - yA) : 4;
                  const cellW = Math.max(6, barW * 0.84);
                  let tickMult = 1;
                  if (rawRowPx > 0.05 && cellW >= 22) {
                    for (const m of [1, 2, 3, 4, 5, 8, 10, 15, 20]) {
                      if (rawRowPx * m >= 13.5) { tickMult = m; break; }
                      tickMult = m;
                    }
                  }
                  const visTick = roundThrUi(baseTick * tickMult);
                  const visBars: { ci: number; cx: number; c: any; rows: [number, number, number][]; poc: number; delta: number }[] = [];
                  const sideVals: number[] = [];
                  for (const rb of rawBars) {
                    let mRows = rb.rows, mPoc = rb.poc;
                    if (tickMult > 1 && rb.rows.length > 0) {
                      const bMap = new Map<number, [number, number]>();
                      for (const [px, b, a] of rb.rows) {
                        const gp = Number((Math.round(px / visTick) * visTick).toFixed(6));
                        const cur = bMap.get(gp) || [0, 0];
                        cur[0] += b; cur[1] += a; bMap.set(gp, cur);
                      }
                      mRows = [...bMap.entries()].sort((a, b) => a[0] - b[0]).map(([px, [b, a]]) => [px, b, a]);
                      let bp = -1;
                      for (const [px, b, a] of mRows) if (b + a > bp) { bp = b + a; mPoc = px; }
                    }
                    for (const [, b, a] of mRows) { if (b > 0) sideVals.push(b); if (a > 0) sideVals.push(a); }
                    visBars.push({ ci: rb.ci, cx: rb.cx, c: rb.c, rows: mRows, poc: mPoc, delta: rb.delta });
                  }
                  sideVals.sort((a, b) => a - b);
                  const maxSide = sideVals.length ? sideVals[Math.min(sideVals.length - 1, Math.floor(sideVals.length * 0.96))] || sideVals[sideVals.length - 1] : 1;
                  const spineHalf = cellW >= 42 ? 1.5 : 1.0, colGap = 0.25;
                  const sideColW = Math.max(2, (cellW - spineHalf * 2 - colGap * 2) / 2);

                  ctx.save();
                  for (const vb of visBars) {
                    const { cx, c, rows, poc, delta } = vb;
                    const leftX = cx - spineHalf - colGap - sideColW;
                    const rightX = cx + spineHalf + colGap;
                    const isUp = c.close >= c.open;
                    const yHi = p2y(c.high), yLo = p2y(c.low), yOp = p2y(c.open), yCl = p2y(c.close);

                    if (yHi !== null && yLo !== null) {
                      ctx.strokeStyle = isUp ? "rgba(0,229,168,0.65)" : "rgba(255,59,107,0.65)";
                      ctx.lineWidth = 1.1;
                      ctx.beginPath(); ctx.moveTo(cx, yHi); ctx.lineTo(cx, yLo); ctx.stroke();
                    }
                    if (!rows.length) {
                      if (yOp !== null && yCl !== null) {
                        ctx.fillStyle = isUp ? "rgba(0,229,168,0.35)" : "rgba(255,59,107,0.35)";
                        ctx.fillRect(cx - cellW * 0.35, Math.min(yOp, yCl), cellW * 0.7, Math.max(2, Math.abs(yCl - yOp)));
                      }
                      continue;
                    }
                    let barTopCellY = yHi ?? Infinity, barBotCellY = yLo ?? -Infinity;
                    for (let ri = 0; ri < rows.length; ri++) {
                      const [rpx, bid, ask] = rows[ri];
                      const yTop = p2y(rpx + visTick * 0.5), yBot = p2y(rpx - visTick * 0.5);
                      if (yTop === null || yBot === null) continue;
                      const rowTop = Math.min(yTop, yBot), rowH = Math.max(2, Math.abs(yBot - yTop) - 1);
                      barTopCellY = Math.min(barTopCellY, rowTop);
                      barBotCellY = Math.max(barBotCellY, rowTop + rowH);
                      if (rowTop + rowH < 0 || rowTop > H) continue;
                      const tBid = Math.pow(Math.min(1, bid / Math.max(maxSide, 1e-9)), 0.58);
                      const tAsk = Math.pow(Math.min(1, ask / Math.max(maxSide, 1e-9)), 0.58);
                      ctx.fillStyle = bidHeatFill(tBid); ctx.fillRect(leftX, rowTop, sideColW, rowH);
                      ctx.fillStyle = askHeatFill(tAsk); ctx.fillRect(rightX, rowTop, sideColW, rowH);
                      if (Math.abs(rpx - poc) < visTick * 0.28) {
                        ctx.strokeStyle = "#fbbf24"; ctx.lineWidth = 1.0;
                        ctx.strokeRect(leftX + 0.5, rowTop + 0.5, rightX + sideColW - leftX - 1, rowH - 1);
                      }
                      if (sideColW >= 16 && rowH >= 10) {
                        const fs = sideColW >= 36 ? 9.5 : sideColW >= 25 ? 8.5 : 7.5;
                        ctx.font = `600 ${fs}px "JetBrains Mono", ui-monospace, monospace`;
                        ctx.textBaseline = "middle";
                        const maxCellW = Math.max(8, sideColW - 3), tight = sideColW < 36;
                        ctx.textAlign = "right";
                        ctx.fillStyle = bid === 0 ? "#fbbf24" : "#f8fafc";
                        ctx.fillText(fmtFpCell(bid, tight), leftX + sideColW - 2, rowTop + rowH / 2 + 0.5, maxCellW);
                        ctx.textAlign = "left";
                        ctx.fillStyle = ask === 0 ? "#fbbf24" : "#f8fafc";
                        ctx.fillText(fmtFpCell(ask, tight), rightX + 2, rowTop + rowH / 2 + 0.5, maxCellW);
                      }
                    }
                    if (Number.isFinite(barTopCellY)) barOuterTop.set(c.time, barTopCellY);
                    if (Number.isFinite(barBotCellY)) barOuterBot.set(c.time, barBotCellY);
                    if (yOp !== null && yCl !== null) {
                      ctx.fillStyle = isUp ? "#00e5a8" : "#ff3b6b";
                      ctx.fillRect(cx - spineHalf * 0.75, Math.min(yOp, yCl), Math.max(1.5, spineHalf * 1.5), Math.max(2, Math.abs(yCl - yOp)));
                    }
                    const dAnchor = Math.min(yHi ?? Infinity, barTopCellY);
                    if (Number.isFinite(dAnchor) && dAnchor > 14 && cellW >= 24) {
                      const dStr = `${delta >= 0 ? "+" : ""}${fmtQtyCompact(delta)}`;
                      ctx.font = `700 ${cellW >= 42 ? 9.5 : 8.5}px "JetBrains Mono", monospace`;
                      ctx.textAlign = "center"; ctx.textBaseline = "bottom";
                      ctx.fillStyle = delta >= 0 ? "#00e5a8" : "#ff3b6b";
                      ctx.fillText(dStr, cx, dAnchor - 3);
                    }
                  }
                  ctx.restore();
                }

                // 3b. Rounded Signal Pill Badges
                if (s.showSignals && s.sigData?.signals?.length && visCount <= 135) {
                  const candles = d.candles;
                  const topBoxes: { x0: number; x1: number; y: number }[] = [];
                  const botBoxes: { x0: number; x1: number; y: number }[] = [];
                  const hasDeltaHdr = showFootprint && Math.max(6, barW * 0.84) >= 24;
                  const enabledSet = new Set(s.enabledSigTypes);
                  ctx.save();
                  ctx.font = "700 10px Inter, ui-sans-serif, system-ui, sans-serif";
                  ctx.textAlign = "center"; ctx.textBaseline = "middle";
                  for (const sig of s.sigData.signals as FpSignal[]) {
                    if (!enabledSet.has(sig.t)) continue;
                    if (sig.t === "fin" && visCount > 65) continue;
                    const sx = tsApi.timeToCoordinate(sig.ts);
                    if (sx === null || sx < -40 || sx > W + 40) continue;
                    const cIdx = tsToIdx.get(sig.ts);
                    const bar = cIdx !== undefined ? candles[cIdx] : null;
                    const isBuy = sig.side === "buy";

                    if (sig.t === "sdiv" && sig.prevTs && sig.prevPrice) {
                      const px0 = tsApi.timeToCoordinate(sig.prevTs);
                      const py0 = p2y(sig.prevPrice);
                      const py1 = p2y(sig.price);
                      if (px0 !== null && py0 !== null && py1 !== null) {
                        ctx.save(); ctx.setLineDash([4, 3]);
                        ctx.strokeStyle = isBuy ? "rgba(0, 229, 168, 0.85)" : "rgba(255, 59, 107, 0.85)";
                        ctx.lineWidth = 1.4;
                        ctx.beginPath(); ctx.moveTo(px0, py0); ctx.lineTo(sx, py1); ctx.stroke();
                        ctx.restore();
                      }
                    }

                    const anchorPx = bar ? (isBuy ? bar.low : bar.high) : sig.price;
                    const rawAy = p2y(anchorPx);
                    const ay = isBuy
                      ? Math.max(rawAy ?? -Infinity, barOuterBot.get(sig.ts) ?? -Infinity)
                      : Math.min(rawAy ?? Infinity, barOuterTop.get(sig.ts) ?? Infinity);
                    if (!Number.isFinite(ay) || ay < 6 || ay > H - 6) continue;

                    const pm = PILL_META[sig.t] || PILL_META.div;
                    const label = isBuy ? pm.buyTxt : pm.sellTxt;
                    const bgCol = isBuy ? pm.buyBg : pm.sellBg;
                    const pw = ctx.measureText(label).width + 12, ph = 16;
                    const x0 = Math.max(4, Math.min(W - pw - 6, sx - pw / 2)), x1 = x0 + pw;
                    const boxes = isBuy ? botBoxes : topBoxes;
                    let py = isBuy ? ay + 12 : ay - (hasDeltaHdr ? 26 : 12);
                    for (let st = 0; st < 4; st++) {
                      const hit = boxes.some((b) => !(x1 + 3 < b.x0 || x0 - 3 > b.x1) && Math.abs(b.y - py) < ph + 3);
                      if (!hit) break;
                      py += isBuy ? ph + 3 : -(ph + 3);
                    }
                    if (py < 12 || py > H - 12) continue;
                    boxes.push({ x0, x1, y: py });
                    ctx.fillStyle = bgCol;
                    ctx.beginPath(); ctx.roundRect(x0, py - ph / 2, pw, ph, 4); ctx.fill();
                    ctx.fillStyle = "#060913";
                    ctx.fillText(label, x0 + pw / 2, py + 0.5);
                  }
                  ctx.restore();
                }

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
                    if (bot < 0 || top > H) continue;
                    if (v > pMax) pMax = v;
                    visibleBins.push({ price: yArr[r] + 0.5 * step, val: v, top, h: Math.max(2, bot - top - 0.5), isShort: yArr[r] + 0.5 * step >= splitPx });
                  }
                  if (pMax > 0 && visibleBins.length) {
                    ctx.save();
                    for (const b of visibleBins) {
                      const bw = Math.max(2, (b.val / pMax) * profW);
                      const grad = ctx.createLinearGradient(W, 0, W - bw, 0);
                      if (b.isShort) {
                        grad.addColorStop(0, "rgba(0, 229, 168, 0.14)");
                        grad.addColorStop(1, "rgba(0, 229, 168, 0.90)");
                      } else {
                        grad.addColorStop(0, "rgba(255, 59, 107, 0.14)");
                        grad.addColorStop(1, "rgba(255, 59, 107, 0.90)");
                      }
                      ctx.fillStyle = grad;
                      ctx.fillRect(W - bw - 2, b.top, bw, b.h);
                      ctx.fillStyle = b.isShort ? "#00e5a8" : "#ff3b6b";
                      ctx.fillRect(W - bw - 2, b.top, 2, b.h);
                    }
                    ctx.font = "700 10px ui-monospace, Menlo, Consolas, monospace";
                    ctx.textAlign = "right"; ctx.textBaseline = "middle";
                    const usedY: number[] = [];
                    for (const b of [...visibleBins].sort((a, b) => b.val - a.val).slice(0, 8)) {
                      const cy = b.top + b.h / 2;
                      if (cy < 28 || cy > H - 14 || usedY.some((py) => Math.abs(py - cy) < 16)) continue;
                      usedY.push(cy);
                      const lbl = fmtUsd(b.val);
                      const bw = Math.max(2, (b.val / pMax) * profW);
                      const tw = ctx.measureText(lbl).width;
                      ctx.fillStyle = "rgba(6, 9, 19, 0.88)";
                      ctx.fillRect(W - bw - tw - 10, cy - 6.5, tw + 6, 13);
                      ctx.fillStyle = "#eef4ff";
                      ctx.fillText(lbl, W - bw - 7, cy + 0.5);
                    }
                    ctx.restore();
                  }
                }

                // 5. Key Max Short / Long Levels
                if (s.showKeyLevels && d.overview) {
                  const drawKeyLine = (px: number, usd: number, color: string, lblPrefix: string, aboveLine: boolean) => {
                    if (!px || !usd) return;
                    const yk = p2y(px);
                    if (yk === null || yk < 6 || yk > H - 6) return;
                    ctx.save(); ctx.setLineDash([4, 4]); ctx.strokeStyle = color; ctx.lineWidth = 1.0;
                    ctx.beginPath(); ctx.moveTo(0, yk); ctx.lineTo(wallMaxX, yk); ctx.stroke(); ctx.setLineDash([]);
                    const tag = `${lblPrefix} · ${fmtUsd(usd)}`;
                    ctx.font = "600 10px Inter, ui-monospace, monospace";
                    const tw = ctx.measureText(tag).width;
                    const boxY = aboveLine ? Math.max(6, yk - 14) : Math.min(H - 16, yk + 3);
                    const tx = boxY < 86 ? Math.max(280, Math.min(wallMaxX - tw - 10, wallMaxX * 0.62)) : 12;
                    ctx.fillStyle = "rgba(6, 9, 19, 0.82)"; ctx.fillRect(tx - 3, boxY, tw + 6, 13);
                    ctx.fillStyle = color; ctx.textAlign = "left"; ctx.textBaseline = "middle";
                    ctx.fillText(tag, tx, boxY + 6.5);
                    ctx.restore();
                  };
                  drawKeyLine(d.overview.maxShortPrice, d.overview.maxShortUsd, "#00e5a8", "Max short liq", true);
                  drawKeyLine(d.overview.maxLongPrice, d.overview.maxLongUsd, "#ff3b6b", "Max long liq", false);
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
                const usedBeamBoxes: { x0: number; x1: number; y: number }[] = [];
                if (drawTargets.length) {
                  ctx.save(); ctx.font = "700 10px ui-monospace, monospace"; ctx.textBaseline = "middle";
                  for (const t of drawTargets) {
                    const yk = p2y(t.price);
                    if (yk === null || yk < -14 || yk > H + 14) continue;
                    const beamCol = t.isHit ? "#fbbf24" : t.side === "short" ? "#00e5a8" : "#38bdf8";
                    ctx.setLineDash(t.isHit ? [3, 3] : [6, 4]);
                    ctx.strokeStyle = t.isHit ? "rgba(251, 191, 36, 0.42)" : beamCol;
                    ctx.lineWidth = t.isPinned ? 1.5 : 1.0;
                    ctx.beginPath(); ctx.moveTo(0, yk); ctx.lineTo(wallMaxX, yk); ctx.stroke(); ctx.setLineDash([]);
                    if (!t.isPinned) continue;
                    const tag = `PIN · ${t.label}`;
                    const tw = ctx.measureText(tag).width;
                    const tx = Math.max(12, wallMaxX - tw - 20);
                    usedBeamBoxes.push({ x0: tx, x1: tx + tw + 12, y: yk });
                    ctx.fillStyle = "rgba(6, 9, 19, 0.94)";
                    ctx.beginPath(); ctx.roundRect(tx, yk - 8.5, tw + 10, 17, 4); ctx.fill();
                    ctx.strokeStyle = beamCol; ctx.lineWidth = 1.0; ctx.stroke();
                    ctx.fillStyle = beamCol; ctx.textAlign = "left";
                    ctx.fillText(tag, tx + 5, yk + 0.5);
                  }
                  ctx.restore();
                }

                // 7. Deep Trades rendered in dedicated Top-Z primitive (`DeepTradesTopPrimitive`) so glowing spheres never hide behind candles/walls.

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
                    if (yk === null || yk < 8 || yk > H - 8) continue;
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
                    ctx.font = "700 9.5px ui-monospace, Menlo, Consolas, monospace";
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

                      // Vertical slot stepping so multiple icebergs never overlap each other or PIN lines!
                      let pillY = rawY;
                      for (let stepTry = 0; stepTry < 6; stepTry++) {
                        const hit = usedBeamBoxes.some((b) => !(tx + boxW + 4 < b.x0 || tx - 4 > b.x1) && Math.abs(b.y - pillY) < 19);
                        if (!hit) break;
                        const delta = (Math.floor(stepTry / 2) + 1) * 19;
                        pillY = stepTry % 2 === 0 ? rawY - delta : rawY + delta;
                      }
                      if (pillY < 10 || pillY > H - 10) continue;
                      usedBeamBoxes.push({ x0: tx, x1: tx + boxW, y: pillY });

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
              });
            },
          };
        },
      }];
    }
  }

  class DeepTradesTopPrimitive {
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
              if (!s.showDeepTrades || !self._chart || !self._series || !d?.candles?.length || !s.deepTrades.length) return;
              target.useMediaCoordinateSpace((scope: any) => {
                const ctx: CanvasRenderingContext2D = scope.context;
                const W: number = scope.mediaSize.width;
                const H: number = scope.mediaSize.height;
                const tsApi = self._chart.timeScale();
                const p2y = (p: number) => self._series.priceToCoordinate(p);
                const tfSec = Math.max(60, Number(d.barMinutes || 15) * 60);
                const vis = tsApi.getVisibleLogicalRange();
                const visCount = Math.max(6, vis ? vis.to - vis.from : 140);
                const barW = Math.max(3, tsApi.width() / visCount);
                const candles = d.candles;
                const lastC = candles[candles.length - 1];
                const lastCx = tsApi.timeToCoordinate(lastC.time);

                const dtRows = s.deepTrades
                  .filter((dt) => dt.sym === s.sym && dt.usd >= s.deepThreshUsd && (s.deepVenue === "all" || dt.venue === s.deepVenue))
                  .sort((a, b) => b.usd - a.usd)
                  .slice(0, 24)
                  .sort((a, b) => a.usd - b.usd); // medium -> mega so mega clusters glow on top

                if (!dtRows.length) return;
                const threshRef = Math.max(15000, s.deepThreshUsd || 25000);
                const placed: { x: number; y: number; r: number }[] = [];
                ctx.save();

                for (let idx = 0; idx < dtRows.length; idx++) {
                  const dt = dtRows[idx];
                  const tSec = dt.t / 1000;
                  const barTs = Math.floor(tSec / tfSec) * tfSec;
                  let cx: number | null = tsApi.timeToCoordinate(barTs);
                  if (cx === null && lastCx !== null) {
                    const barDelta = Math.max(-2, Math.min(3, (tSec - Number(lastC.time)) / tfSec));
                    cx = lastCx + barDelta * barW;
                  }
                  const cy = p2y(dt.price);
                  if (cx === null || cy === null || !Number.isFinite(cx) || !Number.isFinite(cy)) continue;

                  // Spread dense prints within the bar slightly & decluster horizontally so spheres remain readable
                  const intraFrac = Math.max(-0.45, Math.min(0.45, ((tSec - barTs) / tfSec) - 0.5));
                  cx += intraFrac * Math.min(22, Math.max(8, barW * 0.9));
                  if (cx < -36 || cx > W - 8 || cy < -36 || cy > H + 36) continue;

                  const magLog = Math.log10(Math.max(dt.usd / threshRef, 1));
                  const zVal = Number(dt.zScore ?? 2.4);
                  const zBoost = Math.max(0, Math.min(12, (zVal - 2.0) * 3.8));
                  const tierFloor = dt.instTier === "MEGA" ? 32 : dt.instTier === "WHALE" ? 22 : 15;
                  const rad = Math.max(tierFloor, Math.min(52, 16 + magLog * 18 + zBoost));

                  const nudges = [0, -28, 28, -54, 54, -80, 80];
                  let finalX = cx;
                  for (const nOff of nudges) {
                    const candX = cx + nOff;
                    if (candX < 18 || candX > W - 18) continue;
                    const overlaps = placed.some((p) => Math.hypot(p.x - candX, p.y - cy) < Math.min(22, (p.r + rad) * 0.42));
                    if (!overlaps) { finalX = candX; break; }
                  }
                  placed.push({ x: finalX, y: cy, r: rad });

                  const isBuy = dt.side === "buy";
                  const grad = ctx.createRadialGradient(
                    finalX - rad * 0.24,
                    cy - rad * 0.24,
                    Math.max(2, rad * 0.08),
                    finalX,
                    cy,
                    rad,
                  );
                  if (isBuy) {
                    grad.addColorStop(0.0, "rgba(0, 245, 212, 0.54)");
                    grad.addColorStop(0.55, "rgba(0, 216, 214, 0.28)");
                    grad.addColorStop(1.0, "rgba(0, 180, 216, 0.09)");
                  } else {
                    grad.addColorStop(0.0, "rgba(240, 56, 255, 0.54)");
                    grad.addColorStop(0.55, "rgba(224, 64, 251, 0.28)");
                    grad.addColorStop(1.0, "rgba(139, 61, 255, 0.09)");
                  }
                  ctx.fillStyle = grad;
                  ctx.beginPath();
                  ctx.arc(finalX, cy, rad, 0, Math.PI * 2);
                  ctx.fill();

                  const coreCol = isBuy ? "#00f5d4" : "#f038ff";
                  if (dt.tag === "ABSORBED") {
                    ctx.lineWidth = 2.2;
                    ctx.strokeStyle = "#fbbf24";
                    ctx.beginPath();
                    ctx.arc(finalX, cy, rad, 0, Math.PI * 2);
                    ctx.stroke();

                    ctx.save();
                    ctx.setLineDash([3, 3]);
                    ctx.lineWidth = 1.4;
                    ctx.strokeStyle = coreCol;
                    ctx.beginPath();
                    ctx.arc(finalX, cy, Math.max(8, rad * 0.72), 0, Math.PI * 2);
                    ctx.stroke();
                    ctx.restore();
                  } else {
                    ctx.lineWidth = dt.instTier === "MEGA" ? 2.2 : 1.6;
                    ctx.strokeStyle = coreCol;
                    ctx.beginPath();
                    ctx.arc(finalX, cy, rad, 0, Math.PI * 2);
                    ctx.stroke();

                    if ((dt.ticksCount ?? 1) >= 2) {
                      ctx.lineWidth = 1.0;
                      ctx.strokeStyle = isBuy ? "rgba(0, 245, 212, 0.48)" : "rgba(240, 56, 255, 0.48)";
                      ctx.beginPath();
                      ctx.arc(finalX, cy, rad + 3.5, 0, Math.PI * 2);
                      ctx.stroke();
                    }
                  }

                  if (rad >= 18) {
                    ctx.textAlign = "center";
                    ctx.textBaseline = "middle";
                    ctx.fillStyle = "rgba(248, 252, 255, 0.98)";
                    ctx.font = rad >= 30
                      ? "800 11px ui-monospace, Menlo, Consolas, monospace"
                      : "700 9.5px ui-monospace, Menlo, Consolas, monospace";
                    const usdLabel = fmtUsd(dt.usd);
                    if (rad >= 26 && (zVal > 0 || (dt.ticksCount ?? 1) > 1)) {
                      ctx.fillText(usdLabel, finalX, cy - 5);
                      ctx.fillStyle = dt.tag === "ABSORBED" ? "#fde68a" : (isBuy ? "#a5f3fc" : "#f5d0fe");
                      ctx.font = "700 8.5px ui-monospace, Menlo, Consolas, monospace";
                      const metaTxt = `${dt.tag === "ABSORBED" ? "ABS" : `Z${zVal.toFixed(1)}`}${(dt.ticksCount ?? 1) > 1 ? `·${dt.ticksCount}t` : ""}`;
                      ctx.fillText(metaTxt, finalX, cy + 6.5);
                    } else {
                      ctx.fillText(usdLabel, finalX, cy);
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

  candleSeries.attachPrimitive(new DeepChartsOverlayPrimitive());
  candleSeries.attachPrimitive(new DeepTradesTopPrimitive());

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
    const showLiqs = s.subMode === "all" || s.subMode === "liqs";
    const showOi = s.subMode === "oicvd";
    const showWt = s.subMode === "all" || s.subMode === "wt";
    sweptLongSeries.setData(showLiqs ? d.candles.map((c: any) => ({ time: c.time, value: c.synthLongLiqUsd ?? c.sweptLongUsd ?? 0, color: "#00e5a8" })) : []);
    sweptShortSeries.setData(showLiqs ? d.candles.map((c: any) => ({ time: c.time, value: -(c.synthShortLiqUsd ?? c.sweptShortUsd ?? 0), color: "#fb923c" })) : []);
    doiSeries.setData(showOi ? d.candles.map((c: any) => ({
      time: c.time, value: c.doiUsd, color: c.isBirth ? "#fbbf24" : c.doiUsd >= 0 ? "rgba(56,189,248,0.45)" : "rgba(148,163,184,0.28)",
    })) : []);
    cvdSeries.setData(showOi ? d.candles.map((c: any) => ({ time: c.time, value: c.cvd })) : []);
    wtHistSeries.setData(showWt ? d.candles.map((c: any) => {
      const h = Number(c.wtHist ?? 0);
      return { time: c.time, value: h, color: h >= 0 ? "rgba(0, 229, 168, 0.72)" : "rgba(255, 59, 107, 0.72)" };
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
    const addLine = (px: number, color: string, style: number, title: string) => {
      if (!inBand(px)) return;
      enginePriceLines.push(candleSeries.createPriceLine({ price: px, color, lineWidth: 1, lineStyle: style, axisLabelVisible: true, title }));
    };

    if (le?.ok) {
      const symKey = `${s.sym}USDT`;
      const mt5Sym = le.core_universe?.[symKey]?.mt5 || "";
      for (const p of le.open_positions || []) {
        if (p.symbol !== mt5Sym) continue;
        addLine(Number(p.entry), "#22d3ee", 0, `LIVE ${p.side.toUpperCase()} ${p.volume}`);
        if (p.sl) addLine(Number(p.sl), "#ff3b6b", 2, "TRAIL SL");
        if (p.tp) addLine(Number(p.tp), "#00e5a8", 2, "3.0R TP");
      }
      for (const o of le.pending_orders || []) {
        if (o.symbol !== mt5Sym) continue;
        addLine(Number(o.entry), "#38bdf8", 1, `LIM ${o.side.toUpperCase()} ${o.volume}`);
        if (o.sl) addLine(Number(o.sl), "#fb7185", 2, "LIM SL");
        if (o.tp) addLine(Number(o.tp), "#00e5a8", 2, "LIM TP");
      }
      const setups = (le.active_setups || []).filter((st: any) => st.sym === symKey && (st.status === "READY_SETUP" || st.status === "SHADOW_OBSERVE") && st.ml_pass === true);
      const tfMatch = setups.find((st: any) => String(st.tf || "").toLowerCase() === s.tf.toLowerCase()) || setups[0];
      if (tfMatch && !(le.open_positions || []).some((p: any) => p.symbol === mt5Sym) && !(le.pending_orders || []).some((o: any) => o.symbol === mt5Sym)) {
        const tag = `${tfMatch.setup_type || "WALL"}·${tfMatch.tf || "4H"}`;
        addLine(Number(tfMatch.entry), "#2dd4bf", 2, `ML ${String(tfMatch.side || "").toUpperCase()} ${tag}`);
        addLine(Number(tfMatch.sl), "#ff3b6b", 3, `SL (${tag})`);
        addLine(Number(tfMatch.tp), "#00e5a8", 3, `${Number(tfMatch.r_mult || 3)}R TP`);
      }
    }

    const seenKeys = new Set<string>();
    for (const hl of s.highlightedLevels) {
      seenKeys.add(hl.key);
      const isHit = Boolean(s.hitLevels[hl.key]);
      const col = isHit ? "#fbbf24" : hl.side === "short" ? "#00e5a8" : "#22d3ee";
      enginePriceLines.push(candleSeries.createPriceLine({ price: hl.price, color: col, lineWidth: 2, lineStyle: isHit ? 0 : 2, axisLabelVisible: true, title: `${isHit ? "HIT" : "PIN"} ${hl.label}` }));
    }
    for (const [k, hit] of Object.entries(s.hitLevels)) {
      if (seenKeys.has(k) || hit.sym !== s.sym) continue;
      enginePriceLines.push(candleSeries.createPriceLine({ price: hit.price, color: "#fbbf24", lineWidth: 2, lineStyle: 0, axisLabelVisible: true, title: `HIT ${hit.label}` }));
    }

    // Live Options GEX Levels (Flip, P1 Call Wall, N1/Abs GEX, N2, 1D +-Move, Max Pain)
    if (s.showGex && s.gexData?.available && Array.isArray(s.gexData.levels)) {
      for (const gl of s.gexData.levels) {
        if (!(gl.price > 0) || !inBand(gl.price)) continue;
        const lStyle = gl.style === "solid" ? 0 : gl.style === "dashed" ? 2 : 3;
        enginePriceLines.push(candleSeries.createPriceLine({
          price: gl.price,
          color: gl.color || "#38bdf8",
          lineWidth: gl.key === "FLIP" || gl.key === "N1" || gl.key === "P1" ? 2 : 1,
          lineStyle: lStyle,
          axisLabelVisible: true,
          title: gl.label,
        }));
      }
    }
  }

  function updateChartMarkers() {
    const s = useTerminalStore.getState();
    const d = s.data;
    if (!d) return;
    const markers: any[] = [];
    const vis = mainChart.timeScale().getVisibleLogicalRange();
    const visCount = vis ? vis.to - vis.from : 60;
    const enabled = new Set(s.enabledSigTypes);
    if (s.showSignals && s.sigData?.signals && visCount > 135) {
      for (const sig of s.sigData.signals as FpSignal[]) {
        if (!enabled.has(sig.t)) continue;
        const isBuy = sig.side === "buy";
        markers.push({
          time: sig.ts, position: isBuy ? "belowBar" : "aboveBar",
          color: sig.t === "fin" ? (isBuy ? "#22d3ee" : "#a855f7") : "#38bdf8",
          shape: sig.t === "fin" ? "circle" : isBuy ? "arrowUp" : "arrowDown",
          text: sig.t === "fin" ? (isBuy ? "0xB" : "0xT") : sig.short,
        });
      }
    }
    if (s.showSignals && s.liveEngine?.closed_signals && d.candles?.length) {
      const symKey = `${s.sym}USDT`;
      const cTimes = d.candles.map((c: any) => Number(c.time));
      const minT = cTimes[0], maxT = cTimes[cTimes.length - 1];
      const tfSecChart = Math.max(60, Number(d.barMinutes || 15) * 60);
      for (const ms of s.liveEngine.closed_signals) {
        if (ms.sym !== symKey || ms.ml_pass === false) continue;
        const rawT = Number(ms.bar_ts || ms.ts || 0);
        if (rawT < minT || rawT > maxT + tfSecChart) continue;
        let snapT = cTimes[cTimes.length - 1];
        for (let k = cTimes.length - 1; k >= 0; k--) { if (cTimes[k] <= rawT) { snapT = cTimes[k]; break; } }
        const isLong = String(ms.side || "").toLowerCase() === "long";
        markers.push({
          time: snapT, position: isLong ? "belowBar" : "aboveBar",
          color: isLong ? "#00e5a8" : "#fbbf24", shape: isLong ? "arrowUp" : "arrowDown",
          text: `${ms.setup_type ? String(ms.setup_type).slice(0, 4) : "ML"} ${ms.tf || "4H"} ${isLong ? "L" : "S"}`,
        });
      }
    }
    markers.sort((a, b) => a.time - b.time);
    candleSeries.setMarkers(markers.slice(-160));
  }

  function applyVisibilityFlags() {
    const s = useTerminalStore.getState();
    const hideCandles = s.chartType !== "candles";
    const isNeon = s.heatPalette === "neon";
    const bullCol = isNeon ? "#00FF66" : "#00e5a8";
    const bearCol = isNeon ? "#8B3DFF" : "#ff3b6b";
    candleSeries.applyOptions({
      visible: true,
      upColor: hideCandles ? "rgba(0,0,0,0)" : bullCol,
      downColor: hideCandles ? "rgba(0,0,0,0)" : bearCol,
      wickUpColor: hideCandles ? "rgba(0,0,0,0)" : bullCol,
      wickDownColor: hideCandles ? "rgba(0,0,0,0)" : bearCol,
    });
    ema89Series.applyOptions({ visible: s.showEmaRibbon });
    ema233Series.applyOptions({ visible: s.showEmaRibbon });
    vwapSeries.applyOptions({ visible: s.showVwap });
    vwapUpperSeries.applyOptions({ visible: s.showVwap });
    vwapLowerSeries.applyOptions({ visible: s.showVwap });
    if (s.data) applySubPaneData(s.data);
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
      const hideCandles = s.chartType !== "candles";
      const isNeon = s.heatPalette === "neon";
      const bullCol = isNeon ? "#00FF66" : "#00e5a8";
      const bearCol = isNeon ? "#8B3DFF" : "#ff3b6b";
      candleSeries.applyOptions({
        visible: true,
        upColor: hideCandles ? "rgba(0,0,0,0)" : bullCol,
        downColor: hideCandles ? "rgba(0,0,0,0)" : bearCol,
        wickUpColor: hideCandles ? "rgba(0,0,0,0)" : bullCol,
        wickDownColor: hideCandles ? "rgba(0,0,0,0)" : bearCol,
        priceFormat: { type: "price", precision: d.lastPrice >= 1000 ? 1 : d.lastPrice >= 20 ? 2 : 4, minMove: d.lastPrice >= 1000 ? 0.1 : 0.01 },
      });
      candleSeries.setData(d.candles.map((c: any) => ({ time: c.time, open: c.open, high: c.high, low: c.low, close: c.close })));
      const e89 = calcEmaSeries(d.candles, 89);
      const e233 = calcEmaSeries(d.candles, 233);
      const vw = calcSessionVwapBands(d.candles);
      ema89Series.setData(e89);
      ema233Series.setData(e233);
      vwapSeries.setData(vw.vwap);
      vwapUpperSeries.setData(vw.upper1);
      vwapLowerSeries.setData(vw.lower1);
      useTerminalStore.setState({
        lastEma89: e89.length ? e89[e89.length - 1].value : null,
        lastEma233: e233.length ? e233[e233.length - 1].value : null,
      });
      applyVisibilityFlags();
      if (fit) {
        if (s.chartType !== "candles" && d.candles.length > 20) {
          mainChart.timeScale().setVisibleLogicalRange({ from: Math.max(0, d.candles.length - 14), to: d.candles.length + 2 });
          resetAllScales(false);
        } else {
          resetAllScales(true);
        }
      } else if (prevRange) {
        mainChart.timeScale().setVisibleLogicalRange(prevRange);
      }
      updateChartMarkers();
      renderEnginePriceLines();
      mainChart.applyOptions({});
    },
    onLiveCandle: (c) => {
      if (!useTerminalStore.getState().data?.candles?.length) return;
      candleSeries.update(c);
    },
    onEngineOrPinChanged: () => { updateChartMarkers(); renderEnginePriceLines(); mainChart.applyOptions({}); },
    onRedrawOverlay: () => { mainChart.applyOptions({}); },
  });

  // Subscribe to relevant Zustand store state updates to trigger fast chart repaints
  const unsub = useTerminalStore.subscribe((st, prev) => {
    if (st.sym !== prev.sym || (st.data === null && prev.data !== null)) {
      colHeatMap.clear();
      tsToIdx.clear();
      candleSeries.setData([]);
      ema89Series.setData([]);
      ema233Series.setData([]);
      vwapSeries.setData([]);
      vwapUpperSeries.setData([]);
      vwapLowerSeries.setData([]);
      candleSeries.setMarkers([]);
      while (enginePriceLines.length) {
        try { candleSeries.removePriceLine(enginePriceLines.pop()); } catch {}
      }
      mainChart.applyOptions({});
      return;
    }

    const flagsChanged =
      st.chartType !== prev.chartType ||
      st.showEmaRibbon !== prev.showEmaRibbon ||
      st.showVwap !== prev.showVwap ||
      st.subMode !== prev.subMode;
    if (flagsChanged) applyVisibilityFlags();

    if (st.heatPalette !== prev.heatPalette) {
      const isNeon = st.heatPalette === "neon";
      const bgCol = isNeon ? "#000000" : "#060913";
      const grCol = isNeon ? "rgba(81, 47, 235, 0.08)" : "rgba(56, 189, 248, 0.04)";
      const bdCol = isNeon ? "rgba(81, 47, 235, 0.24)" : "rgba(56, 189, 248, 0.14)";
      const themeOpt = {
        layout: { background: { color: bgCol }, textColor: isNeon ? "#cbd5e1" : "#9db0d1" },
        grid: { vertLines: { color: grCol }, horzLines: { color: grCol } },
        timeScale: { borderColor: bdCol },
        rightPriceScale: { borderColor: bdCol },
      };
      mainChart.applyOptions(themeOpt);
      subChart.applyOptions(themeOpt);
      wtChart.applyOptions(themeOpt);
      candleSeries.applyOptions({
        upColor: isNeon ? "#00FF66" : "#00e5a8",
        downColor: isNeon ? "#8B3DFF" : "#ff3b6b",
        wickUpColor: isNeon ? "#00FF66" : "#00e5a8",
        wickDownColor: isNeon ? "#8B3DFF" : "#ff3b6b",
      });
    }

    if (
      flagsChanged ||
      st.lens !== prev.lens ||
      st.sensitivity !== prev.sensitivity ||
      st.heatPalette !== prev.heatPalette ||
      st.showProfile !== prev.showProfile ||
      st.showKeyLevels !== prev.showKeyLevels ||
      st.showSignals !== prev.showSignals ||
      st.showIcebergs !== prev.showIcebergs ||
      st.iceEvents !== prev.iceEvents ||
      st.showDeepTrades !== prev.showDeepTrades ||
      st.deepTrades !== prev.deepTrades ||
      st.deepThreshUsd !== prev.deepThreshUsd ||
      st.deepVenue !== prev.deepVenue ||
      st.showGex !== prev.showGex ||
      st.gexData !== prev.gexData ||
      st.enabledSigTypes !== prev.enabledSigTypes ||
      st.highlightedLevels !== prev.highlightedLevels ||
      st.selectedWallIdx !== prev.selectedWallIdx ||
      st.replayBarIdx !== prev.replayBarIdx
    ) {
      updateChartMarkers();
      renderEnginePriceLines();
      mainChart.applyOptions({});
    }
  });

  // Time-scale synchronization + Footprint backfill on pan
  mainChart.timeScale().subscribeVisibleLogicalRangeChange((r: any) => {
    const s = useTerminalStore.getState();
    if (r && s.data) {
      const showExpand = r.from < -5 && s.win !== "all";
      if (showExpand !== s.leftEdgePrompt) useTerminalStore.setState({ leftEdgePrompt: showExpand });
    }
    if ((s.chartType === "footprint" || s.chartType === "fp_liq") && r && s.data?.candles?.length) {
      if (!fpPanTimer) {
        fpPanTimer = window.setTimeout(() => {
          fpPanTimer = 0;
          maybeFetchVisibleFootprint(r);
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

  mainChart.subscribeCrosshairMove((param: any) => {
    const s = useTerminalStore.getState();
    const d = s.data;
    if (!d || !param.point) { onHoverWall({ wall: null, x: 0, y: 0 }); onCrosshairHud(null); return; }
    const price = candleSeries.coordinateToPrice(param.point.y);
    const time = param.time;
    if (price === null || !Number.isFinite(price)) return;

    let near: WallRow | null = null;
    if (s.chartType === "candles" && d.walls) {
      let minD = d.priceStep * 2.2;
      for (const w of d.walls as WallRow[]) {
        const dist = Math.abs(w.price - price);
        if (dist < minD && (!time || (time >= w.start_ts && time <= (w.hit_ts ?? 9e12)))) { minD = dist; near = w; }
      }
    }
    onHoverWall({ wall: near, x: param.point.x, y: param.point.y });

    let ohlcHtml: string | undefined;
    let subLiqText: string | undefined;
    if (time) {
      const bar = param.seriesData?.get(candleSeries) || d.candles.find((c: any) => c.time === time);
      if (bar && bar.open !== undefined) {
        const chg = ((bar.close - bar.open) / Math.max(bar.open, 1e-12)) * 100;
        const amp = ((bar.high - bar.low) / Math.max(bar.low, 1e-12)) * 100;
        const col = chg >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]";
        const fpB = s.fpData?.bars?.[String(time)];
        const fpTxt = fpB ? ` · POC ${fmtPx(fpB.poc)} · Δ ${fmtQtyCompact(fpB.delta)}` : "";
        ohlcHtml = `O ${fmtPx(bar.open)} H ${fmtPx(bar.high)} L ${fmtPx(bar.low)} C <span class="${col}">${fmtPx(bar.close)} (${chg >= 0 ? "+" : ""}${chg.toFixed(2)}%)</span> · Amp ${amp.toFixed(2)}%${fpTxt}`;
      }
      const dbar = d.candles.find((c: any) => c.time === time);
      if (dbar) {
        subLiqText = `Long ${fmtUsd(Number(dbar.synthLongLiqUsd ?? dbar.sweptLongUsd ?? 0))} · Short ${fmtUsd(Number(dbar.synthShortLiqUsd ?? dbar.sweptShortUsd ?? 0))}`;
      }
    }
    onCrosshairHud({ ohlcHtml, subLiqText });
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
      if (fpB) {
        const rows = [...fpB.rows].reverse().map(([px, b, a]) => ({ price: px, bid: b, ask: a, delta: a - b, total: a + b }));
        useTerminalStore.setState({ ladderView: { modeLbl: "SNAPSHOT", subtitle: `${dtStr} UTC Candle`, finNote: null, rows } });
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
    redraw: () => mainChart.applyOptions({}),
    destroy: () => {
      unsub();
      ro.disconnect();
      registerChartHooks(null);
      try { mainChart.remove(); subChart.remove(); wtChart.remove(); } catch {}
    },
  };
}

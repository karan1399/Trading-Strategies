const SYMBOLS = [
    "BTC", "ETH", "SOL", "XAU",
];
const SIG_COLORS = {
    fin: { badge: "bg-violet-500/20 text-violet-300 ring-1 ring-violet-400/40", marker: "#c084fc", label: "FIN 0x" },
    trap: { badge: "bg-amber-500/20 text-amber-300 ring-1 ring-amber-400/40", marker: "#fbbf24", label: "TRAP" },
    abs: { badge: "bg-emerald-500/20 text-emerald-300 ring-1 ring-emerald-400/40", marker: "#34d399", label: "ABS" },
    exh: { badge: "bg-sky-500/20 text-sky-300 ring-1 ring-sky-400/40", marker: "#38bdf8", label: "EXH" },
    div: { badge: "bg-indigo-500/20 text-indigo-300 ring-1 ring-indigo-400/40", marker: "#818cf8", label: "DIV" },
    sdiv: { badge: "bg-fuchsia-500/20 text-fuchsia-300 ring-1 ring-fuchsia-400/40", marker: "#e879f9", label: "SDIV" },
};
const state = {
    sym: "SOL",
    tf: "15m",
    win: "7d",
    model: 1,
    mode: "coin",
    lens: "walls",
    sensitivity: "med",
    chartType: "candles",
    zenMode: false,
    drawerOpen: false,
    drawerTall: false,
    studioTab: "signals",
    showProfile: true,
    showKeyLevels: true,
    showSignals: true,
    showEmaRibbon: true,
    showFpDrawer: true,
    lastEma89: null,
    lastEma233: null,
    subMode: "all",
    filter: "all",
    sigFilter: "all",
    enabledSigTypes: new Set(["fin", "trap", "abs", "exh", "div", "sdiv"]),
    page: 0,
    pageSize: 50,
    data: null,
    conf: null,
    sigData: null,
    liveEngine: null,
    liveTradeModeFilter: "ALL",
    fpData: null,
    livePrice: null,
    liveStats: null,
    lastFundingRatePct: null,
    nextFundingMs: 0,
    selectedWallIdx: -1,
    selectedSigIdx: -1,
    selectedConfKey: null,
    activeTierTf: null,
    highlightedLevels: [],
    hitLevelsMap: new Map(),
    replayBarIdx: -1,
    colHeatMap: new Map(),
    tsToIdx: new Map(),
    forcePrints: [],
    liveBarTs: 0,
    liveLadderMap: new Map(),
    liveFpTick: 0.05,
    liveNetDeltaBase: 0,
    wsTickTimer: 0,
    chartSeq: 0,
    fpPanTimer: 0,
    lastFpSpanKey: "",
};
let chartAbort = null;
let sigAbort = null;
let fpAbort = null;
let confAbort = null;
function fmtUsd(v) {
    if (!Number.isFinite(v))
        return "$0";
    const a = Math.abs(v);
    if (a >= 1e9)
        return "$" + (v / 1e9).toFixed(2) + "B";
    if (a >= 1e6)
        return "$" + (v / 1e6).toFixed(2) + "M";
    if (a >= 1e3)
        return "$" + (v / 1e3).toFixed(1) + "K";
    return "$" + v.toFixed(0);
}
function fmtPx(p, step) {
    if (p === null || p === undefined || !Number.isFinite(p))
        return "--";
    if (p >= 1000)
        return p.toFixed(1);
    if (p >= 50)
        return p.toFixed(2);
    if (p >= 1)
        return p.toFixed(3);
    return p.toFixed(5);
}
function fmtQtyCompact(v) {
    const a = Math.abs(v);
    if (a === 0)
        return "0";
    if (a >= 1e6)
        return (v / 1e6).toFixed(1) + "M";
    if (a >= 1e3)
        return (v / 1e3).toFixed(1) + "K";
    if (a >= 10)
        return v.toFixed(0);
    if (a >= 1)
        return v.toFixed(1);
    return v.toFixed(2);
}
function fmtFpCell(v, tight) {
    const a = Math.abs(v);
    if (a === 0)
        return "0";
    if (tight && a >= 1e4 && a < 1e6)
        return Math.round(v / 1e3) + "K";
    return fmtQtyCompact(v);
}
function roundThrUi(val) {
    if (!(val > 0))
        return 1;
    const t = Math.pow(10, Math.floor(Math.log10(val)));
    const s = val / t;
    const m = s <= 1 ? 1 : s <= 2 ? 2 : s <= 2.5 ? 2.5 : s <= 5 ? 5 : 10;
    return Number((m * t).toPrecision(8));
}
function calcEmaSeries(candles, span) {
    if (!candles?.length)
        return [];
    const a = 2 / (span + 1);
    let prev = Number(candles[0].close);
    const out = [{ time: candles[0].time, value: prev }];
    for (let i = 1; i < candles.length; i++) {
        prev = a * Number(candles[i].close) + (1 - a) * prev;
        out.push({ time: candles[i].time, value: prev });
    }
    return out;
}
function bidHeatFill(t) {
    const c = Math.max(0, Math.min(1, t));
    const r = Math.round(44 + c * 178);
    const g = Math.round(18 + c * 74);
    const b = Math.round(16 + c * 8);
    return `rgba(${r},${g},${b},${(0.45 + c * 0.45).toFixed(2)})`;
}
function askHeatFill(t) {
    const c = Math.max(0, Math.min(1, t));
    const r = Math.round(11 + c * 16);
    const g = Math.round(42 + c * 144);
    const b = Math.round(22 + c * 62);
    return `rgba(${r},${g},${b},${(0.45 + c * 0.45).toFixed(2)})`;
}
function thermalRgba(t, alpha) {
    const c = Math.max(0, Math.min(1, t));
    let r, g, b;
    if (c < 0.35) {
        const k = c / 0.35;
        r = 45 + k * 75;
        g = 16 + k * 14;
        b = 72 + k * 48;
    }
    else if (c < 0.70) {
        const k = (c - 0.35) / 0.35;
        r = 120 + k * 105;
        g = 30 + k * 78;
        b = 120 - k * 48;
    }
    else {
        const k = (c - 0.70) / 0.30;
        r = 225 + k * 25;
        g = 108 + k * 130;
        b = 72 + k * 124;
    }
    return `rgba(${Math.round(r)},${Math.round(g)},${Math.round(b)},${alpha})`;
}
// =========================================================================
// Initialize Lightweight Charts + Auto-Resetting Y-Axis + ResizeObserver
// =========================================================================
const mainEl = document.getElementById("mainChart");
const subEl = document.getElementById("subChart");
const wtEl = document.getElementById("wtChart");
const mainChart = LightweightCharts.createChart(mainEl, {
    layout: { background: { color: "#0b0c0e" }, textColor: "#a3a3ad", fontSize: 11, attributionLogo: false },
    grid: { vertLines: { color: "rgba(255,255,255,0.028)" }, horzLines: { color: "rgba(255,255,255,0.028)" } },
    crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
    timeScale: { timeVisible: true, secondsVisible: false, borderColor: "rgba(255,255,255,0.10)", rightOffset: 20 },
    rightPriceScale: {
        visible: true,
        autoScale: true,
        minimumWidth: 82,
        borderColor: "rgba(255,255,255,0.10)",
        entireTextOnly: true,
        alignLabels: true,
        scaleMargins: { top: 0.14, bottom: 0.08 },
    },
});
const subChart = LightweightCharts.createChart(subEl, {
    layout: { background: { color: "#0b0c0e" }, textColor: "#a3a3ad", fontSize: 10, attributionLogo: false },
    grid: { vertLines: { color: "rgba(255,255,255,0.025)" }, horzLines: { color: "rgba(255,255,255,0.025)" } },
    timeScale: { timeVisible: true, secondsVisible: false, borderColor: "rgba(255,255,255,0.10)", rightOffset: 20 },
    rightPriceScale: { visible: true, autoScale: true, minimumWidth: 82, borderColor: "rgba(255,255,255,0.10)", entireTextOnly: true },
    leftPriceScale: { visible: false, autoScale: true, minimumWidth: 64, borderColor: "rgba(255,255,255,0.10)" },
});
const wtChart = LightweightCharts.createChart(wtEl, {
    layout: { background: { color: "#0b0c0e" }, textColor: "#a3a3ad", fontSize: 10, attributionLogo: false },
    grid: { vertLines: { color: "rgba(255,255,255,0.025)" }, horzLines: { color: "rgba(255,255,255,0.025)" } },
    timeScale: { timeVisible: true, secondsVisible: false, borderColor: "rgba(255,255,255,0.10)", rightOffset: 20 },
    rightPriceScale: { visible: true, autoScale: true, minimumWidth: 82, borderColor: "rgba(255,255,255,0.10)", entireTextOnly: true, scaleMargins: { top: 0.28, bottom: 0.14 } },
    leftPriceScale: { visible: false },
});
const candleSeries = mainChart.addCandlestickSeries({
    upColor: "#22b07d",
    downColor: "#e5484d",
    borderVisible: false,
    wickUpColor: "#22b07d",
    wickDownColor: "#e5484d",
});
const ema89Series = mainChart.addLineSeries({
    color: "rgba(56, 189, 248, 0.78)",
    lineWidth: 1,
    priceLineVisible: false,
    lastValueVisible: false,
    crosshairMarkerVisible: false,
});
const ema233Series = mainChart.addLineSeries({
    color: "rgba(34, 176, 125, 0.85)",
    lineWidth: 1,
    priceLineVisible: false,
    lastValueVisible: false,
    crosshairMarkerVisible: false,
});
const sweptLongSeries = subChart.addHistogramSeries({ color: "#22b07d", priceFormat: { type: "volume" }, priceScaleId: "liq", lastValueVisible: false, priceLineVisible: false });
const sweptShortSeries = subChart.addHistogramSeries({ color: "#ea580c", priceFormat: { type: "volume" }, priceScaleId: "liq", lastValueVisible: false, priceLineVisible: false });
subChart.priceScale("liq").applyOptions({ visible: true, autoScale: true, scaleMargins: { top: 0.24, bottom: 0.12 } });
const doiSeries = subChart.addHistogramSeries({ priceFormat: { type: "volume" }, priceScaleId: "right", lastValueVisible: false, priceLineVisible: false });
const cvdSeries = subChart.addLineSeries({ color: "#38bdf8", lineWidth: 1.5, priceFormat: { type: "volume" }, priceScaleId: "left", lastValueVisible: false, priceLineVisible: false });
const wtHistSeries = wtChart.addHistogramSeries({ priceScaleId: "right", lastValueVisible: false, priceLineVisible: false, title: "WT1-WT2" });
const wt1Series = wtChart.addLineSeries({ color: "#2962ff", lineWidth: 1.5, priceScaleId: "right", lastValueVisible: false, priceLineVisible: false });
const wt2Series = wtChart.addLineSeries({ color: "#ef5350", lineWidth: 1.3, priceScaleId: "right", lastValueVisible: false, priceLineVisible: false });
wtChart.priceScale("right").applyOptions({ autoScale: true, scaleMargins: { top: 0.28, bottom: 0.14 } });
wt1Series.createPriceLine({ price: 53, color: "rgba(148,163,184,0.35)", lineWidth: 1, lineStyle: 2, axisLabelVisible: false, title: "+53" });
wt1Series.createPriceLine({ price: -53, color: "rgba(148,163,184,0.35)", lineWidth: 1, lineStyle: 2, axisLabelVisible: false, title: "-53" });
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
const roMain = new ResizeObserver(() => {
    if (mainEl.clientWidth > 0 && mainEl.clientHeight > 0) {
        mainChart.resize(mainEl.clientWidth, mainEl.clientHeight);
    }
});
const roSub = new ResizeObserver(() => {
    if (subEl.clientWidth > 0 && subEl.clientHeight > 0 && state.subMode !== "off" && state.subMode !== "wt") {
        subChart.resize(subEl.clientWidth, subEl.clientHeight);
    }
});
const roWt = new ResizeObserver(() => {
    if (wtEl.clientWidth > 0 && wtEl.clientHeight > 0 && (state.subMode === "all" || state.subMode === "wt")) {
        wtChart.resize(wtEl.clientWidth, wtEl.clientHeight);
    }
});
roMain.observe(mainEl);
roSub.observe(subEl);
roWt.observe(wtEl);
let syncing = false;
mainChart.timeScale().subscribeVisibleLogicalRangeChange((r) => {
    const promptEl = document.getElementById("leftEdgePrompt");
    if (promptEl && r && state.data) {
        const showExpand = r.from < -5 && state.win !== "all";
        promptEl.classList.toggle("hidden", !showExpand);
        promptEl.classList.toggle("flex", showExpand);
    }
    if ((state.chartType === "footprint" || state.chartType === "fp_liq") && r && state.data?.candles?.length) {
        if (!state.fpPanTimer) {
            state.fpPanTimer = window.setTimeout(() => {
                state.fpPanTimer = 0;
                maybeFetchVisibleFootprint(r);
            }, 280);
        }
    }
    if (syncing || !r)
        return;
    syncing = true;
    subChart.timeScale().setVisibleLogicalRange(r);
    wtChart.timeScale().setVisibleLogicalRange(r);
    syncing = false;
});
subChart.timeScale().subscribeVisibleLogicalRangeChange((r) => {
    if (syncing || !r)
        return;
    syncing = true;
    mainChart.timeScale().setVisibleLogicalRange(r);
    wtChart.timeScale().setVisibleLogicalRange(r);
    syncing = false;
});
wtChart.timeScale().subscribeVisibleLogicalRangeChange((r) => {
    if (syncing || !r)
        return;
    syncing = true;
    mainChart.timeScale().setVisibleLogicalRange(r);
    subChart.timeScale().setVisibleLogicalRange(r);
    syncing = false;
});
function maybeFetchVisibleFootprint(r) {
    const d = state.data;
    if (!d || !d.candles.length)
        return;
    const i0 = Math.max(0, Math.floor(r.from));
    const i1 = Math.min(d.candles.length - 1, Math.ceil(r.to));
    if (i1 <= i0 || (i1 - i0) > 220)
        return;
    const sTs = d.candles[i0].time;
    const eTs = d.candles[i1].time;
    const spanKey = `${state.sym}|${state.tf}|${sTs}|${eTs}`;
    if (spanKey === state.lastFpSpanKey)
        return;
    // Check if visible bars are already mostly in state.fpData
    let missing = 0;
    for (let i = i0; i <= i1; i++) {
        if (!state.fpData?.bars?.[String(d.candles[i].time)])
            missing++;
    }
    if (missing > 6) {
        state.lastFpSpanKey = spanKey;
        loadFootprintBars(sTs, eTs);
    }
}
// =========================================================================
// Unified Canvas2D Overlay (Liq Heatmap + Walls + Real-Time Footprint Cells + Profile)
// =========================================================================
class LegendOverlayPrimitive {
    _chart = null;
    _series = null;
    attached({ chart, series }) {
        this._chart = chart;
        this._series = series;
    }
    paneViews() {
        const self = this;
        return [{
                zOrder() { return state.chartType === "candles" ? "bottom" : "normal"; },
                renderer() {
                    return {
                        draw(target) {
                            const d = state.data;
                            if (!self._chart || !self._series || !d || !d.candles.length)
                                return;
                            target.useMediaCoordinateSpace((scope) => {
                                const ctx = scope.context;
                                const W = scope.mediaSize.width;
                                const H = scope.mediaSize.height;
                                const tsApi = self._chart.timeScale();
                                const p2y = (p) => self._series.priceToCoordinate(p);
                                const step = d.priceStep;
                                const vis = tsApi.getVisibleLogicalRange();
                                const visCount = Math.max(6, (vis ? vis.to - vis.from : 140));
                                const barW = Math.max(2, tsApi.width() / visCount);
                                const showHeat = state.chartType === "candles" && state.lens !== "walls";
                                const showWalls = (state.chartType === "candles" && state.lens !== "heat") || state.chartType === "fp_liq";
                                const showFootprint = state.chartType === "footprint" || state.chartType === "fp_liq";
                                // 1. 2D Thermal Heatmap Backdrop
                                if (showHeat && d.heatCells && d.heatCells.length) {
                                    const baseAlpha = state.lens === "both" ? 0.44 : 0.85;
                                    const candles = d.candles;
                                    const yArr = d.yPrices;
                                    const firstY = p2y(yArr[0]), secondY = p2y(yArr[1] ?? yArr[0] + step);
                                    const cellH = Math.max(1.8, Math.abs((firstY ?? 0) - (secondY ?? 0)) + (state.lens === "bands" ? 1.6 : 0.5));
                                    const xs = candles.map((c) => tsApi.timeToCoordinate(c.time));
                                    ctx.save();
                                    for (let k = 0; k < d.heatCells.length; k++) {
                                        const [ci, ri, t] = d.heatCells[k];
                                        const cx = xs[ci];
                                        if (cx === null || cx < -barW || cx > W + barW)
                                            continue;
                                        const yt = p2y(yArr[ri] + step);
                                        if (yt === null || yt < -20 || yt > H + 20)
                                            continue;
                                        ctx.fillStyle = thermalRgba(t, baseAlpha * Math.min(1, 0.38 + 0.78 * t));
                                        ctx.fillRect(cx - barW * 0.52, yt, barW * 1.06, cellH);
                                    }
                                    ctx.restore();
                                }
                                // 1b. Historical Point-in-Time Replay Vertical Line
                                if (state.replayBarIdx >= 0 && d.candles[state.replayBarIdx]) {
                                    const rx = tsApi.timeToCoordinate(d.candles[state.replayBarIdx].time);
                                    if (rx !== null && rx >= 0 && rx <= W) {
                                        ctx.save();
                                        ctx.setLineDash([4, 3]);
                                        ctx.strokeStyle = "#38bdf8";
                                        ctx.lineWidth = 1.5;
                                        ctx.beginPath();
                                        ctx.moveTo(rx, 0);
                                        ctx.lineTo(rx, H);
                                        ctx.stroke();
                                        ctx.restore();
                                    }
                                }
                                // 2. Horizontal Liquidation Walls (Birth -> Sweep)
                                const profW = state.showProfile ? Math.min(96, W * 0.11) : 0;
                                const wallMaxX = state.showProfile ? (W - profW - 60) : (W - 10);
                                const labelYs = [];
                                if (showWalls && d.walls && d.walls.length) {
                                    const candles = d.candles;
                                    const lastC = candles[candles.length - 1];
                                    const rawLastX = (tsApi.timeToCoordinate(lastC.time) ?? (W * 0.78)) + barW * 0.5;
                                    const rightPlotX = Math.min(wallMaxX, rawLastX);
                                    const sensMin = state.sensitivity === "low" ? 0.58 : state.sensitivity === "high" ? 0.28 : 0.42;
                                    ctx.save();
                                    ctx.font = "600 10.5px ui-monospace, Menlo, Consolas, monospace";
                                    ctx.textBaseline = "middle";
                                    for (let idx = 0; idx < d.walls.length; idx++) {
                                        const w = d.walls[idx];
                                        const isSel = idx === state.selectedWallIdx;
                                        if (w.norm < sensMin && !isSel)
                                            continue;
                                        if (state.chartType === "fp_liq" && w.status !== "ACTIVE")
                                            continue;
                                        const yc = p2y(w.price);
                                        if (yc === null || yc < -16 || yc > H + 16)
                                            continue;
                                        const rawX0 = tsApi.timeToCoordinate(w.start_ts);
                                        let x0 = rawX0 !== null ? rawX0 : (w.start_ts < candles[0].time ? 0 : null);
                                        if (x0 === null)
                                            continue;
                                        let x1 = w.status === "ACTIVE"
                                            ? rightPlotX
                                            : (tsApi.timeToCoordinate(w.hit_ts ?? w.end_ts) ?? (w.end_ts < candles[0].time ? 0 : rightPlotX));
                                        if (x1 <= 0 || x0 >= wallMaxX)
                                            continue;
                                        x0 = Math.max(0, x0 - barW * 0.4);
                                        x1 = Math.min(wallMaxX, Math.max(x0 + 4, x1));
                                        const aliveAtReplay = state.replayBarIdx >= 0 && w.c0 <= state.replayBarIdx && (w.hit_bar === null || w.hit_bar >= state.replayBarIdx);
                                        const h = state.chartType === "fp_liq" ? 2.5 : isSel ? 5.5 : (w.norm >= 0.72 ? 4.0 : w.norm >= 0.50 ? 2.6 : 1.8);
                                        const col = w.norm >= 0.70
                                            ? (w.side === "short" ? "rgba(245, 224, 144, 0.95)" : "rgba(244, 198, 120, 0.95)")
                                            : w.norm >= 0.42
                                                ? (w.side === "short" ? "rgba(225, 70, 105, 0.92)" : "rgba(205, 60, 92, 0.90)")
                                                : (w.side === "short" ? "rgba(148, 65, 170, 0.86)" : "rgba(128, 52, 152, 0.84)");
                                        ctx.globalAlpha = state.chartType === "fp_liq" ? 0.5 : (state.replayBarIdx >= 0 && !aliveAtReplay && !isSel) ? 0.28 : (w.status === "SWEPT" && !isSel ? 0.80 : 1.0);
                                        ctx.fillStyle = col;
                                        ctx.beginPath();
                                        ctx.roundRect(x0, yc - h / 2, x1 - x0, h, Math.min(3.5, h / 2));
                                        ctx.fill();
                                        if (w.status === "SWEPT" && x1 > 4 && x1 < wallMaxX - 2 && state.chartType === "candles") {
                                            if (w.reaction === "SWEEP_REVERSAL") {
                                                ctx.fillStyle = "#10b981";
                                                ctx.beginPath();
                                                ctx.moveTo(x1, yc - 4.5);
                                                ctx.lineTo(x1 + 4.5, yc);
                                                ctx.lineTo(x1, yc + 4.5);
                                                ctx.lineTo(x1 - 4.5, yc);
                                                ctx.closePath();
                                                ctx.fill();
                                            }
                                            else if (w.reaction === "CASCADE_BREAK") {
                                                ctx.strokeStyle = "#f43f5e";
                                                ctx.lineWidth = 1.8;
                                                ctx.beginPath();
                                                ctx.moveTo(x1 - 3.5, yc - 3.5);
                                                ctx.lineTo(x1 + 3.5, yc + 3.5);
                                                ctx.moveTo(x1 + 3.5, yc - 3.5);
                                                ctx.lineTo(x1 - 3.5, yc + 3.5);
                                                ctx.stroke();
                                            }
                                        }
                                        if (isSel) {
                                            ctx.globalAlpha = 1.0;
                                            ctx.strokeStyle = "#38bdf8";
                                            ctx.lineWidth = 1.6;
                                            ctx.stroke();
                                        }
                                        const inView = x1 >= 18 && x0 <= wallMaxX - 18;
                                        if (inView && (isSel || (state.chartType === "candles" && (w.is_major || aliveAtReplay || w.norm >= sensMin)))) {
                                            const overlap = labelYs.some(py => Math.abs(py - yc) < 18);
                                            if (!overlap || isSel) {
                                                labelYs.push(yc);
                                                let reactTag = "";
                                                if (w.status === "SWEPT") {
                                                    reactTag = w.reaction === "SWEEP_REVERSAL" ? ` · R+${w.bounce_pct}%`
                                                        : w.reaction === "CASCADE_BREAK" ? ` · C${w.cascade_pct}%` : " · CHOP";
                                                }
                                                const txt = `${fmtPx(w.price, step)} · ${fmtUsd(w.peak_usd)}${reactTag}`;
                                                const tw = ctx.measureText(txt).width;
                                                let lx = (w.status === "ACTIVE" && x1 + tw + 12 <= wallMaxX) ? x1 + 4 : (x1 - tw - 10);
                                                lx = Math.max(4, Math.min(wallMaxX - tw - 10, lx));
                                                ctx.globalAlpha = 1.0;
                                                ctx.fillStyle = "rgba(5, 7, 12, 0.90)";
                                                ctx.fillRect(lx, yc - 7.5, tw + 8, 15);
                                                ctx.fillStyle = isSel ? "#38bdf8" : (w.reaction === "SWEEP_REVERSAL" ? "#34d399" : w.reaction === "CASCADE_BREAK" ? "#fb7185" : col);
                                                ctx.fillText(txt, lx + 4, yc + 0.5);
                                            }
                                        }
                                    }
                                    ctx.globalAlpha = 1.0;
                                    ctx.restore();
                                }
                                // 3. REAL-TIME COINGLASS-LEGEND FOOTPRINT CHART RENDERER
                                const barOuterTop = new Map();
                                const barOuterBot = new Map();
                                if (showFootprint) {
                                    const candles = d.candles;
                                    const fpBars = state.fpData?.bars || {};
                                    const baseTick = state.fpData?.fpTick || state.liveFpTick || 0.05;
                                    const lastBarTs = candles[candles.length - 1]?.time;
                                    const rawBars = [];
                                    for (let ci = 0; ci < candles.length; ci++) {
                                        const c = candles[ci];
                                        const cx = tsApi.timeToCoordinate(c.time);
                                        if (cx === null || cx < -barW || cx > W + barW)
                                            continue;
                                        let rows = [];
                                        let poc = c.close;
                                        let delta = 0;
                                        if (c.time === lastBarTs && state.liveLadderMap.size > 0) {
                                            let bestTot = -1, bSum = 0, aSum = 0;
                                            for (const [px, { bid, ask }] of state.liveLadderMap.entries()) {
                                                const b2 = Number(bid.toFixed(2)), a2 = Number(ask.toFixed(2));
                                                rows.push([px, b2, a2]);
                                                bSum += b2;
                                                aSum += a2;
                                                if (b2 + a2 > bestTot) {
                                                    bestTot = b2 + a2;
                                                    poc = px;
                                                }
                                            }
                                            rows.sort((a, b) => a[0] - b[0]);
                                            delta = aSum - bSum;
                                        }
                                        else if (fpBars[String(c.time)]) {
                                            const entry = fpBars[String(c.time)];
                                            rows = entry.rows;
                                            poc = entry.poc;
                                            delta = entry.delta;
                                        }
                                        rawBars.push({ ci, cx, c, rows, poc, delta });
                                    }
                                    // Auto-adaptive vertical row bucketing so cells stay crisp (~13-20px tall) like CoinGlass Legend
                                    let refPx = state.livePrice ?? d.lastPrice ?? (candles[candles.length - 1]?.close || 1);
                                    if (rawBars.length)
                                        refPx = rawBars[rawBars.length - 1].c.close;
                                    const yA = p2y(refPx + baseTick), yB = p2y(refPx);
                                    const rawRowPx = (yA !== null && yB !== null) ? Math.abs(yB - yA) : 4;
                                    const cellW = Math.max(6, barW * 0.84);
                                    let tickMult = 1;
                                    if (rawRowPx > 0.05 && cellW >= 22) {
                                        for (const m of [1, 2, 3, 4, 5, 8, 10, 15, 20]) {
                                            if (rawRowPx * m >= 13.5) {
                                                tickMult = m;
                                                break;
                                            }
                                            tickMult = m;
                                        }
                                    }
                                    const visTick = roundThrUi(baseTick * tickMult);
                                    // Merge raw rows into visTick buckets & collect viewport volume percentile for rich heat contrast
                                    const visBars = [];
                                    const sideVals = [];
                                    for (const rb of rawBars) {
                                        let mRows = rb.rows;
                                        let mPoc = rb.poc;
                                        if (tickMult > 1 && rb.rows.length > 0) {
                                            const bMap = new Map();
                                            for (const [px, b, a] of rb.rows) {
                                                const gp = Number((Math.round(px / visTick) * visTick).toFixed(6));
                                                const cur = bMap.get(gp) || [0, 0];
                                                cur[0] += b;
                                                cur[1] += a;
                                                bMap.set(gp, cur);
                                            }
                                            mRows = [...bMap.entries()].sort((a, b) => a[0] - b[0]).map(([px, [b, a]]) => [px, b, a]);
                                            let bp = -1;
                                            for (const [px, b, a] of mRows) {
                                                if (b + a > bp) {
                                                    bp = b + a;
                                                    mPoc = px;
                                                }
                                            }
                                        }
                                        for (const [, b, a] of mRows) {
                                            if (b > 0)
                                                sideVals.push(b);
                                            if (a > 0)
                                                sideVals.push(a);
                                        }
                                        visBars.push({ ci: rb.ci, cx: rb.cx, c: rb.c, rows: mRows, poc: mPoc, delta: rb.delta });
                                    }
                                    sideVals.sort((a, b) => a - b);
                                    const maxSide = sideVals.length ? sideVals[Math.min(sideVals.length - 1, Math.floor(sideVals.length * 0.96))] || sideVals[sideVals.length - 1] : 1;
                                    const spineHalf = cellW >= 42 ? 1.5 : 1.0;
                                    const colGap = 0.25;
                                    const sideColW = Math.max(2, (cellW - spineHalf * 2 - colGap * 2) / 2);
                                    ctx.save();
                                    for (const vb of visBars) {
                                        const { cx, c, rows, poc, delta } = vb;
                                        const leftX = cx - spineHalf - colGap - sideColW;
                                        const rightX = cx + spineHalf + colGap;
                                        const isUp = c.close >= c.open;
                                        const yHi = p2y(c.high), yLo = p2y(c.low), yOp = p2y(c.open), yCl = p2y(c.close);
                                        // Subtle centered wick behind spine
                                        if (yHi !== null && yLo !== null) {
                                            ctx.strokeStyle = isUp ? "rgba(34,176,125,0.65)" : "rgba(229,72,77,0.65)";
                                            ctx.lineWidth = 1.1;
                                            ctx.beginPath();
                                            ctx.moveTo(cx, yHi);
                                            ctx.lineTo(cx, yLo);
                                            ctx.stroke();
                                        }
                                        if (!rows.length) {
                                            if (yOp !== null && yCl !== null) {
                                                ctx.fillStyle = isUp ? "rgba(34,176,125,0.35)" : "rgba(229,72,77,0.35)";
                                                ctx.fillRect(cx - cellW * 0.35, Math.min(yOp, yCl), cellW * 0.7, Math.max(2, Math.abs(yCl - yOp)));
                                            }
                                            continue;
                                        }
                                        const nRows = rows.length;
                                        let barTopCellY = yHi ?? Infinity;
                                        let barBotCellY = yLo ?? -Infinity;
                                        for (let ri = 0; ri < nRows; ri++) {
                                            const [rpx, bid, ask] = rows[ri];
                                            const yTop = p2y(rpx + visTick * 0.5);
                                            const yBot = p2y(rpx - visTick * 0.5);
                                            if (yTop === null || yBot === null)
                                                continue;
                                            const rowTop = Math.min(yTop, yBot);
                                            const rowH = Math.max(2, Math.abs(yBot - yTop) - 1);
                                            barTopCellY = Math.min(barTopCellY, rowTop);
                                            barBotCellY = Math.max(barBotCellY, rowTop + rowH);
                                            if (rowTop + rowH < 0 || rowTop > H)
                                                continue;
                                            const tBid = Math.pow(Math.min(1, bid / Math.max(maxSide, 1e-9)), 0.58);
                                            const tAsk = Math.pow(Math.min(1, ask / Math.max(maxSide, 1e-9)), 0.58);
                                            ctx.fillStyle = bidHeatFill(tBid);
                                            ctx.fillRect(leftX, rowTop, sideColW, rowH);
                                            ctx.fillStyle = askHeatFill(tAsk);
                                            ctx.fillRect(rightX, rowTop, sideColW, rowH);
                                            // Clean POC white outline frame (Legend style — no rainbow box clutter)
                                            if (Math.abs(rpx - poc) < visTick * 0.28) {
                                                ctx.strokeStyle = "rgba(255, 255, 255, 0.78)";
                                                ctx.lineWidth = 1.0;
                                                ctx.strokeRect(leftX + 0.5, rowTop + 0.5, rightX + sideColW - leftX - 1, rowH - 1);
                                            }
                                            // Crisp numbers inside Split Bid | Ask cells (bounded to prevent inter-candle bleed)
                                            if (sideColW >= 16 && rowH >= 10) {
                                                const fs = sideColW >= 36 ? 9.5 : sideColW >= 25 ? 8.5 : 7.5;
                                                ctx.font = `600 ${fs}px "JetBrains Mono", ui-monospace, Menlo, Consolas, monospace`;
                                                ctx.textBaseline = "middle";
                                                const diagSellBelow = ri > 0 ? rows[ri - 1][1] : 0;
                                                const diagBuyAbove = ri + 1 < nRows ? rows[ri + 1][2] : 0;
                                                const buyImb = ask > 0 && diagSellBelow > 0 && ask >= 3 * diagSellBelow;
                                                const sellImb = bid > 0 && diagBuyAbove > 0 && bid >= 3 * diagBuyAbove;
                                                const maxCellW = Math.max(8, sideColW - 3);
                                                const tightCell = sideColW < 36;
                                                ctx.textAlign = "right";
                                                ctx.fillStyle = bid === 0 ? "#fbbf24" : sellImb ? "#fed7aa" : "#f8fafc";
                                                ctx.fillText(fmtFpCell(bid, tightCell), leftX + sideColW - 2, rowTop + rowH / 2 + 0.5, maxCellW);
                                                ctx.textAlign = "left";
                                                ctx.fillStyle = ask === 0 ? "#fbbf24" : buyImb ? "#bbf7d0" : "#f8fafc";
                                                ctx.fillText(fmtFpCell(ask, tightCell), rightX + 2, rowTop + rowH / 2 + 0.5, maxCellW);
                                            }
                                        }
                                        if (Number.isFinite(barTopCellY))
                                            barOuterTop.set(c.time, barTopCellY);
                                        if (Number.isFinite(barBotCellY))
                                            barOuterBot.set(c.time, barBotCellY);
                                        // Centered 3px solid candle spine between Bid & Ask halves (Legend exact style)
                                        if (yOp !== null && yCl !== null) {
                                            ctx.fillStyle = isUp ? "#22b07d" : "#e5484d";
                                            const bt = Math.min(yOp, yCl), bh = Math.max(2, Math.abs(yCl - yOp));
                                            ctx.fillRect(cx - spineHalf * 0.75, bt, Math.max(1.5, spineHalf * 1.5), bh);
                                        }
                                        // Top-of-bar net Delta callout (+20.4K / -6.5K) anchored cleanly above outermost cell box
                                        const deltaAnchorY = Math.min(yHi ?? Infinity, barTopCellY);
                                        if (cellW >= 24 && Number.isFinite(deltaAnchorY) && deltaAnchorY > 20) {
                                            const dStr = (delta > 0 ? "+" : delta < 0 ? "-" : "") + fmtQtyCompact(Math.abs(delta));
                                            ctx.font = `700 ${cellW >= 50 ? 10 : 9}px "JetBrains Mono", ui-monospace, Menlo, monospace`;
                                            ctx.textAlign = "center";
                                            ctx.textBaseline = "bottom";
                                            ctx.fillStyle = delta >= 0 ? "#22c55e" : "#f87171";
                                            ctx.fillText(dStr, cx, deltaAnchorY - 4);
                                        }
                                    }
                                    ctx.restore();
                                }
                                // 3b. LEGEND ROUNDED SIGNAL PILL CALLOUTS & DOTTED DIVERGENCE TRENDLINES
                                if (state.showSignals && state.sigData && Array.isArray(state.sigData.signals) && visCount <= 135) {
                                    const candles = d.candles;
                                    const sigList = state.sigData.signals;
                                    const hasDeltaHeader = showFootprint && Math.max(6, barW * 0.84) >= 24;
                                    const topBoxes = [];
                                    const botBoxes = [];
                                    const PILL_META = {
                                        exh: { buyTxt: "Exhaustion", sellTxt: "Exhaustion", buyBg: "#16a34a", sellBg: "#dc2626" },
                                        trap: { buyTxt: "Trapped shorts", sellTxt: "Trapped longs", buyBg: "#10b981", sellBg: "#ea580c" },
                                        abs: { buyTxt: "Absorption", sellTxt: "Absorption", buyBg: "#059669", sellBg: "#e11d48" },
                                        sdiv: { buyTxt: "Bull divergence", sellTxt: "Bear divergence", buyBg: "#16a34a", sellBg: "#dc2626" },
                                        div: { buyTxt: "Bull div", sellTxt: "Bear div", buyBg: "#0d9488", sellBg: "#e11d48" },
                                        fin: { buyTxt: "0x Bot", sellTxt: "0x Top", buyBg: "#0891b2", sellBg: "#7c3aed" },
                                    };
                                    ctx.save();
                                    ctx.font = "700 10px Inter, system-ui, -apple-system, sans-serif";
                                    ctx.textBaseline = "middle";
                                    ctx.textAlign = "center";
                                    for (const s of sigList) {
                                        if (!state.enabledSigTypes.has(s.t))
                                            continue;
                                        if (s.t === "fin" && visCount > 65)
                                            continue; // keep zoomed-out view crisp like Legend
                                        const sx = tsApi.timeToCoordinate(s.ts);
                                        if (sx === null || sx < -40 || sx > W + 40)
                                            continue;
                                        const cIdx = state.tsToIdx.get(s.ts);
                                        const bar = cIdx !== undefined ? candles[cIdx] : null;
                                        const isBuy = s.side === "buy";
                                        // Dotted diagonal divergence line matching Legend's Bear/Bull divergence rays
                                        if (s.t === "sdiv" && s.prevTs && s.prevPrice) {
                                            const px0 = tsApi.timeToCoordinate(s.prevTs);
                                            const py0 = p2y(s.prevPrice);
                                            const py1 = p2y(s.price);
                                            if (px0 !== null && py0 !== null && py1 !== null) {
                                                ctx.save();
                                                ctx.setLineDash([4, 3]);
                                                ctx.strokeStyle = isBuy ? "rgba(34, 197, 94, 0.85)" : "rgba(249, 115, 22, 0.85)";
                                                ctx.lineWidth = 1.4;
                                                ctx.beginPath();
                                                ctx.moveTo(px0, py0);
                                                ctx.lineTo(sx, py1);
                                                ctx.stroke();
                                                ctx.restore();
                                            }
                                        }
                                        const anchorPx = bar ? (isBuy ? bar.low : bar.high) : s.price;
                                        const rawAy = p2y(anchorPx);
                                        const outerTop = barOuterTop.get(s.ts);
                                        const outerBot = barOuterBot.get(s.ts);
                                        const ay = isBuy
                                            ? Math.max(rawAy ?? -Infinity, outerBot ?? -Infinity)
                                            : Math.min(rawAy ?? Infinity, outerTop ?? Infinity);
                                        if (!Number.isFinite(ay) || ay < 6 || ay > H - 6)
                                            continue;
                                        const pm = PILL_META[s.t] || PILL_META.div;
                                        const label = isBuy ? pm.buyTxt : pm.sellTxt;
                                        const bgCol = isBuy ? pm.buyBg : pm.sellBg;
                                        const pw = ctx.measureText(label).width + 12;
                                        const ph = 16;
                                        const x0 = Math.max(4, Math.min(W - pw - 6, sx - pw / 2));
                                        const x1 = x0 + pw;
                                        const boxes = isBuy ? botBoxes : topBoxes;
                                        let py = isBuy ? (ay + 12) : (ay - (hasDeltaHeader ? 26 : 12));
                                        // Vertical de-confliction when adjacent bars trigger multiple pills
                                        for (let stepTry = 0; stepTry < 4; stepTry++) {
                                            const hit = boxes.some(b => !(x1 + 3 < b.x0 || x0 - 3 > b.x1) && Math.abs(b.y - py) < ph + 3);
                                            if (!hit)
                                                break;
                                            py += isBuy ? (ph + 3) : -(ph + 3);
                                        }
                                        if (py < 12 || py > H - 12)
                                            continue;
                                        boxes.push({ x0, x1, y: py });
                                        ctx.fillStyle = bgCol;
                                        ctx.beginPath();
                                        ctx.roundRect(x0, py - ph / 2, pw, ph, 4);
                                        ctx.fill();
                                        ctx.fillStyle = "#ffffff";
                                        ctx.fillText(label, x0 + pw / 2, py + 0.5);
                                    }
                                    ctx.restore();
                                }
                                // 4. Right-Axis Liquidation Map Histogram (Legend green/orange bars)
                                if (state.showProfile && d.yPrices && d.tailProfile && state.chartType !== "footprint") {
                                    const yArr = d.yPrices;
                                    let vals = d.tailProfile;
                                    let splitPx = state.livePrice ?? d.lastPrice;
                                    if (state.replayBarIdx >= 0 && d.candles[state.replayBarIdx]) {
                                        const snapArr = new Array(yArr.length).fill(0);
                                        const colEntries = state.colHeatMap.get(state.replayBarIdx) || [];
                                        for (const [ri, usd] of colEntries)
                                            snapArr[ri] = usd;
                                        vals = snapArr;
                                        splitPx = d.candles[state.replayBarIdx].close;
                                    }
                                    let pMax = 0;
                                    const visibleBins = [];
                                    for (let r = 0; r < yArr.length; r++) {
                                        const v = vals[r];
                                        if (!(v > 0))
                                            continue;
                                        const yTop = p2y(yArr[r] + step);
                                        const yBot = p2y(yArr[r]);
                                        if (yTop === null || yBot === null)
                                            continue;
                                        const top = Math.min(yTop, yBot), bot = Math.max(yTop, yBot);
                                        if (bot < 0 || top > H)
                                            continue;
                                        if (v > pMax)
                                            pMax = v;
                                        visibleBins.push({ price: yArr[r] + 0.5 * step, val: v, top, h: Math.max(2, bot - top - 0.5), isShort: (yArr[r] + 0.5 * step) >= splitPx });
                                    }
                                    if (pMax > 0 && visibleBins.length) {
                                        ctx.save();
                                        for (const b of visibleBins) {
                                            const bw = Math.max(2, (b.val / pMax) * profW);
                                            const grad = ctx.createLinearGradient(W, 0, W - bw, 0);
                                            if (b.isShort) {
                                                grad.addColorStop(0, "rgba(34, 176, 125, 0.16)");
                                                grad.addColorStop(1, "rgba(34, 176, 125, 0.92)");
                                            }
                                            else {
                                                grad.addColorStop(0, "rgba(234, 88, 12, 0.16)");
                                                grad.addColorStop(1, "rgba(234, 88, 12, 0.92)");
                                            }
                                            ctx.fillStyle = grad;
                                            ctx.fillRect(W - bw - 2, b.top, bw, b.h);
                                            ctx.fillStyle = b.isShort ? "#22b07d" : "#ea580c";
                                            ctx.fillRect(W - bw - 2, b.top, 2, b.h);
                                        }
                                        ctx.font = "700 10px ui-monospace, Menlo, Consolas, monospace";
                                        ctx.textAlign = "right";
                                        ctx.textBaseline = "middle";
                                        const usedY = [];
                                        for (const b of [...visibleBins].sort((a, b) => b.val - a.val).slice(0, 8)) {
                                            const cy = b.top + b.h / 2;
                                            if (cy < 28 || cy > H - 14)
                                                continue;
                                            if (usedY.some(py => Math.abs(py - cy) < 16))
                                                continue;
                                            usedY.push(cy);
                                            const lbl = fmtUsd(b.val);
                                            const bw = Math.max(2, (b.val / pMax) * profW);
                                            ctx.fillStyle = "rgba(11, 12, 14, 0.85)";
                                            const tw = ctx.measureText(lbl).width;
                                            ctx.fillRect(W - bw - tw - 10, cy - 6.5, tw + 6, 13);
                                            ctx.fillStyle = "#ededf0";
                                            ctx.fillText(lbl, W - bw - 7, cy + 0.5);
                                        }
                                        ctx.restore();
                                    }
                                }
                                // 5. Max Short / Max Long Dashed Key Level Lines (avoiding top-left HUD zone)
                                if (state.showKeyLevels && d.overview && state.chartType !== "footprint") {
                                    const drawKeyLine = (px, usd, color, lblPrefix, aboveLine) => {
                                        if (!px || !usd)
                                            return;
                                        const yk = p2y(px);
                                        if (yk === null || yk < 6 || yk > H - 6)
                                            return;
                                        ctx.save();
                                        ctx.setLineDash([4, 4]);
                                        ctx.strokeStyle = color;
                                        ctx.lineWidth = 1.0;
                                        ctx.beginPath();
                                        ctx.moveTo(0, yk);
                                        ctx.lineTo(wallMaxX, yk);
                                        ctx.stroke();
                                        ctx.setLineDash([]);
                                        const tag = `${lblPrefix} - ${fmtUsd(usd)}`;
                                        ctx.font = "600 10px Inter, ui-monospace, Menlo, Consolas, monospace";
                                        const tw = ctx.measureText(tag).width;
                                        const boxY = aboveLine ? Math.max(6, yk - 14) : Math.min(H - 16, yk + 3);
                                        // Keep top-left corner clean for HUD stack; place right near wallMaxX if y < 86
                                        const tx = boxY < 86 ? Math.max(280, Math.min(wallMaxX - tw - 10, wallMaxX * 0.62)) : 12;
                                        ctx.fillStyle = "rgba(11, 12, 14, 0.78)";
                                        ctx.fillRect(tx - 3, boxY, tw + 6, 13);
                                        ctx.fillStyle = color;
                                        ctx.textAlign = "left";
                                        ctx.textBaseline = "middle";
                                        ctx.fillText(tag, tx, boxY + 6.5);
                                        ctx.restore();
                                    };
                                    drawKeyLine(d.overview.maxShortPrice, d.overview.maxShortUsd, "#22b07d", "Max short liquidation", true);
                                    drawKeyLine(d.overview.maxLongPrice, d.overview.maxLongUsd, "#ea580c", "Max long liquidation", false);
                                }
                                // 6. Highlighted Multi-TF Confluence / Leverage Tier Beams (auto-hits stay on right price axis; pinned beams keep concise canvas tag)
                                const drawTargets = [];
                                const seenKeys = new Set();
                                for (const hl of state.highlightedLevels) {
                                    seenKeys.add(hl.key);
                                    drawTargets.push({ ...hl, isHit: state.hitLevelsMap.has(hl.key), isPinned: true });
                                }
                                for (const [k, hit] of state.hitLevelsMap.entries()) {
                                    if (seenKeys.has(k) || hit.sym !== state.sym)
                                        continue;
                                    drawTargets.push({ key: k, price: hit.price, side: hit.side, label: `${hit.label} HIT ${hit.hitUtc}`, usd: hit.usd, isHit: true, isPinned: false });
                                }
                                if (drawTargets.length) {
                                    ctx.save();
                                    ctx.font = "700 10px ui-monospace, Menlo, Consolas, monospace";
                                    ctx.textBaseline = "middle";
                                    const usedBeamYs = [];
                                    for (const t of drawTargets) {
                                        const yk = p2y(t.price);
                                        if (yk === null || yk < -14 || yk > H + 14)
                                            continue;
                                        const beamCol = t.isHit ? "#ee8b2a" : (t.side === "short" ? "#22b07d" : "#6b9bff");
                                        ctx.setLineDash(t.isHit ? [3, 3] : [6, 4]);
                                        ctx.strokeStyle = t.isHit ? "rgba(238, 139, 42, 0.34)" : beamCol;
                                        ctx.lineWidth = t.isPinned ? 1.5 : 1.0;
                                        ctx.beginPath();
                                        ctx.moveTo(0, yk);
                                        ctx.lineTo(wallMaxX, yk);
                                        ctx.stroke();
                                        ctx.setLineDash([]);
                                        if (!t.isPinned)
                                            continue; // live-hit labels render cleanly on right price axis via renderEnginePriceLines()
                                        if (usedBeamYs.some(py => Math.abs(py - yk) < 18))
                                            continue;
                                        usedBeamYs.push(yk);
                                        const tag = `PIN · ${t.label} @ $${fmtPx(t.price, step)}`;
                                        const tw = ctx.measureText(tag).width;
                                        const tx = Math.max(12, wallMaxX - tw - 18);
                                        ctx.fillStyle = "rgba(11, 12, 14, 0.90)";
                                        ctx.beginPath();
                                        ctx.roundRect(tx, yk - 8.5, tw + 10, 17, 4);
                                        ctx.fill();
                                        ctx.strokeStyle = beamCol;
                                        ctx.lineWidth = 1.0;
                                        ctx.stroke();
                                        ctx.fillStyle = beamCol;
                                        ctx.textAlign = "left";
                                        ctx.fillText(tag, tx + 5, yk + 0.5);
                                    }
                                    ctx.restore();
                                }
                            });
                        },
                    };
                },
            }];
    }
}
candleSeries.attachPrimitive(new LegendOverlayPrimitive());
// =========================================================================
// Footprint Anatomy Drawer
// =========================================================================
function renderLiveLadder() {
    if (!state.showFpDrawer)
        return;
    const rows = [];
    let netDelta = 0;
    for (const [px, { bid, ask }] of state.liveLadderMap.entries()) {
        rows.push({ price: px, bid, ask, delta: ask - bid, total: bid + ask });
        netDelta += (ask - bid);
    }
    const dEl = document.getElementById("topLiveDelta");
    if (dEl) {
        dEl.textContent = `${netDelta >= 0 ? "+" : ""}${fmtQtyCompact(netDelta)}`;
        dEl.className = netDelta >= 0 ? "text-emerald-400" : "text-rose-400";
    }
    rows.sort((a, b) => b.price - a.price);
    renderLadderPanel(rows, `${state.sym}USDT ${state.tf.toUpperCase()} Live Forming (step ${state.liveFpTick})`, "LIVE BAR", null);
}
function renderLadderPanel(rows, subtitle, modeLbl, finNote) {
    document.getElementById("fpMeta").textContent = subtitle;
    const tagEl = document.getElementById("fpModeTag");
    tagEl.textContent = modeLbl;
    tagEl.className = modeLbl === "LIVE BAR"
        ? "px-1.5 py-0.5 rounded text-[9px] font-bold uppercase bg-emerald-500/15 text-emerald-300 border border-emerald-500/30"
        : "px-1.5 py-0.5 rounded text-[9px] font-bold uppercase bg-violet-500/20 text-violet-300 border border-violet-500/40";
    const body = document.getElementById("fpLadderBody");
    const zeroEl = document.getElementById("fpZeroAlert");
    if (!rows.length) {
        body.innerHTML = `<div class="p-3 text-slate-400 text-center">Streaming live @aggTrade ticks or click any signal/candle...</div>`;
        zeroEl.classList.add("hidden");
        return;
    }
    let totB = 0, totS = 0, maxT = 1;
    let pocPx = rows[0].price;
    for (const r of rows) {
        totB += r.ask;
        totS += r.bid;
        if (r.total > maxT) {
            maxT = r.total;
            pocPx = r.price;
        }
    }
    const dPct = (totB + totS) > 0 ? ((totB - totS) / (totB + totS) * 100) : 0;
    const dBadge = document.getElementById("fpDeltaBadge");
    dBadge.textContent = `Delta ${dPct >= 0 ? "+" : ""}${dPct.toFixed(1)}%`;
    dBadge.className = `font-bold ${dPct >= 0 ? "text-emerald-400" : "text-rose-400"}`;
    const top = rows[0], bot = rows[rows.length - 1];
    const topZero = rows.length >= 2 && (top.bid === 0 || top.ask === 0);
    const botZero = rows.length >= 2 && (bot.ask === 0 || bot.bid === 0);
    if (finNote || topZero || botZero) {
        const msgs = [];
        if (topZero)
            msgs.push(`TOP 0-Print @ ${fmtPx(top.price)}: ${fmtQtyCompact(top.bid)} × ${fmtQtyCompact(top.ask)}`);
        if (botZero)
            msgs.push(`BOT 0-Print @ ${fmtPx(bot.price)}: ${fmtQtyCompact(bot.bid)} × ${fmtQtyCompact(bot.ask)}`);
        zeroEl.textContent = finNote || `FINISHED AUCTION: ${msgs.join(" | ")}`;
        zeroEl.className = "px-2 py-1 rounded text-[10px] font-bold bg-violet-500/20 text-violet-200 border border-violet-400/40";
        zeroEl.classList.remove("hidden");
    }
    else {
        zeroEl.classList.add("hidden");
    }
    const maxDisplay = rows.slice(0, 26);
    body.innerHTML = maxDisplay.map((r, idx) => {
        const isTop = idx === 0, isBot = idx === maxDisplay.length - 1;
        const isPoc = r.price === pocPx;
        const isZeroEdge = (isTop && (r.bid === 0 || r.ask === 0)) || (isBot && (r.bid === 0 || r.ask === 0));
        const bw = Math.max(4, Math.round((r.total / maxT) * 100));
        const rowCls = isZeroEdge ? "ring-1 ring-amber-400/70 bg-amber-500/10" : isPoc ? "ring-1 ring-emerald-400/50 bg-emerald-500/10" : "bg-white/[0.02]";
        return `<div class="relative flex items-center justify-between px-2 py-0.5 rounded ${rowCls}">
      <div class="absolute inset-y-0 left-0 ${r.delta >= 0 ? "bg-emerald-500/12" : "bg-rose-500/12"} rounded-l pointer-events-none" style="width:${bw}%"></div>
      <span class="relative z-10 w-16 text-left ${r.bid === 0 ? "text-amber-300 font-extrabold" : "text-rose-300"}">${fmtQtyCompact(r.bid)}</span>
      <span class="relative z-10 font-bold ${isPoc ? "text-emerald-300" : "text-slate-200"}">${fmtPx(r.price)}</span>
      <span class="relative z-10 w-16 text-right ${r.ask === 0 ? "text-amber-300 font-extrabold" : "text-emerald-300"}">${fmtQtyCompact(r.ask)}</span>
    </div>`;
    }).join("");
}
function showLadderPreview(lad, title, modeLbl, finNote) {
    const combined = [...(lad.topRows || [])];
    if (lad.botRows && lad.botRows.length) {
        const seen = new Set(combined.map(r => r.price));
        for (const r of lad.botRows)
            if (!seen.has(r.price))
                combined.push(r);
    }
    combined.sort((a, b) => b.price - a.price);
    renderLadderPanel(combined, title, modeLbl, finNote);
}
// =========================================================================
// HUD, Crosshair, Tooltip, Markers
// =========================================================================
function renderWallHud(d, w) {
    const badge = w.status === "ACTIVE"
        ? `<span class="text-amber-300 font-bold">ACTIVE (${w.dist_pct > 0 ? "+" : ""}${w.dist_pct}%)</span>`
        : `<span class="${w.reaction === "SWEEP_REVERSAL" ? "text-emerald-400" : "text-rose-400"} font-bold">${w.reaction}</span> · Hit ${w.hit_utc} · Bounce ${w.bounce_pct}%`;
    document.getElementById("hud").innerHTML =
        `<b>${d.sym} ${d.tf.toUpperCase()} M${d.model}</b> | Wall <b class="text-amber-300">${fmtPx(w.price, d.priceStep)} · ${fmtUsd(w.peak_usd)}</b> (${w.side.toUpperCase()} ${w.tier}) &rarr; ${badge}`;
}
function buildLegendHudHtml(d, barHtml = "") {
    const lc = d.candles?.[d.candles.length - 1];
    const ohlcLine = barHtml || (lc
        ? `<span class="text-[#a3a3ad]">O <b class="text-[#ededf0]">${fmtPx(lc.open)}</b> H <b class="text-[#ededf0]">${fmtPx(lc.high)}</b> L <b class="text-[#ededf0]">${fmtPx(lc.low)}</b> C <b class="${lc.close >= lc.open ? "text-[#22b07d]" : "text-[#e5484d]"}">${fmtPx(lc.close)}</b> · Amplitude ${lc.ampPct ?? "0.00"}%</span>`
        : "");
    const emaLine = state.showEmaRibbon
        ? `<div class="flex items-center gap-2 text-[10.5px] text-[#84848d]"><span>EMA Ribbon</span><span class="text-[#38bdf8]">EMA89 ${state.lastEma89 ? fmtPx(state.lastEma89) : "--"}</span><span class="text-[#22b07d]">EMA233 ${state.lastEma233 ? fmtPx(state.lastEma233) : "--"}</span></div>`
        : "";
    const fpCov = state.fpData ? ` (${state.fpData.coveredBars}b · ${state.fpData.fpSource || "live"})` : state.sigData ? ` (${state.sigData.fpCoveredBars}/${state.sigData.totalBars}b)` : "";
    const fpLine = state.chartType !== "candles"
        ? `<div class="text-[10.5px] text-[#a3a3ad]"><span class="text-[#ededf0] font-semibold">Footprint</span>${fpCov}</div>`
        : "";
    const liqLine = state.chartType !== "footprint"
        ? `<div class="text-[10.5px] text-[#84848d]">${d.modelName}</div>`
        : "";
    return `<div><b class="text-[#ededf0]">${d.sym}USDT · ${d.tf} · Binance</b> &nbsp;${ohlcLine}</div>${fpLine}${emaLine}${liqLine}`;
}
function renderDefaultHud() {
    const d = state.data;
    if (!d)
        return;
    if (state.replayBarIdx >= 0 && d.candles[state.replayBarIdx]) {
        const rc = d.candles[state.replayBarIdx];
        const dtStr = new Date(rc.time * 1000).toISOString().slice(0, 16).replace("T", " ");
        const snap = state.colHeatMap.get(state.replayBarIdx) || [];
        let sl = 0, ss = 0;
        for (const [ri, usd] of snap) {
            const px = (d.yPrices[ri] ?? 0) + 0.5 * d.priceStep;
            if (px >= rc.close)
                ss += usd;
            else
                sl += usd;
        }
        const liveAtT = d.walls.filter((w) => w.c0 <= state.replayBarIdx && (w.hit_bar === null || w.hit_bar >= state.replayBarIdx)).length;
        document.getElementById("hud").innerHTML =
            `<b class="text-sky-400">REPLAY @ ${dtStr} UTC</b> | Close <b>$${fmtPx(rc.close)}</b> · Active Walls: <b>${liveAtT}</b> · Longs <b class="text-amber-400">${fmtUsd(sl)}</b> / Shorts <b class="text-emerald-400">${fmtUsd(ss)}</b>`;
        return;
    }
    document.getElementById("hud").innerHTML = buildLegendHudHtml(d);
}
function showWallTooltip(w, pt) {
    const tip = document.getElementById("wallTooltip");
    if (!w || !pt) {
        tip.style.display = "none";
        return;
    }
    const badge = w.status === "ACTIVE"
        ? `<span class="text-amber-300 font-bold">ACTIVE · ${w.dist_pct > 0 ? "+" : ""}${w.dist_pct}%</span>`
        : `<span class="${w.reaction === "SWEEP_REVERSAL" ? "text-emerald-400" : "text-rose-400"} font-bold">${w.reaction}</span>`;
    tip.innerHTML = `
    <div class="font-bold text-slate-100 mb-1">${w.side.toUpperCase()} · ${w.tier}</div>
    <div>Price: <b>$${fmtPx(w.price)}</b> · Peak: <b class="text-amber-300">${fmtUsd(w.peak_usd)}</b></div>
    <div class="text-slate-400">Born: ${w.start_utc} UTC</div>
    ${w.status === "SWEPT" ? `<div class="text-slate-400">Hit: ${w.hit_utc} UTC · Life: ${w.time_to_hit_h}h</div>` : ""}
    <div class="mt-1">${badge}</div>
    ${w.status === "SWEPT" ? `<div class="mt-1">Bounce: <b class="text-emerald-400">${w.bounce_pct}%</b> · Cas: <b class="text-rose-400">${w.cascade_pct}%</b></div>` : ""}
  `;
    const rect = mainEl.getBoundingClientRect();
    let lx = rect.left + pt.x + 14;
    let ly = rect.top + pt.y - 60;
    if (lx + 230 > window.innerWidth - 10)
        lx -= 255;
    if (ly < 10)
        ly = 10;
    if (ly + 130 > window.innerHeight - 10)
        ly = window.innerHeight - 140;
    tip.style.left = `${lx}px`;
    tip.style.top = `${ly}px`;
    tip.style.display = "block";
}
mainEl.addEventListener("mouseleave", () => { document.getElementById("wallTooltip").style.display = "none"; });
mainChart.subscribeCrosshairMove((param) => {
    const d = state.data;
    if (!d || !param.point)
        return;
    const price = candleSeries.coordinateToPrice(param.point.y);
    const time = param.time;
    if (price === null || !Number.isFinite(price))
        return;
    let barHtml = "";
    if (time) {
        const bar = param.seriesData?.get(candleSeries) || d.candles.find((c) => c.time === time);
        if (bar && bar.open !== undefined) {
            const chg = ((bar.close - bar.open) / Math.max(bar.open, 1e-12)) * 100;
            const amp = ((bar.high - bar.low) / Math.max(bar.low, 1e-12)) * 100;
            const col = chg >= 0 ? "text-emerald-400" : "text-rose-400";
            const fpB = state.fpData?.bars?.[String(time)];
            const fpTxt = fpB ? ` · POC <b>${fmtPx(fpB.poc)}</b> · &Delta; <b class="${fpB.delta >= 0 ? "text-emerald-400" : "text-rose-400"}">${fmtQtyCompact(fpB.delta)}</b>${fpB.zeroTop ? " · <b class='text-violet-300'>0xTOP</b>" : ""}${fpB.zeroBot ? " · <b class='text-cyan-300'>0xBOT</b>" : ""}` : "";
            barHtml = `<span class="text-slate-300">O ${fmtPx(bar.open)} H ${fmtPx(bar.high)} L ${fmtPx(bar.low)} C <span class="${col}">${fmtPx(bar.close)} (${chg >= 0 ? "+" : ""}${chg.toFixed(2)}%)</span> · Amp ${amp.toFixed(2)}%${fpTxt}</span>`;
        }
    }
    let near = null;
    if (state.chartType === "candles") {
        let minD = d.priceStep * 2.2;
        for (const w of d.walls) {
            const dist = Math.abs(w.price - price);
            if (dist < minD && (!time || (time >= w.start_ts && time <= (w.hit_ts ?? 9e12)))) {
                minD = dist;
                near = w;
            }
        }
    }
    showWallTooltip(near, param.point);
    if (state.replayBarIdx >= 0) {
        if (near)
            renderWallHud(d, near);
        else
            renderDefaultHud();
        return;
    }
    if (time) {
        const bar = d.candles.find((c) => c.time === time);
        const subHud = document.getElementById("subLiqHud");
        if (bar && subHud) {
            const ll = Number(bar.synthLongLiqUsd ?? bar.sweptLongUsd ?? 0);
            const sl = Number(bar.synthShortLiqUsd ?? bar.sweptShortUsd ?? 0);
            subHud.innerHTML = `&lt;Legend&gt; Aggregated Liquidations &nbsp;<span class="text-[#22b07d]">Long ${fmtUsd(ll)}</span> &nbsp;<span class="text-[#ea580c]">Short ${fmtUsd(sl)}</span>`;
        }
    }
    if (near)
        renderWallHud(d, near);
    else if (state.selectedWallIdx >= 0 && d.walls[state.selectedWallIdx])
        renderWallHud(d, d.walls[state.selectedWallIdx]);
    else if (barHtml)
        document.getElementById("hud").innerHTML = buildLegendHudHtml(d, barHtml);
    else
        renderDefaultHud();
});
const enginePriceLines = [];
function renderEnginePriceLines() {
    while (enginePriceLines.length) {
        try {
            candleSeries.removePriceLine(enginePriceLines.pop());
        }
        catch { }
    }
    const d = state.data;
    const le = state.liveEngine;
    if (!d?.candles?.length || !le?.ok)
        return;
    const symKey = `${state.sym}USDT`;
    const mt5Sym = le.core_universe?.[symKey]?.mt5 || "";
    let minLo = Infinity, maxHi = -Infinity;
    for (const c of d.candles) {
        if (c.low < minLo)
            minLo = c.low;
        if (c.high > maxHi)
            maxHi = c.high;
    }
    const inBand = (px) => Number.isFinite(px) && px >= minLo * 0.78 && px <= maxHi * 1.22;
    const addLine = (px, color, style, title) => {
        if (!inBand(px))
            return;
        enginePriceLines.push(candleSeries.createPriceLine({
            price: px, color, lineWidth: 1, lineStyle: style, axisLabelVisible: true, title,
        }));
    };
    for (const p of (le.open_positions || [])) {
        if (p.symbol !== mt5Sym)
            continue;
        addLine(Number(p.entry), "#14b8a6", 0, `LIVE ${p.side.toUpperCase()} ${p.volume}`);
        if (p.sl)
            addLine(Number(p.sl), "#f43f5e", 2, "TRAIL SL");
        if (p.tp)
            addLine(Number(p.tp), "#10b981", 2, "3.0R TP");
    }
    for (const o of (le.pending_orders || [])) {
        if (o.symbol !== mt5Sym)
            continue;
        addLine(Number(o.entry), "#38bdf8", 1, `LIM ${o.side.toUpperCase()} ${o.volume}`);
        if (o.sl)
            addLine(Number(o.sl), "#fb7185", 2, "LIM SL");
        if (o.tp)
            addLine(Number(o.tp), "#34d399", 2, "LIM TP");
    }
    const setups = (le.active_setups || []).filter((s) => s.sym === symKey && (s.status === "READY_SETUP" || s.status === "SHADOW_OBSERVE") && s.ml_pass === true);
    const tfMatch = setups.find((s) => String(s.tf || "").toLowerCase() === state.tf.toLowerCase()) || setups[0];
    if (tfMatch && !(le.open_positions || []).some((p) => p.symbol === mt5Sym) && !(le.pending_orders || []).some((o) => o.symbol === mt5Sym)) {
        const isV3 = tfMatch.expected_r != null;
        const pTxt = isV3
            ? ` E=${Number(tfMatch.expected_r) >= 0 ? "+" : ""}${Number(tfMatch.expected_r).toFixed(3)}R (${tfMatch.confluence_votes || 0}/${tfMatch.total_models || 5})`
            : (tfMatch.ml_prob != null ? ` p=${Number(tfMatch.ml_prob).toFixed(2)}` : "");
        const shTxt = tfMatch.shadow_observe || tfMatch.status === "SHADOW_OBSERVE" ? " [SHADOW]" : "";
        const tag = `${tfMatch.setup_type || "WALL"}·${tfMatch.tf || "4H"}${pTxt}${shTxt}`;
        const rMult = Number(tfMatch.r_mult || 3);
        addLine(Number(tfMatch.entry), "#2dd4bf", 2, `ML ${String(tfMatch.side || "").toUpperCase()} ${tag}`);
        addLine(Number(tfMatch.sl), "#f43f5e", 3, `SL (${tag})`);
        addLine(Number(tfMatch.tp), "#10b981", 3, `${rMult}R TP (${tag})`);
    }
    // Highlighted Stacked Confluence Zones & Live-Hit Levels
    const seenKeys = new Set();
    for (const hl of state.highlightedLevels) {
        seenKeys.add(hl.key);
        const isHit = state.hitLevelsMap.has(hl.key);
        const col = isHit ? "#ee8b2a" : (hl.side === "short" ? "#22b07d" : "#6b9bff");
        enginePriceLines.push(candleSeries.createPriceLine({
            price: hl.price, color: col, lineWidth: 2, lineStyle: isHit ? 0 : 2, axisLabelVisible: true,
            title: `${isHit ? "HIT" : "PIN"} ${hl.label}`,
        }));
    }
    for (const [k, hit] of state.hitLevelsMap.entries()) {
        if (seenKeys.has(k) || hit.sym !== state.sym)
            continue;
        enginePriceLines.push(candleSeries.createPriceLine({
            price: hit.price, color: "#ee8b2a", lineWidth: 2, lineStyle: 0, axisLabelVisible: true,
            title: `HIT ${hit.label}`,
        }));
    }
}
function updateChartMarkers() {
    const d = state.data;
    if (!d)
        return;
    const markers = [];
    const vis = mainChart.timeScale().getVisibleLogicalRange();
    const visCount = vis ? (vis.to - vis.from) : 60;
    // When <= 135 bars visible, LegendOverlayPrimitive draws crisp Legend rounded pill badges & divergence trendlines
    if (state.showSignals && state.sigData && Array.isArray(state.sigData.signals) && visCount > 135) {
        for (const s of state.sigData.signals) {
            if (!state.enabledSigTypes.has(s.t))
                continue;
            const isBuy = s.side === "buy";
            const cfg = SIG_COLORS[s.t] || SIG_COLORS.div;
            markers.push({
                time: s.ts,
                position: isBuy ? "belowBar" : "aboveBar",
                color: s.t === "fin" ? (isBuy ? "#22d3ee" : "#c084fc") : cfg.marker,
                shape: s.t === "fin" ? "circle" : isBuy ? "arrowUp" : "arrowDown",
                text: s.t === "fin" ? (isBuy ? "0xB" : "0xT") : s.short,
            });
        }
    }
    // Synchronize closed-candle ML+StepTrail3 live engine signals directly onto chart
    if (state.showSignals && state.liveEngine && Array.isArray(state.liveEngine.closed_signals) && Array.isArray(d.candles) && d.candles.length) {
        const symKey = `${state.sym}USDT`;
        const cTimes = d.candles.map((c) => Number(c.time));
        const minT = cTimes[0], maxT = cTimes[cTimes.length - 1];
        const tfSecChart = Math.max(60, Number(d.barMinutes || 15) * 60);
        for (const ms of state.liveEngine.closed_signals) {
            if (ms.sym !== symKey || ms.ml_pass === false)
                continue;
            const rawT = Number(ms.bar_ts || ms.ts || 0);
            if (rawT < minT || rawT > maxT + tfSecChart)
                continue;
            let snapT = cTimes[cTimes.length - 1];
            for (let k = cTimes.length - 1; k >= 0; k--) {
                if (cTimes[k] <= rawT) {
                    snapT = cTimes[k];
                    break;
                }
            }
            const isLong = String(ms.side || "").toLowerCase() === "long";
            const styp = ms.setup_type ? String(ms.setup_type).slice(0, 4) : "ML";
            markers.push({
                time: snapT,
                position: isLong ? "belowBar" : "aboveBar",
                color: isLong ? "#2dd4bf" : "#fbbf24",
                shape: isLong ? "arrowUp" : "arrowDown",
                text: `${styp} ${ms.tf || "4H"} ${isLong ? "L" : "S"}`,
            });
        }
    }
    markers.sort((a, b) => a.time - b.time);
    candleSeries.setMarkers(markers.slice(-160));
}
// =========================================================================
// Replay + Footprint Chart Mode + Workspace Layout & Bottom Drawer Controls
// =========================================================================
function applyChartType(ct) {
    state.chartType = ct;
    document.getElementById("chartTypeGrp").querySelectorAll("button").forEach(b => {
        b.classList.toggle("active-violet", b.dataset.ctype === ct && ct !== "candles");
        b.classList.toggle("active", b.dataset.ctype === ct && ct === "candles");
    });
    document.getElementById("railCandlesBtn")?.classList.toggle("active", ct === "candles");
    document.getElementById("railFpBtn")?.classList.toggle("active", ct !== "candles");
    // Keep series visible=true with transparent fills so autoScale & crosshair OHLC stay intact!
    const hideCandles = ct !== "candles";
    candleSeries.applyOptions({
        visible: true,
        upColor: hideCandles ? "rgba(0,0,0,0)" : "#22b07d",
        downColor: hideCandles ? "rgba(0,0,0,0)" : "#e5484d",
        wickUpColor: hideCandles ? "rgba(0,0,0,0)" : "#22b07d",
        wickDownColor: hideCandles ? "rgba(0,0,0,0)" : "#e5484d",
    });
    if (ct === "footprint" || ct === "fp_liq") {
        if (ct === "fp_liq" && state.subMode === "off")
            setSubMode("all");
        const d = state.data;
        const vis = mainChart.timeScale().getVisibleLogicalRange();
        const visSpan = vis ? (vis.to - vis.from) : 999;
        if (d?.candles?.length && visSpan > 19) {
            const n = d.candles.length;
            mainChart.timeScale().setVisibleLogicalRange({ from: Math.max(0, n - 14), to: n + 2 });
            resetAllScales(false);
        }
        loadFootprintBars();
    }
    else if (state.subMode === "off") {
        setSubMode("all");
    }
    updateChartMarkers();
    renderDefaultHud();
    mainChart.applyOptions({});
}
function zoomIntoFootprintSpace() {
    applyChartType("footprint");
    // Maximize workspace height + width for Footprint readability!
    state.zenMode = true;
    document.getElementById("kpiRibbon").classList.add("hidden");
    document.getElementById("zenBtn").classList.add("active");
    if (state.showFpDrawer)
        toggleFpDrawer();
    if (state.drawerOpen)
        toggleBottomDrawer(false);
    if (state.subMode !== "off")
        setSubMode("off");
    const d = state.data;
    if (d?.candles?.length) {
        const n = d.candles.length;
        mainChart.timeScale().setVisibleLogicalRange({ from: Math.max(0, n - 14), to: n + 2 });
        resetAllScales(false);
        maybeFetchVisibleFootprint({ from: Math.max(0, n - 24), to: n - 1 });
    }
}
function toggleZenMode() {
    state.zenMode = !state.zenMode;
    document.getElementById("zenBtn").classList.toggle("active", state.zenMode);
    document.getElementById("kpiRibbon").classList.toggle("hidden", state.zenMode);
    if (state.zenMode && state.drawerOpen)
        toggleBottomDrawer(false);
    if (mainEl.clientWidth > 0 && mainEl.clientHeight > 0)
        mainChart.resize(mainEl.clientWidth, mainEl.clientHeight);
}
function toggleBottomDrawer(forceState, tab) {
    if (tab)
        state.studioTab = tab;
    state.drawerOpen = forceState !== undefined ? forceState : !state.drawerOpen;
    const drawer = document.getElementById("bottomDrawer");
    drawer.classList.toggle("hidden", !state.drawerOpen);
    drawer.classList.toggle("flex", state.drawerOpen);
    if (state.drawerOpen) {
        const isSig = state.studioTab === "signals";
        const isWalls = state.studioTab === "walls";
        const isConf = state.studioTab === "conf";
        const isLive = state.studioTab === "live";
        document.getElementById("tabSignals").classList.toggle("hidden", !isSig);
        document.getElementById("tabSignals").classList.toggle("flex", isSig);
        document.getElementById("signalsToolbar").classList.toggle("hidden", !isSig);
        document.getElementById("signalsToolbar").classList.toggle("flex", isSig);
        document.getElementById("tabWalls").classList.toggle("hidden", !isWalls);
        document.getElementById("wallsToolbar").classList.toggle("hidden", !isWalls);
        document.getElementById("wallsToolbar").classList.toggle("flex", isWalls);
        document.getElementById("tabConf").classList.toggle("hidden", !isConf);
        document.getElementById("tabLive").classList.toggle("hidden", !isLive);
        document.getElementById("drawerTitle").textContent =
            isSig ? "Footprint Signals & Finished Auction Study" : isWalls ? "Historical Construction → Price Behavior Ledger" : isConf ? "Multi-TF Confluence (1h + 2h + 4h) & Leverage Tiers" : "Multi-TF v3 5-Model Expected-R Live Engine (MT5 #5126976)";
    }
    document.getElementById("dockSignalsBtn").classList.toggle("ring-2", state.drawerOpen && state.studioTab === "signals");
    document.getElementById("dockWallsBtn").classList.toggle("ring-2", state.drawerOpen && state.studioTab === "walls");
    document.getElementById("dockConfBtn").classList.toggle("ring-2", state.drawerOpen && state.studioTab === "conf");
    document.getElementById("dockLiveBtn").classList.toggle("ring-2", state.drawerOpen && state.studioTab === "live");
    requestAnimationFrame(() => {
        if (mainEl.clientWidth > 0 && mainEl.clientHeight > 0)
            mainChart.resize(mainEl.clientWidth, mainEl.clientHeight);
    });
}
function updateScrubber(idx) {
    const d = state.data;
    if (!d)
        return;
    const scrub = document.getElementById("replayScrub");
    scrub.max = String(d.candles.length - 1);
    scrub.value = String(idx);
    const rc = d.candles[idx];
    if (rc) {
        const dtStr = new Date(rc.time * 1000).toISOString().slice(0, 16).replace("T", " ");
        document.getElementById("replayScrubLabel").textContent = `${dtStr} UTC · $${fmtPx(rc.close)}`;
        const fpB = state.fpData?.bars?.[String(rc.time)];
        if (fpB) {
            const lRows = [...fpB.rows].reverse().map(([px, b, a]) => ({ price: px, bid: b, ask: a, delta: a - b, total: a + b }));
            renderLadderPanel(lRows, `${dtStr} UTC Candle`, "SNAPSHOT", null);
        }
        else {
            const lad = state.sigData?.recentLadders?.[String(rc.time)];
            if (lad)
                showLadderPreview(lad, `${dtStr} UTC Candle`, "SNAPSHOT", null);
        }
    }
}
window.resetReplay = function () {
    state.replayBarIdx = -1;
    document.getElementById("replayBtn").classList.add("hidden");
    const sw = document.getElementById("replayScrubWrap");
    sw.classList.add("hidden");
    sw.classList.remove("flex");
    renderDefaultHud();
    renderLiveLadder();
    mainChart.applyOptions({});
};
window.stepReplay = function (dir) {
    const d = state.data;
    if (!d)
        return;
    const cur = state.replayBarIdx >= 0 ? state.replayBarIdx : d.candles.length - 1;
    const nxt = Math.max(0, Math.min(d.candles.length - 1, cur + dir));
    state.replayBarIdx = nxt;
    document.getElementById("replayBtn").classList.remove("hidden");
    const sw = document.getElementById("replayScrubWrap");
    sw.classList.remove("hidden");
    sw.classList.add("flex");
    updateScrubber(nxt);
    renderDefaultHud();
    mainChart.applyOptions({});
};
document.getElementById("replayScrub").addEventListener("input", e => {
    const idx = parseInt(e.target.value, 10);
    if (!state.data || idx < 0 || idx >= state.data.candles.length)
        return;
    state.replayBarIdx = idx;
    updateScrubber(idx);
    renderDefaultHud();
    mainChart.applyOptions({});
});
mainChart.subscribeClick((param) => {
    const d = state.data;
    if (!d || !param.time)
        return;
    const idx = state.tsToIdx.get(param.time);
    if (idx === undefined)
        return;
    state.replayBarIdx = state.replayBarIdx === idx ? -1 : idx;
    const isReplay = state.replayBarIdx >= 0;
    document.getElementById("replayBtn").classList.toggle("hidden", !isReplay);
    const sw = document.getElementById("replayScrubWrap");
    sw.classList.toggle("hidden", !isReplay);
    sw.classList.toggle("flex", isReplay);
    if (isReplay)
        updateScrubber(state.replayBarIdx);
    else
        renderLiveLadder();
    renderDefaultHud();
    mainChart.applyOptions({});
});
window.expandHistory = function (win, tf) {
    state.win = win;
    state.tf = tf;
    state.page = 0;
    state.replayBarIdx = -1;
    document.getElementById("replayBtn").classList.add("hidden");
    document.getElementById("leftEdgePrompt").classList.add("hidden");
    document.getElementById("tfGrp").querySelectorAll("button").forEach(b => b.classList.toggle("active", b.dataset.tf === tf));
    document.getElementById("winGrp").querySelectorAll("button").forEach(b => b.classList.toggle("active", b.dataset.win === win));
    syncQuickRangeHighlight();
    loadAll(true);
};
// =========================================================================
// Live Binance Futures WebSocket (@kline + @markPrice + @forceOrder + @aggTrade)
// =========================================================================
let ws = null;
let wsWatchdogTimer = 0;
let lastWsMsgMs = 0;
function connectWs() {
    if (ws) {
        ws._intentional = true;
        try {
            ws.close();
        }
        catch { }
        ws = null;
    }
    if (wsWatchdogTimer) {
        clearInterval(wsWatchdogTimer);
        wsWatchdogTimer = 0;
    }
    const bsym = (state.sym + (state.sym.endsWith("USDT") ? "" : "USDT")).toLowerCase();
    const badge = document.getElementById("wsBadge");
    badge.innerHTML = `<span class="w-1.5 h-1.5 rounded-full bg-current animate-pulse"></span> CONNECTING`;
    badge.className = "inline-flex items-center gap-1 text-[10px] font-bold px-2 py-0.5 rounded-full bg-amber-500/15 text-amber-300 border border-amber-500/30";
    state.liveLadderMap.clear();
    const streams = `${bsym}@kline_${state.tf}/${bsym}@markPrice@1s/${bsym}@forceOrder/${bsym}@aggTrade`;
    try {
        const sock = new WebSocket(`wss://fstream.binance.com/stream?streams=${streams}`);
        ws = sock;
        sock.onopen = () => {
            if (ws !== sock)
                return;
            lastWsMsgMs = Date.now();
            badge.innerHTML = `<span class="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-pulse"></span> WS LIVE`;
            badge.className = "inline-flex items-center gap-1 text-[10px] font-bold px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-300 border border-emerald-500/35";
            // F-12: Liveness watchdog triggers reconnect if socket silently hangs > 15s
            wsWatchdogTimer = window.setInterval(() => {
                if (ws !== sock) {
                    clearInterval(wsWatchdogTimer);
                    wsWatchdogTimer = 0;
                    return;
                }
                if (sock.readyState === WebSocket.OPEN && (Date.now() - lastWsMsgMs) > 15000) {
                    badge.innerHTML = `<span class="w-1.5 h-1.5 rounded-full bg-amber-400 animate-pulse"></span> STALE · RECONNECT`;
                    badge.className = "inline-flex items-center gap-1 text-[10px] font-bold px-2 py-0.5 rounded-full bg-rose-500/15 text-rose-300 border border-rose-500/30";
                    connectWs();
                }
            }, 5000);
        };
        sock.onmessage = (evt) => {
            if (ws !== sock)
                return;
            lastWsMsgMs = Date.now();
            const pkt = JSON.parse(evt.data);
            const stream = pkt.stream || "";
            const msg = pkt.data || pkt;
            if (stream.includes("@markPrice")) {
                state.lastFundingRatePct = parseFloat(msg.r || "0") * 100;
                if (msg.T)
                    state.nextFundingMs = msg.T;
                renderFundingCountdown();
                return;
            }
            if (stream.includes("@forceOrder") && msg.o) {
                const o = msg.o;
                const px = parseFloat(o.ap || o.p || "0");
                const qty = parseFloat(o.q || "0");
                const usd = px * qty;
                const sideLbl = o.S === "BUY" ? `<span class="text-emerald-400 font-bold">SHORT LIQ</span>` : `<span class="text-rose-400 font-bold">LONG LIQ</span>`;
                const tStr = new Date(msg.E || Date.now()).toISOString().slice(11, 19);
                state.forcePrints.unshift(`${sideLbl} <b>${fmtUsd(usd)}</b> @ ${fmtPx(px)} (${tStr})`);
                state.forcePrints = state.forcePrints.slice(0, 3);
                document.getElementById("forceTape").innerHTML = `Force Orders: ` + state.forcePrints.join(" &nbsp;|&nbsp; ");
                return;
            }
            if (stream.includes("@aggTrade")) {
                const px = parseFloat(msg.p || "0");
                const qty = parseFloat(msg.q || "0");
                const tick = state.fpData?.fpTick || state.liveFpTick || 0.05;
                if (px > 0 && qty > 0 && tick > 0) {
                    const rpx = Number((Math.round(px / tick) * tick).toFixed(6));
                    const cell = state.liveLadderMap.get(rpx) || { bid: 0, ask: 0 };
                    if (msg.m)
                        cell.bid += qty;
                    else
                        cell.ask += qty;
                    state.liveLadderMap.set(rpx, cell);
                    if (!state.wsTickTimer) {
                        state.wsTickTimer = window.setTimeout(() => {
                            state.wsTickTimer = 0;
                            if (state.replayBarIdx < 0 && state.selectedSigIdx < 0)
                                renderLiveLadder();
                            if (state.chartType !== "candles")
                                mainChart.applyOptions({});
                        }, 250);
                    }
                }
                return;
            }
            const k = msg.k;
            if (!k)
                return;
            const barSec = Math.floor(k.t / 1000);
            if (state.liveBarTs && barSec !== state.liveBarTs)
                state.liveLadderMap.clear();
            state.liveBarTs = barSec;
            const c = { time: barSec, open: parseFloat(k.o), high: parseFloat(k.h), low: parseFloat(k.l), close: parseFloat(k.c) };
            state.livePrice = c.close;
            const el = document.getElementById("livePrice");
            el.textContent = "$" + fmtPx(c.close, state.data?.priceStep);
            el.className = `text-[16px] font-extrabold tab-num ml-1 ${c.close >= c.open ? "text-emerald-400" : "text-rose-400"}`;
            candleSeries.update(c);
            if (state.data?.walls) {
                let sweptNow = false;
                const step = state.data.priceStep || 0;
                for (const w of state.data.walls) {
                    if (w.status === "ACTIVE" && w.price >= c.low - 0.5 * step && w.price <= c.high + 0.5 * step) {
                        w.status = "SWEPT";
                        w.reaction = "JUST_SWEPT";
                        w.hit_ts = c.time;
                        w.hit_utc = new Date(c.time * 1000).toISOString().slice(5, 16).replace("T", " ");
                        sweptNow = true;
                    }
                }
                if (sweptNow) {
                    renderWallTable();
                    for (const id of ["forceTape", "livePrice"]) {
                        const node = document.getElementById(id);
                        node.classList.remove("sweep-alert");
                        void node.offsetWidth;
                        node.classList.add("sweep-alert");
                    }
                }
            }
            evaluateLevelHits(c.high, c.low, c.close, c.time);
            mainChart.applyOptions({});
        };
        sock.onclose = () => {
            if (sock._intentional || ws !== sock)
                return;
            badge.textContent = "RECONNECTING";
            setTimeout(() => { if (ws === sock)
                connectWs(); }, 3000);
        };
        sock.onerror = () => { if (ws === sock)
            badge.textContent = "REST ONLY"; };
    }
    catch {
        badge.textContent = "REST ONLY";
    }
}
function updateTopStats(ls) {
    if (!ls)
        return;
    state.liveStats = ls;
    if (Number.isFinite(ls.pct24h)) {
        const pEl = document.getElementById("livePct24");
        pEl.textContent = (ls.pct24h >= 0 ? "+" : "") + ls.pct24h.toFixed(2) + "%";
        pEl.className = `text-[11px] font-bold tab-num px-1.5 py-0.5 rounded ${ls.pct24h >= 0 ? "bg-emerald-500/15 text-emerald-400" : "bg-rose-500/15 text-rose-400"}`;
    }
    if (ls.vol24hUsd)
        document.getElementById("topVol24").textContent = fmtUsd(ls.vol24hUsd);
    if (ls.liveOiUsd)
        document.getElementById("topOi").textContent = fmtUsd(ls.liveOiUsd);
    if (ls.nextFundingTimeMs)
        state.nextFundingMs = ls.nextFundingTimeMs;
    if (ls.fundingRatePct !== null && ls.fundingRatePct !== undefined) {
        state.lastFundingRatePct = ls.fundingRatePct;
        renderFundingCountdown();
    }
}
function renderFundingCountdown() {
    const el = document.getElementById("topFund");
    const f = state.lastFundingRatePct;
    if (f === null || f === undefined)
        return;
    let cd = "--:--:--";
    if (state.nextFundingMs > Date.now()) {
        const rem = Math.floor((state.nextFundingMs - Date.now()) / 1000);
        const h = String(Math.floor(rem / 3600)).padStart(2, "0");
        const m = String(Math.floor((rem % 3600) / 60)).padStart(2, "0");
        const s = String(rem % 60).padStart(2, "0");
        cd = `${h}:${m}:${s}`;
    }
    el.innerHTML = `<span class="${f >= 0 ? "text-emerald-400" : "text-rose-400"}">${f >= 0 ? "+" : ""}${Number(f).toFixed(4)}%</span> <span class="text-slate-400">${cd}</span>`;
}
setInterval(renderFundingCountdown, 1000);
// =========================================================================
// Render Telemetry Ribbon, Signal Study, Wall Ledger, Confluence
// =========================================================================
function renderKPIs(d) {
    const ov = d.overview, bs = d.behaviorStats, vol = d.volatility;
    document.getElementById("kLongs").textContent = fmtUsd(ov.longs);
    document.getElementById("kLongsSub").textContent = `(${bs.by_side.long.active})`;
    document.getElementById("kShorts").textContent = fmtUsd(ov.shorts);
    document.getElementById("kShortsSub").textContent = `(${bs.by_side.short.active})`;
    document.getElementById("kMax").textContent = fmtUsd(ov.largestLevel);
    document.getElementById("kStep").textContent = `(${d.rows}r)`;
    document.getElementById("kVol").textContent = `${vol.sigma_bar_pct}%`;
    document.getElementById("kBuilt").textContent = `${bs.total_walls}`;
    document.getElementById("kSwept").textContent = `(${bs.hit_rate_pct}% hit)`;
    document.getElementById("kRev").textContent = `${bs.reversal_rate_pct}%`;
    document.getElementById("kCas").textContent = `${bs.cascade_rate_pct}%`;
    const finCount = state.sigData?.study?.fin?.count;
    const finWin = state.sigData?.study?.fin?.win12Pct;
    document.getElementById("kFin").textContent = finCount !== undefined ? `${finCount} FIN` : `${bs.median_hours_to_hit}h`;
    document.getElementById("kOiCov").textContent = finWin !== null && finWin !== undefined ? `(${finWin}% W12 · OI ${d.oiCoveragePct}%)` : `(OI ${d.oiCoveragePct}%)`;
}
function renderSignalOverlayToggles() {
    const wrap = document.getElementById("sigOverlayToggles");
    wrap.innerHTML = Object.entries(SIG_COLORS).map(([key, cfg]) => {
        const on = state.enabledSigTypes.has(key);
        return `<button onclick="toggleSigType('${key}')" class="px-2 py-0.5 rounded text-[10px] font-bold cursor-pointer transition-all ${on ? cfg.badge : "bg-white/[0.04] text-slate-500"}">${cfg.label}</button>`;
    }).join("");
}
window.toggleSigType = function (t) {
    if (state.enabledSigTypes.has(t))
        state.enabledSigTypes.delete(t);
    else
        state.enabledSigTypes.add(t);
    renderSignalOverlayToggles();
    updateChartMarkers();
};
function renderSignalsStudio() {
    const sd = state.sigData;
    const grid = document.getElementById("sigStudyGrid");
    const tbody = document.getElementById("sigTbody");
    if (!sd || !sd.ok) {
        grid.innerHTML = `<div class="col-span-6 p-2 text-slate-400">Computing footprint signals...</div>`;
        return;
    }
    const order = ["fin", "trap", "abs", "exh", "div", "sdiv"];
    grid.innerHTML = order.map(k => {
        const m = sd.study?.[k];
        if (!m)
            return "";
        const cfg = SIG_COLORS[k];
        const activeFlt = state.sigFilter === k;
        return `<div onclick="setSigFilter('${k}')" title="${m.desc}" class="cursor-pointer rounded-md px-2 py-1.5 border transition-all ${activeFlt ? "bg-sky-500/15 border-sky-400/50" : "bg-[#0c121d] border-white/[0.06] hover:border-white/20"}">
      <div class="flex items-center justify-between gap-1">
        <span class="sig-badge ${cfg.badge}">${m.short}</span>
        <span class="text-[11px] font-extrabold text-slate-100 tab-num">${m.count}</span>
      </div>
      <div class="text-[10px] text-slate-300 font-semibold truncate mt-0.5">${m.name}</div>
      <div class="flex items-center justify-between text-[9.5px] text-slate-400 mt-0.5 tab-num">
        <span>W12: <b class="${(m.win12Pct ?? 0) >= 50 ? "text-emerald-400" : "text-slate-200"}">${m.win12Pct !== null ? m.win12Pct + "%" : "--"}</b></span>
        <span>Fav: <b class="text-sky-300">${m.avgFavPct !== null ? "+" + m.avgFavPct + "%" : "--"}</b></span>
      </div>
    </div>`;
    }).join("");
    const flt = state.sigFilter;
    const q = (document.getElementById("sigSearch")?.value || "").trim().toLowerCase();
    const rows = sd.signals.map((s, idx) => ({ s, idx })).filter(({ s }) => {
        if (flt === "wall" && !s.wallMatch)
            return false;
        else if (flt !== "all" && flt !== "wall" && s.t !== flt)
            return false;
        if (q) {
            const hay = `${s.short} ${s.typeName} ${s.side} ${s.price} ${s.utc} ${s.title} ${s.printStr || ""}`.toLowerCase();
            if (!hay.includes(q))
                return false;
        }
        return true;
    });
    document.getElementById("sigCountBadge").textContent = String(rows.length);
    if (state.studioTab === "signals")
        document.getElementById("drawerSubtitle").textContent = `${rows.length} signals · ${sd.fpSource} (tick ${sd.fpTick})`;
    tbody.innerHTML = rows.slice(0, 120).map(({ s, idx }) => {
        const cfg = SIG_COLORS[s.t] || SIG_COLORS.div;
        const sideCls = s.side === "buy" ? "text-emerald-400" : "text-rose-400";
        const selCls = idx === state.selectedSigIdx ? "bg-sky-500/20" : "hover:bg-white/[0.04]";
        const confTags = [
            s.wallMatch ? `<span class="px-1 py-0.5 rounded bg-amber-500/20 text-amber-300 text-[9px] font-bold">WALL ${fmtUsd(s.wallMatch.peakUsd)}</span>` : "",
            s.ema233Aligned ? `<span class="px-1 py-0.5 rounded bg-sky-500/15 text-sky-300 text-[9px] font-bold">EMA233</span>` : "",
        ].filter(Boolean).join(" ") || `<span class="text-slate-600">--</span>`;
        const fmtRet = (v) => v === null ? "--" : `<span class="${v >= 0 ? "text-emerald-400" : "text-rose-400"}">${v >= 0 ? "+" : ""}${v}%</span>`;
        return `<tr class="cursor-pointer transition-colors ${selCls}" onclick="selectSignal(${idx})">
      <td class="px-2.5 py-1 text-slate-300 whitespace-nowrap">${s.utc}</td>
      <td class="px-2 py-1"><span class="sig-badge ${cfg.badge}">${s.short}</span></td>
      <td class="px-2 py-1 font-bold ${sideCls}">${s.side.toUpperCase()}</td>
      <td class="px-2 py-1 font-bold text-slate-100">$${fmtPx(s.price)}</td>
      <td class="px-2 py-1 text-slate-300 max-w-[230px] truncate" title="${s.detail}">${s.printStr ? `<b class="text-amber-300">${s.printStr}</b> · ` : ""}${s.title}</td>
      <td class="px-2 py-1 ${s.deltaPct >= 0 ? "text-emerald-400" : "text-rose-400"}">${s.deltaPct >= 0 ? "+" : ""}${s.deltaPct}%</td>
      <td class="px-2 py-1 whitespace-nowrap">${confTags}</td>
      <td class="px-2 py-1">${fmtRet(s.fwd4Pct)}</td>
      <td class="px-2 py-1">${fmtRet(s.fwd12Pct)}</td>
      <td class="px-2 py-1 text-sky-300">${s.fav12Pct !== null ? "+" + s.fav12Pct + "%" : "--"}</td>
    </tr>`;
    }).join("");
}
window.setSigFilter = function (flt) {
    state.sigFilter = state.sigFilter === flt && flt !== "all" ? "all" : flt;
    document.getElementById("sigFilterGrp").querySelectorAll("button").forEach(b => b.classList.toggle("active", b.dataset.sflt === state.sigFilter));
    renderSignalsStudio();
};
window.selectSignal = function (idx) {
    const s = state.sigData?.signals?.[idx];
    const d = state.data;
    if (!s || !d)
        return;
    state.selectedSigIdx = state.selectedSigIdx === idx ? -1 : idx;
    if (state.selectedSigIdx >= 0) {
        const barSec = d.barMinutes * 60;
        const fromT = Math.max(d.candles[0].time, s.ts - 16 * barSec);
        const toT = Math.min(d.candles[d.candles.length - 1].time + 6 * barSec, s.ts + 16 * barSec);
        mainChart.timeScale().setVisibleRange({ from: fromT, to: toT });
        if (s.ladder) {
            const note = s.t === "fin" ? `${s.title} · ${s.detail}` : `${s.short} · ${s.title}`;
            showLadderPreview(s.ladder, `${s.utc} UTC · $${fmtPx(s.price)}`, s.short, note);
        }
        document.getElementById("hud").innerHTML = `<b class="text-violet-300">${s.typeName} (${s.side.toUpperCase()}) @ $${fmtPx(s.price)}</b> | ${s.utc} UTC · ${s.detail}`;
    }
    else {
        renderDefaultHud();
        renderLiveLadder();
    }
    renderSignalsStudio();
};
function getFilteredWalls() {
    const d = state.data;
    if (!d)
        return [];
    const flt = state.filter;
    const q = (document.getElementById("ledgerSearch")?.value || "").trim().toLowerCase();
    return d.walls.map((w, idx) => ({ w, idx })).filter(({ w }) => {
        if (flt === "active" && w.status !== "ACTIVE")
            return false;
        if (flt === "rev" && w.reaction !== "SWEEP_REVERSAL")
            return false;
        if (flt === "cas" && w.reaction !== "CASCADE_BREAK")
            return false;
        if (flt === "short" && w.side !== "short")
            return false;
        if (flt === "long" && w.side !== "long")
            return false;
        if (q) {
            const hay = `${w.side} ${w.tier} ${w.price} ${w.start_utc} ${w.hit_utc || ""} ${w.reaction}`.toLowerCase();
            if (!hay.includes(q))
                return false;
        }
        return true;
    }).sort((a, b) => b.w.start_ts - a.w.start_ts);
}
function renderWallTable() {
    const rows = getFilteredWalls();
    const tbody = document.getElementById("wallTbody");
    const totalPages = Math.max(1, Math.ceil(rows.length / state.pageSize));
    if (state.page >= totalPages)
        state.page = totalPages - 1;
    if (state.page < 0)
        state.page = 0;
    const slice = rows.slice(state.page * state.pageSize, (state.page + 1) * state.pageSize);
    document.getElementById("ledgerCount").textContent = `${rows.length}`;
    document.getElementById("pageInfo").textContent = `${state.page + 1}/${totalPages}`;
    tbody.innerHTML = slice.map(({ w, idx }) => {
        const rCls = w.status === "ACTIVE" ? "bg-yellow-500/15 text-yellow-300" : w.reaction === "SWEEP_REVERSAL" ? "bg-emerald-500/15 text-emerald-300" : w.reaction === "CASCADE_BREAK" ? "bg-rose-500/15 text-rose-300" : "bg-slate-500/15 text-slate-400";
        const sideCls = w.side === "short" ? "text-emerald-400" : "text-amber-400";
        const life = w.status === "ACTIVE" ? `${w.bars}b LIVE` : `${w.time_to_hit_h}h`;
        return `<tr class="cursor-pointer transition-colors ${idx === state.selectedWallIdx ? "bg-sky-500/20" : "hover:bg-white/[0.04]"}" onclick="selectWall(${idx})">
      <td class="px-2.5 py-1 font-bold ${sideCls}">${w.side.toUpperCase()}</td>
      <td class="px-2 py-1 text-slate-300">${w.tier}</td>
      <td class="px-2 py-1 font-bold">$${fmtPx(w.price)}</td>
      <td class="px-2 py-1 text-amber-300 font-semibold">${fmtUsd(w.peak_usd)}</td>
      <td class="px-2 py-1 text-slate-300">${w.start_utc}</td>
      <td class="px-2 py-1 text-slate-400">${w.hit_utc || "--"}</td>
      <td class="px-2 py-1">${life}</td>
      <td class="px-2 py-1"><span class="px-1.5 py-0.5 rounded text-[10px] font-bold ${rCls}">${w.reaction}</span></td>
      <td class="px-2 py-1 text-emerald-400">${w.status === "SWEPT" ? w.bounce_pct + "%" : "--"}</td>
      <td class="px-2 py-1 text-rose-400">${w.status === "SWEPT" ? w.cascade_pct + "%" : "--"}</td>
      <td class="px-2 py-1">${w.status === "SWEPT" ? w.overshoot_pct + "%" : "--"}</td>
    </tr>`;
    }).join("");
}
window.selectWall = function (idx) {
    state.selectedWallIdx = state.selectedWallIdx === idx ? -1 : idx;
    renderWallTable();
    const d = state.data;
    if (state.selectedWallIdx >= 0 && d) {
        const w = d.walls[state.selectedWallIdx];
        const barSec = d.barMinutes * 60;
        const fromT = Math.max(d.candles[0].time, w.start_ts - 8 * barSec);
        const toT = w.status === "ACTIVE" ? d.candles[d.candles.length - 1].time + 10 * barSec : Math.min(d.candles[d.candles.length - 1].time + 4 * barSec, (w.hit_ts ?? w.end_ts) + 14 * barSec);
        mainChart.timeScale().setVisibleRange({ from: fromT, to: toT });
        renderWallHud(d, w);
    }
    else
        renderDefaultHud();
    mainChart.applyOptions({});
};
function makeLevelKey(sym, side, price) {
    return `${sym.toUpperCase()}:${side.toLowerCase()}:${Number(price).toFixed(4)}`;
}
function showHitToast(title, subtitle, side) {
    const host = document.getElementById("hitToastContainer");
    if (!host)
        return;
    const card = document.createElement("div");
    const isShort = side.toLowerCase() === "short";
    card.className = `pointer-events-auto flex items-start gap-2 px-3 py-2 rounded-xl bg-[#17171b]/95 border ${isShort ? "border-[#22b07d]/60" : "border-[#ee8b2a]/65"} shadow-[0_14px_34px_rgba(0,0,0,0.65)] backdrop-blur-md text-[11px] tab-num transition-all`;
    card.innerHTML = `<span class="mt-0.5 w-2 h-2 rounded-full ${isShort ? "bg-[#22b07d]" : "bg-[#ee8b2a]"} animate-ping shrink-0"></span><div class="min-w-0"><div class="font-bold text-[#ededf0] truncate">${title}</div><div class="text-[10px] text-[#a3a3ad] truncate">${subtitle}</div></div>`;
    card.onclick = () => { toggleBottomDrawer(true, "conf"); card.remove(); };
    host.prepend(card);
    while (host.children.length > 3)
        host.lastElementChild?.remove();
    window.setTimeout(() => { card.remove(); }, 9500);
}
function evaluateLevelHits(hi, lo, close, hitTs) {
    const c = state.conf;
    if (!c || !Number.isFinite(hi) || !Number.isFinite(lo) || hi <= 0 || lo <= 0)
        return;
    const step = Number(state.data?.priceStep || 0);
    const candidates = [];
    for (const z of (c.confluences || [])) {
        candidates.push({
            price: Number(z.price),
            side: String(z.side || "short"),
            tfs: Array.isArray(z.tfs) ? z.tfs : [],
            usd: Number(z.combinedUsd || 0),
            label: `STACKED ${String(z.side || "").toUpperCase()} (${(z.tfs || []).join("+")})`,
        });
    }
    for (const tf of ["15m", "1h", "4h"]) {
        const info = c.timeframes?.[tf];
        if (!info)
            continue;
        for (const w of ([...(info.topShorts || []), ...(info.topLongs || [])])) {
            candidates.push({
                price: Number(w.price),
                side: String(w.side || "short"),
                tfs: [tf],
                usd: Number(w.peak_usd || 0),
                label: `${tf.toUpperCase()} ${String(w.side || "").toUpperCase()} TIER`,
            });
        }
    }
    let added = false;
    const utcStr = new Date((hitTs || Math.floor(Date.now() / 1000)) * 1000).toISOString().slice(11, 16);
    for (const cand of candidates) {
        if (!Number.isFinite(cand.price) || cand.price <= 0)
            continue;
        const tol = Math.max(cand.price * 0.0012, step * 1.1);
        if (cand.price >= lo - tol && cand.price <= hi + tol) {
            const k = makeLevelKey(state.sym, cand.side, cand.price);
            if (!state.hitLevelsMap.has(k)) {
                const distPct = close > 0 ? Number(((cand.price / close - 1) * 100).toFixed(2)) : 0;
                state.hitLevelsMap.set(k, {
                    key: k, sym: state.sym, price: cand.price, side: cand.side,
                    hitTs, hitUtc: utcStr, distPct, tfs: cand.tfs, usd: cand.usd, label: cand.label,
                });
                showHitToast(`LEVEL HIT · ${cand.label} $${fmtPx(cand.price)}`, `${fmtUsd(cand.usd)} liquidity zone touched @ ${utcStr} UTC`, cand.side);
                added = true;
            }
        }
    }
    if (added) {
        const dockBtn = document.getElementById("dockConfBtn");
        if (dockBtn) {
            dockBtn.classList.remove("sweep-alert");
            void dockBtn.offsetWidth;
            dockBtn.classList.add("sweep-alert");
        }
        renderConfluence();
        renderEnginePriceLines();
        mainChart.applyOptions({});
    }
}
function pinLevelOnChart(key, price, side, label, usd, tfs) {
    const already = state.selectedConfKey === key;
    if (already) {
        state.selectedConfKey = null;
        state.highlightedLevels = [];
        state.selectedWallIdx = -1;
        renderDefaultHud();
    }
    else {
        state.selectedConfKey = key;
        state.highlightedLevels = [{ key, price, side, label, usd, tfs }];
        const d = state.data;
        if (d?.walls?.length) {
            const mIdx = d.walls.findIndex(w => w.side === side && Math.abs(w.price - price) / Math.max(price, 1e-9) <= 0.006);
            state.selectedWallIdx = mIdx;
        }
        const hudEl = document.getElementById("hud");
        if (hudEl) {
            hudEl.innerHTML = `<b class="text-[#6b9bff]">PINNED LEVEL: ${label}</b> @ <b class="text-[#ee8b2a]">$${fmtPx(price, d?.priceStep)}</b> · Liq <b>${fmtUsd(usd)}</b>`;
        }
        candleSeries.priceScale().applyOptions({ autoScale: true });
        mainChart.priceScale("right").applyOptions({ autoScale: true });
    }
    renderEnginePriceLines();
    renderWallTable();
    renderConfluence();
    mainChart.applyOptions({});
}
window.selectConfluenceZone = function (idx) {
    const z = state.conf?.confluences?.[idx];
    if (!z)
        return;
    const k = makeLevelKey(state.sym, z.side, z.price);
    const tfs = Array.isArray(z.tfs) ? z.tfs : [];
    pinLevelOnChart(k, Number(z.price), String(z.side), `STACKED ${String(z.side).toUpperCase()} (${tfs.join("+")})`, Number(z.combinedUsd || 0), tfs);
};
window.selectTierLevel = function (tf, side, price, usd) {
    const k = makeLevelKey(state.sym, side, price);
    pinLevelOnChart(k, Number(price), String(side), `${tf.toUpperCase()} ${String(side).toUpperCase()} TIER`, Number(usd || 0), [tf]);
};
window.selectTierTimeframe = function (tf, win) {
    state.activeTierTf = tf;
    state.tf = tf;
    if (win)
        state.win = win;
    document.getElementById("tfGrp")?.querySelectorAll("button").forEach(b => b.classList.toggle("active", b.dataset.tf === tf));
    document.getElementById("winGrp")?.querySelectorAll("button").forEach(b => b.classList.toggle("active", b.dataset.win === state.win));
    syncQuickRangeHighlight();
    // Auto-highlight that tier's primary short + long levels right away
    const info = state.conf?.timeframes?.[tf];
    const pins = [];
    const topS = info?.topShorts?.[0];
    const topL = info?.topLongs?.[0];
    if (topS)
        pins.push({ key: makeLevelKey(state.sym, "short", topS.price), price: Number(topS.price), side: "short", label: `${tf.toUpperCase()} TOP SHORT`, usd: Number(topS.peak_usd || 0), tfs: [tf] });
    if (topL)
        pins.push({ key: makeLevelKey(state.sym, "long", topL.price), price: Number(topL.price), side: "long", label: `${tf.toUpperCase()} TOP LONG`, usd: Number(topL.peak_usd || 0), tfs: [tf] });
    if (pins.length) {
        state.selectedConfKey = pins[0].key;
        state.highlightedLevels = pins;
    }
    state.page = 0;
    state.data = null;
    state.fpData = null;
    loadAll(true);
};
window.clearLevelHighlights = function () {
    state.selectedConfKey = null;
    state.activeTierTf = null;
    state.highlightedLevels = [];
    state.selectedWallIdx = -1;
    for (const k of Array.from(state.hitLevelsMap.keys())) {
        if (k.startsWith(state.sym.toUpperCase() + ":"))
            state.hitLevelsMap.delete(k);
    }
    const host = document.getElementById("hitToastContainer");
    if (host)
        host.innerHTML = "";
    renderDefaultHud();
    renderEnginePriceLines();
    renderWallTable();
    renderConfluence();
    mainChart.applyOptions({});
};
function renderConfluence() {
    const el = document.getElementById("confPanel");
    const d = state.data, c = state.conf;
    if (!d)
        return;
    let html = "";
    if (c && c.confluences) {
        const activeHits = Array.from(state.hitLevelsMap.values()).filter(h => h.sym === state.sym);
        const badgeEl = document.getElementById("confCountBadge");
        if (badgeEl) {
            badgeEl.textContent = activeHits.length ? `${c.confluences.length} · ${activeHits.length} HIT` : String(c.confluences.length);
        }
        html += `<div class="grid grid-cols-1 md:grid-cols-2 gap-3 p-2.5">`;
        html += `<div class="bg-[#0e0e10] border border-white/[0.08] rounded-xl overflow-hidden">`;
        html += `<div class="px-3 py-1.5 bg-[#17171b] flex items-center justify-between border-b border-white/[0.06]"><span class="font-bold text-[#f5b97f]">Active Stacked Liquidity Zones (15m + 1h + 4h)</span><span class="text-[10px] text-[#84848d]">Click row to highlight on chart</span></div>`;
        if (!c.confluences.length)
            html += `<div class="px-3 py-2 text-[#84848d]">No overlapping walls within 0.45%.</div>`;
        else {
            c.confluences.forEach((z, idx) => {
                const k = makeLevelKey(state.sym, z.side, z.price);
                const isSel = state.selectedConfKey === k || state.highlightedLevels.some(h => h.key === k);
                const hitInfo = state.hitLevelsMap.get(k);
                const sCls = z.side === "short" ? "text-[#22b07d]" : "text-[#ee8b2a]";
                const rowStateCls = hitInfo
                    ? "bg-[#ee8b2a]/15 border-l-2 border-l-[#ee8b2a] ring-1 ring-inset ring-[#ee8b2a]/45 hit-level-active"
                    : isSel
                        ? "bg-[#6b9bff]/15 border-l-2 border-l-[#6b9bff] ring-1 ring-inset ring-[#6b9bff]/45"
                        : "hover:bg-white/[0.05]";
                const badges = (z.tfs || []).map((t) => `<span class="px-1.5 py-0.5 rounded bg-[#6b9bff]/15 text-[#6b9bff] text-[9.5px] font-bold mr-1">${t}</span>`).join("");
                const statusTag = hitInfo
                    ? `<span class="ml-1.5 px-1.5 py-0.5 rounded bg-[#ee8b2a] text-black text-[9px] font-extrabold uppercase">HIT LIVE ${hitInfo.hitUtc}</span>`
                    : isSel
                        ? `<span class="ml-1.5 px-1.5 py-0.5 rounded bg-[#6b9bff] text-black text-[9px] font-extrabold uppercase">PINNED</span>`
                        : "";
                html += `<div onclick="selectConfluenceZone(${idx})" class="flex justify-between items-center px-3 py-1.5 border-b border-white/[0.04] cursor-pointer transition-all ${rowStateCls}"><div><b class="${sCls}">${String(z.side).toUpperCase()}</b> <b>$${fmtPx(z.price)}</b> <span class="text-[#84848d]">(${z.distPct > 0 ? "+" : ""}${z.distPct}%)</span>${statusTag}</div><div class="flex items-center">${badges}<b class="text-[#f5b97f]">${fmtUsd(z.combinedUsd)}</b></div></div>`;
            });
        }
        html += `</div>`;
        html += `<div class="bg-[#0e0e10] border border-white/[0.08] rounded-xl overflow-hidden flex flex-col">`;
        html += `<div class="px-3 py-1.5 bg-[#17171b] flex items-center justify-between border-b border-white/[0.06]"><span class="font-bold text-[#6b9bff]">Timeframe Accuracy &amp; Current Leverage Tiers</span><span class="text-[10px] text-[#84848d]">Click TF or tier level to pin</span></div>`;
        html += `<table class="w-full text-[11px] tab-num"><thead class="bg-[#131316] text-[#84848d] text-[10px]"><tr><th class="px-2.5 py-1 text-left">TF</th><th class="px-2 py-1 text-left">Walls</th><th class="px-2 py-1 text-left">Hit%</th><th class="px-2 py-1 text-left">Rev%</th><th class="px-2 py-1 text-left">Cas%</th><th class="px-2 py-1 text-left">Bounce</th></tr></thead><tbody class="divide-y divide-white/[0.04]">`;
        for (const tf of ["15m", "1h", "4h"]) {
            const info = c.timeframes[tf];
            if (!info)
                continue;
            const b = info.behaviorStats;
            const isTfActive = state.activeTierTf === tf || state.tf === tf;
            const tfWalls = [...(info.topShorts || []), ...(info.topLongs || [])];
            const tfHasHit = tfWalls.some((w) => state.hitLevelsMap.has(makeLevelKey(state.sym, w.side, w.price)));
            const trCls = tfHasHit
                ? "bg-[#ee8b2a]/12 border-l-2 border-l-[#ee8b2a]"
                : isTfActive
                    ? "bg-[#6b9bff]/12 border-l-2 border-l-[#6b9bff]"
                    : "hover:bg-white/[0.04]";
            const tag = tfHasHit
                ? ` <span class="px-1 py-0.5 rounded bg-[#ee8b2a] text-black text-[8.5px] font-extrabold">HIT</span>`
                : isTfActive
                    ? ` <span class="px-1 py-0.5 rounded bg-[#6b9bff]/25 text-[#bcd3ff] text-[8.5px] font-bold">ACTIVE</span>`
                    : "";
            html += `<tr class="cursor-pointer transition-colors ${trCls}" onclick="selectTierTimeframe('${tf}','${info.window}')"><td class="px-2.5 py-1 font-bold text-[#ededf0]">${tf} (${info.window})${tag}</td><td class="px-2 py-1">${b.total_walls}</td><td class="px-2 py-1">${b.hit_rate_pct}%</td><td class="px-2 py-1 text-[#22b07d]">${b.reversal_rate_pct}%</td><td class="px-2 py-1 text-[#e5484d]">${b.cascade_rate_pct}%</td><td class="px-2 py-1">+${b.avg_bounce_pct}%</td></tr>`;
        }
        html += `</tbody></table>`;
        // Interactive Top Active Leverage Tier Levels for selected/active TF (uses backend topShorts/topLongs)
        const showTf = state.activeTierTf || (c.timeframes[state.tf] ? state.tf : "1h");
        const tfDetail = c.timeframes?.[showTf];
        if (tfDetail) {
            const tierLevels = [
                ...(tfDetail.topShorts || []).slice(0, 3).map((w) => ({ ...w, side: "short" })),
                ...(tfDetail.topLongs || []).slice(0, 3).map((w) => ({ ...w, side: "long" })),
            ];
            html += `<div class="px-2.5 py-2 border-t border-white/[0.06] bg-[#131316] flex flex-wrap items-center gap-1.5 tab-num">`;
            html += `<span class="text-[10px] font-bold uppercase text-[#84848d] mr-1">${showTf.toUpperCase()} Levels:</span>`;
            if (!tierLevels.length)
                html += `<span class="text-[10px] text-[#84848d]">No active tier walls.</span>`;
            for (const w of tierLevels) {
                const k = makeLevelKey(state.sym, w.side, w.price);
                const hit = state.hitLevelsMap.get(k);
                const sel = state.selectedConfKey === k || state.highlightedLevels.some(h => h.key === k);
                const chipCls = hit
                    ? "bg-[#ee8b2a] text-black border-[#ee8b2a] font-extrabold hit-level-active"
                    : sel
                        ? "bg-[#6b9bff]/25 text-[#ededf0] border-[#6b9bff] font-bold"
                        : w.side === "short"
                            ? "bg-[#22b07d]/10 text-[#22b07d] border-[#22b07d]/30 hover:bg-[#22b07d]/20"
                            : "bg-[#ee8b2a]/10 text-[#f5b97f] border-[#ee8b2a]/30 hover:bg-[#ee8b2a]/20";
                html += `<button onclick="selectTierLevel('${showTf}','${w.side}',${Number(w.price)},${Number(w.peak_usd || 0)})" class="px-2 py-0.5 rounded border text-[10px] cursor-pointer transition-all ${chipCls}">${w.side === "short" ? "S" : "L"} $${fmtPx(w.price)} · ${fmtUsd(w.peak_usd)}${hit ? " · HIT" : ""}</button>`;
            }
            html += `</div>`;
        }
        html += `</div></div>`;
    }
    el.innerHTML = html;
}
window.jumpToSetup = function (symUsdt, tfLabel) {
    const shortSym = String(symUsdt || "").replace("USDT", "");
    if (shortSym && shortSym !== state.sym) {
        state.sym = shortSym;
        state.highlightedLevels = [];
        state.selectedConfKey = null;
        state.activeTierTf = null;
        const selEl = document.getElementById("symSelect");
        if (selEl && Array.from(selEl.options).some(o => o.value === shortSym))
            selEl.value = shortSym;
    }
    if (tfLabel) {
        const tfNorm = tfLabel.toLowerCase();
        state.tf = tfNorm;
        document.getElementById("tfGrp")?.querySelectorAll("button").forEach(b => b.classList.toggle("active", b.dataset.tf === tfNorm));
        state.win = tfNorm === "4h" ? "30d" : tfNorm === "2h" || tfNorm === "1h" ? "14d" : "7d";
        document.getElementById("winGrp")?.querySelectorAll("button").forEach(b => b.classList.toggle("active", b.dataset.win === state.win));
        syncQuickRangeHighlight();
    }
    state.page = 0;
    state.data = null;
    state.fpData = null;
    loadAll(true);
};
function formatErScore(s, isV3) {
    const pm = s.per_model && typeof s.per_model === "object" ? s.per_model : {};
    const pmTxt = Object.keys(pm).length
        ? ["HuberLinear_ER", "LightGBM_Huber_ER", "XGBoost_Huber_ER", "CatBoost_Huber_ER", "PyTorch_SeqResNet_ER"]
            .filter((k) => pm[k] != null)
            .map((k) => `${k.split("_")[0]}: ${Number(pm[k]) >= 0 ? "+" : ""}${Number(pm[k]).toFixed(3)}R`)
            .join(" | ")
        : "";
    if (isV3 && s.expected_r != null) {
        const er = Number(s.expected_r);
        const votes = s.confluence_votes != null ? `${s.confluence_votes}/${s.total_models || 5}` : "";
        const cls = s.ml_pass ? "text-emerald-300 font-bold" : "text-rose-300";
        return {
            html: `<span class="${cls}">${er >= 0 ? "+" : ""}${er.toFixed(3)}R</span>${votes ? ` <span class="text-[9px] text-slate-400">(${votes})</span>` : ""}`,
            title: pmTxt,
        };
    }
    if (s.ml_prob != null) {
        const cls = s.ml_pass ? "text-emerald-300 font-bold" : "text-rose-300";
        return { html: `<span class="${cls}">${(Number(s.ml_prob) * 100).toFixed(1)}%</span>`, title: pmTxt };
    }
    return { html: "--", title: pmTxt };
}
function syncEngineSwitchUi() {
    const le = state.liveEngine || {};
    const enabled = Boolean(le.execution_enabled);
    const mt5 = le.mt5_status || {};
    const mt5Ready = Boolean(mt5.account_match && mt5.trade_allowed);
    const pnl = le.pnl_summary || {};
    const liveTot = Number(pnl.live_total_pnl_usd || 0);
    const dryTot = Number(pnl.dry_total_pnl_usd || 0);
    const btn = document.getElementById("engineSwitchBtn");
    const dot = document.getElementById("engineSwitchDot");
    const txt = document.getElementById("engineSwitchText");
    if (btn && dot && txt) {
        btn.setAttribute("aria-checked", enabled ? "true" : "false");
        if (enabled && mt5Ready) {
            btn.className = "inline-flex items-center gap-1.5 px-2.5 py-1 text-[11px] font-bold rounded-md bg-emerald-500/20 hover:bg-emerald-500/30 text-emerald-200 border border-emerald-400/50 cursor-pointer";
            dot.className = "w-2 h-2 rounded-full bg-emerald-400 animate-pulse";
            txt.textContent = "LIVE · MT5 PUNCH ON";
        }
        else if (enabled) {
            btn.className = "inline-flex items-center gap-1.5 px-2.5 py-1 text-[11px] font-bold rounded-md bg-rose-500/20 hover:bg-rose-500/30 text-rose-200 border border-rose-400/50 cursor-pointer";
            dot.className = "w-2 h-2 rounded-full bg-rose-400 animate-pulse";
            txt.textContent = `LIVE ARMED · ${mt5.reason || "WAIT MT5"}`;
        }
        else {
            btn.className = "inline-flex items-center gap-1.5 px-2.5 py-1 text-[11px] font-bold rounded-md bg-amber-500/15 hover:bg-amber-500/25 text-amber-200 border border-amber-400/40 cursor-pointer";
            dot.className = "w-2 h-2 rounded-full bg-amber-400";
            txt.textContent = "DRY RUN · LOG ONLY";
        }
    }
    const topPnl = document.getElementById("topPnlBadge");
    if (topPnl) {
        const fUsd = (v) => `${v >= 0 ? "+" : "-"}$${Math.abs(v).toFixed(2)}`;
        const lCls = liveTot >= 0 ? "text-emerald-300" : "text-rose-300";
        const dCls = dryTot >= 0 ? "text-sky-300" : "text-rose-300";
        topPnl.innerHTML = `<span class="${lCls}">Live ${fUsd(liveTot)}</span> <span class="text-slate-500">|</span> <span class="${dCls}">Dry ${fUsd(dryTot)}</span>`;
    }
}
window.toggleExecutionSwitch = async function () {
    const btn = document.getElementById("engineSwitchBtn");
    const next = !Boolean(state.liveEngine?.execution_enabled);
    const csrfTok = document.querySelector('meta[name="terminal-csrf"]')?.getAttribute("content") || "";
    if (btn)
        btn.disabled = true;
    try {
        const resp = await fetch("/api/liq/live-engine/toggle", {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "X-Terminal-Token": csrfTok,
            },
            body: JSON.stringify({ enabled: next, actor: "ui" }),
        });
        const j = await resp.json();
        if (j.ok) {
            state.liveEngine = j;
            syncEngineSwitchUi();
            renderLiveEngine();
            updateChartMarkers();
            renderEnginePriceLines();
        }
    }
    finally {
        if (btn)
            btn.disabled = false;
    }
};
window.setLiveTradeModeFilter = function (f) {
    state.liveTradeModeFilter = f;
    renderLiveEngine();
};
function renderLiveEngine() {
    syncEngineSwitchUi();
    const el = document.getElementById("liveEnginePanel");
    const le = state.liveEngine;
    if (!el || !le || !le.ok)
        return;
    const setups = le.active_setups || [];
    const ready = setups.filter(s => s.status === "READY_SETUP" || s.status === "SHADOW_OBSERVE");
    const mlReady = ready.filter(s => s.ml_pass !== false);
    const badge = document.getElementById("liveSetupBadge");
    if (badge)
        badge.textContent = String(mlReady.length || ready.length);
    const pos = le.open_positions || [];
    const ords = le.pending_orders || [];
    const dbTrades = le.db_trades || [];
    const logs = le.trading_logs || [];
    const pnl = le.pnl_summary || {};
    const mt5 = le.mt5_status || {};
    const enabled = Boolean(le.execution_enabled);
    const mt5Ready = Boolean(mt5.account_match && mt5.trade_allowed);
    const mi = le.model_info || {};
    const isV3 = Boolean(le.v3_active || mi.version === "liq_fp_ensemble_v3");
    const riskPct = le.equity_usd > 0 ? ((le.book_risk_usd / le.equity_usd) * 100).toFixed(2) : "0.00";
    const fSgn = (v) => `${v >= 0 ? "+" : "-"}$${Math.abs(v).toFixed(2)}`;
    const esc = (t) => String(t ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    const filteredTrades = state.liveTradeModeFilter === "ALL"
        ? dbTrades
        : dbTrades.filter(t => String(t.mode || "").toUpperCase() === state.liveTradeModeFilter);
    const mt5PillCls = mt5Ready
        ? "bg-emerald-500/15 text-emerald-300 border-emerald-400/35"
        : "bg-rose-500/15 text-rose-300 border-rose-400/35";
    const mt5PillTxt = mt5Ready
        ? `MT5 #${mt5.login} · ALGO GREEN`
        : `MT5 ${mt5.login ? `#${mt5.login}` : "OFFLINE"} · ${mt5.reason || "WAIT"}`;
    let html = `<div class="p-2.5 space-y-2.5">`;
    html += `<div class="flex flex-wrap items-center justify-between gap-2 px-3 py-2 bg-[#17171b] border border-white/[0.08] rounded-xl text-[11px] tab-num">`;
    html += `<div class="flex items-center gap-2 flex-wrap">
    <button onclick="toggleExecutionSwitch()" class="px-2.5 py-1 rounded-md font-bold cursor-pointer border ${enabled ? "bg-emerald-500/20 text-emerald-200 border-emerald-400/50" : "bg-amber-500/15 text-amber-200 border-amber-400/40"}">${enabled ? "SWITCH: ON (LIVE PUNCH)" : "SWITCH: OFF (DRY LOG ONLY)"}</button>
    <span class="px-2 py-0.5 rounded-md border font-semibold ${mt5PillCls}">${esc(mt5PillTxt)}</span>
    <span class="text-[#6b9bff] font-semibold">${esc(le.strategy_profile || "P3_PURE")}</span>
    <span>· Equity: <b>$${Number(le.equity_usd || 0).toFixed(2)}</b> · Risk: <b class="${Number(riskPct) > 1.0 ? "text-[#e5484d]" : "text-[#22b07d]"}">$${Number(le.book_risk_usd || 0).toFixed(2)} (${riskPct}%)</b> · Pos: <b>${pos.length}</b> · Ords: <b>${ords.length}</b></span>
  </div>`;
    html += `<div class="text-[#84848d]">SQLite Sync: ${esc(le.updated_at || "--")}</div></div>`;
    // Persistent SQLite PnL Cards
    html += `<div class="grid grid-cols-2 lg:grid-cols-4 gap-2 tab-num">
    <div class="bg-[#0e0e10] border border-white/[0.08] rounded-xl px-3 py-1.5"><div class="text-[10px] text-[#84848d] uppercase">Live Closed PnL (SQLite)</div><div class="text-[14px] font-extrabold ${Number(pnl.live_closed_pnl_usd || 0) >= 0 ? "text-[#22b07d]" : "text-[#e5484d]"}">${fSgn(Number(pnl.live_closed_pnl_usd || 0))} <span class="text-[10px] text-[#84848d] font-normal">(${pnl.live_wins || 0}W/${pnl.live_losses || 0}L · PF ${pnl.live_pf || 0})</span></div></div>
    <div class="bg-[#0e0e10] border border-white/[0.08] rounded-xl px-3 py-1.5"><div class="text-[10px] text-[#84848d] uppercase">Live Floating &amp; Open</div><div class="text-[14px] font-extrabold ${Number(pnl.live_floating_pnl_usd || 0) >= 0 ? "text-[#22b07d]" : "text-[#e5484d]"}">${fSgn(Number(pnl.live_floating_pnl_usd || 0))} <span class="text-[10px] text-[#84848d] font-normal">(${pnl.live_open || 0} open · ${pnl.live_pending || 0} pend)</span></div></div>
    <div class="bg-[#0e0e10] border border-white/[0.08] rounded-xl px-3 py-1.5"><div class="text-[10px] text-[#84848d] uppercase">Dry-Run Sim PnL (Persisted)</div><div class="text-[14px] font-extrabold ${Number(pnl.dry_total_pnl_usd || 0) >= 0 ? "text-[#6b9bff]" : "text-[#e5484d]"}">${fSgn(Number(pnl.dry_total_pnl_usd || 0))} <span class="text-[10px] text-[#84848d] font-normal">(${pnl.dry_trades || 0} sim · ${pnl.dry_wins || 0}W/${pnl.dry_losses || 0}L)</span></div></div>
    <div class="bg-[#0e0e10] border border-white/[0.08] rounded-xl px-3 py-1.5"><div class="text-[10px] text-[#84848d] uppercase">All-Time Win Rate / PF</div><div class="text-[14px] font-extrabold text-[#f5b97f]">${Number(pnl.overall_wr_pct || 0).toFixed(1)}% <span class="text-[10px] text-[#84848d] font-normal">(${pnl.overall_wins || 0}W/${pnl.overall_losses || 0}L · PF ${pnl.overall_pf || 0})</span></div></div>
  </div>`;
    html += `<div class="grid grid-cols-1 lg:grid-cols-2 gap-2.5">`;
    html += `<div class="bg-[#0e0e10] border border-white/[0.08] rounded-xl overflow-hidden">`;
    html += `<div class="px-3 py-1.5 bg-[#17171b] font-bold text-[#22b07d] border-b border-white/[0.06]">Closed-Candle Setups (${mlReady.length}/${ready.length} Active) · Click row to chart</div>`;
    html += `<table class="w-full text-[11px] tab-num"><thead class="bg-[#131316] text-[#84848d] text-[10px]"><tr><th class="px-2 py-1 text-left">Sym·TF·Setup</th><th class="px-2 py-1 text-left">Side·FP</th><th class="px-2 py-1 text-left">E[R]</th><th class="px-2 py-1 text-left">Status</th><th class="px-2 py-1 text-left">Entry / SL / TP</th><th class="px-2 py-1 text-left">Risk$</th></tr></thead><tbody class="divide-y divide-white/[0.04]">`;
    for (const s of setups) {
        const isShd = Boolean(s.shadow_observe || s.status === "SHADOW_OBSERVE");
        const stCls = isShd ? "text-purple-300 font-semibold" : (s.status === "READY_SETUP" && s.ml_pass ? "text-[#22b07d] font-bold" : s.status === "READY_SETUP" ? "text-[#f5b97f] font-semibold" : "text-[#84848d]");
        const lvl = s.entry ? `$${fmtPx(s.entry)} / $${fmtPx(s.sl)} / $${fmtPx(s.tp)}` : `Close $${fmtPx(s.close)} vs EMA233 $${fmtPx(s.ema233)}`;
        const erCell = formatErScore(s, isV3);
        const tfStr = String(s.tf || "4H");
        const setupTag = s.setup_type ? `<span class="ml-1 px-1 rounded bg-[#6b9bff]/20 text-[#bcd3ff] text-[9px]">${esc(s.setup_type)}</span>` : "";
        const shdTag = isShd ? `<span class="ml-1 px-1 rounded bg-purple-500/25 text-purple-200 text-[9px]">SHADOW</span>` : "";
        const fpList = Array.isArray(s.fp_signals_aligned) ? s.fp_signals_aligned : [];
        const fpTag = fpList.length ? `<span class="ml-1 px-1 rounded bg-[#22b07d]/20 text-[#22b07d] text-[9px]">${esc(fpList.join("+"))}</span>` : "";
        html += `<tr class="hover:bg-white/[0.05] cursor-pointer" onclick="jumpToSetup('${esc(s.sym)}','${esc(tfStr)}')"><td class="px-2 py-1 font-bold">${esc(String(s.sym || "").replace("USDT", ""))} <span class="px-1 rounded bg-[#6b9bff]/15 text-[#6b9bff] text-[9px]">${esc(tfStr)}</span>${setupTag}${shdTag}</td><td class="px-2 py-1">${esc(String(s.regime || "--").toUpperCase())}${fpTag}</td><td class="px-2 py-1" title="${esc(erCell.title)}">${erCell.html}</td><td class="px-2 py-1 ${stCls}">${esc(s.status)}</td><td class="px-2 py-1">${lvl}</td><td class="px-2 py-1">${s.target_risk_usd ? "$" + Number(s.target_risk_usd).toFixed(2) : "--"}</td></tr>`;
    }
    html += `</tbody></table></div>`;
    // Right: Persistent SQLite Trade Ledger
    html += `<div class="bg-[#0e0e10] border border-white/[0.08] rounded-xl overflow-hidden">`;
    html += `<div class="px-3 py-1.5 bg-[#17171b] flex items-center justify-between border-b border-white/[0.06]"><span class="font-bold text-[#f5b97f]">Persistent SQLite Trades (${filteredTrades.length})</span><div class="inline-flex gap-1 text-[10px]">${["ALL", "LIVE", "DRY"].map(f => `<button onclick="setLiveTradeModeFilter('${f}')" class="px-2 py-0.5 rounded cursor-pointer ${state.liveTradeModeFilter === f ? "bg-[#3861fb] text-white font-bold" : "bg-white/[0.07] text-[#a3a3ad]"}">${f}</button>`).join("")}</div></div>`;
    html += `<table class="w-full text-[11px] tab-num"><thead class="bg-[#131316] text-[#84848d] text-[10px]"><tr><th class="px-2 py-1 text-left">UTC·Mode</th><th class="px-2 py-1 text-left">Sym·TF·Setup</th><th class="px-2 py-1 text-left">Side</th><th class="px-2 py-1 text-left">Entry / SL / TP</th><th class="px-2 py-1 text-left">Status / PnL</th></tr></thead><tbody class="divide-y divide-white/[0.04]">`;
    for (const t of filteredTrades.slice(0, 30)) {
        const dt = new Date(Number(t.opened_ts || 0) * 1000).toISOString().slice(5, 16).replace("T", " ");
        const isClosed = t.status === "CLOSED" || t.status === "DRY_CLOSED";
        const pnlVal = isClosed ? Number(t.realized_pnl_usd || 0) : Number(t.unrealized_pnl_usd || 0);
        const pCls = pnlVal > 0 ? "text-[#22b07d]" : pnlVal < 0 ? "text-[#e5484d]" : "text-[#ededf0]";
        const mCls = t.mode === "LIVE" ? "bg-[#22b07d]/20 text-[#22b07d]" : "bg-[#6b9bff]/20 text-[#6b9bff]";
        html += `<tr class="hover:bg-white/[0.05] cursor-pointer" onclick="jumpToSetup('${esc(t.sym)}','${esc(t.tf || "1H")}')"><td class="px-2 py-1 text-[#a3a3ad]">${dt} <span class="px-1 rounded text-[9px] font-bold ${mCls}">${esc(t.mode)}</span></td><td class="px-2 py-1 font-bold">${esc(String(t.sym || "").replace("USDT", ""))}·${esc(t.tf)} <span class="text-[9px] text-[#84848d] font-normal">${esc(t.setup_type)}</span></td><td class="px-2 py-1">${esc(String(t.side || "").toUpperCase())} ${t.lots}</td><td class="px-2 py-1">${fmtPx(t.entry_price)} / ${fmtPx(t.trail_sl || t.sl_price)} / ${fmtPx(t.tp_price)}</td><td class="px-2 py-1 font-bold ${pCls}">${esc(t.status)} ${t.status === "PENDING" || t.status === "CANCELLED" ? "" : fSgn(pnlVal)}</td></tr>`;
    }
    if (!filteredTrades.length)
        html += `<tr><td colspan="5" class="px-2 py-2 text-[#84848d]">No LIVE or DRY trades recorded in SQLite yet.</td></tr>`;
    html += `</tbody></table></div></div>`;
    // Full-width Live Trading & Execution Log Console
    html += `<div class="bg-[#0e0e10] border border-white/[0.08] rounded-xl overflow-hidden">`;
    html += `<div class="px-3 py-1.5 bg-[#17171b] flex items-center justify-between border-b border-white/[0.06]"><span class="font-bold text-[#22b07d]">Live Trading &amp; Execution Audit Logs (${logs.length})</span><span class="text-[10px] text-[#84848d]">Persisted in engine/data/live_trades.db</span></div>`;
    html += `<div class="max-h-40 overflow-y-auto px-3 py-1.5 font-mono text-[10.5px] space-y-0.5 tab-num">`;
    for (const lg of logs.slice(0, 60)) {
        const tStr = String(lg.ts_iso || "").slice(5, 19).replace("T", " ");
        const lvCls = lg.level === "ERROR" ? "text-[#e5484d]" : lg.level === "WARN" ? "text-[#f5b97f]" : lg.level === "TRADE" ? "text-[#22b07d] font-bold" : "text-[#6b9bff]";
        const mdCls = lg.mode === "LIVE" ? "text-[#22b07d]" : "text-[#f5b97f]";
        html += `<div class="flex items-start gap-2 border-b border-white/[0.03] py-0.5"><span class="text-[#84848d] shrink-0">${esc(tStr)}</span><span class="shrink-0 font-bold ${mdCls}">[${esc(lg.mode)}]</span><span class="shrink-0 ${lvCls}">[${esc(lg.event_type)}]</span><span class="text-[#ededf0] break-all">${esc(lg.message)}</span></div>`;
    }
    if (!logs.length)
        html += `<div class="text-[#84848d] py-1">No execution logs yet.</div>`;
    html += `</div></div></div>`;
    el.innerHTML = html;
}
// =========================================================================
// Async Fetch Pipeline with AbortController & Explicit Y-Scale Reset
// =========================================================================
function applySubPaneData(d) {
    if (!d)
        return;
    const showLiqs = state.subMode === "all" || state.subMode === "liqs";
    const showOi = state.subMode === "oicvd";
    const showWt = state.subMode === "all" || state.subMode === "wt";
    sweptLongSeries.setData(showLiqs ? d.candles.map((c) => ({ time: c.time, value: c.synthLongLiqUsd ?? c.sweptLongUsd ?? 0, color: "#22b07d" })) : []);
    sweptShortSeries.setData(showLiqs ? d.candles.map((c) => ({ time: c.time, value: -(c.synthShortLiqUsd ?? c.sweptShortUsd ?? 0), color: "#ea580c" })) : []);
    const lc = d.candles[d.candles.length - 1];
    const subHud = document.getElementById("subLiqHud");
    if (subHud && lc) {
        const ll = Number(lc.synthLongLiqUsd ?? lc.sweptLongUsd ?? 0);
        const sl = Number(lc.synthShortLiqUsd ?? lc.sweptShortUsd ?? 0);
        subHud.innerHTML = showOi
            ? `<span class="text-[#38bdf8] font-semibold">Taker CVD &amp; OI Birth Inflow</span>`
            : `&lt;Legend&gt; Aggregated Liquidations &nbsp;<span class="text-[#22b07d]">Long ${fmtUsd(ll)}</span> &nbsp;<span class="text-[#ea580c]">Short ${fmtUsd(sl)}</span>`;
    }
    const wtHud = document.getElementById("wtHud");
    if (wtHud && lc) {
        const w1 = Number(lc.wt1 ?? 0).toFixed(1);
        const w2 = Number(lc.wt2 ?? 0).toFixed(1);
        wtHud.innerHTML = `WaveTrend (10,21,4) &nbsp;<span class="text-[#38bdf8]">WT1 ${w1}</span> &nbsp;<span class="text-[#ef5350]">WT2 ${w2}</span>`;
    }
    doiSeries.setData(showOi ? d.candles.map((c) => ({
        time: c.time, value: c.doiUsd, color: c.isBirth ? "#fbbf24" : (c.doiUsd >= 0 ? "rgba(56,189,248,0.42)" : "rgba(148,163,184,0.28)"),
    })) : []);
    cvdSeries.setData(showOi ? d.candles.map((c) => ({ time: c.time, value: c.cvd })) : []);
    wtHistSeries.setData(showWt ? d.candles.map((c) => {
        const h = Number(c.wtHist ?? 0);
        return { time: c.time, value: h, color: h >= 0 ? "rgba(16,185,129,0.72)" : "rgba(249,115,22,0.72)" };
    }) : []);
    wt1Series.setData(showWt ? d.candles.map((c) => ({ time: c.time, value: Number(c.wt1 ?? 0) })) : []);
    wt2Series.setData(showWt ? d.candles.map((c) => ({ time: c.time, value: Number(c.wt2 ?? 0) })) : []);
}
async function loadChart(forceFit = false) {
    const mySeq = ++state.chartSeq;
    if (chartAbort)
        chartAbort.abort();
    chartAbort = new AbortController();
    const syncEl = document.getElementById("syncChip");
    if (state.data)
        syncEl.classList.remove("hidden");
    else if (state.selectedWallIdx < 0 && state.replayBarIdx < 0) {
        document.getElementById("hud").textContent = `Constructing ${state.sym} ${state.tf} (${state.win}) Model ${state.model}...`;
    }
    try {
        const resp = await fetch(`/api/liq/chart?sym=${encodeURIComponent(state.sym)}&tf=${state.tf}&window=${state.win}&model=${state.model}&mode=${state.mode}`, { signal: chartAbort.signal });
        const d = await resp.json();
        if (mySeq !== state.chartSeq || !d.ok)
            return;
        const prevRange = !forceFit ? mainChart.timeScale().getVisibleLogicalRange() : null;
        state.data = d;
        state.livePrice = d.lastPrice;
        if (forceFit) {
            state.selectedWallIdx = -1;
            state.selectedSigIdx = -1;
            state.replayBarIdx = -1;
            document.getElementById("replayBtn").classList.add("hidden");
            const sw = document.getElementById("replayScrubWrap");
            sw.classList.add("hidden");
            sw.classList.remove("flex");
        }
        const tsMap = new Map();
        for (let i = 0; i < d.candles.length; i++)
            tsMap.set(d.candles[i].time, i);
        state.tsToIdx = tsMap;
        const chMap = new Map();
        for (let k = 0; k < (d.heatCells || []).length; k++) {
            const cell = d.heatCells[k];
            let arr = chMap.get(cell[0]);
            if (!arr) {
                arr = [];
                chMap.set(cell[0], arr);
            }
            arr.push([cell[1], cell[3]]);
        }
        state.colHeatMap = chMap;
        updateTopStats(d.liveStats);
        document.getElementById("spanBadge").textContent = `${d.spanStartUtc || ""} → ${d.spanEndUtc || ""} (${d.bars}b)`;
        const el = document.getElementById("livePrice");
        el.textContent = "$" + fmtPx(d.lastPrice, d.priceStep);
        const lastC = d.candles[d.candles.length - 1];
        el.className = `text-[16px] font-extrabold tab-num ml-1 ${lastC.close >= lastC.open ? "text-emerald-400" : "text-rose-400"}`;
        const hideCandles = state.chartType !== "candles";
        candleSeries.applyOptions({
            visible: true,
            upColor: hideCandles ? "rgba(0,0,0,0)" : "#22b07d",
            downColor: hideCandles ? "rgba(0,0,0,0)" : "#e5484d",
            wickUpColor: hideCandles ? "rgba(0,0,0,0)" : "#22b07d",
            wickDownColor: hideCandles ? "rgba(0,0,0,0)" : "#e5484d",
            priceFormat: { type: "price", precision: d.lastPrice >= 1000 ? 1 : d.lastPrice >= 20 ? 2 : 4, minMove: d.lastPrice >= 1000 ? 0.1 : 0.01 },
        });
        candleSeries.setData(d.candles.map((c) => ({ time: c.time, open: c.open, high: c.high, low: c.low, close: c.close })));
        const e89 = calcEmaSeries(d.candles, 89);
        const e233 = calcEmaSeries(d.candles, 233);
        state.lastEma89 = e89.length ? e89[e89.length - 1].value : null;
        state.lastEma233 = e233.length ? e233[e233.length - 1].value : null;
        ema89Series.setData(e89);
        ema233Series.setData(e233);
        ema89Series.applyOptions({ visible: state.showEmaRibbon });
        ema233Series.applyOptions({ visible: state.showEmaRibbon });
        applySubPaneData(d);
        if (forceFit) {
            if (state.chartType !== "candles" && d.candles.length > 20) {
                mainChart.timeScale().setVisibleLogicalRange({ from: Math.max(0, d.candles.length - 14), to: d.candles.length + 2 });
                resetAllScales(false);
            }
            else {
                resetAllScales(true);
            }
        }
        else if (prevRange)
            mainChart.timeScale().setVisibleLogicalRange(prevRange);
        if (lastC)
            evaluateLevelHits(lastC.high, lastC.low, lastC.close, lastC.time);
        renderDefaultHud();
        renderKPIs(d);
        renderWallTable();
        renderConfluence();
        updateChartMarkers();
        renderEnginePriceLines();
        mainChart.applyOptions({});
    }
    catch (e) {
        const safeMsg = String(e?.message || e || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
        if (e?.name !== "AbortError")
            document.getElementById("hud").innerHTML = `<span class="text-rose-400">Load error: ${safeMsg}</span>`;
    }
    finally {
        syncEl.classList.add("hidden");
    }
}
async function loadFootprintBars(startTs, endTs) {
    if (fpAbort)
        fpAbort.abort();
    fpAbort = new AbortController();
    let q = `/api/liq/fp?sym=${encodeURIComponent(state.sym)}&tf=${state.tf}&window=${state.win}&model=${state.model}&mode=${state.mode}`;
    if (startTs !== undefined && endTs !== undefined)
        q += `&start=${startTs}&end=${endTs}`;
    try {
        const resp = await fetch(q, { signal: fpAbort.signal });
        const j = await resp.json();
        if (j.ok) {
            if (!state.fpData || startTs === undefined) {
                state.fpData = { fpTick: j.fpTick, fpSource: j.fpSource, coveredBars: j.coveredBars, bars: j.bars || {} };
            }
            else {
                Object.assign(state.fpData.bars, j.bars || {});
                state.fpData.coveredBars = Object.keys(state.fpData.bars).length;
            }
            if (j.fpTick > 0)
                state.liveFpTick = j.fpTick;
            renderDefaultHud();
            mainChart.applyOptions({});
        }
    }
    catch { }
}
async function loadSignals() {
    if (sigAbort)
        sigAbort.abort();
    sigAbort = new AbortController();
    try {
        const resp = await fetch(`/api/liq/signals?sym=${encodeURIComponent(state.sym)}&tf=${state.tf}&window=${state.win}&model=${state.model}&mode=${state.mode}`, { signal: sigAbort.signal });
        const sd = await resp.json();
        if (sd.ok) {
            state.sigData = sd;
            if (sd.fpTick > 0)
                state.liveFpTick = sd.fpTick;
            renderSignalsStudio();
            updateChartMarkers();
            if (state.data)
                renderKPIs(state.data);
            renderDefaultHud();
            if (state.liveLadderMap.size === 0 && sd.recentLadders) {
                const keys = Object.keys(sd.recentLadders).sort();
                const lastKey = keys[keys.length - 1];
                if (lastKey)
                    showLadderPreview(sd.recentLadders[lastKey], `${state.sym} Latest Closed (step ${sd.fpTick})`, "CLOSED", null);
            }
        }
    }
    catch { }
}
async function loadConfluence() {
    if (confAbort)
        confAbort.abort();
    confAbort = new AbortController();
    try {
        const resp = await fetch(`/api/liq/confluence?sym=${encodeURIComponent(state.sym)}&model=${state.model}&mode=${state.mode}`, { signal: confAbort.signal });
        state.conf = await resp.json();
        const lc = state.data?.candles?.[state.data.candles.length - 1];
        if (lc)
            evaluateLevelHits(lc.high, lc.low, lc.close, lc.time);
        renderConfluence();
        renderEnginePriceLines();
    }
    catch { }
}
async function loadLiveEngine() {
    try {
        const resp = await fetch(`/api/liq/live-engine`);
        state.liveEngine = await resp.json();
        renderLiveEngine();
        updateChartMarkers();
        renderEnginePriceLines();
    }
    catch { }
}
async function loadAll(fit = false) {
    state.lastFpSpanKey = "";
    connectWs();
    const tasks = [loadChart(fit), loadSignals(), loadConfluence(), loadLiveEngine()];
    if (state.chartType !== "candles")
        tasks.push(loadFootprintBars());
    await Promise.all(tasks);
}
// =========================================================================
// Controls Binding & Shortcuts
// =========================================================================
function bindGroup(id, attr, cb) {
    document.getElementById(id).querySelectorAll("button").forEach(btn => {
        btn.onclick = () => {
            document.getElementById(id).querySelectorAll("button").forEach(b => b.classList.remove("active"));
            btn.classList.add("active");
            cb(btn.getAttribute(attr));
        };
    });
}
function syncQuickRangeHighlight() {
    document.getElementById("quickRangeGrp").querySelectorAll("button").forEach(b => {
        b.classList.toggle("active", b.dataset.qtf === state.tf && b.dataset.qwin === state.win);
    });
}
window.setTf = function (tf) {
    state.tf = tf;
    document.getElementById("tfGrp").querySelectorAll("button").forEach(b => b.classList.toggle("active", b.dataset.tf === tf));
    syncQuickRangeHighlight();
    loadAll(true);
};
function setSubMode(next) {
    const prevVis = mainChart.timeScale().getVisibleLogicalRange();
    state.subMode = next;
    const b = document.getElementById("subBtn");
    b.classList.toggle("active", state.subMode !== "off");
    b.textContent = `Sub: ${state.subMode.toUpperCase()}`;
    subEl.style.display = (state.subMode !== "off" && state.subMode !== "wt") ? "block" : "none";
    wtEl.style.display = (state.subMode === "all" || state.subMode === "wt") ? "block" : "none";
    if (state.data)
        applySubPaneData(state.data);
    requestAnimationFrame(() => {
        if (mainEl.clientWidth > 0 && mainEl.clientHeight > 0)
            mainChart.resize(mainEl.clientWidth, mainEl.clientHeight);
        if (subEl.clientWidth > 0 && subEl.clientHeight > 0)
            subChart.resize(subEl.clientWidth, subEl.clientHeight);
        if (wtEl.clientWidth > 0 && wtEl.clientHeight > 0)
            wtChart.resize(wtEl.clientWidth, wtEl.clientHeight);
        if (prevVis) {
            syncing = true;
            mainChart.timeScale().setVisibleLogicalRange(prevVis);
            subChart.timeScale().setVisibleLogicalRange(prevVis);
            wtChart.timeScale().setVisibleLogicalRange(prevVis);
            syncing = false;
        }
    });
}
function toggleEmaRibbon() {
    state.showEmaRibbon = !state.showEmaRibbon;
    const b = document.getElementById("emaBtn");
    b.classList.toggle("active", state.showEmaRibbon);
    b.textContent = `EMA: ${state.showEmaRibbon ? "ON" : "OFF"}`;
    ema89Series.applyOptions({ visible: state.showEmaRibbon });
    ema233Series.applyOptions({ visible: state.showEmaRibbon });
    renderDefaultHud();
}
function toggleKeyLevels() { state.showKeyLevels = !state.showKeyLevels; const b = document.getElementById("lvlBtn"); b.classList.toggle("active", state.showKeyLevels); b.textContent = `Levels: ${state.showKeyLevels ? "ON" : "OFF"}`; document.getElementById("railLevelsBtn")?.classList.toggle("active", state.showKeyLevels); mainChart.applyOptions({}); }
function toggleProfile() { state.showProfile = !state.showProfile; const b = document.getElementById("profBtn"); b.classList.toggle("active", state.showProfile); b.textContent = `Profile: ${state.showProfile ? "ON" : "OFF"}`; document.getElementById("railProfileBtn")?.classList.toggle("active", state.showProfile); mainChart.applyOptions({}); }
function toggleSignals() { state.showSignals = !state.showSignals; const b = document.getElementById("sigBtn"); b.classList.toggle("active", state.showSignals); b.textContent = `Signals: ${state.showSignals ? "ON" : "OFF"}`; document.getElementById("railSignalsBtn")?.classList.toggle("active", state.showSignals); updateChartMarkers(); }
function toggleSub() { const order = ["all", "liqs", "wt", "oicvd", "off"]; setSubMode(order[(order.indexOf(state.subMode) + 1) % order.length]); document.getElementById("railSubBtn")?.classList.toggle("active", state.subMode !== "off"); }
function toggleFpDrawer() {
    state.showFpDrawer = !state.showFpDrawer;
    document.getElementById("fpDrawerBtn").classList.toggle("active", state.showFpDrawer);
    document.getElementById("railDrawerBtn")?.classList.toggle("active", state.showFpDrawer);
    const drawer = document.getElementById("fpDrawer");
    drawer.classList.toggle("lg:flex", state.showFpDrawer);
    drawer.classList.toggle("hidden", !state.showFpDrawer);
    requestAnimationFrame(() => { if (mainEl.clientWidth > 0 && mainEl.clientHeight > 0)
        mainChart.resize(mainEl.clientWidth, mainEl.clientHeight); });
}
const sel = document.getElementById("symSelect");
sel.innerHTML = SYMBOLS.map(s => `<option value="${s}" ${s === state.sym ? "selected" : ""}>${s}USDT</option>`).join("");
sel.onchange = () => { state.sym = sel.value; state.highlightedLevels = []; state.selectedConfKey = null; state.activeTierTf = null; state.page = 0; state.data = null; state.fpData = null; loadAll(true); };
function applyCustomSym() {
    const v = document.getElementById("customSym").value.trim().toUpperCase().replace("USDT", "");
    if (!v)
        return;
    state.sym = v;
    state.highlightedLevels = [];
    state.selectedConfKey = null;
    state.activeTierTf = null;
    state.page = 0;
    state.data = null;
    state.fpData = null;
    loadAll(true);
}
// Left Vertical Legend Rail Sync Bindings
const syncRailChartStyle = (ct) => {
    document.getElementById("railCandlesBtn")?.classList.toggle("active", ct === "candles");
    document.getElementById("railFpBtn")?.classList.toggle("active", ct !== "candles");
};
document.getElementById("railCandlesBtn")?.addEventListener("click", () => { applyChartType("candles"); syncRailChartStyle("candles"); });
document.getElementById("railFpBtn")?.addEventListener("click", () => { const nxt = state.chartType === "footprint" ? "fp_liq" : "footprint"; applyChartType(nxt); syncRailChartStyle(nxt); });
document.getElementById("railLevelsBtn")?.addEventListener("click", toggleKeyLevels);
document.getElementById("railProfileBtn")?.addEventListener("click", toggleProfile);
document.getElementById("railSignalsBtn")?.addEventListener("click", toggleSignals);
document.getElementById("railSubBtn")?.addEventListener("click", toggleSub);
document.getElementById("railConfBtn")?.addEventListener("click", () => toggleBottomDrawer(true, "conf"));
document.getElementById("railClearHighlightsBtn")?.addEventListener("click", () => window.clearLevelHighlights());
document.getElementById("railAutoBtn")?.addEventListener("click", () => resetAllScales(true));
document.getElementById("railDrawerBtn")?.addEventListener("click", toggleFpDrawer);
setInterval(() => {
    const clk = document.getElementById("liveClock");
    if (clk)
        clk.textContent = new Date().toISOString().slice(11, 19) + " UTC";
}, 1000);
document.getElementById("engineSwitchBtn").onclick = () => window.toggleExecutionSwitch();
document.getElementById("topPnlBadge").onclick = () => toggleBottomDrawer(true, "live");
document.getElementById("goCustomBtn").onclick = applyCustomSym;
document.getElementById("customSym").addEventListener("keydown", e => { if (e.key === "Enter")
    applyCustomSym(); });
document.getElementById("zoomFpBtn").onclick = zoomIntoFootprintSpace;
document.getElementById("zenBtn").onclick = toggleZenMode;
document.getElementById("autoScaleBtn").onclick = () => resetAllScales(true);
document.getElementById("refreshBtn").onclick = () => loadAll(true);
document.getElementById("emaBtn").onclick = toggleEmaRibbon;
document.getElementById("lvlBtn").onclick = toggleKeyLevels;
document.getElementById("profBtn").onclick = toggleProfile;
document.getElementById("sigBtn").onclick = toggleSignals;
document.getElementById("subBtn").onclick = toggleSub;
document.getElementById("fpDrawerBtn").onclick = toggleFpDrawer;
document.getElementById("replayBtn").onclick = () => window.resetReplay();
document.getElementById("stepPrevBtn").onclick = () => window.stepReplay(-1);
document.getElementById("stepNextBtn").onclick = () => window.stepReplay(1);
document.getElementById("sigSearch").addEventListener("input", renderSignalsStudio);
document.getElementById("ledgerSearch").addEventListener("input", () => { state.page = 0; renderWallTable(); });
document.getElementById("prevPageBtn").onclick = () => { if (state.page > 0) {
    state.page--;
    renderWallTable();
} };
document.getElementById("nextPageBtn").onclick = () => { if ((state.page + 1) * state.pageSize < getFilteredWalls().length) {
    state.page++;
    renderWallTable();
} };
document.getElementById("csvBtn").onclick = () => {
    const d = state.data;
    if (!d)
        return;
    const rows = getFilteredWalls();
    const hdr = ["side", "tier", "price", "peak_usd", "start_utc", "hit_utc", "bars", "time_to_hit_h", "status", "reaction", "bounce_pct", "cascade_pct", "overshoot_pct"];
    const lines = [hdr.join(",")].concat(rows.map(({ w }) => hdr.map(k => JSON.stringify(w[k] ?? "")).join(",")));
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8;" }));
    a.download = `${d.sym}_${d.tf}_${d.window}_liq_ledger.csv`;
    a.click();
};
// Explicit Bottom Tab Controls + Drawer Sizing
document.getElementById("dockSignalsBtn").onclick = () => toggleBottomDrawer(state.drawerOpen && state.studioTab === "signals" ? false : true, "signals");
document.getElementById("dockWallsBtn").onclick = () => toggleBottomDrawer(state.drawerOpen && state.studioTab === "walls" ? false : true, "walls");
document.getElementById("dockConfBtn").onclick = () => toggleBottomDrawer(state.drawerOpen && state.studioTab === "conf" ? false : true, "conf");
document.getElementById("dockLiveBtn").onclick = () => toggleBottomDrawer(state.drawerOpen && state.studioTab === "live" ? false : true, "live");
document.getElementById("loadBottomBtn").onclick = async () => {
    toggleBottomDrawer(true, state.studioTab);
    await Promise.all([loadSignals(), loadConfluence(), loadLiveEngine()]);
};
document.getElementById("drawerCloseBtn").onclick = () => toggleBottomDrawer(false);
document.getElementById("drawerTallBtn").onclick = () => {
    state.drawerTall = !state.drawerTall;
    const bd = document.getElementById("bottomDrawer");
    bd.classList.toggle("h-[315px]", !state.drawerTall);
    bd.classList.toggle("h-[440px]", state.drawerTall);
    document.getElementById("drawerTallBtn").textContent = state.drawerTall ? "Compact" : "Tall";
    requestAnimationFrame(() => { if (mainEl.clientWidth > 0 && mainEl.clientHeight > 0)
        mainChart.resize(mainEl.clientWidth, mainEl.clientHeight); });
};
document.getElementById("chartTypeGrp").querySelectorAll("button").forEach(btn => {
    btn.onclick = () => applyChartType(btn.dataset.ctype);
});
bindGroup("tfGrp", "data-tf", tf => { state.tf = tf; state.page = 0; state.fpData = null; syncQuickRangeHighlight(); loadAll(true); });
bindGroup("winGrp", "data-win", w => { state.win = w; state.page = 0; state.fpData = null; syncQuickRangeHighlight(); Promise.all([loadChart(true), loadSignals(), state.chartType !== "candles" ? loadFootprintBars() : Promise.resolve()]); });
bindGroup("modGrp", "data-mod", m => { state.model = Number(m); state.page = 0; loadAll(false); });
bindGroup("modeGrp", "data-mode", md => { state.mode = md; loadAll(false); });
bindGroup("lensGrp", "data-lens", ln => { state.lens = ln; mainChart.applyOptions({}); });
bindGroup("sensGrp", "data-sens", sn => { state.sensitivity = sn; mainChart.applyOptions({}); });
bindGroup("filterGrp", "data-flt", flt => { state.filter = flt; state.page = 0; renderWallTable(); });
bindGroup("sigFilterGrp", "data-sflt", flt => { state.sigFilter = flt; renderSignalsStudio(); });
document.getElementById("quickRangeGrp").querySelectorAll("button").forEach(btn => {
    btn.onclick = () => {
        document.getElementById("quickRangeGrp").querySelectorAll("button").forEach(b => b.classList.remove("active"));
        btn.classList.add("active");
        const qtf = btn.dataset.qtf, qwin = btn.dataset.qwin;
        state.tf = qtf;
        state.win = qwin;
        state.page = 0;
        state.fpData = null;
        document.getElementById("tfGrp").querySelectorAll("button").forEach(b => b.classList.toggle("active", b.dataset.tf === qtf));
        document.getElementById("winGrp").querySelectorAll("button").forEach(b => b.classList.toggle("active", b.dataset.win === qwin));
        loadAll(true);
    };
});
document.addEventListener("keydown", e => {
    const tag = e.target?.tagName;
    if (tag === "INPUT" || tag === "SELECT")
        return;
    if (e.key === "ArrowLeft") {
        e.preventDefault();
        window.stepReplay(-1);
    }
    else if (e.key === "ArrowRight") {
        e.preventDefault();
        window.stepReplay(1);
    }
    else if (e.key === " ") {
        e.preventDefault();
        if (state.replayBarIdx >= 0)
            window.resetReplay();
        else if (state.data) {
            state.replayBarIdx = state.data.candles.length - 2;
            document.getElementById("replayBtn").classList.remove("hidden");
            const sw = document.getElementById("replayScrubWrap");
            sw.classList.remove("hidden");
            sw.classList.add("flex");
            updateScrubber(state.replayBarIdx);
            renderDefaultHud();
            mainChart.applyOptions({});
        }
    }
    else if (e.key === "e" || e.key === "E")
        toggleEmaRibbon();
    else if (e.key === "k" || e.key === "K")
        toggleKeyLevels();
    else if (e.key === "p" || e.key === "P")
        toggleProfile();
    else if (e.key === "s" || e.key === "S")
        toggleSignals();
    else if (e.key === "f" || e.key === "F")
        zoomIntoFootprintSpace();
    else if (e.key === "z" || e.key === "Z")
        toggleZenMode();
    else if (e.key === "a" || e.key === "A")
        resetAllScales(true);
});
async function refreshLiveStats() {
    try {
        const r = await fetch(`/api/liq/live?sym=${encodeURIComponent(state.sym)}`);
        const j = await r.json();
        if (j.ok)
            updateTopStats(j);
    }
    catch { }
}
renderSignalOverlayToggles();
loadAll(true);
setInterval(() => loadChart(false), 15000);
setInterval(() => loadSignals(), 30000);
setInterval(refreshLiveStats, 5000);
setInterval(() => loadLiveEngine(), 25000);

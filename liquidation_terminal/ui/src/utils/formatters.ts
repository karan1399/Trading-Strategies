export function fmtUsd(v: number): string {
  if (!Number.isFinite(v)) return "$0";
  const a = Math.abs(v);
  const s = v < 0 ? "-" : "";
  if (a >= 1e9) return `${s}$${(a / 1e9).toFixed(2)}B`;
  if (a >= 1e6) return `${s}$${(a / 1e6).toFixed(2)}M`;
  if (a >= 1e3) return `${s}$${(a / 1e3).toFixed(1)}K`;
  return `${s}$${a.toFixed(0)}`;
}

export function fmtPx(p: number | null | undefined, step?: number, decimalsOverride?: number): string {
  if (p === null || p === undefined || !Number.isFinite(p)) return "--";
  if (decimalsOverride != null && decimalsOverride >= 0) {
    return p.toFixed(Math.min(8, decimalsOverride));
  }
  const stepDec = step && step > 0 && step < 1
    ? Math.min(8, Math.max(0, Math.ceil(-Math.log10(step) - 1e-9)))
    : 0;
  let dec = 5;
  if (p >= 1000) dec = 1;
  else if (p >= 50) dec = p >= 100 && p <= 260 ? 3 : 2;
  else if (p >= 1) dec = 4;
  else if (p < 0.0001) dec = 8;
  else if (p < 0.01) dec = 7;
  else if (p < 0.1) dec = 6;
  return p.toFixed(Math.min(8, Math.max(dec, stepDec)));
}

export function fmtQtyCompact(v: number): string {
  const a = Math.abs(v);
  if (a === 0) return "0";
  if (a >= 1e6) return (v / 1e6).toFixed(1) + "M";
  if (a >= 1e3) return (v / 1e3).toFixed(1) + "K";
  if (a >= 10) return v.toFixed(0);
  if (a >= 1) return v.toFixed(1);
  return v.toFixed(2);
}

export function fmtFpCell(v: number, tight: boolean): string {
  const a = Math.abs(v);
  if (a === 0) return "0";
  if (tight && a >= 1e4 && a < 1e6) return Math.round(v / 1e3) + "K";
  return fmtQtyCompact(v);
}

export function roundThrUi(val: number): number {
  if (!(val > 0)) return 1;
  const t = Math.pow(10, Math.floor(Math.log10(val)));
  const s = val / t;
  const m = s <= 1 ? 1 : s <= 2 ? 2 : s <= 2.5 ? 2.5 : s <= 5 ? 5 : 10;
  return Number((m * t).toPrecision(8));
}

export function tickIdxHalfUp(px: number, step: number): number {
  if (!(step > 0)) return 0;
  return Math.floor(px / step + 0.5 + 1e-12);
}

export function binPriceHalfUp(px: number, step: number, decimals = 8): number {
  if (!(step > 0)) return Number(px.toFixed(decimals));
  return Number((tickIdxHalfUp(px, step) * step).toFixed(decimals));
}

export interface ComputedLadderMetrics {
  poc: number;
  vah: number;
  val: number;
  vol: number;
  delta: number;
  deltaPct: number;
  minDelta: number;
  maxDelta: number;
  zeroTop: boolean;
  zeroBot: boolean;
  unfinishedTop: boolean;
  unfinishedBot: boolean;
  buyImbSet: Set<number>;
  sellImbSet: Set<number>;
  stackedBuy: [number, number, number][];
  stackedSell: [number, number, number][];
}

export function computeLadderAnalytics(
  rows: [number, number, number][],
  tick: number,
  closePx = 0,
  imbRatio = 3.0,
  stackMin = 3,
  vaPct = 0.70,
  intraMinMax?: [number, number] | null,
): ComputedLadderMetrics {
  const m = rows.length;
  if (m === 0) {
    return {
      poc: closePx, vah: closePx, val: closePx,
      vol: 0, delta: 0, deltaPct: 0, minDelta: 0, maxDelta: 0,
      zeroTop: false, zeroBot: false, unfinishedTop: false, unfinishedBot: false,
      buyImbSet: new Set(), sellImbSet: new Set(), stackedBuy: [], stackedSell: [],
    };
  }
  const step = Math.max(tick, 1e-8);
  const rowVols = new Array<number>(m);
  let totBid = 0;
  let totAsk = 0;
  let pocIdx = 0;
  let pocVol = -1;

  for (let i = 0; i < m; i++) {
    const [px, bq, aq] = rows[i];
    totBid += bq;
    totAsk += aq;
    const rv = bq + aq;
    rowVols[i] = rv;
    if (
      rv > pocVol ||
      (Math.abs(rv - pocVol) <= 1e-12 && closePx > 0 && Math.abs(px - closePx) < Math.abs(rows[pocIdx][0] - closePx))
    ) {
      pocVol = rv;
      pocIdx = i;
    }
  }

  const totVol = totBid + totAsk;
  const delta = totAsk - totBid;
  const deltaPct = totVol > 0 ? (delta / totVol) * 100 : 0;

  // 1. 70% Value Area (CME / Sierra Chart dual-row expansion from POC)
  const targetVa = Math.max(0, Math.min(1, vaPct)) * totVol;
  let loI = pocIdx;
  let hiI = pocIdx;
  let accVa = rowVols[pocIdx];
  while (accVa + 1e-12 < targetVa && (loI > 0 || hiI < m - 1)) {
    const upCnt = Math.min(2, m - 1 - hiI);
    const dnCnt = Math.min(2, loI);
    if (upCnt === 0) {
      for (let k = loI - dnCnt; k < loI; k++) accVa += rowVols[k];
      loI -= dnCnt;
    } else if (dnCnt === 0) {
      for (let k = hiI + 1; k <= hiI + upCnt; k++) accVa += rowVols[k];
      hiI += upCnt;
    } else {
      let upV = 0;
      let dnV = 0;
      for (let k = hiI + 1; k <= hiI + upCnt; k++) upV += rowVols[k];
      for (let k = loI - dnCnt; k < loI; k++) dnV += rowVols[k];
      if (upV >= dnV) {
        hiI += upCnt;
        accVa += upV;
      } else {
        loI -= dnCnt;
        accVa += dnV;
      }
    }
  }

  // 2. Diagonal Bid/Ask Imbalance & Stacked Imbalance Zones (>= 3 rows)
  const ratio = Math.max(1.2, imbRatio);
  const minSigQty = Math.max(1e-6, 0.015 * (totVol / Math.max(1, m)));
  const maxAdjGap = step * 1.55;
  const buyFlags = new Array<boolean>(m).fill(false);
  const sellFlags = new Array<boolean>(m).fill(false);
  const buyImbSet = new Set<number>();
  const sellImbSet = new Set<number>();

  for (let i = 0; i < m; i++) {
    const [pxI, bidI, askI] = rows[i];
    if (i >= 1) {
      const [pxDn, bidDn] = rows[i - 1];
      if (pxI - pxDn <= maxAdjGap && askI >= minSigQty && askI >= ratio * Math.max(bidDn, 1e-9)) {
        buyFlags[i] = true;
        buyImbSet.add(pxI);
      }
    }
    if (i <= m - 2) {
      const [pxUp, , askUp] = rows[i + 1];
      if (pxUp - pxI <= maxAdjGap && bidI >= minSigQty && bidI >= ratio * Math.max(askUp, 1e-9)) {
        sellFlags[i] = true;
        sellImbSet.add(pxI);
      }
    }
  }

  const extractStacks = (flags: boolean[]): [number, number, number][] => {
    const zones: [number, number, number][] = [];
    let runS = -1;
    for (let k = 0; k < m; k++) {
      const contiguous = k > 0 && rows[k][0] - rows[k - 1][0] <= maxAdjGap;
      if (flags[k] && (runS < 0 || contiguous)) {
        if (runS < 0) runS = k;
      } else {
        if (runS >= 0 && k - runS >= stackMin) {
          zones.push([rows[runS][0], rows[k - 1][0], k - runS]);
        }
        runS = flags[k] ? k : -1;
      }
    }
    if (runS >= 0 && m - runS >= stackMin) {
      zones.push([rows[runS][0], rows[m - 1][0], m - runS]);
    }
    return zones;
  };

  const topR = rows[m - 1];
  const botR = rows[0];
  const zeroTop = m >= 3 && (topR[1] === 0 || topR[2] === 0);
  const zeroBot = m >= 3 && (botR[1] === 0 || botR[2] === 0);
  const unfinishedTop = m >= 3 && topR[1] > 0 && topR[2] > 0;
  const unfinishedBot = m >= 3 && botR[1] > 0 && botR[2] > 0;

  let minDelta: number;
  let maxDelta: number;
  if (intraMinMax) {
    minDelta = Math.min(0, intraMinMax[0], delta);
    maxDelta = Math.max(0, intraMinMax[1], delta);
  } else {
    let negSum = 0;
    let posSum = 0;
    for (let i = 0; i < m; i++) {
      const rd = rows[i][2] - rows[i][1];
      if (rd < 0) negSum += rd;
      else posSum += rd;
    }
    minDelta = Math.min(0, delta, Math.max(negSum, Math.min(0, delta) - 0.35 * Math.abs(negSum - Math.min(0, delta))));
    maxDelta = Math.max(0, delta, Math.min(posSum, Math.max(0, delta) + 0.35 * Math.abs(posSum - Math.max(0, delta))));
  }

  return {
    poc: rows[pocIdx][0],
    vah: rows[hiI][0],
    val: rows[loI][0],
    vol: totVol,
    delta,
    deltaPct,
    minDelta,
    maxDelta,
    zeroTop,
    zeroBot,
    unfinishedTop,
    unfinishedBot,
    buyImbSet,
    sellImbSet,
    stackedBuy: extractStacks(buyFlags),
    stackedSell: extractStacks(sellFlags),
  };
}

export function niceIcebergStep(price: number): number {
  if (!(price > 0)) return 0.01;
  const raw = Math.max(price * 0.00012, 1e-7);
  const exp = Math.pow(10, Math.floor(Math.log10(raw)));
  const sc = raw / exp;
  const m = sc <= 1.2 ? 1.0 : sc <= 2.2 ? 2.0 : sc <= 3.0 ? 2.5 : sc <= 6.0 ? 5.0 : 10.0;
  return Number((m * exp).toFixed(8));
}

export function tfToSeconds(tf: string): number {
  const m = String(tf || "15m").trim().toLowerCase();
  const val = parseInt(m, 10) || 15;
  if (m.endsWith("d")) return val * 86400;
  if (m.endsWith("h")) return val * 3600;
  return val * 60;
}

export function formatCandleCountdown(tf: string, nowMs: number = Date.now()): string {
  const periodSec = tfToSeconds(tf);
  const nowSec = Math.floor(nowMs / 1000);
  const rem = Math.max(0, periodSec - (nowSec % periodSec));
  const hrs = Math.floor(rem / 3600);
  const mins = Math.floor((rem % 3600) / 60);
  const secs = rem % 60;
  if (hrs > 0) {
    return `${String(hrs).padStart(2, "0")}:${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
  }
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

export function calcEmaSeries(candles: any[], span: number): { time: number; value: number }[] {
  if (!candles?.length) return [];
  const a = 2 / (span + 1);
  let prev = Number(candles[0].close);
  const out: { time: number; value: number }[] = [{ time: candles[0].time, value: prev }];
  for (let i = 1; i < candles.length; i++) {
    prev = a * Number(candles[i].close) + (1 - a) * prev;
    out.push({ time: candles[i].time, value: prev });
  }
  return out;
}

export function calcSessionVwapBands(candles: any[]): {
  vwap: { time: number; value: number }[];
  upper1: { time: number; value: number }[];
  lower1: { time: number; value: number }[];
  upper2: { time: number; value: number }[];
  lower2: { time: number; value: number }[];
} {
  if (!candles?.length) return { vwap: [], upper1: [], lower1: [], upper2: [], lower2: [] };
  const vwap: { time: number; value: number }[] = [];
  const upper1: { time: number; value: number }[] = [];
  const lower1: { time: number; value: number }[] = [];
  const upper2: { time: number; value: number }[] = [];
  const lower2: { time: number; value: number }[] = [];
  let curDay = "";
  let sumPV = 0;
  let sumV = 0;
  let sumP2V = 0;

  for (const c of candles) {
    const ts = Number(c.time);
    const dayKey = new Date(ts * 1000).toISOString().slice(0, 10);
    if (dayKey !== curDay) {
      curDay = dayKey;
      sumPV = 0;
      sumV = 0;
      sumP2V = 0;
    }
    const tp = (Number(c.high) + Number(c.low) + Number(c.close)) / 3.0;
    const rawBaseVol =
      c.volBase ??
      c.volume ??
      (Number(c.qvol) > 0 && tp > 0 ? Number(c.qvol) / tp : (c.volUsd ?? 1));
    const vol = Math.max(Number(rawBaseVol) || 1e-6, 1e-6);
    sumPV += tp * vol;
    sumV += vol;
    sumP2V += tp * tp * vol;
    const mean = sumPV / sumV;
    const variance = Math.max(0, sumP2V / sumV - mean * mean);
    const std = Math.sqrt(variance);
    vwap.push({ time: ts, value: mean });
    upper1.push({ time: ts, value: mean + std });
    lower1.push({ time: ts, value: mean - std });
    upper2.push({ time: ts, value: mean + 2.0 * std });
    lower2.push({ time: ts, value: mean - 2.0 * std });
  }
  return { vwap, upper1, lower1, upper2, lower2 };
}

export function makeLevelKey(sym: string, side: string, price: number): string {
  return `${sym.toUpperCase()}:${side.toLowerCase()}:${Number(price).toFixed(5)}`;
}

export function computeLiveZoneCountdownSec(
  zone: {
    side: "short" | "long";
    wall_price: number;
    zone_low: number;
    zone_high: number;
    eta_countdown_sec: number;
    danger_window_sec: number;
  },
  computedAtMs: number,
  baseSpot: number,
  liveSpot: number | null | undefined,
  timerMode: "median" | "danger" = "median",
  nowMs: number = Date.now(),
): number {
  const curSpot = liveSpot && Number.isFinite(liveSpot) && liveSpot > 0 ? liveSpot : baseSpot;
  // If live price has entered or pierced the heatmap zone, sweep is actively executing right now (0s)!
  if (zone.side === "short" && curSpot >= zone.zone_low) return 0;
  if (zone.side === "long" && curSpot <= zone.zone_high) return 0;

  const rawBaseSec = timerMode === "danger" ? zone.danger_window_sec : zone.eta_countdown_sec;
  const initGap = Math.max(Math.abs(zone.wall_price - baseSpot), baseSpot * 0.0005);
  const liveGap = Math.max(Math.abs(zone.wall_price - curSpot), 0);
  // First-passage hitting time scales super-linearly with remaining barrier distance
  const distRatio = Math.min(2.2, Math.max(0.06, liveGap / initGap));
  const scaledSec = rawBaseSec * Math.pow(distRatio, 1.55);
  const elapsedSec = Math.max(0, (nowMs - (computedAtMs || nowMs)) / 1000);
  return Math.max(5, Math.round(scaledSec - elapsedSec));
}

export function fmtReverseTimer(remSec: number): string {
  if (!Number.isFinite(remSec) || remSec <= 0) return "SWEEPING NOW";
  const s = Math.floor(remSec);
  if (s >= 86400) {
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    return `${d}d ${String(h).padStart(2, "0")}h ${String(m).padStart(2, "0")}m`;
  }
  const hrs = Math.floor(s / 3600);
  const mins = Math.floor((s % 3600) / 60);
  const secs = s % 60;
  return `${String(hrs).padStart(2, "0")}:${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}


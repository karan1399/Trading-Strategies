export function fmtUsd(v: number): string {
  if (!Number.isFinite(v)) return "$0";
  const a = Math.abs(v);
  const s = v < 0 ? "-" : "";
  if (a >= 1e9) return `${s}$${(a / 1e9).toFixed(2)}B`;
  if (a >= 1e6) return `${s}$${(a / 1e6).toFixed(2)}M`;
  if (a >= 1e3) return `${s}$${(a / 1e3).toFixed(1)}K`;
  return `${s}$${a.toFixed(0)}`;
}

export function fmtPx(p: number | null | undefined, _step?: number): string {
  if (p === null || p === undefined || !Number.isFinite(p)) return "--";
  if (p >= 1000) return p.toFixed(1);
  if (p >= 50) return p.toFixed(2);
  if (p >= 1) return p.toFixed(3);
  return p.toFixed(5);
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
} {
  if (!candles?.length) return { vwap: [], upper1: [], lower1: [] };
  const vwap: { time: number; value: number }[] = [];
  const upper1: { time: number; value: number }[] = [];
  const lower1: { time: number; value: number }[] = [];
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
    const vol = Math.max(Number(c.volUsd ?? c.volume ?? 1), 1e-6);
    sumPV += tp * vol;
    sumV += vol;
    sumP2V += tp * tp * vol;
    const mean = sumPV / sumV;
    const variance = Math.max(0, sumP2V / sumV - mean * mean);
    const std = Math.sqrt(variance);
    vwap.push({ time: ts, value: mean });
    upper1.push({ time: ts, value: mean + std });
    lower1.push({ time: ts, value: mean - std });
  }
  return { vwap, upper1, lower1 };
}

export function makeLevelKey(sym: string, side: string, price: number): string {
  return `${sym.toUpperCase()}:${side.toLowerCase()}:${Number(price).toFixed(4)}`;
}

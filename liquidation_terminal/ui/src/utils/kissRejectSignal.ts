import { ActiveBosWatch, ASSET_META, FpSignal } from "../types/terminal";
import { LiquidationCandle, PriceCandle } from "./liquidationSpikeSignal";

export interface KissRejectScanResult {
  watches: (ActiveBosWatch & { sym: string })[];
  signals: (FpSignal & { sym: string })[];
}

function emaSeries(values: number[], span: number): number[] {
  const n = values.length;
  if (!n) return [];
  const k = 2 / (span + 1);
  const out = new Array<number>(n);
  out[0] = values[0];
  for (let i = 1; i < n; i++) out[i] = k * values[i] + (1 - k) * out[i - 1];
  return out;
}

function wilderRsi(closes: number[], period = 14): number[] {
  const n = closes.length;
  const out = new Array<number>(n).fill(50);
  if (n <= period) return out;
  const alpha = 1 / period;
  let avgUp = 0;
  let avgDn = 0;
  for (let i = 1; i < n; i++) {
    const diff = closes[i] - closes[i - 1];
    const up = diff > 0 ? diff : 0;
    const dn = diff < 0 ? -diff : 0;
    if (i === 1) {
      avgUp = up;
      avgDn = dn;
    } else {
      avgUp = alpha * up + (1 - alpha) * avgUp;
      avgDn = alpha * dn + (1 - alpha) * avgDn;
    }
    if (i >= period) {
      if (avgDn <= 1e-12) out[i] = avgUp > 1e-12 ? 100 : 50;
      else out[i] = 100 - 100 / (1 + avgUp / avgDn);
    }
  }
  return out;
}

function atr14Series(bars: { high: number; low: number; close: number }[]): number[] {
  const n = bars.length;
  const tr = new Array<number>(n).fill(0);
  for (let i = 0; i < n; i++) {
    const hl = bars[i].high - bars[i].low;
    if (i === 0) tr[i] = hl;
    else {
      const pc = bars[i - 1].close;
      tr[i] = Math.max(hl, Math.abs(bars[i].high - pc), Math.abs(bars[i].low - pc));
    }
  }
  const out = new Array<number>(n).fill(0);
  for (let i = 13; i < n; i++) {
    let s = 0;
    for (let k = i - 13; k <= i; k++) s += tr[k];
    out[i] = s / 14;
  }
  return out;
}

function dailyVwapSeries(bars: { time: number; high: number; low: number; close: number; qvol: number }[]): (number | null)[] {
  const out: (number | null)[] = new Array(bars.length).fill(null);
  let curDay = -1;
  let pv = 0;
  let vv = 0;
  for (let i = 0; i < bars.length; i++) {
    const day = Math.floor(bars[i].time / 86400);
    if (day !== curDay) {
      curDay = day;
      pv = 0;
      vv = 0;
    }
    const v = Math.max(bars[i].qvol || 0, 1);
    const tp = (bars[i].high + bars[i].low + bars[i].close) / 3;
    pv += tp * v;
    vv += v;
    out[i] = vv > 0 ? pv / vv : null;
  }
  return out;
}

interface OhlcvBar {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  qvol: number;
}

function resample15mTo1h(m15: OhlcvBar[]): { closed: OhlcvBar[]; forming: OhlcvBar | null } {
  const buckets = new Map<number, OhlcvBar & { count: number }>();
  for (const c of m15) {
    const hTs = Math.floor(c.time / 3600) * 3600;
    const ex = buckets.get(hTs);
    if (!ex) {
      buckets.set(hTs, { time: hTs, open: c.open, high: c.high, low: c.low, close: c.close, qvol: c.qvol, count: 1 });
    } else {
      ex.high = Math.max(ex.high, c.high);
      ex.low = Math.min(ex.low, c.low);
      ex.close = c.close;
      ex.qvol += c.qvol;
      ex.count += 1;
    }
  }
  const sorted = [...buckets.values()].sort((a, b) => a.time - b.time);
  if (!sorted.length) return { closed: [], forming: null };
  const last = sorted[sorted.length - 1];
  const closed = last.count >= 4 ? sorted : sorted.slice(0, -1);
  const forming = last.count < 4 ? last : null;
  return { closed, forming };
}

function alignHtf(
  bars: OhlcvBar[],
  barSec: number,
  htfCloses: readonly PriceCandle[],
  htfSec: number,
  minE233 = 180,
): { e89: (number | null)[]; e233: (number | null)[] } {
  const n = bars.length;
  const e89Out = new Array<number | null>(n).fill(null);
  const e233Out = new Array<number | null>(n).fill(null);
  if (htfCloses.length < 45) return { e89: e89Out, e233: e233Out };
  const hc = htfCloses.map((x) => x.close);
  const he89 = emaSeries(hc, 89);
  const he233 = emaSeries(hc, 233);
  let ptr = -1;
  for (let i = 0; i < n; i++) {
    const cEnd = bars[i].time + barSec;
    while (ptr + 1 < htfCloses.length && htfCloses[ptr + 1].time + htfSec <= cEnd) ptr++;
    if (ptr >= 45) e89Out[i] = he89[ptr];
    if (ptr >= Math.min(minE233, Math.max(45, htfCloses.length - 1)) && htfCloses.length >= 90) {
      e233Out[i] = he233[ptr];
    }
  }
  return { e89: e89Out, e233: e233Out };
}

function fmtUtcShort(sec: number): string {
  const d = new Date(sec * 1000);
  const mm = String(d.getUTCMonth() + 1).padStart(2, "0");
  const dd = String(d.getUTCDate()).padStart(2, "0");
  const hh = String(d.getUTCHours()).padStart(2, "0");
  const mi = String(d.getUTCMinutes()).padStart(2, "0");
  return `${mm}-${dd} ${hh}:${mi}`;
}

function scanTf(
  sym: string,
  bars: OhlcvBar[],
  tfLabel: "1h" | "15m",
  hasFormingLast: boolean,
  h1Series: OhlcvBar[],
  isTradfi: boolean,
  nowSec: number,
): KissRejectScanResult {
  const n = bars.length;
  if (n < 42) return { watches: [], signals: [] };
  const barSec = tfLabel === "1h" ? 3600 : 900;
  const lastClosed = hasFormingLast ? n - 2 : n - 1;
  if (lastClosed < 30) return { watches: [], signals: [] };

  const closes = bars.map((b) => b.close);
  const rsi14 = wilderRsi(closes, 14);
  const atr14 = atr14Series(bars);
  const vwap = dailyVwapSeries(bars);
  const e89Self = emaSeries(closes, 89);
  const e233Self = emaSeries(closes, 233);
  const volMa20 = new Array<number>(n).fill(0);
  for (let i = 20; i < n; i++) {
    let s = 0;
    for (let k = i - 20; k < i; k++) s += bars[k].qvol;
    volMa20[i] = s / 20;
  }

  let h1E89: (number | null)[];
  let h1E233: (number | null)[];
  const lmap: Record<string, (number | null)[]> = {
    VWAP_DAY: vwap,
  };
  if (tfLabel === "1h") {
    h1E89 = e89Self;
    h1E233 = n >= 90 ? e233Self : new Array<number | null>(n).fill(null);
    lmap["1H_E89"] = h1E89;
    lmap["1H_E233"] = h1E233;
  } else {
    const h1 = alignHtf(bars, barSec, h1Series.map((c) => ({ time: c.time, close: c.close })), 3600, 90);
    h1E89 = h1.e89;
    h1E233 = h1.e233;
    lmap["15M_E89"] = e89Self;
    lmap["15M_E233"] = n >= 200 ? e233Self : new Array<number | null>(n).fill(null);
    lmap["1H_E89"] = h1E89;
    lmap["1H_E233"] = h1E233;
  }

  const dwellW = tfLabel === "1h" ? 10 : 12;
  const dwellMin = tfLabel === "1h" ? 8 : 9;
  const slopeLb = tfLabel === "1h" ? 10 : 12;
  const startIdx = tfLabel === "1h" ? 40 : 60;

  const watches: (ActiveBosWatch & { sym: string })[] = [];
  const signals: (FpSignal & { sym: string })[] = [];
  let cooldownUntil = -1;
  const minConfirmCutoff = nowSec - 48 * 3600;

  const gateDirs = (idx: number): { bull: boolean; bear: boolean } => {
    const e89 = h1E89[idx];
    const e233 = h1E233[idx];
    if (e89 == null || e233 == null || !(e89 > 0) || !(e233 > 0)) return { bull: false, bear: false };
    return {
      bull: bars[idx].close > e89 && e89 >= e233 * 0.9999,
      bear: bars[idx].close < e89 && e89 <= e233 * 1.0001,
    };
  };

  for (let i = Math.max(startIdx, dwellW + slopeLb + 2); i <= lastClosed; i++) {
    if (i <= cooldownUntil) continue;
    const atr = atr14[i];
    if (!(atr > 0) || !(bars[i].close > 0)) continue;
    const { bull, bear } = gateDirs(i);
    if (!bull && !bear) continue;

    const vrI = volMa20[i] > 0 ? bars[i].qvol / Math.max(volMa20[i], 1) : 0;
    const vrP = volMa20[i - 1] > 0 ? bars[i - 1].qvol / Math.max(volMa20[i - 1], 1) : 0;
    const vrPk = Math.max(vrI, vrP);
    if (vrPk < 1.5) continue;

    const rngI = Math.max(bars[i].high - bars[i].low, 1e-12);
    const rngP = Math.max(bars[i - 1].high - bars[i - 1].low, 1e-12);
    const clvI = (2 * bars[i].close - bars[i].high - bars[i].low) / rngI;

    if (bear) {
      const rsiPk = Math.max(rsi14[i], rsi14[i - 1]);
      if (rsiPk >= 48 && rsiPk <= 68 && (bars[i].close < bars[i].open || bars[i].close < bars[i - 1].close)) {
        const uwI = (bars[i].high - Math.max(bars[i].open, bars[i].close)) / rngI;
        const uwP = (bars[i - 1].high - Math.max(bars[i - 1].open, bars[i - 1].close)) / rngP;
        const hits: string[] = [];
        let slopeOk = false;
        for (const [lname, arr] of Object.entries(lmap)) {
          const lv = arr[i];
          const lvp = arr[i - slopeLb];
          if (lv == null || lvp == null || !(lv > 0)) continue;
          let d1 = 0;
          let d2 = 0;
          for (let k = i - dwellW; k < i; k++) if (arr[k] != null && bars[k].close < (arr[k] as number)) d1++;
          for (let k = i - dwellW - 1; k < i - 1; k++) if (arr[k] != null && bars[k].close < (arr[k] as number)) d2++;
          const k1 = bars[i].high >= lv - 0.25 * atr && bars[i].high <= lv + atr && bars[i].close < lv && d1 >= dwellMin;
          const k2 = bars[i - 1].high >= lv && uwP >= 0.35 && bars[i].close < bars[i].open && bars[i].close < lv && d2 >= dwellMin;
          if (k1 || k2) {
            hits.push(lname);
            if (lv < lvp) slopeOk = true;
          }
        }
        if (hits.length && slopeOk) {
          const shelf = Math.max(...hits.map((k) => lmap[k][i] as number));
          const is2b = bars[i - 1].high >= shelf && uwP >= 0.40 && bars[i].close < bars[i].open && bars[i].close < bars[i - 1].close;
          const is1bPin = bars[i].high >= shelf && uwI >= 0.40 && bars[i].close < shelf;
          const isClv = bars[i].high <= shelf + 0.75 * atr && clvI < 0.15;
          const isR2 = is2b || is1bPin;
          if ((isClv || is2b || is1bPin) && !(tfLabel === "15m" && !isTradfi && (hits.length < 2 || !isR2))) {
            const sweepHi = is2b ? Math.max(bars[i].high, bars[i - 1].high) : bars[i].high;
            const entry = bars[i].close;
            const sl = Math.max(sweepHi, shelf) + 0.50 * atr;
            const risk = sl - entry;
            if (risk > 1e-9 && (entry * 0.001) / risk <= 0.25) {
              cooldownUntil = i + (tfLabel === "1h" ? 4 : 8);
              if (bars[i].time + barSec >= minConfirmCutoff) {
                const kConf = hits.length;
                const grade = kConf >= 2 || (tfLabel === "1h" && isR2) ? "A+" : "A";
                const prob = Number(Math.min(0.62, 0.43 + (tfLabel === "1h" ? 0.04 : 0.02) + (kConf >= 2 ? 0.04 : 0) + (isR2 ? 0.03 : 0) + Math.min(0.03, Math.max(0, (vrPk - 1.5) * 0.02))).toFixed(3));
                const expR = Number((prob * 2.15 - (1 - prob)).toFixed(3));
                const linesStr = hits.slice(0, 3).join("+");
                const setupMode = tfLabel === "1h" ? "KISS_1H" : "KISS_15M";
                const tp2r = entry - 2 * risk;
                const beLvl = entry - risk;
                signals.push({
                  sym, i, t: "krj", typeName: "VWAP/EMA Kiss & Reject", short: "KRJ", side: "sell",
                  ts: bars[i].time, isClosed: true, causalConfirmTs: bars[i].time + barSec,
                  confirmClose: entry, utc: fmtUtcShort(bars[i].time), price: entry, close: entry, deltaPct: 0,
                  title: `[${grade}] ${tfLabel.toUpperCase()} ${isR2 ? "R2 Sweep" : "R2B Reject"} Short @ ${linesStr}`,
                  detail: `1H EMA89/233 Bear Gate OK · RSI=${rsiPk.toFixed(1)} · Vol=${vrPk.toFixed(2)}x · Trail BE@+1R + 2.5x ATR`,
                  setupMode, signalTf: tfLabel, grade, probability: prob, expectedR: expR,
                  retestEntry: Number(entry.toFixed(6)), sl: Number(sl.toFixed(6)),
                  beLevel: Number(beLvl.toFixed(6)), tp2r: Number(tp2r.toFixed(6)),
                  trailRule: "BE@+1R · 2.5x ATR Chand", linesHit: hits,
                  rsi14: Number(rsiPk.toFixed(1)), volRatio: Number(vrPk.toFixed(2)),
                  ema89Aligned: true, htfAligned: true,
                  fwd4Pct: null, fwd12Pct: null, fav12Pct: null, adv12Pct: null,
                });
              }
              continue;
            }
          }
        }
      }
    }

    if (bull) {
      const rsiTr = Math.min(rsi14[i], rsi14[i - 1]);
      if (rsiTr >= 32 && rsiTr <= 52 && (bars[i].close > bars[i].open || bars[i].close > bars[i - 1].close)) {
        const lwI = (Math.min(bars[i].open, bars[i].close) - bars[i].low) / rngI;
        const lwP = (Math.min(bars[i - 1].open, bars[i - 1].close) - bars[i - 1].low) / rngP;
        const hitsB: string[] = [];
        let slopeB = false;
        for (const [lname, arr] of Object.entries(lmap)) {
          const lv = arr[i];
          const lvp = arr[i - slopeLb];
          if (lv == null || lvp == null || !(lv > 0)) continue;
          let d1 = 0;
          let d2 = 0;
          for (let k = i - dwellW; k < i; k++) if (arr[k] != null && bars[k].close > (arr[k] as number)) d1++;
          for (let k = i - dwellW - 1; k < i - 1; k++) if (arr[k] != null && bars[k].close > (arr[k] as number)) d2++;
          const k1 = bars[i].low <= lv + 0.25 * atr && bars[i].low >= lv - atr && bars[i].close > lv && d1 >= dwellMin;
          const k2 = bars[i - 1].low <= lv && lwP >= 0.35 && bars[i].close > bars[i].open && bars[i].close > lv && d2 >= dwellMin;
          if (k1 || k2) {
            hitsB.push(lname);
            if (lv > lvp) slopeB = true;
          }
        }
        if (hitsB.length && slopeB) {
          const shelfB = Math.min(...hitsB.map((k) => lmap[k][i] as number));
          const is2b = bars[i - 1].low <= shelfB && lwP >= 0.40 && bars[i].close > bars[i].open && bars[i].close > bars[i - 1].close;
          const is1bPin = bars[i].low <= shelfB && lwI >= 0.40 && bars[i].close > shelfB;
          const isClv = bars[i].low >= shelfB - 0.75 * atr && clvI > -0.15;
          const isR2 = is2b || is1bPin;
          if ((isClv || is2b || is1bPin) && !(tfLabel === "15m" && !isTradfi && (hitsB.length < 2 || !isR2))) {
            const sweepLo = is2b ? Math.min(bars[i].low, bars[i - 1].low) : bars[i].low;
            const entry = bars[i].close;
            const sl = Math.min(sweepLo, shelfB) - 0.50 * atr;
            const risk = entry - sl;
            if (risk > 1e-9 && (entry * 0.001) / risk <= 0.25) {
              cooldownUntil = i + (tfLabel === "1h" ? 4 : 8);
              if (bars[i].time + barSec >= minConfirmCutoff) {
                const kConf = hitsB.length;
                const grade = kConf >= 2 || (tfLabel === "1h" && isR2) ? "A+" : "A";
                const prob = Number(Math.min(0.62, 0.43 + (tfLabel === "1h" ? 0.04 : 0.02) + (kConf >= 2 ? 0.04 : 0) + (isR2 ? 0.03 : 0) + Math.min(0.03, Math.max(0, (vrPk - 1.5) * 0.02))).toFixed(3));
                const expR = Number((prob * 2.15 - (1 - prob)).toFixed(3));
                const linesStr = hitsB.slice(0, 3).join("+");
                const setupMode = tfLabel === "1h" ? "KISS_1H" : "KISS_15M";
                const tp2r = entry + 2 * risk;
                const beLvl = entry + risk;
                signals.push({
                  sym, i, t: "krj", typeName: "VWAP/EMA Kiss & Reject", short: "KRJ", side: "buy",
                  ts: bars[i].time, isClosed: true, causalConfirmTs: bars[i].time + barSec,
                  confirmClose: entry, utc: fmtUtcShort(bars[i].time), price: entry, close: entry, deltaPct: 0,
                  title: `[${grade}] ${tfLabel.toUpperCase()} ${isR2 ? "R2 Sweep" : "R2B Reject"} Long @ ${linesStr}`,
                  detail: `1H EMA89/233 Bull Gate OK · RSI=${rsiTr.toFixed(1)} · Vol=${vrPk.toFixed(2)}x · Trail BE@+1R + 2.5x ATR`,
                  setupMode, signalTf: tfLabel, grade, probability: prob, expectedR: expR,
                  retestEntry: Number(entry.toFixed(6)), sl: Number(sl.toFixed(6)),
                  beLevel: Number(beLvl.toFixed(6)), tp2r: Number(tp2r.toFixed(6)),
                  trailRule: "BE@+1R · 2.5x ATR Chand", linesHit: hitsB,
                  rsi14: Number(rsiTr.toFixed(1)), volRatio: Number(vrPk.toFixed(2)),
                  ema89Aligned: true, htfAligned: true,
                  fwd4Pct: null, fwd12Pct: null, fav12Pct: null, adv12Pct: null,
                });
              }
            }
          }
        }
      }
    }
  }

  // Evaluate live forming bar watch
  const wi = n - 1;
  if (wi > cooldownUntil && wi >= Math.max(startIdx, dwellW + slopeLb + 2)) {
    const atrW = atr14[wi - 1] > 0 ? atr14[wi - 1] : atr14[wi];
    const { bull: bullW, bear: bearW } = gateDirs(wi);
    const vrW = volMa20[wi] > 0 ? bars[wi].qvol / Math.max(volMa20[wi], 1) : 0;
    const vrP = volMa20[wi - 1] > 0 ? bars[wi - 1].qvol / Math.max(volMa20[wi - 1], 1) : 0;
    const vrPk = Math.max(vrW, vrP);
    const minsLeft = Math.max(1, Math.ceil((bars[wi].time + barSec - nowSec) / 60));
    if (atrW > 0 && bearW && vrPk >= 1.25) {
      const rsiPk = Math.max(rsi14[wi], rsi14[wi - 1]);
      if (rsiPk >= 48 && rsiPk <= 68) {
        const uwP = (bars[wi - 1].high - Math.max(bars[wi - 1].open, bars[wi - 1].close)) / Math.max(bars[wi - 1].high - bars[wi - 1].low, 1e-12);
        const uwW = (bars[wi].high - Math.max(bars[wi].open, bars[wi].close)) / Math.max(bars[wi].high - bars[wi].low, 1e-12);
        const hits: string[] = [];
        let slopeOk = false;
        for (const [lname, arr] of Object.entries(lmap)) {
          const lv = arr[wi];
          const lvp = arr[wi - slopeLb];
          if (lv == null || lvp == null || !(lv > 0)) continue;
          let d1 = 0;
          for (let k = wi - dwellW; k < wi; k++) if (arr[k] != null && bars[k].close < (arr[k] as number)) d1++;
          const kissing = (bars[wi].high >= lv - 0.25 * atrW && bars[wi].high <= lv + 1.1 * atrW) || (bars[wi - 1].high >= lv && uwP >= 0.35);
          if (kissing && bars[wi].close < lv + 0.15 * atrW && d1 >= dwellMin) {
            hits.push(lname);
            if (lv < lvp) slopeOk = true;
          }
        }
        if (hits.length && slopeOk && (isTradfi || tfLabel === "1h" || hits.length >= 2)) {
          const shelf = Math.max(...hits.map((k) => lmap[k][wi] as number));
          const sweepHi = Math.max(bars[wi].high, uwP >= 0.35 ? bars[wi - 1].high : 0);
          const estEntry = bars[wi].close;
          const estSl = Math.max(sweepHi, shelf) + 0.50 * atrW;
          const risk = estSl - estEntry;
          if (risk > 1e-9 && (estEntry * 0.001) / risk <= 0.25 && (uwW >= 0.25 || uwP >= 0.35 || bars[wi].close < bars[wi].open)) {
            const kConf = hits.length;
            const grade = kConf >= 2 || tfLabel === "1h" ? "A+" : "A";
            const prob = Number(Math.min(0.60, 0.43 + (tfLabel === "1h" ? 0.04 : 0.02) + (kConf >= 2 ? 0.04 : 0)).toFixed(3));
            const expR = Number((prob * 2.15 - (1 - prob)).toFixed(3));
            watches.push({
              sym, t: "krj", tf: tfLabel, setupMode: tfLabel === "1h" ? "KISS_1H" : "KISS_15M",
              side: "sell", grade, probability: prob, expectedR: expR,
              spikeTs: bars[wi].time, spikeUtc: fmtUtcShort(bars[wi].time),
              watchLevel: Number(shelf.toFixed(6)), invalidationLevel: Number(estSl.toFixed(6)),
              spikeHigh: Number(sweepHi.toFixed(6)), spikeLow: Number(bars[wi].low.toFixed(6)),
              formingClose: Number(estEntry.toFixed(6)), formingHigh: Number(bars[wi].high.toFixed(6)), formingLow: Number(bars[wi].low.toFixed(6)),
              formingBreaksWatch: bars[wi].close < shelf && (bars[wi].close < bars[wi].open || bars[wi].close < bars[wi - 1].close),
              vwap: Number((vwap[wi] ?? shelf).toFixed(6)), vwapZ: 0, liqUsd: 0, liqZ: 0,
              barsElapsed: 0, barsRemaining: minsLeft,
              estRetestEntry: Number(estEntry.toFixed(6)), estSl: Number(estSl.toFixed(6)),
              estTp2r: Number((estEntry - 2 * risk).toFixed(6)), estTpVwap: Number((vwap[wi] ?? estEntry - 2 * risk).toFixed(6)),
              beLevel: Number((estEntry - risk).toFixed(6)), trailRule: "BE@+1R · 2.5x ATR Chand",
              linesHit: hits, rsi14: Number(rsiPk.toFixed(1)), volRatio: Number(vrPk.toFixed(2)),
              ema89Aligned: true, htfAligned: true,
            });
          }
        }
      }
    } else if (atrW > 0 && bullW && vrPk >= 1.25) {
      const rsiTr = Math.min(rsi14[wi], rsi14[wi - 1]);
      if (rsiTr >= 32 && rsiTr <= 52) {
        const lwP = (Math.min(bars[wi - 1].open, bars[wi - 1].close) - bars[wi - 1].low) / Math.max(bars[wi - 1].high - bars[wi - 1].low, 1e-12);
        const lwW = (Math.min(bars[wi].open, bars[wi].close) - bars[wi].low) / Math.max(bars[wi].high - bars[wi].low, 1e-12);
        const hitsB: string[] = [];
        let slopeB = false;
        for (const [lname, arr] of Object.entries(lmap)) {
          const lv = arr[wi];
          const lvp = arr[wi - slopeLb];
          if (lv == null || lvp == null || !(lv > 0)) continue;
          let d1 = 0;
          for (let k = wi - dwellW; k < wi; k++) if (arr[k] != null && bars[k].close > (arr[k] as number)) d1++;
          const kissing = (bars[wi].low <= lv + 0.25 * atrW && bars[wi].low >= lv - 1.1 * atrW) || (bars[wi - 1].low <= lv && lwP >= 0.35);
          if (kissing && bars[wi].close > lv - 0.15 * atrW && d1 >= dwellMin) {
            hitsB.push(lname);
            if (lv > lvp) slopeB = true;
          }
        }
        if (hitsB.length && slopeB && (isTradfi || tfLabel === "1h" || hitsB.length >= 2)) {
          const shelfB = Math.min(...hitsB.map((k) => lmap[k][wi] as number));
          const sweepLo = Math.min(bars[wi].low, lwP >= 0.35 ? bars[wi - 1].low : bars[wi].low);
          const estEntry = bars[wi].close;
          const estSl = Math.min(sweepLo, shelfB) - 0.50 * atrW;
          const risk = estEntry - estSl;
          if (risk > 1e-9 && (estEntry * 0.001) / risk <= 0.25 && (lwW >= 0.25 || lwP >= 0.35 || bars[wi].close > bars[wi].open)) {
            const kConf = hitsB.length;
            const grade = kConf >= 2 || tfLabel === "1h" ? "A+" : "A";
            const prob = Number(Math.min(0.60, 0.43 + (tfLabel === "1h" ? 0.04 : 0.02) + (kConf >= 2 ? 0.04 : 0)).toFixed(3));
            const expR = Number((prob * 2.15 - (1 - prob)).toFixed(3));
            watches.push({
              sym, t: "krj", tf: tfLabel, setupMode: tfLabel === "1h" ? "KISS_1H" : "KISS_15M",
              side: "buy", grade, probability: prob, expectedR: expR,
              spikeTs: bars[wi].time, spikeUtc: fmtUtcShort(bars[wi].time),
              watchLevel: Number(shelfB.toFixed(6)), invalidationLevel: Number(estSl.toFixed(6)),
              spikeHigh: Number(bars[wi].high.toFixed(6)), spikeLow: Number(sweepLo.toFixed(6)),
              formingClose: Number(estEntry.toFixed(6)), formingHigh: Number(bars[wi].high.toFixed(6)), formingLow: Number(bars[wi].low.toFixed(6)),
              formingBreaksWatch: bars[wi].close > shelfB && (bars[wi].close > bars[wi].open || bars[wi].close > bars[wi - 1].close),
              vwap: Number((vwap[wi] ?? shelfB).toFixed(6)), vwapZ: 0, liqUsd: 0, liqZ: 0,
              barsElapsed: 0, barsRemaining: minsLeft,
              estRetestEntry: Number(estEntry.toFixed(6)), estSl: Number(estSl.toFixed(6)),
              estTp2r: Number((estEntry + 2 * risk).toFixed(6)), estTpVwap: Number((vwap[wi] ?? estEntry + 2 * risk).toFixed(6)),
              beLevel: Number((estEntry + risk).toFixed(6)), trailRule: "BE@+1R · 2.5x ATR Chand",
              linesHit: hitsB, rsi14: Number(rsiTr.toFixed(1)), volRatio: Number(vrPk.toFixed(2)),
              ema89Aligned: true, htfAligned: true,
            });
          }
        }
      }
    }
  }
  return { watches, signals };
}

export function scanKissRejectLive(
  sym: string,
  m15Candles: readonly LiquidationCandle[],
  h1TrendCandles: readonly PriceCandle[],
  nowSec: number,
): KissRejectScanResult {
  if (m15Candles.length < 180) return { watches: [], signals: [] };
  const bars15: OhlcvBar[] = m15Candles.map((c) => ({
    time: c.time,
    open: Number.isFinite(c.open) ? (c.open as number) : c.close,
    high: c.high,
    low: c.low,
    close: c.close,
    qvol: Math.max(c.qvol || 0, 1),
  }));
  const { closed: h1ResClosed, forming: h1Forming } = resample15mTo1h(bars15);
  const hasFullH1 = h1TrendCandles.length >= 120 && h1TrendCandles.some((c) => Number.isFinite(c.high) && Number.isFinite(c.low));
  let h1Closed: OhlcvBar[];
  if (hasFullH1) {
    const map1h = new Map<number, OhlcvBar>();
    for (const c of h1TrendCandles) {
      map1h.set(c.time, {
        time: c.time,
        open: Number.isFinite(c.open) ? (c.open as number) : c.close,
        high: Number.isFinite(c.high) ? (c.high as number) : c.close,
        low: Number.isFinite(c.low) ? (c.low as number) : c.close,
        close: c.close,
        qvol: Math.max(Number(c.qvol || 0), 1),
      });
    }
    for (const rc of h1ResClosed) {
      if (!map1h.has(rc.time)) map1h.set(rc.time, rc);
    }
    h1Closed = [...map1h.values()].sort((a, b) => a.time - b.time);
  } else {
    h1Closed = h1ResClosed;
  }
  if (h1Closed.length < 90) return { watches: [], signals: [] };
  const h1All = h1Forming && (!h1Closed.length || h1Forming.time > h1Closed[h1Closed.length - 1].time)
    ? [...h1Closed, h1Forming]
    : h1Closed;
  const ac = ASSET_META[sym]?.assetClass;
  const isTradfi = ac === "commodity" || ac === "index" || ac === "equity" || ac === "forex";

  const out1h = scanTf(sym, h1All, "1h", h1Forming !== null && h1All[h1All.length - 1].time === h1Forming.time, h1All, isTradfi, nowSec);
  const last15Closed = bars15.length >= 2 && bars15[bars15.length - 1].time + 900 > nowSec;
  const out15 = isTradfi ? scanTf(sym, bars15, "15m", last15Closed, h1Closed, isTradfi, nowSec) : { watches: [], signals: [] };

  return {
    watches: [...out1h.watches, ...out15.watches],
    signals: [...out1h.signals, ...out15.signals].sort((a, b) => (b.causalConfirmTs || b.ts) - (a.causalConfirmTs || a.ts)),
  };
}

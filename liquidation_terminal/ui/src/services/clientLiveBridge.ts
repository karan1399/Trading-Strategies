import { useTerminalStore } from "../store/terminalStore";
import { isFxSym, RADAR_PACK_OPTIONS } from "../types/terminal";
import { visionWsSymbol } from "../utils/realtimeBook";

const OKX_CTVAL_MAP: Record<string, number> = {
  BTC: 0.01, ETH: 0.1, SOL: 1, XRP: 100, DOGE: 1000, ADA: 100,
  XAU: 0.001, XAG: 1, INJ: 1, SUI: 1, AVAX: 1, LINK: 1, BNB: 0.01,
  LTC: 1, DOT: 1, UNI: 1, AAVE: 0.1, BCH: 0.1, NEAR: 10, XLM: 100,
  TRX: 1000, HYPE: 1, ZEC: 0.1, TAO: 0.01, APT: 1, ARB: 10, OP: 1,
  TIA: 1, SEI: 10, HBAR: 100, WLD: 1, ENA: 10, PENDLE: 1, RENDER: 1,
  ONDO: 10, WIF: 10, TRUMP: 1, PAXG: 0.01,
  PEPE: 10000000, SHIB: 1000000, BONK: 100000, FLOKI: 100000,
  "1000PEPE": 10000, "1000SHIB": 1000, "1000BONK": 100, "1000FLOKI": 100,
};

const HL_INFO_URL = "https://api.hyperliquid.xyz/info";

const HL_XYZ_MAP: Record<string, string> = {
  XAU: "xyz:GOLD", GOLD: "xyz:GOLD",
  XAG: "xyz:SILVER", SILVER: "xyz:SILVER",
  XPT: "xyz:PLATINUM", PLATINUM: "xyz:PLATINUM",
  XPD: "xyz:PALLADIUM", PALLADIUM: "xyz:PALLADIUM",
  CL: "xyz:CL", USO: "xyz:CL", WTI: "xyz:CL",
  BZ: "xyz:BRENTOIL", BRENT: "xyz:BRENTOIL", UKO: "xyz:BRENTOIL",
  NATGAS: "xyz:NATGAS", NG: "xyz:NATGAS",
  COPPER: "xyz:COPPER", HG: "xyz:COPPER",
  EURUSD: "xyz:EUR", USDJPY: "xyz:JPY", GBPUSD: "xyz:GBP",
  SP500: "xyz:SP500", SPX500: "xyz:SP500",
  NDX100: "xyz:XYZ100", XYZ100: "xyz:XYZ100", JP225: "xyz:JP225",
  SOXL: "xyz:SOXL", SOXS: "xyz:SOXS", TQQQ: "xyz:TQQQ", SMH: "xyz:SMH",
  XLE: "xyz:XLE", EWY: "xyz:EWY", EWJ: "xyz:EWJ", KORU: "xyz:KORU",
  AAPL: "xyz:AAPL", AMZN: "xyz:AMZN", GOOGL: "xyz:GOOGL", GOOG: "xyz:GOOGL",
  MSFT: "xyz:MSFT", NVDA: "xyz:NVDA", TSLA: "xyz:TSLA", AMD: "xyz:AMD",
  AVGO: "xyz:AVGO", TSM: "xyz:TSM", META: "xyz:META", PLTR: "xyz:PLTR",
  COIN: "xyz:COIN", MSTR: "xyz:MSTR", HOOD: "xyz:HOOD", NFLX: "xyz:NFLX",
};

const HL_MAIN_MAP: Record<string, string> = {
  "1000PEPE": "kPEPE", PEPE: "kPEPE",
  "1000SHIB": "kSHIB", SHIB: "kSHIB",
  "1000BONK": "kBONK", BONK: "kBONK",
  "1000FLOKI": "kFLOKI", FLOKI: "kFLOKI",
};

const NON_BINANCE_SYMS = new Set([
  ...Object.keys(HL_XYZ_MAP),
  "HYPE", "SPY", "QQQ", "IWM", "GDX", "IBIT",
]);

const YAHOO_ONLY_ETFS = new Set(["SPY", "QQQ", "IWM", "GDX", "IBIT"]);

const KRAKEN_FX_PAIRS: Record<string, string> = {
  EURUSD: "EURUSD", GBPUSD: "GBPUSD", USDJPY: "USDJPY",
  AUDUSD: "AUDUSD", USDCAD: "USDCAD", USDCHF: "USDCHF",
  NZDUSD: "NZDUSD", EURGBP: "EURGBP", EURJPY: "EURJPY", GBPJPY: "GBPJPY",
};

const BYBIT_ITV: Record<string, string> = {
  "5m": "5", "15m": "15", "30m": "30", "1h": "60", "2h": "120", "4h": "240", "1d": "D",
};
const BYBIT_OI_ITV: Record<string, string> = {
  "5m": "5min", "15m": "15min", "30m": "30min", "1h": "1h", "2h": "2h", "4h": "4h", "1d": "1d",
};
const OKX_BAR: Record<string, string> = {
  "5m": "5m", "15m": "15m", "30m": "30m", "1h": "1H", "2h": "2H", "4h": "4H", "1d": "1Dutc",
};
const TF_MIN: Record<string, number> = {
  "5m": 5, "15m": 15, "30m": 30, "1h": 60, "2h": 120, "4h": 240, "1d": 1440,
};

let _bridgeActive = false;
let _probePromise: Promise<boolean> | null = null;
let _probeFailedAt = 0;
let _initialHydrationPromise: Promise<void> | null = null;
let _whaleSeedAddrs: string[] = [
  "0x76987ceada087975a0cedef7753f25bf86234480",
  "0x7fdafde5cfb5465924316eced2d3715494c517d1",
  "0x7b7f72a28fe109fa703eeed7984f2a8a68fedee2",
];
let _fastLoopTimer = 0;
let _slowLoopTimer = 0;
let _fapiBlockedUntil = 0;
const _spikeHydratedAt = new Map<string, number>();
const _selectionHydratedAt = new Map<string, number>();

export function isClientBridgeActive(): boolean {
  return _bridgeActive;
}

function getCsrfToken(): string {
  if (typeof document === "undefined") return "";
  return document.querySelector('meta[name="terminal-csrf"]')?.getAttribute("content") || "";
}

// The server rotates its CSRF token whenever the process restarts. An already-open
// page keeps the old meta token and every bridge push would 403 until a manual
// reload — refresh the meta from a fresh "/" and retry instead.
async function refreshCsrfToken(): Promise<string> {
  if (typeof document === "undefined") return "";
  try {
    const resp = await fetch("/", { cache: "no-store" });
    if (resp.ok) {
      const html = await resp.text();
      const m = html.match(/<meta\s+name="terminal-csrf"\s+content="([^"]+)"/);
      if (m?.[1]) {
        let meta = document.querySelector('meta[name="terminal-csrf"]');
        if (!meta) {
          meta = document.createElement("meta");
          meta.setAttribute("name", "terminal-csrf");
          document.head.appendChild(meta);
        }
        meta.setAttribute("content", m[1]);
        return m[1];
      }
    }
  } catch {}
  return getCsrfToken();
}

async function fetchJsonWithTimeout(url: string, init: RequestInit = {}, timeoutMs = 4500): Promise<any> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(url, { ...init, signal: controller.signal, credentials: "omit", mode: "cors" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    return await resp.json();
  } finally {
    clearTimeout(timer);
  }
}

async function postHlInfo(body: Record<string, any>, timeoutMs = 4500): Promise<any> {
  return fetchJsonWithTimeout(
    HL_INFO_URL,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
    timeoutMs,
  );
}

async function pushBridgePayload(payload: Record<string, any>): Promise<boolean> {
  if (typeof window === "undefined") return false;
  let tok = getCsrfToken();
  if (!tok) tok = await refreshCsrfToken();
  if (!tok) return false;
  const attempt = async (token: string): Promise<{ ok: boolean; retryable: boolean }> => {
    try {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 8000);
      try {
        const resp = await fetch("/api/liq/client-bridge", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Terminal-Token": token },
          body: JSON.stringify(payload),
          signal: controller.signal,
        });
        if (resp.ok) {
          const j = await resp.json();
          return { ok: Boolean(j?.ok), retryable: false };
        }
        return { ok: false, retryable: resp.status === 401 || resp.status === 403 };
      } finally {
        clearTimeout(timer);
      }
    } catch {
      return { ok: false, retryable: false };
    }
  };
  const first = await attempt(tok);
  if (first.ok) return true;
  if (!first.retryable) return false;
  const fresh = await refreshCsrfToken();
  if (!fresh || fresh === tok) return false;
  const second = await attempt(fresh);
  return second.ok;
}

function normBaseSym(sym: string): string {
  const s = sym.trim().toUpperCase();
  return s.endsWith("USDT") && s.length > 4 ? s.slice(0, -4) : s;
}

function resolveHlCoin(symU: string): { coin: string; dex: "main" | "xyz" } {
  if (HL_XYZ_MAP[symU]) return { coin: HL_XYZ_MAP[symU], dex: "xyz" };
  if (HL_MAIN_MAP[symU]) return { coin: HL_MAIN_MAP[symU], dex: "main" };
  return { coin: symU, dex: "main" };
}

function clvTakerBuyShare(o: number, h: number, l: number, c: number): number {
  const rng = h - l;
  if (!(rng > 0)) return 0.5;
  const clv = Math.max(0, Math.min(1, (c - l) / rng));
  return 0.35 + 0.30 * clv;
}

async function fetchBrowserKlines(sym: string, tf: string, limit = 360): Promise<any[]> {
  const symU = normBaseSym(sym);
  if (YAHOO_ONLY_ETFS.has(symU)) return [];

  // 1. Forex route: Kraken OHLC + Hyperliquid xyz fallback
  if (isFxSym(symU)) {
    const kpair = KRAKEN_FX_PAIRS[symU];
    const barMin = TF_MIN[tf] || 15;
    const krkItv = barMin === 120 ? 60 : barMin;
    if (kpair) {
      try {
        const j = await fetchJsonWithTimeout(`https://api.kraken.com/0/public/OHLC?pair=${kpair}&interval=${krkItv}`);
        const resObj = j?.result || {};
        const arrKey = Object.keys(resObj).find((k) => k !== "last" && Array.isArray(resObj[k]));
        const rows = arrKey ? resObj[arrKey] : [];
        if (Array.isArray(rows) && rows.length) {
          const parsed = rows.slice(-limit).map((r: any) => {
            const ts = Math.floor(Number(r[0]));
            const o = Number(r[1]), h = Number(r[2]), l = Number(r[3]), c = Number(r[4]);
            const vb = Math.max(1, Number(r[6]) || 1);
            const qv = vb * (symU.startsWith("USD") ? 1 : c);
            return { ts, o, h, l, c, vol_base: vb, qvol: qv, taker_buy_qvol: qv * clvTakerBuyShare(o, h, l, c) };
          }).filter((x: any) => x.c > 0 && x.ts > 0);
          if (parsed.length) return parsed;
        }
      } catch {}
    }
    if (HL_XYZ_MAP[symU]) {
      return fetchHlCandles(symU, tf, limit);
    }
    return [];
  }

  // 2. Non-Binance Perps / Equities / Commodities -> Hyperliquid first, then Bybit/OKX
  if (NON_BINANCE_SYMS.has(symU)) {
    const hlRows = await fetchHlCandles(symU, tf, limit);
    if (hlRows.length) return hlRows;
    const bybRows = await fetchBybitKlines(`${symU}USDT`, tf, limit);
    if (bybRows.length) return bybRows;
    return fetchOkxKlines(symU, tf, Math.min(limit, 300));
  }

  // 3. Standard Crypto / Metals -> Binance FAPI -> Bybit V5 -> Binance Vision -> OKX -> Hyperliquid
  const bsym = `${symU}USDT`;
  if (Date.now() >= _fapiBlockedUntil) {
    try {
      const rows = await fetchJsonWithTimeout(`https://fapi.binance.com/fapi/v1/klines?symbol=${bsym}&interval=${tf}&limit=${Math.min(1000, limit)}`);
      if (Array.isArray(rows) && rows.length) {
        return rows.map((r: any) => ({
          ts: Math.floor(Number(r[0]) / 1000),
          o: Number(r[1]),
          h: Number(r[2]),
          l: Number(r[3]),
          c: Number(r[4]),
          vol_base: Number(r[5]),
          qvol: Number(r[7]),
          taker_buy_qvol: Number(r[10]),
        })).filter((x: any) => x.c > 0 && x.ts > 0);
      }
    } catch {
      _fapiBlockedUntil = Date.now() + 120_000;
    }
  }

  const byb = await fetchBybitKlines(bsym, tf, limit);
  if (byb.length) return byb;

  try {
    const vsym = visionWsSymbol(bsym.toLowerCase()).toUpperCase();
    const scale = bsym.startsWith("1000") && !vsym.startsWith("1000") ? 1000 : 1;
    const rows = await fetchJsonWithTimeout(`https://data-api.binance.vision/api/v3/klines?symbol=${vsym}&interval=${tf}&limit=${Math.min(1000, limit)}`);
    if (Array.isArray(rows) && rows.length) {
      return rows.map((r: any) => ({
        ts: Math.floor(Number(r[0]) / 1000),
        o: Number(r[1]) * scale,
        h: Number(r[2]) * scale,
        l: Number(r[3]) * scale,
        c: Number(r[4]) * scale,
        vol_base: Number(r[5]) / scale,
        qvol: Number(r[7]),
        taker_buy_qvol: Number(r[10]),
      })).filter((x: any) => x.c > 0 && x.ts > 0);
    }
  } catch {}

  const okx = await fetchOkxKlines(symU, tf, Math.min(limit, 300));
  if (okx.length) return okx;

  return fetchHlCandles(symU, tf, limit);
}

async function fetchBybitKlines(bsym: string, tf: string, limit: number): Promise<any[]> {
  const itv = BYBIT_ITV[tf];
  if (!itv) return [];
  try {
    const j = await fetchJsonWithTimeout(`https://api.bybit.com/v5/market/kline?category=linear&symbol=${bsym}&interval=${itv}&limit=${Math.min(500, limit)}`);
    const list = j?.result?.list;
    if (!Array.isArray(list) || !list.length) return [];
    return list.slice().reverse().map((r: any) => {
      const ts = Math.floor(Number(r[0]) / 1000);
      const o = Number(r[1]), h = Number(r[2]), l = Number(r[3]), c = Number(r[4]);
      const vb = Number(r[5]) || 0;
      const qv = Number(r[6]) || vb * c;
      return { ts, o, h, l, c, vol_base: vb, qvol: qv, taker_buy_qvol: qv * clvTakerBuyShare(o, h, l, c) };
    }).filter((x: any) => x.c > 0 && x.ts > 0);
  } catch {
    return [];
  }
}

async function fetchOkxKlines(symU: string, tf: string, limit: number): Promise<any[]> {
  const bar = OKX_BAR[tf];
  if (!bar) return [];
  const base = symU.startsWith("1000") && symU.length > 4 ? symU.slice(4) : symU;
  const scale = symU.startsWith("1000") && base !== symU ? 1000 : 1;
  const instId = `${base}-USDT-SWAP`;
  const ct = OKX_CTVAL_MAP[base] ?? 1;
  for (const host of ["https://www.okx.com", "https://aws.okx.com"]) {
    try {
      const j = await fetchJsonWithTimeout(`${host}/api/v5/market/candles?instId=${instId}&bar=${bar}&limit=${Math.min(300, limit)}`);
      const rows = j?.data;
      if (!Array.isArray(rows) || !rows.length) continue;
      return rows.slice().reverse().map((r: any) => {
        const ts = Math.floor(Number(r[0]) / 1000);
        const o = Number(r[1]) * scale, h = Number(r[2]) * scale, l = Number(r[3]) * scale, c = Number(r[4]) * scale;
        const vc = Number(r[6]) > 0 ? Number(r[6]) : Number(r[5]) * ct;
        const qv = Number(r[7]) > 0 ? Number(r[7]) : vc * Number(r[4]);
        return { ts, o, h, l, c, vol_base: vc / scale, qvol: qv, taker_buy_qvol: qv * clvTakerBuyShare(o, h, l, c) };
      }).filter((x: any) => x.c > 0 && x.ts > 0);
    } catch {}
  }
  return [];
}

async function fetchHlCandles(symU: string, tf: string, limit: number): Promise<any[]> {
  const { coin } = resolveHlCoin(symU);
  const barMin = TF_MIN[tf] || 15;
  const eMs = Date.now();
  const sMs = eMs - (limit + 8) * barMin * 60 * 1000;
  try {
    const rows = await postHlInfo({ type: "candleSnapshot", req: { coin, interval: tf, startTime: sMs, endTime: eMs } });
    if (!Array.isArray(rows) || !rows.length) return [];
    const scale = coin.startsWith("k") && !symU.startsWith("1000") ? 0.001 : 1.0;
    return rows.map((r: any) => {
      const o = Number(r.o) * scale, h = Number(r.h) * scale, l = Number(r.l) * scale, c = Number(r.c) * scale;
      const vb = (Number(r.v) || 0) / scale;
      const qv = vb * c;
      return {
        ts: Math.floor(Number(r.t) / 1000),
        o, h, l, c,
        vol_base: vb,
        qvol: qv,
        taker_buy_qvol: qv * clvTakerBuyShare(o, h, l, c),
      };
    }).filter((x: any) => x.c > 0 && x.ts > 0);
  } catch {
    return [];
  }
}

async function fetchBrowserOiHistory(sym: string, tf: string, limit = 200): Promise<Record<string, number>> {
  const symU = normBaseSym(sym);
  if (isFxSym(symU) || YAHOO_ONLY_ETFS.has(symU)) return {};
  const bsym = `${symU}USDT`;
  const out: Record<string, number> = {};

  if (!NON_BINANCE_SYMS.has(symU) && Date.now() >= _fapiBlockedUntil) {
    try {
      const rows = await fetchJsonWithTimeout(`https://fapi.binance.com/futures/data/openInterestHist?symbol=${bsym}&period=${tf}&limit=${Math.min(500, limit)}`);
      if (Array.isArray(rows) && rows.length) {
        for (const r of rows) {
          const ts = Math.floor(Number(r.timestamp) / 1000);
          const v = Number(r.sumOpenInterest);
          if (ts > 0 && v > 0) out[String(ts)] = v;
        }
        if (Object.keys(out).length) return out;
      }
    } catch {}
  }

  const bybItv = BYBIT_OI_ITV[tf];
  if (bybItv) {
    try {
      const j = await fetchJsonWithTimeout(`https://api.bybit.com/v5/market/open-interest?category=linear&symbol=${bsym}&intervalTime=${bybItv}&limit=${Math.min(200, limit)}`);
      const list = j?.result?.list;
      if (Array.isArray(list) && list.length) {
        for (const r of list) {
          const ts = Math.floor(Number(r.timestamp) / 1000);
          const v = Number(r.openInterest);
          if (ts > 0 && v > 0) out[String(ts)] = v;
        }
        if (Object.keys(out).length) return out;
      }
    } catch {}
  }
  return out;
}

async function fetchBrowserLiveStats(sym: string): Promise<Record<string, any> | null> {
  const symU = normBaseSym(sym);
  if (YAHOO_ONLY_ETFS.has(symU)) return null;

  if (isFxSym(symU)) {
    const kpair = KRAKEN_FX_PAIRS[symU];
    if (kpair) {
      try {
        const j = await fetchJsonWithTimeout(`https://api.kraken.com/0/public/Ticker?pair=${kpair}`);
        const resObj = j?.result || {};
        const key = Object.keys(resObj)[0];
        const t = key ? resObj[key] : null;
        if (t?.c?.[0]) {
          const last = Number(t.c[0]);
          const open24 = Number(t.o) || last;
          const volBase = Number(t.v?.[1]) || 0;
          if (last > 0) {
            return {
              lastPrice: last,
              markPrice: last,
              pct24h: open24 > 0 ? ((last / open24 - 1) * 100) : 0,
              vol24hUsd: volBase * (symU.startsWith("USD") ? 1 : last),
            };
          }
        }
      } catch {}
    }
  }

  const bsym = `${symU}USDT`;
  if (!NON_BINANCE_SYMS.has(symU) && Date.now() >= _fapiBlockedUntil) {
    try {
      const [t24, oi, prem] = await Promise.all([
        fetchJsonWithTimeout(`https://fapi.binance.com/fapi/v1/ticker/24hr?symbol=${bsym}`),
        fetchJsonWithTimeout(`https://fapi.binance.com/fapi/v1/openInterest?symbol=${bsym}`).catch(() => null),
        fetchJsonWithTimeout(`https://fapi.binance.com/fapi/v1/premiumIndex?symbol=${bsym}`).catch(() => null),
      ]);
      const lp = Number(t24?.lastPrice || prem?.markPrice || 0);
      if (lp > 0) {
        const oiCoin = Number(oi?.openInterest || 0) || null;
        return {
          lastPrice: lp,
          markPrice: Number(prem?.markPrice || lp),
          pct24h: Number(t24?.priceChangePercent || 0),
          vol24hUsd: Number(t24?.quoteVolume || 0),
          liveOiCoin: oiCoin,
          liveOiUsd: oiCoin ? oiCoin * lp : null,
          fundingRatePct: prem?.lastFundingRate != null ? Number(prem.lastFundingRate) * 100 : null,
          nextFundingTimeMs: Number(prem?.nextFundingTime || 0) || null,
        };
      }
    } catch {}
  }

  // Bybit V5 1-request linear ticker (covers BTC, ETH, SOL, HYPE, XRP, DOGE, etc.)
  try {
    const j = await fetchJsonWithTimeout(`https://api.bybit.com/v5/market/tickers?category=linear&symbol=${bsym}`);
    const t = j?.result?.list?.[0];
    const lp = Number(t?.lastPrice || t?.markPrice || 0);
    if (lp > 0) {
      const oiCoin = Number(t?.openInterest || 0) || null;
      return {
        lastPrice: lp,
        markPrice: Number(t?.markPrice || lp),
        pct24h: t?.price24hPcnt != null ? Number(t.price24hPcnt) * 100 : null,
        vol24hUsd: Number(t?.turnover24h || 0) || null,
        liveOiCoin: oiCoin,
        liveOiUsd: Number(t?.openInterestValue || 0) || (oiCoin ? oiCoin * lp : null),
        fundingRatePct: t?.fundingRate != null ? Number(t.fundingRate) * 100 : null,
        nextFundingTimeMs: Number(t?.nextFundingTime || 0) || null,
      };
    }
  } catch {}

  // Hyperliquid metaAndAssetCtxs fallback (covers HYPE + xyz:NVDA/TSLA/CL/GOLD/EUR/etc.)
  try {
    const { coin, dex } = resolveHlCoin(symU);
    const metaResp = await postHlInfo(dex === "xyz" ? { type: "metaAndAssetCtxs", dex: "xyz" } : { type: "metaAndAssetCtxs" });
    const uni = metaResp?.[0]?.universe || [];
    const ctxs = metaResp?.[1] || [];
    const idx = uni.findIndex((u: any) => u?.name === coin);
    if (idx >= 0 && ctxs[idx]) {
      const ctx = ctxs[idx];
      const scale = coin.startsWith("k") && !symU.startsWith("1000") ? 0.001 : 1.0;
      const lp = Number(ctx.markPx || ctx.midPx || 0) * scale;
      const prev = Number(ctx.prevDayPx || 0) * scale;
      const oiCoin = Number(ctx.openInterest || 0) / scale;
      if (lp > 0) {
        return {
          lastPrice: lp,
          markPrice: lp,
          pct24h: prev > 0 ? ((lp / prev - 1) * 100) : 0,
          vol24hUsd: Number(ctx.dayNtlVlm || 0),
          liveOiCoin: oiCoin > 0 ? oiCoin : null,
          liveOiUsd: oiCoin > 0 ? oiCoin * lp : null,
          fundingRatePct: ctx.funding != null ? Number(ctx.funding) * 100 : null,
          nextFundingTimeMs: null,
        };
      }
    }
  } catch {}

  return null;
}

async function fetchBrowserVenueMarket(sym: string): Promise<Record<string, any>> {
  const symU = normBaseSym(sym);
  const venues: Record<string, any> = {};
  if (YAHOO_ONLY_ETFS.has(symU)) return venues;

  if (isFxSym(symU)) {
    const kpair = KRAKEN_FX_PAIRS[symU];
    if (kpair) {
      try {
        const [dResp, tResp] = await Promise.all([
          fetchJsonWithTimeout(`https://api.kraken.com/0/public/Depth?pair=${kpair}&count=25`),
          fetchJsonWithTimeout(`https://api.kraken.com/0/public/Trades?pair=${kpair}`),
        ]);
        const dKey = Object.keys(dResp?.result || {})[0];
        const bk = dKey ? dResp.result[dKey] : null;
        const tKey = Object.keys(tResp?.result || {}).find((k) => k !== "last");
        const trs = tKey ? tResp.result[tKey] : [];
        if (bk?.bids?.length && bk?.asks?.length) {
          const isUsdBase = symU.startsWith("USD");
          venues.kraken = {
            bids: bk.bids.slice(0, 25).map((r: any) => [Number(r[0]), isUsdBase ? Number(r[1]) / Math.max(Number(r[0]), 1e-9) : Number(r[1])]),
            asks: bk.asks.slice(0, 25).map((r: any) => [Number(r[0]), isUsdBase ? Number(r[1]) / Math.max(Number(r[0]), 1e-9) : Number(r[1])]),
            trades: Array.isArray(trs)
              ? trs.slice(-400).map((r: any) => ({
                  t: Math.floor(Number(r[2]) * 1000),
                  price: Number(r[0]),
                  qty: isUsdBase ? Number(r[1]) / Math.max(Number(r[0]), 1e-9) : Number(r[1]),
                  side: String(r[3]) === "b" ? "sell" : "buy",
                }))
              : [],
          };
        }
      } catch {}
    }
    if (HL_XYZ_MAP[symU]) {
      const hlBook = await fetchHlBookAndTrades(symU);
      if (hlBook) venues.hyperliquid = hlBook;
    }
    return venues;
  }

  if (NON_BINANCE_SYMS.has(symU)) {
    const hlBook = await fetchHlBookAndTrades(symU);
    if (hlBook) venues.hyperliquid = hlBook;
    const bybBook = await fetchBybitBookAndTrades(`${symU}USDT`);
    if (bybBook) venues.bybit = bybBook;
    return venues;
  }

  const bsym = `${symU}USDT`;
  const [bnRes, bybRes, okxRes] = await Promise.all([
    fetchBinanceBookAndTrades(bsym),
    fetchBybitBookAndTrades(bsym),
    fetchOkxBookAndTrades(symU),
  ]);
  if (bnRes) venues.binance = bnRes;
  if (bybRes) venues.bybit = bybRes;
  if (okxRes) venues.okx = okxRes;
  if (!Object.keys(venues).length) {
    const hlBook = await fetchHlBookAndTrades(symU);
    if (hlBook) venues.hyperliquid = hlBook;
  }
  return venues;
}

async function fetchBinanceBookAndTrades(bsym: string): Promise<any | null> {
  if (Date.now() >= _fapiBlockedUntil) {
    try {
      const [d, tr] = await Promise.all([
        fetchJsonWithTimeout(`https://fapi.binance.com/fapi/v1/depth?symbol=${bsym}&limit=20`),
        fetchJsonWithTimeout(`https://fapi.binance.com/fapi/v1/aggTrades?symbol=${bsym}&limit=400`),
      ]);
      if (Array.isArray(d?.bids) && d.bids.length && Array.isArray(d?.asks) && d.asks.length && Array.isArray(tr)) {
        return {
          bids: d.bids.map((r: any) => [Number(r[0]), Number(r[1])]),
          asks: d.asks.map((r: any) => [Number(r[0]), Number(r[1])]),
          trades: tr.map((r: any) => ({
            t: Number(r.T),
            price: Number(r.p),
            qty: Number(r.q),
            side: r.m ? "buy" : "sell",
          })),
        };
      }
    } catch {}
  }
  try {
    const vsym = visionWsSymbol(bsym.toLowerCase()).toUpperCase();
    const scale = bsym.startsWith("1000") && !vsym.startsWith("1000") ? 1000 : 1;
    const [d, tr] = await Promise.all([
      fetchJsonWithTimeout(`https://data-api.binance.vision/api/v3/depth?symbol=${vsym}&limit=20`),
      fetchJsonWithTimeout(`https://data-api.binance.vision/api/v3/aggTrades?symbol=${vsym}&limit=400`),
    ]);
    if (Array.isArray(d?.bids) && d.bids.length && Array.isArray(d?.asks) && d.asks.length && Array.isArray(tr)) {
      return {
        bids: d.bids.map((r: any) => [Number(r[0]) * scale, Number(r[1]) / scale]),
        asks: d.asks.map((r: any) => [Number(r[0]) * scale, Number(r[1]) / scale]),
        trades: tr.map((r: any) => ({
          t: Number(r.T),
          price: Number(r.p) * scale,
          qty: Number(r.q) / scale,
          side: r.m ? "buy" : "sell",
        })),
      };
    }
  } catch {}
  return null;
}

async function fetchBybitBookAndTrades(bsym: string): Promise<any | null> {
  try {
    const [d, tr] = await Promise.all([
      fetchJsonWithTimeout(`https://api.bybit.com/v5/market/orderbook?category=linear&symbol=${bsym}&limit=25`),
      fetchJsonWithTimeout(`https://api.bybit.com/v5/market/recent-trade?category=linear&symbol=${bsym}&limit=400`),
    ]);
    const b = d?.result?.b;
    const a = d?.result?.a;
    const list = tr?.result?.list;
    if (Array.isArray(b) && b.length && Array.isArray(a) && a.length && Array.isArray(list)) {
      return {
        bids: b.map((r: any) => [Number(r[0]), Number(r[1])]),
        asks: a.map((r: any) => [Number(r[0]), Number(r[1])]),
        trades: list.map((r: any) => ({
          t: Number(r.time),
          price: Number(r.price),
          qty: Number(r.size),
          side: String(r.side || "").toLowerCase() === "sell" ? "buy" : "sell",
        })),
      };
    }
  } catch {}
  return null;
}

async function fetchOkxBookAndTrades(symU: string): Promise<any | null> {
  const base = symU.startsWith("1000") && symU.length > 4 ? symU.slice(4) : symU;
  const scale = symU.startsWith("1000") && base !== symU ? 1000 : 1;
  const instId = `${base}-USDT-SWAP`;
  const ct = OKX_CTVAL_MAP[base] ?? 1;
  for (const host of ["https://www.okx.com", "https://aws.okx.com"]) {
    try {
      const [d, tr] = await Promise.all([
        fetchJsonWithTimeout(`${host}/api/v5/market/books?instId=${instId}&sz=20`),
        fetchJsonWithTimeout(`${host}/api/v5/market/trades?instId=${instId}&limit=300`),
      ]);
      const bk = d?.data?.[0];
      const list = tr?.data;
      if (Array.isArray(bk?.bids) && bk.bids.length && Array.isArray(bk?.asks) && bk.asks.length && Array.isArray(list)) {
        return {
          bids: bk.bids.map((r: any) => [Number(r[0]) * scale, (Number(r[1]) * ct) / scale]),
          asks: bk.asks.map((r: any) => [Number(r[0]) * scale, (Number(r[1]) * ct) / scale]),
          trades: list.map((r: any) => ({
            t: Number(r.ts),
            price: Number(r.px) * scale,
            qty: (Number(r.sz) * ct) / scale,
            side: String(r.side || "").toLowerCase() === "sell" ? "buy" : "sell",
          })),
        };
      }
    } catch {}
  }
  return null;
}

async function fetchHlBookAndTrades(symU: string): Promise<any | null> {
  const { coin } = resolveHlCoin(symU);
  const scale = coin.startsWith("k") && !symU.startsWith("1000") ? 0.001 : 1.0;
  try {
    const [bk, trs] = await Promise.all([
      postHlInfo({ type: "l2Book", coin }),
      postHlInfo({ type: "recentTrades", coin }).catch(() => []),
    ]);
    const lvls = bk?.levels;
    if (Array.isArray(lvls) && lvls.length === 2 && lvls[0]?.length && lvls[1]?.length) {
      return {
        bids: lvls[0].map((r: any) => [Number(r.px) * scale, Number(r.sz) / scale]),
        asks: lvls[1].map((r: any) => [Number(r.px) * scale, Number(r.sz) / scale]),
        trades: Array.isArray(trs)
          ? trs.map((r: any) => ({
              t: Number(r.time),
              price: Number(r.px) * scale,
              qty: Number(r.sz) / scale,
              side: String(r.side || "").toUpperCase() === "B" ? "sell" : "buy",
            }))
          : [],
      };
    }
  } catch {}
  return null;
}

async function fetchBrowserLiqTape(sym: string): Promise<{ checked: boolean; events: any[] }> {
  const symU = normBaseSym(sym);
  const wsRows = useTerminalStore.getState().liqTapeRows || [];
  const events: any[] = wsRows.slice(0, 150).map((r) => ({
    t: r.t,
    sym: r.sym,
    venue: r.venue,
    side: r.side,
    price: r.price,
    qty: r.qty,
    usd: r.usd,
  }));

  const fams = Array.from(new Set([
    ...(!isFxSym(symU) && !NON_BINANCE_SYMS.has(symU) ? [`${symU}-USDT`] : []),
    "BTC-USDT", "ETH-USDT", "SOL-USDT", "XRP-USDT", "DOGE-USDT",
  ])).slice(0, 4);

  await Promise.all(
    fams.map(async (fam) => {
      const base = fam.split("-")[0];
      const ct = OKX_CTVAL_MAP[base] ?? 1;
      for (const host of ["https://www.okx.com", "https://aws.okx.com"]) {
        try {
          const j = await fetchJsonWithTimeout(`${host}/api/v5/public/liquidation-orders?instType=SWAP&instFamily=${fam}&state=filled`, {}, 3200);
          if (!Array.isArray(j?.data)) continue;
          for (const blk of j.data) {
            for (const det of blk?.details || []) {
              const t = Number(det.ts || det.time || 0);
              const px = Number(det.bkPx || 0);
              const sz = Number(det.sz || 0);
              if (t > 0 && px > 0 && sz > 0) {
                const qty = sz * ct;
                const posSide = String(det.posSide || "").toLowerCase();
                const side = posSide === "long" || posSide === "short"
                  ? posSide
                  : String(det.side || "").toLowerCase() === "sell" ? "long" : "short";
                events.push({ t, sym: base, venue: "okx", side, price: px, qty, usd: qty * px });
              }
            }
          }
          break;
        } catch {}
      }
    }),
  );

  return { checked: true, events };
}

async function fetchBrowserGexRaw(sym: string): Promise<Record<string, any> | null> {
  const symU = normBaseSym(sym);
  if (!["BTC", "ETH", "SOL", "XRP", "DOGE"].includes(symU)) return null;
  const out: Record<string, any> = {};
  const tasks: Promise<void>[] = [];
  if (symU === "BTC" || symU === "ETH") {
    tasks.push(
      fetchJsonWithTimeout(`https://www.deribit.com/api/v2/public/get_book_summary_by_currency?currency=${symU}&kind=option`, {}, 5500)
        .then((j) => { if (Array.isArray(j?.result)) out.deribit = j.result; })
        .catch(() => {}),
    );
  }
  tasks.push(
    fetchJsonWithTimeout(`https://api.bybit.com/v5/market/tickers?category=option&baseCoin=${symU}`, {}, 5500)
      .then((j) => { if (Array.isArray(j?.result?.list)) out.bybit = j.result.list; })
      .catch(() => {}),
  );
  await Promise.all(tasks);
  return Object.keys(out).length ? out : null;
}

async function fetchBrowserWhalesRaw(): Promise<Record<string, any> | null> {
  try {
    const [mids, xyzMids] = await Promise.all([
      postHlInfo({ type: "allMids" }, 4500).catch(() => ({})),
      postHlInfo({ type: "allMids", dex: "xyz" }, 4500).catch(() => ({})),
    ]);
    const customRaw = useTerminalStore.getState().customWhaleRaw || "";
    const customAddrs = customRaw
      .split(",")
      .map((s) => s.trim().split(":")[0]?.trim().toLowerCase())
      .filter((a) => a && /^0x[0-9a-f]{40}$/.test(a));
    const addrs = Array.from(new Set([...customAddrs, ..._whaleSeedAddrs])).slice(0, 10);
    const wallets: any[] = [];
    await Promise.all([
      ...addrs.map(async (address) => {
        try {
          const [orders, state] = await Promise.all([
            postHlInfo({ type: "frontendOpenOrders", user: address }, 4500),
            postHlInfo({ type: "clearinghouseState", user: address }, 4500),
          ]);
          if (Array.isArray(orders) && state && typeof state === "object" && "marginSummary" in state) {
            wallets.push({ address, dex: "main", orders, state });
          }
        } catch {}
      }),
      ...addrs.slice(0, 4).map(async (address) => {
        try {
          const [orders, state] = await Promise.all([
            postHlInfo({ type: "frontendOpenOrders", user: address, dex: "xyz" }, 4500),
            postHlInfo({ type: "clearinghouseState", user: address, dex: "xyz" }, 4500),
          ]);
          if (Array.isArray(orders) && state && typeof state === "object" && "marginSummary" in state) {
            wallets.push({ address, dex: "xyz", orders, state });
          }
        } catch {}
      }),
    ]);
    if (!wallets.length) return null;
    return { mids: mids || {}, xyzMids: xyzMids || {}, wallets };
  } catch {
    return null;
  }
}

export async function probeAndDetectClientBridge(): Promise<boolean> {
  if (typeof window === "undefined") return false;
  if (_bridgeActive) return true;
  if (_probePromise) return _probePromise;
  // Cooldown after a failed probe: never cache the failure (a server restart or
  // transient /health error must not disable the bridge for the page's lifetime).
  if (_probeFailedAt && Date.now() - _probeFailedAt < 10_000) return false;
  const probe = (async () => {
    const isPreviewHost = window.location.hostname.endsWith(".e2b.app");
    try {
      const resp = await fetch("/health", { cache: "no-store" });
      if (resp.ok) {
        const h = await resp.json();
        if (Array.isArray(h?.whale_seed_addresses) && h.whale_seed_addresses.length) {
          _whaleSeedAddrs = h.whale_seed_addresses;
        }
        if (h?.outbound_exchange_reachable === false || isPreviewHost) {
          _bridgeActive = true;
          startClientBridgeLoops();
          return true;
        }
      }
    } catch {}
    if (isPreviewHost) {
      _bridgeActive = true;
      startClientBridgeLoops();
      return true;
    }
    return false;
  })();
  _probePromise = probe;
  try {
    const ok = await probe;
    if (!ok) _probeFailedAt = Date.now();
    return ok;
  } finally {
    // Keep a successful activation cached via _bridgeActive; always release the
    // in-flight slot so a failed probe can be retried after the cooldown. Only
    // clear if we still own the slot (a newer probe may have replaced it).
    if (!_bridgeActive && _probePromise === probe) _probePromise = null;
  }
}

export async function waitInitialBridgeIfActive(): Promise<void> {
  if (!_bridgeActive || !_initialHydrationPromise) return;
  try {
    await _initialHydrationPromise;
  } catch {}
}

export async function hydrateBridgeForSelection(sym: string, tf: string): Promise<void> {
  const active = await probeAndDetectClientBridge();
  if (!active) return;

  const symU = normBaseSym(sym);
  const selKey = `${symU}:${tf}`;
  const lastAt = _selectionHydratedAt.get(selKey) || 0;
  if (Date.now() - lastAt < 4000) return;

  const run = async () => {
    const tfs = Array.from(new Set([tf, "15m", "1h", "4h"]));
    const klinesMap: Record<string, Record<string, any[]>> = { [symU]: {} };
    const oiMap: Record<string, Record<string, Record<string, number>>> = { [symU]: {} };

    const [tfResults, btc15m, oiMain, oi15m, liveSt, venueMkt, liqTape] = await Promise.all([
      Promise.all(tfs.map(async (t) => [t, await fetchBrowserKlines(symU, t, t === tf ? 420 : 280)] as const)),
      symU === "BTC" || isFxSym(symU) ? Promise.resolve([]) : fetchBrowserKlines("BTC", "15m", 140),
      fetchBrowserOiHistory(symU, tf, 220),
      tf === "15m" ? Promise.resolve({}) : fetchBrowserOiHistory(symU, "15m", 200),
      fetchBrowserLiveStats(symU),
      fetchBrowserVenueMarket(symU),
      fetchBrowserLiqTape(symU),
    ]);

    for (const [t, rows] of tfResults) {
      if (rows.length) klinesMap[symU][t] = rows;
    }
    if (btc15m.length) {
      klinesMap.BTC = { ...(klinesMap.BTC || {}), "15m": btc15m };
    }
    if (Object.keys(oiMain).length) oiMap[symU][tf] = oiMain;
    if (Object.keys(oi15m).length) oiMap[symU]["15m"] = oi15m;

    const payload: Record<string, any> = {
      klines: klinesMap,
      oi: oiMap,
      liqTape,
    };
    if (liveSt) payload.liveStats = { [symU]: liveSt };
    if (Object.keys(venueMkt).length) payload.venueMarket = { [symU]: venueMkt };

    const pushed = await pushBridgePayload(payload);
    if (pushed) {
      _selectionHydratedAt.set(selKey, Date.now());
      _spikeHydratedAt.set(symU, Date.now());
    }

    // Companion wave (Confluence TFs + GEX + Whales + Radar Pack) right behind Phase 1
    void hydrateCompanionData(symU);
  };

  const p = run();
  if (!_initialHydrationPromise) _initialHydrationPromise = p;
  await p;
}

let _companionPromise: Promise<void> | null = null;
let _companionInFlight = false;
let _lastCompanionAt = 0;
let _lastCompanionSym = "";

export async function waitCompanionBridgeIfActive(): Promise<void> {
  if (!_bridgeActive || !_companionPromise) return;
  try {
    await Promise.race([
      _companionPromise,
      new Promise<void>((resolve) => setTimeout(resolve, 4200)),
    ]);
  } catch {}
}

export async function hydrateBridgeRadarPack(packId?: string): Promise<void> {
  const active = await probeAndDetectClientBridge();
  if (!active) return;
  const s = useTerminalStore.getState();
  const id = packId || s.sweepRadarPack || "core";
  const packSyms = (RADAR_PACK_OPTIONS.find((p) => p.id === id)?.syms || RADAR_PACK_OPTIONS[0].syms)
    .map(normBaseSym)
    .filter((x) => !YAHOO_ONLY_ETFS.has(x))
    .slice(0, 14);
  const rows = await Promise.all(packSyms.map(async (rs) => [rs, await fetchBrowserKlines(rs, "15m", 260)] as const));
  const klines: Record<string, Record<string, any[]>> = {};
  for (const [rs, r] of rows) {
    if (r.length) klines[rs] = { "15m": r };
  }
  if (Object.keys(klines).length) {
    await pushBridgePayload({ klines });
  }
}

const _bosHydratedAt = new Map<string, number>();

export async function hydrateBridgeBosSyms(syms: string[], tf: string): Promise<void> {
  const active = await probeAndDetectClientBridge();
  if (!active) return;
  const now = Date.now();
  const todo = syms
    .map(normBaseSym)
    .filter((x) => !isFxSym(x) && !YAHOO_ONLY_ETFS.has(x) && now - (_bosHydratedAt.get(`${x}:${tf}`) || 0) > 45_000)
    .slice(0, 14);
  if (!todo.length) return;
  const rows = await Promise.all(todo.map(async (rs) => [rs, await fetchBrowserKlines(rs, tf, 220)] as const));
  const klines: Record<string, Record<string, any[]>> = {};
  for (const [rs, r] of rows) {
    if (r.length) {
      klines[rs] = { [tf]: r };
      _bosHydratedAt.set(`${rs}:${tf}`, Date.now());
    }
  }
  if (Object.keys(klines).length) {
    await pushBridgePayload({ klines });
  }
}

async function hydrateCompanionData(symU: string): Promise<void> {
  if (_companionInFlight && _companionPromise) return _companionPromise;
  const now = Date.now();
  if (_lastCompanionSym === symU && now - _lastCompanionAt < 22_000) return;
  _companionInFlight = true;
  _companionPromise = (async () => {
    try {
      const s = useTerminalStore.getState();
      const packId = s.sweepRadarPack || "core";
      const packSyms = (RADAR_PACK_OPTIONS.find((p) => p.id === packId)?.syms || RADAR_PACK_OPTIONS[0].syms)
        .map(normBaseSym)
        .filter((x) => !YAHOO_ONLY_ETFS.has(x) && x !== symU)
        .slice(0, 14);

      const [conf5m, conf30m, conf2h, oi5m, oi30m, gex, whales, radarRows] = await Promise.all([
        fetchBrowserKlines(symU, "5m", 300),
        fetchBrowserKlines(symU, "30m", 350),
        fetchBrowserKlines(symU, "2h", 360),
        fetchBrowserOiHistory(symU, "5m", 200),
        fetchBrowserOiHistory(symU, "30m", 200),
        fetchBrowserGexRaw(symU),
        now - _lastCompanionAt > 25_000 || !_lastCompanionAt ? fetchBrowserWhalesRaw() : Promise.resolve(null),
        Promise.all(packSyms.map(async (rs) => [rs, await fetchBrowserKlines(rs, "15m", 260)] as const)),
      ]);

      const klines: Record<string, Record<string, any[]>> = { [symU]: {} };
      if (conf5m.length) klines[symU]["5m"] = conf5m;
      if (conf30m.length) klines[symU]["30m"] = conf30m;
      if (conf2h.length) klines[symU]["2h"] = conf2h;
      for (const [rs, rows] of radarRows) {
        if (rows.length) klines[rs] = { "15m": rows };
      }

      const oi: Record<string, Record<string, Record<string, number>>> = { [symU]: {} };
      if (Object.keys(oi5m).length) oi[symU]["5m"] = oi5m;
      if (Object.keys(oi30m).length) oi[symU]["30m"] = oi30m;

      const payload: Record<string, any> = { klines, oi };
      if (gex) payload.gexRaw = { [symU]: gex };
      if (whales) payload.whalesRaw = whales;

      await pushBridgePayload(payload);
      _lastCompanionSym = symU;
      _lastCompanionAt = Date.now();
    } catch {} finally {
      _companionInFlight = false;
    }
  })();
  return _companionPromise;
}

export async function ensureSpikeFeedBridged(sym: string): Promise<void> {
  if (!_bridgeActive) return;
  const symU = normBaseSym(sym);
  if (isFxSym(symU) || YAHOO_ONLY_ETFS.has(symU)) return;
  const prev = _spikeHydratedAt.get(symU) || 0;
  if (Date.now() - prev < 55_000) return;
  try {
    const [k15, k30, k4h, oi30] = await Promise.all([
      fetchBrowserKlines(symU, "15m", 320),
      fetchBrowserKlines(symU, "30m", 360),
      fetchBrowserKlines(symU, "4h", 300),
      fetchBrowserOiHistory(symU, "30m", 240),
    ]);
    if (!k30.length && !k15.length) return;
    const payload: Record<string, any> = {
      klines: { [symU]: { ...(k15.length ? { "15m": k15 } : {}), ...(k30.length ? { "30m": k30 } : {}), ...(k4h.length ? { "4h": k4h } : {}) } },
    };
    if (Object.keys(oi30).length) {
      payload.oi = { [symU]: { "30m": oi30 } };
    }
    const ok = await pushBridgePayload(payload);
    if (ok) _spikeHydratedAt.set(symU, Date.now());
  } catch {}
}

export async function ensureInstitutionalBridged(entryId: string, btcAddress: string): Promise<void> {
  const active = await probeAndDetectClientBridge();
  if (!active || !entryId || !btcAddress) return;
  for (const base of ["https://mempool.space/api", "https://blockstream.info/api"]) {
    try {
      const [blocks, address, txs] = await Promise.all([
        fetchJsonWithTimeout(`${base}/blocks`, {}, 4500),
        fetchJsonWithTimeout(`${base}/address/${btcAddress}`, {}, 4500),
        fetchJsonWithTimeout(`${base}/address/${btcAddress}/txs`, {}, 4500),
      ]);
      if (Array.isArray(blocks) && address?.address === btcAddress && Array.isArray(txs)) {
        await pushBridgePayload({ institutionalRaw: { [entryId]: { blocks: blocks.slice(0, 3), address, txs: txs.slice(0, 40) } } });
        return;
      }
    } catch {}
  }
}

function startClientBridgeLoops(): void {
  if (typeof window === "undefined") return;
  if (!_fastLoopTimer) {
    _fastLoopTimer = window.setInterval(async () => {
      if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
      if (!_bridgeActive) return;
      const s = useTerminalStore.getState();
      const symU = normBaseSym(s.sym);
      try {
        const [kTail, k15Tail, liveSt, venueMkt, liqTape] = await Promise.all([
          fetchBrowserKlines(symU, s.tf, 24),
          s.tf === "15m" ? Promise.resolve([]) : fetchBrowserKlines(symU, "15m", 16),
          fetchBrowserLiveStats(symU),
          fetchBrowserVenueMarket(symU),
          fetchBrowserLiqTape(symU),
        ]);
        const klines: Record<string, Record<string, any[]>> = { [symU]: {} };
        if (kTail.length) klines[symU][s.tf] = kTail;
        if (k15Tail.length) klines[symU]["15m"] = k15Tail;
        const payload: Record<string, any> = { klines, liqTape };
        if (liveSt) payload.liveStats = { [symU]: liveSt };
        if (Object.keys(venueMkt).length) payload.venueMarket = { [symU]: venueMkt };
        await pushBridgePayload(payload);
      } catch {}
    }, 5500);
  }
  if (!_slowLoopTimer) {
    _slowLoopTimer = window.setInterval(() => {
      if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
      if (!_bridgeActive) return;
      const s = useTerminalStore.getState();
      void hydrateCompanionData(normBaseSym(s.sym));
    }, 28_000);
  }
}

export function stopClientBridgeLoops(): void {
  if (_fastLoopTimer) { clearInterval(_fastLoopTimer); _fastLoopTimer = 0; }
  if (_slowLoopTimer) { clearInterval(_slowLoopTimer); _slowLoopTimer = 0; }
}

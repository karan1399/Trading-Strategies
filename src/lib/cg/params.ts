/**
 * Shared upstream-param validation for API routes.
 *
 * Query params must NEVER be interpolated into upstream URLs unvalidated:
 * URLSearchParams.get() decodes %26/%23, so a raw `interval` can inject
 * arbitrary upstream query params (&limit=... — clamp bypass, response
 * amplification) or truncate the query (#). These helpers are the single
 * chokepoint: allowlist intervals, clamp limits from BOTH sides, and
 * shape-check instrument keys.
 */

import { leadInstr } from "./assets";

export const INTERVALS = new Set(["m1", "m3", "m5", "m15", "m30", "h1", "h2", "h4", "h6", "h12", "d1", "w1"]);

const PAGE_TO_M: Record<string, string> = {
  "1m": "m1", "3m": "m3", "5m": "m5", "15m": "m15", "30m": "m30",
  "1h": "h1", "2h": "h2", "4h": "h4", "6h": "h6", "12h": "h12",
  "1d": "d1", "1w": "w1",
};

const M_TO_PAGE: Record<string, string> = Object.fromEntries(
  Object.entries(PAGE_TO_M).map(([p, m]) => [m, p])
);

/** Returns canonical interval (`m15`, `h1`, ...) if allowlisted (accepts `15m`/`1h` aliases), else null (route should 400). */
export function parseInterval(v: string | null | undefined, fallback = "m15"): string | null {
  const s = (v ?? fallback).trim().toLowerCase();
  const norm = PAGE_TO_M[s] ?? s;
  return INTERVALS.has(norm) ? norm : null;
}

/** Convert canonical `m15`/`h1` interval to page/Binance `15m`/`1h` notation. */
export function toPageInterval(v: string): string {
  const s = v.trim().toLowerCase();
  return M_TO_PAGE[s] ?? s;
}

/** Read `?itv=` or `?interval=` (accepts both `m15` and `15m` notations; invalid value returns null). */
export function readIntervalParam(sp: URLSearchParams, fallback = "m15"): string | null {
  const raw = sp.get("itv")?.trim() || sp.get("interval")?.trim() || null;
  return parseInterval(raw, fallback);
}

/**
 * Read a base asset symbol from `?sym=` or `?symbol=`.
 * Normalizes `Binance_ETHUSDT` / `OKX_ETH-USDT-SWAP` / `ETHUSDT` -> `ETH` so
 * callers using `?symbol=` never silently fall back to BTC.
 */
export function readSymParam(sp: URLSearchParams, fallback = "BTC"): string {
  const raw = (sp.get("sym")?.trim() || sp.get("symbol")?.trim() || fallback).trim().toUpperCase();
  if (!raw) return "";
  const pairMatch = raw.match(/^[A-Z0-9]+_([A-Z0-9]+?)(?:-USDT-SWAP|-USDT|-USD|USDT)$/);
  if (pairMatch) return pairMatch[1];
  if (raw.endsWith("USDT") && raw.length > 4) return raw.slice(0, -4);
  return raw;
}

/**
 * Read an instrument key (`Binance_ETHUSDT`) from `?symbol=` or `?sym=`.
 * Bare base symbols (`?sym=ETH`, `?symbol=ETH`, `?symbol=ETHUSDT`) expand via `leadInstr()`.
 */
export function resolveInstrParam(sp: URLSearchParams, fallback = "Binance_BTCUSDT"): string {
  const raw = (sp.get("symbol")?.trim() || sp.get("sym")?.trim() || fallback).trim();
  if (!raw) return fallback;
  if (raw.includes("_")) return raw;
  if (/^[A-Za-z0-9]{2,20}$/.test(raw)) {
    const up = raw.toUpperCase();
    const base = up.endsWith("USDT") && up.length > 4 ? up.slice(0, -4) : up;
    return leadInstr(base);
  }
  return raw;
}

/** Clamp a numeric limit from both sides (fallback on garbage/negative). */
export function clampLimit(v: string | null, fallback: number, max: number): number {
  const n = Number(v);
  if (!Number.isFinite(n) || n < 1) return fallback;
  return Math.min(Math.floor(n), max);
}

/** Instrument keys are `Exchange_SYMBOLQUOTE` — shape-gate before upstream use. */
export function instrumentKeyOK(s: string): boolean {
  return /^[A-Za-z0-9_-]{3,48}$/.test(s);
}

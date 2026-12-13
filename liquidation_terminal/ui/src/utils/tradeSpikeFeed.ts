import type { LiquidationCandle, TradeSpikeSignal } from "./liquidationSpikeSignal";

export const TRADE_LOG_LIMIT = 2000;
const BAR_SECONDS = 30 * 60;

export interface TradeSpikeCoverage {
  total: number;
  ready: number;
  pending: number;
  delayed: number;
  unavailable: number;
}

export interface CandleSyncContext {
  sym: string;
  candles: readonly LiquidationCandle[];
  cutoff: number;
  reconcile?: (signal: TradeSpikeSignal, candles: readonly LiquidationCandle[], cutoff: number) => TradeSpikeSignal;
}

function tradeConfirmKey(row: TradeSpikeSignal): string {
  const tag = row.setupTag === "SQZ" ? "SQZ" : "Z2";
  return `${row.sym}:${tag}:${row.side}:${Number(row.confirmBarAt || 0)}`;
}

export function mergeTradeSpikeSignals(
  prior: TradeSpikeSignal[],
  scanned: TradeSpikeSignal[],
  startedAt: number,
  now: number,
  dismissedIds?: ReadonlySet<string>,
  candleCtx?: CandleSyncContext,
) {
  const scannedById = new Map(scanned.map((r) => [r.id, r]));
  const scannedByKey = new Map<string, TradeSpikeSignal>();
  for (const r of scanned) {
    const ck = tradeConfirmKey(r);
    if (!scannedByKey.has(ck)) scannedByKey.set(ck, r);
  }
  let changed = false;
  const updatedPrior: TradeSpikeSignal[] = [];
  const seenIds = new Set<string>();
  const seenKeys = new Set<string>();
  for (const prev of prior) {
    const prevKey = tradeConfirmKey(prev);
    if (seenIds.has(prev.id) || (prev.confirmBarAt > 0 && seenKeys.has(prevKey))) {
      changed = true;
      continue;
    }
    const freshRow = scannedById.get(prev.id) ?? (prev.confirmBarAt > 0 ? scannedByKey.get(prevKey) : undefined);
    if (freshRow) {
      seenIds.add(prev.id);
      seenIds.add(freshRow.id);
      seenKeys.add(prevKey);
      seenKeys.add(tradeConfirmKey(freshRow));
      if (
        freshRow.id !== prev.id ||
        freshRow.tradeStatus !== prev.tradeStatus ||
        freshRow.exitAt !== prev.exitAt ||
        Boolean(freshRow.sudoTpHit) !== Boolean(prev.sudoTpHit) ||
        Number(freshRow.maxR ?? 0) > Number(prev.maxR ?? 0) + 0.01
      ) {
        changed = true;
      }
      updatedPrior.push(freshRow);
    } else {
      let nextPrev = prev;
      if (
        prev.tradeStatus === "RUNNING" &&
        candleCtx &&
        candleCtx.sym === prev.sym &&
        candleCtx.candles.length > 0 &&
        candleCtx.reconcile
      ) {
        nextPrev = candleCtx.reconcile(prev, candleCtx.candles, candleCtx.cutoff);
        if (
          nextPrev.tradeStatus !== prev.tradeStatus ||
          Boolean(nextPrev.sudoTpHit) !== Boolean(prev.sudoTpHit) ||
          Number(nextPrev.maxR ?? 0) > Number(prev.maxR ?? 0) + 0.01
        ) {
          changed = true;
        }
      }
      seenIds.add(prev.id);
      if (prev.confirmBarAt > 0) seenKeys.add(prevKey);
      updatedPrior.push(nextPrev);
    }
  }
  const additions = scanned.filter((row) => {
    const ck = tradeConfirmKey(row);
    if (seenIds.has(row.id) || (row.confirmBarAt > 0 && seenKeys.has(ck))) return false;
    seenIds.add(row.id);
    if (row.confirmBarAt > 0) seenKeys.add(ck);
    return true;
  });
  if (!additions.length && !changed) return { log: prior, fresh: [] };
  const log = [...additions, ...updatedPrior]
    .sort((a, b) => b.confirmedAt - a.confirmedAt || b.spikeAt - a.spikeAt)
    .slice(0, TRADE_LOG_LIMIT);
  const fresh = additions.filter((row) =>
    !dismissedIds?.has(row.id) &&
    row.confirmedAt <= now &&
    (now - row.confirmedAt < BAR_SECONDS || row.confirmedAt > startedAt) &&
    now - row.confirmedAt < BAR_SECONDS);
  return { log, fresh };
}

export function nextTradeSpikePoll(now: number, position: number, hasWatch = false) {
  // Poll armed Wait-list markets immediately after each 30m close; spread idle markets afterward.
  return (Math.floor(now / BAR_SECONDS) + 1) * BAR_SECONDS + (hasWatch ? 2 : 4 + position);
}

import type { LiquidationCandle, TradeSpikeSignal } from "./liquidationSpikeSignal";

export const TRADE_LOG_LIMIT = 750;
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

export function mergeTradeSpikeSignals(
  prior: TradeSpikeSignal[],
  scanned: TradeSpikeSignal[],
  startedAt: number,
  now: number,
  dismissedIds?: ReadonlySet<string>,
  candleCtx?: CandleSyncContext,
) {
  const scannedById = new Map(scanned.map((r) => [r.id, r]));
  let changed = false;
  const updatedPrior: TradeSpikeSignal[] = [];
  const seen = new Set<string>();
  for (const prev of prior) {
    const freshRow = scannedById.get(prev.id);
    if (freshRow) {
      seen.add(prev.id);
      if (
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
      seen.add(prev.id);
      updatedPrior.push(nextPrev);
    }
  }
  const additions = scanned.filter((row) => {
    if (seen.has(row.id)) return false;
    seen.add(row.id);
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

export function nextTradeSpikePoll(now: number, position: number) {
  // Spread requests across the candle boundary instead of refreshing the full catalog at once.
  return (Math.floor(now / BAR_SECONDS) + 1) * BAR_SECONDS + 3 + position;
}

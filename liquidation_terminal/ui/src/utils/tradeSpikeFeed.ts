import type { TradeSpikeSignal } from "./liquidationSpikeSignal";

export const TRADE_LOG_LIMIT = 750;
const BAR_SECONDS = 15 * 60;

export interface TradeSpikeCoverage {
  total: number;
  ready: number;
  pending: number;
  delayed: number;
  unavailable: number;
}

export function mergeTradeSpikeSignals(
  prior: TradeSpikeSignal[],
  scanned: TradeSpikeSignal[],
  startedAt: number,
  now: number,
  dismissedIds?: ReadonlySet<string>,
) {
  const seen = new Set(prior.map((row) => row.id));
  const additions = scanned.filter((row) => {
    if (seen.has(row.id)) return false;
    seen.add(row.id);
    return true;
  });
  if (!additions.length) return { log: prior, fresh: [] };
  const log = [...additions, ...prior]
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

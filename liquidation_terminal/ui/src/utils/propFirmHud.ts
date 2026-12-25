type MaybeNumber = number | null;

export interface SignalTelemetry {
  sym: string;
  side: "long" | "short";
  setupTag: string;
  confirmBarAt: number;
  confirmedAt: number;
  convictionTier?: string;
  legendAligned?: boolean;
  legendBadges?: string[];
  physScore?: MaybeNumber;
}

interface EngineTelemetry {
  equity_verified?: boolean;
  equity_usd?: number;
  mt5_status?: { connected?: boolean; account_match?: boolean; company?: string; server?: string; balance?: number; book_risk_verified?: boolean };
  prop_firm?: { phase_start_balance_usd?: MaybeNumber; profit_target_usd?: number };
  breaker_state?: { day_start_eq?: number; daily_drop_usd?: number; peak_eq?: number; dd_pct?: number; daily_halted?: boolean };
  dd_limit_pct?: MaybeNumber;
  spread_gate?: { enabled?: boolean; daily_loss_halt_usd?: MaybeNumber; max_sl_ratio?: number };
  book_risk_usd?: number;
  max_book_risk_usd?: number;
  max_open_positions?: number;
  open_positions?: { entry?: number; logical_sl?: number; sl?: number; live_bid?: number; live_ask?: number }[];
}

function nonnegative(value: unknown): MaybeNumber {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
}

function positive(value: unknown): MaybeNumber {
  const numeric = nonnegative(value);
  return numeric != null && numeric > 0 ? numeric : null;
}

const money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
export function formatPropFirmUsd(value: MaybeNumber): string {
  return value == null ? "—" : money.format(value);
}

export function derivePropFirmHud(engine: EngineTelemetry | null, fresh: boolean) {
  const mt5 = engine?.mt5_status;
  const connected = fresh && mt5?.connected === true && mt5.account_match === true && engine?.equity_verified === true;
  const fundedNext = /fundednext/i.test(`${mt5?.company ?? ""} ${mt5?.server ?? ""}`);
  const equity = connected ? positive(engine.equity_usd) : null;
  const balance = connected ? nonnegative(mt5.balance) : null;
  const phaseStart = fundedNext ? positive(engine?.prop_firm?.phase_start_balance_usd) : null;
  const target = fundedNext ? positive(engine?.prop_firm?.profit_target_usd) : null;
  const remaining = balance != null && phaseStart != null && target != null ? Math.max(0, phaseStart + target - balance) : null;
  const breaker = connected ? engine.breaker_state : null;
  const dailyLimit = connected ? positive(engine.spread_gate?.daily_loss_halt_usd) : null;
  const dailyLoss = equity != null && positive(breaker?.day_start_eq) != null ? nonnegative(breaker?.daily_drop_usd) : null;
  const dailyRoom = dailyLimit != null && dailyLoss != null ? Math.max(0, dailyLimit - dailyLoss) : null;
  const ddLimit = connected ? positive(engine.dd_limit_pct) : null;
  const ddUsed = equity != null && positive(breaker?.peak_eq) != null ? nonnegative(breaker?.dd_pct) : null;
  const ddRoom = ddLimit != null && ddUsed != null ? Math.max(0, ddLimit - ddUsed) : null;
  const bookRisk = connected && mt5.book_risk_verified === true ? nonnegative(engine.book_risk_usd) : null;
  const bookLimit = connected ? nonnegative(engine.max_book_risk_usd) : null;
  const positions = connected && Array.isArray(engine.open_positions) ? engine.open_positions : null;
  const positionLimit = connected ? nonnegative(engine.max_open_positions) : null;
  const spreadLimit = connected && engine.spread_gate?.enabled === true ? positive(engine.spread_gate.max_sl_ratio) : null;
  const ratios = (positions ?? []).flatMap((position) => {
    const stop = positive(position.logical_sl) ?? positive(position.sl);
    const entry = positive(position.entry);
    const bid = positive(position.live_bid);
    const ask = positive(position.live_ask);
    return stop != null && entry != null && stop !== entry && bid != null && ask != null && ask >= bid
      ? [(ask - bid) / Math.abs(entry - stop)] : [];
  });
  const spreadRatio = ratios.length && ratios.length === positions?.length ? Math.max(...ratios) : null;
  return {
    connected, fundedNext, equity, balance, target, remaining, dailyLimit, dailyRoom, ddLimit, ddRoom,
    bookRisk, bookLimit, positions: positions?.length ?? null, positionLimit, spreadLimit, spreadRatio,
    dailyHalted: breaker?.daily_halted === true,
  };
}

const normSym = (sym: string) => sym.toUpperCase().replace(/\.(?:PI|P)$/i, "").replace(/USDT$/, "");

export function signalTelemetryKey(signal: Pick<SignalTelemetry, "sym" | "side" | "setupTag" | "confirmBarAt">) {
  return `${normSym(signal.sym)}:${signal.side}:${signal.setupTag.toUpperCase()}:${signal.confirmBarAt}`;
}

export function activeSignalTelemetry(rows: SignalTelemetry[] | undefined, sym: string, now: number) {
  return (rows ?? []).reduce<SignalTelemetry | null>((latest, signal) => (
    normSym(signal.sym) === normSym(sym) && signal.confirmedAt * 1000 <= now &&
    (!latest || signal.confirmedAt > latest.confirmedAt) ? signal : latest
  ), null);
}

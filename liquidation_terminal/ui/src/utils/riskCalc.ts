/**
 * Risk calculation — TypeScript mirror of research/risk_engine.py.
 * Signal-level sizing, hard gates, and portfolio state for the live terminal.
 * Constitution defaults: 1.0% equity risk ceiling, $5/trade, min 2R expected TP,
 * max 2 concurrent, 15% drawdown circuit-breaker.
 */

export interface RiskConfig {
  equity: number;
  equityRiskCeiling: number;   // fraction of equity per trade (0.01)
  perTradeRiskUsd: number;     // $5
  minExpectedR: number;        // 2.0
  maxConcurrent: number;       // 2
  exposureCapPct: number;      // 1.0
  circuitBreakerDd: number;    // 0.15
  winProbDefault: number;      // 0.55
}

export const DEFAULT_RISK_CONFIG: RiskConfig = {
  equity: 5000,
  equityRiskCeiling: 0.01,
  perTradeRiskUsd: 25,
  minExpectedR: 2.0,
  maxConcurrent: 2,
  exposureCapPct: 1.0,
  circuitBreakerDd: 0.15,
  winProbDefault: 0.55,
};

export interface SignalRisk {
  direction: number;
  entry: number;
  stop: number;
  target: number;
  riskPct: number;
  riskUsd: number;
  size: number;
  notional: number;
  expectedR: number;
  winProb: number;
  kellyFraction: number;
  approved: boolean;
  rejectReason: string;
}

export interface RiskState {
  equity: number;
  peakEquity: number;
  drawdownPct: number;
  realizedPnl: number;
  openPositions: number;
  exposurePct: number;
  halted: boolean;
}

export function sizeSignal(
  direction: number,
  entry: number,
  stop: number,
  target: number,
  winProb: number | undefined,
  stopDist: number | undefined,
  cfg: RiskConfig,
  openPositions: number,
): SignalRisk {
  const reasons: string[] = [];
  const validConfig = Object.values(cfg).every(v => typeof v === "number" && Number.isFinite(v))
    && cfg.equity > 0 && cfg.equityRiskCeiling > 0 && cfg.perTradeRiskUsd > 0
    && cfg.minExpectedR >= 0 && cfg.maxConcurrent > 0 && cfg.exposureCapPct > 0
    && cfg.circuitBreakerDd > 0 && cfg.circuitBreakerDd <= 1;
  const validPrices = [entry, stop, target].every(v => Number.isFinite(v) && v > 0);
  const validSide = (direction === 1 && stop < entry && target > entry)
    || (direction === -1 && stop > entry && target < entry);
  const wp = winProb ?? cfg.winProbDefault;
  const validProbability = Number.isFinite(wp) && wp >= 0 && wp <= 1;
  const wpClamped = validProbability ? Math.min(0.999, wp) : 0;
  const actualDist = Math.abs(entry - stop);
  const validDistance = Number.isFinite(actualDist) && actualDist > 0
    && (stopDist === undefined || Number.isFinite(stopDist) && stopDist >= actualDist);
  const dist = validDistance ? (stopDist ?? actualDist) : 0;
  // A user-editable local ceiling may tighten, never relax, the canonical 1% cap.
  const riskUsd = validConfig ? Math.min(cfg.equity * Math.min(0.01, cfg.equityRiskCeiling), cfg.perTradeRiskUsd) : 0;
  const riskPct = validConfig ? riskUsd / cfg.equity : 0;
  const rawSize = dist > 0 && validPrices && validSide && validProbability ? riskUsd / dist : 0;
  const size = Number.isFinite(rawSize) && Number.isFinite(rawSize * entry) ? rawSize : 0;
  const notional = size * (Number.isFinite(entry) ? entry : 0);
  const tpR = validPrices && dist > 0 ? Math.abs(target - entry) / dist : 0;
  const expectedR = Number.isFinite(tpR) ? wpClamped * tpR - (1 - wpClamped) : 0;
  const kelly = tpR > 0 && Number.isFinite(tpR) ? expectedR / tpR : 0;

  if (!validConfig) reasons.push("invalid account/risk configuration");
  if (!validPrices || !validSide || !validDistance) reasons.push("invalid entry/stop/target for direction");
  if (!validProbability) reasons.push("win probability must be between 0 and 1");
  if (!(riskUsd > 0) || !(size > 0)) reasons.push("no positive finite risk/size available");
  if (!Number.isFinite(openPositions) || openPositions < 0 || !Number.isInteger(openPositions)) reasons.push("invalid open position count");
  if (expectedR < cfg.minExpectedR) reasons.push(`expected_r ${expectedR.toFixed(2)}R < ${cfg.minExpectedR.toFixed(1)}R`);
  if (openPositions >= cfg.maxConcurrent) reasons.push(`max_concurrent ${cfg.maxConcurrent} reached`);
  if (validConfig && notional > cfg.equity * Math.min(1, cfg.exposureCapPct)) reasons.push("notional > equity/exposure cap");

  return {
    direction, entry, stop, target,
    riskPct, riskUsd, size, notional,
    expectedR, winProb: wpClamped, kellyFraction: Math.max(0, Math.min(1, kelly)),
    approved: reasons.length === 0,
    rejectReason: reasons.join("; "),
  };
}

export function riskState(cfg: RiskConfig, realizedPnl: number, openNotional: number, peakEquity: number): RiskState {
  const valid = [cfg.equity, realizedPnl, openNotional, peakEquity, cfg.circuitBreakerDd].every(Number.isFinite)
    && cfg.equity > 0 && openNotional >= 0 && peakEquity >= 0 && cfg.circuitBreakerDd > 0 && cfg.circuitBreakerDd <= 1;
  const equity = valid ? cfg.equity + realizedPnl : 0;
  const peak = valid ? Math.max(peakEquity, equity) : 0;
  const dd = peak > 0 ? (peak - equity) / peak : 0;
  const halted = !valid || equity <= 0 || dd >= cfg.circuitBreakerDd;
  return {
    equity,
    peakEquity: peak,
    drawdownPct: dd,
    realizedPnl,
    openPositions: 0,
    exposurePct: equity > 0 ? openNotional / equity : 0,
    halted,
  };
}

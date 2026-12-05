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
  perTradeRiskUsd: 5,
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
  const wp = winProb ?? cfg.winProbDefault;
  const wpClamped = Math.max(0, Math.min(0.999, wp));
  const riskUsd = Math.min(cfg.equity * cfg.equityRiskCeiling, cfg.perTradeRiskUsd);
  const riskPct = cfg.equity > 0 ? riskUsd / cfg.equity : 0;
  const dist = stopDist ?? Math.abs(entry - stop);
  const size = dist > 0 ? riskUsd / dist : 0;
  const notional = size * entry;
  const tpR = dist > 0 ? Math.abs(target - entry) / dist : 0;
  const expectedR = wpClamped * tpR - (1 - wpClamped);
  const kelly = tpR > 0 ? (wpClamped * tpR - (1 - wpClamped)) / tpR : 0;

  const reasons: string[] = [];
  if (expectedR < cfg.minExpectedR) reasons.push(`expected_r ${expectedR.toFixed(2)}R < ${cfg.minExpectedR.toFixed(1)}R`);
  if (riskPct > cfg.equityRiskCeiling) reasons.push(`risk ${(riskPct * 100).toFixed(2)}% > ceiling ${(cfg.equityRiskCeiling * 100).toFixed(2)}%`);
  if (openPositions >= cfg.maxConcurrent) reasons.push(`max_concurrent ${cfg.maxConcurrent} reached`);
  if (notional > cfg.equity) reasons.push("notional > equity");

  return {
    direction, entry, stop, target,
    riskPct, riskUsd, size, notional,
    expectedR, winProb: wpClamped, kellyFraction: Math.max(0, Math.min(1, kelly)),
    approved: reasons.length === 0,
    rejectReason: reasons.join("; "),
  };
}

export function riskState(cfg: RiskConfig, realizedPnl: number, openNotional: number, peakEquity: number): RiskState {
  const equity = cfg.equity + realizedPnl;
  const peak = Math.max(peakEquity, equity);
  const dd = peak > 0 ? (peak - equity) / peak : 0;
  const halted = dd >= cfg.circuitBreakerDd;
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

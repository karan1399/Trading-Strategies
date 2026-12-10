import type { TerminalState } from "../store/terminalStore";
import type { FpSignal } from "../types/terminal";

type PlanState = Pick<TerminalState, "data" | "sigData" | "showSignals" | "enabledSigTypes" | "selectedSigIdx" | "replayBarIdx">;

export function bosConfirmedAt(sig: FpSignal, chartBarSec: number): number {
  if (sig.signalTf === "1h" && sig.confirmTs1h != null) return sig.confirmTs1h + 3600;
  return Math.max(sig.causalConfirmTs ?? 0, sig.ts + chartBarSec);
}

export function displayedBosPlan(_state: PlanState): FpSignal | undefined {
  // Legacy BOS / LQR / KRJ / OFB setup plans removed per operator directive:
  // only the 30m Liq Z > 2 Short + 4H EMA89 (SL +1.25 ATR, TP 3.0R, latest Z>2 watch) strategy is active.
  return undefined;
}

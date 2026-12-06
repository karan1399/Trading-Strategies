import type { TerminalState } from "../store/terminalStore";
import type { FpSignal } from "../types/terminal";

type PlanState = Pick<TerminalState, "data" | "sigData" | "showSignals" | "enabledSigTypes" | "selectedSigIdx" | "replayBarIdx">;

export function bosConfirmedAt(sig: FpSignal, chartBarSec: number): number {
  if (sig.signalTf === "1h" && sig.confirmTs1h != null) return sig.confirmTs1h + 3600;
  return Math.max(sig.causalConfirmTs ?? 0, sig.ts + chartBarSec);
}

export function displayedBosPlan(state: PlanState): FpSignal | undefined {
  if (!state.showSignals) return;
  const candles = state.data?.candles;
  if (!candles?.length) return;
  const barSec = (state.data.barMinutes || 15) * 60;
  const lastIndex = state.replayBarIdx >= 0 ? state.replayBarIdx : candles.length - 1;
  const end = (candles[lastIndex]?.time ?? 0) + (state.replayBarIdx >= 0 ? barSec : 0);
  let recent: FpSignal | undefined;
  for (const sig of (state.sigData?.signals ?? []) as FpSignal[]) {
    const isPlanSig = sig.t === "lqb" || sig.t === "lqr" || sig.t === "krj" || sig.t === "ofb";
    if (!isPlanSig || !state.enabledSigTypes.includes(sig.t) || sig.isClosed === false || !sig.retestEntry || !sig.sl || !sig.tp2r) continue;
    const confirmed = bosConfirmedAt(sig, barSec);
    const age = end - confirmed;
    if (age < 0) continue;
    if (sig.i === state.selectedSigIdx) return sig;
    const nativeBarSec = sig.signalTf === "1h" ? 3600 : 900;
    if (age <= 6 * nativeBarSec && (!recent || sig.ts > recent.ts)) recent = sig;
  }
  return recent;
}

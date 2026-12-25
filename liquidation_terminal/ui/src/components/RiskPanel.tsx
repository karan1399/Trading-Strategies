import React, { useEffect, useMemo, useState } from "react";
import { AlertTriangle, Gauge, ShieldCheck, TrendingDown, Wallet, Activity } from "lucide-react";
import { useShallow } from "zustand/react/shallow";
import { useTerminalStore } from "../store/terminalStore";
import { isZ2EligibleCryptoSym } from "../types/terminal";
import { isZ2AllowlistedPair, SL_ATR_MULT, SUDO_TP_R_MULTIPLE, TP_R_MULTIPLE, Z2_ALLOWLIST_ENABLED } from "../utils/liquidationSpikeSignal";
import { DEFAULT_RISK_CONFIG, RiskConfig, riskState, sizeSignal, SignalRisk } from "../utils/riskCalc";
import { ExecutionHud } from "./ExecutionHud";
import { fmtPx, fmtUsd } from "../utils/formatters";

const LS_KEY = "lt_risk_config";

function loadCfg(): RiskConfig {
  try {
    const raw = localStorage.getItem(LS_KEY);
    if (raw) {
      const parsed = JSON.parse(raw);
      const cfg = { ...DEFAULT_RISK_CONFIG };
      for (const key of Object.keys(cfg) as (keyof RiskConfig)[]) {
        if (typeof parsed?.[key] === "number" && Number.isFinite(parsed[key])) cfg[key] = parsed[key];
      }
      return cfg;
    }
  } catch { /* ignore */ }
  return DEFAULT_RISK_CONFIG;
}

export const RiskPanel = React.memo(function RiskPanel() {
  const { sym, tradeSpikeSignals, tradeSpikeWatches, data, liveEngine } = useTerminalStore(useShallow((s) => ({
    sym: s.sym, tradeSpikeSignals: s.tradeSpikeSignals, tradeSpikeWatches: s.tradeSpikeWatches, data: s.data, liveEngine: s.liveEngine,
  })));
  const [cfg, setCfg] = useState<RiskConfig>(loadCfg);
  const [realizedPnl, setRealizedPnl] = useState(0);
  const [peakEquity, setPeakEquity] = useState(cfg.equity);
  const [manualSide, setManualSide] = useState<"auto" | "long" | "short">("auto");
  const [manual, setManual] = useState({ entry: "", stop: "", target: "", winProb: "" });

  useEffect(() => {
    try { localStorage.setItem(LS_KEY, JSON.stringify(cfg)); } catch { /* storage can be unavailable */ }
  }, [cfg]);

  useEffect(() => {
    const base = Number.isFinite(cfg.equity) && cfg.equity > 0 ? cfg.equity : 0;
    setPeakEquity(base + Math.max(0, Number.isFinite(realizedPnl) ? realizedPnl : 0));
  }, [cfg.equity]);

  // Auto-fill from 30m Liq Z>2 Long (> 4H E233) or Short (< 4H E233) setups across all catalog assets
  const activeF3Eligible = isZ2EligibleCryptoSym(sym);
  const candidate = useMemo<{ kind: "watch" | "confirm"; side: "buy" | "sell"; entry: number; stop: number; target: number; prob?: number } | null>(() => {
    if (!activeF3Eligible) return null;
    const cleanSym = sym.toUpperCase();
    const pairOk = (sd: string) => (sd === "short" || sd === "long") && (!Z2_ALLOWLIST_ENABLED || isZ2AllowlistedPair(cleanSym, sd));
    const w = tradeSpikeWatches.find((item) => item.sym === cleanSym && pairOk(item.side));
    if (w && Number(w.estSl || 0) > 0 && Number(w.estTp2r || 0) > 0) {
      const isLong = w.side === "long";
      return {
        kind: "watch",
        side: isLong ? "buy" : "sell",
        entry: isLong ? w.spikeHigh : w.spikeLow,
        stop: Number(w.estSl),
        target: Number(w.estTp2r),
        prob: 0.45,
      };
    }
    const sig = tradeSpikeSignals.find((s) => s.sym === cleanSym && pairOk(s.side) && s.tradeStatus === "RUNNING")
      || tradeSpikeSignals.find((s) => s.sym === cleanSym && pairOk(s.side));
    if (sig && Number(sig.confirmClose || 0) > 0 && Number(sig.sl || 0) > 0) {
      const isLong = sig.side === "long";
      const dSign = isLong ? 1 : -1;
      const target = Number(sig.tp2r || 0) || (sig.confirmClose + dSign * Math.abs(sig.confirmClose - sig.sl) * TP_R_MULTIPLE);
      return {
        kind: "confirm",
        side: isLong ? "buy" : "sell",
        entry: Number(sig.confirmClose),
        stop: Number(sig.sl),
        target,
        prob: sig.sudoTpHit ? 0.55 : 0.45,
      };
    }
    return null;
  }, [activeF3Eligible, sym, tradeSpikeSignals, tradeSpikeWatches]);

  const dir = manualSide === "short" ? -1 : manualSide === "long" ? 1 : candidate?.side === "sell" ? -1 : 1;
  const manualEntry = manual.entry !== "" ? Number(manual.entry) : candidate?.entry ?? 0;
  const manualStop = manual.stop !== "" ? Number(manual.stop) : candidate?.stop ?? 0;
  const manualTarget = manual.target !== "" ? Number(manual.target) : candidate?.target ?? 0;
  const manualProb = manual.winProb !== "" ? Number(manual.winProb) : candidate?.prob;

  const accountState = riskState(cfg, realizedPnl, 0, peakEquity);
  const sr = useMemo<SignalRisk | null>(() => {
    if (manualEntry <= 0 || manualStop <= 0 || manualTarget <= 0) return null;
    const result = sizeSignal(dir, manualEntry, manualStop, manualTarget, manualProb, undefined, cfg, 0);
    return accountState.halted ? { ...result, approved: false, rejectReason: "Local drawdown/account guard halted" } : result;
  }, [manualEntry, manualStop, manualTarget, manualProb, dir, cfg, accountState.halted]);

  const state = riskState(cfg, realizedPnl, sr?.approved ? sr.notional : 0, peakEquity);

  const setNum = (key: keyof RiskConfig, v: number) => setCfg((c) => ({ ...c, [key]: v }));

  return (
    <section className="trade-signals-panel" aria-label="Risk & portfolio layer">
      <ExecutionHud engine={liveEngine} sym={sym} detailed />
      <div className="trade-monitor-banner">
        <span className="trade-monitor-status tone-up"><ShieldCheck size={13} aria-hidden="true" /> Local sizing simulator</span>
        <span className="trade-monitor-status tone-warm">{state.halted ? "LOCAL GUARD HALTED" : "MANUAL INPUTS · NOT LIVE ACCOUNT"}</span>
      </div>

      <div className="risk-grid">
        <div className="risk-card">
          <span className="risk-card-label"><Wallet size={12} aria-hidden="true" /> Hypothetical account</span>
          <div className="risk-card-value">${cfg.equity.toLocaleString(undefined, { maximumFractionDigits: 0 })}</div>
          <div className="risk-card-sub">
            <span>Drawdown <b className={state.drawdownPct >= 0.10 ? "tone-down" : ""}>{(state.drawdownPct * 100).toFixed(2)}%</b></span>
            <span>Peak ${state.peakEquity.toLocaleString(undefined, { maximumFractionDigits: 0 })}</span>
          </div>
        </div>
        <div className="risk-card">
          <span className="risk-card-label"><Gauge size={12} aria-hidden="true" /> Exposure</span>
          <div className="risk-card-value">{(state.exposurePct * 100).toFixed(1)}%</div>
          <div className="risk-card-sub">
            <span>Cap {(cfg.exposureCapPct * 100).toFixed(0)}%</span>
            <span>Realized ${realizedPnl.toFixed(2)}</span>
          </div>
        </div>
        <div className="risk-card">
          <span className="risk-card-label"><TrendingDown size={12} aria-hidden="true" /> Circuit-breaker</span>
          <div className={`risk-card-value ${state.halted ? "tone-down" : "tone-up"}`}>{(cfg.circuitBreakerDd * 100).toFixed(0)}%</div>
          <div className="risk-card-sub">
            <span>{state.halted ? "HALTED" : "ARMED"}</span>
            {" "}
            <span>{state.halted ? "entries paused" : "DD guard"}</span>
          </div>
        </div>
      </div>

      {(() => {
        const div = (data && (data as any).liqDivergence) as { flagged?: boolean; divergenceZ?: number; synthMean?: number; orderflowMean?: number; ok?: boolean } | undefined;
        if (!div || !div.ok) return null;
        return (
          <div className={`risk-divergence ${div.flagged ? "is-flagged" : "is-ok"}`}>
            <Activity size={13} aria-hidden="true" />
            <span>Liq divergence <b>z={div.divergenceZ}</b></span>
            <span>synth ${div.synthMean} vs orderflow ${div.orderflowMean}</span>
            <span className="risk-divergence-flag">{div.flagged ? "DRIFT ALERT" : "in sync"}</span>
          </div>
        );
      })()}

      <details className="trade-rule" open>
        <summary>Local sizing inputs (not execution authorization)</summary>
        <div className="risk-form">
          <label>Equity <input type="number" value={cfg.equity} onChange={(e) => setNum("equity", Number(e.target.value))} /></label>
          <label>Equity risk % <input type="number" step="0.1" value={cfg.equityRiskCeiling * 100} onChange={(e) => setNum("equityRiskCeiling", Number(e.target.value) / 100)} /></label>
          <label>$ risk / trade <input type="number" step="0.5" value={cfg.perTradeRiskUsd} onChange={(e) => setNum("perTradeRiskUsd", Number(e.target.value))} /></label>
          <label>Min expected R <input type="number" step="0.1" value={cfg.minExpectedR} onChange={(e) => setNum("minExpectedR", Number(e.target.value))} /></label>
          <label>Max concurrent <input type="number" value={cfg.maxConcurrent} onChange={(e) => setNum("maxConcurrent", Number(e.target.value))} /></label>
          <label>Circuit-breaker DD% <input type="number" step="1" value={cfg.circuitBreakerDd * 100} onChange={(e) => setNum("circuitBreakerDd", Number(e.target.value) / 100)} /></label>
        </div>
      </details>

      <div className="trade-log-heading"><h3>30m Liq Z&gt;2 L+S (TP {TP_R_MULTIPLE.toFixed(1)}R · SL +- {SL_ATR_MULT.toFixed(2)} ATR · Sudo {SUDO_TP_R_MULTIPLE.toFixed(2)}R) {candidate ? `· ${candidate.side === "buy" ? "LONG" : "SHORT"} ${candidate.kind === "watch" ? "Wait close" : "Confirmed"}` : ""}</h3></div>
      <div className="trade-log-list">
        {sr ? (
          <div className={`risk-sizing ${sr.approved ? "is-ok" : "is-reject"}`}>
            <div className="risk-sizing-head">
              <span className={`trade-side ${dir === 1 ? "tone-up" : "tone-down"}`}>{dir === 1 ? "LONG" : "SHORT"}</span>
              <strong>{sr.approved ? "LOCAL CHECK PASSED" : "REJECTED"}</strong>
              <span className="risk-exp-r">ExpR <b>{sr.expectedR.toFixed(2)}R</b></span>
            </div>
            <div className="risk-sizing-grid">
              <span>Entry <b>{fmtPx(sr.entry)}</b></span>
              <span>Stop <b className="tone-down">{fmtPx(sr.stop)}</b></span>
              <span>Target <b className="tone-up">{fmtPx(sr.target)}</b></span>
              <span>Risk <b>${sr.riskUsd.toFixed(2)} ({(sr.riskPct * 100).toFixed(2)}%)</b></span>
              <span>Size <b>{sr.size.toFixed(4)} units</b></span>
              <span>Notional <b>{fmtUsd(sr.notional)}</b></span>
              <span>Win prob <b>{(sr.winProb * 100).toFixed(0)}%</b></span>
              <span>Kelly <b>{(sr.kellyFraction * 100).toFixed(0)}%</b></span>
            </div>
            {!sr.approved && (
              <div className="risk-reject"><AlertTriangle size={12} aria-hidden="true" /> {sr.rejectReason}</div>
            )}
          </div>
        ) : (
          <div className="trade-log-empty">
            <Gauge size={20} aria-hidden="true" />
            <strong>No signal to size</strong>
            <span>
              {activeF3Eligible
                ? `Enter entry/stop/target manually, or wait for a 30m Liq Z>2 setup (< 4H E233 Short / > 4H E233 Long) on ${sym}.`
                : `Enter valid symbol levels manually or select a catalog asset.`}
            </span>
          </div>
        )}
        <div className="risk-manual">
          <label>Direction <select aria-label="Sizing direction" value={manualSide} onChange={e => setManualSide(e.target.value as "auto" | "long" | "short")}><option value="auto">Auto / signal</option><option value="long">Long</option><option value="short">Short</option></select></label>
          <label>Entry <input type="number" placeholder={candidate ? String(candidate.entry) : ""} value={manual.entry} onChange={(e) => setManual((m) => ({ ...m, entry: e.target.value }))} /></label>
          <label>Stop <input type="number" placeholder={candidate ? String(candidate.stop) : ""} value={manual.stop} onChange={(e) => setManual((m) => ({ ...m, stop: e.target.value }))} /></label>
          <label>Target <input type="number" placeholder={candidate ? String(candidate.target) : ""} value={manual.target} onChange={(e) => setManual((m) => ({ ...m, target: e.target.value }))} /></label>
          <label>Win prob <input type="number" step="0.05" placeholder={candidate?.prob != null ? String(candidate.prob) : "0.55"} value={manual.winProb} onChange={(e) => setManual((m) => ({ ...m, winProb: e.target.value }))} /></label>
        </div>
      </div>
    </section>
  );
});

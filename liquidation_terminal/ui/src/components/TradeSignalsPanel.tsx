import React, { useId, useState } from "react";
import { Activity, Bell, BellOff, ChevronDown, HelpCircle, Volume2 } from "lucide-react";
import { useShallow } from "zustand/react/shallow";
import { ensureAudioCtx, playBosSignalChime } from "../services/audioAlerts";
import { runDryEngineAction, toggleNarrativeAsset } from "../services/wsManager";
import { useTerminalStore } from "../store/terminalStore";
import {
  ActiveBosWatch,
  ALL_Z2_SYMS,
  ASSET_CLASS_BY_SYM,
  AssetClassId,
  FpSignal,
  isZ2EligibleCryptoSym,
} from "../types/terminal";
import {
  isZ2AllowlistedPair,
  isZ2AllowlistedSym,
  LiquidationSpike,
  SL_ATR_MULT,
  SPIKE_BAR_SECONDS,
  SQZ_SL_ATR_MULT,
  SUDO_TP_R_MULTIPLE,
  TP_R_MULTIPLE,
  TradeSpikeSignal,
  tradeSpikeBracketMultipliers,
  Z2_ALLOWLIST_ENABLED,
  Z2_ALLOWLIST_SYMS,
  Z2_SETUP_TYPE,
} from "../utils/liquidationSpikeSignal";
import { fmtPx, fmtUsd } from "../utils/formatters";
import { isEngineSnapshotFresh } from "../services/terminalApi";
import { signalTelemetryKey, type SignalTelemetry } from "../utils/propFirmHud";
import { SignalAlphaPills, useTelemetryClock } from "./ExecutionHud";

const utcTime = new Intl.DateTimeFormat("en-GB", {
  timeZone: "UTC", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
});
function formatUtc(seconds: number) {
  return `${utcTime.format(seconds * 1000)} UTC`;
}
function stopPctText(entry?: number, stop?: number): string {
  const e = Number(entry || 0);
  const s = Number(stop || 0);
  if (e <= 0 || s <= 0) return "";
  return `${((Math.abs(e - s) / e) * 100).toFixed(2)}%`;
}

const VIRT_RISK_USD = 6.0;
const normCardSym = (s: string) => (s || "").toUpperCase().replace(/\.PI$/i, "").replace(/USDT$/, "");
const CLASS_CYCLE: readonly ("all" | AssetClassId)[] = ["all", "crypto", "forex", "commodity", "index", "equity"];
const CLASS_LABELS: Record<"all" | AssetClassId, string> = {
  all: `All ${ALL_Z2_SYMS.length}`,
  crypto: "Crypto",
  forex: "FX",
  commodity: "Cmdty",
  index: "Index",
  equity: "Equity",
};

interface SignalClusterMeta {
  riskUsd: number;
  clusterRank: number;
  clusterSize: number;
  clusterCapped: boolean;
  frBps: number | null;
  estCostUsd: number | null;
  realizedPnlUsd: number | null;
}

type CardPnl = {
  usd: number | null;
  r: number | null;
  mark: number | null;
  maxR?: number;
  sudoTpHit?: boolean;
  src: "trade" | "virtual" | "mark" | null;
  status?: string;
  riskUsd?: number;
  capped?: boolean;
};

function pickDryTradeFor(trades: any[] | undefined, cardSym: string, side: string, entry: number, setupTag?: string): any | null {
  if (!trades?.length) return null;
  const ns = normCardSym(cardSym);
  const wantLong = side === "buy" || side === "long";
  const wantTag = setupTag ? setupTag.toUpperCase() : "";
  let best: any = null;
  let bestDiff = Infinity;
  for (const tr of trades) {
    if (normCardSym(String(tr.sym || "")) !== ns) continue;
    const trLong = tr.side === "buy" || tr.side === "long";
    if (trLong !== wantLong) continue;
    const trTag = String(tr.setup_tag || "").toUpperCase();
    if (wantTag && trTag && trTag !== wantTag) continue;
    const e = Number(tr.entry_price || 0);
    if (!(e > 0)) continue;
    const diff = entry > 0 ? Math.abs(e - entry) / entry : 0;
    if (diff <= 0.006 && diff < bestDiff) {
      best = tr;
      bestDiff = diff;
    }
  }
  return best;
}

function fmtSignedUsdVal(v: number): string {
  return `${v >= 0 ? "+$" : "-$"}${Math.abs(v).toFixed(2)}`;
}

function SigPnlChip({ pnl }: { pnl: CardPnl }) {
  if (pnl.capped) {
    return (
      <span className="sig-pnl-chip is-wait" title="Cluster cap >3 signals on same 30m bar — risk $0.00 (CAPPED)">
        CAPPED{pnl.r != null ? ` · ${pnl.r >= 0 ? "+" : ""}${pnl.r.toFixed(2)}R` : ""}
      </span>
    );
  }
  if (pnl.src === "trade" && pnl.status === "DRY_PENDING") {
    return (
      <span className="sig-pnl-chip is-wait" title="Staged dry order pending — live mark ticks every second">
        PENDING {fmtPx(pnl.mark || 0)}<i className="sig-pnl-dot" aria-hidden="true" />
      </span>
    );
  }
  if (pnl.src === "mark" || pnl.usd == null || pnl.r == null) {
    if (pnl.mark != null && pnl.mark > 0) {
      return (
        <span className="sig-pnl-chip is-live" title="Live dry mark — ticks every second">
          MKT {fmtPx(pnl.mark)}<i className="sig-pnl-dot" aria-hidden="true" />
        </span>
      );
    }
    return null;
  }
  const pos = pnl.usd >= 0;
  const riskLabel = (pnl.riskUsd ?? VIRT_RISK_USD).toFixed(2);
  return (
    <span
      className={`sig-pnl-chip ${pos ? "is-pos" : "is-neg"}`}
      title={pnl.src === "trade"
        ? `Live SQLite DRY running PNL (${fmtSignedUsdVal(pnl.usd)} @ ${pnl.r >= 0 ? "+" : ""}${pnl.r.toFixed(2)}R · risk $${riskLabel})`
        : `Live mark-to-market at $${riskLabel} cluster risk`}
    >
      {pnl.src === "trade" ? "DRY" : "LIVE"} {fmtSignedUsdVal(pnl.usd)} · {pnl.r >= 0 ? "+" : ""}{pnl.r.toFixed(2)}R
      <i className="sig-pnl-dot" aria-hidden="true" />
    </span>
  );
}

function SignalCard({ sym, short, status, activeWatch, aPlus, action, levels, footer, pnl, onInspect, details }: {
  sym: string; short: boolean; status: string; activeWatch?: boolean; aPlus?: boolean; action?: React.ReactNode;
  levels: { label: string; price?: number; absent?: string; tone?: string; title?: string }[];
  footer: React.ReactNode; pnl?: React.ReactNode; onInspect?: () => void; details: () => React.ReactNode;
}) {
  const [expanded, setExpanded] = useState(false);
  const detailsId = useId();
  return <article className={`signal-card${activeWatch ? " is-armed" : ""}${status === "RUNNING" ? " is-running" : ""}${aPlus ? " is-aplus" : ""}`} aria-label={`${sym} ${short ? "short" : "long"} ${status}`}>
    <button type="button" className="signal-card-main" onClick={onInspect} aria-label={`Inspect ${sym} ${short ? "short" : "long"} on chart`}>
      <span className="signal-card-head">
        <span className={`signal-side ${short ? "tone-down" : "tone-up"}`}>{short ? "Short" : "Long"}</span>
        <strong className="signal-symbol">{sym}</strong>
        {action}
        <span className="signal-status">{status}</span>
      </span>
      <span className="signal-prices">
        {levels.map(({ label, price, absent, tone, title }) => <span key={label} className="signal-price" title={title}>
          <span>{label}</span>
          {Number.isFinite(price) && price > 0 ? <strong className={tone}>{fmtPx(price)}</strong> : <small>{absent ?? "Not set"}</small>}
        </span>)}
      </span>
    </button>
    <footer className="signal-card-foot">
      <span className="signal-foot-context">{footer}</span>
      {pnl && <span className="signal-foot-pnl">{pnl}</span>}
      <button type="button" className="signal-details-toggle" aria-expanded={expanded} aria-controls={detailsId} onClick={() => setExpanded((value) => !value)}>
        Details <ChevronDown size={11} aria-hidden="true" />
      </button>
    </footer>
    <div id={detailsId} className="signal-card-detail" hidden={!expanded}>{expanded && details()}</div>
  </article>;
}

export const TradeSignalsPanel = React.memo(function TradeSignalsPanel({
  onInspect,
  onInspectWatch,
}: {
  onInspect: (signal: TradeSpikeSignal) => void;
  onInspectWatch?: (watch: LiquidationSpike) => void;
  onInspectBosWatch?: (watch: ActiveBosWatch) => void;
  onInspectBosSignal?: (sig: FpSignal) => void;
}) {
  const {
    sym, signals, watches, regimeMap, macroNarrativeConfig, coverage, sound, setSound, replay, dryPnlTick, liveEngine, livePrice, laddersData,
  } = useTerminalStore(useShallow((s) => ({
    sym: s.sym,
    signals: s.tradeSpikeSignals,
    watches: s.tradeSpikeWatches,
    regimeMap: s.tradeSpikeRegime,
    macroNarrativeConfig: s.macroNarrativeConfig,
    coverage: s.tradeSpikeCoverage,
    sound: s.tradeSpikeSound,
    setSound: s.setTradeSpikeSound,
    replay: s.replayBarIdx >= 0,
    dryPnlTick: s.dryPnlTick,
    liveEngine: s.liveEngine,
    livePrice: s.livePrice,
    laddersData: s.laddersData,
  })));

  const narrOnlyMode = Boolean(macroNarrativeConfig?.mode === "NARRATIVE_JSON_Z2_BOS_ONLY");
  const markovBidirMode = Boolean(macroNarrativeConfig?.markov_bidir);
  const narrAllowSqz = narrOnlyMode ? Boolean(macroNarrativeConfig?.allow_sqz) : true;
  const narrAssetEntry = macroNarrativeConfig?.assets?.[normCardSym(sym)];
  const activeAssetEnabled = narrAssetEntry?.enabled !== false;
  const activeSymNarr = narrOnlyMode
    ? String(narrAssetEntry?.narrative || regimeMap[sym]?.narrative || "NONE").toUpperCase()
    : null;

  const [viewTab, setViewTab] = useState<"all" | "wait" | "confirmed" | "assets">("all");
  const [marketOnly, setMarketOnly] = useState(false);
  const [allowlistOnly, setAllowlistOnly] = useState(Z2_ALLOWLIST_ENABLED);
  const [sideFilter, setSideFilter] = useState<"both" | "short" | "long">("both");
  const [edgeFilter, setEdgeFilter] = useState<"all" | "Z2" | "SQZ">("all");
  const [classFilter, setClassFilter] = useState<"all" | AssetClassId>("all");
  const [spikeWindow, setSpikeWindow] = useState<"24h" | "7d">("24h");
  const [stagedKeys, setStagedKeys] = useState<Record<string, "busy" | "ok" | "err">>({});
  const [togglingSyms, setTogglingSyms] = useState<Record<string, boolean>>({});
  const [showRules, setShowRules] = useState(false);

  const handleToggleBos = async (targetSym: string, nextEnabled: boolean, e?: React.MouseEvent) => {
    e?.stopPropagation();
    const sk = normCardSym(targetSym);
    if (!sk || togglingSyms[sk]) return;
    setTogglingSyms((prev) => ({ ...prev, [sk]: true }));
    try {
      await toggleNarrativeAsset(sk, nextEnabled);
    } catch {
      // keep previous backend state if rejected
    } finally {
      setTogglingSyms((prev) => {
        const copy = { ...prev };
        delete copy[sk];
        return copy;
      });
    }
  };

  const stagePaperFromCard = async (
    e: React.MouseEvent,
    key: string,
    payload: { sym: string; tf: string; side: string; entry: number; sl: number; tp: number; setup_type: string; order_type?: string },
  ) => {
    e.stopPropagation();
    if (stagedKeys[key] === "busy") return;
    setStagedKeys((prev) => ({ ...prev, [key]: "busy" }));
    try {
      await runDryEngineAction({ action: "stage_paper", ...payload });
      setStagedKeys((prev) => ({ ...prev, [key]: "ok" }));
    } catch {
      setStagedKeys((prev) => ({ ...prev, [key]: "err" }));
    }
  };

  const SoundIcon = sound ? Bell : BellOff;
  const activeEligible = allowlistOnly ? isZ2AllowlistedSym(sym) : isZ2EligibleCryptoSym(sym);
  const exclOnlySelected = marketOnly && !activeEligible;

  const dryTrades = dryPnlTick?.trades || [];
  const z2Trades = dryPnlTick?.z2_trades || [];
  const mt5OpenPositions: any[] = Array.isArray(dryPnlTick?.open_positions)
    ? dryPnlTick!.open_positions!
    : (Array.isArray(liveEngine?.open_positions) ? liveEngine.open_positions : []);
  const mt5LiveDbTrades: any[] = Array.isArray(liveEngine?.db_trades)
    ? liveEngine.db_trades.filter((tr: any) => tr.mode === "LIVE")
    : [];
  const mt5LiveLogs: any[] = Array.isArray(liveEngine?.trading_logs) ? liveEngine.trading_logs : [];
  const matchLiveVetoForSignal = (signal: TradeSpikeSignal): { tag: string; message: string; tsIso: string } | null => {
    const sSym = normCardSym(signal.sym);
    const cb = Number(signal.confirmBarAt || 0);
    for (const lg of mt5LiveLogs) {
      if (String(lg?.mode || "").toUpperCase() !== "LIVE") continue;
      if (normCardSym(String(lg?.sym || "")) !== sSym) continue;
      const ev = String(lg?.event_type || "").toUpperCase();
      if (!["RISK_VETO", "SPREAD_VETO", "EFF_R_VETO", "MAX_POS", "FACTOR_CAP", "SYMBOL_COOLDOWN"].includes(ev)) continue;
      const lgTs = Number(lg?.ts || 0);
      if (cb > 0 && lgTs > 0 && (lgTs < cb - 60 || lgTs > cb + 3600)) continue;
      const msg = String(lg?.message || ev);
      const gateM = msg.match(/([\d.]+)\s+lots\s+risks\s+\$([\d.]+)\s+against\s+the\s+\$([\d.]+)\s+cap/i);
      const spM = msg.match(/SPREAD_GATE\s+([\d.]+)bps\s*>\s*([\d.]+)bps/i);
      let tag = "MT5 VETO";
      if (gateM) tag = `MT5 VETO: ${gateM[1]}L $${gateM[2]}>$${gateM[3]}`;
      else if (spM) tag = `MT5 VETO: SP ${spM[1]}>${spM[2]}bps`;
      else if (ev === "MAX_POS") tag = "MT5 VETO: MAX POS";
      else if (ev === "FACTOR_CAP") tag = "MT5 VETO: BUCKET CAP";
      else if (msg.includes("GUI_F9_DIALOG_TIMEOUT")) tag = "MT5 ERR: F9 TIMEOUT";
      else if (msg.includes("10026")) tag = "MT5 ERR: 10026";
      return { tag, message: msg, tsIso: String(lg?.ts_iso || "") };
    }
    return null;
  };
  const mt5FloatTotal = Number(
    dryPnlTick?.summary?.mt5_floating_pnl_usd
    ?? liveEngine?.pnl_summary?.mt5_floating_pnl_usd
    ?? mt5OpenPositions.reduce((acc, p) => acc + Number(p?.pnl ?? p?.profit ?? 0), 0),
  );
  const matchLiveMt5ForSignal = (signal: TradeSpikeSignal): { pos: any | null; db: any | null } => {
    const sSym = normCardSym(signal.sym);
    const sSide = String(signal.side || "").toLowerCase();
    const cb = Number(signal.confirmBarAt || 0);
    const dbExact = cb > 0
      ? mt5LiveDbTrades.find(
          (tr) =>
            normCardSym(String(tr.sym || "")) === sSym &&
            String(tr.side || "").toLowerCase() === sSide &&
            Number(tr.confirm_bar_at || 0) === cb,
        ) || null
      : null;
    if (dbExact) {
      const tk = Number(dbExact.position_id || dbExact.ticket || 0);
      const posExact = mt5OpenPositions.find(
        (p) => Number(p.ticket || 0) === tk || Number(p.identifier || 0) === tk,
      ) || null;
      return { pos: posExact, db: dbExact };
    }
    return { pos: null, db: null };
  };
  const liveMarks: Record<string, number> = {};
  if (dryPnlTick?.marks) {
    for (const k of Object.keys(dryPnlTick.marks)) {
      const v = Number(dryPnlTick.marks[k]);
      if (Number.isFinite(v) && v > 0) liveMarks[normCardSym(k)] = v;
    }
  }

  const dominoEvalForCard = (cardSym: string, side: string, entry: number, sl: number, atr: number) => {
    if (!laddersData?.available || normCardSym(laddersData.sym) !== normCardSym(cardSym)) return null;
    if (!(entry > 0) || !(sl > 0)) return null;
    const short = side === "short" || side === "sell";
    const pad = 0.15 * Math.max(Number(atr || 0), entry * 0.001);
    let advUsd = 0;
    let advPx = 0;
    for (const r of laddersData.stops?.levels || []) {
      const u = short ? r.aboveUsd : r.belowUsd;
      if (u > advUsd && (short ? (r.price > entry && r.price <= sl + pad) : (r.price >= sl - pad && r.price < entry))) {
        advUsd = u;
        advPx = r.price;
      }
    }
    for (const r of laddersData.liquidations?.levels || []) {
      const u = short ? r.aboveUsd : r.belowUsd;
      if (u > advUsd && (short ? (r.price > entry && r.price <= sl + pad) : (r.price >= sl - pad && r.price < entry))) {
        advUsd = u;
        advPx = r.price;
      }
    }
    const favList = (short ? laddersData.dominoes?.below : laddersData.dominoes?.above) || [];
    const mag = favList.find((d) => (short ? d.liqWallPx < entry : d.liqWallPx > entry));
    return {
      slCluster: advUsd > 0 ? { px: advPx, usd: advUsd } : null,
      magnet: mag ? { px: mag.liqWallPx, usd: mag.combinedUsd } : null,
    };
  };

  const cardPnl = (
    cardSym: string,
    side: string,
    entry: number,
    sl: number,
    allocRiskUsd = VIRT_RISK_USD,
    isCapped = false,
    setupTag?: string,
  ): CardPnl => {
    const tr = pickDryTradeFor(dryTrades, cardSym, side, entry, setupTag) || pickDryTradeFor(z2Trades, cardSym, side, entry, setupTag);
    if (tr && (strStatusOpen(tr.status) || String(tr.status || "") === "DRY_CAPPED")) {
      const mPx = liveMarks[normCardSym(cardSym)] || Number(tr.mark_price || 0);
      const e = Number(tr.entry_price || entry || 0);
      const slp = Number(tr.orig_sl_price || tr.sl_price || sl || 0);
      const dbCapped = String(tr.status || "") === "DRY_CAPPED" || Boolean(tr.cluster_capped) || isCapped;
      const riskUsd = dbCapped ? 0 : Number(tr.risk_usd ?? allocRiskUsd);
      const dist = Math.abs(e - slp);
      const dSign = side === "long" ? 1 : -1;
      const rLive = mPx > 0 && e > 0 && dist > 0 ? ((mPx - e) * dSign) / dist : Number(tr.r_now || 0);
      const usdLive = dbCapped
        ? 0
        : (mPx > 0 && e > 0 && dist > 0 ? rLive * riskUsd : Number(tr.unrealized_pnl_usd || 0));
      return {
        usd: usdLive,
        r: rLive,
        mark: mPx,
        maxR: Math.max(Number(tr.max_r ?? 0), rLive),
        sudoTpHit: Boolean(tr.sudo_tp_hit) || rLive >= SUDO_TP_R_MULTIPLE,
        src: "trade",
        status: String(tr.status || ""),
        riskUsd,
        capped: dbCapped,
      };
    }
    const mark = (cardSym === sym && livePrice && livePrice > 0)
      ? livePrice
      : (liveMarks[normCardSym(cardSym)] || Number(regimeMap[cardSym]?.price || 0));
    const e = Number(entry || 0);
    const slp = Number(sl || 0);
    if (mark > 0 && e > 0 && slp > 0 && Math.abs(e - slp) > 0) {
      const dSign = side === "long" ? 1 : -1;
      const r = ((mark - e) * dSign) / Math.abs(e - slp);
      return {
        usd: isCapped ? 0 : r * allocRiskUsd,
        r,
        mark,
        maxR: Math.max(0, r),
        sudoTpHit: r >= SUDO_TP_R_MULTIPLE,
        src: "virtual",
        riskUsd: isCapped ? 0 : allocRiskUsd,
        capped: isCapped,
      };
    }
    if (mark > 0) return { usd: null, r: null, mark, src: "mark", riskUsd: isCapped ? 0 : allocRiskUsd, capped: isCapped };
    return { usd: null, r: null, mark: null, src: null, riskUsd: isCapped ? 0 : allocRiskUsd, capped: isCapped };
  };

  function strStatusOpen(st: unknown): boolean {
    return st === "DRY_OPEN" || st === "DRY_PENDING";
  }

  const symAssetClass = (sName: string): AssetClassId | undefined => ASSET_CLASS_BY_SYM[normCardSym(sName)];
  const matchScope = (sName: string) => {
    if (marketOnly && normCardSym(sName) !== normCardSym(sym)) return false;
    if (classFilter !== "all" && symAssetClass(sName) !== classFilter) return false;
    return true;
  };
  const matchSide = (sd: string) => sideFilter === "both" || sd === sideFilter;
  const matchEdge = (tag?: string) => (narrOnlyMode && !narrAllowSqz ? (tag || "Z2") === "Z2" : (edgeFilter === "all" || (tag || "Z2") === edgeFilter));
  const allowedSideFor = (cardSym: string): "short" | "long" | null => {
    const entry = macroNarrativeConfig?.assets?.[normCardSym(cardSym)];
    if (entry?.enabled === false) return null;
    if (narrOnlyMode && !markovBidirMode) {
      const nav = String(entry?.narrative || regimeMap[cardSym]?.narrative || "NONE").toUpperCase();
      if (nav === "SHORT") return "short";
      if (nav === "LONG") return "long";
      return null;
    }
    const reg = regimeMap[cardSym];
    if (!reg || !(reg.ema233 > 0)) return null;
    const livePx = (cardSym === sym && livePrice && livePrice > 0)
      ? livePrice
      : (liveMarks[normCardSym(cardSym)] || reg.price);
    if (!(livePx > 0)) return reg.allowedSide;
    if (livePx < reg.ema233) return "short";
    if (livePx > reg.ema233) return "long";
    return null;
  };
  const activeRegime = regimeMap[sym];
  const activeAllowedSide = activeEligible ? allowedSideFor(sym) : null;
  const activeFrBps = activeEligible
    ? ((activeRegime as { frBps?: number | null } | undefined)?.frBps ?? null)
    : null;

  const latestSpikeTs = signals.reduce((mx, r) => Math.max(mx, Number(r.confirmedAt || 0)), 0);
  const spikeCutoffSec = spikeWindow === "24h" && latestSpikeTs > 0 ? latestSpikeTs - 86400 : 0;

  const isActiveNarrativeSym = (sName: string): boolean => {
    if (!narrOnlyMode) return true;
    const entry = macroNarrativeConfig?.assets?.[normCardSym(sName)];
    return Boolean(entry && entry.enabled !== false);
  };

  // Enforce per-asset toggle + JSON narrative (skip MIXED unless markov_bidirMode) when narrOnlyMode is active
  const pairAllowed = (sName: string, sd: string, tag?: string) => {
    const entry = macroNarrativeConfig?.assets?.[normCardSym(sName)];
    if (!isActiveNarrativeSym(sName)) return false;
    if (narrOnlyMode) {
      if (!narrAllowSqz && (tag || "Z2") === "SQZ") return false;
      if (markovBidirMode) return Boolean(entry);
      const nav = String(entry?.narrative || "NONE").toUpperCase();
      if (nav !== "SHORT" && nav !== "LONG") return false;
      return sd === nav.toLowerCase();
    }
    return !allowlistOnly || isZ2AllowlistedPair(sName, sd);
  };
  const scopedWatches = watches.filter((w) => {
    if (!isZ2EligibleCryptoSym(w.sym) || (w.side !== "short" && w.side !== "long")) return false;
    if (!pairAllowed(w.sym, w.side, w.setupTag)) return false;
    if (w.liqSide && w.liqSide !== w.side) return false;
    if (!matchSide(w.side)) return false;
    if (!matchEdge(w.setupTag)) return false;
    const gate = allowedSideFor(w.sym);
    return (!gate || gate === w.side) && matchScope(w.sym);
  });

  const eligibleSignals = signals.filter((sig) =>
    isZ2EligibleCryptoSym(sig.sym) &&
    (sig.side === "short" || sig.side === "long") &&
    pairAllowed(sig.sym, sig.side, sig.setupTag) &&
    (!sig.liqSide || sig.liqSide === sig.side),
  );

  // Per-bar cluster risk allocation & SQLite z2_trades reconciliation ($6 / $3 / $2 / CAPPED rank > 3)
  const { signalMeta, totalZ2CostUsd, costUsdBySym } = (() => {
    const z2ByKey = new Map<string, any>();
    let costSum = 0;
    const symCost = new Map<string, number>();
    for (const z of z2Trades) {
      const zSym = normCardSym(String(z.sym || ""));
      const zSide = String(z.side || "").toLowerCase();
      const zTag = String(z.setup_tag || "Z2").toUpperCase();
      if (!isZ2EligibleCryptoSym(zSym)) continue;
      if (zSide !== "short" && zSide !== "long") continue;
      if (!pairAllowed(zSym, zSide)) continue;
      if (String(z.status || "") === "DRY_ARCHIVED") continue;
      const cb = Number(z.confirm_bar_at || 0);
      if (cb > 0) {
        z2ByKey.set(`${zSym}:${zTag}:${zSide}:${cb}`, z);
        if (!z2ByKey.has(`${zSym}:${zSide}:${cb}`)) z2ByKey.set(`${zSym}:${zSide}:${cb}`, z);
      }
      if (matchScope(zSym) && matchSide(zSide) && matchEdge(zTag)) {
        const c = Number(z.est_cost_usd || 0);
        if (Number.isFinite(c) && c > 0) {
          costSum += c;
          symCost.set(zSym, (symCost.get(zSym) || 0) + c);
        }
      }
    }

    const byBar = new Map<number, TradeSpikeSignal[]>();
    for (const s of eligibleSignals) {
      const arr = byBar.get(s.confirmBarAt) ?? [];
      arr.push(s);
      byBar.set(s.confirmBarAt, arr);
    }

    const meta = new Map<string, SignalClusterMeta>();
    for (const bucket of byBar.values()) {
      bucket.sort((a, b) => (b.zScore || 0) - (a.zScore || 0) || (b.liquidationUsd || 0) - (a.liquidationUsd || 0) || a.sym.localeCompare(b.sym));
      const localSize = bucket.length;
      const shareCount = Math.min(3, Math.max(1, localSize));
      const baseRisk = Number((VIRT_RISK_USD / shareCount).toFixed(2));
      for (let i = 0; i < bucket.length; i++) {
        const s = bucket[i];
        const sTag = String(s.setupTag || "Z2").toUpperCase();
        const dbRow = z2ByKey.get(`${normCardSym(s.sym)}:${sTag}:${s.side}:${s.confirmBarAt}`)
          ?? z2ByKey.get(`${normCardSym(s.sym)}:${s.side}:${s.confirmBarAt}`);
        const localRank = i + 1;
        const clusterRank = Number(dbRow?.cluster_rank ?? s.clusterRank ?? localRank);
        const clusterSize = Number(dbRow?.cluster_size ?? s.clusterSize ?? localSize);
        const clusterCapped = dbRow
          ? (String(dbRow.status || "") === "DRY_CAPPED" || Boolean(dbRow.cluster_capped) || clusterRank > 3)
          : Boolean(s.clusterCapped ?? localRank > 3);
        const riskUsd = clusterCapped
          ? 0
          : (typeof dbRow?.risk_usd === "number" && Number.isFinite(dbRow.risk_usd)
              ? Number(dbRow.risk_usd)
              : (typeof s.riskUsd === "number" && Number.isFinite(s.riskUsd) ? s.riskUsd : baseRisk));
        const frBps = typeof dbRow?.fr_bps === "number" && Number.isFinite(dbRow.fr_bps)
          ? Number(dbRow.fr_bps)
          : (typeof s.frBps === "number" && Number.isFinite(s.frBps) ? s.frBps : null);
        const estCostUsd = typeof dbRow?.est_cost_usd === "number" && Number.isFinite(dbRow.est_cost_usd)
          ? Number(dbRow.est_cost_usd)
          : (typeof s.estCostUsd === "number" && Number.isFinite(s.estCostUsd) ? s.estCostUsd : null);
        const realizedPnlUsd = typeof dbRow?.realized_pnl_usd === "number" && Number.isFinite(dbRow.realized_pnl_usd)
          ? Number(dbRow.realized_pnl_usd)
          : null;
        meta.set(s.id, { riskUsd, clusterRank, clusterSize, clusterCapped, frBps, estCostUsd, realizedPnlUsd });
      }
    }
    return { signalMeta: meta, totalZ2CostUsd: costSum, costUsdBySym: symCost };
  })();

  // Confirmed entries split cleanly into RUNNING vs CLOSED (TP/SL) outcomes without survivorship bias
  const runningConfirmed: TradeSpikeSignal[] = [];
  const closedConfirmed: TradeSpikeSignal[] = [];
  for (const sig of eligibleSignals) {
    if (!matchScope(sig.sym) || !matchSide(sig.side) || !matchEdge(sig.setupTag)) continue;
    if (sig.tradeStatus === "RUNNING") {
      runningConfirmed.push(sig);
    } else if (spikeCutoffSec === 0 || Number(sig.confirmedAt || 0) >= spikeCutoffSec) {
      closedConfirmed.push(sig);
    }
  }
  const confirmedTotalCount = runningConfirmed.length + closedConfirmed.length;

  const showWaitSection = viewTab === "all" || viewTab === "wait";
  const showConfirmedSection = viewTab === "all" || viewTab === "confirmed";

  // Aggregate strategy & per-asset diagnostics across scoped confirmed trades
  const { aggStats, assetRows } = (() => {
    let fullTp = 0;
    let sudoOnlySl = 0;
    let sudoReached = 0;
    let sl = 0;
    let run = 0;
    let mfeSum = 0;
    let netR = 0;
    let netUsd = 0;
    const bySym = new Map<string, {
      sym: string;
      sample: TradeSpikeSignal;
      trades: number;
      run: number;
      fullTp: number;
      sudoTp: number;
      sudoOnlySl: number;
      sl: number;
      netR: number;
      netUsd: number;
      mfeSum: number;
    }>();

    for (const sig of [...runningConfirmed, ...closedConfirmed]) {
      const meta = signalMeta.get(sig.id);
      const riskUsd = meta?.riskUsd ?? VIRT_RISK_USD;
      const capped = Boolean(meta?.clusterCapped);
      const pnlNow = sig.tradeStatus === "RUNNING"
        ? cardPnl(sig.sym, sig.side, Number(sig.confirmClose || 0), Number(sig.sl || 0), riskUsd, capped, sig.setupTag)
        : null;
      const maxR = Math.max(Number(sig.maxR ?? 0), Number(pnlNow?.maxR ?? 0), Number(pnlNow?.r ?? 0));
      const sudoHit = Boolean(sig.sudoTpHit || pnlNow?.sudoTpHit || sig.tradeStatus === "TP" || sig.tradeStatus === "SUDO_TP" || maxR >= SUDO_TP_R_MULTIPLE);
      const rVal = sig.tradeStatus === "RUNNING"
        ? Number(pnlNow?.r ?? 0)
        : sig.tradeStatus === "TP"
          ? Number(sig.realizedR ?? TP_R_MULTIPLE)
          : Number(sig.realizedR ?? -1.0);
      const uVal = capped
        ? 0
        : sig.tradeStatus === "RUNNING"
          ? Number(pnlNow?.usd ?? 0)
          : (meta?.realizedPnlUsd ?? rVal * riskUsd);

      netR += rVal;
      netUsd += uVal;
      mfeSum += maxR;
      if (sudoHit) sudoReached++;
      if (sig.tradeStatus === "RUNNING") run++;
      else if (sig.tradeStatus === "TP") fullTp++;
      else if (sig.tradeStatus === "SUDO_TP") sudoOnlySl++;
      else sl++;

      const b = bySym.get(sig.sym) ?? {
        sym: sig.sym, sample: sig, trades: 0, run: 0, fullTp: 0, sudoTp: 0, sudoOnlySl: 0, sl: 0, netR: 0, netUsd: 0, mfeSum: 0,
      };
      b.trades++;
      b.netR += rVal;
      b.netUsd += uVal;
      b.mfeSum += maxR;
      if (sudoHit) b.sudoTp++;
      if (sig.tradeStatus === "RUNNING") b.run++;
      else if (sig.tradeStatus === "TP") b.fullTp++;
      else if (sig.tradeStatus === "SUDO_TP") b.sudoOnlySl++;
      else b.sl++;
      bySym.set(sig.sym, b);
    }

    const total = runningConfirmed.length + closedConfirmed.length;
    const closedN = fullTp + sudoOnlySl + sl;
    const fullWrPct = closedN > 0 ? (fullTp / closedN) * 100 : 0;
    const sudoRatePct = total > 0 ? (sudoReached / total) * 100 : 0;
    const avgMfeR = total > 0 ? mfeSum / total : 0;

    const rows = Array.from(bySym.values()).map((b) => {
      const clN = b.fullTp + b.sudoOnlySl + b.sl;
      const wr = clN > 0 ? (b.fullTp / clN) * 100 : 0;
      const sr = b.trades > 0 ? (b.sudoTp / b.trades) * 100 : 0;
      const avgMfe = b.trades > 0 ? b.mfeSum / b.trades : 0;
      const hint = clN >= 2 && wr >= 28
        ? `Strong ${TP_R_MULTIPLE.toFixed(1)}R`
        : avgMfe >= SUDO_TP_R_MULTIPLE && wr < 25
          ? "High MFE"
          : clN >= 3 && wr < 20 && avgMfe < 0.85
            ? "Widen / Low MFE"
            : "Sampling";
      const costUsd = costUsdBySym.get(normCardSym(b.sym)) ?? 0;
      return { ...b, wr, sr, avgMfe, hint, costUsd };
    }).sort((a, b) => b.netUsd - a.netUsd || b.netR - a.netR || b.trades - a.trades);

    // When showing unfiltered universe and SQLite ledger stats are available,
    // use authoritative SQLite z2_asset_stats & summary so Header Dry LIVE,
    // summary pill, and Assets tab scorecard reconcile 100% to the cent.
    const backendStats = dryPnlTick?.z2_asset_stats;
    if (!marketOnly && classFilter === "all" && sideFilter === "both" && edgeFilter === "all" && Array.isArray(backendStats) && backendStats.length > 0) {
      let bTotal = 0;
      let bFull = 0;
      let bSudo = 0;
      let bSudoOnly = 0;
      let bSl = 0;
      let bRun = 0;
      let bMfeSum = 0;
      let bNetUsd = 0;
      let bNetR = 0;
      const mapped = backendStats
        .filter((z: any) => {
          const zSym = String(z.sym || "");
          return isZ2EligibleCryptoSym(zSym) && isActiveNarrativeSym(zSym) && (!allowlistOnly || isZ2AllowlistedSym(zSym));
        })
        .map((z: any) => {
          const sKey = String(z.sym || "").toUpperCase();
          const tCount = Number(z.trades || 0);
          const fCount = Number(z.full_tp || 0);
          const srCount = Number(z.sudo_tp || 0);
          const soCount = Number(z.sudo_only_sl || 0);
          const slCount = Number(z.sl || 0);
          const rCount = Number(z.running || 0);
          const mfeVal = Number(z.avg_mfe_r || 0);
          const usdVal = Number(z.pnl_usd || 0);
          const rVal = Number(z.net_r || 0);
          bTotal += tCount;
          bFull += fCount;
          bSudo += srCount;
          bSudoOnly += soCount;
          bSl += slCount;
          bRun += rCount;
          bMfeSum += mfeVal * tCount;
          bNetUsd += usdVal;
          bNetR += rVal;
          const clN = fCount + soCount + slCount;
          const rawHint = String(z.hint || "Sampling");
          const hint = rawHint.includes("Strong")
            ? `Strong ${TP_R_MULTIPLE.toFixed(1)}R`
            : (rawHint.includes("High MFE") || rawHint.includes("BE @"))
              ? "High MFE"
              : rawHint.includes("Widen")
                ? "Widen / Low MFE"
                : "Sampling";
          const costUsd = typeof z.est_cost_usd === "number" && Number.isFinite(z.est_cost_usd)
            ? Number(z.est_cost_usd)
            : (costUsdBySym.get(normCardSym(sKey)) ?? 0);
          return {
            sym: sKey,
            sample: bySym.get(sKey)?.sample,
            trades: tCount,
            run: rCount,
            fullTp: fCount,
            sudoTp: srCount,
            sudoOnlySl: soCount,
            sl: slCount,
            netR: rVal,
            netUsd: usdVal,
            mfeSum: mfeVal * tCount,
            wr: clN > 0 ? (fCount / clN) * 100 : Number(z.wr_pct || 0),
            sr: tCount > 0 ? (srCount / tCount) * 100 : Number(z.sudo_rate_pct || 0),
            avgMfe: mfeVal,
            hint,
            costUsd,
          };
        }).sort((a, b) => b.netUsd - a.netUsd || b.netR - a.netR || b.trades - a.trades);
      const bClosedN = bFull + bSudoOnly + bSl;
      const sumTotalUsd = dryPnlTick?.summary?.dry_total_pnl_usd != null ? Number(dryPnlTick.summary.dry_total_pnl_usd) : bNetUsd;
      const sumNetR = Math.abs(sumTotalUsd - bNetUsd) > 0.05 ? sumTotalUsd / VIRT_RISK_USD : bNetR;
      return {
        aggStats: {
          total: bTotal,
          fullTp: bFull,
          sudoReached: bSudo,
          sudoOnlySl: bSudoOnly,
          sl: bSl,
          run: bRun,
          fullWrPct: bClosedN > 0 ? (bFull / bClosedN) * 100 : 0,
          sudoRatePct: bTotal > 0 ? (bSudo / bTotal) * 100 : 0,
          avgMfeR: bTotal > 0 ? bMfeSum / bTotal : 0,
          netR: sumNetR,
          netUsd: sumTotalUsd,
        },
        assetRows: mapped,
      };
    }

    return {
      aggStats: { total, fullTp, sudoReached, sudoOnlySl, sl, run, fullWrPct, sudoRatePct, avgMfeR, netR, netUsd },
      assetRows: rows,
    };
  })();

  const coverageTitle = coverage.total > 0
    ? `Ready: ${coverage.ready} · Queued: ${coverage.pending} · Delayed: ${coverage.delayed} · Unavailable: ${coverage.unavailable}`
    : `Scanning 30m Liq Z>2 setups across all ${ALL_Z2_SYMS.length} assets`;
  const telemetry = new Map<string, SignalTelemetry>();
  const now = useTelemetryClock();
  if (!replay && isEngineSnapshotFresh(liveEngine?.updated_at, now)) {
    for (const row of (liveEngine?.signal_telemetry ?? []) as SignalTelemetry[]) {
      if (row.confirmedAt * 1000 <= now) telemetry.set(signalTelemetryKey(row), row);
    }
  }

  const renderConfirmedCard = (signal: TradeSpikeSignal) => {
    const isShort = signal.side === "short";
    const { slAtrMult, tpRMult } = tradeSpikeBracketMultipliers(signal);
    const clsTag = symAssetClass(signal.sym);
    const isRunning = signal.tradeStatus === "RUNNING";
    const meta = signalMeta.get(signal.id);
    const riskUsd = meta?.riskUsd ?? VIRT_RISK_USD;
    const clusterRank = meta?.clusterRank ?? signal.clusterRank ?? 1;
    const clusterSize = meta?.clusterSize ?? signal.clusterSize ?? 1;
    const isCapped = Boolean(meta?.clusterCapped);
    const frBps = meta?.frBps ?? signal.frBps ?? null;
    const pnlNow = cardPnl(signal.sym, signal.side, Number(signal.confirmClose || 0), Number(signal.sl || 0), riskUsd, isCapped, signal.setupTag);
    const mt5Match = matchLiveMt5ForSignal(signal);
    const mt5Pos = mt5Match.pos;
    const mt5Db = mt5Match.db;
    const mt5Veto = isRunning && !mt5Pos && !mt5Db ? matchLiveVetoForSignal(signal) : null;
    const mt5LiveUsd = mt5Pos
      ? Number(mt5Pos.pnl ?? mt5Pos.profit ?? 0)
      : (mt5Db && mt5Db.status === "CLOSED" ? Number(mt5Db.realized_pnl_usd ?? 0) : null);
    const mt5Risk = Number(mt5Pos?.risk_usd ?? mt5Db?.risk_usd ?? 0);
    const mt5Lots = Number(mt5Pos?.volume ?? mt5Db?.lots ?? 0);
    const mt5LiveR = mt5LiveUsd != null && mt5Risk > 0
      ? mt5LiveUsd / mt5Risk
      : (mt5Db?.realized_r != null && mt5Db?.status === "CLOSED" ? Number(mt5Db.realized_r) : null);
    const peakR = Math.max(Number(signal.maxR ?? 0), Number(pnlNow.maxR ?? 0));
    const isSudoReached = Boolean(
      signal.sudoTpHit ||
      pnlNow.sudoTpHit ||
      signal.tradeStatus === "SUDO_TP" ||
      peakR >= SUDO_TP_R_MULTIPLE,
    );
    const pk = `z2_30m:${signal.id}`;
    const alreadyInDb = isRunning && pnlNow.src === "trade";
    const status = isRunning ? (pnlNow.status === "DRY_PENDING" ? "ARMED" : "RUNNING") : signal.tradeStatus === "TP" ? "TP HIT" : signal.tradeStatus === "SUDO_TP" ? "SUDO TP" : "STOP HIT";
    const realizedR = Number(signal.realizedR ?? (signal.tradeStatus === "TP" ? TP_R_MULTIPLE : -1));
    const dryResult = isCapped ? 0 : (meta?.realizedPnlUsd ?? realizedR * riskUsd);
    const ema = Number(signal.ema233 || 0) > 0 ? Number(signal.ema233) : Number(regimeMap[signal.sym]?.ema233 || 0);
    const z = signal.setupTag === "SQZ" ? signal.volZ : signal.zScore;
    const slPct = stopPctText(signal.confirmClose, signal.sl);
    const alpha = telemetry.get(signalTelemetryKey({ ...signal, setupTag: signal.setupTag ?? "Z2" }));
    const canStage = isRunning && !alreadyInDb && !isCapped && signal.confirmClose > 0 && signal.sl > 0 && signal.tp2r > 0;
    const runningPnl = pnlNow.src != null || isCapped || pnlNow.status === "DRY_PENDING" ? <SigPnlChip pnl={pnlNow} /> : null;
    const paperPnl = isRunning ? runningPnl : <span className={`sig-pnl-chip ${isCapped ? "is-wait" : dryResult >= 0 ? "is-pos" : "is-neg"}`}>
      {isCapped ? "Capped" : `Dry ${fmtSignedUsdVal(dryResult)}`}
    </span>;
    return <SignalCard key={signal.id} sym={signal.sym} short={isShort} status={status} aPlus={isRunning && alpha?.convictionTier === "A+"}
      action={<SignalAlphaPills sym={signal.sym} signal={alpha} showScore={false} />}
      levels={[
        { label: "Entry", price: signal.confirmClose, title: "Confirmation close" },
        { label: "Trigger", price: isShort ? signal.spikeLow : signal.spikeHigh, title: isShort ? "Close below" : "Close above" },
        { label: "SL", price: signal.sl, tone: "tone-down" },
        { label: "TP", price: signal.tp2r, tone: "tone-up" },
      ]}
      footer={<>{Number.isFinite(z) && <span>{signal.setupTag === "SQZ" ? "Vol Z" : "Z"} {z.toFixed(2)}</span>}{ema > 0 && <span title={`4H EMA233 ${fmtPx(ema)}`}>EMA233</span>}</>}
      pnl={mt5LiveUsd != null ? <span className={`sig-pnl-chip ${mt5LiveUsd < 0 ? "is-neg" : "is-pos"}`}>MT5 {fmtSignedUsdVal(mt5LiveUsd)}</span> : paperPnl}
      onInspect={() => onInspect(signal)} details={() => {
        const context = dominoEvalForCard(signal.sym, signal.side, signal.confirmClose, signal.sl, signal.atr);
        return <>
          <dl>
            <dt>Setup</dt><dd>{signal.setupTag ?? "Z2"}{clsTag ? ` · ${CLASS_LABELS[clsTag]}` : ""}</dd>
            <dt>Spike / confirmed</dt><dd>{formatUtc(signal.spikeAt)} → {formatUtc(signal.confirmedAt)}</dd>
            <dt>Bracket</dt><dd>{slAtrMult.toFixed(2)} ATR stop{slPct ? ` · ${slPct}` : ""} / {tpRMult.toFixed(1)}R target</dd>
            <dt>Liquidation</dt><dd>{fmtUsd(signal.liquidationUsd)} · ATR {fmtPx(signal.atr)}</dd>
            {ema > 0 && <><dt>Trend reference</dt><dd>4H EMA233 {fmtPx(ema)}</dd></>}
            {Number.isFinite(frBps) && <><dt>Funding · non-gating</dt><dd>{frBps.toFixed(2)} bps</dd></>}
            <dt>Dry cluster</dt><dd>{clusterRank}/{clusterSize} · {isCapped ? "Capped" : `$${riskUsd.toFixed(2)} modeled risk`}</dd>
            <dt>Peak R</dt><dd>{peakR.toFixed(2)}R{isSudoReached ? ` · +${SUDO_TP_R_MULTIPLE}R milestone reached` : ""}{!isRunning ? ` · Result ${realizedR.toFixed(2)}R` : ""}</dd>
            {isRunning && pnlNow.r != null && <><dt>Bracket progress</dt><dd>{pnlNow.r.toFixed(2)}R · Stop −1R / Target +{tpRMult.toFixed(1)}R</dd></>}
            {mt5Veto && <><dt>{mt5Veto.tag}</dt><dd>{mt5Veto.message}</dd></>}
            {mt5LiveUsd != null && <><dt>MT5 {mt5Pos ? "floating" : "realized"}</dt><dd>{fmtSignedUsdVal(mt5LiveUsd)} · {mt5Lots} lots · ${mt5Risk.toFixed(2)} risk{mt5LiveR != null ? ` · ${mt5LiveR.toFixed(2)}R` : ""}</dd></>}
            {mt5LiveUsd != null && (pnlNow.usd != null || !isRunning) && <><dt>Dry P&L</dt><dd>{fmtSignedUsdVal(pnlNow.usd ?? dryResult)}</dd></>}
            {context?.slCluster && <><dt>Stop cluster</dt><dd>{fmtPx(context.slCluster.px)} · {fmtUsd(context.slCluster.usd)}</dd></>}
            {context?.magnet && <><dt>Liquidation magnet</dt><dd>{fmtPx(context.magnet.px)} · {fmtUsd(context.magnet.usd)}</dd></>}
            {signal.metaTier && signal.metaTier !== "NA_NON_CRYPTO" && <><dt>Research meta tier</dt><dd>{signal.metaTier}{signal.metaProb != null ? ` · ${(signal.metaProb * 100).toFixed(0)}%` : ""}{signal.physScore != null ? ` · Physics ${signal.physScore}/5` : ""}</dd></>}
          </dl>
          <SignalAlphaPills sym={signal.sym} signal={alpha} />
          {canStage && <button type="button" className="shell-button signal-stage" disabled={stagedKeys[pk] === "busy" || stagedKeys[pk] === "ok"}
            onClick={(event) => void stagePaperFromCard(event, pk, {
              sym: signal.sym, tf: "30M", side: isShort ? "sell" : "buy", entry: signal.confirmClose,
              sl: signal.sl, tp: signal.tp2r, setup_type: Z2_SETUP_TYPE, order_type: "MARKET",
            })}>{stagedKeys[pk] === "ok" ? "Paper staged" : stagedKeys[pk] === "busy" ? "Staging" : stagedKeys[pk] === "err" ? "Retry paper staging" : "+ Paper"}</button>}
        </>;
      }} />;
  };

  return (
    <section className="trade-signals-panel" aria-label="30m Liq Z>2 Trade Signal Monitor">
      {/* Sticky Compact Controls Header */}
      <div className="sig-sticky-head">
        <div className="signal-monitor-toolbar">
          <span className="sig-status-group" title={coverageTitle}>
            <span className={`sig-pulse-dot ${coverage.ready > 0 ? "is-live" : "is-wait"}`} aria-hidden="true" />
            <span>{coverage.total > 0 ? `${coverage.ready}/${coverage.total} ready` : "Scanning 30m"}</span>
          </span>
          <span className="signal-profile" title={macroNarrativeConfig?.regime_summary ?? undefined}>
            {narrOnlyMode ? (markovBidirMode ? "MARKOV+4H BIDIR" : "JSON NARRATIVE ONLY") : "4H E233 L+S"}
          </span>
          {(() => {
            const slList: any[] = Array.isArray((liveEngine as any)?.asset_sl_audit?.assets)
              ? (liveEngine as any).asset_sl_audit.assets
              : [];
            const slProf = slList.find((a) => String(a?.sym || "").toUpperCase() === normCardSym(sym));
            if (!slProf) return null;
            const rulesTxt = Array.isArray(slProf.rules) ? slProf.rules.join("+") : "PASS";
            const isQuar = Boolean(slProf.quarantine);
            const isHealthy = slProf.status === "HEALTHY";
            return (
              <button
                type="button"
                id="activeAssetSlGuardBtn"
                onClick={() => useTerminalStore.getState().setDrawer(true, "live")}
                className={`px-1.5 py-0.5 rounded text-[9px] font-mono font-bold border shrink-0 cursor-pointer transition hover:brightness-110 ${
                  isQuar
                    ? "bg-rose-500/20 text-rose-200 border-rose-400/45"
                    : isHealthy
                    ? "bg-emerald-500/15 text-[#00e5a8] border-emerald-400/35"
                    : "bg-amber-500/20 text-amber-200 border-amber-400/40"
                }`}
                title={`Per-Asset SL Audit (${sym}): ${slProf.wins}/${slProf.losses} (${slProf.wr_pct}% · ${Number(slProf.sum_r) >= 0 ? "+" : ""}${slProf.sum_r}R) · Leak: ${slProf.dominant_leak} · Rules: ${rulesTxt} — Click to open ML Engine / SL Audit`}
              >
                SL:{rulesTxt}
              </button>
            );
          })()}
          <details className="signal-filter-details">
            <summary className="shell-button">Filters <ChevronDown size={11} aria-hidden="true" /></summary>
            <div className="signal-filter-content">
        <div className="trade-monitor-banner flex-wrap gap-y-1.5">
          <div className="sig-status-group" title={coverageTitle}>
            <span className={`sig-pulse-dot ${coverage.ready > 0 ? "is-live" : "is-wait"}`} aria-hidden="true" />
            <span className="sig-status-text">
              {coverage.total > 0 ? `${coverage.ready}/${coverage.total} · 30m` : "Scanning 30m…"}
            </span>
            {coverage.unavailable > 0 && (
              <span className="sig-unavail-chip">{coverage.unavailable} off</span>
            )}
          </div>

          <div className="trade-sound-controls">
            <button
              type="button"
              className={`sig-mini-pill ${allowlistOnly ? "is-on" : ""}`}
              onClick={() => setAllowlistOnly((v) => !v)}
              title={`Optional filter: Curated Allowlist (${Z2_ALLOWLIST_SYMS.length} pairs: 21 Crypto Short, 5 Metals Short, 6 Eq/Idx Short, 4 Dual-Panel Longs)`}
            >
              {allowlistOnly ? `Allow ${Z2_ALLOWLIST_SYMS.length}` : `All ${ALL_Z2_SYMS.length}`}
            </button>
            <button
              type="button"
              className={`sig-mini-pill ${marketOnly ? "is-on" : ""}`}
              onClick={() => setMarketOnly((v) => !v)}
              title={marketOnly ? `Showing ${sym} only — click for all markets` : `Filter to ${sym} only`}
            >
              {marketOnly ? sym : "All"}
            </button>
            <button
              type="button"
              className={`sig-mini-pill ${classFilter !== "all" ? "is-on" : ""}`}
              onClick={() => setClassFilter((cur) => CLASS_CYCLE[(CLASS_CYCLE.indexOf(cur) + 1) % CLASS_CYCLE.length])}
              title={`Cycle asset class filter (All ${ALL_Z2_SYMS.length} · Crypto · FX · Cmdty · Index · Equity)`}
            >
              {CLASS_LABELS[classFilter]}
            </button>
            <button
              type="button"
              className={`sig-mini-pill ${edgeFilter !== "all" ? "is-on" : ""}`}
              onClick={() => setEdgeFilter((cur) => (cur === "all" ? "Z2" : cur === "Z2" ? "SQZ" : "all"))}
              title="Toggle edge model (Dual Z2+SQZ · Z2 Rank-IC · SQZ Volatility Compression)"
            >
              {edgeFilter === "all" ? "Z2+SQZ" : edgeFilter}
            </button>
            <button
              type="button"
              className={`sig-mini-pill ${sideFilter === "short" ? "is-short" : sideFilter === "long" ? "is-on" : ""}`}
              onClick={() => setSideFilter((cur) => (cur === "both" ? "short" : cur === "short" ? "long" : "both"))}
              title="Toggle direction along 4H EMA233 (L+S Both / Short Only / Long Only)"
            >
              {sideFilter === "both" ? "Dual L+S" : sideFilter === "short" ? "Short" : "Long"}
            </button>
            <button
              type="button"
              className={`sig-mini-pill ${spikeWindow === "24h" ? "is-on" : ""}`}
              onClick={() => setSpikeWindow((w) => (w === "24h" ? "7d" : "24h"))}
              title="Toggle closed outcomes window (24h vs 7d)"
            >
              {spikeWindow}
            </button>
            <button
              type="button"
              className={`sig-mini-pill ${sound ? "is-on" : ""}`}
              role="switch"
              aria-label="Trade signal sound"
              aria-checked={sound}
              onClick={() => { if (!sound) ensureAudioCtx(); setSound(!sound); }}
              title="Toggle alert chime"
            >
              <SoundIcon size={12} aria-hidden="true" />
            </button>
            <button
              type="button"
              className="sig-mini-pill"
              onClick={() => playBosSignalChime("confirm", "buy", true, true)}
              title="Test alert chime"
              aria-label="Test sound"
            >
              <Volume2 size={12} aria-hidden="true" />
            </button>
            <button
              type="button"
              className={`sig-mini-pill ${showRules ? "is-on" : ""}`}
              onClick={() => setShowRules((v) => !v)}
              title="Show 30m Liq Z>2 setup rules"
              aria-label="Setup rules"
            >
              <HelpCircle size={12} aria-hidden="true" />
            </button>
          </div>
        </div>

        <div className="px-2.5 py-1 bg-[#090d16] border-b border-white/[0.06] flex items-center justify-between gap-1.5 text-[10px] font-mono text-[#9db0d1]">
          <span className="font-semibold text-[#eef4ff] truncate" title={macroNarrativeConfig?.regime_summary || undefined}>
            {narrOnlyMode
              ? (() => {
                  const vals = Object.values(macroNarrativeConfig?.assets || {});
                  const activeN = markovBidirMode
                    ? vals.filter((a) => a.enabled !== false).length
                    : vals.filter((a) => a.enabled !== false && (a.narrative === "SHORT" || a.narrative === "LONG")).length;
                  const mixedN = vals.filter((a) => a.enabled !== false && a.narrative === "MIXED").length;
                  const offN = vals.filter((a) => a.enabled === false).length;
                  const hdrTag = markovBidirMode ? "MARKOV+4H BIDIR" : "JSON Z2+BOS";
                  const mixTag = markovBidirMode ? `${mixedN} MIXED ON` : `${mixedN} MIXED`;
                  return `${hdrTag} · ${activeN} Active (${mixTag}${offN > 0 ? ` · ${offN} OFF` : ""}) · ${sideFilter === "both" ? "L+S" : sideFilter}`;
                })()
              : `${edgeFilter === "all" ? "Z2+SQZ" : edgeFilter} · ${allowlistOnly ? `Allow ${Z2_ALLOWLIST_SYMS.length}` : "All 134"} · ${sideFilter === "both" ? "L+S" : sideFilter === "short" ? "Short" : "Long"}`}
          </span>
          <span className="shrink-0 flex items-center gap-1.5">
            <b className="text-[#00e5a8]" title={`FULL TP HIT (+${TP_R_MULTIPLE.toFixed(1)}R)`}>F:{aggStats.fullTp}</b>
            <b className="text-amber-300" title={`SUDO TP HIT (>= +${SUDO_TP_R_MULTIPLE.toFixed(2)}R milestone)`}>S:{aggStats.sudoReached}</b>
            <b className="text-[#ff8aa6]" title="SL HIT (-1.0R)">SL:{aggStats.sl}</b>
            <b
              className={aggStats.netUsd >= 0 ? "text-[#00e5a8]" : "text-[#ff8aa6]"}
              title={totalZ2CostUsd > 0
                ? `Scoped Net Dry PnL (Top-3 cluster $6 share · SQLite 10 bps cost est: -$${totalZ2CostUsd.toFixed(2)})`
                : "Scoped Net Dry PnL ($6 cluster share)"}
            >
              {fmtSignedUsdVal(aggStats.netUsd)}
            </b>
          </span>
        </div>
        <div className="px-2.5 py-0.5 bg-[#070b12] border-b border-white/[0.06] flex items-center justify-between gap-1.5 text-[9.5px] font-mono">
          {!activeAssetEnabled ? (
            <span
              className="px-1 py-0.5 rounded bg-[#ff3b6b]/15 text-[#ff8aa6] font-semibold truncate"
              title={`${sym} Liq Z>2 + BOS is switched OFF — switch ON to resume monitoring`}
            >
              {sym} · LIQ BOS PAUSED (OFF)
            </span>
          ) : narrOnlyMode ? (
            markovBidirMode && narrAssetEntry ? (
              <span
                className={`px-1 py-0.5 rounded font-semibold truncate ${
                  activeAllowedSide === "short"
                    ? "bg-[#ff3b6b]/15 text-[#ff8aa6]"
                    : activeAllowedSide === "long"
                      ? "bg-[#00e5a8]/15 text-[#00e5a8]"
                      : "bg-sky-500/15 text-sky-300"
                }`}
                title={narrAssetEntry?.reason || `${sym} · Markov + 4H EMA233 Bidir (${activeAllowedSide || "SYNC"})`}
              >
                {sym} · MARKOV+4H BIDIR: {activeAllowedSide ? activeAllowedSide.toUpperCase() : "4H SYNC"} ({activeSymNarr})
              </span>
            ) : activeSymNarr === "MIXED" ? (
              <span
                className="px-1 py-0.5 rounded bg-amber-400/20 text-amber-200 font-semibold truncate"
                title={narrAssetEntry?.reason || `${sym} narrative is MIXED — filtered out (no trades)`}
              >
                {sym} · NARRATIVE: MIXED — NO TRADE
              </span>
            ) : activeSymNarr === "SHORT" ? (
              <span
                className="px-1 py-0.5 rounded bg-[#ff3b6b]/15 text-[#ff8aa6] font-semibold truncate"
                title={narrAssetEntry?.reason || `${sym} JSON narrative SHORT (S-Liq Z>2 + Spike > Day VWAP → BOS < Low, VolZ >= 0.5)`}
              >
                {sym} · NARRATIVE: SHORT (Z2 + BOS)
              </span>
            ) : activeSymNarr === "LONG" ? (
              <span
                className="px-1 py-0.5 rounded bg-[#00e5a8]/15 text-[#00e5a8] font-semibold truncate"
                title={narrAssetEntry?.reason || `${sym} JSON narrative LONG (L-Liq Z>3 + Spike < Day VWAP → BOS < Day VWAP, VolZ >= 0.5)`}
              >
                {sym} · NARRATIVE: LONG (Z2 + BOS)
              </span>
            ) : (
              <span className="px-1 py-0.5 rounded bg-slate-500/20 text-slate-300 font-semibold truncate">
                {sym} · NOT IN NARRATIVE JSON (NO TRADE)
              </span>
            )
          ) : !activeEligible ? (
            <span
              className="px-1 py-0.5 rounded bg-slate-500/20 text-slate-300 font-semibold truncate"
              title={`${sym} is excluded by the curated allowlist (FX, Equity/Index/Commodity Longs, or negative/KILL cells)`}
            >
              {sym} excluded by allowlist
            </span>
          ) : activeAllowedSide === "long" && activeRegime ? (
            <span
              className="px-1 py-0.5 rounded bg-[#00e5a8]/15 text-[#00e5a8] font-semibold truncate"
              title={`4H EMA233 = ${fmtPx(activeRegime.ema233)} vs Price ${fmtPx(activeRegime.price)} (Long active via L-Liq Z>3 + Day VWAP)`}
            >
              {sym} &gt; 4H E233 · {allowlistOnly && !isZ2AllowlistedPair(sym, "long") ? "LONG BLOCKED (SHORT-ONLY ALLOW)" : "LONG ACTIVE"}
            </span>
          ) : activeAllowedSide === "short" && activeRegime ? (
            <span
              className="px-1 py-0.5 rounded bg-[#ff3b6b]/15 text-[#ff8aa6] font-semibold truncate"
              title={`4H EMA233 = ${fmtPx(activeRegime.ema233)} vs Price ${fmtPx(activeRegime.price)} (Short active via S-Liq Z>2)`}
            >
              {sym} &lt; 4H E233 · {allowlistOnly && !isZ2AllowlistedPair(sym, "short") ? "SHORT BLOCKED (LONG-ONLY ALLOW)" : "SHORT ACTIVE"}
            </span>
          ) : (
            <span className="text-[#64789c] truncate">
              {allowlistOnly ? `Curated ${Z2_ALLOWLIST_SYMS.length} Allowlist · 4H E233` : `All ${ALL_Z2_SYMS.length} Assets · 4H E233 L+S Active`}
            </span>
          )}
          <div className="shrink-0 flex items-center gap-1">
            {(() => {
              const slList: any[] = Array.isArray((liveEngine as any)?.asset_sl_audit?.assets)
                ? (liveEngine as any).asset_sl_audit.assets
                : [];
              const slProf = slList.find((a) => String(a?.sym || "").toUpperCase() === normCardSym(sym));
              if (!slProf) return null;
              const rulesTxt = Array.isArray(slProf.rules) ? slProf.rules.join("+") : "PASS";
              const isQuar = Boolean(slProf.quarantine);
              const isHealthy = slProf.status === "HEALTHY";
              return (
                <button
                  type="button"
                  onClick={() => useTerminalStore.getState().setDrawer(true, "live")}
                  className={`px-1 py-0.5 rounded text-[9px] font-bold border ${
                    isQuar
                      ? "bg-rose-500/20 text-rose-200 border-rose-400/40"
                      : isHealthy
                      ? "bg-emerald-500/15 text-[#00e5a8] border-emerald-400/30"
                      : "bg-amber-500/20 text-amber-200 border-amber-400/35"
                  }`}
                  title={`Per-Asset SL Audit (${sym}): ${slProf.wins}/${slProf.losses} (${slProf.wr_pct}% · ${Number(slProf.sum_r) >= 0 ? "+" : ""}${slProf.sum_r}R) · Leak: ${slProf.dominant_leak} · Rules: ${rulesTxt} — Click for full Per-Asset SL Audit table`}
                >
                  SL:{rulesTxt}
                </button>
              );
            })()}
            {activeEligible && typeof activeFrBps === "number" && Number.isFinite(activeFrBps) && (
              <span
                className={`px-1 py-0.5 rounded font-bold ${
                  activeFrBps > 0
                    ? "bg-emerald-500/10 text-emerald-200"
                    : "bg-slate-500/15 text-slate-300"
                }`}
                title="Latest 30m closed candle funding (informational — non-gating)"
              >
                FR {activeFrBps >= 0 ? "+" : ""}{activeFrBps.toFixed(2)}bps
              </span>
            )}
            <button
              id="activeAssetBosToggle"
              type="button"
              role="switch"
              aria-checked={activeAssetEnabled}
              disabled={Boolean(togglingSyms[normCardSym(sym)])}
              onClick={() => void handleToggleBos(sym, !activeAssetEnabled)}
              className={`px-1.5 py-0.5 rounded font-bold border transition cursor-pointer ${
                activeAssetEnabled
                  ? "bg-[#00e5a8]/15 text-[#00e5a8] border-[#00e5a8]/35 hover:bg-[#00e5a8]/25"
                  : "bg-[#ff3b6b]/15 text-[#ff8aa6] border-[#ff3b6b]/35 hover:bg-[#ff3b6b]/25"
              }`}
              title={`Switch ${normCardSym(sym)} Liq Z>2 + BOS monitoring ${activeAssetEnabled ? "OFF" : "ON"}`}
            >
              {togglingSyms[normCardSym(sym)] ? "…" : `BOS ${activeAssetEnabled ? "ON" : "OFF"}`}
            </button>
          </div>
        </div>

        {showRules && (
          <div className="trade-rule">
            {narrOnlyMode ? (
              <p>
                {markovBidirMode ? (
                  <>
                    <b>MARKOV + 4H BIDIR (PM288 DAY-VWAP + BOS · MIXED UNLOCKED):</b> Curated enabled assets trade along live <b>4H EMA233</b> (E233&le;50 ATR). Prior-day UTC Markov filters FX Longs to <code>BULL_PULL</code> and aligns Crypto top-L/S crowding (A+ $20 risk on <code>BEAR_BOUNCE</code>/<code>BULL_PULL</code>/crowding). SL = Close &plusmn; {SL_ATR_MULT.toFixed(2)} ATR, TP = {TP_R_MULTIPLE.toFixed(1)}R.
                  </>
                ) : (
                  <>
                    <b>JSON NARRATIVE ONLY (PM288 + DAY-VWAP + BOS · MIXED BLOCKED):</b> Signals use <code>data/macro_narrative.json</code> (updated via ForexFactory news cron) ONLY. SHORT arms S-Liq Z&gt;2.0 above UTC Day VWAP + close below spike low (VolZ&ge;0.5); LONG arms L-Liq Z&gt;3.0 below Day VWAP + BOS close below Day VWAP (VolZ&ge;0.5); MIXED blocked. SL = Close &plusmn; {SL_ATR_MULT.toFixed(2)} ATR, TP = {TP_R_MULTIPLE.toFixed(1)}R.
                  </>
                )}
              </p>
            ) : (
              <p>
                <b>DUAL COMPACT-ATR EDGES (4H E233 L+S):</b> (1) <b>PM288 Day-VWAP:</b> SHORT S-Liq Z&gt;2.0 above Day VWAP; LONG L-Liq Z&gt;3.0 below Day VWAP &amp; BOS&lt;Day VWAP (E233&le;25 ATR, &le;12 bars) &rarr; SL = Close &plusmn; {SL_ATR_MULT.toFixed(2)} ATR, TP = {TP_R_MULTIPLE.toFixed(1)}R. (2) <b>SQZ Squeeze:</b> 60-bar ATRP &le;30%, Vol Z&ge;1.0, Range &lt;2.25 ATR closing past 8-bar Lo/Hi &rarr; SL = Close &plusmn; {SQZ_SL_ATR_MULT.toFixed(2)} ATR, TP = 2.5R.
              </p>
            )}
            <p>
              <b>CLUSTER BUDGET:</b> Top 3 signals per 30m bar share $6 risk ($6 / $3 / $2; rank &gt;3 CAPPED). No giant-candle SL bloat.
            </p>
          </div>
        )}
            </div>
          </details>
        </div>
        <div className="trade-setup-tabs" role="tablist" aria-label="Wait vs Confirmed signals">
          <button
            id="sigSubTabAll"
            type="button"
            role="tab"
            aria-selected={viewTab === "all"}
            className={`trade-setup-tab ${viewTab === "all" ? "is-active" : ""}`}
            onClick={() => setViewTab("all")}
          >
            All <span className="trade-tab-count">{scopedWatches.length + confirmedTotalCount}</span>
          </button>
          <button
            id="sigSubTabWait"
            type="button"
            role="tab"
            aria-selected={viewTab === "wait"}
            className={`trade-setup-tab is-spikes ${viewTab === "wait" ? "is-active" : ""}`}
            onClick={() => setViewTab("wait")}
            title="Armed 30m Z>2 candles waiting for close break"
          >
            Wait <span className="trade-tab-count">{scopedWatches.length}</span>
          </button>
          <button
            id="sigSubTabConfirmed"
            type="button"
            role="tab"
            aria-selected={viewTab === "confirmed"}
            className={`trade-setup-tab is-bos ${viewTab === "confirmed" ? "is-active" : ""}`}
            onClick={() => setViewTab("confirmed")}
            title="Running entries and closed trade outcomes"
          >
            Confirmed <span className="trade-tab-count">{runningConfirmed.length}/{confirmedTotalCount}</span>
          </button>
          <button
            id="sigSubTabAssets"
            type="button"
            role="tab"
            aria-selected={viewTab === "assets"}
            className={`trade-setup-tab ${viewTab === "assets" ? "is-active" : ""}`}
            onClick={() => setViewTab("assets")}
            title="Per-asset win rate, Sudo TP rate, MFE & setting hints"
          >
            Assets <span className="trade-tab-count">{assetRows.length}</span>
          </button>
        </div>
        {replay && <p className="trade-monitor-note">Replay open — live alerts muted.</p>}
      </div>

      {/* SINGLE UNIFIED SCROLLABLE VIEWPORT */}
      <div className="trade-scroll-viewport" role="region" aria-label="Scrollable Wait and Confirmed 30m Z>2 setups">
        {showWaitSection && scopedWatches.length > 0 && (
          <>
            <div className="trade-sec-divider is-watch">
              <span>Wait · Armed 30m Close ({scopedWatches.length})</span>
            </div>
            {scopedWatches.map((watch) => {
              const isShortW = watch.side === "short";
              const isSqzW = watch.setupTag === "SQZ";
              const { slAtrMult: wSlMult, tpRMult: wTpMult } = tradeSpikeBracketMultipliers(watch);
              const wClsTag = symAssetClass(watch.sym);
              const brkLevel = isShortW ? watch.spikeLow : watch.spikeHigh;
              const estSl = watch.estSl ?? (isShortW
                ? (brkLevel + wSlMult * (watch.atr || 0))
                : (brkLevel - wSlMult * (watch.atr || 0)));
              const estTp = watch.estTp2r ?? (isShortW
                ? (brkLevel - wTpMult * Math.abs(estSl - brkLevel))
                : (brkLevel + wTpMult * Math.abs(brkLevel - estSl)));
              const mark = normCardSym(watch.sym) === normCardSym(sym) ? livePrice : (now - Number(dryPnlTick?.ts || 0) < 5_000 ? liveMarks[normCardSym(watch.sym)] : null);
              const distance = mark > 0 && brkLevel > 0 ? Math.abs(mark - brkLevel) / mark * 100 : null;
              return <SignalCard key={`${watch.sym}:${watch.setupTag || "Z2"}:${watch.side}:${watch.spikeAt}`}
                sym={watch.sym} short={isShortW} status={watch.isForming ? "WATCH" : "ARMED"} activeWatch={!watch.isForming && !replay}
                levels={[
                  { label: "Entry", absent: "Pending", title: "No confirmed entry until the candle closes beyond the trigger" },
                  { label: "Trigger", price: brkLevel, title: isShortW ? "Close below" : "Close above" },
                  { label: "SL", price: estSl, tone: "tone-down", title: "Indicative stop" },
                  { label: "TP", price: estTp, tone: "tone-up", title: "Indicative target" },
                ]}
                footer={<>
                  {isSqzW ? (Number.isFinite(watch.volZ) && <span>Vol Z {watch.volZ.toFixed(2)}</span>) : (Number.isFinite(watch.zScore) && <span>Z {watch.zScore.toFixed(2)}</span>)}
                  {watch.ema233 > 0 && <span title={`4H EMA233 ${fmtPx(watch.ema233)}`}>EMA233</span>}
                </>}
                pnl={distance == null ? null : <span className="signal-distance" title="Absolute distance from the mark to the trigger">{distance.toFixed(2)}% away</span>}
                onInspect={() => onInspectWatch?.(watch)} details={() => <dl>
                  <dt>Setup</dt><dd>{watch.setupTag ?? "Z2"}{wClsTag ? ` · ${CLASS_LABELS[wClsTag]}` : ""} · {watch.isForming ? "Forming" : "Waiting for close"}</dd>
                  <dt>Spike</dt><dd>{formatUtc(watch.spikeAt)}</dd>
                  <dt>Bracket estimate</dt><dd>{wSlMult.toFixed(2)} ATR stop / {wTpMult.toFixed(1)}R target</dd>
                  {Number.isFinite(watch.atr) && <><dt>ATR</dt><dd>{fmtPx(watch.atr)}</dd></>}
                  {isSqzW && Number.isFinite(watch.atrp) && <><dt>ATR60 percentile</dt><dd>{Math.round(watch.atrp * 100)}%</dd></>}
                  {Number.isFinite(watch.frBps) && <><dt>Funding · non-gating</dt><dd>{watch.frBps.toFixed(2)} bps</dd></>}
                  {watch.ema233 > 0 && <><dt>Trend reference</dt><dd>4H EMA233 {fmtPx(watch.ema233)}</dd></>}
                  {!isSqzW && <><dt>Liquidation</dt><dd>{fmtUsd(watch.liquidationUsd)}</dd></>}
                </dl>} />;
            })}
          </>
        )}

        {viewTab === "assets" && (
          <div className="p-2 space-y-2 text-[10.5px] font-mono">
            <div
              className="grid grid-cols-4 gap-1.5 text-[10px] bg-[#0b1220] border border-sky-400/20 rounded-lg p-2"
              title={totalZ2CostUsd > 0
                ? `SQLite z2_trades includes 10 bps round-trip cost model (-$${totalZ2CostUsd.toFixed(2)} total est cost across logged F3 trades)`
                : "SQLite z2_trades scorecard (10 bps round-trip cost model applied when trades settle)"}
            >
              <div><div className="text-[#64789c]">FULL WR</div><b className="text-[#00e5a8]">{aggStats.fullWrPct.toFixed(1)}%</b></div>
              <div><div className="text-[#64789c]">SUDO RATE</div><b className="text-amber-300">{aggStats.sudoRatePct.toFixed(1)}%</b></div>
              <div><div className="text-[#64789c]">AVG MFE</div><b className="text-sky-300">+{aggStats.avgMfeR.toFixed(2)}R</b></div>
              <div title={totalZ2CostUsd > 0 ? `Net R incl. -$${totalZ2CostUsd.toFixed(2)} SQLite 10 bps RT cost est` : "Net realized R"}>
                <div className="text-[#64789c]">NET R</div>
                <b className={aggStats.netR >= 0 ? "text-[#00e5a8]" : "text-[#ff8aa6]"}>{aggStats.netR >= 0 ? "+" : ""}{aggStats.netR.toFixed(2)}R</b>
              </div>
            </div>
            {macroNarrativeConfig?.assets && Object.keys(macroNarrativeConfig.assets).length > 0 && (
              <div className="bg-[#090e1a] border border-white/[0.08] rounded-lg p-2 space-y-1.5">
                <div className="flex items-center justify-between text-[10px]">
                  <span className="font-bold text-[#eef4ff]">Liq BOS Strategy Switches</span>
                  <span className="text-[#9db0d1]">
                    {Object.values(macroNarrativeConfig.assets).filter((a) => a.enabled !== false).length}/
                    {Object.keys(macroNarrativeConfig.assets).length} enabled
                  </span>
                </div>
                <div className="grid grid-cols-2 gap-1 max-h-[340px] overflow-y-auto pr-0.5">
                  {Object.entries(macroNarrativeConfig.assets)
                    .sort(([, a], [, b]) => {
                      const rank = (x: typeof a) => (x.enabled === false ? 2 : x.narrative === "MIXED" ? 1 : 0);
                      return rank(a) - rank(b);
                    })
                    .map(([sKey, entry]) => {
                      const isOn = entry.enabled !== false;
                      const nav = String(entry.narrative || "MIXED").toUpperCase();
                      const busy = Boolean(togglingSyms[sKey]);
                      return (
                        <div
                          key={sKey}
                          className={`flex items-center justify-between gap-1 px-1.5 py-1 rounded border text-[9.5px] ${
                            isOn ? "bg-[#0d1526] border-white/[0.08]" : "bg-[#070b13] border-[#ff3b6b]/25 opacity-75"
                          }`}
                          title={entry.reason || `${sKey} · ${nav}`}
                        >
                          <button
                            type="button"
                            onClick={() => {
                              const st = useTerminalStore.getState();
                              st.setSym(sKey);
                              st.setTf("30m");
                            }}
                            className="flex items-center gap-1 min-w-0 text-left cursor-pointer"
                          >
                            <span className="font-bold text-[#eef4ff] truncate">{sKey}</span>
                            <span
                              className={`px-1 rounded text-[8.5px] font-bold ${
                                nav === "SHORT"
                                  ? "bg-[#ff3b6b]/15 text-[#ff8aa6]"
                                  : nav === "LONG"
                                    ? "bg-[#00e5a8]/15 text-[#00e5a8]"
                                    : "bg-amber-400/15 text-amber-200"
                              }`}
                            >
                              {nav}
                            </span>
                          </button>
                          <button
                            type="button"
                            role="switch"
                            aria-checked={isOn}
                            aria-label={`Toggle ${sKey} Liq BOS ${isOn ? "OFF" : "ON"}`}
                            disabled={busy}
                            onClick={(e) => void handleToggleBos(sKey, !isOn, e)}
                            className={`shrink-0 px-1.5 py-0.5 rounded font-bold border transition cursor-pointer ${
                              isOn
                                ? "bg-[#00e5a8]/20 text-[#00e5a8] border-[#00e5a8]/40"
                                : "bg-slate-600/25 text-slate-300 border-white/15"
                            }`}
                          >
                            {busy ? "…" : isOn ? "ON" : "OFF"}
                          </button>
                        </div>
                      );
                    })}
                </div>
              </div>
            )}
            <div className="space-y-1">
              {assetRows.map((ar) => {
                const arKey = normCardSym(ar.sym);
                const arEnabled = macroNarrativeConfig?.assets?.[arKey]?.enabled !== false;
                return (
                <div
                  key={ar.sym}
                  role="button"
                  tabIndex={0}
                  title={ar.costUsd > 0 ? `${ar.sym} · SQLite 10 bps RT cost est: -$${ar.costUsd.toFixed(2)}` : `${ar.sym} · Z>2 Short performance`}
                  onClick={() => {
                    if (ar.sample) {
                      onInspect(ar.sample);
                    } else {
                      const st = useTerminalStore.getState();
                      st.setSym(ar.sym);
                      st.setTf("30m");
                    }
                  }}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      if (ar.sample) onInspect(ar.sample);
                      else {
                        const st = useTerminalStore.getState();
                        st.setSym(ar.sym);
                        st.setTf("30m");
                      }
                    }
                  }}
                  className="w-full text-left px-2 py-1.5 rounded-lg bg-[#090e1a] hover:bg-[#10192d] border border-white/[0.07] transition flex flex-col gap-0.5 cursor-pointer"
                >
                  <div className="flex items-center justify-between gap-1 min-w-0">
                    <span className="font-bold text-[#eef4ff] truncate">{ar.sym} <small className="text-[#64789c] font-normal">({ar.trades}t · {ar.run} run)</small></span>
                    <button
                      type="button"
                      role="switch"
                      aria-checked={arEnabled}
                      disabled={Boolean(togglingSyms[arKey])}
                      onClick={(e) => void handleToggleBos(arKey, !arEnabled, e)}
                      className={`shrink-0 px-1.5 py-0.5 rounded text-[9px] font-bold border transition cursor-pointer ${
                        arEnabled
                          ? "bg-[#00e5a8]/15 text-[#00e5a8] border-[#00e5a8]/35"
                          : "bg-[#ff3b6b]/15 text-[#ff8aa6] border-[#ff3b6b]/35"
                      }`}
                    >
                      {togglingSyms[arKey] ? "…" : arEnabled ? "BOS ON" : "BOS OFF"}
                    </button>
                    <span className="shrink-0 px-1.5 py-0.5 rounded bg-white/[0.05] text-[9.5px] text-sky-200 whitespace-nowrap">{ar.hint}</span>
                    <b className={`shrink-0 whitespace-nowrap ${ar.netUsd >= 0 ? "text-[#00e5a8]" : "text-[#ff8aa6]"}`}>{fmtSignedUsdVal(ar.netUsd)} ({ar.netR >= 0 ? "+" : ""}{ar.netR.toFixed(1)}R)</b>
                  </div>
                  <div className="flex items-center justify-between text-[9.5px] text-[#9db0d1]">
                    <span>Full TP <b className="text-[#00e5a8]">{ar.fullTp}</b> · Sudo <b className="text-amber-300">{ar.sudoTp}</b> · SL <b className="text-[#ff8aa6]">{ar.sl}</b></span>
                    <span>WR {ar.wr.toFixed(0)}% · Sudo {ar.sr.toFixed(0)}% · Pk +{ar.avgMfe.toFixed(2)}R</span>
                  </div>
                </div>
                );
              })}
            </div>
          </div>
        )}

        {showConfirmedSection && mt5OpenPositions.length > 0 && (
          <>
            <div className="trade-sec-divider is-confirm">
              <span>MT5 Live Positions ({mt5OpenPositions.length})</span>
              <small className={mt5FloatTotal >= 0 ? "text-[#00e5a8]" : "text-[#ff8aa6]"}>
                {fmtSignedUsdVal(mt5FloatTotal)} float
              </small>
            </div>
            <div className="px-2 py-1 space-y-1">
              {mt5OpenPositions.map((p: any, idx: number) => {
                const isShortM = String(p.side || "").toLowerCase() === "short";
                const pNet = Number(p.pnl ?? p.profit ?? 0);
                const pRisk = Number(p.risk_usd || 0);
                const pR = pRisk > 0 ? Number(p.r_now ?? (pNet / pRisk)) : 0;
                const isAutoM = Number(p.magic || 0) === 42010;
                const targetSym = String(p.sym || p.symbol || "").replace(/\.(pi|p)$/i, "");
                return (
                  <button
                    key={`side-mt5-${p.ticket ?? idx}`}
                    type="button"
                    onClick={() => {
                      const st = useTerminalStore.getState();
                      if (targetSym) st.setSym(targetSym);
                      st.setTf("30m");
                    }}
                    className="w-full text-left px-2 py-1 rounded-md bg-[#09111f] hover:bg-sky-500/15 border border-emerald-400/25 flex items-center justify-between gap-1.5 text-[10px] font-mono cursor-pointer transition"
                    title={`MT5 #${p.ticket} · Entry ${fmtPx(Number(p.entry || 0))} · Bid-SL ${fmtPx(Number(p.logical_sl || p.sl || 0))} · TP ${fmtPx(Number(p.tp || 0))} · Risk $${pRisk.toFixed(2)}`}
                  >
                    <div className="flex items-center gap-1 min-w-0 truncate">
                      <span className={`px-1 rounded text-[8.5px] font-bold ${isAutoM ? "bg-emerald-500/20 text-[#00e5a8]" : "bg-sky-500/20 text-sky-200"}`}>
                        {isAutoM ? "AUTO" : "MAN"}
                      </span>
                      <span className={`font-bold ${isShortM ? "text-[#ff8aa6]" : "text-[#00e5a8]"}`}>
                        {isShortM ? "S" : "L"}
                      </span>
                      <strong className="text-[#eef4ff]">{p.symbol}</strong>
                      <span className="text-[#9db0d1] truncate">
                        {p.volume}L @{fmtPx(Number(p.entry || 0))} · SL {fmtPx(Number(p.logical_sl || p.sl || 0))}
                      </span>
                    </div>
                    <strong className={`shrink-0 ${pNet >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}`}>
                      {fmtSignedUsdVal(pNet)}{pRisk > 0 ? ` (${pR >= 0 ? "+" : ""}${pR.toFixed(2)}R)` : ""}
                    </strong>
                  </button>
                );
              })}
            </div>
          </>
        )}

        {showConfirmedSection && runningConfirmed.length > 0 && (
          <>
            <div className="trade-sec-divider is-confirm">
              <span>Running Entries ({runningConfirmed.length})</span>
              <small>Active {TP_R_MULTIPLE.toFixed(1)}R bracket</small>
            </div>
            {runningConfirmed.map(renderConfirmedCard)}
          </>
        )}

        {showConfirmedSection && closedConfirmed.length > 0 && (
          <>
            <div className="trade-sec-divider is-pos">
              <span>Closed Outcomes · {spikeWindow} ({closedConfirmed.length})</span>
              <small>TP {TP_R_MULTIPLE.toFixed(1)}R / SL -1R</small>
            </div>
            {closedConfirmed.map(renderConfirmedCard)}
          </>
        )}

        {((viewTab === "wait" && scopedWatches.length === 0) ||
          (viewTab === "confirmed" && confirmedTotalCount === 0) ||
          (viewTab === "assets" && assetRows.length === 0 && !(macroNarrativeConfig?.assets && Object.keys(macroNarrativeConfig.assets).length > 0)) ||
          (viewTab === "all" && scopedWatches.length === 0 && confirmedTotalCount === 0)) && (
          <div className="trade-log-empty">
            <Activity size={20} aria-hidden="true" />
            <strong>{coverage.pending > 0 && coverage.ready === 0 ? "Scanning 30m markets" : `No ${viewTab === "wait" ? "Wait" : viewTab === "confirmed" ? "Confirmed" : "30m Liq Z>2"} setups`}</strong>
            <span>
              {exclOnlySelected
                ? `${sym} filtered out by active class/side/edge filter.`
                : "Requires 4H E233 trend alignment + either Z2 (Liq Z>2 Short / Z>3 Long, Day VWAP, VolZ>=0.5, <=12b) or SQZ (ATR60p<=30%, VolZ>=1.0, 8b break)."}
            </span>
            {(marketOnly || classFilter !== "all" || sideFilter !== "both" || edgeFilter !== "all" || viewTab !== "all") && (
              <button
                type="button"
                className="shell-button"
                onClick={() => { setMarketOnly(false); setClassFilter("all"); setSideFilter("both"); setEdgeFilter("all"); setViewTab("all"); }}
              >
                Reset filters
              </button>
            )}
          </div>
        )}
      </div>
    </section>
  );
});

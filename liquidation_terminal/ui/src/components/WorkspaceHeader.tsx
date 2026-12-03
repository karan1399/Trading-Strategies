import React, { useEffect, useState } from "react";
import {
  Activity,
  Command,
  Flame,
  Layers,
  Maximize2,
  RefreshCw,
  Search,
  Sparkles,
  TrendingUp,
  ZoomIn,
} from "lucide-react";
import { ChartController } from "../charts/LegendChartEngine";
import { loadAll, loadChart, loadFootprintBars, loadSignals, toggleExecutionSwitch } from "../services/wsManager";
import { useTerminalStore } from "../store/terminalStore";
import { ASSET_GROUPS, ASSET_META, SYMBOLS } from "../types/terminal";
import { fmtPx, fmtQtyCompact, fmtUsd, formatCandleCountdown } from "../utils/formatters";

interface Props {
  chartCtrl: React.MutableRefObject<ChartController | null>;
}

const TFS = ["5m", "15m", "30m", "1h", "2h", "4h", "1d"];
const WINS = [
  ["24h", "24h"], ["3d", "3d"], ["5d", "5d"], ["7d", "7d"], ["14d", "14d"],
  ["30d", "1M"], ["90d", "3M"], ["180d", "6M"], ["ytd", "YTD"], ["1y", "1Y"], ["all", "ALL"],
];

export const WorkspaceHeader: React.FC<Props> = ({ chartCtrl }) => {
  const s = useTerminalStore();
  const [tickerInput, setTickerInput] = useState("");
  const [countdown, setCountdown] = useState("--:--:--");
  const [candleCd, setCandleCd] = useState(() => formatCandleCountdown(s.tf));
  const [toggling, setToggling] = useState(false);

  useEffect(() => {
    const id = window.setInterval(() => {
      const nowMs = Date.now();
      const curState = useTerminalStore.getState();
      setCandleCd(formatCandleCountdown(curState.tf, nowMs));
      const ms = curState.nextFundingMs;
      if (ms > nowMs) {
        const rem = Math.floor((ms - nowMs) / 1000);
        const h = String(Math.floor(rem / 3600)).padStart(2, "0");
        const m = String(Math.floor((rem % 3600) / 60)).padStart(2, "0");
        const sec = String(rem % 60).padStart(2, "0");
        setCountdown(`${h}:${m}:${sec}`);
      } else {
        setCountdown("--:--:--");
      }
    }, 500);
    return () => clearInterval(id);
  }, []);

  const le = s.liveEngine || {};
  const enabled = Boolean(le.execution_enabled);
  const mt5 = le.mt5_status || {};
  const mt5Ready = Boolean(mt5.account_match && mt5.trade_allowed);
  const pnl = le.pnl_summary || {};
  const liveTot = Number(pnl.live_total_pnl_usd || 0);
  const dryTot = Number(pnl.dry_total_pnl_usd || 0);

  const isUp = (s.livePrice ?? 0) >= (s.lastCandleOpen ?? s.livePrice ?? 0);
  const pct24 = s.liveStats?.pct24h;
  const fRate = s.lastFundingRatePct;

  const d = s.data;
  const ov = d?.overview;
  const bs = d?.behaviorStats;
  const vol = d?.volatility;
  const finCount = s.sigData?.study?.fin?.count;
  const finWin = s.sigData?.study?.fin?.win12Pct;

  const gex = s.gexData;
  const switchSymbol = (sym: string) => {
    s.setSym(sym);
  };

  return (
    <div className="shrink-0 z-30 flex flex-col bg-[#0a101d] border-b border-sky-400/[0.13]">
      {/* Tier 0: DeepCharts Workspace Bar */}
      <div className="flex items-center justify-between gap-2 px-3 h-[38px] border-b border-sky-400/[0.08]">
        <div className="flex items-center gap-2.5 min-w-0">
          <div className="inline-flex items-center gap-1.5 font-extrabold tracking-tight text-[13.5px] text-[#eef4ff]">
            <div className="w-5 h-5 rounded-md bg-gradient-to-br from-cyan-400/30 to-blue-600/40 border border-cyan-400/40 flex items-center justify-center shadow-[0_0_14px_rgba(34,211,238,0.22)]">
              <Sparkles className="w-3 h-3 text-cyan-300" />
            </div>
            <span>DeepCharts</span>
            <span className="text-[10px] font-bold px-1.5 py-0.5 rounded bg-sky-500/15 text-cyan-300 border border-cyan-400/30">PRO</span>
          </div>

          <div className="hidden sm:flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-[#0f172a] border border-sky-400/[0.14] text-[11px] font-semibold">
            <span className="w-1.5 h-1.5 rounded-full bg-[#00e5a8] shadow-[0_0_8px_#00e5a8]" />
            <span>Workspace 1 · P3 Live</span>
            {gex?.available && (
              <span className={`ml-1 px-1.5 py-0.2 rounded text-[9.5px] font-bold tab-num ${
                gex.regime === "POSITIVE_GAMMA_PIN" ? "bg-[#00e5a8]/15 text-[#00e5a8]" : "bg-[#ff3b6b]/15 text-[#ff3b6b]"
              }`}>
                {gex.regime === "POSITIVE_GAMMA_PIN" ? "+GEX PIN" : "-GEX EXP"} · Flip ${fmtPx(gex.gammaFlipPrice)}
              </span>
            )}
          </div>

          <button
            id="cmdKBtn"
            onClick={() => s.setCommandOpen(true)}
            className="hidden lg:inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-[#0f172a]/90 hover:bg-[#16223b] border border-sky-400/[0.14] text-[#9db0d1] hover:text-[#eef4ff] text-[11px] cursor-pointer transition-all"
            title="Open Command Palette (Ctrl+K / Cmd+K)"
          >
            <Command className="w-3 h-3 text-cyan-300" />
            <span>Jump / Commands</span>
            <kbd className="px-1 py-0.2 rounded bg-white/[0.06] text-[9.5px] font-mono text-[#64789c]">⌘K</kbd>
          </button>
        </div>

        <div className="flex items-center gap-1.5">
          <button
            id="engineSwitchBtn"
            role="switch"
            aria-checked={enabled ? "true" : "false"}
            disabled={toggling}
            onClick={async () => {
              setToggling(true);
              await toggleExecutionSwitch();
              setToggling(false);
            }}
            className={`inline-flex items-center gap-1.5 px-2.5 py-1 text-[11px] font-bold rounded-md border cursor-pointer transition-all ${
              enabled && mt5Ready
                ? "bg-[#00e5a8]/15 hover:bg-[#00e5a8]/25 text-[#00e5a8] border-[#00e5a8]/45"
                : enabled
                  ? "bg-[#ff3b6b]/15 hover:bg-[#ff3b6b]/25 text-rose-200 border-[#ff3b6b]/45"
                  : "bg-amber-500/15 hover:bg-amber-500/25 text-amber-200 border-amber-400/40"
            }`}
            title="Toggle MT5 Auto Execution (OFF = Dry-Run Log Only, ON = Live Punch on MT5)"
          >
            <span id="engineSwitchDot" className={`w-2 h-2 rounded-full ${enabled && mt5Ready ? "bg-[#00e5a8] animate-pulse" : enabled ? "bg-[#ff3b6b] animate-pulse" : "bg-amber-400"}`} />
            <span id="engineSwitchText">
              {enabled && mt5Ready ? "LIVE · MT5 PUNCH ON" : enabled ? `LIVE ARMED · ${mt5.reason || "WAIT MT5"}` : "DRY RUN · LOG ONLY"}
            </span>
          </button>

          <button
            id="topPnlBadge"
            onClick={() => s.setDrawer(true, "live")}
            className="px-2.5 py-1 text-[11px] font-bold tab-num rounded-md bg-[#0f172a] hover:bg-[#16223b] text-[#eef4ff] border border-sky-400/[0.16] cursor-pointer transition-all"
          >
            <span className={liveTot >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}>Live {liveTot >= 0 ? "+" : "-"}${Math.abs(liveTot).toFixed(2)}</span>
            <span className="text-[#64789c] mx-1">|</span>
            <span className={dryTot >= 0 ? "text-cyan-300" : "text-[#ff3b6b]"}>Dry {dryTot >= 0 ? "+" : "-"}${Math.abs(dryTot).toFixed(2)}</span>
          </button>

          <button
            id="zoomFpBtn"
            onClick={() => {
              s.setChartType("footprint");
              if (!s.zenMode) s.toggleFlag("zenMode");
              if (s.showFpDrawer) s.toggleFlag("showFpDrawer");
              if (s.subMode !== "off") s.setSubMode("off");
              loadFootprintBars();
            }}
            className="hidden md:inline-flex items-center gap-1 px-2.5 py-1 text-[11px] font-semibold rounded-md bg-cyan-500/15 hover:bg-cyan-500/25 text-cyan-200 border border-cyan-400/35 cursor-pointer transition-all"
          >
            <ZoomIn className="w-3.5 h-3.5" /> Zoom FP
          </button>
          <button
            id="zenBtn"
            onClick={() => {
              s.toggleFlag("zenMode");
              requestAnimationFrame(() => chartCtrl.current?.resize());
            }}
            className={`px-2 py-1 text-[11px] font-medium rounded-md border cursor-pointer transition-all inline-flex items-center gap-1 ${
              s.zenMode ? "bg-sky-500/25 text-white border-sky-400/50" : "bg-[#0f172a] hover:bg-[#16223b] text-[#9db0d1] border-sky-400/[0.12]"
            }`}
          >
            <Maximize2 className="w-3 h-3" /> Expand
          </button>
          <button
            id="autoScaleBtn"
            onClick={() => chartCtrl.current?.resetAllScales(true)}
            className="px-2 py-1 text-[11px] font-medium rounded-md bg-[#0f172a] hover:bg-[#16223b] text-cyan-300 border border-sky-400/[0.12] cursor-pointer"
          >
            Auto Y
          </button>
          <button
            id="refreshBtn"
            onClick={() => loadAll(true)}
            className="inline-flex items-center gap-1 px-2.5 py-1 text-[11px] font-semibold rounded-md bg-blue-600/25 hover:bg-blue-600/40 text-sky-100 border border-sky-400/40 cursor-pointer"
          >
            <RefreshCw className={`w-3 h-3 ${s.syncing ? "animate-spin" : ""}`} /> Sync
          </button>
        </div>
      </div>

      {/* Tier 1: Symbol Telemetry & Timeframe Strip */}
      <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-1.5 border-b border-sky-400/[0.08]">
        <div className="flex items-center gap-2 flex-wrap min-w-0">
          <div className="flex items-center gap-1.5 px-2 py-1 rounded-lg bg-[#0f172a] border border-sky-400/[0.16]">
            <div className="flex flex-col leading-none">
              <span className="text-[9px] font-semibold uppercase tracking-wider text-[#64789c]">
                {ASSET_META[s.sym] ? `${ASSET_META[s.sym].assetClass.toUpperCase()} · ${ASSET_META[s.sym].subClass}` : "Binance Perp"}
              </span>
              <select
                id="symSelect"
                value={SYMBOLS.includes(s.sym) ? s.sym : ""}
                onChange={(e) => { if (e.target.value) switchSymbol(e.target.value); }}
                className="bg-transparent text-[#eef4ff] text-[12px] font-bold focus:outline-none cursor-pointer -ml-0.5 max-w-[175px] truncate"
              >
                {!SYMBOLS.includes(s.sym) && <option value="" className="bg-[#0f172a]">{s.sym}USDT · Custom</option>}
                {ASSET_GROUPS.map((grp) => (
                  <optgroup key={grp.id} label={grp.title} className="bg-[#0b1220] text-[#9db0d1]">
                    {grp.items.map((item) => (
                      <option key={item.sym} value={item.sym} className="bg-[#0f172a] text-[#eef4ff]">
                        {item.sym}USDT · {item.label}
                      </option>
                    ))}
                  </optgroup>
                ))}
              </select>
            </div>
            <div className="h-5 w-px bg-sky-400/[0.14] mx-0.5" />
            <div className="flex items-center bg-[#060913] border border-sky-400/[0.12] rounded-md overflow-hidden">
              <Search className="w-3 h-3 ml-1.5 text-[#64789c]" />
              <input
                id="customSym"
                type="text"
                value={tickerInput}
                onChange={(e) => setTickerInput(e.target.value)}
                onKeyDown={(e) => { if (e.key === "Enter" && tickerInput.trim()) { switchSymbol(tickerInput); setTickerInput(""); } }}
                placeholder="Any Binance..."
                className="w-20 bg-transparent px-1.5 py-0.5 text-[11px] font-semibold text-[#eef4ff] placeholder-[#64789c] focus:outline-none"
              />
              <button
                id="goCustomBtn"
                onClick={() => { if (tickerInput.trim()) { switchSymbol(tickerInput); setTickerInput(""); } }}
                className="px-1.5 py-0.5 bg-sky-500/15 hover:bg-sky-500/30 text-[10.5px] font-semibold text-cyan-200 cursor-pointer"
              >
                Go
              </button>
            </div>
          </div>

          <div className="flex items-center gap-1.5">
            <span id="livePrice" className={`text-[17px] font-extrabold tab-num tracking-tight ${isUp ? "text-[#00e5a8]" : "text-[#ff3b6b]"}`}>
              {s.livePrice != null ? `$${fmtPx(s.livePrice, d?.priceStep)}` : "--"}
            </span>
            <span
              id="headerCandleCountdown"
              title="Time remaining to close current candle"
              className={`text-[10.5px] font-mono font-bold tab-num px-1.5 py-0.5 rounded border ${
                isUp ? "bg-[#00e5a8]/12 text-[#00e5a8] border-[#00e5a8]/30" : "bg-[#ff3b6b]/12 text-[#ff8aa6] border-[#ff3b6b]/30"
              }`}
            >
              {candleCd}
            </span>
            <span id="livePct24" className={`text-[11px] font-bold tab-num px-1.5 py-0.5 rounded ${
              Number(pct24 ?? 0) >= 0 ? "bg-[#00e5a8]/15 text-[#00e5a8]" : "bg-[#ff3b6b]/15 text-[#ff3b6b]"
            }`}>
              {Number.isFinite(pct24) ? `${pct24 >= 0 ? "+" : ""}${Number(pct24).toFixed(2)}%` : "--"}
            </span>
            <span id="wsBadge" className={`inline-flex items-center gap-1 text-[10px] font-bold px-2 py-0.5 rounded-full border ${
              s.wsStatus === "WS LIVE"
                ? "bg-[#00e5a8]/15 text-[#00e5a8] border-[#00e5a8]/35"
                : s.wsStatus === "STALE" || s.wsStatus === "REST ONLY"
                  ? "bg-[#ff3b6b]/15 text-[#ff3b6b] border-[#ff3b6b]/35"
                  : "bg-amber-500/15 text-amber-300 border-amber-500/30"
            }`}>
              <span className="w-1.5 h-1.5 rounded-full bg-current animate-pulse" />
              {s.wsStatus}
            </span>
            {s.syncing && (
              <span id="syncChip" className="text-[10px] font-semibold px-2 py-0.5 rounded-full bg-cyan-500/15 text-cyan-300 border border-cyan-400/30">Sync</span>
            )}
          </div>

          <div className="lg-seg" id="tfGrp">
            {TFS.map((tf) => (
              <button
                key={tf}
                className={`pill-btn ${s.tf === tf ? "active" : ""}`}
                onClick={() => { s.setTf(tf); }}
              >
                {tf}
              </button>
            ))}
          </div>

          <div className="lg-seg" id="chartTypeGrp">
            {(["candles", "footprint", "fp_liq"] as const).map((ct) => (
              <button
                key={ct}
                className={`pill-btn ${s.chartType === ct ? (ct === "candles" ? "active" : "active-violet") : ""}`}
                onClick={() => {
                  s.setChartType(ct);
                  if (ct !== "candles") loadFootprintBars();
                }}
              >
                {ct === "candles" ? "Candles + Liq" : ct === "footprint" ? "Footprint" : "FP + Liq"}
              </button>
            ))}
          </div>

          {s.chartType !== "candles" && (
            <>
              <div className="lg-seg" id="fpClusterModeGrp" title="Footprint Cluster Visualization Mode">
                {([
                  ["bid_ask", "Bid×Ask"],
                  ["delta_profile", "Δ Profile"],
                  ["vol_delta", "Vol+Δ"],
                  ["heat_ladder", "Heat"],
                ] as const).map(([modeKey, lbl]) => (
                  <button
                    key={modeKey}
                    className={`pill-btn ${s.fpClusterMode === modeKey ? "active-violet" : ""}`}
                    onClick={() => s.setFpClusterMode(modeKey)}
                  >
                    {lbl}
                  </button>
                ))}
              </div>

              <div className="lg-seg" id="fpTickMultGrp" title="Footprint Tick Aggregation Multiplier">
                {([
                  [0, "Auto"],
                  [0.5, "0.5×"],
                  [1, "1×"],
                  [2, "2×"],
                  [5, "5×"],
                  [10, "10×"],
                ] as const).map(([multVal, lbl]) => (
                  <button
                    key={multVal}
                    className={`pill-btn ${s.fpTickMult === multVal ? "active" : ""}`}
                    onClick={() => {
                      s.setFpTickMult(multVal);
                      setTimeout(() => loadFootprintBars(), 0);
                    }}
                  >
                    {lbl}
                  </button>
                ))}
              </div>
            </>
          )}
        </div>

        {/* Derivatives & Live Microstructure Strip */}
        <div className="hidden xl:flex items-center gap-4 px-2 tab-num text-[11px]">
          <div className="flex flex-col leading-tight">
            <span className="text-[9.5px] text-[#64789c]">24h Volume</span>
            <b id="topVol24" className="text-[#eef4ff]">{s.liveStats?.vol24hUsd ? fmtUsd(s.liveStats.vol24hUsd) : "--"}</b>
          </div>
          <div className="flex flex-col leading-tight">
            <span className="text-[9.5px] text-[#64789c]">Open Interest</span>
            <b id="topOi" className="text-[#eef4ff]">{s.liveStats?.liveOiUsd ? fmtUsd(s.liveStats.liveOiUsd) : "--"}</b>
          </div>
          <div className="flex flex-col leading-tight">
            <span className="text-[9.5px] text-[#64789c]">Spread / Skew</span>
            <b className={Number(s.domSnapshot?.imbalancePct ?? 0) >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}>
              {s.domSnapshot ? `${s.domSnapshot.spreadBps} bps · ${s.domSnapshot.imbalancePct >= 0 ? "+" : ""}${s.domSnapshot.imbalancePct}%` : "--"}
            </b>
          </div>
          <div className="flex flex-col leading-tight">
            <span className="text-[9.5px] text-[#64789c]">Funding / Reset</span>
            <b id="topFund">
              {fRate != null ? (
                <>
                  <span className={fRate >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}>{fRate >= 0 ? "+" : ""}{Number(fRate).toFixed(4)}%</span>
                  <span className="text-[#64789c] ml-1">{countdown}</span>
                </>
              ) : "--"}
            </b>
          </div>
          <div className="flex flex-col leading-tight">
            <span className="text-[9.5px] text-[#64789c]">Live Δ</span>
            <b id="topLiveDelta" className={s.liveDelta >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}>
              {s.liveDelta >= 0 ? "+" : ""}{fmtQtyCompact(s.liveDelta)}
            </b>
          </div>
        </div>
      </div>

      {/* Tier 2: Heatmap Controls + DeepCharts Overlay Toggles */}
      <div className="flex flex-wrap items-center justify-between gap-1.5 px-3 py-1 bg-[#080d19]">
        <div className="flex flex-wrap items-center gap-1.5">
          <div className="lg-seg" id="winGrp">
            {WINS.map(([w, lbl]) => (
              <button
                key={w}
                className={`pill-btn ${s.win === w ? "active" : ""}`}
                onClick={() => { s.setWin(w); }}
              >
                {lbl}
              </button>
            ))}
          </div>

          <div className="lg-seg" id="modGrp">
            {[1, 2, 3].map((m) => (
              <button key={m} className={`pill-btn ${s.model === m ? "active" : ""}`} onClick={() => { s.setModel(m); }}>
                M{m}
              </button>
            ))}
          </div>

          <div className="lg-seg" id="modeGrp">
            <button className={`pill-btn ${s.mode === "coin" ? "active" : ""}`} onClick={() => { s.setMode("coin"); }}>Coin (All)</button>
            <button className={`pill-btn ${s.mode === "pair" ? "active" : ""}`} onClick={() => { s.setMode("pair"); }}>Pair</button>
          </div>

          {s.chartType !== "candles" && (
            <div className="lg-seg" id="fpAnalyticsGrp">
              <button
                className={`pill-btn ${s.fpShowVa ? "active" : ""}`}
                onClick={() => s.toggleFlag("fpShowVa")}
                title="Toggle 70% Value Area [VAL–VAH] Bracket"
              >
                70% VA
              </button>
              <button
                className={`pill-btn ${s.fpShowImb ? "active-violet" : ""}`}
                onClick={() => s.toggleFlag("fpShowImb")}
                title="Toggle 300% Diagonal & Stacked Imbalance Highlights"
              >
                300% Imb
              </button>
              <button
                className={`pill-btn ${s.fpShowFooterStats ? "active" : ""}`}
                onClick={() => s.toggleFlag("fpShowFooterStats")}
                title="Toggle Synchronized Footprint Footer Statistics Matrix"
              >
                FP Matrix
              </button>
            </div>
          )}

          <div className="lg-seg" id="lensGrp">
            {(["both", "walls", "heat", "bands"] as const).map((ln) => (
              <button key={ln} className={`pill-btn ${s.lens === ln ? "active" : ""}`} onClick={() => s.setLens(ln)}>
                {ln === "both" ? "Walls+Heat" : ln === "walls" ? "Walls" : ln === "heat" ? "Heat" : "Bands"}
              </button>
            ))}
          </div>

          <div className="lg-seg" id="sensGrp">
            {(["low", "med", "high"] as const).map((sn) => (
              <button key={sn} className={`pill-btn ${s.sensitivity === sn ? "active" : ""}`} onClick={() => s.setSens(sn)}>
                {sn.charAt(0).toUpperCase() + sn.slice(1)}
              </button>
            ))}
          </div>

          <button
            id="heatPaletteBtn"
            onClick={() => {
              const nextPal = s.heatPalette === "deepcharts" ? "neon" : s.heatPalette === "neon" ? "classic" : "deepcharts";
              s.setHeatPalette(nextPal);
            }}
            className={`pill-btn border inline-flex items-center gap-1 ${
              s.heatPalette === "neon"
                ? "border-[#512FEB]/70 bg-[#512FEB]/25 text-[#f0e9ff]"
                : "border-sky-400/20 bg-sky-500/10 text-cyan-200"
            }`}
            title="Switch Chart & Heatmap Theme (DC Blue / DeepCharts Neon #000 / Classic)"
          >
            <Flame className={`w-3 h-3 ${s.heatPalette === "neon" ? "text-[#00ff66]" : "text-amber-300"}`} />
            {s.heatPalette === "deepcharts" ? "DC Blue" : s.heatPalette === "neon" ? "DC Neon" : "Classic"}
          </button>
        </div>

        <div className="flex items-center gap-1 flex-wrap">
          <button id="emaBtn" className={`pill-btn border border-sky-400/[0.12] ${s.showEmaRibbon ? "active" : ""}`} onClick={() => s.toggleFlag("showEmaRibbon")}>EMA: {s.showEmaRibbon ? "ON" : "OFF"}</button>
          <button id="vwapBtn" className={`pill-btn border border-sky-400/[0.12] ${s.showVwap ? "active" : ""}`} onClick={() => s.toggleFlag("showVwap")}>VWAP: {s.showVwap ? "ON" : "OFF"}</button>
          <button id="gexBtn" className={`pill-btn border border-sky-400/[0.12] ${s.showGex ? "active-violet" : ""}`} onClick={() => s.toggleFlag("showGex")}>GEX: {s.showGex ? "ON" : "OFF"}</button>
          <button id="lvlBtn" className={`pill-btn border border-sky-400/[0.12] ${s.showKeyLevels ? "active" : ""}`} onClick={() => s.toggleFlag("showKeyLevels")}>Levels: {s.showKeyLevels ? "ON" : "OFF"}</button>
          <button id="profBtn" className={`pill-btn border border-sky-400/[0.12] ${s.showProfile ? "active" : ""}`} onClick={() => s.toggleFlag("showProfile")}>Profile: {s.showProfile ? "ON" : "OFF"}</button>
          <button id="sigBtn" className={`pill-btn border border-sky-400/[0.12] ${s.showSignals ? "active" : ""}`} onClick={() => s.toggleFlag("showSignals")}>Signals: {s.showSignals ? "ON" : "OFF"}</button>
          <button id="iceBtn" className={`pill-btn border border-sky-400/[0.12] ${s.showIcebergs ? "active-violet" : ""}`} onClick={() => s.toggleFlag("showIcebergs")}>Icebergs: {s.showIcebergs ? "ON" : "OFF"}</button>
          <button id="whalesBtn" className={`pill-btn border border-sky-400/[0.12] ${s.showWhaleOrders ? "active" : ""}`} onClick={() => s.toggleFlag("showWhaleOrders")}>Whales: {s.showWhaleOrders ? "ON" : "OFF"}</button>
          <button
            id="sweepTimerBtn"
            className={`pill-btn border border-amber-400/25 ${s.showSweepTimers ? "active" : ""}`}
            onClick={() => s.toggleFlag("showSweepTimers")}
            title="Toggle Predicted Heatmap Sweep Zones & Live Reverse Countdown Timers (T)"
          >
            Sweep ⏱: {s.showSweepTimers ? "ON" : "OFF"}
          </button>
          <button
            id="subBtn"
            className={`pill-btn border border-sky-400/[0.12] ${s.subMode !== "off" ? "active" : ""}`}
            onClick={() => {
              const order: ("all" | "liqs" | "wt" | "oicvd" | "off")[] = ["all", "liqs", "wt", "oicvd", "off"];
              s.setSubMode(order[(order.indexOf(s.subMode) + 1) % order.length]);
              requestAnimationFrame(() => chartCtrl.current?.resize());
            }}
          >
            Sub: {s.subMode.toUpperCase()}
          </button>
          <button id="fpDrawerBtn" className={`pill-btn border border-sky-400/[0.12] ${s.showFpDrawer ? "active" : ""}`} onClick={() => { s.toggleFlag("showFpDrawer"); requestAnimationFrame(() => chartCtrl.current?.resize()); }}>
            <Layers className="w-3 h-3 inline mr-1" />Dock
          </button>
          {s.replayBarIdx >= 0 && (
            <button id="replayBtn" onClick={() => useTerminalStore.setState({ replayBarIdx: -1 })} className="px-2 py-0.5 text-[11px] font-bold rounded bg-blue-600 text-white cursor-pointer">
              LIVE Snapshot
            </button>
          )}
        </div>
      </div>

      {/* KPI Telemetry Ribbon */}
      {!s.zenMode && (
        <section id="kpiRibbon" className="flex flex-wrap items-center gap-x-4 gap-y-1 px-3 py-1 bg-[#060913] border-t border-sky-400/[0.08] text-[11px] tab-num">
          <div className="flex items-center gap-1.5"><span className="w-1.5 h-1.5 rounded-full bg-[#ff3b6b]" /><span className="text-[#64789c]">Longs:</span><b className="text-rose-300">{ov ? fmtUsd(ov.longs) : "--"}</b><span className="text-[10px] text-[#64789c]">{bs ? `(${bs.by_side.long.active})` : ""}</span></div>
          <div className="flex items-center gap-1.5"><span className="w-1.5 h-1.5 rounded-full bg-[#00e5a8]" /><span className="text-[#64789c]">Shorts:</span><b className="text-[#00e5a8]">{ov ? fmtUsd(ov.shorts) : "--"}</b><span className="text-[10px] text-[#64789c]">{bs ? `(${bs.by_side.short.active})` : ""}</span></div>
          <div className="flex items-center gap-1.5"><span className="w-1.5 h-1.5 rounded-full bg-amber-300" /><span className="text-[#64789c]">Max:</span><b className="text-amber-300">{ov ? fmtUsd(ov.largestLevel) : "--"}</b><span className="text-[10px] text-[#64789c]">{d ? `(${d.rows}r)` : ""}</span></div>
          <div className="flex items-center gap-1.5"><span className="text-[#64789c]">Vol:</span><b className="text-[#eef4ff]">{vol ? `${vol.sigma_bar_pct}%` : "--"}</b></div>
          <div className="flex items-center gap-1.5"><span className="text-[#64789c]">Walls:</span><b className="text-sky-300">{bs ? bs.total_walls : "--"}</b><span className="text-[10px] text-[#64789c]">{bs ? `(${bs.hit_rate_pct}% hit)` : ""}</span></div>
          <div className="flex items-center gap-1.5"><span className="text-[#64789c]">Rev:</span><b className="text-[#00e5a8]">{bs ? `${bs.reversal_rate_pct}%` : "--"}</b></div>
          <div className="flex items-center gap-1.5"><span className="text-[#64789c]">Cas:</span><b className="text-[#ff3b6b]">{bs ? `${bs.cascade_rate_pct}%` : "--"}</b></div>
          <div className="flex items-center gap-1.5 ml-auto">
            <Activity className="w-3 h-3 text-cyan-300" />
            <span className="text-[#64789c]">Signals:</span>
            <b className="text-cyan-300">{finCount !== undefined ? `${finCount} FIN` : bs ? `${bs.median_hours_to_hit}h` : "--"}</b>
            <span className="text-[10px] text-[#64789c]">
              {finWin != null && d ? `(${finWin}% W12 · OI ${d.oiCoveragePct}%)` : d ? `(OI ${d.oiCoveragePct}%)` : ""}
            </span>
          </div>
        </section>
      )}
    </div>
  );
};

import React from "react";
import {
  Activity,
  BarChart2,
  CandlestickChart,
  Crosshair,
  Grid3X3,
  Layers,
  Maximize,
  Radar,
  Snowflake,
  Trash2,
  Zap,
} from "lucide-react";
import { ChartController } from "../charts/LegendChartEngine";
import { loadFootprintBars } from "../services/wsManager";
import { useShallow } from "zustand/react/shallow";
import { useTerminalStore } from "../store/terminalStore";

interface Props {
  chartCtrl: React.MutableRefObject<ChartController | null>;
}

export const LeftToolRail = React.memo(function LeftToolRail(props: Props) {
  const { chartCtrl } = props;
  const s = useTerminalStore(useShallow((state) => ({
    chartType: state.chartType,
    showKeyLevels: state.showKeyLevels,
    showProfile: state.showProfile,
    showSignals: state.showSignals,
    showIcebergs: state.showIcebergs,
    showWhaleOrders: state.showWhaleOrders,
    subMode: state.subMode,
    drawerOpen: state.drawerOpen,
    studioTab: state.studioTab,
    setChartType: state.setChartType,
    toggleFlag: state.toggleFlag,
    setSubMode: state.setSubMode,
    setDrawer: state.setDrawer,
    clearLevelHighlights: state.clearLevelHighlights,
  })));

  return (
    <nav
      id="leftToolRail"
      className="chart-tool-rail"
      aria-label="Chart tools"
    >
      <button
        id="railCandlesBtn"
        aria-pressed={s.chartType === "candles"}
        className={`rail-btn ${s.chartType === "candles" ? "active" : ""}`}
        title="Candles + Liq / Heatmap View"
        onClick={() => s.setChartType("candles")}
      >
        <CandlestickChart className="w-4 h-4" />
      </button>
      <button
        id="railFpBtn"
        aria-pressed={s.chartType === "footprint" || s.chartType === "fp_liq"}
        className={`rail-btn ${s.chartType === "footprint" || s.chartType === "fp_liq" ? "active" : ""}`}
        title="Footprint Order-Flow Mode (F)"
        onClick={() => {
          const nxt = s.chartType === "footprint" ? "fp_liq" : "footprint";
          s.setChartType(nxt);
          loadFootprintBars();
        }}
      >
        <Grid3X3 className="w-4 h-4" />
      </button>
      <div className="w-5 h-px bg-sky-400/[0.12] my-0.5" />

      <button
        id="railLevelsBtn"
        aria-pressed={s.showKeyLevels}
        className={`rail-btn ${s.showKeyLevels ? "active" : ""}`}
        title="Toggle Max Short / Max Long Key Levels (K)"
        onClick={() => s.toggleFlag("showKeyLevels")}
      >
        <Layers className="w-4 h-4" />
      </button>
      <button
        id="railProfileBtn"
        aria-pressed={s.showProfile}
        className={`rail-btn ${s.showProfile ? "active" : ""}`}
        title="Toggle Right-Axis Liquidation Profile (P)"
        onClick={() => s.toggleFlag("showProfile")}
      >
        <BarChart2 className="w-4 h-4" />
      </button>
      <button
        id="railSignalsBtn"
        aria-pressed={s.showSignals}
        className={`rail-btn ${s.showSignals ? "active" : ""}`}
        title="Toggle Footprint & FIN Signals (S)"
        onClick={() => s.toggleFlag("showSignals")}
      >
        <Zap className="w-4 h-4" />
      </button>
      <button
        className={`rail-btn ${s.showIcebergs ? "active" : ""}`}
        title="Toggle Live Iceberg Overlays (I)"
        onClick={() => s.toggleFlag("showIcebergs")}
      >
        <Snowflake className="w-4 h-4 text-cyan-300" />
      </button>
      <button
        id="railWhalesBtn"
        className={`rail-btn ${s.showWhaleOrders ? "active" : ""}`}
        title="Toggle Live Hyperliquid Whale Order Lines"
        onClick={() => s.toggleFlag("showWhaleOrders")}
      >
        <Radar className="w-4 h-4 text-[#00e5a8]" />
      </button>
      <button
        id="railSubBtn"
        className={`rail-btn ${s.subMode !== "off" ? "active" : ""}`}
        title="Cycle Sub-Panes (Liq / WaveTrend / OI)"
        onClick={() => {
          const order: ("all" | "liqs" | "wt" | "oicvd" | "off")[] = ["all", "liqs", "wt", "oicvd", "off"];
          s.setSubMode(order[(order.indexOf(s.subMode) + 1) % order.length]);
          requestAnimationFrame(() => chartCtrl.current?.resize());
        }}
      >
        <Activity className="w-4 h-4" />
      </button>

      <div className="w-5 h-px bg-sky-400/[0.12] my-0.5" />
      <button
        id="railConfBtn"
        className="rail-btn"
        title="Open Multi-TF Confluence & GEX Matrix"
        onClick={() => s.setDrawer(true, "conf")}
      >
        <Crosshair className="w-4 h-4" />
      </button>
      <button
        id="railQuantBtn"
        className={`rail-btn ${s.drawerOpen && s.studioTab === "quant" ? "active" : ""}`}
        title="Open Institutional Quant Desk & Macro Equations"
        onClick={() => s.setDrawer(true, "quant")}
      >
        <Activity className="w-4 h-4 text-cyan-300" />
      </button>
      <button
        id="railClearHighlightsBtn"
        className="rail-btn"
        title="Clear All Pinned / Hit Highlights"
        onClick={() => s.clearLevelHighlights()}
      >
        <Trash2 className="w-4 h-4" />
      </button>

      <div className="mt-auto flex flex-col gap-1.5">
        <button
          id="railAutoBtn"
          className="rail-btn"
          title="Auto-fit price and time scale"
          onClick={() => chartCtrl.current?.resetAllScales(true)}
        >
          <Maximize className="w-4 h-4" />
        </button>
      </div>
    </nav>
  );
});

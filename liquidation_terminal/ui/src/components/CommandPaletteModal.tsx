import React, { useEffect } from "react";
import { Command } from "cmdk";
import { Layers, Search, Snowflake, Sparkles, TrendingUp, Zap } from "lucide-react";
import { loadAll } from "../services/wsManager";
import { useTerminalStore } from "../store/terminalStore";
import { ASSET_GROUPS } from "../types/terminal";

export const CommandPaletteModal: React.FC = () => {
  const s = useTerminalStore();

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        useTerminalStore.getState().setCommandOpen(!useTerminalStore.getState().commandOpen);
      } else if (e.key === "Escape" && useTerminalStore.getState().commandOpen) {
        useTerminalStore.getState().setCommandOpen(false);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  if (!s.commandOpen) return null;

  const closeAnd = (fn: () => void) => {
    fn();
    s.setCommandOpen(false);
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center pt-[12vh] bg-[#04070f]/75 backdrop-blur-sm"
      onClick={() => s.setCommandOpen(false)}
    >
      <div
        className="w-full max-w-[520px] rounded-2xl bg-[#0f172a]/95 border border-sky-400/30 shadow-[0_24px_64px_rgba(0,0,0,0.75)] overflow-hidden"
        onClick={(e) => e.stopPropagation()}
      >
        <Command label="DeepCharts Command Palette">
          <div className="flex items-center gap-2 px-3.5 py-2.5 border-b border-sky-400/[0.14]">
            <Search className="w-4 h-4 text-cyan-300 shrink-0" />
            <Command.Input
              autoFocus
              placeholder="Search crypto, metals, oil, ETFs, stocks (BTC, XAU, BZ, SPY, NVDA, HYPE)..."
              className="w-full bg-transparent text-[13px] text-[#eef4ff] placeholder-[#64789c] focus:outline-none"
            />
            <kbd className="px-1.5 py-0.5 rounded bg-white/[0.06] text-[10px] font-mono text-[#64789c]">ESC</kbd>
          </div>
          <Command.List className="max-h-[340px] overflow-y-auto p-2 text-[12px] space-y-1">
            <Command.Empty className="py-6 text-center text-[#64789c]">No matching command or ticker.</Command.Empty>

            {ASSET_GROUPS.map((grp) => (
              <Command.Group key={grp.id} heading={grp.title} className="text-[10px] font-bold uppercase tracking-wider text-[#64789c] px-2 py-1">
                {grp.items.map((item) => (
                  <Command.Item
                    key={item.sym}
                    value={`symbol ${item.sym} ${item.sym}USDT ${item.label} ${item.assetClass} ${item.subClass}`}
                    onSelect={() => closeAnd(() => { s.setSym(item.sym); })}
                    className="flex items-center justify-between px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]"
                  >
                    <span className="flex items-center gap-2 font-semibold">
                      <TrendingUp className="w-3.5 h-3.5 text-[#00e5a8]" />
                      <span>{item.sym}USDT</span>
                      <span className="text-[11px] font-normal text-[#9db0d1]">{item.label}</span>
                    </span>
                    <span className="text-[10px] text-cyan-300 font-mono">{item.subClass}</span>
                  </Command.Item>
                ))}
              </Command.Group>
            ))}

            <Command.Group heading="Timeframes & Chart Mode" className="text-[10px] font-bold uppercase tracking-wider text-[#64789c] px-2 py-1">
              {(["5m", "15m", "30m", "1h", "2h", "4h", "1d"] as const).map((tf) => (
                <Command.Item
                  key={tf}
                  value={`timeframe ${tf}`}
                  onSelect={() => closeAnd(() => { s.setTf(tf); })}
                  className="flex items-center justify-between px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]"
                >
                  <span>Timeframe: <b>{tf.toUpperCase()}</b></span>
                  <span className="text-[10px] text-[#9db0d1]">Reload Bar Series</span>
                </Command.Item>
              ))}
              <Command.Item value="chart footprint mode bid ask" onSelect={() => closeAnd(() => { s.setChartType("footprint"); s.setFpClusterMode("bid_ask"); })} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Layers className="w-3.5 h-3.5 text-cyan-300" /> Footprint: Bid × Ask Cluster Ladder
              </Command.Item>
              <Command.Item value="chart footprint delta profile mode" onSelect={() => closeAnd(() => { s.setChartType("footprint"); s.setFpClusterMode("delta_profile"); })} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Layers className="w-3.5 h-3.5 text-[#00e5a8]" /> Footprint: Delta Profile Mode
              </Command.Item>
              <Command.Item value="chart footprint volume delta mode" onSelect={() => closeAnd(() => { s.setChartType("footprint"); s.setFpClusterMode("vol_delta"); })} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Layers className="w-3.5 h-3.5 text-sky-300" /> Footprint: Volume + Delta Mode
              </Command.Item>
              <Command.Item value="chart footprint heat ladder mode" onSelect={() => closeAnd(() => { s.setChartType("footprint"); s.setFpClusterMode("heat_ladder"); })} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Layers className="w-3.5 h-3.5 text-amber-300" /> Footprint: Thermal Heat Ladder Mode
              </Command.Item>
              <Command.Item value="chart candles liq mode" onSelect={() => closeAnd(() => s.setChartType("candles"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Sparkles className="w-3.5 h-3.5 text-sky-300" /> Switch to Candles + Thermal VolBook
              </Command.Item>
            </Command.Group>

            <Command.Group heading="Order-Flow Dock & Analytics" className="text-[10px] font-bold uppercase tracking-wider text-[#64789c] px-2 py-1">
              <Command.Item value="tab live icebergs side" onSelect={() => closeAnd(() => s.setSideTab("ice"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Snowflake className="w-3.5 h-3.5 text-cyan-300" /> Open Live Icebergs Scanner
              </Command.Item>
              <Command.Item value="tab volbook deepdom" onSelect={() => closeAnd(() => s.setSideTab("dom"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Layers className="w-3.5 h-3.5 text-[#00e5a8]" /> Open VolBook DeepDOM Orderbook
              </Command.Item>
              <Command.Item value="tab whales hyperliquid hyperdash" onSelect={() => closeAnd(() => s.setSideTab("whales"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Zap className="w-3.5 h-3.5 text-amber-300" /> Open Live Hyperliquid / Hyperdash Whale Orders
              </Command.Item>
              <Command.Item value="tab sweep radar reverse countdown timer liquidation predictor" onSelect={() => closeAnd(() => s.setSideTab("sweep"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Zap className="w-3.5 h-3.5 text-amber-300" /> Open Multi-Asset Sweep Predictor &amp; Reverse Timers
              </Command.Item>
              <Command.Item value="toggle sweep zone reverse countdown timers overlay" onSelect={() => closeAnd(() => s.toggleFlag("showSweepTimers"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Sparkles className="w-3.5 h-3.5 text-cyan-300" /> Toggle Heatmap Sweep Zone Reverse Timers [T]
              </Command.Item>
              <Command.Item value="drawer gex options confluence" onSelect={() => closeAnd(() => s.setDrawer(true, "conf"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Sparkles className="w-3.5 h-3.5 text-fuchsia-300" /> Open Multi-TF Confluence &amp; GEX Matrix
              </Command.Item>
            </Command.Group>
          </Command.List>
        </Command>
      </div>
    </div>
  );
};

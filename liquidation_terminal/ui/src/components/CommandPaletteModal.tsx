import React, { useEffect, useState } from "react";
import { Command } from "cmdk";
import { Layers, Search, Snowflake, Sparkles, TrendingUp, Zap } from "lucide-react";
import { loadFootprintBars } from "../services/wsManager";
import { useTerminalStore } from "../store/terminalStore";
import { ASSET_GROUPS, ASSET_META, normalizeSym } from "../types/terminal";

export const CommandPaletteModal: React.FC<{ onShowFlow: () => void }> = ({ onShowFlow }) => {
  const open = useTerminalStore((s) => s.commandOpen);
  const s = useTerminalStore.getState();
  const [query, setQuery] = useState("");
  const customSymbol = normalizeSym(query);
  const showCustom = /^[A-Z0-9]{1,15}$/.test(customSymbol) && !ASSET_META[customSymbol];
  const setOpen = (next: boolean) => {
    if (!next) setQuery("");
    s.setCommandOpen(next);
  };

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        const st = useTerminalStore.getState();
        if (st.commandOpen) setQuery("");
        st.setCommandOpen(!st.commandOpen);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const closeAnd = (fn: () => void) => {
    fn();
    setOpen(false);
  };
  const openFlow = (tab: Parameters<typeof s.setSideTab>[0]) => {
    s.setSideTab(tab);
    onShowFlow();
  };
  const openAnalytics = (tab: Parameters<typeof s.setDrawer>[1]) => {
    if (useTerminalStore.getState().zenMode) s.toggleFlag("zenMode");
    s.setDrawer(true, tab);
  };
  const setFootprint = (mode: Parameters<typeof s.setFpClusterMode>[0]) => {
    s.setChartType("footprint");
    s.setFpClusterMode(mode);
    void loadFootprintBars();
  };

  return (
        <Command.Dialog open={open} onOpenChange={setOpen} label="Search markets and commands" vimBindings={false}
          overlayClassName="command-overlay" contentClassName="command-dialog">
          <div className="flex items-center gap-2 px-3.5 py-2.5 border-b border-sky-400/[0.14]">
            <Search className="w-4 h-4 text-cyan-300 shrink-0" />
            <Command.Input
              value={query}
              onValueChange={setQuery}
              placeholder="Find a market or command…"
              className="w-full bg-transparent text-[13px] text-[#eef4ff] placeholder-[#64789c] focus:outline-none"
            />
            <kbd className="px-1.5 py-0.5 rounded bg-white/[0.06] text-[10px] font-mono text-[#64789c]">ESC</kbd>
          </div>
          <Command.List className="max-h-[340px] overflow-y-auto p-2 text-[12px] space-y-1">
            {!showCustom && <Command.Empty className="py-6 text-center text-[#64789c]">No matching command or ticker.</Command.Empty>}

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
                      <span>{item.assetClass === "forex" ? item.sym : `${item.sym}USDT`}</span>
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
              <Command.Item value="chart footprint mode bid ask" onSelect={() => closeAnd(() => setFootprint("bid_ask"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Layers className="w-3.5 h-3.5 text-cyan-300" /> Footprint: Bid × Ask Cluster Ladder
              </Command.Item>
              <Command.Item value="chart footprint delta profile mode" onSelect={() => closeAnd(() => setFootprint("delta_profile"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Layers className="w-3.5 h-3.5 text-[#00e5a8]" /> Footprint: Delta Profile Mode
              </Command.Item>
              <Command.Item value="chart footprint volume delta mode" onSelect={() => closeAnd(() => setFootprint("vol_delta"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Layers className="w-3.5 h-3.5 text-sky-300" /> Footprint: Volume + Delta Mode
              </Command.Item>
              <Command.Item value="chart footprint heat ladder mode" onSelect={() => closeAnd(() => setFootprint("heat_ladder"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Layers className="w-3.5 h-3.5 text-amber-300" /> Footprint: Thermal Heat Ladder Mode
              </Command.Item>
              <Command.Item value="chart candles liq mode" onSelect={() => closeAnd(() => s.setChartType("candles"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Sparkles className="w-3.5 h-3.5 text-sky-300" /> Switch to Candles + Thermal VolBook
              </Command.Item>
            </Command.Group>

            <Command.Group heading="Order-Flow Dock & Analytics" className="text-[10px] font-bold uppercase tracking-wider text-[#64789c] px-2 py-1">
              <Command.Item value="tab live icebergs side" onSelect={() => closeAnd(() => openFlow("ice"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Snowflake className="w-3.5 h-3.5 text-cyan-300" /> Open Live Icebergs Scanner
              </Command.Item>
              <Command.Item value="tab volbook deepdom" onSelect={() => closeAnd(() => openFlow("dom"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Layers className="w-3.5 h-3.5 text-[#00e5a8]" /> Open VolBook DeepDOM Orderbook
              </Command.Item>
              <Command.Item value="tab whales hyperliquid hyperdash" onSelect={() => closeAnd(() => openFlow("whales"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Zap className="w-3.5 h-3.5 text-amber-300" /> Open Live Hyperliquid / Hyperdash Whale Orders
              </Command.Item>
              <Command.Item value="tab stops liquidations ladder domino hyperdash" onSelect={() => closeAnd(() => openFlow("stops"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Layers className="w-3.5 h-3.5 text-sky-300" /> Open Stops &amp; Liquidation Ladder (Domino View)
              </Command.Item>
              <Command.Item value="tab sweep radar reverse countdown timer liquidation predictor" onSelect={() => closeAnd(() => openFlow("sweep"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Zap className="w-3.5 h-3.5 text-amber-300" /> Open Multi-Asset Sweep Predictor &amp; Reverse Timers
              </Command.Item>
              <Command.Item value="toggle sweep zone reverse countdown timers overlay" onSelect={() => closeAnd(() => s.toggleFlag("showSweepTimers"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Sparkles className="w-3.5 h-3.5 text-cyan-300" /> Toggle Heatmap Sweep Zone Reverse Timers [T]
              </Command.Item>
              <Command.Item value="drawer gex options confluence" onSelect={() => closeAnd(() => openAnalytics("conf"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Sparkles className="w-3.5 h-3.5 text-fuchsia-300" /> Open Multi-TF Confluence &amp; GEX Matrix
              </Command.Item>
              <Command.Item value="drawer quant desk statistical models hurst garch kelly cvar fx macro" onSelect={() => closeAnd(() => openAnalytics("quant"))} className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
                <Zap className="w-3.5 h-3.5 text-cyan-300" /> Open Institutional Quant Desk &amp; Equations
              </Command.Item>
            </Command.Group>
            {showCustom && <Command.Item forceMount value={`custom market ${customSymbol}`} onSelect={() => closeAnd(() => s.setSym(customSymbol))}
              className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg cursor-pointer text-[#eef4ff]">
              <Search size={14} aria-hidden="true" /> Open custom market <b>{customSymbol}</b>
            </Command.Item>}
          </Command.List>
        </Command.Dialog>
  );
};

import React from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import { playBigLiqChime } from "./services/audioAlerts";
import { ingestRealtimeIcebergTrade, loadAll } from "./services/wsManager";
import { useTerminalStore } from "./store/terminalStore";

declare global {
  interface Window {
    selectConfluenceZone: (price: number, side: string, tfsStr: string, combinedUsd: number) => void;
    selectTierTimeframe: (tf: string) => void;
    selectTierLevel: (tf: string, side: string, price: number, peakUsd: number) => void;
    evaluateLevelHits: (hi: number, lo: number, close: number, hitTs: number) => void;
    clearLevelHighlights: () => void;
    playBigLiqChime: typeof playBigLiqChime;
    addLiqTapeEvents: (items: any[], isRealtimeWs?: boolean, forcePrintText?: string | null) => void;
    ingestRealtimeIcebergTrade: typeof ingestRealtimeIcebergTrade;
    switchSideTab: (tab: "liq" | "ice" | "dom" | "whales") => void;
    expandHistory: (win: string) => void;
  }
}

window.selectConfluenceZone = (price, side, tfsStr, combinedUsd) => {
  const key = `${side}:${Math.round(price * 10000)}`;
  const tfs = String(tfsStr || "").split("+").filter(Boolean);
  useTerminalStore.getState().pinLevel(
    key,
    price,
    side,
    `STACKED ${side.toUpperCase()} (${tfsStr})`,
    combinedUsd,
    tfs,
  );
};

window.selectTierTimeframe = (tf) => {
  const s = useTerminalStore.getState();
  const next = s.activeTierTf === tf ? null : tf;
  const highlights: any[] = [];
  if (next && s.conf?.timeframes?.[next]) {
    const info = s.conf.timeframes[next];
    for (const w of info.topShorts || []) {
      highlights.push({ key: `${next}:short:${w.price}`, price: w.price, side: "short", label: `${next.toUpperCase()} S`, usd: w.peak_usd, tfs: [next] });
    }
    for (const w of info.topLongs || []) {
      highlights.push({ key: `${next}:long:${w.price}`, price: w.price, side: "long", label: `${next.toUpperCase()} L`, usd: w.peak_usd, tfs: [next] });
    }
  }
  useTerminalStore.setState({
    activeTierTf: next,
    selectedConfKey: null,
    highlightedLevels: highlights,
  });
};

window.selectTierLevel = (tf, side, price, peakUsd) => {
  const key = `tier:${tf}:${side}:${Math.round(price * 10000)}`;
  useTerminalStore.getState().pinLevel(key, price, side, `${tf.toUpperCase()} ${side.toUpperCase()} TIER`, peakUsd, [tf]);
};

window.evaluateLevelHits = (hi, lo, close, hitTs) => {
  useTerminalStore.getState().evaluateLevelHits(hi, lo, close, hitTs);
};

window.clearLevelHighlights = () => {
  useTerminalStore.getState().clearLevelHighlights();
};

window.playBigLiqChime = playBigLiqChime;

window.addLiqTapeEvents = (items, isRealtimeWs = false, forcePrintText = null) => {
  useTerminalStore.getState().addLiqTapeEvents(items, isRealtimeWs, forcePrintText);
};

window.ingestRealtimeIcebergTrade = ingestRealtimeIcebergTrade;

window.switchSideTab = (tab) => {
  useTerminalStore.getState().setSideTab(tab);
};

window.expandHistory = (win) => {
  useTerminalStore.getState().setWin(win);
  loadAll(true);
};

const mountNode = document.getElementById("root");
if (mountNode) {
  createRoot(mountNode).render(<App />);
}

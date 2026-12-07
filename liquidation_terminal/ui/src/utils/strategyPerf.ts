// Shared strategy-family keys so the Strategy Lab mute toggles drive both the
// signal-panel card filtering and the performance grouping from one key space.

const FAMILY_LABELS: Record<string, string> = {
  WT_LIQ_TREND_CONT: "ML 4H WT Liq Trend",
  WT_LIQ_1H_CONT: "ML 1H WT Liq Cont",
  TREND_LIQ_15M: "15M Liq BOS",
  TREND_LIQ_1H: "1H Liq BOS",
  TREND_SQZ_15M: "15M Squeeze BOS",
  TREND_PB_15M: "15M Pullback BOS",
  LQR_RECLAIM_15M: "15M Reclaim",
  COUNTER_1H: "1H Counter",
  OFB_DON48_1H: "1H Donchian OFB",
  KISS_1H: "1H KISS (retired)",
  KISS_15M: "15M KISS (retired)",
  MANUAL_PAPER: "Manual paper",
  BASKET: "Sleeve baskets",
};

export function strategyFamilyKey(setupType: string): string {
  const up = String(setupType || "").trim().toUpperCase();
  if (!up) return "UNKNOWN";
  const sleeve = up.match(/^S\d+/);
  if (sleeve) return sleeve[0];
  if (up.startsWith("BASKET_")) return "BASKET";
  return up;
}

export function strategyFamilyLabel(key: string): string {
  if (FAMILY_LABELS[key]) return FAMILY_LABELS[key];
  if (/^S\d+$/.test(key)) return `Sleeve ${key}`;
  return key.replace(/_/g, " ");
}

export function readStrategyNotes(): Record<string, string> {
  try {
    const raw = JSON.parse(localStorage.getItem("strategyNotes.v1") || "{}");
    if (raw && typeof raw === "object" && !Array.isArray(raw)) {
      const out: Record<string, string> = {};
      for (const [k, v] of Object.entries(raw)) if (typeof v === "string") out[k] = v;
      return out;
    }
  } catch {}
  return {};
}

export function writeStrategyNote(key: string, note: string): void {
  try {
    const cur = readStrategyNotes();
    if (note.trim()) cur[key] = note;
    else delete cur[key];
    localStorage.setItem("strategyNotes.v1", JSON.stringify(cur));
  } catch {}
}

export const LAYOUT_ENUMS: Record<string, ReadonlySet<string | number>> = {
  tf: new Set(["5m", "15m", "30m", "1h", "2h", "4h", "12h", "1d"]),
  win: new Set(["12h", "24h", "1d", "3d", "5d", "7d", "14d", "30d", "90d", "180d", "ytd", "1y", "2y", "all"]),
  model: new Set([1, 2, 3]),
  mode: new Set(["coin", "pair"]),
  lens: new Set(["both", "walls", "heat", "bands"]),
  sensitivity: new Set(["low", "med", "high"]),
  heatPalette: new Set(["legend", "deepcharts", "neon", "classic"]),
  chartTheme: new Set(["obsidian", "legend", "emerald"]),
  chartLabels: new Set(["compact", "detailed"]),
  chartType: new Set(["candles", "footprint", "fp_liq", "bookmap"]),
  fpClusterMode: new Set(["bid_ask", "delta_profile", "vol_delta", "heat_ladder", "vol_profile"]),
  fpTickMult: new Set([0, 0.5, 1, 2, 5, 10]),
  subMode: new Set(["all", "liqs", "wt", "oicvd", "off"]),
  bubbleScaleMode: new Set(["sqrt", "linear", "log"]),
};

export function sanitizeLayoutSnapshot<T extends Record<string, any> = Record<string, any>>(raw: unknown): Partial<T> {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return {};
  return raw as Partial<T>;
}

export function resolveLayoutDefault<T, S extends Record<string, any> = Record<string, any>>(
  def: T,
  key: keyof S & string,
  saved: Partial<S>,
): T {
  const v = saved[key];
  if (v === undefined || v === null) return def;
  if (typeof v !== typeof def) return def;
  if (typeof v === "number" && !Number.isFinite(v)) return def;
  if (key === "sym") {
    return typeof v === "string" && /^[A-Za-z0-9]{1,15}$/.test(v) ? (v.toUpperCase() as unknown as T) : def;
  }
  const allowed = LAYOUT_ENUMS[key];
  if (allowed && !allowed.has(v as string | number)) return def;
  return v as T;
}

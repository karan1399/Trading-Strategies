export interface WallRow {
  side: "short" | "long";
  tier: string;
  price: number;
  peak_usd: number;
  start_ts: number;
  end_ts: number;
  hit_ts: number | null;
  c0: number;
  hit_bar: number | null;
  start_utc: string;
  hit_utc: string | null;
  bars: number;
  time_to_hit_h: number;
  status: "ACTIVE" | "SWEPT";
  reaction: string;
  bounce_pct: number;
  cascade_pct: number;
  overshoot_pct: number;
  dist_pct: number;
  norm: number;
  is_major: boolean;
}

export interface LadderRow {
  price: number;
  bid: number;
  ask: number;
  delta: number;
  total: number;
}

export interface LadderPreview {
  rowCount: number;
  pocPrice: number | null;
  topRows: LadderRow[];
  botRows: LadderRow[];
}

export type FpClusterMode = "bid_ask" | "delta_profile" | "vol_delta" | "heat_ladder";
export type FpTickMult = 0 | 0.5 | 1 | 2 | 5 | 10;

export interface FpBarEntry {
  poc: number;
  vah?: number;
  val?: number;
  delta: number;
  deltaPct?: number;
  minDelta?: number;
  maxDelta?: number;
  cumDelta?: number;
  vol: number;
  zeroTop: boolean;
  zeroBot: boolean;
  unfinishedTop?: boolean;
  unfinishedBot?: boolean;
  buyImbPrices?: number[];
  sellImbPrices?: number[];
  stackedBuy?: [number, number, number][];
  stackedSell?: [number, number, number][];
  rows: [number, number, number][];
}

export interface FpSignal {
  i: number;
  t: "fin" | "trap" | "abs" | "exh" | "div" | "sdiv";
  typeName: string;
  short: string;
  side: "buy" | "sell";
  ts: number;
  utc: string;
  price: number;
  close: number;
  deltaPct: number;
  title: string;
  detail: string;
  printStr?: string;
  zeroSide?: "bid" | "ask";
  ema233Aligned?: boolean;
  wallMatch?: { price: number; peakUsd: number; side: string } | null;
  ladder?: LadderPreview | null;
  fwd4Pct: number | null;
  fwd12Pct: number | null;
  fav12Pct: number | null;
  adv12Pct: number | null;
  prevTs?: number;
  prevPrice?: number;
}

export interface SignalStudyMetric {
  type: string;
  name: string;
  short: string;
  desc: string;
  count: number;
  buyCount: number;
  sellCount: number;
  win4Pct: number | null;
  win12Pct: number | null;
  avgRet4Pct: number | null;
  avgRet12Pct: number | null;
  avgFavPct: number | null;
  avgAdvPct: number | null;
  wallAligned: number;
}

export interface LiqTapeEvent {
  t: number;
  sym: string;
  venue: string;
  side: "long" | "short";
  price: number;
  qty: number;
  usd: number;
  isBig?: boolean;
}

export interface IcebergOrderEvent {
  id: string;
  sym: string;
  venue: string;
  side: "buy" | "sell";
  price: number;
  bucketPrice: number;
  totalUsd: number;
  totalQty: number;
  fills: number;
  avgClipUsd: number;
  maxClipUsd: number;
  cv: number;
  depthUsd: number;
  hiddenMult: number;
  kind: "RELOAD" | "SPLIT" | "ABSORB" | string;
  score: number;
  status: "ACTIVE" | "FILLED" | string;
  firstTs: number;
  lastTs: number;
  durationSec: number;
}

export interface WhalePositionRow {
  coin: string;
  sym: string;
  side: "long" | "short";
  size: number;
  usd: number;
  entryPx: number;
  liqPx: number | null;
  upnlUsd: number;
  leverage: number | null;
}

export interface WhaleOrderRow {
  id: string;
  address: string;
  shortAddress: string;
  displayName: string;
  hasName: boolean;
  nameSource: "hyperliquid_leaderboard" | "wallet" | "custom" | "verified_seed" | string;
  hyperdashUrl: string;
  accountValueUsd: number;
  dayVlmUsd: number;
  allTimePnlUsd: number;
  roiAllTimePct?: number;
  marginUsedPct?: number;
  effLeverage?: number;
  winPosPct?: number | null;
  isSmartMoney?: boolean;
  tierTag?: "APEX" | "PRO" | "SMART" | "WHALE" | "DEGEN" | "TRADER" | string;
  coin: string;
  sym: string;
  side: "buy" | "sell";
  price: number;
  sz: number;
  origSz: number;
  usd: number;
  orderType: string;
  isTrigger: boolean;
  triggerPx: number | null;
  reduceOnly: boolean;
  isPositionTpsl: boolean;
  isTwoSided: boolean;
  styleTag: "DIR" | "MM" | "TPSL" | string;
  distPct: number | null;
  timestamp: number;
  posSide: "long" | "short" | null;
  posUsd: number | null;
  posEntryPx: number | null;
  posLiqPx: number | null;
  posUpnlUsd: number | null;
}

export interface WhaleWalletSummary {
  address: string;
  shortAddress: string;
  displayName: string;
  hasName: boolean;
  nameSource: string;
  hyperdashUrl: string;
  accountValueUsd: number;
  dayVlmUsd: number;
  allTimePnlUsd: number;
  roiAllTimePct?: number;
  marginUsedPct?: number;
  effLeverage?: number;
  winPosCount?: number;
  openPosCount?: number;
  winPosPct?: number | null;
  totalUpnlUsd?: number;
  isSmartMoney?: boolean;
  tierTag?: string;
  orderCount: number;
  buyOrdersUsd: number;
  sellOrdersUsd: number;
  positions: WhalePositionRow[];
}

export interface WhalesPayload {
  ok: boolean;
  sym: string;
  hlCoin: string;
  dex: "main" | "xyz" | string;
  scope: "sym" | "all";
  midPrice: number | null;
  trackedWallets: number;
  namedWallets: number;
  smartWallets?: number;
  activeWalletsWithOrders: number;
  smartMoneyOrdersCount?: number;
  count: number;
  buyOrdersUsd: number;
  sellOrdersUsd: number;
  orders: WhaleOrderRow[];
  wallets: WhaleWalletSummary[];
  leaderboardAgeSec: number;
  generatedAt: number;
}

export interface DomLevelRow {
  price: number;
  side: "buy" | "sell";
  bnUsd: number;
  okxUsd: number;
  bybUsd: number;
  gtUsd: number;
  totalUsd: number;
  totalQty: number;
  cumUsd: number;
  pct: number;
}

export interface DomSnapshot {
  ok: boolean;
  sym: string;
  binStep: number;
  bestBid: number;
  bestAsk: number;
  midPrice: number;
  spreadBps: number;
  bidTotalUsd: number;
  askTotalUsd: number;
  imbalancePct: number;
  bids: DomLevelRow[];
  asks: DomLevelRow[];
  generatedAt: number;
}

export interface HighlightedLevel {
  key: string;
  price: number;
  side: string;
  label: string;
  usd: number;
  tfs: string[];
}

export interface HitLevelRecord {
  key: string;
  sym: string;
  price: number;
  side: string;
  hitTs: number;
  hitUtc: string;
  distPct: number;
  tfs: string[];
  usd: number;
  label: string;
}

export interface GexLevelItem {
  key: string;
  label: string;
  price: number;
  gexUsd: number;
  color: string;
  style: "solid" | "dashed" | "dotted" | string;
}

export interface GexStrikeBar {
  strike: number;
  callGex: number;
  putGex: number;
  netGex: number;
  callOi: number;
  putOi: number;
}

export interface GexPayload {
  ok: boolean;
  available: boolean;
  sym: string;
  reason?: string;
  sources?: string[];
  legsCounted?: number;
  spot?: number;
  regime?: "POSITIVE_GAMMA_PIN" | "NEGATIVE_GAMMA_EXPANSION" | string;
  netGexUsdPer1Pct?: number;
  gammaFlipPrice?: number | null;
  p1Price?: number | null;
  n1Price?: number | null;
  n2Price?: number | null;
  absGexPrice?: number | null;
  maxPain?: number | null;
  oneDMax?: number | null;
  oneDMin?: number | null;
  levels: GexLevelItem[];
  strikes: GexStrikeBar[];
}

export interface HitToast {
  id: string;
  title: string;
  subtitle: string;
  side: string;
}

export interface SweepZonePrediction {
  side: "short" | "long";
  wall_price: number;
  zone_low: number;
  zone_high: number;
  zone_usd: number;
  dist_pct: number;
  edge_dist_pct: number;
  barrier_sigma: number;
  wall_norm: number;
  salience: number;
  sweep_prob: {
    "30m": number;
    "1h": number;
    "2h": number;
    "4h": number;
    "12h": number;
    "24h": number;
  };
  gbm_physics_prob: Record<string, number>;
  hazard_multiplier_vs_physics: number;
  hazard_regime: "IMMINENT_SWEEP" | "RED_ALERT_IGNITED" | "ELEVATED_HAZARD" | "NEUTRAL_DIFFUSIVE" | "DORMANT_CUSHIONED" | string;
  urgency_score: number;
  eta_countdown_sec: number;
  danger_window_sec: number;
  target_hit_ts_ms: number;
  danger_open_ts_ms: number;
  first_sweep_win_prob?: number;
  eta_hours: {
    p25: number;
    median_p50: number;
    p75: number;
    conditional_24h_median: number;
  };
  expected_post_sweep_base: {
    reversal_prior_pct: number;
    cascade_prior_pct: number;
    note: string;
  };
  top_drivers: string[];
}

export interface SweepDualRace {
  short_wall_price: number;
  long_wall_price: number;
  martingale_short_first_prob: number;
  forensic_short_first_prob: number;
  forensic_long_first_prob: number;
  favored_first_sweep: "SHORT_WALL_ABOVE" | "LONG_WALL_BELOW" | string;
}

export interface SweepTimingPayload {
  ok: boolean;
  symbol: string;
  computed_at_ms: number;
  as_of_ts: number;
  as_of_utc: string;
  spot_price: number;
  bar_sigma_15m_pct: number;
  utc_session_clock_multiplier: number;
  hottest_zone: SweepZonePrediction | null;
  short_walls_above: SweepZonePrediction[];
  long_walls_below: SweepZonePrediction[];
  dual_wall_first_passage_race: SweepDualRace | null;
}

export interface SweepRadarItem {
  sym: string;
  spot_price: number;
  computed_at_ms: number;
  utc_session_clock_multiplier: number;
  hottest_zone: SweepZonePrediction;
  short_top: SweepZonePrediction | null;
  long_top: SweepZonePrediction | null;
  dual_race: SweepDualRace | null;
}

export interface SweepRadarPayload {
  ok: boolean;
  generated_at_ms: number;
  count: number;
  items: SweepRadarItem[];
}

export const SYMBOLS = [
  "BTC", "ETH", "SOL", "XAU", "XRP",
  "BNB", "DOGE", "ADA", "AVAX", "LINK",
  "LTC", "DOT", "UNI", "AAVE", "BCH",
  "NEAR", "XLM", "XMR", "INJ", "SUI", "XAG", "XPT", "CL",
];

export const SIG_COLORS: Record<string, { badge: string; marker: string; label: string }> = {
  fin:  { badge: "bg-violet-500/20 text-violet-300 ring-1 ring-violet-400/45", marker: "#a855f7", label: "FIN 0x" },
  trap: { badge: "bg-amber-500/20 text-amber-300 ring-1 ring-amber-400/45",    marker: "#fbbf24", label: "TRAP" },
  abs:  { badge: "bg-emerald-500/20 text-emerald-300 ring-1 ring-emerald-400/45", marker: "#00e5a8", label: "ABS" },
  exh:  { badge: "bg-cyan-500/20 text-cyan-300 ring-1 ring-cyan-400/45",       marker: "#22d3ee", label: "EXH" },
  div:  { badge: "bg-blue-500/20 text-blue-300 ring-1 ring-blue-400/45",       marker: "#60a5fa", label: "DIV" },
  sdiv: { badge: "bg-fuchsia-500/20 text-fuchsia-300 ring-1 ring-fuchsia-400/45", marker: "#e879f9", label: "SDIV" },
};

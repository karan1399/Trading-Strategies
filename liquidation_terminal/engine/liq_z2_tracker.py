"""Dual-Edge Compact-ATR Backend Tracker (`30M_DUAL_Z2_SQZ`): Rank-IC Upgraded Z>2 + Volatility Squeeze Breakout.

Mirrors the exact causal math of `liquidationSpikeSignal.ts`:
  - Universe: All 112 Catalog Assets (`ALL_Z2_SYMBOLS`: 41 Crypto incl. PAXG, 15 Forex,
    8 Commodities, 13 Indices/ETFs, 35 Equities).
  - Trend gate: 4H EMA(233) (`Price < EMA233` -> Short via S-Liq Z > 2 or SQZ;
    `Price > EMA233` -> Long via L-Liq Z > 2 or SQZ).
  - Edge 1 (`Z2`): rolling 288-bar `log1p(liq_usd / pos_median)` (`posmed288`) with
    asymmetric confluence & causal UTC-Day VWAP filtering:
    Shorts require `Z > 2.0` & spike Close `> Day VWAP` (`SL = Close + 2.25 ATR`, `TP = 3.5R`);
    Longs require `Z > 3.0`, spike Close `< Day VWAP`, and BOS Close `< Day VWAP`
    (`SL = Close - 2.25 ATR`, `TP = 3.5R`). Optional `Vol Z >= 0.5`, `|Close - E233| <= 25 ATR`.
  - Edge 2 (`SQZ`): 60-bar `ATR60p <= 0.30` coil closing past 8-bar Lo/Hi with
    `Vol Z >= 1.0`, `Range < 2.25 ATR`; `SL = Close +- 1.75 ATR`, `TP = 2.5R`.
  - Per-30m-cluster risk cap: Top-3 signals per `confirm_bar_at` ranked by
    `(Z-score DESC, liq_usd DESC, sym ASC)` split `$6.00` total (`$6 / $3 / $2`).
  - Persistent SQLite synchronization: survives localhost restarts, catches up across
    all downtime 30m candles chronologically, and maintains live running Dry PnL.
"""
from __future__ import annotations

from liquidation_terminal.engine.z2_scores import (
    Z2_SCORE_VERSION, Z2_VALUE_FIELDS, posmed_log1p_z as _compute_side_posmed_log1p_z, score_z2_bar,
)

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import logging
import math
import re
import time
from typing import Any

from liquidation_terminal.engine.live_trade_store import LiveTradeStore
from liquidation_terminal.engine.macro_narrative import (
    NARRATIVE_STALE_TTL_SEC,
    get_asset_narrative,
    is_narrative_json_mode,
    load_macro_narrative,
    narrative_age_sec,
    narrative_all_symbols,
    narrative_allowed_pairs,
    narrative_enabled_symbols,
)
from liquidation_terminal.engine.quant_meta_scorer import (
    compute_causal_ema_series,
    compute_causal_hawkes_series,
    compute_causal_hurst_vr4_series,
    compute_causal_kurtosis_series,
    compute_causal_vpin_rank_series,
    score_crypto_meta_and_physics,
)
from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol
from liquidation_terminal.server.inhouse_liq_engine import (
    build_liq_heatmap,
    build_spike_feed_payload,
    load_hybrid_klines_and_oi,
)

log = logging.getLogger(__name__)

Z2_SETUP_TYPE = "30M_DUAL_Z2_SQZ"
Z2_SHORT_ONLY = False
Z2_ALLOWLIST_ENABLED = False
Z2_SPIKE_BAR_SEC = 1800
Z2_TREND_BAR_SEC = 14400
Z2_TREND_EMA_PERIOD = 233
Z2_LOOKBACK = 96
Z2_PRIMARY_WIN = 288
Z2_CONFIRMATION_BARS = 12
Z2_TP_R = 3.0
Z2_SUDO_TP_R = 1.25
Z2_SL_ATR_MULT = 2.25
Z2_SHORT_MIN_Z = 1.3
Z2_SHORT_MIN_MOD_Z = 2.0  # HYBRID_S13_M20: Iglewicz-Hoaglin Modified Z on log1p(liq/pos_med) > 2.0
Z2_LONG_MIN_Z = 3.0
Z2_MIN_Z_BY_SIDE = {"short": Z2_SHORT_MIN_Z, "long": Z2_LONG_MIN_Z}
Z2_MAX_SPK_RANGE_ATR: float | None = None
Z2_MIN_VOL_Z = 1.0
Z2_CONFIRM_MIN_VOL_Z = 0.5  # Confirm-bar log1p(qvol) 48-bar Z >= 0.5 (IS & OOS p<1e-4 gross R)
Z2_MAX_EMA233_ATR = 50.0
Z2_MAX_EMA233_PCT = 0.15
Z2_CUSUM_CORE_MIN = 2.5
Z2_CUSUM_RESCUE_MIN = 3.0
Z2_VOL_COMP_CORE_MAX = 0.85

# Uncorrelated Volatility-Compression Volume Breakout along 4H EMA233 (D1_SQUEEZE)
SQZ_VOL_LOOKBACK = 48
SQZ_ATRP_LOOKBACK = 60
SQZ_ATRP_MAX = 0.30
SQZ_BREAK_LOOKBACK = 8
SQZ_MIN_VOL_Z = 1.0
SQZ_MAX_RANGE_ATR = 2.25
SQZ_SL_ATR_MULT = 1.75
SQZ_TP_R = 2.5
SQZ_COOLDOWN_BARS = 8
Z2_MIN_FUNDING_RATE: float | None = None
Z2_USE_FUNDING_GATE = False
Z2_ZSCORE_SD_FLOOR = 0.15  # Matches z2_scores.posmed_log1p_z & liquidationSpikeSignal.LOG1P_SD_FLOOR
Z2_CLUSTER_MAX_TRADES = 3
Z2_CLUSTER_CAP_USD = 6.0
Z2_RISK_USD = Z2_CLUSTER_CAP_USD
# P0/P1 quant gates verified on 13-month (12,549-trade) causal OOS & live ledger forensics:
Z2_CRYPTO_MIN_LIQ_USD = 5_000.0
Z2_INDEX_MIN_LIQ_USD = 5_000.0
Z2_MAX_PRE1H_MOVE_ATR = 1.5
Z2_MAX_VWZ_CHASE_EXT = 2.25
Z2_CROWDING_SHORT_TOP_LS = 1.50
Z2_CROWDING_LONG_TOP_LS = 0.85
Z2_COUNTER_EMA_RISK_MULT = 0.65
Z2_STD_RISK_MULT = 0.78
Z2_A_PLUS_RISK_MULT = 1.35
Z2_MARKOV_EMA_PERIOD = 39
Z2_MARKOV_ATR_PERIOD = 14

Z2_CRYPTO_SYMBOLS: tuple[str, ...] = (
    # Crypto (49: 41 core + 8 Binance/MT5 warehouse cryptos)
    "BTC", "ETH", "SOL", "XRP", "BNB", "DOGE", "ADA", "AVAX", "LINK", "LTC",
    "DOT", "UNI", "AAVE", "BCH", "NEAR", "XLM", "XMR", "INJ", "SUI", "HYPE",
    "1000PEPE", "1000SHIB", "1000BONK", "WIF", "ZEC", "TAO", "TRX", "APT", "ARB", "OP",
    "TIA", "SEI", "HBAR", "WLD", "ENA", "PENDLE", "RENDER", "ONDO", "TRUMP", "FARTCOIN",
    "PAXG",
    "ATOM", "DASH", "FIL", "GRT", "NEO", "VET", "YFI", "ZRX",
)
Z2_FX_SYMBOLS: tuple[str, ...] = (
    # Forex (43: 28 G8 majors/crosses + 15 FundedNext EM/Nordic/SGD crosses)
    "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD",
    "EURGBP", "EURJPY", "GBPJPY", "AUDJPY", "EURCHF", "CADJPY", "NZDJPY", "EURAUD",
    "GBPCAD", "GBPAUD", "CHFJPY", "EURCAD", "GBPNZD", "GBPCHF", "EURNZD",
    "AUDCAD", "NZDCAD", "AUDNZD", "CADCHF", "AUDCHF", "NZDCHF",
    "USDCNH", "USDDKK", "EURHKD", "USDSGD", "EURSGD", "SGDJPY", "GBPSGD",
    "AUDSGD", "NZDSGD", "USDMXN", "USDZAR", "USDSEK", "EURNOK", "USDNOK", "USDHUF",
)
Z2_COMMODITY_SYMBOLS: tuple[str, ...] = (
    # Commodities (10)
    "XAU", "XAG", "XPT", "XPD", "CL", "BZ", "NATGAS", "COPPER",
    "GAUUSD", "UKBRENT",
)
Z2_INDEX_SYMBOLS: tuple[str, ...] = (
    # Indices & ETFs (26)
    "SPY", "QQQ", "IWM", "SOXL", "SOXS", "TQQQ", "SMH", "XLE", "GDX", "IBIT",
    "EWY", "EWJ", "KORU",
    "SP500", "NDX100", "US30", "GER30", "JP225", "HK50", "US2000", "UK100", "AU200", "FR40",
    "STOXX50", "SWISS20", "NETH25", "CHINA50",
)
Z2_EQUITY_SYMBOLS: tuple[str, ...] = (
    # Equities & Pre-IPO (43: 35 US/Global + 8 FundedNext US/EU CFDs)
    "NVDA", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSLA", "AMD", "AVGO", "TSM",
    "INTC", "MU", "SNDK", "ARM", "ASML", "ORCL", "PLTR", "NFLX", "CRWD", "SMCI",
    "DELL", "MSTR", "COIN", "HOOD", "CRCL", "JPM", "GS", "XOM", "LLY", "BABA",
    "CRWV", "NBIS", "SPCX", "OPENAI", "ANT",
    "MC", "MBG", "ADS", "BAYN", "BMW", "VOW3", "NKE", "KO",
)
ALL_Z2_SYMBOLS: tuple[str, ...] = (
    *Z2_CRYPTO_SYMBOLS,
    *Z2_FX_SYMBOLS,
    *Z2_COMMODITY_SYMBOLS,
    *Z2_INDEX_SYMBOLS,
    *Z2_EQUITY_SYMBOLS,
)
DEFAULT_Z2_CRYPTO_SYMS: tuple[str, ...] = ALL_Z2_SYMBOLS
_CRYPTO_Z2_SET: frozenset[str] = frozenset(Z2_CRYPTO_SYMBOLS)
_FX_Z2_SET: frozenset[str] = frozenset(Z2_FX_SYMBOLS)
_INDEX_Z2_SET: frozenset[str] = frozenset(Z2_INDEX_SYMBOLS)
_MIN_LIQ_USD_Z2_SET: frozenset[str] = _CRYPTO_Z2_SET | _INDEX_Z2_SET

# Curated 36-(sym, side) Allowlist derived from Arena 4H multi-year OOS (233d) + Local DuckDB 30m OOS (100d):
#   - Keeps 21 Crypto Shorts + 5 Metals/Commodity Shorts + 6 Equity/Index Shorts + 4 Dual-Panel Proven Crypto Longs.
#   - Excludes FX (both sides negative: -0.37R/-0.53R), Equity/Index/Commodity Longs, and 44 multi-year KILL cells.
Z2_CURATED_ALLOWLIST: dict[str, tuple[str, ...]] = {
    # Crypto Short (21)
    "AVAX": ("short",),
    "BNB": ("short",),
    "LTC": ("short",),
    "ETH": ("short",),
    "SOL": ("short",),
    "LINK": ("short",),
    "XLM": ("short",),
    "AAVE": ("short",),
    "DOT": ("short",),
    "BTC": ("short",),
    "ADA": ("short",),
    "XRP": ("short",),
    "DOGE": ("short",),
    "1000PEPE": ("short",),
    "1000SHIB": ("short",),
    "1000BONK": ("short",),
    "APT": ("short",),
    "SEI": ("short",),
    "PENDLE": ("short",),
    "FARTCOIN": ("short",),
    "PAXG": ("short",),
    # Metals / Commodity Short (5)
    "XAG": ("short",),
    "XAU": ("short",),
    "XPD": ("short",),
    "XPT": ("short",),
    "COPPER": ("short",),
    # Vetted Equity / Index Short (6)
    "NVDA": ("short",),
    "COIN": ("short",),
    "PLTR": ("short",),
    "CRCL": ("short",),
    "SNDK": ("short",),
    "QQQ": ("short",),
    # Dual-Panel Proven Crypto Long (4)
    "ZEC": ("long",),
    "UNI": ("long",),
    "XMR": ("long",),
    "NEAR": ("long",),
}
Z2_ALLOWLIST_SYMBOLS: tuple[str, ...] = tuple(Z2_CURATED_ALLOWLIST.keys())
Z2_ALLOWLIST_PAIRS: frozenset[tuple[str, str]] = frozenset(
    (sym, side) for sym, sides in Z2_CURATED_ALLOWLIST.items() for side in sides
)

_SPIKE_SOURCES = {"legend", "synth_mv", "synth_of", "synth_of_runtime", "synth_wt", "fx_swept_pools"}


def _clean_z2_symbol(sym: str) -> str:
    clean = str(sym or "").strip().upper()
    if not clean:
        return ""
    if "." in clean:
        clean = re.sub(r"\.[A-Z]+$", "", clean)
    if clean.endswith("USDT") and len(clean) > 4:
        clean = clean[:-4]
    return clean


def is_z2_eligible_symbol(sym: str) -> bool:
    """True for any valid catalog/ticker symbol across Crypto, FX, Commodities, Indices & Equities."""
    return bool(_clean_z2_symbol(sym))


def is_z2_crypto_symbol(sym: str) -> bool:
    """Backward-compatible alias: all valid assets are now eligible for 30m Liq Z>2 scanning."""
    return is_z2_eligible_symbol(sym)


def allowed_z2_sides(sym: str, *, apply_allowlist: bool | None = None) -> tuple[str, ...]:
    """Return allowed signal sides ('short'/'long') for `sym` under current mode & curated allowlist."""
    sym_u = _clean_z2_symbol(sym)
    if not sym_u:
        return ()
    base = ("short",) if Z2_SHORT_ONLY else ("short", "long")
    use_allow = Z2_ALLOWLIST_ENABLED if apply_allowlist is None else bool(apply_allowlist)
    if not use_allow:
        return base
    allow = Z2_CURATED_ALLOWLIST.get(sym_u, ())
    return tuple(s for s in base if s in allow)


def is_z2_allowlisted(sym: str, side: str | None = None) -> bool:
    """True when `sym` (and optional `side`) belongs to the vetted curated allowlist."""
    sym_u = _clean_z2_symbol(sym)
    if not sym_u or sym_u not in Z2_CURATED_ALLOWLIST:
        return False
    if side is None:
        return True
    return str(side).lower().strip() in Z2_CURATED_ALLOWLIST[sym_u]


def _percentile_linear(sorted_vals: list[float], fraction: float) -> float:
    idx = (len(sorted_vals) - 1) * fraction
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (idx - lo)


def _compute_local_atr14(candles: list[dict[str, Any]]) -> list[float]:
    n = len(candles)
    out = [0.0] * n
    if not n:
        return out
    tr = [0.0] * n
    for i, c in enumerate(candles):
        hi = float(c.get("h") or c.get("high") or 0.0)
        lo = float(c.get("l") or c.get("low") or 0.0)
        prev_c = float(candles[i - 1].get("c") or candles[i - 1].get("close") or 0.0) if i > 0 else float(c.get("c") or c.get("close") or 0.0)
        tr[i] = max(hi - lo, abs(hi - prev_c), abs(lo - prev_c))
    if n < 14:
        return tr
    seed = sum(tr[:14]) / 14.0
    out[13] = seed
    for i in range(14, n):
        out[i] = (out[i - 1] * 13.0 + tr[i]) / 14.0
    return out


def _compute_cusum_up_series(candles: list[dict[str, Any]], vol_win: int = 48, k_drift: float = 0.5, reset_h: float = 6.0) -> list[float]:
    """Causal Lopez de Prado upside CUSUM shock accumulator on 30m log returns."""
    n = len(candles)
    out = [0.0] * n
    if n < 2:
        return out
    rets = [0.0] * n
    for i in range(1, n):
        cp = float(candles[i - 1].get("c") or candles[i - 1].get("close") or 0.0)
        cc = float(candles[i].get("c") or candles[i].get("close") or 0.0)
        if cp > 0.0 and cc > 0.0 and math.isfinite(cp) and math.isfinite(cc):
            rets[i] = math.log(cc / cp)
    acc = 0.0
    for i in range(1, n):
        if i >= 24:
            lo = max(1, i - vol_win)
            w = rets[lo:i]
            mu = sum(w) / len(w)
            var = sum((x - mu) ** 2 for x in w) / max(1, len(w) - 1)
            sd = math.sqrt(var) if var > 0.0 else 0.0
            if sd > 1e-5:
                z1 = rets[i] / sd
                acc = max(0.0, acc + z1 - k_drift)
        out[i] = acc
        if acc > reset_h:
            acc = 0.0
    return out


def _compute_1h_ema233_series(candles: list[dict[str, Any]], span: int = 233) -> list[float | None]:
    """Causal closed-1H EMA(233) mapped onto 30m bars (last closed 1H bar <= 30m close)."""
    n = len(candles)
    out: list[float | None] = [None] * n
    if n == 0:
        return out
    alpha = 2.0 / (span + 1.0)
    cur_bucket = -1
    cur_close = 0.0
    ema_val: float | None = None
    for i, c in enumerate(candles):
        ts = int(c.get("time") or c.get("ts") or 0)
        cl = float(c.get("c") or c.get("close") or 0.0)
        if cl <= 0.0 or not math.isfinite(cl):
            out[i] = ema_val
            continue
        bkt = (ts // 3600) * 3600
        if cur_bucket >= 0 and bkt != cur_bucket:
            ema_val = cur_close if ema_val is None else (alpha * cur_close + (1.0 - alpha) * ema_val)
        cur_bucket = bkt
        cur_close = cl
        if (ts + Z2_SPIKE_BAR_SEC) % 3600 == 0:
            ema_val = cl if ema_val is None else (alpha * cl + (1.0 - alpha) * ema_val)
            cur_bucket = -1
        out[i] = ema_val
    return out


def _compute_vol_comp_series(
    candles: list[dict[str, Any]],
    short_win: int = 16,
    long_win: int = 96,
) -> list[float | None]:
    """Causal ratio sd(short_win) / sd(long_win) of closed-bar log returns at each bar."""
    n = len(candles)
    out: list[float | None] = [None] * n
    if n <= long_win or short_win < 2 or long_win <= short_win:
        return out
    rets: list[float | None] = [None] * n
    for i in range(1, n):
        c_prev = float(candles[i - 1].get("c") or candles[i - 1].get("close") or 0.0)
        c_cur = float(candles[i].get("c") or candles[i].get("close") or 0.0)
        if c_prev > 0.0 and c_cur > 0.0 and math.isfinite(c_prev) and math.isfinite(c_cur):
            rets[i] = math.log(c_cur / c_prev)
    for i in range(long_win, n):
        win_l = rets[i - long_win + 1 : i + 1]
        if any(r is None for r in win_l):
            continue
        vals_l = [float(r) for r in win_l]  # type: ignore[arg-type]
        vals_s = vals_l[-short_win:]
        mu_l = sum(vals_l) / float(long_win)
        var_l = sum((x - mu_l) ** 2 for x in vals_l) / float(long_win - 1)
        if var_l <= 0.0:
            continue
        mu_s = sum(vals_s) / float(short_win)
        var_s = sum((x - mu_s) ** 2 for x in vals_s) / float(short_win - 1)
        out[i] = math.sqrt(max(0.0, var_s)) / math.sqrt(var_l)
    return out


def _bar_log_vol_z(
    candles: list[dict[str, Any]],
    idx: int,
    lookback: int = SQZ_VOL_LOOKBACK,
    *,
    cur_qvol_override: float | None = None,
) -> float | None:
    """Causal Z-score of log1p(qvol[idx]) over the trailing `lookback` closed bars."""
    if idx < lookback or idx >= len(candles):
        return None
    cur_v = float(cur_qvol_override if cur_qvol_override is not None else (candles[idx].get("qvol") or 0.0))
    if not math.isfinite(cur_v) or cur_v < 0.0:
        return None
    hist: list[float] = []
    for k in range(idx - lookback, idx):
        qv = float(candles[k].get("qvol") or 0.0)
        if not math.isfinite(qv) or qv < 0.0:
            return None
        hist.append(math.log1p(qv))
    if len(hist) < lookback:
        return None
    mu = sum(hist) / len(hist)
    var = sum((x - mu) ** 2 for x in hist) / len(hist)
    sd = math.sqrt(var)
    if sd < 1e-6:
        return None
    return (math.log1p(cur_v) - mu) / sd


def _atr_percentile(
    atrs: list[float],
    idx: int,
    lookback: int = SQZ_ATRP_LOOKBACK,
) -> float | None:
    """Empirical percentile rank of `atrs[idx]` within trailing `lookback` closed ATR bars."""
    if idx < lookback - 1 or idx >= len(atrs):
        return None
    cur_a = float(atrs[idx] or 0.0)
    if not math.isfinite(cur_a) or cur_a <= 0.0:
        return None
    start = idx - lookback + 1
    le_cnt = 0
    for k in range(start, idx + 1):
        v = float(atrs[k] or 0.0)
        if not math.isfinite(v) or v <= 0.0:
            return None
        if v <= cur_a:
            le_cnt += 1
    return le_cnt / float(lookback)


def _ema_trend_series_89(trend_candles: list[dict[str, Any]], cutoff: int) -> list[dict[str, float]]:
    out: list[dict[str, float]] = []
    cnt = 0
    seed = 0.0
    ema = 0.0
    k = 2.0 / (Z2_TREND_EMA_PERIOD + 1.0)
    for c in trend_candles:
        ts = int(c.get("time") or c.get("ts") or 0)
        close_at = ts + Z2_TREND_BAR_SEC
        if close_at > cutoff:
            break
        if c.get("isClosed") is False:
            continue
        cl = float(c.get("close") or c.get("c") or 0.0)
        if not math.isfinite(cl) or cl <= 0.0:
            continue
        cnt += 1
        if cnt <= Z2_TREND_EMA_PERIOD:
            seed += cl
        if cnt < Z2_TREND_EMA_PERIOD:
            continue
        ema = (seed / Z2_TREND_EMA_PERIOD) if cnt == Z2_TREND_EMA_PERIOD else (ema + (cl - ema) * k)
        out.append({"closeAt": float(close_at), "close": cl, "ema": ema})
    return out


def evaluate_bar_bracket_progression(
    *,
    side: str,
    entry_px: float,
    sl_px: float,
    tp_px: float,
    candles: list[dict[str, Any]],
    start_after_bar_ts: int,
    last_eval_cts: int = 0,
    initial_max_r: float = 0.0,
    initial_mae_r: float = 0.0,
    initial_sudo_hit: bool = False,
    initial_sudo_ts: int | None = None,
    sudo_tp_r: float = Z2_SUDO_TP_R,
    now_ts: int | None = None,
    require_contiguous: bool = False,
    max_gap_sec: int = 14 * 86400,
    trail_kwargs: dict[str, float] | None = None,
    closed_atr: float = 0.0,
    initial_trail_sl: float | None = None,
    initial_best_px: float | None = None,
) -> dict[str, Any]:
    """Chronologically advance an active Z>2 trade across 30m OHLC bars with downtime catch-up."""
    now_i = int(time.time() if now_ts is None else now_ts)
    is_long = str(side).lower() == "long"
    d_sign = 1.0 if is_long else -1.0
    orig_sl = float(sl_px)
    dist = max(abs(entry_px - orig_sl), 1e-9)
    cur_sl = float(initial_trail_sl) if (initial_trail_sl is not None and initial_trail_sl > 0.0) else orig_sl
    best_px = float(initial_best_px) if (initial_best_px is not None and initial_best_px > 0.0) else float(entry_px)
    use_trail = bool(trail_kwargs) and float((trail_kwargs or {}).get("be_trigger_r", 0.0)) < float("inf")
    eff_atr = float(closed_atr) if float(closed_atr or 0.0) > 0.0 else (dist / Z2_SL_ATR_MULT)

    max_r = float(initial_max_r)
    mae_r = float(initial_mae_r)
    sudo_hit = bool(initial_sudo_hit) or (max_r >= sudo_tp_r)
    sudo_ts = initial_sudo_ts
    latest_closed_cts = int(last_eval_cts)
    last_px = entry_px
    next_open_ts = max(latest_closed_cts, start_after_bar_ts + Z2_SPIKE_BAR_SEC)
    gap_unresolved = False

    for c in candles:
        bar_ts = int(c.get("time") or c.get("ts") or 0)
        if bar_ts <= start_after_bar_ts or bar_ts > now_i:
            continue
        bar_close_ts = bar_ts + Z2_SPIKE_BAR_SEC
        is_closed_bar = bar_close_ts <= now_i
        if is_closed_bar and bar_close_ts <= last_eval_cts:
            continue
        if require_contiguous:
            gap_sec = bar_ts - next_open_ts
            if gap_sec < 0:
                continue
            if gap_sec > max(0, int(max_gap_sec)):
                gap_unresolved = True
                break
            if not is_closed_bar or c.get("isClosed") is False:
                break
        op = float(c.get("open") or c.get("o") or 0.0)
        hi = float(c.get("high") or c.get("h") or 0.0)
        lo = float(c.get("low") or c.get("l") or 0.0)
        cl = float(c.get("close") or c.get("c") or 0.0)
        if hi <= 0.0 or lo <= 0.0 or cl <= 0.0:
            if require_contiguous:
                gap_unresolved = True
                break
            continue
        last_px = cl
        ev_ts = min(now_i, bar_close_ts)

        # Conservative adverse-first tie-break: gap-aware SL check precedes TP on the same candle
        hit_sl = (lo <= cur_sl) if is_long else (hi >= cur_sl)
        if hit_sl:
            gap_filled = (op > 0.0) and ((op < cur_sl) if is_long else (op > cur_sl))
            exit_px = (min(op, cur_sl) if is_long else max(op, cur_sl)) if op > 0.0 else cur_sl
            if abs(cur_sl - orig_sl) <= 1e-12:
                real_r = round(((exit_px - entry_px) * d_sign) / dist, 4) if gap_filled else -1.0
            else:
                real_r = round(((exit_px - entry_px) * d_sign) / dist, 4)
            adv_px_sl = min(lo, exit_px) if is_long else max(hi, exit_px)
            mae_r = min(mae_r, ((adv_px_sl - entry_px) * d_sign) / dist)
            ex_reason = "SUDO_TP_HIT" if (sudo_hit or real_r >= 0.0) else "SL_HIT"
            return {
                "resolved": True,
                "status": "DRY_CLOSED",
                "exit_reason": ex_reason,
                "exit_price": exit_px,
                "closed_ts": ev_ts,
                "realized_r": real_r,
                "max_r": round(max_r, 4),
                "mae_r": round(min(mae_r, real_r), 4),
                "sudo_tp_hit": sudo_hit,
                "sudo_tp_ts": sudo_ts,
                "last_tf_cts": max(latest_closed_cts, bar_close_ts if is_closed_bar else latest_closed_cts),
                "mark_price": exit_px,
                "gap_filled": gap_filled,
                "trail_sl": cur_sl,
                "best_px": best_px,
            }

        # Update MAE conservatively after checking SL gap fill
        adv_px = lo if is_long else hi
        adv_r = min(0.0, ((adv_px - entry_px) * d_sign) / dist)
        mae_r = min(mae_r, adv_r)

        fav_px = hi if is_long else lo
        fav_r = ((fav_px - entry_px) * d_sign) / dist
        if fav_r > max_r:
            max_r = fav_r
        if (not sudo_hit) and max_r >= sudo_tp_r:
            sudo_hit = True
            sudo_ts = ev_ts

        hit_tp = (hi >= tp_px) if is_long else (lo <= tp_px)
        if hit_tp:
            real_r = round(((tp_px - entry_px) * d_sign) / dist, 3)
            sudo_hit = True
            if sudo_ts is None:
                sudo_ts = ev_ts
            return {
                "resolved": True,
                "status": "DRY_CLOSED",
                "exit_reason": "FULL_TP_HIT",
                "exit_price": tp_px,
                "closed_ts": ev_ts,
                "realized_r": real_r,
                "max_r": round(max(max_r, real_r), 4),
                "mae_r": round(mae_r, 4),
                "sudo_tp_hit": True,
                "sudo_tp_ts": sudo_ts,
                "last_tf_cts": max(latest_closed_cts, bar_close_ts if is_closed_bar else latest_closed_cts),
                "mark_price": tp_px,
                "trail_sl": cur_sl,
                "best_px": best_px,
            }

        if use_trail and trail_kwargs is not None:
            from liquidation_terminal.engine.z2_live_executor import compute_z2_runner_trail_sl

            bar_atr_v = float(c.get("atr") or 0.0)
            if bar_atr_v > 0.0:
                eff_atr = bar_atr_v
            cur_sl, max_r, best_px, _ = compute_z2_runner_trail_sl(
                side, entry_px, orig_sl, cur_sl, best_px, eff_atr, fav_px, max_r_seen=max_r,
                **trail_kwargs,
            )

        if is_closed_bar and bar_close_ts > latest_closed_cts:
            latest_closed_cts = bar_close_ts
            next_open_ts = bar_close_ts

    cur_r = ((last_px - entry_px) * d_sign) / dist
    return {
        "resolved": False,
        "status": "DRY_OPEN",
        "exit_reason": "",
        "max_r": round(max_r, 4),
        "mae_r": round(mae_r, 4),
        "sudo_tp_hit": sudo_hit,
        "sudo_tp_ts": sudo_ts,
        "last_tf_cts": latest_closed_cts,
        "mark_price": last_px,
        "cur_r": round(cur_r, 4),
        "gap_unresolved": gap_unresolved,
        "trail_sl": cur_sl,
        "best_px": best_px,
    }


def reconcile_open_z2_trades(
    store: LiveTradeStore,
    now_ts: int | None = None,
    max_workers: int = 4,
    *,
    trail_kwargs: dict[str, float] | None = None,
) -> dict[str, int]:
    """Catch up all DRY_OPEN 30M_LIQ_Z2_F3_SH trades across shutdown downtime 30m bars."""
    now_i = int(time.time() if now_ts is None else now_ts)
    with store._lock:
        open_rows = [
            dict(r)
            for r in store._conn.execute(
                """
                SELECT * FROM trades
                WHERE mode='DRY' AND setup_type=? AND status='DRY_OPEN'
                ORDER BY sym, opened_ts ASC
                """,
                (Z2_SETUP_TYPE,),
            ).fetchall()
        ]
    if not open_rows:
        return {"checked": 0, "closed": 0, "sudo_latched": 0, "still_open": 0, "gap_unresolved": 0}

    by_sym: dict[str, list[dict[str, Any]]] = {}
    for row in open_rows:
        by_sym.setdefault(str(row["sym"]).upper(), []).append(row)

    def _fetch_sym_30m(sym: str, rows_s: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
        earliest = min(
            max(int(r.get("last_tf_cts") or 0), int(r.get("confirm_bar_at") or r.get("opened_ts") or now_i))
            for r in rows_s
        )
        span_days = max(1.0, (now_i - earliest) / 86400.0 + 1.0)
        win = next((w for days, w in ((2.5, "3d"), (6.5, "7d"), (13.5, "14d"), (29.5, "30d"), (89.5, "90d"), (179.5, "180d")) if span_days <= days), "all")
        try:
            kl, _oi, meta = load_hybrid_klines_and_oi(sym, "30m", win, include_live_stats=False)
            return sym, [] if meta.get("stale") or meta.get("klineFallback") else kl
        except Exception:
            return sym, []

    candles_by_sym: dict[str, list[dict[str, Any]]] = {}
    items = list(by_sym.items())
    if len(items) == 1:
        s0, kl0 = _fetch_sym_30m(items[0][0], items[0][1])
        candles_by_sym[s0] = kl0
    else:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(items))) as pool:
            for sym_k, kl_v in pool.map(lambda kv: _fetch_sym_30m(kv[0], kv[1]), items):
                candles_by_sym[sym_k] = kl_v

    closed_cnt = 0
    sudo_cnt = 0
    still_open = 0
    gap_count = 0
    close_logs: list[dict[str, Any]] = []

    with store._lock, store._conn:
        for sym, rows_s in by_sym.items():
            candles = candles_by_sym.get(sym) or []
            if not candles:
                still_open += len(rows_s)
                gap_count += len(rows_s)
                continue
            for row in rows_s:
                tid = int(row["id"])
                entry_px = float(row["entry_price"])
                sl_px = float(row["orig_sl_price"] or row["sl_price"])
                tp_px = float(row["tp_price"])
                risk_usd = max(float(row["risk_usd"] or Z2_RISK_USD), 0.01)
                start_bar_ts = int(row.get("confirm_bar_at") or ((int(row.get("opened_bar_cts") or row["opened_ts"]) - Z2_SPIKE_BAR_SEC)))
                last_cts = int(row.get("last_tf_cts") or 0)
                prev_sudo = bool(int(row.get("sudo_tp_hit") or 0))
                res = evaluate_bar_bracket_progression(
                    side=str(row["side"]),
                    entry_px=entry_px,
                    sl_px=sl_px,
                    tp_px=tp_px,
                    candles=candles,
                    start_after_bar_ts=start_bar_ts,
                    last_eval_cts=last_cts,
                    initial_max_r=float(row.get("max_r") or 0.0),
                    initial_mae_r=float(row.get("mae_r") or 0.0),
                    initial_sudo_hit=prev_sudo,
                    initial_sudo_ts=row.get("sudo_tp_ts"),
                    sudo_tp_r=float(row.get("sudo_tp_r") or Z2_SUDO_TP_R),
                    now_ts=now_i,
                    require_contiguous=True,
                    max_gap_sec=30 * 86400,
                    trail_kwargs=trail_kwargs,
                    closed_atr=float(row.get("closed_atr") or 0.0),
                    initial_trail_sl=row.get("trail_sl"),
                    initial_best_px=row.get("best_px"),
                )
                if res["resolved"]:
                    real_r = float(res["realized_r"])
                    real_pnl = round(real_r * risk_usd, 2)
                    ex_reason = str(res["exit_reason"])
                    updated = store._conn.execute(
                        """
                        UPDATE trades SET
                            status='DRY_CLOSED', closed_ts=?, exit_price=?, mark_price=?,
                            realized_pnl_usd=?, realized_r=?, unrealized_pnl_usd=0.0,
                            max_r=?, mae_r=?, sudo_tp_hit=?, sudo_tp_ts=?,
                            trail_phase=?, exit_reason=?, last_tf_cts=?
                        WHERE id=? AND status='DRY_OPEN' AND COALESCE(last_tf_cts, 0)=?
                        """,
                        (
                            int(res["closed_ts"]),
                            float(res["exit_price"]),
                            float(res["mark_price"]),
                            real_pnl,
                            real_r,
                            float(res["max_r"]),
                            float(res["mae_r"]),
                            1 if res["sudo_tp_hit"] else 0,
                            res["sudo_tp_ts"],
                            ex_reason,
                            ex_reason,
                            int(res["last_tf_cts"]),
                            tid,
                            last_cts,
                        ),
                    )
                    if not updated.rowcount:
                        continue
                    closed_cnt += 1
                    close_logs.append({
                        "sym": sym,
                        "side": str(row["side"]).upper(),
                        "reason": ex_reason,
                        "exit_price": float(res["exit_price"]),
                        "pnl": real_pnl,
                        "r": real_r,
                        "max_r": float(res["max_r"]),
                        "ts": int(res["closed_ts"]),
                    })
                else:
                    still_open += 1
                    gap_count += int(bool(res.get("gap_unresolved")))
                    if int(res["last_tf_cts"]) <= last_cts:
                        continue
                    if not prev_sudo and res["sudo_tp_hit"]:
                        sudo_cnt += 1
                    flt_pnl = round(float(res["cur_r"]) * risk_usd, 2)
                    store._conn.execute(
                        """
                        UPDATE trades SET
                            mark_price=?, unrealized_pnl_usd=?, max_r=?, mae_r=?,
                            sudo_tp_hit=?, sudo_tp_ts=?, last_tf_cts=?,
                            trail_sl=?, best_px=?
                        WHERE id=? AND status='DRY_OPEN' AND COALESCE(last_tf_cts, 0)=?
                        """,
                        (
                            float(res["mark_price"]),
                            flt_pnl,
                            float(res["max_r"]),
                            float(res["mae_r"]),
                            1 if res["sudo_tp_hit"] else 0,
                            res["sudo_tp_ts"],
                            int(res["last_tf_cts"]),
                            float(res.get("trail_sl") or sl_px),
                            float(res.get("best_px") or entry_px),
                            tid,
                            last_cts,
                        ),
                    )

        for lg in close_logs:
            store.append_log(
                level="TRADE",
                mode="DRY",
                event_type="CLOSE",
                sym=lg["sym"],
                tf="30M",
                setup_type=Z2_SETUP_TYPE,
                message=f"DRY {lg['reason']} {lg['sym']} {lg['side']} @ {lg['exit_price']:.6g} PnL=${lg['pnl']:+.2f} ({lg['r']:+.2f}R · MFE {lg['max_r']:+.2f}R)",
                payload=lg,
                ts=lg["ts"],
                commit=False,
            )

    return {
        "checked": len(open_rows),
        "closed": closed_cnt,
        "sudo_latched": sudo_cnt,
        "still_open": still_open,
        "gap_unresolved": gap_count,
    }


def _build_daily_markov_states(
    trend_raw: list[dict[str, Any]],
    cutoff: int,
) -> list[dict[str, Any]]:
    """Aggregate completed HTF candles into causal UTC daily 5-state Markov regimes."""
    by_day: dict[int, dict[str, float]] = {}
    for c in trend_raw:
        c_time = int(c.get("time") or 0)
        if c_time <= 0 or c_time + Z2_TREND_BAR_SEC > cutoff:
            continue
        c_close = float(c.get("close") or 0.0)
        c_high = float(c.get("high") or c_close)
        c_low = float(c.get("low") or c_close)
        if not (math.isfinite(c_close) and c_close > 0.0):
            continue
        day_id = c_time // 86400
        bucket = by_day.get(day_id)
        if bucket is None:
            by_day[day_id] = {
                "day": float(day_id),
                "high": c_high if math.isfinite(c_high) and c_high > 0.0 else c_close,
                "low": c_low if math.isfinite(c_low) and c_low > 0.0 else c_close,
                "close": c_close,
            }
        else:
            if math.isfinite(c_high) and c_high > bucket["high"]:
                bucket["high"] = c_high
            if math.isfinite(c_low) and c_low > 0.0 and c_low < bucket["low"]:
                bucket["low"] = c_low
            bucket["close"] = c_close

    days = [by_day[k] for k in sorted(by_day.keys())]
    out: list[dict[str, Any]] = []
    if not days:
        return out

    ema_k = 2.0 / float(Z2_MARKOV_EMA_PERIOD + 1)
    ema_seed_sum = 0.0
    ema_val = 0.0
    tr_hist: list[float] = []
    atr_val = 0.0
    prev_close: float | None = None

    for i, d in enumerate(days):
        close = float(d["close"])
        high = max(float(d["high"]), close)
        low = min(float(d["low"]), close)
        tr = (high - low) if prev_close is None else max(high - low, abs(high - prev_close), abs(low - prev_close))
        tr_hist.append(tr)
        if len(tr_hist) <= Z2_MARKOV_ATR_PERIOD:
            atr_val = sum(tr_hist) / float(len(tr_hist))
        else:
            atr_val = (atr_val * float(Z2_MARKOV_ATR_PERIOD - 1) + tr) / float(Z2_MARKOV_ATR_PERIOD)

        ema_seed_sum += close
        if i + 1 < Z2_MARKOV_EMA_PERIOD:
            ema_val = ema_seed_sum / float(i + 1)
        elif i + 1 == Z2_MARKOV_EMA_PERIOD:
            ema_val = ema_seed_sum / float(Z2_MARKOV_EMA_PERIOD)
        else:
            ema_val = ema_val + ema_k * (close - ema_val)

        ret_atr = 0.0 if (prev_close is None or atr_val <= 1e-12) else ((close - prev_close) / atr_val)
        is_bull = close > ema_val
        if is_bull:
            state = "BULL_PULL" if ret_atr < -0.25 else ("BULL_TREND" if ret_atr > 0.25 else "BULL_CHOP")
        else:
            state = "BEAR_BOUNCE" if ret_atr > 0.25 else ("BEAR_TREND" if ret_atr < -0.25 else "BEAR_CHOP")
        out.append({"day": int(d["day"]), "state": state})
        prev_close = close
    return out


def _markov_entry_gate_and_mult(
    sym_u: str,
    s_side: str,
    ema_aligned: bool,
    markov_bidir: bool,
    markov_state: str | None,
    top_ls: float | None,
    *,
    check_crowding: bool = True,
) -> tuple[bool, float, str | None, bool, bool]:
    """Evaluate causal prior-day Markov + top-L/S crowding filter and conviction multiplier."""
    is_short = s_side == "short"
    crowd_short = bool(is_short and top_ls is not None and top_ls >= Z2_CROWDING_SHORT_TOP_LS)
    crowd_long = bool((not is_short) and top_ls is not None and top_ls <= Z2_CROWDING_LONG_TOP_LS)
    crowd_ok = crowd_short or crowd_long
    markov_fav = bool(
        (is_short and markov_state == "BEAR_BOUNCE")
        or ((not is_short) and markov_state == "BULL_PULL")
    )
    if not markov_bidir:
        return (True, 1.0 if ema_aligned else Z2_COUNTER_EMA_RISK_MULT, markov_state, markov_fav, False)

    if (sym_u in _FX_Z2_SET) and (not is_short) and (markov_state is not None) and markov_state != "BULL_PULL":
        return (False, 0.0, markov_state, False, False)

    if check_crowding and (sym_u in _CRYPTO_Z2_SET) and (top_ls is not None):
        if is_short and top_ls < Z2_CROWDING_SHORT_TOP_LS:
            return (False, 0.0, markov_state, markov_fav, False)
        if (not is_short) and top_ls > Z2_CROWDING_LONG_TOP_LS:
            return (False, 0.0, markov_state, markov_fav, False)

    is_a_plus = bool(ema_aligned and (markov_fav or crowd_ok))
    risk_mult = Z2_A_PLUS_RISK_MULT if is_a_plus else (Z2_STD_RISK_MULT if ema_aligned else Z2_COUNTER_EMA_RISK_MULT)
    return (True, risk_mult, markov_state, markov_fav, is_a_plus)


def scan_symbol_z2_state(
    sym: str,
    now_ts: int | None = None,
    *,
    apply_allowlist: bool | None = None,
    narrative_bias: str | None = None,
    allow_sqz: bool | None = None,
    enabled: bool = True,
    markov_bidir: bool | None = None,
    tp_r_mult: float | None = None,
    trail_kwargs: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Scan closed 30m candles for Z>2 + BOS signals, gated by JSON narrative, Markov regime, and toggle."""
    empty: dict[str, Any] = {
        "sym": _clean_z2_symbol(sym),
        "signals": [],
        "watches": [],
        "lastClosedAt": None,
        "allowedSide": None,
        "ema233": 0.0,
        "price": 0.0,
        "enabled": bool(enabled),
    }
    sym_u = empty["sym"]
    if not enabled:
        return {**empty, "filteredReason": "DISABLED_BY_TOGGLE"}
    if not is_z2_eligible_symbol(sym_u):
        return empty
    scan_sides: tuple[str, ...] = allowed_z2_sides(sym_u, apply_allowlist=apply_allowlist)
    if not scan_sides:
        return empty
    now_i = int(time.time() if now_ts is None else now_ts)
    feed = build_spike_feed_payload(sym_u, tf="30m", window="14d")
    if feed.get("stale") or not feed.get("ok"):
        return {**empty, "dataUnavailable": True}
    if feed.get("klineFallback"):
        # A substitute kline venue prices bars and synthetic liquidations off a market the order
        # is not routed to.  It may display, but it must not arm watches or confirm entries.
        return {**empty, "dataUnavailable": True, "filteredReason": "FEED_FALLBACK"}
    eff_narr = narrative_bias
    eff_sqz = allow_sqz
    eff_enabled = bool(enabled)
    eff_markov = bool(markov_bidir) if markov_bidir is not None else bool(feed.get("markovBidir", False))
    if eff_narr is None and feed.get("narrativeOnly"):
        eff_narr = str(feed.get("narrative") or "NONE").strip().upper()
        if eff_sqz is None:
            eff_sqz = bool(feed.get("allowSqz", False))
        if feed.get("narrativeEnabled") is False:
            eff_enabled = False
    candles: list[dict[str, Any]] = feed.get("candles") or []
    trend_raw: list[dict[str, Any]] = feed.get("trendCandles") or []
    cutoff = min(int(feed.get("generatedAt") or now_i), now_i)

    legend_eval = None
    if candles and not is_fx_symbol(sym_u):
        _leg_cache: dict[str, Any] = {}

        def _lazy_legend_eval(spk_i: int, cfm_i: int, sd: str) -> dict[str, Any]:
            try:
                if "loaded" not in _leg_cache:
                    from liquidation_terminal.server.inhouse_fp_signals import load_fp_buckets_for_window
                    bk, ft, ok_b = load_fp_buckets_for_window(sym_u, candles, bar_minutes=30)
                    _leg_cache.update({"loaded": True, "bk": bk, "ft": ft, "ok": ok_b})
                if not _leg_cache.get("ok"):
                    return {"available": False, "veto": False, "boost_a_plus": False, "aligned_badges": [], "status": "UNAVAILABLE"}
                from liquidation_terminal.server.inhouse_fp_signals import evaluate_legend_z2_confluence
                return evaluate_legend_z2_confluence(
                    sym_u, candles, spk_i, cfm_i, sd,
                    bar_minutes=30,
                    fp_buckets=_leg_cache["bk"],
                    fp_tick=_leg_cache["ft"],
                )
            except Exception as exc:
                log.debug("Legend eval failed for %s: %s", sym_u, exc)
                return {"available": False, "veto": False, "boost_a_plus": False, "aligned_badges": [], "status": "UNAVAILABLE"}

        legend_eval = _lazy_legend_eval

    return scan_candles_z2_state(
        sym_u,
        candles,
        trend_raw,
        cutoff,
        scan_sides=scan_sides,
        narrative_bias=eff_narr,
        allow_sqz=eff_sqz,
        enabled=eff_enabled,
        markov_bidir=eff_markov,
        legend_evaluator=legend_eval,
        tp_r_mult=tp_r_mult,
        trail_kwargs=trail_kwargs,
    )


def _advance_utc_day_vwap(
    cur_day: int,
    spv: float,
    sv: float,
    bar: dict[str, Any],
) -> tuple[int, float, float, float]:
    """Causal UTC-midnight anchored VWAP matching `calcSessionVwapBands`."""
    ts = int(bar.get("time") or bar.get("ts") or 0)
    day = ts // 86400
    if day != cur_day:
        cur_day = day
        spv = 0.0
        sv = 0.0
    hi = float(bar.get("high") or bar.get("h") or bar.get("close") or bar.get("c") or 0.0)
    lo = float(bar.get("low") or bar.get("l") or bar.get("close") or bar.get("c") or 0.0)
    cl = float(bar.get("close") or bar.get("c") or 0.0)
    tp = (hi + lo + cl) / 3.0
    vb = float(bar.get("volBase") or bar.get("volume") or 0.0)
    qv = float(bar.get("qvol") or 0.0)
    vu = float(bar.get("volUsd") or 0.0)
    if vb > 0.0:
        w = vb
    elif qv > 0.0 and tp > 0.0:
        w = qv / tp
    elif vu > 0.0 and tp > 0.0:
        w = vu / tp
    else:
        w = 1.0
    w = max(w, 1e-6)
    spv += tp * w
    sv += w
    vwap = (spv / sv) if sv > 0.0 else tp
    return cur_day, spv, sv, vwap


def _day_vwap_spike_ok(side: str, close_px: float, day_vwap: float) -> bool:
    """Short liquidations require spike Close > Day VWAP; Long liquidations < Day VWAP."""
    if day_vwap <= 0.0 or close_px <= 0.0:
        return True
    return (close_px > day_vwap) if side == "short" else (close_px < day_vwap)


def _opt_finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _vwz_confirm_ok(side: str, vwz_val: float | None) -> bool:
    """Block chasing hyper-extended moves (e.g. shorting into VWAP < -2.25 sigma)."""
    if vwz_val is None:
        return True
    return (vwz_val >= -Z2_MAX_VWZ_CHASE_EXT) if side == "short" else (vwz_val <= Z2_MAX_VWZ_CHASE_EXT)


def _day_vwap_confirm_ok(side: str, close_px: float, day_vwap: float) -> bool:
    """Long BOS entries also require confirm Close < Day VWAP (all-expense OOS validated)."""
    if side != "long" or day_vwap <= 0.0 or close_px <= 0.0:
        return True
    return close_px < day_vwap


def _pre1h_confirm_ok(
    candles: list[dict[str, Any]],
    idx: int,
    side: str,
    bar_time: int,
    close_px: float,
    atr_val: float,
) -> bool:
    """Reject chasing BOS entries after price already moved >1.5 ATR in the preceding 1h."""
    if idx < 1 or atr_val <= 0.0 or close_px <= 0.0:
        return True
    prev_close: float | None = None
    for back in (2, 1):
        j = idx - back
        if j >= 0:
            dt = bar_time - int(candles[j].get("time") or 0)
            if 0 < dt <= 2 * Z2_SPIKE_BAR_SEC + 60:
                c_px = float(candles[j].get("close") or 0.0)
                if c_px > 0.0:
                    prev_close = c_px
                    break
    if prev_close is None:
        return True
    mv_atr = ((prev_close - close_px) if side == "short" else (close_px - prev_close)) / atr_val
    return mv_atr <= Z2_MAX_PRE1H_MOVE_ATR


def scan_candles_z2_state(
    sym: str,
    candles: list[dict[str, Any]],
    trend_raw: list[dict[str, Any]],
    cutoff: int,
    *,
    scan_sides: tuple[str, ...] = ("short", "long"),
    tail_is_forming: bool = True,
    narrative_bias: str | None = None,
    allow_sqz: bool | None = None,
    enabled: bool = True,
    markov_bidir: bool = False,
    legend_evaluator: Any = None,
    tp_r_mult: float | None = None,
    trail_kwargs: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Pure in-memory Z>2 + BOS (and optional SQZ) signal scanner on pre-fetched candles."""
    use_trail = bool(trail_kwargs) and float((trail_kwargs or {}).get("be_trigger_r", float("inf"))) < float("inf")
    sym_u = _clean_z2_symbol(sym)
    narr_u = str(narrative_bias).strip().upper() if narrative_bias is not None else None
    empty: dict[str, Any] = {
        "sym": sym_u,
        "signals": [],
        "watches": [],
        "lastClosedAt": None,
        "allowedSide": None,
        "ema233": 0.0,
        "price": 0.0,
        "enabled": bool(enabled),
    }
    if not enabled:
        return {**empty, "filteredReason": "DISABLED_BY_TOGGLE"}
    if narr_u is not None:
        empty["narrative"] = narr_u
        empty["narrativeOnly"] = True
        empty["markovBidir"] = bool(markov_bidir)
        if markov_bidir:
            if narr_u == "NONE":
                return {**empty, "filteredReason": "NOT_IN_NARRATIVE"}
        else:
            if narr_u == "SHORT":
                scan_sides = tuple(s for s in scan_sides if s == "short")
            elif narr_u == "LONG":
                scan_sides = tuple(s for s in scan_sides if s == "long")
            else:
                return {**empty, "filteredReason": "MIXED_NO_TRADE" if narr_u == "MIXED" else "NOT_IN_NARRATIVE"}
    use_sqz = bool(allow_sqz) if allow_sqz is not None else (narr_u is None)
    if not scan_sides or len(candles) < 60 or ((narr_u is None or markov_bidir) and len(trend_raw) < Z2_TREND_EMA_PERIOD):
        return empty

    trend = _ema_trend_series_89(trend_raw, cutoff)
    mk_days = _build_daily_markov_states(trend_raw, cutoff)
    local_atr = _compute_local_atr14(candles)
    atrs = [
        (float(c.get("atr") or 0.0) if float(c.get("atr") or 0.0) > 0.0 else float(la or 0.0))
        for c, la in zip(candles, local_atr)
    ]
    vol_comps = _compute_vol_comp_series(candles)
    cusum_ups = _compute_cusum_up_series(candles)
    ema1h_233 = _compute_1h_ema233_series(candles, 233)
    is_crypto_sym = sym_u in _CRYPTO_Z2_SET
    if is_crypto_sym:
        kurt48_arr = compute_causal_kurtosis_series(candles)
        hurst48_arr = compute_causal_hurst_vr4_series(candles)
        hawkes_arr = compute_causal_hawkes_series(candles)
        vpin_arr = compute_causal_vpin_rank_series(candles)
        ema21_arr = compute_causal_ema_series(
            [float(c.get("c") or c.get("close") or 0.0) for c in candles], 21
        )
    else:
        kurt48_arr = []
        hurst48_arr = []
        hawkes_arr = []
        vpin_arr = []
        ema21_arr = []
    watches: dict[str, dict[str, Any]] = {}
    sqz_watches: dict[str, dict[str, Any]] = {}
    last_sqz_bar: dict[str, int] = {}
    signals: list[dict[str, Any]] = []
    open_indices: list[int] = []
    trend_idx = -1
    mk_idx = -1
    last_closed_at: int | None = None
    vw_day = -1
    vw_spv = 0.0
    vw_sv = 0.0

    end_idx = (
        len(candles) - 1
        if (tail_is_forming and candles[-1].get("isClosed") is not True)
        else len(candles)
    )
    for idx in range(end_idx):
        bar = candles[idx]
        b_time = int(bar.get("time") or 0)
        confirm_at = b_time + Z2_SPIKE_BAR_SEC
        if confirm_at > cutoff:
            break
        if bar.get("isClosed") is False:
            continue
        if last_closed_at is not None and b_time != last_closed_at:
            watches.clear()
            sqz_watches.clear()
            last_sqz_bar.clear()
            gap_sec = b_time - last_closed_at
            if gap_sec < 0:
                open_indices.clear()
            if gap_sec < 0 or gap_sec > 72 * 3600:
                vw_day = -1
                vw_spv = 0.0
                vw_sv = 0.0
        last_closed_at = confirm_at
        vw_day, vw_spv, vw_sv, b_day_vwap = _advance_utc_day_vwap(vw_day, vw_spv, vw_sv, bar)

        while trend_idx + 1 < len(trend) and trend[trend_idx + 1]["closeAt"] <= confirm_at:
            trend_idx += 1
        htf = trend[trend_idx] if trend_idx >= 0 else None
        has_fresh_trend = bool(htf and confirm_at - htf["closeAt"] <= 2 * Z2_TREND_BAR_SEC)
        b_open = float(bar.get("open") or 0.0)
        b_close = float(bar.get("close") or 0.0)
        b_high = float(bar.get("high") or 0.0)
        b_low = float(bar.get("low") or 0.0)
        b_day = b_time // 86400
        while mk_idx + 1 < len(mk_days) and mk_days[mk_idx + 1]["day"] < b_day:
            mk_idx += 1
        prior_mk_state = mk_days[mk_idx]["state"] if mk_idx >= 0 else None
        raw_htf_bear = bool(has_fresh_trend and htf["close"] < htf["ema"] and b_close < htf["ema"]) if htf else False
        raw_htf_bull = bool(has_fresh_trend and htf["close"] > htf["ema"] and b_close > htf["ema"]) if htf else False
        use_bidir_htf = (narr_u is None) or markov_bidir
        is_bear = raw_htf_bear if use_bidir_htf else (narr_u == "SHORT" and raw_htf_bear)
        is_bull = raw_htf_bull if use_bidir_htf else (narr_u == "LONG" and raw_htf_bull)

        if open_indices:
            still_open: list[int] = []
            for o_idx in open_indices:
                act = signals[o_idx]
                is_long = act["side"] == "long"
                d_sign = 1.0 if is_long else -1.0
                orig_sl = float(act["sl"])
                cur_sl = float(act.get("trailSl") or orig_sl)
                best_px = float(act.get("bestPx") or act["confirmClose"])
                dist = max(abs(act["confirmClose"] - orig_sl), 1e-9)
                hit_sl = (b_low <= cur_sl) if is_long else (b_high >= cur_sl)
                if hit_sl:
                    gap_filled = (b_open > 0.0) and ((b_open < cur_sl) if is_long else (b_open > cur_sl))
                    exit_px = (min(b_open, cur_sl) if is_long else max(b_open, cur_sl)) if b_open > 0.0 else cur_sl
                    if abs(cur_sl - orig_sl) <= 1e-12:
                        real_r = round(((exit_px - act["confirmClose"]) * d_sign) / dist, 4) if gap_filled else -1.0
                    else:
                        real_r = round(((exit_px - act["confirmClose"]) * d_sign) / dist, 4)
                    adv_px_sl = min(b_low, exit_px) if is_long else max(b_high, exit_px)
                    act["maeR"] = min(float(act["maeR"]), ((adv_px_sl - act["confirmClose"]) * d_sign) / dist, real_r)
                    act["tradeStatus"] = "SUDO_TP" if (act["sudoTpHit"] or real_r >= 0.0) else "SL"
                    act["exitAt"] = confirm_at
                    act["exitPrice"] = exit_px
                    act["realizedR"] = real_r
                    act["lastTfCts"] = confirm_at
                    act["trailSl"] = cur_sl
                    act["bestPx"] = best_px
                    act["trailActive"] = use_trail
                    continue
                adv_px = b_low if is_long else b_high
                adv_r = min(0.0, ((adv_px - act["confirmClose"]) * d_sign) / dist)
                act["maeR"] = min(float(act["maeR"]), adv_r)
                fav_px = b_high if is_long else b_low
                fav_r = ((fav_px - act["confirmClose"]) * d_sign) / dist
                if fav_r > act["maxR"]:
                    act["maxR"] = fav_r
                if (not act["sudoTpHit"]) and act["maxR"] >= Z2_SUDO_TP_R:
                    act["sudoTpHit"] = True
                    act["sudoTpAt"] = confirm_at
                hit_tp = (b_high >= act["tp2r"]) if is_long else (b_low <= act["tp2r"])
                if hit_tp:
                    tp_r_act = float(act.get("tpRMult") or Z2_TP_R)
                    act["tradeStatus"] = "TP"
                    act["sudoTpHit"] = True
                    act["sudoTpAt"] = act["sudoTpAt"] or confirm_at
                    act["maxR"] = max(act["maxR"], tp_r_act)
                    act["exitAt"] = confirm_at
                    act["exitPrice"] = act["tp2r"]
                    act["realizedR"] = tp_r_act
                    act["lastTfCts"] = confirm_at
                    act["trailSl"] = cur_sl
                    act["bestPx"] = best_px
                    act["trailActive"] = use_trail
                    continue
                if use_trail and trail_kwargs is not None:
                    from liquidation_terminal.engine.z2_live_executor import compute_z2_runner_trail_sl

                    eff_atr_act = float(act.get("atr") or 0.0) or (b_atr if b_atr > 0.0 else dist / Z2_SL_ATR_MULT)
                    next_sl, next_max_r, next_best_px, _ = compute_z2_runner_trail_sl(
                        act["side"],
                        act["confirmClose"],
                        orig_sl,
                        cur_sl,
                        best_px,
                        eff_atr_act,
                        fav_px,
                        max_r_seen=float(act["maxR"]),
                        **trail_kwargs,
                    )
                    act["trailSl"] = next_sl
                    act["maxR"] = next_max_r
                    act["bestPx"] = next_best_px
                    act["trailActive"] = True
                act["lastTfCts"] = confirm_at
                still_open.append(o_idx)
            open_indices = still_open

        b_atr = float(atrs[idx] or 0.0)
        if b_atr <= 0.0:
            b_atr = max(b_high - b_low, b_close * 0.002)
        bar_rng_atr = (b_high - b_low) / max(b_atr, 1e-12)
        bar_vol_z = _bar_log_vol_z(candles, idx, SQZ_VOL_LOOKBACK)
        raw_d_e233_atr = (
            abs(b_close - float(htf["ema"])) / max(b_atr, 1e-12)
            if (htf and htf["ema"] > 0.0)
            else None
        )
        d_e233_atr = raw_d_e233_atr if raw_d_e233_atr is not None else 999.0
        d_e233_pct = (
            abs(float(htf["ema"]) - b_close) / max(b_close, 1e-12)
            if (htf and htf["ema"] > 0.0 and b_close > 0.0)
            else None
        )
        b_h1_e233 = ema1h_233[idx] if idx < len(ema1h_233) else None
        b_cusum_up = cusum_ups[idx] if idx < len(cusum_ups) else 0.0

        cur_z2: dict[str, dict[str, Any]] = {}
        scores = bar.get("strategyZ")
        if not isinstance(scores, dict) or scores.get("version") != Z2_SCORE_VERSION:
            scores = score_z2_bar(candles, idx)
        enforce_liq_floor = (sym_u in _MIN_LIQ_USD_Z2_SET) and (str(bar.get("liqSource") or "") != "fx_swept_pools")
        min_liq_usd = Z2_INDEX_MIN_LIQ_USD if sym_u in _INDEX_Z2_SET else Z2_CRYPTO_MIN_LIQ_USD
        for side in scan_sides:
            score = scores.get(side)
            min_z = Z2_MIN_Z_BY_SIDE.get(side, Z2_SHORT_MIN_Z)
            liq_usd_v = float(bar.get(Z2_VALUE_FIELDS[side]) or 0.0)
            mod_z_raw = score.get("modZ") if isinstance(score, dict) else None
            mod_z_ok = True
            if side == "short" and mod_z_raw is not None:
                try:
                    mv = float(mod_z_raw)
                    mod_z_ok = (not math.isfinite(mv)) or (mv > Z2_SHORT_MIN_MOD_Z)
                except Exception:
                    mod_z_ok = True
            if (
                score
                and score["eligible"]
                and (not enforce_liq_floor or liq_usd_v >= min_liq_usd)
                and score["z"] > min_z
                and mod_z_ok
                and _day_vwap_spike_ok(side, b_close, b_day_vwap)
            ):
                cur_z2[side] = {
                    "ts": b_time, "high": b_high, "low": b_low,
                    "z": score["z"], "modZ": (float(mod_z_raw) if mod_z_raw is not None else None),
                    "usd": liq_usd_v,
                    "dayVwap": round(b_day_vwap, 6),
                }

        fr_val = _opt_finite_float(bar.get("fr"))
        b_vwz = _opt_finite_float(bar.get("vwz"))
        b_top_ls = _opt_finite_float(bar.get("topLs"))

        fr_bps_v = round(fr_val * 10000.0, 3) if fr_val is not None else None
        prev_atrp = _atr_percentile(atrs, idx - 1, SQZ_ATRP_LOOKBACK) if idx >= 1 else None
        sqz_lo8 = (
            min(float(candles[k].get("low") or b_low) for k in range(idx - SQZ_BREAK_LOOKBACK, idx))
            if idx >= SQZ_BREAK_LOOKBACK
            else None
        )
        sqz_hi8 = (
            max(float(candles[k].get("high") or b_high) for k in range(idx - SQZ_BREAK_LOOKBACK, idx))
            if idx >= SQZ_BREAK_LOOKBACK
            else None
        )

        for s_side in scan_sides:
            is_short = s_side == "short"
            trend_ok = is_bear if is_short else is_bull

            # Edge 1: PM288 Day-VWAP Upgraded Z2 (Close +- 2.25 ATR SL, 3.5R TP, <=12b, E233<=25 ATR)
            z2_confirmed = False
            w = watches.get(s_side)
            if w:
                bars_ago = (b_time - w["spikeAt"]) / Z2_SPIKE_BAR_SEC
                broke = (b_close < w["spikeLow"]) if is_short else (b_close > w["spikeHigh"])
                mk_ok, risk_mult, mk_state, mk_fav, mk_aplus = _markov_entry_gate_and_mult(
                    sym_u, s_side, True, markov_bidir, prior_mk_state, b_top_ls
                )
                if (
                    bars_ago <= Z2_CONFIRMATION_BARS
                    and broke
                    and trend_ok
                    and mk_ok
                    and (d_e233_atr <= Z2_MAX_EMA233_ATR or (is_short and b_h1_e233 is not None and b_close < b_h1_e233))
                    and (bar_vol_z is None or bar_vol_z >= Z2_CONFIRM_MIN_VOL_Z)
                    and _day_vwap_confirm_ok(s_side, b_close, b_day_vwap)
                    and _vwz_confirm_ok(s_side, b_vwz)
                    and _pre1h_confirm_ok(candles, idx, s_side, b_time, b_close, b_atr)
                ):
                    watches.pop(s_side, None)
                    spk_i_raw = w.get("spikeIdx")
                    spk_i = int(spk_i_raw) if spk_i_raw is not None else -1
                    if spk_i < 0:
                        spk_t = int(w.get("spikeAt") or 0)
                        for k_look in range(max(0, idx - Z2_CONFIRMATION_BARS - 2), idx + 1):
                            if int(candles[k_look].get("time") or candles[k_look].get("ts") or 0) == spk_t:
                                spk_i = k_look
                                break
                    leg_info: dict[str, Any] = {}
                    if legend_evaluator is not None and spk_i >= 0:
                        leg_info = dict(legend_evaluator(spk_i, idx, s_side) or {})
                    if leg_info.get("veto"):
                        continue
                    spk_cusum = cusum_ups[spk_i] if (0 <= spk_i < len(cusum_ups)) else b_cusum_up
                    is_rescue_1h = False
                    sleeve_tag = "Z2_CORE"
                    if is_short and d_e233_pct is not None and d_e233_pct > Z2_MAX_EMA233_PCT:
                        if b_h1_e233 is not None and b_close < b_h1_e233 and spk_cusum >= Z2_CUSUM_RESCUE_MIN:
                            is_rescue_1h = True
                            sleeve_tag = "Z2_RESCUE1H"
                        else:
                            continue
                    elif d_e233_atr > Z2_MAX_EMA233_ATR and not is_short:
                        continue
                    entry = b_close
                    sl = (entry + Z2_SL_ATR_MULT * b_atr) if is_short else (entry - Z2_SL_ATR_MULT * b_atr)
                    risk = abs(sl - entry)
                    if risk > 0.0:
                        eff_tp_r = float(tp_r_mult) if (tp_r_mult is not None and float(tp_r_mult) > 0.0) else Z2_TP_R
                        tp2r = (entry - eff_tp_r * risk) if is_short else (entry + eff_tp_r * risk)
                        htf_raw_ok = (raw_htf_bear if is_short else raw_htf_bull)
                        ema_aligned = True if htf_raw_ok is None else bool(htf_raw_ok)
                        crowd_ok = bool(
                            (is_short and b_top_ls is not None and b_top_ls >= Z2_CROWDING_SHORT_TOP_LS)
                            or ((not is_short) and b_top_ls is not None and b_top_ls <= Z2_CROWDING_LONG_TOP_LS)
                        )
                        _, eff_risk_mult, _, _, eff_aplus = _markov_entry_gate_and_mult(
                            sym_u, s_side, ema_aligned, markov_bidir, prior_mk_state, b_top_ls
                        )
                        leg_boost = bool(leg_info.get("boost_a_plus"))
                        if leg_boost:
                            eff_aplus = True
                            eff_risk_mult = max(float(eff_risk_mult), Z2_A_PLUS_RISK_MULT)
                        b_vol_comp = vol_comps[idx] if idx < len(vol_comps) else None
                        b_atr_pct = (b_atr / entry) if (entry > 0.0 and b_atr > 0.0) else None
                        b_atrp60 = _atr_percentile(atrs, idx, SQZ_ATRP_LOOKBACK)
                        b_kurt48 = kurt48_arr[idx] if idx < len(kurt48_arr) else None
                        b_hurst48 = hurst48_arr[idx] if idx < len(hurst48_arr) else None
                        b_ema21_dist_atr = (
                            (entry - ema21_arr[idx]) / max(b_atr, 1e-12)
                            if (idx < len(ema21_arr) and ema21_arr[idx] > 0.0)
                            else None
                        )
                        c_24_idx = max(0, idx - 48)
                        c_24_px = float(candles[c_24_idx].get("close") or candles[c_24_idx].get("c") or entry)
                        b_ret24_atr = (entry - c_24_px) / max(b_atr, 1e-12)
                        b_spk_oi_chg1b = (
                            candles[spk_i].get("oiChgPct")
                            if (0 <= spk_i < len(candles))
                            else None
                        )
                        b_hawkes_ratio = hawkes_arr[idx] if idx < len(hawkes_arr) else None
                        b_vpin_rank = vpin_arr[idx] if idx < len(vpin_arr) else None
                        meta_res = score_crypto_meta_and_physics(
                            is_crypto=is_crypto_sym,
                            side=s_side,
                            z_score=float(w["zScore"]),
                            vol_z=w.get("volZ"),
                            bos_delay_bars=float(bars_ago),
                            d_ema233_atr=raw_d_e233_atr,
                            atr_pct=b_atr_pct,
                            atrp60=b_atrp60,
                            vol_comp=b_vol_comp,
                            kurt48=b_kurt48,
                            hurst48=b_hurst48,
                            vwz=b_vwz,
                            ema21_dist_atr=b_ema21_dist_atr,
                            ret24_atr=b_ret24_atr,
                            fr_bps=fr_bps_v,
                            top_ls=b_top_ls,
                            spk_oi_chg1b=b_spk_oi_chg1b,
                            hawkes_ratio=b_hawkes_ratio,
                            vpin_rank=b_vpin_rank,
                            markov_aligned=mk_fav,
                        )
                        if meta_res["boostAPlus"]:
                            eff_aplus = True
                            eff_risk_mult = max(float(eff_risk_mult), Z2_A_PLUS_RISK_MULT)
                        elif markov_bidir and (not eff_aplus) and (meta_res["lowConf"] or meta_res.get("oiFlushExhausted")):
                            eff_risk_mult = min(float(eff_risk_mult), 0.72)
                        signals.append({
                            "sym": sym_u,
                            "side": s_side,
                            "setupTag": "Z2",
                            "slAtrMult": Z2_SL_ATR_MULT,
                            "tpRMult": eff_tp_r,
                            "volZ": w.get("volZ"),
                            "volComp": round(float(b_vol_comp), 4) if b_vol_comp is not None else None,
                            "atrPct": round(float(b_atr_pct), 6) if b_atr_pct is not None else None,
                            "kurt48": round(float(b_kurt48), 4) if b_kurt48 is not None else None,
                            "hurst48": round(float(b_hurst48), 4) if b_hurst48 is not None else None,
                            "physScore": meta_res["physScore"],
                            "metaProb": meta_res["metaProb"],
                            "metaTier": meta_res["metaTier"],
                            "hfAligned": meta_res["hfAligned"],
                            "spkOiChg1b": round(float(b_spk_oi_chg1b), 4) if b_spk_oi_chg1b is not None else None,
                            "oiFlowState": meta_res["oiFlowState"],
                            "hawkesRatio": meta_res.get("hawkesRatio"),
                            "hawkesBurst": meta_res.get("hawkesBurst", False),
                            "vpinRank": meta_res.get("vpinRank"),
                            "vpinElevated": meta_res.get("vpinElevated", False),
                            "vpinMarkovOk": meta_res.get("vpinMarkovOk", True),
                            "dayVwap": round(b_day_vwap, 6),
                            "vwz": round(b_vwz, 3) if b_vwz is not None else None,
                            "topLs": round(b_top_ls, 4) if b_top_ls is not None else None,
                            "crowdingAligned": crowd_ok,
                            "ema233Aligned": ema_aligned,
                            "dEma233Atr": round(raw_d_e233_atr, 2) if raw_d_e233_atr is not None else None,
                            "dEma233Pct": round(float(d_e233_pct) * 100.0, 2) if d_e233_pct is not None else None,
                            "cusumUp": round(float(spk_cusum), 2),
                            "rescue1h": bool(is_rescue_1h),
                            "sleeve": sleeve_tag,
                            "markovState": mk_state,
                            "markovAligned": mk_fav,
                            "legendAligned": leg_boost,
                            "legendStatus": str(leg_info.get("status") or "UNAVAILABLE"),
                            "legendBadges": list(leg_info.get("aligned_badges") or []),
                            "convictionTier": "A+" if eff_aplus else "A",
                            "riskMult": eff_risk_mult,
                            "spikeAt": w["spikeAt"],
                            "confirmBarAt": b_time,
                            "confirmedAt": confirm_at,
                            "confirmClose": entry,
                            "sl": sl,
                            "tp2r": tp2r,
                            "atr": b_atr,
                            "zScore": w["zScore"],
                            "modZScore": w.get("modZScore"),
                            "liquidationUsd": w["liquidationUsd"],
                            "liqSource": str(w.get("liqSource") or bar.get("liqSource") or ""),
                            "bosDelayBars": round(float(bars_ago), 2),
                            "firstSeenTs": int(confirm_at),
                            "fr": round(fr_val, 8) if fr_val is not None else None,
                            "frBps": fr_bps_v,
                            "tradeStatus": "RUNNING",
                            "maxR": 0.0,
                            "maeR": 0.0,
                            "trailSl": sl,
                            "bestPx": entry,
                            "lastTfCts": confirm_at,
                            "trailActive": use_trail,
                            "sudoTpHit": False,
                            "sudoTpAt": None,
                            "exitAt": None,
                            "exitPrice": None,
                            "realizedR": None,
                        })
                        open_indices.append(len(signals) - 1)
                        z2_confirmed = True
                elif (not trend_ok) or bars_ago >= Z2_CONFIRMATION_BARS or broke:
                    watches.pop(s_side, None)

            if (not z2_confirmed) and trend_ok and s_side in cur_z2:
                has_active_watch = s_side in watches
                min_vol_z = 0.0 if has_active_watch else Z2_MIN_VOL_Z
                vol_ok = bar_vol_z is not None and bar_vol_z >= min_vol_z
                w_mk_ok, w_risk_mult, w_mk_state, _, w_mk_aplus = _markov_entry_gate_and_mult(
                    sym_u, s_side, True, markov_bidir, prior_mk_state, b_top_ls, check_crowding=False
                )
                w_e233_ok = (
                    ((d_e233_pct is not None and d_e233_pct <= Z2_MAX_EMA233_PCT) or (b_h1_e233 is not None and b_close < b_h1_e233 and b_cusum_up >= Z2_CUSUM_RESCUE_MIN))
                    if is_short
                    else (d_e233_atr <= Z2_MAX_EMA233_ATR)
                )
                if w_mk_ok and (Z2_MAX_SPK_RANGE_ATR is None or bar_rng_atr < Z2_MAX_SPK_RANGE_ATR) and vol_ok and w_e233_ok:
                    z2 = cur_z2[s_side]
                    w_vol_comp = vol_comps[idx] if idx < len(vol_comps) else None
                    w_atr_pct = (b_atr / b_close) if (b_close > 0.0 and b_atr > 0.0) else None
                    watches[s_side] = {
                        "sym": sym_u,
                        "side": s_side,
                        "liqSide": s_side,
                        "setupTag": "Z2",
                        "slAtrMult": Z2_SL_ATR_MULT,
                        "tpRMult": float(tp_r_mult) if (tp_r_mult is not None and float(tp_r_mult) > 0.0) else Z2_TP_R,
                        "volZ": round(bar_vol_z, 2) if bar_vol_z is not None else 0.0,
                        "volComp": round(float(w_vol_comp), 4) if w_vol_comp is not None else None,
                        "atrPct": round(float(w_atr_pct), 6) if w_atr_pct is not None else None,
                        "dayVwap": z2["dayVwap"],
                        "spikeAt": z2["ts"],
                        "spikeIdx": idx,
                        "spikeHigh": z2["high"],
                        "spikeLow": z2["low"],
                        "zScore": round(float(z2["z"]), 2),
                        "modZScore": round(float(z2["modZ"]), 2) if z2.get("modZ") is not None else None,
                        "liquidationUsd": float(z2["usd"]),
                        "liqSource": str(bar.get("liqSource") or ""),
                        "atr": b_atr,
                        "ema233": float(htf["ema"]) if htf else 0.0,
                        "frBps": fr_bps_v,
                        "markovState": w_mk_state,
                        "convictionTier": "A+" if w_mk_aplus else "A",
                        "riskMult": w_risk_mult,
                    }

            if not use_sqz:
                sqz_watches.pop(s_side, None)
                continue

            # Edge 2: Uncorrelated SQZ (30m ATR60p <= 0.30 + VolZ >= 1.0 + Rng < 2.25 ATR + 8-bar Break along 4H E233)
            has_open_sqz = any(
                signals[o_i].get("setupTag") == "SQZ" and signals[o_i].get("side") == s_side
                for o_i in open_indices
            )
            cool_ok = (idx - last_sqz_bar.get(s_side, -9999)) >= SQZ_COOLDOWN_BARS
            if (
                trend_ok
                and not has_open_sqz
                and cool_ok
                and prev_atrp is not None
                and prev_atrp <= SQZ_ATRP_MAX
                and bar_vol_z is not None
                and bar_vol_z >= SQZ_MIN_VOL_Z
                and bar_rng_atr < SQZ_MAX_RANGE_ATR
                and sqz_lo8 is not None
                and sqz_hi8 is not None
            ):
                sqz_broke = (b_close < sqz_lo8) if is_short else (b_close > sqz_hi8)
                if sqz_broke:
                    last_sqz_bar[s_side] = idx
                    sqz_watches.pop(s_side, None)
                    entry_s = b_close
                    sl_s = (entry_s + SQZ_SL_ATR_MULT * b_atr) if is_short else (entry_s - SQZ_SL_ATR_MULT * b_atr)
                    risk_s = abs(sl_s - entry_s)
                    if risk_s > 0.0:
                        tp_s = (entry_s - SQZ_TP_R * risk_s) if is_short else (entry_s + SQZ_TP_R * risk_s)
                        signals.append({
                            "sym": sym_u,
                            "side": s_side,
                            "setupTag": "SQZ",
                            "slAtrMult": SQZ_SL_ATR_MULT,
                            "tpRMult": SQZ_TP_R,
                            "atrp": round(prev_atrp, 3),
                            "volZ": round(bar_vol_z, 2),
                            "spikeAt": b_time,
                            "spikeHigh": sqz_hi8,
                            "spikeLow": sqz_lo8,
                            "confirmBarAt": b_time,
                            "confirmedAt": confirm_at,
                            "confirmClose": entry_s,
                            "sl": sl_s,
                            "tp2r": tp_s,
                            "atr": b_atr,
                            "zScore": round(bar_vol_z, 2),
                            "liquidationUsd": 0.0,
                            "fr": round(fr_val, 8) if fr_val is not None else None,
                            "frBps": fr_bps_v,
                            "tradeStatus": "RUNNING",
                            "maxR": 0.0,
                            "maeR": 0.0,
                            "trailSl": sl_s,
                            "bestPx": entry_s,
                            "lastTfCts": confirm_at,
                            "trailActive": use_trail,
                            "sudoTpHit": False,
                            "sudoTpAt": None,
                            "exitAt": None,
                            "exitPrice": None,
                            "realizedR": None,
                        })
                        open_indices.append(len(signals) - 1)
                        continue

            cur_atrp = _atr_percentile(atrs, idx, SQZ_ATRP_LOOKBACK)
            next_cool_ok = ((idx + 1) - last_sqz_bar.get(s_side, -9999)) >= SQZ_COOLDOWN_BARS
            if (
                trend_ok
                and not has_open_sqz
                and next_cool_ok
                and cur_atrp is not None
                and cur_atrp <= SQZ_ATRP_MAX
                and idx + 1 >= SQZ_BREAK_LOOKBACK
            ):
                w_lo8 = min(float(candles[k].get("low") or b_low) for k in range(idx - SQZ_BREAK_LOOKBACK + 1, idx + 1))
                w_hi8 = max(float(candles[k].get("high") or b_high) for k in range(idx - SQZ_BREAK_LOOKBACK + 1, idx + 1))
                sqz_watches[s_side] = {
                    "sym": sym_u,
                    "side": s_side,
                    "liqSide": s_side,
                    "setupTag": "SQZ",
                    "slAtrMult": SQZ_SL_ATR_MULT,
                    "tpRMult": SQZ_TP_R,
                    "atrp": round(cur_atrp, 3),
                    "spikeAt": b_time,
                    "spikeHigh": w_hi8,
                    "spikeLow": w_lo8,
                    "zScore": round(cur_atrp * 100.0, 1),
                    "liquidationUsd": 0.0,
                    "atr": b_atr,
                    "ema233": float(htf["ema"]) if htf else 0.0,
                    "frBps": fr_bps_v,
                }
            else:
                sqz_watches.pop(s_side, None)

    # Evaluate already-confirmed open trades against forming bar candles[-1] (never opening new entries intrabar)
    # Match TypeScript: only advance on an actual forming bar (`tail_is_forming` & `end_idx < len(candles)` & `isClosed === False`),
    # so closed-tail feeds never double-evaluate the confirmation candle as its own forming bar.
    if tail_is_forming and open_indices and candles and end_idx < len(candles) and candles[-1].get("isClosed") is False:
        forming = candles[-1]
        f_ts = int(forming.get("time") or 0)
        if f_ts > 0 and f_ts <= cutoff:
            hi = float(forming.get("high") or 0.0)
            lo = float(forming.get("low") or 0.0)
            cl = float(forming.get("close") or 0.0)
            if hi > 0.0 and lo > 0.0 and cl > 0.0:
                for o_idx in open_indices:
                    act = signals[o_idx]
                    res_f = evaluate_bar_bracket_progression(
                        side=act["side"],
                        entry_px=act["confirmClose"],
                        sl_px=act["sl"],
                        tp_px=act["tp2r"],
                        candles=[forming],
                        start_after_bar_ts=int(act["confirmBarAt"]),
                        last_eval_cts=0,
                        initial_max_r=float(act["maxR"]),
                        initial_mae_r=float(act["maeR"]),
                        initial_sudo_hit=bool(act["sudoTpHit"]),
                        initial_sudo_ts=act["sudoTpAt"],
                        now_ts=cutoff,
                        trail_kwargs=trail_kwargs,
                        closed_atr=float(act.get("atr") or 0.0),
                        initial_trail_sl=float(act.get("trailSl") or act["sl"]),
                        initial_best_px=float(act.get("bestPx") or act["confirmClose"]),
                    )
                    act["maxR"] = res_f["max_r"]
                    act["maeR"] = res_f["mae_r"]
                    act["sudoTpHit"] = res_f["sudo_tp_hit"]
                    act["sudoTpAt"] = res_f["sudo_tp_ts"]
                    act["trailSl"] = res_f.get("trail_sl", act.get("trailSl") or act["sl"])
                    act["bestPx"] = res_f.get("best_px", act.get("bestPx") or act["confirmClose"])
                    if use_trail:
                        act["trailActive"] = True
                    if res_f["resolved"]:
                        reason_f = str(res_f["exit_reason"])
                        act["tradeStatus"] = "TP" if reason_f == "FULL_TP_HIT" else ("SUDO_TP" if reason_f == "SUDO_TP_HIT" else "SL")
                        act["exitAt"] = res_f["closed_ts"]
                        act["exitPrice"] = res_f["exit_price"]
                        act["realizedR"] = res_f["realized_r"]

    # Forming-bar Z>2 preview watches only (never confirm BOS entries intrabar)
    if tail_is_forming and candles and candles[-1].get("isClosed") is False:
        f_idx = len(candles) - 1
        f_bar = candles[f_idx]
        f_ts = int(f_bar.get("time") or 0)
        if 0 < f_ts <= cutoff < f_ts + Z2_SPIKE_BAR_SEC:
            f_htf = trend[trend_idx] if trend_idx >= 0 else None
            f_has_fresh_trend = bool(f_htf and cutoff - f_htf["closeAt"] <= 2 * Z2_TREND_BAR_SEC)
            f_close = float(f_bar.get("close") or 0.0)
            f_high = float(f_bar.get("high") or 0.0)
            f_low = float(f_bar.get("low") or 0.0)
            f_atr = float(atrs[f_idx] or 0.0)
            if f_atr <= 0.0:
                f_atr = max(f_high - f_low, f_close * 0.002)
            f_rng_atr = (f_high - f_low) / max(f_atr, 1e-12)
            elapsed_frac = max(0.25, min(1.0, (cutoff - f_ts) / float(Z2_SPIKE_BAR_SEC)))
            f_proj_qvol = float(f_bar.get("qvol") or 0.0) / elapsed_frac
            f_vol_z = _bar_log_vol_z(candles, f_idx, SQZ_VOL_LOOKBACK, cur_qvol_override=f_proj_qvol)
            f_d_e233_atr = (
                abs(f_close - float(f_htf["ema"])) / max(f_atr, 1e-12)
                if (f_htf and f_htf["ema"] > 0.0)
                else 999.0
            )
            f_d_e233_pct = (
                abs(float(f_htf["ema"]) - f_close) / max(f_close, 1e-12)
                if (f_htf and f_htf["ema"] > 0.0 and f_close > 0.0)
                else None
            )
            f_h1_e233 = ema1h_233[f_idx] if f_idx < len(ema1h_233) else None
            f_cusum_up = cusum_ups[f_idx] if f_idx < len(cusum_ups) else 0.0
            f_day = f_ts // 86400
            f_mk_idx = mk_idx
            while f_mk_idx + 1 < len(mk_days) and mk_days[f_mk_idx + 1]["day"] < f_day:
                f_mk_idx += 1
            f_prior_mk_state = mk_days[f_mk_idx]["state"] if f_mk_idx >= 0 else None
            f_raw_bear = bool(f_has_fresh_trend and f_htf["close"] < f_htf["ema"] and f_close < f_htf["ema"])
            f_raw_bull = bool(f_has_fresh_trend and f_htf["close"] > f_htf["ema"] and f_close > f_htf["ema"])
            f_use_bidir = (narr_u is None) or markov_bidir
            f_bear = f_raw_bear if f_use_bidir else (narr_u == "SHORT" and f_raw_bear)
            f_bull = f_raw_bull if f_use_bidir else (narr_u == "LONG" and f_raw_bull)
            _, _, _, f_day_vwap = _advance_utc_day_vwap(vw_day, vw_spv, vw_sv, f_bar)
            f_scores = score_z2_bar(candles, f_idx, allow_forming=True)
            f_enforce_liq = (sym_u in _MIN_LIQ_USD_Z2_SET) and (str(f_bar.get("liqSource") or "") != "fx_swept_pools")
            f_min_liq_usd = Z2_INDEX_MIN_LIQ_USD if sym_u in _INDEX_Z2_SET else Z2_CRYPTO_MIN_LIQ_USD
            f_fr_bps = round(float(f_fr_val) * 10000.0, 3) if (f_fr_val := _opt_finite_float(f_bar.get("fr"))) is not None else None
            f_top_ls = _opt_finite_float(f_bar.get("topLs"))
            for s_side in scan_sides:
                f_trend_ok = f_bear if s_side == "short" else f_bull
                f_sc = f_scores.get(s_side)
                f_min_z = Z2_MIN_Z_BY_SIDE.get(s_side, Z2_SHORT_MIN_Z)
                f_min_vol_z = 0.0 if (s_side in watches) else Z2_MIN_VOL_Z
                f_vol_ok = f_vol_z is not None and f_vol_z >= f_min_vol_z
                f_liq_usd = float(f_bar.get(Z2_VALUE_FIELDS[s_side]) or 0.0)
                f_mod_z_raw = f_sc.get("modZ") if isinstance(f_sc, dict) else None
                f_mod_z_ok = True
                if s_side == "short" and f_mod_z_raw is not None:
                    try:
                        fmv = float(f_mod_z_raw)
                        f_mod_z_ok = (not math.isfinite(fmv)) or (fmv > Z2_SHORT_MIN_MOD_Z)
                    except Exception:
                        f_mod_z_ok = True
                f_mk_ok, f_rmult, f_mk_st, _, f_aplus = _markov_entry_gate_and_mult(
                    sym_u, s_side, True, markov_bidir, f_prior_mk_state, f_top_ls, check_crowding=False
                )
                f_e233_ok = (
                    ((f_d_e233_pct is not None and f_d_e233_pct <= Z2_MAX_EMA233_PCT) or (f_h1_e233 is not None and f_close < f_h1_e233 and f_cusum_up >= Z2_CUSUM_RESCUE_MIN))
                    if s_side == "short"
                    else (f_d_e233_atr <= Z2_MAX_EMA233_ATR)
                )
                if (
                    f_trend_ok
                    and f_mk_ok
                    and f_sc
                    and f_sc.get("eligible")
                    and (not f_enforce_liq or f_liq_usd >= f_min_liq_usd)
                    and float(f_sc.get("z") or 0.0) > f_min_z
                    and f_mod_z_ok
                    and _day_vwap_spike_ok(s_side, f_close, f_day_vwap)
                    and (Z2_MAX_SPK_RANGE_ATR is None or f_rng_atr < Z2_MAX_SPK_RANGE_ATR)
                    and f_vol_ok
                    and f_e233_ok
                ):
                    f_vol_comp = vol_comps[f_idx] if f_idx < len(vol_comps) else None
                    f_atr_pct = (f_atr / f_close) if (f_close > 0.0 and f_atr > 0.0) else None
                    watches[s_side] = {
                        "sym": sym_u,
                        "side": s_side,
                        "liqSide": s_side,
                        "setupTag": "Z2",
                        "isForming": True,
                        "slAtrMult": Z2_SL_ATR_MULT,
                        "tpRMult": float(tp_r_mult) if (tp_r_mult is not None and float(tp_r_mult) > 0.0) else Z2_TP_R,
                        "volZ": round(f_vol_z, 2) if f_vol_z is not None else 0.0,
                        "volComp": round(float(f_vol_comp), 4) if f_vol_comp is not None else None,
                        "atrPct": round(float(f_atr_pct), 6) if f_atr_pct is not None else None,
                        "dayVwap": round(f_day_vwap, 6),
                        "spikeAt": f_ts,
                        "spikeHigh": f_high,
                        "spikeLow": f_low,
                        "zScore": round(float(f_sc["z"]), 2),
                        "liquidationUsd": f_liq_usd,
                        "atr": f_atr,
                        "ema233": float(f_htf["ema"]) if f_htf else 0.0,
                        "frBps": f_fr_bps,
                        "markovState": f_mk_st,
                        "convictionTier": "A+" if f_aplus else "A",
                        "riskMult": f_rmult,
                    }

    htf_last = trend[trend_idx] if trend_idx >= 0 else None
    last_eval_bar: dict[str, Any] | None = None
    last_eval_idx = -1
    for idx_c in range(len(candles) - 1, -1, -1):
        b_cand = candles[idx_c]
        if int(b_cand.get("time") or 0) + Z2_SPIKE_BAR_SEC <= cutoff:
            last_eval_bar = b_cand
            last_eval_idx = idx_c
            break
    last_closed_bar_out: dict[str, Any] | None = None
    if last_eval_bar is not None and last_eval_idx >= 0:
        b_atr = float(atrs[last_eval_idx] or 0.0) if last_eval_idx < len(atrs) else 0.0
        if b_atr <= 0.0:
            b_atr = max(float(last_eval_bar.get("high") or 0.0) - float(last_eval_bar.get("low") or 0.0), float(last_eval_bar.get("close") or 0.0) * 0.002)
        last_closed_bar_out = {
            "bar_close_ts": int(last_eval_bar.get("time") or 0) + Z2_SPIKE_BAR_SEC,
            "high": float(last_eval_bar.get("high") or 0.0),
            "low": float(last_eval_bar.get("low") or 0.0),
            "close": float(last_eval_bar.get("close") or 0.0),
            "atr": b_atr,
        }
    trend_ready = bool(htf_last and last_closed_at is not None and last_closed_at - htf_last["closeAt"] <= 2 * Z2_TREND_BAR_SEC)
    latest_ema233 = float(htf_last["ema"]) if htf_last else 0.0
    latest_price = (
        float(last_eval_bar.get("close") or 0.0)
        if last_eval_bar
        else (float(htf_last["close"]) if htf_last else 0.0)
    )
    use_bidir_out = (narr_u is None) or markov_bidir
    allowed_side: str | None = (
        ("short" if latest_price < latest_ema233 else ("long" if latest_price > latest_ema233 else None))
        if (use_bidir_out and trend_ready and latest_ema233 > 0.0 and latest_price > 0.0)
        else (
            ("short" if narr_u == "SHORT" else ("long" if narr_u == "LONG" else None))
            if narr_u is not None
            else None
        )
    )
    latest_mk_state = mk_days[mk_idx]["state"] if mk_idx >= 0 else None
    active_watches: list[dict[str, Any]] = []
    for w_raw in [*watches.values(), *sqz_watches.values()]:
        w_side = str(w_raw.get("side") or "")
        if w_side not in scan_sides:
            continue
        if allowed_side is not None and w_side != allowed_side:
            continue
        is_s = w_side == "short"
        brk = float(w_raw["spikeLow"] if is_s else w_raw["spikeHigh"])
        w_atr = float(w_raw.get("atr") or 0.0)
        sl_mult = float(w_raw.get("slAtrMult") or Z2_SL_ATR_MULT)
        tp_mult = float(w_raw.get("tpRMult") or Z2_TP_R)
        est_sl = (brk + sl_mult * w_atr) if is_s else (brk - sl_mult * w_atr)
        risk_d = abs(brk - est_sl)
        est_tp = (brk - tp_mult * risk_d) if is_s else (brk + tp_mult * risk_d)
        active_watches.append({
            **w_raw,
            "triggerPrice": brk,
            "estSl": est_sl,
            "estTp2r": est_tp,
        })

    out_res = {
        "sym": sym_u,
        "signals": signals,
        "watches": active_watches,
        "lastClosedAt": last_closed_at,
        "lastClosedBar": last_closed_bar_out,
        "allowedSide": allowed_side,
        "ema233": latest_ema233,
        "price": latest_price,
        "markovState": latest_mk_state,
    }
    if narr_u is not None:
        out_res["narrative"] = narr_u
        out_res["narrativeOnly"] = True
        out_res["markovBidir"] = bool(markov_bidir)
    return out_res


def scan_symbol_z2_signals(
    sym: str,
    now_ts: int | None = None,
    *,
    apply_allowlist: bool | None = None,
    narrative_bias: str | None = None,
    allow_sqz: bool | None = None,
    markov_bidir: bool | None = None,
) -> list[dict[str, Any]]:
    """Scan closed 30m candles for confirmed 30m Liq Z>2 signals."""
    return scan_symbol_z2_state(
        sym,
        now_ts=now_ts,
        apply_allowlist=apply_allowlist,
        narrative_bias=narrative_bias,
        allow_sqz=allow_sqz,
        markov_bidir=markov_bidir,
    )["signals"]


class LiqZ2DryTracker:
    """Exclusive single-strategy background tracker for 30m Liq Z>2 + BOS signals."""

    def __init__(
        self,
        store: LiveTradeStore,
        symbols: list[str] | tuple[str, ...] | None = None,
        risk_usd: float = Z2_CLUSTER_CAP_USD,
        narrative_only: bool | None = False,
        *,
        markov_bidir: bool | None = None,
        enable_live_execution: bool = False,
        mt5_mod: Any = None,
        min_trade_risk_usd: float = 15.0,
        per_trade_risk_usd: float = 20.0,
        max_book_risk_usd: float | None = 120.0,
        max_open_positions: int | None = 4,
        max_spread_sl_ratio: float | None = None,
        min_eff_r: float | None = None,
        dd_limit_pct: float | None = None,
        daily_loss_halt_usd: float | None = None,
        factor_bucket_max_pos: int | None = None,
        factor_bucket_max_risk_usd: float | None = None,
        dedup_manual_legs: bool | None = None,
        signal_max_age_sec: int | None = None,
        limit_on_drift: bool | None = None,
        allow_min_lot_fallback: bool | None = None,
        min_lot_max_risk_usd: float | None = None,
        short_exit_spread_risk: bool | None = None,
        hold_bracket: bool | None = None,
        corr_cap_rho: float | None = None,
        corr_cluster_max_risk_usd: float | None = None,
        corr_hard_rho: float | None = None,
        corr_cluster_max_legs: int | None = None,
        corr_split_mode: bool | None = None,
        corr_split_floor_usd: float | None = None,
        max_total_cost_sl_ratio: float | None = None,
        max_daily_swap_risk_ratio: float | None = None,
        blocked_asset_classes: tuple[str, ...] | list[str] | frozenset[str] | set[str] | None = None,
        trail_kwargs: dict[str, float] | None = None,
        tp_r_mult: float | None = None,
        dry_cost_bps_by_class: dict[str, float] | None = None,
        max_atr_pct: float | None = None,
        vol_regime_sizing: bool | None = None,
        block_oi_flush_exhausted: bool | None = None,
        max_ema233_atr: float | None = None,
        max_ema233_pct: float | None = None,
        core_quality_gate: bool | None = None,
        etf_5d_scaler: bool | None = None,
        vrp_scaler: bool | None = None,
        crypto_vpin_markov_gate: bool | None = None,
        dd_throttle_pct: float | None = None,
        dd_throttle_scale: float | None = None,
        per_asset_guardrails_enabled: bool = True,
    ) -> None:
        self.store = store
        self._narrative_only_pref: bool | None = None if narrative_only is None else bool(narrative_only)
        self._markov_bidir_pref: bool | None = None if markov_bidir is None else bool(markov_bidir)
        narr_active_now = is_narrative_json_mode()
        self.narrative_only = bool(narr_active_now if self._narrative_only_pref is None else self._narrative_only_pref)
        self.markov_bidir = bool(self._markov_bidir_pref if self._markov_bidir_pref is not None else load_macro_narrative().get("markov_bidir", False))
        self._narrative_was_active = bool(self.narrative_only and narr_active_now)
        self._last_fail_closed_warn_ts: int = 0
        default_syms = (
            narrative_all_symbols()
            if (self.narrative_only and narr_active_now)
            else (Z2_ALLOWLIST_SYMBOLS if Z2_ALLOWLIST_ENABLED else ALL_Z2_SYMBOLS)
        )
        self.symbols = list(symbols or default_syms)
        self.risk_usd = float(risk_usd)
        self._tp_r_mult: float | None = float(tp_r_mult) if (tp_r_mult is not None and float(tp_r_mult) > 0.0) else None
        self._dry_trail_kwargs: dict[str, float] | None = (
            None if hold_bracket else ({str(k): float(v) for k, v in trail_kwargs.items()} if trail_kwargs else None)
        )
        self._dry_blocked_classes: frozenset[str] = frozenset(
            str(c).upper().strip() for c in (blocked_asset_classes or ()) if str(c).strip()
        )
        if hasattr(store, "set_kv"):
            store.set_kv("dry_blocked_classes", sorted(self._dry_blocked_classes))
        self._dry_cost_bps_by_class: dict[str, float] | None = (
            {str(k).upper().strip(): float(v) for k, v in dry_cost_bps_by_class.items()}
            if dry_cost_bps_by_class
            else None
        )
        self._last_scan_bar: int = 0
        self._watches_by_sym: dict[str, list[dict[str, Any]]] = {}
        self._closed_bars_by_sym: dict[str, dict[str, Any]] = {}
        self._retry_syms: set[str] = set()
        self._recent_signals_by_key: dict[str, dict[str, Any]] = {}
        self._m1_hm_cache: dict[tuple[str, int], dict[str, Any]] = {}
        try:
            from liquidation_terminal.engine.microstructure_recorder import MicrostructureRecorder
            self.micro_recorder: Any = MicrostructureRecorder(store)
        except Exception:
            self.micro_recorder = None
        self._last_micro_snap_ts: int = 0
        self.per_asset_guardrails_enabled = bool(per_asset_guardrails_enabled)
        self.sl_guard: Any = None
        if self.per_asset_guardrails_enabled:
            try:
                from liquidation_terminal.engine.per_asset_sl_audit import PerAssetSlGuard
                from liquidation_terminal.engine.z2_live_executor import _symbol_asset_class
                self.sl_guard = PerAssetSlGuard(store, class_resolver=_symbol_asset_class)
            except Exception:
                self.sl_guard = None
        self.live_executor: Any = None
        if enable_live_execution or mt5_mod is not None:
            from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor

            ex_kwargs: dict[str, Any] = {}
            if max_spread_sl_ratio is not None:
                ex_kwargs["max_spread_sl_ratio"] = float(max_spread_sl_ratio)
            if min_eff_r is not None:
                ex_kwargs["min_eff_r"] = float(min_eff_r)
            if dd_limit_pct is not None:
                ex_kwargs["dd_limit_pct"] = float(dd_limit_pct)
            if daily_loss_halt_usd is not None:
                ex_kwargs["daily_loss_halt_usd"] = float(daily_loss_halt_usd)
            if factor_bucket_max_pos is not None:
                ex_kwargs["factor_bucket_max_pos"] = int(factor_bucket_max_pos)
            if factor_bucket_max_risk_usd is not None:
                ex_kwargs["factor_bucket_max_risk_usd"] = float(factor_bucket_max_risk_usd)
            if dedup_manual_legs is not None:
                ex_kwargs["dedup_manual_legs"] = bool(dedup_manual_legs)
            if signal_max_age_sec is not None:
                ex_kwargs["signal_max_age_sec"] = int(signal_max_age_sec)
            if limit_on_drift is not None:
                ex_kwargs["limit_on_drift"] = bool(limit_on_drift)
            if allow_min_lot_fallback is not None:
                ex_kwargs["allow_min_lot_fallback"] = bool(allow_min_lot_fallback)
            if min_lot_max_risk_usd is not None:
                ex_kwargs["min_lot_max_risk_usd"] = float(min_lot_max_risk_usd)
            if short_exit_spread_risk is not None:
                ex_kwargs["short_exit_spread_risk"] = bool(short_exit_spread_risk)
            if hold_bracket is not None:
                ex_kwargs["hold_bracket"] = bool(hold_bracket)
            if corr_cap_rho is not None:
                ex_kwargs["corr_cap_rho"] = float(corr_cap_rho)
            if corr_cluster_max_risk_usd is not None:
                ex_kwargs["corr_cluster_max_risk_usd"] = float(corr_cluster_max_risk_usd)
            if corr_hard_rho is not None:
                ex_kwargs["corr_hard_rho"] = float(corr_hard_rho)
            if corr_cluster_max_legs is not None:
                ex_kwargs["corr_cluster_max_legs"] = int(corr_cluster_max_legs)
            if corr_split_mode is not None:
                ex_kwargs["corr_split_mode"] = bool(corr_split_mode)
            if corr_split_floor_usd is not None:
                ex_kwargs["corr_split_floor_usd"] = float(corr_split_floor_usd)
            if max_total_cost_sl_ratio is not None:
                ex_kwargs["max_total_cost_sl_ratio"] = float(max_total_cost_sl_ratio)
            if max_daily_swap_risk_ratio is not None:
                ex_kwargs["max_daily_swap_risk_ratio"] = float(max_daily_swap_risk_ratio)
            if blocked_asset_classes is not None:
                ex_kwargs["blocked_asset_classes"] = tuple(blocked_asset_classes)
            if trail_kwargs is not None:
                ex_kwargs["trail_kwargs"] = dict(trail_kwargs)
            if tp_r_mult is not None and float(tp_r_mult) > 0.0:
                ex_kwargs["tp_r_mult"] = float(tp_r_mult)
            if max_atr_pct is not None:
                ex_kwargs["max_atr_pct"] = float(max_atr_pct)
            if vol_regime_sizing is not None:
                ex_kwargs["vol_regime_sizing"] = bool(vol_regime_sizing)
            if block_oi_flush_exhausted is not None:
                ex_kwargs["block_oi_flush_exhausted"] = bool(block_oi_flush_exhausted)
            if max_ema233_atr is not None:
                ex_kwargs["max_ema233_atr"] = float(max_ema233_atr)
            if max_ema233_pct is not None:
                ex_kwargs["max_ema233_pct"] = float(max_ema233_pct)
            if core_quality_gate is not None:
                ex_kwargs["core_quality_gate"] = bool(core_quality_gate)
            if etf_5d_scaler is not None:
                ex_kwargs["etf_5d_scaler"] = bool(etf_5d_scaler)
            if vrp_scaler is not None:
                ex_kwargs["vrp_scaler"] = bool(vrp_scaler)
            if crypto_vpin_markov_gate is not None:
                ex_kwargs["crypto_vpin_markov_gate"] = bool(crypto_vpin_markov_gate)
            if dd_throttle_pct is not None:
                ex_kwargs["dd_throttle_pct"] = float(dd_throttle_pct)
            if dd_throttle_scale is not None:
                ex_kwargs["dd_throttle_scale"] = float(dd_throttle_scale)
            ex_kwargs["per_asset_guardrails_enabled"] = bool(self.per_asset_guardrails_enabled)

            self.live_executor = Z2LiveExecutor(
                store=store,
                mt5_mod=mt5_mod,
                min_trade_risk_usd=float(min_trade_risk_usd),
                per_trade_risk_usd=float(per_trade_risk_usd),
                max_book_risk_usd=0.0 if max_book_risk_usd is None else float(max_book_risk_usd),
                max_open_positions=0 if max_open_positions is None else int(max_open_positions),
                **ex_kwargs,
            )

    def _active_narrative_gate(self) -> tuple[dict[str, Any] | None, frozenset[tuple[str, str]] | None, list[str], bool]:
        if self._narrative_only_pref is False:
            self.narrative_only = False
            return (None, Z2_ALLOWLIST_PAIRS if Z2_ALLOWLIST_ENABLED else None, list(self.symbols), False)
        cfg = load_macro_narrative()
        if is_narrative_json_mode(cfg):
            self.narrative_only = True
            self._narrative_was_active = True
            age_s = narrative_age_sec(cfg)
            macro_st_cfg = cfg.get("macro_state") if isinstance(cfg.get("macro_state"), dict) else {}
            qf_cfg = macro_st_cfg.get("quotes_freshness") if isinstance(macro_st_cfg.get("quotes_freshness"), dict) else {}
            quotes_stale = bool(qf_cfg.get("stale", False))
            if age_s is None or age_s > NARRATIVE_STALE_TTL_SEC or quotes_stale:
                # Fail-closed on a dead 4h narrative cron or stale quote payload:
                # stale LONG/SHORT/MIXED states must never keep gating signal admission.
                now_stale = int(time.time())
                if now_stale - self._last_fail_closed_warn_ts >= 60:
                    self._last_fail_closed_warn_ts = now_stale
                    if age_s is None:
                        why_stale = "invalid cron evaluation timestamp"
                    elif age_s > NARRATIVE_STALE_TTL_SEC:
                        why_stale = f"{age_s / 3600.0:.1f}h since last cron evaluation > {NARRATIVE_STALE_TTL_SEC // 3600}h TTL"
                    else:
                        why_stale = "quotes_freshness.stale=True"
                    print(
                        f"[LiqZ2DryTracker] FAIL-CLOSED: macro_narrative.json stale ({why_stale}); halting new signals",
                        flush=True,
                    )
                return (cfg, None, [], True)
            eff_markov = bool(
                self._markov_bidir_pref
                if self._markov_bidir_pref is not None
                else cfg.get("markov_bidir", False)
            )
            self.markov_bidir = eff_markov
            eff_cfg = {**cfg, "markov_bidir": True} if eff_markov else cfg
            allowed_pairs = narrative_allowed_pairs(eff_cfg)
            all_narr_syms = list(narrative_all_symbols(eff_cfg))
            self.symbols = all_narr_syms
            for sk in list(self._watches_by_sym.keys()):
                ni = get_asset_narrative(sk, eff_cfg)
                if not ni.get("enabled", True) or not ni.get("tradeable", False) or ((not eff_markov) and ni["narrative"] not in ("SHORT", "LONG")):
                    self._watches_by_sym.pop(sk, None)
            tradeable_syms = [s for s in all_narr_syms if get_asset_narrative(s, eff_cfg)["tradeable"]]
            return (eff_cfg, allowed_pairs, tradeable_syms, False)
        # Fail-closed when narrative mode is required, was active, OR a broken/empty narrative file sits on disk.
        file_broken_or_empty = bool(
            cfg.get("file_present")
            and (not cfg.get("ok") or cfg.get("mode") == "NARRATIVE_JSON_Z2_BOS_ONLY")
        )
        if self._narrative_only_pref is True or self._narrative_was_active or file_broken_or_empty:
            self.narrative_only = True
            self._watches_by_sym.clear()
            now_err = int(time.time())
            if now_err - self._last_fail_closed_warn_ts >= 60:
                self._last_fail_closed_warn_ts = now_err
                print(
                    f"[LiqZ2DryTracker] FAIL-CLOSED: macro_narrative.json invalid/unavailable ({cfg.get('error') or 'missing/not NARRATIVE_JSON_Z2_BOS_ONLY'}); halting new scans",
                    flush=True,
                )
            return (cfg, None, [], True)
        self.narrative_only = False
        return (None, Z2_ALLOWLIST_PAIRS if Z2_ALLOWLIST_ENABLED else None, list(self.symbols), False)

    def _enrich_signals_with_model1(self, signals: list[dict[str, Any]], now_ts: int) -> None:
        """Attach causal upgraded Model 1 (15m/3d) liquidation walls & magnet telemetry to active Z2 entries."""
        if not signals:
            return
        from liquidation_terminal.engine.liq_fp_live_engine import check_liq_shelf_clearance

        max_age = int(getattr(self.live_executor, "signal_max_age_sec", 1020))
        bkt_15m = int(now_ts) // 900
        # Keep cache bounded to recent 15m buckets cleanly
        for ck in list(self._m1_hm_cache.keys()):
            if ck[1] < bkt_15m - 2:
                self._m1_hm_cache.pop(ck, None)

        for sig in signals:
            if str(sig.get("tradeStatus") or "RUNNING").upper() != "RUNNING":
                continue
            conf_at = int(sig.get("confirmedAt") or (int(sig.get("confirmBarAt") or 0) + Z2_SPIKE_BAR_SEC))
            if (now_ts - conf_at) > max_age or sig.get("m1TotalUsd") is not None:
                continue
            sym_u = _clean_z2_symbol(str(sig.get("sym") or ""))
            if not sym_u or is_fx_symbol(sym_u):
                continue
            side = str(sig.get("side") or "").lower().strip()
            entry = float(sig.get("confirmClose") or 0.0)
            sl = float(sig.get("sl") or 0.0)
            tp2r = float(sig.get("tp2r") or 0.0)
            atr = float(sig.get("atr") or 0.0)
            if side not in ("long", "short") or entry <= 0.0 or sl <= 0.0:
                continue

            ck = (sym_u, bkt_15m)
            hm = self._m1_hm_cache.get(ck)
            if hm is None:
                try:
                    kl, oi, _meta = load_hybrid_klines_and_oi(sym_u, "15m", "3d", include_live_stats=False)
                    if not kl:
                        continue
                    hm = build_liq_heatmap(kl, oi, bar_minutes=15, model_id=1, mode="coin", sym=sym_u)
                    self._m1_hm_cache[ck] = hm
                except Exception:
                    continue
            if not isinstance(hm, dict):
                continue

            walls = [
                {
                    "price": float(w.get("price") or 0.0),
                    "side": str(w.get("side") or "").lower(),
                    "status": str(w.get("status") or "ACTIVE").upper(),
                    "peak_usd": w.get("peak_usd"),
                    "norm": float(w.get("norm") or 0.0),
                    "tier": str(w.get("tier") or ""),
                }
                for w in (hm.get("walls") or [])
                if str(w.get("status") or "ACTIVE").upper() == "ACTIVE" and float(w.get("price") or 0.0) > 0.0
            ]
            ok_shelf, msg_shelf = check_liq_shelf_clearance(side, entry, sl, atr, 0.0, walls=walls)
            opp_side = "long" if side == "short" else "short"
            magnet_ok = any(
                w["side"] == opp_side
                and w["norm"] >= 0.45
                and ((tp2r <= w["price"] < entry) if (side == "short" and tp2r > 0.0) else (entry < w["price"] <= tp2r if tp2r > 0.0 else False))
                for w in walls
            )
            ov = hm.get("overview") or {}
            sig["m1Walls"] = walls[:16]
            sig["m1TotalUsd"] = round(float(ov.get("total") or 0.0), 2)
            sig["m1MaxShortPrice"] = ov.get("maxShortPrice")
            sig["m1MaxLongPrice"] = ov.get("maxLongPrice")
            sig["m1ShelfCleared"] = bool(ok_shelf)
            sig["m1ShelfMsg"] = msg_shelf
            sig["m1MagnetAligned"] = bool(magnet_ok)

    def catch_up_only(self, now_ts: int | None = None) -> dict[str, Any]:
        self.store.archive_legacy_non_z2_dry_trades(keep_setup=Z2_SETUP_TYPE, now_ts=now_ts)
        narr_cfg, allowed_pairs, _, fail_closed = self._active_narrative_gate()
        if fail_closed:
            if hasattr(self.store, "set_kv") and self.store.get_kv("dry_profile") != "NARRATIVE_FAIL_CLOSED":
                self.store.set_kv("dry_profile", "NARRATIVE_FAIL_CLOSED")
        elif allowed_pairs is not None:
            prof = "NARRATIVE_JSON_Z2_BOS" if narr_cfg else None
            sqz_ok = bool(narr_cfg.get("allow_sqz", False)) if narr_cfg else True
            self.store.archive_disallowed_z2_trades(
                allowed_pairs,
                keep_setup=Z2_SETUP_TYPE,
                now_ts=now_ts,
                profile_name=prof,
                allow_sqz=sqz_ok,
                blocked_classes=self._dry_blocked_classes,
            )
        else:
            if self._dry_blocked_classes:
                self.store.archive_disallowed_z2_trades(
                    None,
                    keep_setup=Z2_SETUP_TYPE,
                    now_ts=now_ts,
                    blocked_classes=self._dry_blocked_classes,
                )
            if hasattr(self.store, "set_kv") and self.store.get_kv("dry_profile") != "DUAL_Z2_SQZ_V2":
                self.store.set_kv("dry_profile", "DUAL_Z2_SQZ_V2")
        return reconcile_open_z2_trades(self.store, now_ts=now_ts, trail_kwargs=self._dry_trail_kwargs)

    def step_once(self, now_ts: int | None = None, force_scan: bool = False) -> dict[str, Any]:
        t0 = time.perf_counter()
        now_i = int(time.time() if now_ts is None else now_ts)
        self.store.archive_legacy_non_z2_dry_trades(keep_setup=Z2_SETUP_TYPE, now_ts=now_i)
        narr_cfg, allowed_pairs, active_syms, fail_closed = self._active_narrative_gate()
        if fail_closed:
            if hasattr(self.store, "set_kv") and self.store.get_kv("dry_profile") != "NARRATIVE_FAIL_CLOSED":
                self.store.set_kv("dry_profile", "NARRATIVE_FAIL_CLOSED")
        elif allowed_pairs is not None:
            prof = "NARRATIVE_JSON_Z2_BOS" if narr_cfg else None
            sqz_ok = bool(narr_cfg.get("allow_sqz", False)) if narr_cfg else True
            self.store.archive_disallowed_z2_trades(
                allowed_pairs,
                keep_setup=Z2_SETUP_TYPE,
                now_ts=now_i,
                profile_name=prof,
                allow_sqz=sqz_ok,
                blocked_classes=self._dry_blocked_classes,
            )
        else:
            if self._dry_blocked_classes:
                self.store.archive_disallowed_z2_trades(
                    None,
                    keep_setup=Z2_SETUP_TYPE,
                    now_ts=now_i,
                    blocked_classes=self._dry_blocked_classes,
                )
            if hasattr(self.store, "set_kv") and self.store.get_kv("dry_profile") != "DUAL_Z2_SQZ_V2":
                self.store.set_kv("dry_profile", "DUAL_Z2_SQZ_V2")
        catchup = reconcile_open_z2_trades(self.store, now_ts=now_i, trail_kwargs=self._dry_trail_kwargs)

        cur_bar = now_i // Z2_SPIKE_BAR_SEC
        expected_close = cur_bar * Z2_SPIKE_BAR_SEC
        scanned_syms = 0
        synced = {"inserted": 0, "updated": 0, "closed": 0, "capped": 0}
        scan_targets: list[str] = []
        is_full_scan = force_scan or cur_bar != self._last_scan_bar
        if is_full_scan:
            scan_targets = list(active_syms)
        elif self._retry_syms and 0 <= (now_i - expected_close) <= 840:
            active_set = set(active_syms)
            scan_targets = sorted(s for s in self._retry_syms if s in active_set)

        all_sigs: list[dict[str, Any]] = []
        if scan_targets:
            def _scan_one(s_in: str) -> dict[str, Any]:
                if narr_cfg is not None:
                    ni = get_asset_narrative(s_in, narr_cfg)
                    return _safe_scan_z2_state(
                        s_in,
                        now_i,
                        narrative_bias=ni["narrative"],
                        allow_sqz=bool(narr_cfg.get("allow_sqz", False)),
                        enabled=bool(ni.get("enabled", True)),
                        markov_bidir=bool(narr_cfg.get("markov_bidir", False)),
                        tp_r_mult=self._tp_r_mult,
                        trail_kwargs=self._dry_trail_kwargs,
                    )
                return _safe_scan_z2_state(
                    s_in,
                    now_i,
                    markov_bidir=bool(self.markov_bidir),
                    tp_r_mult=self._tp_r_mult,
                    trail_kwargs=self._dry_trail_kwargs,
                )

            with ThreadPoolExecutor(max_workers=min(8, max(1, len(scan_targets)))) as pool:
                for target_sym, state_res in zip(scan_targets, pool.map(_scan_one, scan_targets)):
                    scanned_syms += 1
                    all_sigs.extend(state_res["signals"])
                    sym_u = state_res.get("sym") or _clean_z2_symbol(target_sym)
                    self._watches_by_sym[sym_u] = list(state_res.get("watches") or [])
                    if state_res.get("lastClosedBar"):
                        self._closed_bars_by_sym[sym_u] = dict(state_res["lastClosedBar"])
                    last_c = state_res.get("lastClosedAt")
                    if state_res.get("dataUnavailable") or (last_c is not None and int(last_c) < expected_close):
                        self._retry_syms.add(sym_u)
                    else:
                        self._retry_syms.discard(sym_u)
            if all_sigs:
                filtered_dry_sigs: list[dict[str, Any]] = []
                sl_ts_fn = getattr(self.store, "last_symbol_sl_ts", None)
                for s_item in all_sigs:
                    sk_u = str(s_item.get("sym") or "").upper().strip()
                    sd_u = str(s_item.get("side") or "").lower().strip()
                    st_u = str(s_item.get("tradeStatus") or "RUNNING").upper()
                    cb_u = int(s_item.get("confirmBarAt") or 0)
                    if self._dry_blocked_classes and sk_u:
                        from liquidation_terminal.engine.z2_live_executor import _symbol_asset_class
                        if _symbol_asset_class(sk_u) in self._dry_blocked_classes:
                            continue
                    # Only guard brand-new fresh DRY candidate entries (never drop existing/reconciling trades)
                    if (
                        self.per_asset_guardrails_enabled
                        and self.sl_guard is not None
                        and st_u == "RUNNING"
                        and sk_u
                        and cb_u >= now_i - 3600
                    ):
                        rec_sl = sl_ts_fn(sk_u, cooldown_sec=12 * 3600, now_ts=now_i) if callable(sl_ts_fn) else None
                        ok_dry, reason_dry, dry_r_scale, _prof = self.sl_guard.evaluate_signal(
                            sk_u, sd_u, s_item.get("zScore"), now_i, recent_sl_ts=rec_sl
                        )
                        if not ok_dry:
                            continue
                        if dry_r_scale < 1.0:
                            s_item = {**s_item, "assetRiskScale": dry_r_scale}
                    filtered_dry_sigs.append(s_item)

                synced = self.store.sync_z2_trades(
                    filtered_dry_sigs,
                    setup_type=Z2_SETUP_TYPE,
                    risk_usd=self.risk_usd,
                    sudo_tp_r=Z2_SUDO_TP_R,
                    cluster_max_trades=Z2_CLUSTER_MAX_TRADES,
                    allowed_pairs=allowed_pairs,
                    now_ts=now_i,
                    dry_cost_bps_by_class=self._dry_cost_bps_by_class,
                )
                for s_item in filtered_dry_sigs:
                    sk_u = str(s_item.get("sym") or "").upper().strip()
                    sd_u = str(s_item.get("side") or "").lower().strip()
                    cb_u = int(s_item.get("confirmBarAt") or 0)
                    tag_u = str(s_item.get("setupTag") or "Z2").upper().strip()
                    if sk_u and cb_u > 0 and sd_u in ("long", "short"):
                        signal_key = f"{sk_u}:{tag_u}:{sd_u}:{cb_u}"
                        if str(s_item.get("tradeStatus") or "RUNNING").upper() == "RUNNING":
                            self._recent_signals_by_key[signal_key] = dict(s_item)
                        else:
                            self._recent_signals_by_key.pop(signal_key, None)
            self._last_scan_bar = cur_bar

        # Use the same age limit that the executor applies to its entry candidates.
        max_live_age = int(getattr(self.live_executor, "signal_max_age_sec", 1020))
        for r_key in list(self._recent_signals_by_key.keys()):
            r_sig = self._recent_signals_by_key[r_key]
            conf_at = int(r_sig.get("confirmedAt") or (int(r_sig.get("confirmBarAt") or 0) + Z2_SPIKE_BAR_SEC))
            sk_r = str(r_sig.get("sym") or "").upper().strip()
            sd_r = str(r_sig.get("side") or "").lower().strip()
            if fail_closed or (now_i - conf_at) > max_live_age or (allowed_pairs is not None and (sk_r, sd_r) not in allowed_pairs):
                self._recent_signals_by_key.pop(r_key, None)

        live_sigs_in = list(self._recent_signals_by_key.values())
        self._enrich_signals_with_model1(live_sigs_in, now_i)
        live_out: dict[str, Any] = {}
        if self.live_executor is not None:
            live_out = self.live_executor.step(
                signals=live_sigs_in,
                closed_bars_by_sym=self._closed_bars_by_sym,
                now_ts=now_i,
            )
        if self.micro_recorder is not None and live_sigs_in:
            try:
                self.micro_recorder.record_signal_decisions(
                    live_sigs_in, live_out.get("recent_actions"), now_ts=now_i
                )
            except Exception:
                pass
        if self.micro_recorder is not None and (now_i - self._last_micro_snap_ts) >= 300:
            self._last_micro_snap_ts = now_i
            try:
                from liquidation_terminal.server.inhouse_liq_engine import fetch_live_gex_levels
                for gsym in ("BTC", "ETH"):
                    gex = fetch_live_gex_levels(gsym)
                    if isinstance(gex, dict) and gex.get("available"):
                        self.micro_recorder.record_snapshot(gsym, now_i, {
                            "mid_px": gex.get("spot"),
                            "net_gex": gex.get("netGexTotal"),
                            "gamma_flip": gex.get("gammaFlip"),
                            "skew_25d": gex.get("skew25d"),
                        })
            except Exception:
                pass

        sorted_watches = sorted(
            [w for ws in self._watches_by_sym.values() for w in ws],
            key=lambda x: (-int(x.get("spikeAt") or 0), -float(x.get("liquidationUsd") or 0.0), str(x.get("sym") or "")),
        )
        active_dry_syms = (
            narrative_enabled_symbols(narr_cfg, blocked_classes=self._dry_blocked_classes)
            if narr_cfg is not None
            else None
        )
        pnl_sum = self.store.get_dry_pnl_summary(active_syms=active_dry_syms)
        cap_lbl = (
            f"Max {int(live_out['max_open_positions'])} Pos"
            if live_out and int(live_out.get("max_open_positions") or 0) > 0
            else ("No Cap" if live_out else "Max 4 Pos")
        )
        min_r_lbl = float(live_out.get("min_trade_risk_usd") or getattr(self.live_executor, "min_trade_risk_usd", 15.0))
        max_r_lbl = float(live_out.get("per_trade_risk_usd") or getattr(self.live_executor, "per_trade_risk_usd", 20.0))
        eff_tp_r_lbl = float(self._tp_r_mult or Z2_TP_R)
        trail_lbl = " · STEP3" if self._dry_trail_kwargs else ""
        strat_prof = (
            "NARRATIVE_FAIL_CLOSED (macro_narrative.json corrupt/unavailable — new signals halted)"
            if fail_closed
            else (
                f"MARKOV_4H_BIDIR ({len(active_syms)} Curated · MIXED Unlocked · Z2 {Z2_SL_ATR_MULT:.2f}A / {eff_tp_r_lbl:.1f}R{trail_lbl} · ${min_r_lbl:g}-${max_r_lbl:g} A+ Risk · {cap_lbl} · Spread Gate)"
                if (narr_cfg is not None and bool(narr_cfg.get("markov_bidir", False)))
                else (
                    f"Z2_BOS_NARRATIVE ({len(active_syms)} Tradeable · MIXED Blocked · PM288 Day-VWAP · Z2 {Z2_SL_ATR_MULT:.2f}A / {eff_tp_r_lbl:.1f}R{trail_lbl} · ${min_r_lbl:g}-${max_r_lbl:g} Risk · {cap_lbl} · Spread Gate)"
                    if narr_cfg is not None
                    else (
                        f"{Z2_SETUP_TYPE} (All {len(self.symbols)} Assets L+S · 4H E233 · PM288 Day-VWAP · "
                        f"Z2 {Z2_SL_ATR_MULT:.2f}A + SQZ {SQZ_SL_ATR_MULT:.2f}A / {eff_tp_r_lbl:.1f}R{trail_lbl})"
                    )
                )
            )
        )
        snap = {
            "updated_at": datetime.fromtimestamp(now_i, tz=timezone.utc).isoformat(),
            "mode": str(live_out.get("mode") or "DRY"),
            "strategy_profile": strat_prof,
            "symbols_scanned": scanned_syms,
            "watch_count": len(sorted_watches),
            "watches": sorted_watches,
            "signal_telemetry": [
                {key: signal[key] for key in (
                    "sym", "side", "setupTag", "confirmBarAt", "confirmedAt", "convictionTier",
                    "legendAligned", "legendBadges", "physScore", "vpinRank", "vpinMarkovOk",
                    "m1TotalUsd", "m1ShelfCleared", "m1MagnetAligned",
                ) if key in signal}
                for signal in live_sigs_in
            ],
            "catchup": catchup,
            "synced": synced,
            "pnl_summary": pnl_sum,
            "scan_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }
        if live_out:
            snap.update({
                "mt5_status": live_out.get("mt5_status") or {},
                "equity_usd": float(live_out.get("equity_usd") or 0.0),
                "sizing_equity_usd": float(live_out.get("equity_usd") or 0.0) or self.store.get_paper_equity_usd(10000.0),
                "book_risk_usd": float(live_out.get("book_risk_usd") or 0.0),
                "max_book_risk_usd": float(live_out["max_book_risk_usd"]) if live_out.get("max_book_risk_usd") is not None else 120.0,
                "min_trade_risk_usd": float(live_out.get("min_trade_risk_usd") or 15.0),
                "per_trade_risk_usd": float(live_out.get("per_trade_risk_usd") or 20.0),
                "allow_min_lot_fallback": bool(live_out.get("allow_min_lot_fallback", True)),
                "min_lot_max_risk_usd": float(live_out.get("min_lot_max_risk_usd") or 45.0),
                "max_open_positions": int(live_out["max_open_positions"]) if live_out.get("max_open_positions") is not None else 4,
                "dd_limit_pct": live_out.get("dd_limit_pct"),
                "spread_gate": live_out.get("spread_gate") or {"enabled": True, "max_sl_ratio": 0.20},
                "sl_monitor": live_out.get("sl_monitor") or {},
                "open_positions": live_out.get("open_positions") or [],
                "pending_orders": live_out.get("pending_orders") or [],
                "trail_edits": live_out.get("trail_edits") or [],
                "recent_actions": live_out.get("recent_actions") or [],
            })
        self.store.set_kv("latest_snapshot", snap)
        return snap


def _safe_scan_z2_state(
    sym: str,
    now_ts: int,
    *,
    narrative_bias: str | None = None,
    allow_sqz: bool | None = None,
    enabled: bool = True,
    markov_bidir: bool | None = None,
    tp_r_mult: float | None = None,
    trail_kwargs: dict[str, float] | None = None,
) -> dict[str, Any]:
    try:
        return scan_symbol_z2_state(
            sym,
            now_ts=now_ts,
            narrative_bias=narrative_bias,
            allow_sqz=allow_sqz,
            enabled=enabled,
            markov_bidir=markov_bidir,
            tp_r_mult=tp_r_mult,
            trail_kwargs=trail_kwargs,
        )
    except Exception:
        logging.getLogger(__name__).exception("Z2 scan failed for %s", sym)
        return {"sym": _clean_z2_symbol(sym), "signals": [], "watches": [], "lastClosedAt": None, "dataUnavailable": True}


def _safe_scan_z2(sym: str, now_ts: int) -> list[dict[str, Any]]:
    try:
        return scan_symbol_z2_signals(sym, now_ts=now_ts)
    except Exception:
        return []

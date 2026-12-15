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
    `(liq_usd DESC, sym ASC)` split `$6.00` total (`$6 / $3 / $2`).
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
)
from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol
from liquidation_terminal.server.inhouse_liq_engine import (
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
Z2_TP_R = 3.5
Z2_SUDO_TP_R = 1.25
Z2_SL_ATR_MULT = 2.25
Z2_SHORT_MIN_Z = 2.0
Z2_LONG_MIN_Z = 3.0
Z2_MIN_Z_BY_SIDE = {"short": Z2_SHORT_MIN_Z, "long": Z2_LONG_MIN_Z}
Z2_MAX_SPK_RANGE_ATR: float | None = None
Z2_MIN_VOL_Z = 0.5
Z2_MAX_EMA233_ATR = 25.0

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
    # Forex (16)
    "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD",
    "EURGBP", "EURJPY", "GBPJPY", "AUDJPY", "EURCHF", "CADJPY", "NZDJPY", "EURAUD",
    "USDCNH",
)
Z2_COMMODITY_SYMBOLS: tuple[str, ...] = (
    # Commodities (10)
    "XAU", "XAG", "XPT", "XPD", "CL", "BZ", "NATGAS", "COPPER",
    "GAUUSD", "UKBRENT",
)
Z2_INDEX_SYMBOLS: tuple[str, ...] = (
    # Indices & ETFs (24)
    "SPY", "QQQ", "IWM", "SOXL", "SOXS", "TQQQ", "SMH", "XLE", "GDX", "IBIT",
    "EWY", "EWJ", "KORU",
    "SP500", "JP225", "HK50", "US2000", "UK100", "AU200", "FR40",
    "STOXX50", "SWISS20", "NETH25", "CHINA50",
)
Z2_EQUITY_SYMBOLS: tuple[str, ...] = (
    # Equities & Pre-IPO (35)
    "NVDA", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSLA", "AMD", "AVGO", "TSM",
    "INTC", "MU", "SNDK", "ARM", "ASML", "ORCL", "PLTR", "NFLX", "CRWD", "SMCI",
    "DELL", "MSTR", "COIN", "HOOD", "CRCL", "JPM", "GS", "XOM", "LLY", "BABA",
    "CRWV", "NBIS", "SPCX", "OPENAI", "ANT",
)
ALL_Z2_SYMBOLS: tuple[str, ...] = (
    *Z2_CRYPTO_SYMBOLS,
    *Z2_FX_SYMBOLS,
    *Z2_COMMODITY_SYMBOLS,
    *Z2_INDEX_SYMBOLS,
    *Z2_EQUITY_SYMBOLS,
)
DEFAULT_Z2_CRYPTO_SYMS: tuple[str, ...] = ALL_Z2_SYMBOLS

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
) -> dict[str, Any]:
    """Chronologically advance an active Z>2 trade across 30m OHLC bars with downtime catch-up."""
    now_i = int(time.time() if now_ts is None else now_ts)
    is_long = str(side).lower() == "long"
    d_sign = 1.0 if is_long else -1.0
    dist = max(abs(entry_px - sl_px), 1e-9)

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
        hit_sl = (lo <= sl_px) if is_long else (hi >= sl_px)
        if hit_sl:
            gap_filled = (op > 0.0) and ((op < sl_px) if is_long else (op > sl_px))
            exit_px = (min(op, sl_px) if is_long else max(op, sl_px)) if op > 0.0 else sl_px
            real_r = round(((exit_px - entry_px) * d_sign) / dist, 4) if gap_filled else -1.0
            adv_px_sl = min(lo, exit_px) if is_long else max(hi, exit_px)
            mae_r = min(mae_r, ((adv_px_sl - entry_px) * d_sign) / dist)
            return {
                "resolved": True,
                "status": "DRY_CLOSED",
                "exit_reason": "SUDO_TP_HIT" if sudo_hit else "SL_HIT",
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
            }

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
    }


def reconcile_open_z2_trades(
    store: LiveTradeStore,
    now_ts: int | None = None,
    max_workers: int = 4,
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
                            sudo_tp_hit=?, sudo_tp_ts=?, last_tf_cts=?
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


def scan_symbol_z2_state(
    sym: str,
    now_ts: int | None = None,
    *,
    apply_allowlist: bool | None = None,
    narrative_bias: str | None = None,
    allow_sqz: bool | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    """Scan closed 30m candles for Z>2 + BOS signals, gated by JSON narrative and enable switch."""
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
    eff_narr = narrative_bias
    eff_sqz = allow_sqz
    eff_enabled = bool(enabled)
    if eff_narr is None and feed.get("narrativeOnly"):
        eff_narr = str(feed.get("narrative") or "NONE").strip().upper()
        if eff_sqz is None:
            eff_sqz = bool(feed.get("allowSqz", False))
        if feed.get("narrativeEnabled") is False:
            eff_enabled = False
    candles: list[dict[str, Any]] = feed.get("candles") or []
    trend_raw: list[dict[str, Any]] = feed.get("trendCandles") or []
    cutoff = min(int(feed.get("generatedAt") or now_i), now_i)
    return scan_candles_z2_state(
        sym_u,
        candles,
        trend_raw,
        cutoff,
        scan_sides=scan_sides,
        narrative_bias=eff_narr,
        allow_sqz=eff_sqz,
        enabled=eff_enabled,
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


def _day_vwap_confirm_ok(side: str, close_px: float, day_vwap: float) -> bool:
    """Long BOS entries also require confirm Close < Day VWAP (all-expense OOS validated)."""
    if side != "long" or day_vwap <= 0.0 or close_px <= 0.0:
        return True
    return close_px < day_vwap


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
) -> dict[str, Any]:
    """Pure in-memory Z>2 + BOS (and optional SQZ) signal scanner on pre-fetched candles."""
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
        if narr_u == "SHORT":
            scan_sides = tuple(s for s in scan_sides if s == "short")
        elif narr_u == "LONG":
            scan_sides = tuple(s for s in scan_sides if s == "long")
        else:
            return {**empty, "filteredReason": "MIXED_NO_TRADE" if narr_u == "MIXED" else "NOT_IN_NARRATIVE"}
    use_sqz = bool(allow_sqz) if allow_sqz is not None else (narr_u is None)
    if not scan_sides or len(candles) < 60 or (narr_u is None and len(trend_raw) < Z2_TREND_EMA_PERIOD):
        return empty

    trend = _ema_trend_series_89(trend_raw, cutoff)
    local_atr = _compute_local_atr14(candles)
    atrs = [
        (float(c.get("atr") or 0.0) if float(c.get("atr") or 0.0) > 0.0 else float(la or 0.0))
        for c, la in zip(candles, local_atr)
    ]
    watches: dict[str, dict[str, Any]] = {}
    sqz_watches: dict[str, dict[str, Any]] = {}
    last_sqz_bar: dict[str, int] = {}
    signals: list[dict[str, Any]] = []
    open_indices: list[int] = []
    trend_idx = -1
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
        is_bear = (narr_u == "SHORT") if narr_u is not None else bool(has_fresh_trend and htf["close"] < htf["ema"] and b_close < htf["ema"])
        is_bull = (narr_u == "LONG") if narr_u is not None else bool(has_fresh_trend and htf["close"] > htf["ema"] and b_close > htf["ema"])

        if open_indices:
            still_open: list[int] = []
            for o_idx in open_indices:
                act = signals[o_idx]
                is_long = act["side"] == "long"
                d_sign = 1.0 if is_long else -1.0
                dist = max(abs(act["confirmClose"] - act["sl"]), 1e-9)
                adv_px = b_low if is_long else b_high
                adv_r = min(0.0, ((adv_px - act["confirmClose"]) * d_sign) / dist)
                act["maeR"] = min(float(act["maeR"]), adv_r)
                hit_sl = (b_low <= act["sl"]) if is_long else (b_high >= act["sl"])
                if hit_sl:
                    sl_px = float(act["sl"])
                    gap_filled = (b_open > 0.0) and ((b_open < sl_px) if is_long else (b_open > sl_px))
                    exit_px = (min(b_open, sl_px) if is_long else max(b_open, sl_px)) if b_open > 0.0 else sl_px
                    real_r = round(((exit_px - act["confirmClose"]) * d_sign) / dist, 4) if gap_filled else -1.0
                    act["tradeStatus"] = "SUDO_TP" if act["sudoTpHit"] else "SL"
                    act["exitAt"] = confirm_at
                    act["exitPrice"] = exit_px
                    act["realizedR"] = real_r
                    continue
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
                    continue
                still_open.append(o_idx)
            open_indices = still_open

        b_atr = float(atrs[idx] or 0.0)
        if b_atr <= 0.0:
            b_atr = max(b_high - b_low, b_close * 0.002)
        bar_rng_atr = (b_high - b_low) / max(b_atr, 1e-12)
        bar_vol_z = _bar_log_vol_z(candles, idx, SQZ_VOL_LOOKBACK)
        d_e233_atr = (
            0.0
            if narr_u is not None
            else (
                abs(b_close - float(htf["ema"])) / max(b_atr, 1e-12)
                if (htf and htf["ema"] > 0.0)
                else 999.0
            )
        )

        cur_z2: dict[str, dict[str, Any]] = {}
        scores = bar.get("strategyZ")
        if not isinstance(scores, dict) or scores.get("version") != Z2_SCORE_VERSION:
            scores = score_z2_bar(candles, idx)
        for side in scan_sides:
            score = scores.get(side)
            min_z = Z2_MIN_Z_BY_SIDE.get(side, Z2_SHORT_MIN_Z)
            if (
                score
                and score["eligible"]
                and score["z"] > min_z
                and _day_vwap_spike_ok(side, b_close, b_day_vwap)
            ):
                cur_z2[side] = {
                    "ts": b_time, "high": b_high, "low": b_low,
                    "z": score["z"], "usd": float(bar[Z2_VALUE_FIELDS[side]]),
                    "dayVwap": round(b_day_vwap, 6),
                }

        fr_raw = bar.get("fr")
        fr_val: float | None = None
        if fr_raw is not None and not isinstance(fr_raw, bool):
            try:
                fr_f = float(fr_raw)
                if math.isfinite(fr_f):
                    fr_val = fr_f
            except (TypeError, ValueError):
                fr_val = None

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
                if (
                    bars_ago <= Z2_CONFIRMATION_BARS
                    and broke
                    and trend_ok
                    and d_e233_atr <= Z2_MAX_EMA233_ATR
                    and _day_vwap_confirm_ok(s_side, b_close, b_day_vwap)
                ):
                    watches.pop(s_side, None)
                    entry = b_close
                    sl = (entry + Z2_SL_ATR_MULT * b_atr) if is_short else (entry - Z2_SL_ATR_MULT * b_atr)
                    risk = abs(sl - entry)
                    if risk > 0.0:
                        tp2r = (entry - Z2_TP_R * risk) if is_short else (entry + Z2_TP_R * risk)
                        signals.append({
                            "sym": sym_u,
                            "side": s_side,
                            "setupTag": "Z2",
                            "slAtrMult": Z2_SL_ATR_MULT,
                            "tpRMult": Z2_TP_R,
                            "volZ": w.get("volZ"),
                            "dayVwap": round(b_day_vwap, 6),
                            "spikeAt": w["spikeAt"],
                            "confirmBarAt": b_time,
                            "confirmedAt": confirm_at,
                            "confirmClose": entry,
                            "sl": sl,
                            "tp2r": tp2r,
                            "atr": b_atr,
                            "zScore": w["zScore"],
                            "liquidationUsd": w["liquidationUsd"],
                            "fr": round(fr_val, 8) if fr_val is not None else None,
                            "frBps": fr_bps_v,
                            "tradeStatus": "RUNNING",
                            "maxR": 0.0,
                            "maeR": 0.0,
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
                vol_ok = bar_vol_z is not None and bar_vol_z >= Z2_MIN_VOL_Z
                if (Z2_MAX_SPK_RANGE_ATR is None or bar_rng_atr < Z2_MAX_SPK_RANGE_ATR) and vol_ok and d_e233_atr <= Z2_MAX_EMA233_ATR:
                    z2 = cur_z2[s_side]
                    watches[s_side] = {
                        "sym": sym_u,
                        "side": s_side,
                        "liqSide": s_side,
                        "setupTag": "Z2",
                        "slAtrMult": Z2_SL_ATR_MULT,
                        "tpRMult": Z2_TP_R,
                        "volZ": round(bar_vol_z, 2) if bar_vol_z is not None else 0.0,
                        "dayVwap": z2["dayVwap"],
                        "spikeAt": z2["ts"],
                        "spikeHigh": z2["high"],
                        "spikeLow": z2["low"],
                        "zScore": round(float(z2["z"]), 2),
                        "liquidationUsd": float(z2["usd"]),
                        "atr": b_atr,
                        "ema233": float(htf["ema"]) if htf else 0.0,
                        "frBps": fr_bps_v,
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
                    )
                    act["maxR"] = res_f["max_r"]
                    act["maeR"] = res_f["mae_r"]
                    act["sudoTpHit"] = res_f["sudo_tp_hit"]
                    act["sudoTpAt"] = res_f["sudo_tp_ts"]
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
                0.0
                if narr_u is not None
                else (
                    abs(f_close - float(f_htf["ema"])) / max(f_atr, 1e-12)
                    if (f_htf and f_htf["ema"] > 0.0)
                    else 999.0
                )
            )
            f_bear = (narr_u == "SHORT") if narr_u is not None else bool(f_has_fresh_trend and f_htf["close"] < f_htf["ema"] and f_close < f_htf["ema"])
            f_bull = (narr_u == "LONG") if narr_u is not None else bool(f_has_fresh_trend and f_htf["close"] > f_htf["ema"] and f_close > f_htf["ema"])
            _, _, _, f_day_vwap = _advance_utc_day_vwap(vw_day, vw_spv, vw_sv, f_bar)
            f_scores = score_z2_bar(candles, f_idx, allow_forming=True)
            f_fr_bps: float | None = None
            f_fr_raw = f_bar.get("fr")
            if f_fr_raw is not None and not isinstance(f_fr_raw, bool):
                try:
                    f_fr_f = float(f_fr_raw)
                    if math.isfinite(f_fr_f):
                        f_fr_bps = round(f_fr_f * 10000.0, 3)
                except (TypeError, ValueError):
                    f_fr_bps = None
            for s_side in scan_sides:
                f_trend_ok = f_bear if s_side == "short" else f_bull
                f_sc = f_scores.get(s_side)
                f_min_z = Z2_MIN_Z_BY_SIDE.get(s_side, Z2_SHORT_MIN_Z)
                f_vol_ok = f_vol_z is not None and f_vol_z >= Z2_MIN_VOL_Z
                if (
                    f_trend_ok
                    and f_sc
                    and f_sc.get("eligible")
                    and float(f_sc.get("z") or 0.0) > f_min_z
                    and _day_vwap_spike_ok(s_side, f_close, f_day_vwap)
                    and (Z2_MAX_SPK_RANGE_ATR is None or f_rng_atr < Z2_MAX_SPK_RANGE_ATR)
                    and f_vol_ok
                    and f_d_e233_atr <= Z2_MAX_EMA233_ATR
                ):
                    watches[s_side] = {
                        "sym": sym_u,
                        "side": s_side,
                        "liqSide": s_side,
                        "setupTag": "Z2",
                        "isForming": True,
                        "slAtrMult": Z2_SL_ATR_MULT,
                        "tpRMult": Z2_TP_R,
                        "volZ": round(f_vol_z, 2) if f_vol_z is not None else 0.0,
                        "dayVwap": round(f_day_vwap, 6),
                        "spikeAt": f_ts,
                        "spikeHigh": f_high,
                        "spikeLow": f_low,
                        "zScore": round(float(f_sc["z"]), 2),
                        "liquidationUsd": float(f_bar.get(Z2_VALUE_FIELDS[s_side]) or 0.0),
                        "atr": f_atr,
                        "ema233": float(f_htf["ema"]) if f_htf else 0.0,
                        "frBps": f_fr_bps,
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
    allowed_side: str | None = (
        ("short" if narr_u == "SHORT" else ("long" if narr_u == "LONG" else None))
        if narr_u is not None
        else (
            ("short" if latest_price < latest_ema233 else ("long" if latest_price > latest_ema233 else None))
            if (trend_ready and latest_ema233 > 0.0 and latest_price > 0.0)
            else None
        )
    )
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
    }
    if narr_u is not None:
        out_res["narrative"] = narr_u
        out_res["narrativeOnly"] = True
    return out_res


def scan_symbol_z2_signals(
    sym: str,
    now_ts: int | None = None,
    *,
    apply_allowlist: bool | None = None,
    narrative_bias: str | None = None,
    allow_sqz: bool | None = None,
) -> list[dict[str, Any]]:
    """Scan closed 30m candles for confirmed 30m Liq Z>2 signals."""
    return scan_symbol_z2_state(
        sym,
        now_ts=now_ts,
        apply_allowlist=apply_allowlist,
        narrative_bias=narrative_bias,
        allow_sqz=allow_sqz,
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
        enable_live_execution: bool = False,
        mt5_mod: Any = None,
        min_trade_risk_usd: float = 25.0,
        per_trade_risk_usd: float = 30.0,
        max_book_risk_usd: float | None = 120.0,
        max_open_positions: int | None = 4,
    ) -> None:
        self.store = store
        self._narrative_only_pref: bool | None = None if narrative_only is None else bool(narrative_only)
        narr_active_now = is_narrative_json_mode()
        self.narrative_only = bool(narr_active_now if self._narrative_only_pref is None else self._narrative_only_pref)
        self._narrative_was_active = bool(self.narrative_only and narr_active_now)
        self._last_fail_closed_warn_ts: int = 0
        default_syms = (
            narrative_all_symbols()
            if (self.narrative_only and narr_active_now)
            else (Z2_ALLOWLIST_SYMBOLS if Z2_ALLOWLIST_ENABLED else ALL_Z2_SYMBOLS)
        )
        self.symbols = list(symbols or default_syms)
        self.risk_usd = float(risk_usd)
        self._last_scan_bar: int = 0
        self._watches_by_sym: dict[str, list[dict[str, Any]]] = {}
        self._closed_bars_by_sym: dict[str, dict[str, Any]] = {}
        self._retry_syms: set[str] = set()
        self._recent_signals_by_key: dict[str, dict[str, Any]] = {}
        self.live_executor: Any = None
        if enable_live_execution or mt5_mod is not None:
            from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor

            self.live_executor = Z2LiveExecutor(
                store=store,
                mt5_mod=mt5_mod,
                min_trade_risk_usd=float(min_trade_risk_usd),
                per_trade_risk_usd=float(per_trade_risk_usd),
                max_book_risk_usd=0.0 if max_book_risk_usd is None else float(max_book_risk_usd),
                max_open_positions=0 if max_open_positions is None else int(max_open_positions),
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
            if (age_s is not None and age_s > NARRATIVE_STALE_TTL_SEC) or quotes_stale:
                # Fail-closed on a dead 4h narrative cron or stale quote payload:
                # stale LONG/SHORT/MIXED states must never keep gating signal admission.
                now_stale = int(time.time())
                if now_stale - self._last_fail_closed_warn_ts >= 60:
                    self._last_fail_closed_warn_ts = now_stale
                    why_stale = (
                        "quotes_freshness.stale=True"
                        if quotes_stale and (age_s is None or age_s <= NARRATIVE_STALE_TTL_SEC)
                        else f"{age_s / 3600.0:.1f}h since last cron evaluation > {NARRATIVE_STALE_TTL_SEC // 3600}h TTL"
                    )
                    print(
                        f"[LiqZ2DryTracker] FAIL-CLOSED: macro_narrative.json stale ({why_stale}); halting new signals",
                        flush=True,
                    )
                return (cfg, None, [], True)
            allowed_pairs = narrative_allowed_pairs(cfg)
            all_narr_syms = list(narrative_all_symbols(cfg))
            self.symbols = all_narr_syms
            for sk in list(self._watches_by_sym.keys()):
                ni = get_asset_narrative(sk, cfg)
                if not ni.get("enabled", True) or not ni.get("tradeable", False) or ni["narrative"] not in ("SHORT", "LONG"):
                    self._watches_by_sym.pop(sk, None)
            tradeable_syms = [s for s in all_narr_syms if get_asset_narrative(s, cfg)["tradeable"]]
            return (cfg, allowed_pairs, tradeable_syms, False)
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

    def catch_up_only(self, now_ts: int | None = None) -> dict[str, Any]:
        self.store.archive_legacy_non_z2_dry_trades(keep_setup=Z2_SETUP_TYPE, now_ts=now_ts)
        narr_cfg, allowed_pairs, _, fail_closed = self._active_narrative_gate()
        if fail_closed:
            if hasattr(self.store, "set_kv") and self.store.get_kv("dry_profile") != "NARRATIVE_FAIL_CLOSED":
                self.store.set_kv("dry_profile", "NARRATIVE_FAIL_CLOSED")
        elif allowed_pairs is not None:
            prof = "NARRATIVE_JSON_Z2_BOS" if narr_cfg else None
            sqz_ok = bool(narr_cfg.get("allow_sqz", False)) if narr_cfg else True
            self.store.archive_disallowed_z2_trades(allowed_pairs, keep_setup=Z2_SETUP_TYPE, now_ts=now_ts, profile_name=prof, allow_sqz=sqz_ok)
        elif hasattr(self.store, "set_kv") and self.store.get_kv("dry_profile") != "DUAL_Z2_SQZ_V2":
            self.store.set_kv("dry_profile", "DUAL_Z2_SQZ_V2")
        return reconcile_open_z2_trades(self.store, now_ts=now_ts)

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
            self.store.archive_disallowed_z2_trades(allowed_pairs, keep_setup=Z2_SETUP_TYPE, now_ts=now_i, profile_name=prof, allow_sqz=sqz_ok)
        elif hasattr(self.store, "set_kv") and self.store.get_kv("dry_profile") != "DUAL_Z2_SQZ_V2":
            self.store.set_kv("dry_profile", "DUAL_Z2_SQZ_V2")
        catchup = reconcile_open_z2_trades(self.store, now_ts=now_i)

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
                    )
                return _safe_scan_z2_state(s_in, now_i)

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
                synced = self.store.sync_z2_trades(
                    all_sigs,
                    setup_type=Z2_SETUP_TYPE,
                    risk_usd=self.risk_usd,
                    sudo_tp_r=Z2_SUDO_TP_R,
                    cluster_max_trades=Z2_CLUSTER_MAX_TRADES,
                    allowed_pairs=allowed_pairs,
                    now_ts=now_i,
                )
                for s_item in all_sigs:
                    if str(s_item.get("tradeStatus") or "RUNNING").upper() != "RUNNING":
                        continue
                    sk_u = str(s_item.get("sym") or "").upper().strip()
                    sd_u = str(s_item.get("side") or "").lower().strip()
                    cb_u = int(s_item.get("confirmBarAt") or 0)
                    tag_u = str(s_item.get("setupTag") or "Z2").upper().strip()
                    if sk_u and cb_u > 0 and sd_u in ("long", "short"):
                        self._recent_signals_by_key[f"{sk_u}:{tag_u}:{sd_u}:{cb_u}"] = dict(s_item)
            self._last_scan_bar = cur_bar

        # Keep fresh (<= 15m) RUNNING signals cached across intermediate poll ticks so mid-bar
        # LIVE toggles or temporary spread spikes recovering within 900s still punch automatically.
        for r_key in list(self._recent_signals_by_key.keys()):
            r_sig = self._recent_signals_by_key[r_key]
            conf_at = int(r_sig.get("confirmedAt") or (int(r_sig.get("confirmBarAt") or 0) + Z2_SPIKE_BAR_SEC))
            sk_r = str(r_sig.get("sym") or "").upper().strip()
            sd_r = str(r_sig.get("side") or "").lower().strip()
            if fail_closed or (now_i - conf_at) > 1020 or (allowed_pairs is not None and (sk_r, sd_r) not in allowed_pairs):
                self._recent_signals_by_key.pop(r_key, None)

        live_sigs_in = list(self._recent_signals_by_key.values())
        live_out: dict[str, Any] = {}
        if self.live_executor is not None:
            live_out = self.live_executor.step(
                signals=live_sigs_in,
                closed_bars_by_sym=self._closed_bars_by_sym,
                now_ts=now_i,
            )

        sorted_watches = sorted(
            [w for ws in self._watches_by_sym.values() for w in ws],
            key=lambda x: (-int(x.get("spikeAt") or 0), -float(x.get("liquidationUsd") or 0.0), str(x.get("sym") or "")),
        )
        pnl_sum = self.store.get_dry_pnl_summary()
        cap_lbl = (
            f"Max {int(live_out['max_open_positions'])} Pos"
            if live_out and int(live_out.get("max_open_positions") or 0) > 0
            else ("No Cap" if live_out else "Max 4 Pos")
        )
        min_r_lbl = float(live_out.get("min_trade_risk_usd") or getattr(self.live_executor, "min_trade_risk_usd", 25.0))
        max_r_lbl = float(live_out.get("per_trade_risk_usd") or getattr(self.live_executor, "per_trade_risk_usd", 30.0))
        strat_prof = (
            "NARRATIVE_FAIL_CLOSED (macro_narrative.json corrupt/unavailable — new signals halted)"
            if fail_closed
            else (
                f"Z2_BOS_NARRATIVE ({len(active_syms)} Tradeable · MIXED Blocked · PM288 Day-VWAP · Z2 {Z2_SL_ATR_MULT:.2f}A / {Z2_TP_R:.1f}R · ${min_r_lbl:g}-${max_r_lbl:g} Risk · {cap_lbl} · Spread Gate)"
                if narr_cfg is not None
                else (
                    f"{Z2_SETUP_TYPE} (All {len(self.symbols)} Assets L+S · 4H E233 · PM288 Day-VWAP · "
                    f"Z2 {Z2_SL_ATR_MULT:.2f}A + SQZ {SQZ_SL_ATR_MULT:.2f}A / {Z2_TP_R:.1f}R)"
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
                "min_trade_risk_usd": float(live_out.get("min_trade_risk_usd") or 25.0),
                "per_trade_risk_usd": float(live_out.get("per_trade_risk_usd") or 30.0),
                "max_open_positions": int(live_out["max_open_positions"]) if live_out.get("max_open_positions") is not None else 4,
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
) -> dict[str, Any]:
    try:
        return scan_symbol_z2_state(sym, now_ts=now_ts, narrative_bias=narrative_bias, allow_sqz=allow_sqz, enabled=enabled)
    except Exception:
        return {"sym": _clean_z2_symbol(sym), "signals": [], "watches": [], "lastClosedAt": None}


def _safe_scan_z2(sym: str, now_ts: int) -> list[dict[str, Any]]:
    try:
        return scan_symbol_z2_signals(sym, now_ts=now_ts)
    except Exception:
        return []

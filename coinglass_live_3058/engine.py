"""Real-time CoinGlass 16-Asset Alpha Basket Monitor & Safe Auto-Execution Engine (:3058)."""
from __future__ import annotations

import json
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from coinglass_live_3058.store import CG3058Store, DELTA_3057_STATE, compute_chand_trail, compute_step4r_trail
from liquidation_terminal.engine import liq_z2_tracker as lz
from liquidation_terminal.engine.z2_live_executor import (
    _detect_broker_clock_offset_sec,
    _pick_filling_mode,
    compute_spread_safe_server_sl,
)
from liquidation_terminal.engine.z2_scores import posmed_log1p_z, posmed_modz_log1p
from scripts.cg_legend_cdp_pull import fetch_coinglass_series

DATA_DIR = REPO_ROOT / "historical_data" / "coinglass_real_90d"
SUMMARY_PATH = DATA_DIR / "backtest_summary.json"
LEGEND_HEALTH_PATH = DATA_DIR / "legend_health.json"
NARRATIVE_PATH = REPO_ROOT / "data" / "macro_narrative.json"
NARRATIVE_MAX_AGE_SEC = 8 * 3600


_NARR_CACHE: dict[str, Any] = {"sig": None, "data": {}, "loaded_at": 0}


def load_macro_narrative_map(path: Path = NARRATIVE_PATH, *, now_ts: int | None = None) -> dict[str, dict[str, Any]]:
    """Read `data/macro_narrative.json` (stat-cached) and classify every symbol as SHORT/LONG/MIXED with freshness."""
    now_i = int(time.time() if now_ts is None else now_ts)
    if not path.exists():
        return {}
    try:
        stt = path.stat()
        fsig = (str(path), stt.st_mtime_ns, stt.st_size)
        if _NARR_CACHE["sig"] == fsig:
            raw = _NARR_CACHE["data"]
        else:
            raw = json.loads(path.read_text(encoding="utf-8"))
            _NARR_CACHE["sig"] = fsig
            _NARR_CACHE["data"] = raw
            _NARR_CACHE["loaded_at"] = now_i
    except Exception:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for sym, e in (raw.get("assets") or {}).items():
        if not isinstance(e, dict):
            continue
        narr = str(e.get("narrative") or "MIXED").upper().strip()
        if narr not in ("SHORT", "LONG", "MIXED"):
            narr = "MIXED"
        upd_str = str(e.get("updated_at_utc") or raw.get("updated_at_utc") or "")
        age_sec: int | None = None
        if upd_str:
            try:
                age_sec = max(0, now_i - int(datetime.fromisoformat(upd_str.replace("Z", "+00:00")).timestamp()))
            except Exception:
                age_sec = None
        evu = e.get("evidence_valid_until")
        evu_expired = (evu is not None and int(evu) < now_i)
        stale = (age_sec is None) or (age_sec > NARRATIVE_MAX_AGE_SEC) or evu_expired
        out[sym.upper()] = {
            "narrative": narr,
            "stale": stale,
            "age_h": round(age_sec / 3600.0, 2) if age_sec is not None else None,
            "reason": str(e.get("reason") or "")[:240],
            "updated_at_utc": upd_str,
            "evu_expired": evu_expired,
        }
    return out

DEFAULT_FALLBACK_ALPHA16 = [
    "BTC", "AAVE", "APT", "XRP", "SEI", "XLM", "XAU", "AVAX",
    "ADA", "OP", "FIL", "HBAR", "ETH", "XAG", "SOL", "DOGE",
]


def _norm_ts(v: Any) -> int:
    iv = int(v)
    return iv // 1000 if iv > 1_000_000_000_000 else iv


DELTA_MIN_RISK_INR = 60.0
DELTA_MAX_RISK_INR = 70.0
MT5_MIN_RISK_USD = 20.0
MT5_MAX_RISK_USD = 25.0
MT5_MIN_LOT_MAX_RISK_USD = 45.0
DELTA_LIMIT_REPEG_SEC = 180
DELTA_LIMIT_EXPIRE_SEC = 1800
DELTA_LIMIT_REPEG_MAX_R = 0.35
DELTA_LOW_MARGIN_ALERT_USD = 2.0
BTC_MAX_RET30_PCT = 0.8
SOFT3_BTC_DE233_PCT = 0.0
SOFT3_BTC_R24H_PCT = 1.0
SOFT3_BOS_BARS_MAX = 1.0
SOFT3_MIN_MULT = 0.25
MKT_IMB_24H_SHORT_VETO = 0.30
MKT_IMB_24H_MIN_ASSETS = 12
SPK_VZ_HI_THR = 1.5
VOL_Z_NEW_MIN = 1.5           # Raised from 1.0 (5.2Y: <1.5 bled -62.6R / ex26 -117.7R; 48a CAP=6 +31.0R PF 2.03)
NO_NEG_FUND_SHORT = True      # Block shorting negative funding (5.2Y: <0 bled -171.0R / ex26 -242.4R, 4/4 yrs)
BOS_CONFIRM_TF = "5m"
SHORT_MIN_Z = 1.75
SHORT_MIN_MODZ = -99.0
LONG_MIN_Z = 1.75
LONG_MIN_MODZ = -99.0
WATCH_MAX_BARS_DEFAULT = 12   # 6.0h for crypto & 24/5 metals/oil (best on 22a 5m-exact & 49a)
WATCH_MAX_BARS_EQ_TRADFI = 6  # 3.0h for US equity/ETF perps (6b-12b +13.6R, P=0.991; 6/6 active bled in 3.5-6h)
EQ_TRADFI_SYMS: frozenset[str] = frozenset({
    "AAPL", "AMD", "AMZN", "ANTHROPIC", "AVGO", "COIN", "DRAM", "GOOGL", "INTC",
    "KORU", "META", "MSFT", "MSTR", "NBIS", "NFLX", "NVDA", "PLTR", "QQQ", "SOXL",
    "SPCX", "TQQQ", "TSLA", "TSM",
})


def watch_max_bars_for(sym: str) -> int:
    """Max 30m watch-to-BOS window: 6 bars (3h) for US equity/ETF perps, 12 bars (6h) otherwise."""
    return WATCH_MAX_BARS_EQ_TRADFI if str(sym).upper() in EQ_TRADFI_SYMS else WATCH_MAX_BARS_DEFAULT
FAPI_5M_CACHE_SEC = 20
FAPI_5M_BREAKER_SEC = 60
FAPI_5M_LIMIT = 100


def compute_soft_regime_mult(
    btc_de233: float | None,
    btc_r24h: float | None,
    bos_bars: float | None,
    *,
    side: str = "short",
) -> tuple[float, list[str]]:
    """Validated SOFT3_FL25 risk throttle (542d exact parity: MDD 110.9->58.0R @10bp, d=+85.2R [+9.8,+159.1] P=0.988 @20bp).

    Fail-open (returns 1.0, []) when inputs are missing or side != 'short'.
    """
    if str(side).lower() != "short":
        return 1.0, []
    mult = 1.0
    tags: list[str] = []
    if btc_de233 is not None and math.isfinite(float(btc_de233)) and float(btc_de233) > SOFT3_BTC_DE233_PCT:
        mult *= 0.5
        tags.append("BTC_E233_UP")
    if btc_r24h is not None and math.isfinite(float(btc_r24h)) and float(btc_r24h) > SOFT3_BTC_R24H_PCT:
        mult *= 0.5
        tags.append("BTC_R24H_GT1")
    if bos_bars is not None and math.isfinite(float(bos_bars)) and float(bos_bars) <= SOFT3_BOS_BARS_MAX:
        mult *= 0.5
        tags.append("BOS_1B")
    return round(max(SOFT3_MIN_MULT, mult), 4), tags


def compute_market_liq_imbalance(
    caches: dict[str, dict[str, Any]],
    *,
    confirm_ts: int | None = None,
    bar_sec: int = 1800,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Strictly causal 1h/4h/12h/24h market-wide Total Liquidations dominance across cached 30m assets.

    Verified 542d exact engine parity (n=1,117): VETO mkt_imb_24h > +0.30 + SOFT3_FL25
      10bp: +131.8R (PF 1.38, MDD 38.2R [-66%], DSR 0.50, M+ 10/18, d=+114.7R P=0.987)
      20bp: +101.4R (PF 1.28, MDD 51.8R [-69%], DSR 0.29, M+ 10/18, d=+151.3R P=0.997)
    """
    ref_close = (int(confirm_ts) + int(bar_sec)) if confirm_ts is not None else int(time.time() if now_ts is None else now_ts)
    windows = (("1h", 2), ("4h", 8), ("12h", 24), ("24h", 48))
    tot_s = {k: 0.0 for k, _ in windows}
    tot_l = {k: 0.0 for k, _ in windows}
    alt_s24 = alt_l24 = 0.0
    btc_s24 = btc_l24 = 0.0
    sdom_num = {k: 0 for k, _ in windows}
    sdom_den = {k: 0 for k, _ in windows}
    top_sym24 = ""
    top_s24 = 0.0
    assets_24h = 0

    for sym, cache in caches.items():
        cs = cache.get("candles") or []
        if not cs:
            continue
        closed = [c for c in cs if (int(c["time"]) + 1800) <= ref_close]
        if not closed:
            continue
        sym_u = str(sym).upper()
        for k, nb in windows:
            tail = closed[-nb:]
            if len(tail) < nb:
                continue
            ss = sum(max(0.0, float(c.get("short_liq") or 0.0)) for c in tail)
            ll = sum(max(0.0, float(c.get("long_liq") or 0.0)) for c in tail)
            tot_s[k] += ss
            tot_l[k] += ll
            if (ss + ll) > 0.0:
                sdom_den[k] += 1
                if ss > ll:
                    sdom_num[k] += 1
                if k == "24h":
                    assets_24h += 1
                    if sym_u == "BTC":
                        btc_s24, btc_l24 = ss, ll
                    elif sym_u != "ETH":
                        alt_s24 += ss
                        alt_l24 += ll
                    if ss > top_s24:
                        top_s24 = ss
                        top_sym24 = sym_u

    def _imb(ss: float, ll: float) -> float | None:
        return round((ss - ll) / (ss + ll), 4) if (ss + ll) > 0.0 else None

    imb_24h = _imb(tot_s["24h"], tot_l["24h"])
    sdom_24h = round(sdom_num["24h"] / sdom_den["24h"], 4) if sdom_den["24h"] > 0 else None
    sdom_12h = round(sdom_num["12h"] / sdom_den["12h"], 4) if sdom_den["12h"] > 0 else None
    top_share = round(top_s24 / tot_s["24h"], 4) if tot_s["24h"] > 0.0 else 0.0
    if assets_24h < MKT_IMB_24H_MIN_ASSETS or imb_24h is None:
        regime = "WARMUP"
    elif imb_24h > MKT_IMB_24H_SHORT_VETO:
        regime = "SHORT_SQZ_VETO"
    elif imb_24h < -MKT_IMB_24H_SHORT_VETO:
        regime = "LONG_LIQ_BEAR"
    else:
        regime = "NEUTRAL"

    return {
        "regime": regime,
        "imb_1h": _imb(tot_s["1h"], tot_l["1h"]),
        "imb_4h": _imb(tot_s["4h"], tot_l["4h"]),
        "imb_12h": _imb(tot_s["12h"], tot_l["12h"]),
        "imb_24h": imb_24h,
        "btc_imb_24h": _imb(btc_s24, btc_l24),
        "alt_imb_24h": _imb(alt_s24, alt_l24),
        "sdom_12h": sdom_12h,
        "sdom_24h": sdom_24h,
        "usd_s_24h": round(tot_s["24h"], 0),
        "usd_l_24h": round(tot_l["24h"], 0),
        "assets_with_liq_24h": assets_24h,
        "top_short_sym": top_sym24,
        "top_short_share": top_share,
        "veto_thr": MKT_IMB_24H_SHORT_VETO,
    }


def _confirm_bar_sec(cfm: dict[str, Any]) -> int:
    return 300 if str(cfm.get("confirm_tf") or "30m").lower() == "5m" else 1800
FACTOR_TWIN_GROUPS: dict[str, tuple[str, ...]] = {
    "GOLD": ("XAU", "PAXG"),
    "OIL": ("CL", "BZ"),
}
SNAPSHOT_DIR = REPO_ROOT / "historical_data" / "stopmap_live"


def factor_twin_siblings(sym: str) -> tuple[str, ...]:
    """Return other proxy symbols sharing identical underlying factor exposure (e.g. XAU <-> PAXG, CL <-> BZ)."""
    s_u = str(sym).upper()
    for members in FACTOR_TWIN_GROUPS.values():
        if s_u in members:
            return tuple(m for m in members if m != s_u)
    return ()


def signal_rank_score(cfm: dict[str, Any], ev: dict[str, Any]) -> tuple[float, float]:
    """Deterministic ranking score for burst-bar allocation: Z * max(0.5, VolZ), then CUSUM.

    Uses pure Z (not ModZ) so sparse dust assets with collapsed MAD<=0.15 cannot outrank
    genuinely stronger liquidation z-scores (e.g. XAU Z=3.50/ModZ=33.88 vs DOT Z=3.89/ModZ=15.53).
    """
    z = float(cfm.get("short_z") if cfm.get("short_z") is not None else 0.0)
    vz = max(0.5, float(ev.get("vol_z") or 0.5))
    cu = float(cfm.get("cusum_up") or 0.0)
    return (z * vz, cu)


def delta_basis_cap_pct(sym: str, cg_entry_px: float, atr: float) -> float:
    """Return max allowed |Delta_mid - CG_px| / CG_px (handles XAUTUSD/BZ/INTC structural basis vs 1.0% default)."""
    s_u = str(sym).upper()
    atr_pct = (0.6 * float(atr) / float(cg_entry_px)) if (cg_entry_px > 0.0 and atr > 0.0) else 0.0
    if s_u in ("BZ", "INTC"):
        return max(atr_pct, 0.045)
    if s_u == "XAU":
        return max(atr_pct, 0.015)
    return max(atr_pct, 0.010)


def mt5_basis_cap_and_sl_dist(sym: str, mt5_mid: float, cg_entry_px: float, cg_sl_dist: float, atr: float) -> tuple[float, float]:
    """Return (max_basis_abs, scaled_sl_dist) handling structural cash-vs-perp basis (XAU 0.6%, CL 1.5%, GOOGL 2.5%, BZ 4.0%, INTC 4.5%)."""
    s_u = sym.upper()
    if s_u == "BZ":
        max_b = max(0.6 * atr, 0.04 * mt5_mid)
    elif s_u == "INTC":
        max_b = max(0.6 * atr, 0.045 * mt5_mid)
    elif s_u == "GOOGL":
        max_b = max(0.6 * atr, 0.025 * mt5_mid)
    elif s_u == "CL":
        max_b = max(0.6 * atr, 0.015 * mt5_mid)
    elif s_u == "XAU":
        max_b = max(0.6 * atr, 0.006 * mt5_mid)
    else:
        max_b = 0.6 * atr
    # Preserve exact % stop distance when cash CFD trades at a structural offset from perp (e.g. Brent +3.1%)
    if cg_entry_px > 0.0 and mt5_mid > 0.0 and (abs(mt5_mid - cg_entry_px) / cg_entry_px) > 0.005:
        sl_scaled = cg_sl_dist * (mt5_mid / cg_entry_px)
    else:
        sl_scaled = cg_sl_dist
    return max_b, sl_scaled


def _mt5_loss_usd(mt5_mod: Any, mt5_sym: str, side: str, open_px: float, sl_px: float, lots: float, inf: Any) -> float:
    """Compute exact MT5 stop-loss dollar risk preferring order_calc_profit over tick_value."""
    sl_dist = abs(float(open_px) - float(sl_px))
    if sl_dist <= 0.0 or lots <= 0.0:
        return 0.0
    is_s = str(side).lower() in ("short", "sell", "1")
    if mt5_mod is not None and hasattr(mt5_mod, "order_calc_profit"):
        try:
            ot = int(getattr(mt5_mod, "ORDER_TYPE_SELL", 1) if is_s else getattr(mt5_mod, "ORDER_TYPE_BUY", 0))
            pnl = mt5_mod.order_calc_profit(ot, mt5_sym, float(lots), float(open_px), float(sl_px))
            if pnl is not None and math.isfinite(float(pnl)) and abs(float(pnl)) > 0.0:
                return abs(min(0.0, float(pnl))) if float(pnl) < 0.0 else abs(float(pnl))
        except Exception:
            pass
    csize = float(getattr(inf, "trade_contract_size", 0.0) or 0.0) if inf is not None else 0.0
    if csize > 0.0:
        return sl_dist * csize * float(lots)
    t_val = float(getattr(inf, "trade_tick_value", 0.0) or 0.0) if inf is not None else 0.0
    t_sz = float(getattr(inf, "trade_tick_size", 0.0) or 0.0) if inf is not None else 0.0
    if t_val > 0.0 and t_sz > 0.0:
        return (sl_dist / t_sz) * t_val * float(lots)
    return 0.0


def compute_mt5_order_lots(
    *,
    mt5_mod: Any,
    mt5_sym: str,
    side: str,
    fill_px: float,
    sl_px: float,
    inf: Any,
    session_mult: float = 1.0,
    min_risk_usd: float = MT5_MIN_RISK_USD,
    max_risk_usd: float = MT5_MAX_RISK_USD,
    min_lot_max_risk_usd: float = MT5_MIN_LOT_MAX_RISK_USD,
    target_override: float | None = None,
    allow_min_lot_over_cap: bool = False,
) -> tuple[float, float, str]:
    """Size MT5 order inside [$20, $25] risk band via order_calc_profit, else minimum lot size."""
    vmin = float(getattr(inf, "volume_min", 0.01) or 0.01)
    vmax = float(getattr(inf, "volume_max", 100.0) or 100.0)
    step = float(getattr(inf, "volume_step", 0.01) or 0.01)
    vol_dec = _step_decimals(step)
    # Use 1.0 lot for linear per-lot loss (avoids cent-rounding distortion on tiny 0.01 crypto lots)
    loss_1lot = _mt5_loss_usd(mt5_mod, mt5_sym, side, fill_px, sl_px, 1.0, inf)
    if loss_1lot <= 0.0:
        return 0.0, 0.0, "INVALID_LOSS_CALC"
    loss_min = loss_1lot * vmin
    if loss_min > max_risk_usd + 1e-9:
        if loss_min <= min_lot_max_risk_usd + 1e-9:
            return vmin, round(loss_min, 2), "MIN_LOT_OVER_25"
        if allow_min_lot_over_cap:
            return vmin, round(loss_min, 2), f"MIN_LOT_OVER_CAP_ALLOWED(${loss_min:.2f}>${min_lot_max_risk_usd:.2f})"
        return 0.0, round(loss_min, 2), f"MIN_LOT_OVER_CAP(${loss_min:.2f}>${min_lot_max_risk_usd:.2f})"

    target_usd = float(target_override) if target_override is not None else (max_risk_usd if session_mult >= 0.99 else min_risk_usd)
    target_usd = max(min_risk_usd, min(max_risk_usd, target_usd))
    loss_step = loss_1lot * step
    k_min = max(1, int(math.ceil((vmin - 1e-12) / step)))
    k_max = max(k_min, int(math.floor((vmax + 1e-12) / step)))
    k = max(k_min, min(k_max, int(math.floor(target_usd / loss_step))))
    while k < k_max and (k * loss_step) < min_risk_usd - 1e-9 and ((k + 1) * loss_step) <= max_risk_usd + 1e-9:
        k += 1
    while k > k_min and (k * loss_step) > max_risk_usd + 1e-9:
        k -= 1
    lots = round(k * step, vol_dec)
    loss = round(loss_1lot * lots, 2)
    if min_risk_usd - 0.05 <= loss <= max_risk_usd + 0.05:
        mode = "BAND_20_25"
    elif lots <= vmin + 1e-12:
        mode = "MIN_LOT_UNDER_20"
    elif lots >= vmax - 1e-12:
        mode = "VMAX_CAP"
    else:
        mode = "STEP_UNDER_20"
    return lots, loss, mode


def evaluate_bid_touch(
    is_short: bool,
    bid: float,
    ask: float,
    logical_sl: float,
    norm_ceil_bps: float,
    entry_sp: float,
) -> bool:
    """Spread-immune Bid-SL trigger matching MT5 chart candles (ignores Ask/widening spikes)."""
    if bid <= 0.0 or ask <= 0.0 or ask < bid:
        return False
    if is_short:
        return bid >= logical_sl
    mid = 0.5 * (bid + ask)
    cur_sp_bps = ((ask - bid) / mid * 10000.0) if mid > 0.0 else 99999.0
    return (bid <= logical_sl) and (cur_sp_bps <= norm_ceil_bps or ask <= logical_sl + entry_sp)


def _step_decimals(step: float) -> int:
    try:
        exp = Decimal(str(step)).normalize().as_tuple().exponent
        return max(0, int(-exp))
    except Exception:
        return 2


def _compute_weekly_fib_levels(candles: list[dict[str, Any]], now_ts: int) -> dict[str, float] | None:
    """Strictly causal prior-completed-week (Mon 00:00 UTC) Fibonacci Pivot levels matching Legend Auto on 30m."""
    cur_wk = (int(now_ts) + 3 * 86400) // (7 * 86400)
    prev_wk = cur_wk - 1
    pw = [c for c in candles if ((int(c["time"]) + 3 * 86400) // (7 * 86400)) == prev_wk]
    if len(pw) < 24:
        return None
    ph = max(float(c["high"]) for c in pw)
    pl = min(float(c["low"]) for c in pw)
    pc = float(pw[-1]["close"])
    rng = ph - pl
    tp = (ph + pl + pc) / 3.0
    return {
        "S3": tp - rng, "S2": tp - 0.618 * rng, "S1": tp - 0.382 * rng,
        "P": tp, "R1": tp + 0.382 * rng, "R2": tp + 0.618 * rng, "R3": tp + rng,
    }


def _nearest_wfib_tag(levels: dict[str, float] | None, high: float, close: float, atr: float) -> tuple[str | None, float | None, float | None]:
    """Return (label, price, dist_atr) if a Weekly Fib level is near/touched for display-only confluence telemetry."""
    if not levels or close <= 0.0:
        return None, None, None
    at = max(float(atr), close * 0.001)
    best_lbl, best_px, best_d = None, None, 1e9
    for lbl in ("S2", "S1", "P", "R1", "R2"):
        lv = float(levels[lbl])
        d_atr = abs(close - lv) / at
        if d_atr < best_d:
            best_lbl, best_px, best_d = lbl, lv, d_atr
    if best_lbl is not None and high >= float(levels[best_lbl]) - 0.35 * at and close < float(levels[best_lbl]):
        return f"REJ:{best_lbl}", round(float(best_px), 6), round(float(best_d), 2)
    return best_lbl, round(float(best_px), 6) if best_px is not None else None, round(float(best_d), 2)


def _count_bar_gaps(candles: list[dict[str, Any]], bar_sec: int = 1800) -> int:
    gaps = 0
    for i in range(1, len(candles)):
        if int(candles[i]["time"]) - int(candles[i - 1]["time"]) > bar_sec:
            gaps += 1
    return gaps


def evaluate_cg_asset_state(
    sym: str,
    candles: list[dict[str, Any]],
    h4_close_ts: list[int],
    h4_ema: list[float],
    *,
    short_min_z: float = SHORT_MIN_Z,
    short_min_mz: float = SHORT_MIN_MODZ,
    long_min_z: float = LONG_MIN_Z,
    long_min_mz: float = LONG_MIN_MODZ,
    confirm_min_vz: float = -0.5,
    r0b_pct: float = 0.18,
    sl_atr_floor: float = 2.0,
    sl_pad_atr: float = 0.25,
    sl_max_atr: float = 4.5,
    tp_r: float = 6.0,
    vwap_mode: str = "HIGH_GE_CW",
    vwap_sd_min: float = 1.1,
    now_ts: int | None = None,
    narrative_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Causal CLOSED-bar Champion C (Pure Z>2.0 [ModZ off], VolZ>=1.0, Wick>=VWAP+-1.1 SD & Close past VWAP, R0b>18%, StructSL>=2.0A, TP 6.0R, CHAND_3.25ATR w/ pre-rungs 1.50->-0.50R & 1.75->+0.05R) + LIVE forming bar."""
    now_i = int(time.time() if now_ts is None else now_ts)
    narr = str((narrative_info or {}).get("narrative") or "UNSET").upper() if narrative_info is not None else "UNSET"
    narr_stale = bool((narrative_info or {}).get("stale", False)) if narrative_info is not None else False
    if narrative_info is None:
        narr_meta = {"narrative": "UNSET", "narrative_stale": False, "narrative_age_h": None, "narrative_reason": ""}
    else:
        narr_meta = {
            "narrative": narr,
            "narrative_stale": narr_stale,
            "narrative_age_h": narrative_info.get("age_h"),
            "narrative_reason": narrative_info.get("reason", ""),
        }
    active_sides: tuple[str, ...] = ()
    if not narr_stale:
        if narr == "SHORT":
            active_sides = ("short",)
        elif narr == "LONG":
            active_sides = ("long",)

    ordered = sorted({int(c["time"]): c for c in candles}.values(), key=lambda x: int(x["time"]))
    closed = [c for c in ordered if (int(c["time"]) + 1800) <= now_i]
    forming = next((c for c in reversed(ordered) if (int(c["time"]) + 1800) > now_i), None)
    if len(closed) < 300:
        return {"sym": sym, "state": "WARMUP", "bars": len(closed), "gap_count": 0, **narr_meta, "watch": None, "confirmed": None}

    atrs = lz._compute_local_atr14(closed)
    cus = lz._compute_cusum_up_series(closed)
    h1_e = lz._compute_1h_ema233_series(closed)
    s_vals = [float(c["short_liq"]) for c in closed]
    l_vals = [float(c["long_liq"]) for c in closed]

    h4_idx = -1
    vw_day, vw_spv, vw_sp2v, vw_sv = -1, 0.0, 0.0, 0.0
    watches: dict[str, dict[str, Any]] = {}
    latest_confirm: dict[str, Any] | None = None
    latest_veto: dict[str, Any] | None = None

    scan_from = max(0, len(closed) - 480)
    last_metrics: dict[str, Any] = {}
    last_r0b_reason = ""
    last_r0b_idx = -9999

    for i in range(len(closed)):
        c = closed[i]
        t = int(c["time"])
        c_ts = t + 1800
        day = t // 86400
        if day != vw_day:
            vw_day, vw_spv, vw_sp2v, vw_sv = day, 0.0, 0.0, 0.0
        tp3 = (float(c["high"]) + float(c["low"]) + float(c["close"])) / 3.0
        qv = max(0.0, float(c.get("qvol") or 0.0))
        vw_spv += tp3 * qv
        vw_sp2v += tp3 * tp3 * qv
        vw_sv += qv
        day_vwap = vw_spv / vw_sv if vw_sv > 0 else float(c["close"])
        vw_var = max(0.0, vw_sp2v / vw_sv - day_vwap * day_vwap) if vw_sv > 0 else 0.0
        vw_sd = vw_var ** 0.5
        vw_up = day_vwap + vwap_sd_min * vw_sd
        vw_dn = day_vwap - vwap_sd_min * vw_sd
        while h4_idx + 1 < len(h4_close_ts) and h4_close_ts[h4_idx + 1] <= c_ts:
            h4_idx += 1
        e4 = h4_ema[h4_idx] if h4_idx >= 0 else None
        if i < max(288, scan_from):
            continue
        atr = float(atrs[i]) if atrs[i] > 0 else max(float(c["high"]) - float(c["low"]), float(c["close"]) * 0.002)
        vz = lz._bar_log_vol_z(closed, i)
        px = float(c["close"])
        d_e4_pct = abs(px - e4) / e4 if (e4 and e4 > 0) else None
        e1 = float(h1_e[i]) if (i < len(h1_e) and h1_e[i] is not None) else None
        cu = float(cus[i]) if i < len(cus) else 0.0
        hist_s = s_vals[i - 288:i]
        hist_l = l_vals[i - 288:i]
        sz = posmed_log1p_z(hist_s, s_vals[i], win=288) if (s_vals[i] > 0 and sum(1 for x in hist_s if x > 0) >= 10) else None
        smz = posmed_modz_log1p(hist_s, s_vals[i], win=288) if (s_vals[i] > 0 and sum(1 for x in hist_s if x > 0) >= 10) else None
        lz_v = posmed_log1p_z(hist_l, l_vals[i], win=288) if (l_vals[i] > 0 and sum(1 for x in hist_l if x > 0) >= 10) else None
        lmz_v = posmed_modz_log1p(hist_l, l_vals[i], win=288) if (l_vals[i] > 0 and sum(1 for x in hist_l if x > 0) >= 10) else None

        r0b_blocked_reason = ""
        for side in active_sides:
            is_s = side == "short"
            t_ok = e4 is not None and ((px < e4) if is_s else (px > e4))
            w = watches.get(side)
            confirmed = False
            if w is not None:
                ago = i - w["idx"]
                brk = (px < w["low"]) if is_s else (px > w["high"])
                if ago > watch_max_bars_for(sym) or not t_ok:
                    watches.pop(side, None)
                elif brk and ago >= 1:
                    c_r0b = True
                    if is_s and r0b_pct > 0 and d_e4_pct is not None and d_e4_pct > r0b_pct:
                        c_r0b = (e1 is not None and px < e1 and w["cusum"] >= 3.0)
                    if (vz is not None and vz >= confirm_min_vz) and c_r0b:
                        if is_s:
                            d_struct = abs((w["high"] + sl_pad_atr * atr) - px)
                            sl_dist = max(sl_atr_floor * atr, min(sl_max_atr * atr, d_struct))
                            sl = px + sl_dist
                            tp = px - tp_r * sl_dist
                        else:
                            d_struct = abs(px - (w["low"] - sl_pad_atr * atr))
                            sl_dist = max(sl_atr_floor * atr, min(sl_max_atr * atr, d_struct))
                            sl = px - sl_dist
                            tp = px + tp_r * sl_dist
                        sl_clamped_inside = bool(d_struct > sl_max_atr * atr + 1e-12)
                        hr_utc = (t % 86400) // 3600
                        is_ny = 14 <= hr_utc < 21
                        latest_confirm = {
                            "sym": sym,
                            "side": side,
                            "confirm_tf": "30m",
                            "confirm_bar_ts": t,
                            "spike_bar_ts": w["ts"],
                            "entry_px": px,
                            "sl_px": sl,
                            "tp_px": tp,
                            "atr": atr,
                            "sl_clamped_inside_struct": sl_clamped_inside,
                            "short_z": w["z"],
                            "short_modz": w["mz"],
                            "short_liq_usd": w["usd"],
                            "cusum_up": w["cusum"],
                            "spike_vz": round(float(w["vz"]), 3) if w.get("vz") is not None else None,
                            "is_ny_session": is_ny,
                            "session_mult": 1.0 if is_ny else 0.5,
                            "tp_r": tp_r,
                            "bars_ago_from_now": (len(closed) - 1) - i,
                        }
                        confirmed = True
                    else:
                        latest_veto = {
                            "sym": sym,
                            "side": side,
                            "bar_ts": t,
                            "reason": f"VOLZ_LT_{confirm_min_vz:.2f}" if (vz is None or vz < confirm_min_vz) else "R0B_CONFIRM_FAIL",
                            "vol_z": round(float(vz), 2) if vz is not None else None,
                            "trigger_px": w["low"] if is_s else w["high"],
                            "close_px": px,
                            "bars_ago_from_now": (len(closed) - 1) - i,
                        }
                    watches.pop(side, None)

            if (not confirmed) and t_ok:
                cur_liq = s_vals[i] if is_s else l_vals[i]
                z_cur = sz if is_s else lz_v
                mz_cur = smz if is_s else lmz_v
                if cur_liq > 0 and z_cur is not None and mz_cur is not None:
                    z_ok = (
                        ((short_min_z <= -90 or z_cur > short_min_z) and (short_min_mz <= -90 or mz_cur > short_min_mz))
                        if is_s
                        else ((long_min_z <= -90 or z_cur > long_min_z) and (long_min_mz <= -90 or mz_cur > long_min_mz))
                    )
                    hi_i, lo_i = float(c["high"]), float(c["low"])
                    if vwap_mode == "NONE":
                        vw_ok = True
                    elif vwap_mode == "CLOSE_GE" and vwap_sd_min > 0:
                        vw_ok = (vw_sd > 0.0 and px >= vw_up) if is_s else (vw_sd > 0.0 and px <= vw_dn)
                    elif vwap_mode == "HIGH_GE_CW" and vwap_sd_min > 0:
                        vw_ok = (px > day_vwap and hi_i >= vw_up) if is_s else (px < day_vwap and lo_i <= vw_dn)
                    else:
                        vw_ok = (px > day_vwap) if is_s else (px < day_vwap)
                    v_ok = vz is not None and vz >= (0.0 if side in watches else VOL_Z_NEW_MIN)
                    r0b_ok = True
                    if is_s and r0b_pct > 0 and d_e4_pct is not None and d_e4_pct > r0b_pct:
                        if e1 is not None and px >= e1:
                            r0b_ok = False
                            r0b_blocked_reason = f"R0b>{int(r0b_pct*100)}%: >1H E233"
                        elif cu < 3.0:
                            r0b_ok = False
                            r0b_blocked_reason = f"R0b>{int(r0b_pct*100)}%: CUSUM<3"
                    if z_ok and vw_ok and v_ok:
                        if r0b_ok:
                            watches[side] = {
                                "idx": i, "ts": t, "low": float(c["low"]), "high": float(c["high"]),
                                "z": float(z_cur), "mz": float(mz_cur), "usd": cur_liq, "cusum": cu, "vz": float(vz),
                            }
                        else:
                            last_r0b_reason = r0b_blocked_reason
                            last_r0b_idx = i

        if i == len(closed) - 1:
            active_r0b = r0b_blocked_reason or (last_r0b_reason if (i - last_r0b_idx) <= 12 else "")
            last_metrics = {
                "last_bar_ts": t,
                "last_bar_utc": datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
                "closed_price": px,
                "price": px,
                "high": float(c["high"]),
                "low": float(c["low"]),
                "closed_short_liq_usd": round(s_vals[i], 2),
                "closed_long_liq_usd": round(l_vals[i], 2),
                "short_liq_usd": round(s_vals[i], 2),
                "long_liq_usd": round(l_vals[i], 2),
                "short_z": round(sz, 2) if sz is not None else None,
                "short_modz": round(smz, 2) if smz is not None else None,
                "long_z": round(lz_v, 2) if lz_v is not None else None,
                "long_modz": round(lmz_v, 2) if lmz_v is not None else None,
                "vol_z": round(vz, 2) if vz is not None else None,
                "ema233_4h": round(e4, 6) if e4 is not None else None,
                "d_ema233_pct": round(((px - e4) / e4) * 100.0, 2) if (e4 and e4 > 0) else None,
                "ema233_1h": round(e1, 6) if e1 is not None else None,
                "atr": round(float(atr), 8) if atr > 0.0 else None,
                "cusum_up": round(cu, 2),
                "day_vwap": round(day_vwap, 6),
                "vwap_sd": round(vw_sd, 6),
                "vwap_up": round(vw_up, 6),
                "vwap_dn": round(vw_dn, 6),
                "r0b_blocked": active_r0b,
            }
            wfib = _compute_weekly_fib_levels(closed, t)
            wf_lbl, wf_px, wf_d = _nearest_wfib_tag(wfib, float(c["high"]), px, atr)
            last_metrics["wfib_tag"] = wf_lbl
            last_metrics["wfib_px"] = wf_px
            last_metrics["wfib_dist_atr"] = wf_d

    # Live FORMING 30m bar telemetry (display + live STEP3 trailing SL/TP checks — NEVER triggers BOS!)
    if forming is not None:
        fs = float(forming.get("short_liq") or 0.0)
        fl = float(forming.get("long_liq") or 0.0)
        fpx = float(forming["close"])
        hist_s_live = s_vals[-288:]
        hist_l_live = l_vals[-288:]
        fsz = posmed_log1p_z(hist_s_live, fs, win=288) if sum(1 for x in hist_s_live if x > 0) >= 10 else None
        fsmz = posmed_modz_log1p(hist_s_live, fs, win=288) if sum(1 for x in hist_s_live if x > 0) >= 10 else None
        flz = posmed_log1p_z(hist_l_live, fl, win=288) if sum(1 for x in hist_l_live if x > 0) >= 10 else None
        flmz = posmed_modz_log1p(hist_l_live, fl, win=288) if sum(1 for x in hist_l_live if x > 0) >= 10 else None
        last_metrics.update({
            "is_forming": True,
            "forming_bar_ts": int(forming["time"]),
            "forming_bar_utc": datetime.fromtimestamp(int(forming["time"]), tz=timezone.utc).strftime("%m-%d %H:%M"),
            "price": fpx,
            "high": max(float(forming["high"]), float(last_metrics.get("high") or 0.0)) if last_metrics.get("last_bar_ts") == int(forming["time"]) else float(forming["high"]),
            "low": float(forming["low"]),
            "short_liq_usd": round(fs, 2),
            "long_liq_usd": round(fl, 2),
            "short_z": round(fsz, 2) if fsz is not None else last_metrics.get("short_z"),
            "short_modz": round(fsmz, 2) if fsmz is not None else last_metrics.get("short_modz"),
            "long_z": round(flz, 2) if flz is not None else last_metrics.get("long_z"),
            "long_modz": round(flmz, 2) if flmz is not None else last_metrics.get("long_modz"),
            "d_ema233_pct": round(((fpx - last_metrics["ema233_4h"]) / last_metrics["ema233_4h"]) * 100.0, 2) if (last_metrics.get("ema233_4h") and last_metrics["ema233_4h"] > 0) else last_metrics.get("d_ema233_pct"),
        })
    else:
        last_metrics["is_forming"] = False

    active_watch = watches.get("short") or watches.get("long")
    active_side = "short" if "short" in watches else ("long" if "long" in watches else None)
    state = "IDLE"
    if narr_stale:
        state = "NARR_STALE"
    elif narr == "MIXED" and narrative_info is not None:
        state = "NARR_MIXED"
    elif latest_confirm and latest_confirm["bars_ago_from_now"] == 0:
        state = "CONFIRMED_NEW"
    elif active_watch:
        state = "WATCH_ARMED"
    elif last_metrics.get("r0b_blocked"):
        state = "R0B_BLOCKED"
    elif narr == "SHORT" and (last_metrics.get("d_ema233_pct") or 0.0) > 0:
        state = "ABOVE_4H_E233"
    elif narr == "LONG" and (last_metrics.get("d_ema233_pct") or 0.0) < 0:
        state = "BELOW_4H_E233"

    return {
        "sym": sym,
        "state": state,
        "bars": len(closed),
        "gap_count": _count_bar_gaps(closed[-300:], 1800),
        **narr_meta,
        **last_metrics,
        "watch": (
            {
                "side": active_side,
                "spike_ts": active_watch["ts"],
                "spike_utc": datetime.fromtimestamp(active_watch["ts"], tz=timezone.utc).strftime("%H:%M"),
                "trigger_px": active_watch["low"] if active_side == "short" else active_watch["high"],
                "spike_low": active_watch["low"],
                "spike_high": active_watch["high"],
                "usd": active_watch["usd"],
                "cusum": active_watch["cusum"],
                "vz": round(float(active_watch["vz"]), 3) if active_watch.get("vz") is not None else None,
                "z": round(active_watch["z"], 2),
                "modz": round(active_watch["mz"], 2),
                "bars_left": max(0, watch_max_bars_for(sym) - ((len(closed) - 1) - active_watch["idx"])),
                "max_bars": watch_max_bars_for(sym),
                "confirm_tf": "30m",
            }
            if active_watch
            else None
        ),
        "confirmed": latest_confirm if (latest_confirm and latest_confirm["bars_ago_from_now"] <= 2) else None,
        "last_veto": latest_veto if (latest_veto and latest_veto["bars_ago_from_now"] <= 2) else None,
    }


def check_5m_bos_confirmation(
    sym: str,
    ev: dict[str, Any],
    bars_5m: list[dict[str, Any]],
    h4_close_ts: list[int],
    h4_ema: list[float],
    *,
    r0b_pct: float = 0.18,
    sl_atr_floor: float = 2.0,
    sl_pad_atr: float = 0.25,
    sl_max_atr: float = 4.5,
    tp_r: float = 6.0,
    narrative_gate: bool = True,
    require_ema233_trend: bool = True,
    now_ts: int | None = None,
) -> dict[str, Any] | None:
    """Strictly causal 5m closed-bar BOS confirmation on an armed 30m CoinGlass liquidation spike.

    Verified edge (`30M_LIQ_5M_LOW`, 22 overlap assets, 76d, 5m-exact SL-first exits):
      4bp RT: +400.4R (PF 3.02, Sh +6.55) vs BASE_30M_LOW +336.0R (dBase +64.4R, t=+2.42)
      10bp+0.10R SL: +337.5R (PF 2.45, Sh +5.56) vs +280.9R (dBase +56.6R, t=+2.12), 15/22 assets, 4/4 months.
    """
    w = ev.get("watch")
    if not w or ev.get("confirmed") is not None or (narrative_gate and ev.get("narrative_stale")):
        return None
    side = str(w.get("side") or "").lower()
    narr = str(ev.get("narrative") or "UNSET").upper()
    if narrative_gate and ((side == "short" and narr != "SHORT") or (side == "long" and narr != "LONG")):
        return None
    atr = float(ev.get("atr") or 0.0)
    if atr <= 0.0 or not bars_5m:
        return None
    now_i = int(time.time() if now_ts is None else now_ts)
    spike_ts = int(w["spike_ts"])
    win_start = spike_ts + 1800
    win_end = spike_ts + (watch_max_bars_for(sym) + 1) * 1800
    is_s = side == "short"
    trig_px = float(w["trigger_px"])
    struct_hi = float(w.get("spike_high") if w.get("spike_high") is not None else trig_px)
    struct_lo = float(w.get("spike_low") if w.get("spike_low") is not None else trig_px)
    e1 = float(ev["ema233_1h"]) if ev.get("ema233_1h") is not None else None
    cusum_w = float(w.get("cusum") or 0.0)

    closed_5m = sorted(
        {
            int(b["time"]): b
            for b in bars_5m
            if (int(b["time"]) + 300) <= now_i and win_start <= int(b["time"]) < win_end
        }.values(),
        key=lambda x: int(x["time"]),
    )
    if not closed_5m:
        return None

    h4_idx = -1
    for b in closed_5m:
        s5_ts = int(b["time"])
        c5_close_ts = s5_ts + 300
        h5, l5, c5 = float(b["high"]), float(b["low"]), float(b["close"])
        struct_hi = max(struct_hi, h5)
        struct_lo = min(struct_lo, l5)
        while h4_idx + 1 < len(h4_close_ts) and h4_close_ts[h4_idx + 1] <= c5_close_ts:
            h4_idx += 1
        e4 = float(h4_ema[h4_idx]) if h4_idx >= 0 else None
        brk = (c5 < trig_px) if is_s else (c5 > trig_px)
        if not brk:
            continue
        if require_ema233_trend:
            t_ok = e4 is not None and ((c5 < e4) if is_s else (c5 > e4))
            if not t_ok:
                return None
            if is_s and r0b_pct > 0 and e4 and e4 > 0 and abs(c5 - e4) / e4 > r0b_pct:
                if not (e1 is not None and c5 < e1 and cusum_w >= 3.0):
                    return None
        if is_s:
            d_struct = abs((struct_hi + sl_pad_atr * atr) - c5)
            sl_dist = max(sl_atr_floor * atr, min(sl_max_atr * atr, d_struct))
            sl = c5 + sl_dist
            tp = c5 - tp_r * sl_dist
        else:
            d_struct = abs(c5 - (struct_lo - sl_pad_atr * atr))
            sl_dist = max(sl_atr_floor * atr, min(sl_max_atr * atr, d_struct))
            sl = c5 - sl_dist
            tp = c5 + tp_r * sl_dist
        hr_utc = (s5_ts % 86400) // 3600
        is_ny = 14 <= hr_utc < 21
        bars_ago = max(0, (now_i - c5_close_ts) // 300)
        return {
            "sym": sym,
            "side": side,
            "confirm_tf": "5m",
            "confirm_bar_ts": s5_ts,
            "spike_bar_ts": spike_ts,
            "entry_px": c5,
            "sl_px": sl,
            "tp_px": tp,
            "atr": atr,
            "struct_hi": struct_hi,
            "struct_lo": struct_lo,
            "sl_clamped_inside_struct": bool(d_struct > sl_max_atr * atr + 1e-12),
            "short_z": float(w["z"]),
            "short_modz": float(w["modz"]),
            "short_liq_usd": float(w.get("usd") or 0.0),
            "cusum_up": cusum_w,
            "spike_vz": round(float(w["vz"]), 3) if w.get("vz") is not None else None,
            "is_ny_session": is_ny,
            "session_mult": 1.0 if is_ny else 0.5,
            "tp_r": tp_r,
            "bars_ago_from_now": bars_ago,
        }
    return None


CT_LONG_MODEL = "CT_Z3_VW20_BTC_12H"
CT_LONG_MAX_CONC = 3
CT_LONG_TP_R = 2.0
CT_LONG_VWAP_SD = 2.0
CT_LONG_BTC_Z = 2.5
CT_LONG_RISK_USD = 7.50


def extract_btc_flush_ts(candles: list[dict[str, Any]], *, min_z: float = CT_LONG_BTC_Z, now_ts: int | None = None) -> set[int]:
    """Return closed 30m BTC bar open timestamps where Long Liq Z >= min_z (causal 288-bar rolling window)."""
    now_i = int(time.time() if now_ts is None else now_ts)
    ordered = sorted({int(c["time"]): c for c in candles}.values(), key=lambda x: int(x["time"]))
    closed = [c for c in ordered if (int(c["time"]) + 1800) <= now_i]
    if len(closed) < 300:
        return set()
    l_vals = [float(c.get("long_liq") or 0.0) for c in closed]
    out: set[int] = set()
    scan_from = max(288, len(closed) - 480)
    for i in range(scan_from, len(closed)):
        if l_vals[i] <= 0.0:
            continue
        hist = l_vals[i - 288:i]
        if sum(1 for x in hist if x > 0.0) < 10:
            continue
        z = posmed_log1p_z(hist, l_vals[i], win=288)
        if z is not None and float(z) >= min_z:
            out.add(int(closed[i]["time"]))
    return out


def evaluate_ct_long_bounce(
    sym: str,
    candles: list[dict[str, Any]],
    h4_close_ts: list[int],
    h4_ema: list[float],
    btc_flush_ts: set[int],
    *,
    min_z: float = 3.0,
    min_mz: float = -99.0,
    vwap_sd_min: float = CT_LONG_VWAP_SD,
    confirm_min_vz: float = -0.5,
    spike_min_vz: float = 1.0,
    sl_atr_floor: float = 2.0,
    sl_pad_atr: float = 0.25,
    sl_max_atr: float = 4.5,
    tp_r: float = CT_LONG_TP_R,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Causal counter-trend bounce scanner (CT_Z3_VW20_BTC_12H: Pure Long Z>3). Separate from Champion C Short."""
    now_i = int(time.time() if now_ts is None else now_ts)
    ordered = sorted({int(c["time"]): c for c in candles}.values(), key=lambda x: int(x["time"]))
    closed = [c for c in ordered if (int(c["time"]) + 1800) <= now_i]
    if len(closed) < 300:
        return {"ct_watch": None, "ct_confirmed": None}
    atrs = lz._compute_local_atr14(closed)
    l_vals = [float(c.get("long_liq") or 0.0) for c in closed]
    h4_idx = -1
    vw_day, vw_spv, vw_sp2v, vw_sv = -1, 0.0, 0.0, 0.0
    watch: dict[str, Any] | None = None
    latest_confirm: dict[str, Any] | None = None
    scan_from = max(288, len(closed) - 480)
    for i in range(len(closed)):
        c = closed[i]
        t = int(c["time"])
        day = t // 86400
        if day != vw_day:
            vw_day, vw_spv, vw_sp2v, vw_sv = day, 0.0, 0.0, 0.0
        tp3 = (float(c["high"]) + float(c["low"]) + float(c["close"])) / 3.0
        qv = max(0.0, float(c.get("qvol") or 0.0))
        vw_spv += tp3 * qv
        vw_sp2v += tp3 * tp3 * qv
        vw_sv += qv
        dv = vw_spv / vw_sv if vw_sv > 0 else float(c["close"])
        vsd = max(0.0, vw_sp2v / vw_sv - dv * dv) ** 0.5 if vw_sv > 0 else 0.0
        while h4_idx + 1 < len(h4_close_ts) and h4_close_ts[h4_idx + 1] <= t + 1800:
            h4_idx += 1
        e4 = h4_ema[h4_idx] if h4_idx >= 0 else None
        if i < scan_from:
            continue
        px = float(c["close"])
        if e4 is None or e4 <= 0.0 or px >= e4:
            watch = None
            continue
        hi_i, lo_i = float(c["high"]), float(c["low"])
        atr = float(atrs[i]) if atrs[i] > 0 else max(hi_i - lo_i, px * 0.002)
        vz = lz._bar_log_vol_z(closed, i)
        confirmed = False
        if watch is not None:
            ago = i - watch["idx"]
            if ago > 12:
                watch = None
            elif px > watch["high"] and ago >= 1:
                if vz is not None and vz >= confirm_min_vz:
                    d_st = abs(px - (watch["low"] - sl_pad_atr * atr))
                    sd = max(sl_atr_floor * atr, min(sl_max_atr * atr, d_st))
                    latest_confirm = {
                        "sym": sym,
                        "side": "long",
                        "model": CT_LONG_MODEL,
                        "confirm_bar_ts": t,
                        "spike_bar_ts": watch["ts"],
                        "entry_px": px,
                        "sl_px": px - sd,
                        "tp_px": px + tp_r * sd,
                        "atr": atr,
                        "short_z": watch["z"],
                        "short_modz": watch["mz"],
                        "short_liq_usd": watch["usd"],
                        "cusum_up": 0.0,
                        "tp_r": tp_r,
                        "cfm_bars": ago,
                        "bars_ago_from_now": (len(closed) - 1) - i,
                    }
                    confirmed = True
                watch = None
        if (not confirmed) and l_vals[i] > 0.0:
            if not any((t - k * 1800) in btc_flush_ts for k in range(3)):
                continue
            hist_l = l_vals[i - 288:i]
            if sum(1 for x in hist_l if x > 0.0) < 10:
                continue
            lz_v = posmed_log1p_z(hist_l, l_vals[i], win=288)
            lmz_v = posmed_modz_log1p(hist_l, l_vals[i], win=288)
            if (
                lz_v is not None and lmz_v is not None
                and (min_z <= -90 or lz_v > min_z)
                and (min_mz <= -90 or lmz_v > min_mz)
                and vsd > 0.0 and px < dv and lo_i <= dv - vwap_sd_min * vsd
                and vz is not None and vz >= spike_min_vz
            ):
                watch = {"idx": i, "ts": t, "low": lo_i, "high": hi_i, "z": float(lz_v), "mz": float(lmz_v), "usd": l_vals[i]}
    return {
        "ct_watch": (
            {
                "side": "long",
                "model": CT_LONG_MODEL,
                "spike_ts": watch["ts"],
                "spike_utc": datetime.fromtimestamp(watch["ts"], tz=timezone.utc).strftime("%H:%M"),
                "trigger_px": watch["high"],
                "z": round(watch["z"], 2),
                "modz": round(watch["mz"], 2),
                "bars_left": max(0, 12 - ((len(closed) - 1) - watch["idx"])),
            }
            if watch is not None
            else None
        ),
        "ct_confirmed": latest_confirm if (latest_confirm and latest_confirm["bars_ago_from_now"] <= 2) else None,
    }


FUND_Z_MODEL = "FUND_Z15_VW11_5MBOS"
FUND_Z_MIN = 1.50
FUND_Z_WIN_6D = 18     # 18 x 8h settlements = 6 days (288 x 30m equivalent)
FUND_Z_WIN_14D = 42    # 42 x 8h settlements = 14 days (672 x 30m equivalent)
FUND_Z_MIN_HIST_6D = 6
FUND_Z_MIN_HIST_14D = 12
FUND_Z_FLOOR_SD_BP = 0.05
FUND_Z_MAX_CONC = 6
FUND_Z_RISK_USD = 15.0
FAPI_FUND_CACHE_SEC = 1800
FAPI_FUND_UNSUP_CACHE_SEC = 21600


def compute_funding_z_metrics(rows: list[dict[str, Any]] | None, *, now_ts: int | None = None) -> dict[str, Any]:
    """Compute strictly causal shifted rolling 6D & 14D Funding-Rate Z-scores from Binance /fapi/v1/fundingRate.

    Each settlement timestamp (seconds UTC) is scored strictly against prior settlements (no lookahead).
    Returns latest metrics plus causal history list of (ts_sec, fund_bp, z_6d, z_14d).
    """
    now_i = int(time.time() if now_ts is None else now_ts)
    if not rows:
        return {"fund_bp": None, "fund_z_6d": None, "fund_z_14d": None, "fund_age_s": None, "history": []}
    by_ts: dict[int, float] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        try:
            ft_raw = r.get("fundingTime")
            fr_raw = r.get("fundingRate")
            if ft_raw is None or fr_raw is None:
                continue
            ts_s = _norm_ts(ft_raw)
            if ts_s <= now_i:
                by_ts[ts_s] = float(fr_raw) * 10000.0
        except Exception:
            continue
    if not by_ts:
        return {"fund_bp": None, "fund_z_6d": None, "fund_z_14d": None, "fund_age_s": None, "history": []}
    ordered = sorted(by_ts.items(), key=lambda kv: kv[0])
    vals = [kv[1] for kv in ordered]
    history: list[tuple[int, float, float | None, float | None]] = []

    def _causal_z(idx: int, win: int, min_p: int) -> float | None:
        if idx < min_p:
            return None
        prior = vals[max(0, idx - win):idx]
        if len(prior) < min_p:
            return None
        mu = sum(prior) / len(prior)
        var = sum((x - mu) ** 2 for x in prior) / len(prior)
        sd = max(FUND_Z_FLOOR_SD_BP, var ** 0.5)
        return (vals[idx] - mu) / sd

    for idx, (ts_s, bp) in enumerate(ordered):
        z6 = _causal_z(idx, FUND_Z_WIN_6D, FUND_Z_MIN_HIST_6D)
        z14 = _causal_z(idx, FUND_Z_WIN_14D, FUND_Z_MIN_HIST_14D)
        history.append((ts_s, bp, z6, z14))
    last_ts, last_bp, last_z6, last_z14 = history[-1]
    return {
        "fund_bp": round(last_bp, 4),
        "fund_z_6d": round(last_z6, 2) if last_z6 is not None else None,
        "fund_z_14d": round(last_z14, 2) if last_z14 is not None else None,
        "fund_age_s": max(0, now_i - last_ts),
        "history": history,
    }


def evaluate_fund_z_short(
    sym: str,
    candles: list[dict[str, Any]],
    h4_close_ts: list[int],
    h4_ema: list[float],
    fund_hist: list[tuple[int, float, float | None, float | None]],
    *,
    min_fz: float = FUND_Z_MIN,
    vwap_sd_min: float = 1.1,
    spike_min_vz: float = 1.0,
    rearm_min_vz: float = 0.0,
    confirm_min_vz: float = -0.5,
    r0b_pct: float = 0.18,
    sl_atr_floor: float = 2.0,
    sl_pad_atr: float = 0.25,
    sl_max_atr: float = 4.5,
    tp_r: float = 6.0,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Causal orthogonal shadow scanner (FUND_Z15_VW11_5MBOS): crowded positive funding + VWAP+1.1SD + <4H E233 + BOS."""
    now_i = int(time.time() if now_ts is None else now_ts)
    ordered = sorted({int(c["time"]): c for c in candles}.values(), key=lambda x: int(x["time"]))
    closed = [c for c in ordered if (int(c["time"]) + 1800) <= now_i]
    if len(closed) < 300 or not fund_hist:
        return {"fz_watch": None, "fz_confirmed": None}
    atrs = lz._compute_local_atr14(closed)
    h4_idx = -1
    f_idx = -1
    vw_day, vw_spv, vw_sp2v, vw_sv = -1, 0.0, 0.0, 0.0
    watch: dict[str, Any] | None = None
    latest_confirm: dict[str, Any] | None = None
    scan_from = max(288, len(closed) - 480)
    for i in range(len(closed)):
        c = closed[i]
        t = int(c["time"])
        bar_close = t + 1800
        day = t // 86400
        if day != vw_day:
            vw_day, vw_spv, vw_sp2v, vw_sv = day, 0.0, 0.0, 0.0
        tp3 = (float(c["high"]) + float(c["low"]) + float(c["close"])) / 3.0
        qv = max(0.0, float(c.get("qvol") or 0.0))
        vw_spv += tp3 * qv
        vw_sp2v += tp3 * tp3 * qv
        vw_sv += qv
        dv = vw_spv / vw_sv if vw_sv > 0 else float(c["close"])
        vsd = max(0.0, vw_sp2v / vw_sv - dv * dv) ** 0.5 if vw_sv > 0 else 0.0
        while h4_idx + 1 < len(h4_close_ts) and h4_close_ts[h4_idx + 1] <= bar_close:
            h4_idx += 1
        while f_idx + 1 < len(fund_hist) and fund_hist[f_idx + 1][0] <= bar_close:
            f_idx += 1
        e4 = h4_ema[h4_idx] if h4_idx >= 0 else None
        if i < scan_from:
            continue
        px = float(c["close"])
        if e4 is None or e4 <= 0.0 or px >= e4 or (e4 - px) / e4 > r0b_pct:
            watch = None
            continue
        hi_i, lo_i = float(c["high"]), float(c["low"])
        atr = float(atrs[i]) if atrs[i] > 0 else max(hi_i - lo_i, px * 0.002)
        vz = lz._bar_log_vol_z(closed, i)
        confirmed = False
        if watch is not None:
            ago = i - watch["idx"]
            if ago > 12:
                watch = None
            elif px < watch["low"] and ago >= 1:
                if vz is not None and vz >= confirm_min_vz:
                    d_st = abs((watch["high"] + sl_pad_atr * atr) - px)
                    sd = max(sl_atr_floor * atr, min(sl_max_atr * atr, d_st))
                    hr_utc = (t % 86400) // 3600
                    is_ny = 14 <= hr_utc < 21
                    latest_confirm = {
                        "sym": sym,
                        "side": "short",
                        "model": FUND_Z_MODEL,
                        "confirm_tf": "30m",
                        "confirm_bar_ts": t,
                        "spike_bar_ts": watch["ts"],
                        "entry_px": px,
                        "sl_px": px + sd,
                        "tp_px": px - tp_r * sd,
                        "atr": atr,
                        "struct_hi": watch["high"],
                        "struct_lo": watch["low"],
                        "short_z": 0.0,
                        "short_modz": 0.0,
                        "short_liq_usd": float(c.get("short_liq") or 0.0),
                        "cusum_up": 0.0,
                        "fund_z_6d": watch["fz6"],
                        "fund_z_14d": watch["fz14"],
                        "fund_bp": watch["bp"],
                        "spike_vz": watch["vz"],
                        "is_ny_session": is_ny,
                        "session_mult": 1.0 if is_ny else 0.5,
                        "tp_r": tp_r,
                        "bars_ago_from_now": (len(closed) - 1) - i,
                    }
                    confirmed = True
                watch = None
        if (not confirmed) and f_idx >= 0:
            _, f_bp, f_z6, f_z14 = fund_hist[f_idx]
            vz_thr = rearm_min_vz if watch is not None else spike_min_vz
            if (
                f_z6 is not None and f_z6 >= min_fz
                and vsd > 0.0 and px > dv and hi_i >= dv + vwap_sd_min * vsd
                and vz is not None and vz >= vz_thr
            ):
                watch = {
                    "idx": i, "ts": t, "high": hi_i, "low": lo_i, "atr": atr,
                    "fz6": round(float(f_z6), 2),
                    "fz14": round(float(f_z14), 2) if f_z14 is not None else None,
                    "bp": round(float(f_bp), 4),
                    "vz": round(float(vz), 3),
                }
    return {
        "fz_watch": (
            {
                "side": "short",
                "model": FUND_Z_MODEL,
                "confirm_tf": "30m",
                "spike_ts": watch["ts"],
                "spike_utc": datetime.fromtimestamp(watch["ts"], tz=timezone.utc).strftime("%H:%M"),
                "spike_high": watch["high"],
                "spike_low": watch["low"],
                "trigger_px": watch["low"],
                "atr": watch["atr"],
                "fz6": watch["fz6"],
                "fz14": watch["fz14"],
                "bp": watch["bp"],
                "vz": watch["vz"],
                "z": 0.0,
                "modz": 0.0,
                "usd": 0.0,
                "cusum": 0.0,
                "bars_left": max(0, 12 - ((len(closed) - 1) - watch["idx"])),
            }
            if watch is not None
            else None
        ),
        "fz_confirmed": latest_confirm if (latest_confirm and latest_confirm["bars_ago_from_now"] <= 2) else None,
    }


H4_BIDIR_MODEL = "H4_DON20_MAJ_L_VOLT+DON40_S_BE"
H4_CRYPTO_MAJ: frozenset[str] = frozenset({"BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "LTC", "BCH", "TRX"})
H4_BIDIR_MAX_CONC = 6
H4_BIDIR_RISK_USD = 15.0
PERPDISC_MODEL = "PERPDISC_EX_OIL_5MBOS"
PERPDISC_EXCL_SYMS: frozenset[str] = frozenset({"CL", "BZ"})
PERPDISC_MAX_CONC = 6
PERPDISC_RISK_USD = 15.0
PERPDISC_PREM_MAX_BP = -5.0
PERPDISC_RET48_MIN = 2.0
PERPDISC_WICK_MIN = 0.45
PERPDISC_TTL_MIN = 6


def _ema_series(vals: list[float], span: int) -> list[float]:
    if not vals:
        return []
    a = 2.0 / (span + 1.0)
    out = [float(vals[0])]
    for i in range(1, len(vals)):
        out.append(a * float(vals[i]) + (1.0 - a) * out[-1])
    return out


def _atr14_series(hi: list[float], lo: list[float], cl: list[float]) -> list[float]:
    n = len(cl)
    if n == 0:
        return []
    tr = [float(hi[0]) - float(lo[0])]
    for i in range(1, n):
        tr.append(max(float(hi[i]) - float(lo[i]), abs(float(hi[i]) - float(cl[i - 1])), abs(float(lo[i]) - float(cl[i - 1]))))
    atr = [0.0] * n
    if n >= 14:
        atr[13] = sum(tr[:14]) / 14.0
        for i in range(14, n):
            atr[i] = (atr[i - 1] * 13.0 + tr[i]) / 14.0
    return atr


def extract_btc_h4_bull_ts(h4_candles: list[dict[str, Any]], *, now_ts: int | None = None) -> set[int]:
    """Return closed 4H bar open timestamps where BTC closed strictly above its 4H EMA200."""
    now_i = int(time.time() if now_ts is None else now_ts)
    closed = sorted(
        {int(c["time"]): c for c in h4_candles if (int(c["time"]) + 14400) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    if len(closed) < 200:
        return set()
    e200 = _ema_series([float(c["close"]) for c in closed], 200)
    return {int(c["time"]) for idx, c in enumerate(closed) if idx >= 199 and float(c["close"]) > e200[idx]}


def evaluate_h4_donchian_bidir(
    sym: str,
    h4_candles: list[dict[str, Any]],
    btc_h4_bull_ts: set[int],
    *,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Narrative-independent bidirectional 4H continuation evaluator (ZERO lookahead).

    - Long (`4H_DON20_MAJ_L_VOLT`): CRYPTO_MAJ & BTC>4H_EMA200 & close > max(hi[-20:]) & close>E200 & E20>E50,
      SL = 3.0 * ATR_4H (no 1.5R BE choke), TP = 8.0R, VOLT risk_usd in [0.5x, 1.5x] * $15.
    - Short (`4H_DON40_S_BE`): ALL assets & close < min(lo[-40:]) & close<E200 & E20<E50,
      SL = 2.5 * ATR_4H, TP = 8.0R, BE lock 1.5R->+0.05R + CHAND_3.25ATR.
    """
    now_i = int(time.time() if now_ts is None else now_ts)
    closed = sorted(
        {int(c["time"]): c for c in h4_candles if (int(c["time"]) + 14400) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    if len(closed) < 210:
        return {"h4_atr": None, "h4_regime": "WARMUP", "h4_dist_hi_pct": None, "h4_dist_lo_pct": None, "h4_confirmed": None}

    ts = [int(c["time"]) for c in closed]
    hi = [float(c["high"]) for c in closed]
    lo = [float(c["low"]) for c in closed]
    cl = [float(c["close"]) for c in closed]
    atr = _atr14_series(hi, lo, cl)
    e20 = _ema_series(cl, 20)
    e50 = _ema_series(cl, 50)
    e200 = _ema_series(cl, 200)

    i = len(closed) - 1
    atr_i = float(atr[i])
    cl_i = float(cl[i])
    if atr_i <= 0.0 or cl_i <= 0.0:
        return {"h4_atr": None, "h4_regime": "WARMUP", "h4_dist_hi_pct": None, "h4_dist_lo_pct": None, "h4_confirmed": None}

    hi_20 = max(hi[i - 20:i])
    lo_40 = min(lo[i - 40:i])
    atr_pct_hist = sorted((atr[k] / cl[k] * 100.0) for k in range(max(14, i - 120), i) if cl[k] > 0 and atr[k] > 0)
    med_atr_pct = atr_pct_hist[len(atr_pct_hist) // 2] if len(atr_pct_hist) >= 30 else None
    cur_atr_pct = (atr_i / cl_i) * 100.0
    volt_w = max(0.5, min(1.5, float(med_atr_pct) / max(0.05, cur_atr_pct))) if med_atr_pct is not None else 1.0

    sym_u = str(sym).upper()
    is_bull_trend = cl_i > e200[i] and e20[i] > e50[i]
    is_bear_trend = cl_i < e200[i] and e20[i] < e50[i]
    regime = "BULL" if is_bull_trend else ("BEAR" if is_bear_trend else "CHOP")

    cur_closed_open = (now_i // 14400) * 14400 - 14400
    bars_ago = max(0, (cur_closed_open - ts[i]) // 14400)
    hr_utc = (ts[i] % 86400) // 3600
    is_ny = 14 <= hr_utc < 21

    cfm: dict[str, Any] | None = None
    if sym_u in H4_CRYPTO_MAJ and ts[i] in btc_h4_bull_ts and is_bull_trend and cl_i > hi_20:
        sl_dist = 3.0 * atr_i
        cfm = {
            "sym": sym_u, "side": "long", "model": "4H_DON20_MAJ_L_VOLT",
            "confirm_tf": "4h", "confirm_bar_ts": ts[i], "spike_bar_ts": ts[i],
            "entry_px": cl_i, "sl_px": cl_i - sl_dist, "tp_px": cl_i + 8.0 * sl_dist,
            "atr": atr_i, "short_z": 0.0, "short_modz": 0.0, "short_liq_usd": 0.0, "cusum_up": 0.0,
            "volt_w": round(volt_w, 3), "risk_usd": round(H4_BIDIR_RISK_USD * volt_w, 2),
            "is_ny_session": is_ny, "session_mult": 1.0, "tp_r": 8.0, "bars_ago_from_now": bars_ago,
        }
    elif is_bear_trend and cl_i < lo_40:
        sl_dist = 2.5 * atr_i
        cfm = {
            "sym": sym_u, "side": "short", "model": "4H_DON40_S_BE",
            "confirm_tf": "4h", "confirm_bar_ts": ts[i], "spike_bar_ts": ts[i],
            "entry_px": cl_i, "sl_px": cl_i + sl_dist, "tp_px": max(cl_i * 0.05, cl_i - 8.0 * sl_dist),
            "atr": atr_i, "short_z": 0.0, "short_modz": 0.0, "short_liq_usd": 0.0, "cusum_up": 0.0,
            "volt_w": 1.0, "risk_usd": H4_BIDIR_RISK_USD,
            "is_ny_session": is_ny, "session_mult": 1.0, "tp_r": 8.0, "bars_ago_from_now": bars_ago,
        }

    return {
        "h4_atr": round(atr_i, 6),
        "h4_regime": regime,
        "h4_dist_hi_pct": round((cl_i / max(1e-9, hi_20) - 1.0) * 100.0, 2),
        "h4_dist_lo_pct": round((cl_i / max(1e-9, lo_40) - 1.0) * 100.0, 2),
        "h4_confirmed": cfm if (cfm and bars_ago == 0) else None,
    }


def evaluate_perpdisc_pre(
    sym: str,
    candles: list[dict[str, Any]],
    *,
    now_ts: int | None = None,
) -> list[int]:
    """Zero-network price-action pre-screen over recent closed 30m bars for PERPDISC_DECAY."""
    sym_u = str(sym).upper()
    if sym_u in PERPDISC_EXCL_SYMS:
        return []
    now_i = int(time.time() if now_ts is None else now_ts)
    closed = sorted(
        {int(c["time"]): c for c in candles if (int(c["time"]) + 1800) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    n = len(closed)
    if n < 56:
        return []
    ttl = watch_max_bars_for(sym_u)
    start_idx = max(48, n - (ttl + 2))
    hits: list[int] = []
    for i in range(start_idx, n):
        op_i, hi_i, lo_i, cl_i = float(closed[i]["open"]), float(closed[i]["high"]), float(closed[i]["low"]), float(closed[i]["close"])
        cl_48 = float(closed[i - 48]["close"])
        if cl_48 <= 0.0:
            continue
        ret48 = (cl_i / cl_48 - 1.0) * 100.0
        prev6_hi = max(float(closed[k]["high"]) for k in range(i - 6, i))
        up_wick = (hi_i - max(op_i, cl_i)) / max(1e-9, hi_i - lo_i)
        if ret48 >= PERPDISC_RET48_MIN and hi_i >= prev6_hi and up_wick >= PERPDISC_WICK_MIN:
            hits.append(int(closed[i]["time"]))
    return hits


def evaluate_perpdisc_short(
    sym: str,
    candles: list[dict[str, Any]],
    ctx_m30_map: dict[int, tuple[float, float]],
    *,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Narrative-independent passive perp-discount absorption top (`105D_PERPDISC_EX_OIL`, ZERO lookahead).

    Rule: ex-OIL, ret48>=+2%, hi>=prev6_hi, fut_delta_usd>0, prem_close_bp<-5bp, up_wick>=0.45 + BOS (vol_z>=-0.5).
    SL clamped [2.0*ATR, 4.5*ATR] around spike high + 0.25*ATR, TP 4.0R + CHAND_3.25ATR.
    """
    sym_u = str(sym).upper()
    if sym_u in PERPDISC_EXCL_SYMS or not ctx_m30_map:
        return {"pd_watch": None, "pd_confirmed": None, "prem_bp": None, "fut_delta_usd": None}
    now_i = int(time.time() if now_ts is None else now_ts)
    closed = sorted(
        {int(c["time"]): c for c in candles if (int(c["time"]) + 1800) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    n = len(closed)
    if n < 56:
        return {"pd_watch": None, "pd_confirmed": None, "prem_bp": None, "fut_delta_usd": None}

    atrs = _atr14_series(
        [float(c["high"]) for c in closed],
        [float(c["low"]) for c in closed],
        [float(c["close"]) for c in closed],
    )
    qvs = [max(0.0, float(c.get("qvol") or 0.0)) for c in closed]
    vzs: list[float | None] = [None] * n
    for idx in range(48, n):
        hist_v = [math.log1p(v) for v in qvs[idx - 48:idx] if v > 0.0]
        if len(hist_v) >= 24 and qvs[idx] > 0.0:
            mu = sum(hist_v) / len(hist_v)
            var = sum((x - mu) ** 2 for x in hist_v) / max(1, len(hist_v) - 1)
            vzs[idx] = (math.log1p(qvs[idx]) - mu) / max(0.15, var ** 0.5)

    ttl = watch_max_bars_for(sym_u)
    last_t = int(closed[-1]["time"])
    last_ctx = ctx_m30_map.get(last_t)
    watch: dict[str, Any] | None = None
    latest_confirm: dict[str, Any] | None = None
    confirmed = False

    start_idx = max(48, n - (ttl + 4))
    for i in range(start_idx, n):
        c = closed[i]
        t = int(c["time"])
        atr = float(atrs[i]) if i < len(atrs) else 0.0
        vz = vzs[i]
        if atr <= 0.0:
            continue
        if watch is not None:
            if (i - int(watch["idx"])) > ttl:
                watch = None
            elif float(c["close"]) < float(watch["low"]) and (vz is not None and float(vz) >= -0.5):
                ep = float(c["close"])
                sl_dist = max(2.0 * atr, min(4.5 * atr, abs((float(watch["high"]) + 0.25 * atr) - ep)))
                hr_utc = (t % 86400) // 3600
                latest_confirm = {
                    "sym": sym_u, "side": "short", "model": PERPDISC_MODEL,
                    "confirm_tf": "30m", "confirm_bar_ts": t, "spike_bar_ts": int(watch["ts"]),
                    "entry_px": ep, "sl_px": ep + sl_dist, "tp_px": max(ep * 0.05, ep - 4.0 * sl_dist),
                    "atr": atr, "short_z": 0.0, "short_modz": 0.0, "short_liq_usd": 0.0, "cusum_up": 0.0,
                    "prem_bp": watch["prem_bp"], "fut_delta_usd": watch["fut_delta_usd"],
                    "spike_vz": round(float(vz), 3) if vz is not None else None,
                    "is_ny_session": 14 <= hr_utc < 21, "session_mult": 1.0,
                    "tp_r": 4.0, "bars_ago_from_now": (n - 1) - i,
                }
                confirmed = True
                watch = None
        if not confirmed:
            cl_48 = float(closed[i - 48]["close"])
            op_i, hi_i, lo_i, cl_i = float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"])
            ret48 = ((cl_i / cl_48 - 1.0) * 100.0) if cl_48 > 0.0 else 0.0
            prev6_hi = max(float(closed[k]["high"]) for k in range(i - 6, i))
            up_wick = (hi_i - max(op_i, cl_i)) / max(1e-9, hi_i - lo_i)
            ctx_row = ctx_m30_map.get(t)
            if (
                ret48 >= PERPDISC_RET48_MIN and hi_i >= prev6_hi and up_wick >= PERPDISC_WICK_MIN
                and ctx_row is not None and float(ctx_row[0]) > 0.0 and float(ctx_row[1]) < PERPDISC_PREM_MAX_BP
            ):
                watch = {
                    "idx": i, "ts": t, "high": hi_i, "low": lo_i, "atr": atr,
                    "fut_delta_usd": round(float(ctx_row[0]), 0),
                    "prem_bp": round(float(ctx_row[1]), 2),
                    "vz": round(float(vz), 3) if vz is not None else 0.0,
                }
    return {
        "prem_bp": round(float(last_ctx[1]), 2) if last_ctx else None,
        "fut_delta_usd": round(float(last_ctx[0]), 0) if last_ctx else None,
        "pd_watch": (
            {
                "side": "short", "model": PERPDISC_MODEL, "confirm_tf": "30m",
                "spike_ts": watch["ts"],
                "spike_utc": datetime.fromtimestamp(watch["ts"], tz=timezone.utc).strftime("%H:%M"),
                "spike_high": watch["high"], "spike_low": watch["low"], "trigger_px": watch["low"],
                "atr": watch["atr"], "prem_bp": watch["prem_bp"], "fut_delta_usd": watch["fut_delta_usd"],
                "vz": watch["vz"], "z": 0.0, "modz": 0.0, "usd": 0.0, "cusum": 0.0,
                "bars_left": max(0, ttl - ((n - 1) - int(watch["idx"]))),
            }
            if watch is not None
            else None
        ),
        "pd_confirmed": latest_confirm if (latest_confirm and latest_confirm["bars_ago_from_now"] <= 2) else None,
    }


def _fmt_delta_err(resp: Any) -> str:
    """Extract redacted, actionable Delta API error summary (HTTP status, error.code, client_ip)."""
    if not isinstance(resp, dict):
        return str(resp)[:160]
    st = resp.get("status")
    err = resp.get("error")
    if isinstance(err, dict):
        inner = err.get("error") if isinstance(err.get("error"), dict) else err
        code = str(inner.get("code") or "")
        ctx = inner.get("context") or {}
        ip = ctx.get("client_ip")
        if code and ip:
            return f"{st or ''} {code} client_ip={ip}".strip()
        if code:
            return f"{st or ''} {code}".strip()
    raw = str(err or resp)[:160]
    return f"{st or ''} {raw}".strip()


def _fetch_all_delta_open_orders(client: Any) -> tuple[bool, list[dict[str, Any]], str]:
    """Fetch ALL open + pending Delta orders (with leading '?' and cursor pagination)."""
    out: list[dict[str, Any]] = []
    after: str | None = None
    for _ in range(10):
        q = "?states=open,pending&page_size=100"
        if after:
            q += f"&after={after}"
        res = client.request("GET", "/v2/orders", query=q)
        if not res.get("success"):
            return False, [], _fmt_delta_err(res)
        rows = res.get("result") or []
        out.extend(rows)
        after = (res.get("meta") or {}).get("after")
        if not after or not rows:
            break
    return True, out, ""


def _pick_delta_bracket_order(
    orders: list[dict[str, Any]],
    delta_sym: str,
    *,
    stop_order_type: str,
    close_side: str,
) -> dict[str, Any] | None:
    """Match a resting Delta reduce-only SL or TP order explicitly via stop_order_type."""
    cands = [
        o for o in orders
        if o.get("product_symbol") == delta_sym
        and str(o.get("stop_order_type") or "").lower() == stop_order_type
        and bool(o.get("reduce_only", False))
        and str(o.get("side") or "").lower() == close_side
        and float(o.get("stop_price") or 0.0) > 0.0
    ]
    if not cands:
        return None
    pos_cands = [o for o in cands if str((o.get("meta_data") or {}).get("parent_type") or "").lower() == "position"]
    return (pos_cands or cands)[0]


def _fetch_delta_l1_quotes(client: Any, delta_sym: str) -> tuple[float | None, float | None]:
    """Fetch live Delta L1 (best_bid, best_ask) from /v2/tickers/{sym} so post_only orders never cross."""
    try:
        r = client.get_public(f"/v2/tickers/{delta_sym}")
        q = ((r.get("result") or {}).get("quotes") or {}) if r.get("success") else {}
        bb = float(q.get("best_bid") or 0.0) or None
        ba = float(q.get("best_ask") or 0.0) or None
        return bb, ba
    except Exception:
        return None, None


def _lookup_delta_close_fill(client: Any, delta_sym: str, opened_ts: int, *, product_id: int | str | None = None) -> tuple[float | None, str, float | None]:
    """Fetch exact Delta close fill, exit reason, and PnL from /v2/orders/history (filtered by product_id when known)."""
    try:
        q = f"?product_ids={product_id}&page_size=40" if product_id not in (None, "", 0, "0") else "?page_size=100"
        res = client.request("GET", "/v2/orders/history", query=q)
        if not res.get("success") and product_id not in (None, "", 0, "0"):
            res = client.request("GET", "/v2/orders/history", query="?page_size=100")
        if not res.get("success"):
            return None, "CLOSED_ON_VENUE", None
        for o in (res.get("result") or []):
            if o.get("product_symbol") != delta_sym or str(o.get("state") or "").lower() != "closed":
                continue
            sot = str(o.get("stop_order_type") or "").lower()
            md = o.get("meta_data") or {}
            upd = str(o.get("updated_at") or "")
            if upd:
                try:
                    u_ts = int(datetime.fromisoformat(upd.replace("Z", "+00:00")).timestamp())
                    if u_ts < int(opened_ts) - 60:
                        continue
                except Exception:
                    pass
            if not bool(o.get("reduce_only", False)) and sot not in ("stop_loss_order", "take_profit_order", "liquidation_order"):
                continue
            px = float(o.get("average_fill_price") or md.get("avg_exit_price") or 0.0) or None
            net_pnl = float(md["net_pnl"]) if md.get("net_pnl") not in (None, "") else (float(md["pnl"]) if md.get("pnl") not in (None, "") else None)
            rsn = (
                "LIQUIDATION" if sot == "liquidation_order"
                else (
                    ("TRAIL_LOCK" if (net_pnl is not None and net_pnl > 0.0) else "SL_HIT")
                    if sot == "stop_loss_order"
                    else ("TP_HIT" if sot == "take_profit_order" else "CLOSED_ON_VENUE")
                )
            )
            return px, rsn, net_pnl
    except Exception:
        pass
    return None, "CLOSED_ON_VENUE", None


def _sync_delta_state_3057(delta_sym: str, confirm_bar_ts: int) -> None:
    """Two-way guard: record :3058 Delta execution in :3057 state file so :3057 won't double-fire."""
    try:
        DELTA_3057_STATE.parent.mkdir(parents=True, exist_ok=True)
        st = json.loads(DELTA_3057_STATE.read_text(encoding="utf-8")) if DELTA_3057_STATE.exists() else {}
        ls = dict(st.get("last_signals") or {})
        ls[delta_sym] = max(int(ls.get(delta_sym) or 0), int(confirm_bar_ts) + 1800)
        st["last_signals"] = ls
        tmp = DELTA_3057_STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, indent=2), encoding="utf-8")
        os.replace(tmp, DELTA_3057_STATE)
    except Exception:
        pass


class CG3058Engine:
    def __init__(self, store: CG3058Store, *, summary_path: Path = SUMMARY_PATH) -> None:
        self.store = store
        self.summary_path = Path(summary_path)
        self._lock = threading.RLock()
        self._mt5_lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._bidsl_thread: threading.Thread | None = None
        self._last_tick_msc: dict[int, int] = {}
        self._closing_tickets: dict[int, int] = {}
        self.backtest_summary: dict[str, Any] = {}
        self.assets: list[dict[str, Any]] = []
        self.asset_rows: dict[str, dict[str, Any]] = {}
        self._caches: dict[str, dict[str, Any]] = {}
        self.last_cycle_utc: str = ""
        self.last_cycle_ms: int = 0
        self.last_poll_err_count: int = 0
        self.cycle_count: int = 0
        self._logged_vetoes: set[tuple[str, int]] = set()
        self._pending_retries: dict[str, dict[str, Any]] = {}
        self._snap_logged_bar: dict[str, int] = {}
        self._last_delta_public_ip: str = ""
        self._meta_by_sym: dict[str, dict[str, Any]] = {}
        self._delta_prod_cache: dict[str, dict[str, Any]] = {}
        self._delta_prod_ts: int = 0
        self._last_delta_sync_ts: int = 0
        self._last_mt5_sync_ts: int = 0
        self._mt5_clock_off_sec: int = 0
        self._mt5_clock_ts: int = 0
        self._throttled_logs: dict[str, int] = {}
        self._btc_flush_ts: set[int] = set()
        self._fapi_5m_cache: dict[str, tuple[int, list[dict[str, Any]]]] = {}
        self._fapi_5m_breaker_until: int = 0
        self._fapi_5m_last_err: str = ""
        self._fapi_5m_polls: int = 0
        self._fapi_fund_cache: dict[str, tuple[int, dict[str, Any]]] = {}
        self._fapi_fund_unsup: dict[str, int] = {}
        self._fapi_fund_last_err: str = ""
        self._fapi_fund_polls: int = 0
        self._confirmed_spikes: set[tuple[str, str, int]] = self.store.confirmed_spike_keys(status="CONFIRMED")
        self._confirmed_fz_spikes: set[tuple[str, str, int]] = self.store.confirmed_spike_keys(status="FUND_Z_SHADOW")
        self._confirmed_h4_bars: set[tuple[str, str, int]] = self.store.confirmed_spike_keys(status="H4_BIDIR_SHADOW")
        self._confirmed_pd_spikes: set[tuple[str, str, int]] = self.store.confirmed_spike_keys(status="PERPDISC_SHADOW")
        self._btc_h4_bull_ts: set[int] = set()
        self._fapi_pd_cache: dict[str, tuple[int, dict[int, tuple[float, float]]]] = {}
        self._fapi_pd_polls: int = 0
        self._fapi_pd_last_err: str = ""
        self._trail_status: dict[str, Any] = {
            "rule": "CHAND_3.25ATR",
            "rungs": "start 2.0R · 3.25×ATR14 · minStep 0.15R · floor +0.35R",
            "benchmark": "CHAND_3.25ATR + pre-rungs [1.50->-0.50R, 1.75->+0.05R] (legacy STEP_4R baseline: +636.32R PF 2.79)",
            "delta_last_sync_ts": 0,
            "delta_ok": None,
            "delta_last_err": "",
            "delta_managed": 0,
            "delta_trailed": 0,
            "delta_sl_missing": [],
            "delta_unmanaged": [],
            "delta_liq_risk": [],
            "delta_trigger_method": "mark_price",
            "mt5_last_sync_ts": 0,
            "mt5_ok": None,
            "mt5_trade_allowed": None,
            "mt5_managed": 0,
            "mt5_trailed": 0,
            "mt5_bidsl_active": False,
            "mt5_bidsl_last_ts": 0,
            "mt5_bidsl_closes": 0,
            "sl_mode": "BID_LOGICAL+MARK_PRICE",
        }
        self._load_basket_and_warm_cache()
        self._meta_by_sym = {m["sym"].upper(): m for m in self.assets}

    def _load_basket_and_warm_cache(self) -> None:
        if self.summary_path.exists():
            try:
                self.backtest_summary = json.loads(self.summary_path.read_text(encoding="utf-8"))
            except Exception:
                self.backtest_summary = {}
        per_map = {x["sym"]: x for x in (self.backtest_summary.get("per_asset") or [])}
        syms = list(
            self.backtest_summary.get("all48_syms")
            or self.backtest_summary.get("all36_syms")
            or self.backtest_summary.get("all32_syms")
            or self.backtest_summary.get("top16_syms")
            or DEFAULT_FALLBACK_ALPHA16
        )
        tx_set = set(self.backtest_summary.get("tx16_syms") or [])
        vj_set = set(self.backtest_summary.get("vj16_syms") or [])
        l3_set = set(self.backtest_summary.get("l3_syms") or [])
        self.assets = []
        for s in syms:
            m = per_map.get(s) or {}
            cg_pair = m.get("cg_pair") or (f"Binance_{s}USDT" if s != "XAU" else "Binance_XAUUSDT")
            ltag = "TX" if s in tx_set else ("VJ" if s in vj_set else ("L3" if s in l3_set else ""))
            d_sym = m["delta_sym"] if "delta_sym" in m else (f"{s}USD" if s not in ("XAU", "XAG") else ("XAUTUSD" if s == "XAU" else "SILVERUSD"))
            self.assets.append({
                "sym": s,
                "cg_pair": cg_pair,
                "legend_pair": cg_pair.split("_", 1)[1] if "_" in cg_pair else cg_pair,
                "layout_tag": ltag,
                "delta_sym": d_sym,
                "mt5_sym": m.get("mt5_sym"),
                "dry_only": bool(m.get("dry_only", False)),
            })
            p30 = DATA_DIR / f"{s}_m30.parquet"
            p4 = DATA_DIR / f"{s}_h4.parquet"
            if p30.exists() and p4.exists():
                try:
                    df30 = pd.read_parquet(p30).tail(900)
                    df4 = pd.read_parquet(p4)
                    cs = [
                        {
                            "time": int(r.ts), "open": float(r.open), "high": float(r.high),
                            "low": float(r.low), "close": float(r.close), "qvol": float(r.qvol),
                            "short_liq": float(r.short_liq_usd), "long_liq": float(r.long_liq_usd),
                        }
                        for r in df30.itertuples(index=False)
                    ]
                    h4_ts, h4_ema = [], []
                    if len(df4) >= 233:
                        cl4 = df4["close"].to_list()
                        ts4 = df4["ts"].to_list()
                        k = 2.0 / 234.0
                        e = sum(cl4[:233]) / 233.0
                        for idx4, cv in enumerate(cl4):
                            if idx4 >= 233:
                                e = cv * k + e * (1.0 - k)
                            if idx4 >= 232:
                                h4_ts.append(int(ts4[idx4]) + 14400)
                                h4_ema.append(float(e))
                    self._caches[s] = {"candles": cs, "h4_ts": h4_ts, "h4_ema": h4_ema, "h4_candles": [], "h4_updated_ts": 0}
                    if s.upper() == "BTC":
                        self._btc_flush_ts = extract_btc_flush_ts(cs)
                    narr_map = load_macro_narrative_map()
                    ev = evaluate_cg_asset_state(s, cs, h4_ts, h4_ema, narrative_info=narr_map.get(s.upper()))
                    ev["h4_atr"] = None
                    ev["h4_regime"] = "WARMUP"
                    ev["h4_confirmed"] = None
                    ev["pd_watch"] = None
                    ev["pd_confirmed"] = None
                    ev["prem_bp"] = None
                    ev["fut_delta_usd"] = None
                    ev["delta_sym"] = self.assets[-1]["delta_sym"]
                    ev["mt5_sym"] = self.assets[-1]["mt5_sym"]
                    ev["dry_only"] = bool(self.assets[-1].get("dry_only", False))
                    ev["legend_pair"] = self.assets[-1]["legend_pair"]
                    ev["source"] = "WARM_CACHE"
                    ev["updated_ts"] = int(time.time())
                    self.asset_rows[s] = ev
                except Exception as exc:
                    self.store.log("WARM_CACHE_ERR", f"{s}: {exc}", level="WARN", sym=s)

    def _fetch_binance_5m_closed(self, legend_pair: str, *, now_ts: int | None = None) -> list[dict[str, Any]] | None:
        """Weight-bounded (w=1, 20s cache, 60s breaker on 429/418) closed 5m Binance fapi fetcher for armed watches only."""
        now_i = int(time.time() if now_ts is None else now_ts)
        lp = str(legend_pair or "").upper().strip()
        if not lp:
            return None
        with self._lock:
            if now_i < self._fapi_5m_breaker_until:
                return None
            cached = self._fapi_5m_cache.get(lp)
            if cached and (now_i - cached[0]) < FAPI_5M_CACHE_SEC:
                return cached[1]
        url = f"https://fapi.binance.com/fapi/v1/klines?symbol={lp}&interval=5m&limit={FAPI_5M_LIMIT}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "cg3058/1.0"})
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            if not isinstance(raw, list):
                return None
            bars = [
                {
                    "time": int(r[0]) // 1000,
                    "open": float(r[1]),
                    "high": float(r[2]),
                    "low": float(r[3]),
                    "close": float(r[4]),
                    "qvol": float(r[7]) if len(r) > 7 else 0.0,
                }
                for r in raw
                if isinstance(r, list) and len(r) >= 5 and (int(r[0]) // 1000 + 300) <= now_i
            ]
            with self._lock:
                self._fapi_5m_cache[lp] = (now_i, bars)
                self._fapi_5m_polls += 1
                self._fapi_5m_last_err = ""
            return bars
        except urllib.error.HTTPError as exc:
            err_s = f"HTTP_{exc.code}"
            with self._lock:
                self._fapi_5m_last_err = f"{lp}:{err_s}"
                if exc.code in (418, 429):
                    self._fapi_5m_breaker_until = now_i + FAPI_5M_BREAKER_SEC
            self._log_throttled(
                f"FAPI5M:{err_s}", 60, "FAPI_5M_BREAKER" if exc.code in (418, 429) else "FAPI_5M_ERR",
                f"{lp} 5m kline {err_s} (fallback to 30m BOS{'; breaker 60s' if exc.code in (418, 429) else ''})",
                level="WARN",
            )
            return None
        except Exception as exc:
            err_s = (str(exc).strip() or type(exc).__name__)[:80]
            with self._lock:
                self._fapi_5m_last_err = f"{lp}:{err_s}"
            self._log_throttled("FAPI5M:EXC", 60, "FAPI_5M_ERR", f"{lp} 5m fetch error ({err_s}); fallback to 30m BOS", level="WARN")
            return None

    def _fetch_binance_funding_metrics(self, legend_pair: str, *, now_ts: int | None = None) -> dict[str, Any]:
        """Weight-bounded (w=1, 30m cache, shared 429/418 breaker) Binance Futures funding-rate Z fetcher."""
        now_i = int(time.time() if now_ts is None else now_ts)
        lp = str(legend_pair or "").upper().strip()
        empty = {"fund_bp": None, "fund_z_6d": None, "fund_z_14d": None, "fund_age_s": None, "history": []}
        if not lp:
            return empty
        with self._lock:
            cached = self._fapi_fund_cache.get(lp)
            if cached and (now_i - cached[0]) < FAPI_FUND_CACHE_SEC:
                return cached[1]
            unsup_ts = self._fapi_fund_unsup.get(lp, 0)
            if unsup_ts and (now_i - unsup_ts) < FAPI_FUND_UNSUP_CACHE_SEC:
                return empty
            if now_i < self._fapi_5m_breaker_until:
                return cached[1] if cached else empty
        url = f"https://fapi.binance.com/fapi/v1/fundingRate?symbol={lp}&limit=100"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "cg3058/1.0"})
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            if not isinstance(raw, list):
                return cached[1] if cached else empty
            metrics = compute_funding_z_metrics(raw, now_ts=now_i)
            with self._lock:
                self._fapi_fund_cache[lp] = (now_i, metrics)
                self._fapi_fund_polls += 1
                self._fapi_fund_last_err = ""
                if not metrics["history"]:
                    self._fapi_fund_unsup[lp] = now_i
            return metrics
        except urllib.error.HTTPError as exc:
            err_s = f"HTTP_{exc.code}"
            with self._lock:
                self._fapi_fund_last_err = f"{lp}:{err_s}"
                if exc.code in (418, 429):
                    self._fapi_5m_breaker_until = now_i + FAPI_5M_BREAKER_SEC
                elif exc.code == 400:
                    self._fapi_fund_unsup[lp] = now_i
            if exc.code in (418, 429):
                self._log_throttled(f"FAPIFUND:{err_s}", 60, "FAPI_FUND_BREAKER", f"{lp} fundingRate {err_s}; shared breaker 60s", level="WARN")
            return cached[1] if cached else empty
        except Exception as exc:
            err_s = (str(exc).strip() or type(exc).__name__)[:80]
            with self._lock:
                self._fapi_fund_last_err = f"{lp}:{err_s}"
            self._log_throttled("FAPIFUND:EXC", 120, "FAPI_FUND_ERR", f"{lp} funding fetch error ({err_s})", level="WARN")
            return cached[1] if cached else empty

    def _fetch_binance_30m_perp_prem(self, legend_pair: str, *, now_ts: int | None = None) -> dict[int, tuple[float, float]]:
        """Weight-bounded (w=2, 5m cache, shared breaker) closed 30m fut_delta_usd & prem_close_bp fetcher."""
        now_i = int(time.time() if now_ts is None else now_ts)
        lp = str(legend_pair or "").upper().strip()
        if not lp:
            return {}
        with self._lock:
            cached = self._fapi_pd_cache.get(lp)
            if cached and (now_i - cached[0]) < 300:
                return cached[1]
            if now_i < self._fapi_5m_breaker_until:
                return cached[1] if cached else {}
        try:
            u_kl = f"https://fapi.binance.com/fapi/v1/klines?symbol={lp}&interval=30m&limit=80"
            u_pr = f"https://fapi.binance.com/fapi/v1/premiumIndexKlines?symbol={lp}&interval=30m&limit=80"
            with urllib.request.urlopen(urllib.request.Request(u_kl, headers={"User-Agent": "cg3058/1.0"}), timeout=5.0) as r1:
                raw_kl = json.loads(r1.read().decode("utf-8"))
            with urllib.request.urlopen(urllib.request.Request(u_pr, headers={"User-Agent": "cg3058/1.0"}), timeout=5.0) as r2:
                raw_pr = json.loads(r2.read().decode("utf-8"))
            if not isinstance(raw_kl, list) or not isinstance(raw_pr, list):
                return cached[1] if cached else {}
            prem_map = {
                int(r[0]) // 1000: float(r[4]) * 10000.0
                for r in raw_pr
                if isinstance(r, list) and len(r) >= 5 and (int(r[0]) // 1000 + 1800) <= now_i
            }
            out: dict[int, tuple[float, float]] = {}
            for r in raw_kl:
                if not isinstance(r, list) or len(r) < 11:
                    continue
                t = int(r[0]) // 1000
                if (t + 1800) > now_i or t not in prem_map:
                    continue
                qv = float(r[7])
                tbv = float(r[10])
                out[t] = (2.0 * tbv - qv, prem_map[t])
            with self._lock:
                self._fapi_pd_cache[lp] = (now_i, out)
                self._fapi_pd_polls += 1
                self._fapi_pd_last_err = ""
            return out
        except urllib.error.HTTPError as exc:
            err_s = f"HTTP_{exc.code}"
            with self._lock:
                self._fapi_pd_last_err = f"{lp}:{err_s}"
                if exc.code in (418, 429):
                    self._fapi_5m_breaker_until = now_i + FAPI_5M_BREAKER_SEC
            return cached[1] if cached else {}
        except Exception as exc:
            with self._lock:
                self._fapi_pd_last_err = f"{lp}:{(str(exc).strip() or type(exc).__name__)[:60]}"
            return cached[1] if cached else {}

    def _refresh_asset_live(self, meta: dict[str, Any]) -> dict[str, Any]:
        sym, pair = meta["sym"], meta["cg_pair"]
        with self._lock:
            cache = self._caches.setdefault(sym, {"candles": [], "h4_ts": [], "h4_ema": [], "h4_candles": [], "h4_updated_ts": 0})
            cur_cs = list(cache["candles"])
            h4_ts = list(cache["h4_ts"])
            h4_ema = list(cache["h4_ema"])
            h4_candles = list(cache.get("h4_candles") or [])
            h4_upd = int(cache.get("h4_updated_ts") or 0)

        # Auto-backfill more pages if cache has any gap in the trailing 300 bars
        has_gap = _count_bar_gaps(cur_cs[-300:], 1800) > 0 if len(cur_cs) >= 2 else True
        pages = 3 if (has_gap or len(cur_cs) < 320) else 1

        lq = fetch_coinglass_series(f"{pair}#aggregated_liq_kline", "m30", pages=pages, sleep_sec=0.03)
        kl = fetch_coinglass_series(f"{pair}#kline", "m30", pages=pages, sleep_sec=0.03)
        now_i = int(time.time())
        cur_closed_h4 = (now_i // 14400) * 14400 - 14400
        last_h4_c = int(h4_candles[-1]["time"]) if h4_candles else 0
        if (now_i - h4_upd) >= 3600 or not h4_ema or not h4_candles or cur_closed_h4 > last_h4_c:
            h4_rows = fetch_coinglass_series(f"{pair}#kline", "h4", pages=2 if len(h4_candles) < 250 else 1, sleep_sec=0.03)
            if h4_rows and len(h4_rows) >= 210:
                by_ts4: dict[int, dict[str, Any]] = {int(c["time"]): c for c in h4_candles}
                for r in h4_rows:
                    if len(r) >= 5:
                        t4 = _norm_ts(r[0])
                        by_ts4[t4] = {"time": t4, "open": float(r[1]), "high": float(r[2]), "low": float(r[3]), "close": float(r[4])}
                ts4 = sorted(by_ts4.keys())
                h4_candles = [by_ts4[t] for t in ts4 if (t + 14400) <= now_i][-450:]
                cl4 = [float(by_ts4[t]["close"]) for t in ts4]
                if len(cl4) >= 233:
                    k = 2.0 / 234.0
                    e = sum(cl4[:233]) / 233.0
                    h4_ts_new, h4_ema_new = [], []
                    for idx4, cv in enumerate(cl4):
                        if idx4 >= 233:
                            e = cv * k + e * (1.0 - k)
                        if idx4 >= 232:
                            h4_ts_new.append(int(ts4[idx4]) + 14400)
                            h4_ema_new.append(float(e))
                    h4_ts, h4_ema = h4_ts_new, h4_ema_new
                h4_upd = now_i

        if lq and kl:
            lq_map = {_norm_ts(r[0]): (float(r[1] or 0.0), float(r[2] or 0.0)) for r in lq if len(r) >= 3}
            by_ts = {int(c["time"]): c for c in cur_cs}
            for r in kl:
                if len(r) < 6:
                    continue
                t = _norm_ts(r[0])
                if t not in lq_map:
                    continue
                o, h, l, c = float(r[1]), float(r[2]), float(r[3]), float(r[4])
                # Verified CoinGlass #kline tuple: [ts, open, high, low, close, quote_vol_usd]
                qv = float(r[5]) if r[5] not in (None, "") else 0.0
                s_u, l_u = lq_map[t]
                prev = by_ts.get(t)
                if prev is not None and (t + 1800) <= now_i:
                    if (
                        abs(float(prev.get("close", c)) - c) > max(1e-9, abs(c) * 1e-5)
                        or abs(float(prev.get("short_liq", s_u)) - s_u) > max(1.0, abs(s_u) * 0.01)
                        or abs(float(prev.get("long_liq", l_u)) - l_u) > max(1.0, abs(l_u) * 0.01)
                    ):
                        self._log_throttled(
                            f"CG_REV:{sym}:{t}", 1800, "CG_BAR_REVISION",
                            f"{sym} closed bar {t} revised upstream: C {prev.get('close')}->{c}, S {prev.get('short_liq')}->{s_u}, L {prev.get('long_liq')}->{l_u}",
                            level="WARN", sym=sym,
                        )
                by_ts[t] = {
                    "time": t, "open": o, "high": h, "low": l, "close": c,
                    "qvol": qv, "short_liq": s_u, "long_liq": l_u,
                }
            cur_cs = [by_ts[k] for k in sorted(by_ts.keys())][-1200:]
            src = "COINGLASS_LIVE"
        else:
            src = "STALE_CACHE"

        with self._lock:
            self._caches[sym] = {"candles": cur_cs, "h4_ts": h4_ts, "h4_ema": h4_ema, "h4_candles": h4_candles, "h4_updated_ts": h4_upd}
            if sym.upper() == "BTC":
                self._btc_flush_ts = extract_btc_flush_ts(cur_cs, now_ts=now_i)
                if h4_candles:
                    self._btc_h4_bull_ts = extract_btc_h4_bull_ts(h4_candles, now_ts=now_i)
            btc_fl = set(self._btc_flush_ts)
            btc_h4_bull = set(self._btc_h4_bull_ts)

        narr_map = load_macro_narrative_map(now_ts=now_i)
        ev = evaluate_cg_asset_state(sym, cur_cs, h4_ts, h4_ema, now_ts=now_i, narrative_info=narr_map.get(sym.upper()))
        # Primary BOS layer (30M_LIQ_5M_LOW): poll Binance 5m ONLY while a 30m spike watch is armed; auto-fallback to 30m
        if ev.get("watch") and ev.get("confirmed") is None:
            bars_5m = self._fetch_binance_5m_closed(meta["legend_pair"], now_ts=now_i)
            if bars_5m is not None:
                ev["bos_confirm_tf"] = BOS_CONFIRM_TF
                ev["watch"]["confirm_tf"] = BOS_CONFIRM_TF
                ev["watch"]["bars_5m_n"] = len(bars_5m)
                cfm5 = check_5m_bos_confirmation(sym, ev, bars_5m, h4_ts, h4_ema, now_ts=now_i)
                if cfm5 is not None:
                    sp_key = (sym.upper(), str(cfm5["side"]).lower(), int(cfm5["spike_bar_ts"]))
                    with self._lock:
                        seen_sp = sp_key in self._confirmed_spikes
                    if seen_sp:
                        # Already confirmed & dispatched via 5m BOS — clear fired watch so UI never lists it as pending
                        ev["watch"] = None
                        if ev.get("state") == "WATCH_ARMED":
                            ev["state"] = "IDLE"
                    elif cfm5["bars_ago_from_now"] <= 2:
                        ev["confirmed"] = cfm5
                        if cfm5["bars_ago_from_now"] == 0:
                            ev["state"] = "CONFIRMED_NEW"
            else:
                ev["bos_confirm_tf"] = "30m_fb"
                ev["watch"]["confirm_tf"] = "30m_fb"
        else:
            ev["bos_confirm_tf"] = str((ev.get("confirmed") or {}).get("confirm_tf") or BOS_CONFIRM_TF)
        ct_res = evaluate_ct_long_bounce(sym, cur_cs, h4_ts, h4_ema, btc_fl, now_ts=now_i)
        ev["ct_watch"] = ct_res["ct_watch"]
        ev["ct_confirmed"] = ct_res["ct_confirmed"]
        # Orthogonal shadow telemetry + lane: Binance Futures Funding-Rate Z (6D & 14D, strictly causal, free w=1)
        f_met = self._fetch_binance_funding_metrics(meta["legend_pair"], now_ts=now_i)
        ev["fund_bp"] = f_met.get("fund_bp")
        ev["fund_z_6d"] = f_met.get("fund_z_6d")
        ev["fund_z_14d"] = f_met.get("fund_z_14d")
        ev["fund_age_s"] = f_met.get("fund_age_s")
        fz_res = evaluate_fund_z_short(sym, cur_cs, h4_ts, h4_ema, f_met.get("history") or [], now_ts=now_i)
        if fz_res.get("fz_watch") and fz_res.get("fz_confirmed") is None:
            bars_5m_fz = self._fetch_binance_5m_closed(meta["legend_pair"], now_ts=now_i)
            if bars_5m_fz is not None:
                fw = fz_res["fz_watch"]
                fw["confirm_tf"] = BOS_CONFIRM_TF
                fz_stub = {
                    "watch": fw, "confirmed": None, "narrative": "SHORT", "narrative_stale": False,
                    "atr": fw.get("atr") or ev.get("atr"), "ema233_1h": ev.get("ema233_1h"),
                }
                cfm_fz5 = check_5m_bos_confirmation(sym, fz_stub, bars_5m_fz, h4_ts, h4_ema, now_ts=now_i)
                if cfm_fz5 is not None:
                    sp_fz = (sym.upper(), "short", int(cfm_fz5["spike_bar_ts"]))
                    with self._lock:
                        seen_fz = sp_fz in self._confirmed_fz_spikes
                    if not seen_fz and cfm_fz5["bars_ago_from_now"] <= 2:
                        cfm_fz5["model"] = FUND_Z_MODEL
                        cfm_fz5["short_z"] = 0.0
                        cfm_fz5["short_modz"] = 0.0
                        cfm_fz5["fund_z_6d"] = fw["fz6"]
                        cfm_fz5["fund_z_14d"] = fw["fz14"]
                        cfm_fz5["fund_bp"] = fw["bp"]
                        fz_res["fz_confirmed"] = cfm_fz5
        ev["fz_watch"] = fz_res["fz_watch"]
        ev["fz_confirmed"] = fz_res["fz_confirmed"]
        h4_res = evaluate_h4_donchian_bidir(sym, h4_candles, btc_h4_bull, now_ts=now_i)
        ev["h4_atr"] = h4_res["h4_atr"]
        ev["h4_regime"] = h4_res["h4_regime"]
        ev["h4_dist_hi_pct"] = h4_res["h4_dist_hi_pct"]
        ev["h4_dist_lo_pct"] = h4_res["h4_dist_lo_pct"]
        ev["h4_confirmed"] = h4_res["h4_confirmed"]
        pd_hits = evaluate_perpdisc_pre(sym, cur_cs, now_ts=now_i)
        pd_ctx = self._fetch_binance_30m_perp_prem(meta["legend_pair"], now_ts=now_i) if pd_hits else {}
        pd_res = evaluate_perpdisc_short(sym, cur_cs, pd_ctx, now_ts=now_i)
        if pd_res.get("pd_watch") and pd_res.get("pd_confirmed") is None:
            bars_5m_pd = self._fetch_binance_5m_closed(meta["legend_pair"], now_ts=now_i)
            if bars_5m_pd is not None:
                pw = pd_res["pd_watch"]
                pw["confirm_tf"] = BOS_CONFIRM_TF
                pd_stub = {
                    "watch": pw, "confirmed": None, "narrative": "MIXED", "narrative_stale": False,
                    "atr": pw.get("atr") or ev.get("atr"), "ema233_1h": ev.get("ema233_1h"),
                }
                cfm_pd5 = check_5m_bos_confirmation(
                    sym, pd_stub, bars_5m_pd, h4_ts, h4_ema,
                    r0b_pct=0.0, tp_r=4.0, narrative_gate=False, require_ema233_trend=False, now_ts=now_i,
                )
                if cfm_pd5 is not None:
                    sp_pd = (sym.upper(), "short", int(cfm_pd5["spike_bar_ts"]))
                    with self._lock:
                        seen_pd = sp_pd in self._confirmed_pd_spikes
                    if not seen_pd and cfm_pd5["bars_ago_from_now"] <= 2:
                        cfm_pd5["model"] = PERPDISC_MODEL
                        cfm_pd5["short_z"] = 0.0
                        cfm_pd5["short_modz"] = 0.0
                        cfm_pd5["prem_bp"] = pw["prem_bp"]
                        cfm_pd5["fut_delta_usd"] = pw["fut_delta_usd"]
                        pd_res["pd_confirmed"] = cfm_pd5
        ev["prem_bp"] = pd_res["prem_bp"]
        ev["fut_delta_usd"] = pd_res["fut_delta_usd"]
        ev["pd_watch"] = pd_res["pd_watch"]
        ev["pd_confirmed"] = pd_res["pd_confirmed"]
        ev["delta_sym"] = meta["delta_sym"]
        ev["mt5_sym"] = meta["mt5_sym"]
        ev["dry_only"] = bool(meta.get("dry_only", False))
        ev["legend_pair"] = meta["legend_pair"]
        ev["source"] = src
        ev["updated_ts"] = now_i
        return ev

    def _maybe_dispatch_ct_long(self, ev: dict[str, Any], meta: dict[str, Any]) -> None:
        """Shadow-track counter-trend Long bounce signals (CT_Z3_VW20_BTC_12H); fail-closed DRY-only."""
        cfm = ev.get("ct_confirmed")
        if not cfm or cfm.get("bars_ago_from_now", 99) != 0:
            return
        sym = meta["sym"]
        confirm_ts = int(cfm["confirm_bar_ts"])
        ct_key = f"CT_LONG:{sym}:long:{confirm_ts}"
        is_new = self.store.record_signal_if_new({
            **cfm, "signal_key": ct_key, "sym": sym, "venue_plan": "CT_LONG_DRY", "status": "CT_SHADOW",
        })
        if not is_new:
            return
        if self.store.has_open_trade_for_sym(sym, venue="CT_LONG_DRY"):
            self.store.log("CT_LONG_SKIP", f"{sym}: CT_LONG_DRY already open", sym=sym)
            return
        twin = self._has_open_factor_twin(sym, "CT_LONG_DRY")
        if twin:
            self.store.log(
                "CT_LONG_TWIN_SKIP",
                f"{sym}: blocked by open factor-twin {twin} on CT_LONG_DRY (prevents duplicate slot lockup)",
                level="WARN", sym=sym,
            )
            return
        open_ct = self.store.count_open_ct_long()
        if open_ct >= CT_LONG_MAX_CONC:
            self.store.log("CT_LONG_CAP", f"{sym}: skipped CT shadow (cap {open_ct}/{CT_LONG_MAX_CONC})", level="WARN", sym=sym)
            return
        self.store.open_trade(
            signal_key=ct_key, sym=sym, side="long", venue="CT_LONG_DRY", mode="DRY",
            entry_px=float(cfm["entry_px"]), sl_px=float(cfm["sl_px"]), tp_px=float(cfm["tp_px"]),
            risk_usd=CT_LONG_RISK_USD,
        )
        self.store.log(
            "CT_LONG_DRY_OPEN",
            f"{sym} CT_LONG [{CT_LONG_MODEL}] @{cfm['entry_px']:.5g} SL={cfm['sl_px']:.5g} TP={cfm['tp_px']:.5g} (Z={cfm['short_z']:.2f}/M={cfm['short_modz']:.2f}, cfm={cfm.get('cfm_bars', -1)}b, 12h cap, ${CT_LONG_RISK_USD:.2f} DRY)",
            sym=sym,
        )
        if bool(self.store.get_kv("ct_long_exec_enabled", False)):
            self.store.log(
                "CT_LONG_LIVE_GATE",
                f"{sym}: ct_long_exec_enabled=True requested, held DRY-only pending >=30-60d forward decorrelated OOS (PF>=1.35, t>=2.0)",
                level="WARN", sym=sym,
            )

    def _maybe_dispatch_fund_z(self, ev: dict[str, Any], meta: dict[str, Any]) -> None:
        """Shadow-track orthogonal Funding-Z crowding shorts (FUND_Z15_VW11_5MBOS); fail-closed DRY-only."""
        cfm = ev.get("fz_confirmed")
        if not cfm or cfm.get("bars_ago_from_now", 99) != 0:
            return
        sym = meta["sym"]
        confirm_ts = int(cfm["confirm_bar_ts"])
        spike_ts = int(cfm.get("spike_bar_ts") or confirm_ts)
        sp_key = (sym.upper(), "short", spike_ts)
        with self._lock:
            if sp_key in self._confirmed_fz_spikes:
                return
        fz_key = f"FUND_Z:{sym}:short:{confirm_ts}"
        is_new = self.store.record_signal_if_new({
            **cfm, "signal_key": fz_key, "sym": sym, "venue_plan": "FUND_Z_DRY", "status": "FUND_Z_SHADOW",
        })
        if not is_new:
            return
        with self._lock:
            self._confirmed_fz_spikes.add(sp_key)
            if len(self._confirmed_fz_spikes) > 2000:
                self._confirmed_fz_spikes = set(sorted(self._confirmed_fz_spikes, key=lambda x: x[2])[-1500:])
        bar_sec = _confirm_bar_sec(cfm)
        if sym != "BTC":
            btc_r30 = self._btc_last_closed_ret30_pct(confirm_ts, bar_sec=bar_sec)
            if btc_r30 is not None and btc_r30 > BTC_MAX_RET30_PCT:
                self.store.log("FUND_Z_BTC_VETO", f"{sym} FUND_Z skipped: BTC 30m {btc_r30:+.2f}% > +{BTC_MAX_RET30_PCT:.1f}%", level="WARN", sym=sym)
                return
        if self.store.has_open_trade_for_sym(sym, venue="FUND_Z_DRY"):
            self.store.log("FUND_Z_SKIP", f"{sym}: FUND_Z_DRY already open", sym=sym)
            return
        open_fz = self.store.count_open_fund_z()
        if open_fz >= FUND_Z_MAX_CONC:
            self.store.log("FUND_Z_CAP", f"{sym}: skipped FUND_Z shadow (cap {open_fz}/{FUND_Z_MAX_CONC})", level="WARN", sym=sym)
            return
        sess_mult = float(cfm.get("session_mult") or 1.0)
        rusd = round(FUND_Z_RISK_USD * sess_mult, 2)
        self.store.open_trade(
            signal_key=fz_key, sym=sym, side="short", venue="FUND_Z_DRY", mode="DRY",
            entry_px=float(cfm["entry_px"]), sl_px=float(cfm["sl_px"]), tp_px=float(cfm["tp_px"]),
            risk_usd=rusd,
        )
        narr = str(ev.get("narrative") or "UNSET")
        tf_lbl = "5M" if bar_sec == 300 else "30M"
        self.store.log(
            "FUND_Z_DRY_OPEN",
            f"{sym} FUND_Z [{FUND_Z_MODEL}] [{tf_lbl} BOS] @{cfm['entry_px']:.5g} SL={cfm['sl_px']:.5g} TP={cfm['tp_px']:.5g} (FZ6={cfm.get('fund_z_6d')}/FZ14={cfm.get('fund_z_14d')}/{cfm.get('fund_bp')}bp, narr={narr}, ${rusd:.2f} DRY)",
            sym=sym,
        )
        if bool(self.store.get_kv("fund_z_exec_enabled", False)):
            self.store.log(
                "FUND_Z_LIVE_GATE",
                f"{sym}: fund_z_exec_enabled=True requested, held DRY-only pending >=30-60d forward OOS (PF>=1.35, DSR>=0.90)",
                level="WARN", sym=sym,
            )

    def _maybe_dispatch_h4_bidir(self, ev: dict[str, Any], meta: dict[str, Any]) -> None:
        """Shadow-track narrative-independent bidirectional 4H continuation (H4_DON20_MAJ_L_VOLT + H4_DON40_S_BE); fail-closed DRY-only."""
        cfm = ev.get("h4_confirmed")
        if not cfm or cfm.get("bars_ago_from_now", 99) != 0:
            return
        sym = meta["sym"]
        side = str(cfm["side"]).lower()
        bar_ts = int(cfm["confirm_bar_ts"])
        h4_key = f"H4_BIDIR:{sym}:{side}:{bar_ts}"
        sp_key = (sym.upper(), side, bar_ts)
        with self._lock:
            if sp_key in self._confirmed_h4_bars:
                return
        is_new = self.store.record_signal_if_new({
            **cfm, "signal_key": h4_key, "sym": sym, "venue_plan": "H4_BIDIR_DRY", "status": "H4_BIDIR_SHADOW",
        })
        if not is_new:
            return
        with self._lock:
            self._confirmed_h4_bars.add(sp_key)
            if len(self._confirmed_h4_bars) > 2000:
                self._confirmed_h4_bars = set(sorted(self._confirmed_h4_bars, key=lambda x: x[2])[-1500:])
        if self.store.has_open_trade_for_sym(sym, venue="H4_BIDIR_DRY"):
            self.store.log("H4_BIDIR_SKIP", f"{sym}: H4_BIDIR_DRY already open", sym=sym)
            return
        twin = self._has_open_factor_twin(sym, "H4_BIDIR_DRY")
        if twin:
            self.store.log("H4_BIDIR_TWIN_SKIP", f"{sym}: blocked by open factor-twin {twin} on H4_BIDIR_DRY", level="WARN", sym=sym)
            return
        open_h4 = self.store.count_open_h4_bidir()
        if open_h4 >= H4_BIDIR_MAX_CONC:
            self.store.log("H4_BIDIR_CAP", f"{sym}: skipped H4_BIDIR shadow (cap {open_h4}/{H4_BIDIR_MAX_CONC})", level="WARN", sym=sym)
            return
        rusd = float(cfm.get("risk_usd") or H4_BIDIR_RISK_USD)
        self.store.open_trade(
            signal_key=h4_key, sym=sym, side=side, venue="H4_BIDIR_DRY", mode="DRY",
            entry_px=float(cfm["entry_px"]), sl_px=float(cfm["sl_px"]), tp_px=float(cfm["tp_px"]),
            risk_usd=rusd, bos_tf="4h", size_mult=float(cfm.get("volt_w") or 1.0),
        )
        self.store.log(
            "H4_BIDIR_DRY_OPEN",
            f"{sym} {side.upper()} [{cfm.get('model')}] @{cfm['entry_px']:.5g} SL={cfm['sl_px']:.5g} TP={cfm['tp_px']:.5g} (VOLT={cfm.get('volt_w', 1.0):.2f}x, ${rusd:.2f} DRY)",
            sym=sym,
        )
        if bool(self.store.get_kv("h4_bidir_exec_enabled", False)):
            self.store.log(
                "H4_BIDIR_LIVE_GATE",
                f"{sym}: h4_bidir_exec_enabled=True requested, held DRY-only pending >=30-60d forward OOS verification",
                level="WARN", sym=sym,
            )

    def _maybe_dispatch_perpdisc(self, ev: dict[str, Any], meta: dict[str, Any]) -> None:
        """Shadow-track narrative-independent passive perp-discount absorption shorts (PERPDISC_EX_OIL_5MBOS); fail-closed DRY-only."""
        cfm = ev.get("pd_confirmed")
        if not cfm or cfm.get("bars_ago_from_now", 99) != 0:
            return
        sym = meta["sym"]
        confirm_ts = int(cfm["confirm_bar_ts"])
        spike_ts = int(cfm.get("spike_bar_ts") or confirm_ts)
        sp_key = (sym.upper(), "short", spike_ts)
        with self._lock:
            if sp_key in self._confirmed_pd_spikes:
                return
        pd_key = f"PERPDISC:{sym}:short:{confirm_ts}"
        is_new = self.store.record_signal_if_new({
            **cfm, "signal_key": pd_key, "sym": sym, "venue_plan": "PERPDISC_DRY", "status": "PERPDISC_SHADOW",
        })
        if not is_new:
            return
        with self._lock:
            self._confirmed_pd_spikes.add(sp_key)
            if len(self._confirmed_pd_spikes) > 2000:
                self._confirmed_pd_spikes = set(sorted(self._confirmed_pd_spikes, key=lambda x: x[2])[-1500:])
        if self.store.has_open_trade_for_sym(sym, venue="PERPDISC_DRY"):
            self.store.log("PERPDISC_SKIP", f"{sym}: PERPDISC_DRY already open", sym=sym)
            return
        twin = self._has_open_factor_twin(sym, "PERPDISC_DRY")
        if twin:
            self.store.log("PERPDISC_TWIN_SKIP", f"{sym}: blocked by open factor-twin {twin} on PERPDISC_DRY", level="WARN", sym=sym)
            return
        open_pd = self.store.count_open_perpdisc()
        if open_pd >= PERPDISC_MAX_CONC:
            self.store.log("PERPDISC_CAP", f"{sym}: skipped PERPDISC shadow (cap {open_pd}/{PERPDISC_MAX_CONC})", level="WARN", sym=sym)
            return
        self.store.open_trade(
            signal_key=pd_key, sym=sym, side="short", venue="PERPDISC_DRY", mode="DRY",
            entry_px=float(cfm["entry_px"]), sl_px=float(cfm["sl_px"]), tp_px=float(cfm["tp_px"]),
            risk_usd=PERPDISC_RISK_USD, bos_tf=str(cfm.get("confirm_tf") or "30m"),
        )
        bar_sec = _confirm_bar_sec(cfm)
        tf_lbl = "5M" if bar_sec == 300 else "30M"
        self.store.log(
            "PERPDISC_DRY_OPEN",
            f"{sym} PERPDISC [{PERPDISC_MODEL}] [{tf_lbl} BOS] @{cfm['entry_px']:.5g} SL={cfm['sl_px']:.5g} TP={cfm['tp_px']:.5g} (prem={cfm.get('prem_bp')}bp, futD=${cfm.get('fut_delta_usd')}, ${PERPDISC_RISK_USD:.2f} DRY)",
            sym=sym,
        )
        if bool(self.store.get_kv("perpdisc_exec_enabled", False)):
            self.store.log(
                "PERPDISC_LIVE_GATE",
                f"{sym}: perpdisc_exec_enabled=True requested, held DRY-only pending >=30-60d forward OOS verification",
                level="WARN", sym=sym,
            )

    def _maybe_dispatch_signal(self, ev: dict[str, Any], meta: dict[str, Any]) -> None:
        veto = ev.get("last_veto")
        if veto and veto.get("bars_ago_from_now", 99) == 0:
            vkey = (str(veto["sym"]), int(veto["bar_ts"]))
            if vkey not in self._logged_vetoes:
                self._logged_vetoes.add(vkey)
                if len(self._logged_vetoes) > 500:
                    self._logged_vetoes = set(list(self._logged_vetoes)[-250:])
                self.store.log(
                    "BOS_VETO",
                    f"{veto['sym']} {veto['side'].upper()} broke {veto['trigger_px']:.5g} (C={veto['close_px']:.5g}) vetoed: {veto['reason']} (VolZ={veto['vol_z']})",
                    level="WARN", sym=veto["sym"],
                )
        cfm = ev.get("confirmed")
        if not cfm or cfm.get("bars_ago_from_now", 99) > 1:
            return
        # Decisive 4H Narrative gate before ANY DRY or LIVE order dispatch
        narr = str(ev.get("narrative") or "MISSING").upper()
        if ev.get("narrative_stale") or narr not in ("SHORT", "LONG"):
            return
        if (cfm["side"] == "short" and narr != "SHORT") or (cfm["side"] == "long" and narr != "LONG"):
            return
        sym = meta["sym"]
        confirm_ts = int(cfm["confirm_bar_ts"])
        spike_ts = int(cfm.get("spike_bar_ts") or confirm_ts)
        sp_key = (sym.upper(), str(cfm["side"]).lower(), spike_ts)
        bar_sec = _confirm_bar_sec(cfm)
        tf_lbl = "5m" if bar_sec == 300 else "30m"
        with self._lock:
            if sp_key in self._confirmed_spikes:
                return
        sig_key = f"{sym}:{cfm['side']}:{confirm_ts}"
        is_new = self.store.record_signal_if_new({**cfm, "venue_plan": "EVAL"})
        if not is_new:
            return
        with self._lock:
            self._confirmed_spikes.add(sp_key)
            if len(self._confirmed_spikes) > 2000:
                self._confirmed_spikes = set(sorted(self._confirmed_spikes, key=lambda x: x[2])[-1500:])

        # BTC macro-squeeze veto + SOFT3_FL25 regime telemetry (causal, zero network calls)
        ep_ref = float(cfm["entry_px"])
        sl_ref = float(cfm["sl_px"])
        risk_abs = abs(ep_ref - sl_ref)
        risk_pct = round((risk_abs / ep_ref) * 100.0, 4) if ep_ref > 0.0 else None
        cost_r = round((0.001 * ep_ref) / risk_abs, 4) if risk_abs > 1e-12 else None
        bos_bars = float(max(1, (confirm_ts - spike_ts) // 1800)) if confirm_ts > spike_ts else None
        btc_tel = self._btc_regime_telemetry(confirm_ts, bar_sec=bar_sec)
        if sym != "BTC" and cfm["side"] == "short":
            btc_r30 = btc_tel["btc_r30"]
            if btc_r30 is not None and btc_r30 > BTC_MAX_RET30_PCT:
                self.store.log("BTC_SQZ_VETO", f"{sym} SHORT [{tf_lbl} BOS] skipped: BTC 30m bar {btc_r30:+.2f}% > +{BTC_MAX_RET30_PCT:.1f}%", level="WARN", sym=sym)
                return

        # Negative-funding short-squeeze veto (5.2Y 20a: ONLY fund_bp<0 bled -171.0R, ex26 -242.4R,
        # negative 2022/2023/2024/2025; BOTH fund>=0 & vz>=1.5: 5.2Y +94.4R, 48a C6 +150.8R PF 2.17,
        # 22a 5m C6 +164.4R PF 2.54 Sh 7.03). Fail-open when fund_bp is None.
        if NO_NEG_FUND_SHORT and cfm["side"] == "short":
            fbp = ev.get("fund_bp")
            if fbp is not None and float(fbp) < 0.0:
                self.store.log(
                    "NEG_FUND_VETO",
                    f"{sym} SHORT [{tf_lbl} BOS] skipped: fund_bp={float(fbp):.3f}bp < 0.0 (crowded shorts / squeeze fuel)",
                    level="WARN", sym=sym,
                )
                return

        # Market-wide 24h Total Liquidations short-squeeze veto (542d exact parity:
        # VETO mkt_imb_24h > +0.30 + SOFT3_FL25: +131.8R PF 1.38 MDD 38.2R DSR 0.50 @10bp,
        # +101.4R PF 1.28 MDD 51.8R DSR 0.29 @20bp; P=0.996/0.999 standalone). Fail-open < 12 active assets.
        mkt_liq = self._market_liq_regime(confirm_ts=confirm_ts, bar_sec=bar_sec)
        mkt_imb_24h = mkt_liq["imb_24h"]
        if (
            cfm["side"] == "short"
            and int(mkt_liq["assets_with_liq_24h"]) >= MKT_IMB_24H_MIN_ASSETS
            and mkt_imb_24h is not None
            and float(mkt_imb_24h) > MKT_IMB_24H_SHORT_VETO
        ):
            self.store.log(
                "MKT_SQZ_VETO",
                f"{sym} SHORT [{tf_lbl} BOS] vetoed: mkt_imb_24h={mkt_imb_24h:+.3f} > +{MKT_IMB_24H_SHORT_VETO:.2f} "
                f"(1h={mkt_liq['imb_1h']}, 4h={mkt_liq['imb_4h']}, 12h={mkt_liq['imb_12h']}, sdom24={mkt_liq['sdom_24h']}, alt24={mkt_liq['alt_imb_24h']})",
                level="WARN", sym=sym,
            )
            return

        size_mult, soft_tags = compute_soft_regime_mult(
            btc_tel["btc_de233"], btc_tel["btc_r24h"], bos_bars, side=str(cfm["side"]),
        )
        filter_tags = ",".join(soft_tags) if soft_tags else None
        cfm_with_tel = {
            **cfm,
            "bos_tf": tf_lbl,
            "bos_bars": bos_bars,
            "risk_pct": risk_pct,
            "cost_r": cost_r,
            "btc_r24h": btc_tel["btc_r24h"],
            "btc_de233": btc_tel["btc_de233"],
            "size_mult": size_mult,
            "filter_tags": filter_tags,
            "mkt_imb_24h": mkt_imb_24h,
        }

        # Always open DRY tracking trade ($15 NY 1.0x / $7.50 non-NY 0.5x, scaled by SPK_VZ>=1.5 1.25x/0.75x * SOFT3_FL25)
        sess_mult = float(cfm.get("session_mult") or 1.0)
        spk_vz = cfm.get("spike_vz")
        dry_vz_mult = (1.25 if float(spk_vz) >= SPK_VZ_HI_THR else 0.75) if spk_vz is not None else 1.0
        sess_tag = "NY 1x" if sess_mult >= 0.99 else "OFF 0.5x"
        soft_tag_str = f" SOFT3={size_mult:.2f}x[{filter_tags}]" if filter_tags else ""
        self.store.open_trade(
            signal_key=sig_key, sym=sym, side=cfm["side"], venue="DRY", mode="DRY",
            entry_px=ep_ref, sl_px=sl_ref, tp_px=float(cfm["tp_px"]),
            risk_usd=round(15.0 * sess_mult * dry_vz_mult * size_mult, 2),
            bos_tf=tf_lbl, bos_bars=bos_bars, risk_pct=risk_pct, cost_r=cost_r,
            btc_r24h=btc_tel["btc_r24h"], btc_de233=btc_tel["btc_de233"],
            size_mult=size_mult, filter_tags=filter_tags, mkt_imb_24h=mkt_imb_24h,
        )
        self.store.log(
            "CONFIRMED_DRY",
            f"{sym} {cfm['side'].upper()} [{sess_tag}] [{tf_lbl.upper()} BOS]{soft_tag_str} @{ep_ref:.5g} SL={sl_ref:.5g} TP={cfm['tp_px']:.5g} (Z={cfm['short_z']:.2f}/M={cfm['short_modz']:.2f})",
            sym=sym,
        )

        # Freshness guard: NEVER live-punch a stale signal older than 40 min after confirm bar close
        age_sec = int(time.time()) - (confirm_ts + bar_sec)
        if age_sec > 2400:
            self.store.log("LIVE_SKIP_STALE", f"{sym} skipped live punch: {tf_lbl} bar closed {age_sec}s ago", level="WARN", sym=sym)
            return

        # Cross-terminal double-fire guard against :3057
        dup_guard = self.store.check_3057_already_fired(sym, meta.get("delta_sym"), confirm_ts)
        if dup_guard:
            self.store.log("DOUBLE_FIRE_GUARD", f"{sym} skipped live punch: {dup_guard}", level="WARN", sym=sym)
            return

        if bool(meta.get("dry_only", False)):
            self.store.log("DRY_ONLY_SKIP", f"{sym} kept DRY-only (watch pending OOS confirmation)", sym=sym)
            return

        if bool(self.store.get_kv("delta_exec_enabled", False)) and meta.get("delta_sym"):
            self._dispatch_delta(sig_key, sym, meta["delta_sym"], cfm_with_tel)

        if bool(self.store.get_kv("mt5_exec_enabled", False)) and meta.get("mt5_sym"):
            self._dispatch_mt5_gui(sig_key, sym, meta["mt5_sym"], cfm_with_tel)

    def _queue_retry(self, venue: str, sig_key: str, sym: str, venue_sym: str, cfm: dict[str, Any], reason: str) -> None:
        rkey = f"{venue}:{sig_key}"
        now_i = int(time.time())
        if (now_i - (int(cfm["confirm_bar_ts"]) + _confirm_bar_sec(cfm))) > 600:
            return
        with self._lock:
            cur = self._pending_retries.get(rkey)
            tries = int(cur["tries"]) if cur else 0
            if tries >= 12:
                self._pending_retries.pop(rkey, None)
                return
            self._pending_retries[rkey] = {
                "venue": venue, "sig_key": sig_key, "sym": sym, "venue_sym": venue_sym,
                "cfm": dict(cfm), "tries": tries + 1, "last_reason": reason[:120], "next_ts": now_i + 15,
            }
        self._log_throttled(f"RETRY_Q:{rkey}", 60, f"{venue}_RETRY_QUEUED", f"{sym} transient failure queued for retry ({tries+1}/12): {reason[:100]}", level="WARN", sym=sym)

    def _flush_pending_retries(self, *, now_ts: int | None = None) -> int:
        now_i = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            due = [dict(v) for k, v in self._pending_retries.items() if int(v["next_ts"]) <= now_i]
        retried = 0
        for item in due:
            rkey = f"{item['venue']}:{item['sig_key']}"
            with self._lock:
                self._pending_retries.pop(rkey, None)
            if (now_i - (int(item["cfm"]["confirm_bar_ts"]) + _confirm_bar_sec(item["cfm"]))) > 600:
                self.store.log(f"{item['venue']}_RETRY_EXPIRED", f"{item['sym']} transient retry expired (>10m past bar close)", level="WARN", sym=item["sym"])
                continue
            if item["venue"] == "DELTA" and bool(self.store.get_kv("delta_exec_enabled", False)):
                self._dispatch_delta(item["sig_key"], item["sym"], item["venue_sym"], item["cfm"])
                retried += 1
            elif item["venue"] == "MT5" and bool(self.store.get_kv("mt5_exec_enabled", False)):
                self._dispatch_mt5_gui(item["sig_key"], item["sym"], item["venue_sym"], item["cfm"])
                retried += 1
        return retried

    @staticmethod
    def _delta_get_retry(client: Any, path: str, retries: int = 1) -> dict[str, Any]:
        res = client.request("GET", path)
        for _ in range(retries):
            if res.get("success") or int(res.get("status") or 0) in (401, 403):
                break
            time.sleep(0.4)
            res = client.request("GET", path)
        return res

    def _record_bar_snapshot(self, ev: dict[str, Any]) -> None:
        """Append 1 compact deduplicated JSONL row per asset per newly closed 30m bar for forward research."""
        bts = int(ev.get("last_bar_ts") or 0)
        sym = str(ev.get("sym") or "").upper()
        if not sym or bts <= 0 or self._snap_logged_bar.get(sym) == bts:
            return
        self._snap_logged_bar[sym] = bts
        try:
            SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
            day_k = datetime.fromtimestamp(bts, tz=timezone.utc).strftime("%Y-%m-%d")
            fp = SNAPSHOT_DIR / f"{day_k}.jsonl"
            row = {
                "ts": bts, "sym": sym, "c": ev.get("closed_price"), "h": ev.get("high"), "l": ev.get("low"),
                "atr": ev.get("atr"), "s_liq": ev.get("closed_short_liq_usd"), "l_liq": ev.get("closed_long_liq_usd"),
                "s_z": ev.get("short_z"), "l_z": ev.get("long_z"),
                "s_mz": ev.get("short_modz"), "l_mz": ev.get("long_modz"), "vz": ev.get("vol_z"),
                "d_e4": ev.get("d_ema233_pct"), "vw_up": ev.get("vwap_up"), "vw_dn": ev.get("vwap_dn"),
                "wf": ev.get("wfib_tag"), "wf_px": ev.get("wfib_px"),
                "fb": ev.get("fund_bp"), "fz6": ev.get("fund_z_6d"), "fz14": ev.get("fund_z_14d"),
            }
            with fp.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, separators=(",", ":")) + "\n")
        except Exception:
            pass

    def _btc_regime_telemetry(self, confirm_ts: int, *, bar_sec: int = 1800) -> dict[str, float | None]:
        """Causal BTC macro telemetry (r30, r24h, dist vs H4 EMA233) from cached BTC candles."""
        out: dict[str, float | None] = {"btc_r30": None, "btc_r24h": None, "btc_de233": None}
        with self._lock:
            bc = self._caches.get("BTC") or {}
            cs = list(bc.get("candles") or [])
            h4_ts = list(bc.get("h4_ts") or [])
            h4_ema = list(bc.get("h4_ema") or [])
        if len(cs) < 2:
            return out
        ref_close = int(confirm_ts) + int(bar_sec)
        for idx in range(len(cs) - 1, 0, -1):
            t_open = int(cs[idx]["time"])
            ok = (t_open <= int(confirm_ts)) if bar_sec == 1800 else ((t_open + 1800) <= ref_close)
            if ok:
                c_cur = float(cs[idx]["close"])
                c_prv = float(cs[idx - 1]["close"])
                if c_prv > 0.0:
                    out["btc_r30"] = round((c_cur / c_prv - 1.0) * 100.0, 4)
                if idx >= 48:
                    c_24 = float(cs[idx - 48]["close"])
                    if c_24 > 0.0:
                        out["btc_r24h"] = round((c_cur / c_24 - 1.0) * 100.0, 4)
                bar_close = t_open + 1800
                e4 = None
                for j in range(len(h4_ts) - 1, -1, -1):
                    if int(h4_ts[j]) <= bar_close:
                        e4 = float(h4_ema[j])
                        break
                if e4 is not None and e4 > 0.0:
                    out["btc_de233"] = round((c_cur / e4 - 1.0) * 100.0, 4)
                return out
        return out

    def _market_liq_regime(self, *, confirm_ts: int | None = None, bar_sec: int = 1800, now_ts: int | None = None) -> dict[str, Any]:
        with self._lock:
            snap = dict(self._caches)
        return compute_market_liq_imbalance(snap, confirm_ts=confirm_ts, bar_sec=bar_sec, now_ts=now_ts)

    def _btc_last_closed_ret30_pct(self, confirm_ts: int, *, bar_sec: int = 1800) -> float | None:
        return self._btc_regime_telemetry(confirm_ts, bar_sec=bar_sec)["btc_r30"]

    def _has_open_factor_twin(self, sym: str, venue: str) -> str | None:
        for sib in factor_twin_siblings(sym):
            if self.store.has_open_trade_for_sym(sib, venue=venue):
                return sib
        return None

    def _dispatch_delta(self, sig_key: str, sym: str, delta_sym: str, cfm: dict[str, Any]) -> None:
        if self.store.has_open_trade_for_sym(sym, venue="DELTA"):
            self.store.log("DELTA_SKIP", f"{sym}: already OPEN on :3058 DELTA", level="WARN", sym=sym)
            return
        twin = self._has_open_factor_twin(sym, "DELTA")
        if twin:
            self.store.log("DELTA_TWIN_SKIP", f"{sym}: blocked by open factor-twin {twin} on DELTA (prevents duplicate exposure/margin lockup)", level="WARN", sym=sym)
            return
        try:
            from liquidation_terminal.engine import delta_z2_executor as dz2
            d_mod = dz2.load_delta_pa_helpers()
            cfg = d_mod.load_env_config()
            if not cfg.get("DELTA_API_KEY") or not cfg.get("DELTA_API_SECRET"):
                self.store.log("DELTA_SKIP", f"{sym}: missing API keys", level="WARN", sym=sym)
                return
            client = d_mod.DeltaClient(cfg["DELTA_API_KEY"], cfg["DELTA_API_SECRET"])

            # Live duplicate check on Delta India exchange itself (with 1x transient GET retry + retry queue!)
            pos_r = self._delta_get_retry(client, "/v2/positions/margined", retries=1)
            if not pos_r.get("success"):
                err_s = _fmt_delta_err(pos_r)
                self.store.log("DELTA_SKIP", f"{sym}: position readback failed ({err_s})", level="WARN", sym=sym)
                self._queue_retry("DELTA", sig_key, sym, delta_sym, cfm, f"pos_readback:{err_s}")
                return
            pos_res = pos_r.get("result") or []
            if any(p.get("product_symbol") == delta_sym and float(p.get("size") or 0) != 0 for p in pos_res):
                self.store.log("DELTA_SKIP", f"{sym}: live position already open on {delta_sym}", level="WARN", sym=sym)
                return
            ord_ok, ord_res, ord_err = _fetch_all_delta_open_orders(client)
            if not ord_ok:
                time.sleep(0.4)
                ord_ok, ord_res, ord_err = _fetch_all_delta_open_orders(client)
            if not ord_ok:
                self.store.log("DELTA_SKIP", f"{sym}: open-order readback failed ({ord_err})", level="WARN", sym=sym)
                self._queue_retry("DELTA", sig_key, sym, delta_sym, cfm, f"ord_readback:{ord_err}")
                return
            if any(o.get("product_symbol") == delta_sym for o in ord_res):
                self.store.log("DELTA_SKIP", f"{sym}: open/pending order already resting on {delta_sym}", level="WARN", sym=sym)
                return

            prods = self._load_delta_products_cached(client)
            prod = prods.get(delta_sym)
            if not prod or prod.get("trading_status") != "operational":
                self.store.log("DELTA_SKIP", f"{sym}: {delta_sym} not operational", level="WARN", sym=sym)
                return
            wb = self._delta_get_retry(client, "/v2/wallet/balances", retries=1)
            if not wb.get("success"):
                err_s = _fmt_delta_err(wb)
                self.store.log("DELTA_SKIP", f"{sym}: wallet balance readback failed ({err_s})", level="WARN", sym=sym)
                self._queue_retry("DELTA", sig_key, sym, delta_sym, cfm, f"wallet_readback:{err_s}")
                return
            eq = next((float(x.get("balance") or 0) for x in (wb.get("result") or []) if x.get("asset_symbol") == "USD"), 0.0)
            free = next((float(x.get("available_balance") or 0) for x in (wb.get("result") or []) if x.get("asset_symbol") == "USD"), 0.0)
            inr_rate = float(dz2.INR_PER_USD)
            sess_mult = float(cfm.get("session_mult") or 1.0)
            spk_vz = cfm.get("spike_vz")
            size_mult = float(cfm.get("size_mult") if cfm.get("size_mult") is not None else 1.0)
            if spk_vz is not None:
                delta_target_inr = DELTA_MAX_RISK_INR if float(spk_vz) >= SPK_VZ_HI_THR else DELTA_MIN_RISK_INR
            else:
                delta_target_inr = DELTA_MAX_RISK_INR if sess_mult >= 0.99 else DELTA_MIN_RISK_INR
            delta_target_inr = round(delta_target_inr * size_mult, 2)
            best_bid, best_ask = _fetch_delta_l1_quotes(client, delta_sym)
            sig_dict = {"side": cfm["side"], "confirmClose": cfm["entry_px"], "sl": cfm["sl_px"], "atr": cfm["atr"], "confirmedAt": cfm["confirm_bar_ts"]}
            basis_cap = delta_basis_cap_pct(sym, float(cfm["entry_px"]), float(cfm["atr"]))
            enforce_risk_caps = bool(self.store.get_kv("enforce_risk_caps", True))
            plan, rsn = dz2.compute_order_plan(
                base_sym=sym, delta_sym=delta_sym, signal=sig_dict,
                prod=prod, equity_usd=eq, free_margin_usd=free, order_mode="maker",
                best_bid=best_bid, best_ask=best_ask,
                target_risk_usd=round(delta_target_inr / inr_rate, 4),
                max_risk_usd=round(DELTA_MAX_RISK_INR / inr_rate, 4),
                max_equity_pct=0.03,
                tp_r=float(cfm.get("tp_r") or 6.0),
                anchor_to_venue=True,
                max_basis_pct=basis_cap,
                allow_min_over_risk=(not enforce_risk_caps),
            )
            if plan is None:
                self.store.log("DELTA_VETO", f"{sym}: {rsn}", level="WARN", sym=sym)
                if rsn == "DELTA_QUOTE_MISSING":
                    self._queue_retry("DELTA", sig_key, sym, delta_sym, cfm, rsn)
                return
            if plan.get("risk_override"):
                self.store.log("DELTA_RISK_OVERRIDDEN", f"{sym}: {plan['risk_override']} (enforce_risk_caps=False)", level="WARN", sym=sym)
            lev_resp = client.request("POST", f"/v2/products/{int(prod['id'])}/orders/leverage", body_obj={"leverage": int(plan["leverage"])})
            if not lev_resp.get("success"):
                self.store.log("DELTA_LEV_ERR", f"{sym} {delta_sym} leverage={plan['leverage']}x failed (order aborted!): {str(lev_resp)[:200]}", level="ERROR", sym=sym)
                if int(lev_resp.get("status") or 0) in (0, 429, 500, 502, 503, 504):
                    self._queue_retry("DELTA", sig_key, sym, delta_sym, cfm, f"lev:{_fmt_delta_err(lev_resp)}")
                return
            resp = client.request("POST", "/v2/orders", body_obj=plan["payload"])
            # Up to 2 passive retries if book flickered across post_only price in flight
            for r_step in (1, 2):
                if resp.get("success") or ("immediate_execution_post_only" not in str(resp.get("error") or "")):
                    break
                tick_d = float(prod.get("tick_size") or 0.0)
                bb2, ba2 = _fetch_delta_l1_quotes(client, delta_sym)
                is_long_d = str(cfm["side"]).lower() in ("long", "buy")
                bb_p = (bb2 - r_step * tick_d) if (bb2 and tick_d > 0 and is_long_d) else bb2
                ba_p = (ba2 + r_step * tick_d) if (ba2 and tick_d > 0 and not is_long_d) else ba2
                plan2, rsn2 = dz2.compute_order_plan(
                    base_sym=sym, delta_sym=delta_sym, signal=sig_dict,
                    prod=prod, equity_usd=eq, free_margin_usd=free, order_mode="maker",
                    best_bid=bb_p, best_ask=ba_p,
                    target_risk_usd=round(delta_target_inr / inr_rate, 4),
                    max_risk_usd=round(DELTA_MAX_RISK_INR / inr_rate, 4),
                    max_equity_pct=0.03,
                    tp_r=float(cfm.get("tp_r") or 6.0),
                    anchor_to_venue=True,
                    max_basis_pct=basis_cap,
                    allow_min_over_risk=(not enforce_risk_caps),
                )
                if plan2 is not None:
                    plan = plan2
                    if plan.get("risk_override"):
                        self.store.log("DELTA_RISK_OVERRIDDEN", f"{sym}: retry{r_step} {plan['risk_override']} (enforce_risk_caps=False)", level="WARN", sym=sym)
                    resp = client.request("POST", "/v2/orders", body_obj=plan["payload"])
                else:
                    self.store.log("DELTA_VETO", f"{sym}: post_only retry {r_step} skipped ({rsn2})", level="WARN", sym=sym)
                    return
            ok = bool(resp.get("success"))
            if (not ok) and ("immediate_execution_post_only" in str(resp.get("error") or "") or int(resp.get("status") or 0) in (0, 429, 502, 503, 504)):
                self._queue_retry("DELTA", sig_key, sym, delta_sym, cfm, f"order:{_fmt_delta_err(resp)}")
            self.store.log("DELTA_ORDER" if ok else "DELTA_ERR", f"{sym} {delta_sym} ok={ok} px={plan['entry_px']} risk=${plan['risk_usd']:.3f} resp={str(resp)[:200]}", level="INFO" if ok else "ERROR", sym=sym)
            if ok:
                _sync_delta_state_3057(delta_sym, int(cfm["confirm_bar_ts"]))
                res_obj = resp.get("result") or {}
                ent_oid = str(res_obj.get("id") or "") or None
                vpid = f"{prod['id']}:{delta_sym}"
                self.store.open_trade(
                    signal_key=f"DELTA:{sig_key}", sym=sym, side=cfm["side"], venue="DELTA", mode="LIVE",
                    entry_px=float(plan["entry_px"]), sl_px=float(plan["sl_px"]), tp_px=float(plan["tp_px"]),
                    risk_usd=float(plan["risk_usd"]),
                    venue_pos_id=vpid, sl_order_id=ent_oid, trail_phase="LIMIT_OPEN",
                    bos_tf=cfm.get("bos_tf"), bos_bars=cfm.get("bos_bars"),
                    risk_pct=cfm.get("risk_pct"), cost_r=cfm.get("cost_r"),
                    btc_r24h=cfm.get("btc_r24h"), btc_de233=cfm.get("btc_de233"),
                    size_mult=float(cfm.get("size_mult") if cfm.get("size_mult") is not None else 1.0),
                    filter_tags=cfm.get("filter_tags"),
                    mkt_imb_24h=cfm.get("mkt_imb_24h"),
                )
        except Exception as exc:
            self.store.log("DELTA_EXC", f"{sym}: {exc}", level="ERROR", sym=sym)

    def _dispatch_mt5_gui(self, sig_key: str, sym: str, mt5_sym: str, cfm: dict[str, Any]) -> None:
        if self.store.has_open_trade_for_sym(sym, venue="MT5_GUI"):
            self.store.log("MT5_SKIP", f"{sym}: already OPEN on :3058 MT5_GUI", level="WARN", sym=sym)
            return
        twin = self._has_open_factor_twin(sym, "MT5_GUI")
        if twin:
            self.store.log("MT5_TWIN_SKIP", f"{sym}: blocked by open factor-twin {twin} on MT5_GUI (prevents duplicate exposure)", level="WARN", sym=sym)
            return
        try:
            with self._mt5_lock:
                import MetaTrader5 as mt5  # type: ignore
                from liquidation_terminal.engine.mt5_gui_executor import place_market_order_via_gui
                if not mt5.initialize():
                    self.store.log("MT5_SKIP", f"{sym}: MT5 not initialized", level="WARN", sym=sym)
                    self._queue_retry("MT5", sig_key, sym, mt5_sym, cfm, "mt5_not_initialized")
                    return
                ai = mt5.account_info()
                inf = mt5.symbol_info(mt5_sym)
                tk = mt5.symbol_info_tick(mt5_sym)
                if ai is None or inf is None or tk is None:
                    self.store.log("MT5_SKIP", f"{sym}: missing account/symbol/tick for {mt5_sym}", level="WARN", sym=sym)
                    self._queue_retry("MT5", sig_key, sym, mt5_sym, cfm, "missing_mt5_tick")
                    return
                # 1. Freshness gate with broker UTC clock-offset adjustment (FundedNext UTC+2 = +7200s!)
                now_i = int(time.time())
                if (now_i - self._mt5_clock_ts) >= 3600 or self._mt5_clock_ts == 0:
                    self._mt5_clock_off_sec = _detect_broker_clock_offset_sec(mt5, now_i, ("BTCUSD", "ETHUSD", "XAUUSD", "XAGUSD", mt5_sym))
                    self._mt5_clock_ts = now_i
                tick_age = now_i - (int(tk.time) - self._mt5_clock_off_sec)
                if tick_age > 120:
                    self.store.log("MT5_VETO_STALE", f"{sym} {mt5_sym}: tick age {tick_age}s > 120s (off={self._mt5_clock_off_sec:+d}s)", level="WARN", sym=sym)
                    return
                # 2. Basis/slippage gate vs CoinGlass signal price (XAU 0.60%, BZ Brent cash-vs-perp 4.0%)
                is_s = cfm["side"] == "short"
                fill_px = float(tk.bid if is_s else tk.ask)
                mt5_mid = 0.5 * (float(tk.bid) + float(tk.ask))
                atr = float(cfm["atr"])
                raw_sl_dist = abs(float(cfm["entry_px"]) - float(cfm["sl_px"]))
                max_basis, sl_dist = mt5_basis_cap_and_sl_dist(sym, mt5_mid, float(cfm["entry_px"]), raw_sl_dist, atr)
                if abs(mt5_mid - float(cfm["entry_px"])) > max_basis:
                    self.store.log("MT5_VETO_BASIS", f"{sym} {mt5_sym}: mid={mt5_mid} vs CG={cfm['entry_px']} (>{max_basis:.5g})", level="WARN", sym=sym)
                    return
                # 3. Spread-to-SL gate [PIT-18]
                spread_px = abs(float(tk.ask) - float(tk.bid))
                sp_bps = ((spread_px / mt5_mid) * 10000.0) if mt5_mid > 0.0 else 0.0
                if sl_dist <= 0 or (spread_px / sl_dist) > 0.18:
                    self.store.log("MT5_VETO_SPREAD", f"{sym} {mt5_sym}: spread/SL={spread_px/max(1e-9,sl_dist):.2f} > 0.18", level="WARN", sym=sym)
                    return
                # 4. Logical chart-price SL/TP + cushioned catastrophic server SL (spread-immune!)
                digits = int(inf.digits)
                tick_sz = float(getattr(inf, "trade_tick_size", 0.0) or getattr(inf, "point", 0.0) or (10.0 ** -digits))
                tp_r_live = float(cfm.get("tp_r") or 6.0)
                live_sl = round(fill_px + (sl_dist if is_s else -sl_dist), digits)
                live_tp = round(fill_px + (-tp_r_live * sl_dist if is_s else tp_r_live * sl_dist), digits)
                srv_sl = compute_spread_safe_server_sl(cfm["side"], live_sl, spread_px, sl_dist, digits, tick_sz)
                # 5. Exact MT5 sizing to logical SL: [$20, $25] risk band (or minimum lot fallback) + 1.0% equity cap
                equity = float(ai.equity)
                sess_mult = float(cfm.get("session_mult") or 1.0)
                step = float(inf.volume_step or 0.01)
                vol_dec = _step_decimals(step)
                spk_vz = cfm.get("spike_vz")
                size_mult = float(cfm.get("size_mult") if cfm.get("size_mult") is not None else 1.0)
                enforce_risk_caps = bool(self.store.get_kv("enforce_risk_caps", True))
                mt5_base_tgt = (
                    (MT5_MAX_RISK_USD if float(spk_vz) >= SPK_VZ_HI_THR else MT5_MIN_RISK_USD)
                    if spk_vz is not None
                    else (MT5_MAX_RISK_USD if sess_mult >= 0.99 else MT5_MIN_RISK_USD)
                )
                mt5_tgt = round(mt5_base_tgt * size_mult, 2) if size_mult < 0.999 else (
                    (MT5_MAX_RISK_USD if float(spk_vz) >= SPK_VZ_HI_THR else MT5_MIN_RISK_USD) if spk_vz is not None else None
                )
                mt5_min_r = max(5.0, round(mt5_tgt * 0.8, 2)) if (size_mult < 0.999 and mt5_tgt is not None) else MT5_MIN_RISK_USD
                mt5_max_r = max(5.0, mt5_tgt) if (size_mult < 0.999 and mt5_tgt is not None) else MT5_MAX_RISK_USD
                lots, loss_1, size_mode = compute_mt5_order_lots(
                    mt5_mod=mt5, mt5_sym=mt5_sym, side=cfm["side"], fill_px=fill_px, sl_px=live_sl,
                    inf=inf, session_mult=sess_mult,
                    min_risk_usd=mt5_min_r, max_risk_usd=mt5_max_r,
                    min_lot_max_risk_usd=MT5_MIN_LOT_MAX_RISK_USD,
                    target_override=mt5_tgt,
                    allow_min_lot_over_cap=(not enforce_risk_caps),
                )
                if size_mode.startswith("MIN_LOT_OVER_CAP_ALLOWED"):
                    self.store.log("MT5_RISK_OVERRIDDEN", f"{sym} {mt5_sym}: {size_mode} (enforce_risk_caps=False)", level="WARN", sym=sym)
                if lots <= 0.0:
                    self.store.log("MT5_VETO_SIZE", f"{sym} {mt5_sym}: {size_mode}", level="WARN", sym=sym)
                    return
                raw_fm = getattr(ai, "margin_free", None)
                if raw_fm is None or not math.isfinite(float(raw_fm)):
                    self.store.log("MT5_VETO_MARGIN", f"{sym} {mt5_sym}: margin_free unavailable", level="WARN", sym=sym)
                    return
                free_m = float(raw_fm)
                if hasattr(mt5, "order_calc_margin"):
                    ot = int(getattr(mt5, "ORDER_TYPE_SELL", 1) if is_s else getattr(mt5, "ORDER_TYPE_BUY", 0))
                    m_req = mt5.order_calc_margin(ot, mt5_sym, lots, fill_px)
                    if m_req is None or not math.isfinite(float(m_req)):
                        self.store.log("MT5_VETO_MARGIN", f"{sym} {mt5_sym}: order_calc_margin unavailable (lots={lots})", level="WARN", sym=sym)
                        return
                    if float(m_req) > free_m:
                        self.store.log("MT5_VETO_MARGIN", f"{sym} {mt5_sym}: lots={lots} margin=${float(m_req):.2f} > free=${free_m:.2f}", level="WARN", sym=sym)
                        return
                logical_by_tk = {
                    str(t.get("venue_pos_id") or ""): float(t["sl_cur"])
                    for t in self.store.get_open_live_trades(venue="MT5_GUI")
                    if t.get("venue_pos_id")
                }
                raw_poss = mt5.positions_get()
                raw_ords = mt5.orders_get()
                if raw_poss is None or raw_ords is None:
                    self.store.log("MT5_VETO_READBACK", f"{sym} {mt5_sym}: positions_get/orders_get returned None (fail-closed)", level="WARN", sym=sym)
                    return
                open_risk = 0.0
                for pos in raw_poss:
                    p_sl = logical_by_tk.get(str(getattr(pos, "ticket", "")), float(getattr(pos, "sl", 0.0) or 0.0))
                    if p_sl > 0.0:
                        p_side = "short" if int(getattr(pos, "type", 0)) == 1 else "long"
                        open_risk += _mt5_loss_usd(mt5, str(pos.symbol), p_side, float(pos.price_open), p_sl, float(pos.volume), mt5.symbol_info(pos.symbol))
                for ord_p in raw_ords:
                    o_sl = float(getattr(ord_p, "sl", 0.0) or 0.0)
                    o_vol = float(getattr(ord_p, "volume_current", 0.0) or getattr(ord_p, "volume_initial", 0.0) or 0.0)
                    if o_sl > 0.0 and o_vol > 0.0:
                        o_side = "short" if int(getattr(ord_p, "type", 0)) in (1, 3, 5, 7) else "long"
                        open_risk += _mt5_loss_usd(mt5, str(ord_p.symbol), o_side, float(ord_p.price_open), o_sl, o_vol, mt5.symbol_info(ord_p.symbol))
                enforce_cap = bool(self.store.get_kv("mt5_enforce_equity_cap", True))
                if (open_risk + loss_1) > equity * 0.01:
                    if enforce_cap:
                        self.store.log("MT5_VETO_CAP", f"{sym}: open ${open_risk:.2f} + new ${loss_1:.2f} ({size_mode}) > 1% eq ${equity*0.01:.2f}", level="WARN", sym=sym)
                        return
                    self.store.log("MT5_CAP_BYPASSED", f"{sym}: operator free-margin mode (open ${open_risk:.2f} + new ${loss_1:.2f} > 1% eq ${equity*0.01:.2f}, free_margin OK)", level="INFO", sym=sym)
                res = place_market_order_via_gui(
                    symbol=mt5_sym, side=cfm["side"], lots=lots, sl=srv_sl, tp=live_tp,
                    comment="CG3058_Z2", digits=digits, vol_decimals=vol_dec,
                    expected_login=int(ai.login), mt5_mod=mt5,
                )
                ok = int(getattr(res, "retcode", -1)) in (10009, 0)
                self.store.log(
                    "MT5_GUI_ORDER" if ok else "MT5_GUI_ERR",
                    f"{sym} {mt5_sym} lots={lots} risk=${loss_1:.2f} ({size_mode}) logSL={live_sl} srvSL={srv_sl} sp={sp_bps:.1f}bps rc={getattr(res,'retcode',-1)} msg={getattr(res,'comment','')}",
                    level="INFO" if ok else "ERROR", sym=sym,
                )
                if ok:
                    vpid = str(getattr(res, "position", 0) or getattr(res, "order", 0) or "") or None
                    tk_msc = int(getattr(tk, "time_msc", 0) or 0) or (int(getattr(tk, "time", 0) or 0) * 1000)
                    self.store.open_trade(
                        signal_key=f"MT5:{sig_key}", sym=sym, side=cfm["side"], venue="MT5_GUI", mode="LIVE",
                        entry_px=fill_px, sl_px=live_sl, tp_px=live_tp, risk_usd=round(loss_1, 4),
                        venue_pos_id=vpid, trail_phase="INITIAL",
                        server_sl=srv_sl, entry_spread=round(spread_px, digits),
                        entry_sp_bps=round(sp_bps, 2), sl_armed_tick_msc=tk_msc,
                        bos_tf=cfm.get("bos_tf"), bos_bars=cfm.get("bos_bars"),
                        risk_pct=cfm.get("risk_pct"), cost_r=cfm.get("cost_r"),
                        btc_r24h=cfm.get("btc_r24h"), btc_de233=cfm.get("btc_de233"),
                        size_mult=size_mult, filter_tags=cfm.get("filter_tags"),
                        mkt_imb_24h=cfm.get("mkt_imb_24h"),
                    )
        except Exception as exc:
            self.store.log("MT5_EXC", f"{sym}: {exc}", level="ERROR", sym=sym)

    def _log_throttled(self, key: str, interval_sec: int, event_type: str, message: str, *, level: str = "WARN", sym: str = "") -> None:
        now_i = int(time.time())
        last_i = self._throttled_logs.get(key, 0)
        if now_i - last_i >= interval_sec:
            self._throttled_logs[key] = now_i
            self.store.log(event_type, message, level=level, sym=sym)

    def _load_delta_products_cached(self, client: Any, *, now_ts: int | None = None) -> dict[str, dict[str, Any]]:
        now_i = int(time.time() if now_ts is None else now_ts)
        if self._delta_prod_cache and (now_i - self._delta_prod_ts) < 3600:
            return self._delta_prod_cache
        res = client.get_public("/v2/products")
        prods = {p["symbol"]: p for p in (res.get("result") or []) if p.get("symbol")}
        if prods:
            self._delta_prod_cache = prods
            self._delta_prod_ts = now_i
        return self._delta_prod_cache or prods

    def _latest_closed_atr(self, sym: str) -> float | None:
        with self._lock:
            row = self.asset_rows.get(sym.upper()) or {}
            v = row.get("atr")
            if v is not None and float(v) > 0.0:
                return float(v)
            cache = self._caches.get(sym.upper()) or {}
            cs = cache.get("candles") or []
        if len(cs) >= 20:
            now_i = int(time.time())
            closed = [c for c in cs if (int(c["time"]) + 1800) <= now_i]
            if len(closed) >= 20:
                a = float(lz._compute_local_atr14(closed)[-1])
                return a if a > 0.0 else None
        return None

    def _cancel_partial_entry_remainder(
        self, client: Any, ent_ord: dict[str, Any], delta_sym: str, sym: str, row: dict[str, Any], *, reason: str,
    ) -> bool:
        """Cancel a lingering bot entry limit remainder after partial fill; returns True unless transient DELETE error."""
        ord_coid = str(ent_ord.get("client_order_id") or "")
        is_bot = ord_coid.startswith("z2d_") or (str(ent_ord.get("id") or "") == str(row.get("sl_order_id") or ""))
        if not is_bot:
            return True
        oid_i = int(ent_ord["id"])
        pid_i = int(ent_ord["product_id"])
        del_r = client.request("DELETE", "/v2/orders", body_obj={"id": oid_i, "product_id": pid_i})
        err_txt = _fmt_delta_err(del_r).lower()
        gone = any(k in err_txt for k in ("not_found", "already", "cancelled", "closed", "filled"))
        if del_r.get("success") or gone:
            self.store.log(
                "DELTA_PARTIAL_REMAINDER_CANCELLED",
                f"{delta_sym} cancelled unfilled remainder oid={oid_i} ({ent_ord.get('unfilled_size')}/{ent_ord.get('size')} unfilled; {reason})",
                level="WARN", sym=sym,
            )
            return True
        self._log_throttled(
            f"DELTA_PARTIAL_EXP_ERR:{delta_sym}", 60, "DELTA_PARTIAL_CANCEL_ERR",
            f"{delta_sym} cancel remainder oid={oid_i} failed: {_fmt_delta_err(del_r)}",
            level="ERROR", sym=sym,
        )
        return False

    def sync_live_delta_trails(
        self,
        *,
        client_override: Any = None,
        prod_map_override: dict[str, dict[str, Any]] | None = None,
        round_fn: Any = None,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        """Reconcile open LIVE DELTA trades and enforce statistical CHAND_3.25ATR (+0.35R floor) ratchets on-exchange."""
        now_i = int(time.time() if now_ts is None else now_ts)
        open_delta = self.store.get_open_live_trades(venue="DELTA")
        out: dict[str, Any] = {"ok": False, "managed": len(open_delta), "trailed": 0, "closed": 0, "sl_missing": [], "unmanaged": []}
        if not open_delta and not bool(self.store.get_kv("delta_exec_enabled", False)) and client_override is None:
            return out
        try:
            if client_override is not None:
                client = client_override
                rfn = round_fn
                if rfn is None:
                    def rfn(px: float, tick: float) -> str:
                        dec = _step_decimals(tick)
                        return f"{round(round(px / tick) * tick, dec):.{dec}f}"
            else:
                from liquidation_terminal.engine import delta_z2_executor as dz2
                d_mod = dz2.load_delta_pa_helpers()
                cfg = d_mod.load_env_config()
                if not cfg.get("DELTA_API_KEY") or not cfg.get("DELTA_API_SECRET"):
                    self._log_throttled("DELTA_TRAIL_NOKEY", 600, "DELTA_TRAIL_SKIP", "Missing Delta API keys for live trail sync")
                    return out
                client = d_mod.DeltaClient(cfg["DELTA_API_KEY"], cfg["DELTA_API_SECRET"])
                rfn = round_fn or d_mod.round_to_tick

            pos_r = client.request("GET", "/v2/positions/margined")
            ord_ok, orders, ord_err = _fetch_all_delta_open_orders(client)
            if not pos_r.get("success") or not ord_ok:
                err_msg = _fmt_delta_err(pos_r) if not pos_r.get("success") else ord_err
                if "ip_not_whitelisted_for_api_key" in err_msg:
                    self._log_throttled("DELTA_IP_ROT", 300, "DELTA_IP_CHANGED", f"Delta API IP mismatch detected — update whitelist! ({err_msg[:140]})", level="ERROR")
                self._log_throttled("DELTA_TRAIL_READERR", 120, "DELTA_TRAIL_ERR", f"Position/order readback failed ({err_msg}); live trail skipped", level="ERROR")
                with self._lock:
                    self._trail_status.update({"delta_ok": False, "delta_last_sync_ts": now_i, "delta_last_err": err_msg})
                return out
            # Proactive low-free-margin alert (real-exchange check, throttled 15m)
            if client_override is None:
                wb_a = client.request("GET", "/v2/wallet/balances")
                if wb_a.get("success"):
                    avail_u = next((float(x.get("available_balance") or 0.0) for x in (wb_a.get("result") or []) if x.get("asset_symbol") == "USD"), 0.0)
                    with self._lock:
                        self._trail_status["delta_avail_usd"] = round(avail_u, 4)
                    if avail_u < DELTA_LOW_MARGIN_ALERT_USD:
                        self._log_throttled("DELTA_LOW_MGN", 900, "DELTA_LOW_MARGIN", f"Delta free margin low: avail=${avail_u:.2f} (< ${DELTA_LOW_MARGIN_ALERT_USD:.2f}) — new signals will be margin-vetoed!", level="WARN")

            prods = prod_map_override if prod_map_override is not None else self._load_delta_products_cached(client, now_ts=now_i)
            pos_by_sym = {
                str(p.get("product_symbol")): p
                for p in (pos_r.get("result") or [])
                if p.get("product_symbol") and abs(float(p.get("size") or 0.0)) > 0.0
            }
            entry_by_sym = {
                str(o.get("product_symbol")): o
                for o in orders
                if o.get("product_symbol")
                and not bool(o.get("reduce_only", False))
                and str(o.get("state") or "").lower() == "open"
            }

            managed_dsyms: set[str] = set()
            trig_seen: set[str] = set()
            liq_risk: list[str] = []
            for r in open_delta:
                tid = int(r["id"])
                sym = str(r["sym"]).upper()
                meta = self._meta_by_sym.get(sym) or {}
                d_val = meta["delta_sym"] if "delta_sym" in meta else (f"{sym}USD" if sym not in ("XAU", "XAG") else ("XAUTUSD" if sym == "XAU" else "SILVERUSD"))
                if not d_val:
                    continue
                delta_sym = str(d_val)
                managed_dsyms.add(delta_sym)
                side = str(r["side"]).lower()
                is_s = side == "short"
                sgn = -1.0 if is_s else 1.0
                close_side = "buy" if is_s else "sell"
                ent = float(r["entry_px"])
                sl_orig = float(r["sl_orig"])
                sl_cur = float(r["sl_cur"])
                risk = abs(ent - sl_orig)
                risk_usd = float(r["risk_usd"])
                pos = pos_by_sym.get(delta_sym)

                if pos is not None:
                    mark = float(pos.get("mark_price") or 0.0)
                    if mark <= 0.0 or risk <= 1e-12:
                        continue
                    vpid = f"{pos.get('product_id')}:{delta_sym}"
                    cur_r = ((mark - ent) * sgn) / risk
                    upnl_raw = pos.get("unrealized_pnl")
                    cur_usd = float(upnl_raw) if upnl_raw not in (None, "") else (cur_r * risk_usd)
                    sl_ord = _pick_delta_bracket_order(orders, delta_sym, stop_order_type="stop_loss_order", close_side=close_side)
                    tp_ord = _pick_delta_bracket_order(orders, delta_sym, stop_order_type="take_profit_order", close_side=close_side)
                    tp_oid = str(tp_ord["id"]) if tp_ord else r.get("tp_order_id")

                    if sl_ord is None:
                        _, max_r, _, _ = compute_step4r_trail(
                            side=side, entry_px=ent, sl_orig=sl_orig, sl_cur=sl_cur,
                            fav_px=mark, max_r_seen=float(r["max_r"]), cur_px=mark,
                        )
                        out["sl_missing"].append(delta_sym)
                        self._log_throttled(f"DELTA_NO_SL:{delta_sym}", 300, "DELTA_SL_MISSING", f"{delta_sym} open position has NO resting stop_loss_order!", level="WARN", sym=sym)
                        self.store.update_live_trade_state(
                            tid, max_r=round(max_r, 4), realized_r=round(cur_r, 4), realized_usd=round(cur_usd, 2),
                            venue_pos_id=vpid, tp_order_id=tp_oid, trail_phase="SL_MISSING", last_sync_ts=now_i,
                        )
                        continue

                    ex_sl = float(sl_ord["stop_price"])
                    liq_px = float(pos.get("liquidation_price") or 0.0)
                    if liq_px > 0.0 and ((is_s and liq_px <= ex_sl) or ((not is_s) and liq_px >= ex_sl)):
                        liq_risk.append(delta_sym)
                        self._log_throttled(
                            f"DELTA_LIQ_RISK:{delta_sym}", 300, "DELTA_LIQ_BEFORE_SL",
                            f"{delta_sym} DANGER: liquidation_price={liq_px:.6g} is closer than SL={ex_sl:.6g}! Add margin or reduce size!",
                            level="ERROR", sym=sym,
                        )
                    trig_m = str(sl_ord.get("stop_trigger_method") or "mark_price").lower()
                    if trig_m and trig_m != "mark_price":
                        trig_seen.add(trig_m)
                        self._log_throttled(
                            f"DELTA_TRIG_WARN:{delta_sym}", 300, "DELTA_SL_TRIGGER_WARN",
                            f"{delta_sym} SL order {sl_ord['id']} uses trigger={trig_m} (expected mark_price)!", level="WARN", sym=sym,
                        )
                    else:
                        trig_seen.add("mark_price")
                    eff_sl = min(sl_cur, ex_sl) if is_s else max(sl_cur, ex_sl)
                    # Sync exact exchange fill entry price when transitioning out of LIMIT_OPEN
                    fill_ent = float(pos.get("entry_price") or 0.0)
                    extra_ent: dict[str, Any] = {}
                    if str(r.get("trail_phase") or "") == "LIMIT_OPEN" and fill_ent > 0.0 and abs(fill_ent - ent) / max(ent, 1e-9) > 1e-5:
                        extra_ent["entry_px"] = fill_ent
                        ent = fill_ent
                        risk = abs(ent - sl_orig) or risk
                        self.store.log("DELTA_FILL_SYNC", f"{delta_sym} limit filled @ {fill_ent:.6g} (db synced)", sym=sym)
                    live_atr = self._latest_closed_atr(sym)
                    with self._lock:
                        cg_px = float((self.asset_rows.get(sym) or {}).get("closed_price") or 0.0)
                    if live_atr and live_atr > 0.0 and cg_px > 0.0 and (abs(mark - cg_px) / cg_px) > 0.005:
                        live_atr = live_atr * (mark / cg_px)
                    new_sl, max_r, phase, improved = compute_chand_trail(
                        side=side, entry_px=ent, sl_orig=sl_orig, sl_cur=eff_sl,
                        fav_px=mark, atr=live_atr, max_r_seen=float(r["max_r"]), cur_px=mark,
                    )
                    final_sl = ex_sl
                    final_phase = str(r.get("trail_phase") or "INITIAL")
                    if final_phase in ("LIMIT_OPEN", "SL_MISSING"):
                        final_phase = "INITIAL"
                    # Reflect already-locked tighter SL if present on exchange
                    if (is_s and ex_sl < sl_orig - 1e-12) or ((not is_s) and ex_sl > sl_orig + 1e-12):
                        locked_now = ((ex_sl - ent) * sgn) / risk
                        if locked_now >= 0.05:
                            final_phase = f"LOCK_{locked_now:.2f}R"

                    if improved:
                        tick = float((prods.get(delta_sym) or {}).get("tick_size") or 0.0001)
                        sl_str = str(rfn(new_sl, tick))
                        cand_px = float(sl_str)
                        strictly_tighter = (cand_px < ex_sl - 1e-12) if is_s else (cand_px > ex_sl + 1e-12)
                        safe_buf = (cand_px > mark * 1.0005) if is_s else (cand_px < mark * 0.9995)
                        if strictly_tighter and safe_buf:
                            resp = client.request(
                                "PUT", "/v2/orders",
                                body_obj={"id": int(sl_ord["id"]), "product_id": int(sl_ord["product_id"]), "stop_price": sl_str},
                            )
                            if resp.get("success"):
                                final_sl = cand_px
                                final_phase = phase
                                out["trailed"] += 1
                                self.store.log(
                                    "DELTA_SL_TRAIL",
                                    f"{delta_sym} SL {ex_sl:.6g} -> {sl_str} ({phase}, mark={mark:.6g}, maxR={max_r:.2f})",
                                    sym=sym,
                                )
                            else:
                                self._log_throttled(
                                    f"DELTA_TRAIL_ERR:{delta_sym}", 60, "DELTA_SL_TRAIL_ERR",
                                    f"{delta_sym} PUT /v2/orders failed: {str(resp)[:200]}", level="ERROR", sym=sym,
                                )

                    self.store.update_live_trade_state(
                        tid, sl_cur=final_sl, max_r=round(max_r, 4),
                        realized_r=round(cur_r, 4), realized_usd=round(cur_usd, 2),
                        venue_pos_id=vpid, sl_order_id=str(sl_ord["id"]), tp_order_id=tp_oid,
                        trail_phase=final_phase, last_sync_ts=now_i, **extra_ent,
                    )
                    ent_ord = entry_by_sym.get(delta_sym)
                    if ent_ord is not None:
                        sl_tight = (final_sl < sl_orig - 1e-12) if is_s else (final_sl > sl_orig + 1e-12)
                        if (now_i - int(r["opened_ts"])) >= DELTA_LIMIT_EXPIRE_SEC or sl_tight:
                            self._cancel_partial_entry_remainder(
                                client, ent_ord, delta_sym, sym, r,
                                reason=f"open pos age={now_i - int(r['opened_ts'])}s sl_tight={sl_tight}",
                            )
                    continue

                ent_ord = entry_by_sym.get(delta_sym)
                if ent_ord is not None:
                    age_s = now_i - int(r["opened_ts"])
                    ord_sz = float(ent_ord.get("size") or 0.0)
                    unf_sz = float(ent_ord.get("unfilled_size") if ent_ord.get("unfilled_size") is not None else ord_sz)
                    fully_unfilled = (ord_sz > 0.0 and abs(unf_sz - ord_sz) <= 1e-9)
                    partially_filled = (ord_sz > 0.0 and unf_sz < ord_sz - 1e-9)
                    ent_oid_i = int(ent_ord["id"])
                    ent_pid_i = int(ent_ord["product_id"])
                    # 0. Partial fill already closed while unfilled remainder still sits on book: cancel remainder and reconcile close
                    if partially_filled:
                        if not self._cancel_partial_entry_remainder(
                            client, ent_ord, delta_sym, sym, r, reason="pos closed -> reconciling fill",
                        ):
                            continue
                    # 1. Cancel & unlock stale resting limits after 30m (1 full bar) with zero partial fill
                    elif fully_unfilled and age_s >= DELTA_LIMIT_EXPIRE_SEC:
                        del_r = client.request("DELETE", "/v2/orders", body_obj={"id": ent_oid_i, "product_id": ent_pid_i})
                        if del_r.get("success"):
                            self.store.close_trade(
                                tid, exit_px=None, exit_reason="LIMIT_EXPIRED",
                                realized_r=0.0, realized_usd=0.0, trail_phase="LIMIT_EXPIRED", closed_ts=now_i,
                            )
                            self.store.log("DELTA_LIMIT_EXPIRED", f"{delta_sym} unfilled limit oid={ent_oid_i} cancelled after {age_s}s", level="WARN", sym=sym)
                            out["closed"] += 1
                            continue
                        self._log_throttled(
                            f"DELTA_EXP_ERR:{delta_sym}", 60, "DELTA_LIMIT_EXPIRE_ERR",
                            f"{delta_sym} cancel oid={ent_oid_i} failed: {_fmt_delta_err(del_r)}", level="ERROR", sym=sym,
                        )
                    # 2. Tight non-chasing L1 auto-repeg inside first 180s if resting post_only drifted >=2 ticks & <=0.35R
                    elif fully_unfilled and 0 <= age_s < DELTA_LIMIT_REPEG_SEC and risk > 1e-12 and hasattr(client, "get_public"):
                        bb, ba = _fetch_delta_l1_quotes(client, delta_sym)
                        tick = float((prods.get(delta_sym) or {}).get("tick_size") or 0.0)
                        cur_lim = float(ent_ord.get("limit_price") or ent)
                        target_px = float(ba or 0.0) if is_s else float(bb or 0.0)
                        if bb and ba and target_px > 0.0 and tick > 0.0 and abs(target_px - cur_lim) >= 2.0 * tick and abs(target_px - ent) <= DELTA_LIMIT_REPEG_MAX_R * risk:
                            new_lim_str = str(rfn(target_px, tick))
                            if is_s and float(new_lim_str) <= float(bb):
                                new_lim_str = str(rfn(float(bb) + tick, tick))
                            elif (not is_s) and float(new_lim_str) >= float(ba):
                                new_lim_str = str(rfn(float(ba) - tick, tick))
                            new_ent = float(new_lim_str)
                            tp_r_cur = (((float(r["tp_px"]) - ent) * sgn) / risk) if risk > 1e-12 else 6.0
                            if not (1.0 <= tp_r_cur <= 20.0):
                                tp_r_cur = 6.0
                            new_sl_str = str(rfn(new_ent - sgn * risk, tick))
                            new_tp_str = str(rfn(new_ent + sgn * tp_r_cur * risk, tick))
                            del_r = client.request("DELETE", "/v2/orders", body_obj={"id": ent_oid_i, "product_id": ent_pid_i})
                            if del_r.get("success"):
                                rep_body = {
                                    "product_id": ent_pid_i,
                                    "product_symbol": delta_sym,
                                    "size": int(round(ord_sz)),
                                    "side": "sell" if is_s else "buy",
                                    "order_type": "limit_order",
                                    "limit_price": new_lim_str,
                                    "post_only": True,
                                    "time_in_force": "gtc",
                                    "bracket_stop_loss_price": new_sl_str,
                                    "bracket_take_profit_price": new_tp_str,
                                    "bracket_stop_trigger_method": "mark_price",
                                    "client_order_id": f"z2d_{sym}_{tid}_r{age_s}",
                                }
                                rep_r = client.request("POST", "/v2/orders", body_obj=rep_body)
                                if (not rep_r.get("success")) and "immediate_execution_post_only" in str(rep_r.get("error") or ""):
                                    bb2, ba2 = _fetch_delta_l1_quotes(client, delta_sym)
                                    t2 = (float(ba2) + tick) if (is_s and ba2) else ((float(bb2) - tick) if ((not is_s) and bb2) else (new_ent + (-sgn * tick)))
                                    new_lim_str = str(rfn(t2, tick))
                                    new_ent = float(new_lim_str)
                                    new_sl_str = str(rfn(new_ent - sgn * risk, tick))
                                    new_tp_str = str(rfn(new_ent + sgn * tp_r_cur * risk, tick))
                                    rep_body.update({
                                        "limit_price": new_lim_str,
                                        "bracket_stop_loss_price": new_sl_str,
                                        "bracket_take_profit_price": new_tp_str,
                                        "client_order_id": f"z2d_{sym}_{tid}_r{age_s}p",
                                    })
                                    rep_r = client.request("POST", "/v2/orders", body_obj=rep_body)
                                if rep_r.get("success"):
                                    new_oid = str((rep_r.get("result") or {}).get("id") or "")
                                    self.store.update_live_trade_state(
                                        tid, entry_px=new_ent, sl_orig=float(new_sl_str), sl_cur=float(new_sl_str),
                                        tp_px=float(new_tp_str), sl_order_id=new_oid,
                                        realized_r=0.0, realized_usd=0.0, trail_phase="LIMIT_OPEN", last_sync_ts=now_i,
                                    )
                                    self.store.log("DELTA_LIMIT_REPEG", f"{delta_sym} oid={ent_oid_i}->{new_oid} lim {cur_lim:.6g}->{new_lim_str} SL={new_sl_str} TP={new_tp_str} (age={age_s}s)", sym=sym)
                                    continue
                                self.store.close_trade(
                                    tid, exit_px=None, exit_reason="REPEG_ABORTED",
                                    realized_r=0.0, realized_usd=0.0, trail_phase="REPEG_ABORTED", closed_ts=now_i,
                                )
                                self.store.log("DELTA_REPEG_ERR", f"{delta_sym} cancelled {ent_oid_i} but repost failed: {_fmt_delta_err(rep_r)}", level="ERROR", sym=sym)
                                out["closed"] += 1
                                continue
                    if not partially_filled:
                        self.store.update_live_trade_state(
                            tid, realized_r=0.0, realized_usd=0.0,
                            sl_order_id=str(ent_ord["id"]), trail_phase="LIMIT_OPEN", last_sync_ts=now_i,
                        )
                        continue

                # Grace window for newly placed orders propagating to Delta API
                if (now_i - int(r["opened_ts"])) >= 60:
                    pid_tok = str(r.get("venue_pos_id") or "").split(":", 1)[0]
                    pid_arg = int(pid_tok) if pid_tok.isdigit() else None
                    fill_px, close_rsn, net_pnl = _lookup_delta_close_fill(client, delta_sym, int(r["opened_ts"]), product_id=pid_arg)
                    if net_pnl is None:
                        prev_phase = str(r.get("trail_phase") or "")
                        if prev_phase != "PENDING_RECONCILE":
                            self.store.update_live_trade_state(
                                tid, trail_phase="PENDING_RECONCILE", last_sync_ts=now_i,
                            )
                            self.store.log("DELTA_CLOSE_PENDING_RECONCILE", f"{delta_sym} missing close fill/PnL; holding PENDING_RECONCILE up to 600s (no stale mark booked)", level="WARN", sym=sym)
                            continue
                        if (now_i - int(r.get("last_sync_ts") or now_i)) < 600:
                            continue
                        self.store.close_trade(
                            tid, exit_px=fill_px, exit_reason="CLOSED_ON_VENUE_UNRECONCILED",
                            realized_r=0.0, realized_usd=0.0,
                            trail_phase="CLOSED_UNRECONCILED", closed_ts=now_i,
                        )
                        out["closed"] += 1
                        self.store.log("DELTA_POS_CLOSED_UNRECONCILED", f"{delta_sym} closed without matched fill/PnL after 600s (stored R=0.00, $=0.00 — needs manual fill backfill)", level="ERROR", sym=sym)
                        continue
                    real_usd = float(net_pnl)
                    real_r = (real_usd / risk_usd) if risk_usd > 1e-9 else 0.0
                    if close_rsn == "SL_HIT" and real_r > 0.05:
                        close_rsn = "TRAIL_LOCK"
                    self.store.close_trade(
                        tid, exit_px=fill_px, exit_reason=close_rsn,
                        realized_r=real_r, realized_usd=real_usd,
                        trail_phase="CLOSED", closed_ts=now_i,
                    )
                    out["closed"] += 1
                    self.store.log("DELTA_POS_CLOSED", f"{delta_sym} closed ({close_rsn}, px={fill_px}, R={real_r:+.2f}, ${real_usd:+.3f})", sym=sym)

            unmanaged = sorted(s for s in pos_by_sym if s not in managed_dsyms)
            out["unmanaged"] = unmanaged
            if unmanaged:
                self._log_throttled(
                    "DELTA_UNMANAGED:" + ",".join(unmanaged), 900, "DELTA_UNMANAGED",
                    f"Live Delta positions outside :3058 DB (not auto-modified): {', '.join(unmanaged)}", level="INFO",
                )
            out["ok"] = True
            with self._lock:
                self._trail_status.update({
                    "delta_last_sync_ts": now_i,
                    "delta_ok": True,
                    "delta_last_err": "",
                    "delta_managed": out["managed"],
                    "delta_trailed": self._trail_status.get("delta_trailed", 0) + out["trailed"],
                    "delta_sl_missing": out["sl_missing"],
                    "delta_unmanaged": unmanaged,
                    "delta_liq_risk": liq_risk,
                    "delta_trigger_method": ",".join(sorted(trig_seen)) if trig_seen else "mark_price",
                })
        except Exception as exc:
            self._log_throttled("DELTA_TRAIL_EXC", 120, "DELTA_TRAIL_EXC", f"Delta trail sync error: {exc}", level="ERROR")
            with self._lock:
                self._trail_status.update({"delta_ok": False, "delta_last_sync_ts": now_i})
        return out

    def monitor_mt5_logical_stops(self, *, mt5_override: Any = None, now_ts: int | None = None) -> list[dict[str, Any]]:
        """Spread-immune Bid-SL watcher: closes MT5_GUI SHORT only on Bid>=logical_sl, LONG only on verified Bid<=logical_sl."""
        now_i = int(time.time() if now_ts is None else now_ts)
        open_mt5 = self.store.get_open_live_trades(venue="MT5_GUI")
        if not open_mt5:
            with self._lock:
                self._trail_status.update({"mt5_bidsl_active": False, "mt5_bidsl_last_ts": now_i})
            return []
        closed_events: list[dict[str, Any]] = []
        try:
            with self._mt5_lock:
                if mt5_override is not None:
                    mt5 = mt5_override
                else:
                    import MetaTrader5 as mt5  # type: ignore
                if not mt5.initialize():
                    with self._lock:
                        self._trail_status.update({"mt5_bidsl_active": False, "mt5_bidsl_last_ts": now_i})
                    return []
                ti = mt5.terminal_info()
                trade_allowed = bool(getattr(ti, "trade_allowed", False)) if ti is not None else False
                poss = list(mt5.positions_get() or [])
                pos_by_tk = {int(p.ticket): p for p in poss}
                done_rcs = (10008, 10009)
                self._closing_tickets = {k: v for k, v in self._closing_tickets.items() if (now_i - v) < 15}

                for r in open_mt5:
                    tid = int(r["id"])
                    sym = str(r["sym"]).upper()
                    meta = self._meta_by_sym.get(sym) or {}
                    mt5_sym = str(meta.get("mt5_sym") or sym)
                    side = str(r["side"]).lower()
                    is_s = side == "short"
                    sgn = -1.0 if is_s else 1.0
                    logical_sl = float(r["sl_cur"])
                    ent = float(r["entry_px"])
                    risk = abs(ent - float(r["sl_orig"]))
                    risk_usd = float(r["risk_usd"])
                    vpid_raw = str(r.get("venue_pos_id") or "")
                    pos = pos_by_tk.get(int(vpid_raw)) if vpid_raw.isdigit() else None
                    if pos is None:
                        pos = next(
                            (p for p in poss if str(getattr(p, "symbol", "")) == mt5_sym and str(getattr(p, "comment", "") or "") == "CG3058_Z2"),
                            None,
                        )
                    if pos is None or logical_sl <= 0.0:
                        continue
                    tk_i = int(pos.ticket)
                    if tk_i in self._closing_tickets:
                        continue
                    tk_q = mt5.symbol_info_tick(pos.symbol)
                    inf = mt5.symbol_info(pos.symbol)
                    if tk_q is None:
                        continue
                    bid = float(getattr(tk_q, "bid", 0.0) or 0.0)
                    ask = float(getattr(tk_q, "ask", 0.0) or 0.0)
                    if bid <= 0.0 or ask <= 0.0 or ask < bid:
                        continue
                    digits = int(getattr(inf, "digits", 5) or 5) if inf is not None else 5
                    point = float(getattr(inf, "point", 0.0) or (10.0 ** -digits)) if inf is not None else (10.0 ** -digits)
                    entry_sp = float(r.get("entry_spread") or 0.0)
                    entry_sp_bps = float(r.get("entry_sp_bps") or 0.0)
                    norm_ceil = max(25.0, entry_sp_bps * 1.5)

                    hit = evaluate_bid_touch(is_s, bid, ask, logical_sl, norm_ceil, entry_sp)
                    trig_src = "LIVE_TICK"
                    trig_bid, trig_ask = bid, ask
                    live_msc = int(getattr(tk_q, "time_msc", 0) or 0) or (int(getattr(tk_q, "time", 0) or 0) * 1000)
                    armed_msc = max(
                        int(getattr(pos, "time_msc", 0) or 0),
                        int(r.get("sl_armed_tick_msc") or 0),
                        int(self._last_tick_msc.get(tk_i, 0) or 0),
                    )
                    if (not hit) and armed_msc > 0 and hasattr(mt5, "copy_ticks_from"):
                        try:
                            since_sec = max(0, (armed_msc // 1000) - 1)
                            flags_t = int(getattr(mt5, "COPY_TICKS_ALL", 0) or getattr(mt5, "COPY_TICKS_INFO", 1))
                            raw_ticks = mt5.copy_ticks_from(str(pos.symbol), since_sec, 512, flags_t)
                        except Exception:
                            raw_ticks = None
                        if raw_ticks is not None:
                            max_seen = armed_msc
                            for trw in raw_ticks:
                                try:
                                    t_msc = int(trw["time_msc"] if isinstance(trw, dict) else getattr(trw, "time_msc", trw[5]))
                                    t_bid = float(trw["bid"] if isinstance(trw, dict) else getattr(trw, "bid", trw[1]))
                                    t_ask = float(trw["ask"] if isinstance(trw, dict) else getattr(trw, "ask", trw[2]))
                                except Exception:
                                    continue
                                if t_msc <= armed_msc:
                                    continue
                                max_seen = max(max_seen, t_msc)
                                if evaluate_bid_touch(is_s, t_bid, t_ask, logical_sl, norm_ceil, entry_sp):
                                    hit = True
                                    trig_src = "INTRABAR_TICK"
                                    trig_bid, trig_ask = t_bid, t_ask
                                    break
                            self._last_tick_msc[tk_i] = max(self._last_tick_msc.get(tk_i, 0), max_seen)
                    if live_msc > 0:
                        self._last_tick_msc[tk_i] = max(self._last_tick_msc.get(tk_i, 0), live_msc)

                    if not hit:
                        continue
                    if not trade_allowed:
                        self._log_throttled(
                            f"MT5_BIDSL_OFF:{tk_i}", 60, "MT5_LOGICAL_SL_BLOCKED_ALGO_OFF",
                            f"{pos.symbol} tk={tk_i} Bid={trig_bid} hit logicalSL={logical_sl}, but AutoTrading is OFF!",
                            level="ERROR", sym=sym,
                        )
                        continue
                    close_ot = int(getattr(mt5, "ORDER_TYPE_BUY", 0) if is_s else getattr(mt5, "ORDER_TYPE_SELL", 1))
                    close_px = ask if is_s else bid
                    dev_pts = min(2500, max(50, int(round(4.0 * max(ask - bid, 0.0) / max(point, 1e-9)))))
                    ai_b = mt5.account_info() if hasattr(mt5, "account_info") else None
                    trade_expert_b = bool(getattr(ai_b, "trade_expert", True)) if ai_b is not None else True
                    login_b = int(getattr(ai_b, "login", 0) or 0) or None if ai_b is not None else None
                    use_gui_close = (mt5_override is None and not trade_expert_b)
                    if use_gui_close:
                        from liquidation_terminal.engine.mt5_gui_executor import close_position_via_gui
                        res = close_position_via_gui(
                            ticket=tk_i, symbol=str(pos.symbol),
                            expected_login=login_b, mt5_mod=mt5,
                        )
                    else:
                        res = mt5.order_send({
                            "action": int(getattr(mt5, "TRADE_ACTION_DEAL", 1)),
                            "position": tk_i,
                            "symbol": str(pos.symbol),
                            "volume": float(pos.volume),
                            "type": close_ot,
                            "price": float(close_px),
                            "deviation": dev_pts,
                            "magic": 42010,
                            "comment": "CG3058_Z2:logical_sl",
                            "type_time": int(getattr(mt5, "ORDER_TIME_GTC", 0)),
                            "type_filling": _pick_filling_mode(mt5, inf),
                        })
                    rc = int(getattr(res, "retcode", -1) or -1) if res is not None else -1
                    if rc in (10026, 10027) and mt5_override is None and not use_gui_close:
                        from liquidation_terminal.engine.mt5_gui_executor import close_position_via_gui
                        res = close_position_via_gui(
                            ticket=tk_i, symbol=str(pos.symbol),
                            expected_login=login_b, mt5_mod=mt5,
                        )
                        rc = int(getattr(res, "retcode", -1) or -1) if res is not None else -1
                    if rc in done_rcs:
                        self._closing_tickets[tk_i] = now_i
                        fill_exit = float(getattr(res, "price", 0.0) or close_px)
                        rr = ((fill_exit - ent) * sgn) / risk if risk > 1e-12 else 0.0
                        usd = rr * risk_usd
                        close_tag = f"LOGICAL_SL_BID_{trig_src}_PROVISIONAL"
                        if hasattr(mt5, "history_deals_get"):
                            deals = list(mt5.history_deals_get(position=tk_i) or [])
                            out_deals = [d for d in deals if int(getattr(d, "entry", -1)) == 1]
                            if out_deals:
                                fill_exit = float(getattr(out_deals[-1], "price", 0.0) or fill_exit)
                                usd = sum(
                                    float(getattr(d, "profit", 0.0) or 0.0)
                                    + float(getattr(d, "commission", 0.0) or 0.0)
                                    + float(getattr(d, "swap", 0.0) or 0.0)
                                    for d in deals if int(getattr(d, "entry", -1)) in (0, 1)
                                )
                                rr = (usd / risk_usd) if risk_usd > 1e-9 else (((fill_exit - ent) * sgn) / risk if risk > 1e-12 else 0.0)
                                close_tag = f"LOGICAL_SL_BID_{trig_src}"
                        mth = str(getattr(res, "method", "API") or "API")
                        self.store.close_trade(
                            tid, exit_px=fill_exit, exit_reason=close_tag,
                            realized_r=rr, realized_usd=usd, trail_phase="CLOSED", closed_ts=now_i,
                        )
                        self.store.log(
                            "MT5_BID_SL_CLOSE",
                            f"{pos.symbol} tk={tk_i} actual Bid={trig_bid} hit logicalSL={logical_sl} ({trig_src}, {mth}, sp={ask-bid:.{digits}f}, exit={fill_exit})",
                            sym=sym,
                        )
                        closed_events.append({"ticket": tk_i, "symbol": str(pos.symbol), "bid": trig_bid, "logical_sl": logical_sl, "src": trig_src, "rc": rc, "method": mth})
                    elif rc in (10026, 10027):
                        why_at = "SERVER_DISABLES_AT (broker blocks API close; close via MT5 GUI or server_sl)" if rc == 10026 else "CLIENT_DISABLES_AT (enable Algo Trading)"
                        with self._lock:
                            self._trail_status["mt5_api_close_blocked"] = f"rc={rc}: {why_at}"
                        self._log_throttled(
                            f"MT5_BIDSL_AT:{tk_i}", 120, "MT5_BID_SL_SERVER_BLOCKED",
                            f"{pos.symbol} tk={tk_i} Bid={trig_bid} hit logicalSL={logical_sl}, but {why_at} (srvSL={pos.sl})",
                            level="ERROR", sym=sym,
                        )
                    else:
                        self._log_throttled(
                            f"MT5_BIDSL_ERR:{tk_i}", 15, "MT5_BID_SL_ERR",
                            f"{pos.symbol} tk={tk_i} logical SL close failed rc={rc} ({getattr(res, 'comment', '')})", level="ERROR", sym=sym,
                        )
                with self._lock:
                    self._trail_status.update({
                        "mt5_bidsl_active": trade_allowed,
                        "mt5_bidsl_last_ts": now_i,
                        "mt5_bidsl_closes": self._trail_status.get("mt5_bidsl_closes", 0) + len(closed_events),
                    })
        except Exception as exc:
            self._log_throttled("MT5_BIDSL_EXC", 60, "MT5_BID_SL_EXC", f"Bid-SL monitor error: {exc}", level="ERROR")
        return closed_events

    def sync_live_mt5_trails(self, *, mt5_override: Any = None, now_ts: int | None = None) -> dict[str, Any]:
        """Reconcile open LIVE MT5_GUI trades and enforce CHAND_3.25ATR (+0.35R floor) logical Bid-SL + cushioned server SL."""
        now_i = int(time.time() if now_ts is None else now_ts)
        open_mt5 = self.store.get_open_live_trades(venue="MT5_GUI")
        out: dict[str, Any] = {"ok": False, "managed": len(open_mt5), "trailed": 0, "closed": 0, "trade_allowed": None}
        if not open_mt5 and not bool(self.store.get_kv("mt5_exec_enabled", False)) and mt5_override is None:
            return out
        try:
            with self._mt5_lock:
                if mt5_override is not None:
                    mt5 = mt5_override
                else:
                    import MetaTrader5 as mt5  # type: ignore
                if not mt5.initialize():
                    self._log_throttled("MT5_TRAIL_OFFLINE", 300, "MT5_TRAIL_SKIP", "MT5 terminal not initialized", level="WARN")
                    with self._lock:
                        self._trail_status.update({"mt5_ok": False, "mt5_last_sync_ts": now_i})
                    return out
                ti = mt5.terminal_info()
                trade_allowed = bool(getattr(ti, "trade_allowed", False)) if ti is not None else False
                out["trade_allowed"] = trade_allowed
                poss = list(mt5.positions_get() or [])
                ords = list(mt5.orders_get() or [])
                pos_by_tk = {int(p.ticket): p for p in poss}
                done_rcs = (10008, 10009)

                for r in open_mt5:
                    tid = int(r["id"])
                    sym = str(r["sym"]).upper()
                    meta = self._meta_by_sym.get(sym) or {}
                    mt5_sym = str(meta.get("mt5_sym") or sym)
                    side = str(r["side"]).lower()
                    is_s = side == "short"
                    sgn = -1.0 if is_s else 1.0
                    ent = float(r["entry_px"])
                    sl_orig = float(r["sl_orig"])
                    logical_sl = float(r["sl_cur"])
                    risk = abs(ent - sl_orig)
                    risk_usd = float(r["risk_usd"])
                    vpid_raw = str(r.get("venue_pos_id") or "")
                    pos = pos_by_tk.get(int(vpid_raw)) if vpid_raw.isdigit() else None
                    if pos is None:
                        pos = next(
                            (p for p in poss if str(getattr(p, "symbol", "")) == mt5_sym and str(getattr(p, "comment", "") or "") == "CG3058_Z2"),
                            None,
                        )

                    if pos is not None:
                        tk_i = int(pos.ticket)
                        inf = mt5.symbol_info(pos.symbol)
                        tk_q = mt5.symbol_info_tick(pos.symbol)
                        bid_px = float(getattr(tk_q, "bid", 0.0) or getattr(pos, "price_current", 0.0) or ent) if tk_q is not None else float(getattr(pos, "price_current", 0.0) or ent)
                        ask_px = float(getattr(tk_q, "ask", 0.0) or bid_px) if tk_q is not None else bid_px
                        live_sp = max(0.0, ask_px - bid_px)
                        if bid_px <= 0.0 or risk <= 1e-12:
                            continue
                        digits = int(getattr(inf, "digits", 5) or 5) if inf is not None else 5
                        point = float(getattr(inf, "point", 0.0) or (10.0 ** -digits)) if inf is not None else (10.0 ** -digits)
                        tick_sz = float(getattr(inf, "trade_tick_size", 0.0) or point) if inf is not None else point
                        stops_lvl = int(getattr(inf, "trade_stops_level", 0) or 0) if inf is not None else 0
                        min_dist = max(stops_lvl, 0) * point
                        # Chart-price (BID) drives R and CHAND_3.25ATR trail so spread never triggers false ratchets or exits
                        cur_r = ((bid_px - ent) * sgn) / risk
                        cur_usd = float(getattr(pos, "profit", cur_r * risk_usd) or 0.0)
                        srv_sl = float(getattr(pos, "sl", 0.0) or 0.0)
                        new_logical_sl, max_r, phase, improved = compute_chand_trail(
                            side=side, entry_px=ent, sl_orig=sl_orig, sl_cur=logical_sl,
                            fav_px=bid_px, atr=self._latest_closed_atr(sym), max_r_seen=float(r["max_r"]), cur_px=bid_px,
                        )
                        final_logical = logical_sl
                        final_srv = srv_sl if srv_sl > 0.0 else float(r.get("server_sl") or 0.0)
                        final_phase = str(r.get("trail_phase") or "INITIAL")
                        armed_msc = int(r.get("sl_armed_tick_msc") or 0)
                        if final_phase in ("LIMIT_OPEN", "ALGO_OFF"):
                            final_phase = "INITIAL"
                        need_srv_restore = (srv_sl <= 0.0)

                        if improved or need_srv_restore:
                            target_logical = round(new_logical_sl, digits) if improved else logical_sl
                            log_moved = (target_logical < logical_sl - 0.5 * tick_sz) if is_s else (target_logical > logical_sl + 0.5 * tick_sz)
                            eff_sp = max(live_sp, float(r.get("entry_spread") or 0.0))
                            srv_cand = compute_spread_safe_server_sl(side, target_logical, eff_sp, risk, digits, tick_sz)
                            # Keep server SL monotonic if already present and strictly tighter
                            if srv_sl > 0.0:
                                srv_cand = min(srv_cand, srv_sl) if is_s else max(srv_cand, srv_sl)
                            srv_moved = (srv_sl <= 0.0) or ((srv_cand < srv_sl - 0.5 * tick_sz) if is_s else (srv_cand > srv_sl + 0.5 * tick_sz))
                            # Prevent sub-tick rounding (e.g. 3660.805 -> 3660.81) from spamming redundant GUI Modify dialogs forever
                            if not srv_moved and not need_srv_restore:
                                if log_moved:
                                    final_logical = target_logical
                                    final_phase = phase
                                self.store.update_live_trade_state(
                                    tid, sl_cur=final_logical, server_sl=final_srv, max_r=round(max_r, 4),
                                    realized_r=round(cur_r, 4), realized_usd=round(cur_usd, 2),
                                    venue_pos_id=str(tk_i), trail_phase=final_phase,
                                    sl_armed_tick_msc=armed_msc, last_sync_ts=now_i,
                                )
                                continue
                            safe_srv = (srv_cand >= ask_px + min_dist + point) if is_s else (srv_cand <= bid_px - min_dist - point)
                            cand_msc = (int(getattr(tk_q, "time_msc", 0) or 0) or (int(getattr(tk_q, "time", 0) or 0) * 1000)) if tk_q is not None else 0
                            if safe_srv:
                                if not trade_allowed:
                                    final_phase = "ALGO_OFF"
                                    self._log_throttled(
                                        f"MT5_ALGO_OFF:{tk_i}", 300, "MT5_SL_TRAIL_BLOCKED_ALGO_OFF",
                                        f"{pos.symbol} tk={tk_i} needs logSL {logical_sl}->{target_logical} srvSL {srv_sl}->{srv_cand} ({phase}), AutoTrading OFF!",
                                        level="WARN", sym=sym,
                                    )
                                else:
                                    ai_t = mt5.account_info() if hasattr(mt5, "account_info") else None
                                    trade_expert_t = bool(getattr(ai_t, "trade_expert", True)) if ai_t is not None else True
                                    login_t = int(getattr(ai_t, "login", 0) or 0) or None if ai_t is not None else None
                                    use_gui_mod = (mt5_override is None and not trade_expert_t)
                                    tp_cur = float(getattr(pos, "tp", 0.0) or 0.0)
                                    if use_gui_mod:
                                        from liquidation_terminal.engine.mt5_gui_executor import modify_position_sltp_via_gui
                                        res = modify_position_sltp_via_gui(
                                            ticket=tk_i, symbol=str(pos.symbol), sl=float(srv_cand), tp=tp_cur,
                                            digits=digits, expected_login=login_t, mt5_mod=mt5,
                                        )
                                    else:
                                        req = {
                                            "action": int(getattr(mt5, "TRADE_ACTION_SLTP", 6)),
                                            "position": tk_i,
                                            "symbol": str(pos.symbol),
                                            "sl": float(srv_cand),
                                            "tp": tp_cur,
                                        }
                                        res = mt5.order_send(req)
                                    rc = int(getattr(res, "retcode", -1) or -1) if res is not None else -1
                                    if rc in (10026, 10027) and mt5_override is None and not use_gui_mod:
                                        from liquidation_terminal.engine.mt5_gui_executor import modify_position_sltp_via_gui
                                        res = modify_position_sltp_via_gui(
                                            ticket=tk_i, symbol=str(pos.symbol), sl=float(srv_cand), tp=tp_cur,
                                            digits=digits, expected_login=login_t, mt5_mod=mt5,
                                        )
                                        rc = int(getattr(res, "retcode", -1) or -1) if res is not None else -1
                                    if rc in done_rcs:
                                        rb = list(mt5.positions_get(ticket=tk_i) or [])
                                        rb_sl = float(getattr(rb[0], "sl", 0.0) or 0.0) if rb else float(srv_cand)
                                        confirmed = rb_sl > 0.0 and abs(rb_sl - srv_cand) <= max(2.0 * point, 1e-9)
                                        if confirmed or not rb:
                                            final_srv = rb_sl if confirmed else srv_cand
                                            mth_m = str(getattr(res, "method", "API") or "API")
                                            if improved:
                                                final_logical = target_logical
                                                final_phase = phase
                                                out["trailed"] += 1
                                                if cand_msc > 0:
                                                    armed_msc = cand_msc
                                                    self._last_tick_msc[tk_i] = max(self._last_tick_msc.get(tk_i, 0), cand_msc)
                                                self.store.log("MT5_SL_TRAIL", f"{pos.symbol} tk={tk_i} ({mth_m}) logSL {logical_sl}->{final_logical} srvSL {srv_sl}->{final_srv} ({phase}, bid={bid_px})", sym=sym)
                                            else:
                                                self.store.log("MT5_SRV_SL_RESTORED", f"{pos.symbol} tk={tk_i} ({mth_m}) restored cushioned srvSL={final_srv} (logSL={final_logical})", sym=sym)
                                    else:
                                        self._log_throttled(
                                            f"MT5_SLTP_ERR:{tk_i}", 60, "MT5_SL_TRAIL_ERR",
                                            f"{pos.symbol} tk={tk_i} SLTP modify rc={rc} ({getattr(res, 'comment', '')})", level="ERROR", sym=sym,
                                        )
                            elif improved:
                                # Still advance logical Bid-SL even if cushioned server stop sits inside stops_level right now
                                final_logical = target_logical
                                final_phase = phase
                                out["trailed"] += 1
                                if cand_msc > 0:
                                    armed_msc = cand_msc
                                    self._last_tick_msc[tk_i] = max(self._last_tick_msc.get(tk_i, 0), cand_msc)
                                self.store.log("MT5_LOGICAL_SL_TRAIL", f"{pos.symbol} tk={tk_i} logSL {logical_sl}->{final_logical} ({phase}, bid={bid_px}; srvSL unchanged={srv_sl})", sym=sym)

                        self.store.update_live_trade_state(
                            tid, sl_cur=final_logical, server_sl=final_srv, max_r=round(max_r, 4),
                            realized_r=round(cur_r, 4), realized_usd=round(cur_usd, 2),
                            venue_pos_id=str(tk_i), trail_phase=final_phase,
                            sl_armed_tick_msc=armed_msc, last_sync_ts=now_i,
                        )
                        continue

                    pend = next(
                        (o for o in ords if str(getattr(o, "symbol", "")) == mt5_sym and str(getattr(o, "comment", "") or "") == "CG3058_Z2"),
                        None,
                    )
                    if pend is not None:
                        self.store.update_live_trade_state(
                            tid, venue_pos_id=str(pend.ticket), realized_r=0.0, realized_usd=0.0,
                            trail_phase="LIMIT_OPEN", last_sync_ts=now_i,
                        )
                        continue

                    if (now_i - int(r["opened_ts"])) >= 60:
                        exit_px_d: float | None = None
                        realized_usd_d = 0.0
                        realized_r_d = 0.0
                        rsn = "CLOSED_ON_VENUE_UNRECONCILED"
                        out_deals: list[Any] = []
                        if vpid_raw.isdigit() and hasattr(mt5, "history_deals_get"):
                            deals = list(mt5.history_deals_get(position=int(vpid_raw)) or [])
                            out_deals = [d for d in deals if int(getattr(d, "entry", -1)) == 1]
                            if out_deals:
                                exit_px_d = float(getattr(out_deals[-1], "price", 0.0) or 0.0) or None
                                realized_usd_d = sum(
                                    float(getattr(d, "profit", 0.0) or 0.0)
                                    + float(getattr(d, "commission", 0.0) or 0.0)
                                    + float(getattr(d, "swap", 0.0) or 0.0)
                                    for d in deals if int(getattr(d, "entry", -1)) in (0, 1)
                                )
                                if risk_usd > 1e-9:
                                    realized_r_d = realized_usd_d / risk_usd
                                rsn = "MT5_DEAL_CLOSE"
                        if not out_deals:
                            prev_phase = str(r.get("trail_phase") or "")
                            if prev_phase != "PENDING_RECONCILE":
                                self.store.update_live_trade_state(
                                    tid, trail_phase="PENDING_RECONCILE", last_sync_ts=now_i,
                                )
                                self.store.log("MT5_CLOSE_PENDING_RECONCILE", f"{mt5_sym} tk={vpid_raw} missing exit deal; holding PENDING_RECONCILE up to 600s", level="WARN", sym=sym)
                                continue
                            if (now_i - int(r.get("last_sync_ts") or now_i)) < 600:
                                continue
                        self.store.close_trade(
                            tid, exit_px=exit_px_d, exit_reason=rsn,
                            realized_r=realized_r_d, realized_usd=realized_usd_d,
                            trail_phase="CLOSED" if out_deals else "CLOSED_UNRECONCILED", closed_ts=now_i,
                        )
                        out["closed"] += 1
                        self.store.log("MT5_POS_CLOSED", f"{mt5_sym} tk={vpid_raw} closed ({rsn}, R={realized_r_d:.2f}, ${realized_usd_d:+.2f})", sym=sym)

                out["ok"] = True
                with self._lock:
                    self._trail_status.update({
                        "mt5_last_sync_ts": now_i,
                        "mt5_ok": True,
                        "mt5_trade_allowed": trade_allowed,
                        "mt5_managed": out["managed"],
                        "mt5_trailed": self._trail_status.get("mt5_trailed", 0) + out["trailed"],
                    })
        except Exception as exc:
            self._log_throttled("MT5_TRAIL_EXC", 120, "MT5_TRAIL_EXC", f"MT5 trail sync error: {exc}", level="ERROR")
            with self._lock:
                self._trail_status.update({"mt5_ok": False, "mt5_last_sync_ts": now_i})
        return out

    def run_one_cycle(self) -> None:
        t0 = time.time()
        prices: dict[str, dict[str, float]] = {}
        err_cnt = 0
        poll_err_syms: list[str] = []
        poll_err_sample = ""
        batch_results: list[tuple[dict[str, Any], dict[str, Any]]] = []
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = {ex.submit(self._refresh_asset_live, meta): meta for meta in self.assets}
            for fut in as_completed(futs):
                if self._stop.is_set():
                    return
                meta = futs[fut]
                try:
                    ev = fut.result()
                    with self._lock:
                        self.asset_rows[meta["sym"]] = ev
                    if ev.get("price"):
                        prices[meta["sym"]] = {
                            "high": ev["high"], "low": ev["low"], "close": ev["price"],
                            "atr": ev.get("atr"), "atr_h4": ev.get("h4_atr"),
                        }
                    self._record_bar_snapshot(ev)
                    batch_results.append((ev, meta))
                except Exception as exc:
                    err_cnt += 1
                    poll_err_syms.append(meta["sym"])
                    if not poll_err_sample:
                        poll_err_sample = (str(exc).strip() or type(exc).__name__)[:160]
        # Deterministic cohort ranking (strongest Z*VolZ setups get limited Delta/MT5 margin FIRST — never random as_completed order!)
        batch_results.sort(
            key=lambda pair: (1 if pair[0].get("confirmed") else 0, *signal_rank_score(pair[0].get("confirmed") or {}, pair[0])),
            reverse=True,
        )
        for ev, meta in batch_results:
            self._maybe_dispatch_signal(ev, meta)
            self._maybe_dispatch_ct_long(ev, meta)
            self._maybe_dispatch_fund_z(ev, meta)
            self._maybe_dispatch_h4_bidir(ev, meta)
            self._maybe_dispatch_perpdisc(ev, meta)
        if err_cnt > 0:
            sym_list = ",".join(sorted(poll_err_syms)[:8]) + ("..." if err_cnt > 8 else "")
            self._log_throttled(
                "POLL_ERR_BATCH", 30, "POLL_ERR",
                f"{err_cnt}/{len(self.assets)} assets failed ({sym_list}): {poll_err_sample}",
                level="WARN",
            )
        if prices:
            self.store.update_open_trades_step3(prices)
        now_sync = int(time.time())
        self._flush_pending_retries(now_ts=now_sync)
        if (now_sync - self._last_delta_sync_ts) >= 20:
            self._last_delta_sync_ts = now_sync
            self.sync_live_delta_trails(now_ts=now_sync)
        if (now_sync - self._last_mt5_sync_ts) >= 20:
            self._last_mt5_sync_ts = now_sync
            self.sync_live_mt5_trails(now_ts=now_sync)
        with self._lock:
            self.cycle_count += 1
            self.last_cycle_ms = int((time.time() - t0) * 1000)
            self.last_poll_err_count = err_cnt
            self.last_cycle_utc = datetime.now(timezone.utc).isoformat()
            if self.cycle_count % 20 == 0:
                self.store.prune_old_events(keep=5000)

    def start(self, interval_sec: float = 20.0) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.store.log("BOOT", f":3058 started monitoring {len(self.assets)} real CoinGlass assets (TX+VJ+L3 tri-layout, delta_exec={self.store.get_kv('delta_exec_enabled')}, mt5_exec={self.store.get_kv('mt5_exec_enabled')})")
        def _loop() -> None:
            while not self._stop.is_set():
                self.run_one_cycle()
                self._stop.wait(interval_sec)
        def _bidsl_loop() -> None:
            while not self._stop.is_set():
                self.monitor_mt5_logical_stops()
                self._stop.wait(1.0)
        self._thread = threading.Thread(target=_loop, name="cg3058-poller", daemon=True)
        self._thread.start()
        self._bidsl_thread = threading.Thread(target=_bidsl_loop, name="cg3058-mt5-bidsl", daemon=True)
        self._bidsl_thread.start()

    def stop(self) -> None:
        self._stop.set()

    @staticmethod
    def _read_legend_health() -> dict[str, Any] | None:
        if not LEGEND_HEALTH_PATH.exists():
            return None
        try:
            return json.loads(LEGEND_HEALTH_PATH.read_text(encoding="utf-8"))
        except Exception:
            return None

    def status_payload(self) -> dict[str, Any]:
        with self._lock:
            now_i = int(time.time())
            lh = self._read_legend_health()
            merged_panes: dict[str, Any] = dict((lh or {}).get("all_panes") or {})
            if not merged_panes:
                for t in ((lh or {}).get("tabs") or []):
                    if any(k in str(t.get("url") or "") for k in ("txUEEkvT", "vJPv8Gt3", "IOrW8ObS")):
                        merged_panes.update(t.get("panes") or {})
            rows = []
            for m in self.assets:
                r = dict(self.asset_rows.get(m["sym"]) or {"sym": m["sym"], "state": "PENDING", "delta_sym": m["delta_sym"], "mt5_sym": m["mt5_sym"], "legend_pair": m["legend_pair"]})
                r["layout_tag"] = m.get("layout_tag") or ""
                r["age_sec"] = (now_i - int(r.get("updated_ts") or now_i)) if r.get("updated_ts") else None
                lp = merged_panes.get(m["legend_pair"])
                if lp:
                    r["legend_pane"] = lp
                    if lp.get("layout"):
                        r["layout_tag"] = lp["layout"]
                rows.append(r)
            summary = self.store.snapshot_summary()
            live_cnt = sum(1 for r in rows if r.get("source") == "COINGLASS_LIVE")
            watch_cnt = sum(1 for r in rows if r.get("state") == "WATCH_ARMED")
            gap_tot = sum(int(r.get("gap_count") or 0) for r in rows)
            return {
                "ok": True,
                "port": 3058,
                "cycle_count": self.cycle_count,
                "last_cycle_utc": self.last_cycle_utc,
                "last_cycle_ms": self.last_cycle_ms,
                "last_poll_err_count": self.last_poll_err_count,
                "http_pool_mode": "KEEP_ALIVE",
                "delta_exec_enabled": bool(self.store.get_kv("delta_exec_enabled", False)),
                "mt5_exec_enabled": bool(self.store.get_kv("mt5_exec_enabled", False)),
                "rules_status": {
                    "bos_confirm_tf": BOS_CONFIRM_TF,
                    "bos_fallback_tf": "30m",
                    "short_min_z": SHORT_MIN_Z,
                    "short_min_modz": SHORT_MIN_MODZ,
                    "long_min_z": LONG_MIN_Z,
                    "long_min_modz": LONG_MIN_MODZ,
                    "fapi_5m_breaker_active": now_i < int(self._fapi_5m_breaker_until),
                    "fapi_5m_polls": int(self._fapi_5m_polls),
                    "fapi_5m_last_err": self._fapi_5m_last_err,
                    "confirmed_spikes_cached": len(self._confirmed_spikes),
                    "vol_z_new_min": VOL_Z_NEW_MIN,
                    "vol_z_rearm_min": 0.0,
                    "no_neg_fund_short": NO_NEG_FUND_SHORT,
                    "confirm_min_vz": -0.5,
                    "spk_vz_hi_thr": SPK_VZ_HI_THR,
                    "btc_max_ret30_pct": BTC_MAX_RET30_PCT,
                    "mkt_imb_24h_short_veto": MKT_IMB_24H_SHORT_VETO,
                    "soft_throttle_rule": "SOFT3_FL25 (0.5x ea: btc_de233>0, btc_r24h>1%, bos_bars<=1; floor 0.25x)",
                    "chand_pre_rungs": [[1.75, 0.05], [1.50, -0.50]],
                    "mt5_enforce_equity_cap": bool(self.store.get_kv("mt5_enforce_equity_cap", True)),
                    "enforce_risk_caps": bool(self.store.get_kv("enforce_risk_caps", True)),
                },
                "market_liq_regime": self._market_liq_regime(now_ts=now_i),
                "live_ledger": self.store.snapshot_live_ledger(),
                "ct_long_status": {
                    "model": CT_LONG_MODEL,
                    "live_enabled": bool(self.store.get_kv("ct_long_exec_enabled", False)),
                    "mode": "SHADOW_DRY_ONLY",
                    "max_conc": CT_LONG_MAX_CONC,
                    "tp_r": CT_LONG_TP_R,
                    "be_lock": "1.0R->+0.05R",
                    "max_hold_h": 12,
                    "btc_flush_active": any((now_i - (now_i % 1800) - k * 1800) in self._btc_flush_ts for k in range(4)),
                    "watches_active": sum(1 for r in rows if r.get("ct_watch")),
                    "verdict": "SHADOW_ONLY_DECORR_OOS_THIN",
                },
                "fund_z_status": {
                    "model": FUND_Z_MODEL,
                    "min_fz": FUND_Z_MIN,
                    "live_enabled": bool(self.store.get_kv("fund_z_exec_enabled", False)),
                    "mode": "SHADOW_DRY_ONLY",
                    "max_conc": FUND_Z_MAX_CONC,
                    "tp_r": 6.0,
                    "polls": int(self._fapi_fund_polls),
                    "last_err": self._fapi_fund_last_err,
                    "assets_with_fz": sum(1 for r in rows if r.get("fund_z_6d") is not None),
                    "watches_active": sum(1 for r in rows if r.get("fz_watch")),
                    "verdict": "SHADOW_ONLY_5Y_PF149_DSR0685",
                },
                "h4_bidir_status": {
                    "model": H4_BIDIR_MODEL,
                    "live_enabled": bool(self.store.get_kv("h4_bidir_exec_enabled", False)),
                    "mode": "SHADOW_DRY_ONLY",
                    "max_conc": H4_BIDIR_MAX_CONC,
                    "tp_r": 8.0,
                    "btc_h4_bull": bool(len(self._btc_h4_bull_ts) > 0 and max(self._btc_h4_bull_ts) >= ((now_i // 14400) * 14400 - 14400)),
                    "assets_ready": sum(1 for r in rows if r.get("h4_atr") is not None),
                    "verdict": "SHADOW_BIDIR_5Y_286R_PF130",
                },
                "perpdisc_status": {
                    "model": PERPDISC_MODEL,
                    "live_enabled": bool(self.store.get_kv("perpdisc_exec_enabled", False)),
                    "mode": "SHADOW_DRY_ONLY",
                    "max_conc": PERPDISC_MAX_CONC,
                    "tp_r": 4.0,
                    "polls": int(self._fapi_pd_polls),
                    "last_err": self._fapi_pd_last_err,
                    "watches_active": sum(1 for r in rows if r.get("pd_watch")),
                    "verdict": "SHADOW_REV_105D_OOS35R_PF125",
                },
                "assets_total": len(rows),
                "assets_live": live_cnt,
                "watches_active": watch_cnt,
                "gap_total": gap_tot,
                "assets": rows,
                "summary": summary,
                "trail_status": dict(self._trail_status),
                "legend_health": lh,
                "backtest_headline": {
                    "window": self.backtest_summary.get("all48_window") or f"{self.backtest_summary.get('window_start_utc','')}..{self.backtest_summary.get('window_end_utc','')}",
                    "live_rule_label": self.backtest_summary.get("live_rule_label"),
                    "parity_542d": {
                        "window": "2025-07-01..2026-12-25",
                        "rule": "MKT24<=+0.30 + SOFT3_FL25",
                        "c6_10bp": {"n": 759, "wr": 39.4, "tot_r": 131.8, "pf": 1.38, "mdd": 38.2, "dsr": 0.50, "m_pos": "10/18", "is_r": 46.9, "val_r": -14.8, "oos_r": 99.7},
                        "c6_20bp": {"n": 759, "wr": 39.4, "tot_r": 101.4, "pf": 1.28, "mdd": 51.8, "dsr": 0.29, "m_pos": "10/18", "is_r": 33.7, "val_r": -24.8, "oos_r": 92.5},
                        "base_10bp": {"n": 1117, "wr": 35.0, "tot_r": 17.1, "pf": 1.02, "mdd": 110.9, "dsr": 0.03},
                        "c6_90d_10bp": {"n": 165, "wr": 53.3, "tot_r": 102.1, "pf": 2.70, "mdd": 10.0, "dsr": 0.83},
                        "c6_90d_20bp": {"n": 165, "wr": 53.3, "tot_r": 95.1, "pf": 2.49, "mdd": 10.7, "dsr": 0.75},
                    },
                    "all48_live_z175_cap6": self.backtest_summary.get("all48_live_z175_cap6"),
                    "all48_live_z175_unlim": self.backtest_summary.get("all48_live_z175_unlim"),
                    "all22_5m_z175_cap6": self.backtest_summary.get("all22_5m_z175_cap6"),
                    "all22_5m_z175_unlim": self.backtest_summary.get("all22_5m_z175_unlim"),
                    "all48_maker_chand_z3": self.backtest_summary.get("all48_maker_chand_z3"),
                    "all48_is_chand_z3": self.backtest_summary.get("all48_is_chand_z3"),
                    "all48_oos_chand_z3": self.backtest_summary.get("all48_oos_chand_z3"),
                    "all48_c6_stress_z3": self.backtest_summary.get("all48_c6_stress_z3"),
                    "all48_maker_chand": self.backtest_summary.get("all48_maker_chand"),
                    "all48_is_chand": self.backtest_summary.get("all48_is_chand"),
                    "all48_oos_chand": self.backtest_summary.get("all48_oos_chand"),
                    "all36_maker": self.backtest_summary.get("all36_maker"),
                    "all36_taker": self.backtest_summary.get("all36_taker"),
                    "all36_is": self.backtest_summary.get("all36_is"),
                    "all36_oos": self.backtest_summary.get("all36_oos"),
                    "all32_maker": self.backtest_summary.get("all32_maker"),
                    "all32_taker": self.backtest_summary.get("all32_taker"),
                    "all32_is": self.backtest_summary.get("all32_is"),
                    "all32_oos": self.backtest_summary.get("all32_oos"),
                    "top16_maker": self.backtest_summary.get("top16_maker"),
                    "top16_taker": self.backtest_summary.get("top16_taker"),
                    "top16_is": self.backtest_summary.get("top16_is"),
                    "top16_oos": self.backtest_summary.get("top16_oos"),
                },
            }

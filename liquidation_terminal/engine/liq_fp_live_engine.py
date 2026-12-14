"""Zero-Lookahead Closed-Candle 4H Causal Liquidation & Footprint Live Engine.

Validated over 2 full years (730d stitched 1m intrabar execution + live Blueberry
MT5 spreads, 8 chronological quarters Q1-Q8 + 10k block-bootstrap Monte Carlo):
  - Core-9 4H Causal Wall Limit + EMA233: N=1,841, 49.4% WR @ 2.0R, +0.178R,
    PF 1.40, Clustered t=4.37 (p=1.47e-05), 7/8 positive quarters.
  - Minimal-lot MT5 portfolio: PF 1.36, MaxDD 4.17%, 10k MC P(Loss)=0.19%.

Strict Execution Invariants:
  1. Closed-Candle Only: Forming/running bars (close_ts > now_ts) are always
     stripped before any indicator, wall, or order computation.
  2. Prefix Zero-Lookahead: compute_causal_walls_4h uses scale-invariant log ticks,
     strictly past sweeps/births, and trailing-window normalization only.
  3. Interlock & Shared Book Cap: Verifies MT5 trade_allowed == True and sums SL
     risk across ALL open positions & pending orders against min(1% equity, $25).
  4. Minimal Lot & Non-Compression: Uses broker volume_min via mt5_order_risk.size_order
     and validate_bracket ([PIT-18] spread <= 20% SL, TP >= 2.00R); rejects rather
     than compressing stops.

Usage:
  python engine/liq_fp_live_engine.py --dry
  python engine/liq_fp_live_engine.py --simulate-replay --days 60
  python engine/liq_fp_live_engine.py --live --i-understand-live-risk
"""
from __future__ import annotations

import argparse
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sys
import threading
import time
import urllib.request
from typing import Any

import duckdb
import numpy as np

PKG_ROOT = Path(__file__).resolve().parents[1]
ROOT = PKG_ROOT.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from mt5_order_risk import ACCOUNT_LOGIN, HARD_CAP_USD, size_order, validate_bracket  # noqa: E402
from liquidation_terminal.server.inhouse_fp_signals import compute_signals_and_study  # noqa: E402
try:
    from liquidation_terminal.engine.liq_fp_features import (  # noqa: E402
        compute_chandelier_trail_sl,
        compute_step_lock_runner_sl,
        compute_unified_arrays,
        extract_unified_features_at,
    )
    from liquidation_terminal.engine.synth_liq_wt import (  # noqa: E402
        extract_ema_shelf_liq_setups_at,
        extract_wt_liq_cont_setups_at,
        predict_tf_direct_liquidations,
    )
    from liquidation_terminal.engine.liq_fp_ml import (  # noqa: E402
        ASSET_TFS,
        ASSET_TFS_V3,
        DEFAULT_MODEL_PATH_V3,
        SL_FLOOR_BY_TF,
        TF_SEC_BY_NAME,
        compute_be15_trail_sl,
        compute_er_target_risk_usd,
        compute_step_trail3_sl,
        compute_target_risk_usd,
        compute_tf_arrays,
        ema_series,
        extract_1m_fp_extras,
        extract_feature_vector,
        load_ensemble,
        load_ensemble_v3,
        score_setup,
        score_setup_v3,
    )
except ImportError:
    from liq_fp_features import (  # type: ignore # noqa: E402
        compute_chandelier_trail_sl,
        compute_unified_arrays,
        extract_unified_features_at,
    )
    from synth_liq_wt import (  # type: ignore # noqa: E402
        extract_wt_liq_cont_setups_at,
        predict_tf_direct_liquidations,
    )
    from liq_fp_ml import (  # type: ignore # noqa: E402
        ASSET_TFS,
        ASSET_TFS_V3,
        DEFAULT_MODEL_PATH_V3,
        SL_FLOOR_BY_TF,
        TF_SEC_BY_NAME,
        compute_be15_trail_sl,
        compute_er_target_risk_usd,
        compute_step_trail3_sl,
        compute_target_risk_usd,
        compute_tf_arrays,
        ema_series,
        extract_1m_fp_extras,
        extract_feature_vector,
        load_ensemble,
        load_ensemble_v3,
        score_setup,
        score_setup_v3,
    )

ENGINE_MAGIC = 42010
ENGINE_COMMENT = "liq_4h_closed"


def _infer_setup_from_mt5_comment(comment: str) -> str:
    c = str(comment or "").strip()
    if not c.lower().startswith("liq_"):
        return "EXTERNAL"
    cu = c.upper()
    if "1H" in cu:
        return "WT_LIQ_1H_CONT"
    if "SHELF" in cu:
        return "EMA_SHELF_LIQ_BOUNCE"
    if "TREND" in cu or "P3_4H" in cu:
        return "WT_LIQ_TREND_CONT"
    return "WALL_LIM"
TF_SEC_15M = 900
TF_SEC_4H = 14400
TF_SEC_TO_NAME = {v: k for k, v in TF_SEC_BY_NAME.items()}
BINANCE_ITV_BY_SEC = {900: "15m", 3600: "1h", 7200: "2h", 14400: "4h", 86400: "1d"}
DEFAULT_STATE_PATH = ROOT / "engine" / "data" / "liq_fp_live_state.json"
DEFAULT_INTERLOCK_DIR = ROOT / "desk" / "events"
BINANCE_FP_DIR = ROOT / "historical_data" / "binance_footprint"
FAPI_BASE = "https://fapi.binance.com"

# Focused 4-asset universe (BTC, ETH, SOL, XAU) per user directive
CORE_UNIVERSE: dict[str, dict[str, Any]] = {
    "BTCUSDT": {"mt5": "BTCUSD.pi", "default_sp_bps": 2.6,  "ttl_h": 96},
    "ETHUSDT": {"mt5": "ETHUSD.pi", "default_sp_bps": 17.9, "ttl_h": 96},
    "SOLUSDT": {"mt5": "SOLUSD.p",  "default_sp_bps": 31.6, "ttl_h": 96},
    "XAUUSDT": {"mt5": "XAUUSD.pi", "default_sp_bps": 0.44, "ttl_h": 96},
}

# Q-8 / F-11: Per-symbol live spread ceilings (bps) — reject outlier widening rather than inflating SL
SPREAD_CEILING_BPS: dict[str, float] = {
    "BTCUSDT": 8.0,
    "ETHUSDT": 40.0,
    "SOLUSDT": 60.0,
    "XAUUSDT": 25.0,
    "XRPUSDT": 45.0,
    "ADAUSDT": 55.0,
    "DOGEUSDT": 60.0,
    "LINKUSDT": 50.0,
    "LTCUSDT": 45.0,
    "XLMUSDT": 60.0,
    "XMRUSDT": 65.0,
    "BNBUSDT": 40.0,
    "AVAXUSDT": 55.0,
    "DOTUSDT": 60.0,
    "UNIUSDT": 60.0,
    "AAVEUSDT": 55.0,
    "BCHUSDT": 45.0,
    "NEARUSDT": 65.0,
    "XAGUSDT": 45.0,
    "XPTUSDT": 65.0,
    "CLUSDT": 40.0,
}

SECTOR_CAPS: dict[str, int] = {
    "CRYPTO_MAJOR": 2,
    "CRYPTO_ALT": 3,
    "COMMODITY": 3,
}


def build_expanded_universe() -> dict[str, dict[str, Any]]:
    """Multi-sector liquid universe resolving both FundedNext and Blueberry MT5 symbols."""
    return {
        "BTCUSDT": {"mt5": "BTCUSD", "mt5_candidates": ["BTCUSD", "BTCUSD.pi", "BTCUSD.p"], "sector": "CRYPTO_MAJOR", "default_sp_bps": 2.6, "ttl_h": 96},
        "ETHUSDT": {"mt5": "ETHUSD", "mt5_candidates": ["ETHUSD", "ETHUSD.pi", "ETHUSD.p"], "sector": "CRYPTO_MAJOR", "default_sp_bps": 12.0, "ttl_h": 96},
        "SOLUSDT": {"mt5": "SOLUSD.p", "mt5_candidates": ["SOLUSD", "SOLUSD.p", "SOLUSD.pi"], "sector": "CRYPTO_MAJOR", "default_sp_bps": 25.0, "ttl_h": 96},
        "XRPUSDT": {"mt5": "XRPUSD", "mt5_candidates": ["XRPUSD", "XRPUSD.pi", "XRPUSD.p"], "sector": "CRYPTO_MAJOR", "default_sp_bps": 18.0, "ttl_h": 96},
        "ADAUSDT": {"mt5": "ADAUSD", "mt5_candidates": ["ADAUSD", "ADAUSD.pi", "ADAUSD.p"], "sector": "CRYPTO_ALT", "default_sp_bps": 22.0, "ttl_h": 96},
        "DOGEUSDT": {"mt5": "DOGUSD", "mt5_candidates": ["DOGUSD", "DOGEUSD", "DOGEUSD.pi", "DOGUSD.p"], "sector": "CRYPTO_ALT", "default_sp_bps": 25.0, "ttl_h": 96},
        "LINKUSDT": {"mt5": "LNKUSD", "mt5_candidates": ["LNKUSD", "LINKUSD", "LINKUSD.pi", "LNKUSD.p"], "sector": "CRYPTO_ALT", "default_sp_bps": 22.0, "ttl_h": 96},
        "LTCUSDT": {"mt5": "LTCUSD", "mt5_candidates": ["LTCUSD", "LTCUSD.pi", "LTCUSD.p"], "sector": "CRYPTO_ALT", "default_sp_bps": 20.0, "ttl_h": 96},
        "XLMUSDT": {"mt5": "XLMUSD", "mt5_candidates": ["XLMUSD", "XLMUSD.pi", "XLMUSD.p"], "sector": "CRYPTO_ALT", "default_sp_bps": 25.0, "ttl_h": 96},
        "XMRUSDT": {"mt5": "XMRUSD", "mt5_candidates": ["XMRUSD", "XMRUSD.pi", "XMRUSD.p"], "sector": "CRYPTO_ALT", "default_sp_bps": 28.0, "ttl_h": 96},
        "BNBUSDT": {"mt5": "BNBUSD.p", "mt5_candidates": ["BNBUSD", "BNBUSD.p", "BNBUSD.pi"], "sector": "CRYPTO_ALT", "default_sp_bps": 18.0, "ttl_h": 96},
        "AVAXUSDT": {"mt5": "AVAXUSD.p", "mt5_candidates": ["AVAXUSD", "AVAXUSD.p", "AVAXUSD.pi"], "sector": "CRYPTO_ALT", "default_sp_bps": 25.0, "ttl_h": 96},
        "DOTUSDT": {"mt5": "DOTUSD.p", "mt5_candidates": ["DOTUSD", "DOTUSD.p", "DOTUSD.pi"], "sector": "CRYPTO_ALT", "default_sp_bps": 25.0, "ttl_h": 96},
        "UNIUSDT": {"mt5": "UNIUSD.p", "mt5_candidates": ["UNIUSD", "UNIUSD.p", "UNIUSD.pi"], "sector": "CRYPTO_ALT", "default_sp_bps": 28.0, "ttl_h": 96},
        "AAVEUSDT": {"mt5": "AAVEUSD.p", "mt5_candidates": ["AAVEUSD", "AAVEUSD.p", "AAVEUSD.pi"], "sector": "CRYPTO_ALT", "default_sp_bps": 28.0, "ttl_h": 96},
        "BCHUSDT": {"mt5": "BCHUSD.p", "mt5_candidates": ["BCHUSD", "BCHUSD.p", "BCHUSD.pi"], "sector": "CRYPTO_ALT", "default_sp_bps": 22.0, "ttl_h": 96},
        "NEARUSDT": {"mt5": "NEARUSD.p", "mt5_candidates": ["NEARUSD", "NEARUSD.p", "NEARUSD.pi"], "sector": "CRYPTO_ALT", "default_sp_bps": 28.0, "ttl_h": 96},
        "XAUUSDT": {"mt5": "XAUUSD", "mt5_candidates": ["XAUUSD", "XAUUSD.pi", "XAUUSD.p"], "sector": "COMMODITY", "default_sp_bps": 1.5, "ttl_h": 96},
        "XAGUSDT": {"mt5": "XAGUSD", "mt5_candidates": ["XAGUSD", "XAGUSD.pi", "XAGUSD.p"], "sector": "COMMODITY", "default_sp_bps": 8.0, "ttl_h": 96},
        "XPTUSDT": {"mt5": "XPTUSD", "mt5_candidates": ["XPTUSD", "XPTUSD.pi", "XPTUSD.p"], "sector": "COMMODITY", "default_sp_bps": 18.0, "ttl_h": 96},
        "CLUSDT": {"mt5": "USOUSD", "mt5_candidates": ["USOUSD", "USOUSD.pi", "USWTI.p", "USOIL", "WTI"], "sector": "COMMODITY", "default_sp_bps": 12.0, "ttl_h": 96},
        "SPYUSDT": {"mt5": "SP500.p", "mt5_candidates": ["SP500.p", "US500.p", "SPX500.p", "US500", "SPX500", "SPY"], "sector": "INDEX", "default_sp_bps": 2.0, "ttl_h": 96},
        "SP500USDT": {"mt5": "SP500.p", "mt5_candidates": ["SP500.p", "US500.p", "SPX500.p", "SP500", "US500"], "sector": "INDEX", "default_sp_bps": 2.0, "ttl_h": 96},
        "QQQUSDT": {"mt5": "NAS100.p", "mt5_candidates": ["NAS100.p", "NDX100.p", "USTEC.p", "NAS100", "QQQ"], "sector": "INDEX", "default_sp_bps": 1.5, "ttl_h": 96},
        "NAS100USDT": {"mt5": "NAS100.p", "mt5_candidates": ["NAS100.p", "NDX100.p", "USTEC.p", "NAS100"], "sector": "INDEX", "default_sp_bps": 1.5, "ttl_h": 96},
        "AUDUSDUSDT": {"mt5": "AUDUSD.pi", "mt5_candidates": ["AUDUSD.pi", "AUDUSD.p", "AUDUSD"], "sector": "FX_MAJOR", "default_sp_bps": 2.0, "ttl_h": 96},
        "NZDUSDUSDT": {"mt5": "NZDUSD.pi", "mt5_candidates": ["NZDUSD.pi", "NZDUSD.p", "NZDUSD"], "sector": "FX_MAJOR", "default_sp_bps": 2.5, "ttl_h": 96},
        "USDCHFUSDT": {"mt5": "USDCHF.pi", "mt5_candidates": ["USDCHF.pi", "USDCHF.p", "USDCHF"], "sector": "FX_MAJOR", "default_sp_bps": 2.0, "ttl_h": 96},
        "EURUSDUSDT": {"mt5": "EURUSD.pi", "mt5_candidates": ["EURUSD.pi", "EURUSD.p", "EURUSD"], "sector": "FX_MAJOR", "default_sp_bps": 1.5, "ttl_h": 96},
        "GBPUSDUSDT": {"mt5": "GBPUSD.pi", "mt5_candidates": ["GBPUSD.pi", "GBPUSD.p", "GBPUSD"], "sector": "FX_MAJOR", "default_sp_bps": 2.0, "ttl_h": 96},
    }


def _resolve_mt5_symbol(mt5_mod: Any, spec: dict[str, Any]) -> str:
    """Resolve first live broker symbol present in MarketWatch without altering fallback default."""
    default_sym = str(spec.get("mt5", ""))
    cands = [str(x) for x in (spec.get("mt5_candidates") or [default_sym]) if x]
    if mt5_mod is None:
        return default_sym
    for cand in cands:
        try:
            info = mt5_mod.symbol_info(cand)
            if info is not None:
                mt5_mod.symbol_select(cand, True)
                return cand
        except Exception:
            continue
    return default_sym


def _wilder_atr14(bars: list[dict[str, Any]]) -> float:
    """Compute exact closed-bar Wilder ATR14 matching compute_tf_direct_frame."""
    if not bars:
        return 0.0
    if len(bars) == 1:
        return max(0.0, float(bars[0].get("h", 0.0)) - float(bars[0].get("l", 0.0)))
    alpha = 1.0 / 14.0
    atr = max(0.0, float(bars[0]["h"]) - float(bars[0]["l"]))
    prev_c = float(bars[0]["c"])
    for b in bars[1:]:
        h_v, l_v, c_v = float(b["h"]), float(b["l"]), float(b["c"])
        tr = max(h_v - l_v, abs(h_v - prev_c), abs(l_v - prev_c))
        atr = alpha * tr + (1.0 - alpha) * atr
        prev_c = c_v
    return float(atr)


def check_liq_shelf_clearance(
    side: str,
    entry: float,
    sl: float,
    atr14: float,
    spread_px: float,
    walls: list[dict[str, Any]] | None = None,
    mtf_zones: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Enforce AUTHORITY.md §3.3 / PIT-21: stop must clear nearby active liquidation shelves."""
    s_l = str(side).lower()
    is_long = s_l in ("long", "buy")
    buf = max(0.25 * max(float(atr14), 0.0), 3.0 * max(float(spread_px), 0.0))
    if buf <= 0.0:
        buf = abs(float(entry) - float(sl)) * 0.10

    shelf_prices: list[float] = []
    target_side = "long" if is_long else "short"
    for w in (walls or []):
        if str(w.get("side", "")).lower() == target_side and str(w.get("status", "ACTIVE")).upper() == "ACTIVE":
            is_material = (w.get("peak_usd") is not None) or ("norm" not in w) or (float(w.get("norm") or 0.0) >= 0.80)
            px = float(w.get("price") or 0.0)
            if is_material and px > 0.0:
                shelf_prices.append(px)
    if mtf_zones and isinstance(mtf_zones.get("timeframes"), dict):
        key = "topLongs" if is_long else "topShorts"
        for tf_obj in mtf_zones["timeframes"].values():
            for w in (tf_obj.get(key) or []):
                px = float(w.get("price") or 0.0)
                if px > 0.0:
                    shelf_prices.append(px)
    if mtf_zones and isinstance(mtf_zones.get("confluences"), list):
        for cl in mtf_zones["confluences"]:
            if str(cl.get("side", "")).lower() == target_side:
                px = float(cl.get("price") or 0.0)
                if px > 0.0:
                    shelf_prices.append(px)

    ent = float(entry)
    stp = float(sl)
    if is_long:
        near = [px for px in shelf_prices if (stp - buf) <= px < ent]
        if near:
            widest = min(near)
            if stp > widest - buf:
                return False, f"PIT21_SHELF_CLEARANCE(long sl={stp:.4g} > shelf={widest:.4g}-buf={buf:.4g})"
    else:
        near = [px for px in shelf_prices if ent < px <= (stp + buf)]
        if near:
            widest = max(near)
            if stp < widest + buf:
                return False, f"PIT21_SHELF_CLEARANCE(short sl={stp:.4g} < shelf={widest:.4g}+buf={buf:.4g})"
    return True, "OK"


def ema_arr(arr: list[float], span: int = 233) -> list[float]:
    if not arr:
        return []
    a = 2.0 / (span + 1.0)
    out = [float(arr[0])]
    for x in arr[1:]:
        out.append(a * float(x) + (1.0 - a) * out[-1])
    return out


def strip_forming_bars(
    bars: list[dict[str, Any]],
    now_ts: int | None = None,
    tf_sec: int = TF_SEC_4H,
) -> list[dict[str, Any]]:
    """Return strictly closed candles (close_ts <= now_ts). Running bars are never returned."""
    cutoff = int(now_ts if now_ts is not None else time.time())
    out: list[dict[str, Any]] = []
    for b in bars:
        ts = int(b.get("ts") or b.get("time") or 0)
        close_ts = int(b.get("close_ts") or (ts + tf_sec))
        if close_ts <= cutoff:
            out.append(b)
    return out


def compute_causal_walls_4h(
    bars: list[dict[str, Any]],
    oi_vals: list[float],
) -> tuple[dict[int, list[dict[str, Any]]], list[list[dict[str, Any]] | None]]:
    """Zero-lookahead incremental 4H Model-1 liquidation ledger.

    Invariant: output for prefix indices 0..t is bit-identical regardless of
    any bars at > t.
    """
    log_step = math.log(1.0 + 38.0 / 10000.0)
    decay = 0.972
    win_len = 84
    tiers = ((0.010, 0.40), (0.020, 0.35), (0.040, 0.25))
    active_short: dict[int, list[Any]] = {}
    active_long: dict[int, list[Any]] = {}
    peak_hist: deque[float] = deque(maxlen=win_len)
    n = len(bars)
    swept_events: dict[int, list[dict[str, Any]]] = defaultdict(list)
    active_snapshots: list[list[dict[str, Any]] | None] = [None] * n
    max_dist_k = int(0.14 / log_step)

    for t in range(n):
        hi = float(bars[t]["h"])
        lo = float(bars[t]["l"])
        cl = float(bars[t]["c"])
        qv = float(bars[t].get("qvol") or 0.0)
        prev_peak = max(peak_hist) if peak_hist else 1.0
        hi_k = int(math.floor(math.log(max(hi, 1e-9)) / log_step))
        lo_k = int(math.floor(math.log(max(lo, 1e-9)) / log_step))

        for k in [k for k in active_short if k <= hi_k]:
            usd, b_t = active_short.pop(k)
            norm = usd / max(prev_peak, 1e-9)
            if norm >= 0.35:
                swept_events[t].append({
                    "price": math.exp(k * log_step), "side": "short",
                    "norm": min(1.0, norm), "born": b_t,
                })
        for k in [k for k in active_long if k >= lo_k]:
            usd, b_t = active_long.pop(k)
            norm = usd / max(prev_peak, 1e-9)
            if norm >= 0.35:
                swept_events[t].append({
                    "price": math.exp(k * log_step), "side": "long",
                    "norm": min(1.0, norm), "born": b_t,
                })

        c_k = math.log(max(cl, 1e-9)) / log_step
        thresh_p = prev_peak * 0.025
        for mp in (active_short, active_long):
            dead = [k for k, v in mp.items() if (abs(k - c_k) > max_dist_k or v[0] * decay < thresh_p)]
            for k in dead:
                del mp[k]
            for v in mp.values():
                v[0] *= decay

        oi_cur = oi_vals[t] if t < len(oi_vals) else 0.0
        oi_prev = oi_vals[t - 1] if (t > 0 and (t - 1) < len(oi_vals)) else 0.0
        doi = max(0.0, (oi_cur - oi_prev) * cl) if (t > 0 and oi_cur > 0 and oi_prev > 0) else 0.0
        pool = qv * 0.12 + doi * 1.5
        if pool > 0:
            for pct, wt in tiers:
                ks = int(round(math.log(cl * (1.0 + pct)) / log_step))
                kl = int(round(math.log(cl * (1.0 - pct)) / log_step))
                if ks in active_short:
                    active_short[ks][0] += pool * wt
                else:
                    active_short[ks] = [pool * wt, t]
                if kl in active_long:
                    active_long[kl][0] += pool * wt
                else:
                    active_long[kl] = [pool * wt, t]

        cur_max = max(
            max((v[0] for v in active_short.values()), default=0.0),
            max((v[0] for v in active_long.values()), default=0.0),
            1.0,
        )
        peak_hist.append(cur_max)
        norm_denom = max(peak_hist)

        if t >= 235:
            cw: list[dict[str, Any]] = []
            for k, (usd, b_t) in active_short.items():
                nm = usd / norm_denom
                if nm >= 0.42:
                    px = math.exp(k * log_step)
                    dist = (px - cl) / cl
                    if 0.004 <= dist <= 0.055:
                        cw.append({
                            "price": px, "side": "short", "norm": min(1.0, nm),
                            "born": b_t, "dist_pct": round(dist * 100.0, 2),
                        })
            for k, (usd, b_t) in active_long.items():
                nm = usd / norm_denom
                if nm >= 0.42:
                    px = math.exp(k * log_step)
                    dist = (cl - px) / cl
                    if 0.004 <= dist <= 0.055:
                        cw.append({
                            "price": px, "side": "long", "norm": min(1.0, nm),
                            "born": b_t, "dist_pct": round(dist * 100.0, 2),
                        })
            if cw:
                cw.sort(key=lambda x: -x["norm"])
                active_snapshots[t] = cw[:4]

    return swept_events, active_snapshots


def evaluate_closed_4h_setup(
    sym: str,
    bars: list[dict[str, Any]],
    oi_vals: list[float],
    now_ts: int | None = None,
    sp_bps: float | None = None,
    tf_sec: int = TF_SEC_4H,
) -> dict[str, Any]:
    """Evaluate strictly closed 4H candles for top EMA233-aligned causal wall setup."""
    closed = strip_forming_bars(bars, now_ts=now_ts, tf_sec=tf_sec)
    n = len(closed)
    meta = CORE_UNIVERSE.get(sym, {"mt5": sym, "default_sp_bps": 20.0, "ttl_h": 96})
    sp_b = float(sp_bps if sp_bps is not None else meta["default_sp_bps"])
    if n < 240:
        return {"sym": sym, "mt5_symbol": meta["mt5"], "status": "INSUFFICIENT_BARS", "n_closed": n}

    cls = [float(b["c"]) for b in closed]
    e233 = ema_arr(cls, 233)
    trs = [abs(float(closed[i]["h"]) - float(closed[i]["l"])) / max(cls[i], 1e-9) for i in range(n)]
    med_tr14 = float(np.median(trs[max(0, n - 15) : n]))
    min_sl_sp = (sp_b / 10000.0) * 5.0
    sl_floor = SL_FLOOR_BY_TF.get(tf_sec, 0.018)
    sl_pct = max(med_tr14 * 2.8, min_sl_sp, sl_floor)

    oi_trimmed = list(oi_vals[:n]) if len(oi_vals) >= n else (list(oi_vals) + [0.0] * (n - len(oi_vals)))
    _, snaps = compute_causal_walls_4h(closed, oi_trimmed)
    last_bar = closed[-1]
    last_ts = int(last_bar["ts"])
    last_close = cls[-1]
    last_ema = float(e233[-1])
    regime = "short" if last_close < last_ema else "long"
    walls = snaps[-1] or []

    chosen = None
    for w in walls:
        if w["side"] == regime:
            chosen = w
            break

    base_info = {
        "sym": sym,
        "mt5_symbol": meta["mt5"],
        "bar_ts": last_ts,
        "bar_close_ts": int(last_bar.get("close_ts") or (last_ts + tf_sec)),
        "close": last_close,
        "ema233": round(last_ema, 6),
        "regime": regime,
        "sl_pct": round(sl_pct, 5),
        "walls_count": len(walls),
        "top_walls": walls[:3],
    }
    if chosen is None:
        return {**base_info, "status": "NO_WALL_MATCH"}

    entry = float(chosen["price"])
    side = chosen["side"]
    sl = entry * (1.0 + sl_pct) if side == "short" else entry * (1.0 - sl_pct)
    tp = entry * (1.0 - 2.0 * sl_pct) if side == "short" else entry * (1.0 + 2.0 * sl_pct)
    return {
        **base_info,
        "status": "READY_SETUP",
        "side": side,
        "entry": entry,
        "sl": sl,
        "tp": tp,
        "r_mult": 2.0,
        "norm": float(chosen["norm"]),
        "ttl_h": int(meta.get("ttl_h", 96)),
    }


def collect_causal_fp_signals(
    sym: str,
    bars: list[dict[str, Any]],
    tf_sec: int,
    side: str,
    now_ts: int,
    lookback_bars: int = 3,
    walls: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Collect real causal Footprint signals strictly enforcing confirm bar close <= now_ts."""
    target_dir = "buy" if str(side).lower() in ("long", "buy") else "sell"
    candles = [
        {
            "time": int(b.get("ts") or b.get("time") or 0),
            "open": float(b["o"]),
            "high": float(b["h"]),
            "low": float(b["l"]),
            "close": float(b["c"]),
            "qvol": float(b.get("qvol", 0.0) or 0.0),
            "taker_buy_qvol": float(b.get("tbv", 0.0) or 0.0) * float(b["c"]),
        }
        for b in bars
    ]
    res = compute_signals_and_study(sym.replace("USDT", ""), candles, max(1, tf_sec // 60), walls=None)
    if not isinstance(res, dict) or not res.get("ok"):
        return []
    last_cts = int(bars[-1].get("close_ts") or (int(bars[-1]["ts"]) + tf_sec)) if bars else int(now_ts)
    min_confirm_close = last_cts - int(lookback_bars) * tf_sec
    aligned: list[dict[str, Any]] = []
    for s in res.get("signals") or []:
        if not s.get("isClosed"):
            continue
        if str(s.get("side", "")).lower() != target_dir:
            continue
        if str(s.get("t", "")).lower() not in ("trap", "abs", "fin", "exh", "sdiv", "div"):
            continue
        # causalConfirmTs holds confirm bar OPEN ts; adding tf_sec gives true causal close ts
        confirm_close_ts = int(s.get("causalConfirmTs") or s.get("ts") or 0) + tf_sec
        if min_confirm_close <= confirm_close_ts <= int(now_ts):
            aligned.append({
                "t": str(s.get("t")),
                "side": str(s.get("side")),
                "ts": int(s.get("ts") or 0),
                "confirm_close_ts": confirm_close_ts,
                "price": float(s.get("price") or 0.0),
            })
    return aligned


def _extract_v3_setups_at(
    sym: str,
    tf_name: str,
    tf_sec: int,
    bars: list[dict[str, Any]],
    arr: dict[str, Any],
    i: int,
    sp_frac: float,
) -> tuple[int, str, float, list[tuple[str, float, dict[str, Any], float, str, int]]]:
    """Shared causal v3 setup extractor used across live closed-bar & replay paths."""
    px = float(arr["cl"][i])
    e233_i = float(arr["e233"][i])
    d = -1 if px < e233_i else 1
    regime = "long" if d == 1 else "short"
    opp_reg = "short" if d == 1 else "long"
    atr_pct_i = float(arr["atr14"][i]) / max(px, 1e-9)
    min_sl_sp = sp_frac * 6.5
    min_floor = SL_FLOOR_BY_TF.get(tf_sec, 0.009) * (1.0 if tf_sec >= 7200 else 1.25)

    b_cur = bars[i]
    b_prev = bars[i - 1]
    b_vol = max(float(b_cur.get("vol", 0.0) or 0.0), 1e-12)
    bd_pct = (2.0 * float(b_cur.get("tbv", 0.5 * b_vol) or 0.0) - b_vol) / b_vol
    pv_vol = max(float(b_prev.get("vol", 0.0) or 0.0), 1e-12)
    bd_prev = (2.0 * float(b_prev.get("tbv", 0.5 * pv_vol) or 0.0) - pv_vol) / pv_vol

    piv_prev = arr["piv_walls"][i - 1] or []
    piv_cur = arr["piv_walls"][i] or []
    swp_aligned = float(arr["piv_swp_short"][i] if d == 1 else arr["piv_swp_long"][i])
    swp_counter = float(arr["piv_swp_long"][i] if d == 1 else arr["piv_swp_short"][i])
    swp_c_prev = float(arr["piv_swp_long"][i - 1] if d == 1 else arr["piv_swp_short"][i - 1])
    near_same_wall = [w for w in piv_cur if w["side"] == regime and abs(float(w["price"]) - px) / max(px, 1e-12) <= 0.018]
    near_opp_swept = [
        w for w in piv_prev
        if w["side"] == opp_reg and ((d == -1 and float(b_cur["l"]) <= float(w["price"])) or (d == 1 and float(b_cur["h"]) >= float(w["price"])))
    ]

    found: list[tuple[str, float, dict[str, Any], float, str, int]] = []
    if tf_name in ("4H", "2H", "1H") and (near_opp_swept or swp_aligned > 0.0) and (d * bd_pct > 0.04) and ((-d * float(arr["vwz2d_c"][i])) >= -1.80):
        sl_p = max(atr_pct_i * 2.5, min_sl_sp, min_floor)
        if sp_frac / max(sl_p, 1e-9) <= 0.16:
            w0 = near_opp_swept[0] if near_opp_swept else {"price": px, "side": opp_reg, "norm": max(0.5, min(1.0, swp_aligned)), "born": i}
            found.append(("PILLAR_CASCADE_MOM", sl_p, w0, px, "MARKET", tf_sec))

    if tf_name == "4H":
        has_purge = (float(arr["z_intra"][i]) <= -0.80) or (swp_counter > 0.0) or (swp_c_prev > 0.0) or ((float(arr["cg_b"][i]) if d == 1 else float(arr["cg_s"][i])) > 0.0)
        long_rec = d == 1 and min(float(arr["vwz2d_lo"][i]), float(arr["vwz2d_lo"][i - 1])) <= -1.85 and px > float(arr["cl"][i - 1]) and float(arr["clv"][i]) > -0.15
        short_rec = d == -1 and max(float(arr["vwz2d_hi"][i]), float(arr["vwz2d_hi"][i - 1])) >= 1.85 and px < float(arr["cl"][i - 1]) and float(arr["clv"][i]) < 0.15
        if has_purge and (long_rec or short_rec):
            sl_p = max(atr_pct_i * 3.0, min_sl_sp, min_floor)
            if sp_frac / max(sl_p, 1e-9) <= 0.16:
                w0 = near_same_wall[0] if near_same_wall else {"price": px * (1.0 - d * 0.01), "side": regime, "norm": 0.70, "born": i}
                found.append(("EXTREME_VWAP_LIQ_RECLAIM", sl_p, w0, px, "MARKET", tf_sec))

    if tf_name in ("4H", "2H", "1H"):
        rng_i = max(float(b_cur["h"]) - float(b_cur["l"]), 1e-12)
        poc_trap_i = (1.0 - (float(arr["poc"][i]) - float(b_cur["l"])) / rng_i) if d == 1 else ((float(arr["poc"][i]) - float(b_cur["l"])) / rng_i)
        zero_t = float(arr["zero_bot"][i] if d == 1 else arr["zero_top"][i])
        cg_al = float(arr["cg_b"][i] if d == 1 else arr["cg_s"][i])
        imb_al = float(arr["buy_imb"][i] - arr["sell_imb"][i]) * d
        confs = int(cg_al >= 1.0) + int(zero_t >= 1.0) + int(poc_trap_i >= 0.55) + int(d * bd_pct > 0.04 and d * bd_prev < -0.05) + int(imb_al >= 1.0)
        min_confs = 2 if tf_name == "4H" else 3
        stretch_req = 0.65 if tf_name == "4H" else 1.15
        if (((-d * float(arr["vwz2d_c"][i])) >= stretch_req) or ((-d * float(arr["vwz48"][i])) >= 1.05) or bool(near_same_wall)) and confs >= min_confs:
            sl_p = max(atr_pct_i * 3.0, min_sl_sp, min_floor)
            if sp_frac / max(sl_p, 1e-9) <= 0.16:
                ent_c = (px + 0.25 * max(0.0, float(b_cur["h"]) - px)) if d == -1 else (px - 0.25 * max(0.0, px - float(b_cur["l"])))
                w0 = near_same_wall[0] if near_same_wall else {"price": ent_c, "side": regime, "norm": 0.60, "born": i}
                found.append(("FP_CONFLUENCE_REV", sl_p, w0, ent_c, "LIMIT", tf_sec * 3))

    if tf_name in ("15m", "1H"):
        trap_ok = (d == -1 and float(b_prev["c"]) > float(b_prev["o"]) and bd_prev > 0.10 and px < float(b_prev["o"]) and d * bd_pct > 0.04) or (
            d == 1 and float(b_prev["c"]) < float(b_prev["o"]) and bd_prev < -0.10 and px > float(b_prev["o"]) and d * bd_pct > 0.04
        )
        if trap_ok:
            sl_p = max(atr_pct_i * 3.2, min_sl_sp, min_floor)
            if sp_frac / max(sl_p, 1e-9) <= 0.16:
                ent_t = (px + 0.35 * max(0.0, float(b_cur["h"]) - px)) if d == -1 else (px - 0.35 * max(0.0, px - float(b_cur["l"])))
                w0 = near_same_wall[0] if near_same_wall else {"price": ent_t, "side": regime, "norm": 0.45, "born": i}
                found.append(("FP_TRAP_SCALP", sl_p, w0, ent_t, "LIMIT", tf_sec * 4))

    rng_cur = max(float(b_cur["h"]) - float(b_cur["l"]), 1e-12)
    poc_trap_live = (1.0 - (float(arr["poc"][i]) - float(b_cur["l"])) / rng_cur) if d == 1 else ((float(arr["poc"][i]) - float(b_cur["l"])) / rng_cur)
    return d, regime, poc_trap_live, found


def evaluate_closed_candidates_v3(
    sym: str,
    tf_sec: int,
    bars: list[dict[str, Any]],
    oi_vals: list[float],
    now_ts: int | None = None,
    sp_bps: float | None = None,
    htf_bars: list[dict[str, Any]] | None = None,
    btc_ref: dict[str, np.ndarray] | None = None,
    bundle: dict[str, Any] | None = None,
    equity_usd: float = 2500.0,
    runner_mode: bool = False,
    universe_map: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate strictly closed candle with v3 36f/16x12 features, Pivot Liq, and 5-model E[R] scoring."""
    cutoff = int(now_ts if now_ts is not None else time.time())
    tf_name = TF_SEC_TO_NAME.get(tf_sec, f"{tf_sec}s")
    umap = universe_map or CORE_UNIVERSE
    meta = umap.get(sym, {"mt5": sym, "default_sp_bps": 20.0, "ttl_h": 96})
    sp_val = float(sp_bps if sp_bps is not None else meta["default_sp_bps"])
    sp_frac = sp_val / 10000.0
    mdl = bundle if bundle is not None else load_ensemble_v3()
    trail_rule = str((mdl or {}).get("exit_mode", "BE15_TP3"))
    is_shadow = (sym == "XAUUSDT") and not runner_mode

    closed = strip_forming_bars(bars, now_ts=cutoff, tf_sec=tf_sec)
    if len(closed) < 250:
        return [{
            "sym": sym, "mt5_symbol": meta["mt5"], "tf": tf_name, "tf_sec": tf_sec,
            "status": "INSUFFICIENT_BARS", "bars": len(closed), "trail_rule": trail_rule,
            "ml_pass": False, "shadow_observe": is_shadow, "vwz2d_c": 0.0, "z_doi1": 0.0,
            "vpin_rk": 0.5, "poc_trap": 0.5,
        }]

    n = len(closed)
    oi_trimmed = list(oi_vals[:n]) if len(oi_vals) >= n else (list(oi_vals) + [0.0] * (n - len(oi_vals)))
    arr = compute_unified_arrays(closed, oi_trimmed, btc_ref=btc_ref, tf_sec=tf_sec)
    i = n - 1
    px = float(arr["cl"][i])
    e233 = float(arr["e233"][i])
    cts_last = int(arr["cts"][i])
    bts_last = int(arr["ts"][i])
    closed_atr = float(arr["atr14"][i])
    walls_cur = arr["piv_walls"][i] or []

    d, regime, poc_trap_live, found = _extract_v3_setups_at(sym, tf_name, tf_sec, closed, arr, i, sp_frac)
    synth_wt = predict_tf_direct_liquidations(closed, oi_trimmed, tf_sec=tf_sec, oi_is_coin=True)
    htf_stack = 0.0
    htf_dir: int | None = None
    if htf_bars:
        htf_tf = 14400 if tf_sec < 14400 else 86400
        h_closed = strip_forming_bars(htf_bars, now_ts=cts_last, tf_sec=htf_tf)
        if len(h_closed) >= 235:
            h_cl = [float(b["c"]) for b in h_closed]
            h_e233 = ema_series(h_cl, 233)
            htf_dir = 1 if h_cl[-1] > h_e233[-1] else (-1 if h_cl[-1] < h_e233[-1] else 0)
            htf_stack = 1.0 if ((d > 0 and h_cl[-1] > h_e233[-1]) or (d < 0 and h_cl[-1] < h_e233[-1])) else -1.0
    wt_cont_cands = extract_wt_liq_cont_setups_at(
        sym, tf_name, tf_sec, closed, synth_wt, i, sp_frac, htf_dir=htf_dir, runner_mode=runner_mode,
    )
    if runner_mode:
        wt_cont_cands = list(wt_cont_cands) + extract_ema_shelf_liq_setups_at(
            sym, tf_name, tf_sec, closed, synth_wt, i, sp_frac, runner_mode=runner_mode,
        )

    fp_aligned = collect_causal_fp_signals(sym, closed[-160:], tf_sec, regime, cutoff, lookback_bars=3, walls=walls_cur)
    fp_tags = sorted({s["t"].upper() for s in fp_aligned})
    base_tele = {
        "vwz2d_c": round(float(arr["vwz2d_c"][i]), 3),
        "z_doi1": round(float(arr["z_doi1"][i]), 3),
        "vpin_rk": round(float(arr["vpin_rk"][i]), 3),
        "poc_trap": round(float(poc_trap_live), 3),
        "closed_atr": round(closed_atr, 6),
        "wt1": round(float(synth_wt["wt1"][i]), 3),
        "wt2": round(float(synth_wt["wt2"][i]), 3),
        "wt_hist": round(float(synth_wt["wt_hist"][i]), 3),
        "synth_long_usd": round(float(synth_wt["synth_l"][i]), 1),
        "synth_short_usd": round(float(synth_wt["synth_s"][i]), 1),
        "synth_long_rk": round(float(synth_wt["synth_l_rk"][i]), 4),
        "synth_short_rk": round(float(synth_wt["synth_s_rk"][i]), 4),
        "oi_fallback_rate": round(float(np.mean(synth_wt["oi_fallback_mask"][-min(len(closed), 24):])), 4) if "oi_fallback_mask" in synth_wt and len(synth_wt["oi_fallback_mask"]) else 0.0,
        "shadow_observe": is_shadow,
    }

    if not found and not wt_cont_cands:
        return [{
            "sym": sym, "mt5_symbol": meta["mt5"], "tf": tf_name, "tf_sec": tf_sec,
            "bar_ts": bts_last, "bar_close_ts": cts_last, "close": px, "ema233": round(e233, 6),
            "regime": regime, "side": regime, "status": "NO_WALL_MATCH", "trail_rule": trail_rule,
            "walls_count": len(walls_cur), "top_walls": walls_cur[:3],
            "fp_signals_aligned": fp_tags, "fp_confluence_count": len(fp_tags),
            "ml_prob": None, "expected_r": None, "ml_pass": False,
            **base_tele,
        }]

    r_mult = 5.0 if "CHANDELIER" in trail_rule.upper() else 3.0
    out_ready: list[dict[str, Any]] = []
    for setup_type, sl_pct, w_obj, entry, ord_type, ttl_s in found:
        sl = entry * (1.0 - d * sl_pct)
        tp = entry * (1.0 + d * r_mult * sl_pct)
        vec36, seq16 = extract_unified_features_at(arr, i, d, w_obj, sl_pct, sp_frac, mtf_stack=htf_stack)
        if mdl is not None and mdl.get("version") == "liq_fp_ensemble_v3":
            sc = score_setup_v3(vec36, seq16, mdl, setup_type=setup_type)
        else:
            sc = {"expected_r": 0.15, "er_thr": 0.05, "ml_pass": True, "confluence_votes": 5, "total_models": 5, "conv_mult": 1.0, "per_model": {}}
        tgt_usd, _, conv_mult = compute_er_target_risk_usd(equity_usd, sc["expected_r"], sc["er_thr"], 0.0)
        if fp_tags and tgt_usd > 0.0:
            eq_cap_v3 = min(25.0, float(equity_usd) * 0.01) if math.isfinite(float(equity_usd)) and float(equity_usd) > 0.0 else 0.0
            tgt_usd = round(min(eq_cap_v3, tgt_usd * 1.10), 2)
        out_ready.append({
            "sym": sym, "mt5_symbol": meta["mt5"], "tf": tf_name, "tf_sec": tf_sec,
            "setup_type": setup_type, "order_type": ord_type,
            "bar_ts": bts_last, "bar_close_ts": cts_last, "close": px, "ema233": round(e233, 6),
            "regime": regime, "side": regime, "entry": round(entry, 6), "sl": round(sl, 6), "tp": round(tp, 6),
            "sl_pct": round(sl_pct, 6), "r_mult": r_mult, "trail_rule": trail_rule,
            "norm": round(float(w_obj.get("norm", 0.50)), 4),
            "walls_count": len(walls_cur), "top_walls": walls_cur[:3],
            "fp_signals_aligned": fp_tags, "fp_confluence_count": len(fp_tags),
            "sp_bps": sp_val, "ttl_h": max(1, int(round(ttl_s / 3600))),
            **sc, "ml_prob": sc["expected_r"], "ml_thr": sc["er_thr"],
            "conviction_mult": conv_mult, "target_risk_usd": tgt_usd, "mtf_stack": htf_stack,
            **base_tele,
            "status": "SHADOW_OBSERVE" if is_shadow and sc["ml_pass"] else "READY_SETUP",
        })
    for wc in wt_cont_cands:
        tgt_usd, _, conv_mult = compute_er_target_risk_usd(equity_usd, wc["expected_r"], wc["er_thr"], 0.0)
        out_ready.append({
            "sym": sym, "mt5_symbol": meta["mt5"], "tf": tf_name, "tf_sec": tf_sec,
            "setup_type": wc["setup_type"], "order_type": wc["order_type"],
            "bar_ts": bts_last, "bar_close_ts": cts_last, "close": px, "ema233": round(e233, 6),
            "regime": wc["side"], "side": wc["side"],
            "entry": round(float(wc["entry"]), 6), "sl": round(float(wc["sl"]), 6), "tp": round(float(wc["tp"]), 6),
            "sl_pct": round(float(wc["sl_pct"]), 6), "r_mult": wc["r_mult"], "trail_rule": wc["trail_rule"],
            "norm": wc["norm"], "walls_count": len(walls_cur), "top_walls": walls_cur[:3],
            "fp_signals_aligned": fp_tags, "fp_confluence_count": len(fp_tags),
            "sp_bps": sp_val, "ttl_h": wc["ttl_h"],
            "expected_r": wc["expected_r"], "er_thr": wc["er_thr"], "ml_pass": wc.get("ml_pass", True),
            "ml_pass_label": wc.get("ml_pass_label", "RULE_BASED"),
            "signal_source": wc.get("signal_source", "RULE_BASED"),
            "confluence_votes": wc["confluence_votes"], "total_models": wc["total_models"],
            "per_model": wc["per_model"], "ml_prob": wc["expected_r"], "ml_thr": wc["er_thr"],
            "conviction_mult": conv_mult, "target_risk_usd": tgt_usd, "mtf_stack": htf_stack,
            **base_tele,
            "status": "SHADOW_OBSERVE" if is_shadow else "READY_SETUP",
        })
    return out_ready


def evaluate_closed_candidates_multi_tf(
    sym: str,
    tf_sec: int,
    bars: list[dict[str, Any]],
    oi_vals: list[float],
    now_ts: int | None = None,
    sp_bps: float | None = None,
    htf_bars: list[dict[str, Any]] | None = None,
    bundle: dict[str, Any] | None = None,
    equity_usd: float = 2466.0,
) -> list[dict[str, Any]]:
    """Evaluate strictly closed multi-TF candles (auto-routes to v3 when v3 ensemble supplied)."""
    if bundle is not None and bundle.get("version") == "liq_fp_ensemble_v3":
        return evaluate_closed_candidates_v3(
            sym, tf_sec, bars, oi_vals, now_ts=now_ts, sp_bps=sp_bps,
            htf_bars=htf_bars, bundle=bundle, equity_usd=equity_usd,
        )
    cutoff = int(now_ts if now_ts is not None else time.time())
    tf_name = TF_SEC_TO_NAME.get(tf_sec, f"{tf_sec}s")
    meta = CORE_UNIVERSE.get(sym, {"mt5": sym, "default_sp_bps": 20.0, "ttl_h": 96})
    sp_val = float(sp_bps if sp_bps is not None else meta["default_sp_bps"])
    sp_frac = sp_val / 10000.0
    closed = strip_forming_bars(bars, now_ts=cutoff, tf_sec=tf_sec)
    if len(closed) < 250:
        return [{"sym": sym, "mt5_symbol": meta["mt5"], "tf": tf_name, "tf_sec": tf_sec, "status": "INSUFFICIENT_BARS", "bars": len(closed), "trail_rule": "BE15_TP3", "ml_pass": False}]

    n = len(closed)
    oi_trimmed = list(oi_vals[:n]) if len(oi_vals) >= n else (list(oi_vals) + [0.0] * (n - len(oi_vals)))
    arr = compute_tf_arrays(closed, oi_trimmed)
    _, snaps = compute_causal_walls_4h(closed, oi_trimmed)
    i = n - 1
    px = float(arr["cl"][i])
    e233 = float(arr["e233"][i])
    d = -1 if px < e233 else 1
    regime = "long" if d == 1 else "short"
    opp_reg = "short" if d == 1 else "long"
    cts_last = int(arr["cts"][i])
    bts_last = int(arr["ts"][i])
    med_tr14 = float(np.median(arr["tr_pct"][max(0, i - 14) : i + 1]))
    atr_mult = 2.5 if tf_sec == 14400 else (3.2 if tf_sec == 3600 else 3.5)
    min_floor = SL_FLOOR_BY_TF.get(tf_sec, 0.0045) * (1.0 if tf_sec == 14400 else 1.25)
    sl_pct = max(med_tr14 * atr_mult, min_floor, sp_frac * 6.5)

    htf_stack = 0.0
    if htf_bars:
        htf_tf = 14400 if tf_sec < 14400 else 86400
        h_closed = strip_forming_bars(htf_bars, now_ts=cts_last, tf_sec=htf_tf)
        if len(h_closed) >= 235:
            h_cl = [float(b["c"]) for b in h_closed]
            h_e233 = ema_series(h_cl, 233)
            htf_stack = 1.0 if ((d > 0 and h_cl[-1] > h_e233[-1]) or (d < 0 and h_cl[-1] < h_e233[-1])) else -1.0

    b_cur = closed[i]
    b_prev = closed[i - 1]
    b_vol = max(float(b_cur.get("vol", 0.0) or 0.0), 1e-12)
    bd_pct = (2.0 * float(b_cur.get("tbv", 0.5 * b_vol) or 0.0) - b_vol) / b_vol
    doi6 = (float(arr["oi"][i]) - float(arr["oi"][max(0, i - 6)])) / max(float(arr["oi"][max(0, i - 6)]), 1e-12)
    ext = extract_1m_fp_extras(closed, arr, i, d, tf_sec)
    mdl = bundle if bundle is not None else load_ensemble()

    walls_cur = snaps[i] or []
    fp_aligned = collect_causal_fp_signals(sym, closed[-160:], tf_sec, regime, cutoff, lookback_bars=3, walls=walls_cur)
    fp_tags = sorted({s["t"].upper() for s in fp_aligned})

    candidates: list[tuple[str, dict[str, Any], float, str]] = []
    # 1) WALL_LIM (4H only - cleanest structural liquidity magnet)
    if tf_name == "4H":
        wlist = [w for w in walls_cur if w["side"] == regime and float(w.get("norm", 0.0)) >= 0.50]
        if wlist:
            ent_w = float(wlist[0]["price"])
            dist_w = d * (px - ent_w) / max(px, 1e-12)
            if 0.004 <= dist_w <= 0.06:
                candidates.append(("WALL_LIM", wlist[0], ent_w, "LIMIT"))

    # 2) CASCADE_MOM (4H, 1H)
    if tf_name in ("4H", "1H") and (d * bd_pct > 0.05) and (doi6 > 0.002):
        for wo in (snaps[i - 1] or []):
            if wo["side"] == opp_reg and ((d == -1 and float(b_cur["l"]) <= float(wo["price"])) or (d == 1 and float(b_cur["h"]) >= float(wo["price"]))):
                candidates.append(("CASCADE_MOM", wo, px, "MARKET"))
                break

    # 3) FP_TRAP (15m, 1H)
    if tf_name in ("15m", "1H"):
        pv_vol = max(float(b_prev.get("vol", 0.0) or 0.0), 1e-12)
        bd_prev = (2.0 * float(b_prev.get("tbv", 0.5 * pv_vol) or 0.0) - pv_vol) / pv_vol
        is_trap = (
            (d == -1 and float(b_prev["c"]) > float(b_prev["o"]) and bd_prev > 0.10 and px < float(b_prev["o"]) and d * bd_pct > 0.04)
            or (d == 1 and float(b_prev["c"]) < float(b_prev["o"]) and bd_prev < -0.10 and px > float(b_prev["o"]) and d * bd_pct > 0.04)
        )
        if is_trap:
            ent_t = (px + 0.35 * (float(b_prev["h"]) - px)) if d == -1 else (px - 0.35 * (px - float(b_prev["l"])))
            nw = [w for w in walls_cur if w["side"] == regime and abs(float(w["price"]) - ent_t) / max(ent_t, 1e-12) <= 0.015]
            fw = {"price": ent_t, "side": regime, "norm": float(nw[0]["norm"]) if nw else 0.40, "born": i}
            candidates.append(("FP_TRAP", fw, ent_t, "LIMIT"))

    if not candidates:
        return [{
            "sym": sym, "mt5_symbol": meta["mt5"], "tf": tf_name, "tf_sec": tf_sec,
            "bar_ts": bts_last, "bar_close_ts": cts_last, "close": px, "ema233": round(e233, 6),
            "regime": regime, "side": regime, "status": "NO_WALL_MATCH", "trail_rule": "BE15_TP3",
            "walls_count": len(walls_cur), "top_walls": walls_cur[:3],
            "fp_signals_aligned": fp_tags, "fp_confluence_count": len(fp_tags),
            "ml_prob": None, "ml_pass": False,
        }]

    out_ready: list[dict[str, Any]] = []
    for setup_type, w_obj, entry, ord_type in candidates:
        sl = entry * (1.0 - d * sl_pct)
        tp = entry * (1.0 + d * 3.0 * sl_pct)
        f22 = extract_feature_vector(arr, i, d, w_obj, sl_pct, sp_frac, mtf_stack=htf_stack)
        f28 = f22 + ext
        if mdl is not None:
            sc = score_setup(f28, mdl, setup_type=setup_type)
        else:
            sc = {"ml_prob": 0.65, "p_lr": 0.65, "p_lgb": 0.65, "ml_thr": 0.40, "ml_pass": True}
        tgt_usd, _, conv_mult = compute_target_risk_usd(equity_usd, sc["ml_prob"], sc["ml_thr"], 0.0)
        if fp_tags and tgt_usd > 0.0:
            eq_cap_v2 = min(25.0, float(equity_usd) * 0.01) if math.isfinite(float(equity_usd)) and float(equity_usd) > 0.0 else 0.0
            tgt_usd = round(min(eq_cap_v2, tgt_usd * 1.15), 2)
        out_ready.append({
            "sym": sym, "mt5_symbol": meta["mt5"], "tf": tf_name, "tf_sec": tf_sec,
            "setup_type": setup_type, "order_type": ord_type,
            "bar_ts": bts_last, "bar_close_ts": cts_last, "close": px, "ema233": round(e233, 6),
            "regime": regime, "side": regime, "entry": round(entry, 6), "sl": round(sl, 6), "tp": round(tp, 6),
            "sl_pct": round(sl_pct, 6), "r_mult": 3.0, "trail_rule": "BE15_TP3",
            "norm": round(float(w_obj.get("norm", 0.40)), 4),
            "walls_count": len(walls_cur), "top_walls": walls_cur[:3],
            "fp_signals_aligned": fp_tags, "fp_confluence_count": len(fp_tags),
            "sp_bps": sp_val, "ttl_h": int(meta.get("ttl_h", 96)),
            **sc, "conviction_mult": conv_mult, "target_risk_usd": tgt_usd, "mtf_stack": htf_stack,
            "status": "READY_SETUP",
        })
    return out_ready


def evaluate_closed_multi_tf_setup(
    sym: str,
    tf_sec: int,
    bars: list[dict[str, Any]],
    oi_vals: list[float],
    now_ts: int | None = None,
    sp_bps: float | None = None,
    htf_bars: list[dict[str, Any]] | None = None,
    bundle: dict[str, Any] | None = None,
    equity_usd: float = 2466.0,
) -> dict[str, Any]:
    """Evaluate strictly closed multi-TF candles, returning highest-priority setup or fallback wall status."""
    cands = evaluate_closed_candidates_multi_tf(
        sym, tf_sec, bars, oi_vals, now_ts=now_ts, sp_bps=sp_bps, htf_bars=htf_bars, bundle=bundle, equity_usd=equity_usd,
    )
    ready = [c for c in cands if c.get("status") == "READY_SETUP"]
    if ready:
        ready.sort(key=lambda c: (bool(c.get("ml_pass")), float(c.get("ml_prob") or 0.0)), reverse=True)
        return ready[0]
    # Preserve base wall-only diagnostics on synthetic tests when norm < 0.50
    base = evaluate_closed_4h_setup(sym, bars, oi_vals, now_ts=now_ts, sp_bps=sp_bps, tf_sec=tf_sec)
    if base.get("status") == "READY_SETUP":
        tf_name = TF_SEC_TO_NAME.get(tf_sec, f"{tf_sec}s")
        entry = float(base["entry"])
        sl = float(base["sl"])
        d = 1 if base["side"] == "long" else -1
        tp_3r = entry + d * 3.0 * abs(entry - sl)
        closed = strip_forming_bars(bars, now_ts=now_ts, tf_sec=tf_sec)
        n = len(closed)
        oi_trimmed = list(oi_vals[:n]) if len(oi_vals) >= n else (list(oi_vals) + [0.0] * (n - len(oi_vals)))
        arr = compute_tf_arrays(closed, oi_trimmed)
        top_w = base["top_walls"][0] if base.get("top_walls") else {"price": entry, "norm": base["norm"], "born": max(0, n - 2)}
        sp_frac = float(sp_bps if sp_bps is not None else CORE_UNIVERSE.get(sym, {}).get("default_sp_bps", 20.0)) / 10000.0
        f22 = extract_feature_vector(arr, n - 1, d, top_w, float(base["sl_pct"]), sp_frac, mtf_stack=0.0)
        f28 = f22 + extract_1m_fp_extras(closed, arr, n - 1, d, tf_sec)
        mdl = bundle if bundle is not None else load_ensemble()
        sc = score_setup(f28, mdl, setup_type="WALL_LIM") if mdl is not None else {"ml_prob": 0.65, "p_lr": 0.65, "p_lgb": 0.65, "ml_thr": 0.43, "ml_pass": True}
        tgt_usd, _, conv_mult = compute_target_risk_usd(equity_usd, sc["ml_prob"], sc["ml_thr"], 0.0)
        return {**base, "tf": tf_name, "tf_sec": tf_sec, "setup_type": "WALL_LIM", "order_type": "LIMIT", "tp": tp_3r, "r_mult": 3.0, "trail_rule": "BE15_TP3", **sc, "conviction_mult": conv_mult, "target_risk_usd": tgt_usd, "fp_signals_aligned": [], "fp_confluence_count": 0}
    return cands[0]


_ORIG_EVALUATE_MTF = evaluate_closed_multi_tf_setup


def _http_get_json(url: str, timeout: float = 8.0) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "TradingStrategies-Liq4H/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


_ORIG_HTTP_GET_JSON = _http_get_json
_FAPI_UNREACHABLE_UNTIL: float = 0.0


_MT5_PARQUET_ALIASES: dict[str, tuple[str, ...]] = {
    "AAVEUSDT": ("AVEUSD.p", "AAVEUSD.p"),
    "ADAUSDT": ("ADAUSD.p", "ADAUSD.pi"),
    "ATOMUSDT": ("ATMUSD.p", "ATOMUSD.p"),
    "AU200USDT": ("AU200.p",),
    "AVAXUSDT": ("AVXUSD.p", "AVAXUSD.p"),
    "BCHUSDT": ("BCHUSD.p", "BCHUSD.pi"),
    "BNBUSDT": ("BNBUSD.p", "BNBUSD.pi"),
    "BTCUSDT": ("BTCUSD.pi", "BTCUSD.p", "BTCUSD"),
    "BZUSDT": ("UKBRENT.p", "USWTI.p"),
    "CHINA50USDT": ("CHINA50.p",),
    "CLUSDT": ("USWTI.p", "USOUSD.pi", "UKBRENT.p"),
    "COPPERUSDT": ("COPPER.p",),
    "DASHUSDT": ("DSHUSD.p", "DSHUSD.pi"),
    "DJ30USDT": ("DJ30.p",),
    "DOGEUSDT": ("DOGUSD.p", "DOGUSD", "DOGEUSD.p"),
    "DOTUSDT": ("DOTUSD.pi", "DOTUSD.p"),
    "ETHUSDT": ("ETHUSD.pi", "ETHUSD.p", "ETHUSD"),
    "FILUSDT": ("FILUSD.p", "FILUSD.pi"),
    "FR40USDT": ("FR40.p",),
    "GAUUSDUSDT": ("GAUUSD.pi", "GAUUSD.p"),
    "GER40USDT": ("GER40.p",),
    "GRTUSDT": ("GRTUSD.p", "GRTUSD.pi"),
    "HK50USDT": ("HK50.p",),
    "JP225USDT": ("JP225.p",),
    "LINKUSDT": ("LNKUSD.p", "LINKUSD.p"),
    "LTCUSDT": ("LTCUSD.pi", "LTCUSD.p"),
    "NAS100USDT": ("NAS100.p",),
    "NATGASUSDT": ("GAS.p",),
    "NDX100USDT": ("NAS100.p",),
    "NEARUSDT": ("NERUSD.p", "NEARUSD.p"),
    "NEOUSDT": ("NEOUSD.p", "NEOUSD.pi"),
    "NETH25USDT": ("NETH25.p",),
    "SOLUSDT": ("SOLUSD.p", "SOLUSD.pi"),
    "SP500USDT": ("SP500.p",),
    "SPX500USDT": ("SP500.p",),
    "STOXX50USDT": ("STOXX50.p",),
    "SWISS20USDT": ("SWISS20.p",),
    "UK100USDT": ("UK100.p",),
    "UKBRENTUSDT": ("UKBRENT.p",),
    "UNIUSDT": ("UNIUSD.p", "UNIUSD.pi"),
    "US2000USDT": ("US2000.p",),
    "USDCNHUSDT": ("USDCNH.pi", "USDCNH.p"),
    "USWTIUSDT": ("USWTI.p",),
    "VETUSDT": ("VETUSD.p", "VETUSD.pi"),
    "XAGUSDT": ("XAGUSD.pi", "XAGUSD.p"),
    "XAUUSDT": ("XAUUSD.pi", "XAUUSD.p"),
    "XLMUSDT": ("XLMUSD.p", "XLMUSD.pi"),
    "XMRUSDT": ("XMRUSD.p", "XMRUSD.pi"),
    "XPDUSDT": ("XPDUSD.pi", "XPDUSD.p"),
    "XPTUSDT": ("XPTUSD.pi", "XPTUSD.p"),
    "XRPUSDT": ("XRPUSD.pi", "XRPUSD.p"),
    "YFIUSDT": ("YFIUSD.p", "YFIUSD.pi"),
    "ZECUSDT": ("ZECUSD.p", "ZECUSD.pi"),
    "ZRXUSDT": ("ZRXUSD.p", "ZRXUSD.pi"),
}


_PARQUET_SLICE_LOCK = threading.Lock()
_PARQUET_SLICE_CACHE: dict[tuple, tuple[dict[int, dict[str, Any]], dict[int, float], dict[int, float], dict[int, float], dict[int, float], dict[int, float]]] = {}


def _parquet_file_sig(paths: tuple[Path | None, ...]) -> tuple:
    sig = []
    for p in paths:
        if p is not None and p.exists():
            try:
                st = p.stat()
                sig.append((p.name, st.st_mtime_ns, st.st_size))
            except OSError:
                sig.append((p.name, 0, 0))
    return tuple(sig)


def fetch_closed_tf_bars_and_oi(
    bsym: str,
    tf_sec: int = TF_SEC_4H,
    days: int = 60,
    use_live_rest: bool = True,
    now_ts: int | None = None,
) -> tuple[list[dict[str, Any]], list[float]]:
    """Stitch local parquets + Binance closed REST candles/OI/L-S/funding for any TF (zero forming bar)."""
    cutoff = int(now_ts if now_ts is not None else time.time())
    itv = BINANCE_ITV_BY_SEC.get(tf_sec, "4h")
    from historical_data.paths import (
        BINANCE_DIR,
        MT5_DIR,
        agg_tail_path,
        funding_path,
        klines_path,
        metrics_full_path,
        orderflow_tf_path,
    )

    kf = klines_path(bsym, "1M", base_dir=BINANCE_FP_DIR)
    af = agg_tail_path(bsym, base_dir=BINANCE_FP_DIR)
    mf = metrics_full_path(bsym, base_dir=BINANCE_FP_DIR)
    ff = funding_path(bsym, base_dir=BINANCE_FP_DIR)

    bars_map: dict[int, dict[str, Any]] = {}
    oi_map: dict[int, float] = {}
    oi_min_map: dict[int, float] = {}
    tls_map: dict[int, float] = {}
    gls_map: dict[int, float] = {}
    fr_map: dict[int, float] = {}

    tf_tag = {300: "5M", 900: "15M", 3600: "1H", 7200: "2H", 14400: "4H"}.get(tf_sec, "4H")
    cache_fp = orderflow_tf_path(bsym, tf_tag, base_dir=BINANCE_FP_DIR)
    cache_4h = orderflow_tf_path(bsym, "4H", base_dir=BINANCE_FP_DIR)
    mt5_pq: Path | None = None
    if BINANCE_FP_DIR == BINANCE_DIR:
        u_spec = build_expanded_universe().get(bsym, {})
        cands_mt5 = list(_MT5_PARQUET_ALIASES.get(bsym, ())) + list(u_spec.get("mt5_candidates") or ())
        mt5_tf_dir = MT5_DIR / tf_tag
        if mt5_tf_dir.is_dir():
            for cand in cands_mt5:
                cand_p = mt5_tf_dir / f"{cand}.parquet"
                if cand_p.exists():
                    mt5_pq = cand_p
                    break

    file_sig = _parquet_file_sig((kf, af, mf, ff, cache_fp, cache_4h, mt5_pq))
    cache_key = (bsym, tf_sec, days, str(BINANCE_FP_DIR), file_sig)
    cached_slice = None
    if file_sig:
        with _PARQUET_SLICE_LOCK:
            cached_slice = _PARQUET_SLICE_CACHE.get(cache_key)

    if cached_slice is not None:
        c_bars, c_oi, c_oim, c_tls, c_gls, c_fr = cached_slice
        bars_map = {k: dict(v) for k, v in c_bars.items()}
        oi_map = dict(c_oi)
        oi_min_map = dict(c_oim)
        tls_map = dict(c_tls)
        gls_map = dict(c_gls)
        fr_map = dict(c_fr)
    elif file_sig:
        con = duckdb.connect()
        try:
            con.execute("SET memory_limit='256MB'; SET threads=2;")
            max_t_pq = 0
            if kf.exists():
                max_t_pq = int(con.execute(f'SELECT MAX(bar_1m) FROM "{kf}"').fetchone()[0] or 0)
            elif cache_fp.exists():
                max_t_pq = int(con.execute(f'SELECT MAX(ts) FROM "{cache_fp}"').fetchone()[0] or 0)
            elif mt5_pq is not None and mt5_pq.exists():
                max_t_pq = int(con.execute(f'SELECT MAX(timestamp) FROM "{mt5_pq}"').fetchone()[0] or 0)
            elif mf.exists():
                max_t_pq = int(con.execute(f'SELECT MAX(ts) FROM "{mf}"').fetchone()[0] or 0)
            elif ff.exists():
                max_t_pq = int(con.execute(f'SELECT MAX(ts) FROM "{ff}"').fetchone()[0] or 0)
            anchor_pq = min(cutoff, max_t_pq) if max_t_pq > 0 else cutoff
            min_t = max(0, anchor_pq - days * 86400)

            if kf.exists() and af.exists():
                rows = con.execute(f"""
                    WITH k1 AS (SELECT bar_1m, open, high, low, close, volume AS vol, taker_buy_vol AS tbv, volume * close AS qv FROM "{kf}" WHERE bar_1m >= {min_t}),
                    a1 AS (SELECT bar_1m, FIRST(open) AS open, MAX(high) AS high, MIN(low) AS low, LAST(close) AS close, SUM(buy_qty + sell_qty) AS vol, SUM(buy_qty) AS tbv, SUM(buy_usd + sell_usd) AS qv FROM "{af}" WHERE bar_1m >= {min_t} GROUP BY bar_1m)
                    SELECT CAST(FLOOR(bar_1m / {tf_sec}) * {tf_sec} AS BIGINT) AS ts,
                           FIRST(open ORDER BY bar_1m), MAX(high), MIN(low), LAST(close ORDER BY bar_1m), SUM(qv), SUM(vol), SUM(tbv)
                    FROM (
                        SELECT * FROM a1 UNION ALL SELECT * FROM k1 WHERE bar_1m < (SELECT COALESCE(MIN(bar_1m), 9999999999) FROM a1)
                    ) GROUP BY 1 ORDER BY 1
                """).fetchall()
                for r in rows:
                    bts = int(r[0])
                    bars_map[bts] = {
                        "ts": bts, "close_ts": bts + tf_sec, "time": bts,
                        "o": float(r[1]), "h": float(r[2]), "l": float(r[3]), "c": float(r[4]),
                        "open": float(r[1]), "high": float(r[2]), "low": float(r[3]), "close": float(r[4]),
                        "qvol": float(r[5] or 0.0), "vol": float(r[6] or 0.0), "tbv": float(r[7] or 0.0),
                    }
            elif kf.exists():
                rows = con.execute(f"""
                    SELECT CAST(FLOOR(bar_1m / {tf_sec}) * {tf_sec} AS BIGINT) AS ts,
                           FIRST(open ORDER BY bar_1m), MAX(high), MIN(low), LAST(close ORDER BY bar_1m),
                           SUM(volume * close), SUM(volume), SUM(taker_buy_vol)
                    FROM "{kf}" WHERE bar_1m >= {min_t} GROUP BY 1 ORDER BY 1
                """).fetchall()
                for r in rows:
                    bts = int(r[0])
                    bars_map[bts] = {
                        "ts": bts, "close_ts": bts + tf_sec, "time": bts,
                        "o": float(r[1]), "h": float(r[2]), "l": float(r[3]), "c": float(r[4]),
                        "open": float(r[1]), "high": float(r[2]), "low": float(r[3]), "close": float(r[4]),
                        "qvol": float(r[5] or 0.0), "vol": float(r[6] or 0.0), "tbv": float(r[7] or 0.0),
                    }

            # Overlay CoinGlass Footprint cached features (4H/2H/1H/15M) cleanly for exact train/live alignment
            if tf_sec in (900, 3600, 7200, 14400) and cache_fp.exists():
                try:
                    avail_cols = {
                        str(c_row[0])
                        for c_row in con.execute(f'DESCRIBE SELECT * FROM "{cache_fp}"').fetchall()
                    }
                    fp_cols = (
                        "poc, zero_top, zero_bot, buy_imb, sell_imb, cg_abs_b, cg_abs_s, cg_div_b, cg_div_s, "
                        "cg_exh_b, cg_exh_s, cg_trap_b, cg_trap_s, cg_sdiv_b, cg_sdiv_s, vpin_rank, vwz48, fund_bp"
                    )
                    extra_oi_cols = [c_n for c_n in ("oi_coin", "top_ls", "global_ls") if c_n in avail_cols]
                    sel_extra = (", " + ", ".join(extra_oi_cols)) if extra_oi_cols else ""
                    crows = con.execute(
                        f'SELECT ts, end_ts, o, h, l, c, v, bv, {fp_cols}{sel_extra} FROM "{cache_fp}" WHERE ts >= {min_t} ORDER BY ts'
                    ).fetchdf()
                    for r in crows.itertuples(index=False):
                        bt = int(r.ts)
                        cur = bars_map.get(bt) or {
                            "ts": bt, "close_ts": int(r.end_ts), "time": bt,
                            "o": float(r.o), "h": float(r.h), "l": float(r.l), "c": float(r.c),
                            "open": float(r.o), "high": float(r.h), "low": float(r.l), "close": float(r.c),
                            "qvol": float(r.v) * float(r.c), "vol": float(r.v), "tbv": float(r.bv),
                        }
                        cur.update({
                            "poc": float(r.poc), "zero_top": bool(r.zero_top), "zero_bot": bool(r.zero_bot),
                            "buy_imb": int(r.buy_imb), "sell_imb": int(r.sell_imb),
                            "cg_abs_b": bool(r.cg_abs_b), "cg_abs_s": bool(r.cg_abs_s),
                            "cg_div_b": bool(r.cg_div_b), "cg_div_s": bool(r.cg_div_s),
                            "cg_exh_b": bool(r.cg_exh_b), "cg_exh_s": bool(r.cg_exh_s),
                            "cg_trap_b": bool(r.cg_trap_b), "cg_trap_s": bool(r.cg_trap_s),
                            "cg_sdiv_b": bool(r.cg_sdiv_b), "cg_sdiv_s": bool(r.cg_sdiv_s),
                            "vpin_rank": float(r.vpin_rank) if r.vpin_rank == r.vpin_rank else None,
                            "vwz48": float(r.vwz48) if r.vwz48 == r.vwz48 else None,
                        })
                        bars_map[bt] = cur
                        if hasattr(r, "oi_coin") and r.oi_coin == r.oi_coin and float(r.oi_coin or 0.0) > 0.0:
                            oi_v = float(r.oi_coin)
                            oi_map[bt] = oi_v
                            oi_min_map[bt] = oi_v
                        if hasattr(r, "top_ls") and r.top_ls == r.top_ls and float(r.top_ls or 0.0) > 0.0:
                            tls_map[bt] = float(r.top_ls)
                        if hasattr(r, "global_ls") and r.global_ls == r.global_ls and float(r.global_ls or 0.0) > 0.0:
                            gls_map[bt] = float(r.global_ls)
                        if hasattr(r, "fund_bp") and r.fund_bp == r.fund_bp:
                            fr_map[bt] = float(r.fund_bp) / 10000.0
                except Exception:
                    pass
            elif (not bars_map) and tf_sec >= 28800 and tf_sec % 14400 == 0 and cache_4h.exists():
                # Synthesize HTF (e.g. D1 = 86400s) from tracked 4H footprint cache when 1m parquet is absent
                try:
                    drows = con.execute(f"""
                        SELECT CAST(FLOOR(ts / {tf_sec}) * {tf_sec} AS BIGINT) AS bts,
                               FIRST(o ORDER BY ts), MAX(h), MIN(l), LAST(c ORDER BY ts),
                               SUM(v * c), SUM(v), SUM(bv)
                        FROM "{cache_4h}" WHERE ts >= {min_t} GROUP BY 1 ORDER BY 1
                    """).fetchall()
                    for r in drows:
                        bts = int(r[0])
                        bars_map[bts] = {
                            "ts": bts, "close_ts": bts + tf_sec, "time": bts,
                            "o": float(r[1]), "h": float(r[2]), "l": float(r[3]), "c": float(r[4]),
                            "open": float(r[1]), "high": float(r[2]), "low": float(r[3]), "close": float(r[4]),
                            "qvol": float(r[5] or 0.0), "vol": float(r[6] or 0.0), "tbv": float(r[7] or 0.0),
                        }
                except Exception:
                    pass

            # Fallback to canonical MT5 timeframe parquet (1H/15M/4H) when Binance footprint cache is absent
            if (not bars_map) and mt5_pq is not None and mt5_pq.exists():
                try:
                    m_rows = con.execute(f"""
                        SELECT CAST(FLOOR(timestamp / {tf_sec}) * {tf_sec} AS BIGINT) AS bts,
                               FIRST(open ORDER BY timestamp), MAX(high), MIN(low), LAST(close ORDER BY timestamp),
                               SUM(COALESCE(NULLIF(real_volume, 0), tick_volume, 1))
                        FROM "{mt5_pq}" WHERE timestamp >= {min_t} GROUP BY 1 ORDER BY 1
                    """).fetchall()
                    for r in m_rows:
                        bts = int(r[0])
                        cl_v = float(r[4])
                        vol_v = max(1.0, float(r[5] or 1.0))
                        # Causal CLV-weighted taker-buy proxy when raw aggTrades are unavailable
                        hi_v, lo_v = float(r[2]), float(r[3])
                        clv_share = ((cl_v - lo_v) / (hi_v - lo_v)) if hi_v > lo_v else 0.5
                        tbv_est = vol_v * (0.35 + 0.30 * max(0.0, min(1.0, clv_share)))
                        bars_map[bts] = {
                            "ts": bts, "close_ts": bts + tf_sec, "time": bts,
                            "o": float(r[1]), "h": hi_v, "l": lo_v, "c": cl_v,
                            "open": float(r[1]), "high": hi_v, "low": lo_v, "close": cl_v,
                            "qvol": vol_v * cl_v, "vol": vol_v, "tbv": tbv_est,
                        }
                except Exception:
                    pass

            # Causally project completed 4H OI/L-S snapshots onto sub-4H bars when 5m metrics parquet is absent
            if (not oi_map) and tf_sec < 14400 and cache_4h.exists():
                try:
                    avail_4h = {str(c_r[0]) for c_r in con.execute(f'DESCRIBE SELECT * FROM "{cache_4h}"').fetchall()}
                    if "oi_coin" in avail_4h:
                        o4_rows = con.execute(
                            f'SELECT end_ts, oi_coin, top_ls, global_ls FROM "{cache_4h}" WHERE ts >= {min_t - 28800} AND oi_coin > 0 ORDER BY ts'
                        ).fetchall()
                        for r4 in o4_rows:
                            # end_ts is when the 4H snapshot closed; earliest sub-4H bar ending at end_ts is end_ts - tf_sec
                            known_bt = int(r4[0]) - tf_sec
                            oi_v4 = float(r4[1])
                            oi_map[known_bt] = oi_v4
                            oi_min_map[known_bt] = oi_v4
                            if r4[2] and float(r4[2]) > 0:
                                tls_map[known_bt] = float(r4[2])
                            if r4[3] and float(r4[3]) > 0:
                                gls_map[known_bt] = float(r4[3])
                except Exception:
                    pass
            if mf.exists():
                mrows = con.execute(f"""
                    SELECT CAST(FLOOR(ts / {tf_sec}) * {tf_sec} AS BIGINT) AS bts,
                           LAST(oi_coin ORDER BY ts), MIN(oi_coin), LAST(top_ls ORDER BY ts), LAST(global_ls ORDER BY ts)
                    FROM "{mf}" WHERE ts >= {min_t - tf_sec} AND oi_coin > 0 GROUP BY 1 ORDER BY 1
                """).fetchall()
                for r in mrows:
                    bt = int(r[0])
                    oi_map[bt] = float(r[1])
                    oi_min_map[bt] = float(r[2] or r[1])
                    if r[3]:
                        tls_map[bt] = float(r[3])
                    if r[4]:
                        gls_map[bt] = float(r[4])
            if ff.exists():
                frows = con.execute(f"""
                    SELECT CAST(FLOOR(ts / {tf_sec}) * {tf_sec} AS BIGINT) AS bts, LAST(funding_rate ORDER BY ts)
                    FROM "{ff}" WHERE ts >= {min_t - 28800} GROUP BY 1 ORDER BY 1
                """).fetchall()
                for r in frows:
                    fr_map[int(r[0])] = float(r[1] or 0.0)
        finally:
            con.close()
        if max_t_pq > 0 and anchor_pq == max_t_pq:
            with _PARQUET_SLICE_LOCK:
                if len(_PARQUET_SLICE_CACHE) >= 96:
                    _PARQUET_SLICE_CACHE.pop(next(iter(_PARQUET_SLICE_CACHE)), None)
                _PARQUET_SLICE_CACHE[cache_key] = (
                    {k: dict(v) for k, v in bars_map.items()},
                    dict(oi_map),
                    dict(oi_min_map),
                    dict(tls_map),
                    dict(gls_map),
                    dict(fr_map),
                )

    global _FAPI_UNREACHABLE_UNTIL
    live_rest_allowed = bool(use_live_rest)
    if live_rest_allowed and (_http_get_json is _ORIG_HTTP_GET_JSON) and (BINANCE_FP_DIR == BINANCE_DIR):
        if time.monotonic() < _FAPI_UNREACHABLE_UNTIL and bars_map:
            live_rest_allowed = False

    if live_rest_allowed:
        rest_ok = True
        try:
            lim = 500 if tf_sec <= 3600 else 360
            kl = _http_get_json(f"{FAPI_BASE}/fapi/v1/klines?symbol={bsym}&interval={itv}&limit={lim}", timeout=8.0)
            for k in kl:
                bts = int(k[0]) // 1000
                close_s = (int(k[6]) + 1) // 1000
                if close_s <= cutoff:
                    bars_map[bts] = {
                        **(bars_map.get(bts) or {}),
                        "ts": bts, "close_ts": close_s, "time": bts,
                        "o": float(k[1]), "h": float(k[2]), "l": float(k[3]), "c": float(k[4]),
                        "open": float(k[1]), "high": float(k[2]), "low": float(k[3]), "close": float(k[4]),
                        "qvol": float(k[7]), "vol": float(k[5]), "tbv": float(k[9]),
                    }
        except Exception as exc:
            rest_ok = False
            if (_http_get_json is _ORIG_HTTP_GET_JSON) and (BINANCE_FP_DIR == BINANCE_DIR) and bars_map:
                _FAPI_UNREACHABLE_UNTIL = time.monotonic() + 60.0
        for ep, target_mp, key in (
            (f"/futures/data/openInterestHist?symbol={bsym}&period={itv}&limit=200", oi_map, "sumOpenInterest"),
            (f"/futures/data/topLongShortPositionRatio?symbol={bsym}&period={itv}&limit=100", tls_map, "longShortRatio"),
            (f"/futures/data/globalLongShortAccountRatio?symbol={bsym}&period={itv}&limit=100", gls_map, "longShortRatio"),
        ):
            if not rest_ok and (_http_get_json is _ORIG_HTTP_GET_JSON) and (BINANCE_FP_DIR == BINANCE_DIR) and bars_map:
                break
            try:
                rows_j = _http_get_json(f"{FAPI_BASE}{ep}", timeout=6.0)
                for row in rows_j:
                    bts = (int(row["timestamp"]) // 1000 // tf_sec) * tf_sec
                    v_f = float(row.get(key) or 0.0)
                    if v_f > 0:
                        target_mp[bts] = v_f
            except Exception:
                pass
        try:
            frows_j = _http_get_json(f"{FAPI_BASE}/fapi/v1/fundingRate?symbol={bsym}&limit=100", timeout=6.0)
            for row in frows_j:
                bts = (int(row["fundingTime"]) // 1000 // tf_sec) * tf_sec
                fr_map[bts] = float(row.get("fundingRate") or 0.0)
        except Exception:
            pass

    bars = strip_forming_bars([bars_map[k] for k in sorted(bars_map.keys())], now_ts=cutoff, tf_sec=tf_sec)
    oi_vals: list[float] = []
    last_oi, last_tls, last_gls, last_fr = 0.0, 1.0, 1.0, 0.0
    drops_pct: list[float] = []
    for b in bars:
        bt = b["ts"]
        prev_oi_v = last_oi
        if oi_map.get(bt, 0.0) > 0:
            last_oi = oi_map[bt]
        if tls_map.get(bt, 0.0) > 0:
            last_tls = tls_map[bt]
        if gls_map.get(bt, 0.0) > 0:
            last_gls = gls_map[bt]
        if bt in fr_map:
            last_fr = fr_map[bt]
        b["oi"] = last_oi
        b["top_ls"] = last_tls
        b["global_ls"] = last_gls
        b["fr"] = last_fr
        mn_oi = oi_min_map.get(bt, last_oi)
        drops_pct.append(((mn_oi - prev_oi_v) / prev_oi_v * 100.0) if prev_oi_v > 0 and mn_oi > 0 else 0.0)
        oi_vals.append(last_oi)
    if drops_pct:
        import pandas as _pd_z
        _win_z = max(24, min(192, int(round(96.0 / max(0.25, tf_sec / 3600.0)))))
        _ds = _pd_z.Series(drops_pct)
        _zi = ((_ds - _ds.rolling(_win_z, min_periods=12).mean()) / _ds.rolling(_win_z, min_periods=12).std().replace(0, np.nan)).fillna(0.0).to_numpy(np.float64)
        for _k, b in enumerate(bars):
            b["z_intrabar_drop"] = float(_zi[_k])
    return bars, oi_vals


def fetch_closed_4h_bars_and_oi(
    bsym: str,
    days: int = 60,
    use_live_rest: bool = True,
    now_ts: int | None = None,
) -> tuple[list[dict[str, Any]], list[float]]:
    """Stitch local parquets + Binance closed 4H REST candles/OI cleanly (zero forming bar)."""
    return fetch_closed_tf_bars_and_oi(bsym, tf_sec=TF_SEC_4H, days=days, use_live_rest=use_live_rest, now_ts=now_ts)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, path)


class LiqFpLiveEngine:
    """Closed-Candle 4H Causal Liquidation & Footprint Live Execution Engine."""

    def __init__(
        self,
        mt5_mod: Any = None,
        state_path: Path = DEFAULT_STATE_PATH,
        live: bool = False,
        universe: dict[str, dict[str, Any]] | None = None,
        store: Any = None,
        setup_allowlist: set[str] | None = None,
        max_engine_risk_usd: float | None = None,
        live_shelf_fetch: bool | None = None,
        runner_mode: bool = False,
    ) -> None:
        self.mt5 = mt5_mod
        self.state_path = Path(state_path)
        self.live = bool(live)
        self.universe = universe or CORE_UNIVERSE
        self.store = store
        self.setup_allowlist = set(setup_allowlist) if setup_allowlist is not None else None
        self.runner_mode = bool(runner_mode)
        env_cap = os.getenv("P3_MAX_BOOK_RISK_USD")
        self.max_engine_risk_usd = float(max_engine_risk_usd) if max_engine_risk_usd is not None else (float(env_cap) if env_cap else float(HARD_CAP_USD))
        self.live_shelf_fetch = (mt5_mod is None) if live_shelf_fetch is None else bool(live_shelf_fetch)
        self._last_interlock_msg = ""
        self._last_drift_msg = ""
        self._mtf_zones_by_sym: dict[str, dict[str, Any]] = {}
        self._mtf_zones_ts: dict[str, float] = {}
        self._v3_fallback_warned = False
        self.state: dict[str, Any] = self._load_state()
        if self.store is not None:
            saved_bars = self.store.get_kv("last_bar_ts") or {}
            if saved_bars:
                merged_bars = dict(self.state.get("last_bar_ts") or {})
                merged_bars.update(saved_bars)
                self.state["last_bar_ts"] = merged_bars
            saved_trail = self.store.get_kv("pos_trail") or {}
            if saved_trail:
                merged_trail = dict(self.state.get("pos_trail") or {})
                merged_trail.update(saved_trail)
                self.state["pos_trail"] = merged_trail

    def _load_state(self) -> dict[str, Any]:
        if self.state_path.exists():
            try:
                return json.loads(self.state_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {
            "updated_at": "",
            "mode": "LIVE" if self.live else "DRY",
            "last_bar_ts": {},
            "active_setups": [],
            "closed_signals": [],
            "trades": [],
            "book_risk_usd": 0.0,
            "equity_usd": 0.0,
            "open_positions": [],
            "pending_orders": [],
            "replay_stats": {},
        }

    def save_state(self) -> None:
        _atomic_write_json(self.state_path, self.state)

    def _ensure_mt5(self) -> Any:
        if self.mt5 is None:
            import MetaTrader5 as mt5_real  # type: ignore
            self.mt5 = mt5_real
        if not self.mt5.initialize():
            raise RuntimeError(f"MT5 init failed: {getattr(self.mt5, 'last_error', lambda: '?')()}")
        return self.mt5

    def committed_book_risk_usd(self) -> tuple[float, float, list[dict[str, Any]], list[dict[str, Any]]]:
        """Compute exact account-wide SL risk across ALL open positions + pending orders."""
        mt5 = self._ensure_mt5()
        ai = mt5.account_info()
        if ai is None or int(ai.login) != ACCOUNT_LOGIN:
            raise RuntimeError(f"Configured Blueberry MT5 #{ACCOUNT_LOGIN} account unavailable")
        eq = float(ai.equity)
        tot = 0.0
        pos_out: list[dict[str, Any]] = []
        ord_out: list[dict[str, Any]] = []

        for p in (mt5.positions_get() or []):
            sl = float(getattr(p, "sl", 0.0) or 0.0)
            loss = 0.0
            if sl > 0:
                ot = mt5.ORDER_TYPE_SELL if int(p.type) == 1 else mt5.ORDER_TYPE_BUY
                pnl = mt5.order_calc_profit(ot, p.symbol, float(p.volume), float(p.price_open), sl)
                loss = abs(min(0.0, float(pnl or 0.0)))
                tot += loss
            pos_out.append({
                "ticket": int(p.ticket), "symbol": p.symbol,
                "side": "short" if int(p.type) == 1 else "long",
                "volume": float(p.volume), "entry": float(p.price_open),
                "sl": sl, "tp": float(p.tp), "risk_usd": round(loss, 2),
                "pnl": round(float(getattr(p, "profit", 0.0) or 0.0), 2),
                "magic": int(getattr(p, "magic", 0) or 0),
                "comment": str(getattr(p, "comment", "") or ""),
            })

        for o in (mt5.orders_get() or []):
            sl = float(getattr(o, "sl", 0.0) or 0.0)
            loss = 0.0
            vol = float(getattr(o, "volume_current", 0.0) or getattr(o, "volume_initial", 0.0) or 0.0)
            if sl > 0 and vol > 0:
                ot = mt5.ORDER_TYPE_SELL if int(o.type) in (1, 3, 5, 7) else mt5.ORDER_TYPE_BUY
                pnl = mt5.order_calc_profit(ot, o.symbol, vol, float(o.price_open), sl)
                loss = abs(min(0.0, float(pnl or 0.0)))
                tot += loss
            ord_out.append({
                "ticket": int(o.ticket), "symbol": o.symbol,
                "side": "short" if int(o.type) in (1, 3, 5, 7) else "long",
                "volume": vol, "entry": float(o.price_open),
                "sl": sl, "tp": float(o.tp), "risk_usd": round(loss, 2),
                "magic": int(getattr(o, "magic", 0) or 0),
                "comment": str(getattr(o, "comment", "") or ""),
                "time_setup": int(getattr(o, "time_setup", 0) or 0),
            })

        return round(tot, 2), round(eq, 2), pos_out, ord_out

    def _record_interlock_failure(self, now_ts: int, setup: dict[str, Any]) -> None:
        DEFAULT_INTERLOCK_DIR.mkdir(parents=True, exist_ok=True)
        dt_tag = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y%m%d_%H%M%S")
        p = DEFAULT_INTERLOCK_DIR / f"interlock_{dt_tag}.json"
        _atomic_write_json(p, {
            "ts_utc": datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat(),
            "venue": "mt5", "probe": "terminal_info().trade_allowed", "value": False,
            "batch_ids": [setup.get("sym")],
        })

    def execute_setup(
        self,
        setup: dict[str, Any],
        dry: bool = True,
        now_ts: int | None = None,
    ) -> tuple[bool, str]:
        """Validate interlock, book cap (<= 1% equity), [PIT-18], minimal-lot, and stage limit."""
        now = int(now_ts if now_ts is not None else time.time())
        mt5 = self._ensure_mt5()
        ti = mt5.terminal_info()
        if not dry and not bool(getattr(ti, "trade_allowed", False)):
            self._record_interlock_failure(now, setup)
            return False, "INTERLOCK_RED_HALT"

        msym = setup["mt5_symbol"]
        if not mt5.symbol_select(msym, True):
            return False, f"SYMBOL_SELECT_FAIL_{msym}"
        info = mt5.symbol_info(msym)
        tick = mt5.symbol_info_tick(msym)
        if info is None or tick is None or float(tick.bid) <= 0 or float(tick.ask) <= 0:
            return False, f"NO_QUOTE_{msym}"
        if int(info.trade_mode) != 4:
            return False, f"TRADE_MODE_RESTRICTED_{info.trade_mode}"

        side = setup["side"].lower()
        buy = side == "long"
        sym_k = str(setup.get("sym") or msym)
        sp_px = float(tick.ask) - float(tick.bid)
        mid_px = 0.5 * (float(tick.ask) + float(tick.bid))
        sp_bps_live = (sp_px / max(mid_px, 1e-9)) * 10000.0
        sp_ceil = float(SPREAD_CEILING_BPS.get(sym_k, 60.0))
        if sp_bps_live > sp_ceil:
            return False, f"SPREAD_CEILING_EXCEEDED({sp_bps_live:.1f}bps>{sp_ceil:.1f}bps)"
        tk_ts = int(getattr(tick, "time", 0) or 0)
        if tk_ts > 0 and abs(now - tk_ts) > 30:
            return False, f"STALE_TICK_QUOTE(age={abs(now - tk_ts)}s)"
        if (not dry) and self.store is not None and hasattr(self.store, "has_symbol_loss_cooldown"):
            if self.store.has_symbol_loss_cooldown(sym_k, now):
                return False, f"SYMBOL_LOSS_COOLDOWN_24H_{sym_k}"

        tf_sec = int(setup.get("tf_sec") or TF_SEC_4H)
        max_stale = max(2 * tf_sec, 7200)
        bar_close_ts = int(setup.get("bar_close_ts") or (int(setup.get("bar_ts") or 0) + tf_sec))
        if bar_close_ts > 0 and (now - bar_close_ts) > max_stale:
            return False, f"STALE_BAR_DATA(age_h={(now - bar_close_ts)/3600:.1f}h)"
        is_mkt = str(setup.get("order_type", "LIMIT")).upper() == "MARKET"
        entry = round(float(tick.ask if buy else tick.bid) if is_mkt else float(setup["entry"]), int(info.digits))
        sl = round(float(setup["sl"]), int(info.digits))
        sl_dist_r = abs(entry - sl)
        if sl_dist_r <= 0 or (buy and sl >= entry) or ((not buy) and sl <= entry):
            return False, "INVALID_MARKET_BRACKET_SIDE"

        # F-02 / Q-9: AUTHORITY.md §3.3 liquidation-shelf clearance veto (PIT-21)
        atr_est = float(setup.get("closed_atr") or (sl_dist_r * 0.35))
        mtf_z = setup.get("mtf_zones") or self._mtf_zones_by_sym.get(sym_k)
        ok_shelf, msg_shelf = check_liq_shelf_clearance(
            side, entry, sl, atr_est, sp_px,
            walls=setup.get("top_walls"), mtf_zones=mtf_z,
        )
        if not ok_shelf:
            return False, msg_shelf

        tp_mult = max(2.01, float(setup.get("r_mult") or 2.0))
        if abs(tp_mult - 2.0) < 0.05:
            tp_mult = 2.01
        raw_tp = (entry + tp_mult * sl_dist_r) if buy else (entry - tp_mult * sl_dist_r)
        tp = round(raw_tp, int(info.digits))

        # Limit order must rest safely on passive side of live quote
        stops_lvl = float(getattr(info, "trade_stops_level", 0) or 0) * float(getattr(info, "point", 0.01) or 0.01)
        if not is_mkt:
            if not buy and entry <= float(tick.bid) + stops_lvl:
                return False, f"PRICE_ABOVE_SELL_LIMIT({tick.bid:.4g}>={entry:.4g})"
            if buy and entry >= float(tick.ask) - stops_lvl:
                return False, f"PRICE_BELOW_BUY_LIMIT({tick.ask:.4g}<={entry:.4g})"

        try:
            validate_bracket(entry, sl, tp, buy, float(tick.bid), float(tick.ask))
        except ValueError as exc:
            return False, str(exc)

        committed_usd, equity_usd, existing_pos, existing_orders = self.committed_book_risk_usd()
        setup_fam = str(setup.get("setup_type", "WALL_LIM"))
        # XAUUSDT stays Shadow Observe in legacy non-runner profile until explicitly enabled
        if (setup.get("sym") == "XAUUSDT" or msym.startswith("XAU")) and not dry and not self.runner_mode:
            return False, "SHADOW_OBSERVE_ONLY_XAUUSDT"

        # Orthogonal Multi-Entry Rule (Q2): max 2 active legs per symbol, distinct setup families ONLY
        pos_trail_map = self.state.get("pos_trail", {}) or {}
        sym_active = [
            x for x in (existing_pos + existing_orders)
            if x.get("symbol") == msym and int(x.get("magic", 0)) == ENGINE_MAGIC
        ]
        if len(sym_active) >= 2:
            return False, f"MAX_PER_SYM_REACHED_{msym}"
        if any(
            str((pos_trail_map.get(str(x.get("ticket", ""))) or {}).get("setup_type") or _infer_setup_from_mt5_comment(str(x.get("comment", "")))) == setup_fam
            for x in sym_active
        ):
            return False, f"DUPLICATE_SETUP_FAMILY_{msym}_{setup_fam}"

        # Sector-balanced correlation guard when sector taxonomy is active
        setup_sector = str((self.universe.get(str(setup.get("sym", ""))) or {}).get("sector") or "")
        if setup_sector and setup_sector in SECTOR_CAPS:
            mt5_to_sector: dict[str, str] = {}
            for _uk, _us in self.universe.items():
                _sec = str(_us.get("sector") or "")
                if _sec:
                    mt5_to_sector[str(_us.get("mt5", ""))] = _sec
                    for _c in (_us.get("mt5_candidates") or []):
                        mt5_to_sector[str(_c)] = _sec
            sector_cnt = sum(
                1 for x in (existing_pos + existing_orders)
                if mt5_to_sector.get(str(x.get("symbol", ""))) == setup_sector
            )
            if sector_cnt >= SECTOR_CAPS[setup_sector]:
                return False, f"SECTOR_CAP_REACHED_{setup_sector}_{sector_cnt}"

        eq_cap = min(float(HARD_CAP_USD), equity_usd * 0.01)
        engine_committed = sum(
            float(x.get("risk_usd", 0.0))
            for x in (existing_pos + existing_orders)
            if int(x.get("magic", 0)) == ENGINE_MAGIC
        )
        ext_committed = max(0.0, committed_usd - engine_committed)
        headroom = min(eq_cap - committed_usd, float(self.max_engine_risk_usd) - engine_committed)
        if tf_sec == TF_SEC_15M:
            pt = self.state.get("pos_trail", {})
            open_15m_usd = sum(
                float(x.get("risk_usd", 0.0))
                for x in (existing_pos + existing_orders)
                if pt.get(str(x.get("ticket", "")), {}).get("tf") == "15m"
            )
            headroom = min(headroom, max(0.0, 0.50 * eq_cap - open_15m_usd))
        if headroom <= 0.0:
            if ext_committed > 0.0 and engine_committed < float(self.max_engine_risk_usd):
                return False, f"BOOK_RISK_CAP_EXTERNAL_REACHED(ext=${ext_committed:.2f},total=${committed_usd:.2f}>=${eq_cap:.2f})"
            return False, f"BOOK_RISK_CAP_REACHED(committed=${committed_usd:.2f}>=${eq_cap:.2f})"

        try:
            # Dynamic proportional sizing when setup supplies target_risk_usd; else minimal lot
            has_tgt = setup.get("target_risk_usd") is not None
            tgt_usd = min(float(setup["target_risk_usd"]), headroom, float(HARD_CAP_USD)) if has_tgt else min(headroom, float(HARD_CAP_USD))
            lots, risk_usd = size_order(
                mt5, info, entry, sl, buy,
                target_usd=max(0.01, tgt_usd),
                cap_usd=headroom,
                lots=None if has_tgt else float(info.volume_min),
            )
        except ValueError as exc:
            return False, f"RISK_REJECT:{exc}"

        if dry:
            return True, f"DRY_READY lots={lots} stressed_risk=${risk_usd:.2f}"

        if is_mkt:
            otype = mt5.ORDER_TYPE_BUY if buy else mt5.ORDER_TYPE_SELL
            req = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": msym,
                "volume": float(lots),
                "type": otype,
                "price": float(entry),
                "sl": float(sl),
                "tp": float(tp),
                "deviation": 35,
                "magic": ENGINE_MAGIC,
                "comment": ENGINE_COMMENT,
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": mt5.ORDER_FILLING_IOC,
            }
        else:
            otype = mt5.ORDER_TYPE_BUY_LIMIT if buy else mt5.ORDER_TYPE_SELL_LIMIT
            req = {
                "action": mt5.TRADE_ACTION_PENDING,
                "symbol": msym,
                "volume": float(lots),
                "type": otype,
                "price": float(entry),
                "sl": float(sl),
                "tp": float(tp),
                "deviation": 20,
                "magic": ENGINE_MAGIC,
                "comment": ENGINE_COMMENT,
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": mt5.ORDER_FILLING_IOC,
            }
        res = mt5.order_send(req)
        if res is None or getattr(res, "retcode", -1) not in (mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_PLACED):
            rc = getattr(res, "retcode", -1)
            return False, f"MT5_SEND_ERR_{rc}:{getattr(res, 'comment', '')}"

        tk_id = int(getattr(res, "order", 0) or 0)
        pos_trail = self.state.setdefault("pos_trail", {})
        if tk_id > 0:
            pos_trail[str(tk_id)] = {
                "orig_sl": sl,
                "max_r": 0.0,
                "best_px": float(entry),
                "closed_atr": float(setup.get("closed_atr") or abs(entry - sl) * 0.35),
                "last_trail_cts": int(setup.get("bar_close_ts") or 0),
                "phase": "ACTIVE" if is_mkt else "PENDING",
                "symbol": msym,
                "sym": sym_k,
                "tf": setup.get("tf", TF_SEC_TO_NAME.get(tf_sec, "4H")),
                "setup_type": setup_fam,
                "trail_rule": setup.get("trail_rule", "BE15_TP3"),
            }
        self.state["trades"].append({
            "ts": now,
            "bar_ts": setup["bar_ts"],
            "sym": setup["sym"],
            "mt5_symbol": msym,
            "tf": setup.get("tf", TF_SEC_TO_NAME.get(tf_sec, "4H")),
            "setup_type": setup.get("setup_type", "WALL_LIM"),
            "side": side,
            "lots": float(lots),
            "entry": entry,
            "sl": sl,
            "tp": tp,
            "ml_prob": setup.get("ml_prob"),
            "fp_signals_aligned": setup.get("fp_signals_aligned", []),
            "trail_rule": setup.get("trail_rule", "BE15_TP3"),
            "stressed_risk_usd": round(risk_usd, 2),
            "ticket": tk_id,
            "status": "PLACED",
        })
        self.state["trades"] = self.state["trades"][-120:]
        return True, f"PLACED ticket={tk_id} lots={lots} risk=${risk_usd:.2f}"

    def manage_trailing_stops(
        self,
        tf_quotes: dict[tuple[str, str], dict[str, Any]] | None = None,
        mtf_zones_map: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Ratchet SL monotonically on TF-close cadence with refreshed ATR14 & wall-band protection (F-03/Q-9)."""
        mt5 = self._ensure_mt5()
        ti = mt5.terminal_info()
        if not bool(getattr(ti, "trade_allowed", False)):
            return []
        pos_trail = self.state.setdefault("pos_trail", {})
        edits: list[dict[str, Any]] = []
        mt5_to_bsym: dict[str, str] = {}
        for bsym_k, v in self.universe.items():
            if v.get("mt5"):
                mt5_to_bsym[str(v["mt5"])] = bsym_k
            for cand_sym in v.get("mt5_candidates") or ():
                mt5_to_bsym[str(cand_sym)] = bsym_k
        z_map = mtf_zones_map if mtf_zones_map is not None else self._mtf_zones_by_sym

        for p in (mt5.positions_get() or []):
            if int(getattr(p, "magic", 0) or 0) != ENGINE_MAGIC:
                continue
            tk = int(getattr(p, "ticket", 0) or 0)
            msym = str(p.symbol)
            rec = pos_trail.get(str(tk))
            bsym = mt5_to_bsym.get(msym) or (str(rec["sym"]) if rec and rec.get("sym") else None)
            if not bsym:
                stripped = msym.split(".")[0].upper()
                bsym = mt5_to_bsym.get(stripped, f"{stripped[:-3]}USDT" if stripped.endswith("USD") else msym)
            is_short = int(p.type) == 1
            side = "short" if is_short else "long"
            entry = float(p.price_open)
            cur_sl = float(getattr(p, "sl", 0.0) or 0.0)
            if cur_sl <= 0:
                continue
            info = mt5.symbol_info(msym)
            tick = mt5.symbol_info_tick(msym)
            if info is None or tick is None:
                continue
            digits = int(getattr(info, "digits", 2) or 2)
            point = float(getattr(info, "point", 10 ** (-digits)) or 10 ** (-digits))
            cur_px = float(tick.ask if is_short else tick.bid)
            if cur_px <= 0:
                continue

            if rec and rec.get("orig_sl"):
                orig_sl = float(rec["orig_sl"])
                prev_max_r = float(rec.get("max_r", 0.0))
                best_px = float(rec.get("best_px", entry))
                closed_atr = float(rec.get("closed_atr") or abs(entry - orig_sl) * 0.33)
                t_rule = str(rec.get("trail_rule", "StepTrail3"))
                tf_k = str(rec.get("tf") or "4H")
                last_cts = int(rec.get("last_trail_cts") or 0)
            else:
                orig_sl = cur_sl
                prev_max_r = 0.0
                best_px = entry
                closed_atr = abs(entry - orig_sl) * 0.33
                t_rule = "StepTrail3"
                tf_k = "4H"
                last_cts = 0

            # F-03: Refresh ATR14 from closed TF bar & restrict Chandelier ratchet to TF-close boundaries
            tq = (tf_quotes or {}).get((bsym, tf_k))
            fav_px = cur_px
            if tq is not None:
                cur_tf_cts = int(tq.get("bar_close_ts") or 0)
                if float(tq.get("atr14") or 0.0) > 0.0:
                    closed_atr = float(tq["atr14"])
                if cur_tf_cts > 0 and cur_tf_cts <= last_cts:
                    continue
                if cur_tf_cts > 0:
                    last_cts = cur_tf_cts
                    fav_px = float(tq.get("low") if is_short else tq.get("high")) or cur_px

            if "step_lock" in t_rule.lower():
                new_sl_raw, max_r, new_best, phase = compute_step_lock_runner_sl(
                    side, entry, orig_sl, cur_sl, best_px, closed_atr, fav_px, max_r_seen=prev_max_r,
                )
            elif "chandelier" in t_rule.lower():
                new_sl_raw, max_r, new_best, phase = compute_chandelier_trail_sl(
                    side, entry, orig_sl, cur_sl, best_px, closed_atr, fav_px, max_r_seen=prev_max_r,
                )
            else:
                trail_fn = compute_be15_trail_sl if "be15" in t_rule.lower() else compute_step_trail3_sl
                new_sl_raw, max_r, phase = trail_fn(side, entry, orig_sl, cur_sl, cur_px, cur_px, prev_max_r)
                new_best = min(best_px, cur_px) if is_short else max(best_px, cur_px)

            new_sl = round(new_sl_raw, digits)
            # Q-9: Hold stop instead of parking inside an active 1H/4H liquidation wall band
            if ("chandelier" in t_rule.lower() or "step_lock" in t_rule.lower()) and z_map and bsym in z_map:
                z_obj = z_map[bsym]
                w_key = "topShorts" if is_short else "topLongs"
                walls_cands = []
                for tf_sub_k in ("1h", "4h"):
                    walls_cands.extend((z_obj.get("timeframes") or {}).get(tf_sub_k, {}).get(w_key) or [])
                if any(abs(new_sl - float(w.get("price") or 0.0)) < 0.5 * closed_atr for w in walls_cands):
                    new_sl = cur_sl

            pos_trail[str(tk)] = {
                **(rec or {}),
                "orig_sl": orig_sl,
                "max_r": round(max_r, 4),
                "best_px": round(new_best, digits),
                "closed_atr": closed_atr,
                "last_trail_cts": last_cts,
                "phase": phase,
                "symbol": msym,
                "sym": bsym,
                "tf": tf_k,
                "trail_rule": t_rule,
            }
            tightens = (new_sl < cur_sl - 0.5 * point) if is_short else (new_sl > cur_sl + 0.5 * point)
            if not tightens:
                continue

            res = mt5.order_send({
                "action": mt5.TRADE_ACTION_SLTP,
                "position": tk,
                "symbol": msym,
                "sl": float(new_sl),
                "tp": float(p.tp),
            })
            if res and getattr(res, "retcode", -1) in (mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_PLACED):
                edits.append({"ticket": tk, "symbol": msym, "old_sl": cur_sl, "new_sl": new_sl, "max_r": round(max_r, 2), "phase": phase})
        return edits

    def prune_stale_orders(
        self,
        closed_regimes: dict[str, str],
        now_ts: int | None = None,
        max_ttl_sec: int = 96 * 3600,
    ) -> int:
        """Remove magic==42010 pending orders on closed-4H EMA233 flip or 96h TTL expiration."""
        now = int(now_ts if now_ts is not None else time.time())
        mt5 = self._ensure_mt5()
        ti = mt5.terminal_info()
        if not bool(getattr(ti, "trade_allowed", False)):
            return 0
        removed = 0
        for o in (mt5.orders_get() or []):
            if int(getattr(o, "magic", 0) or 0) != ENGINE_MAGIC:
                continue
            msym = str(o.symbol)
            side = "short" if int(o.type) in (1, 3, 5, 7) else "long"
            age = max(0, now - int(getattr(o, "time_setup", 0) or now))
            cur_reg = closed_regimes.get(msym)
            should_drop = (age > max_ttl_sec) or (cur_reg is not None and cur_reg != side)
            if should_drop:
                res = mt5.order_send({"action": mt5.TRADE_ACTION_REMOVE, "order": int(o.ticket)})
                if res and getattr(res, "retcode", -1) == mt5.TRADE_RETCODE_DONE:
                    removed += 1
        return removed

    def probe_mt5_status(self) -> dict[str, Any]:
        """Inspect connected MT5 terminal without raising when offline or on another account."""
        out: dict[str, Any] = {
            "connected": False,
            "login": None,
            "server": "",
            "company": "",
            "equity": 0.0,
            "balance": 0.0,
            "trade_allowed": False,
            "account_match": False,
            "expected_login": ACCOUNT_LOGIN,
            "reason": "MT5_OFFLINE",
        }
        try:
            mt5 = self._ensure_mt5()
            ai = mt5.account_info()
            ti = mt5.terminal_info()
            if ai is None:
                out["reason"] = "MT5_NOT_LOGGED_IN"
                return out
            login = int(getattr(ai, "login", 0) or 0)
            trade_allowed = bool(getattr(ti, "trade_allowed", False)) if ti is not None else False
            currency = str(getattr(ai, "currency", "") or "")
            acc_ok = (login == ACCOUNT_LOGIN) and (currency == "USD")
            if acc_ok and trade_allowed:
                reason = "READY"
            elif acc_ok:
                reason = "ALGO_TRADING_OFF"
            else:
                reason = f"WRONG_ACCOUNT(#{login}!=#{ACCOUNT_LOGIN})"
            raw_eq = float(getattr(ai, "equity", 0.0) or 0.0)
            raw_bal = float(getattr(ai, "balance", 0.0) or 0.0)
            acct_eq = round(raw_eq, 2) if math.isfinite(raw_eq) and raw_eq > 0.0 else 0.0
            acct_bal = round(raw_bal, 2) if math.isfinite(raw_bal) and raw_bal > 0.0 else 0.0
            out.update({
                "connected": True,
                "login": login,
                "server": str(getattr(ai, "server", "") or ""),
                "company": str(getattr(ai, "company", "") or ""),
                "equity": acct_eq if acc_ok else 0.0,
                "balance": acct_bal if acc_ok else 0.0,
                "reported_equity": acct_eq,
                "trade_allowed": trade_allowed,
                "account_match": acc_ok,
                "reason": reason,
            })
        except Exception as exc:
            out["reason"] = f"MT5_OFFLINE:{exc}"
        return out

    def _refresh_mtf_zones(self, bsym: str, now_ts: int) -> dict[str, Any] | None:
        """Lazily refresh 15m(3d)/1h(7d)/4h(14d) shelf confluence with a 60s TTL (never raises offline)."""
        if not self.live_shelf_fetch:
            return self._mtf_zones_by_sym.get(bsym)
        last_t = float(self._mtf_zones_ts.get(bsym, 0.0))
        if bsym in self._mtf_zones_by_sym and (now_ts - last_t) < 60.0:
            return self._mtf_zones_by_sym[bsym]
        try:
            from liquidation_terminal.server.inhouse_liq_engine import build_multi_tf_confluence
            base = bsym[:-4] if bsym.endswith("USDT") else bsym
            z = build_multi_tf_confluence(base, model_id=1, mode="coin")
            if isinstance(z, dict) and z.get("ok"):
                self._mtf_zones_by_sym[bsym] = z
                self._mtf_zones_ts[bsym] = float(now_ts)
                return z
        except Exception:
            pass
        return self._mtf_zones_by_sym.get(bsym)

    def step_once(self, now_ts: int | None = None, dry: bool | None = None, force_log: bool = False) -> dict[str, Any]:
        """Run one closed-candle Multi-TF ML scan + trailing + execution/dry-log cycle across universe."""
        t_start = time.perf_counter()
        now = int(now_ts if now_ts is not None else time.time())
        exec_enabled = self.store.get_execution_enabled() if self.store is not None else self.live
        is_dry = (not exec_enabled) if dry is None else bool(dry)
        mt5_status = self.probe_mt5_status()
        acc_match = bool(mt5_status["account_match"])
        paper_equity = (
            self.store.get_paper_equity_usd(10000.0)
            if (self.store is not None and hasattr(self.store, "get_paper_equity_usd"))
            else 10000.0
        )

        verified_equity = 0.0
        try:
            book_risk, raw_eq, pos_out, ord_out = self.committed_book_risk_usd()
            if acc_match and math.isfinite(raw_eq) and raw_eq > 0.0:
                verified_equity = raw_eq
            equity = verified_equity
        except Exception:
            book_risk = 0.0
            equity = 0.0
            pos_out, ord_out = [], []
        sizing_equity = equity if equity > 0.0 else paper_equity

        if self.store is not None and dry is None and hasattr(self.store, "check_and_enforce_breakers"):
            exec_enabled, _breaker_reason = self.store.check_and_enforce_breakers(verified_equity, now_ts=now)
            is_dry = not exec_enabled

        if (not is_dry) and (not (acc_match and mt5_status["trade_allowed"])) and self.store is not None:
            msg_lk = f"LIVE SAFE HALT: {mt5_status['reason']}"
            if msg_lk != self._last_interlock_msg:
                self._last_interlock_msg = msg_lk
                self.store.append_log("WARN", "LIVE", "INTERLOCK", msg_lk, payload=mt5_status, ts=now)
        elif not is_dry and acc_match and mt5_status["trade_allowed"]:
            self._last_interlock_msg = ""

        # F-05: Graceful fallback if optional v3 ensemble fails to load (e.g., host missing torch)
        try:
            mdl_v3 = load_ensemble_v3()
        except Exception as exc:
            mdl_v3 = None
            if not self._v3_fallback_warned:
                self._v3_fallback_warned = True
                if self.store is not None:
                    self.store.append_log("WARN", "DRY" if is_dry else "LIVE", "MODEL", f"v3 ensemble fallback active: {exc}", ts=now)
        try:
            mdl = mdl_v3 if mdl_v3 is not None else load_ensemble()
        except Exception:
            mdl = None
        is_v3 = bool(mdl is not None and mdl.get("version") == "liq_fp_ensemble_v3")
        pure_runner_setups = {"WT_LIQ_TREND_CONT", "WT_LIQ_1H_CONT", "EMA_SHELF_LIQ_BOUNCE"}
        is_pure_mode = bool(self.setup_allowlist and self.setup_allowlist <= pure_runner_setups)
        if is_pure_mode or len(self.universe) > len(ASSET_TFS_V3):
            tf_map = {
                s_k: ([("4H", 14400)] if s_k in ("XAUUSDT", "XAGUSDT", "XPTUSDT", "CLUSDT") else [("4H", 14400), ("1H", 3600)])
                for s_k in self.universe
            }
        else:
            tf_map = ASSET_TFS_V3 if is_v3 else ASSET_TFS
        setups: list[dict[str, Any]] = []
        regimes: dict[str, str] = {}
        last_bars = self.state.get("last_bar_ts") or {}
        actions: list[dict[str, Any]] = []
        closed_sigs = list(self.state.get("closed_signals") or [])
        seen_keys = {f"{x.get('sym')}:{x.get('tf', '4H')}:{x.get('setup_type', 'WALL_LIM')}:{x.get('bar_ts')}" for x in closed_sigs}
        latest_quotes: dict[str, dict[str, float]] = {}
        tf_quotes: dict[tuple[str, str], dict[str, Any]] = {}
        recent_4h_dirs: dict[str, tuple[int, str]] = dict(self.state.get("recent_4h_dirs") or {})  # {sym: (bar_ts, side)}
        pos_trail_map = self.state.get("pos_trail") or {}
        open_4h_side_set = {
            str(x.get("side", "")).lower()
            for x in (pos_out + ord_out)
            if str((pos_trail_map.get(str(x.get("ticket", ""))) or {}).get("tf", "")).upper() == "4H"
        }
        oi_drift_alerts: list[str] = []

        btc_ref: dict[str, np.ndarray] | None = None
        if "BTCUSDT" in self.universe:
            btc_4h, _ = fetch_closed_tf_bars_and_oi("BTCUSDT", tf_sec=14400, days=65, use_live_rest=True, now_ts=now)
            if len(btc_4h) >= 240:
                bcl = np.array([float(b["c"]) for b in btc_4h], dtype=np.float64)
                be2 = ema_series(bcl, 233)
                btc_ref = {"end_ts": np.array([int(b["close_ts"]) for b in btc_4h], dtype=np.int64), "dist233": (bcl - be2) / np.maximum(be2, 1e-9) * 100.0}
        else:
            btc_4h = []

        prefetched: dict[tuple[str, int], tuple[list[dict[str, Any]], list[float]]] = {}
        if "BTCUSDT" in self.universe and btc_4h:
            prefetched[("BTCUSDT", 14400)] = (btc_4h, [b.get("oi", 0.0) for b in btc_4h])
        fetch_jobs: list[tuple[str, int, int]] = []
        seen_jobs: set[tuple[str, int]] = set(prefetched.keys())
        for _bsym in self.universe:
            if (_bsym, 14400) not in seen_jobs:
                seen_jobs.add((_bsym, 14400))
                fetch_jobs.append((_bsym, 14400, 65))
            for _tf_n, _tf_s in tf_map.get(_bsym, [("4H", TF_SEC_4H)]):
                if _tf_s != 14400 and (_bsym, _tf_s) not in seen_jobs:
                    seen_jobs.add((_bsym, _tf_s))
                    fetch_jobs.append((_bsym, _tf_s, 35 if _tf_s == 900 else 50))
        if len(fetch_jobs) > 3:
            with ThreadPoolExecutor(max_workers=4) as _pool:
                for _k, _v in _pool.map(
                    lambda j: ((j[0], j[1]), fetch_closed_tf_bars_and_oi(j[0], tf_sec=j[1], days=j[2], use_live_rest=True, now_ts=now)),
                    fetch_jobs,
                ):
                    prefetched[_k] = _v

        for bsym, spec in self.universe.items():
            msym = _resolve_mt5_symbol(self.mt5, spec) if (self.mt5 is not None and acc_match) else str(spec.get("mt5", bsym))
            sp_bps = float(spec["default_sp_bps"])
            try:
                if self.mt5 is not None and acc_match:
                    self.mt5.symbol_select(msym, True)
                    tk = self.mt5.symbol_info_tick(msym)
                    if tk and float(tk.bid) > 0:
                        sp_bps = (float(tk.ask) - float(tk.bid)) / float(tk.bid) * 10000.0
            except Exception:
                pass

            tfs = tf_map.get(bsym, [("4H", TF_SEC_4H)])
            pre_4h = prefetched.get((bsym, 14400))
            bars_4h = (
                pre_4h[0] if pre_4h is not None
                else (btc_4h if (bsym == "BTCUSDT" and btc_4h) else fetch_closed_tf_bars_and_oi(bsym, tf_sec=14400, days=65, use_live_rest=True, now_ts=now)[0])
            )
            if bars_4h:
                atr4 = _wilder_atr14(bars_4h[-120:])
                latest_quotes[bsym] = {
                    "price": float(bars_4h[-1]["c"]),
                    "high": float(bars_4h[-1]["h"]),
                    "low": float(bars_4h[-1]["l"]),
                    "atr14": atr4,
                    "bar_close_ts": int(bars_4h[-1]["close_ts"]),
                    "ts": int(bars_4h[-1]["close_ts"]),
                }
            for tf_name, tf_sec in tfs:
                bars, oi_vals = (
                    (bars_4h, [b.get("oi", 0.0) for b in bars_4h]) if tf_sec == 14400
                    else (
                        prefetched[(bsym, tf_sec)] if (bsym, tf_sec) in prefetched
                        else fetch_closed_tf_bars_and_oi(bsym, tf_sec=tf_sec, days=35 if tf_sec == 900 else 50, use_live_rest=True, now_ts=now)
                    )
                )
                if bars:
                    tf_atr = _wilder_atr14(bars[-120:])
                    tf_quotes[(bsym, tf_name)] = {
                        "price": float(bars[-1]["c"]),
                        "high": float(bars[-1]["h"]),
                        "low": float(bars[-1]["l"]),
                        "atr14": tf_atr,
                        "bar_close_ts": int(bars[-1]["close_ts"]),
                        "ts": int(bars[-1]["close_ts"]),
                    }
                    if bsym not in latest_quotes:
                        latest_quotes[bsym] = dict(tf_quotes[(bsym, tf_name)])
                htf = bars_4h if tf_sec < 14400 else None
                if evaluate_closed_multi_tf_setup is not _ORIG_EVALUATE_MTF:
                    cands = [evaluate_closed_multi_tf_setup(
                        bsym, tf_sec, bars, oi_vals,
                        now_ts=now, sp_bps=sp_bps, htf_bars=htf, bundle=mdl, equity_usd=sizing_equity,
                    )]
                elif is_v3 or (mdl is None and is_pure_mode):
                    cands = evaluate_closed_candidates_v3(
                        bsym, tf_sec, bars, oi_vals,
                        now_ts=now, sp_bps=sp_bps, htf_bars=htf,
                        btc_ref=(None if bsym == "BTCUSDT" else btc_ref),
                        bundle=mdl, equity_usd=sizing_equity,
                        runner_mode=self.runner_mode,
                        universe_map=self.universe,
                    )
                else:
                    cands = evaluate_closed_candidates_multi_tf(
                        bsym, tf_sec, bars, oi_vals,
                        now_ts=now, sp_bps=sp_bps, htf_bars=htf, bundle=mdl, equity_usd=sizing_equity,
                    )
                is_commodity = str(spec.get("sector", "")) == "COMMODITY" or bsym in ("XAUUSDT", "XAGUSDT", "XPTUSDT", "CLUSDT")
                for res in cands:
                    res["mt5_symbol"] = msym
                    if tf_sec == 14400 or msym not in regimes:
                        if "regime" in res:
                            regimes[msym] = res["regime"]
                    if (not is_commodity) and float(res.get("oi_fallback_rate") or 0.0) > 0.02:
                        oi_drift_alerts.append(f"{bsym}:{tf_name}={float(res['oi_fallback_rate'])*100:.1f}%")
                    styp = str(res.get("setup_type", "WALL_LIM"))
                    if res.get("status") in ("READY_SETUP", "SHADOW_OBSERVE") and self.setup_allowlist is not None and styp not in self.setup_allowlist:
                        setups.append({**res, "status": "PROFILE_EXCLUDED"})
                        continue
                    setups.append(res)

                    if res.get("status") in ("READY_SETUP", "SHADOW_OBSERVE"):
                        bts = int(res["bar_ts"])
                        ckey = f"{bsym}:{tf_name}:{styp}:{bts}"
                        if ckey not in seen_keys:
                            seen_keys.add(ckey)
                            closed_sigs.append({
                                "ts": res["bar_close_ts"], "bar_ts": bts, "sym": bsym, "mt5_symbol": msym,
                                "tf": tf_name, "tf_sec": tf_sec, "setup_type": styp, "side": res["side"],
                                "entry": res["entry"], "sl": res["sl"], "tp": res["tp"],
                                "norm": res["norm"], "ml_prob": res.get("ml_prob"), "expected_r": res.get("expected_r"),
                                "er_thr": res.get("er_thr"), "confluence_votes": res.get("confluence_votes"),
                                "total_models": res.get("total_models"), "per_model": res.get("per_model", {}),
                                "ml_pass_label": res.get("ml_pass_label"),
                                "vwz2d_c": res.get("vwz2d_c"), "vpin_rk": res.get("vpin_rk"),
                                "poc_trap": res.get("poc_trap"), "z_doi1": res.get("z_doi1"),
                                "ml_pass": res.get("ml_pass"), "shadow_observe": bool(res.get("shadow_observe")),
                                "fp_signals_aligned": res.get("fp_signals_aligned", []),
                                "target_risk_usd": res.get("target_risk_usd"), "trail_rule": res.get("trail_rule", "BE15_TP3"),
                                "status": "SHADOW_OBSERVE" if res.get("shadow_observe") else ("LIVE_ML_PASS" if res.get("ml_pass") else "LIVE_ML_FILTERED"),
                            })
                        lb_key = f"{bsym}:{tf_name}:{styp}"
                        if res.get("shadow_observe"):
                            if self.store is not None and int(last_bars.get(lb_key, 0) or 0) < bts:
                                self.store.append_log(
                                    "SIGNAL", "DRY", "SHADOW",
                                    f"SHADOW {bsym} {tf_name} {res['side'].upper()} {styp} @ {res['entry']:.4g} (observe-only)",
                                    sym=bsym, tf=tf_name, setup_type=styp, ts=now,
                                )
                                last_bars[lb_key] = bts
                            continue

                        # Q-6 (F-06): Throttle correlated 4H + 1H overlap
                        if styp == "WT_LIQ_TREND_CONT" and tf_name == "4H":
                            recent_4h_dirs[bsym] = (bts, str(res["side"]).lower())
                        elif styp == "WT_LIQ_1H_CONT" and tf_name == "1H":
                            r4 = recent_4h_dirs.get(bsym)
                            if r4 and int(r4[0]) > 0 and (bts - int(r4[0])) <= 4 * 3600 and str(r4[1]).lower() == str(res["side"]).lower():
                                actions.append({"sym": bsym, "tf": tf_name, "setup_type": styp, "ok": False, "msg": "Q6_4H_COOLDOWN_SKIP", "bar_ts": bts})
                                if self.store is not None and int(last_bars.get(lb_key, 0) or 0) < bts:
                                    self.store.append_log(
                                        "INFO", "DRY" if is_dry else "LIVE", "COOLDOWN",
                                        f"Q6 COOLDOWN {bsym} {tf_name} {res['side'].upper()} {styp}: skipped due to correlated 4H entry within 4h",
                                        sym=bsym, tf=tf_name, setup_type=styp, ts=now,
                                    )
                                last_bars[lb_key] = bts
                                continue
                            if str(res["side"]).lower() in open_4h_side_set and res.get("target_risk_usd") is not None:
                                res["target_risk_usd"] = round(float(res["target_risk_usd"]) * 0.5, 2)

                        if not res.get("ml_pass", True):
                            ml_key = f"{lb_key}:ml_filter"
                            if self.store is not None and int(last_bars.get(ml_key, 0) or 0) < bts:
                                er_v = float(res.get("expected_r") or res.get("ml_prob") or 0.0)
                                thr_v = float(res.get("er_thr") or res.get("ml_thr") or 0.0)
                                self.store.append_log(
                                    "INFO", "DRY" if is_dry else "LIVE", "ML_FILTER",
                                    f"ML FILTER {bsym} {tf_name} {res['side'].upper()} {styp} @ {res['entry']:.6g}: E[R]={er_v:+.3f} < thr={thr_v:+.3f}",
                                    sym=bsym, tf=tf_name, setup_type=styp,
                                    payload={"entry": res["entry"], "expected_r": er_v, "threshold": thr_v},
                                    ts=now,
                                )
                                last_bars[ml_key] = bts
                            continue

                        if res.get("ml_pass", True) and int(last_bars.get(lb_key, 0) or 0) < bts:
                            self._refresh_mtf_zones(bsym, now)
                            if is_dry:
                                try:
                                    ok, msg = self.execute_setup(res, dry=True, now_ts=now)
                                except Exception as exc:
                                    ok, msg = False, f"MT5_DRY_OFFLINE:{exc}"
                                lots_d = 0.01
                                risk_d = round(min(float(res.get("target_risk_usd") or 12.0), float(HARD_CAP_USD)), 2)
                                if "lots=" in msg and "stressed_risk=$" in msg:
                                    try:
                                        lots_d = float(msg.split("lots=")[1].split()[0])
                                        risk_d = float(msg.split("stressed_risk=$")[1].split()[0])
                                    except Exception:
                                        pass
                                actions.append({"sym": bsym, "tf": tf_name, "setup_type": styp, "ok": ok, "msg": msg, "bar_ts": bts, "expected_r": res.get("expected_r", res.get("ml_prob"))})
                                # Enforce paper portfolio & per-symbol risk gates even when MT5 is offline
                                paper_block_msg = ""
                                if self.store is not None and msg.startswith("MT5_DRY_OFFLINE:"):
                                    snap_dry = self.store.get_trades(limit=120, mode="DRY")
                                    active_dry = [t for t in snap_dry if t.get("status") in ("DRY_OPEN", "DRY_PENDING")]
                                    sym_dry = [t for t in active_dry if t.get("sym") == bsym]
                                    dry_committed = sum(float(t.get("risk_usd") or 0.0) for t in active_dry)
                                    dry_cap = max(float(self.max_engine_risk_usd), round(paper_equity * 0.03, 2))
                                    if len(sym_dry) >= 2:
                                        paper_block_msg = f"PAPER_MAX_PER_SYM_REACHED_{bsym}"
                                    elif any(str(t.get("setup_type") or "") == styp for t in sym_dry):
                                        paper_block_msg = f"PAPER_DUPLICATE_SETUP_FAMILY_{bsym}_{styp}"
                                    elif dry_committed + risk_d > dry_cap:
                                        paper_block_msg = f"PAPER_BOOK_RISK_CAP(${dry_committed + risk_d:.2f}>${dry_cap:.2f})"
                                # Record DRY paper trade when risk check passed OR MT5 account simply offline/switched
                                if self.store is not None and (ok or (msg.startswith("MT5_DRY_OFFLINE:") and not paper_block_msg)):
                                    self.store.record_trade_entry(
                                        trade_key=f"DRY:{bsym}:{tf_name}:{styp}:{bts}",
                                        mode="DRY", sym=bsym, mt5_symbol=msym, tf=tf_name,
                                        setup_type=styp, side=res["side"], lots=lots_d,
                                        entry_price=float(res["entry"]), sl_price=float(res["sl"]),
                                        tp_price=float(res["tp"]), risk_usd=risk_d,
                                        expected_r=res.get("expected_r"), opened_ts=now,
                                        order_type=str(res.get("order_type", "MARKET")),
                                        trail_rule=str(res.get("trail_rule", "CHANDELIER_35")),
                                        fp_signals=list(res.get("fp_signals_aligned") or []),
                                        notes=msg,
                                        closed_atr=res.get("closed_atr"),
                                        opened_bar_cts=int(res.get("bar_close_ts") or 0),
                                    )
                                    self.store.append_log(
                                        "TRADE", "DRY", "DRY_SIGNAL",
                                        f"DRY LOG {bsym} {tf_name} {res['side'].upper()} {styp} @ {res['entry']:.4g} SL={res['sl']:.4g} TP={res['tp']:.4g} (risk=${risk_d:.2f})",
                                        sym=bsym, tf=tf_name, setup_type=styp,
                                        payload={"entry": res["entry"], "sl": res["sl"], "tp": res["tp"], "risk_usd": risk_d, "order_type": res.get("order_type", "MARKET")},
                                        ts=now,
                                    )
                                    last_bars[lb_key] = bts
                                elif self.store is not None and ((not ok) or paper_block_msg):
                                    blk_reason = paper_block_msg or msg
                                    self.store.append_log(
                                        "WARN", "DRY", "BLOCK",
                                        f"DRY GATE BLOCK {bsym} {tf_name} {res['side'].upper()} {styp}: {blk_reason}",
                                        sym=bsym, tf=tf_name, setup_type=styp,
                                        payload={"entry": res["entry"], "sl": res["sl"], "reason": blk_reason},
                                        ts=now,
                                    )
                                    last_bars[lb_key] = bts
                                elif ok:
                                    last_bars[lb_key] = bts
                            else:
                                if not acc_match:
                                    ok, msg = False, f"INTERLOCK_{mt5_status['reason']}"
                                else:
                                    try:
                                        ok, msg = self.execute_setup(res, dry=False, now_ts=now)
                                    except Exception as exc:
                                        ok, msg = False, f"MT5_LIVE_ERR:{exc}"
                                actions.append({"sym": bsym, "tf": tf_name, "setup_type": styp, "ok": ok, "msg": msg, "bar_ts": bts, "expected_r": res.get("expected_r", res.get("ml_prob"))})
                                if ok:
                                    last_bars[lb_key] = bts
                                    if self.store is not None:
                                        tr_rec = (self.state.get("trades") or [{}])[-1]
                                        self.store.record_trade_entry(
                                            trade_key=f"LIVE:{bsym}:{tf_name}:{styp}:{bts}",
                                            mode="LIVE", sym=bsym, mt5_symbol=msym, tf=tf_name,
                                            setup_type=styp, side=res["side"],
                                            lots=float(tr_rec.get("lots") or 0.01),
                                            entry_price=float(tr_rec.get("entry") or res["entry"]),
                                            sl_price=float(tr_rec.get("sl") or res["sl"]),
                                            tp_price=float(tr_rec.get("tp") or res["tp"]),
                                            risk_usd=float(tr_rec.get("stressed_risk_usd") or res.get("target_risk_usd") or 12.0),
                                            expected_r=res.get("expected_r"), opened_ts=now,
                                            ticket=int(tr_rec.get("ticket") or 0) or None,
                                            order_type=str(res.get("order_type", "MARKET")),
                                            trail_rule=str(res.get("trail_rule", "CHANDELIER_35")),
                                            fp_signals=list(res.get("fp_signals_aligned") or []),
                                            notes=msg,
                                            closed_atr=res.get("closed_atr"),
                                            opened_bar_cts=int(res.get("bar_close_ts") or 0),
                                        )
                                        self.store.append_log(
                                            "TRADE", "LIVE", "LIVE_ORDER",
                                            f"LIVE ORDER {bsym} {tf_name} {res['side'].upper()} {styp}: {msg}",
                                            sym=bsym, tf=tf_name, setup_type=styp, ts=now,
                                        )
                                elif self.store is not None:
                                    lvl = "INFO" if msg.startswith("BOOK_RISK_CAP_EXTERNAL_REACHED") else "WARN"
                                    self.store.append_log(
                                        lvl, "LIVE", "BLOCK",
                                        f"LIVE BLOCK {bsym} {tf_name} {styp}: {msg}",
                                        sym=bsym, tf=tf_name, setup_type=styp, ts=now,
                                    )

        trail_edits = self.manage_trailing_stops(tf_quotes=tf_quotes, mtf_zones_map=self._mtf_zones_by_sym) if (not is_dry and acc_match) else []
        if self.store is not None:
            for te in trail_edits:
                self.store.append_log(
                    "INFO", "LIVE", "TRAIL",
                    f"TRAIL SL {te['symbol']} ticket={te['ticket']} {te['old_sl']}->{te['new_sl']} ({te['max_r']:+.2f}R {te['phase']})",
                    sym=str(te.get("symbol", "")), payload=te, ts=now,
                )
            drift_msg = f"OI fallback rate > 2%: {', '.join(oi_drift_alerts)}" if oi_drift_alerts else ""
            if drift_msg and drift_msg != self._last_drift_msg:
                self._last_drift_msg = drift_msg
                self.store.append_log(
                    "WARN", "DRY" if is_dry else "LIVE", "DRIFT",
                    drift_msg,
                    ts=now,
                )
            elif not drift_msg:
                self._last_drift_msg = ""
        pruned = self.prune_stale_orders(regimes, now_ts=now) if (not is_dry and acc_match) else 0
        mt5_deals: list[Any] = []
        try:
            if acc_match and self.mt5 is not None:
                book_risk, equity, pos_out, ord_out = self.committed_book_risk_usd()
                if hasattr(self.mt5, "history_deals_get"):
                    dt_from = datetime.fromtimestamp(max(0, now - 30 * 86400), tz=timezone.utc)
                    dt_to = datetime.fromtimestamp(now + 3600, tz=timezone.utc)
                    mt5_deals = list(self.mt5.history_deals_get(dt_from, dt_to) or [])
        except Exception:
            pass

        if self.store is not None:
            self.store.update_open_marks(
                quotes=latest_quotes,
                mt5_positions=pos_out,
                mt5_orders=ord_out,
                mt5_deals=mt5_deals,
                mt5_verified=acc_match,
                now_ts=now,
                tf_quotes=tf_quotes,
            )
            self.state["recent_4h_dirs"] = recent_4h_dirs

        model_info = {
            "version": mdl.get("version", "liq_fp_ensemble_v2") if mdl else "UNLOADED",
            "threshold": mdl.get("er_threshold", mdl.get("threshold")) if mdl else None,
            "er_thresholds": mdl.get("er_thresholds", {}) if mdl else {},
            "trail_rule": mdl.get("exit_mode", "BE15_TP3") if mdl else "BE15_TP3",
            "exit_comparison_val": mdl.get("exit_comparison_val", {}) if mdl else {},
            "is_stats": mdl.get("is_stats", {}) if mdl else {},
            "val_stats": mdl.get("val_stats", {}) if mdl else {},
            "oos_stats": mdl.get("oos_stats", {}) if mdl else {},
            "by_setup_oos": mdl.get("by_setup_oos", {}) if mdl else {},
            "shadow_xau_oos_stats": mdl.get("shadow_xau_oos_stats", {}) if mdl else {},
            "oos_portfolio_1x": mdl.get("oos_portfolio_1x", {}) if mdl else {},
            "oos_portfolio_15x": mdl.get("oos_portfolio_15x", {}) if mdl else {},
        }
        profile_lbl = (
            "P3_PURE (4H WT_LIQ_TREND_CONT + 1H WT_LIQ_1H_CONT)"
            if is_pure_mode
            else "ALL_V3"
        )
        sleeve_snap: dict[str, Any] = {}

        scan_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
        latest_cts = max((int(q.get("bar_close_ts") or 0) for q in tf_quotes.values()), default=0)
        prev_scan_cts = int((self.state.get("scan_summary") or {}).get("latest_bar_close_ts") or 0)
        scan_summary = {
            "total_slots": len(setups),
            "symbols_scanned": len(self.universe),
            "ready_setups": sum(1 for x in setups if x.get("status") == "READY_SETUP"),
            "ml_pass_setups": sum(1 for x in setups if x.get("status") == "READY_SETUP" and x.get("ml_pass", True)),
            "ml_filtered": sum(1 for x in setups if x.get("status") == "READY_SETUP" and not x.get("ml_pass", True)),
            "shadow_observe": sum(1 for x in setups if x.get("status") == "SHADOW_OBSERVE"),
            "profile_excluded": sum(1 for x in setups if x.get("status") == "PROFILE_EXCLUDED"),
            "no_wall_match": sum(1 for x in setups if x.get("status") == "NO_WALL_MATCH"),
            "insufficient_bars": sum(1 for x in setups if x.get("status") == "INSUFFICIENT_BARS"),
            "latest_bar_close_ts": latest_cts,
            "latest_bar_close_utc": datetime.fromtimestamp(latest_cts, tz=timezone.utc).isoformat() if latest_cts > 0 else "",
            "scan_ms": scan_ms,
        }

        self.state.update({
            "updated_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
            "mode": "DRY" if is_dry else "LIVE",
            "strategy_profile": profile_lbl,
            "mt5_status": mt5_status,
            "last_bar_ts": last_bars,
            "model_info": model_info,
            "asset_tfs": {k: [t[0] for t in tf_map.get(k, [("4H", 14400)])] for k in self.universe},
            "universe": {k: {"mt5": v.get("mt5"), "sector": v.get("sector", ""), "default_sp_bps": v.get("default_sp_bps")} for k, v in self.universe.items()},
            "active_setups": setups,
            "scan_summary": scan_summary,
            "closed_signals": sorted(closed_sigs, key=lambda x: int(x.get("bar_ts", 0)))[-120:],
            "strategy_sleeves": sleeve_snap,
            "recent_actions": actions,
            "trail_edits": trail_edits,
            "pruned_stale": pruned,
            "book_risk_usd": book_risk,
            "max_book_risk_usd": round(float(self.max_engine_risk_usd), 2),
            "equity_usd": equity,
            "sizing_equity_usd": round(sizing_equity, 2),
            "paper_equity_usd": round(paper_equity, 2),
            "open_positions": pos_out,
            "pending_orders": ord_out,
        })
        if self.store is not None:
            self.store.set_kv("last_bar_ts", last_bars)
            self.store.set_kv("pos_trail", self.state.get("pos_trail", {}))
            self.store.set_kv("latest_snapshot", {k: v for k, v in self.state.items() if k != "pos_trail"})
            if force_log or (latest_cts > prev_scan_cts) or actions or trail_edits or pruned:
                self.store.append_log(
                    "INFO", "DRY" if is_dry else "LIVE", "SCAN",
                    (
                        f"Scan ({profile_lbl}): {scan_summary['total_slots']} slots ({scan_summary['symbols_scanned']} syms) · "
                        f"ready={scan_summary['ml_pass_setups']} ml_flt={scan_summary['ml_filtered']} "
                        f"excl={scan_summary['profile_excluded']} actions={len(actions)} ({scan_ms:.0f}ms)"
                    ),
                    payload=scan_summary,
                    ts=now,
                )
        self.save_state()
        return self.state


def simulate_replay(
    symbols: list[str] | None = None,
    days: int = 45,
    state_path: Path = DEFAULT_STATE_PATH,
) -> dict[str, Any]:
    """Stream real historical Multi-TF closed candles through purged v3 ML + configured exit engine."""
    syms = symbols or list(CORE_UNIVERSE.keys())
    mdl_v3 = load_ensemble_v3()
    mdl = mdl_v3 if mdl_v3 is not None else load_ensemble()
    is_v3 = bool(mdl is not None and mdl.get("version") == "liq_fp_ensemble_v3")
    tf_map = ASSET_TFS_V3 if is_v3 else ASSET_TFS
    exit_mode = str((mdl or {}).get("exit_mode", "BE15_TP3"))
    r_mult = 5.0 if "CHANDELIER" in exit_mode.upper() else 3.0

    btc_4h_all, _ = fetch_closed_tf_bars_and_oi("BTCUSDT", tf_sec=14400, days=days + 70, use_live_rest=False, now_ts=1_900_000_000)
    btc_ref = None
    if len(btc_4h_all) >= 240:
        bcl = np.array([float(b["c"]) for b in btc_4h_all], dtype=np.float64)
        be2 = ema_series(bcl, 233)
        btc_ref = {"end_ts": np.array([int(b["close_ts"]) for b in btc_4h_all], dtype=np.int64), "dist233": (bcl - be2) / np.maximum(be2, 1e-9) * 100.0}

    total_bars = 0
    sim_trades: list[dict[str, Any]] = []
    all_signals: list[dict[str, Any]] = []
    latest_setups: list[dict[str, Any]] = []

    for sym in syms:
        meta = CORE_UNIVERSE[sym]
        sp_bps = float(meta["default_sp_bps"])
        sp_frac = sp_bps / 10000.0
        is_shadow = sym == "XAUUSDT"
        bars_4h, ois_4h = (btc_4h_all, [b.get("oi", 0.0) for b in btc_4h_all]) if sym == "BTCUSDT" else fetch_closed_tf_bars_and_oi(sym, tf_sec=14400, days=days + 70, use_live_rest=False, now_ts=1_900_000_000)
        bars_d1, _ = fetch_closed_tf_bars_and_oi(sym, tf_sec=86400, days=days + 260, use_live_rest=False, now_ts=1_900_000_000)
        e233_4h = ema_series([float(b["c"]) for b in bars_4h], 233) if len(bars_4h) >= 235 else np.array([])
        e233_d1 = ema_series([float(b["c"]) for b in bars_d1], 233) if len(bars_d1) >= 235 else np.array([])
        cts_4h = np.array([int(b["close_ts"]) for b in bars_4h], dtype=np.int64) if bars_4h else np.array([], dtype=np.int64)
        cts_d1 = np.array([int(b["close_ts"]) for b in bars_d1], dtype=np.int64) if bars_d1 else np.array([], dtype=np.int64)

        for tf_name, tf_sec in tf_map.get(sym, [("4H", 14400)]):
            bars, ois = (bars_4h, ois_4h) if tf_sec == 14400 else fetch_closed_tf_bars_and_oi(sym, tf_sec=tf_sec, days=days + 70, use_live_rest=False, now_ts=1_900_000_000)
            if len(bars) < 250:
                continue
            arr = compute_unified_arrays(bars, ois, btc_ref=(None if sym == "BTCUSDT" else btc_ref), tf_sec=tf_sec) if is_v3 else compute_tf_arrays(bars, ois)
            snaps = arr["piv_walls"] if is_v3 else compute_causal_walls_4h(bars, ois)[1]
            synth_wt = predict_tf_direct_liquidations(bars, ois, tf_sec=tf_sec, oi_is_coin=True) if is_v3 else None

            bars_per_day = max(1, 86400 // tf_sec)
            start_i = max(250, len(bars) - days * bars_per_day)
            min_sl_sp = sp_frac * 6.5
            ttl_sec = min(96 * 3600, tf_sec * 16)
            max_hold_sec = 10 * 86400
            busy_until = 0
            for i in range(start_i, len(bars)):
                total_bars += 1
                bts_i = int(arr["ts"][i])
                cts_i = int(arr["cts"][i])
                walls = snaps[i] or []
                px = float(arr["cl"][i])
                htf_cts, htf_cl, htf_e = (cts_4h, [float(b["c"]) for b in bars_4h], e233_4h) if tf_sec < 14400 else (cts_d1, [float(b["c"]) for b in bars_d1], e233_d1)
                h_idx = int(np.searchsorted(htf_cts, cts_i, side="right")) - 1 if len(htf_cts) else -1
                htf_dir_i: int | None = None
                if h_idx >= 234 and h_idx < len(htf_e):
                    htf_dir_i = 1 if htf_cl[h_idx] > htf_e[h_idx] else (-1 if htf_cl[h_idx] < htf_e[h_idx] else 0)

                wt_cands_i: list[dict[str, Any]] = []
                if is_v3:
                    d, regime, poc_trap_i, raw_v3 = _extract_v3_setups_at(sym, tf_name, tf_sec, bars, arr, i, sp_frac)
                    cands_i = [(f, w, e, m == "MARKET", t, sp_p, None) for f, sp_p, w, e, m, t in raw_v3]
                    if synth_wt is not None:
                        wt_cands_i = extract_wt_liq_cont_setups_at(sym, tf_name, tf_sec, bars, synth_wt, i, sp_frac, htf_dir=htf_dir_i)
                        for wc in wt_cands_i:
                            cands_i.append((
                                wc["setup_type"],
                                {"price": float(wc["entry"]), "side": wc["side"], "norm": float(wc["norm"]), "born": i},
                                float(wc["entry"]),
                                wc["order_type"] == "MARKET",
                                int(wc.get("ttl_h", 24)) * 3600,
                                float(wc["sl_pct"]),
                                wc,
                            ))
                else:
                    d = -1 if px < float(arr["e233"][i]) else 1
                    regime = "long" if d == 1 else "short"
                    opp_reg = "short" if d == 1 else "long"
                    med_tr14 = float(np.median(arr["tr_pct"][max(0, i - 14) : i + 1]))
                    atr_m = 2.5 if tf_sec == 14400 else (3.2 if tf_sec == 3600 else 3.5)
                    min_floor = SL_FLOOR_BY_TF.get(tf_sec, 0.009) * (1.0 if tf_sec == 14400 else 1.25)
                    sl_pct = max(med_tr14 * atr_m, min_sl_sp, min_floor)
                    b_vol = max(float(bars[i].get("vol", 0.0) or 0.0), 1e-12)
                    bd_pct = (2.0 * float(bars[i].get("tbv", 0.5 * b_vol) or 0.0) - b_vol) / b_vol
                    doi6 = (float(arr["oi"][i]) - float(arr["oi"][max(0, i - 6)])) / max(float(arr["oi"][max(0, i - 6)]), 1e-12)
                    poc_trap_i = 0.5
                    cands_i = []
                    if tf_name == "4H":
                        wlist = [w for w in walls if w["side"] == regime and float(w.get("norm", 0.0)) >= 0.50]
                        if wlist and 0.004 <= d * (px - float(wlist[0]["price"])) / max(px, 1e-12) <= 0.06:
                            cands_i.append(("WALL_LIM", wlist[0], float(wlist[0]["price"]), False, ttl_sec, sl_pct, None))
                    if tf_name in ("4H", "1H") and (d * bd_pct > 0.05) and (doi6 > 0.002):
                        for wo in (snaps[i - 1] or []):
                            if wo["side"] == opp_reg and ((d == -1 and float(bars[i]["l"]) <= float(wo["price"])) or (d == 1 and float(bars[i]["h"]) >= float(wo["price"]))):
                                cands_i.append(("CASCADE_MOM", wo, px, True, tf_sec, sl_pct, None)); break
                    if tf_name in ("15m", "1H"):
                        b_prev = bars[i - 1]
                        pv_vol = max(float(b_prev.get("vol", 0.0) or 0.0), 1e-12)
                        bd_prev = (2.0 * float(b_prev.get("tbv", 0.5 * pv_vol) or 0.0) - pv_vol) / pv_vol
                        if (d == -1 and float(b_prev["c"]) > float(b_prev["o"]) and bd_prev > 0.10 and px < float(b_prev["o"]) and d * bd_pct > 0.04) or (
                            d == 1 and float(b_prev["c"]) < float(b_prev["o"]) and bd_prev < -0.10 and px > float(b_prev["o"]) and d * bd_pct > 0.04
                        ):
                            ent_t = (px + 0.35 * (float(b_prev["h"]) - px)) if d == -1 else (px - 0.35 * (px - float(b_prev["l"])))
                            nw = [w for w in walls if w["side"] == regime and abs(float(w["price"]) - ent_t) / max(ent_t, 1e-12) <= 0.015]
                            cands_i.append(("FP_TRAP", {"price": ent_t, "side": regime, "norm": float(nw[0]["norm"]) if nw else 0.40, "born": i}, ent_t, False, tf_sec * 4, sl_pct, None))

                if not cands_i:
                    if i == len(bars) - 1:
                        row_e = {
                            "sym": sym, "mt5_symbol": meta["mt5"], "tf": tf_name, "tf_sec": tf_sec,
                            "bar_ts": bts_i, "bar_close_ts": cts_i,
                            "close": px, "ema233": round(float(arr["e233"][i]), 6),
                            "regime": regime, "walls_count": len(walls), "top_walls": walls[:3],
                            "trail_rule": exit_mode, "ml_prob": None, "expected_r": None, "ml_pass": False,
                            "shadow_observe": is_shadow, "status": "NO_WALL_MATCH",
                        }
                        if is_v3:
                            row_e.update({"vwz2d_c": round(float(arr["vwz2d_c"][i]), 3), "z_doi1": round(float(arr["z_doi1"][i]), 3), "vpin_rk": round(float(arr["vpin_rk"][i]), 3), "poc_trap": round(poc_trap_i, 3)})
                        latest_setups.append(row_e)
                    continue

                ext = [] if is_v3 else extract_1m_fp_extras(bars, arr, i, d, tf_sec)

                for styp, chosen, entry, is_mkt, c_ttl, sl_p_i, wc_override in cands_i:
                    cand_regime = str(wc_override["side"]) if wc_override is not None else regime
                    cand_d = 1 if cand_regime == "long" else -1
                    mtf_s = 0.0 if htf_dir_i is None else (1.0 if ((cand_d > 0 and htf_dir_i > 0) or (cand_d < 0 and htf_dir_i < 0)) else -1.0)
                    cand_rmult = float(wc_override["r_mult"]) if wc_override is not None else r_mult
                    cand_trail = str(wc_override["trail_rule"]) if wc_override is not None else exit_mode
                    sl_px = float(wc_override["sl"]) if wc_override is not None else entry * (1.0 - cand_d * sl_p_i)
                    tp_px = float(wc_override["tp"]) if wc_override is not None else entry * (1.0 + cand_d * cand_rmult * sl_p_i)
                    if wc_override is not None:
                        sc = {
                            "expected_r": float(wc_override["expected_r"]),
                            "er_thr": float(wc_override["er_thr"]),
                            "ml_pass": bool(wc_override.get("ml_pass", True)),
                            "confluence_votes": int(wc_override["confluence_votes"]),
                            "total_models": int(wc_override["total_models"]),
                            "per_model": wc_override["per_model"],
                        }
                        tgt_usd, _, _ = compute_er_target_risk_usd(2500.0, sc["expected_r"], sc["er_thr"], 0.0)
                        ml_kw = {**sc, "ml_prob": sc["expected_r"], "ml_thr": sc["er_thr"], "vwz2d_c": round(float(arr["vwz2d_c"][i]), 3), "z_doi1": round(float(arr["z_doi1"][i]), 3), "vpin_rk": round(float(arr["vpin_rk"][i]), 3), "poc_trap": round(poc_trap_i, 3)}
                    elif is_v3:
                        vec36, seq16 = extract_unified_features_at(arr, i, cand_d, chosen, sl_p_i, sp_frac, mtf_stack=mtf_s)
                        sc = score_setup_v3(vec36, seq16, mdl, setup_type=styp)
                        tgt_usd, _, _ = compute_er_target_risk_usd(2500.0, sc["expected_r"], sc["er_thr"], 0.0)
                        ml_kw = {**sc, "ml_prob": sc["expected_r"], "ml_thr": sc["er_thr"], "vwz2d_c": round(float(arr["vwz2d_c"][i]), 3), "z_doi1": round(float(arr["z_doi1"][i]), 3), "vpin_rk": round(float(arr["vpin_rk"][i]), 3), "poc_trap": round(poc_trap_i, 3)}
                    else:
                        f22 = extract_feature_vector(arr, i, cand_d, chosen, sl_p_i, sp_frac, mtf_stack=mtf_s)
                        sc = score_setup(f22 + ext, mdl, setup_type=styp) if mdl is not None else {"ml_prob": 0.65, "ml_thr": 0.40, "ml_pass": True}
                        tgt_usd, _, _ = compute_target_risk_usd(2500.0, sc["ml_prob"], sc["ml_thr"], 0.0)
                        ml_kw = sc

                    sig_row = {
                        "ts": cts_i, "bar_ts": bts_i, "sym": sym, "mt5_symbol": meta["mt5"],
                        "tf": tf_name, "tf_sec": tf_sec, "setup_type": styp, "side": cand_regime,
                        "entry": entry, "sl": sl_px, "tp": tp_px, "r_mult": cand_rmult,
                        "norm": float(chosen["norm"]), **ml_kw, "target_risk_usd": tgt_usd,
                        "trail_rule": cand_trail, "shadow_observe": is_shadow,
                        "status": "SHADOW_OBSERVE" if (is_shadow and sc["ml_pass"]) else ("SIM_ML_STAGED" if sc["ml_pass"] else "SIM_ML_FILTERED"),
                    }
                    if i == len(bars) - 1:
                        latest_setups.append({**sig_row, "close": px, "ema233": round(float(arr["e233"][i]), 6), "regime": cand_regime, "sl_pct": round(sl_p_i, 5), "walls_count": len(walls), "top_walls": walls[:3], "status": "SHADOW_OBSERVE" if (is_shadow and sc["ml_pass"]) else "READY_SETUP"})
                    if bts_i < busy_until:
                        continue
                    all_signals.append(sig_row)
                    if sc["ml_pass"] and not is_shadow:
                        filled = is_mkt
                        fill_k = i if is_mkt else -1
                        if not is_mkt:
                            for k in range(i + 1, len(bars)):
                                if int(bars[k]["ts"]) > cts_i + c_ttl:
                                    break
                                hi, lo = float(bars[k]["h"]), float(bars[k]["l"])
                                if (cand_regime == "short" and hi >= entry) or (cand_regime == "long" and lo <= entry):
                                    filled = True; fill_k = k; break
                        if filled and fill_k >= 0:
                            cur_sl = sl_px; max_r = 0.0; best_p = entry; risk_d = abs(entry - sl_px); ret_r = None
                            ex_ts = int(bars[min(len(bars) - 1, fill_k)]["close_ts"])
                            f_ts = int(bars[fill_k]["ts"])
                            for k in range(fill_k, len(bars)):
                                b_ts = int(bars[k]["ts"])
                                if b_ts - f_ts > max_hold_sec:
                                    ret_r = ((float(bars[k]["c"]) - entry) * cand_d) / max(risk_d, 1e-9) - (sp_frac / max(sl_p_i, 1e-9))
                                    ex_ts = int(bars[k]["close_ts"]); break
                                hi, lo = float(bars[k]["h"]), float(bars[k]["l"])
                                if k > fill_k:
                                    if cand_regime == "short":
                                        if hi >= cur_sl:
                                            ret_r = (entry - cur_sl) / max(risk_d, 1e-9) - (sp_frac / max(sl_p_i, 1e-9)); ex_ts = int(bars[k]["close_ts"]); break
                                        if lo <= tp_px:
                                            ret_r = cand_rmult - (sp_frac / max(sl_p_i, 1e-9)); ex_ts = int(bars[k]["close_ts"]); break
                                    else:
                                        if lo <= cur_sl:
                                            ret_r = (cur_sl - entry) / max(risk_d, 1e-9) - (sp_frac / max(sl_p_i, 1e-9)); ex_ts = int(bars[k]["close_ts"]); break
                                        if hi >= tp_px:
                                            ret_r = cand_rmult - (sp_frac / max(sl_p_i, 1e-9)); ex_ts = int(bars[k]["close_ts"]); break
                                if "CHANDELIER" in cand_trail.upper():
                                    fav_p = lo if cand_regime == "short" else hi
                                    cur_sl, max_r, best_p, _ = compute_chandelier_trail_sl(cand_regime, entry, sl_px, cur_sl, best_p, float(arr["atr14"][k]), fav_p, max_r_seen=max_r)
                                else:
                                    cur_sl, max_r, _ = compute_be15_trail_sl(cand_regime, entry, sl_px, cur_sl, hi, lo, max_r)
                            busy_until = ex_ts
                            sim_trades.append({**sig_row, "_resolved_r": ret_r})

    wins = losses = 0
    tot_r = gp_r = gl_r = 0.0
    for tr in sim_trades:
        ret_r = tr.pop("_resolved_r", None)
        if ret_r is not None:
            tot_r += ret_r
            if ret_r > 0:
                wins += 1; gp_r += ret_r; tr["outcome"] = f"TRAIL_WIN(+{ret_r:.2f}R)"
            else:
                losses += 1; gl_r += abs(ret_r); tr["outcome"] = f"SL({ret_r:+.2f}R)"
        else:
            tr["outcome"] = "FILLED_OPEN"

    closed_cnt = wins + losses
    wr = round(wins / closed_cnt * 100.0, 1) if closed_cnt else 0.0
    pf = round(gp_r / max(gl_r, 1e-9), 2) if closed_cnt else 0.0
    all_signals.sort(key=lambda x: int(x.get("bar_ts", 0)))
    sim_trades.sort(key=lambda x: int(x.get("bar_ts", 0)))
    model_info = {
        "version": mdl.get("version", "liq_fp_ensemble_v2") if mdl else "UNLOADED",
        "threshold": mdl.get("er_threshold", mdl.get("threshold")) if mdl else None,
        "er_thresholds": mdl.get("er_thresholds", {}) if mdl else {},
        "trail_rule": exit_mode,
        "exit_comparison_val": mdl.get("exit_comparison_val", {}) if mdl else {},
        "is_stats": mdl.get("is_stats", {}) if mdl else {},
        "val_stats": mdl.get("val_stats", {}) if mdl else {},
        "oos_stats": mdl.get("oos_stats", {}) if mdl else {},
        "by_setup_oos": mdl.get("by_setup_oos", {}) if mdl else {},
        "shadow_xau_oos_stats": mdl.get("shadow_xau_oos_stats", {}) if mdl else {},
        "oos_portfolio_1x": mdl.get("oos_portfolio_1x", {}) if mdl else {},
        "oos_portfolio_15x": mdl.get("oos_portfolio_15x", {}) if mdl else {},
    }
    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "mode": "SIMULATE_REPLAY",
        "book_risk_usd": 0.0,
        "equity_usd": 2500.0,
        "model_info": model_info,
        "asset_tfs": {k: [t[0] for t in tf_map.get(k, [("4H", 14400)])] for k in syms},
        "active_setups": latest_setups,
        "closed_signals": sim_trades[-120:],
        "trades": sim_trades[-60:],
        "open_positions": [],
        "pending_orders": [],
        "replay_stats": {
            "days": days, "bars_processed": total_bars, "trades": len(sim_trades),
            "all_wall_signals": len(all_signals), "resolved": closed_cnt, "wins": wins,
            "losses": losses, "wr_pct": wr, "pf": pf, "tot_r": round(tot_r, 2),
        },
    }
    _atomic_write_json(Path(state_path), payload)
    return {"ok": True, "bars_processed": total_bars, **payload["replay_stats"]}


def run_dry_replay_to_store(
    store: Any,
    state_path: Path | str = DEFAULT_STATE_PATH,
    days: int = 14,
    allowlist: set[str] | None = None,
    clear_first: bool = False,
) -> dict[str, Any]:
    """Causally replay closed historical bars through LiveTradeStore (DRY mode) with bar-by-bar trailing & logs."""
    days_clamped = max(3, min(60, int(days)))
    if clear_first and hasattr(store, "clear_dry_ledger"):
        store.clear_dry_ledger()

    universe = build_expanded_universe()
    mdl_v3 = load_ensemble_v3()
    mdl = mdl_v3 if mdl_v3 is not None else load_ensemble()
    is_v3 = bool(mdl is not None and mdl.get("version") == "liq_fp_ensemble_v3")
    paper_eq = store.get_paper_equity_usd(10000.0) if hasattr(store, "get_paper_equity_usd") else 10000.0

    # Anchor cutoff to latest available historical bar timestamp across universe
    anchor_ts = int(time.time())
    tf_map = {
        s_k: ([("4H", 14400)] if s_k in ("XAUUSDT", "XAGUSDT", "XPTUSDT", "CLUSDT") else [("4H", 14400), ("1H", 3600)])
        for s_k in universe
    }
    series_cache: dict[tuple[str, str, int], tuple[list[dict[str, Any]], list[float]]] = {}
    max_bar_cts = 0
    for bsym, meta in universe.items():
        tfs = tf_map.get(bsym, [("4H", 14400)])
        for tf_name, tf_sec in tfs:
            lookback_d = max(days_clamped + 48, 72) if tf_sec >= 14400 else max(days_clamped + 18, 35)
            bars, oi = fetch_closed_tf_bars_and_oi(bsym, tf_sec=tf_sec, days=lookback_d, use_live_rest=True, now_ts=anchor_ts)
            if len(bars) >= 245:
                series_cache[(bsym, tf_name, tf_sec)] = (bars, oi)
                max_bar_cts = max(max_bar_cts, int(bars[-1]["close_ts"]))

    if max_bar_cts <= 0:
        return {"ok": False, "error": "NO_HISTORICAL_BARS", "staged": 0, "closed": 0}

    btc_ref = None
    if ("BTCUSDT", "4H", 14400) in series_cache:
        b_bars, _ = series_cache[("BTCUSDT", "4H", 14400)]
        bcl = np.array([float(b["c"]) for b in b_bars], dtype=np.float64)
        be2 = ema_series(bcl, 233)
        btc_ref = {"end_ts": np.array([int(b["close_ts"]) for b in b_bars], dtype=np.int64), "dist233": (bcl - be2) / np.maximum(be2, 1e-9) * 100.0}

    start_cts = max_bar_cts - days_clamped * 86400
    events_by_cts: dict[int, list[tuple[str, str, int, int]]] = {}
    arr_cache: dict[tuple[str, str, int], dict[str, Any]] = {}
    synth_cache: dict[tuple[str, str, int], Any] = {}
    htf_cache: dict[str, tuple[list[dict[str, Any]], Any, Any]] = {}

    for (bsym, tf_name, tf_sec), (bars, oi) in series_cache.items():
        arr = compute_unified_arrays(bars, oi, btc_ref=(None if bsym == "BTCUSDT" else btc_ref), tf_sec=tf_sec) if is_v3 else compute_tf_arrays(bars, oi)
        arr_cache[(bsym, tf_name, tf_sec)] = arr
        if is_v3:
            synth_cache[(bsym, tf_name, tf_sec)] = predict_tf_direct_liquidations(bars, oi, tf_sec=tf_sec, oi_is_coin=True)
        if tf_sec == 14400:
            htf_cl = np.array([float(b["c"]) for b in bars], dtype=np.float64)
            htf_cache[bsym] = (bars, htf_cl, ema_series(htf_cl, 233))
        for idx in range(240, len(bars)):
            cts = int(bars[idx]["close_ts"])
            if cts >= start_cts:
                events_by_cts.setdefault(cts, []).append((bsym, tf_name, tf_sec, idx))

    staged_cnt = 0
    closed_cnt = 0
    blocked_cnt = 0

    for cts in sorted(events_by_cts.keys()):
        quotes_step: dict[str, dict[str, float]] = {}
        tf_quotes_step: dict[tuple[str, str], dict[str, Any]] = {}
        step_items = events_by_cts[cts]

        for bsym, tf_name, tf_sec, idx in step_items:
            bars, _ = series_cache[(bsym, tf_name, tf_sec)]
            arr = arr_cache[(bsym, tf_name, tf_sec)]
            b_cur = bars[idx]
            prev_q = quotes_step.get(bsym)
            hi_v, lo_v, cl_v = float(b_cur["h"]), float(b_cur["l"]), float(b_cur["c"])
            atr_v = float(arr["atr14"][idx])
            if prev_q is None:
                quotes_step[bsym] = {"price": cl_v, "high": hi_v, "low": lo_v, "atr14": atr_v, "bar_close_ts": cts}
            else:
                quotes_step[bsym] = {"price": cl_v, "high": max(prev_q["high"], hi_v), "low": min(prev_q["low"], lo_v), "atr14": atr_v, "bar_close_ts": cts}
            tf_quotes_step[(bsym, tf_name)] = {
                "price": cl_v, "high": hi_v, "low": lo_v,
                "atr14": atr_v,
                "bar_close_ts": cts,
            }

        closed_ev = store.update_open_marks(quotes_step, now_ts=cts, tf_quotes=tf_quotes_step)
        closed_cnt += len(closed_ev)

        for bsym, tf_name, tf_sec, idx in step_items:
            meta = universe[bsym]
            bars, _ = series_cache[(bsym, tf_name, tf_sec)]
            arr = arr_cache[(bsym, tf_name, tf_sec)]
            sp_frac = float(meta["default_sp_bps"]) / 10000.0
            htf_dir_i: int | None = None
            if tf_sec < 14400 and bsym in htf_cache:
                h_bars, h_cl, h_e233 = htf_cache[bsym]
                h_idx = -1
                for hk in range(len(h_bars) - 1, -1, -1):
                    if int(h_bars[hk]["close_ts"]) <= cts:
                        h_idx = hk
                        break
                if h_idx >= 233:
                    htf_dir_i = 1 if h_cl[h_idx] > h_e233[h_idx] else (-1 if h_cl[h_idx] < h_e233[h_idx] else 0)

            cands_step: list[dict[str, Any]] = []
            if is_v3:
                d_v, reg_v, _, raw_v3 = _extract_v3_setups_at(bsym, tf_name, tf_sec, bars, arr, idx, sp_frac)
                for f_st, sp_p, w_obj, ent_v, ord_m, ttl_v in raw_v3:
                    cand_d = 1 if reg_v == "long" else -1
                    mtf_s = 0.0 if htf_dir_i is None else (1.0 if ((cand_d > 0 and htf_dir_i > 0) or (cand_d < 0 and htf_dir_i < 0)) else -1.0)
                    vec36, seq16 = extract_unified_features_at(arr, idx, cand_d, w_obj, sp_p, sp_frac, mtf_stack=mtf_s)
                    sc = score_setup_v3(vec36, seq16, mdl, setup_type=f_st)
                    rm_v = 3.0 if f_st != "FP_TRAP_SCALP" else 2.5
                    sl_v = ent_v * (1.0 - cand_d * sp_p)
                    tp_v = ent_v * (1.0 + cand_d * rm_v * sp_p)
                    tgt_u, _, _ = compute_er_target_risk_usd(paper_eq, sc["expected_r"], sc["er_thr"], 0.0)
                    cands_step.append({
                        "setup_type": f_st, "side": reg_v, "order_type": ord_m,
                        "entry": ent_v, "sl": sl_v, "tp": tp_v, "r_mult": rm_v,
                        "expected_r": sc["expected_r"], "er_thr": sc["er_thr"], "ml_pass": sc["ml_pass"],
                        "target_risk_usd": tgt_u, "trail_rule": "CHANDELIER_30",
                    })
                swt = synth_cache.get((bsym, tf_name, tf_sec))
                if swt is not None:
                    for wc in extract_wt_liq_cont_setups_at(bsym, tf_name, tf_sec, bars, swt, idx, sp_frac, htf_dir=htf_dir_i):
                        tgt_u, _, _ = compute_er_target_risk_usd(paper_eq, float(wc["expected_r"]), float(wc["er_thr"]), 0.0)
                        cands_step.append({**wc, "target_risk_usd": tgt_u})

            for cand in cands_step:
                styp = str(cand["setup_type"])
                if allowlist is not None and styp not in allowlist:
                    continue
                if not cand.get("ml_pass", True):
                    continue
                if hasattr(store, "has_symbol_loss_cooldown") and store.has_symbol_loss_cooldown(bsym, cts):
                    blocked_cnt += 1
                    continue
                snap_dry = store.get_trades(limit=120, mode="DRY")
                active_dry = [t for t in snap_dry if t.get("status") in ("DRY_OPEN", "DRY_PENDING")]
                sym_dry = [t for t in active_dry if t.get("sym") == bsym]
                risk_d = round(min(float(cand.get("target_risk_usd") or 12.0), float(HARD_CAP_USD)), 2)
                dry_committed = sum(float(t.get("risk_usd") or 0.0) for t in active_dry)
                dry_cap = max(75.0, round(paper_eq * 0.03, 2))
                if len(sym_dry) >= 2 or any(str(t.get("setup_type") or "") == styp for t in sym_dry) or (dry_committed + risk_d > dry_cap):
                    blocked_cnt += 1
                    continue
                bts_i = int(bars[idx]["ts"])
                t_key = f"DRY:{bsym}:{tf_name}:{styp}:{bts_i}"
                store.record_trade_entry(
                    trade_key=t_key,
                    mode="DRY", sym=bsym, mt5_symbol=str(meta["mt5"]), tf=tf_name,
                    setup_type=styp, side=str(cand["side"]), lots=0.01,
                    entry_price=float(cand["entry"]), sl_price=float(cand["sl"]),
                    tp_price=float(cand["tp"]), risk_usd=risk_d,
                    expected_r=float(cand.get("expected_r") or 0.0), opened_ts=cts,
                    order_type=str(cand.get("order_type", "MARKET")),
                    trail_rule=str(cand.get("trail_rule", "CHANDELIER_35")),
                    notes=f"DRY_SIM_REPLAY({days_clamped}d)",
                    closed_atr=float(arr["atr14"][idx]),
                    opened_bar_cts=cts,
                )
                store.append_log(
                    "TRADE", "DRY", "DRY_SIGNAL",
                    f"DRY REPLAY {bsym} {tf_name} {str(cand['side']).upper()} {styp} @ {float(cand['entry']):.4g} SL={float(cand['sl']):.4g} TP={float(cand['tp']):.4g} (risk=${risk_d:.2f})",
                    sym=bsym, tf=tf_name, setup_type=styp,
                    payload={"entry": cand["entry"], "sl": cand["sl"], "tp": cand["tp"], "risk_usd": risk_d, "replay_days": days_clamped},
                    ts=cts,
                )
                staged_cnt += 1

    # Sync state file at latest historical bar timestamp
    eng = LiqFpLiveEngine(
        state_path=Path(state_path),
        live=False,
        universe=universe,
        store=store,
        setup_allowlist=allowlist,
        runner_mode=True,
        live_shelf_fetch=False,
    )
    st = eng.step_once(now_ts=max_bar_cts, dry=True, force_log=True)
    snap_end = store.get_dashboard_snapshot()
    return {
        "ok": True,
        "days": days_clamped,
        "anchor_utc": datetime.fromtimestamp(max_bar_cts, tz=timezone.utc).isoformat(),
        "staged": staged_cnt,
        "closed_events": closed_cnt,
        "blocked": blocked_cnt,
        "pnl_summary": snap_end["pnl_summary"],
        "scan_summary": st.get("scan_summary", {}),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Causal 4H Liquidation + Footprint Closed-Candle Engine")
    ap.add_argument("--dry", action="store_true", help="Single dry cycle (no MT5 orders)")
    ap.add_argument("--live", action="store_true", help="Run live closed-candle MT5 loop")
    ap.add_argument("--i-understand-live-risk", action="store_true")
    ap.add_argument("--simulate-replay", action="store_true", help="End-to-end historical closed-bar replay simulation")
    ap.add_argument("--days", type=int, default=45)
    ap.add_argument("--poll-sec", type=int, default=60)
    args = ap.parse_args()

    if args.simulate_replay:
        res = simulate_replay(days=args.days)
        print(json.dumps(res, indent=2))
        return 0

    if args.live and not args.i_understand_live_risk:
        raise SystemExit("Refusing live execution without --i-understand-live-risk")

    eng = LiqFpLiveEngine(live=bool(args.live and not args.dry))
    if not args.live or args.dry:
        st = eng.step_once(dry=True)
        print(json.dumps({
            "ok": True, "mode": st["mode"], "equity_usd": st["equity_usd"],
            "book_risk_usd": st["book_risk_usd"],
            "ready_setups": [s for s in st["active_setups"] if s.get("status") == "READY_SETUP"],
            "actions": st.get("recent_actions", []),
        }, indent=2))
        return 0

    print(f"[LiqFpLiveEngine] Started CLOSED-CANDLE 4H loop (magic={ENGINE_MAGIC}, universe={len(CORE_UNIVERSE)})", flush=True)
    while True:
        try:
            st = eng.step_once(dry=False)
            ready = sum(1 for s in st["active_setups"] if s.get("status") == "READY_SETUP")
            print(f"[{st['updated_at']}] eq=${st['equity_usd']:.2f} risk=${st['book_risk_usd']:.2f} ready={ready} actions={len(st.get('recent_actions', []))}", flush=True)
        except Exception as exc:
            print(f"[LiqFpLiveEngine] cycle error: {exc}", flush=True)
        time.sleep(max(15, args.poll_sec))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

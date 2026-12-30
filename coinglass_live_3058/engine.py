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
from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd

try:
    from quantdesk import execution as _qexec, market_making as _qmm, volatility as _qvol
except Exception:
    _qexec = _qmm = _qvol = None  # type: ignore[assignment]


def _garman_klass_vol_fallback(open_: Any, high: Any, low: Any, close: Any, periods: int = 252) -> float:
    """Causal Garman-Klass (1980) range volatility fallback matching quantdesk.volatility.garman_klass_vol."""
    c_ln2 = 2.0 * math.log(2.0) - 1.0
    vals = [
        0.5 * (math.log(float(h) / float(l)) ** 2) - c_ln2 * (math.log(float(c) / float(o)) ** 2)
        for o, h, l, c in zip(open_, high, low, close)
    ]
    if not vals:
        return 0.0
    return float(math.sqrt(max(0.0, float(periods) * (sum(vals) / float(len(vals))))))

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from coinglass_live_3058.store import (
    BTC_LAG_MAX_CONC,
    CG3058Store,
    COMM7_MAX_CONC,
    COMM7_MAX_HOLD_SEC,
    CORE_LANE_MIN_QVOL24_USD,
    DELTA_3057_STATE,
    FIB_GP_MAX_CONC,
    FIB_GP_MAX_HOLD_SEC,
    FUND_STALE_MAX_SEC,
    OI_TRAP_MAX_CONC,
    OU_POC_MAX_CONC,
    PB_SHORT_MAX_CONC,
    PORTFOLIO_MAX_DIR,
    RAY1D_MAX_HOLD_SEC,
    VOLEXP_MAX_CONC,
    compute_chand_trail,
    compute_step4r_trail,
    is_fixed_exit_signal_key,
)
from liquidation_terminal.engine import liq_z2_tracker as lz
from liquidation_terminal.engine.z2_live_executor import (
    _detect_broker_clock_offset_sec,
    _pick_filling_mode,
    compute_spread_safe_server_sl,
)
from liquidation_terminal.engine.z2_scores import posmed_log1p_z, posmed_modz_log1p
from scripts.cg_legend_cdp_pull import fetch_coinglass_series

DATA_DIR = REPO_ROOT / "coinglass_live_3058" / "data" / "runtime"
SUMMARY_PATH = DATA_DIR / "backtest_summary.json"
LEGEND_HEALTH_PATH = DATA_DIR / "legend_health.json"
CRYPTOHFT_DIR = REPO_ROOT / "historical_data" / "cryptohft_agg_liq"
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


DELTA_MIN_RISK_INR = 50.0
DELTA_MAX_RISK_INR = 60.0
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
    tf_s = str(cfm.get("confirm_tf") or cfm.get("bos_tf") or "30m").lower().strip()
    if tf_s == "5m":
        return 300
    if tf_s == "15m":
        return 900
    return 1800
FACTOR_TWIN_GROUPS: dict[str, tuple[str, ...]] = {
    "GOLD": ("XAU", "PAXG", "XAUT"),
    "OIL": ("CL", "BZ"),
}
SNAPSHOT_DIR = REPO_ROOT / "coinglass_live_3058" / "data" / "runtime" / "stopmap_live"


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


def _resolve_cfm_atr(cfm: dict[str, Any]) -> float:
    """Resolve ATR across 30m/1H/4H confirmed payloads without KeyError on atr_h4/atr_1h."""
    raw = cfm.get("atr") or cfm.get("atr_h4") or cfm.get("atr_1h") or 0.0
    val = float(raw)
    if val > 0.0:
        return val
    return abs(float(cfm.get("entry_px") or 0.0) - float(cfm.get("sl_px") or 0.0)) / 2.5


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
        except Exception as exc:
            self._log_throttled(f"SNAP_ERR:{sym}", 300, "SNAP_IO_ERR", f"{sym} snapshot append failed: {exc}", level="WARN", sym=sym)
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
                "closed_open": float(c["open"]),
                "price": px,
                "high": float(c["high"]),
                "low": float(c["low"]),
                "closed_high": float(c["high"]),
                "closed_low": float(c["low"]),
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
        return {"fund_bp": None, "fund_bp_24h": None, "fund_z_6d": None, "fund_z_14d": None, "fund_age_s": None, "history": []}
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
        return {"fund_bp": None, "fund_bp_24h": None, "fund_z_6d": None, "fund_z_14d": None, "fund_age_s": None, "history": []}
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
    vals_24h = vals[-3:]
    return {
        "fund_bp": round(last_bp, 4),
        "fund_bp_24h": round(sum(vals_24h) / len(vals_24h), 4) if vals_24h else None,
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


SP_EMA1597_MODEL = "SP_SMA2200_30M_BOS_OI"
SP_SMA_SPAN = 2200  # 45.8d exact equal-weighted arithmetic SMA (zero seed drift)
SP_EMA1597_SYMS_21: frozenset[str] = frozenset({
    # Exact verified L1 SP_21 crypto universe (BF32 overlap: N=573, IS +75.1R, OOS +122.9R, Stress +117.7R)
    "AAVE", "ADA", "ARB", "BNB", "BTC", "DOGE", "DOT", "ETH", "FIL", "INJ",
    "LINK", "LTC", "NEAR", "OP", "SEI", "SOL", "SUI", "TRX", "UNI", "XLM", "XRP",
})
SP_EMA1597_SYMS_19 = SP_EMA1597_SYMS_21  # backward-compatible alias
SP_EMA1597_SYMS_25 = SP_EMA1597_SYMS_21  # backward-compatible alias
SP_EMA1597_MAX_CONC = 8
SP_LIVE_DELTA_MAX_CONC = 6  # Unlocks wider SP coverage with SL-safe leverage & ₹50-₹60 sizing
SP_LIVE_MT5_SYMS: frozenset[str] = frozenset({"BTC", "ETH", "XLM"})  # tight-spread MT5 only (XRP 37bp/ADA 293bp/LTC 302bp excluded)
SP_EMA1597_RISK_USD = 15.0
SP_EMA1597_LIQZ_MIN = 1.75
SP_EMA1597_TTL = 12
SP_EMA1597_SHORT_BTC_MAX = -5.0
SP_EMA1597_SHORT_WICK_MIN = 0.35
SP_EMA1597_SHORT_OI_CF_MAX = -0.5
SP_EMA1597_LONG_BTC_MIN = 0.5
SP_EMA1597_LONG_ASSET_MIN = 0.5
SP_EMA1597_LONG_RSI_MIN = 52.0
SP_EMA1597_LONG_OI_CF_MAX = 0.0
SP_EMA1597_TP_R = 6.0  # 5m exact audit vs 8.0R: +1.8R higher at every hold (5d/6d/7d/8d/10d); CH325_6R_7D P(beats live)=96.4%
SP_EMA1597_SEED_TS = 1717200000  # 2024-06-01T00:00:00Z

# 4H S275 Multi-Watch Liq Breakout (ALL33, 542d: RawN=1029, RawMu=+0.231R, PF=1.43, C8=+114.5R, Sh8=+2.21, DSR33=22.7%)
# Default SHADOW_DRY_ONLY (brk4h_exec_enabled=False); operator may arm live after forward OOS review.
BRK4H_MODEL = "BRK4H_S275_4H_MULTIWATCH"
RAY1D_MODEL = "RAY1D_BEAR_F6_SYNC2"
RAY1D_SYNC_WIN_SEC = 4 * 3600
RAY1D_SYNC_MIN_OTHERS = 2  # CAUSAL_SYNC_4h >= 2 distinct other D60 assets in trailing 4h (cuts MDD -48%, PF 2.55, DSR145 84.7%)
RAY1D_CLIMAX_VOL_REL = 1.50
RAY1D_CLIMAX_MULT = 1.25
ORB1230_MODEL = "ORB1230_S_BEAR_SL1_CH25_8R"
ORB1230_MAX_CONC = 8
ORB1230_TP_R = 8.0
ORB1230_MIN_SL_PCT = 0.01
ORB1230_CHAND_MULT = 2.5
ORB1230_RISK_USD = 15.0
DELTA_GLOBAL_MAX_CONC = 8   # Max concurrent AT-RISK Delta trades (BE/profit-locked trades recycle slot!)
DELTA_MAX_HARD_SLOTS = 12   # Hard ceiling across all open+BE Delta positions
DELTA_MAX_CRYPTO_DIR = 5    # Max same-side at-risk non-commodity Delta trades (20K-MC verified correlation cap)
# IS-calibrated Inverse-Volatility Delta lane multipliers (D5_IV_WIRED_6 20K-MC: DSR 0.84, P5 $54.56 vs $24.99, Sh 2.55)
DELTA_IV_LANE_MULTS: dict[str, float] = {
    "SP_EMA1597": 0.75,
    "VWAP6H": 1.21,
    "TL4H": 0.66,
    "NEST4H1H": 1.35,
    "PB_SHORT": 0.71,
}
DELTA_TOP60_EXTRA_SYMS: tuple[str, ...] = (
    # Verified D60_F5_C4 Top-60 liquid Delta USD perps outside legacy BF39 (Binance TRADING + CG m30/liq + Delta {sym}USD)
    "1000BONK", "1000PEPE", "1000SHIB", "ASTER", "AVAX", "BCH", "BEAT", "BTW",
    "EIGEN", "ENA", "ETC", "ETHFI", "FARTCOIN", "GALA", "HBAR", "HYPE",
    "JUP", "LIT", "MON", "ONDO", "PAXG", "PENGU", "PUMP", "TAO",
    "TIA", "TRUMP", "VIRTUAL", "VVV", "WIF", "WLD", "WLFI", "XAUT",
    "XMR", "XPL", "ZEC", "ZEN", "ZRO",
)
RAY1D_D60_SYMS: frozenset[str] = frozenset({
    "1000BONK", "1000PEPE", "1000SHIB", "AAVE", "ADA", "APT", "ARB", "ASTER",
    "AVAX", "BCH", "BEAT", "BNB", "BTC", "BTW", "DASH", "DOGE",
    "DOT", "EIGEN", "ENA", "ETC", "ETH", "ETHFI", "FARTCOIN", "FIL",
    "GALA", "HBAR", "HYPE", "INJ", "JUP", "LINK", "LIT", "LTC",
    "MON", "NEAR", "ONDO", "OP", "PAXG", "PENGU", "PUMP", "SEI",
    "SOL", "SUI", "TAO", "TIA", "TRUMP", "TRX", "UNI", "VIRTUAL",
    "VVV", "WIF", "WLD", "WLFI", "XAUT", "XLM", "XMR", "XPL",
    "XRP", "ZEC", "ZEN", "ZRO",
})
RAY1D_LIVE_DELTA_MAX_CONC = 6
RAY1D_LIVE_DELTA_SMALL_WALLET_CAP = 5  # SL-safe dynamic leverage (~15-30x) halves IM/trade to accommodate more D60 assets
RAY1D_RESERVED_SLOTS = 1               # Guarantee >=1 slot of DELTA_GLOBAL_MAX_CONC reserved for RAY1D F6_SYNC2
RAY1D_LIVE_MIN_LOT_MAX_EQ_PCT = 0.05   # Hard single-lot stressed-risk guard for RAY1D/BOS5M (5% equity)
DELTA_CATASTROPHE_MAX_EQ_PCT = 0.10    # Global stressed-risk catastrophe guard across all Delta sleeves (10% equity)


def min_lot_risk_exceeds_guard(plan_risk_usd: float, eq_usd: float, inr_per_usd: float) -> bool:
    """Return True when single-lot risk exceeds min(5% equity, 1.35x DELTA_MAX_RISK_INR / inr_rate)."""
    if not (eq_usd > 0.0 and inr_per_usd > 0.0):
        return True
    cap_usd = min(
        float(eq_usd) * RAY1D_LIVE_MIN_LOT_MAX_EQ_PCT,
        (DELTA_MAX_RISK_INR * 1.35) / float(inr_per_usd),
    )
    return float(plan_risk_usd) > cap_usd
RAY1D_MAX_CONC = 8
RAY1D_TP_R = 5.0
RAY1D_CHAND_MULT = 2.5
RAY1D_MIN_SL_PCT = 0.01
RAY1D_RISK_USD = 15.0
RAY1D_LOSS_COOLDOWN_SEC = 4 * 3600
BOS5M_MODEL = "BOS5M_Z175_S_BEAR_STEP4R_8R"
BOS5M_LIVE_DELTA_MAX_CONC = 6
BOS5M_LIVE_DELTA_SMALL_WALLET_CAP = 4
BOS5M_MIN_SL_PCT = 0.01
BOS5M_TP_R = 8.0
BOS5M_LOSS_COOLDOWN_SEC = 4 * 3600
BOS5M_MAX_HOLD_SEC = 48 * 3600
BOS5M_FRESH_MAX_SEC = 900
BRK4H_SYMS_33: frozenset[str] = SP_EMA1597_SYMS_21 | frozenset({
    "APT", "AVAX", "BCH", "ETC", "GTC", "HBAR", "LDO", "ONDO", "STRK", "TAO", "TIA", "ZEC",
})
BRK4H_SMA_SPAN = 275  # 45.8d on 4H bars
BRK4H_Z_WIN = 36      # 6d on 4H bars
BRK4H_Z_MIN = 1.25
BRK4H_TTL = 6         # 24h on 4H bars
BRK4H_MAX_RNG_PCT = 5.0
BRK4H_SL_ATR_MULT = 3.5
BRK4H_TP_R = 2.0
BRK4H_MAX_CONC = 8
BRK4H_LIVE_DELTA_MAX_CONC = 3
BRK4H_RISK_USD = 15.0
BRK4H_BAR_SEC = 14400
BRK4H_MAX_HOLD_SEC = 120 * 14400  # 20d
BRK4H_LOSS_COOLDOWN_SEC = 12 * 3600  # Sym LOSS 12h cooldown (542d: +114.5R->+130.0R, DD -23.9->-16.7R, Sh8 2.21->2.49, 6/6 Q+)

# Lane L3b: VWAP4H_S275_W9_BAND (ALL33 542d: RawN=430, mu=+0.456R, PF 2.05, C8=+83.5R, ALL33=+196.1R, DSR33=36.0%, exact placebo p=0.0000, cSP=+0.208)
VWAP4H_MODEL = "VWAP4H_S275_W9_BAND"
VWAP4H_SYMS_33: frozenset[str] = BRK4H_SYMS_33
VWAP4H_SMA_SPAN = 275
VWAP4H_Z_WIN = 36
VWAP4H_Z_MIN = 1.25
VWAP4H_TTL = 6
VWAP4H_MAX_RNG_PCT = 5.0
VWAP4H_VZ_MIN = 1.0
VWAP4H_VZ_MAX = 2.5
VWAP4H_BRK_MIN_PCT = 0.25
VWAP4H_BRK_MAX_PCT = 1.50
VWAP4H_SL_ATR_MULT = 3.5
VWAP4H_TP_R = 3.0  # Upgraded FIXED_2R -> FIXED_3R (542d: +83.5R->+97.0R, DD -17.6->-16.1R, DSR33 36.0%->49.0%, placebo p=0.0040)
VWAP4H_MAX_CONC = 8
VWAP4H_LIVE_DELTA_MAX_CONC = 3
VWAP4H_RISK_USD = 15.0
VWAP4H_MAX_HOLD_SEC = 120 * 14400  # 20d

# Lane L4: VWAP6H_S183_W9_BAND (ALL33 542d: RawN=275, WR 57.8%, PF 2.30, C8=+76.1R, DD -14.3R, Sh 2.21, DSR33=33.5%, exact placebo p=0.0000!)
VWAP6H_MODEL = "VWAP6H_S183_W9_BAND"
VWAP6H_BAR_SEC = 21600
VWAP6H_MULT = 12
VWAP6H_SMA_SPAN = 183  # 45.8d on 6H bars
VWAP6H_Z_WIN = 24      # 6d on 6H bars
VWAP6H_TP_R = 2.0
VWAP6H_MAX_CONC = 8
VWAP6H_LIVE_DELTA_MAX_CONC = 3
VWAP6H_RISK_USD = 15.0
VWAP6H_MAX_HOLD_SEC = 80 * 21600  # 20d
EWMA94_LAMBDA = 0.94
EWMA94_BTC_Q75_PCT = 2.451  # IS-frozen (<2026-06-01 UTC) BTC D-1 EWMA(λ=0.94) Q75 daily sigma %

# Lane L5: TL6H_S183_6H_E4_P2 (Upgraded from 4H S275 via F6 audit -> L5_CRY_6H_e4_p2: BF32 N=866 WR 54.3% PF 1.62 +245.0R)
TL4H_MODEL = "TL6H_S183_6H_E4_P2"
TL4H_BAR_SEC = 21600
TL4H_SMA_SPAN = 183
TL4H_Z_WIN = 24
TL4H_Z_MIN = 1.25
TL4H_PIV_K = 3
TL4H_MIN_SEP = 4
TL4H_MAX_AGE = 140
TL4H_BRK_TOL = 0.001
TL4H_LIQ_WIN = 6
TL4H_SL_ATR_MULT = 3.5
TL4H_TP_R = 2.5
TL4H_LONG_PREM_MIN_BP = -2.0
TL4H_MAX_CONC = 8
TL4H_LIVE_DELTA_MAX_CONC = 3
TL4H_RISK_USD = 15.0

# Lane L6: NEST4H1H_E233_LIQ24_W9_3R (18M ALL33: +82.5R, 20bp +62.9R, DSR 48.2% | CRY252 E233: N=700, +201.9R, 20bp +122.7R, DSR 77.8%, placebo p=0.0160)
NEST_MODEL = "NEST4H1H_E233_LIQ24_W9_3R"
NEST_SYMS_37: frozenset[str] = BRK4H_SYMS_33 | frozenset({"HYPE", "RIVER", "BEAT", "PAXG"})
# Strict BrightFunded 32 crypto universe for L2-L6 SHADOW_DRY_ONLY evaluation (keeps L1/BRK4H_SYMS_33/NEST_SYMS_37 backward-compat intact)
BF_CRYPTO_32: frozenset[str] = frozenset({
    "AAVE", "ADA", "ALGO", "APT", "ARB", "BNB", "BTC", "CRV",
    "DASH", "DOGE", "DOT", "ETH", "FIL", "INJ", "LDO", "LINK",
    "LTC", "NEAR", "NEO", "OP", "POL", "RENDER", "RUNE", "SEI",
    "SOL", "STX", "SUI", "TRX", "UNI", "WOO", "XLM", "XRP",
})
# Strictly BrightFunded 32 crypto only (blocks retired non-BF tokens like RIVER/HYPE/BEAT/PAXG from DRY/SHADOW fills)
BRK4H_SHADOW_SYMS: frozenset[str] = BF_CRYPTO_32
NEST_SHADOW_SYMS: frozenset[str] = BF_CRYPTO_32

# Strategy 7: 4H Fib Pullback (Golden Pocket 0.618-0.786 Bear + Chandelier 2.0x ATR @2.5R, floor 0.0R, 7d max)
FIB_GP_MODEL = "FIB_GP_4H_CH2"
FIB_GP_PIV_K = 3
FIB_GP_EMA_SPAN = 233
FIB_GP_IMPULSE_ATR = 3.0
FIB_GP_MAX_AGE = 36
FIB_GP_SL_ATR_MULT = 1.5
FIB_GP_TP_R = 8.0
FIB_GP_RISK_USD = 15.0

# Strategy 8: 4H Commodity Liq (Binance-only #liq_kline on 7 BrightFunded commodities, z36>1.5, EMA233, TTL=6, 3.0R, 10d max)
BF_COMM_7: frozenset[str] = frozenset({"BZ", "CL", "NATGAS", "XAG", "XAU", "XPD", "XPT"})
COMM7_MODEL = "COMM7_4H_BN_3R"
COMM7_EMA_SPAN = 233
COMM7_Z_WIN = 36
COMM7_Z_MIN = 1.5
COMM7_TTL = 6
COMM7_SL_ATR_MULT = 3.0
COMM7_TP_R = 3.0
COMM7_RISK_USD = 15.0
NEST_OUT_BAR_SEC = 14400
NEST_INN_BAR_SEC = 3600
NEST_INN_EMA_SPAN = 233   # 9.7d EMA on 1H bars (18M opt winner)
NEST_INN_SMA_SPAN = NEST_INN_EMA_SPAN  # backward-compatible alias
NEST_INN_Z_WIN = 144      # 6d on 1H bars
NEST_Z_MIN = 1.25
NEST_PIV_K = 3
NEST_MIN_SEP = 4
NEST_OUT_MAX_AGE = 160
NEST_INN_MAX_AGE = 140
NEST_STEEP_MULT = 1.5
NEST_SLOPE_NORM_4X = False  # Audited via research/audit_and_validate_8gates.py before toggling live parity
NEST_BRK_TOL = 0.001
NEST_LIQ_WIN = 24
NEST_SL_ATR_MULT = 3.5
NEST_TP_R = 3.5  # Upgraded 3.0 -> 3.5 + 24h < 0.25R Early Cut (PF 1.94->2.17, Core 6 PF 1.71->1.79, Sh 2.99, SPA 0.0010)
NEST_MAX_CONC = 8
NEST_LIVE_DELTA_MAX_CONC = 3
NEST_RISK_USD = 15.0

META_ML_PATH = Path(__file__).resolve().parent / "data" / "meta_ml_model.json"
PORTFOLIO_HEADLINE_PATH = Path(__file__).resolve().parent / "data" / "portfolio_headline.json"


def _load_json_safe(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except Exception:
        return {}


def _score_meta_lr(model: dict[str, Any], feat_map: dict[str, float | None]) -> tuple[float | None, float | None]:
    """Pure-Python zero-dep logistic meta-scorer (META_LR_V1, WF OOS AUC 0.5455, 30-shuffle p=0.0000)."""
    feats = model.get("features") or []
    meds = model.get("medians") or []
    means = model.get("means") or []
    stds = model.get("stds") or []
    coefs = model.get("coefs") or []
    if not feats or len(coefs) != len(feats):
        return None, None
    z = float(model.get("intercept") or 0.0)
    for i, fn in enumerate(feats):
        v = feat_map.get(fn)
        x = float(v) if (v is not None and math.isfinite(float(v))) else float(meds[i])
        sd = float(stds[i]) if float(stds[i]) > 1e-12 else 1.0
        z += ((x - float(means[i])) / sd) * float(coefs[i])
    z = max(-20.0, min(20.0, z))
    prob = 1.0 / (1.0 + math.exp(-z))
    mult = max(0.25, min(1.50, 1.0 + 3.0 * (prob - 0.46)))
    return round(prob, 4), round(mult, 2)


def _resample_m30_to_tf(closed_m30: list[dict[str, Any]], bar_sec: int, cnt_req: int) -> list[dict[str, Any]]:
    """Aggregate complete closed 30m bars into closed HTF bars (4H: cnt==8, 6H: cnt==12)."""
    buckets: dict[int, list[dict[str, Any]]] = {}
    for c in closed_m30:
        t = int(c["time"])
        b = (t // bar_sec) * bar_sec
        buckets.setdefault(b, []).append(c)
    out: list[dict[str, Any]] = []
    for b in sorted(buckets):
        grp = sorted(buckets[b], key=lambda x: int(x["time"]))
        if len(grp) != cnt_req:
            continue
        out.append({
            "time": b,
            "open": float(grp[0]["open"]),
            "high": max(float(x["high"]) for x in grp),
            "low": min(float(x["low"]) for x in grp),
            "close": float(grp[-1]["close"]),
            "qvol": sum(float(x.get("qvol") or 0.0) for x in grp),
            "short_liq": sum(float(x.get("short_liq") or 0.0) for x in grp),
            "long_liq": sum(float(x.get("long_liq") or 0.0) for x in grp),
        })
    return out


def evaluate_vwap_htf_w9b(
    sym: str,
    candles_m30: list[dict[str, Any]],
    hist_m30_closes: dict[int, float] | None = None,
    *,
    bar_sec: int,
    cnt_req: int,
    sma_span: int,
    z_win: int,
    tp_r: float,
    key_prefix: str,
    btc_fcvd7d_pct: float | None = None,
    oi_c1d_pct: float | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Generic causal HTF W9B evaluator (shared 1:1 across 4H S275 3R & 6H S183 2R!)."""
    sym_u = str(sym).upper()
    empty = {f"{key_prefix}_dist_pct": None, f"{key_prefix}_vz": None, f"{key_prefix}_watch": None, f"{key_prefix}_raw_trigger": None, f"{key_prefix}_confirmed": None}
    if sym_u not in BRK4H_SHADOW_SYMS:
        return empty
    now_i = int(time.time() if now_ts is None else now_ts)
    closed_m30 = sorted(
        {int(c["time"]): c for c in candles_m30 if (int(c["time"]) + 1800) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    bars = [b for b in _resample_m30_to_tf(closed_m30, bar_sec, cnt_req) if (int(b["time"]) + bar_sec) <= now_i]
    if len(bars) < 20:
        return empty
    closes_map: dict[int, float] = {}
    if hist_m30_closes:
        for t30 in sorted(hist_m30_closes):
            if (int(t30) + 1800) <= now_i:
                bh = (int(t30) // bar_sec) * bar_sec
                if (bh + bar_sec) <= now_i and float(hist_m30_closes[t30]) > 0.0:
                    closes_map[bh] = float(hist_m30_closes[t30])
    live_ts = {int(b["time"]) for b in bars}
    for b in bars:
        closes_map[int(b["time"])] = float(b["close"])
    sma_map: dict[int, float] = {}
    ts_s = sorted(closes_map)
    if len(ts_s) >= sma_span:
        vals = [closes_map[t] for t in ts_s]
        run = sum(vals[:sma_span])
        if ts_s[sma_span - 1] in live_ts:
            sma_map[ts_s[sma_span - 1]] = run / sma_span
        for idx_s in range(sma_span, len(vals)):
            run += vals[idx_s] - vals[idx_s - sma_span]
            ti = ts_s[idx_s]
            if ti in live_ts:
                sma_map[ti] = run / sma_span
    n = len(bars)
    hi = [float(b["high"]) for b in bars]
    lo = [float(b["low"]) for b in bars]
    cl = [float(b["close"]) for b in bars]
    slq = [float(b["short_liq"]) for b in bars]
    llq = [float(b["long_liq"]) for b in bars]
    atr = _atr14_series(hi, lo, cl)
    vz_arr = _compute_h4_utc_vwap_z(bars)
    vz15_arr = _compute_bar_offset_vwap_z(bars, 15 * 3600)
    sqz_on_arr = _sqzmom_sqz_on_series(hi, lo, cl)
    last_t = int(bars[-1]["time"])
    last_sma = sma_map.get(last_t)
    dist_pct = ((cl[-1] / last_sma) - 1.0) * 100.0 if (last_sma is not None and last_sma > 0.0) else None
    last_vz = vz_arr[-1]

    def _lz(arr: list[float], idx: int) -> float | None:
        val = arr[idx]
        if val <= 0.0: return None
        hist = arr[max(0, idx - z_win):idx]
        if sum(1 for x in hist if x > 0.0) < 10: return None
        return posmed_log1p_z(hist, val, win=z_win)

    watches: list[dict[str, Any]] = []
    latest_confirm = latest_raw = None
    for i in range(max(14, n - 24), n):
        cur_t = int(bars[i]["time"])
        triggered: list[dict[str, Any]] = []
        kept: list[dict[str, Any]] = []
        for w in watches:
            if i - w["sp_i"] > VWAP4H_TTL: continue
            sd_ = w["side"]
            if sd_ == "long":
                if cl[i] < w["lo"]: continue
                dp = (cl[i] - w["hi"]) / max(1e-12, w["hi"]) * 100.0
            else:
                if cl[i] > w["hi"]: continue
                dp = (w["lo"] - cl[i]) / max(1e-12, w["lo"]) * 100.0
            if VWAP4H_BRK_MIN_PCT < dp <= VWAP4H_BRK_MAX_PCT:
                triggered.append({**w, "brk_pct": dp})
            elif dp <= VWAP4H_BRK_MIN_PCT:
                kept.append(w)
        watches = kept
        if triggered and atr[i] > 0.0 and cur_t in sma_map and sma_map[cur_t] > 0.0:
            triggered.sort(key=lambda z: z["sp_i"], reverse=True)
            bar_dist = ((cl[i] / sma_map[cur_t]) - 1.0) * 100.0
            for w in triggered:
                sd_ = w["side"]; sgn = 1.0 if sd_ == "long" else -1.0
                if sgn * bar_dist < 0.0: continue
                ep = cl[i]; at = atr[i]; risk = VWAP4H_SL_ATR_MULT * at
                if risk <= 1e-12: continue
                sl_px = ep - sgn * risk
                tp_px = max(ep * 0.05, ep + sgn * tp_r * risk) if sgn < 0 else (ep + sgn * tp_r * risk)
                cand = {
                    "sym": sym_u, "side": sd_, "confirm_bar_ts": cur_t,
                    "spike_bar_ts": int(bars[w["sp_i"]]["time"]),
                    "confirm_tf": f"{bar_sec // 3600}h", "bars_ago_from_now": (n - 1) - i,
                    "entry_px": ep, "sl_px": sl_px, "tp_px": tp_px, "tp_r": tp_r,
                    "short_z": float(w["z"]) if sd_ == "long" else 0.0,
                    "long_z": float(w["z"]) if sd_ == "short" else 0.0,
                    "short_liq_usd": float(w["liq_usd"]) if sd_ == "long" else 0.0,
                    "long_liq_usd": float(w["liq_usd"]) if sd_ == "short" else 0.0,
                    "s275_dist_pct": round(bar_dist, 2),
                    "sp_vwap_z": round(float(w["vz"]), 2),
                    "brk_pct": round(float(w["brk_pct"]), 3),
                    "age_bars": i - w["sp_i"],
                    "atr_h4": round(at, 6),
                }
                if i == n - 1:
                    latest_raw = cand
                    bf_ok = (btc_fcvd7d_pct is not None and math.isfinite(btc_fcvd7d_pct) and (sgn * btc_fcvd7d_pct) >= 0.0)
                    oi_ok = (oi_c1d_pct is not None and math.isfinite(oi_c1d_pct) and oi_c1d_pct < 0.0)
                    if bf_ok and oi_ok:
                        cand["btc_fcvd7d_pct"] = round(float(btc_fcvd7d_pct), 2)
                        cand["oi_c1d_pct"] = round(float(oi_c1d_pct), 2)
                        cand["sp_sqz_on"] = sqz_on_arr[w["sp_i"]] if w["sp_i"] < len(sqz_on_arr) else None
                        v15 = vz15_arr[w["sp_i"]] if w["sp_i"] < len(vz15_arr) else None
                        cand["sp_vwap_z_15z"] = round(float(v15), 2) if (v15 is not None and math.isfinite(v15)) else None
                        latest_confirm = cand
                break
        vzi = vz_arr[i]
        if vzi is None or not math.isfinite(vzi) or cur_t not in sma_map or sma_map[cur_t] <= 0.0: continue
        bd_sp = ((cl[i] / sma_map[cur_t]) - 1.0) * 100.0
        for sd_, arr, opp, z_arr in (("long", slq, llq, slq), ("short", llq, slq, llq)):
            if arr[i] <= opp[i]: continue
            zv = _lz(z_arr, i)
            if zv is None or zv <= VWAP4H_Z_MIN: continue
            if sd_ == "long" and not (VWAP4H_VZ_MIN <= vzi < VWAP4H_VZ_MAX and bd_sp >= 0.0): continue
            if sd_ == "short" and not (-VWAP4H_VZ_MAX < vzi <= -VWAP4H_VZ_MIN and bd_sp <= 0.0): continue
            rng = hi[i] - lo[i]
            if rng <= 1e-12: continue
            base = lo[i] if sd_ == "long" else hi[i]
            if (rng / max(1e-12, base) * 100.0) <= VWAP4H_MAX_RNG_PCT:
                watches.append({"side": sd_, "sp_i": i, "hi": hi[i], "lo": lo[i], "z": float(zv), "vz": float(vzi), "liq_usd": float(arr[i])})
    active_watch = None
    if watches:
        nw = max(watches, key=lambda z: z["sp_i"])
        active_watch = {
            "side": nw["side"], "trigger_px": nw["hi"] if nw["side"] == "long" else nw["lo"],
            "spike_bar_ts": int(bars[nw["sp_i"]]["time"]), "bars_left": max(0, VWAP4H_TTL - ((n - 1) - nw["sp_i"])),
            "z": round(float(nw["z"]), 2), "vz": round(float(nw["vz"]), 2), "watches_cnt": len(watches),
        }
    return {
        f"{key_prefix}_dist_pct": round(dist_pct, 2) if dist_pct is not None else None,
        f"{key_prefix}_vz": round(float(last_vz), 2) if (last_vz is not None and math.isfinite(last_vz)) else None,
        f"{key_prefix}_watch": active_watch,
        f"{key_prefix}_raw_trigger": latest_raw,
        f"{key_prefix}_confirmed": latest_confirm if (latest_confirm and latest_confirm["bars_ago_from_now"] == 0) else None,
    }


def _resample_m30_to_h4(closed_m30: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate complete closed 30m bars (cnt == 8) into closed 4H OHLC + qvol + liq bars."""
    buckets: dict[int, list[dict[str, Any]]] = {}
    for c in closed_m30:
        t = int(c["time"])
        b = (t // BRK4H_BAR_SEC) * BRK4H_BAR_SEC
        buckets.setdefault(b, []).append(c)
    out: list[dict[str, Any]] = []
    for b in sorted(buckets):
        grp = sorted(buckets[b], key=lambda x: int(x["time"]))
        if len(grp) != 8:
            continue
        out.append({
            "time": b,
            "open": float(grp[0]["open"]),
            "high": max(float(x["high"]) for x in grp),
            "low": min(float(x["low"]) for x in grp),
            "close": float(grp[-1]["close"]),
            "qvol": sum(float(x.get("qvol") or 0.0) for x in grp),
            "short_liq": sum(float(x.get("short_liq") or 0.0) for x in grp),
            "long_liq": sum(float(x.get("long_liq") or 0.0) for x in grp),
        })
    return out


def _build_htf_sma_map(
    bars: list[dict[str, Any]],
    *,
    bar_sec: int,
    sma_span: int,
    hist_m30_closes: dict[int, float] | None = None,
    hist_htf_closes: dict[int, float] | None = None,
    now_ts: int,
) -> dict[int, float]:
    """Compute exact causal SMA(sma_span) on closed HTF bars seeded from 30m/HTF historical closes."""
    closes_map: dict[int, float] = {}
    if hist_htf_closes:
        for th, cv in hist_htf_closes.items():
            th_i = (int(th) // bar_sec) * bar_sec
            if (th_i + bar_sec) <= now_ts and float(cv) > 0.0:
                closes_map[th_i] = float(cv)
    if hist_m30_closes:
        for t30 in sorted(hist_m30_closes):
            if (int(t30) + 1800) <= now_ts:
                bh = (int(t30) // bar_sec) * bar_sec
                if (bh + bar_sec) <= now_ts and float(hist_m30_closes[t30]) > 0.0:
                    closes_map[bh] = float(hist_m30_closes[t30])
    live_ts = {int(b["time"]) for b in bars}
    for b in bars:
        closes_map[int(b["time"])] = float(b["close"])
    ts_s = sorted(closes_map)
    sma_map: dict[int, float] = {}
    if len(ts_s) >= sma_span:
        vals = [closes_map[t] for t in ts_s]
        run = sum(vals[:sma_span])
        if ts_s[sma_span - 1] in live_ts:
            sma_map[ts_s[sma_span - 1]] = run / sma_span
        for idx_s in range(sma_span, len(vals)):
            run += vals[idx_s] - vals[idx_s - sma_span]
            ti = ts_s[idx_s]
            if ti in live_ts:
                sma_map[ti] = run / sma_span
    return sma_map


def _build_htf_ema_map(
    bars: list[dict[str, Any]],
    *,
    bar_sec: int,
    ema_span: int,
    hist_m30_closes: dict[int, float] | None = None,
    hist_htf_closes: dict[int, float] | None = None,
    now_ts: int,
) -> dict[int, float]:
    """Compute exact causal EMA(ema_span) on closed HTF bars matching research `_dist_ema`."""
    closes_map: dict[int, float] = {}
    if hist_htf_closes:
        for th, cv in hist_htf_closes.items():
            th_i = (int(th) // bar_sec) * bar_sec
            if (th_i + bar_sec) <= now_ts and float(cv) > 0.0:
                closes_map[th_i] = float(cv)
    if hist_m30_closes:
        for t30 in sorted(hist_m30_closes):
            if (int(t30) + 1800) <= now_ts:
                bh = (int(t30) // bar_sec) * bar_sec
                if (bh + bar_sec) <= now_ts and float(hist_m30_closes[t30]) > 0.0:
                    closes_map[bh] = float(hist_m30_closes[t30])
    live_ts = {int(b["time"]) for b in bars}
    for b in bars:
        closes_map[int(b["time"])] = float(b["close"])
    ts_s = sorted(closes_map)
    ema_map: dict[int, float] = {}
    if not ts_s:
        return ema_map
    a = 2.0 / (ema_span + 1.0)
    e = float(closes_map[ts_s[0]])
    min_i = max(15, ema_span // 2)
    for idx_s in range(1, len(ts_s)):
        e = a * float(closes_map[ts_s[idx_s]]) + (1.0 - a) * e
        ti = ts_s[idx_s]
        if idx_s >= min_i and e > 0.0 and ti in live_ts:
            ema_map[ti] = e
    return ema_map


def _build_tl_state(
    bars: list[dict[str, Any]],
    *,
    piv_k: int = 3,
    min_sep: int = 4,
    max_age: int = 140,
) -> list[dict[str, float] | None]:
    """Causal trendline channel state (upper/lower projection + %-slope per bar) for each bar."""
    n = len(bars)
    out: list[dict[str, float] | None] = [None] * n
    if n < 2 * piv_k + min_sep + 2:
        return out
    hi = [float(b["high"]) for b in bars]
    lo = [float(b["low"]) for b in bars]
    cl = [float(b["close"]) for b in bars]
    ph_list: list[tuple[int, int, float]] = []
    pl_list: list[tuple[int, int, float]] = []
    for p in range(piv_k, n - piv_k):
        win_h = hi[p - piv_k:p + piv_k + 1]
        mx = max(win_h)
        if math.isfinite(hi[p]) and hi[p] == mx and sum(1 for v in win_h if v == mx) == 1:
            ph_list.append((p + piv_k, p, hi[p]))
        win_l = lo[p - piv_k:p + piv_k + 1]
        mn = min(win_l)
        if math.isfinite(lo[p]) and lo[p] == mn and sum(1 for v in win_l if v == mn) == 1:
            pl_list.append((p + piv_k, p, lo[p]))
    hi_ptr = lo_ptr = 0
    kh: list[tuple[int, float]] = []
    kl: list[tuple[int, float]] = []
    for i in range(n):
        while hi_ptr < len(ph_list) and ph_list[hi_ptr][0] <= i:
            kh.append((ph_list[hi_ptr][1], ph_list[hi_ptr][2]))
            hi_ptr += 1
        while lo_ptr < len(pl_list) and pl_list[lo_ptr][0] <= i:
            kl.append((pl_list[lo_ptr][1], pl_list[lo_ptr][2]))
            lo_ptr += 1
        if len(kh) < 2 or len(kl) < 2:
            continue
        ph1, h1 = kh[-2]; ph2, h2 = kh[-1]
        pl1, l1 = kl[-2]; pl2, l2 = kl[-1]
        if (ph2 - ph1) < min_sep or (pl2 - pl1) < min_sep:
            continue
        if (i - ph1) > max_age or (i - pl1) > max_age:
            continue
        mh = (h2 - h1) / float(ph2 - ph1)
        ml = (l2 - l1) / float(pl2 - pl1)
        ui = h2 + mh * float(i - ph2)
        li = l2 + ml * float(i - pl2)
        px = cl[i]
        if li < ui and px > 0.0:
            wp = (ui - li) / px * 100.0
            if 0.6 <= wp <= 35.0:
                out[i] = {"u": ui, "l": li, "s_hi": mh / px * 100.0, "s_lo": ml / px * 100.0}
    return out


def _max_liq_z_window(
    slq: list[float],
    llq: list[float],
    idx: int,
    z_win: int,
    liq_win: int,
) -> tuple[float, float, float]:
    """Return (max_z, max_short_z, max_long_z) over trailing liq_win bars ending at idx."""
    mx_s = 0.0
    mx_l = 0.0
    i0 = max(10, idx - liq_win + 1)
    for j in range(i0, idx + 1):
        hs = slq[max(0, j - z_win):j]
        if slq[j] > 0.0 and sum(1 for x in hs if x > 0.0) >= 10:
            zs = posmed_log1p_z(hs, slq[j], win=z_win)
            if math.isfinite(zs) and zs > mx_s:
                mx_s = zs
        hl = llq[max(0, j - z_win):j]
        if llq[j] > 0.0 and sum(1 for x in hl if x > 0.0) >= 10:
            zl = posmed_log1p_z(hl, llq[j], win=z_win)
            if math.isfinite(zl) and zl > mx_l:
                mx_l = zl
    return max(mx_s, mx_l), mx_s, mx_l


def evaluate_tl4h_brk(
    sym: str,
    candles_m30: list[dict[str, Any]],
    hist_m30_closes: dict[int, float] | None = None,
    *,
    h4_bars_override: list[dict[str, Any]] | None = None,
    btc_fcvd7d_pct: float | None = None,
    oi_c1d_pct: float | None = None,
    e4_slp_pct: float | None = None,
    prem24_bp: float | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Causal 6H Structural Trendline Breakout + SMA183 + Liq6 + 4H EMA233 Slope + Long Prem24>=-2bp + OI1d<0 (TP 2.5R)."""
    sym_u = str(sym).upper()
    empty = {"tl4h_dist_pct": None, "tl4h_watch": None, "tl4h_raw_trigger": None, "tl4h_confirmed": None}
    if sym_u not in BRK4H_SHADOW_SYMS:
        return empty
    now_i = int(time.time() if now_ts is None else now_ts)
    if h4_bars_override is not None:
        h4_bars = sorted(
            {int(b["time"]): b for b in h4_bars_override if (int(b["time"]) + TL4H_BAR_SEC) <= now_i}.values(),
            key=lambda x: int(x["time"]),
        )
    else:
        closed_m30 = sorted(
            {int(c["time"]): c for c in candles_m30 if (int(c["time"]) + 1800) <= now_i}.values(),
            key=lambda x: int(x["time"]),
        )
        h4_bars = [b for b in _resample_m30_to_tf(closed_m30, TL4H_BAR_SEC, 12) if (int(b["time"]) + TL4H_BAR_SEC) <= now_i]
    if len(h4_bars) < 20:
        return empty

    sma_map = _build_htf_sma_map(h4_bars, bar_sec=TL4H_BAR_SEC, sma_span=TL4H_SMA_SPAN, hist_m30_closes=hist_m30_closes, now_ts=now_i)
    tl_states = _build_tl_state(h4_bars, piv_k=TL4H_PIV_K, min_sep=TL4H_MIN_SEP, max_age=TL4H_MAX_AGE)
    n = len(h4_bars)
    hi = [float(b["high"]) for b in h4_bars]
    lo = [float(b["low"]) for b in h4_bars]
    cl = [float(b["close"]) for b in h4_bars]
    slq = [float(b.get("short_liq") or 0.0) for b in h4_bars]
    llq = [float(b.get("long_liq") or 0.0) for b in h4_bars]
    atr = _atr14_series(hi, lo, cl)

    last_t = int(h4_bars[-1]["time"])
    last_sma = sma_map.get(last_t)
    dist_pct = ((cl[-1] / last_sma) - 1.0) * 100.0 if (last_sma is not None and last_sma > 0.0) else None

    i = n - 1
    st_cur = tl_states[i]
    st_prev = tl_states[i - 1] if i >= 1 else None
    watch_info: dict[str, Any] | None = None
    if st_cur is not None and dist_pct is not None:
        if st_cur["s_hi"] < -1e-4 and dist_pct >= 0.0:
            watch_info = {"side": "long", "trigger_px": round(st_cur["u"] * (1.0 + TL4H_BRK_TOL), 6), "spike_bar_ts": last_t, "bars_left": None, "line_pct": round((st_cur["u"] / cl[-1] - 1.0) * 100.0, 2)}
        elif st_cur["s_lo"] > 1e-4 and dist_pct <= 0.0:
            watch_info = {"side": "short", "trigger_px": round(st_cur["l"] * (1.0 - TL4H_BRK_TOL), 6), "spike_bar_ts": last_t, "bars_left": None, "line_pct": round((cl[-1] / st_cur["l"] - 1.0) * 100.0, 2)}

    raw_trig: dict[str, Any] | None = None
    confirmed: dict[str, Any] | None = None
    if st_cur is not None and st_prev is not None and atr[i] > 0.0 and last_sma is not None and last_sma > 0.0:
        fire_side: str | None = None
        if st_cur["s_hi"] < -1e-4 and cl[i] > st_cur["u"] * (1.0 + TL4H_BRK_TOL) and cl[i - 1] <= st_prev["u"] * (1.0 + TL4H_BRK_TOL) and cl[i] >= last_sma:
            fire_side = "long"
        elif st_cur["s_lo"] > 1e-4 and cl[i] < st_cur["l"] * (1.0 - TL4H_BRK_TOL) and cl[i - 1] >= st_prev["l"] * (1.0 - TL4H_BRK_TOL) and cl[i] <= last_sma:
            fire_side = "short"
        if fire_side is not None:
            mxz, mxs, mxl = _max_liq_z_window(slq, llq, i, TL4H_Z_WIN, TL4H_LIQ_WIN)
            if mxz > TL4H_Z_MIN:
                sgn = 1.0 if fire_side == "long" else -1.0
                ep = cl[i]
                at = atr[i]
                risk = TL4H_SL_ATR_MULT * at
                sl_px = ep - sgn * risk
                tp_px = max(ep * 0.05, ep + sgn * TL4H_TP_R * risk) if sgn < 0 else (ep + sgn * TL4H_TP_R * risk)
                cand = {
                    "sym": sym_u, "side": fire_side, "confirm_bar_ts": last_t, "spike_bar_ts": last_t,
                    "confirm_tf": "6h", "bars_ago_from_now": 0, "entry_px": ep, "sl_px": sl_px, "tp_px": tp_px, "tp_r": TL4H_TP_R,
                    "short_z": round(mxs, 2), "long_z": round(mxl, 2),
                    "tl_line_px": round(st_cur["u"] if fire_side == "long" else st_cur["l"], 6),
                    "s275_dist_pct": round(dist_pct or 0.0, 2), "atr_h4": round(at, 6),
                }
                raw_trig = cand
                oi_ok = (oi_c1d_pct is not None and math.isfinite(oi_c1d_pct) and oi_c1d_pct < 0.0)
                e4_ok = (e4_slp_pct is not None and math.isfinite(e4_slp_pct) and (sgn * e4_slp_pct) > 0.0)
                prem_ok = (fire_side == "short") or (
                    prem24_bp is not None and math.isfinite(prem24_bp) and prem24_bp >= TL4H_LONG_PREM_MIN_BP
                )
                if oi_ok and e4_ok and prem_ok:
                    cand["oi_c1d_pct"] = round(float(oi_c1d_pct), 2)
                    cand["e4_slp_pct"] = round(float(e4_slp_pct), 4)
                    if prem24_bp is not None and math.isfinite(prem24_bp):
                        cand["prem24_bp"] = round(float(prem24_bp), 2)
                    confirmed = cand
    return {
        "tl4h_dist_pct": round(dist_pct, 2) if dist_pct is not None else None,
        "tl4h_watch": watch_info,
        "tl4h_raw_trigger": raw_trig,
        "tl4h_confirmed": confirmed,
    }


def evaluate_nest4h1h_brk(
    sym: str,
    candles_m30: list[dict[str, Any]],
    hist_m30_closes: dict[int, float] | None = None,
    *,
    h4_bars_override: list[dict[str, Any]] | None = None,
    h1_bars_override: list[dict[str, Any]] | None = None,
    hist_1h_closes: dict[int, float] | None = None,
    btc_fcvd7d_pct: float | None = None,
    oi_c1d_pct: float | None = None,
    norm_slope_4x: bool = NEST_SLOPE_NORM_4X,
    now_ts: int | None = None,
) -> dict[str, Any]:
    sym_u = str(sym).upper()
    empty = {"nest_dist_pct": None, "nest_watch": None, "nest_raw_trigger": None, "nest_confirmed": None}
    if sym_u not in NEST_SHADOW_SYMS:
        return empty
    now_i = int(time.time() if now_ts is None else now_ts)
    closed_m30 = sorted(
        {int(c["time"]): c for c in candles_m30 if (int(c["time"]) + 1800) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    h4_bars = sorted(
        {int(b["time"]): b for b in (h4_bars_override if h4_bars_override is not None else _resample_m30_to_h4(closed_m30)) if (int(b["time"]) + NEST_OUT_BAR_SEC) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    h1_bars = sorted(
        {int(b["time"]): b for b in (h1_bars_override if h1_bars_override is not None else _resample_m30_to_tf(closed_m30, NEST_INN_BAR_SEC, 2)) if (int(b["time"]) + NEST_INN_BAR_SEC) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    if len(h4_bars) < 20 or len(h1_bars) < 30:
        return empty

    sma_map = _build_htf_ema_map(h1_bars, bar_sec=NEST_INN_BAR_SEC, ema_span=NEST_INN_EMA_SPAN, hist_m30_closes=hist_m30_closes, hist_htf_closes=hist_1h_closes, now_ts=now_i)
    tl_out = _build_tl_state(h4_bars, piv_k=NEST_PIV_K, min_sep=NEST_MIN_SEP, max_age=NEST_OUT_MAX_AGE)
    tl_inn = _build_tl_state(h1_bars, piv_k=NEST_PIV_K, min_sep=NEST_MIN_SEP, max_age=NEST_INN_MAX_AGE)
    ni = len(h1_bars)
    hi = [float(b["high"]) for b in h1_bars]
    lo = [float(b["low"]) for b in h1_bars]
    cl = [float(b["close"]) for b in h1_bars]
    slq = [float(b.get("short_liq") or 0.0) for b in h1_bars]
    llq = [float(b.get("long_liq") or 0.0) for b in h1_bars]
    atr = _atr14_series(hi, lo, cl)

    i = ni - 1
    cur_t = int(h1_bars[i]["time"])
    cur_close_t = cur_t + NEST_INN_BAR_SEC
    last_sma = sma_map.get(cur_t)
    dist_pct = ((cl[i] / last_sma) - 1.0) * 100.0 if (last_sma is not None and last_sma > 0.0) else None

    ko = -1
    for j in range(len(h4_bars) - 1, -1, -1):
        if (int(h4_bars[j]["time"]) + NEST_OUT_BAR_SEC) <= cur_close_t:
            ko = j
            break
    so = tl_out[ko] if ko >= 0 else None
    si = tl_inn[i]
    sip = tl_inn[i - 1] if i >= 1 else None

    nested_ok = bool(so is not None and si is not None and si["l"] > so["l"] * 0.995 and si["u"] < so["u"] * 1.005)
    slope_scale = 0.25 if norm_slope_4x else 1.0
    watch_info: dict[str, Any] | None = None
    if nested_ok and dist_pct is not None and so is not None and si is not None:
        so_lo_r = max(0.0025 if norm_slope_4x else 0.01, abs(so["s_lo"]) * slope_scale)
        so_hi_r = max(0.0025 if norm_slope_4x else 0.01, abs(so["s_hi"]) * slope_scale)
        if si["s_lo"] > 0.0 and si["s_lo"] >= NEST_STEEP_MULT * so_lo_r and cl[i] < so["u"] and dist_pct <= 0.0:
            watch_info = {"side": "short", "trigger_px": round(si["l"] * (1.0 - NEST_BRK_TOL), 6), "spike_bar_ts": cur_t, "bars_left": None, "steep_x": round(si["s_lo"] / so_lo_r, 1)}
        elif si["s_hi"] < 0.0 and abs(si["s_hi"]) >= NEST_STEEP_MULT * so_hi_r and cl[i] > so["l"] and dist_pct >= 0.0:
            watch_info = {"side": "long", "trigger_px": round(si["u"] * (1.0 + NEST_BRK_TOL), 6), "spike_bar_ts": cur_t, "bars_left": None, "steep_x": round(abs(si["s_hi"]) / so_hi_r, 1)}

    raw_trig: dict[str, Any] | None = None
    confirmed: dict[str, Any] | None = None
    if nested_ok and so is not None and si is not None and sip is not None and atr[i] > 0.0 and last_sma is not None and last_sma > 0.0:
        so_lo_r = max(0.0025 if norm_slope_4x else 0.01, abs(so["s_lo"]) * slope_scale)
        so_hi_r = max(0.0025 if norm_slope_4x else 0.01, abs(so["s_hi"]) * slope_scale)
        fire_side: str | None = None
        if (si["s_lo"] > 0.0 and si["s_lo"] >= NEST_STEEP_MULT * so_lo_r
                and cl[i] < si["l"] * (1.0 - NEST_BRK_TOL) and cl[i - 1] >= sip["l"] * (1.0 - NEST_BRK_TOL)
                and cl[i] < so["u"] and cl[i] <= last_sma):
            fire_side = "short"
        elif (si["s_hi"] < 0.0 and abs(si["s_hi"]) >= NEST_STEEP_MULT * so_hi_r
              and cl[i] > si["u"] * (1.0 + NEST_BRK_TOL) and cl[i - 1] <= sip["u"] * (1.0 + NEST_BRK_TOL)
              and cl[i] > so["l"] and cl[i] >= last_sma):
            fire_side = "long"
        if fire_side is not None:
            mxz, mxs, mxl = _max_liq_z_window(slq, llq, i, NEST_INN_Z_WIN, NEST_LIQ_WIN)
            if mxz > NEST_Z_MIN:
                sgn = 1.0 if fire_side == "long" else -1.0
                ep = cl[i]
                at = atr[i]
                risk = NEST_SL_ATR_MULT * at
                sl_px = ep - sgn * risk
                tp_px = max(ep * 0.05, ep + sgn * NEST_TP_R * risk) if sgn < 0 else (ep + sgn * NEST_TP_R * risk)
                cand = {
                    "sym": sym_u, "side": fire_side, "confirm_bar_ts": cur_t, "spike_bar_ts": cur_t,
                    "confirm_tf": "1h", "bars_ago_from_now": 0, "entry_px": ep, "sl_px": sl_px, "tp_px": tp_px, "tp_r": NEST_TP_R,
                    "short_z": round(mxs, 2), "long_z": round(mxl, 2),
                    "inn_line_px": round(si["u"] if fire_side == "long" else si["l"], 6),
                    "out_line_px": round(so["u"] if fire_side == "short" else so["l"], 6),
                    "s1100_dist_pct": round(dist_pct or 0.0, 2), "atr_1h": round(at, 6),
                }
                raw_trig = cand
                bf_ok = (btc_fcvd7d_pct is not None and math.isfinite(btc_fcvd7d_pct) and (sgn * btc_fcvd7d_pct) >= 0.0)
                oi_ok = (oi_c1d_pct is not None and math.isfinite(oi_c1d_pct) and oi_c1d_pct < 0.0)
                if bf_ok and oi_ok:
                    cand["btc_fcvd7d_pct"] = round(float(btc_fcvd7d_pct), 2)
                    cand["oi_c1d_pct"] = round(float(oi_c1d_pct), 2)
                    confirmed = cand
    return {
        "nest_dist_pct": round(dist_pct, 2) if dist_pct is not None else None,
        "nest_watch": watch_info,
        "nest_raw_trigger": raw_trig,
        "nest_confirmed": confirmed,
    }


def _ewm_series(vals: list[float], span: int | None = None, alpha: float | None = None) -> list[float]:
    """Pandas-compatible ewm(adjust=False).mean() in pure Python."""
    if not vals:
        return []
    a = float(alpha) if alpha is not None else (2.0 / (float(span or 1) + 1.0))
    out = [float(vals[0])]
    prev = out[0]
    for v in vals[1:]:
        prev = a * float(v) + (1.0 - a) * prev
        out.append(prev)
    return out


def _sma_atr14(hi: list[float], lo: list[float], cl: list[float]) -> list[float]:
    """SMA(14) True Range matching research/explore_chart_geometry_gann_elliott.py:atr14."""
    n = len(cl)
    if n == 0:
        return []
    tr = [float(hi[0]) - float(lo[0])]
    for i in range(1, n):
        tr.append(max(float(hi[i]) - float(lo[i]), abs(float(hi[i]) - float(cl[i - 1])), abs(float(lo[i]) - float(cl[i - 1]))))
    out = [0.0] * n
    run = 0.0
    for i, v in enumerate(tr):
        run += v
        if i >= 14:
            run -= tr[i - 14]
        if i >= 13:
            out[i] = run / 14.0
    return out


def _ewm_atr14(hi: list[float], lo: list[float], cl: list[float]) -> list[float]:
    n = len(cl)
    if n == 0:
        return []
    tr = [float(hi[0]) - float(lo[0])]
    for i in range(1, n):
        tr.append(max(float(hi[i]) - float(lo[i]), abs(float(hi[i]) - float(cl[i - 1])), abs(float(lo[i]) - float(cl[i - 1]))))
    return _ewm_series(tr, alpha=1.0 / 14.0)


def _causal_shift_z(arr: list[float], win: int = 36, min_periods: int = 10) -> list[float]:
    """Causal rolling z-score using strictly prior bars (matching pandas rolling.shift(1), ddof=1)."""
    n = len(arr)
    out = [0.0] * n
    for i in range(min_periods, n):
        j0 = max(0, i - win)
        sub = arr[j0:i]
        m = len(sub)
        if m < min_periods:
            continue
        mu = sum(sub) / m
        var = sum((x - mu) ** 2 for x in sub) / max(1, m - 1)
        sd = math.sqrt(var) if var > 0.0 else 0.0
        if sd > 1e-9:
            out[i] = (float(arr[i]) - mu) / sd
    return out


def evaluate_fib_gp_short(
    sym: str,
    h4_bars: list[dict[str, Any]],
    *,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Strategy 7 · 4H Fib Pullback (causal k=3 Golden Pocket 0.618-0.786 Bear, BF_CRYPTO_32 only)."""
    sym_u = str(sym).upper()
    empty = {"fib_gp_dist_pct": None, "fib_gp_watch": None, "fib_gp_confirmed": None}
    if sym_u not in BF_CRYPTO_32:
        return empty
    now_i = int(time.time() if now_ts is None else now_ts)
    bars = sorted(
        {int(b["time"]): b for b in h4_bars if (int(b["time"]) + 14400) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    if len(bars) < 50:
        return empty
    hi = [float(b["high"]) for b in bars]
    lo = [float(b["low"]) for b in bars]
    cl = [float(b["close"]) for b in bars]
    ema = _ewm_series(cl, span=FIB_GP_EMA_SPAN)
    atr = _sma_atr14(hi, lo, cl)
    n = len(bars)
    i = n - 1
    ema_i = ema[i]
    dist_pct = ((cl[i] / ema_i) - 1.0) * 100.0 if ema_i > 0.0 else None
    slope5 = ema[i] - ema[i - 5]
    bear = (cl[i] < ema_i) and (slope5 < 0.0)
    at = atr[i]
    if at <= 0.0:
        return {"fib_gp_dist_pct": round(dist_pct, 2) if dist_pct is not None else None, "fib_gp_watch": None, "fib_gp_confirmed": None}

    # Strictly causal pivots: at bar i, only pivot centers p <= i - FIB_GP_PIV_K are revealed (matches research causal_pivots)
    k = FIB_GP_PIV_K
    ph1, ph1_v = -1, 0.0
    pl1, pl1_v = -1, 0.0
    for p in range(k, i - k + 1):
        hp = hi[p]
        if all(hp >= hi[p - d] and hp >= hi[p + d] for d in range(1, k + 1)):
            ph1, ph1_v = p, hp
        lp = lo[p]
        if all(lp <= lo[p - d] and lp <= lo[p + d] for d in range(1, k + 1)):
            pl1, pl1_v = p, lp

    watch_info: dict[str, Any] | None = None
    confirmed: dict[str, Any] | None = None
    if ph1 >= 0 and pl1 >= 0 and ph1 < pl1 and (ph1_v - pl1_v) >= FIB_GP_IMPULSE_ATR * at and (i - pl1) <= FIB_GP_MAX_AGE:
        swing = ph1_v - pl1_v
        gp_lo = pl1_v + 0.618 * swing
        gp_hi = pl1_v + 0.786 * swing
        wz_lo = pl1_v + 0.55 * swing
        wz_hi = pl1_v + 0.85 * swing
        if bear and wz_lo <= cl[i] <= wz_hi:
            watch_info = {
                "side": "short",
                "trigger_px": round(gp_lo, 6),
                "gp_lo": round(gp_lo, 6),
                "gp_hi": round(gp_hi, 6),
                "spike_bar_ts": int(bars[i]["time"]),
                "bars_left": max(0, FIB_GP_MAX_AGE - (i - pl1)),
            }
        in_gp = (hi[i] >= gp_lo) and (cl[i] <= gp_hi * 1.005) and (cl[i] < cl[i - 1])
        if bear and in_gp:
            ep = cl[i]
            sl_px = gp_hi + FIB_GP_SL_ATR_MULT * at
            risk = sl_px - ep
            if risk > 1e-12:
                tp_px = max(ep * 0.05, ep - FIB_GP_TP_R * risk)
                confirmed = {
                    "sym": sym_u,
                    "side": "short",
                    "model": FIB_GP_MODEL,
                    "confirm_bar_ts": int(bars[i]["time"]),
                    "spike_bar_ts": int(bars[pl1]["time"]),
                    "confirm_tf": "4h",
                    "bars_ago_from_now": 0,
                    "entry_px": ep,
                    "sl_px": sl_px,
                    "tp_px": tp_px,
                    "tp_r": FIB_GP_TP_R,
                    "atr_h4": round(at, 6),
                    "gp_lo": round(gp_lo, 6),
                    "gp_hi": round(gp_hi, 6),
                    "short_z": 0.0,
                    "long_z": 0.0,
                    "s275_dist_pct": round(dist_pct or 0.0, 2),
                }
    return {
        "fib_gp_dist_pct": round(dist_pct, 2) if dist_pct is not None else None,
        "fib_gp_watch": watch_info,
        "fib_gp_confirmed": confirmed,
    }


PB_SHORT_MODEL = "PB_SHORT_4H_E89_BTC200"
PB_SHORT_SL_ATR_MULT = 2.0
PB_SHORT_TP_R = 2.5
PB_SHORT_LIVE_DELTA_MAX_CONC = 3

BTC_LAG_MODEL = "BTC_LAG_4H_18_05_BOTH"
BTC_LAG_BTC_THR = 0.018
BTC_LAG_ALT_MAX = 0.005
BTC_LAG_SL_ATR_MULT = 2.0
BTC_LAG_TP_R = 3.0

VOLEXP_MODEL = "VOLEXP_4H_Q22_RED_OI1"
VOLEXP_QVOL_MULT = 2.2
VOLEXP_BODY_MAX = -0.5
VOLEXP_OI_MAX_PCT = -1.0
VOLEXP_SL_ATR_MULT = 2.5
VOLEXP_TP_R = 3.0


def evaluate_pb_short(
    sym: str,
    h4_bars: list[dict[str, Any]],
    *,
    btc_bar_ts: int | None = None,
    btc_below_ema200: bool | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """9 · 4H Downtrend Pullback Short: EMA89<EMA200, BTC<EMA200 (exact closed bar), touch EMA89 & red close below EMA89."""
    sym_u = str(sym).upper()
    empty = {"pb_short_dist_pct": None, "pb_short_confirmed": None}
    if sym_u not in BF_CRYPTO_32:
        return empty
    now_i = int(time.time() if now_ts is None else now_ts)
    bars = sorted(
        {int(b["time"]): b for b in h4_bars if (int(b["time"]) + 14400) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    if len(bars) < 210:
        return empty
    op = [float(b.get("open") or b["close"]) for b in bars]
    hi = [float(b["high"]) for b in bars]
    lo = [float(b["low"]) for b in bars]
    cl = [float(b["close"]) for b in bars]
    e89 = _ewm_series(cl, span=89)
    e200 = _ewm_series(cl, span=200)
    atr = _sma_atr14(hi, lo, cl)
    i = len(bars) - 1
    dist_pct = round(((cl[i] / e89[i]) - 1.0) * 100.0, 2) if e89[i] > 0.0 else None
    if btc_bar_ts is not None and int(bars[i]["time"]) != int(btc_bar_ts):
        return {"pb_short_dist_pct": dist_pct, "pb_short_confirmed": None}
    if not btc_below_ema200 or atr[i] <= 0.0:
        return {"pb_short_dist_pct": dist_pct, "pb_short_confirmed": None}
    if e89[i] < e200[i] and hi[i] >= e89[i] and cl[i] < e89[i] and cl[i] < op[i]:
        ep = cl[i]
        risk = PB_SHORT_SL_ATR_MULT * atr[i]
        sl_px = ep + risk
        tp_px = max(ep * 0.05, ep - PB_SHORT_TP_R * risk)
        return {
            "pb_short_dist_pct": dist_pct,
            "pb_short_confirmed": {
                "sym": sym_u, "side": "short", "model": PB_SHORT_MODEL,
                "confirm_bar_ts": int(bars[i]["time"]), "spike_bar_ts": int(bars[i]["time"]),
                "confirm_tf": "4h", "bars_ago_from_now": 0,
                "entry_px": ep, "sl_px": sl_px, "tp_px": tp_px, "tp_r": PB_SHORT_TP_R,
                "ema89_4h": round(e89[i], 6), "ema200_4h": round(e200[i], 6), "atr_h4": round(atr[i], 6),
            },
        }
    return {"pb_short_dist_pct": dist_pct, "pb_short_confirmed": None}


def evaluate_btc_lag(
    sym: str,
    h4_bars: list[dict[str, Any]],
    *,
    btc_bar_ts: int | None = None,
    btc_ret1: float | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """10 · 4H Bitcoin-Led Catch-Up: BTC 4H move >+-1.8%, alt lag <+-0.5%, aligned w/ EMA200 (SL 2.0 ATR, TP 3.0R)."""
    sym_u = str(sym).upper()
    empty = {"btc_lag_dist_pct": None, "btc_lag_confirmed": None}
    if sym_u not in BF_CRYPTO_32 or sym_u == "BTC":
        return empty
    now_i = int(time.time() if now_ts is None else now_ts)
    bars = sorted(
        {int(b["time"]): b for b in h4_bars if (int(b["time"]) + 14400) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    if len(bars) < 210:
        return empty
    hi = [float(b["high"]) for b in bars]
    lo = [float(b["low"]) for b in bars]
    cl = [float(b["close"]) for b in bars]
    if cl[-2] <= 0.0:
        return empty
    alt_r1 = (cl[-1] / cl[-2]) - 1.0
    e200 = _ewm_series(cl, span=200)
    atr = _sma_atr14(hi, lo, cl)
    i = len(bars) - 1
    dist_pct = round(alt_r1 * 100.0, 2)
    if btc_ret1 is None or btc_bar_ts is None or int(bars[i]["time"]) != int(btc_bar_ts) or atr[i] <= 0.0:
        return {"btc_lag_dist_pct": dist_pct, "btc_lag_confirmed": None}
    side = ""
    if btc_ret1 > BTC_LAG_BTC_THR and alt_r1 < BTC_LAG_ALT_MAX and cl[i] > e200[i]:
        side = "long"
    elif btc_ret1 < -BTC_LAG_BTC_THR and alt_r1 > -BTC_LAG_ALT_MAX and cl[i] < e200[i]:
        side = "short"
    if not side:
        return {"btc_lag_dist_pct": dist_pct, "btc_lag_confirmed": None}
    sgn = 1.0 if side == "long" else -1.0
    ep = cl[i]
    risk = BTC_LAG_SL_ATR_MULT * atr[i]
    sl_px = ep - sgn * risk
    tp_px = max(ep * 0.05, ep + sgn * BTC_LAG_TP_R * risk) if sgn < 0 else (ep + sgn * BTC_LAG_TP_R * risk)
    return {
        "btc_lag_dist_pct": dist_pct,
        "btc_lag_confirmed": {
            "sym": sym_u, "side": side, "model": BTC_LAG_MODEL,
            "confirm_bar_ts": int(bars[i]["time"]), "spike_bar_ts": int(bars[i]["time"]),
            "confirm_tf": "4h", "bars_ago_from_now": 0,
            "entry_px": ep, "sl_px": sl_px, "tp_px": tp_px, "tp_r": BTC_LAG_TP_R,
            "btc_ret1_pct": round(btc_ret1 * 100.0, 2), "alt_ret1_pct": dist_pct, "atr_h4": round(atr[i], 6),
        },
    }


def evaluate_volexp_short(
    sym: str,
    h4_bars: list[dict[str, Any]],
    *,
    oi_chg_1_pct: float | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """11 · 4H High-Volume Red Breakdown: qvol>2.2x avg20, body<-0.5, C<EMA200, OI 1-bar<-1.0% (SL 2.5 ATR, TP 3.0R)."""
    sym_u = str(sym).upper()
    empty = {"volexp_dist_pct": None, "volexp_raw_trigger": None, "volexp_confirmed": None}
    if sym_u not in BF_CRYPTO_32:
        return empty
    now_i = int(time.time() if now_ts is None else now_ts)
    bars = sorted(
        {int(b["time"]): b for b in h4_bars if (int(b["time"]) + 14400) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    if len(bars) < 210:
        return empty
    op = [float(b.get("open") or b["close"]) for b in bars]
    hi = [float(b["high"]) for b in bars]
    lo = [float(b["low"]) for b in bars]
    cl = [float(b["close"]) for b in bars]
    qv = [float(b.get("qvol") or 0.0) for b in bars]
    i = len(bars) - 1
    avg_qv = sum(qv[i - 19:i + 1]) / 20.0
    if avg_qv <= 0.0:
        return empty
    q_ratio = round(qv[i] / avg_qv, 2)
    rng = hi[i] - lo[i]
    body_ratio = (cl[i] - op[i]) / rng if rng > 0.0 else 0.0
    e200 = _ewm_series(cl, span=200)
    atr = _sma_atr14(hi, lo, cl)
    if atr[i] <= 0.0 or not (qv[i] > VOLEXP_QVOL_MULT * avg_qv and body_ratio < VOLEXP_BODY_MAX and cl[i] < e200[i]):
        return {"volexp_dist_pct": q_ratio, "volexp_raw_trigger": None, "volexp_confirmed": None}
    ep = cl[i]
    risk = VOLEXP_SL_ATR_MULT * atr[i]
    cand = {
        "sym": sym_u, "side": "short", "model": VOLEXP_MODEL,
        "confirm_bar_ts": int(bars[i]["time"]), "spike_bar_ts": int(bars[i]["time"]),
        "confirm_tf": "4h", "bars_ago_from_now": 0,
        "entry_px": ep, "sl_px": ep + risk, "tp_px": max(ep * 0.05, ep - VOLEXP_TP_R * risk), "tp_r": VOLEXP_TP_R,
        "qvol_ratio": q_ratio, "body_ratio": round(body_ratio, 2), "atr_h4": round(atr[i], 6),
    }
    oi_ok = oi_chg_1_pct is not None and math.isfinite(oi_chg_1_pct) and oi_chg_1_pct < VOLEXP_OI_MAX_PCT
    if oi_ok:
        cand["oi_chg_1_pct"] = round(float(oi_chg_1_pct), 2)
    return {"volexp_dist_pct": q_ratio, "volexp_raw_trigger": cand, "volexp_confirmed": (cand if oi_ok else None)}


OU_POC_MODEL = "OU_POC_4H_H48_VAH_F05_4R"
OU_POC_HURST_MAX = 0.48
OU_POC_HL_MAX = 16.0
OU_POC_ZPOC_MIN = 1.75
OU_POC_FUND_MIN_BP = 0.50
OU_POC_SL_ATR_MULT = 2.5
OU_POC_TP_R = 4.0
OU_POC_RISK_USD = 15.0


def _calc_hurst_vr4_and_ou_last(cl: list[float], e89: list[float], win: int = 48) -> tuple[float | None, float | None]:
    """Causal rolling Hurst VR(4) and Ornstein-Uhlenbeck half-life in bars evaluated at the final closed bar."""
    n = len(cl)
    if n <= win + 4:
        return None, None
    lcl = [math.log(max(1e-12, v)) for v in cl]
    r1 = [lcl[k] - lcl[k - 1] for k in range(n - win, n)]
    r4 = [lcl[k] - lcl[k - 4] for k in range(n - win, n)]
    m1 = sum(r1) / float(win)
    m4 = sum(r4) / float(win)
    v1 = sum((x - m1) ** 2 for x in r1) / float(win - 1)
    v4 = sum((x - m4) ** 2 for x in r4) / float(win - 1)
    hurst: float | None = None
    if v1 > 1e-14 and v4 > 0.0:
        vr4 = v4 / (4.0 * v1)
        if vr4 > 0.0:
            hurst = 0.5 + math.log(vr4) / (2.0 * math.log(4.0))

    x_cur = [math.log(max(1e-12, cl[k]) / max(1e-12, e89[k])) for k in range(n - win, n)]
    x_prv = [math.log(max(1e-12, cl[k - 1]) / max(1e-12, e89[k - 1])) for k in range(n - win, n)]
    mx_c = sum(x_cur) / float(win)
    mx_p = sum(x_prv) / float(win)
    cov = sum((a - mx_c) * (b - mx_p) for a, b in zip(x_cur, x_prv)) / float(win)
    varp = sum((b - mx_p) ** 2 for b in x_prv) / float(win)
    ou_hl: float | None = None
    if varp > 1e-14:
        phi = cov / varp
        if 0.01 < phi < 0.995:
            ou_hl = math.log(2.0) / (-math.log(phi))
    return hurst, ou_hl


def _trailing_vp_vah_z_last(hi: list[float], lo: list[float], cl: list[float], qv: list[float], lb: int = 18) -> tuple[float | None, float | None]:
    """Causal trailing 72h (18 x 4H) 24-bin volume-profile VAH and POC Z-score at the final closed bar."""
    n = len(cl)
    if n < lb:
        return None, None
    s = n - lb
    w_lo = min(lo[s:])
    w_hi = max(hi[s:])
    if w_hi <= w_lo:
        return None, None
    step = (w_hi - w_lo) / 24.0
    mids = [w_lo + (j + 0.5) * step for j in range(24)]
    vols = [0.0] * 24
    for j in range(s, n):
        vq = float(qv[j] or 0.0)
        if vq > 0.0:
            bi = min(23, max(0, int((cl[j] - w_lo) / (w_hi - w_lo) * 24.0)))
            vols[bi] += vq
    tot = sum(vols)
    if tot <= 0.0:
        return None, None
    poc_i = max(range(24), key=lambda idx: vols[idx])
    acc = vols[poc_i]
    l_i, r_i = poc_i, poc_i
    while acc < 0.70 * tot and (l_i > 0 or r_i < 23):
        lv = vols[l_i - 1] if l_i > 0 else -1.0
        rv = vols[r_i + 1] if r_i < 23 else -1.0
        if rv >= lv and r_i < 23:
            r_i += 1
            acc += vols[r_i]
        elif l_i > 0:
            l_i -= 1
            acc += vols[l_i]
        else:
            break
    vah = w_lo + (r_i + 1) * step
    poc = mids[poc_i]
    mu = sum(m * v for m, v in zip(mids, vols)) / tot
    var = sum(v * ((m - mu) ** 2) for m, v in zip(mids, vols)) / tot
    sd = math.sqrt(max(1e-18, var))
    return vah, (cl[-1] - poc) / sd


def evaluate_ou_poc_short(
    sym: str,
    h4_bars: list[dict[str, Any]],
    *,
    fund_bp: float | None = None,
    fund_age_s: float | None = None,
    qvol24_usd: float = 0.0,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Causal 08-sniper alpha: 4H BEAR + Hurst VR(4)<0.48 + OU t_1/2<=16 + >72h VAH & Z_poc>=1.75 + red close + fund>0.5bp (4R)."""
    sym_u = str(sym).upper()
    empty = {"ou_poc_dist_pct": None, "ou_poc_confirmed": None}
    if float(qvol24_usd or 0.0) < CORE_LANE_MIN_QVOL24_USD:
        return empty
    if fund_bp is None or not math.isfinite(float(fund_bp)) or float(fund_bp) <= OU_POC_FUND_MIN_BP:
        return empty
    if fund_age_s is not None and math.isfinite(float(fund_age_s)) and float(fund_age_s) > FUND_STALE_MAX_SEC:
        return empty
    now_i = int(time.time() if now_ts is None else now_ts)
    bars = sorted(
        {int(b["time"]): b for b in h4_bars if (int(b["time"]) + 14400) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    if len(bars) < 250:
        return empty
    op = [float(b.get("open") or b["close"]) for b in bars]
    hi = [float(b["high"]) for b in bars]
    lo = [float(b["low"]) for b in bars]
    cl = [float(b["close"]) for b in bars]
    qv = [float(b.get("qvol") or 0.0) for b in bars]
    e233 = _ewm_series(cl, span=233)
    e89 = _ewm_series(cl, span=89)
    atr = _sma_atr14(hi, lo, cl)
    i = len(bars) - 1
    if atr[i] <= 0.0 or cl[i] >= e233[i] or cl[i] >= op[i]:
        return empty
    hurst, ou_hl = _calc_hurst_vr4_and_ou_last(cl, e89, win=48)
    vah, zpoc = _trailing_vp_vah_z_last(hi, lo, cl, qv, lb=18)
    if hurst is None or ou_hl is None or vah is None or zpoc is None:
        return empty
    dist_pct = round(((cl[i] / vah) - 1.0) * 100.0, 2) if vah > 0.0 else None
    if not (hurst < OU_POC_HURST_MAX and ou_hl <= OU_POC_HL_MAX and cl[i] > vah and zpoc >= OU_POC_ZPOC_MIN):
        return {"ou_poc_dist_pct": dist_pct, "ou_poc_confirmed": None}
    ep = cl[i]
    risk = OU_POC_SL_ATR_MULT * atr[i]
    sl_px = ep + risk
    tp_px = max(ep * 0.05, ep - OU_POC_TP_R * risk)
    return {
        "ou_poc_dist_pct": dist_pct,
        "ou_poc_confirmed": {
            "sym": sym_u, "side": "short", "model": OU_POC_MODEL,
            "confirm_bar_ts": int(bars[i]["time"]), "spike_bar_ts": int(bars[i]["time"]),
            "confirm_tf": "4h", "bars_ago_from_now": 0,
            "entry_px": ep, "sl_px": sl_px, "tp_px": tp_px, "tp_r": OU_POC_TP_R,
            "hurst": round(float(hurst), 3), "ou_hl": round(float(ou_hl), 2),
            "z_poc": round(float(zpoc), 2), "fund_bp": round(float(fund_bp), 3), "atr_h4": round(atr[i], 6),
        },
    }


OI_TRAP_MODEL = "OI_TRAP_4H_OI8_S275_3R"
OI_TRAP_OI1D_MIN_PCT = 8.0
OI_TRAP_SMA_SPAN = 275
OI_TRAP_SL_MIN_PCT = 0.015
OI_TRAP_SL_MAX_PCT = 0.08
OI_TRAP_TP_R = 3.0
OI_TRAP_RISK_USD = 15.0


def evaluate_oi_trap_short(
    sym: str,
    h4_bars: list[dict[str, Any]],
    *,
    oi_c1d_pct: float | None = None,
    qvol24_usd: float = 0.0,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Causal 4H Trapped-Long Breakdown Above SMA275:
    - Closed 4H bar red (close < open) closing below prior 3-bar (12h) low.
    - Price holds >= SMA275 (stretched/above 46d mean, NOT oversold deep-bear).
    - SL = max(high[t-6:t+1]) + 0.25*ATR14(4H), clamped strictly to [1.5%, 8.0%] stop distance.
    - Requires 24h OI buildup `oi_c1d_pct >= +8.0%` (fail-closed when missing).
    Pre-returns `oi_trap_raw_trigger` so engine only calls Binance OI endpoint when price triggers.
    """
    sym_u = str(sym).upper()
    empty = {"oi_trap_dist_pct": None, "oi_trap_raw_trigger": None, "oi_trap_confirmed": None}
    if float(qvol24_usd or 0.0) < CORE_LANE_MIN_QVOL24_USD:
        return empty
    now_i = int(time.time() if now_ts is None else now_ts)
    bars = sorted(
        {int(b["time"]): b for b in h4_bars if (int(b["time"]) + 14400) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    if len(bars) < OI_TRAP_SMA_SPAN + 5:
        return empty
    op = [float(b.get("open") or b["close"]) for b in bars]
    hi = [float(b["high"]) for b in bars]
    lo = [float(b["low"]) for b in bars]
    cl = [float(b["close"]) for b in bars]
    atr = _sma_atr14(hi, lo, cl)
    i = len(bars) - 1
    s275 = sum(cl[i - OI_TRAP_SMA_SPAN + 1 : i + 1]) / float(OI_TRAP_SMA_SPAN)
    if not (s275 > 0.0 and atr[i] > 0.0):
        return empty
    dist_pct = round(((cl[i] / s275) - 1.0) * 100.0, 2)
    lo3_prev = min(lo[i - 3 : i])
    if not (cl[i] >= s275 and cl[i] < op[i] and cl[i] < lo3_prev):
        return {"oi_trap_dist_pct": dist_pct, "oi_trap_raw_trigger": None, "oi_trap_confirmed": None}
    hi6_prev = max(hi[i - 6 : i])
    ep = cl[i]
    sl_px = max(hi[i], hi6_prev) + 0.25 * atr[i]
    risk = sl_px - ep
    if risk <= 0.0:
        return {"oi_trap_dist_pct": dist_pct, "oi_trap_raw_trigger": None, "oi_trap_confirmed": None}
    sl_pct = risk / ep
    if not (OI_TRAP_SL_MIN_PCT <= sl_pct <= OI_TRAP_SL_MAX_PCT):
        return {"oi_trap_dist_pct": dist_pct, "oi_trap_raw_trigger": None, "oi_trap_confirmed": None}
    tp_px = max(ep * 0.05, ep - OI_TRAP_TP_R * risk)
    cand = {
        "sym": sym_u, "side": "short", "model": OI_TRAP_MODEL,
        "confirm_bar_ts": int(bars[i]["time"]), "spike_bar_ts": int(bars[i]["time"]),
        "confirm_tf": "4h", "bars_ago_from_now": 0,
        "entry_px": ep, "sl_px": sl_px, "tp_px": tp_px, "tp_r": OI_TRAP_TP_R,
        "sl_pct": round(sl_pct * 100.0, 2), "dist_s275_pct": dist_pct,
        "oi1d_pct": round(float(oi_c1d_pct), 2) if (oi_c1d_pct is not None and math.isfinite(float(oi_c1d_pct))) else None,
        "atr_h4": round(atr[i], 6),
    }
    oi_ok = (oi_c1d_pct is not None and math.isfinite(float(oi_c1d_pct)) and float(oi_c1d_pct) >= OI_TRAP_OI1D_MIN_PCT)
    return {
        "oi_trap_dist_pct": dist_pct,
        "oi_trap_raw_trigger": cand,
        "oi_trap_confirmed": cand if oi_ok else None,
    }


def evaluate_comm7_bn_liq(
    sym: str,
    h4_bars: list[dict[str, Any]],
    bn_liq_map: dict[int, tuple[float, float]],
    *,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Strategy 8 · 4H Commodity Liq (Binance-only #liq_kline on BF_COMM_7, z36>1.5, EMA233, TTL=6, FIXED_3R)."""
    sym_u = str(sym).upper()
    empty = {"comm7_dist_pct": None, "comm7_watch": None, "comm7_confirmed": None}
    if sym_u not in BF_COMM_7:
        return empty
    now_i = int(time.time() if now_ts is None else now_ts)
    bars = sorted(
        {int(b["time"]): b for b in h4_bars if (int(b["time"]) + 14400) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    if len(bars) < 60:
        return empty
    hi = [float(b["high"]) for b in bars]
    lo = [float(b["low"]) for b in bars]
    cl = [float(b["close"]) for b in bars]
    slq: list[float] = []
    llq: list[float] = []
    nz_cnt = 0
    for b in bars:
        pair_l = bn_liq_map.get(int(b["time"]))
        s_v, l_v = (float(pair_l[0]), float(pair_l[1])) if pair_l else (0.0, 0.0)
        slq.append(s_v)
        llq.append(l_v)
        if (s_v + l_v) > 0.0:
            nz_cnt += 1
    ema = _ewm_series(cl, span=COMM7_EMA_SPAN)
    atr = _ewm_atr14(hi, lo, cl)
    n = len(bars)
    dist_pct = ((cl[n - 1] / ema[n - 1]) - 1.0) * 100.0 if ema[n - 1] > 0.0 else None
    if nz_cnt < 20:
        return {"comm7_dist_pct": round(dist_pct, 2) if dist_pct is not None else None, "comm7_watch": None, "comm7_confirmed": None}

    sz = _causal_shift_z(slq, win=COMM7_Z_WIN, min_periods=10)
    lz = _causal_shift_z(llq, win=COMM7_Z_WIN, min_periods=10)

    watches: list[tuple[int, str, float, int, float]] = []
    latest_confirm: dict[str, Any] | None = None
    start_i = max(40, COMM7_Z_WIN + 5)
    for i in range(start_i, n):
        fired_w: tuple[int, str, float, int, float] | None = None
        kept: list[tuple[int, str, float, int, float]] = []
        d_ema = cl[i] - ema[i]
        for exp_i, sd_w, tgt_px, sp_ts, sp_z in watches:
            if i > exp_i:
                continue
            if sd_w == "long" and cl[i] > tgt_px and d_ema > 0.0:
                fired_w = (exp_i, sd_w, tgt_px, sp_ts, sp_z)
                break
            if sd_w == "short" and cl[i] < tgt_px and d_ema < 0.0:
                fired_w = (exp_i, sd_w, tgt_px, sp_ts, sp_z)
                break
            kept.append((exp_i, sd_w, tgt_px, sp_ts, sp_z))
        watches = kept if fired_w is None else []

        if fired_w is not None and i == n - 1 and atr[i] > 0.0:
            _, sd_f, _, sp_ts_f, sp_z_f = fired_w
            sgn = 1.0 if sd_f == "long" else -1.0
            ep = cl[i]
            at = atr[i]
            risk = COMM7_SL_ATR_MULT * at
            sl_px = ep - sgn * risk
            tp_px = max(ep * 0.05, ep + sgn * COMM7_TP_R * risk) if sgn < 0 else (ep + sgn * COMM7_TP_R * risk)
            latest_confirm = {
                "sym": sym_u,
                "side": sd_f,
                "model": COMM7_MODEL,
                "confirm_bar_ts": int(bars[i]["time"]),
                "spike_bar_ts": sp_ts_f,
                "confirm_tf": "4h",
                "bars_ago_from_now": 0,
                "entry_px": ep,
                "sl_px": sl_px,
                "tp_px": tp_px,
                "tp_r": COMM7_TP_R,
                "atr_h4": round(at, 6),
                "short_z": round(sp_z_f, 2) if sd_f == "long" else 0.0,
                "long_z": round(sp_z_f, 2) if sd_f == "short" else 0.0,
                "s275_dist_pct": round(dist_pct or 0.0, 2),
            }

        t_i = int(bars[i]["time"])
        if sz[i] > COMM7_Z_MIN and slq[i] > llq[i] and slq[i] > 0.0:
            watches.append((i + COMM7_TTL, "long", hi[i], t_i, sz[i]))
        if lz[i] > COMM7_Z_MIN and llq[i] > slq[i] and llq[i] > 0.0:
            watches.append((i + COMM7_TTL, "short", lo[i], t_i, lz[i]))

    watch_info: dict[str, Any] | None = None
    if watches:
        exp_i, sd_w, tgt_px, sp_ts, sp_z = watches[-1]
        watch_info = {
            "side": sd_w,
            "trigger_px": round(tgt_px, 6),
            "spike_bar_ts": sp_ts,
            "bars_left": max(0, exp_i - (n - 1)),
            "z": round(sp_z, 2),
        }
    return {
        "comm7_dist_pct": round(dist_pct, 2) if dist_pct is not None else None,
        "comm7_watch": watch_info,
        "comm7_confirmed": latest_confirm,
    }


def evaluate_brk4h_s275(
    sym: str,
    candles_m30: list[dict[str, Any]],
    hist_m30_closes: dict[int, float] | None = None,
    *,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Causal 4H S275 multi-watch liquidation breakout evaluator (1:1 parity with audit_4h_slotfree_multiwatch.py).

    Rules:
      - 4H bars resampled strictly from complete (cnt==8) closed 30m bars.
      - Yellow (long): short_liq_z(36) > 1.25 & short_liq > long_liq & rng <= 5%, close > spike_high.
      - Blue (short):  long_liq_z(36) > 1.25  & long_liq > short_liq & rng <= 5%, close < spike_low.
      - Multi-watch (TTL=6, consT): tracks ALL active spikes; invalidates on opposite close;
        CONSUMES/drops a watch if broken with qvol <= spike_qvol.
      - Fires when qvol > spike_qvol AND close >= SMA(275) (long) / close <= SMA(275) (short).
      - SL = max(|entry - spike_ext|, 3.5 * ATR14_4H), TP = FIXED_2R (no Chandelier trailing).
    """
    sym_u = str(sym).upper()
    if sym_u not in BRK4H_SHADOW_SYMS:
        return {"brk4h_dist_pct": None, "brk4h_watch": None, "brk4h_confirmed": None}
    now_i = int(time.time() if now_ts is None else now_ts)
    closed_m30 = sorted(
        {int(c["time"]): c for c in candles_m30 if (int(c["time"]) + 1800) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    h4_bars = [b for b in _resample_m30_to_h4(closed_m30) if (int(b["time"]) + BRK4H_BAR_SEC) <= now_i]
    if len(h4_bars) < 20:
        return {"brk4h_dist_pct": None, "brk4h_watch": None, "brk4h_confirmed": None}

    # Build exact 4H SMA(275) from historical 30m closes merged with live closed 4H closes
    h4_closes_map: dict[int, float] = {}
    if hist_m30_closes:
        for t30 in sorted(hist_m30_closes):
            if (int(t30) + 1800) <= now_i:
                b4 = (int(t30) // BRK4H_BAR_SEC) * BRK4H_BAR_SEC
                if (b4 + BRK4H_BAR_SEC) <= now_i and float(hist_m30_closes[t30]) > 0.0:
                    h4_closes_map[b4] = float(hist_m30_closes[t30])
    live_h4_ts = {int(b["time"]) for b in h4_bars}
    for b in h4_bars:
        h4_closes_map[int(b["time"])] = float(b["close"])
    sma_map: dict[int, float] = {}
    ts_s = sorted(h4_closes_map)
    if len(ts_s) >= BRK4H_SMA_SPAN:
        vals = [h4_closes_map[t] for t in ts_s]
        run = sum(vals[:BRK4H_SMA_SPAN])
        if ts_s[BRK4H_SMA_SPAN - 1] in live_h4_ts:
            sma_map[ts_s[BRK4H_SMA_SPAN - 1]] = run / BRK4H_SMA_SPAN
        for idx_s in range(BRK4H_SMA_SPAN, len(vals)):
            run += vals[idx_s] - vals[idx_s - BRK4H_SMA_SPAN]
            ti = ts_s[idx_s]
            if ti in live_h4_ts:
                sma_map[ti] = run / BRK4H_SMA_SPAN

    n = len(h4_bars)
    hi = [float(b["high"]) for b in h4_bars]
    lo = [float(b["low"]) for b in h4_bars]
    cl = [float(b["close"]) for b in h4_bars]
    qv = [float(b["qvol"]) for b in h4_bars]
    slq = [float(b["short_liq"]) for b in h4_bars]
    llq = [float(b["long_liq"]) for b in h4_bars]
    atr = _atr14_series(hi, lo, cl)

    last_t = int(h4_bars[-1]["time"])
    last_sma = sma_map.get(last_t)
    dist_pct = ((cl[-1] / last_sma) - 1.0) * 100.0 if (last_sma is not None and last_sma > 0.0) else None

    def _h4_liq_z(arr: list[float], idx: int) -> float | None:
        val = arr[idx]
        if val <= 0.0:
            return None
        hist = arr[max(0, idx - BRK4H_Z_WIN):idx]
        if sum(1 for x in hist if x > 0.0) < 10:
            return None
        return posmed_log1p_z(hist, val, win=BRK4H_Z_WIN)

    # Replay multi-watch state over trailing 24 closed 4H bars (warm enough for TTL=6)
    watches: list[dict[str, Any]] = []
    latest_confirm: dict[str, Any] | None = None
    start_i = max(14, n - 24)
    for i in range(start_i, n):
        cur_t = int(h4_bars[i]["time"])
        triggered: list[dict[str, Any]] = []
        kept: list[dict[str, Any]] = []
        for w in watches:
            if i - w["sp_i"] > BRK4H_TTL:
                continue
            sd_ = w["side"]
            if sd_ == "long":
                if cl[i] < w["lo"]:
                    continue
                broke = cl[i] > w["hi"]
            else:
                if cl[i] > w["hi"]:
                    continue
                broke = cl[i] < w["lo"]
            if broke:
                # consT: consume/drop weak-volume break; keep only strong-volume break for trigger check
                if qv[i] > w["vol"]:
                    triggered.append(w)
            else:
                kept.append(w)
        watches = kept

        if triggered and atr[i] > 0.0 and cur_t in sma_map and sma_map[cur_t] > 0.0:
            triggered.sort(key=lambda z: z["sp_i"], reverse=True)  # newest tie-breaker
            bar_dist = ((cl[i] / sma_map[cur_t]) - 1.0) * 100.0
            for w in triggered:
                sd_ = w["side"]
                sgn = 1.0 if sd_ == "long" else -1.0
                if sgn * bar_dist < 0.0:
                    continue
                ep = cl[i]
                at = atr[i]
                slp = w["lo"] if sd_ == "long" else w["hi"]
                risk = max((ep - slp) * sgn, BRK4H_SL_ATR_MULT * at)
                if risk <= 1e-12:
                    continue
                sl_px = ep - sgn * risk
                tp_px = max(ep * 0.05, ep + sgn * BRK4H_TP_R * risk) if sgn < 0 else (ep + sgn * BRK4H_TP_R * risk)
                latest_confirm = {
                    "sym": sym_u, "side": sd_, "confirm_bar_ts": cur_t,
                    "spike_bar_ts": int(h4_bars[w["sp_i"]]["time"]),
                    "confirm_tf": "4h", "bars_ago_from_now": (n - 1) - i,
                    "entry_px": ep, "sl_px": sl_px, "tp_px": tp_px, "tp_r": BRK4H_TP_R,
                    "short_z": float(w["z"]) if sd_ == "long" else 0.0,
                    "long_z": float(w["z"]) if sd_ == "short" else 0.0,
                    "short_liq_usd": float(w["liq_usd"]) if sd_ == "long" else 0.0,
                    "long_liq_usd": float(w["liq_usd"]) if sd_ == "short" else 0.0,
                    "vol_ratio": round(qv[i] / max(1e-9, w["vol"]), 2),
                    "s275_dist_pct": round(bar_dist, 2),
                    "age_bars": i - w["sp_i"],
                    "atr_h4": round(at, 6),
                }
                break

        for sd_, arr, opp, z_arr in (("long", slq, llq, slq), ("short", llq, slq, llq)):
            if arr[i] <= opp[i]:
                continue
            zv = _h4_liq_z(z_arr, i)
            if zv is None or zv <= BRK4H_Z_MIN:
                continue
            rng = hi[i] - lo[i]
            if rng <= 1e-12:
                continue
            base = lo[i] if sd_ == "long" else hi[i]
            if (rng / max(1e-12, base) * 100.0) <= BRK4H_MAX_RNG_PCT:
                watches.append({
                    "side": sd_, "sp_i": i, "hi": hi[i], "lo": lo[i],
                    "vol": qv[i], "z": float(zv), "liq_usd": float(arr[i]),
                })

    active_watch = None
    if watches:
        newest = max(watches, key=lambda z: z["sp_i"])
        active_watch = {
            "side": newest["side"],
            "trigger_px": newest["hi"] if newest["side"] == "long" else newest["lo"],
            "spike_bar_ts": int(h4_bars[newest["sp_i"]]["time"]),
            "bars_left": max(0, BRK4H_TTL - ((n - 1) - newest["sp_i"])),
            "z": round(float(newest["z"]), 2),
            "spike_qvol": round(float(newest["vol"]), 0),
            "watches_cnt": len(watches),
        }
    return {
        "brk4h_dist_pct": round(dist_pct, 2) if dist_pct is not None else None,
        "brk4h_watch": active_watch,
        "brk4h_confirmed": latest_confirm if (latest_confirm and latest_confirm["bars_ago_from_now"] == 0) else None,
    }


def _compute_h4_utc_vwap_z(h4_bars: list[dict[str, Any]]) -> list[float | None]:
    """Exact causal UTC-day anchored VWAP Z-score over closed 4H bars (parity with rea_vwap_sd_liq_breakout_360.py)."""
    out: list[float | None] = []
    cum_v = cum_pv = cum_p2v = 0.0
    prev_d = -1
    for b in h4_bars:
        d = int(b["time"]) // 86400
        if d != prev_d:
            cum_v = cum_pv = cum_p2v = 0.0
            prev_d = d
        hi, lo, cl, qv = float(b["high"]), float(b["low"]), float(b["close"]), float(b.get("qvol") or 0.0)
        tp = (hi + lo + cl) / 3.0
        v = (qv / tp) if (tp > 0.0 and qv > 0.0) else 0.0
        cum_v += v
        cum_pv += tp * v
        cum_p2v += tp * tp * v
        if cum_v > 0.0:
            mu = cum_pv / cum_v
            var = max(0.0, (cum_p2v / cum_v) - mu * mu)
            sd = math.sqrt(var)
            out.append(((cl - mu) / sd) if sd > 1e-12 else 0.0)
        else:
            out.append(None)
    return out


def _compute_bar_offset_vwap_z(bars: list[dict[str, Any]], offset_sec: int) -> list[float | None]:
    """Non-gating causal session-offset anchored VWAP Z-score for forward anchor comparison (e.g. 15:00 UTC)."""
    out: list[float | None] = []
    cum_v = cum_pv = cum_p2v = 0.0
    prev_d = -1
    for b in bars:
        d = (int(b["time"]) - int(offset_sec)) // 86400
        if d != prev_d:
            cum_v = cum_pv = cum_p2v = 0.0
            prev_d = d
        hi, lo, cl, qv = float(b["high"]), float(b["low"]), float(b["close"]), float(b.get("qvol") or 0.0)
        tp = (hi + lo + cl) / 3.0
        v = (qv / tp) if (tp > 0.0 and qv > 0.0) else 0.0
        cum_v += v
        cum_pv += tp * v
        cum_p2v += tp * tp * v
        if cum_v > 0.0:
            mu = cum_pv / cum_v
            var = max(0.0, (cum_p2v / cum_v) - mu * mu)
            sd = math.sqrt(var)
            out.append(((cl - mu) / sd) if sd > 1e-12 else 0.0)
        else:
            out.append(None)
    return out


def _sqzmom_sqz_on_series(
    hi: list[float],
    lo: list[float],
    cl: list[float],
    *,
    bb_len: int = 20,
    bb_mult: float = 2.0,
    kc_len: int = 20,
    kc_mult: float = 1.5,
) -> list[bool | None]:
    """Exact causal LazyBear SQZMOM squeeze-on series: BB(bb_len, bb_mult, ddof=0) strictly inside KC(kc_len, kc_mult)."""
    n = len(cl)
    if n == 0:
        return []
    tr = [0.0] * n
    for i in range(n):
        if i == 0:
            tr[i] = max(0.0, float(hi[i]) - float(lo[i]))
        else:
            pc = float(cl[i - 1])
            tr[i] = max(float(hi[i]) - float(lo[i]), abs(float(hi[i]) - pc), abs(float(lo[i]) - pc))
    need = max(bb_len, kc_len)
    out: list[bool | None] = [None] * n
    for i in range(need - 1, n):
        wb = cl[i - bb_len + 1:i + 1]
        mu_b = sum(wb) / bb_len
        var_b = sum((x - mu_b) * (x - mu_b) for x in wb) / bb_len
        dev_b = bb_mult * math.sqrt(max(0.0, var_b))
        wk = cl[i - kc_len + 1:i + 1]
        mu_k = sum(wk) / kc_len
        atr_k = sum(tr[i - kc_len + 1:i + 1]) / kc_len
        dev_k = kc_mult * atr_k
        out[i] = bool((mu_b - dev_b) > (mu_k - dev_k) and (mu_b + dev_b) < (mu_k + dev_k))
    return out


def _compute_btc_ewma94_prev_day_pct(
    day_closes: dict[int, float],
    *,
    today_day: int,
    lam: float = EWMA94_LAMBDA,
    min_ret: int = 30,
) -> float | None:
    """Strictly causal D-1 BTC daily EWMA(λ=0.94) volatility in percent (ignores today_day and future days)."""
    days = sorted(int(d) for d, v in day_closes.items() if int(d) < int(today_day) and float(v) > 0.0)
    if len(days) < (min_ret + 1):
        return None
    rets: list[float] = []
    for i in range(1, len(days)):
        p0 = float(day_closes[days[i - 1]])
        p1 = float(day_closes[days[i]])
        if p0 > 0.0 and p1 > 0.0:
            rets.append(math.log(p1 / p0))
    if len(rets) < min_ret:
        return None
    init_n = min(30, len(rets))
    mu0 = sum(rets[:init_n]) / init_n
    var = sum((r - mu0) * (r - mu0) for r in rets[:init_n]) / init_n
    for r in rets:
        var = lam * var + (1.0 - lam) * (r * r)
    return round(math.sqrt(max(0.0, var)) * 100.0, 4)


def evaluate_vwap4h_w9b(
    sym: str,
    candles_m30: list[dict[str, Any]],
    hist_m30_closes: dict[int, float] | None = None,
    *,
    btc_fcvd7d_pct: float | None = None,
    oi_c1d_pct: float | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Causal 4H S275 + UTC VWAP [1.0,2.5)SD + BAND [0.25%,1.50%] + B_F7>=0 + OI1d<0 (1:1 parity with run_w9_exact)."""
    sym_u = str(sym).upper()
    if sym_u not in BRK4H_SHADOW_SYMS:
        return {"vwap4h_dist_pct": None, "vwap4h_vz": None, "vwap4h_watch": None, "vwap4h_confirmed": None}
    now_i = int(time.time() if now_ts is None else now_ts)
    closed_m30 = sorted(
        {int(c["time"]): c for c in candles_m30 if (int(c["time"]) + 1800) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    h4_bars = [b for b in _resample_m30_to_h4(closed_m30) if (int(b["time"]) + BRK4H_BAR_SEC) <= now_i]
    if len(h4_bars) < 20:
        return {"vwap4h_dist_pct": None, "vwap4h_vz": None, "vwap4h_watch": None, "vwap4h_confirmed": None}

    h4_closes_map: dict[int, float] = {}
    if hist_m30_closes:
        for t30 in sorted(hist_m30_closes):
            if (int(t30) + 1800) <= now_i:
                b4 = (int(t30) // BRK4H_BAR_SEC) * BRK4H_BAR_SEC
                if (b4 + BRK4H_BAR_SEC) <= now_i and float(hist_m30_closes[t30]) > 0.0:
                    h4_closes_map[b4] = float(hist_m30_closes[t30])
    live_h4_ts = {int(b["time"]) for b in h4_bars}
    for b in h4_bars:
        h4_closes_map[int(b["time"])] = float(b["close"])
    sma_map: dict[int, float] = {}
    ts_s = sorted(h4_closes_map)
    if len(ts_s) >= VWAP4H_SMA_SPAN:
        vals = [h4_closes_map[t] for t in ts_s]
        run = sum(vals[:VWAP4H_SMA_SPAN])
        if ts_s[VWAP4H_SMA_SPAN - 1] in live_h4_ts:
            sma_map[ts_s[VWAP4H_SMA_SPAN - 1]] = run / VWAP4H_SMA_SPAN
        for idx_s in range(VWAP4H_SMA_SPAN, len(vals)):
            run += vals[idx_s] - vals[idx_s - VWAP4H_SMA_SPAN]
            ti = ts_s[idx_s]
            if ti in live_h4_ts:
                sma_map[ti] = run / VWAP4H_SMA_SPAN

    n = len(h4_bars)
    hi = [float(b["high"]) for b in h4_bars]
    lo = [float(b["low"]) for b in h4_bars]
    cl = [float(b["close"]) for b in h4_bars]
    slq = [float(b["short_liq"]) for b in h4_bars]
    llq = [float(b["long_liq"]) for b in h4_bars]
    atr = _atr14_series(hi, lo, cl)
    vz_arr = _compute_h4_utc_vwap_z(h4_bars)
    vz15_arr = _compute_bar_offset_vwap_z(h4_bars, 15 * 3600)
    sqz_on_arr = _sqzmom_sqz_on_series(hi, lo, cl)

    last_t = int(h4_bars[-1]["time"])
    last_sma = sma_map.get(last_t)
    dist_pct = ((cl[-1] / last_sma) - 1.0) * 100.0 if (last_sma is not None and last_sma > 0.0) else None
    last_vz = vz_arr[-1]

    def _h4_liq_z(arr: list[float], idx: int) -> float | None:
        val = arr[idx]
        if val <= 0.0:
            return None
        hist = arr[max(0, idx - VWAP4H_Z_WIN):idx]
        if sum(1 for x in hist if x > 0.0) < 10:
            return None
        return posmed_log1p_z(hist, val, win=VWAP4H_Z_WIN)

    watches: list[dict[str, Any]] = []
    latest_confirm: dict[str, Any] | None = None
    latest_raw_trigger: dict[str, Any] | None = None
    start_i = max(14, n - 24)
    for i in range(start_i, n):
        cur_t = int(h4_bars[i]["time"])
        triggered: list[dict[str, Any]] = []
        kept: list[dict[str, Any]] = []
        for w in watches:
            if i - w["sp_i"] > VWAP4H_TTL:
                continue
            sd_ = w["side"]
            if sd_ == "long":
                if cl[i] < w["lo"]:
                    continue
                dp = (cl[i] - w["hi"]) / max(1e-12, w["hi"]) * 100.0
            else:
                if cl[i] > w["hi"]:
                    continue
                dp = (w["lo"] - cl[i]) / max(1e-12, w["lo"]) * 100.0
            # Keep watch alive ONLY on shallow poke (<=0.25%); drop overextended bar (>1.50%) to match research parity
            if VWAP4H_BRK_MIN_PCT < dp <= VWAP4H_BRK_MAX_PCT:
                triggered.append({**w, "brk_pct": dp})
            elif dp <= VWAP4H_BRK_MIN_PCT:
                kept.append(w)
        watches = kept

        if triggered and atr[i] > 0.0 and cur_t in sma_map and sma_map[cur_t] > 0.0:
            triggered.sort(key=lambda z: z["sp_i"], reverse=True)
            bar_dist = ((cl[i] / sma_map[cur_t]) - 1.0) * 100.0
            for w in triggered:
                sd_ = w["side"]
                sgn = 1.0 if sd_ == "long" else -1.0
                if sgn * bar_dist < 0.0:
                    continue
                ep = cl[i]
                at = atr[i]
                risk = VWAP4H_SL_ATR_MULT * at
                if risk <= 1e-12:
                    continue
                sl_px = ep - sgn * risk
                tp_px = max(ep * 0.05, ep + sgn * VWAP4H_TP_R * risk) if sgn < 0 else (ep + sgn * VWAP4H_TP_R * risk)
                cand = {
                    "sym": sym_u, "side": sd_, "confirm_bar_ts": cur_t,
                    "spike_bar_ts": int(h4_bars[w["sp_i"]]["time"]),
                    "confirm_tf": "4h", "bars_ago_from_now": (n - 1) - i,
                    "entry_px": ep, "sl_px": sl_px, "tp_px": tp_px, "tp_r": VWAP4H_TP_R,
                    "short_z": float(w["z"]) if sd_ == "long" else 0.0,
                    "long_z": float(w["z"]) if sd_ == "short" else 0.0,
                    "short_liq_usd": float(w["liq_usd"]) if sd_ == "long" else 0.0,
                    "long_liq_usd": float(w["liq_usd"]) if sd_ == "short" else 0.0,
                    "s275_dist_pct": round(bar_dist, 2),
                    "sp_vwap_z": round(float(w["vz"]), 2),
                    "brk_pct": round(float(w["brk_pct"]), 3),
                    "age_bars": i - w["sp_i"],
                    "atr_h4": round(at, 6),
                }
                if i == n - 1:
                    latest_raw_trigger = cand
                    # Fail-closed macro/OI gates: BTC 7d Futures CVD aligned >=0 AND asset 24h OI change < 0
                    bf_ok = (btc_fcvd7d_pct is not None and math.isfinite(btc_fcvd7d_pct) and (sgn * btc_fcvd7d_pct) >= 0.0)
                    oi_ok = (oi_c1d_pct is not None and math.isfinite(oi_c1d_pct) and oi_c1d_pct < 0.0)
                    if bf_ok and oi_ok:
                        cand["btc_fcvd7d_pct"] = round(float(btc_fcvd7d_pct), 2)
                        cand["oi_c1d_pct"] = round(float(oi_c1d_pct), 2)
                        cand["sp_sqz_on"] = sqz_on_arr[w["sp_i"]] if w["sp_i"] < len(sqz_on_arr) else None
                        v15 = vz15_arr[w["sp_i"]] if w["sp_i"] < len(vz15_arr) else None
                        cand["sp_vwap_z_15z"] = round(float(v15), 2) if (v15 is not None and math.isfinite(v15)) else None
                        latest_confirm = cand
                break

        vzi = vz_arr[i]
        if vzi is None or not math.isfinite(vzi) or cur_t not in sma_map or sma_map[cur_t] <= 0.0:
            continue
        bar_dist_sp = ((cl[i] / sma_map[cur_t]) - 1.0) * 100.0
        for sd_, arr, opp, z_arr in (("long", slq, llq, slq), ("short", llq, slq, llq)):
            if arr[i] <= opp[i]:
                continue
            zv = _h4_liq_z(z_arr, i)
            if zv is None or zv <= VWAP4H_Z_MIN:
                continue
            if sd_ == "long" and not (VWAP4H_VZ_MIN <= vzi < VWAP4H_VZ_MAX and bar_dist_sp >= 0.0):
                continue
            if sd_ == "short" and not (-VWAP4H_VZ_MAX < vzi <= -VWAP4H_VZ_MIN and bar_dist_sp <= 0.0):
                continue
            rng = hi[i] - lo[i]
            if rng <= 1e-12:
                continue
            base = lo[i] if sd_ == "long" else hi[i]
            if (rng / max(1e-12, base) * 100.0) <= VWAP4H_MAX_RNG_PCT:
                watches.append({
                    "side": sd_, "sp_i": i, "hi": hi[i], "lo": lo[i],
                    "z": float(zv), "vz": float(vzi), "liq_usd": float(arr[i]),
                })

    active_watch = None
    if watches:
        newest = max(watches, key=lambda z: z["sp_i"])
        active_watch = {
            "side": newest["side"],
            "trigger_px": newest["hi"] if newest["side"] == "long" else newest["lo"],
            "spike_bar_ts": int(h4_bars[newest["sp_i"]]["time"]),
            "bars_left": max(0, VWAP4H_TTL - ((n - 1) - newest["sp_i"])),
            "z": round(float(newest["z"]), 2),
            "vz": round(float(newest["vz"]), 2),
            "watches_cnt": len(watches),
        }
    return {
        "vwap4h_dist_pct": round(dist_pct, 2) if dist_pct is not None else None,
        "vwap4h_vz": round(float(last_vz), 2) if (last_vz is not None and math.isfinite(last_vz)) else None,
        "vwap4h_watch": active_watch,
        "vwap4h_raw_trigger": latest_raw_trigger,
        "vwap4h_confirmed": latest_confirm if (latest_confirm and latest_confirm["bars_ago_from_now"] == 0) else None,
    }


def _rsi14_series(cl: list[float]) -> list[float]:
    n = len(cl)
    if n == 0:
        return []
    a = 1.0 / 14.0
    ag = 0.0
    al = 0.0
    out = [50.0] * n
    for i in range(1, n):
        d = float(cl[i]) - float(cl[i - 1])
        g = d if d > 0.0 else 0.0
        lo_v = -d if d < 0.0 else 0.0
        ag = a * g + (1.0 - a) * ag
        al = a * lo_v + (1.0 - a) * al
        out[i] = 100.0 if al <= 1e-12 else (100.0 - 100.0 / (1.0 + ag / al))
    return out


def compute_sma_seeded(
    closed_cs: list[dict[str, Any]],
    *,
    span: int = SP_SMA_SPAN,
    hist_closes: dict[int, float] | None = None,
) -> dict[int, float]:
    """Causal exact arithmetic SMA(span) on closed 30m bars (hist_closes merged with live closed_cs)."""
    if span <= 0:
        return {}
    merged: dict[int, float] = {}
    if hist_closes:
        for k, v in hist_closes.items():
            fv = float(v)
            if fv > 0.0:
                merged[int(k)] = fv
    live_ts: set[int] = set()
    for c in closed_cs:
        t = int(c["time"])
        cv = float(c["close"])
        if cv > 0.0:
            merged[t] = cv
            live_ts.add(t)
    if len(merged) < span:
        return {}
    ts_s = sorted(merged)
    vals = [merged[t] for t in ts_s]
    out: dict[int, float] = {}
    run = sum(vals[:span])
    if ts_s[span - 1] in live_ts:
        out[ts_s[span - 1]] = run / span
    for i in range(span, len(vals)):
        run += vals[i] - vals[i - span]
        ti = ts_s[i]
        if ti in live_ts:
            out[ti] = run / span
    return out


def compute_ema1597_seeded(
    closed_cs: list[dict[str, Any]],
    *,
    seed_ts: int = 0,
    seed_ema: float | None = None,
) -> dict[int, float]:
    """Causal 30m EMA(1597) continuation from optional (seed_ts, seed_ema) checkpoint."""
    out: dict[int, float] = {}
    a = 2.0 / 1598.0
    if seed_ema is not None and float(seed_ema) > 0.0:
        e_run = float(seed_ema)
        if seed_ts > 0:
            out[int(seed_ts)] = e_run
        for c in closed_cs:
            t = int(c["time"])
            if t <= int(seed_ts):
                continue
            e_run = a * float(c["close"]) + (1.0 - a) * e_run
            out[t] = e_run
        return out
    if len(closed_cs) < 200:
        return out
    e_run = float(closed_cs[0]["close"])
    out[int(closed_cs[0]["time"])] = e_run
    for c in closed_cs[1:]:
        e_run = a * float(c["close"]) + (1.0 - a) * e_run
        out[int(c["time"])] = e_run
    return out


def _recent_sp_liq_z(closed: list[dict[str, Any]], i: int) -> tuple[float | None, float | None]:
    hist_s = [float(closed[k].get("short_liq") or 0.0) for k in range(max(0, i - 288), i)]
    hist_l = [float(closed[k].get("long_liq") or 0.0) for k in range(max(0, i - 288), i)]
    sv = float(closed[i].get("short_liq") or 0.0)
    lv = float(closed[i].get("long_liq") or 0.0)
    sz = posmed_log1p_z(hist_s, sv, win=288) if (sv > 0.0 and sum(1 for x in hist_s if x > 0.0) >= 10) else None
    lz = posmed_log1p_z(hist_l, lv, win=288) if (lv > 0.0 and sum(1 for x in hist_l if x > 0.0) >= 10) else None
    return sz, lz


def evaluate_sp_ema1597_pre(
    sym: str,
    candles: list[dict[str, Any]],
    *,
    now_ts: int | None = None,
) -> list[int]:
    """Zero-network pre-screen: true only for validated 19 crypto assets with LiqZ>1.75 in trailing 13 closed 30m bars."""
    sym_u = str(sym).upper()
    if sym_u not in SP_EMA1597_SYMS_19:
        return []
    now_i = int(time.time() if now_ts is None else now_ts)
    closed = sorted(
        {int(c["time"]): c for c in candles if (int(c["time"]) + 1800) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    n = len(closed)
    if n < 30:
        return []
    hits: list[int] = []
    start_idx = max(12, n - (SP_EMA1597_TTL + 2))
    for i in range(start_idx, n):
        sz, lz = _recent_sp_liq_z(closed, i)
        if (sz is not None and sz > SP_EMA1597_LIQZ_MIN) or (lz is not None and lz > SP_EMA1597_LIQZ_MIN):
            hits.append(int(closed[i]["time"]))
    return hits


def evaluate_sp_ema1597_30m(
    sym: str,
    candles: list[dict[str, Any]],
    ctx_m30_map: dict[int, dict[str, float]],
    asset_ema_map: dict[int, float],
    btc_ema_dist_map: dict[int, float],
    *,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Zero-lookahead L1 SP_SMA2200_30M_BOS_OI evaluator (SP_21 aligned with L1_live_4h_mkt030: IS +75.1R, OOS +122.9R).

    SHORT: spike short_liq_z>1.75 & oi_chg4>0 & upw>=0.35 -> 30m BOS (<spike_low, TTL=12),
           confirm btc_dist<=-5.0% & rsi14<48 & oi_chg4<=-0.5%.
    LONG : spike long_liq_z>1.75 & oi_chg4>0 -> 30m BOS (>spike_high, TTL=12),
           confirm btc_dist>+0.5% & asset_dist>+0.5% & rsi14>52 & oi_chg4<=0.0% (exhaustion flush).
    SL   : structural extreme +/- 0.5*ATR30; TP = 6.0R (CHAND_3.25ATR_TP6 floor +0.35R, 7d max in store.py).
    """
    sym_u = str(sym).upper()
    if sym_u not in SP_EMA1597_SYMS_19:
        return {"sp_ema1597_dist_pct": None, "sp_watch": None, "sp_confirmed": None}
    now_i = int(time.time() if now_ts is None else now_ts)
    closed = sorted(
        {int(c["time"]): c for c in candles if (int(c["time"]) + 1800) <= now_i}.values(),
        key=lambda x: int(x["time"]),
    )
    n = len(closed)
    if n < 30:
        return {"sp_ema1597_dist_pct": None, "sp_watch": None, "sp_confirmed": None}
    last_t = int(closed[-1]["time"])
    last_c = float(closed[-1]["close"])
    last_e = asset_ema_map.get(last_t)
    last_dist = ((last_c / float(last_e) - 1.0) * 100.0) if (last_e and float(last_e) > 0.0) else None
    if not ctx_m30_map or not asset_ema_map or not btc_ema_dist_map:
        return {
            "sp_ema1597_dist_pct": round(last_dist, 2) if last_dist is not None else None,
            "sp_watch": None,
            "sp_confirmed": None,
        }

    hi_arr = [float(c["high"]) for c in closed]
    lo_arr = [float(c["low"]) for c in closed]
    cl_arr = [float(c["close"]) for c in closed]
    atrs = _atr14_series(hi_arr, lo_arr, cl_arr)
    rsis = _rsi14_series(cl_arr)

    watch_s: dict[str, Any] | None = None
    watch_l: dict[str, Any] | None = None
    latest_confirm: dict[str, Any] | None = None
    start_idx = max(12, n - (SP_EMA1597_TTL + 4))

    for i in range(start_idx, n):
        c = closed[i]
        t = int(c["time"])
        op_i, hi_i, lo_i, cl_i = float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"])
        atr = float(atrs[i]) if i < len(atrs) else 0.0
        if atr <= 0.0:
            continue

        # Check armed SHORT watch BOS
        if watch_s is not None:
            watch_s["ext"] = max(float(watch_s["ext"]), hi_i)
            if (i - int(watch_s["idx"])) > SP_EMA1597_TTL:
                watch_s = None
            elif cl_i < float(watch_s["low"]):
                b_dist = btc_ema_dist_map.get(t)
                a_ema = asset_ema_map.get(t)
                a_dist = ((cl_i / float(a_ema) - 1.0) * 100.0) if (a_ema and float(a_ema) > 0.0) else None
                cf_ctx = ctx_m30_map.get(t) or {}
                oi_cf = cf_ctx.get("oi_chg4")
                if (
                    b_dist is not None and a_dist is not None
                    and float(b_dist) <= SP_EMA1597_SHORT_BTC_MAX
                    and float(rsis[i]) < (100.0 - SP_EMA1597_LONG_RSI_MIN)
                    and oi_cf is not None and float(oi_cf) <= SP_EMA1597_SHORT_OI_CF_MAX
                ):
                    sl_dist = max(cl_i * 0.002, (float(watch_s["ext"]) + 0.5 * atr) - cl_i)
                    hr_utc = (t % 86400) // 3600
                    latest_confirm = {
                        "sym": sym_u, "side": "short", "model": SP_EMA1597_MODEL,
                        "confirm_tf": "30m", "confirm_bar_ts": t, "spike_bar_ts": int(watch_s["ts"]),
                        "entry_px": cl_i, "sl_px": cl_i + sl_dist, "tp_px": max(cl_i * 0.05, cl_i - SP_EMA1597_TP_R * sl_dist),
                        "atr": atr, "short_z": float(watch_s["z"]), "short_modz": 0.0,
                        "short_liq_usd": float(watch_s["liq_usd"]), "cusum_up": 0.0,
                        "btc_dist_1597": round(float(b_dist), 2), "asset_dist_1597": round(float(a_dist), 2),
                        "oi_chg4_cf": round(float(oi_cf), 2), "rsi14": round(float(rsis[i]), 1),
                        "is_ny_session": 14 <= hr_utc < 21,
                        "session_mult": 1.0, "tp_r": SP_EMA1597_TP_R, "bars_ago_from_now": (n - 1) - i,
                    }
                watch_s = None

        # Check armed LONG watch BOS
        if watch_l is not None:
            watch_l["ext"] = min(float(watch_l["ext"]), lo_i)
            if (i - int(watch_l["idx"])) > SP_EMA1597_TTL:
                watch_l = None
            elif cl_i > float(watch_l["high"]):
                b_dist = btc_ema_dist_map.get(t)
                a_ema = asset_ema_map.get(t)
                a_dist = ((cl_i / float(a_ema) - 1.0) * 100.0) if (a_ema and float(a_ema) > 0.0) else None
                cf_ctx = ctx_m30_map.get(t) or {}
                oi_cf = cf_ctx.get("oi_chg4")
                if (
                    b_dist is not None and a_dist is not None
                    and float(b_dist) > SP_EMA1597_LONG_BTC_MIN and float(a_dist) > SP_EMA1597_LONG_ASSET_MIN
                    and float(rsis[i]) > SP_EMA1597_LONG_RSI_MIN
                    and oi_cf is not None and float(oi_cf) <= SP_EMA1597_LONG_OI_CF_MAX
                ):
                    sl_dist = max(cl_i * 0.002, cl_i - (float(watch_l["ext"]) - 0.5 * atr))
                    hr_utc = (t % 86400) // 3600
                    latest_confirm = {
                        "sym": sym_u, "side": "long", "model": SP_EMA1597_MODEL,
                        "confirm_tf": "30m", "confirm_bar_ts": t, "spike_bar_ts": int(watch_l["ts"]),
                        "entry_px": cl_i, "sl_px": max(cl_i * 0.05, cl_i - sl_dist), "tp_px": cl_i + SP_EMA1597_TP_R * sl_dist,
                        "atr": atr, "short_z": 0.0, "short_modz": 0.0,
                        "short_liq_usd": float(watch_l["liq_usd"]), "cusum_up": 0.0,
                        "btc_dist_1597": round(float(b_dist), 2), "asset_dist_1597": round(float(a_dist), 2),
                        "oi_chg4": watch_l.get("oi_chg4"), "oi_chg4_cf": round(float(oi_cf), 2), "rsi14": round(float(rsis[i]), 1),
                        "is_ny_session": 14 <= hr_utc < 21, "session_mult": 1.0,
                        "tp_r": SP_EMA1597_TP_R, "bars_ago_from_now": (n - 1) - i,
                    }
                watch_l = None

        # Arm new spikes on bar i (causal only)
        ctx = ctx_m30_map.get(t)
        if not ctx:
            continue
        sz, lz = _recent_sp_liq_z(closed, i)
        rng = max(1e-12, hi_i - lo_i)
        upw = (hi_i - max(op_i, cl_i)) / rng
        oi_chg4 = ctx.get("oi_chg4")
        if (
            watch_s is None and sz is not None and sz > SP_EMA1597_LIQZ_MIN
            and oi_chg4 is not None and float(oi_chg4) > 0.0
            and upw >= SP_EMA1597_SHORT_WICK_MIN
        ):
            watch_s = {
                "idx": i, "ts": t, "high": hi_i, "low": lo_i, "ext": hi_i, "z": round(float(sz), 2),
                "liq_usd": round(float(c.get("short_liq") or 0.0), 0), "oi_chg4": round(float(oi_chg4), 2),
            }
        if (
            watch_l is None and lz is not None and lz > SP_EMA1597_LIQZ_MIN
            and oi_chg4 is not None and float(oi_chg4) > 0.0
        ):
            watch_l = {
                "idx": i, "ts": t, "high": hi_i, "low": lo_i, "ext": lo_i, "z": round(float(lz), 2),
                "liq_usd": round(float(c.get("long_liq") or 0.0), 0),
                "oi_chg4": round(float(oi_chg4), 2), "rsi14": round(float(rsis[i]), 1),
            }

    last_btc_d = btc_ema_dist_map.get(last_t)
    if watch_s is not None and watch_l is not None:
        active_w = watch_s if (last_btc_d is not None and float(last_btc_d) <= 0.0) else watch_l
        side_w = "short" if active_w is watch_s else "long"
    else:
        active_w = watch_s or watch_l
        side_w = "short" if watch_s is not None else ("long" if watch_l is not None else None)
    macro_aligned_w = False
    if active_w is not None and last_btc_d is not None:
        if side_w == "short":
            macro_aligned_w = float(last_btc_d) <= SP_EMA1597_SHORT_BTC_MAX
        elif side_w == "long":
            macro_aligned_w = (
                float(last_btc_d) > SP_EMA1597_LONG_BTC_MIN
                and last_dist is not None
                and float(last_dist) > SP_EMA1597_LONG_ASSET_MIN
            )
    return {
        "sp_ema1597_dist_pct": round(last_dist, 2) if last_dist is not None else None,
        "sp_watch": (
            {
                "side": side_w, "model": SP_EMA1597_MODEL, "confirm_tf": "30m",
                "spike_ts": active_w["ts"],
                "spike_utc": datetime.fromtimestamp(active_w["ts"], tz=timezone.utc).strftime("%H:%M"),
                "trigger_px": active_w["low"] if side_w == "short" else active_w["high"],
                "z": active_w["z"],
                "bars_left": max(0, SP_EMA1597_TTL - ((n - 1) - int(active_w["idx"]))),
                "macro_aligned": macro_aligned_w,
                "btc_dist_pct": round(float(last_btc_d), 2) if last_btc_d is not None else None,
            }
            if active_w is not None
            else None
        ),
        "sp_confirmed": latest_confirm if (latest_confirm and latest_confirm["bars_ago_from_now"] == 0) else None,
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


def _fetch_delta_l1_depth(client: Any, delta_sym: str) -> dict[str, float | None]:
    """Fetch Delta L1 quotes + sizes plus quantdesk Stoikov microprice and order-book imbalance."""
    out: dict[str, float | None] = {
        "best_bid": None,
        "best_ask": None,
        "bid_size": None,
        "ask_size": None,
        "microprice": None,
        "obi": None,
    }
    try:
        r = client.get_public(f"/v2/tickers/{delta_sym}")
        q = ((r.get("result") or {}).get("quotes") or {}) if r.get("success") else {}
        bb = float(q.get("best_bid") or 0.0) or None
        ba = float(q.get("best_ask") or 0.0) or None
        bs = float(q.get("bid_size") or 0.0) or None
        as_ = float(q.get("ask_size") or 0.0) or None
        out["best_bid"], out["best_ask"], out["bid_size"], out["ask_size"] = bb, ba, bs, as_
        if _qmm is not None and bb and ba and bs and as_ and bb > 0.0 and ba > 0.0 and bs > 0.0 and as_ > 0.0:
            mp = float(_qmm.microprice(bb, ba, bs, as_))
            obi = float(_qmm.order_book_imbalance(bs, as_))
            if math.isfinite(mp):
                out["microprice"] = round(mp, 8)
            if math.isfinite(obi):
                out["obi"] = round(obi, 4)
    except Exception:
        pass
    return out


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


def _find_opposite_mt5_pos(raw_poss: Any, mt5_sym: str, side: str) -> Any | None:
    """CFT prop-firm guard: return an open MT5 position opposing `side` on `mt5_sym`, if any."""
    req_type = 1 if str(side).lower() == "short" else 0
    sym_u = str(mt5_sym).upper()
    for pos in raw_poss or ():
        if str(getattr(pos, "symbol", "")).upper() == sym_u:
            p_type = int(getattr(pos, "type", -1))
            if p_type in (0, 1) and p_type != req_type:
                return pos
    return None


class CG3058Engine:
    def __init__(self, store: CG3058Store, *, summary_path: Path = SUMMARY_PATH) -> None:
        self.store = store
        self.summary_path = Path(summary_path)
        self._lock = threading.RLock()
        self._delta_dispatch_lock = threading.RLock()
        self._inflight_delta_syms: dict[str, int] = {}
        self._inflight_delta_sides: dict[str, str] = {}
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
        self._btc_ewma94_pct: float | None = None
        self._btc_ewma94_day: int = -1
        self._btc_ewma94_ts: int = 0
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
        self._confirmed_sp_spikes: set[tuple[str, str, int]] = self.store.confirmed_spike_keys(status="SP_EMA1597_SHADOW")
        self._confirmed_brk4h_spikes: set[tuple[str, str, int]] = self.store.confirmed_spike_keys(status="BRK4H_SHADOW")
        self._confirmed_vwap4h_spikes: set[tuple[str, str, int]] = self.store.confirmed_spike_keys(status="VWAP4H_SHADOW")
        self._confirmed_vwap6h_spikes: set[tuple[str, str, int]] = self.store.confirmed_spike_keys(status="VWAP6H_SHADOW")
        self._confirmed_tl4h_spikes: set[tuple[str, str, int]] = self.store.confirmed_spike_keys(status="TL4H_SHADOW")
        self._confirmed_nest_spikes: set[tuple[str, str, int]] = self.store.confirmed_spike_keys(status="NEST4H1H_SHADOW")
        self._confirmed_fib_gp_spikes: set[tuple[str, str, int]] = self.store.confirmed_spike_keys(status="FIB_GP_SHADOW")
        self._confirmed_comm7_spikes: set[tuple[str, str, int]] = self.store.confirmed_spike_keys(status="COMM7_SHADOW")
        self._confirmed_pb_short_spikes: set[tuple[str, str, int]] = self.store.confirmed_spike_keys(status="PB_SHORT_SHADOW")
        self._confirmed_btc_lag_spikes: set[tuple[str, str, int]] = self.store.confirmed_spike_keys(status="BTC_LAG_SHADOW")
        self._confirmed_volexp_spikes: set[tuple[str, str, int]] = self.store.confirmed_spike_keys(status="VOLEXP_SHADOW")
        self._confirmed_ou_poc_spikes: set[tuple[str, str, int]] = self.store.confirmed_spike_keys(status="OU_POC_SHADOW")
        self._confirmed_oi_trap_spikes: set[tuple[str, str, int]] = self.store.confirmed_spike_keys(status="OI_TRAP_SHADOW")
        self._btc_h4_ctx: dict[str, Any] = {"bar_ts": None, "ret1": None, "below_ema200": None}
        self._btc_h4_by_ts: dict[int, dict[str, Any]] = {}
        self._fapi_oi1_cache: dict[tuple[str, int], tuple[int, float | None]] = {}
        self._cg_bn_liq_h4_cache: dict[str, tuple[int, dict[int, tuple[float, float]]]] = {}
        self._tl_htf_bars_cache: dict[str, tuple[int, list[dict[str, Any]], list[dict[str, Any]], dict[int, float]]] = {}
        self._tl_h6_bars_cache: dict[str, list[dict[str, Any]]] = {}
        self._meta_ml_model: dict[str, Any] = _load_json_safe(META_ML_PATH)
        self._portfolio_headline: dict[str, Any] = _load_json_safe(PORTFOLIO_HEADLINE_PATH)
        self._fapi_w9_btc_cache: tuple[int, float | None] = (0, None)
        self._fapi_w9_oi_cache: dict[str, tuple[int, float | None]] = {}
        self._btc_h4_bull_ts: set[int] = set()
        self._sp_ema1597_seed: dict[str, tuple[int, float]] = {}
        self._sp_sma_hist: dict[str, tuple[int, dict[int, float]]] = {}
        self._sp_btc_dist_map: dict[int, float] = {}
        self._fapi_pd_cache: dict[str, tuple[int, dict[int, tuple[float, float]]]] = {}
        self._fapi_pd_polls: int = 0
        self._fapi_pd_last_err: str = ""
        self._fapi_sp_cache: dict[str, tuple[int, dict[int, dict[str, float]]]] = {}
        self._fapi_sp_polls: int = 0
        self._fapi_sp_last_err: str = ""
        self._trail_status: dict[str, Any] = {
            "rule": "CHAND_3.25ATR",
            "rungs": "start 2.0R · 3.25×ATR14 · minStep 0.15R · floor +0.35R · E2_FUND_TIGHT1ATR (fbp24<-1/+1.8bp @1.25R)",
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
        if self.summary_path == SUMMARY_PATH:
            seen_s = set(syms)
            for ex_s in DELTA_TOP60_EXTRA_SYMS:
                if ex_s not in seen_s:
                    syms.append(ex_s)
                    seen_s.add(ex_s)
        tx_set = set(self.backtest_summary.get("tx16_syms") or [])
        vj_set = set(self.backtest_summary.get("vj16_syms") or [])
        l3_set = set(self.backtest_summary.get("l3_syms") or [])
        self.assets = []
        for s in syms:
            m = per_map.get(s) or {}
            cg_pair = m.get("cg_pair") or (f"Binance_{s}USDT" if s != "XAU" else "Binance_XAUUSDT")
            ltag = "TX" if s in tx_set else ("VJ" if s in vj_set else ("L3" if s in l3_set else "BF"))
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
            p30 = next((c for c in (CRYPTOHFT_DIR / "30M" / f"{s}.parquet", CRYPTOHFT_DIR / f"{s}_m30.parquet", DATA_DIR / f"{s}_m30.parquet") if c.exists()), None)
            p4 = next((c for c in (CRYPTOHFT_DIR / "4H" / f"{s}.parquet", DATA_DIR / f"{s}_h4.parquet") if c.exists()), None)
            if p30 is not None:
                try:
                    df30_full = pd.read_parquet(p30)
                    df30 = df30_full.tail(900)
                    if p4 is not None:
                        df4 = pd.read_parquet(p4)
                    else:
                        t4 = (df30_full["ts"].astype("int64") // 14400) * 14400
                        df4 = df30_full.assign(_t4=t4).groupby("_t4", as_index=False).agg(ts=("_t4", "first"), close=("close", "last")).sort_values("ts")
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
                    ev["brk4h_dist_pct"] = None
                    ev["brk4h_watch"] = None
                    ev["brk4h_confirmed"] = None
                    ev["vwap4h_dist_pct"] = None
                    ev["vwap4h_vz"] = None
                    ev["vwap4h_watch"] = None
                    ev["vwap4h_confirmed"] = None
                    ev["vwap6h_dist_pct"] = None
                    ev["vwap6h_vz"] = None
                    ev["vwap6h_watch"] = None
                    ev["vwap6h_confirmed"] = None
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
        empty = {"fund_bp": None, "fund_bp_24h": None, "fund_z_6d": None, "fund_z_14d": None, "fund_age_s": None, "history": []}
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

    def _fetch_binance_h4_liq(self, pair: str, *, now_ts: int | None = None) -> dict[int, tuple[float, float]]:
        """Cached (5m) CoinGlass Binance-only 4H liquidation feed for Strategy 8 (BF_COMM_7)."""
        now_i = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            cached = self._cg_bn_liq_h4_cache.get(pair)
            if cached and (now_i - cached[0]) < 300:
                return cached[1]
        pages = 2 if not cached else 1
        rows = fetch_coinglass_series(f"{pair}#liq_kline", "h4", pages=pages, sleep_sec=0.03)
        merged: dict[int, tuple[float, float]] = dict(cached[1]) if cached else {}
        if rows:
            for r in rows:
                if len(r) >= 3:
                    merged[_norm_ts(r[0])] = (float(r[1] or 0.0), float(r[2] or 0.0))
        with self._lock:
            self._cg_bn_liq_h4_cache[pair] = (now_i, merged)
        return merged

    def _fetch_binance_30m_perp_prem(self, legend_pair: str, *, now_ts: int | None = None) -> dict[int, tuple[float, float]]:
        """Weight-bounded (w=2, 5m cache, shared breaker) closed 30m fut_delta_usd & prem_close_bp fetcher."""
        now_i = int(time.time() if now_ts is None else now_ts)
        lp = str(legend_pair or "").upper().strip()
        if not lp:
            sym_set = {m["sym"].upper() for m in self.assets}
            bf_brk4h_sz = len(BRK4H_SHADOW_SYMS & sym_set)
            bf_nest_sz = len(NEST_SHADOW_SYMS & sym_set)
            comm7_sz = len(BF_COMM_7 & sym_set)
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

    def _load_sp_ema1597_seed(self, sym: str) -> tuple[int, float]:
        """Lazily seed 30m EMA(1597) from BF_5M >= 2024-06-01 (matches ab_ema1597_vs_ema233.py)."""
        sym_u = str(sym).upper()
        with self._lock:
            hit = self._sp_ema1597_seed.get(sym_u)
            if hit is not None:
                return hit
        seed = (0, 0.0)
        try:
            pq_p = CRYPTOHFT_DIR / "5M" / f"{sym_u}.parquet"
            cg_p = next((c for c in (CRYPTOHFT_DIR / "30M" / f"{sym_u}.parquet", CRYPTOHFT_DIR / f"{sym_u}_m30.parquet") if c.exists()), CRYPTOHFT_DIR / f"{sym_u}_m30.parquet")
            if pq_p.exists():
                import pandas as pd
                df5 = pd.read_parquet(pq_p, columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
                df5 = df5[df5["ts"] >= SP_EMA1597_SEED_TS]
                if not df5.empty:
                    df5["t30"] = (df5["ts"].astype("int64") // 1800) * 1800
                    gb = df5.groupby("t30", as_index=False)["close"].last().sort_values("t30")
                    cl_vals = gb["close"].astype(float).tolist()
                    ts_vals = gb["t30"].astype("int64").tolist()
                    if cl_vals:
                        a = 2.0 / 1598.0
                        e_run = cl_vals[0]
                        for cv in cl_vals[1:]:
                            e_run = a * cv + (1.0 - a) * e_run
                        seed = (int(ts_vals[-1]), float(e_run))
            elif cg_p.exists():
                # 542d = 26,025 bars (>16x EMA1597 span -> <1e-14 initial decay error) for promoted EXTRA14 assets
                import pandas as pd
                dfc = pd.read_parquet(cg_p, columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
                if len(dfc) >= 2000:
                    cl_vals = dfc["close"].astype(float).tolist()
                    ts_vals = dfc["ts"].astype("int64").tolist()
                    a = 2.0 / 1598.0
                    e_run = cl_vals[0]
                    for cv in cl_vals[1:]:
                        e_run = a * cv + (1.0 - a) * e_run
                    seed = (int(ts_vals[-1]), float(e_run))
        except Exception:
            seed = (0, 0.0)
        with self._lock:
            self._sp_ema1597_seed[sym_u] = seed
        return seed

    def _fetch_binance_4h_w9_ctx(self, legend_pair: str, *, now_ts: int | None = None) -> tuple[float | None, float | None]:
        """Weight-bounded (15m TTL, shared breaker) BTC 7d 4H Futures CVD% and asset 24h OI% for VWAP4H_S275_W9_BAND."""
        now_i = int(time.time() if now_ts is None else now_ts)
        lp = str(legend_pair or "").upper().strip()
        hdrs = {"User-Agent": "cg3058/1.0"}
        btc_f7: float | None = None
        with self._lock:
            bc_ts, bc_val = self._fapi_w9_btc_cache
            oi_cached = self._fapi_w9_oi_cache.get(lp)
            brk_active = now_i < self._fapi_5m_breaker_until
        if (now_i - bc_ts) < 900:
            btc_f7 = bc_val
        elif brk_active:
            btc_f7 = bc_val
        else:
            try:
                u_b = "https://fapi.binance.com/fapi/v1/klines?symbol=BTCUSDT&interval=4h&limit=50"
                with urllib.request.urlopen(urllib.request.Request(u_b, headers=hdrs), timeout=5.0) as r:
                    raw = json.loads(r.read().decode("utf-8"))
                closed = [x for x in raw if isinstance(x, list) and len(x) >= 11 and (int(x[0]) // 1000 + BRK4H_BAR_SEC) <= now_i]
                tail = closed[-42:]  # exact 7d = 42 closed 4H bars
                if len(tail) >= 11:
                    s_fd = sum(2.0 * float(x[10]) - float(x[7]) for x in tail)
                    s_qv = sum(float(x[7]) for x in tail)
                    if s_qv > 0.0:
                        btc_f7 = (s_fd / s_qv) * 100.0
                with self._lock:
                    self._fapi_w9_btc_cache = (now_i, btc_f7)
            except urllib.error.HTTPError as he:
                if he.code in (418, 429):
                    with self._lock:
                        self._fapi_5m_breaker_until = now_i + FAPI_5M_BREAKER_SEC
                btc_f7 = bc_val
            except Exception:
                btc_f7 = bc_val

        oi_1d: float | None = None
        if not lp:
            return btc_f7, None
        if oi_cached and (now_i - oi_cached[0]) < 900:
            oi_1d = oi_cached[1]
        elif brk_active:
            oi_1d = oi_cached[1] if oi_cached else None
        else:
            try:
                u_oi = f"https://fapi.binance.com/futures/data/openInterestHist?symbol={lp}&period=4h&limit=10"
                with urllib.request.urlopen(urllib.request.Request(u_oi, headers=hdrs), timeout=5.0) as r2:
                    raw_oi = json.loads(r2.read().decode("utf-8"))
                ois = [float(x["sumOpenInterestValue"]) for x in raw_oi if isinstance(x, dict) and x.get("sumOpenInterestValue") and (int(x["timestamp"]) // 1000) <= now_i]
                if len(ois) >= 7 and ois[-7] > 0.0:
                    oi_1d = (ois[-1] / ois[-7] - 1.0) * 100.0  # exact 24h = 6 x 4H bars
                with self._lock:
                    self._fapi_w9_oi_cache[lp] = (now_i, oi_1d)
            except urllib.error.HTTPError as he:
                if he.code in (418, 429):
                    with self._lock:
                        self._fapi_5m_breaker_until = now_i + FAPI_5M_BREAKER_SEC
                oi_1d = oi_cached[1] if oi_cached else None
            except Exception:
                oi_1d = oi_cached[1] if oi_cached else None
        return btc_f7, oi_1d

    def _load_sp_sma_hist(self, sym: str, legend_pair: str = "", *, now_ts: int | None = None) -> dict[int, float]:
        """Lazily load last ~2,600 closed 30m closes from CG parquet + bounded fapi gap bridge for exact SMA(2200)."""
        sym_u = str(sym).upper()
        now_i = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            cached = self._sp_sma_hist.get(sym_u)
            breaker_until = self._fapi_5m_breaker_until
        last_fetch = cached[0] if cached else 0
        hist: dict[int, float] = dict(cached[1]) if cached else {}
        if not hist:
            try:
                cg_p = next((c for c in (CRYPTOHFT_DIR / "30M" / f"{sym_u}.parquet", CRYPTOHFT_DIR / f"{sym_u}_m30.parquet") if c.exists()), CRYPTOHFT_DIR / f"{sym_u}_m30.parquet")
                if cg_p.exists():
                    import pandas as pd
                    dfc = pd.read_parquet(cg_p, columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts").tail(2600)
                    for tv, cv in zip(dfc["ts"].astype("int64").tolist(), dfc["close"].astype(float).tolist()):
                        if cv > 0.0 and (tv + 1800) <= now_i:
                            hist[int(tv)] = float(cv)
            except Exception:
                pass
        max_t = max(hist) if hist else 0
        gap_bars = ((now_i - max_t) // 1800) if max_t > 0 else 1000
        lp = str(legend_pair or "").upper().strip()
        if lp and gap_bars >= 2 and (last_fetch == 0 or (now_i - last_fetch) >= 900) and now_i >= breaker_until:
            lim = min(1000, max(50, gap_bars + 5))
            try:
                url = f"https://fapi.binance.com/fapi/v1/klines?symbol={lp}&interval=30m&limit={lim}"
                req = urllib.request.Request(url, headers={"User-Agent": "cg3058/1.0"})
                with urllib.request.urlopen(req, timeout=6.0) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
                if isinstance(raw, list):
                    for row in raw:
                        if isinstance(row, list) and len(row) >= 5:
                            t = int(row[0]) // 1000
                            cv = float(row[4])
                            if cv > 0.0 and (t + 1800) <= now_i:
                                hist[t] = cv
                last_fetch = now_i
            except urllib.error.HTTPError as he:
                if he.code in (418, 429):
                    with self._lock:
                        self._fapi_5m_breaker_until = now_i + 60
                last_fetch = now_i
            except Exception:
                last_fetch = now_i
        if len(hist) > 3000:
            keep = sorted(hist)[-3000:]
            hist = {t: hist[t] for t in keep}
        with self._lock:
            self._sp_sma_hist[sym_u] = (last_fetch, hist)
        return hist

    def _load_tl_htf_bars(
        self,
        sym: str,
        cur_cs: list[dict[str, Any]],
        *,
        now_ts: int | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[int, float]]:
        """Lazily load historical 4H/1H liquidation+OHLCV bars from parquet and overlay live closed 30m bars."""
        sym_u = str(sym).upper()
        now_i = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            cached = self._tl_htf_bars_cache.get(sym_u)
        if not cached:
            h4_map: dict[int, dict[str, Any]] = {}
            h1_map: dict[int, dict[str, Any]] = {}
            h1_cl: dict[int, float] = {}
            try:
                import pandas as pd
                p4 = CRYPTOHFT_DIR / "4H" / f"{sym_u}.parquet"
                if p4.exists():
                    df4 = pd.read_parquet(p4, columns=["ts", "open", "high", "low", "close", "qvol", "short_liq_usd", "long_liq_usd"]).sort_values("ts").drop_duplicates("ts").tail(1000)
                    for r in df4.itertuples(index=False):
                        t4 = int(r.ts)
                        if (t4 + 14400) <= now_i and float(r.close) > 0.0:
                            h4_map[t4] = {
                                "time": t4, "open": float(r.open), "high": float(r.high), "low": float(r.low), "close": float(r.close),
                                "qvol": float(r.qvol or 0.0), "short_liq": float(r.short_liq_usd or 0.0), "long_liq": float(r.long_liq_usd or 0.0),
                            }
                p1 = CRYPTOHFT_DIR / "1H" / f"{sym_u}.parquet"
                h6_buckets: dict[int, list[tuple[int, float, float, float, float, float, float, float]]] = {}
                if p1.exists():
                    df1 = pd.read_parquet(p1, columns=["ts", "open", "high", "low", "close", "qvol", "short_liq_usd", "long_liq_usd"]).sort_values("ts").drop_duplicates("ts").tail(1200)
                    for r in df1.itertuples(index=False):
                        t1 = int(r.ts)
                        if (t1 + NEST_INN_BAR_SEC) <= now_i and float(r.close) > 0.0:
                            h1_cl[t1] = float(r.close)
                            b6 = (t1 // TL4H_BAR_SEC) * TL4H_BAR_SEC
                            if (b6 + TL4H_BAR_SEC) <= now_i:
                                h6_buckets.setdefault(b6, []).append((t1, float(r.open), float(r.high), float(r.low), float(r.close), float(r.qvol or 0.0), float(r.short_liq_usd or 0.0), float(r.long_liq_usd or 0.0)))
                    for r in df1.tail(1000).itertuples(index=False):
                        t1 = int(r.ts)
                        if (t1 + NEST_INN_BAR_SEC) <= now_i and float(r.close) > 0.0:
                            h1_map[t1] = {
                                "time": t1, "open": float(r.open), "high": float(r.high), "low": float(r.low), "close": float(r.close),
                                "qvol": float(r.qvol or 0.0), "short_liq": float(r.short_liq_usd or 0.0), "long_liq": float(r.long_liq_usd or 0.0),
                            }
                h6_seed = []
                for b6 in sorted(h6_buckets):
                    grp = sorted(h6_buckets[b6], key=lambda x: x[0])
                    if len(grp) == 6:
                        h6_seed.append({
                            "time": b6, "open": grp[0][1], "high": max(x[2] for x in grp), "low": min(x[3] for x in grp), "close": grp[-1][4],
                            "qvol": sum(x[5] for x in grp), "short_liq": sum(x[6] for x in grp), "long_liq": sum(x[7] for x in grp),
                        })
            except Exception:
                h6_seed = []
            h4_seed = [h4_map[t] for t in sorted(h4_map)]
            h1_seed = [h1_map[t] for t in sorted(h1_map)]
            with self._lock:
                self._tl_htf_bars_cache[sym_u] = (now_i, h4_seed, h1_seed, h1_cl)
                self._tl_h6_bars_cache[sym_u] = h6_seed
        else:
            _, h4_seed, h1_seed, h1_cl = cached
        closed_m30 = sorted(
            {int(c["time"]): c for c in cur_cs if (int(c["time"]) + 1800) <= now_i}.values(),
            key=lambda x: int(x["time"]),
        )
        m4 = {int(b["time"]): b for b in h4_seed if (int(b["time"]) + 14400) <= now_i}
        for b in _resample_m30_to_h4(closed_m30):
            if (int(b["time"]) + 14400) <= now_i:
                m4[int(b["time"])] = b
        m1 = {int(b["time"]): b for b in h1_seed if (int(b["time"]) + NEST_INN_BAR_SEC) <= now_i}
        for b in _resample_m30_to_tf(closed_m30, NEST_INN_BAR_SEC, 2):
            if (int(b["time"]) + NEST_INN_BAR_SEC) <= now_i:
                m1[int(b["time"])] = b
        return [m4[t] for t in sorted(m4)][-1000:], [m1[t] for t in sorted(m1)][-1000:], h1_cl

    def _get_tl6h_bars(self, sym: str, cur_cs: list[dict[str, Any]], *, now_ts: int | None = None) -> list[dict[str, Any]]:
        """Merge cached 6H parquet seed with closed 30m->6H live bars for L5 (TL6H_S183_6H_E4_P2)."""
        now_i = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            h6_seed = list(self._tl_h6_bars_cache.get(str(sym).upper()) or [])
        m6 = {int(b["time"]): b for b in h6_seed if (int(b["time"]) + TL4H_BAR_SEC) <= now_i}
        closed_m30 = sorted(
            {int(c["time"]): c for c in cur_cs if (int(c["time"]) + 1800) <= now_i}.values(),
            key=lambda x: int(x["time"]),
        )
        for b in _resample_m30_to_tf(closed_m30, TL4H_BAR_SEC, 12):
            if (int(b["time"]) + TL4H_BAR_SEC) <= now_i:
                m6[int(b["time"])] = b
        return [m6[t] for t in sorted(m6)][-240:]

    def _fetch_binance_30m_sp_ctx(self, legend_pair: str, *, now_ts: int | None = None) -> dict[int, dict[str, float]]:
        """Weight-bounded (5m cache, shared breaker) closed 30m Spot+Fut+Prem+OI fetcher for SP_EMA1597_DRY."""
        now_i = int(time.time() if now_ts is None else now_ts)
        lp = str(legend_pair or "").upper().strip()
        if not lp:
            sym_set = {m["sym"].upper() for m in self.assets}
            bf_brk4h_sz = len(BRK4H_SHADOW_SYMS & sym_set)
            bf_nest_sz = len(NEST_SHADOW_SYMS & sym_set)
            comm7_sz = len(BF_COMM_7 & sym_set)
            return {}
        with self._lock:
            cached = self._fapi_sp_cache.get(lp)
            if cached and (now_i - cached[0]) < 300:
                return cached[1]
            if now_i < self._fapi_5m_breaker_until:
                return cached[1] if cached else {}
        try:
            u_fk = f"https://fapi.binance.com/fapi/v1/klines?symbol={lp}&interval=30m&limit=40"
            u_sk = f"https://api.binance.com/api/v3/klines?symbol={lp}&interval=30m&limit=40"
            u_pr = f"https://fapi.binance.com/fapi/v1/premiumIndexKlines?symbol={lp}&interval=30m&limit=40"
            u_oi = f"https://fapi.binance.com/futures/data/openInterestHist?symbol={lp}&period=30m&limit=40"
            hdrs = {"User-Agent": "cg3058/1.0"}
            with urllib.request.urlopen(urllib.request.Request(u_fk, headers=hdrs), timeout=5.0) as r1:
                raw_fk = json.loads(r1.read().decode("utf-8"))
            with urllib.request.urlopen(urllib.request.Request(u_sk, headers=hdrs), timeout=5.0) as r2:
                raw_sk = json.loads(r2.read().decode("utf-8"))
            with urllib.request.urlopen(urllib.request.Request(u_pr, headers=hdrs), timeout=5.0) as r3:
                raw_pr = json.loads(r3.read().decode("utf-8"))
            with urllib.request.urlopen(urllib.request.Request(u_oi, headers=hdrs), timeout=5.0) as r4:
                raw_oi = json.loads(r4.read().decode("utf-8"))
            if not all(isinstance(x, list) for x in (raw_fk, raw_sk, raw_pr, raw_oi)):
                return cached[1] if cached else {}
            fut_d: dict[int, float] = {}
            fu_imb: dict[int, float] = {}
            for r in raw_fk:
                if isinstance(r, list) and len(r) >= 11:
                    t = int(r[0]) // 1000
                    if (t + 1800) > now_i:
                        continue
                    qv, tbv = float(r[7]), float(r[10])
                    fut_d[t] = 2.0 * tbv - qv
                    if qv > 0.0:
                        fu_imb[t] = (2.0 * tbv - qv) / qv
            spot_d: dict[int, float] = {}
            sp_imb: dict[int, float] = {}
            for r in raw_sk:
                if isinstance(r, list) and len(r) >= 11:
                    t = int(r[0]) // 1000
                    if (t + 1800) > now_i:
                        continue
                    qv, tbv = float(r[7]), float(r[10])
                    spot_d[t] = 2.0 * tbv - qv
                    if qv > 0.0:
                        sp_imb[t] = (2.0 * tbv - qv) / qv
            prem_map = {
                int(r[0]) // 1000: float(r[4]) * 10000.0
                for r in raw_pr
                if isinstance(r, list) and len(r) >= 5 and (int(r[0]) // 1000 + 1800) <= now_i
            }
            oi_map = {
                int(x["timestamp"]) // 1000: float(x["sumOpenInterestValue"])
                for x in raw_oi
                if isinstance(x, dict) and "timestamp" in x and "sumOpenInterestValue" in x
            }
            ts_sorted = sorted(fut_d.keys())
            out: dict[int, dict[str, float]] = {}
            for idx, t in enumerate(ts_sorted):
                win = ts_sorted[max(0, idx - 7):idx + 1]
                fd_win = [fut_d[k] for k in win if k in fut_d]
                sd_win = [spot_d[k] for k in win if k in spot_d]
                oi_prev = oi_map.get(t - 8 * 1800)  # true 4h OI delta (parity with L1_live_4h_mkt030 backtest)
                oi_cur = oi_map.get(t)
                rec: dict[str, float] = {}
                if len(fd_win) >= 4:
                    rec["fd4h"] = sum(fd_win)
                if len(sd_win) >= 4:
                    rec["sd4h"] = sum(sd_win)
                if t in prem_map:
                    rec["prem_bp"] = prem_map[t]
                if t in fu_imb:
                    rec["fu_imb1"] = fu_imb[t]
                if t in sp_imb:
                    rec["sp_imb1"] = sp_imb[t]
                if oi_cur and oi_prev and oi_prev > 0.0:
                    rec["oi_chg4"] = (oi_cur / oi_prev - 1.0) * 100.0
                out[t] = rec
            with self._lock:
                self._fapi_sp_cache[lp] = (now_i, out)
                self._fapi_sp_polls += 1
                self._fapi_sp_last_err = ""
            return out
        except urllib.error.HTTPError as exc:
            err_s = f"HTTP_{exc.code}"
            with self._lock:
                self._fapi_sp_last_err = f"{lp}:{err_s}"
                if exc.code in (418, 429):
                    self._fapi_5m_breaker_until = now_i + FAPI_5M_BREAKER_SEC
            return cached[1] if cached else {}
        except Exception as exc:
            with self._lock:
                self._fapi_sp_last_err = f"{lp}:{(str(exc).strip() or type(exc).__name__)[:60]}"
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
                        qv4 = float(r[5]) if len(r) >= 6 and r[5] not in (None, "") else 0.0
                        by_ts4[t4] = {"time": t4, "open": float(r[1]), "high": float(r[2]), "low": float(r[3]), "close": float(r[4]), "qvol": qv4}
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
                if prev is not None and (t + 1800) <= now_i and (now_i - t) <= 86400:
                    if (
                        abs(float(prev.get("close", c)) - c) > max(1e-9, abs(c) * 1e-3)
                        or abs(float(prev.get("short_liq", s_u)) - s_u) >= 1000.0
                        or abs(float(prev.get("long_liq", l_u)) - l_u) >= 1000.0
                    ):
                        self._log_throttled(
                            f"CG_REV:{sym}:{t}", 1800, "CG_BAR_REVISION",
                            f"{sym} closed bar {t} revised upstream: C {prev.get('close')}->{c}, S {prev.get('short_liq')}->{s_u}, L {prev.get('long_liq')}->{l_u}",
                            level="WARN", sym=sym,
                        )
                        try:
                            SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
                            rev_day = datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d")
                            rev_fp = SNAPSHOT_DIR / f"{rev_day}_revs.jsonl"
                            with rev_fp.open("a", encoding="utf-8") as rfh:
                                rfh.write(json.dumps({
                                    "ts": t, "sym": sym, "rx_ts": now_i,
                                    "prev": {"c": prev.get("close"), "h": prev.get("high"), "l": prev.get("low"), "s_liq": prev.get("short_liq"), "l_liq": prev.get("long_liq")},
                                    "rev": {"c": c, "h": h, "l": l, "s_liq": s_u, "l_liq": l_u},
                                }, separators=(",", ":")) + "\n")
                        except Exception as rev_exc:
                            self._log_throttled(f"SNAP_REV_ERR:{sym}", 300, "SNAP_IO_ERR", f"{sym} revision append failed: {rev_exc}", level="WARN", sym=sym)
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
        ev["fund_bp_24h"] = f_met.get("fund_bp_24h")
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
        closed_qv = sorted(
            {int(c["time"]): c for c in cur_cs if (int(c["time"]) + 1800) <= now_i}.values(),
            key=lambda x: int(x["time"]),
        )[-48:]
        ev["qvol24_usd"] = sum(max(0.0, float(c.get("qvol") or 0.0)) for c in closed_qv) if len(closed_qv) >= 16 else 0.0
        ev["prem_bp"] = pd_res["prem_bp"]
        ev["fut_delta_usd"] = pd_res["fut_delta_usd"]
        ev["pd_watch"] = pd_res["pd_watch"]
        ev["pd_confirmed"] = pd_res["pd_confirmed"]
        if sym.upper() in SP_EMA1597_SYMS_19:
            closed_sp = sorted(
                {int(c["time"]): c for c in cur_cs if (int(c["time"]) + 1800) <= now_i}.values(),
                key=lambda x: int(x["time"]),
            )
            hist_sp = self._load_sp_sma_hist(sym, meta["legend_pair"], now_ts=now_i)
            sp_ema_map = compute_sma_seeded(closed_sp, span=SP_SMA_SPAN, hist_closes=hist_sp)
            if sym.upper() == "BTC" and sp_ema_map:
                b_dmap = {
                    int(c["time"]): ((float(c["close"]) / float(sp_ema_map[int(c["time"])]) - 1.0) * 100.0)
                    for c in closed_sp
                    if int(c["time"]) in sp_ema_map and sp_ema_map[int(c["time"])] > 0.0
                }
                with self._lock:
                    self._sp_btc_dist_map = b_dmap
            with self._lock:
                btc_dmap_copy = dict(self._sp_btc_dist_map)
            sp_hits = evaluate_sp_ema1597_pre(sym, cur_cs, now_ts=now_i)
            sp_ctx = self._fetch_binance_30m_sp_ctx(meta["legend_pair"], now_ts=now_i) if sp_hits else {}
            sp_res = evaluate_sp_ema1597_30m(sym, cur_cs, sp_ctx, sp_ema_map, btc_dmap_copy, now_ts=now_i)
        else:
            sp_res = {"sp_ema1597_dist_pct": None, "sp_watch": None, "sp_confirmed": None}
        ev["sp_ema1597_dist_pct"] = sp_res["sp_ema1597_dist_pct"]
        ev["sp_watch"] = sp_res["sp_watch"]
        ev["sp_confirmed"] = sp_res["sp_confirmed"]
        if sym.upper() in BRK4H_SHADOW_SYMS:
            hist_4h = self._load_sp_sma_hist(sym, meta["legend_pair"], now_ts=now_i)
            b4_res = evaluate_brk4h_s275(sym, cur_cs, hist_4h, now_ts=now_i)
            # Pre-check VWAP4H_W9B without HTTP; only fetch BTC 7d CVD + OI1d when a raw breakout trigger actually fires!
            w9_pre = evaluate_vwap4h_w9b(sym, cur_cs, hist_4h, now_ts=now_i)
            if w9_pre.get("vwap4h_raw_trigger"):
                bf7, oi1d = self._fetch_binance_4h_w9_ctx(meta["legend_pair"], now_ts=now_i)
                w9_res = evaluate_vwap4h_w9b(sym, cur_cs, hist_4h, btc_fcvd7d_pct=bf7, oi_c1d_pct=oi1d, now_ts=now_i)
            else:
                w9_res = w9_pre
            w6_pre = evaluate_vwap_htf_w9b(sym, cur_cs, hist_4h, bar_sec=VWAP6H_BAR_SEC, cnt_req=VWAP6H_MULT, sma_span=VWAP6H_SMA_SPAN, z_win=VWAP6H_Z_WIN, tp_r=VWAP6H_TP_R, key_prefix="vwap6h", now_ts=now_i)
            if w6_pre.get("vwap6h_raw_trigger"):
                bf7_6, oi1d_6 = self._fetch_binance_4h_w9_ctx(meta["legend_pair"], now_ts=now_i)
                w6_res = evaluate_vwap_htf_w9b(sym, cur_cs, hist_4h, bar_sec=VWAP6H_BAR_SEC, cnt_req=VWAP6H_MULT, sma_span=VWAP6H_SMA_SPAN, z_win=VWAP6H_Z_WIN, tp_r=VWAP6H_TP_R, key_prefix="vwap6h", btc_fcvd7d_pct=bf7_6, oi_c1d_pct=oi1d_6, now_ts=now_i)
            else:
                w6_res = w6_pre
            h4_tl, h1_tl, h1_cl = self._load_tl_htf_bars(sym, cur_cs, now_ts=now_i)
            h6_tl = self._get_tl6h_bars(sym, cur_cs, now_ts=now_i)
            e4_slp_t = ((float(h4_ema[-1]) / float(h4_ema[-7]) - 1.0) * 100.0) if (len(h4_ema) >= 7 and float(h4_ema[-7]) > 0.0) else None  # 6-bar (24h) slope parity with hf_01._ema_slope_pct
            tl4_pre = evaluate_tl4h_brk(sym, cur_cs, hist_4h, h4_bars_override=h6_tl if h6_tl else None, e4_slp_pct=e4_slp_t, now_ts=now_i)
            if tl4_pre.get("tl4h_raw_trigger"):
                _, oi1d_t = self._fetch_binance_4h_w9_ctx(meta["legend_pair"], now_ts=now_i)
                prem24_t: float | None = None
                if str(tl4_pre["tl4h_raw_trigger"].get("side") or "").lower() == "long":
                    prem_ctx_t = self._fetch_binance_30m_perp_prem(meta["legend_pair"], now_ts=now_i)
                    p_vals = [float(v[1]) for k, v in sorted(prem_ctx_t.items())[-48:] if len(v) >= 2]
                    if len(p_vals) >= 12:
                        prem24_t = sum(p_vals) / float(len(p_vals))
                tl4_res = evaluate_tl4h_brk(
                    sym, cur_cs, hist_4h, h4_bars_override=h6_tl if h6_tl else None,
                    oi_c1d_pct=oi1d_t, e4_slp_pct=e4_slp_t, prem24_bp=prem24_t, now_ts=now_i,
                )
            else:
                tl4_res = tl4_pre
        else:
            b4_res = {"brk4h_dist_pct": None, "brk4h_watch": None, "brk4h_confirmed": None}
            w9_res = {"vwap4h_dist_pct": None, "vwap4h_vz": None, "vwap4h_watch": None, "vwap4h_confirmed": None}
            w6_res = {"vwap6h_dist_pct": None, "vwap6h_vz": None, "vwap6h_watch": None, "vwap6h_confirmed": None}
            tl4_res = {"tl4h_dist_pct": None, "tl4h_watch": None, "tl4h_confirmed": None}
        if sym.upper() in NEST_SHADOW_SYMS:
            hist_n = self._load_sp_sma_hist(sym, meta["legend_pair"], now_ts=now_i)
            h4_tl_n, h1_tl_n, h1_cl_n = self._load_tl_htf_bars(sym, cur_cs, now_ts=now_i)
            nst_pre = evaluate_nest4h1h_brk(sym, cur_cs, hist_n, h4_bars_override=h4_tl_n if h4_tl_n else None, h1_bars_override=h1_tl_n if h1_tl_n else None, hist_1h_closes=h1_cl_n, now_ts=now_i)
            if nst_pre.get("nest_raw_trigger"):
                bf7_n, oi1d_n = self._fetch_binance_4h_w9_ctx(meta["legend_pair"], now_ts=now_i)
                nst_res = evaluate_nest4h1h_brk(sym, cur_cs, hist_n, h4_bars_override=h4_tl_n if h4_tl_n else None, h1_bars_override=h1_tl_n if h1_tl_n else None, hist_1h_closes=h1_cl_n, btc_fcvd7d_pct=bf7_n, oi_c1d_pct=oi1d_n, now_ts=now_i)
            else:
                nst_res = nst_pre
        else:
            nst_res = {"nest_dist_pct": None, "nest_watch": None, "nest_confirmed": None}
        ev["brk4h_dist_pct"] = b4_res["brk4h_dist_pct"]
        ev["brk4h_watch"] = b4_res["brk4h_watch"]
        ev["brk4h_confirmed"] = b4_res["brk4h_confirmed"]
        ev["vwap4h_dist_pct"] = w9_res["vwap4h_dist_pct"]
        ev["vwap4h_vz"] = w9_res["vwap4h_vz"]
        ev["vwap4h_watch"] = w9_res["vwap4h_watch"]
        ev["vwap4h_confirmed"] = w9_res["vwap4h_confirmed"]
        ev["vwap6h_dist_pct"] = w6_res["vwap6h_dist_pct"]
        ev["vwap6h_vz"] = w6_res["vwap6h_vz"]
        ev["vwap6h_watch"] = w6_res["vwap6h_watch"]
        ev["vwap6h_confirmed"] = w6_res["vwap6h_confirmed"]
        ev["tl4h_dist_pct"] = tl4_res["tl4h_dist_pct"]
        ev["tl4h_watch"] = tl4_res["tl4h_watch"]
        ev["tl4h_confirmed"] = tl4_res["tl4h_confirmed"]
        ev["nest_dist_pct"] = nst_res["nest_dist_pct"]
        ev["nest_watch"] = nst_res["nest_watch"]
        ev["nest_confirmed"] = nst_res["nest_confirmed"]
        if sym.upper() in BF_CRYPTO_32:
            fib_res = evaluate_fib_gp_short(sym, h4_candles, now_ts=now_i)
        else:
            fib_res = {"fib_gp_dist_pct": None, "fib_gp_watch": None, "fib_gp_confirmed": None}
        if sym.upper() in BF_COMM_7:
            bn_lq_h4 = self._fetch_binance_h4_liq(pair, now_ts=now_i)
            c7_res = evaluate_comm7_bn_liq(sym, h4_candles, bn_lq_h4, now_ts=now_i)
        else:
            c7_res = {"comm7_dist_pct": None, "comm7_watch": None, "comm7_confirmed": None}
        ev["fib_gp_dist_pct"] = fib_res["fib_gp_dist_pct"]
        ev["fib_gp_watch"] = fib_res["fib_gp_watch"]
        ev["fib_gp_confirmed"] = fib_res["fib_gp_confirmed"]
        ev["comm7_dist_pct"] = c7_res["comm7_dist_pct"]
        ev["comm7_watch"] = c7_res["comm7_watch"]
        ev["comm7_confirmed"] = c7_res["comm7_confirmed"]
        closed_h4_all = sorted(
            {int(b["time"]): b for b in h4_candles if (int(b["time"]) + 14400) <= now_i}.values(),
            key=lambda x: int(x["time"]),
        )
        if sym.upper() == "BTC" and len(closed_h4_all) >= 210:
            cl_b = [float(b["close"]) for b in closed_h4_all]
            e200_b = _ewm_series(cl_b, span=200)
            with self._lock:
                for k_b in range(max(209, len(closed_h4_all) - 24), len(closed_h4_all)):
                    bt_k = int(closed_h4_all[k_b]["time"])
                    r1_k = (cl_b[k_b] / cl_b[k_b - 1] - 1.0) if cl_b[k_b - 1] > 0.0 else None
                    self._btc_h4_by_ts[bt_k] = {
                        "bar_ts": bt_k,
                        "ret1": r1_k,
                        "below_ema200": bool(cl_b[k_b] < e200_b[k_b]),
                    }
                if len(self._btc_h4_by_ts) > 48:
                    for old_k in sorted(self._btc_h4_by_ts)[:-48]:
                        self._btc_h4_by_ts.pop(old_k, None)
                self._btc_h4_ctx = dict(self._btc_h4_by_ts[int(closed_h4_all[-1]["time"])])
        alt_bar_ts = int(closed_h4_all[-1]["time"]) if closed_h4_all else None
        with self._lock:
            bctx = dict(self._btc_h4_by_ts.get(alt_bar_ts) or {}) if alt_bar_ts is not None else {}
        if sym.upper() in BF_CRYPTO_32:
            pb_res = evaluate_pb_short(
                sym, h4_candles,
                btc_bar_ts=bctx.get("bar_ts"),
                btc_below_ema200=bctx.get("below_ema200"),
                now_ts=now_i,
            )
            lag_res = evaluate_btc_lag(
                sym, h4_candles,
                btc_bar_ts=bctx.get("bar_ts"),
                btc_ret1=bctx.get("ret1"),
                now_ts=now_i,
            )
            vex_pre = evaluate_volexp_short(sym, h4_candles, now_ts=now_i)
            if vex_pre.get("volexp_raw_trigger"):
                sig_bts = int(vex_pre["volexp_raw_trigger"]["confirm_bar_ts"])
                oi1_v = self._fetch_binance_4h_oi1(meta["legend_pair"], signal_bar_ts=sig_bts, now_ts=now_i)
                vex_res = evaluate_volexp_short(sym, h4_candles, oi_chg_1_pct=oi1_v, now_ts=now_i)
            else:
                vex_res = vex_pre
        else:
            pb_res = {"pb_short_dist_pct": None, "pb_short_confirmed": None}
            lag_res = {"btc_lag_dist_pct": None, "btc_lag_confirmed": None}
            vex_res = {"volexp_dist_pct": None, "volexp_confirmed": None}
        ev["pb_short_dist_pct"] = pb_res["pb_short_dist_pct"]
        ev["pb_short_confirmed"] = pb_res["pb_short_confirmed"]
        ev["btc_lag_dist_pct"] = lag_res["btc_lag_dist_pct"]
        ev["btc_lag_confirmed"] = lag_res["btc_lag_confirmed"]
        ev["volexp_dist_pct"] = vex_res["volexp_dist_pct"]
        ev["volexp_confirmed"] = vex_res["volexp_confirmed"]
        opoc_res = evaluate_ou_poc_short(
            sym, h4_candles,
            fund_bp=ev.get("fund_bp"), fund_age_s=ev.get("fund_age_s"),
            qvol24_usd=float(ev.get("qvol24_usd") or 0.0), now_ts=now_i,
        )
        ev["ou_poc_dist_pct"] = opoc_res["ou_poc_dist_pct"]
        ev["ou_poc_confirmed"] = opoc_res["ou_poc_confirmed"]
        if sym.upper() in BRK4H_SHADOW_SYMS and meta.get("legend_pair"):
            oit_pre = evaluate_oi_trap_short(
                sym, h4_candles, qvol24_usd=float(ev.get("qvol24_usd") or 0.0), now_ts=now_i,
            )
            if oit_pre.get("oi_trap_raw_trigger"):
                _, oi1d_oit = self._fetch_binance_4h_w9_ctx(meta["legend_pair"], now_ts=now_i)
                oit_res = evaluate_oi_trap_short(
                    sym, h4_candles, oi_c1d_pct=oi1d_oit,
                    qvol24_usd=float(ev.get("qvol24_usd") or 0.0), now_ts=now_i,
                )
            else:
                oit_res = oit_pre
        else:
            oit_res = {"oi_trap_dist_pct": None, "oi_trap_raw_trigger": None, "oi_trap_confirmed": None}
        ev["oi_trap_dist_pct"] = oit_res["oi_trap_dist_pct"]
        ev["oi_trap_confirmed"] = oit_res["oi_trap_confirmed"]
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
            opened_bar_ts=int(ev.get("last_bar_ts") or confirm_ts),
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
            opened_bar_ts=int(ev.get("last_bar_ts") or (int(confirm_ts) // 1800) * 1800),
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
            opened_bar_ts=int(ev.get("last_bar_ts") or (bar_ts + 12600)),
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
            opened_bar_ts=int(ev.get("last_bar_ts") or (int(confirm_ts) // 1800) * 1800),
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

    def _core_anti_squeeze_veto(
        self,
        venue: str,
        sym: str,
        side: str,
        ev: dict[str, Any],
        *,
        min_qvol24: float = 0.0,
    ) -> str | None:
        """Cross-lane same-symbol dedup + global MAX_DIR=10 + L2-L6 24h qvol floor."""
        if min_qvol24 > 0.0:
            qv24 = float(ev.get("qvol24_usd") or 0.0)
            if qv24 < min_qvol24:
                return f"qvol24 ${qv24/1e6:.1f}M < ${min_qvol24/1e6:.0f}M floor"
        other_v = self.store.has_open_core_sym(sym, exclude_venue=venue)
        if other_v:
            return f"cross-lane dedup ({sym} already OPEN on {other_v})"
        n_dir = self.store.count_open_core_side(side, for_venue=venue)
        if n_dir >= PORTFOLIO_MAX_DIR:
            return f"global MAX_DIR {side.upper()} cap ({n_dir}/{PORTFOLIO_MAX_DIR})"
        return None

    @staticmethod
    def _is_hard_core_veto(veto_r: str | None) -> bool:
        """True when veto is liquidity/dedup (blocks DRY & LIVE); False for DRY MAX_DIR cap."""
        return bool(veto_r and (veto_r.startswith("qvol24") or veto_r.startswith("cross-lane dedup")))

    def _confirm_climax_bear_delta(self, sym: str, known_at: int) -> tuple[bool, float | None, float | None]:
        """Check backtest-parity CLIMAX (vol_rel >= 1.50 vs 24h mean 30m qvol) + Bear Futures Taker Delta (fd_ratio < 0) at closed confirmation 30m bar."""
        vol_rel: float | None = None
        fd_ratio: float | None = None
        with self._lock:
            cs = list((self._caches.get(sym) or {}).get("candles") or [])
            meta = self._meta_by_sym.get(sym) or {}
            breaker_active = int(time.time()) < self._fapi_5m_breaker_until
        idx: int | None = None
        for k in range(len(cs) - 1, -1, -1):
            if int(cs[k].get("time") or 0) + 1800 <= int(known_at):
                idx = k
                break
        if idx is None or idx < 16:
            return False, None, None
        qv_c = float(cs[idx].get("qvol") or 0.0)
        hist = [float(c.get("qvol") or 0.0) for c in cs[max(0, idx - 47):idx + 1] if float(c.get("qvol") or 0.0) > 0.0]
        if qv_c <= 0.0 or len(hist) < 16:
            return False, None, None
        mean_qv = sum(hist) / float(len(hist))
        if mean_qv <= 0.0:
            return False, None, None
        vol_rel = qv_c / mean_qv
        if vol_rel < RAY1D_CLIMAX_VOL_REL:
            return False, round(vol_rel, 2), None
        # Check inline fut_delta if present (backtest/warm), else query exact closed 30m Binance kline (weight=1)
        if cs[idx].get("fut_delta_usd") is not None:
            fd_ratio = float(cs[idx]["fut_delta_usd"]) / qv_c
            return (fd_ratio < 0.0), round(vol_rel, 2), round(fd_ratio, 4)
        bar_30m_ts = int(cs[idx].get("time") or 0)
        lp = str(meta.get("legend_pair") or "").upper().strip()
        if lp and bar_30m_ts > 0 and not breaker_active:
            try:
                url = f"https://fapi.binance.com/fapi/v1/klines?symbol={lp}&interval=30m&startTime={bar_30m_ts * 1000}&limit=1"
                req = urllib.request.Request(url, headers={"User-Agent": "cg3058/1.0"})
                with urllib.request.urlopen(req, timeout=4.0) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
                if isinstance(raw, list) and raw and len(raw[0]) >= 11:
                    qv_b = float(raw[0][7] or 0.0)
                    tbqv = float(raw[0][10] or 0.0)
                    if qv_b > 0.0:
                        fd_ratio = (2.0 * tbqv - qv_b) / qv_b
                        return (fd_ratio < 0.0), round(vol_rel, 2), round(fd_ratio, 4)
            except Exception:
                pass
        return False, round(vol_rel, 2), None

    def _quantdesk_gk_invvol_mult(self, sym: str, known_at: int) -> tuple[float, float | None]:
        """Causal Garman-Klass capped inverse-vol multiplier [0.55, 1.35] across D60 closed 4H bars."""
        sym_u = str(sym or "").upper()
        bars_by_sym: dict[str, list[tuple[float, float, float, float]]] = {}
        with self._lock:
            for s in RAY1D_D60_SYMS:
                c = self._caches.get(s) or {}
                h4 = c.get("h4_candles") or []
                closed = [b for b in h4 if (int(b.get("time") or 0) + 14400) <= int(known_at)][-42:]
                if len(closed) < 18:
                    continue
                seq = [
                    (float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"]))
                    for b in closed
                    if float(b.get("open") or 0.0) > 0.0
                    and float(b.get("high") or 0.0) > 0.0
                    and float(b.get("low") or 0.0) > 0.0
                    and float(b.get("close") or 0.0) > 0.0
                ]
                if len(seq) >= 18:
                    bars_by_sym[s] = seq
        gks: dict[str, float] = {}
        for s, seq in bars_by_sym.items():
            try:
                if _qvol is not None:
                    gv = float(_qvol.garman_klass_vol(
                        [x[0] for x in seq],
                        [x[1] for x in seq],
                        [x[2] for x in seq],
                        [x[3] for x in seq],
                        periods=2190,
                    ))
                else:
                    gv = _garman_klass_vol_fallback(
                        [x[0] for x in seq],
                        [x[1] for x in seq],
                        [x[2] for x in seq],
                        [x[3] for x in seq],
                        periods=2190,
                    )
                if math.isfinite(gv) and gv > 1e-6:
                    gks[s] = gv
            except Exception:
                continue
        sym_gk = gks.get(sym_u)
        if sym_gk is None or len(gks) < 12:
            return 1.0, (round(sym_gk, 4) if sym_gk is not None else None)
        vals = sorted(gks.values())
        mid = len(vals) // 2
        med_gk = vals[mid] if (len(vals) % 2 == 1) else 0.5 * (vals[mid - 1] + vals[mid])
        mult = max(0.55, min(1.35, med_gk / sym_gk))
        return round(mult, 4), round(sym_gk, 4)

    def dispatch_ray1d_basket(self, signals: list[dict[str, Any]]) -> list[str]:
        """Dispatch upgraded `F6_SYNC2` 1D-Ray Resistance BEAR signals (`D60`, causal `known_at SYNC >= 2`, `1.25x CLIMAX+BEAR_DELTA`) -> DRY + Delta."""
        if not signals:
            return []
        prio = {"REJ_15M_BOS": 0, "REJ_30M_SW3": 0, "REC_30M_BRK": 1}
        ordered = sorted(
            signals,
            key=lambda s: (int(s.get("confirm_bar_ts") or 0), prio.get(str(s.get("leg") or ""), 9), str(s.get("sym") or "")),
        )
        valid_batch: list[tuple[dict[str, Any], dict[str, Any], int, int, int, str, float, float, float, float]] = []
        now_i = int(time.time())
        for sig in ordered:
            sym = str(sig.get("sym") or "").upper()
            leg = str(sig.get("leg") or "REJ_15M_BOS")
            side = str(sig.get("side") or "short").lower()
            regime = str(sig.get("regime") or "").upper()
            if side != "short" or regime != "BEAR":
                continue
            meta = self._meta_by_sym.get(sym)
            if not meta or sym not in RAY1D_D60_SYMS:
                if meta and sym not in ("XAU", "XAG"):
                    self.store.log("RAY1D_UNIVERSE_SKIP", f"{sym}: skipped {leg} (outside D60 allowlist)", sym=sym)
                continue
            confirm_ts = int(sig.get("confirm_bar_ts") or 0)
            bar_sec = 900 if leg == "REJ_15M_BOS" else 1800
            known_at = confirm_ts + bar_sec
            if confirm_ts <= 0 or known_at > (now_i + 5):
                self.store.log("RAY1D_UNFINISHED_SKIP", f"{sym}: rejected unfinished {leg} (known_at={known_at} > now={now_i})", level="WARN", sym=sym)
                continue
            btc_tel = self._sym_regime_telemetry("BTC", confirm_ts, bar_sec=bar_sec)
            eth_tel = self._sym_regime_telemetry("ETH", confirm_ts, bar_sec=bar_sec)
            btc_de = btc_tel.get("btc_de233")
            eth_de = eth_tel.get("btc_de233")
            if btc_de is None or float(btc_de) >= 0.0:
                self.store.log("RAY1D_BTC_BULL_SKIP", f"{sym}: skipped {leg} (BTC vs 4H EMA233={btc_de})", sym=sym)
                continue
            if eth_de is None or float(eth_de) >= 0.0:
                self.store.log("RAY1D_ETH_BULL_SKIP", f"{sym}: skipped {leg} (ETH vs 4H EMA233={eth_de})", sym=sym)
                continue
            entry_px = float(sig.get("entry_px") or 0.0)
            sl_px = float(sig.get("sl_px") or 0.0)
            tp_px = float(sig.get("tp_px") or 0.0)
            atr_v = float(sig.get("atr") or 0.0)
            if entry_px <= 0.0 or sl_px <= entry_px or tp_px <= 0.0:
                continue
            sl_pct = (sl_px - entry_px) / entry_px
            if sl_pct < RAY1D_MIN_SL_PCT:
                self.store.log("RAY1D_SL_FLOOR_SKIP", f"{sym}: skipped {leg} (sl_pct={sl_pct*100:.2f}% < 1.0%)", sym=sym)
                continue
            sig_key = f"RAY1D:{leg}:{sym}:short:{confirm_ts}"
            cfm_rec = {
                "side": "short",
                "confirm_bar_ts": confirm_ts,
                "spike_bar_ts": int(sig.get("sweep_bar_ts") or confirm_ts),
                "entry_px": entry_px,
                "sl_px": sl_px,
                "tp_px": tp_px,
                "tp_r": RAY1D_TP_R,
                "atr": atr_v,
                "short_z": float(sig.get("z_val") or 0.0),
                "long_z": 0.0,
                "short_modz": 0.0,
                "vol_z": 0.0,
                "ema233_4h": sig.get("ema233_4h"),
                "signal_key": sig_key,
                "sym": sym,
                "venue_plan": "RAY1D_DRY",
                "status": "RAY1D_CONFIRMED",
            }
            if not self.store.record_signal_if_new(cfm_rec):
                continue
            valid_batch.append((sig, meta, confirm_ts, bar_sec, known_at, sig_key, entry_px, sl_px, tp_px, atr_v))

        # Sort causally by exact close timestamp `known_at` so early 15m confirmations never see future 30m bars
        valid_batch.sort(key=lambda x: (int(x[4]), prio.get(str(x[0].get("leg") or ""), 9), str(x[0].get("sym") or "")))
        dispatched: list[str] = []
        for sig, meta, confirm_ts, bar_sec, known_at, sig_key, entry_px, sl_px, tp_px, atr_v in valid_batch:
            sym = str(sig.get("sym") or "").upper()
            leg = str(sig.get("leg") or "REJ_15M_BOS")
            hist_others = self.store.recent_ray1d_signal_syms(known_at - RAY1D_SYNC_WIN_SEC, known_at)
            batch_others = {str(x[0].get("sym") or "").upper() for x in valid_batch if int(x[4]) <= known_at}
            other_sync = (hist_others | batch_others) - {sym}
            if len(other_sync) < RAY1D_SYNC_MIN_OTHERS:
                self.store.log("RAY1D_SYNC_WAIT", f"{sym}: skipped {leg} (sync={len(other_sync)}/{RAY1D_SYNC_MIN_OTHERS} others in 4h @ known_at)", sym=sym)
                continue

            climax_bd, vol_rel, fd_ratio = self._confirm_climax_bear_delta(sym, known_at)
            gk_mult, gk_vol = self._quantdesk_gk_invvol_mult(sym, known_at)
            climax_mult = RAY1D_CLIMAX_MULT if climax_bd else 1.0
            size_mult = round(climax_mult * gk_mult, 4)
            tag_str = (
                f"{leg},BEAR,CHAND25_5R,SYNC{len(other_sync)}"
                + (",CLIMAX125" if climax_bd else "")
                + (f",GK{gk_mult:.2f}" if abs(gk_mult - 1.0) >= 0.01 else "")
            )

            last_loss = self.store.last_closed_loss_ts(sym, "RAY1D_DRY")
            last_loss_d = self.store.last_closed_loss_ts(sym, "DELTA")
            if last_loss_d is not None and (last_loss is None or last_loss_d > last_loss):
                last_loss = last_loss_d
            if last_loss is not None and (now_i - last_loss) < RAY1D_LOSS_COOLDOWN_SEC:
                self.store.log("RAY1D_COOLDOWN", f"{sym}: skipped {leg} (4h cooldown)", sym=sym)
                continue
            if self.store.has_open_trade_for_sym(sym, venue="RAY1D_DRY"):
                self.store.log("RAY1D_SKIP", f"{sym}: RAY1D_DRY already open", sym=sym)
            elif (open_r := self.store.count_open_ray1d()) < RAY1D_MAX_CONC:
                self.store.open_trade(
                    signal_key=sig_key, sym=sym, side="short", venue="RAY1D_DRY", mode="DRY",
                    entry_px=entry_px, sl_px=sl_px, tp_px=tp_px,
                    risk_usd=round(RAY1D_RISK_USD * size_mult, 2),
                    bos_tf=("15m" if leg == "REJ_15M_BOS" else "30m"),
                    size_mult=size_mult,
                    filter_tags=tag_str,
                    opened_bar_ts=(int(confirm_ts) // 1800) * 1800,
                )
                self.store.log(
                    "RAY1D_DRY_OPEN",
                    f"{sym} SHORT [{leg} SYNC={len(other_sync)} mult={size_mult:.2f}x gk={gk_mult:.2f} gkVol={gk_vol}] @{entry_px:.5g} SL={sl_px:.5g} TP={tp_px:.5g} (Z={float(sig.get('z_val') or 0):.2f} vRel={vol_rel} fd={fd_ratio})",
                    sym=sym,
                )

            age_sec = now_i - known_at
            if age_sec < -5 or age_sec > 2400:
                self.store.log("RAY1D_LIVE_STALE", f"{sym}: skipped live Delta ({age_sec}s past close)", level="WARN", sym=sym)
                continue
            if not (bool(self.store.get_kv("ray_day_exec_enabled", False)) and bool(self.store.get_kv("delta_exec_enabled", False))):
                continue
            delta_sym = meta.get("delta_sym")
            if not delta_sym:
                continue
            with self._lock:
                eq_hint = float(self._trail_status.get("delta_eq_usd") or 0.0)
                unm_cnt = len(self._trail_status.get("delta_unmanaged") or ())
            eff_ray_cap = RAY1D_LIVE_DELTA_SMALL_WALLET_CAP if ((0.0 < eq_hint < 60.0) or unm_cnt >= 2) else RAY1D_LIVE_DELTA_MAX_CONC
            open_d_ray = sum(
                1 for r in self.store.get_open_live_trades(venue="DELTA")
                if "RAY1D:" in str(r.get("signal_key") or "") and self._is_delta_trade_at_risk(r)
            )
            if open_d_ray >= eff_ray_cap:
                self.store.log("RAY1D_DELTA_CAP", f"{sym}: skipped live Delta ({open_d_ray}/{eff_ray_cap})", level="WARN", sym=sym)
                continue
            cfm_live = {
                "side": "short",
                "confirmClose": entry_px,
                "entry_px": entry_px,
                "sl_px": sl_px,
                "tp_px": tp_px,
                "tp_r": RAY1D_TP_R,
                "atr": atr_v,
                "confirm_bar_ts": confirm_ts,
                "confirm_tf": ("15m" if leg == "REJ_15M_BOS" else "30m"),
                "bos_tf": ("15m" if leg == "REJ_15M_BOS" else "30m"),
                "bos_bars": int(sig.get("age_bars") or 0),
                "size_mult": size_mult,
                "filter_tags": f"RAY1D,{tag_str}",
            }
            self._dispatch_delta(sig_key, sym, str(delta_sym), cfm_live)
            dispatched.append(sig_key)
        return dispatched

    def dispatch_bos5m_basket(self, signals: list[dict[str, Any]]) -> list[str]:
        """Dispatch `EDGE_PASS` (`SHORT | 4H BEAR`) 30m Ray Reject -> 5M BOS signals to live Delta (`D60`, `SL>=1%`, `STEP4R/8R`)."""
        if not signals:
            return []
        ordered = sorted(
            signals,
            key=lambda s: (int(s.get("confirm_bar_ts") or 0), str(s.get("sym") or "")),
        )
        now_i = int(time.time())
        dispatched: list[str] = []
        for sig in ordered:
            sym = str(sig.get("sym") or "").upper()
            side = str(sig.get("side") or "").lower()
            regime = str(sig.get("regime") or "").upper()
            edge_gate = str(sig.get("edge_gate") or "").upper()
            if side != "short" or regime != "BEAR" or edge_gate != "EDGE_PASS":
                continue
            meta = self._meta_by_sym.get(sym)
            if not meta or sym not in RAY1D_D60_SYMS:
                if meta and sym not in ("XAU", "XAG"):
                    self.store.log("BOS5M_UNIVERSE_SKIP", f"{sym}: skipped BOS5M (outside D60 allowlist)", sym=sym)
                continue
            confirm_ts = int(sig.get("confirm_bar_ts") or 0)
            known_at = confirm_ts + 300
            if confirm_ts <= 0 or known_at > (now_i + 5):
                self.store.log("BOS5M_UNFINISHED_SKIP", f"{sym}: rejected unfinished 5m BOS (known_at={known_at} > now={now_i})", level="WARN", sym=sym)
                continue
            entry_px = float(sig.get("entry_px") or 0.0)
            sl_px = float(sig.get("sl_px") or 0.0)
            tp_px = float(sig.get("tp_px") or 0.0)
            atr_v = float(sig.get("atr") or 0.0)
            if entry_px <= 0.0 or sl_px <= entry_px or tp_px <= 0.0:
                continue
            sl_pct = (sl_px - entry_px) / entry_px
            if sl_pct < BOS5M_MIN_SL_PCT:
                self.store.log("BOS5M_SL_FLOOR_SKIP", f"{sym}: skipped 5M BOS (sl_pct={sl_pct*100:.2f}% < 1.0%)", sym=sym)
                continue
            sig_key = f"BOS5M:{sym}:short:{confirm_ts}"
            cfm_rec = {
                "side": "short",
                "confirm_bar_ts": confirm_ts,
                "spike_bar_ts": int(sig.get("sweep_bar_ts") or confirm_ts),
                "entry_px": entry_px,
                "sl_px": sl_px,
                "tp_px": tp_px,
                "tp_r": BOS5M_TP_R,
                "atr": atr_v,
                "short_z": float(sig.get("z_val") or 0.0),
                "long_z": 0.0,
                "short_modz": 0.0,
                "vol_z": 0.0,
                "ema233_4h": sig.get("ema233_4h"),
                "signal_key": sig_key,
                "sym": sym,
                "venue_plan": "BOS5M_DELTA",
                "status": "BOS5M_CONFIRMED",
            }
            if not self.store.record_signal_if_new(cfm_rec):
                continue
            age_sec = now_i - known_at
            if age_sec < -5 or age_sec > BOS5M_FRESH_MAX_SEC:
                self.store.log("BOS5M_LIVE_STALE", f"{sym}: skipped live Delta ({age_sec}s past 5m close)", level="WARN", sym=sym)
                continue
            if not (bool(self.store.get_kv("bos5m_exec_enabled", False)) and bool(self.store.get_kv("delta_exec_enabled", False))):
                continue
            delta_sym = meta.get("delta_sym")
            if not delta_sym:
                continue
            last_loss_d = self.store.last_closed_loss_ts(sym, "DELTA")
            if last_loss_d is not None and (now_i - last_loss_d) < BOS5M_LOSS_COOLDOWN_SEC:
                self.store.log("BOS5M_COOLDOWN", f"{sym}: skipped live Delta (4h cooldown)", sym=sym)
                continue
            with self._lock:
                eq_hint = float(self._trail_status.get("delta_eq_usd") or 0.0)
                unm_cnt = len(self._trail_status.get("delta_unmanaged") or ())
            eff_cap = BOS5M_LIVE_DELTA_SMALL_WALLET_CAP if ((0.0 < eq_hint < 60.0) or unm_cnt >= 2) else BOS5M_LIVE_DELTA_MAX_CONC
            open_b5 = sum(
                1 for r in self.store.get_open_live_trades(venue="DELTA")
                if "BOS5M:" in str(r.get("signal_key") or "") and self._is_delta_trade_at_risk(r)
            )
            if open_b5 >= eff_cap:
                self.store.log("BOS5M_DELTA_CAP", f"{sym}: skipped live Delta ({open_b5}/{eff_cap})", level="WARN", sym=sym)
                continue
            cfm_live = {
                "side": "short",
                "confirmClose": entry_px,
                "entry_px": entry_px,
                "sl_px": sl_px,
                "tp_px": tp_px,
                "tp_r": BOS5M_TP_R,
                "atr": atr_v,
                "confirm_bar_ts": confirm_ts,
                "confirm_tf": "5m",
                "bos_tf": "5m",
                "bos_bars": 1,
                "size_mult": 1.0,
                "filter_tags": f"BOS5M,S_BEAR,STEP4R_8R,Z{float(sig.get('z_val') or 0.0):.2f}",
            }
            self._dispatch_delta(sig_key, sym, str(delta_sym), cfm_live)
            dispatched.append(sig_key)
        return dispatched

    def dispatch_orb1230_basket(self, signals: list[dict[str, Any]]) -> list[str]:
        """Dispatch upgraded `12:30`-type Liq-Ray ORB BOS (Short-in-Bear + SL>=1% + CHAND 2.5x/8R) strictly to `ORB1230_DRY`."""
        if not signals:
            return []
        dispatched: list[str] = []
        for sig in sorted(signals, key=lambda s: (int(s.get("confirm_bar_ts") or 0), str(s.get("sym") or ""))):
            sym = str(sig.get("sym") or "").upper()
            side = str(sig.get("side") or "").lower()
            regime = str(sig.get("regime") or "").upper()
            edge_tag = str(sig.get("edge_tag") or "WATCH_SHADOW_NEG")
            confirm_ts = int(sig.get("confirm_bar_ts") or 0)
            entry_px = float(sig.get("entry_px") or 0.0)
            sl_px = float(sig.get("sl_px") or 0.0)
            tp_px = float(sig.get("tp_px") or 0.0)
            if side not in ("long", "short") or confirm_ts <= 0 or entry_px <= 0.0 or tp_px <= 0.0:
                continue
            sl_pct = abs(entry_px - sl_px) / entry_px
            qualifies = (side == "short" and regime == "BEAR" and sl_pct >= ORB1230_MIN_SL_PCT and edge_tag == "POS_SHADOW")
            sig_key = f"ORB1230:{sym}:{side}:{confirm_ts}"
            cfm_rec = {
                "side": side,
                "confirm_bar_ts": confirm_ts,
                "spike_bar_ts": int(sig.get("sweep_bar_ts") or confirm_ts),
                "entry_px": entry_px,
                "sl_px": sl_px,
                "tp_px": tp_px,
                "tp_r": float(sig.get("tp_r") or ORB1230_TP_R),
                "atr": float(sig.get("atr") or 0.0),
                "short_z": float(sig.get("z_val") or 0.0) if side == "short" else 0.0,
                "long_z": float(sig.get("z_val") or 0.0) if side == "long" else 0.0,
                "short_modz": 0.0,
                "vol_z": 0.0,
                "ema233_4h": sig.get("ema233_4h"),
                "signal_key": sig_key,
                "sym": sym,
                "venue_plan": "ORB1230_DRY" if qualifies else "ORB1230_WATCH_ONLY",
                "status": "ORB1230_SHADOW" if qualifies else f"ORB1230_{edge_tag}",
            }
            if not self.store.record_signal_if_new(cfm_rec):
                continue
            if not qualifies:
                self.store.log(
                    "ORB1230_WATCH_ONLY_SKIP",
                    f"{sym} {side.upper()} [{regime}] SL={sl_pct*100:.2f}% ({edge_tag}): watch-only (requires Short-in-Bear & SL>=1.0%)",
                    sym=sym,
                )
                continue
            if self.store.has_open_trade_for_sym(sym, venue="ORB1230_DRY"):
                continue
            if self.store.count_open_orb1230() < ORB1230_MAX_CONC:
                self.store.open_trade(
                    signal_key=sig_key, sym=sym, side=side, venue="ORB1230_DRY", mode="DRY",
                    entry_px=entry_px, sl_px=sl_px, tp_px=tp_px,
                    risk_usd=ORB1230_RISK_USD, bos_tf="30m",
                    filter_tags=f"ORB1230,{edge_tag},{sig.get('liq_dir', '')},{sig.get('touched_kind', '')}",
                    opened_bar_ts=(int(confirm_ts) // 1800) * 1800,
                )
                dispatched.append(sig_key)
        return dispatched

    def _maybe_dispatch_sp_ema1597(self, ev: dict[str, Any], meta: dict[str, Any]) -> None:
        """Dispatch SP_SMA2200_30M_BOS_OI (21 validated BF32 crypto assets): DRY shadow + gated LIVE Delta/MT5."""
        cfm = ev.get("sp_confirmed")
        if not cfm or cfm.get("bars_ago_from_now", 99) != 0:
            return
        sym = meta["sym"]
        if str(sym).upper() not in SP_EMA1597_SYMS_19:
            return
        side = str(cfm.get("side") or "").lower()
        confirm_ts = int(cfm["confirm_bar_ts"])
        spike_ts = int(cfm.get("spike_bar_ts") or confirm_ts)
        sp_key_dedup = (sym.upper(), side, spike_ts)
        with self._lock:
            if sp_key_dedup in self._confirmed_sp_spikes:
                return
        sp_sig_key = f"SP_EMA1597:{sym}:{side}:{confirm_ts}"
        is_new = self.store.record_signal_if_new({
            **cfm, "signal_key": sp_sig_key, "sym": sym, "venue_plan": "SP_EMA1597_DRY", "status": "SP_EMA1597_SHADOW",
        })
        if not is_new:
            return
        with self._lock:
            self._confirmed_sp_spikes.add(sp_key_dedup)
            if len(self._confirmed_sp_spikes) > 2000:
                self._confirmed_sp_spikes = set(sorted(self._confirmed_sp_spikes, key=lambda x: x[2])[-1500:])
        # 0. Global fail-closed macro liquidation imbalance veto (blocks BOTH Paper & Live!)
        if side == "short" and (mkt_liq := self._market_liq_regime(confirm_ts=confirm_ts, bar_sec=1800)).get("imb_24h") is not None and float(mkt_liq["imb_24h"]) > MKT_IMB_24H_SHORT_VETO:
            self.store.log("SP_EMA1597_MKT_VETO", f"{sym} SHORT vetoed: mkt_imb_24h={float(mkt_liq['imb_24h']):+.3f} > +{MKT_IMB_24H_SHORT_VETO:.2f} (L1_live_4h_mkt030 parity)", level="WARN", sym=sym)
            return
        # 1. Always track C8 DRY shadow parity lane
        paper_veto_r: str | None = None
        if self.store.has_open_trade_for_sym(sym, venue="SP_EMA1597_DRY"):
            self.store.log("SP_EMA1597_SKIP", f"{sym}: SP_EMA1597_DRY already open", sym=sym)
        elif (twin := self._has_open_factor_twin(sym, "SP_EMA1597_DRY")):
            self.store.log("SP_EMA1597_TWIN_SKIP", f"{sym}: blocked by open factor-twin {twin} on SP_EMA1597_DRY", level="WARN", sym=sym)
        elif (open_sp := self.store.count_open_sp_ema1597()) >= SP_EMA1597_MAX_CONC:
            self.store.log("SP_EMA1597_CAP", f"{sym}: skipped SP_EMA1597 shadow (cap {open_sp}/{SP_EMA1597_MAX_CONC})", level="WARN", sym=sym)
        elif (veto_r := self._core_anti_squeeze_veto("SP_EMA1597_DRY", sym, side, ev, min_qvol24=0.0)):
            paper_veto_r = veto_r
            self.store.log("SP_EMA1597_VETO", f"{sym}: {veto_r}", level="WARN", sym=sym)
        else:
            ok_a, alloc_usd, tot_mult, veto_5k = self.store.admit_and_open_paper_trade(
                signal_key=sp_sig_key, venue="SP_EMA1597_DRY", sym=sym, side=side,
                entry_px=float(cfm["entry_px"]), sl_px=float(cfm["sl_px"]), tp_px=float(cfm["tp_px"]),
                bos_tf="30m",
                opened_bar_ts=int(ev.get("last_bar_ts") or confirm_ts),
            )
            if veto_5k:
                self.store.log("CORE9_5K_VETO", f"{sym} [1·30m]: {veto_5k}", level="WARN", sym=sym)
            elif ok_a:
                self.store.log(
                    "SP_EMA1597_DRY_OPEN",
                    f"{sym} {side.upper()} [{SP_EMA1597_MODEL}] [30M BOS] @{cfm['entry_px']:.5g} SL={cfm['sl_px']:.5g} TP={cfm['tp_px']:.5g} (${alloc_usd:.2f} [{tot_mult:.2f}x] DRY)",
                    sym=sym,
                )
        # 2. Live execution routing (requires sp_ema1597_exec_enabled AND venue exec flag! Long quarantined DRY-only after stressed OOS -9.27R)
        if not bool(self.store.get_kv("sp_ema1597_exec_enabled", False)):
            return
        if side != "short":
            self.store.log("SP_EMA1597_LONG_DRY_ONLY", f"{sym}: LONG kept DRY-only (stressed OOS -9.27R)", sym=sym)
            return
        if paper_veto_r and paper_veto_r.startswith("qvol24"):
            return
        if paper_veto_r:
            self.store.log("SP_EMA1597_LIVE_DECOUPLE", f"{sym}: paper veto ({paper_veto_r}) ignored by independent Live venue budget", sym=sym)
        cfm_live = {
            **cfm,
            "atr": _resolve_cfm_atr(cfm),
            "bos_tf": "30m",
            "bos_bars": max(0, (confirm_ts - spike_ts) // 1800),
            "tp_r": float(cfm.get("tp_r") or SP_EMA1597_TP_R),
            "size_mult": float(DELTA_IV_LANE_MULTS.get("SP_EMA1597", 1.0)),
            "filter_tags": "SMA2200,PURE_OI,CHAND325_TP8,IV075",
        }
        delta_sym = meta.get("delta_sym")
        if delta_sym and bool(self.store.get_kv("delta_exec_enabled", False)):
            open_d_sp = sum(
                1 for r in self.store.get_open_live_trades(venue="DELTA")
                if "SP_EMA1597:" in str(r.get("signal_key") or "") and self._is_delta_trade_at_risk(r)
            )
            if open_d_sp >= SP_LIVE_DELTA_MAX_CONC:
                self.store.log("SP_DELTA_CAP", f"{sym}: skipped live Delta ({open_d_sp}/{SP_LIVE_DELTA_MAX_CONC})", level="WARN", sym=sym)
            else:
                self._dispatch_delta(sp_sig_key, sym, str(delta_sym), cfm_live)
        mt5_sym = meta.get("mt5_sym")
        if mt5_sym and str(sym).upper() in SP_LIVE_MT5_SYMS and bool(self.store.get_kv("mt5_exec_enabled", False)):
            self._dispatch_mt5_gui(sp_sig_key, sym, str(mt5_sym), cfm_live)

    def _maybe_dispatch_brk4h(self, ev: dict[str, Any], meta: dict[str, Any]) -> None:
        """Dispatch BRK4H_S275_4H_MULTIWATCH (ALL33): DRY shadow always + gated LIVE Delta/MT5 (default OFF)."""
        cfm = ev.get("brk4h_confirmed")
        if not cfm or cfm.get("bars_ago_from_now", 99) != 0:
            return
        sym = meta["sym"]
        if str(sym).upper() not in BRK4H_SHADOW_SYMS:
            return
        side = str(cfm.get("side") or "").lower()
        confirm_ts = int(cfm["confirm_bar_ts"])
        spike_ts = int(cfm.get("spike_bar_ts") or confirm_ts)
        dedup_k = (sym.upper(), side, spike_ts)
        with self._lock:
            if dedup_k in self._confirmed_brk4h_spikes:
                return
        sig_key = f"BRK4H:{sym}:{side}:{confirm_ts}"
        is_new = self.store.record_signal_if_new({
            **cfm, "signal_key": sig_key, "sym": sym, "venue_plan": "BRK4H_DRY", "status": "BRK4H_SHADOW",
        })
        if not is_new:
            return
        with self._lock:
            self._confirmed_brk4h_spikes.add(dedup_k)
            if len(self._confirmed_brk4h_spikes) > 2000:
                self._confirmed_brk4h_spikes = set(sorted(self._confirmed_brk4h_spikes, key=lambda x: x[2])[-1500:])
        # 1. Always track DRY shadow lane (Sym LOSS 12h cooldown, max 1 open per asset, C8 global cap, FIXED_2R)
        now_cd = int(time.time())
        last_loss_ts = self.store.last_closed_loss_ts(sym, "BRK4H_DRY")
        in_cooldown = (last_loss_ts is not None and (now_cd - last_loss_ts) < BRK4H_LOSS_COOLDOWN_SEC)
        if in_cooldown:
            rem_h = max(0.0, (BRK4H_LOSS_COOLDOWN_SEC - (now_cd - int(last_loss_ts or 0))) / 3600.0)
            self.store.log("BRK4H_COOLDOWN", f"{sym}: skipped 4H S275 (Sym LOSS 12h cooldown, {rem_h:.1f}h left)", sym=sym)
            return
        if self.store.has_open_trade_for_sym(sym, venue="BRK4H_DRY"):
            self.store.log("BRK4H_SKIP", f"{sym}: BRK4H_DRY already open", sym=sym)
        elif (open_b := self.store.count_open_brk4h()) >= BRK4H_MAX_CONC:
            self.store.log("BRK4H_CAP", f"{sym}: skipped 4H S275 shadow (cap {open_b}/{BRK4H_MAX_CONC})", level="WARN", sym=sym)
        elif float(ev.get("qvol24_usd") or 0.0) < CORE_LANE_MIN_QVOL24_USD:
            self.store.log("BRK4H_VETO", f"{sym}: qvol24 below $15M floor [DEMOTED]", level="WARN", sym=sym)
            return
        else:
            self.store.open_trade(
                signal_key=sig_key, sym=sym, side=side, venue="BRK4H_DRY", mode="DRY",
                entry_px=float(cfm["entry_px"]), sl_px=float(cfm["sl_px"]), tp_px=float(cfm["tp_px"]),
                risk_usd=BRK4H_RISK_USD, bos_tf="4h",
                opened_bar_ts=int(ev.get("last_bar_ts") or (confirm_ts + 12600)),
            )
            self.store.log(
                "BRK4H_DRY_OPEN",
                f"{sym} {side.upper()} [{BRK4H_MODEL} DEMOTED-WATCH] @{cfm['entry_px']:.5g} SL={cfm['sl_px']:.5g} TP={cfm['tp_px']:.5g} (${BRK4H_RISK_USD:.2f} watch-only)",
                sym=sym,
            )
        # 2. Live execution routing (requires brk4h_exec_enabled=True AND venue exec flag=True; default OFF!)
        if not bool(self.store.get_kv("brk4h_exec_enabled", False)):
            return
        cfm_live = {
            **cfm,
            "atr": _resolve_cfm_atr(cfm),
            "bos_tf": "4h",
            "bos_bars": int(cfm.get("age_bars") or 0),
            "tp_r": float(cfm.get("tp_r") or BRK4H_TP_R),
            "size_mult": 1.0,
            "filter_tags": "4H_S275,VOL_GT_SP,CONST,CD12,FIXED_2R",
        }
        delta_sym = meta.get("delta_sym")
        if delta_sym and bool(self.store.get_kv("delta_exec_enabled", False)):
            open_d_b = sum(1 for r in self.store.get_open_live_trades(venue="DELTA") if "BRK4H:" in str(r.get("signal_key") or ""))
            if open_d_b >= BRK4H_LIVE_DELTA_MAX_CONC:
                self.store.log("BRK4H_DELTA_CAP", f"{sym}: skipped live Delta ({open_d_b}/{BRK4H_LIVE_DELTA_MAX_CONC})", level="WARN", sym=sym)
            else:
                self._dispatch_delta(sig_key, sym, str(delta_sym), cfm_live)
        mt5_sym = meta.get("mt5_sym")
        if mt5_sym and str(sym).upper() in SP_LIVE_MT5_SYMS and bool(self.store.get_kv("mt5_exec_enabled", False)):
            self._dispatch_mt5_gui(sig_key, sym, str(mt5_sym), cfm_live)

    def _get_btc_ewma94_pct(self, now_ts: int | None = None) -> float | None:
        """Strictly causal D-1 BTC daily EWMA(λ=0.94) sigma % (cached per UTC day, refreshed every 15m)."""
        now_i = int(time.time() if now_ts is None else now_ts)
        today_d = now_i // 86400
        with self._lock:
            if self._btc_ewma94_day == today_d and self._btc_ewma94_pct is not None and (now_i - self._btc_ewma94_ts) < 900:
                return self._btc_ewma94_pct
        day_closes: dict[int, float] = {}
        try:
            cg_p = next(
                (c for c in (CRYPTOHFT_DIR / "30M" / "BTC.parquet", CRYPTOHFT_DIR / "BTC_m30.parquet") if c.exists()),
                CRYPTOHFT_DIR / "BTC_m30.parquet",
            )
            if cg_p.exists():
                import pandas as pd
                dfc = pd.read_parquet(cg_p, columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts").tail(6000)
                for tv, cv in zip(dfc["ts"].astype("int64").tolist(), dfc["close"].astype(float).tolist()):
                    di = int(tv) // 86400
                    if cv > 0.0 and di < today_d:
                        day_closes[di] = float(cv)
        except Exception:
            pass
        with self._lock:
            btc_cached = self._sp_sma_hist.get("BTC")
            breaker_until = self._fapi_5m_breaker_until
        if btc_cached:
            for tv, cv in sorted(btc_cached[1].items()):
                di = int(tv) // 86400
                if float(cv) > 0.0 and di < today_d:
                    day_closes[di] = float(cv)
        # Bridge any stale D-1 gap (e.g. local BTC.parquet ends 3d early) via single weight=1 Binance 1d klines call
        max_d = max(day_closes) if day_closes else 0
        if max_d < (today_d - 1) and now_i >= breaker_until:
            try:
                url = "https://fapi.binance.com/fapi/v1/klines?symbol=BTCUSDT&interval=1d&limit=14"
                req = urllib.request.Request(url, headers={"User-Agent": "cg3058/1.0"})
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    raw_1d = json.loads(resp.read().decode("utf-8"))
                if isinstance(raw_1d, list):
                    for row in raw_1d:
                        if isinstance(row, list) and len(row) >= 5:
                            di = int(row[0]) // 86400_000
                            cv = float(row[4])
                            if cv > 0.0 and di < today_d:
                                day_closes[di] = cv
            except Exception:
                pass
        val = _compute_btc_ewma94_prev_day_pct(day_closes, today_day=today_d)
        with self._lock:
            self._btc_ewma94_day = today_d
            self._btc_ewma94_ts = now_i
            self._btc_ewma94_pct = val
        return val

    def _maybe_dispatch_vwap4h(self, ev: dict[str, Any], meta: dict[str, Any]) -> None:
        """Dispatch VWAP4H_S275_W9_BAND (ALL33, p=0.0000): DRY shadow always + gated LIVE Delta/MT5 (default OFF)."""
        cfm = ev.get("vwap4h_confirmed")
        if not cfm or cfm.get("bars_ago_from_now", 99) != 0:
            return
        sym = meta["sym"]
        if str(sym).upper() not in BRK4H_SHADOW_SYMS:
            return
        side = str(cfm.get("side") or "").lower()
        sgn = 1.0 if side == "long" else -1.0
        ml_p, ml_m = _score_meta_lr(self._meta_ml_model, {
            "is_short": float(side == "short"),
            "z6": cfm.get("short_z") if side == "long" else cfm.get("long_z"),
            "age": cfm.get("age_bars"),
            "brk_pct": cfm.get("brk_pct"),
            "vz_sp_al": (sgn * float(cfm["sp_vwap_z"])) if cfm.get("sp_vwap_z") is not None else None,
            "b_fcvd7d_al": (sgn * float(cfm["btc_fcvd7d_pct"])) if cfm.get("btc_fcvd7d_pct") is not None else None,
            "oi_c1d": cfm.get("oi_c1d_pct"),
            "a_ma_al": (sgn * float(cfm["s275_dist_pct"])) if cfm.get("s275_dist_pct") is not None else None,
        })
        cfm = {**cfm, "ml_p": ml_p, "ml_mult": ml_m}
        confirm_ts = int(cfm["confirm_bar_ts"])
        spike_ts = int(cfm.get("spike_bar_ts") or confirm_ts)
        dedup_k = (sym.upper(), side, spike_ts)
        with self._lock:
            if dedup_k in self._confirmed_vwap4h_spikes:
                return
        sig_key = f"VWAP4H:{sym}:{side}:{confirm_ts}"
        is_new = self.store.record_signal_if_new({
            **cfm, "signal_key": sig_key, "sym": sym, "venue_plan": "VWAP4H_DRY", "status": "VWAP4H_SHADOW",
        })
        if not is_new:
            return
        with self._lock:
            self._confirmed_vwap4h_spikes.add(dedup_k)
            if len(self._confirmed_vwap4h_spikes) > 2000:
                self._confirmed_vwap4h_spikes = set(sorted(self._confirmed_vwap4h_spikes, key=lambda x: x[2])[-1500:])
        # Run fail-closed qvol24, EWMA94, and SQZ gates BEFORE DRY duplicate/cap checks so live routes never bypass them
        qvol_ok = float(ev.get("qvol24_usd") or 0.0) >= CORE_LANE_MIN_QVOL24_USD
        if not qvol_ok:
            self.store.log("VWAP4H_VETO", f"{sym}: qvol24 below $15M floor [DEMOTED]", level="WARN", sym=sym)
            return
        if bool(self.store.get_kv("ewma94_gate_enabled", True)):
            ew94 = self._get_btc_ewma94_pct()
            q75_t = float(self.store.get_kv("ewma94_q75_pct", EWMA94_BTC_Q75_PCT))
            if ew94 is None or ew94 > q75_t:
                self.store.log("VWAP4H_EWMA94_VETO", f"{sym}: BTC D-1 EWMA94={ew94} vs Q75={q75_t:.3f}% [FAIL_CLOSED_SKIP]", level="WARN", sym=sym)
                return
        if bool(self.store.get_kv("vwap4h_sqz_gate_enabled", True)) and cfm.get("sp_sqz_on") is not True:
            self.store.log("VWAP4H_SQZ_VETO", f"{sym}: spike bar not confirmed in LazyBear Squeeze (sp_sqz_on={cfm.get('sp_sqz_on')})", level="WARN", sym=sym)
            return
        if self.store.has_open_trade_for_sym(sym, venue="VWAP4H_DRY"):
            self.store.log("VWAP4H_SKIP", f"{sym}: VWAP4H_DRY already open", sym=sym)
        elif (open_w := self.store.count_open_vwap4h()) >= VWAP4H_MAX_CONC:
            self.store.log("VWAP4H_CAP", f"{sym}: skipped 4H W9B shadow (cap {open_w}/{VWAP4H_MAX_CONC})", level="WARN", sym=sym)
        else:
            self.store.open_trade(
                signal_key=sig_key, sym=sym, side=side, venue="VWAP4H_DRY", mode="DRY",
                entry_px=float(cfm["entry_px"]), sl_px=float(cfm["sl_px"]), tp_px=float(cfm["tp_px"]),
                risk_usd=VWAP4H_RISK_USD, bos_tf="4h",
                opened_bar_ts=int(ev.get("last_bar_ts") or (confirm_ts + 12600)),
            )
            self.store.log(
                "VWAP4H_DRY_OPEN",
                f"{sym} {side.upper()} [{VWAP4H_MODEL} DEMOTED-WATCH] @{cfm['entry_px']:.5g} SL={cfm['sl_px']:.5g} TP={cfm['tp_px']:.5g} (${VWAP4H_RISK_USD:.2f} watch-only)",
                sym=sym,
            )
        if not bool(self.store.get_kv("vwap4h_exec_enabled", False)):
            return
        cfm_live = {
            **cfm,
            "atr": _resolve_cfm_atr(cfm),
            "bos_tf": "4h",
            "bos_bars": int(cfm.get("age_bars") or 0),
            "tp_r": float(cfm.get("tp_r") or VWAP4H_TP_R),
            "size_mult": 1.0,
            "filter_tags": "4H_S275,VWAP_1_2.5,BAND_0.25_1.5,BF7_POS,OI1D_NEG,FIXED_3R",
        }
        delta_sym = meta.get("delta_sym")
        if delta_sym and bool(self.store.get_kv("delta_exec_enabled", False)):
            open_d_w = sum(1 for r in self.store.get_open_live_trades(venue="DELTA") if "VWAP4H:" in str(r.get("signal_key") or ""))
            if open_d_w >= VWAP4H_LIVE_DELTA_MAX_CONC:
                self.store.log("VWAP4H_DELTA_CAP", f"{sym}: skipped live Delta ({open_d_w}/{VWAP4H_LIVE_DELTA_MAX_CONC})", level="WARN", sym=sym)
            else:
                self._dispatch_delta(sig_key, sym, str(delta_sym), cfm_live)
        mt5_sym = meta.get("mt5_sym")
        if mt5_sym and str(sym).upper() in SP_LIVE_MT5_SYMS and bool(self.store.get_kv("mt5_exec_enabled", False)):
            self._dispatch_mt5_gui(sig_key, sym, str(mt5_sym), cfm_live)

    def _route_htf_live(
        self,
        *,
        kv_key: str,
        lane_prefix: str,
        bos_tf: str,
        tp_r: float,
        filter_tags: str,
        delta_max_conc: int,
        sig_key: str,
        sym: str,
        meta: dict[str, Any],
        cfm: dict[str, Any],
        size_mult: float = 1.0,
    ) -> None:
        if not bool(self.store.get_kv(kv_key, False)):
            return
        cfm_live = {
            **cfm,
            "atr": _resolve_cfm_atr(cfm),
            "bos_tf": bos_tf,
            "bos_bars": int(cfm.get("age_bars") or 0),
            "tp_r": float(cfm.get("tp_r") or tp_r),
            "size_mult": float(size_mult),
            "filter_tags": filter_tags,
        }
        delta_sym = meta.get("delta_sym")
        if delta_sym and bool(self.store.get_kv("delta_exec_enabled", False)):
            open_d = sum(1 for r in self.store.get_open_live_trades(venue="DELTA") if f"{lane_prefix}:" in str(r.get("signal_key") or ""))
            if open_d >= delta_max_conc:
                self.store.log(f"{lane_prefix}_DELTA_CAP", f"{sym}: skipped live Delta ({open_d}/{delta_max_conc})", level="WARN", sym=sym)
            else:
                self._dispatch_delta(sig_key, sym, str(delta_sym), cfm_live)
        mt5_sym = meta.get("mt5_sym")
        if mt5_sym and str(sym).upper() in SP_LIVE_MT5_SYMS and bool(self.store.get_kv("mt5_exec_enabled", False)):
            self._dispatch_mt5_gui(sig_key, sym, str(mt5_sym), cfm_live)

    def _maybe_dispatch_tl4h(self, ev: dict[str, Any], meta: dict[str, Any]) -> None:
        """Dispatch TL4H_S275_4H_LIQ6_W9_3R (ALL33 542d +101.1R, PF 2.20, placebo p=0.0040): DRY shadow + gated live."""
        cfm = ev.get("tl4h_confirmed")
        if not cfm or cfm.get("bars_ago_from_now", 99) != 0:
            return
        sym = meta["sym"]
        if str(sym).upper() not in BRK4H_SHADOW_SYMS:
            return
        side = str(cfm.get("side") or "").lower()
        confirm_ts = int(cfm["confirm_bar_ts"])
        dedup_k = (sym.upper(), side, confirm_ts)
        with self._lock:
            if dedup_k in self._confirmed_tl4h_spikes:
                return
        sig_key = f"TL4H:{sym}:{side}:{confirm_ts}"
        is_new = self.store.record_signal_if_new({
            **cfm, "signal_key": sig_key, "sym": sym, "venue_plan": "TL4H_DRY", "status": "TL4H_SHADOW",
        })
        if not is_new:
            return
        with self._lock:
            self._confirmed_tl4h_spikes.add(dedup_k)
            if len(self._confirmed_tl4h_spikes) > 2000:
                self._confirmed_tl4h_spikes = set(sorted(self._confirmed_tl4h_spikes, key=lambda x: x[2])[-1500:])
        if self.store.has_open_trade_for_sym(sym, venue="TL4H_DRY"):
            self.store.log("TL4H_SKIP", f"{sym}: TL4H_DRY already open", sym=sym)
        elif (open_c := self.store.count_open_tl4h()) >= TL4H_MAX_CONC:
            self.store.log("TL4H_CAP", f"{sym}: skipped 4H-TL-BRK shadow (cap {open_c}/{TL4H_MAX_CONC})", level="WARN", sym=sym)
        elif (veto_r := self._core_anti_squeeze_veto("TL4H_DRY", sym, side, ev, min_qvol24=CORE_LANE_MIN_QVOL24_USD)):
            self.store.log("TL4H_VETO", f"{sym}: {veto_r}", level="WARN", sym=sym)
            if self._is_hard_core_veto(veto_r):
                return
        else:
            ok_a, alloc_usd, tot_mult, veto_5k = self.store.admit_and_open_paper_trade(
                signal_key=sig_key, venue="TL4H_DRY", sym=sym, side=side,
                entry_px=float(cfm["entry_px"]), sl_px=float(cfm["sl_px"]), tp_px=float(cfm["tp_px"]),
                bos_tf="6h",
                opened_bar_ts=int(ev.get("last_bar_ts") or (confirm_ts + 19800)),
            )
            if veto_5k:
                self.store.log("CORE9_5K_VETO", f"{sym} [5·Line]: {veto_5k}", level="WARN", sym=sym)
            elif ok_a:
                self.store.log(
                    "TL4H_DRY_OPEN",
                    f"{sym} {side.upper()} [{TL4H_MODEL}] @{cfm['entry_px']:.5g} SL={cfm['sl_px']:.5g} TP={cfm['tp_px']:.5g} (${alloc_usd:.2f} [{tot_mult:.2f}x] DRY)",
                    sym=sym,
                )
        self._route_htf_live(
            kv_key="tl4h_exec_enabled", lane_prefix="TL4H", bos_tf="6h", tp_r=TL4H_TP_R,
            filter_tags="6H_S183,TL6H_BRK,LIQ6_Z125,E4_SLP,PREM24_2BP,OI1D_NEG,FIXED_25R,IV066",
            delta_max_conc=TL4H_LIVE_DELTA_MAX_CONC, sig_key=sig_key, sym=sym, meta=meta, cfm=cfm,
            size_mult=float(DELTA_IV_LANE_MULTS.get("TL4H", 1.0)),
        )

    def _maybe_dispatch_nest4h1h(self, ev: dict[str, Any], meta: dict[str, Any]) -> None:
        """Dispatch NEST4H1H_E233_LIQ24_W9_3R (CRY37 / E233 + Liq24 + W9 + FIXED_3R): DRY shadow + gated live."""
        cfm = ev.get("nest_confirmed")
        if not cfm or cfm.get("bars_ago_from_now", 99) != 0:
            return
        sym = meta["sym"]
        if str(sym).upper() not in NEST_SHADOW_SYMS:
            return
        side = str(cfm.get("side") or "").lower()
        confirm_ts = int(cfm["confirm_bar_ts"])
        dedup_k = (sym.upper(), side, confirm_ts)
        with self._lock:
            if dedup_k in self._confirmed_nest_spikes:
                return
        sig_key = f"NEST4H1H:{sym}:{side}:{confirm_ts}"
        is_new = self.store.record_signal_if_new({
            **cfm, "signal_key": sig_key, "sym": sym, "venue_plan": "NEST4H1H_DRY", "status": "NEST4H1H_SHADOW",
        })
        if not is_new:
            return
        with self._lock:
            self._confirmed_nest_spikes.add(dedup_k)
            if len(self._confirmed_nest_spikes) > 2000:
                self._confirmed_nest_spikes = set(sorted(self._confirmed_nest_spikes, key=lambda x: x[2])[-1500:])
        if self.store.has_open_trade_for_sym(sym, venue="NEST4H1H_DRY"):
            self.store.log("NEST4H1H_SKIP", f"{sym}: NEST4H1H_DRY already open", sym=sym)
        elif (open_c := self.store.count_open_nest4h1h()) >= NEST_MAX_CONC:
            self.store.log("NEST4H1H_CAP", f"{sym}: skipped NEST-4H1H shadow (cap {open_c}/{NEST_MAX_CONC})", level="WARN", sym=sym)
        elif (veto_r := self._core_anti_squeeze_veto("NEST4H1H_DRY", sym, side, ev, min_qvol24=CORE_LANE_MIN_QVOL24_USD)):
            self.store.log("NEST4H1H_VETO", f"{sym}: {veto_r}", level="WARN", sym=sym)
            if self._is_hard_core_veto(veto_r):
                return
        else:
            ok_a, alloc_usd, tot_mult, veto_5k = self.store.admit_and_open_paper_trade(
                signal_key=sig_key, venue="NEST4H1H_DRY", sym=sym, side=side,
                entry_px=float(cfm["entry_px"]), sl_px=float(cfm["sl_px"]), tp_px=float(cfm["tp_px"]),
                bos_tf="1h",
                opened_bar_ts=int(ev.get("last_bar_ts") or (confirm_ts + 1800)),
            )
            if veto_5k:
                self.store.log("CORE9_5K_VETO", f"{sym} [6·Wedge]: {veto_5k}", level="WARN", sym=sym)
            elif ok_a:
                self.store.log(
                    "NEST4H1H_DRY_OPEN",
                    f"{sym} {side.upper()} [{NEST_MODEL}] @{cfm['entry_px']:.5g} SL={cfm['sl_px']:.5g} TP={cfm['tp_px']:.5g} (${alloc_usd:.2f} [{tot_mult:.2f}x] DRY)",
                    sym=sym,
                )
        self._route_htf_live(
            kv_key="nest4h1h_exec_enabled", lane_prefix="NEST4H1H", bos_tf="1h", tp_r=NEST_TP_R,
            filter_tags="NEST_4H1H,E233,LIQ24_Z125,BF7_POS,OI1D_NEG,FIXED_35R_EC24H,IV135",
            delta_max_conc=NEST_LIVE_DELTA_MAX_CONC, sig_key=sig_key, sym=sym, meta=meta, cfm=cfm,
            size_mult=float(DELTA_IV_LANE_MULTS.get("NEST4H1H", 1.0)),
        )

    def _maybe_dispatch_fib_gp(self, ev: dict[str, Any], meta: dict[str, Any]) -> None:
        """Strategy 7 · 4H Fib Pullback (SHADOW_DRY_ONLY, BF_CRYPTO_32, Chandelier 2.0x @2.5R floor 0R, 7d max)."""
        cfm = ev.get("fib_gp_confirmed")
        if not cfm or cfm.get("bars_ago_from_now", 99) != 0:
            return
        sym = meta["sym"]
        if str(sym).upper() not in BF_CRYPTO_32:
            return
        side = "short"
        confirm_ts = int(cfm["confirm_bar_ts"])
        dedup_k = (sym.upper(), side, confirm_ts)
        with self._lock:
            if dedup_k in self._confirmed_fib_gp_spikes:
                return
        sig_key = f"FIB_GP:{sym}:{side}:{confirm_ts}"
        if not self.store.record_signal_if_new({
            **cfm, "signal_key": sig_key, "sym": sym, "venue_plan": "FIB_GP_DRY", "status": "FIB_GP_SHADOW",
        }):
            return
        with self._lock:
            self._confirmed_fib_gp_spikes.add(dedup_k)
            if len(self._confirmed_fib_gp_spikes) > 2000:
                self._confirmed_fib_gp_spikes = set(sorted(self._confirmed_fib_gp_spikes, key=lambda x: x[2])[-1500:])
        if self.store.has_open_trade_for_sym(sym, venue="FIB_GP_DRY"):
            self.store.log("FIB_GP_SKIP", f"{sym}: FIB_GP_DRY already open", sym=sym)
        elif (open_c := self.store.count_open_fib_gp()) >= FIB_GP_MAX_CONC:
            self.store.log("FIB_GP_CAP", f"{sym}: skipped 4H Fib Pullback shadow (cap {open_c}/{FIB_GP_MAX_CONC})", level="WARN", sym=sym)
        elif (veto_r := self._core_anti_squeeze_veto("FIB_GP_DRY", sym, side, ev, min_qvol24=CORE_LANE_MIN_QVOL24_USD)):
            self.store.log("FIB_GP_VETO", f"{sym}: {veto_r}", level="WARN", sym=sym)
            return
        else:
            ok_a, alloc_usd, tot_mult, veto_5k = self.store.admit_and_open_paper_trade(
                signal_key=sig_key, venue="FIB_GP_DRY", sym=sym, side=side,
                entry_px=float(cfm["entry_px"]), sl_px=float(cfm["sl_px"]), tp_px=float(cfm["tp_px"]),
                bos_tf="4h",
                opened_bar_ts=int(ev.get("last_bar_ts") or (confirm_ts + 12600)),
            )
            if veto_5k:
                self.store.log("CORE9_5K_VETO", f"{sym} [7·Fib]: {veto_5k}", level="WARN", sym=sym)
            elif ok_a:
                self.store.log(
                    "FIB_GP_DRY_OPEN",
                    f"{sym} SHORT [{FIB_GP_MODEL}] @{cfm['entry_px']:.5g} SL={cfm['sl_px']:.5g} TP={cfm['tp_px']:.5g} (${alloc_usd:.2f} [{tot_mult:.2f}x] DRY)",
                    sym=sym,
                )

    def _fetch_binance_4h_oi1(
        self,
        legend_pair: str,
        *,
        signal_bar_ts: int | None = None,
        now_ts: int | None = None,
    ) -> float | None:
        """R6: Frozen single Binance 4H openInterestHist convention (timestamp == bar_open_ts, verified live 2026-12-27).

        Strictly requires exact (sig_ts, sig_ts - 14400) buckets; rejects all timestamps > sig_ts.
        """
        now_i = int(time.time() if now_ts is None else now_ts)
        lp = str(legend_pair).upper().strip()
        if not lp.endswith("USDT") or signal_bar_ts is None:
            return None
        sig_ts = int(signal_bar_ts)
        prev_ts = sig_ts - 14400
        ck = (lp, sig_ts)
        with self._lock:
            cached = self._fapi_oi1_cache.get(ck)
            if cached and (now_i - cached[0]) < 600:
                return cached[1]
        try:
            url = f"https://fapi.binance.com/futures/data/openInterestHist?symbol={lp}&period=4h&limit=10"
            raw = self._http_json(url, timeout=6.0)
            val: float | None = None
            if isinstance(raw, list):
                by_ts: dict[int, float] = {}
                for row in raw:
                    if not isinstance(row, dict):
                        continue
                    t_raw = int(row.get("timestamp") or 0)
                    t_s = t_raw // 1000 if t_raw > 10_000_000_000 else t_raw
                    if t_s <= 0 or t_s > sig_ts:
                        continue
                    oi_v = float(row.get("sumOpenInterestValue") or 0.0)
                    if oi_v > 0.0:
                        by_ts[t_s] = oi_v
                # Single frozen convention: Binance openInterestHist stamps bar_open_ts (verified against fapi/v1/klines)
                if sig_ts in by_ts and prev_ts in by_ts:
                    val = (by_ts[sig_ts] / by_ts[prev_ts] - 1.0) * 100.0
            with self._lock:
                self._fapi_oi1_cache[ck] = (now_i, val)
                if len(self._fapi_oi1_cache) > 256:
                    for old_k in sorted(self._fapi_oi1_cache, key=lambda x: self._fapi_oi1_cache[x][0])[:-128]:
                        self._fapi_oi1_cache.pop(old_k, None)
            return val
        except Exception:
            with self._lock:
                self._fapi_oi1_cache[ck] = (now_i, None)
            return None

    def _maybe_dispatch_pb_short(self, ev: dict[str, Any], meta: dict[str, Any]) -> None:
        """9 · 4H Downtrend Pullback Short (SHADOW_DRY_ONLY, BF32, EMA89+BTC<EMA200, SL 2.0 ATR, TP 2.5R)."""
        cfm = ev.get("pb_short_confirmed")
        if not cfm or cfm.get("bars_ago_from_now", 99) != 0:
            return
        sym = meta["sym"]
        side = "short"
        confirm_ts = int(cfm["confirm_bar_ts"])
        dedup_k = (sym.upper(), side, confirm_ts)
        with self._lock:
            if dedup_k in self._confirmed_pb_short_spikes:
                return
        sig_key = f"PB_SHORT:{sym}:{side}:{confirm_ts}"
        if not self.store.record_signal_if_new({
            **cfm, "signal_key": sig_key, "sym": sym, "venue_plan": "PB_SHORT_DRY", "status": "PB_SHORT_SHADOW",
        }):
            return
        with self._lock:
            self._confirmed_pb_short_spikes.add(dedup_k)
        if self.store.has_open_trade_for_sym(sym, venue="PB_SHORT_DRY"):
            self.store.log("PB_SHORT_SKIP", f"{sym}: PB_SHORT_DRY already open", sym=sym)
        elif (open_c := self.store.count_open_pb_short()) >= PB_SHORT_MAX_CONC:
            self.store.log("PB_SHORT_CAP", f"{sym}: cap {open_c}/{PB_SHORT_MAX_CONC}", level="WARN", sym=sym)
        elif (veto_r := self._core_anti_squeeze_veto("PB_SHORT_DRY", sym, side, ev, min_qvol24=CORE_LANE_MIN_QVOL24_USD)):
            self.store.log("PB_SHORT_VETO", f"{sym}: {veto_r}", level="WARN", sym=sym)
            if self._is_hard_core_veto(veto_r):
                return
        else:
            ok_a, alloc_usd, tot_mult, veto_5k = self.store.admit_and_open_paper_trade(
                signal_key=sig_key, venue="PB_SHORT_DRY", sym=sym, side=side,
                entry_px=float(cfm["entry_px"]), sl_px=float(cfm["sl_px"]), tp_px=float(cfm["tp_px"]),
                bos_tf="4h",
            )
            if veto_5k:
                self.store.log("CORE9_5K_VETO", f"{sym} [9·PB Short]: {veto_5k}", level="WARN", sym=sym)
            elif ok_a:
                self.store.log("PB_SHORT_DRY_OPEN", f"{sym} SHORT [{PB_SHORT_MODEL}] @{cfm['entry_px']:.5g} SL={cfm['sl_px']:.5g} TP={cfm['tp_px']:.5g} (${alloc_usd:.2f} {tot_mult:.2f}x CFT5K DRY)", sym=sym)
        self._route_htf_live(
            kv_key="pb_short_exec_enabled", lane_prefix="PB_SHORT", bos_tf="4h", tp_r=PB_SHORT_TP_R,
            filter_tags="PB_SHORT,4H_E89_BTC200,SL2ATR_25R,IV071",
            delta_max_conc=PB_SHORT_LIVE_DELTA_MAX_CONC, sig_key=sig_key, sym=sym, meta=meta, cfm=cfm,
            size_mult=float(DELTA_IV_LANE_MULTS.get("PB_SHORT", 1.0)),
        )

    def _maybe_dispatch_btc_lag(self, ev: dict[str, Any], meta: dict[str, Any]) -> None:
        """10 · 4H Bitcoin-Led Catch-Up (SHADOW_DRY_ONLY, 31 alts excl BTC, SL 2.0 ATR, TP 3.0R)."""
        cfm = ev.get("btc_lag_confirmed")
        if not cfm or cfm.get("bars_ago_from_now", 99) != 0:
            return
        sym = meta["sym"]
        side = str(cfm.get("side") or "").lower()
        confirm_ts = int(cfm["confirm_bar_ts"])
        dedup_k = (sym.upper(), side, confirm_ts)
        with self._lock:
            if dedup_k in self._confirmed_btc_lag_spikes:
                return
        sig_key = f"BTC_LAG:{sym}:{side}:{confirm_ts}"
        if not self.store.record_signal_if_new({
            **cfm, "signal_key": sig_key, "sym": sym, "venue_plan": "BTC_LAG_DRY", "status": "BTC_LAG_SHADOW",
        }):
            return
        with self._lock:
            self._confirmed_btc_lag_spikes.add(dedup_k)
        if self.store.has_open_trade_for_sym(sym, venue="BTC_LAG_DRY"):
            self.store.log("BTC_LAG_SKIP", f"{sym}: BTC_LAG_DRY already open", sym=sym)
        elif (open_c := self.store.count_open_btc_lag()) >= BTC_LAG_MAX_CONC:
            self.store.log("BTC_LAG_CAP", f"{sym}: cap {open_c}/{BTC_LAG_MAX_CONC}", level="WARN", sym=sym)
        elif (veto_r := self._core_anti_squeeze_veto("BTC_LAG_DRY", sym, side, ev, min_qvol24=CORE_LANE_MIN_QVOL24_USD)):
            self.store.log("BTC_LAG_VETO", f"{sym}: {veto_r}", level="WARN", sym=sym)
        else:
            ok_a, alloc_usd, tot_mult, veto_5k = self.store.admit_and_open_paper_trade(
                signal_key=sig_key, venue="BTC_LAG_DRY", sym=sym, side=side,
                entry_px=float(cfm["entry_px"]), sl_px=float(cfm["sl_px"]), tp_px=float(cfm["tp_px"]),
                bos_tf="4h",
                opened_bar_ts=int(ev.get("last_bar_ts") or (confirm_ts + 12600)),
            )
            if veto_5k:
                self.store.log("CORE9_5K_VETO", f"{sym} [10·BTC Lag]: {veto_5k}", level="WARN", sym=sym)
                return
            if ok_a:
                self.store.log("BTC_LAG_DRY_OPEN", f"{sym} {side.upper()} [{BTC_LAG_MODEL}] @{cfm['entry_px']:.5g} SL={cfm['sl_px']:.5g} TP={cfm['tp_px']:.5g} (${alloc_usd:.2f} {tot_mult:.2f}x CFT5K DRY)", sym=sym)

    def _maybe_dispatch_volexp(self, ev: dict[str, Any], meta: dict[str, Any]) -> None:
        """11 · 4H High-Volume Red Breakdown (SHADOW_DRY_ONLY, BF32, qvol>2.2x, OI<-1%, SL 2.5 ATR, TP 3.0R)."""
        cfm = ev.get("volexp_confirmed")
        if not cfm or cfm.get("bars_ago_from_now", 99) != 0:
            return
        sym = meta["sym"]
        side = "short"
        confirm_ts = int(cfm["confirm_bar_ts"])
        dedup_k = (sym.upper(), side, confirm_ts)
        with self._lock:
            if dedup_k in self._confirmed_volexp_spikes:
                return
        sig_key = f"VOLEXP:{sym}:{side}:{confirm_ts}"
        if not self.store.record_signal_if_new({
            **cfm, "signal_key": sig_key, "sym": sym, "venue_plan": "VOLEXP_DRY", "status": "VOLEXP_SHADOW",
        }):
            return
        with self._lock:
            self._confirmed_volexp_spikes.add(dedup_k)
        if self.store.has_open_trade_for_sym(sym, venue="VOLEXP_DRY"):
            self.store.log("VOLEXP_SKIP", f"{sym}: VOLEXP_DRY already open", sym=sym)
        elif (open_c := self.store.count_open_volexp()) >= VOLEXP_MAX_CONC:
            self.store.log("VOLEXP_CAP", f"{sym}: cap {open_c}/{VOLEXP_MAX_CONC}", level="WARN", sym=sym)
        elif (veto_r := self._core_anti_squeeze_veto("VOLEXP_DRY", sym, side, ev, min_qvol24=CORE_LANE_MIN_QVOL24_USD)):
            self.store.log("VOLEXP_VETO", f"{sym}: {veto_r}", level="WARN", sym=sym)
        else:
            ok_a, alloc_usd, tot_mult, veto_5k = self.store.admit_and_open_paper_trade(
                signal_key=sig_key, venue="VOLEXP_DRY", sym=sym, side=side,
                entry_px=float(cfm["entry_px"]), sl_px=float(cfm["sl_px"]), tp_px=float(cfm["tp_px"]),
                bos_tf="4h",
                opened_bar_ts=int(ev.get("last_bar_ts") or (confirm_ts + 12600)),
            )
            if veto_5k:
                self.store.log("CORE9_5K_VETO", f"{sym} [11·Vol Brk]: {veto_5k}", level="WARN", sym=sym)
                return
            if ok_a:
                self.store.log("VOLEXP_DRY_OPEN", f"{sym} SHORT [{VOLEXP_MODEL}] @{cfm['entry_px']:.5g} SL={cfm['sl_px']:.5g} TP={cfm['tp_px']:.5g} (${alloc_usd:.2f} {tot_mult:.2f}x CFT5K DRY)", sym=sym)

    def _maybe_dispatch_ou_poc(self, ev: dict[str, Any], meta: dict[str, Any]) -> None:
        """Isolated SHADOW_DRY_ONLY collector for 08-sniper Hurst+OU+VolumeProfile short mean-reversion (zero Core9/Delta interference)."""
        cfm = ev.get("ou_poc_confirmed")
        if not cfm or cfm.get("bars_ago_from_now", 99) != 0:
            return
        sym = meta["sym"]
        confirm_ts = int(cfm["confirm_bar_ts"])
        dedup_k = (sym.upper(), "short", confirm_ts)
        with self._lock:
            if dedup_k in self._confirmed_ou_poc_spikes:
                return
        sig_key = f"OU_POC:{sym}:short:{confirm_ts}"
        if not self.store.record_signal_if_new({
            **cfm, "signal_key": sig_key, "sym": sym, "venue_plan": "OU_POC_DRY", "status": "OU_POC_SHADOW",
        }):
            return
        with self._lock:
            self._confirmed_ou_poc_spikes.add(dedup_k)
            if len(self._confirmed_ou_poc_spikes) > 2000:
                self._confirmed_ou_poc_spikes = set(sorted(self._confirmed_ou_poc_spikes, key=lambda x: x[2])[-1500:])
        if self.store.has_open_trade_for_sym(sym, venue="OU_POC_DRY"):
            self.store.log("OU_POC_SKIP", f"{sym}: OU_POC_DRY already open", sym=sym)
            return
        twin = self._has_open_factor_twin(sym, "OU_POC_DRY")
        if twin:
            self.store.log("OU_POC_TWIN_SKIP", f"{sym}: blocked by open factor-twin {twin} on OU_POC_DRY", level="WARN", sym=sym)
            return
        open_c = self.store.count_open_ou_poc()
        if open_c >= OU_POC_MAX_CONC:
            self.store.log("OU_POC_CAP", f"{sym}: skipped OU-POC shadow (cap {open_c}/{OU_POC_MAX_CONC})", level="WARN", sym=sym)
            return
        self.store.open_trade(
            signal_key=sig_key, sym=sym, side="short", venue="OU_POC_DRY", mode="DRY",
            entry_px=float(cfm["entry_px"]), sl_px=float(cfm["sl_px"]), tp_px=float(cfm["tp_px"]),
            risk_usd=OU_POC_RISK_USD, bos_tf="4h",
            opened_bar_ts=int(ev.get("last_bar_ts") or (confirm_ts + 12600)),
        )
        self.store.log(
            "OU_POC_DRY_OPEN",
            f"{sym} SHORT [{OU_POC_MODEL}] @{cfm['entry_px']:.5g} SL={cfm['sl_px']:.5g} TP={cfm['tp_px']:.5g} "
            f"(H={cfm.get('hurst')}, hl={cfm.get('ou_hl')}, Zpoc={cfm.get('z_poc')}, fd={cfm.get('fund_bp')}bp, ${OU_POC_RISK_USD:.2f} DRY)",
            sym=sym,
        )

    def _maybe_dispatch_oi_trap(self, ev: dict[str, Any], meta: dict[str, Any]) -> None:
        """Isolated SHADOW_DRY_ONLY collector for 4H OI-Trap Breakdown Above SMA275 (zero Core9/Delta interference)."""
        cfm = ev.get("oi_trap_confirmed")
        if not cfm or cfm.get("bars_ago_from_now", 99) != 0:
            return
        sym = meta["sym"]
        confirm_ts = int(cfm["confirm_bar_ts"])
        dedup_k = (sym.upper(), "short", confirm_ts)
        with self._lock:
            if dedup_k in self._confirmed_oi_trap_spikes:
                return
        sig_key = f"OI_TRAP:{sym}:short:{confirm_ts}"
        if not self.store.record_signal_if_new({
            **cfm, "signal_key": sig_key, "sym": sym, "venue_plan": "OI_TRAP_DRY", "status": "OI_TRAP_SHADOW",
        }):
            return
        with self._lock:
            self._confirmed_oi_trap_spikes.add(dedup_k)
            if len(self._confirmed_oi_trap_spikes) > 2000:
                self._confirmed_oi_trap_spikes = set(sorted(self._confirmed_oi_trap_spikes, key=lambda x: x[2])[-1500:])
        if self.store.has_open_trade_for_sym(sym, venue="OI_TRAP_DRY"):
            self.store.log("OI_TRAP_SKIP", f"{sym}: OI_TRAP_DRY already open", sym=sym)
            return
        twin = self._has_open_factor_twin(sym, "OI_TRAP_DRY")
        if twin:
            self.store.log("OI_TRAP_TWIN_SKIP", f"{sym}: blocked by open factor-twin {twin} on OI_TRAP_DRY", level="WARN", sym=sym)
            return
        open_c = self.store.count_open_oi_trap()
        if open_c >= OI_TRAP_MAX_CONC:
            self.store.log("OI_TRAP_CAP", f"{sym}: skipped OI-Trap shadow (cap {open_c}/{OI_TRAP_MAX_CONC})", level="WARN", sym=sym)
            return
        self.store.open_trade(
            signal_key=sig_key, sym=sym, side="short", venue="OI_TRAP_DRY", mode="DRY",
            entry_px=float(cfm["entry_px"]), sl_px=float(cfm["sl_px"]), tp_px=float(cfm["tp_px"]),
            risk_usd=OI_TRAP_RISK_USD, bos_tf="4h",
            opened_bar_ts=int(ev.get("last_bar_ts") or (confirm_ts + 12600)),
        )
        self.store.log(
            "OI_TRAP_DRY_OPEN",
            f"{sym} SHORT [{OI_TRAP_MODEL}] @{cfm['entry_px']:.5g} SL={cfm['sl_px']:.5g} TP={cfm['tp_px']:.5g} "
            f"(oi1d={cfm.get('oi1d_pct')}%, dS275={cfm.get('dist_s275_pct')}%, sl={cfm.get('sl_pct')}%, ${OI_TRAP_RISK_USD:.2f} DRY)",
            sym=sym,
        )

    def _maybe_dispatch_comm7(self, ev: dict[str, Any], meta: dict[str, Any]) -> None:
        """Strategy 8 · 4H Commodity Liq (SHADOW_DRY_ONLY, BF_COMM_7 Binance-only #liq_kline, FIXED_3R, 10d max)."""
        cfm = ev.get("comm7_confirmed")
        if not cfm or cfm.get("bars_ago_from_now", 99) != 0:
            return
        sym = meta["sym"]
        if str(sym).upper() not in BF_COMM_7:
            return
        side = str(cfm.get("side") or "").lower()
        confirm_ts = int(cfm["confirm_bar_ts"])
        dedup_k = (sym.upper(), side, confirm_ts)
        with self._lock:
            if dedup_k in self._confirmed_comm7_spikes:
                return
        sig_key = f"COMM7:{sym}:{side}:{confirm_ts}"
        if not self.store.record_signal_if_new({
            **cfm, "signal_key": sig_key, "sym": sym, "venue_plan": "COMM7_DRY", "status": "COMM7_SHADOW",
        }):
            return
        with self._lock:
            self._confirmed_comm7_spikes.add(dedup_k)
            if len(self._confirmed_comm7_spikes) > 2000:
                self._confirmed_comm7_spikes = set(sorted(self._confirmed_comm7_spikes, key=lambda x: x[2])[-1500:])
        if self.store.has_open_trade_for_sym(sym, venue="COMM7_DRY"):
            self.store.log("COMM7_SKIP", f"{sym}: COMM7_DRY already open", sym=sym)
        elif (open_c := self.store.count_open_comm7()) >= COMM7_MAX_CONC:
            self.store.log("COMM7_CAP", f"{sym}: skipped 4H Commodity Liq shadow (cap {open_c}/{COMM7_MAX_CONC})", level="WARN", sym=sym)
        elif (veto_r := self._core_anti_squeeze_veto("COMM7_DRY", sym, side, ev, min_qvol24=0.0)):
            self.store.log("COMM7_VETO", f"{sym}: {veto_r}", level="WARN", sym=sym)
            return
        else:
            ok_a, alloc_usd, tot_mult, veto_5k = self.store.admit_and_open_paper_trade(
                signal_key=sig_key, venue="COMM7_DRY", sym=sym, side=side,
                entry_px=float(cfm["entry_px"]), sl_px=float(cfm["sl_px"]), tp_px=float(cfm["tp_px"]),
                bos_tf="4h",
                opened_bar_ts=int(ev.get("last_bar_ts") or (confirm_ts + 12600)),
            )
            if veto_5k:
                self.store.log("CORE9_5K_VETO", f"{sym} [8·Comm]: {veto_5k}", level="WARN", sym=sym)
            elif ok_a:
                self.store.log(
                    "COMM7_DRY_OPEN",
                    f"{sym} {side.upper()} [{COMM7_MODEL}] @{cfm['entry_px']:.5g} SL={cfm['sl_px']:.5g} TP={cfm['tp_px']:.5g} (${alloc_usd:.2f} [{tot_mult:.2f}x] DRY)",
                    sym=sym,
                )

    def _maybe_dispatch_vwap6h(self, ev: dict[str, Any], meta: dict[str, Any]) -> None:
        """Dispatch VWAP6H_S183_W9_BAND (ALL33, WR 57.8%, PF 2.30, placebo p=0.0000): DRY shadow + dual-gate live."""
        cfm = ev.get("vwap6h_confirmed")
        if not cfm or cfm.get("bars_ago_from_now", 99) != 0:
            return
        sym = meta["sym"]
        if str(sym).upper() not in BRK4H_SHADOW_SYMS:
            return
        side = str(cfm.get("side") or "").lower()
        sgn = 1.0 if side == "long" else -1.0
        ml_p, ml_m = _score_meta_lr(self._meta_ml_model, {
            "is_short": float(side == "short"),
            "z6": cfm.get("short_z") if side == "long" else cfm.get("long_z"),
            "age": cfm.get("age_bars"),
            "brk_pct": cfm.get("brk_pct"),
            "vz_sp_al": (sgn * float(cfm["sp_vwap_z"])) if cfm.get("sp_vwap_z") is not None else None,
            "b_fcvd7d_al": (sgn * float(cfm["btc_fcvd7d_pct"])) if cfm.get("btc_fcvd7d_pct") is not None else None,
            "oi_c1d": cfm.get("oi_c1d_pct"),
            "a_ma_al": (sgn * float(cfm["s275_dist_pct"])) if cfm.get("s275_dist_pct") is not None else None,
        })
        cfm = {**cfm, "ml_p": ml_p, "ml_mult": ml_m}
        confirm_ts = int(cfm["confirm_bar_ts"])
        spike_ts = int(cfm.get("spike_bar_ts") or confirm_ts)
        dedup_k = (sym.upper(), side, spike_ts)
        with self._lock:
            if dedup_k in self._confirmed_vwap6h_spikes:
                return
        sig_key = f"VWAP6H:{sym}:{side}:{confirm_ts}"
        is_new = self.store.record_signal_if_new({
            **cfm, "signal_key": sig_key, "sym": sym, "venue_plan": "VWAP6H_DRY", "status": "VWAP6H_SHADOW",
        })
        if not is_new:
            return
        with self._lock:
            self._confirmed_vwap6h_spikes.add(dedup_k)
            if len(self._confirmed_vwap6h_spikes) > 2000:
                self._confirmed_vwap6h_spikes = set(sorted(self._confirmed_vwap6h_spikes, key=lambda x: x[2])[-1500:])
        if bool(self.store.get_kv("ewma94_gate_enabled", True)):
            ew94_6 = self._get_btc_ewma94_pct()
            q75_t6 = float(self.store.get_kv("ewma94_q75_pct", EWMA94_BTC_Q75_PCT))
            if ew94_6 is None or ew94_6 > q75_t6:
                self.store.log("VWAP6H_EWMA94_VETO", f"{sym}: BTC D-1 EWMA94={ew94_6} vs Q75={q75_t6:.3f}% [FAIL_CLOSED_SKIP]", level="WARN", sym=sym)
                return
        if self.store.has_open_trade_for_sym(sym, venue="VWAP6H_DRY"):
            self.store.log("VWAP6H_SKIP", f"{sym}: VWAP6H_DRY already open", sym=sym)
        elif (open_w := self.store.count_open_vwap6h()) >= VWAP6H_MAX_CONC:
            self.store.log("VWAP6H_CAP", f"{sym}: skipped 6H W9B shadow (cap {open_w}/{VWAP6H_MAX_CONC})", level="WARN", sym=sym)
        elif (veto_r := self._core_anti_squeeze_veto("VWAP6H_DRY", sym, side, ev, min_qvol24=CORE_LANE_MIN_QVOL24_USD)):
            self.store.log("VWAP6H_VETO", f"{sym}: {veto_r}", level="WARN", sym=sym)
            if self._is_hard_core_veto(veto_r):
                return
        else:
            ok_a, alloc_usd, tot_mult, veto_5k = self.store.admit_and_open_paper_trade(
                signal_key=sig_key, venue="VWAP6H_DRY", sym=sym, side=side,
                entry_px=float(cfm["entry_px"]), sl_px=float(cfm["sl_px"]), tp_px=float(cfm["tp_px"]),
                bos_tf="6h",
                opened_bar_ts=int(ev.get("last_bar_ts") or (confirm_ts + 19800)),
            )
            if veto_5k:
                self.store.log("CORE9_5K_VETO", f"{sym} [4·6H VWAP]: {veto_5k}", level="WARN", sym=sym)
            elif ok_a:
                self.store.log(
                "VWAP6H_DRY_OPEN",
                f"{sym} {side.upper()} [{VWAP6H_MODEL}] @{cfm['entry_px']:.5g} SL={cfm['sl_px']:.5g} TP={cfm['tp_px']:.5g} (vz={cfm.get('sp_vwap_z')}, brk={cfm.get('brk_pct')}%, bf7={cfm.get('btc_fcvd7d_pct')}%, oi1d={cfm.get('oi_c1d_pct')}%, ml={ml_p}, FIXED_2R ${alloc_usd:.2f} [{tot_mult:.2f}x] DRY)",
                sym=sym,
            )
        if not bool(self.store.get_kv("vwap6h_exec_enabled", False)):
            return
        cfm_live = {
            **cfm, "atr": _resolve_cfm_atr(cfm),
            "bos_tf": "6h", "bos_bars": int(cfm.get("age_bars") or 0),
            "tp_r": float(cfm.get("tp_r") or VWAP6H_TP_R),
            "size_mult": float(DELTA_IV_LANE_MULTS.get("VWAP6H", 1.0)),
            "filter_tags": "6H_S183,VWAP_1_2.5,BAND_0.25_1.5,BF7_POS,OI1D_NEG,FIXED_2R,IV121",
        }
        delta_sym = meta.get("delta_sym")
        if delta_sym and bool(self.store.get_kv("delta_exec_enabled", False)):
            open_d_w6 = sum(1 for r in self.store.get_open_live_trades(venue="DELTA") if "VWAP6H:" in str(r.get("signal_key") or ""))
            if open_d_w6 >= VWAP6H_LIVE_DELTA_MAX_CONC:
                self.store.log("VWAP6H_DELTA_CAP", f"{sym}: skipped live Delta ({open_d_w6}/{VWAP6H_LIVE_DELTA_MAX_CONC})", level="WARN", sym=sym)
            else:
                self._dispatch_delta(sig_key, sym, str(delta_sym), cfm_live)
        mt5_sym = meta.get("mt5_sym")
        if mt5_sym and str(sym).upper() in SP_LIVE_MT5_SYMS and bool(self.store.get_kv("mt5_exec_enabled", False)):
            self._dispatch_mt5_gui(sig_key, sym, str(mt5_sym), cfm_live)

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
            f_age = ev.get("fund_age_s")
            f_fresh = f_age is None or (math.isfinite(float(f_age)) and float(f_age) <= FUND_STALE_MAX_SEC)
            if f_fresh and fbp is not None and float(fbp) < 0.0:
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
            opened_bar_ts=(int(confirm_ts) // 1800) * 1800,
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
            if item["venue"] == "DELTA":
                allowed_r, deny_r = self._is_delta_entry_allowed(str(item["sig_key"]), str(item["cfm"].get("side") or ""))
                if not allowed_r:
                    self.store.log("DELTA_RETRY_DISABLED", f"{item['sym']}: {deny_r}", sym=item["sym"])
                    continue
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
        except Exception as exc:
            self._log_throttled(f"SNAP_ERR:{sym}", 300, "SNAP_IO_ERR", f"{sym} snapshot append failed: {exc}", level="WARN", sym=sym)

    def _sym_regime_telemetry(self, ref_sym: str, confirm_ts: int, *, bar_sec: int = 1800) -> dict[str, float | None]:
        """Causal macro telemetry (r30, r24h, dist vs H4 EMA233) from cached candles for ref_sym."""
        out: dict[str, float | None] = {"btc_r30": None, "btc_r24h": None, "btc_de233": None}
        with self._lock:
            bc = self._caches.get(str(ref_sym).upper()) or {}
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

    def _btc_regime_telemetry(self, confirm_ts: int, *, bar_sec: int = 1800) -> dict[str, float | None]:
        """Causal BTC macro telemetry delegating to `_sym_regime_telemetry('BTC', ...)`."""
        return self._sym_regime_telemetry("BTC", confirm_ts, bar_sec=bar_sec)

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

    @staticmethod
    def _is_delta_trade_at_risk(row: dict[str, Any]) -> bool:
        """True unless filled position has already trailed stop cleanly to Breakeven or Profit (`>= 0R` locked)."""
        if str(row.get("trail_phase") or "") == "LIMIT_OPEN":
            return True
        ent = float(row.get("entry_px") or 0.0)
        slc = float(row.get("sl_cur") or 0.0)
        if ent <= 0.0 or slc <= 0.0:
            return True
        if str(row.get("side") or "").lower() == "short":
            return slc > (ent - 1e-12)
        return slc < (ent + 1e-12)

    def _is_delta_entry_allowed(self, sig_key: str, side: str) -> tuple[bool, str]:
        """Final fail-closed live gateway check for global switch, quarantine, side restrictions, and sleeve switches."""
        if not bool(self.store.get_kv("delta_exec_enabled", False)):
            return False, "delta_exec_enabled=False"
        sk = str(sig_key or "")
        if "ORB1230:" in sk:
            return False, "ORB1230_SHADOW_DRY_ONLY"
        if "SP_EMA1597:" in sk and str(side or "").lower() != "short":
            return False, "SP_EMA1597_LONG_DRY_ONLY"
        pref = sk.partition(":")[0]
        sw = {
            "RAY1D": "ray_day_exec_enabled",
            "BOS5M": "bos5m_exec_enabled",
            "SP_EMA1597": "sp_ema1597_exec_enabled",
            "VWAP6H": "vwap6h_exec_enabled",
            "TL4H": "tl4h_exec_enabled",
            "NEST4H1H": "nest4h1h_exec_enabled",
            "PB_SHORT": "pb_short_exec_enabled",
            "BRK4H": "brk4h_exec_enabled",
            "VWAP4H": "vwap4h_exec_enabled",
            "FIB_GP": "fib_gp_exec_enabled",
            "COMM7": "comm7_exec_enabled",
        }.get(pref)
        if sw is None:
            parts = sk.split(":")
            side_l = str(side or "").lower()
            known_syms = set(self._meta_by_sym) | set(RAY1D_D60_SYMS) | set(BF_CRYPTO_32)
            if (
                len(parts) == 3
                and parts[0].upper() in known_syms
                and parts[1].lower() in ("long", "short")
                and (not side_l or parts[1].lower() == side_l)
                and parts[2].isdigit()
            ):
                if bool(self.store.get_kv("sp_ema1597_only_mode", False)):
                    return False, "sp_ema1597_only_mode=True"
                return True, "OK"
            return False, f"UNKNOWN_DELTA_PREFIX:{pref}"
        if not bool(self.store.get_kv(sw, False)):
            return False, f"{sw}=False"
        return True, "OK"

    def _dispatch_delta(self, sig_key: str, sym: str, delta_sym: str, cfm: dict[str, Any]) -> None:
        lock = getattr(self, "_delta_dispatch_lock", None) or nullcontext()
        with lock:
            self._dispatch_delta_locked(sig_key, sym, delta_sym, cfm)

    def _dispatch_delta_locked(self, sig_key: str, sym: str, delta_sym: str, cfm: dict[str, Any]) -> None:
        ok_gate, deny_rsn = self._is_delta_entry_allowed(sig_key, str(cfm.get("side") or ""))
        if not ok_gate:
            self.store.log("DELTA_GATE_BLOCKED", f"{sym}: {deny_rsn}", level="WARN", sym=sym)
            return
        now_lock = int(time.time())
        inflight_map = getattr(self, "_inflight_delta_syms", None)
        inflight_sides = getattr(self, "_inflight_delta_sides", None)
        if inflight_map is not None:
            for k_inf in [k for k, v in list(inflight_map.items()) if (now_lock - int(v)) > 90]:
                inflight_map.pop(k_inf, None)
                if inflight_sides is not None:
                    inflight_sides.pop(k_inf, None)
            if delta_sym in inflight_map:
                self.store.log("DELTA_SKIP", f"{sym}: {delta_sym} dispatch already in-flight", level="WARN", sym=sym)
                return
        if self.store.has_open_trade_for_sym(sym, venue="DELTA"):
            self.store.log("DELTA_SKIP", f"{sym}: already OPEN on :3058 DELTA", level="WARN", sym=sym)
            return
        twin = self._has_open_factor_twin(sym, "DELTA")
        if twin:
            self.store.log("DELTA_TWIN_SKIP", f"{sym}: blocked by open factor-twin {twin} on DELTA (prevents duplicate exposure/margin lockup)", level="WARN", sym=sym)
            return
        open_delta_rows = self.store.get_open_live_trades(venue="DELTA")
        open_d_tot = len(open_delta_rows) + (len(inflight_map) if inflight_map else 0)
        open_d_risk = sum(1 for r in open_delta_rows if self._is_delta_trade_at_risk(r)) + (len(inflight_map) if inflight_map else 0)
        is_ray_sig = "RAY1D:" in str(sig_key)
        open_d_ray_risk = sum(
            1 for r in open_delta_rows
            if "RAY1D:" in str(r.get("signal_key") or "") and self._is_delta_trade_at_risk(r)
        )
        eff_global_cap = DELTA_GLOBAL_MAX_CONC - (0 if is_ray_sig else max(0, RAY1D_RESERVED_SLOTS - open_d_ray_risk))
        if open_d_tot >= DELTA_MAX_HARD_SLOTS:
            self.store.log("DELTA_HARD_CAP", f"{sym}: hard Delta slot cap ({open_d_tot}/{DELTA_MAX_HARD_SLOTS}) reached", level="WARN", sym=sym)
            return
        if open_d_risk >= eff_global_cap:
            self.store.log("DELTA_GLOBAL_CAP", f"{sym}: at-risk Delta cap ({open_d_risk}/{eff_global_cap}, total={open_d_tot}) reached", level="WARN", sym=sym)
            return
        non_comm_exempt = BF_COMM_7 | {"PAXG", "XAUT", "COPPER"}
        is_crypto_target = str(sym).upper() not in non_comm_exempt
        target_side = str(cfm.get("side") or "").lower()
        if is_crypto_target and target_side in ("long", "short"):
            open_cry_dir = sum(
                1 for r in open_delta_rows
                if str(r.get("side") or "").lower() == target_side
                and str(r.get("sym") or "").upper() not in non_comm_exempt
                and self._is_delta_trade_at_risk(r)
            )
            if open_cry_dir >= DELTA_MAX_CRYPTO_DIR:
                self.store.log("DELTA_CRYPTO_DIR_CAP", f"{sym}: at-risk crypto {target_side.upper()} cap ({open_cry_dir}/{DELTA_MAX_CRYPTO_DIR}) reached", level="WARN", sym=sym)
                return
        reserved_inflight = False
        if inflight_map is not None:
            inflight_map[delta_sym] = now_lock
            if inflight_sides is not None and target_side in ("long", "short"):
                inflight_sides[delta_sym] = target_side
            reserved_inflight = True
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
            other_inflight = {k for k in (inflight_map or {}) if k != delta_sym}
            live_ex_syms = {
                str(p.get("product_symbol")) for p in pos_res if abs(float(p.get("size") or 0.0)) > 0.0
            } | {
                str(o.get("product_symbol")) for o in ord_res
                if (not bool(o.get("reduce_only", False))) and str(o.get("state") or "").lower() in ("open", "pending")
            } | other_inflight
            db_delta_rows = self.store.get_open_live_trades(venue="DELTA")
            db_delta_syms = {
                str((self._meta_by_sym.get(str(r.get("sym")).upper()) or {}).get("delta_sym") or (f"{str(r.get('sym')).upper()}USD"))
                for r in db_delta_rows
            }
            be_locked_syms = {
                str((self._meta_by_sym.get(str(r.get("sym")).upper()) or {}).get("delta_sym") or (f"{str(r.get('sym')).upper()}USD"))
                for r in db_delta_rows if not self._is_delta_trade_at_risk(r)
            }
            total_occupied = live_ex_syms | db_delta_syms
            at_risk_occupied = total_occupied - be_locked_syms
            if len(total_occupied) >= DELTA_MAX_HARD_SLOTS:
                self.store.log("DELTA_HARD_CAP", f"{sym}: exchange+DB Delta hard cap ({len(total_occupied)}/{DELTA_MAX_HARD_SLOTS}) reached", level="WARN", sym=sym)
                return
            if len(at_risk_occupied) >= eff_global_cap:
                self.store.log("DELTA_GLOBAL_CAP", f"{sym}: at-risk Delta cap ({len(at_risk_occupied)}/{eff_global_cap}, total={len(total_occupied)}) reached", level="WARN", sym=sym)
                return
            if is_crypto_target and target_side in ("long", "short"):
                db_dsym_by_base = {
                    str((self._meta_by_sym.get(str(r.get("sym")).upper()) or {}).get("delta_sym") or (f"{str(r.get('sym')).upper()}USD")): r
                    for r in db_delta_rows
                }
                cry_same_dir_syms = set()
                for ps in pos_res:
                    ps_sz = float(ps.get("size") or 0.0)
                    if ps_sz == 0.0:
                        continue
                    ps_sym = str(ps.get("product_symbol") or "")
                    base_p = ps_sym[:-3] if ps_sym.endswith("USD") else ps_sym
                    if base_p.upper() in non_comm_exempt or ps_sym in be_locked_syms:
                        continue
                    if (ps_sz < 0 and target_side == "short") or (ps_sz > 0 and target_side == "long"):
                        cry_same_dir_syms.add(ps_sym)
                for ds_k, row_k in db_dsym_by_base.items():
                    if str(row_k.get("sym") or "").upper() in non_comm_exempt or ds_k in be_locked_syms:
                        continue
                    if str(row_k.get("side") or "").lower() == target_side and self._is_delta_trade_at_risk(row_k):
                        cry_same_dir_syms.add(ds_k)
                for o in ord_res:
                    if bool(o.get("reduce_only", False)) or str(o.get("state") or "").lower() not in ("open", "pending"):
                        continue
                    osym = str(o.get("product_symbol") or "")
                    base_o = osym[:-3] if osym.endswith("USD") else osym
                    if (not osym) or base_o.upper() in non_comm_exempt or osym in be_locked_syms:
                        continue
                    oside = "short" if str(o.get("side") or "").lower() == "sell" else ("long" if str(o.get("side") or "").lower() == "buy" else "")
                    if oside == target_side:
                        cry_same_dir_syms.add(osym)
                for ds_i in other_inflight:
                    base_i = ds_i[:-3] if ds_i.endswith("USD") else ds_i
                    if base_i.upper() in non_comm_exempt or ds_i in be_locked_syms:
                        continue
                    if inflight_sides and inflight_sides.get(ds_i) == target_side:
                        cry_same_dir_syms.add(ds_i)
                if len(cry_same_dir_syms) >= DELTA_MAX_CRYPTO_DIR:
                    self.store.log("DELTA_CRYPTO_DIR_CAP", f"{sym}: exchange+DB crypto {target_side.upper()} cap ({len(cry_same_dir_syms)}/{DELTA_MAX_CRYPTO_DIR}) reached", level="WARN", sym=sym)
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
            l1_depth = _fetch_delta_l1_depth(client, delta_sym)
            best_bid, best_ask = l1_depth["best_bid"], l1_depth["best_ask"]
            atr_val = _resolve_cfm_atr(cfm)
            sig_dict = {"side": cfm["side"], "confirmClose": cfm["entry_px"], "sl": cfm["sl_px"], "atr": atr_val, "confirmedAt": cfm["confirm_bar_ts"]}
            basis_cap = delta_basis_cap_pct(sym, float(cfm["entry_px"]), atr_val)
            enforce_risk_caps = bool(self.store.get_kv("enforce_risk_caps", True))
            plan, rsn = dz2.compute_order_plan(
                base_sym=sym, delta_sym=delta_sym, signal=sig_dict,
                prod=prod, equity_usd=eq, free_margin_usd=free, order_mode="maker",
                best_bid=best_bid, best_ask=best_ask,
                target_risk_usd=round(delta_target_inr / inr_rate, 4),
                max_risk_usd=round((DELTA_MAX_RISK_INR * min(1.35, max(1.0, size_mult))) / inr_rate, 4),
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
            stressed_risk = float(plan.get("stressed_risk_usd") if plan.get("stressed_risk_usd") is not None else plan["risk_usd"])
            if "RAY1D:" in sig_key or "BOS5M:" in sig_key:
                if min_lot_risk_exceeds_guard(stressed_risk, eq, inr_rate):
                    self.store.log("DELTA_VETO", f"{sym}: stressed risk ${stressed_risk:.3f} exceeds min-lot equity/INR guard (eq=${eq:.2f})", level="WARN", sym=sym)
                    return
            elif eq <= 0.0 or stressed_risk > float(eq) * DELTA_CATASTROPHE_MAX_EQ_PCT:
                self.store.log("DELTA_VETO", f"{sym}: stressed risk ${stressed_risk:.3f} exceeds {int(round(DELTA_CATASTROPHE_MAX_EQ_PCT * 100))}% equity guard (${max(0.0, eq) * DELTA_CATASTROPHE_MAX_EQ_PCT:.3f})", level="WARN", sym=sym)
                return
            arr0 = float(plan["entry_px"])
            init_sl0 = float(plan["sl_px"])
            init_r0 = abs(arr0 - init_sl0)
            if plan.get("risk_override"):
                self.store.log("DELTA_RISK_OVERRIDDEN", f"{sym}: {plan['risk_override']} (enforce_risk_caps=False)", level="WARN", sym=sym)
            ok_gate2, deny_rsn2 = self._is_delta_entry_allowed(sig_key, str(cfm.get("side") or ""))
            if not ok_gate2:
                self.store.log("DELTA_GATE_BLOCKED", f"{sym}: pre-submit {deny_rsn2}", level="WARN", sym=sym)
                return
            lev_resp = client.request("POST", f"/v2/products/{int(prod['id'])}/orders/leverage", body_obj={"leverage": int(plan["leverage"])})
            if not lev_resp.get("success"):
                self.store.log("DELTA_LEV_ERR", f"{sym} {delta_sym} leverage={plan['leverage']}x failed (order aborted!): {str(lev_resp)[:200]}", level="ERROR", sym=sym)
                if int(lev_resp.get("status") or 0) in (0, 429, 500, 502, 503, 504):
                    self._queue_retry("DELTA", sig_key, sym, delta_sym, cfm, f"lev:{_fmt_delta_err(lev_resp)}")
                return
            # Re-check switch/allowlist AFTER leverage network round-trip, immediately before POST /v2/orders
            ok_gate3, deny_rsn3 = self._is_delta_entry_allowed(sig_key, str(cfm.get("side") or ""))
            if not ok_gate3:
                self.store.log("DELTA_GATE_BLOCKED", f"{sym}: post-leverage {deny_rsn3}", level="WARN", sym=sym)
                return
            resp = client.request("POST", "/v2/orders", body_obj=plan["payload"])
            # Up to 2 passive retries if book flickered across post_only price in flight
            for r_step in (1, 2):
                if resp.get("success") or ("immediate_execution_post_only" not in str(resp.get("error") or "")):
                    break
                ok_gate_r, deny_rsn_r = self._is_delta_entry_allowed(sig_key, str(cfm.get("side") or ""))
                if not ok_gate_r:
                    self.store.log("DELTA_GATE_BLOCKED", f"{sym}: retry{r_step} {deny_rsn_r}", level="WARN", sym=sym)
                    return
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
                    max_risk_usd=round((DELTA_MAX_RISK_INR * min(1.25, max(1.0, size_mult))) / inr_rate, 4),
                    max_equity_pct=0.03,
                    tp_r=float(cfm.get("tp_r") or 6.0),
                    anchor_to_venue=True,
                    max_basis_pct=basis_cap,
                    allow_min_over_risk=(not enforce_risk_caps),
                )
                if plan2 is not None:
                    plan = plan2
                    if init_r0 > 1e-12 and abs(float(plan["entry_px"]) - arr0) > DELTA_LIMIT_REPEG_MAX_R * init_r0:
                        self.store.log("DELTA_VETO", f"{sym}: retry{r_step} px={plan['entry_px']} exceeds {DELTA_LIMIT_REPEG_MAX_R:.2f}R drift from arrival {arr0:.6g}", level="WARN", sym=sym)
                        return
                    stressed_risk2 = float(plan.get("stressed_risk_usd") if plan.get("stressed_risk_usd") is not None else plan["risk_usd"])
                    if "RAY1D:" in sig_key or "BOS5M:" in sig_key:
                        if min_lot_risk_exceeds_guard(stressed_risk2, eq, inr_rate):
                            self.store.log("DELTA_VETO", f"{sym}: retry{r_step} stressed risk ${stressed_risk2:.3f} exceeds min-lot equity/INR guard (eq=${eq:.2f})", level="WARN", sym=sym)
                            return
                    elif eq <= 0.0 or stressed_risk2 > float(eq) * DELTA_CATASTROPHE_MAX_EQ_PCT:
                        self.store.log("DELTA_VETO", f"{sym}: retry{r_step} stressed risk ${stressed_risk2:.3f} exceeds {int(round(DELTA_CATASTROPHE_MAX_EQ_PCT * 100))}% equity guard (${max(0.0, eq) * DELTA_CATASTROPHE_MAX_EQ_PCT:.3f})", level="WARN", sym=sym)
                        return
                    if plan.get("risk_override"):
                        self.store.log("DELTA_RISK_OVERRIDDEN", f"{sym}: retry{r_step} {plan['risk_override']} (enforce_risk_caps=False)", level="WARN", sym=sym)
                    ok_gate_r2, deny_rsn_r2 = self._is_delta_entry_allowed(sig_key, str(cfm.get("side") or ""))
                    if not ok_gate_r2:
                        self.store.log("DELTA_GATE_BLOCKED", f"{sym}: retry{r_step}-submit {deny_rsn_r2}", level="WARN", sym=sym)
                        return
                    resp = client.request("POST", "/v2/orders", body_obj=plan["payload"])
                else:
                    self.store.log("DELTA_VETO", f"{sym}: post_only retry {r_step} skipped ({rsn2})", level="WARN", sym=sym)
                    return
            ok = bool(resp.get("success"))
            if (not ok) and ("immediate_execution_post_only" in str(resp.get("error") or "") or int(resp.get("status") or 0) in (0, 429, 502, 503, 504)):
                self._queue_retry("DELTA", sig_key, sym, delta_sym, cfm, f"order:{_fmt_delta_err(resp)}")
            lat_s = max(0, int(time.time()) - (int(cfm["confirm_bar_ts"]) + _confirm_bar_sec(cfm)))
            l1_note = ""
            if l1_depth.get("microprice") is not None and l1_depth.get("obi") is not None:
                l1_note = f" mp={l1_depth['microprice']:.6g} obi={l1_depth['obi']:+.2f}"
            self.store.log("DELTA_ORDER" if ok else "DELTA_ERR", f"{sym} {delta_sym} ok={ok} px={plan['entry_px']} lev={plan['leverage']}x im={plan.get('im_pct', 0):.1f}% risk=${plan['risk_usd']:.3f}{l1_note} lat={lat_s}s resp={str(resp)[:200]}", level="INFO" if ok else "ERROR", sym=sym)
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
                    server_sl=float(plan["sl_px"]),
                    bos_tf=cfm.get("bos_tf"), bos_bars=cfm.get("bos_bars"),
                    risk_pct=cfm.get("risk_pct"), cost_r=cfm.get("cost_r"),
                    btc_r24h=cfm.get("btc_r24h"), btc_de233=cfm.get("btc_de233"),
                    size_mult=float(cfm.get("size_mult") if cfm.get("size_mult") is not None else 1.0),
                    filter_tags=cfm.get("filter_tags"),
                    mkt_imb_24h=cfm.get("mkt_imb_24h"),
                    opened_bar_ts=(int(cfm["confirm_bar_ts"]) // 1800) * 1800,
                    arrival_px=arr0,
                    initial_sl=init_sl0,
                )
        except Exception as exc:
            self.store.log("DELTA_EXC", f"{sym}: {exc}", level="ERROR", sym=sym)
        finally:
            if reserved_inflight and inflight_map is not None:
                inflight_map.pop(delta_sym, None)
            if reserved_inflight and inflight_sides is not None:
                inflight_sides.pop(delta_sym, None)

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
                atr = _resolve_cfm_atr(cfm)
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
                opp_pos = _find_opposite_mt5_pos(raw_poss, mt5_sym, cfm["side"])
                if opp_pos is not None:
                    self.store.log(
                        "MT5_VETO_OPPOSITE",
                        f"{sym} {mt5_sym}: opposite-side open pos ticket={getattr(opp_pos, 'ticket', 0)} blocks {str(cfm['side']).upper()} (CFT >=60s rule)",
                        level="WARN", sym=sym,
                    )
                    return
                open_risk = 0.0
                unknown_risk_cnt = 0
                for pos in raw_poss:
                    p_sl = logical_by_tk.get(str(getattr(pos, "ticket", "")), float(getattr(pos, "sl", 0.0) or 0.0))
                    if p_sl > 0.0:
                        p_side = "short" if int(getattr(pos, "type", 0)) == 1 else "long"
                        open_risk += _mt5_loss_usd(mt5, str(pos.symbol), p_side, float(pos.price_open), p_sl, float(pos.volume), mt5.symbol_info(pos.symbol))
                    else:
                        unknown_risk_cnt += 1
                for ord_p in raw_ords:
                    o_sl = float(getattr(ord_p, "sl", 0.0) or 0.0)
                    o_vol = float(getattr(ord_p, "volume_current", 0.0) or getattr(ord_p, "volume_initial", 0.0) or 0.0)
                    if o_vol > 0.0:
                        if o_sl > 0.0:
                            o_side = "short" if int(getattr(ord_p, "type", 0)) in (1, 3, 5, 7) else "long"
                            open_risk += _mt5_loss_usd(mt5, str(ord_p.symbol), o_side, float(ord_p.price_open), o_sl, o_vol, mt5.symbol_info(ord_p.symbol))
                        else:
                            unknown_risk_cnt += 1
                # R7: SL=0 unknown risk is ALWAYS a hard veto regardless of mt5_enforce_equity_cap mode
                if unknown_risk_cnt > 0:
                    self.store.log("MT5_VETO_UNKNOWN_RISK", f"{sym}: {unknown_risk_cnt} open MT5 pos/order(s) have SL=0 (hard fail-closed veto)", level="WARN", sym=sym)
                    return
                enforce_cap = bool(self.store.get_kv("mt5_enforce_equity_cap", True))
                if (open_risk + loss_1) > equity * 0.01:
                    if enforce_cap:
                        self.store.log("MT5_VETO_CAP", f"{sym}: open ${open_risk:.2f} + new ${loss_1:.2f} ({size_mode}) > 1% eq ${equity*0.01:.2f}", level="WARN", sym=sym)
                        return
                    self.store.log("MT5_CAP_BYPASSED", f"{sym}: operator free-margin mode (open ${open_risk:.2f} + new ${loss_1:.2f} > 1% eq ${equity*0.01:.2f}, free_margin OK)", level="INFO", sym=sym)
                trade_expert_e = bool(getattr(ai, "trade_expert", False)) and hasattr(mt5, "order_send")
                order_send_ms = int(time.time() * 1000)
                if not trade_expert_e:
                    res = place_market_order_via_gui(
                        symbol=mt5_sym, side=cfm["side"], lots=lots, sl=srv_sl, tp=live_tp,
                        comment="CG3058_Z2", digits=digits, vol_decimals=vol_dec,
                        expected_login=int(ai.login), mt5_mod=mt5,
                    )
                else:
                    ot_e = int(getattr(mt5, "ORDER_TYPE_SELL", 1) if is_s else getattr(mt5, "ORDER_TYPE_BUY", 0))
                    dev_e = min(2500, max(50, int(round(4.0 * spread_px / max(tick_sz, 1e-9)))))
                    res = mt5.order_send({
                        "action": int(getattr(mt5, "TRADE_ACTION_DEAL", 1)),
                        "symbol": mt5_sym,
                        "volume": float(lots),
                        "type": ot_e,
                        "price": float(fill_px),
                        "sl": float(srv_sl),
                        "tp": float(live_tp),
                        "deviation": dev_e,
                        "magic": 42010,
                        "comment": "CG3058_Z2",
                        "type_time": int(getattr(mt5, "ORDER_TIME_GTC", 0)),
                        "type_filling": _pick_filling_mode(mt5, inf),
                    })
                    rc_e = int(getattr(res, "retcode", -1) or -1) if res is not None else -1
                    if rc_e in (10026, 10027):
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
                    rec_fill = fill_px
                    rec_phase = "INITIAL"
                    vpid = str(getattr(res, "position", 0) or getattr(res, "order", 0) or "") or None
                    if trade_expert_e and hasattr(mt5, "positions_get"):
                        rb_poss = mt5.positions_get(symbol=mt5_sym) or ()
                        match_p = None
                        for rp in rb_poss:
                            if vpid and str(getattr(rp, "ticket", "")) == vpid:
                                match_p = rp; break
                        if match_p is None:
                            # R7: Strict match ONLY on (magic==42010, symbol, time_msc >= order_send_ms-2000, volume) — NEVER bind by recency!
                            for rp in rb_poss:
                                rp_magic = int(getattr(rp, "magic", -1) or -1)
                                rp_vol = float(getattr(rp, "volume", 0.0) or 0.0)
                                rp_ms = int(getattr(rp, "time_msc", 0) or 0) or (int(getattr(rp, "time", 0) or 0) * 1000)
                                if rp_magic == 42010 and abs(rp_vol - float(lots)) < 1e-6 and rp_ms >= (order_send_ms - 2000):
                                    match_p = rp; break
                        if match_p is not None:
                            vpid = str(getattr(match_p, "ticket", "") or vpid or "") or None
                            rec_fill = float(getattr(match_p, "price_open", fill_px) or fill_px)
                            srv_sl = float(getattr(match_p, "sl", srv_sl) or srv_sl)
                            if srv_sl <= 0.0:
                                self.store.log("MT5_READBACK_NO_SL", f"{sym} {mt5_sym} ticket={vpid} has SL=0 after native order_send!", level="ERROR", sym=sym)
                        else:
                            # R7: Leave unmatched fill PENDING_RECONCILE without binding to another position!
                            vpid = None
                            rec_phase = "PENDING_RECONCILE"
                            self.store.log("MT5_NATIVE_READBACK_UNVERIFIED", f"{sym} {mt5_sym}: no exact (magic,time,vol) match -> PENDING_RECONCILE", level="WARN", sym=sym)
                    tk_msc = int(getattr(tk, "time_msc", 0) or 0) or (int(getattr(tk, "time", 0) or 0) * 1000)
                    self.store.open_trade(
                        signal_key=f"MT5:{sig_key}", sym=sym, side=cfm["side"], venue="MT5_GUI", mode="LIVE",
                        entry_px=rec_fill, sl_px=live_sl, tp_px=live_tp, risk_usd=round(loss_1, 4),
                        venue_pos_id=vpid, trail_phase=rec_phase,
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
                    bal_u = next((float(x.get("balance") or 0.0) for x in (wb_a.get("result") or []) if x.get("asset_symbol") == "USD"), 0.0)
                    avail_u = next((float(x.get("available_balance") or 0.0) for x in (wb_a.get("result") or []) if x.get("asset_symbol") == "USD"), 0.0)
                    with self._lock:
                        self._trail_status["delta_eq_usd"] = round(bal_u, 4)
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
                        pos_sz = abs(float(pos.get("size") or 0.0))
                        restore_sl = (min(sl_cur, sl_orig) if sl_cur > 0.0 else sl_orig) if is_s else (max(sl_cur, sl_orig) if sl_cur > 0.0 else sl_orig)
                        safe_restore = (restore_sl > mark * 1.0005) if is_s else (restore_sl < mark * 0.9995)
                        tick_r = float((prods.get(delta_sym) or {}).get("tick_size") or 0.0)
                        pid_r = int(pos.get("product_id") or (prods.get(delta_sym) or {}).get("id") or 0)
                        if pos_sz > 0.0 and restore_sl > 0.0 and safe_restore and tick_r > 0.0 and pid_r > 0:
                            sl_r_str = str(rfn(restore_sl, tick_r))
                            res_sl = client.request(
                                "POST", "/v2/orders",
                                body_obj={
                                    "product_id": pid_r,
                                    "product_symbol": delta_sym,
                                    "size": int(round(pos_sz)),
                                    "side": close_side,
                                    "order_type": "market_order",
                                    "stop_order_type": "stop_loss_order",
                                    "stop_price": sl_r_str,
                                    "stop_trigger_method": "mark_price",
                                    "reduce_only": True,
                                    "client_order_id": f"z2d_sl_{sym}_{tid}_{now_i}",
                                },
                            )
                            if res_sl.get("success"):
                                sl_res_obj = res_sl.get("result") or {}
                                sl_ord = {
                                    "id": sl_res_obj.get("id") or f"sl_{tid}",
                                    "product_id": pid_r,
                                    "product_symbol": delta_sym,
                                    "stop_price": sl_r_str,
                                    "stop_trigger_method": "mark_price",
                                }
                                self.store.log("DELTA_SL_RESTORED", f"{delta_sym} auto-armed missing reduce-only SL @ {sl_r_str}", level="WARN", sym=sym)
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
                    # Sync exact exchange fill entry price & actual partial-fill risk_usd when transitioning out of LIMIT_OPEN
                    fill_ent = float(pos.get("entry_price") or 0.0)
                    pos_sz_fill = abs(float(pos.get("size") or 0.0))
                    cv_fill = float((prods.get(delta_sym) or {}).get("contract_value") or 0.0)
                    extra_ent: dict[str, Any] = {}
                    if str(r.get("trail_phase") or "") == "LIMIT_OPEN":
                        ent_changed = fill_ent > 0.0 and abs(fill_ent - ent) / max(ent, 1e-9) > 1e-5
                        if ent_changed:
                            dec_ent = float(r.get("arrival_px") or ent)
                            extra_ent["entry_px"] = fill_ent
                            ent = fill_ent
                            risk = abs(ent - sl_orig) or risk
                            cur_r = ((mark - ent) * sgn) / risk
                            if upnl_raw in (None, ""):
                                cur_usd = cur_r * risk_usd
                            is_txt = ""
                            if _qexec is not None and dec_ent > 0.0:
                                try:
                                    is_bps = float(_qexec.implementation_shortfall_bps(dec_ent, [fill_ent], [1.0], side=(-1 if is_s else 1)))
                                    if math.isfinite(is_bps):
                                        is_txt = f" IS={is_bps:+.1f}bps"
                                except Exception:
                                    pass
                            self.store.log("DELTA_FILL_SYNC", f"{delta_sym} limit filled @ {fill_ent:.6g}{is_txt} (db synced)", sym=sym)
                        if cv_fill > 0.0 and pos_sz_fill > 0.0:
                            actual_risk_usd = round(pos_sz_fill * cv_fill * abs(ent - sl_orig), 4)
                            if actual_risk_usd > 1e-9 and abs(actual_risk_usd - risk_usd) / max(risk_usd, 1e-9) > 0.02:
                                extra_ent["risk_usd"] = actual_risk_usd
                                risk_usd = actual_risk_usd
                                if upnl_raw in (None, ""):
                                    cur_usd = cur_r * risk_usd
                                self.store.log("DELTA_RISK_SYNC", f"{delta_sym} partial-fill risk synced to ${actual_risk_usd:.4f} (sz={pos_sz_fill:g})", sym=sym)
                    live_atr = self._latest_closed_atr(sym)
                    with self._lock:
                        ar_d = self.asset_rows.get(sym) or {}
                        cg_px = float(ar_d.get("closed_price") or 0.0)
                        fbp24_d = ar_d.get("fund_bp_24h")
                        fage_d = ar_d.get("fund_age_s")
                    if live_atr and live_atr > 0.0 and cg_px > 0.0 and (abs(mark - cg_px) / cg_px) > 0.005:
                        live_atr = live_atr * (mark / cg_px)
                    is_sp_live_d = "SP_EMA1597:" in str(r.get("signal_key") or "")
                    is_brk4h_live_d = "BRK4H:" in str(r.get("signal_key") or "")
                    is_vwap4h_live_d = "VWAP4H:" in str(r.get("signal_key") or "")
                    is_vwap6h_live_d = "VWAP6H:" in str(r.get("signal_key") or "")
                    is_ray1d_live_d = "RAY1D:" in str(r.get("signal_key") or "")
                    is_bos5m_live_d = "BOS5M:" in str(r.get("signal_key") or "")
                    if is_sp_live_d and (now_i - int(r.get("opened_ts") or now_i)) >= 5 * 86400:
                        self._log_throttled(f"SP_D_5D:{tid}", 3600, "SP_LIVE_TIME_5D", f"{delta_sym} SP_SMA2200 live trade open >=5d (manual/trail review; no auto market close)", level="WARN", sym=sym)
                    if is_brk4h_live_d and (now_i - int(r.get("opened_ts") or now_i)) >= BRK4H_MAX_HOLD_SEC:
                        self._log_throttled(f"B4_D_20D:{tid}", 3600, "BRK4H_LIVE_TIME_20D", f"{delta_sym} 4H S275 live trade open >=20d (manual review)", level="WARN", sym=sym)
                    if (is_vwap4h_live_d or is_vwap6h_live_d) and (now_i - int(r.get("opened_ts") or now_i)) >= VWAP4H_MAX_HOLD_SEC:
                        self._log_throttled(f"W9_D_20D:{tid}", 3600, "VWAP4H_LIVE_TIME_20D", f"{delta_sym} HTF W9B live trade open >=20d (manual review)", level="WARN", sym=sym)
                    if is_ray1d_live_d and (now_i - int(r.get("opened_ts") or now_i)) >= RAY1D_MAX_HOLD_SEC:
                        self._log_throttled(f"R1D_96H:{tid}", 3600, "RAY1D_LIVE_TIME_96H", f"{delta_sym} RAY1D live trade open >=96h (matched DRY horizon review)", level="WARN", sym=sym)
                    if is_bos5m_live_d and (now_i - int(r.get("opened_ts") or now_i)) >= BOS5M_MAX_HOLD_SEC:
                        self._log_throttled(f"B5M_48H:{tid}", 3600, "BOS5M_LIVE_TIME_48H", f"{delta_sym} BOS5M live trade open >=48h (matched 5M BOS horizon review)", level="WARN", sym=sym)
                    if is_bos5m_live_d:
                        new_sl, max_r, phase, improved = compute_step4r_trail(
                            side=str(r["side"]),
                            entry_px=ent,
                            sl_orig=float(r["sl_orig"]),
                            sl_cur=eff_sl,
                            fav_px=mark,
                            max_r_seen=float(r["max_r"]),
                            cur_px=mark,
                        )
                    elif is_fixed_exit_signal_key(str(r.get("signal_key") or "")):
                        fx_ph = "FIXED_2R" if (is_brk4h_live_d or is_vwap4h_live_d or is_vwap6h_live_d) else "FIXED_EXIT"
                        new_sl, max_r, phase, improved = eff_sl, max(float(r["max_r"]), ((ent - mark) if is_s else (mark - ent)) / risk), fx_ph, False
                    elif is_ray1d_live_d:
                        new_sl, max_r, phase, improved = compute_chand_trail(
                            side=side, entry_px=ent, sl_orig=sl_orig, sl_cur=eff_sl,
                            fav_px=mark, atr=live_atr, max_r_seen=float(r["max_r"]), cur_px=mark,
                            mult=RAY1D_CHAND_MULT, start_r=2.0, floor_r=0.50, pre_rungs=(),
                        )
                    else:
                        chand_kw_d = {"floor_r": 0.50, "pre_rungs": (), "fund_bp_24h": fbp24_d, "fund_age_s": fage_d} if is_sp_live_d else {}
                        new_sl, max_r, phase, improved = compute_chand_trail(
                            side=side, entry_px=ent, sl_orig=sl_orig, sl_cur=eff_sl,
                            fav_px=mark, atr=live_atr, max_r_seen=float(r["max_r"]), cur_px=mark,
                            **chand_kw_d,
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

                    tp_sp_raw = tp_ord.get("stop_price") if tp_ord else None
                    if tp_sp_raw not in (None, ""):
                        try:
                            tp_ex = float(tp_sp_raw)
                            if tp_ex > 0.0 and abs(tp_ex - float(r.get("tp_px") or 0.0)) > 1e-12:
                                extra_ent["tp_px"] = tp_ex
                        except Exception:
                            pass
                    self.store.update_live_trade_state(
                        tid, sl_cur=final_sl, server_sl=final_sl, max_r=round(max_r, 4),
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
                    # 2. Tight non-chasing L1 auto-repeg inside first 180s if resting post_only drifted >=2 ticks & <=0.35R from immutable arrival
                    elif fully_unfilled and 0 <= age_s < DELTA_LIMIT_REPEG_SEC and risk > 1e-12 and hasattr(client, "get_public"):
                        arr_px = float(r.get("arrival_px") or ent)
                        init_sl = float(r.get("initial_sl") or sl_orig)
                        init_risk = abs(arr_px - init_sl) if abs(arr_px - init_sl) > 1e-12 else risk
                        bb, ba = _fetch_delta_l1_quotes(client, delta_sym)
                        tick = float((prods.get(delta_sym) or {}).get("tick_size") or 0.0)
                        cur_lim = float(ent_ord.get("limit_price") or ent)
                        target_px = float(ba or 0.0) if is_s else float(bb or 0.0)
                        new_lim_cand = str(rfn(target_px, tick)) if (target_px > 0.0 and tick > 0.0) else ""
                        if bb and ba and new_lim_cand:
                            if is_s and float(new_lim_cand) <= float(bb):
                                new_lim_cand = str(rfn(float(bb) + tick, tick))
                            elif (not is_s) and float(new_lim_cand) >= float(ba):
                                new_lim_cand = str(rfn(float(ba) - tick, tick))
                        if (
                            bb and ba and new_lim_cand and tick > 0.0
                            and abs(float(new_lim_cand) - cur_lim) >= 2.0 * tick
                            and abs(float(new_lim_cand) - arr_px) <= DELTA_LIMIT_REPEG_MAX_R * init_risk
                        ):
                            new_lim_str = new_lim_cand
                            new_ent = float(new_lim_str)
                            tp_r_cur = (((float(r["tp_px"]) - ent) * sgn) / risk) if risk > 1e-12 else 6.0
                            if not (1.0 <= tp_r_cur <= 20.0):
                                tp_r_cur = 6.0
                            new_sl_str = str(rfn(new_ent - sgn * init_risk, tick))
                            new_tp_str = str(rfn(new_ent + sgn * tp_r_cur * init_risk, tick))
                            del_r = client.request("DELETE", "/v2/orders", body_obj={"id": ent_oid_i, "product_id": ent_pid_i})
                            if del_r.get("success"):
                                del_obj = del_r.get("result") or {}
                                if isinstance(del_obj, dict) and del_obj.get("unfilled_size") is not None:
                                    rem_sz = int(round(float(del_obj["unfilled_size"])))
                                elif isinstance(del_obj, dict) and del_obj.get("filled_size") is not None:
                                    rem_sz = int(round(ord_sz - float(del_obj["filled_size"])))
                                else:
                                    # Fail closed on ambiguous cancel: defer re-peg to next position/order reconciliation
                                    self.store.log(
                                        "DELTA_REPEG_CANCEL_UNCONFIRMED",
                                        f"{delta_sym} oid={ent_oid_i} cancel returned no fill/unfilled evidence; deferring re-peg until readback",
                                        level="WARN", sym=sym,
                                    )
                                    continue
                                if rem_sz <= 0:
                                    self.store.log("DELTA_REPEG_ALREADY_FILLED", f"{delta_sym} oid={ent_oid_i} filled during cancel; skipping repost", sym=sym)
                                    continue
                                rep_body = {
                                    "product_id": ent_pid_i,
                                    "product_symbol": delta_sym,
                                    "size": rem_sz,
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
                                # Recheck live switch/allowlist immediately before replacement POST on re-peg
                                orig_sk = str(r.get("signal_key") or "").removeprefix("DELTA:")
                                ok_rp, deny_rp = self._is_delta_entry_allowed(orig_sk, side)
                                if not ok_rp:
                                    if rem_sz < int(round(ord_sz)):
                                        self.store.log("DELTA_REPEG_PARTIAL_FILL_HOLD", f"{delta_sym} switch off ({deny_rp}) with partial fill ({ord_sz - rem_sz:g}/{ord_sz:g}); holding for readback", level="WARN", sym=sym)
                                        continue
                                    self.store.close_trade(
                                        tid, exit_px=None, exit_reason="REPEG_ABORTED",
                                        realized_r=0.0, realized_usd=0.0, trail_phase="REPEG_ABORTED", closed_ts=now_i,
                                    )
                                    self.store.log("DELTA_GATE_BLOCKED", f"{delta_sym} re-peg blocked ({deny_rp}); order cancelled cleanly", level="WARN", sym=sym)
                                    out["closed"] += 1
                                    continue
                                rep_r = client.request("POST", "/v2/orders", body_obj=rep_body)
                                retry_bound_ok = True
                                if (not rep_r.get("success")) and "immediate_execution_post_only" in str(rep_r.get("error") or ""):
                                    bb2, ba2 = _fetch_delta_l1_quotes(client, delta_sym)
                                    t2 = (float(ba2) + tick) if (is_s and ba2) else ((float(bb2) - tick) if ((not is_s) and bb2) else (new_ent + (-sgn * tick)))
                                    new_lim_str = str(rfn(t2, tick))
                                    new_ent = float(new_lim_str)
                                    if abs(new_ent - arr_px) > DELTA_LIMIT_REPEG_MAX_R * init_risk:
                                        retry_bound_ok = False
                                        if rem_sz < int(round(ord_sz)):
                                            self.store.log("DELTA_REPEG_PARTIAL_FILL_HOLD", f"{delta_sym} fallback out-of-bound with partial fill ({ord_sz - rem_sz:g}/{ord_sz:g}); holding for readback", level="WARN", sym=sym)
                                            continue
                                        self.store.close_trade(
                                            tid, exit_px=None, exit_reason="REPEG_ABORTED",
                                            realized_r=0.0, realized_usd=0.0, trail_phase="REPEG_ABORTED", closed_ts=now_i,
                                        )
                                        self.store.log(
                                            "DELTA_REPEG_BOUND_ABORT",
                                            f"{delta_sym} cancelled {ent_oid_i}: post-only fallback {new_lim_str} exceeds {DELTA_LIMIT_REPEG_MAX_R:.2f}R from arrival {arr_px:.6g}",
                                            level="WARN", sym=sym,
                                        )
                                        out["closed"] += 1
                                        continue
                                    new_sl_str = str(rfn(new_ent - sgn * init_risk, tick))
                                    new_tp_str = str(rfn(new_ent + sgn * tp_r_cur * init_risk, tick))
                                    rep_body.update({
                                        "limit_price": new_lim_str,
                                        "bracket_stop_loss_price": new_sl_str,
                                        "bracket_take_profit_price": new_tp_str,
                                        "client_order_id": f"z2d_{sym}_{tid}_r{age_s}p",
                                    })
                                    rep_r = client.request("POST", "/v2/orders", body_obj=rep_body)
                                if retry_bound_ok and rep_r.get("success"):
                                    new_oid = str((rep_r.get("result") or {}).get("id") or "")
                                    self.store.update_live_trade_state(
                                        tid, entry_px=new_ent, sl_orig=float(new_sl_str), sl_cur=float(new_sl_str),
                                        tp_px=float(new_tp_str), sl_order_id=new_oid,
                                        realized_r=0.0, realized_usd=0.0, trail_phase="LIMIT_OPEN", last_sync_ts=now_i,
                                    )
                                    self.store.log("DELTA_LIMIT_REPEG", f"{delta_sym} oid={ent_oid_i}->{new_oid} lim {cur_lim:.6g}->{new_lim_str} SL={new_sl_str} TP={new_tp_str} (age={age_s}s arr={arr_px:.6g})", sym=sym)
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
                        is_sp_live_m = "SP_EMA1597:" in str(r.get("signal_key") or "")
                        is_brk4h_live_m = "BRK4H:" in str(r.get("signal_key") or "")
                        is_vwap4h_live_m = "VWAP4H:" in str(r.get("signal_key") or "")
                        is_vwap6h_live_m = "VWAP6H:" in str(r.get("signal_key") or "")
                        if is_sp_live_m and (now_i - int(r.get("opened_ts") or now_i)) >= 5 * 86400:
                            self._log_throttled(f"SP_M_5D:{tid}", 3600, "SP_LIVE_TIME_5D", f"{pos.symbol} SP_SMA2200 live trade open >=5d (manual/trail review; no auto market close)", level="WARN", sym=sym)
                        if is_brk4h_live_m and (now_i - int(r.get("opened_ts") or now_i)) >= BRK4H_MAX_HOLD_SEC:
                            self._log_throttled(f"B4_M_20D:{tid}", 3600, "BRK4H_LIVE_TIME_20D", f"{pos.symbol} 4H S275 live trade open >=20d (manual review)", level="WARN", sym=sym)
                        if (is_vwap4h_live_m or is_vwap6h_live_m) and (now_i - int(r.get("opened_ts") or now_i)) >= VWAP4H_MAX_HOLD_SEC:
                            self._log_throttled(f"W9_M_20D:{tid}", 3600, "VWAP4H_LIVE_TIME_20D", f"{pos.symbol} HTF W9B live trade open >=20d (manual review)", level="WARN", sym=sym)
                        if is_fixed_exit_signal_key(str(r.get("signal_key") or "")):
                            fx_ph_m = "FIXED_2R" if (is_brk4h_live_m or is_vwap4h_live_m or is_vwap6h_live_m) else "FIXED_EXIT"
                            new_logical_sl, max_r, phase, improved = logical_sl, max(float(r["max_r"]), cur_r), fx_ph_m, False
                        else:
                            with self._lock:
                                ar_m = self.asset_rows.get(sym) or {}
                                fbp24_m = ar_m.get("fund_bp_24h")
                                fage_m = ar_m.get("fund_age_s")
                            chand_kw_m = {"floor_r": 0.50, "pre_rungs": (), "fund_bp_24h": fbp24_m, "fund_age_s": fage_m} if is_sp_live_m else {}
                            new_logical_sl, max_r, phase, improved = compute_chand_trail(
                                side=side, entry_px=ent, sl_orig=sl_orig, sl_cur=logical_sl,
                                fav_px=bid_px, atr=self._latest_closed_atr(sym), max_r_seen=float(r["max_r"]), cur_px=bid_px,
                                **chand_kw_m,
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
        # R5: Hoist BTC refresh synchronously BEFORE ThreadPoolExecutor so ALL alts see the exact same immutable closed-bar BTC snapshot!
        btc_meta = next((m for m in self.assets if str(m.get("sym") or "").upper() == "BTC"), None)
        other_assets = [m for m in self.assets if m is not btc_meta]
        if btc_meta is not None:
            try:
                ev_b = self._refresh_asset_live(btc_meta)
                with self._lock:
                    self.asset_rows[btc_meta["sym"]] = ev_b
                if ev_b.get("price"):
                    prices[btc_meta["sym"]] = {
                        "open": float(ev_b.get("closed_open") or ev_b["price"]),
                        "high": float(ev_b.get("closed_high") or ev_b["high"]),
                        "low": float(ev_b.get("closed_low") or ev_b["low"]),
                        "close": ev_b["price"],
                        "bar_ts": int(ev_b.get("last_bar_ts") or 0),
                        "obs_ts": int(time.time()),
                        "atr": ev_b.get("atr"), "atr_h4": ev_b.get("h4_atr"),
                        "fund_bp_24h": ev_b.get("fund_bp_24h"),
                        "fund_age_s": ev_b.get("fund_age_s"),
                    }
                self._record_bar_snapshot(ev_b)
                batch_results.append((ev_b, btc_meta))
            except Exception as exc:
                err_cnt += 1
                poll_err_syms.append(btc_meta["sym"])
                poll_err_sample = (str(exc).strip() or type(exc).__name__)[:160]
        with ThreadPoolExecutor(max_workers=12) as ex:
            futs = {ex.submit(self._refresh_asset_live, meta): meta for meta in other_assets}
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
                            "open": float(ev.get("closed_open") or ev["price"]),
                            "high": float(ev.get("closed_high") or ev["high"]),
                            "low": float(ev.get("closed_low") or ev["low"]),
                            "close": ev["price"],
                            "bar_ts": int(ev.get("last_bar_ts") or 0),
                            "obs_ts": int(time.time()),
                            "atr": ev.get("atr"), "atr_h4": ev.get("h4_atr"),
                            "fund_bp_24h": ev.get("fund_bp_24h"),
                            "fund_age_s": ev.get("fund_age_s"),
                        }
                    self._record_bar_snapshot(ev)
                    batch_results.append((ev, meta))
                except Exception as exc:
                    err_cnt += 1
                    poll_err_syms.append(meta["sym"])
                    if not poll_err_sample:
                        poll_err_sample = (str(exc).strip() or type(exc).__name__)[:160]
        # Update existing open trades FIRST so observable exits/BE-locks/breach latches take effect before new admission!
        if prices:
            self.store.update_open_trades_step3(prices)
        # Deterministic cohort ranking (strongest Z*VolZ setups first, sym tie-break — never random as_completed order!)
        batch_results.sort(
            key=lambda pair: (
                1 if pair[0].get("confirmed") else 0,
                *signal_rank_score(pair[0].get("confirmed") or {}, pair[0]),
                pair[1].get("sym", ""),
            ),
            reverse=True,
        )
        only_sp = bool(self.store.get_kv("sp_ema1597_only_mode", False))
        # Global Core-6 priority queue pass (S8 -> S1 -> S6 -> S4 -> S5 -> S7) before demoted watch lanes (S3, S2)
        if not only_sp:
            for ev, meta in batch_results:
                self._maybe_dispatch_signal(ev, meta)
                self._maybe_dispatch_ct_long(ev, meta)
                self._maybe_dispatch_fund_z(ev, meta)
                self._maybe_dispatch_h4_bidir(ev, meta)
                self._maybe_dispatch_perpdisc(ev, meta)
        for ev, meta in batch_results:
            self._maybe_dispatch_comm7(ev, meta)
        for ev, meta in batch_results:
            self._maybe_dispatch_sp_ema1597(ev, meta)
        for ev, meta in batch_results:
            self._maybe_dispatch_nest4h1h(ev, meta)
        for ev, meta in batch_results:
            self._maybe_dispatch_vwap6h(ev, meta)
        for ev, meta in batch_results:
            self._maybe_dispatch_tl4h(ev, meta)
        for ev, meta in batch_results:
            self._maybe_dispatch_fib_gp(ev, meta)
        # Demoted S3 / S2 watch-only shadow lanes (excluded from Core 6 heat & $5K equity)
        for ev, meta in batch_results:
            self._maybe_dispatch_vwap4h(ev, meta)
            self._maybe_dispatch_brk4h(ev, meta)
        # Core-9 Upgrade SHADOW_DRY_ONLY lanes (9 Pullback Short, 10 BTC Catch-Up, 11 Vol Breakdown)
        for ev, meta in batch_results:
            self._maybe_dispatch_pb_short(ev, meta)
            self._maybe_dispatch_btc_lag(ev, meta)
            self._maybe_dispatch_volexp(ev, meta)
        # Isolated orthogonal Sniper alpha shadow forward collector (08-sniper Hurst + OU + 72h Volume-Profile)
        if not only_sp:
            for ev, meta in batch_results:
                self._maybe_dispatch_ou_poc(ev, meta)
                self._maybe_dispatch_oi_trap(ev, meta)
        if err_cnt > 0:
            sym_list = ",".join(sorted(poll_err_syms)[:8]) + ("..." if err_cnt > 8 else "")
            self._log_throttled(
                "POLL_ERR_BATCH", 30, "POLL_ERR",
                f"{err_cnt}/{len(self.assets)} assets failed ({sym_list}): {poll_err_sample}",
                level="WARN",
            )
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

    def _lane_mode_label(self, kv_key: str) -> str:
        """Return consistent UI/telemetry execution mode badge for any KV-controlled HTF lane."""
        lane_on = bool(self.store.get_kv(kv_key, False))
        delta_on = bool(self.store.get_kv("delta_exec_enabled", False))
        mt5_on = bool(self.store.get_kv("mt5_exec_enabled", False))
        if lane_on and delta_on and mt5_on:
            return "LIVE_DELTA+MT5"
        if lane_on and delta_on:
            return "LIVE_DELTA"
        if lane_on and mt5_on:
            return "LIVE_MT5"
        return "SHADOW_DRY_ONLY"

    def status_payload(self) -> dict[str, Any]:
        # Resolve causal BTC EWMA94 outside _lock so stale-gap HTTP fallback never stalls lock readers
        ew94_cur = self._get_btc_ewma94_pct()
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
                r["layout_tag"] = m.get("layout_tag") or "BF"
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
            sym_set = {m["sym"].upper() for m in self.assets}
            bf_brk4h_sz = len(BRK4H_SHADOW_SYMS & sym_set)
            bf_nest_sz = len(NEST_SHADOW_SYMS & sym_set)
            comm7_sz = len(BF_COMM_7 & sym_set)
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
                "ray_day_exec_enabled": bool(self.store.get_kv("ray_day_exec_enabled", False)),
                "bos5m_exec_enabled": bool(self.store.get_kv("bos5m_exec_enabled", False)),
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
                    "sp_ema1597_only_mode": bool(self.store.get_kv("sp_ema1597_only_mode", False)),
                },
                "market_liq_regime": self._market_liq_regime(now_ts=now_i),
                "live_ledger": self.store.snapshot_live_ledger(),
                "paper_5k": self.store.paper_5k_snapshot(now_ts=now_i, persist=False, check_stale_marks=True),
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
                "ray1d_status": {
                    "model": RAY1D_MODEL,
                    "legs": ["REJ_15M_BOS", "REC_30M_BRK"],
                    "side": "SHORT",
                    "regime": "4H_BEAR_AND_BTC_ETH_BEAR",
                    "live_enabled": bool(self.store.get_kv("ray_day_exec_enabled", False)),
                    "mode": (
                        "LIVE_DELTA"
                        if (bool(self.store.get_kv("ray_day_exec_enabled", False)) and bool(self.store.get_kv("delta_exec_enabled", False)))
                        else "SHADOW_DRY_ONLY"
                    ),
                    "live_delta_max_conc": RAY1D_LIVE_DELTA_MAX_CONC,
                    "delta_global_max_conc": DELTA_GLOBAL_MAX_CONC,
                    "delta_max_hard_slots": DELTA_MAX_HARD_SLOTS,
                    "delta_risk_inr_band": [DELTA_MIN_RISK_INR, DELTA_MAX_RISK_INR],
                    "sync_min_others": RAY1D_SYNC_MIN_OTHERS,
                    "sync_win_sec": RAY1D_SYNC_WIN_SEC,
                    "climax_mult": RAY1D_CLIMAX_MULT,
                    "tp_r": RAY1D_TP_R,
                    "exit_rule": "CHAND_2.5ATR_TP5R (SYNC>=2 in 4h, CLIMAX+BEAR_DELTA 1.25x, BTC+ETH<4H_E233, SL>=1.0%, floor +0.50R @ +2.0R)",
                    "verdict": "F6_D60_SYNC2_CLM125_N225_WR54_PF255_NET178R_OOS63R_OPF215_MDD18R_SH305_DSR85",
                },
                "bos5m_status": {
                    "model": BOS5M_MODEL,
                    "side": "SHORT",
                    "regime": "4H_BEAR_EDGE_PASS",
                    "live_enabled": bool(self.store.get_kv("bos5m_exec_enabled", False)),
                    "mode": (
                        "LIVE_DELTA"
                        if (bool(self.store.get_kv("bos5m_exec_enabled", False)) and bool(self.store.get_kv("delta_exec_enabled", False)))
                        else "SHADOW_DRY_ONLY"
                    ),
                    "live_delta_max_conc": BOS5M_LIVE_DELTA_MAX_CONC,
                    "tp_r": BOS5M_TP_R,
                    "exit_rule": "STEP4R_8R (+2.0R->+0.35R, +2.5R->+1.50R, +3.5R->+2.50R, TP 8.0R | D60 S|BEAR C4: PF 1.22 +61.2R | 407a C8: PF 1.25 +193.1R DSR 74.3%)",
                    "verdict": "BOS5M_Z175_S_BEAR_STEP4R_8R_D60_PF122_NET61R_OOS34R",
                },
                "orb1230_status": {
                    "model": ORB1230_MODEL,
                    "live_enabled": False,
                    "mode": "SHADOW_DRY_ONLY",
                    "max_conc": ORB1230_MAX_CONC,
                    "min_sl_pct": ORB1230_MIN_SL_PCT,
                    "tp_r": ORB1230_TP_R,
                    "chand_mult": ORB1230_CHAND_MULT,
                    "exit_rule": "Short-in-Bear + SL>=1.0% only | CHAND 2.5x ATR30 @ +2.0R (floor +0.50R), TP 8.0R (D60 C4 +112.3R OOS +42.5R PF 1.12); Longs Watch-Only",
                    "verdict": "SHADOW_D60_S_BEAR_SL1_CH25_8R_PF112_NET112R_OOS43R",
                },
                "sp_ema1597_status": {
                    "model": SP_EMA1597_MODEL,
                    "trend_filter": f"SMA{SP_SMA_SPAN} (45.8d)",
                    "span": SP_SMA_SPAN,
                    "live_enabled": bool(self.store.get_kv("sp_ema1597_exec_enabled", False)),
                    "mode": self._lane_mode_label("sp_ema1597_exec_enabled"),
                    "universe_size": len(SP_EMA1597_SYMS_19),
                    "max_conc": SP_EMA1597_MAX_CONC,
                    "live_delta_max_conc": SP_LIVE_DELTA_MAX_CONC,
                    "live_mt5_syms": sorted(SP_LIVE_MT5_SYMS),
                    "tp_r": SP_EMA1597_TP_R,
                    "exit_rule": "CHAND_3.25ATR_TP6 (no 1.5R lock, >=2.0R trail 3.25xATR30, floor +0.35R, 7d alert on live / close on DRY)",
                    "oi_cf_gate": "S oi_c4_cf<=-0.5% | L oi_c4_cf<=0.0%",
                    "btc_dist_ema1597_pct": round(self._sp_btc_dist_map[max(self._sp_btc_dist_map)], 2) if self._sp_btc_dist_map else None,
                    "polls": int(self._fapi_sp_polls),
                    "last_err": self._fapi_sp_last_err,
                    "watches_active": sum(1 for r in rows if r.get("sp_watch")),
                    "verdict": "LIVE_SMA2200_PURE_OI_CHAND8_25A_C8_542D_316R_PF194_DSR95_ALL33_DSR85",
                },
                "brk4h_status": {
                    "model": BRK4H_MODEL,
                    "trend_filter": f"SMA{BRK4H_SMA_SPAN} (45.8d on 4H)",
                    "span": BRK4H_SMA_SPAN,
                    "z_win": BRK4H_Z_WIN,
                    "z_min": BRK4H_Z_MIN,
                    "ttl": BRK4H_TTL,
                    "live_enabled": bool(self.store.get_kv("brk4h_exec_enabled", False)),
                    "mode": self._lane_mode_label("brk4h_exec_enabled"),
                    "universe_size": bf_brk4h_sz,
                    "max_conc": BRK4H_MAX_CONC,
                    "live_delta_max_conc": BRK4H_LIVE_DELTA_MAX_CONC,
                    "live_mt5_syms": sorted(SP_LIVE_MT5_SYMS),
                    "tp_r": BRK4H_TP_R,
                    "sl_atr_mult": BRK4H_SL_ATR_MULT,
                    "exit_rule": "FIXED_2R (multi-watch, consT vol_cf>vol_sp, rng<=5%, TTL=6, CD12 loss, 20d max)",
                    "loss_cooldown_sec": BRK4H_LOSS_COOLDOWN_SEC,
                    "core6_member": False,
                    "demoted": True,
                    "watches_active": sum(1 for r in rows if r.get("brk4h_watch")),
                    "verdict": "SHADOW_4H_S275_CD12_ALL33_542D_C8_130R_DD16R_SH249_Q66",
                },
                "vwap4h_status": {
                    "model": VWAP4H_MODEL,
                    "trend_filter": f"SMA{VWAP4H_SMA_SPAN} (45.8d on 4H)",
                    "span": VWAP4H_SMA_SPAN,
                    "z_win": VWAP4H_Z_WIN,
                    "z_min": VWAP4H_Z_MIN,
                    "vwap_band": f"[{VWAP4H_VZ_MIN:.1f},{VWAP4H_VZ_MAX:.1f})SD",
                    "brk_band_pct": f"[{VWAP4H_BRK_MIN_PCT:.2f}%,{VWAP4H_BRK_MAX_PCT:.2f}%]",
                    "ttl": VWAP4H_TTL,
                    "live_enabled": bool(self.store.get_kv("vwap4h_exec_enabled", False)),
                    "mode": self._lane_mode_label("vwap4h_exec_enabled"),
                    "universe_size": bf_brk4h_sz,
                    "max_conc": VWAP4H_MAX_CONC,
                    "live_delta_max_conc": VWAP4H_LIVE_DELTA_MAX_CONC,
                    "live_mt5_syms": sorted(SP_LIVE_MT5_SYMS),
                    "tp_r": VWAP4H_TP_R,
                    "sl_atr_mult": VWAP4H_SL_ATR_MULT,
                    "exit_rule": "FIXED_3R (UTC VWAP[1,2.5)SD, brk[0.25,1.50]%, BF7>=0, OI1d<0, D-1 EWMA94<=2.45%, sp_sqz_on, 20d max)",
                    "vwap_anchor": "UTC_00",
                    "ewma94_gate_enabled": bool(self.store.get_kv("ewma94_gate_enabled", True)),
                    "ewma94_q75_pct": float(self.store.get_kv("ewma94_q75_pct", EWMA94_BTC_Q75_PCT)),
                    "btc_ewma94_pct": ew94_cur,
                    "btc_ewma94_regime": (
                        "WARMUP"
                        if ew94_cur is None
                        else ("HIGH_VOL_Q75" if ew94_cur > float(self.store.get_kv("ewma94_q75_pct", EWMA94_BTC_Q75_PCT)) else "NORMAL")
                    ),
                    "vwap4h_sqz_gate_enabled": bool(self.store.get_kv("vwap4h_sqz_gate_enabled", True)),
                    "core6_member": False,
                    "demoted": True,
                    "watches_active": sum(1 for r in rows if r.get("vwap4h_watch")),
                    "verdict": "SHADOW_4H_W9B_3R_ALL33_542D_RAW407_MU054R_C8_97R_DSR49_PLACEBO_P0004",
                },
                "vwap6h_status": {
                    "model": VWAP6H_MODEL,
                    "trend_filter": f"SMA{VWAP6H_SMA_SPAN} (45.8d on 6H)",
                    "span": VWAP6H_SMA_SPAN,
                    "z_win": VWAP6H_Z_WIN,
                    "z_min": VWAP4H_Z_MIN,
                    "vwap_band": f"[{VWAP4H_VZ_MIN:.1f},{VWAP4H_VZ_MAX:.1f})SD",
                    "brk_band_pct": f"[{VWAP4H_BRK_MIN_PCT:.2f}%,{VWAP4H_BRK_MAX_PCT:.2f}%]",
                    "ttl": VWAP4H_TTL,
                    "live_enabled": bool(self.store.get_kv("vwap6h_exec_enabled", False)),
                    "mode": self._lane_mode_label("vwap6h_exec_enabled"),
                    "universe_size": bf_brk4h_sz,
                    "max_conc": VWAP6H_MAX_CONC,
                    "tp_r": VWAP6H_TP_R,
                    "sl_atr_mult": VWAP4H_SL_ATR_MULT,
                    "exit_rule": "FIXED_2R (6H UTC VWAP[1,2.5)SD, brk[0.25,1.50]%, BF7>=0, OI1d<0, D-1 EWMA94<=2.45%, 20d max)",
                    "vwap_anchor": "UTC_00",
                    "ewma94_gate_enabled": bool(self.store.get_kv("ewma94_gate_enabled", True)),
                    "ewma94_q75_pct": float(self.store.get_kv("ewma94_q75_pct", EWMA94_BTC_Q75_PCT)),
                    "btc_ewma94_pct": ew94_cur,
                    "btc_ewma94_regime": (
                        "WARMUP"
                        if ew94_cur is None
                        else ("HIGH_VOL_Q75" if ew94_cur > float(self.store.get_kv("ewma94_q75_pct", EWMA94_BTC_Q75_PCT)) else "NORMAL")
                    ),
                    "watches_active": sum(1 for r in rows if r.get("vwap6h_watch")),
                    "verdict": "SHADOW_6H_W9B_ALL33_542D_RAW275_WR58_PF230_C8_76R_SH221_PLACEBO_P0000",
                },
                "tl4h_status": {
                    "model": TL4H_MODEL,
                    "trend_filter": f"SMA{TL4H_SMA_SPAN} (45.8d on 6H)",
                    "piv_k": TL4H_PIV_K,
                    "min_sep": TL4H_MIN_SEP,
                    "max_age": TL4H_MAX_AGE,
                    "liq_win": TL4H_LIQ_WIN,
                    "z_min": TL4H_Z_MIN,
                    "live_enabled": bool(self.store.get_kv("tl4h_exec_enabled", False)),
                    "mode": self._lane_mode_label("tl4h_exec_enabled"),
                    "universe_size": bf_brk4h_sz,
                    "max_conc": TL4H_MAX_CONC,
                    "live_delta_max_conc": TL4H_LIVE_DELTA_MAX_CONC,
                    "live_mt5_syms": sorted(SP_LIVE_MT5_SYMS),
                    "tp_r": TL4H_TP_R,
                    "sl_atr_mult": TL4H_SL_ATR_MULT,
                    "exit_rule": "FIXED_25R (6H->6H TL_BRK + SMA183 + Liq6 Z>1.25 + E4_SLP + Long prem24>=-2bp + OI1d<0, 20d max)",
                    "watches_active": sum(1 for r in rows if r.get("tl4h_watch")),
                    "verdict": "LIVE_6H_TL_BRK_L5_CRY_6H_E4_P2_BF32_N866_WR54_PF162_NET245R_FIXED25R",
                },
                "nest4h1h_status": {
                    "model": NEST_MODEL,
                    "trend_filter": f"EMA{NEST_INN_EMA_SPAN} (9.7d on 1H)",
                    "outer_tf": "4H (piv_k=3, max_age=160)",
                    "inner_tf": "1H (piv_k=3, max_age=140, steep>=1.5x)",
                    "liq_win": NEST_LIQ_WIN,
                    "z_min": NEST_Z_MIN,
                    "live_enabled": bool(self.store.get_kv("nest4h1h_exec_enabled", False)),
                    "mode": self._lane_mode_label("nest4h1h_exec_enabled"),
                    "universe_size": bf_nest_sz,
                    "max_conc": NEST_MAX_CONC,
                    "live_delta_max_conc": NEST_LIVE_DELTA_MAX_CONC,
                    "live_mt5_syms": sorted(SP_LIVE_MT5_SYMS),
                    "tp_r": NEST_TP_R,
                    "sl_atr_mult": NEST_SL_ATR_MULT,
                    "exit_rule": "FIXED_3R (Nested 4H_OUT/1H_INN + EMA233 + Liq24 Z>1.25 + BF7>=0 + OI1d<0, 10d max)",
                    "watches_active": sum(1 for r in rows if r.get("nest_watch")),
                    "verdict": "LIVE_NEST_4H1H_E233_CRY252_18M_N700_201R_20BP_123R_DSR78_ALL33_83R_P0016",
                },
                "fib_gp_status": {
                    "model": FIB_GP_MODEL,
                    "trend_filter": f"4H EMA{FIB_GP_EMA_SPAN} Bear + slope5<0",
                    "piv_k": FIB_GP_PIV_K,
                    "live_enabled": bool(self.store.get_kv("fib_gp_exec_enabled", False)),
                    "mode": "SHADOW_DRY_ONLY",
                    "universe_size": len(BF_CRYPTO_32 & sym_set),
                    "max_conc": FIB_GP_MAX_CONC,
                    "tp_r": FIB_GP_TP_R,
                    "exit_rule": "Chandelier 2.0xATR @+2.5R, floor 0.0R, 7d max",
                    "watches_active": sum(1 for r in rows if r.get("fib_gp_watch")),
                    "verdict": "SHADOW_V7_FIB_GP_BF32_N396_PF120_CORR023_CALMAR1022",
                },
                "comm7_status": {
                    "model": COMM7_MODEL,
                    "trend_filter": f"4H EMA{COMM7_EMA_SPAN} (Binance-only #liq_kline)",
                    "z_win": COMM7_Z_WIN,
                    "z_min": COMM7_Z_MIN,
                    "live_enabled": bool(self.store.get_kv("comm7_exec_enabled", False)),
                    "mode": "SHADOW_DRY_ONLY",
                    "universe_size": comm7_sz,
                    "max_conc": COMM7_MAX_CONC,
                    "tp_r": COMM7_TP_R,
                    "exit_rule": "FIXED_3R (Binance-only #liq_kline z36>1.5, TTL=6, 10d max)",
                    "watches_active": sum(1 for r in rows if r.get("comm7_watch")),
                    "verdict": "SHADOW_COMM7_4H_BN_V6_SH303_OOS331_DSR81_BRS066",
                },
                "pb_short_status": {
                    "model": PB_SHORT_MODEL,
                    "trend_filter": "4H EMA89<EMA200 + BTC<EMA200",
                    "live_enabled": bool(self.store.get_kv("pb_short_exec_enabled", False)),
                    "mode": (
                        "LIVE_DELTA"
                        if (bool(self.store.get_kv("pb_short_exec_enabled", False)) and bool(self.store.get_kv("delta_exec_enabled", False)))
                        else "SHADOW_DRY_ONLY"
                    ),
                    "universe_size": len(BF_CRYPTO_32 & sym_set),
                    "max_conc": PB_SHORT_MAX_CONC,
                    "live_delta_max_conc": PB_SHORT_LIVE_DELTA_MAX_CONC,
                    "tp_r": PB_SHORT_TP_R,
                    "exit_rule": "FIXED_2.5R (SL 2.0 ATR, touch & red close below EMA89, 8d max, IV 0.71x)",
                    "verdict": "CORE9_BF32_110R_1H_110R_EXT40_107R_SH179_Q5_6",
                },
                "btc_lag_status": {
                    "model": BTC_LAG_MODEL,
                    "trend_filter": "BTC 4H >+-1.8% & Alt lag <+-0.5% w/ EMA200",
                    "live_enabled": False,
                    "mode": "SHADOW_DRY_ONLY",
                    "universe_size": len((BF_CRYPTO_32 - {"BTC"}) & sym_set),
                    "max_conc": BTC_LAG_MAX_CONC,
                    "tp_r": BTC_LAG_TP_R,
                    "exit_rule": "FIXED_3R (SL 2.0 ATR, bidirectional, 6d max)",
                    "verdict": "CORE9_BF32_43R_1H_45R_EXT40_47R_SPA_OOS_0010",
                },
                "volexp_status": {
                    "model": VOLEXP_MODEL,
                    "trend_filter": "4H qvol>2.2x avg20, body<-0.5, C<EMA200, OI<-1%",
                    "live_enabled": False,
                    "mode": "SHADOW_DRY_ONLY",
                    "universe_size": len(BF_CRYPTO_32 & sym_set),
                    "max_conc": VOLEXP_MAX_CONC,
                    "tp_r": VOLEXP_TP_R,
                    "exit_rule": "FIXED_3R (SL 2.5 ATR, 8d max)",
                    "verdict": "CORE9_BF32_59R_1H_60R_EXT40_59R_CORR011",
                },
                "ou_poc_status": {
                    "model": OU_POC_MODEL,
                    "trend_filter": "4H C<EMA233, Hurst VR(4)<0.48, OU hl<=16, C>72h VAH, Z_poc>=1.75, fund>0.5bp",
                    "live_enabled": False,
                    "mode": "SHADOW_DRY_ONLY",
                    "max_conc": OU_POC_MAX_CONC,
                    "tp_r": OU_POC_TP_R,
                    "exit_rule": "FIXED_4R (SL 2.5 ATR, 10d max)",
                    "verdict": "SHADOW_407A_N274_PF166_STR112R_MAXCORR0046_MC_RUIN194PCT",
                },
                "oi_trap_status": {
                    "model": OI_TRAP_MODEL,
                    "trend_filter": "4H C>=SMA275, C<O, C<min(L[t-3:t]), OI1d>=+8.0%, SL in [1.5%,8.0%]",
                    "live_enabled": False,
                    "mode": "SHADOW_DRY_ONLY",
                    "max_conc": OI_TRAP_MAX_CONC,
                    "tp_r": OI_TRAP_TP_R,
                    "exit_rule": "FIXED_3R (SL max(H[t-6:t+1])+0.25 ATR, 8d max)",
                    "verdict": "CONDITIONAL_252A_N347_PF146_STR99R_OOS61R_PROP_BR875_DELTA_RUIN268",
                    "oi1d_cross_strategy": [
                        {"lane": "SP_EMA1597", "oi_neg": "PF 0.92 (OOS -13.9R)", "oi_pos": "PF 1.29 (OOS +28.2R)", "oi_ge3": "PF 1.49 (+53.1R)", "action": "Telemetry Only"},
                        {"lane": "PB_SHORT", "oi_neg": "PF 1.05 (OOS -10.1R)", "oi_pos": "PF 1.34 (OOS +28.2R)", "oi_ge3": "PF 1.53 (+29.2R)", "action": "Telemetry Only"},
                        {"lane": "BTC_LAG", "oi_neg": "PF 0.73 (OOS -6.9R)", "oi_pos": "PF 1.66 (OOS +24.2R)", "oi_ge3": "PF 2.11 (+17.4R)", "action": "Telemetry Only"},
                        {"lane": "COMM7", "oi_neg": "PF 1.48 (OOS +41.3R)", "oi_pos": "PF 0.97 (OOS -10.1R)", "oi_ge3": "PF 0.97 (-2.8R)", "action": "Do Not Gate"},
                    ],
                },
                "meta_ml_status": {
                    "loaded": bool(self._meta_ml_model.get("features")),
                    "name": self._meta_ml_model.get("name", "META_LR_V1"),
                    "wf_oos_auc_lr": self._meta_ml_model.get("wf_oos_auc_lr"),
                    "wf_oos_auc_ens": self._meta_ml_model.get("wf_oos_auc_ens"),
                    "perm_p": 0.0,
                    "sizing_enabled": False,
                },
                "portfolio_headline": self._portfolio_headline,
                "assets_total": len(rows),
                "assets_live": live_cnt,
                "watches_active": watch_cnt,
                "gap_total": gap_tot,
                "orphan_open_trades": self.store.get_orphan_open_trades({str(r.get("sym", "")).upper() for r in rows}),
                "assets": rows,
                "summary": summary,
                "trail_status": dict(self._trail_status),
                "legend_health": lh,
                "backtest_headline": {
                    "window": self.backtest_summary.get("all48_window") or f"{self.backtest_summary.get('window_start_utc','')}..{self.backtest_summary.get('window_end_utc','')}",
                    "live_rule_label": self.backtest_summary.get("live_rule_label"),
                    "sp_ema1597_522d": {
                        "window": "2025-07-01..2026-12-25",
                        "trend_filter": f"SMA{SP_SMA_SPAN} (45.8d)",
                        "span": SP_SMA_SPAN,
                        "rule": "25A C8 · SMA2200 (45.8d) · 30m BOS · BASE_EXT25_FL3 · CHAND_3.25_TP8 · PURE_OI",
                        "universe": 25,
                        "max_conc": 8,
                        "n": 644,
                        "wr": 47.8,
                        "pf": 1.94,
                        "tot_r": 316.5,
                        "tot_r_20bp": 200.1,
                        "ov25_funded_tot_r": 313.4,
                        "ov25_funded_20bp_r": 196.9,
                        "ov25_funded_nwt": 3.34,
                        "ov25_funded_p": 0.0008,
                        "ov25_dsr_m400": 94.8,
                        "mdd": 21.0,
                        "sharpe": 3.44,
                        "dsr": 95.5,
                        "ex_bd": 291.5,
                        "is_r": 94.1,
                        "val_r": 41.8,
                        "oos_r": 183.7,
                        "dc_r": -3.1,
                        "m_trials_dsr": 400,
                        "mc_paths": 20000,
                        "mc_p_gt0": 100.0,
                        "mc_dd_p50": -12.0,
                        "mc_dd_p95": -18.6,
                        "mc_dd_p99": -23.1,
                        "mc_blk_p5": 166.0,
                        "mc_blk_p50": 307.2,
                        "mc_blk_p95": 473.4,
                        "mc_stress_p5": 62.4,
                        "mc_streak_p95": 13,
                        "m_pos": "15/18",
                        "loao_min": 290.4,
                        "p_gt_e1597_tot": 94.8,
                        "p_gt_e1597_sh": 93.2,
                        "p_gt_e1597_dd": 62.6,
                        "all33_funded_n": 782,
                        "all33_funded_wr": 45.1,
                        "all33_funded_pf": 1.71,
                        "all33_funded_tot_r": 309.5,
                        "all33_funded_20bp_r": 171.0,
                        "all33_funded_dd": -29.2,
                        "all33_funded_sh": 3.10,
                        "all33_funded_nwt": 3.10,
                        "all33_funded_p": 0.0019,
                        "all33_dsr_m400": 85.2,
                        "all33_dsr_m1000": 75.2,
                        "all33_q_pos": "6/6",
                        "all33_b60_pos": "9/9",
                        "all33_r90_pos_pct": 94.0,
                        "all33_ex_2026q3_r": 223.4,
                        "all33_placebo_p": 0.0,
                        "ov19_5m_exact_r": 238.0,
                        "ov19_30m_r": 233.7,
                        "lookahead_trunc_max_diff": 0.0,
                        "prop_5k_note": "Prior EMA1597 25A run: 0.5%=94.8%, 1.0%+CB3=82.9% (not re-run on SMA2200)",
                        "corr_crypto_indices": 0.069,
                        "valvah_note": "C2 tick-exact VAL/VAH +215.4R (PF 1.92, DD -14.3R, P>HL=74.3%) deferred; 1m-kline proxy failed (+184.1R, PF 1.75)",
                    },
                    "parity_542d": {
                        "window": "2025-07-01..2026-12-25",
                        "rule": "MKT24<=+0.30 + SOFT3_FL25",
                        "c6_10bp": {"n": 759, "wr": 39.4, "tot_r": 131.8, "pf": 1.38, "mdd": 38.2, "dsr": 0.50, "m_pos": "10/18", "is_r": 46.9, "val_r": -14.8, "oos_r": 99.7},
                        "c6_20bp": {"n": 759, "wr": 39.4, "tot_r": 101.4, "pf": 1.28, "mdd": 51.8, "dsr": 0.29, "m_pos": "10/18", "is_r": 33.7, "val_r": -24.8, "oos_r": 92.5},
                        "base_10bp": {"n": 1117, "wr": 35.0, "tot_r": 17.1, "pf": 1.02, "mdd": 110.9, "dsr": 0.03},
                        "c6_90d_10bp": {"n": 165, "wr": 53.3, "tot_r": 102.1, "pf": 2.70, "mdd": 10.0, "dsr": 0.83},
                        "c6_90d_20bp": {"n": 165, "wr": 53.3, "tot_r": 95.1, "pf": 2.49, "mdd": 10.7, "dsr": 0.75},
                    },
                    "sp_ema1597_pure_oi": {
                        "window": "2025-07-01..2026-12-25",
                        "rule": "30m EMA1597 + 6D LiqZ>1.75 + TTL=12 + PURE_OI (S oi_c4_cf<=-0.5% | L oi_c4_cf>=0.0%) + CHAND_3.25ATR_TP8",
                        "universe": 19,
                        "c6_522d_5m_chand8_10bp": {"n": 463, "wr": 47.7, "tot_r": 178.8, "pf": 1.67, "mdd": 24.5, "ex_bd": 157.9, "dsr_m100": 0.783, "p_vs_user_trail": 0.971},
                        "c6_522d_5m_chand8_20bp": {"n": 463, "wr": 47.7, "tot_r": 137.3, "pf": 1.67},
                        "c6_542d_30m_utr_10bp": {"n": 521, "wr": 52.2, "tot_r": 152.0, "pf": 1.55, "mdd": 19.1, "dc_r": -6.9, "dsr_m250": 0.522},
                        "c6_542d_30m_utr_20bp": {"n": 521, "wr": 52.2, "tot_r": 104.7, "pf": 1.55},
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

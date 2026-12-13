"""Walk-forward ML ensemble, multi-TF causal features, StepTrail3, and dynamic sizing.

Strictly zero-lookahead:
  - Features at closed bar i depend only on bars <= i and strictly causal metrics/funding <= bar_close_ts.
  - Ensemble (StandardScaler + LogisticRegression_L2 + LGBMClassifier) is fitted ONLY on purged
    IS (2022-01-01 .. 2024-06-30).
  - Probability threshold is calibrated ONLY on VAL (2024-07-01 .. 2025-06-30).
  - Untouched OOS (>= 2025-07-01) and live closed-candle inference use frozen weights & threshold.
"""

from __future__ import annotations

import math
import pickle
import sys
from pathlib import Path
from typing import Any

try:
    import duckdb
except Exception:  # pragma: no cover - optional offline query dep
    duckdb = None  # type: ignore[assignment]

try:
    import lightgbm as lgb
except Exception:  # pragma: no cover - optional fallback when lightgbm absent
    lgb = None  # type: ignore[assignment]
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

from . import LGB_PREDICT_LOCK

PKG_ROOT = Path(__file__).resolve().parents[1]
ROOT = PKG_ROOT.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
DEFAULT_MODEL_PATH = PKG_ROOT / "models" / "liq_fp_ensemble_v1.pkl"
DEFAULT_MODEL_PATH_V3 = PKG_ROOT / "models" / "liq_fp_ensemble_v3.pkl"
DATA_DIR = ROOT / "historical_data" / "binance_footprint"

TS_IS_START = 1640995200   # 2022-01-01 00:00 UTC
TS_VAL_START = 1719792000  # 2024-07-01 00:00 UTC
TS_OOS_START = 1751328000  # 2025-07-01 00:00 UTC

TF_SEC_BY_NAME: dict[str, int] = {"15m": 900, "1H": 3600, "2H": 7200, "4H": 14400, "1D": 86400}
SL_FLOOR_BY_TF: dict[int, float] = {14400: 0.018, 7200: 0.013, 3600: 0.009, 900: 0.0045}

ASSET_TFS: dict[str, list[tuple[str, int]]] = {
    "BTCUSDT": [("4H", 14400), ("1H", 3600), ("15m", 900)],
    "ETHUSDT": [("4H", 14400), ("1H", 3600), ("15m", 900)],
    "SOLUSDT": [("4H", 14400), ("1H", 3600), ("15m", 900)],
    "XAUUSDT": [("1H", 3600), ("15m", 900)],
}

ASSET_TFS_V3: dict[str, list[tuple[str, int]]] = {
    "BTCUSDT": [("4H", 14400), ("2H", 7200), ("1H", 3600)],
    "ETHUSDT": [("4H", 14400), ("2H", 7200), ("1H", 3600)],
    "SOLUSDT": [("4H", 14400), ("2H", 7200), ("1H", 3600)],
    "XAUUSDT": [("4H", 14400), ("2H", 7200), ("1H", 3600)],
}

BLEND_V3_WEIGHTS: dict[str, float] = {
    "HuberLinear_ER": 0.10,
    "LightGBM_Huber_ER": 0.25,
    "XGBoost_Huber_ER": 0.25,
    "CatBoost_Huber_ER": 0.30,
    "PyTorch_SeqResNet_ER": 0.10,
}

SETUP_FAMILIES_V3: tuple[str, ...] = (
    "PILLAR_CASCADE_MOM",
    "EXTREME_VWAP_LIQ_RECLAIM",
    "FP_CONFLUENCE_REV",
    "FP_TRAP_SCALP",
)

# Exact contract multipliers * min_lot (0.01) for offline portfolio compounding parity with MT5 #5126976
OFFLINE_CONTRACT: dict[str, tuple[float, float, float]] = {
    # sym: (min_lot, lot_step, units_per_1_lot)
    "BTCUSDT": (0.01, 0.01, 1.0),
    "ETHUSDT": (0.01, 0.01, 1.0),
    "SOLUSDT": (0.01, 0.01, 100.0),
    "XAUUSDT": (0.01, 0.01, 100.0),
}

FEATURE_NAMES: tuple[str, ...] = (
    "dir_flag",
    "dist_pct",
    "sl_pct",
    "sp_to_sl",
    "wall_norm",
    "wall_age_h",
    "bar_qvol_log",
    "ema_spread",
    "e89_aligned",
    "mtf_stack",
    "e233_slope",
    "atrp",
    "atrp_rel",
    "rsi_dir",
    "ret6_dir",
    "ret24_dir",
    "cvd6_pct",
    "cvd24_pct",
    "top_ls_dir",
    "smart_div",
    "doi24",
    "fr_dir",
)

FP_EXTRA_NAMES: tuple[str, ...] = (
    "poc_align",
    "wick_contra",
    "clv_dir",
    "fin_zero",
    "bd_dir",
    "doi6_dir",
)
FEATURE_NAMES_V2: tuple[str, ...] = FEATURE_NAMES + FP_EXTRA_NAMES

_MODEL_CACHE: dict[str, dict[str, Any]] = {}


def ema_series(vals: list[float] | np.ndarray, span: int) -> np.ndarray:
    """Compute EMA identically to liq_fp_live_engine.ema_arr."""
    n = len(vals)
    if n == 0:
        return np.array([], dtype=np.float64)
    k = 2.0 / (span + 1.0)
    out = np.empty(n, dtype=np.float64)
    out[0] = float(vals[0])
    for i in range(1, n):
        out[i] = float(vals[i]) * k + out[i - 1] * (1.0 - k)
    return out


def compute_tf_arrays(bars: list[dict[str, Any]], oi_vals: list[float]) -> dict[str, np.ndarray]:
    """Compute causal indicator arrays across closed bars without any lookahead."""
    n = len(bars)
    op = np.array([float(b["o"]) for b in bars], dtype=np.float64)
    hi = np.array([float(b["h"]) for b in bars], dtype=np.float64)
    lo = np.array([float(b["l"]) for b in bars], dtype=np.float64)
    cl = np.array([float(b["c"]) for b in bars], dtype=np.float64)
    vol = np.array([float(b.get("vol") or 0.0) for b in bars], dtype=np.float64)
    tbv = np.array([float(b.get("tbv") or 0.0) for b in bars], dtype=np.float64)
    qvol = np.array([float(b.get("qvol") or (float(b["c"]) * float(b.get("vol") or 0.0))) for b in bars], dtype=np.float64)
    ts = np.array([int(b["ts"]) for b in bars], dtype=np.int64)
    cts = np.array([int(b.get("close_ts") or b["ts"]) for b in bars], dtype=np.int64)
    oi = np.array([float(oi_vals[i]) if i < len(oi_vals) else float(b.get("oi") or 0.0) for i, b in enumerate(bars)], dtype=np.float64)
    top_ls = np.array([float(b.get("top_ls") or 1.0) for b in bars], dtype=np.float64)
    glob_ls = np.array([float(b.get("global_ls") or 1.0) for b in bars], dtype=np.float64)
    fr = np.array([float(b.get("fr") or 0.0) for b in bars], dtype=np.float64)

    e233 = ema_series(cl, 233)
    e89 = ema_series(cl, 89)
    tr_pct = np.abs(hi - lo) / np.maximum(cl, 1e-9)

    prev_c = np.empty_like(cl)
    prev_c[0] = cl[0]
    if n > 1:
        prev_c[1:] = cl[:-1]
    tr_abs = np.maximum(hi - lo, np.maximum(np.abs(hi - prev_c), np.abs(lo - prev_c)))
    atr14 = pd.Series(tr_abs).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy(dtype=np.float64)
    atrp = atr14 / np.maximum(cl, 1e-9) * 100.0
    atrp_med = pd.Series(atrp).rolling(100, min_periods=1).median().to_numpy(dtype=np.float64)

    delta = np.where(vol > 0.0, 2.0 * tbv - vol, 0.0)
    chg = pd.Series(cl).diff()
    gain = chg.clip(lower=0.0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    loss = (-chg.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    rsi14 = (100.0 - 100.0 / (1.0 + gain / np.maximum(loss, 1e-12))).fillna(50.0).to_numpy(dtype=np.float64)

    return {
        "op": op, "hi": hi, "lo": lo, "cl": cl, "vol": vol, "tbv": tbv, "qvol": qvol,
        "ts": ts, "cts": cts, "oi": oi, "top_ls": top_ls, "glob_ls": glob_ls, "fr": fr,
        "e233": e233, "e89": e89, "tr_pct": tr_pct, "atrp": atrp, "atrp_med": atrp_med,
        "delta": delta, "rsi14": rsi14,
    }


def extract_feature_vector(
    arr: dict[str, np.ndarray],
    idx: int,
    direction: int,
    wall: dict[str, Any],
    sl_pct: float,
    sp_frac: float,
    mtf_stack: float = 0.0,
) -> list[float]:
    """Build exact 22 causal features at closed bar idx without future lookahead."""
    cl = arr["cl"]
    vol = arr["vol"]
    delta = arr["delta"]
    oi = arr["oi"]
    e233 = arr["e233"]
    e89 = arr["e89"]
    cts = arr["cts"]
    ts = arr["ts"]

    i = idx
    i6 = max(0, i - 6)
    i24 = max(0, i - 24)
    d = 1 if direction > 0 else -1

    born_idx = int(wall.get("born", max(0, i - 1)))
    born_ts = int(ts[max(0, min(born_idx, i))])
    age_h = max(0.0, float(cts[i] - born_ts) / 3600.0)

    s_v6 = float(np.sum(vol[max(0, i - 5) : i + 1]))
    s_d6 = float(np.sum(delta[max(0, i - 5) : i + 1]))
    s_v24 = float(np.sum(vol[max(0, i - 23) : i + 1]))
    s_d24 = float(np.sum(delta[max(0, i - 23) : i + 1]))

    oi_cur = float(oi[i])
    oi_pre = float(oi[i24])
    doi24 = ((oi_cur / oi_pre) - 1.0) * 100.0 if (oi_cur > 0.0 and oi_pre > 0.0) else 0.0

    top_ls = max(float(arr["top_ls"][i]), 0.05)
    glob_ls = max(float(arr["glob_ls"][i]), 0.05)
    fr_val = float(arr["fr"][i])

    c_i = max(float(cl[i]), 1e-9)
    e89_i = float(e89[i])
    e233_i = max(float(e233[i]), 1e-9)
    e89_ok = 1.0 if ((d > 0 and c_i > e89_i and e89_i > e233_i) or (d < 0 and c_i < e89_i and e89_i < e233_i)) else 0.0

    dist_pct = float(wall.get("dist_pct") if "dist_pct" in wall else abs(float(wall["price"]) - c_i) / c_i * 100.0)

    return [
        float(d),
        dist_pct,
        float(sl_pct * 100.0),
        float(sp_frac / max(sl_pct, 1e-9)),
        float(wall["norm"]),
        age_h,
        float(math.log1p(max(float(arr["qvol"][i]), 0.0) / 1e6)),
        float(d * (e89_i - e233_i) / e233_i * 100.0),
        e89_ok,
        float(mtf_stack),
        float(d * (e233_i - float(e233[i6])) / max(float(e233[i6]), 1e-9) * 100.0),
        float(arr["atrp"][i]),
        float(arr["atrp"][i] / max(float(arr["atrp_med"][i]), 1e-9)),
        float(d * (float(arr["rsi14"][i]) - 50.0) / 50.0),
        float(d * (c_i / max(float(cl[i6]), 1e-9) - 1.0) * 100.0),
        float(d * (c_i / max(float(cl[i24]), 1e-9) - 1.0) * 100.0),
        float(d * s_d6 / max(s_v6, 1e-9)) if s_v6 > 0.0 else 0.0,
        float(d * s_d24 / max(s_v24, 1e-9)) if s_v24 > 0.0 else 0.0,
        float(d * math.log(top_ls)),
        float(d * (math.log(top_ls) - math.log(glob_ls))),
        float(max(-50.0, min(100.0, doi24))),
        float(d * fr_val * 10000.0),
    ]


def compute_step_trail3_sl(
    side: str | int,
    entry: float,
    sl_orig: float,
    cur_sl: float,
    bar_high: float,
    bar_low: float,
    max_r_seen: float = 0.0,
) -> tuple[float, float, str]:
    """Deterministic StepTrail3 trailing-SL ratchet (+1R -> +0.05R BE, trail maxR - 0.90R).

    Monotonic invariant: NEVER loosens stop away from profit.
    Returns (new_sl, updated_max_r, phase_label).
    """
    is_buy = (side == 1 or str(side).lower() in ("long", "buy"))
    risk = abs(float(entry) - float(sl_orig))
    if risk <= 1e-12:
        return float(cur_sl), float(max_r_seen), "INVALID_RISK"

    fav_r = (float(bar_high) - float(entry)) / risk if is_buy else (float(entry) - float(bar_low)) / risk
    max_r = max(float(max_r_seen), fav_r)
    if max_r < 1.0:
        phase = "BE_ARMED" if (is_buy and cur_sl > entry) or ((not is_buy) and cur_sl < entry) else "INITIAL"
        return float(cur_sl), max_r, phase

    trail_r = max(0.05, max_r - 0.90)
    cand_sl = float(entry) + trail_r * risk if is_buy else float(entry) - trail_r * risk
    if is_buy:
        new_sl = max(float(cur_sl), cand_sl)
    else:
        new_sl = min(float(cur_sl), cand_sl)
    phase = f"TRAIL_+{trail_r:.2f}R" if trail_r > 0.051 else "BE_+0.05R"
    return float(new_sl), max_r, phase


def compute_be15_trail_sl(
    side: str | int,
    entry: float,
    sl_orig: float,
    cur_sl: float,
    bar_high: float,
    bar_low: float,
    max_r_seen: float = 0.0,
) -> tuple[float, float, str]:
    """BE15_TP3 exit ratchet: hold initial structural stop until +1.50R MFE, then lock +0.10R BE.

    Empirically eliminates premature choking of 3.0R cascade/trap runners seen in StepTrail3.
    Monotonic invariant: NEVER loosens stop away from profit.
    """
    is_buy = (side == 1 or str(side).lower() in ("long", "buy"))
    risk = abs(float(entry) - float(sl_orig))
    if risk <= 1e-12:
        return float(cur_sl), float(max_r_seen), "INVALID_RISK"

    fav_r = (float(bar_high) - float(entry)) / risk if is_buy else (float(entry) - float(bar_low)) / risk
    max_r = max(float(max_r_seen), fav_r)
    if max_r < 1.50:
        phase = "BE_ARMED" if (is_buy and cur_sl > entry) or ((not is_buy) and cur_sl < entry) else "INITIAL"
        return float(cur_sl), max_r, phase

    cand_sl = float(entry) + 0.10 * risk if is_buy else float(entry) - 0.10 * risk
    new_sl = max(float(cur_sl), cand_sl) if is_buy else min(float(cur_sl), cand_sl)
    return float(new_sl), max_r, "BE_+0.10R"


def extract_1m_fp_extras(
    bars: list[dict[str, Any]],
    arr: dict[str, np.ndarray],
    idx: int,
    direction: int,
    tf_sec: int,
    m1_ts: np.ndarray | None = None,
    m1_hi: np.ndarray | None = None,
    m1_lo: np.ndarray | None = None,
    m1_cl: np.ndarray | None = None,
    m1_vol: np.ndarray | None = None,
    m1_tbv: np.ndarray | None = None,
) -> list[float]:
    """Extract 6 causal intra-bar footprint + OI flow extras strictly inside bar idx [t0, t0+tf_sec)."""
    b = bars[idx]
    b_vol = max(float(b.get("vol", 0.0) or 0.0), 1e-12)
    b_tbv = float(b.get("tbv", 0.5 * b_vol) or 0.0)
    bd_pct = (2.0 * b_tbv - b_vol) / b_vol
    j6 = max(0, idx - 6)
    oi0 = max(float(arr["oi"][j6]), 1e-12)
    doi6 = (float(arr["oi"][idx]) - oi0) / oi0

    poc_pos, tdp, bdp, ftz, fbz = 0.5, 0.0, 0.0, 0.0, 0.0
    b_hi = float(b["h"])
    b_lo = float(b["l"])
    rng = max(b_hi - b_lo, 1e-12)
    clv = (2.0 * float(b["c"]) - b_hi - b_lo) / rng

    if m1_ts is not None and len(m1_ts) > 0:
        t0 = int(arr["ts"][idx])
        j0 = int(np.searchsorted(m1_ts, t0, side="left"))
        j1 = int(np.searchsorted(m1_ts, t0 + tf_sec, side="left"))
        if j1 > j0:
            hi_s = m1_hi[j0:j1]
            lo_s = m1_lo[j0:j1]
            v_s = m1_vol[j0:j1]
            bv_s = m1_tbv[j0:j1]
            sv_s = np.maximum(0.0, v_s - bv_s)
            d_s = bv_s - sv_s
            s_hi = float(np.max(hi_s))
            s_lo = float(np.min(lo_s))
            s_rng = max(s_hi - s_lo, 1e-12)
            clv = (2.0 * float(m1_cl[j1 - 1]) - s_hi - s_lo) / s_rng
            k_max = int(np.argmax(v_s))
            poc_pos = (0.5 * (float(hi_s[k_max]) + float(lo_s[k_max])) - s_lo) / s_rng
            rel = (0.5 * (hi_s + lo_s) - s_lo) / s_rng
            top_mask = rel >= 0.70
            bot_mask = rel <= 0.30
            if np.any(top_mask):
                tdp = float(np.sum(d_s[top_mask])) / (float(np.sum(v_s[top_mask])) + 1e-12)
                tb = int(np.argmax(hi_s))
                if v_s[tb] > 0 and bv_s[tb] < 0.15 * v_s[tb]:
                    ftz = 1.0
            if np.any(bot_mask):
                bdp = float(np.sum(d_s[bot_mask])) / (float(np.sum(v_s[bot_mask])) + 1e-12)
                bb = int(np.argmin(lo_s))
                if v_s[bb] > 0 and sv_s[bb] < 0.15 * v_s[bb]:
                    fbz = 1.0

    poc_align = (1.0 - poc_pos) if direction == 1 else poc_pos
    wick_contra = (-bdp) if direction == 1 else tdp
    clv_dir = float(direction) * clv
    fin_zero = fbz if direction == 1 else ftz
    return [float(poc_align), float(wick_contra), float(clv_dir), float(fin_zero), float(direction * bd_pct), float(direction * doi6)]


def compute_target_risk_usd(
    equity_usd: float,
    ml_prob: float,
    threshold: float,
    book_risk_usd: float,
    cap_usd: float = 25.0,
    base_pct: float = 0.0045,
) -> tuple[float, float, float]:
    """Compute conviction-weighted target risk & remaining book headroom strictly <= 1% cap.

    Returns (target_usd, remaining_headroom_usd, conviction_mult).
    """
    eq_f = float(equity_usd) if equity_usd is not None else 0.0
    cap_f = float(cap_usd) if cap_usd is not None else 0.0
    book_f = float(book_risk_usd) if book_risk_usd is not None else 0.0
    if not (math.isfinite(eq_f) and eq_f > 0.0 and math.isfinite(cap_f) and cap_f > 0.0 and math.isfinite(book_f)):
        return 0.0, 0.0, 1.0
    eq_cap = min(cap_f, eq_f * 0.01, 25.0)
    headroom = max(0.0, eq_cap - max(0.0, book_f))
    span = max(0.05, 0.72 - float(threshold))
    rel = max(0.0, min(1.0, (float(ml_prob) - float(threshold)) / span))
    conv = 0.85 + 0.40 * rel  # 0.85x .. 1.25x
    raw_target = eq_f * base_pct * conv
    return round(min(raw_target, headroom), 2), round(headroom, 2), round(conv, 4)


def _patch_sklearn_estimator_compat(obj: Any, _seen: set[int] | None = None) -> None:
    if obj is None:
        return
    seen = _seen if _seen is not None else set()
    oid = id(obj)
    if oid in seen:
        return
    seen.add(oid)
    if type(obj).__name__ == "LogisticRegression" and not hasattr(obj, "multi_class"):
        obj.multi_class = "auto"
    if isinstance(obj, dict):
        for v in obj.values():
            _patch_sklearn_estimator_compat(v, seen)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _patch_sklearn_estimator_compat(v, seen)
    elif hasattr(obj, "steps"):
        for _, step_obj in getattr(obj, "steps", []):
            _patch_sklearn_estimator_compat(step_obj, seen)


def load_ensemble(model_path: Path = DEFAULT_MODEL_PATH) -> dict[str, Any] | None:
    """Load serialized LR+LightGBM ensemble artifact with process-local caching."""
    key = str(Path(model_path).resolve())
    if key in _MODEL_CACHE:
        return _MODEL_CACHE[key]
    p = Path(model_path)
    if not p.exists():
        return None
    try:
        with open(p, "rb") as fh:
            bundle = pickle.load(fh)
    except (ModuleNotFoundError, ImportError):
        return None
    _patch_sklearn_estimator_compat(bundle)
    _MODEL_CACHE[key] = bundle
    return bundle


def score_setup(
    features: list[float] | np.ndarray,
    bundle: dict[str, Any],
    setup_type: str = "WALL_LIM",
) -> dict[str, Any]:
    """Score one setup via specialist (28f) or fallback base (22f) LR+LGBM cleanly (zero warnings)."""
    specs = bundle.get("specialists") or {}
    sub = specs.get(setup_type)
    if sub is not None and len(features) >= len(sub.get("feature_names", [])):
        fnames = list(sub["feature_names"])
        arr = np.asarray(features[: len(fnames)], dtype=np.float64).reshape(1, len(fnames))
        arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
        df_x = pd.DataFrame(arr, columns=fnames)
        p_lr = float(sub["lr"].predict_proba(sub["scaler"].transform(arr))[:, 1][0])
        with LGB_PREDICT_LOCK:
            p_lgb = float(sub["lgbm"].predict_proba(df_x)[:, 1][0])
        prob = 0.5 * p_lr + 0.5 * p_lgb
        thr = float(sub["threshold"])
    else:
        fnames = list(bundle["feature_names"])
        arr = np.asarray(features[: len(fnames)], dtype=np.float64).reshape(1, len(fnames))
        arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
        df_x = pd.DataFrame(arr, columns=fnames)
        p_lr = float(bundle["lr"].predict_proba(bundle["scaler"].transform(arr))[:, 1][0])
        with LGB_PREDICT_LOCK:
            p_lgb = float(bundle["lgbm"].predict_proba(df_x)[:, 1][0])
        prob = 0.5 * p_lr + 0.5 * p_lgb
        thr = float(bundle["threshold"])
    return {
        "ml_prob": round(prob, 4),
        "p_lr": round(p_lr, 4),
        "p_lgb": round(p_lgb, 4),
        "ml_thr": round(thr, 4),
        "ml_pass": bool(prob >= thr),
    }


def _load_parquet_sym_tf(sym: str, tf_sec: int, data_dir: Path = DATA_DIR) -> tuple[pd.DataFrame, pd.DataFrame]:
    from historical_data.paths import funding_path, klines_path, metrics_full_path

    con = duckdb.connect()
    p1 = str(klines_path(sym, "1M", base_dir=data_dir))
    pm = str(metrics_full_path(sym, base_dir=data_dir))
    pf = str(funding_path(sym, base_dir=data_dir))
    df_1m = con.execute(
        f"SELECT bar_1m AS ts, open, high, low, close, volume, taker_buy_vol FROM '{p1}' ORDER BY bar_1m"
    ).fetchdf()
    df_1m["bts"] = (df_1m["ts"].astype(np.int64) // tf_sec) * tf_sec
    df_1m["qvol"] = df_1m["volume"] * df_1m["close"]
    df_tf = (
        df_1m.groupby("bts", sort=True)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            vol=("volume", "sum"),
            tbv=("taker_buy_vol", "sum"),
            qvol=("qvol", "sum"),
        )
        .reset_index()
        .rename(columns={"bts": "ts"})
    )
    df_tf["close_ts"] = df_tf["ts"] + tf_sec
    df_m = con.execute(f"SELECT ts AS mts, oi_coin, oi_usd, top_ls, global_ls, taker_ls FROM '{pm}' ORDER BY ts").fetchdf()
    df_tf = pd.merge_asof(df_tf, df_m, left_on="close_ts", right_on="mts", direction="backward")
    df_fr = con.execute(f"SELECT ts AS fts, funding_rate FROM '{pf}' ORDER BY ts").fetchdf()
    df_tf = pd.merge_asof(df_tf, df_fr, left_on="close_ts", right_on="fts", direction="backward")
    df_tf.fillna(
        {"oi_coin": 0.0, "oi_usd": 0.0, "top_ls": 1.0, "global_ls": 1.0, "taker_ls": 1.0, "funding_rate": 0.0},
        inplace=True,
    )
    return df_1m, df_tf


def _sim_be15_tp3_trade(
    m1_ts: np.ndarray,
    m1_hi: np.ndarray,
    m1_lo: np.ndarray,
    m1_cl: np.ndarray,
    t0_idx: int,
    entry: float,
    sl_orig: float,
    tp_px: float,
    side: int,
    ttl_sec: int,
    sp_frac: float,
    is_market: bool = False,
) -> tuple[float, int, int, int] | None:
    """1m-exact execution & BE15_TP3 simulation (hold initial stop to +1.50R MFE, then lock +0.10R BE)."""
    n1 = len(m1_ts)
    if is_market:
        fill_idx = t0_idx
    else:
        end_lim_ts = m1_ts[t0_idx] + ttl_sec
        e_idx = int(np.searchsorted(m1_ts, end_lim_ts, side="right"))
        slc = slice(t0_idx, e_idx)
        hits = np.flatnonzero(m1_lo[slc] <= entry) if side == 1 else np.flatnonzero(m1_hi[slc] >= entry)
        if len(hits) == 0:
            return None
        fill_idx = t0_idx + int(hits[0])

    risk = abs(entry - sl_orig)
    cur_sl = sl_orig
    max_r = 0.0
    be_ts = None
    max_hold = min(n1, fill_idx + 10 * 1440)
    sp_r = (entry * sp_frac) / max(risk, 1e-12)
    hi_seg = m1_hi[fill_idx:max_hold]
    lo_seg = m1_lo[fill_idx:max_hold]
    for k in range(len(hi_seg)):
        hi_j = float(hi_seg[k])
        lo_j = float(lo_seg[k])
        j = fill_idx + k
        if side == 1:
            if lo_j <= cur_sl:
                return (cur_sl - entry) / risk - sp_r, int(m1_ts[fill_idx]), int(be_ts or m1_ts[j]), int(m1_ts[j])
            if hi_j >= tp_px:
                return 3.0 - sp_r, int(m1_ts[fill_idx]), int(be_ts or m1_ts[j]), int(m1_ts[j])
        else:
            if hi_j >= cur_sl:
                return (entry - cur_sl) / risk - sp_r, int(m1_ts[fill_idx]), int(be_ts or m1_ts[j]), int(m1_ts[j])
            if lo_j <= tp_px:
                return 3.0 - sp_r, int(m1_ts[fill_idx]), int(be_ts or m1_ts[j]), int(m1_ts[j])
        cur_sl, max_r, _ = compute_be15_trail_sl(side, entry, sl_orig, cur_sl, hi_j, lo_j, max_r)
        if be_ts is None and ((side == 1 and cur_sl >= entry) or (side == -1 and cur_sl <= entry)):
            be_ts = int(m1_ts[j])
    px_end = float(m1_cl[max_hold - 1])
    return (side * (px_end - entry)) / risk - sp_r, int(m1_ts[fill_idx]), int(be_ts or m1_ts[max_hold - 1]), int(m1_ts[max_hold - 1])


def _sim_step_trail3_trade(
    m1_ts: np.ndarray,
    m1_hi: np.ndarray,
    m1_lo: np.ndarray,
    m1_cl: np.ndarray,
    t0_idx: int,
    entry: float,
    sl_orig: float,
    tp_px: float,
    side: int,
    ttl_sec: int,
    sp_frac: float,
) -> tuple[float, int, int, int] | None:
    n1 = len(m1_ts)
    end_lim_ts = m1_ts[t0_idx] + ttl_sec
    fill_idx = -1
    for j in range(t0_idx, n1):
        if m1_ts[j] > end_lim_ts:
            break
        if side == 1 and m1_lo[j] <= entry:
            fill_idx = j
            break
        if side == -1 and m1_hi[j] >= entry:
            fill_idx = j
            break
    if fill_idx < 0:
        return None
    risk = abs(entry - sl_orig)
    cur_sl = sl_orig
    max_r = 0.0
    be_ts = None
    max_hold = min(n1, fill_idx + 14 * 1440)
    sp_r = (entry * sp_frac) / max(risk, 1e-12)
    for j in range(fill_idx, max_hold):
        hi_j = float(m1_hi[j])
        lo_j = float(m1_lo[j])
        if side == 1:
            if lo_j <= cur_sl:
                return (cur_sl - entry) / risk - sp_r, int(m1_ts[fill_idx]), int(be_ts or m1_ts[j]), int(m1_ts[j])
            if hi_j >= tp_px:
                return 3.0 - sp_r, int(m1_ts[fill_idx]), int(be_ts or m1_ts[j]), int(m1_ts[j])
        else:
            if hi_j >= cur_sl:
                return (entry - cur_sl) / risk - sp_r, int(m1_ts[fill_idx]), int(be_ts or m1_ts[j]), int(m1_ts[j])
            if lo_j <= tp_px:
                return 3.0 - sp_r, int(m1_ts[fill_idx]), int(be_ts or m1_ts[j]), int(m1_ts[j])
        cur_sl, max_r, _ = compute_step_trail3_sl(side, entry, sl_orig, cur_sl, hi_j, lo_j, max_r)
        if be_ts is None and ((side == 1 and cur_sl >= entry) or (side == -1 and cur_sl <= entry)):
            be_ts = int(m1_ts[j])
    px_end = float(m1_cl[max_hold - 1])
    return (side * (px_end - entry)) / risk - sp_r, int(m1_ts[fill_idx]), int(be_ts or m1_ts[max_hold - 1]), int(m1_ts[max_hold - 1])


def _simulate_oos_portfolio(
    df_sub: pd.DataFrame,
    start_eq: float = 2466.0,
    spread_mult: float = 1.0,
) -> dict[str, Any]:
    """Chronological OOS portfolio simulation with 1.0% aggregate cap & BE-lock headroom release."""
    if df_sub.empty:
        return {"end_eq": start_eq, "ret_pct": 0.0, "max_dd_pct": 0.0, "trades": 0, "wr_pct": 0.0, "pf": 0.0, "by_sleeve": {}, "monthly": {}}

    events = df_sub.sort_values("fill_ts").reset_index(drop=True)
    eq = float(start_eq)
    peak_eq = eq
    max_dd = 0.0
    active: list[tuple[int, int, float, float, str]] = []  # (be_ts, ex_ts, risk_usd, realized_pnl_usd, tf)
    closed_pnls: list[float] = []
    closed_rs: list[float] = []
    closed_ts: list[int] = []
    by_sleeve: dict[str, dict[str, float]] = {}

    def settle(until_ts: int) -> None:
        nonlocal eq, peak_eq, max_dd
        active.sort(key=lambda x: x[1])
        while active and active[0][1] <= until_ts:
            _, ex_t, _, pnl, _ = active.pop(0)
            eq += pnl
            if eq > peak_eq:
                peak_eq = eq
            dd = (peak_eq - eq) / max(peak_eq, 1e-9) * 100.0
            if dd > max_dd:
                max_dd = dd
            closed_pnls.append(pnl)
            closed_ts.append(ex_t)

    for r in events.itertuples():
        now_t = int(r.fill_ts)
        settle(now_t)
        # StepTrail3/BE15 +0.10R BE lock zeroes stop-loss risk in book headroom automatically
        open_risk = sum(x[2] for x in active if x[0] > now_t)
        cap_eff = min(25.0, eq * 0.01)
        if str(r.tf) == "15m":
            open_15m = sum(x[2] for x in active if x[0] > now_t and x[4] == "15m")
            rem_15m = max(0.0, 0.50 * cap_eff - open_15m)
            target_usd, headroom, _ = compute_target_risk_usd(eq, float(r.prob), float(r.thr), open_risk, cap_usd=cap_eff)
            headroom = min(headroom, rem_15m)
        else:
            target_usd, headroom, _ = compute_target_risk_usd(eq, float(r.prob), float(r.thr), open_risk, cap_usd=cap_eff)
        if headroom <= 0.0:
            continue
        vmin, vstep, units = OFFLINE_CONTRACT[r.sym]
        stressed_unit_risk = 1.20 * float(r.entry) * float(r.sl_pct) * units
        min_lot_risk = vmin * stressed_unit_risk
        if min_lot_risk > headroom:
            continue
        lots = max(vmin, math.floor((target_usd / max(stressed_unit_risk, 1e-9)) / vstep) * vstep)
        actual_risk = lots * float(r.entry) * float(r.sl_pct) * units
        stressed_book_risk = lots * stressed_unit_risk
        if stressed_book_risk > headroom:
            lots = vmin
            actual_risk = vmin * float(r.entry) * float(r.sl_pct) * units
            stressed_book_risk = min_lot_risk

        # Adjust spread cost if spread_mult != 1.0
        extra_sp_r = ((spread_mult - 1.0) * float(r.sp_frac)) / max(float(r.sl_pct), 1e-9)
        net_r = float(r.ret_r) - extra_sp_r
        pnl_usd = net_r * actual_risk
        active.append((int(r.be_ts), int(r.ex_ts), stressed_book_risk, pnl_usd, str(r.tf)))
        closed_rs.append(net_r)

        sl_key = f"{r.sym[:3]}_{r.tf}"
        d_s = by_sleeve.setdefault(sl_key, {"n": 0, "wins": 0, "pnl": 0.0})
        d_s["n"] += 1
        if net_r > 0:
            d_s["wins"] += 1
        d_s["pnl"] += pnl_usd

    settle(10**12)
    wins = sum(1 for r_x in closed_rs if r_x > 0)
    gp = sum(p for p in closed_pnls if p > 0)
    gl = -sum(p for p in closed_pnls if p < 0)
    # Monthly returns
    monthly: dict[str, float] = {}
    cur_m_eq = start_eq
    if closed_ts:
        df_m = pd.DataFrame({"ts": closed_ts, "pnl": closed_pnls}).sort_values("ts")
        df_m["ym"] = pd.to_datetime(df_m["ts"], unit="s", utc=True).dt.strftime("%Y-%m")
        for ym, grp in df_m.groupby("ym", sort=True):
            mpnl = float(grp["pnl"].sum())
            monthly[ym] = round(mpnl / max(cur_m_eq, 1.0) * 100.0, 2)
            cur_m_eq += mpnl

    # 10,000-path block bootstrap (block=5) on realized USD / pct returns
    mc = {"median": eq, "p5": eq, "p95": eq, "dd95": max_dd, "p_loss_pct": 0.0}
    if len(closed_rs) >= 20:
        rng = np.random.default_rng(42)
        rets_pct = np.array(closed_pnls, dtype=np.float64) / start_eq  # approx fractional for fast bootstrap then compound
        r_mult_arr = np.array([p / max(start_eq, 1.0) for p in closed_pnls], dtype=np.float64)
        # Better: use realized closed_rs with mean fractional risk
        mean_f = float(np.mean([abs(p) / max(abs(rr) * start_eq, 1e-6) for p, rr in zip(closed_pnls, closed_rs) if abs(rr) > 0.01]) or 0.0045)
        n_t = len(closed_rs)
        bs = 5
        n_blk = math.ceil(n_t / bs)
        n_sims = 10000
        idx_b = rng.integers(0, max(1, n_t - bs + 1), size=(n_sims, n_blk))
        r_mat = np.array(closed_rs, dtype=np.float64)
        blocks = np.lib.stride_tricks.sliding_window_view(r_mat, bs)
        sampled = blocks[idx_b].reshape(n_sims, -1)[:, :n_t] * mean_f
        curves = start_eq * np.cumprod(np.maximum(0.5, 1.0 + sampled), axis=1)
        finals = curves[:, -1]
        peaks = np.maximum.accumulate(curves, axis=1)
        dds = np.max((peaks - curves) / np.maximum(peaks, 1e-9), axis=1) * 100.0
        mc = {
            "median": round(float(np.median(finals)), 2),
            "p5": round(float(np.percentile(finals, 5)), 2),
            "p95": round(float(np.percentile(finals, 95)), 2),
            "dd95": round(float(np.percentile(dds, 95)), 2),
            "p_loss_pct": round(float((finals < start_eq).mean() * 100.0), 2),
        }

    return {
        "start_eq": round(start_eq, 2),
        "end_eq": round(eq, 2),
        "ret_pct": round((eq / start_eq - 1.0) * 100.0, 2),
        "max_dd_pct": round(max_dd, 2),
        "trades": len(closed_rs),
        "wr_pct": round(wins / max(len(closed_rs), 1) * 100.0, 1),
        "mean_r": round(float(np.mean(closed_rs)) if closed_rs else 0.0, 3),
        "pf": round(gp / max(gl, 1e-9), 2),
        "by_sleeve": {k: {**v, "pnl": round(v["pnl"], 2)} for k, v in sorted(by_sleeve.items())},
        "monthly": monthly,
        "mc_10k": mc,
    }


def train_and_save_ensemble(
    data_dir: Path = DATA_DIR,
    model_path: Path = DEFAULT_MODEL_PATH,
    val_quantile: int = 50,
) -> dict[str, Any]:
    """Train Multi-Setup Specialist Ensembles STRICTLY on purged IS, lock IS quantiles via VAL, test untouched OOS."""
    from liquidation_terminal.engine.liq_fp_live_engine import CORE_UNIVERSE, compute_causal_walls_4h

    # Empirically validated setup-to-timeframe & quantile map from strict VAL study:
    # 4H WALL_LIM (no 15m wall clutter), 4H/1H CASCADE_MOM, 15m/1H FP_TRAP @ IS q=65% (PF 1.13 on VAL)
    spec_cfg: dict[str, dict[str, Any]] = {
        "WALL_LIM": {"tfs": {"4H"}, "is_q": 65, "is_mkt": False, "ttl_mult": 16},
        "CASCADE_MOM": {"tfs": {"4H", "1H"}, "is_q": 40, "is_mkt": True, "ttl_mult": 1},
        "FP_TRAP": {"tfs": {"15m", "1H"}, "is_q": 65, "is_mkt": False, "ttl_mult": 4},
    }
    sl_atr_mult_by_tf = {14400: 2.5, 3600: 3.2, 900: 3.5}
    rows_by_fam: dict[str, list[tuple[Any, ...]]] = {k: [] for k in spec_cfg}

    for sym, tfs in ASSET_TFS.items():
        sp_bps = float(CORE_UNIVERSE[sym]["default_sp_bps"])
        sp_frac = sp_bps / 10000.0
        df1m, df4h = _load_parquet_sym_tf(sym, 14400, data_dir=data_dir)
        m1_ts = df1m["ts"].to_numpy(np.int64)
        m1_hi = df1m["high"].to_numpy(np.float64)
        m1_lo = df1m["low"].to_numpy(np.float64)
        m1_cl = df1m["close"].to_numpy(np.float64)
        m1_vol = df1m["volume"].to_numpy(np.float64)
        m1_tbv = df1m["taker_buy_vol"].to_numpy(np.float64)

        _, dfd1 = _load_parquet_sym_tf(sym, 86400, data_dir=data_dir)
        e233_4h = ema_series(df4h["close"].to_numpy(np.float64), 233)
        e233_d1 = ema_series(dfd1["close"].to_numpy(np.float64), 233)
        cl_4h = df4h["close"].to_numpy(np.float64)
        cl_d1 = dfd1["close"].to_numpy(np.float64)
        cts_4h = df4h["close_ts"].to_numpy(np.int64)
        cts_d1 = dfd1["close_ts"].to_numpy(np.int64)

        for tf_name, tf_sec in tfs:
            _, df = _load_parquet_sym_tf(sym, tf_sec, data_dir=data_dir)
            bars = [
                {
                    "ts": int(r.ts), "close_ts": int(r.close_ts),
                    "o": float(r.open), "h": float(r.high), "l": float(r.low), "c": float(r.close),
                    "vol": float(r.vol), "tbv": float(r.tbv), "qvol": float(r.qvol),
                    "oi": float(r.oi_coin), "top_ls": float(r.top_ls),
                    "global_ls": float(r.global_ls), "fr": float(r.funding_rate),
                }
                for r in df.itertuples()
            ]
            oi_vals = [b["oi"] for b in bars]
            arr = compute_tf_arrays(bars, oi_vals)
            _, snaps = compute_causal_walls_4h(bars, oi_vals)
            htf_cl, htf_e233, htf_cts = (cl_4h, e233_4h, cts_4h) if tf_sec < 14400 else (cl_d1, e233_d1, cts_d1)

            min_sl_sp = sp_frac * 6.5
            min_floor = SL_FLOOR_BY_TF[tf_sec] * (1.0 if tf_sec == 14400 else 1.25)
            atr_mult = sl_atr_mult_by_tf.get(tf_sec, 3.2)
            step_skip = max(2, 14400 // tf_sec)
            last_idx = {"WALL_LIM": -999, "CASCADE_MOM": -999, "FP_TRAP": -999}
            n = len(bars)

            for i in range(250, n - 1):
                bar_ts = int(arr["ts"][i])
                cts_i = int(arr["cts"][i])
                if sym != "XAUUSDT":
                    if cts_i < TS_IS_START:
                        continue
                    if (TS_VAL_START - 7 * 86400) <= cts_i < TS_VAL_START:
                        continue
                    if (TS_OOS_START - 7 * 86400) <= cts_i < TS_OOS_START:
                        continue
                split = "OOS" if (sym == "XAUUSDT" or cts_i >= TS_OOS_START) else ("VAL" if cts_i >= TS_VAL_START else "IS")

                px = float(arr["cl"][i])
                d = -1 if px < float(arr["e233"][i]) else 1
                regime = "long" if d == 1 else "short"
                opp_reg = "short" if d == 1 else "long"
                med_tr14 = float(np.median(arr["tr_pct"][max(0, i - 14) : i + 1]))
                sl_pct = max(med_tr14 * atr_mult, min_sl_sp, min_floor)
                if sp_frac / max(sl_pct, 1e-9) > 0.16:
                    continue

                b_vol = max(bars[i]["vol"], 1e-12)
                bd_pct = (2.0 * bars[i]["tbv"] - b_vol) / b_vol
                doi6 = (float(arr["oi"][i]) - float(arr["oi"][max(0, i - 6)])) / max(float(arr["oi"][max(0, i - 6)]), 1e-12)

                w_a = None
                if tf_name in spec_cfg["WALL_LIM"]["tfs"] and (i - last_idx["WALL_LIM"] >= step_skip * 2):
                    wlist = [w for w in (snaps[i] or []) if w["side"] == regime and float(w.get("norm", 0.0)) >= 0.50]
                    if wlist and 0.004 <= d * (px - float(wlist[0]["price"])) / px <= 0.06:
                        w_a = wlist[0]

                swept_b = None
                if tf_name in spec_cfg["CASCADE_MOM"]["tfs"] and (i - last_idx["CASCADE_MOM"] >= step_skip) and (d * bd_pct > 0.05) and (doi6 > 0.002):
                    for wo in (snaps[i - 1] or []):
                        if wo["side"] == opp_reg and ((d == -1 and bars[i]["l"] <= float(wo["price"])) or (d == 1 and bars[i]["h"] >= float(wo["price"]))):
                            swept_b = wo
                            break

                b_prev = bars[i - 1]
                bd_prev = (2.0 * b_prev["tbv"] - b_prev["vol"]) / max(b_prev["vol"], 1e-12)
                trap_t = tf_name in spec_cfg["FP_TRAP"]["tfs"] and (i - last_idx["FP_TRAP"] >= step_skip) and (
                    (d == -1 and b_prev["c"] > b_prev["o"] and bd_prev > 0.10 and px < b_prev["o"] and d * bd_pct > 0.04)
                    or (d == 1 and b_prev["c"] < b_prev["o"] and bd_prev < -0.10 and px > b_prev["o"] and d * bd_pct > 0.04)
                )

                if not (w_a or swept_b or trap_t):
                    continue

                t0_m1 = int(np.searchsorted(m1_ts, cts_i, side="left"))
                if t0_m1 >= len(m1_ts):
                    continue
                h_idx = int(np.searchsorted(htf_cts, cts_i, side="right")) - 1
                mtf_stack = 0.0
                if h_idx >= 235:
                    mtf_stack = 1.0 if ((d > 0 and htf_cl[h_idx] > htf_e233[h_idx]) or (d < 0 and htf_cl[h_idx] < htf_e233[h_idx])) else -1.0

                ext = extract_1m_fp_extras(bars, arr, i, d, tf_sec, m1_ts, m1_hi, m1_lo, m1_cl, m1_vol, m1_tbv)

                def _eval_and_store(fam_k: str, w_obj: dict[str, Any], entry_p: float, is_mkt: bool, ttl_s: int) -> None:
                    sl_px = entry_p * (1.0 - d * sl_pct)
                    tp_px = entry_p * (1.0 + d * 3.0 * sl_pct)
                    sim = _sim_be15_tp3_trade(m1_ts, m1_hi, m1_lo, m1_cl, t0_m1, entry_p, sl_px, tp_px, d, ttl_s, sp_frac, is_market=is_mkt)
                    if sim is None:
                        return
                    ret_r, f_ts, be_ts, ex_ts = sim
                    f22 = extract_feature_vector(arr, i, d, w_obj, sl_pct, sp_frac, mtf_stack=mtf_stack)
                    f28 = f22 + ext
                    rows_by_fam[fam_k].append((fam_k, sym, tf_name, tf_sec, bar_ts, f_ts, be_ts, ex_ts, split, float(ret_r), entry_p, sl_pct, sp_frac, f28, f22))
                    last_idx[fam_k] = i

                if w_a is not None:
                    _eval_and_store("WALL_LIM", w_a, float(w_a["price"]), False, min(96 * 3600, tf_sec * 16))
                if swept_b is not None:
                    _eval_and_store("CASCADE_MOM", swept_b, px, True, tf_sec)
                if trap_t:
                    ent_t = (px + 0.35 * (b_prev["h"] - px)) if d == -1 else (px - 0.35 * (px - b_prev["l"]))
                    nw = [w for w in (snaps[i] or []) if w["side"] == regime and abs(float(w["price"]) - ent_t) / max(ent_t, 1e-12) <= 0.015]
                    fw = {"price": ent_t, "side": regime, "norm": float(nw[0]["norm"]) if nw else 0.40, "born": i}
                    _eval_and_store("FP_TRAP", fw, ent_t, False, tf_sec * 4)

    specialists: dict[str, Any] = {}
    all_oos_frames: list[pd.DataFrame] = []
    all_val_frames: list[pd.DataFrame] = []
    cols = ["setup_type", "sym", "tf", "tf_sec", "ts", "fill_ts", "be_ts", "ex_ts", "split", "ret_r", "entry", "sl_pct", "sp_frac", "f28", "f22"]

    base_bundle: dict[str, Any] = {}
    for fam_k, cfg in spec_cfg.items():
        df_f = pd.DataFrame(rows_by_fam[fam_k], columns=cols)
        X28 = np.nan_to_num(np.vstack(df_f["f28"].values).astype(np.float64), nan=0.0, posinf=0.0, neginf=0.0)
        y_all = (df_f["ret_r"].values > 0.0).astype(np.int32)
        m_is = df_f["split"].values == "IS"
        m_val = df_f["split"].values == "VAL"
        m_oos = df_f["split"].values == "OOS"

        sc28 = StandardScaler().fit(X28[m_is])
        lr28 = LogisticRegression(C=0.12, max_iter=1000, random_state=42).fit(sc28.transform(X28[m_is]), y_all[m_is])
        df28_is = pd.DataFrame(X28[m_is], columns=list(FEATURE_NAMES_V2))
        gbm28 = lgb.LGBMClassifier(
            n_estimators=90, learning_rate=0.04, max_depth=3, num_leaves=7,
            min_child_samples=40, colsample_bytree=0.8, subsample=0.8, random_state=42, verbose=-1,
        ).fit(df28_is, y_all[m_is])

        df28_all = pd.DataFrame(X28, columns=list(FEATURE_NAMES_V2))
        p28 = 0.5 * lr28.predict_proba(sc28.transform(X28))[:, 1] + 0.5 * gbm28.predict_proba(df28_all)[:, 1]
        thr = float(np.quantile(p28[m_is], cfg["is_q"] / 100.0))
        df_f["prob"] = p28
        df_f["thr"] = thr

        sel_v = df_f[m_val & (p28 >= thr)]
        sel_o = df_f[m_oos & (p28 >= thr)]
        all_val_frames.append(sel_v)
        all_oos_frames.append(sel_o)

        specialists[fam_k] = {
            "feature_names": list(FEATURE_NAMES_V2),
            "scaler": sc28,
            "lr": lr28,
            "lgbm": gbm28,
            "threshold": thr,
            "is_quantile": int(cfg["is_q"]),
            "is_count": int(m_is.sum()),
            "val_n": int(len(sel_v)),
            "val_r": round(float(sel_v["ret_r"].sum()), 1),
            "oos_n": int(len(sel_o)),
            "oos_r": round(float(sel_o["ret_r"].sum()), 1),
        }

        if fam_k == "WALL_LIM":
            X22 = np.nan_to_num(np.vstack(df_f["f22"].values).astype(np.float64), nan=0.0, posinf=0.0, neginf=0.0)
            sc22 = StandardScaler().fit(X22[m_is])
            lr22 = LogisticRegression(C=0.12, max_iter=1000, random_state=42).fit(sc22.transform(X22[m_is]), y_all[m_is])
            df22_is = pd.DataFrame(X22[m_is], columns=list(FEATURE_NAMES))
            gbm22 = lgb.LGBMClassifier(
                n_estimators=90, learning_rate=0.04, max_depth=3, num_leaves=7,
                min_child_samples=40, colsample_bytree=0.8, subsample=0.8, random_state=42, verbose=-1,
            ).fit(df22_is, y_all[m_is])
            base_bundle = {"scaler": sc22, "lr": lr22, "lgbm": gbm22, "threshold": thr, "is_count": int(m_is.sum())}

    def _df_summary(sub: pd.DataFrame) -> dict[str, Any]:
        if sub.empty:
            return {"n": 0, "wr_pct": 0.0, "mean_r": 0.0, "tot_r": 0.0, "pf": 0.0}
        gp = float(sub.loc[sub["ret_r"] > 0, "ret_r"].sum())
        gl = float(-sub.loc[sub["ret_r"] < 0, "ret_r"].sum())
        return {
            "n": int(len(sub)),
            "wr_pct": round(float((sub["ret_r"] > 0).mean() * 100.0), 1),
            "mean_r": round(float(sub["ret_r"].mean()), 3),
            "tot_r": round(float(sub["ret_r"].sum()), 1),
            "pf": round(gp / max(gl, 1e-9), 2),
        }

    df_val_all = pd.concat(all_val_frames, ignore_index=True) if all_val_frames else pd.DataFrame()
    df_oos_all = pd.concat(all_oos_frames, ignore_index=True) if all_oos_frames else pd.DataFrame()
    val_stats = _df_summary(df_val_all)
    oos_stats = _df_summary(df_oos_all)
    val_1x = _simulate_oos_portfolio(df_val_all, start_eq=2500.0, spread_mult=1.0)
    oos_1x = _simulate_oos_portfolio(df_oos_all, start_eq=2500.0, spread_mult=1.0)
    oos_15x = _simulate_oos_portfolio(df_oos_all, start_eq=2500.0, spread_mult=1.5)

    bundle = {
        "version": "liq_fp_ensemble_v2",
        "feature_names": list(FEATURE_NAMES),
        **base_bundle,
        "specialists": specialists,
        "trail_rule": "BE15_TP3 (hold SL until +1.50R MFE -> lock +0.10R BE, 3.0R TP)",
        "val_stats": val_stats,
        "val_portfolio_1x": val_1x,
        "oos_stats": oos_stats,
        "oos_portfolio_1x": oos_1x,
        "oos_portfolio_15x": oos_15x,
    }
    Path(model_path).parent.mkdir(parents=True, exist_ok=True)
    with open(model_path, "wb") as fh:
        pickle.dump(bundle, fh, protocol=pickle.HIGHEST_PROTOCOL)
    _MODEL_CACHE[str(Path(model_path).resolve())] = bundle
    return {
        "model_path": str(model_path),
        "version": bundle["version"],
        "threshold": round(float(bundle["threshold"]), 4),
        "specialists": {k: {kk: vv for kk, vv in v.items() if kk not in ("scaler", "lr", "lgbm", "feature_names")} for k, v in specialists.items()},
        "val_stats": val_stats,
        "val_portfolio_1x": val_1x,
        "oos_stats": oos_stats,
        "oos_portfolio_1x": oos_1x,
        "oos_portfolio_15x": oos_15x,
    }


def compute_er_target_risk_usd(
    equity_usd: float,
    expected_r: float,
    er_thr: float,
    book_risk_usd: float,
    cap_usd: float = 25.0,
    base_pct: float = 0.0045,
) -> tuple[float, float, float]:
    """Conviction-weighted risk strictly capped <= min(cap_usd, 1% equity, $25.00)."""
    eq_f = float(equity_usd) if equity_usd is not None else 0.0
    cap_f = float(cap_usd) if cap_usd is not None else 0.0
    book_f = float(book_risk_usd) if book_risk_usd is not None else 0.0
    if not (math.isfinite(eq_f) and eq_f > 0.0 and math.isfinite(cap_f) and cap_f > 0.0 and math.isfinite(book_f)):
        return 0.0, 0.0, 1.0
    eq_cap = min(cap_f, eq_f * 0.01, 25.0)
    headroom = max(0.0, eq_cap - max(0.0, book_f))
    rel = max(-0.5, min(1.0, (float(expected_r) - float(er_thr)) / 0.18))
    conv = float(max(0.45, min(1.35, 0.70 + 0.65 * max(0.0, rel))))
    raw_target = eq_f * base_pct * conv
    return round(min(raw_target, headroom), 2), round(headroom, 2), round(conv, 4)


def _make_pytorch_seq_er_net(n_tab: int, n_seq_ch: int = 8):
    """Instantiate hybrid Conv1D+GRU + Tabular ResMLP SmoothL1 Expected-R architecture."""
    import torch
    import torch.nn as nn

    class FootprintSeqERNet(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.conv = nn.Sequential(
                nn.Conv1d(n_seq_ch, 24, kernel_size=3, padding=1),
                nn.GELU(),
                nn.Dropout(0.15),
            )
            self.gru = nn.GRU(24, 24, batch_first=True)
            self.tab_net = nn.Sequential(
                nn.Linear(n_tab, 48),
                nn.LayerNorm(48),
                nn.GELU(),
                nn.Dropout(0.25),
                nn.Linear(48, 32),
                nn.LayerNorm(32),
                nn.GELU(),
            )
            self.head = nn.Sequential(
                nn.Dropout(0.20),
                nn.Linear(24 + 32, 16),
                nn.GELU(),
                nn.Linear(16, 1),
            )

        def forward(self, tab: torch.Tensor, seq: torch.Tensor) -> torch.Tensor:
            s = self.conv(seq.transpose(1, 2)).transpose(1, 2)
            _, h_n = self.gru(s)
            return self.head(torch.cat([h_n[-1], self.tab_net(tab)], dim=1)).squeeze(-1)

    return FootprintSeqERNet()


def _train_pytorch_seq_er_model(
    x_tab_tr: np.ndarray,
    x_seq_tr: np.ndarray,
    y_er_tr: np.ndarray,
    sample_weight: np.ndarray | None = None,
    epochs: int = 20,
    seed: int = 2026,
) -> tuple[Any, Any, StandardScaler]:
    """Train hybrid Conv1D+GRU Sequence + Tabular ResMLP predicting Expected R with optional sample weights."""
    from sklearn.impute import SimpleImputer
    import torch
    import torch.nn as nn
    from torch.utils.data import DataLoader, TensorDataset

    torch.manual_seed(seed)
    np.random.seed(seed)

    imp = SimpleImputer(strategy="median")
    scl = StandardScaler()
    xt_tr = np.clip(scl.fit_transform(imp.fit_transform(x_tab_tr)), -6.0, 6.0).astype(np.float32)
    sw = np.ones(len(y_er_tr), dtype=np.float32) if sample_weight is None else np.asarray(sample_weight, dtype=np.float32)

    model = _make_pytorch_seq_er_net(xt_tr.shape[1], x_seq_tr.shape[2])
    ds = TensorDataset(
        torch.from_numpy(xt_tr),
        torch.from_numpy(x_seq_tr.astype(np.float32, copy=False)),
        torch.from_numpy(y_er_tr.astype(np.float32)),
        torch.from_numpy(sw),
    )
    dl = DataLoader(ds, batch_size=256, shuffle=True)
    opt = torch.optim.AdamW(model.parameters(), lr=1.5e-3, weight_decay=2.5e-2)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs)
    loss_fn = nn.SmoothL1Loss(beta=1.0, reduction="none")

    model.train()
    for _ in range(epochs):
        for bt, bs, by, bw in dl:
            opt.zero_grad()
            pred = model(bt, bs)
            loss = (loss_fn(pred, by) * bw).mean()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
        sched.step()
    model.eval()
    return model, imp, scl


def _predict_pytorch_seq_er_model(
    model: Any,
    imp: Any,
    scl: StandardScaler,
    x_tab_te: np.ndarray,
    x_seq_te: np.ndarray,
) -> np.ndarray:
    import torch

    xt_te = np.clip(scl.transform(imp.transform(x_tab_te)), -6.0, 6.0).astype(np.float32)
    model.eval()
    with torch.no_grad():
        preds = model(
            torch.from_numpy(xt_te),
            torch.from_numpy(x_seq_te.astype(np.float32, copy=False)),
        ).numpy().astype(np.float64)
    return preds


def _compute_decay_weights(
    ts_ref: int,
    ts_train: np.ndarray,
    half_life_years: float | None = 1.5,
    decay_floor: float = 0.20,
) -> np.ndarray:
    """Causal exponential recency weights floored at decay_floor (1.0 if disabled)."""
    if half_life_years is None or half_life_years <= 0:
        return np.ones(len(ts_train), dtype=np.float64)
    age_yrs = np.maximum(0.0, (float(ts_ref) - ts_train.astype(np.float64)) / (365.25 * 86400.0))
    return np.maximum(float(decay_floor), np.exp(-math.log(2.0) * age_yrs / float(half_life_years)))


def _ensure_pt_live_model(bundle: dict[str, Any]) -> Any:
    """Reconstitute FootprintSeqERNet from serialized state_dict if torch is installed; else return None."""
    if bundle.get("pt_model_live") is not None:
        return bundle["pt_model_live"]
    sd = bundle.get("pt_state_dict")
    if sd is None:
        return None
    try:
        n_tab = int(bundle.get("pt_n_tab", 36))
        n_seq = int(bundle.get("pt_n_seq_ch", 12))
        model = _make_pytorch_seq_er_net(n_tab, n_seq)
    except Exception:
        return None
    model.load_state_dict(sd)
    model.eval()
    bundle["pt_model_live"] = model
    return model


def load_ensemble_v3(model_path: Path = DEFAULT_MODEL_PATH_V3) -> dict[str, Any] | None:
    """Load v3 5-model Expected-R ensemble artifact with cached state_dict reconstitution."""
    bundle = load_ensemble(model_path=model_path)
    if bundle is not None and bundle.get("version") == "liq_fp_ensemble_v3":
        _ensure_pt_live_model(bundle)
    return bundle


def _predict_v3_matrix(
    x_tab: np.ndarray,
    x_seq: np.ndarray,
    bundle: dict[str, Any],
) -> tuple[np.ndarray, dict[str, np.ndarray]]:
    """Predict Expected-R across all 5 v3 models with zero feature-name warnings."""
    fnames = list(bundle["feature_names"])
    x_arr = np.nan_to_num(np.asarray(x_tab, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)
    df_x = pd.DataFrame(x_arr, columns=fnames)
    per_m: dict[str, np.ndarray] = {}

    if bundle.get("HuberLinear_ER") is not None:
        per_m["HuberLinear_ER"] = np.asarray(bundle["HuberLinear_ER"].predict(x_arr), dtype=np.float64)
    if bundle.get("LightGBM_Huber_ER") is not None:
        with LGB_PREDICT_LOCK:
            per_m["LightGBM_Huber_ER"] = np.asarray(bundle["LightGBM_Huber_ER"].predict(df_x), dtype=np.float64)
    if bundle.get("XGBoost_Huber_ER") is not None:
        per_m["XGBoost_Huber_ER"] = np.asarray(bundle["XGBoost_Huber_ER"].predict(x_arr), dtype=np.float64)
    if bundle.get("CatBoost_Huber_ER") is not None:
        per_m["CatBoost_Huber_ER"] = np.asarray(bundle["CatBoost_Huber_ER"].predict(x_arr), dtype=np.float64)

    pt_m = _ensure_pt_live_model(bundle)
    if pt_m is not None and bundle.get("pt_imp") is not None and bundle.get("pt_scl") is not None:
        seq_arr = np.nan_to_num(np.asarray(x_seq, dtype=np.float32), nan=0.0, posinf=0.0, neginf=0.0)
        per_m["PyTorch_SeqResNet_ER"] = _predict_pytorch_seq_er_model(
            pt_m, bundle["pt_imp"], bundle["pt_scl"], x_arr, seq_arr,
        )

    weights = bundle.get("weights", BLEND_V3_WEIGHTS)
    w_sum = sum(float(weights.get(k, 0.0)) for k in per_m)
    if w_sum > 0.0:
        blend = sum(float(weights.get(k, 0.0)) * arr_p for k, arr_p in per_m.items()) / w_sum
    elif per_m:
        blend = np.mean(np.stack(list(per_m.values()), axis=0), axis=0)
    else:
        blend = np.zeros(len(x_arr), dtype=np.float64)
    return np.asarray(blend, dtype=np.float64), per_m


def _fit_er_calibrator(raw_preds: np.ndarray, y_r: np.ndarray) -> tuple[float, float]:
    """Fit monotone 1D OLS affine map raw_huber -> true Expected-R cleanly."""
    if len(raw_preds) < 20:
        return 1.0, 0.0
    x = np.asarray(raw_preds, dtype=np.float64)
    y = np.asarray(y_r, dtype=np.float64)
    vx = float(np.var(x))
    if vx <= 1e-10:
        return 1.0, float(np.mean(y) - np.mean(x))
    slope = float(np.cov(x, y, ddof=0)[0, 1] / vx)
    slope = float(max(0.35, min(3.5, slope)))
    intercept = float(np.mean(y) - slope * np.mean(x))
    return slope, intercept


def _apply_er_calibrator(raw_preds: np.ndarray, slope: float, intercept: float) -> np.ndarray:
    return np.asarray(raw_preds, dtype=np.float64) * float(slope) + float(intercept)


def _calibrate_er_threshold(preds: np.ndarray, y_r: np.ndarray, min_trades: int = 40) -> float:
    """Select Expected-R gate over selective VAL quantiles (0.80..0.94) maximizing stressed R * PF."""
    if len(preds) == 0:
        return 0.0
    floor_n = min(int(min_trades), max(5, len(preds) // 16))
    best_thr = float(np.quantile(preds, 0.88))
    best_score = -1e18
    for q in (0.80, 0.84, 0.88, 0.90, 0.92, 0.94):
        thr = float(np.quantile(preds, q))
        m = preds >= thr
        n_sel = int(m.sum())
        if n_sel < floor_n:
            continue
        rs = y_r[m]
        gp = float(rs[rs > 0].sum())
        gl = float(-rs[rs < 0].sum())
        pf = gp / max(gl, 1e-6)
        mean_r = float(rs.mean())
        sc = (mean_r - 0.06) * math.sqrt(float(min(n_sel, 320))) * min(3.0, pf)
        if sc > best_score:
            best_score = sc
            best_thr = thr
    return round(best_thr, 4)


def fit_er_ensemble_v3(
    x_tr: np.ndarray,
    x_seq_tr: np.ndarray,
    y_tr: np.ndarray,
    x_val: np.ndarray | None = None,
    x_seq_val: np.ndarray | None = None,
    y_val: np.ndarray | None = None,
    sample_weight: np.ndarray | None = None,
    epochs: int = 12,
    seed: int = 2026,
) -> dict[str, Any]:
    """Fit regularized 5-model Expected-R ensemble (HuberLinear, LightGBM, XGBoost, CatBoost, PyTorch SeqResNet)."""
    import catboost as cb
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import HuberRegressor
    from sklearn.pipeline import Pipeline
    import xgboost as xgb
    from liquidation_terminal.engine.liq_fp_features import SEQ_CHANNELS, SEQ_LEN, UNIFIED_FEATURE_NAMES

    fnames = list(UNIFIED_FEATURE_NAMES)
    x_arr = np.nan_to_num(np.asarray(x_tr, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)
    seq_arr = np.nan_to_num(np.asarray(x_seq_tr, dtype=np.float32), nan=0.0, posinf=0.0, neginf=0.0)
    y_fit = np.clip(np.asarray(y_tr, dtype=np.float64), -1.5, 4.0)
    sw = None if sample_weight is None else np.asarray(sample_weight, dtype=np.float64)

    lin = Pipeline([
        ("imp", SimpleImputer(strategy="median")),
        ("scl", StandardScaler()),
        ("reg", HuberRegressor(alpha=60.0, epsilon=1.35, max_iter=500)),
    ])
    lin.fit(x_arr, y_fit, **({"reg__sample_weight": sw} if sw is not None else {}))

    df_x = pd.DataFrame(x_arr, columns=fnames)
    gbm = lgb.LGBMRegressor(
        objective="huber", alpha=1.25, n_estimators=170, learning_rate=0.025,
        max_depth=3, num_leaves=8, min_child_samples=max(10, min(65, len(x_arr) // 5)),
        subsample=0.75, subsample_freq=1, colsample_bytree=0.65,
        reg_alpha=2.0, reg_lambda=15.0, random_state=seed, n_jobs=4, verbose=-1,
    )
    gbm.fit(df_x, y_fit, sample_weight=sw)

    xm = xgb.XGBRegressor(
        objective="reg:pseudohubererror", huber_slope=1.25, n_estimators=170, learning_rate=0.025,
        max_depth=3, min_child_weight=max(5, min(50, len(x_arr) // 8)), subsample=0.75,
        colsample_bytree=0.65, reg_alpha=2.0, reg_lambda=15.0,
        tree_method="hist", random_state=seed, n_jobs=4,
    )
    xm.fit(x_arr, y_fit, sample_weight=sw)

    cm = cb.CatBoostRegressor(
        loss_function="Huber:delta=1.25", iterations=260, learning_rate=0.025,
        depth=4, l2_leaf_reg=18.0, random_seed=seed, thread_count=4, verbose=0,
    )
    cm.fit(x_arr, y_fit, sample_weight=sw)

    pt_model, pt_imp, pt_scl = _train_pytorch_seq_er_model(
        x_arr, seq_arr, y_fit, sample_weight=sw, epochs=epochs, seed=seed,
    )

    bundle: dict[str, Any] = {
        "version": "liq_fp_ensemble_v3",
        "feature_names": fnames,
        "seq_channels": list(SEQ_CHANNELS),
        "seq_len": SEQ_LEN,
        "weights": dict(BLEND_V3_WEIGHTS),
        "HuberLinear_ER": lin,
        "LightGBM_Huber_ER": gbm,
        "XGBoost_Huber_ER": xm,
        "CatBoost_Huber_ER": cm,
        "pt_state_dict": {k: v.cpu() for k, v in pt_model.state_dict().items()},
        "pt_imp": pt_imp,
        "pt_scl": pt_scl,
        "pt_n_tab": int(x_arr.shape[1]),
        "pt_n_seq_ch": int(seq_arr.shape[2]),
        "pt_model_live": pt_model,
        "er_cal_slope": 1.0,
        "er_cal_intercept": 0.0,
        "er_threshold": 0.0,
        "er_thresholds": {},
    }
    if x_val is not None and x_seq_val is not None and y_val is not None and len(x_val) > 0:
        val_raw, _ = _predict_v3_matrix(x_val, x_seq_val, bundle)
        y_va = np.asarray(y_val, dtype=np.float64)
        slope, intercept = _fit_er_calibrator(val_raw, y_va)
        bundle["er_cal_slope"] = slope
        bundle["er_cal_intercept"] = intercept
        val_cal = _apply_er_calibrator(val_raw, slope, intercept)
        bundle["er_threshold"] = _calibrate_er_threshold(val_cal, y_va, min_trades=max(10, len(val_cal) // 6))
    return bundle


def score_setup_v3(
    vec_36: list[float] | np.ndarray,
    seq_16x12: np.ndarray | None,
    bundle: dict[str, Any],
    setup_type: str = "PILLAR_CASCADE_MOM",
    min_er_override: float | None = None,
) -> dict[str, Any]:
    """Score one candidate with the 5-model Expected-R v3 ensemble (zero warnings)."""
    from liquidation_terminal.engine.liq_fp_features import SEQ_CHANNELS, SEQ_LEN

    fnames = list(bundle["feature_names"])
    x_tab = np.asarray(vec_36[: len(fnames)], dtype=np.float64).reshape(1, len(fnames))
    n_seq = int(bundle.get("pt_n_seq_ch", len(SEQ_CHANNELS)))
    s_len = int(bundle.get("seq_len", SEQ_LEN))
    if seq_16x12 is None:
        x_seq = np.zeros((1, s_len, n_seq), dtype=np.float32)
    else:
        x_seq = np.asarray(seq_16x12, dtype=np.float32).reshape(1, s_len, n_seq)

    blend_raw, per_m = _predict_v3_matrix(x_tab, x_seq, bundle)
    slope = float(bundle.get("er_cal_slope", 1.0))
    intercept = float(bundle.get("er_cal_intercept", 0.0))
    er = float(_apply_er_calibrator(blend_raw, slope, intercept)[0])
    per_thr = (bundle.get("er_thresholds") or {}).get(setup_type)
    thr = float(min_er_override) if min_er_override is not None else float(
        per_thr if per_thr is not None else bundle.get("er_threshold", 0.0)
    )
    per_scalar = {k: round(float(v[0]) * slope + intercept, 4) for k, v in per_m.items()}
    votes = sum(1 for v in per_scalar.values() if v > 0.0)
    rel = max(0.0, min(1.0, (er - thr) / 0.18))
    conv = float(max(0.45, min(1.35, 0.70 + 0.65 * rel)))
    return {
        "expected_r": round(er, 4),
        "raw_huber_er": round(float(blend_raw[0]), 4),
        "er_thr": round(thr, 4),
        "ml_pass": bool(er >= thr),
        "confluence_votes": int(votes),
        "total_models": len(per_scalar),
        "conv_mult": round(conv, 4),
        "per_model": per_scalar,
    }


def _find_fill_idx(m1_ts: np.ndarray, m1_hi: np.ndarray, m1_lo: np.ndarray, t0_idx: int, entry: float, side: int, ttl_sec: int, is_market: bool) -> int:
    """Locate 1m entry bar index for market or TTL-bounded passive limit fill."""
    n1 = len(m1_ts)
    if t0_idx >= n1:
        return -1
    if is_market:
        return int(t0_idx)
    end_lim_ts = int(m1_ts[t0_idx]) + int(ttl_sec)
    e_idx = int(np.searchsorted(m1_ts, end_lim_ts, side="right"))
    slc = slice(t0_idx, e_idx)
    hits = np.flatnonzero(m1_lo[slc] <= entry) if side == 1 else np.flatnonzero(m1_hi[slc] >= entry)
    if len(hits) == 0:
        return -1
    return int(t0_idx + int(hits[0]))


def _chand_update_scalar(
    is_buy: bool, e: float, risk: float, cur_sl: float, best_px: float,
    closed_atr: float, fav_px: float, max_r_seen: float,
    be_r: float, step2_r: float, trail_atr_mult: float,
) -> tuple[float, float, float]:
    new_best = max(best_px, fav_px) if is_buy else min(best_px, fav_px)
    mfe_r = (new_best - e) / risk if is_buy else (e - new_best) / risk
    max_r = max(max_r_seen, mfe_r)
    if max_r < be_r:
        return cur_sl, max_r, new_best
    cand = (e + 0.10 * risk) if is_buy else (e - 0.10 * risk)
    if max_r >= step2_r:
        step_c = (e + 1.00 * risk) if is_buy else (e - 1.00 * risk)
        if (is_buy and step_c > cand) or ((not is_buy) and step_c < cand):
            cand = step_c
    if trail_atr_mult > 0.0 and closed_atr > 0.0:
        ch_c = (new_best - trail_atr_mult * closed_atr) if is_buy else (new_best + trail_atr_mult * closed_atr)
        if (is_buy and ch_c > cand) or ((not is_buy) and ch_c < cand):
            cand = ch_c
    new_sl = max(cur_sl, cand) if is_buy else min(cur_sl, cand)
    return new_sl, max_r, new_best


try:
    from numba import njit as _njit
except Exception:  # pragma: no cover
    def _njit(fn=None, **kwargs):
        return fn if fn is not None else (lambda f: f)


@_njit
def _chand_loop_nb(
    m1_ts: np.ndarray, m1_hi: np.ndarray, m1_lo: np.ndarray, m1_cl: np.ndarray,
    fill_idx: int, max_hold: int, entry: float, sl_orig: float, side: int,
    sp_frac: float, tf_cts: np.ndarray, tf_atr: np.ndarray, tf_ptr_init: int,
    be_r: float, step2_r: float, trail_atr_mult: float, max_tp_r: float,
) -> tuple[float, int, int, int]:
    is_buy = side == 1
    risk = abs(entry - sl_orig)
    cur_sl = sl_orig
    best_px = entry
    fav_px = entry
    max_r = 0.0
    be_ts = -1
    tp_emg = entry + max_tp_r * risk if is_buy else entry - max_tp_r * risk
    sp_r = (entry * sp_frac) / risk
    fill_t = int(m1_ts[fill_idx])
    tf_ptr = tf_ptr_init
    n_tf = len(tf_cts)

    for j in range(fill_idx, max_hold):
        t_j = int(m1_ts[j])
        hi_j = float(m1_hi[j])
        lo_j = float(m1_lo[j])
        if is_buy:
            if lo_j <= cur_sl:
                return (cur_sl - entry) / risk - sp_r, fill_t, (be_ts if be_ts >= 0 else t_j), t_j
            if hi_j >= tp_emg:
                return max_tp_r - sp_r, fill_t, (be_ts if be_ts >= 0 else t_j), t_j
            if hi_j > fav_px:
                fav_px = hi_j
        else:
            if hi_j >= cur_sl:
                return (entry - cur_sl) / risk - sp_r, fill_t, (be_ts if be_ts >= 0 else t_j), t_j
            if lo_j <= tp_emg:
                return max_tp_r - sp_r, fill_t, (be_ts if be_ts >= 0 else t_j), t_j
            if lo_j < fav_px:
                fav_px = lo_j

        while tf_ptr < n_tf and (t_j + 60) >= int(tf_cts[tf_ptr]):
            closed_atr = float(tf_atr[tf_ptr])
            new_best = max(best_px, fav_px) if is_buy else min(best_px, fav_px)
            mfe_r = (new_best - entry) / risk if is_buy else (entry - new_best) / risk
            if mfe_r > max_r:
                max_r = mfe_r
            best_px = new_best
            if max_r >= be_r:
                cand = (entry + 0.10 * risk) if is_buy else (entry - 0.10 * risk)
                if max_r >= step2_r:
                    step_c = (entry + 1.00 * risk) if is_buy else (entry - 1.00 * risk)
                    if (is_buy and step_c > cand) or ((not is_buy) and step_c < cand):
                        cand = step_c
                if trail_atr_mult > 0.0 and closed_atr > 0.0:
                    ch_c = (new_best - trail_atr_mult * closed_atr) if is_buy else (new_best + trail_atr_mult * closed_atr)
                    if (is_buy and ch_c > cand) or ((not is_buy) and ch_c < cand):
                        cand = ch_c
                cur_sl = max(cur_sl, cand) if is_buy else min(cur_sl, cand)
            if be_ts < 0 and ((is_buy and cur_sl >= entry) or ((not is_buy) and cur_sl <= entry)):
                be_ts = t_j
            tf_ptr += 1

    px_end = float(m1_cl[max_hold - 1])
    t_end = int(m1_ts[max_hold - 1])
    return (side * (px_end - entry)) / risk - sp_r, fill_t, (be_ts if be_ts >= 0 else t_end), t_end


@_njit
def _be15_loop_nb(
    m1_ts: np.ndarray, m1_hi: np.ndarray, m1_lo: np.ndarray, m1_cl: np.ndarray,
    fill_idx: int, max_hold: int, entry: float, sl_orig: float, tp_px: float, side: int, sp_frac: float,
) -> tuple[float, int, int, int]:
    is_buy = side == 1
    risk = abs(entry - sl_orig)
    cur_sl = sl_orig
    max_r = 0.0
    be_ts = -1
    sp_r = (entry * sp_frac) / risk
    fill_t = int(m1_ts[fill_idx])
    for j in range(fill_idx, max_hold):
        t_j = int(m1_ts[j])
        hi_j = float(m1_hi[j])
        lo_j = float(m1_lo[j])
        if is_buy:
            if lo_j <= cur_sl:
                return (cur_sl - entry) / risk - sp_r, fill_t, (be_ts if be_ts >= 0 else t_j), t_j
            if hi_j >= tp_px:
                return 3.0 - sp_r, fill_t, (be_ts if be_ts >= 0 else t_j), t_j
            fav_r = (hi_j - entry) / risk
        else:
            if hi_j >= cur_sl:
                return (entry - cur_sl) / risk - sp_r, fill_t, (be_ts if be_ts >= 0 else t_j), t_j
            if lo_j <= tp_px:
                return 3.0 - sp_r, fill_t, (be_ts if be_ts >= 0 else t_j), t_j
            fav_r = (entry - lo_j) / risk
        if fav_r > max_r:
            max_r = fav_r
        if max_r >= 1.50:
            cand = (entry + 0.10 * risk) if is_buy else (entry - 0.10 * risk)
            cur_sl = max(cur_sl, cand) if is_buy else min(cur_sl, cand)
            if be_ts < 0:
                be_ts = t_j
    px_end = float(m1_cl[max_hold - 1])
    t_end = int(m1_ts[max_hold - 1])
    return (side * (px_end - entry)) / risk - sp_r, fill_t, (be_ts if be_ts >= 0 else t_end), t_end


def _sim_chandelier_1m_trade(
    m1_ts: np.ndarray,
    m1_hi: np.ndarray,
    m1_lo: np.ndarray,
    m1_cl: np.ndarray,
    t0_idx: int,
    entry: float,
    sl_orig: float,
    side: int,
    ttl_sec: int,
    sp_frac: float,
    tf_cts: np.ndarray,
    tf_atr: np.ndarray,
    is_market: bool = True,
    be_r: float = 1.25,
    step2_r: float = 2.0,
    trail_atr_mult: float = 3.5,
    max_tp_r: float = 5.0,
    max_hold_days: int = 12,
) -> tuple[float, int, int, int] | None:
    """1m-exact execution with closed-TF-bar ATR Chandelier + BE-Lock ratchets."""
    fill_idx = _find_fill_idx(m1_ts, m1_hi, m1_lo, t0_idx, entry, side, ttl_sec, is_market)
    if fill_idx < 0:
        return None
    risk = abs(float(entry) - float(sl_orig))
    if risk <= 1e-12:
        return None
    max_hold = min(len(m1_ts), fill_idx + max_hold_days * 1440)
    fill_t = int(m1_ts[fill_idx])
    tf_ptr = int(np.searchsorted(tf_cts, fill_t + 60, side="left"))
    r, ft, bt, et = _chand_loop_nb(
        m1_ts, m1_hi, m1_lo, m1_cl, fill_idx, max_hold,
        float(entry), float(sl_orig), int(side), float(sp_frac),
        tf_cts, tf_atr, tf_ptr, float(be_r), float(step2_r), float(trail_atr_mult), float(max_tp_r),
    )
    return float(r), int(ft), int(bt), int(et)


def _sim_be15_tp3_v3_fast(
    m1_ts: np.ndarray, m1_hi: np.ndarray, m1_lo: np.ndarray, m1_cl: np.ndarray,
    t0_idx: int, entry: float, sl_orig: float, tp_px: float, side: int, ttl_sec: int, sp_frac: float,
    is_market: bool = False,
) -> tuple[float, int, int, int] | None:
    fill_idx = _find_fill_idx(m1_ts, m1_hi, m1_lo, t0_idx, entry, side, ttl_sec, is_market)
    if fill_idx < 0:
        return None
    if abs(float(entry) - float(sl_orig)) <= 1e-12:
        return None
    max_hold = min(len(m1_ts), fill_idx + 10 * 1440)
    r, ft, bt, et = _be15_loop_nb(
        m1_ts, m1_hi, m1_lo, m1_cl, fill_idx, max_hold, float(entry), float(sl_orig), float(tp_px), int(side), float(sp_frac),
    )
    return float(r), int(ft), int(bt), int(et)


def _load_v3_sym_tf(
    sym: str,
    tf_sec: int,
    data_dir: Path = DATA_DIR,
    df_m: pd.DataFrame | None = None,
    df_fr: pd.DataFrame | None = None,
    min_ts: int = 0,
) -> pd.DataFrame:
    """Load TF bars via CoinGlass cache (4H/2H) or fast DuckDB arg_max 1m aggregation (1H/15m)."""
    from historical_data.paths import funding_path, klines_path, metrics_full_path, orderflow_tf_path

    con = duckdb.connect()
    p1 = str(klines_path(sym, "1M", base_dir=data_dir))
    pm = str(metrics_full_path(sym, base_dir=data_dir))
    pf = str(funding_path(sym, base_dir=data_dir))

    tf_tag = {14400: "4H", 7200: "2H", 3600: "1H", 900: "15M"}.get(tf_sec)
    cache_path = orderflow_tf_path(sym, tf_tag, base_dir=data_dir) if tf_tag else None

    if cache_path is not None and cache_path.exists():
        df_tf = pd.read_parquet(cache_path).sort_values("ts").reset_index(drop=True)
        df_tf = df_tf.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "vol", "bv": "tbv", "end_ts": "close_ts"})
        df_tf["qvol"] = df_tf["vol"] * df_tf["close"]
    else:
        w_sql = f"WHERE bar_1m >= {int(min_ts)}" if min_ts > 0 else ""
        df_tf = con.execute(
            f"""
            SELECT
                (bar_1m // {int(tf_sec)}) * {int(tf_sec)} AS ts,
                ((bar_1m // {int(tf_sec)}) * {int(tf_sec)}) + {int(tf_sec)} AS close_ts,
                arg_min(open, bar_1m) AS open,
                MAX(high) AS high,
                MIN(low) AS low,
                arg_max(close, bar_1m) AS close,
                SUM(volume) AS vol,
                SUM(taker_buy_vol) AS tbv,
                SUM(volume * close) AS qvol,
                arg_max(0.5 * (high + low), volume) AS poc,
                BOOL_OR(false) AS _dummy,
                (arg_max(CASE WHEN volume > 0 THEN taker_buy_vol / volume ELSE 0.5 END, high) < 0.15 AND arg_max(volume, high) > 0) AS zero_top,
                (arg_max(CASE WHEN volume > 0 THEN (volume - taker_buy_vol) / volume ELSE 0.5 END, -low) < 0.15 AND arg_max(volume, -low) > 0) AS zero_bot,
                SUM(CASE WHEN volume > 0 AND taker_buy_vol >= 0.72 * volume THEN 1 ELSE 0 END) AS buy_imb,
                SUM(CASE WHEN volume > 0 AND (volume - taker_buy_vol) >= 0.72 * volume THEN 1 ELSE 0 END) AS sell_imb
            FROM '{p1}' {w_sql}
            GROUP BY 1, 2
            ORDER BY 1
            """
        ).fetchdf()
        df_tf.drop(columns=["_dummy"], inplace=True)

    if df_m is None:
        df_m = con.execute(f"SELECT ts AS mts, oi_coin, oi_usd, top_ls, global_ls, taker_ls FROM '{pm}' ORDER BY ts").fetchdf()
    df_tf = pd.merge_asof(df_tf.sort_values("close_ts"), df_m, left_on="close_ts", right_on="mts", direction="backward")

    m_bts = (df_m["mts"].to_numpy(np.int64) // tf_sec) * tf_sec
    oi_min = df_m.assign(_bts=m_bts).groupby("_bts", sort=True)["oi_coin"].min()
    df_tf["min_oi_bar"] = df_tf["ts"].map(oi_min)
    prev_oi = df_tf["oi_coin"].shift(1).replace(0, np.nan)
    drop_pct = ((df_tf["min_oi_bar"] - prev_oi) / prev_oi * 100.0).replace([np.inf, -np.inf], np.nan).fillna(0.0)
    win = max(24, min(192, int(round(96.0 / max(0.25, tf_sec / 3600.0)))))
    df_tf["z_intrabar_drop"] = ((drop_pct - drop_pct.rolling(win, min_periods=12).mean()) / drop_pct.rolling(win, min_periods=12).std().replace(0, np.nan)).fillna(0.0)

    if df_fr is None:
        df_fr = con.execute(f"SELECT ts AS fts, funding_rate FROM '{pf}' ORDER BY ts").fetchdf()
    df_tf = pd.merge_asof(df_tf, df_fr, left_on="close_ts", right_on="fts", direction="backward")
    if "fund_bp" in df_tf.columns:
        fb = pd.to_numeric(df_tf["fund_bp"], errors="coerce")
        df_tf["funding_rate"] = np.where(fb.notna() & (fb != 0.0), fb / 10000.0, df_tf["funding_rate"].fillna(0.0))
    df_tf.fillna(
        {"oi_coin": 0.0, "oi_usd": 0.0, "top_ls": 1.0, "global_ls": 1.0, "taker_ls": 1.0, "funding_rate": 0.0},
        inplace=True,
    )
    return df_tf.sort_values("ts").reset_index(drop=True)


def _df_to_unified_bars(df: pd.DataFrame) -> list[dict[str, Any]]:
    """Convert merged TF DataFrame into bar dicts matching live telemetry schema."""
    fp_cols = (
        "poc", "zero_top", "zero_bot", "buy_imb", "sell_imb",
        "cg_abs_b", "cg_abs_s", "cg_div_b", "cg_div_s", "cg_exh_b",
        "cg_exh_s", "cg_trap_b", "cg_trap_s", "cg_sdiv_b", "cg_sdiv_s",
        "vpin_rank", "vwz48", "z_intrabar_drop",
    )
    present = [c for c in fp_cols if c in df.columns]
    cols_base = ["ts", "close_ts", "open", "high", "low", "close", "vol", "tbv", "qvol", "oi_coin", "top_ls", "global_ls", "funding_rate"]
    records = df[cols_base + present].to_dict(orient="records")
    out: list[dict[str, Any]] = []
    for r in records:
        d: dict[str, Any] = {
            "ts": int(r["ts"]),
            "close_ts": int(r["close_ts"]),
            "o": float(r["open"]),
            "h": float(r["high"]),
            "l": float(r["low"]),
            "c": float(r["close"]),
            "vol": float(r["vol"]),
            "tbv": float(r["tbv"]),
            "qvol": float(r["qvol"]),
            "oi": float(r["oi_coin"]),
            "top_ls": float(r["top_ls"]),
            "global_ls": float(r["global_ls"]),
            "fr": float(r["funding_rate"]),
        }
        for c in present:
            v = r[c]
            if c in ("zero_top", "zero_bot") or c.startswith("cg_"):
                d[c] = bool(v) if v == v else False
            elif c in ("buy_imb", "sell_imb"):
                d[c] = int(v) if v == v else 0
            else:
                d[c] = float(v) if v == v else None
        out.append(d)
    return out


def _simulate_oos_portfolio_v3(
    df_sub: pd.DataFrame,
    start_eq: float = 2500.0,
    spread_mult: float = 1.0,
    max_per_sym: int = 2,
    n_mc: int = 20000,
) -> dict[str, Any]:
    """Chronological v3 portfolio simulation with orthogonal stacking (max 2/sym), 1% cap, and 20K MC."""
    empty = {
        "start_eq": round(start_eq, 2), "end_eq": round(start_eq, 2), "ret_pct": 0.0,
        "max_dd_pct": 0.0, "max_open_risk_usd": 0.0, "trades": 0, "wr_pct": 0.0,
        "mean_r": 0.0, "pf": 0.0, "by_setup": {}, "by_sleeve": {}, "monthly": {},
        "mc_20k": {"median": round(start_eq, 2), "p5": round(start_eq, 2), "p95": round(start_eq, 2), "dd95": 0.0, "p_loss_pct": 0.0, "n_sims": n_mc},
    }
    if df_sub.empty:
        return empty

    events = df_sub.sort_values("fill_ts").reset_index(drop=True)
    eq = float(start_eq)
    peak_eq = eq
    max_dd = 0.0
    max_open_risk = 0.0
    # (be_ts, ex_ts, risk_usd, pnl_usd, tf, sym, setup_type)
    active: list[tuple[int, int, float, float, str, str, str]] = []
    closed_pnls: list[float] = []
    closed_rs: list[float] = []
    closed_ts: list[int] = []
    by_setup: dict[str, dict[str, float]] = {}
    by_sleeve: dict[str, dict[str, float]] = {}

    def settle(until_ts: int) -> None:
        nonlocal eq, peak_eq, max_dd
        active.sort(key=lambda x: x[1])
        while active and active[0][1] <= until_ts:
            _, ex_t, _, pnl, _, _, _ = active.pop(0)
            eq += pnl
            if eq > peak_eq:
                peak_eq = eq
            dd = (peak_eq - eq) / max(peak_eq, 1e-9) * 100.0
            if dd > max_dd:
                max_dd = dd
            closed_pnls.append(pnl)
            closed_ts.append(ex_t)

    for r in events.itertuples():
        now_t = int(r.fill_ts)
        settle(now_t)
        sym_live = [x for x in active if x[5] == str(r.sym)]
        if len(sym_live) >= int(max_per_sym):
            continue
        if any(x[6] == str(r.setup_type) for x in sym_live):
            continue

        open_risk = sum(x[2] for x in active if x[0] > now_t)
        cap_eff = min(25.0, eq * 0.01)
        er_val = float(getattr(r, "expected_r", 0.05))
        er_thr = float(getattr(r, "er_thr", 0.0))
        target_usd, headroom, _ = compute_er_target_risk_usd(eq, er_val, er_thr, open_risk, cap_usd=cap_eff)
        if str(r.tf) == "15m":
            open_15m = sum(x[2] for x in active if x[0] > now_t and x[4] == "15m")
            headroom = min(headroom, max(0.0, 0.50 * cap_eff - open_15m))
        if headroom <= 0.0:
            continue

        vmin, vstep, units = OFFLINE_CONTRACT[str(r.sym)]
        stressed_unit_risk = 1.05 * float(r.entry) * float(r.sl_pct) * units
        min_lot_risk = vmin * stressed_unit_risk
        if min_lot_risk > headroom:
            continue
        lots = max(vmin, math.floor((target_usd / max(stressed_unit_risk, 1e-9)) / vstep) * vstep)
        actual_risk = lots * float(r.entry) * float(r.sl_pct) * units
        stressed_book_risk = lots * stressed_unit_risk
        if stressed_book_risk > headroom:
            lots = vmin
            actual_risk = vmin * float(r.entry) * float(r.sl_pct) * units
            stressed_book_risk = min_lot_risk

        max_open_risk = max(max_open_risk, open_risk + stressed_book_risk)
        extra_sp_r = ((spread_mult - 1.0) * float(r.sp_frac)) / max(float(r.sl_pct), 1e-9)
        net_r = float(r.ret_r) - extra_sp_r
        pnl_usd = net_r * actual_risk
        active.append((int(r.be_ts), int(r.ex_ts), stressed_book_risk, pnl_usd, str(r.tf), str(r.sym), str(r.setup_type)))
        closed_rs.append(net_r)

        st_k = str(r.setup_type)
        ds = by_setup.setdefault(st_k, {"n": 0, "wins": 0, "pnl": 0.0})
        ds["n"] += 1
        ds["wins"] += int(net_r > 0)
        ds["pnl"] += pnl_usd

        sl_k = f"{str(r.sym)[:3]}_{r.tf}"
        dl = by_sleeve.setdefault(sl_k, {"n": 0, "wins": 0, "pnl": 0.0})
        dl["n"] += 1
        dl["wins"] += int(net_r > 0)
        dl["pnl"] += pnl_usd

    settle(10**12)
    wins = sum(1 for rx in closed_rs if rx > 0)
    gp = sum(p for p in closed_pnls if p > 0)
    gl = -sum(p for p in closed_pnls if p < 0)
    monthly: dict[str, float] = {}
    cur_m_eq = start_eq
    if closed_ts:
        df_m = pd.DataFrame({"ts": closed_ts, "pnl": closed_pnls}).sort_values("ts")
        df_m["ym"] = pd.to_datetime(df_m["ts"], unit="s", utc=True).dt.strftime("%Y-%m")
        for ym, grp in df_m.groupby("ym", sort=True):
            mpnl = float(grp["pnl"].sum())
            monthly[ym] = round(mpnl / max(cur_m_eq, 1.0) * 100.0, 2)
            cur_m_eq += mpnl

    mc = {"median": round(eq, 2), "p5": round(eq, 2), "p95": round(eq, 2), "dd95": round(max_dd, 2), "p_loss_pct": 0.0, "n_sims": n_mc}
    if len(closed_rs) >= 20:
        rng = np.random.default_rng(42)
        mean_f = float(np.mean([abs(p) / max(abs(rr) * start_eq, 1e-6) for p, rr in zip(closed_pnls, closed_rs) if abs(rr) > 0.01]) or 0.0045)
        n_t = len(closed_rs)
        bs = 5
        n_blk = math.ceil(n_t / bs)
        idx_b = rng.integers(0, max(1, n_t - bs + 1), size=(n_mc, n_blk))
        r_mat = np.array(closed_rs, dtype=np.float64)
        blocks = np.lib.stride_tricks.sliding_window_view(r_mat, bs)
        sampled = blocks[idx_b].reshape(n_mc, -1)[:, :n_t] * mean_f
        curves = start_eq * np.cumprod(np.maximum(0.5, 1.0 + sampled), axis=1)
        finals = curves[:, -1]
        peaks = np.maximum.accumulate(curves, axis=1)
        dds = np.max((peaks - curves) / np.maximum(peaks, 1e-9), axis=1) * 100.0
        mc = {
            "median": round(float(np.median(finals)), 2),
            "p5": round(float(np.percentile(finals, 5)), 2),
            "p95": round(float(np.percentile(finals, 95)), 2),
            "dd95": round(float(np.percentile(dds, 95)), 2),
            "p_loss_pct": round(float((finals < start_eq).mean() * 100.0), 2),
            "n_sims": int(n_mc),
        }

    return {
        "start_eq": round(start_eq, 2),
        "end_eq": round(eq, 2),
        "ret_pct": round((eq / start_eq - 1.0) * 100.0, 2),
        "max_dd_pct": round(max_dd, 2),
        "max_open_risk_usd": round(max_open_risk, 2),
        "trades": len(closed_rs),
        "wr_pct": round(wins / max(len(closed_rs), 1) * 100.0, 1),
        "mean_r": round(float(np.mean(closed_rs)) if closed_rs else 0.0, 3),
        "pf": round(gp / max(gl, 1e-9), 2),
        "by_setup": {k: {**v, "pnl": round(v["pnl"], 2)} for k, v in sorted(by_setup.items())},
        "by_sleeve": {k: {**v, "pnl": round(v["pnl"], 2)} for k, v in sorted(by_sleeve.items())},
        "monthly": monthly,
        "mc_20k": mc,
    }


def train_and_save_ensemble_v3(
    data_dir: Path = DATA_DIR,
    model_path: Path = DEFAULT_MODEL_PATH_V3,
) -> dict[str, Any]:
    """Train v3 5-model Expected-R Ensemble strictly on purged IS, calibrate on VAL, test untouched OOS."""
    from liquidation_terminal.engine.liq_fp_features import (
        UNIFIED_FEATURE_NAMES,
        compute_unified_arrays,
        extract_unified_features_at,
    )
    from liquidation_terminal.engine.liq_fp_live_engine import CORE_UNIVERSE

    con_sym = duckdb.connect()
    # Causal BTC 4H reference for cross-asset regime feature
    df_btc4 = _load_v3_sym_tf("BTCUSDT", 14400, data_dir=data_dir)
    btc_cl4 = df_btc4["close"].to_numpy(np.float64)
    btc_e233 = ema_series(btc_cl4, 233)
    btc_ref = {
        "end_ts": df_btc4["close_ts"].to_numpy(np.int64),
        "dist233": (btc_cl4 - btc_e233) / np.maximum(btc_e233, 1e-9) * 100.0,
    }

    rows: list[tuple[Any, ...]] = []
    for sym, tfs in ASSET_TFS_V3.items():
        from historical_data.paths import funding_path, klines_path, metrics_full_path

        sp_bps = float(CORE_UNIVERSE[sym]["default_sp_bps"])
        sp_frac = sp_bps / 10000.0
        p1 = str(klines_path(sym, "1M", base_dir=data_dir))
        pm = str(metrics_full_path(sym, base_dir=data_dir))
        pf = str(funding_path(sym, base_dir=data_dir))
        df_m_sym = con_sym.execute(f"SELECT ts AS mts, oi_coin, oi_usd, top_ls, global_ls, taker_ls FROM '{pm}' ORDER BY ts").fetchdf()
        df_fr_sym = con_sym.execute(f"SELECT ts AS fts, funding_rate FROM '{pf}' ORDER BY ts").fetchdf()
        df1m = con_sym.execute(f"SELECT bar_1m AS ts, high, low, close FROM '{p1}' ORDER BY bar_1m").fetchdf()
        m1_ts = df1m["ts"].to_numpy(np.int64)
        m1_hi = df1m["high"].to_numpy(np.float64)
        m1_lo = df1m["low"].to_numpy(np.float64)
        m1_cl = df1m["close"].to_numpy(np.float64)
        del df1m

        df4h = _load_v3_sym_tf(sym, 14400, data_dir=data_dir, df_m=df_m_sym, df_fr=df_fr_sym)
        dfd1 = _load_v3_sym_tf(sym, 86400, data_dir=data_dir, df_m=df_m_sym, df_fr=df_fr_sym, min_ts=0)
        cl_4h, e233_4h, cts_4h = df4h["close"].to_numpy(np.float64), ema_series(df4h["close"].to_numpy(np.float64), 233), df4h["close_ts"].to_numpy(np.int64)
        cl_d1, e233_d1, cts_d1 = dfd1["close"].to_numpy(np.float64), ema_series(dfd1["close"].to_numpy(np.float64), 233), dfd1["close_ts"].to_numpy(np.int64)

        for tf_name, tf_sec in tfs:
            min_ts_tf = 0 if sym == "XAUUSDT" or tf_sec >= 7200 else (TS_IS_START - 300 * tf_sec)
            df = df4h if tf_sec == 14400 else _load_v3_sym_tf(sym, tf_sec, data_dir=data_dir, df_m=df_m_sym, df_fr=df_fr_sym, min_ts=min_ts_tf)
            print(f"[v3] Extracting {sym} {tf_name} ({len(df)} bars)...", flush=True)
            bars = _df_to_unified_bars(df)
            oi_vals = [b["oi"] for b in bars]
            arr = compute_unified_arrays(bars, oi_vals, btc_ref=(None if sym == "BTCUSDT" else btc_ref), tf_sec=tf_sec)
            htf_cl, htf_e233, htf_cts = (cl_4h, e233_4h, cts_4h) if tf_sec < 14400 else (cl_d1, e233_d1, cts_d1)
            tf_cts, tf_atr = arr["cts"], arr["atr14"]

            min_sl_sp = sp_frac * 6.5
            min_floor = SL_FLOOR_BY_TF[tf_sec] * (1.0 if tf_sec >= 7200 else 1.25)
            step_skip = max(2, 14400 // tf_sec)
            last_idx = {k: -999 for k in SETUP_FAMILIES_V3}
            n = len(bars)
            cnt_before = len(rows)

            for i in range(250, n - 1):
                bar_ts = int(arr["ts"][i])
                cts_i = int(arr["cts"][i])
                if sym != "XAUUSDT":
                    if cts_i < TS_IS_START:
                        continue
                    if (TS_VAL_START - 7 * 86400) <= cts_i < TS_VAL_START:
                        continue
                    if (TS_OOS_START - 7 * 86400) <= cts_i < TS_OOS_START:
                        continue
                split = "SHADOW_OOS" if sym == "XAUUSDT" else ("OOS" if cts_i >= TS_OOS_START else ("VAL" if cts_i >= TS_VAL_START else "IS"))

                px = float(arr["cl"][i])
                d = -1 if px < float(arr["e233"][i]) else 1
                regime = "long" if d == 1 else "short"
                opp_reg = "short" if d == 1 else "long"
                atr_pct_i = float(arr["atr14"][i]) / max(px, 1e-9)
                b_vol = max(bars[i]["vol"], 1e-12)
                bd_pct = (2.0 * bars[i]["tbv"] - b_vol) / b_vol
                b_prev = bars[i - 1]
                bd_prev = (2.0 * b_prev["tbv"] - b_prev["vol"]) / max(b_prev["vol"], 1e-12)

                t0_m1 = int(np.searchsorted(m1_ts, cts_i, side="left"))
                if t0_m1 >= len(m1_ts):
                    continue
                h_idx = int(np.searchsorted(htf_cts, cts_i, side="right")) - 1
                mtf_stack = 0.0
                if h_idx >= 235:
                    mtf_stack = 1.0 if ((d > 0 and htf_cl[h_idx] > htf_e233[h_idx]) or (d < 0 and htf_cl[h_idx] < htf_e233[h_idx])) else -1.0

                def _emit(fam_k: str, sl_mult: float, w_obj: dict[str, Any], entry_p: float, is_mkt: bool, ttl_s: int) -> None:
                    sl_pct = max(atr_pct_i * sl_mult, min_sl_sp, min_floor)
                    if sp_frac / max(sl_pct, 1e-9) > 0.16:
                        return
                    sl_px = entry_p * (1.0 - d * sl_pct)
                    tp3_px = entry_p * (1.0 + d * 3.0 * sl_pct)
                    s_ch = _sim_chandelier_1m_trade(
                        m1_ts, m1_hi, m1_lo, m1_cl, t0_m1, entry_p, sl_px, d, ttl_s, sp_frac,
                        tf_cts, tf_atr, is_market=is_mkt, be_r=1.25, step2_r=2.0, trail_atr_mult=3.5, max_tp_r=5.0,
                    )
                    s_be = _sim_be15_tp3_v3_fast(
                        m1_ts, m1_hi, m1_lo, m1_cl, t0_m1, entry_p, sl_px, tp3_px, d, ttl_s, sp_frac, is_market=is_mkt,
                    )
                    if s_ch is None or s_be is None:
                        return
                    vec36, seq16 = extract_unified_features_at(arr, i, d, w_obj, sl_pct, sp_frac, mtf_stack=mtf_stack)
                    rows.append((
                        fam_k, sym, tf_name, tf_sec, bar_ts, cts_i, split,
                        s_ch[0], s_ch[1], s_ch[2], s_ch[3],
                        s_be[0], s_be[1], s_be[2], s_be[3],
                        entry_p, sl_pct, sp_frac, vec36, seq16,
                    ))
                    last_idx[fam_k] = i

                piv_prev = arr["piv_walls"][i - 1] or []
                piv_cur = arr["piv_walls"][i] or []
                swp_aligned = float(arr["piv_swp_short"][i] if d == 1 else arr["piv_swp_long"][i])
                swp_counter = float(arr["piv_swp_long"][i] if d == 1 else arr["piv_swp_short"][i])
                swp_c_prev = float(arr["piv_swp_long"][i - 1] if d == 1 else arr["piv_swp_short"][i - 1])
                near_same_wall = [w for w in piv_cur if w["side"] == regime and abs(float(w["price"]) - px) / px <= 0.018]
                near_opp_swept = [w for w in piv_prev if w["side"] == opp_reg and ((d == -1 and bars[i]["l"] <= float(w["price"])) or (d == 1 and bars[i]["h"] >= float(w["price"])))]

                # 1. PILLAR_CASCADE_MOM (4H, 2H, 1H)
                if tf_name in ("4H", "2H", "1H") and (i - last_idx["PILLAR_CASCADE_MOM"] >= step_skip):
                    if (near_opp_swept or swp_aligned > 0.0) and (d * bd_pct > 0.04) and ((-d * float(arr["vwz2d_c"][i])) >= -1.80):
                        w0 = near_opp_swept[0] if near_opp_swept else {"price": px, "side": opp_reg, "norm": max(0.5, min(1.0, swp_aligned)), "born": i}
                        _emit("PILLAR_CASCADE_MOM", 2.5, w0, px, True, tf_sec)

                # 2. EXTREME_VWAP_LIQ_RECLAIM (4H structural purge+reclaim)
                if tf_name == "4H" and (i - last_idx["EXTREME_VWAP_LIQ_RECLAIM"] >= step_skip):
                    has_purge = (float(arr["z_intra"][i]) <= -0.80) or (swp_counter > 0.0) or (swp_c_prev > 0.0) or ((float(arr["cg_b"][i]) if d == 1 else float(arr["cg_s"][i])) > 0.0)
                    long_rec = (d == 1 and min(float(arr["vwz2d_lo"][i]), float(arr["vwz2d_lo"][i - 1])) <= -1.85 and px > float(arr["cl"][i - 1]) and float(arr["clv"][i]) > -0.15)
                    short_rec = (d == -1 and max(float(arr["vwz2d_hi"][i]), float(arr["vwz2d_hi"][i - 1])) >= 1.85 and px < float(arr["cl"][i - 1]) and float(arr["clv"][i]) < 0.15)
                    if has_purge and (long_rec or short_rec):
                        w0 = near_same_wall[0] if near_same_wall else {"price": px * (1.0 - d * 0.01), "side": regime, "norm": 0.70, "born": i}
                        _emit("EXTREME_VWAP_LIQ_RECLAIM", 3.0, w0, px, True, tf_sec)

                # 3. FP_CONFLUENCE_REV (4H full, 2H/1H require >=3 confirmations & stretch >=1.15 sigma)
                if tf_name in ("4H", "2H", "1H") and (i - last_idx["FP_CONFLUENCE_REV"] >= step_skip):
                    rng_i = max(bars[i]["h"] - bars[i]["l"], 1e-12)
                    poc_trap_i = (1.0 - (float(arr["poc"][i]) - bars[i]["l"]) / rng_i) if d == 1 else ((float(arr["poc"][i]) - bars[i]["l"]) / rng_i)
                    zero_t = float(arr["zero_bot"][i] if d == 1 else arr["zero_top"][i])
                    cg_al = float(arr["cg_b"][i] if d == 1 else arr["cg_s"][i])
                    imb_al = float(arr["buy_imb"][i] - arr["sell_imb"][i]) * d
                    confs = int(cg_al >= 1.0) + int(zero_t >= 1.0) + int(poc_trap_i >= 0.55) + int(d * bd_pct > 0.04 and d * bd_prev < -0.05) + int(imb_al >= 1.0)
                    min_confs = 2 if tf_name == "4H" else 3
                    stretch_req = 0.65 if tf_name == "4H" else 1.15
                    stretched = ((-d * float(arr["vwz2d_c"][i])) >= stretch_req) or ((-d * float(arr["vwz48"][i])) >= 1.05) or bool(near_same_wall)
                    if stretched and confs >= min_confs:
                        ent_c = (px + 0.25 * max(0.0, bars[i]["h"] - px)) if d == -1 else (px - 0.25 * max(0.0, px - bars[i]["l"]))
                        w0 = near_same_wall[0] if near_same_wall else {"price": ent_c, "side": regime, "norm": 0.60, "born": i}
                        _emit("FP_CONFLUENCE_REV", 3.0, w0, ent_c, False, tf_sec * 3)

                # 4. FP_TRAP_SCALP (15m, 1H)
                if tf_name in ("15m", "1H") and (i - last_idx["FP_TRAP_SCALP"] >= step_skip):
                    trap_ok = (d == -1 and b_prev["c"] > b_prev["o"] and bd_prev > 0.10 and px < b_prev["o"] and d * bd_pct > 0.04) or (d == 1 and b_prev["c"] < b_prev["o"] and bd_prev < -0.10 and px > b_prev["o"] and d * bd_pct > 0.04)
                    if trap_ok:
                        ent_t = (px + 0.35 * max(0.0, bars[i]["h"] - px)) if d == -1 else (px - 0.35 * max(0.0, px - bars[i]["l"]))
                        w0 = near_same_wall[0] if near_same_wall else {"price": ent_t, "side": regime, "norm": 0.45, "born": i}
                        _emit("FP_TRAP_SCALP", 3.2, w0, ent_t, False, tf_sec * 4)

            print(f"[v3]   {sym} {tf_name}: +{len(rows) - cnt_before} setups (total={len(rows)})", flush=True)

    cols = [
        "setup_type", "sym", "tf", "tf_sec", "ts", "cts", "split",
        "ret_r_ch", "fill_ts_ch", "be_ts_ch", "ex_ts_ch",
        "ret_r_be", "fill_ts_be", "be_ts_be", "ex_ts_be",
        "entry", "sl_pct", "sp_frac", "vec36", "seq16",
    ]
    df_all = pd.DataFrame(rows, columns=cols)
    m_is = df_all["split"].to_numpy() == "IS"
    m_val = df_all["split"].to_numpy() == "VAL"
    m_oos = df_all["split"].to_numpy() == "OOS"
    m_shd = df_all["split"].to_numpy() == "SHADOW_OOS"
    print(f"[v3] Dataset built: total={len(df_all)} | IS={int(m_is.sum())} VAL={int(m_val.sum())} OOS={int(m_oos.sum())} SHADOW={int(m_shd.sum())}", flush=True)

    x_all = np.vstack(df_all["vec36"].values).astype(np.float64)
    seq_all = np.stack(df_all["seq16"].values, axis=0).astype(np.float32)

    # Compare Chandelier_35 vs BE15_TP3 strictly on IS-trained model applied to VAL (zero OOS peeking!)
    sw_is = _compute_decay_weights(TS_VAL_START, df_all.loc[m_is, "cts"].to_numpy(np.int64), half_life_years=1.5, decay_floor=0.20)
    exit_cmp: dict[str, Any] = {}
    bundles: dict[str, tuple[dict[str, Any], pd.DataFrame]] = {}
    for mode, r_col, f_col, b_col, e_col in (
        ("CHANDELIER_35", "ret_r_ch", "fill_ts_ch", "be_ts_ch", "ex_ts_ch"),
        ("BE15_TP3", "ret_r_be", "fill_ts_be", "be_ts_be", "ex_ts_be"),
    ):
        print(f"[v3] Fitting 5-model Expected-R ensemble on purged IS ({int(m_is.sum())} rows) for {mode}...", flush=True)
        y_all = df_all[r_col].to_numpy(np.float64)
        bnd = fit_er_ensemble_v3(
            x_all[m_is], seq_all[m_is], y_all[m_is],
            x_val=x_all[m_val], x_seq_val=seq_all[m_val], y_val=y_all[m_val],
            sample_weight=sw_is, epochs=12, seed=2026,
        )
        preds_raw, _ = _predict_v3_matrix(x_all, seq_all, bnd)
        preds_all = _apply_er_calibrator(preds_raw, float(bnd["er_cal_slope"]), float(bnd["er_cal_intercept"]))
        # Per-setup threshold calibration strictly on VAL quantiles when VAL n >= 60 (tighter cap on 15m via family thr)
        per_setup_thr: dict[str, float] = {}
        for fam in SETUP_FAMILIES_V3:
            mv = m_val & (df_all["setup_type"].to_numpy() == fam)
            if int(mv.sum()) >= 60:
                min_n_f = 20 if fam == "EXTREME_VWAP_LIQ_RECLAIM" else 35
                thr_f = _calibrate_er_threshold(preds_all[mv], y_all[mv], min_trades=min_n_f)
                per_setup_thr[fam] = thr_f
        # High-friction 15m floor: require elite top-5% E[R] (95th pct of 15m VAL) + minimum VAL utility check under 1.25x stress
        m_15_v = m_val & (df_all["tf"].to_numpy() == "15m")
        thr_15m = float(np.quantile(preds_all[m_15_v], 0.95)) if int(m_15_v.sum()) >= 50 else bnd["er_threshold"] + 0.12
        bnd["er_thresholds"] = per_setup_thr
        bnd["er_threshold_15m"] = round(thr_15m, 4)

        df_m = df_all.copy()
        df_m["ret_r"] = df_m[r_col]
        df_m["fill_ts"] = df_m[f_col]
        df_m["be_ts"] = df_m[b_col]
        df_m["ex_ts"] = df_m[e_col]
        df_m["expected_r"] = preds_all
        df_m["er_thr"] = [
            max(float(per_setup_thr.get(s, bnd["er_threshold"])), thr_15m if tf_s == "15m" else -1e9)
            for s, tf_s in zip(df_m["setup_type"], df_m["tf"])
        ]

        val_sel = df_m[m_val & (df_m["expected_r"] >= df_m["er_thr"])]
        val_port = _simulate_oos_portfolio_v3(val_sel, start_eq=2500.0, spread_mult=1.0)
        score_calmar = float(val_port["ret_pct"]) / max(float(val_port["max_dd_pct"]), 1.5)
        val_util = float(val_port["ret_pct"]) * math.sqrt(max(0.25, float(val_port["pf"]))) / max(float(val_port["max_dd_pct"]), 2.0)
        exit_cmp[mode] = {"val_portfolio": val_port, "val_calmar": round(score_calmar, 3), "val_util": round(val_util, 3), "er_threshold": bnd["er_threshold"], "per_setup_thr": per_setup_thr}
        bundles[mode] = (bnd, df_m)

    elig = [m for m in exit_cmp if exit_cmp[m]["val_portfolio"]["trades"] >= 40] or list(exit_cmp.keys())
    best_mode = max(elig, key=lambda m: exit_cmp[m]["val_util"])
    win_bnd, win_df = bundles[best_mode]
    win_bnd["exit_mode"] = best_mode
    win_bnd["exit_comparison_val"] = {k: {kk: vv for kk, vv in v.items() if kk != "val_portfolio"} | {"val_ret_pct": v["val_portfolio"]["ret_pct"], "val_dd_pct": v["val_portfolio"]["max_dd_pct"], "val_pf": v["val_portfolio"]["pf"], "val_trades": v["val_portfolio"]["trades"]} for k, v in exit_cmp.items()}

    is_mask = (win_df["split"] == "IS") & (win_df["expected_r"] >= win_df["er_thr"])
    val_mask = (win_df["split"] == "VAL") & (win_df["expected_r"] >= win_df["er_thr"])
    oos_mask = (win_df["split"] == "OOS") & (win_df["expected_r"] >= win_df["er_thr"])
    shd_mask = (win_df["split"] == "SHADOW_OOS") & (win_df["expected_r"] >= win_df["er_thr"])

    def _summ(sub: pd.DataFrame) -> dict[str, Any]:
        if sub.empty:
            return {"n": 0, "wr_pct": 0.0, "mean_r": 0.0, "tot_r": 0.0, "pf": 0.0}
        gp = float(sub.loc[sub["ret_r"] > 0, "ret_r"].sum())
        gl = float(-sub.loc[sub["ret_r"] < 0, "ret_r"].sum())
        return {
            "n": int(len(sub)), "wr_pct": round(float((sub["ret_r"] > 0).mean() * 100.0), 1),
            "mean_r": round(float(sub["ret_r"].mean()), 3), "tot_r": round(float(sub["ret_r"].sum()), 1),
            "pf": round(gp / max(gl, 1e-9), 2),
        }

    is_stats = _summ(win_df[is_mask])
    val_stats = _summ(win_df[val_mask])
    oos_stats = _summ(win_df[oos_mask])
    shd_stats = _summ(win_df[shd_mask])

    val_port_1x = _simulate_oos_portfolio_v3(win_df[val_mask], start_eq=2500.0, spread_mult=1.0)
    oos_port_1x = _simulate_oos_portfolio_v3(win_df[oos_mask], start_eq=2500.0, spread_mult=1.0)
    oos_port_15x = _simulate_oos_portfolio_v3(win_df[oos_mask], start_eq=2500.0, spread_mult=1.5)
    by_setup_oos = {fam: _summ(win_df[oos_mask & (win_df["setup_type"] == fam)]) for fam in SETUP_FAMILIES_V3}

    win_bnd.update({
        "is_stats": is_stats,
        "val_stats": val_stats,
        "oos_stats": oos_stats,
        "shadow_xau_oos_stats": shd_stats,
        "by_setup_oos": by_setup_oos,
        "val_portfolio_1x": val_port_1x,
        "oos_portfolio_1x": oos_port_1x,
        "oos_portfolio_15x": oos_port_15x,
        "is_count": int(m_is.sum()),
        "val_count": int(m_val.sum()),
        "oos_count": int(m_oos.sum()),
    })

    Path(model_path).parent.mkdir(parents=True, exist_ok=True)
    live_pt = win_bnd.pop("pt_model_live", None)
    with open(model_path, "wb") as fh:
        pickle.dump(win_bnd, fh, protocol=pickle.HIGHEST_PROTOCOL)
    if live_pt is not None:
        win_bnd["pt_model_live"] = live_pt
    _MODEL_CACHE[str(Path(model_path).resolve())] = win_bnd

    return {
        "model_path": str(model_path),
        "version": win_bnd["version"],
        "exit_mode": best_mode,
        "er_threshold": win_bnd["er_threshold"],
        "er_thresholds": win_bnd["er_thresholds"],
        "exit_comparison_val": win_bnd["exit_comparison_val"],
        "is_stats": is_stats,
        "val_stats": val_stats,
        "oos_stats": oos_stats,
        "shadow_xau_oos_stats": shd_stats,
        "by_setup_oos": by_setup_oos,
        "val_portfolio_1x": val_port_1x,
        "oos_portfolio_1x": oos_port_1x,
        "oos_portfolio_15x": oos_port_15x,
    }


if __name__ == "__main__":
    import argparse
    import json
    ap = argparse.ArgumentParser()
    ap.add_argument("--train", action="store_true")
    ap.add_argument("--legacy-v2", action="store_true")
    ap.add_argument("--val-q", type=int, default=50)
    args = ap.parse_args()
    if args.train:
        res = train_and_save_ensemble(val_quantile=args.val_q) if args.legacy_v2 else train_and_save_ensemble_v3()
        print(json.dumps(res, indent=2))

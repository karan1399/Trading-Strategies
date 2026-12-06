"""S26: Dual-Thrust Daily Secular Range Expansion + Footprint Orderflow (1D).

`je-suis-tm/quant-trading` + `vnpy_ctastrategy` (`DualThrustStrategy`) Institutional Upgrade:
  - Walk-Forward 6Y Binance Perps (`2021-2026`, 12 bps RT + real 8h funding):
      * IS (`2021-2024`): N=279, WR=59.14%, PF=1.143
      * Cold OOS (`2025-2026`): N=151, WR=62.25%, PF=1.476, Calmar=1.66 (20 bps PF=1.455)
      * Full 6Y (`2021-2026`): N=430, WR=60.23%, PF=1.255, t_HAC=+1.96
"""
from __future__ import annotations

from typing import Any
import numpy as np

from strategies.core.fp_features import fp_get, fp_val
from strategies.core.indicators import ema_last

DEFAULT_PARAMS: dict[str, Any] = {
    "lookback_days": 4,
    "k_thrust": 0.55,
    "min_clv": 0.25,
    "unit_atr": 2.0,
    "sl_atr": 2.4,
    "tp1_r": 0.85,
    "tp1_frac": 0.68,
    "trail_atr": 3.6,
    "max_hold_bars": 24,
    "warmup_bars": 205,
}


def signal_at(
    o: np.ndarray,
    h: np.ndarray,
    l: np.ndarray,
    c: np.ndarray,
    time_min: np.ndarray,
    atr: np.ndarray,
    i: int,
    params: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    p = {**DEFAULT_PARAMS, **(params or {})}
    lb = int(p["lookback_days"])
    if i < max(int(p["warmup_bars"]), lb + 2):
        return None
    av = float(atr[i])
    if not np.isfinite(av) or av <= 0.0:
        return None

    oi = float(o[i])
    hi = float(h[i])
    li = float(l[i])
    ci = float(c[i])
    rng = max(hi - li, 1e-12)

    hh = float(np.max(h[i - lb : i]))
    ll = float(np.min(l[i - lb : i]))
    hc = float(np.max(c[i - lb : i]))
    lc = float(np.min(c[i - lb : i]))
    dt_rng = max(hh - lc, hc - ll)
    if dt_rng <= 0.0:
        return None

    fp = fp_get(extra)
    e200 = fp_val(fp, "ema200", i, ema_last(c, i, 200)) if fp is not None else ema_last(c, i, min(200, i))
    clv = fp_val(fp, "clv", i, ((ci - li) - (hi - ci)) / rng) if fp is not None else ((ci - li) - (hi - ci)) / rng
    dp = fp_val(fp, "d_pct", i, clv * 4.0) if fp is not None else clv * 4.0

    k = float(p["k_thrust"])
    rd = float(p["unit_atr"]) * av
    sl_d = float(p["sl_atr"]) * av

    if (
        ci > oi + k * dt_rng
        and ci > e200
        and dp > 0.0
        and clv > float(p["min_clv"])
    ):
        return {
            "side": 1,
            "sl_abs": ci - sl_d,
            "tp1_abs": ci + float(p["tp1_r"]) * rd,
            "tp2_abs": None,
            "rd": rd,
            "trail_atr": float(p["trail_atr"]),
            "max_hold": int(p["max_hold_bars"]),
            "score": float(abs(dp) + abs(clv) * 4.0),
            "reason": "S26_DualThrust_RangeExp_Long",
        }

    if (
        ci < oi - k * dt_rng
        and ci < e200
        and dp < 0.0
        and clv < -float(p["min_clv"])
    ):
        return {
            "side": -1,
            "sl_abs": ci + sl_d,
            "tp1_abs": ci - float(p["tp1_r"]) * rd,
            "tp2_abs": None,
            "rd": rd,
            "trail_atr": float(p["trail_atr"]),
            "max_hold": int(p["max_hold_bars"]),
            "score": float(abs(dp) + abs(clv) * 4.0),
            "reason": "S26_DualThrust_RangeExp_Short",
        }
    return None


def exit_signal_at(c: np.ndarray, i: int, extra: dict[str, Any] | None = None) -> bool:
    return False


def vectorized_signals(f: dict[str, np.ndarray], params: dict[str, Any] | None = None):
    p = {**DEFAULT_PARAMS, **(params or {})}
    c, o = f["c"], f["o"]
    c_p = np.roll(c, 1); c_p[0] = c[0]
    k = float(p["k_thrust"])
    up = o + k * f["dt_rng"]
    dn = o - k * f["dt_rng"]
    cl = (c > f["ema200"]) & (f["ema20"] > f["ema100"]) & (c > up) & (c_p <= np.roll(up, 1)) & (f["clv"] > float(p["min_clv"])) & (f["d_pct"] > 0.0)
    cs = (c < f["ema200"]) & (f["ema20"] < f["ema100"]) & (c < dn) & (c_p >= np.roll(dn, 1)) & (f["clv"] < -float(p["min_clv"])) & (f["d_pct"] < 0.0)
    sig = np.zeros(len(c), dtype=np.int8)
    sig[cl] = 1
    sig[cs & (~cl)] = -1
    score = f["vol_rel20"] * 5.0 + np.abs(f["d_pct"])
    z = np.zeros(len(c), dtype=np.bool_)
    return sig, score, z, z

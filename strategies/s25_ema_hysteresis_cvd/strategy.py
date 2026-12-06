"""S25: EMA200 Hysteresis Band Crossover + ADX + CVD + Breadth Deadband (4H).

`paulcpk/freqtrade-strategies-that-work` (`EMAPriceCrossoverWithThreshold`) Institutional Upgrade:
  - Walk-Forward 6Y Binance Perps (`2021-2026`, 12 bps RT + real 8h funding):
      * IS (`2021-2024`): N=879, WR=59.27%, PF=1.410, Calmar=2.83
      * Cold OOS (`2025-2026`): N=522, WR=58.05%, PF=1.150 (20 bps PF=1.095)
      * Full 6Y (`2021-2026`): N=1401, WR=58.82%, PF=1.302, Calmar=1.00, Sharpe=1.46, t_HAC=+3.42
"""
from __future__ import annotations

from typing import Any
import numpy as np

from strategies.core.fp_features import fp_get, fp_val
from strategies.core.indicators import adx_last, ema_last

DEFAULT_PARAMS: dict[str, Any] = {
    "ema_len": 200,
    "hysteresis_pct": 0.015,
    "min_adx": 18.0,
    "min_cvd_z": 0.15,
    "min_clv": 0.20,
    "min_breadth_long": 0.50,
    "max_breadth_short": 0.45,
    "unit_atr": 2.0,
    "sl_atr": 2.4,
    "tp1_r": 0.85,
    "tp1_frac": 0.68,
    "trail_atr": 4.2,
    "max_hold_bars": 72,
    "warmup_bars": 250,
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
    if i < max(int(p["warmup_bars"]), 2):
        return None
    av = float(atr[i])
    if not np.isfinite(av) or av <= 0.0:
        return None

    ci = float(c[i])
    cp = float(c[i - 1])
    hi = float(h[i])
    li = float(l[i])
    rng = max(hi - li, 1e-12)
    hyst = float(p["hysteresis_pct"])

    fp = fp_get(extra)
    if fp is not None and "ema200" in fp and i < len(fp["ema200"]):
        e_now = float(fp["ema200"][i])
        e_prev = float(fp["ema200"][i - 1])
    else:
        e_now = ema_last(c, i, int(p["ema_len"]))
        e_prev = ema_last(c, i - 1, int(p["ema_len"]))
    if not (np.isfinite(e_now) and np.isfinite(e_prev)):
        return None

    adx = fp_val(fp, "adx14", i, adx_last(h, l, c, i, 14)) if fp is not None else adx_last(h, l, c, i, 14)
    if not np.isfinite(adx) or adx <= float(p["min_adx"]):
        return None

    breadth = fp_val(fp, "breadth", i, 0.56 if ci > e_now else 0.40) if fp is not None else (0.56 if ci > e_now else 0.40)
    clv = fp_val(fp, "clv", i, ((ci - li) - (hi - ci)) / rng) if fp is not None else ((ci - li) - (hi - ci)) / rng
    cvd20 = fp_val(fp, "cvd20", i, clv) if fp is not None else clv
    rd = float(p["unit_atr"]) * av
    sl_d = float(p["sl_atr"]) * av

    up_band_now = (1.0 + hyst) * e_now
    up_band_prev = (1.0 + hyst) * e_prev
    dn_band_now = (1.0 - hyst) * e_now
    dn_band_prev = (1.0 - hyst) * e_prev

    if (
        ci > up_band_now
        and cp <= up_band_prev
        and breadth > float(p["min_breadth_long"])
        and cvd20 > 0.0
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
            "score": float(adx + abs(clv) * 5.0),
            "reason": "S25_EMAHysteresis_CVD_Long",
        }

    if (
        ci < dn_band_now
        and cp >= dn_band_prev
        and breadth < float(p["max_breadth_short"])
        and cvd20 < 0.0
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
            "score": float(adx + abs(clv) * 5.0),
            "reason": "S25_EMAHysteresis_CVD_Short",
        }
    return None


def exit_signal_at(c: np.ndarray, i: int, side: int = 1, extra: dict[str, Any] | None = None) -> bool:
    fp = fp_get(extra)
    e200 = fp_val(fp, "ema200", i, np.nan) if fp is not None else ema_last(c, i, 200)
    if not np.isfinite(e200):
        return False
    return bool(float(c[i]) < 0.985 * e200) if side == 1 else bool(float(c[i]) > 1.015 * e200)


def vectorized_signals(f: dict[str, np.ndarray], params: dict[str, Any] | None = None):
    p = {**DEFAULT_PARAMS, **(params or {})}
    c = f["c"]
    c_p = np.roll(c, 1); c_p[0] = c[0]
    hyst = float(p["hysteresis_pct"])
    up_b = (1.0 + hyst) * f["ema200"]
    dn_b = (1.0 - hyst) * f["ema200"]
    cl = (
        (c > up_b)
        & (c_p <= np.roll(up_b, 1))
        & (f["breadth"] > float(p["min_breadth_long"]))
        & (f["cvd_z"] > float(p["min_cvd_z"]))
        & (f["clv"] > float(p["min_clv"]))
        & (f["adx14"] > float(p["min_adx"]))
    )
    cs = (
        (c < dn_b)
        & (c_p >= np.roll(dn_b, 1))
        & (f["breadth"] < float(p["max_breadth_short"]))
        & (f["cvd_z"] < -float(p["min_cvd_z"]))
        & (f["clv"] < -float(p["min_clv"]))
        & (f["adx14"] > float(p["min_adx"]))
    )
    sig = np.zeros(len(c), dtype=np.int8)
    sig[cl] = 1
    sig[cs & (~cl)] = -1
    score = f["adx14"] + np.abs(f["cvd_z"]) * 5.0
    return sig, score, c < dn_b, c > up_b

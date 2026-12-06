"""S21: Binance Smart-Money Top-Trader vs Retail L/S Positioning Divergence Breakout (4H).

Institutional Derivatives-Positioning Discovery:
  - Measures rolling 90-bar z-score of `log(top_ls / global_ls)` (`smart_ls_z`), isolating regimes
    where Binance's largest institutional accounts accumulate directional exposure against retail
    accounts (`|smart_ls_z| > 1.20`).
  - Confirmed by aggressive taker buy/sell ratio (`taker_ls > 1.03` / `< 0.97`), 10-bar Donchian
    structural breakout, bar close location (`|CLV| > 0.20`), and macro `EMA89/233` + cross-sectional
    breadth alignment.
  - Walk-Forward 6Y Binance Perps (`2021-2026`, 12 bps RT + real 8h funding):
      * IS (`2021-2024`): N=463, WR=54.00%, PF=1.364, Calmar=1.25
      * Cold OOS (`2025-2026`): N=419, WR=52.27%, PF=1.340, Calmar=2.39 (20 bps PF=1.278)
      * Full 6Y (`2021-2026`): N=882, WR=53.17%, PF=1.353, Calmar=1.56, Sharpe=1.28, t_HAC=+3.07
"""
from __future__ import annotations

from typing import Any
import numpy as np

from strategies.core.fp_features import fp_get, fp_val
from strategies.core.indicators import ema_last

DEFAULT_PARAMS: dict[str, Any] = {
    "donchian_len": 10,
    "min_smart_ls_z": 1.20,
    "min_taker_ls_long": 1.03,
    "max_taker_ls_short": 0.97,
    "min_clv": 0.20,
    "unit_atr": 2.0,
    "sl_atr": 2.4,
    "tp1_r": 0.90,
    "tp1_frac": 0.65,
    "trail_atr": 4.0,
    "max_hold_bars": 42,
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
    dlen = int(p["donchian_len"])
    if i < max(int(p["warmup_bars"]), dlen + 2):
        return None
    av = float(atr[i])
    if not np.isfinite(av) or av <= 0.0:
        return None

    fp = fp_get(extra)
    if fp is None:
        return None
    sz_arr = fp.get("smart_ls_z")
    if sz_arr is None or i >= len(sz_arr) or not np.isfinite(float(sz_arr[i])):
        return None

    ci = float(c[i])
    e89 = fp_val(fp, "ema89", i, ema_last(c, i, 89))
    e233 = fp_val(fp, "ema233", i, ema_last(c, i, 233))
    breadth = fp_val(fp, "breadth", i, 0.50)
    smart_z = float(sz_arr[i])
    taker_ls = fp_val(fp, "taker_ls", i, 1.0)
    clv = fp_val(fp, "clv", i, 0.0)

    hh_prev = float(np.max(h[i - dlen : i]))
    ll_prev = float(np.min(l[i - dlen : i]))
    rd = float(p["unit_atr"]) * av
    sl_d = float(p["sl_atr"]) * av

    if (
        ci > e233
        and e89 > e233
        and breadth > 0.50
        and smart_z > float(p["min_smart_ls_z"])
        and taker_ls > float(p["min_taker_ls_long"])
        and ci > hh_prev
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
            "score": float(abs(smart_z) * 4.0 + abs(clv) * 5.0),
            "reason": "S21_SmartMoney_TopLS_Long",
        }

    if (
        ci < e233
        and e89 < e233
        and breadth < 0.45
        and smart_z < -float(p["min_smart_ls_z"])
        and taker_ls < float(p["max_taker_ls_short"])
        and ci < ll_prev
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
            "score": float(abs(smart_z) * 4.0 + abs(clv) * 5.0),
            "reason": "S21_SmartMoney_TopLS_Short",
        }
    return None


def exit_signal_at(c: np.ndarray, i: int, side: int = 1, extra: dict[str, Any] | None = None) -> bool:
    fp = fp_get(extra)
    e20 = fp_val(fp, "ema20", i, np.nan) if fp is not None else ema_last(c, i, 20)
    if not np.isfinite(e20):
        return False
    return bool(float(c[i]) < e20) if side == 1 else bool(float(c[i]) > e20)


def vectorized_signals(f: dict[str, np.ndarray], params: dict[str, Any] | None = None):
    p = {**DEFAULT_PARAMS, **(params or {})}
    c = f["c"]
    bull = (c > f["ema233"]) & (f["ema89"] > f["ema233"]) & (f["breadth"] > 0.50)
    bear = (c < f["ema233"]) & (f["ema89"] < f["ema233"]) & (f["breadth"] < 0.45)
    cl = (
        bull
        & (f["smart_ls_z"] > float(p["min_smart_ls_z"]))
        & (f["taker_ls"] > float(p["min_taker_ls_long"]))
        & (c > f["hh10_p"])
        & (f["clv"] > float(p["min_clv"]))
    )
    cs = (
        bear
        & (f["smart_ls_z"] < -float(p["min_smart_ls_z"]))
        & (f["taker_ls"] < float(p["max_taker_ls_short"]))
        & (c < f["ll10_p"])
        & (f["clv"] < -float(p["min_clv"]))
    )
    sig = np.zeros(len(c), dtype=np.int8)
    sig[cl] = 1
    sig[cs & (~cl)] = -1
    score = np.abs(f["smart_ls_z"]) * 4.0 + np.abs(f["clv"]) * 5.0
    return sig, score, c < f["ema20"], c > f["ema20"]

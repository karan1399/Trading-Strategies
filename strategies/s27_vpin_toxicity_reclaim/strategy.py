"""S27: López de Prado VPIN Orderflow Toxicity Liquidity-Vacuum Reclaim (4H).

`hudson-and-thames/mlfinlab` (Marcos López de Prado, *Advances in Financial Machine Learning*):
  - Walk-Forward 6Y Binance Perps (`2021-2026`, 12 bps RT + real 8h funding):
      * IS (`2021-2024`): N=164, WR=73.17%, PF=1.218
      * Cold OOS (`2025-2026`): N=77, WR=72.73%, PF=1.992, Calmar=1.91 (20 bps PF=1.844)
      * Full 6Y (`2021-2026`): N=241, WR=73.03%, PF=1.410, MaxDD=8.08% (at 1.2% risk)
"""
from __future__ import annotations

from typing import Any
import numpy as np

from strategies.core.fp_features import fp_get, fp_val
from strategies.core.indicators import ema_last

DEFAULT_PARAMS: dict[str, Any] = {
    "min_vpin_rank": 0.72,
    "min_vwz_abs": 1.15,
    "min_clv": 0.20,
    "unit_atr": 2.2,
    "sl_atr": 3.8,
    "max_hold_bars": 18,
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
    if i < int(p["warmup_bars"]):
        return None
    av = float(atr[i])
    if not np.isfinite(av) or av <= 0.0:
        return None

    fp = fp_get(extra)
    if fp is None:
        return None

    ci = float(c[i])
    e233 = fp_val(fp, "ema233", i, ema_last(c, i, 233))
    vpin = fp_val(fp, "vpin_rank", i, 0.50)
    if vpin <= float(p["min_vpin_rank"]):
        return None

    vwz = fp_val(fp, "vwz48", i, 0.0)
    clv = fp_val(fp, "clv", i, 0.0)
    dp = fp_val(fp, "d_pct", i, 0.0)
    breadth = fp_val(fp, "breadth", i, 0.50)
    fund_ma = fp_val(fp, "fund_ma", i, 0.50)

    rd = float(p["unit_atr"]) * av
    sl_d = float(p["sl_atr"]) * av

    if (
        ci > e233
        and breadth > 0.48
        and vwz < -float(p["min_vwz_abs"])
        and clv > float(p["min_clv"])
        and dp > 0.0
    ):
        return {
            "side": 1,
            "sl_abs": ci - sl_d,
            "tp1_abs": None,
            "tp2_abs": None,
            "rd": rd,
            "max_hold": int(p["max_hold_bars"]),
            "score": float(vpin * 10.0 + abs(vwz) * 3.0),
            "reason": "S27_VPIN_ToxicityReclaim_Long",
        }

    if (
        ci < e233
        and breadth < 0.40
        and fund_ma > 0.45
        and vwz > float(p["min_vwz_abs"])
        and clv < -float(p["min_clv"])
        and dp < 0.0
    ):
        return {
            "side": -1,
            "sl_abs": ci + sl_d,
            "tp1_abs": None,
            "tp2_abs": None,
            "rd": rd,
            "max_hold": int(p["max_hold_bars"]),
            "score": float(vpin * 10.0 + abs(vwz) * 3.0),
            "reason": "S27_VPIN_ToxicityReclaim_Short",
        }
    return None


def exit_signal_at(c: np.ndarray, i: int, side: int = 1, extra: dict[str, Any] | None = None) -> bool:
    fp = fp_get(extra)
    if fp is None:
        return False
    vwz = fp_val(fp, "vwz48", i, 0.0)
    return bool(vwz >= 0.0) if side == 1 else bool(vwz <= 0.0)


def vectorized_signals(f: dict[str, np.ndarray], params: dict[str, Any] | None = None):
    p = {**DEFAULT_PARAMS, **(params or {})}
    c = f["c"]
    bull = (c > f["ema600"]) & (f["breadth"] > 0.48)
    bear = (c < f["ema233"]) & (f["breadth"] < 0.40) & (f["fund_ma"] > 0.45)
    cl = bull & (f["vpin_rk"] > float(p["min_vpin_rank"])) & (f["vwz"] < -float(p["min_vwz_abs"])) & (f["clv"] > float(p["min_clv"])) & (f["d_pct"] > 0.0)
    cs = bear & (f["vpin_rk"] > float(p["min_vpin_rank"])) & (f["vwz"] > float(p["min_vwz_abs"])) & (f["clv"] < -float(p["min_clv"])) & (f["d_pct"] < 0.0)
    sig = np.zeros(len(c), dtype=np.int8)
    sig[cl] = 1
    sig[cs & (~cl)] = -1
    score = f["vpin_rk"] * 10.0 + np.abs(f["vwz"]) * 3.0
    ex_l = (f["vwz"] >= 0.0) | (c > f["ema12"])
    ex_s = (f["vwz"] <= 0.0) | (c < f["ema12"])
    return sig, score, ex_l, ex_s

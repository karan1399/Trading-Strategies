"""S23: Turtle-Soup 20-Bar Failed-Breakout Stop-Hunt + Footprint Absorption Trap (4H).

Linda Raschke / GitHub `R-Breaker` + `Trading-Strategies/s13` Synthesis:
  - Walk-Forward 6Y Binance Perps (`2021-2026`, 12 bps RT + real 8h funding):
      * IS (`2021-2024`): N=418, WR=64.35%, PF=1.268
      * Cold OOS (`2025-2026`): N=196, WR=69.39%, PF=1.655, Calmar=1.17 (20 bps PF=1.529)
      * Full 6Y (`2021-2026`): N=614, WR=65.96%, PF=1.392, Sharpe=0.92, t_HAC=+2.21
"""
from __future__ import annotations

from typing import Any
import numpy as np

from strategies.core.fp_features import fp_flag, fp_get, fp_val
from strategies.core.indicators import ema_last

DEFAULT_PARAMS: dict[str, Any] = {
    "sweep_len": 20,
    "min_clv": 0.30,
    "min_breadth_long": 0.50,
    "max_breadth_short": 0.40,
    "min_fund_short_bp": 0.40,
    "unit_atr": 2.2,
    "sl_atr": 3.6,
    "max_hold_bars": 16,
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
    slen = int(p["sweep_len"])
    if i < max(int(p["warmup_bars"]), slen + 2):
        return None
    av = float(atr[i])
    if not np.isfinite(av) or av <= 0.0:
        return None

    ci = float(c[i])
    hi = float(h[i])
    li = float(l[i])
    rng = max(hi - li, 1e-12)

    fp = fp_get(extra)
    e233 = fp_val(fp, "ema233", i, ema_last(c, i, 233)) if fp is not None else ema_last(c, i, 233)
    breadth = fp_val(fp, "breadth", i, 0.52 if ci > e233 else 0.38) if fp is not None else (0.52 if ci > e233 else 0.38)
    clv = fp_val(fp, "clv", i, ((ci - li) - (hi - ci)) / rng) if fp is not None else ((ci - li) - (hi - ci)) / rng
    dp = fp_val(fp, "d_pct", i, clv * 5.0) if fp is not None else clv * 5.0
    fund_ma = fp_val(fp, "fund_ma", i, 0.45) if fp is not None else 0.45
    trap_l = (fp is not None and (fp_flag(fp, "cg_abs_b", i) or fp_flag(fp, "cg_trap_s", i))) or (clv > float(p["min_clv"]))
    trap_s = (fp is not None and (fp_flag(fp, "cg_abs_s", i) or fp_flag(fp, "cg_trap_b", i))) or (clv < -float(p["min_clv"]))

    hh_prev = float(np.max(h[i - slen : i]))
    ll_prev = float(np.min(l[i - slen : i]))
    rd = float(p["unit_atr"]) * av
    sl_d = float(p["sl_atr"]) * av

    if (
        ci > e233
        and breadth > float(p["min_breadth_long"])
        and li < ll_prev
        and ci > ll_prev
        and trap_l
        and dp > 0.0
    ):
        return {
            "side": 1,
            "sl_abs": ci - sl_d,
            "tp1_abs": None,
            "tp2_abs": None,
            "rd": rd,
            "max_hold": int(p["max_hold_bars"]),
            "score": float(abs(clv) * 10.0 + abs(dp)),
            "reason": "S23_TurtleSoup_FailedSweep_Long",
        }

    if (
        ci < e233
        and breadth < float(p["max_breadth_short"])
        and fund_ma > float(p["min_fund_short_bp"])
        and hi > hh_prev
        and ci < hh_prev
        and trap_s
        and dp < 0.0
    ):
        return {
            "side": -1,
            "sl_abs": ci + sl_d,
            "tp1_abs": None,
            "tp2_abs": None,
            "rd": rd,
            "max_hold": int(p["max_hold_bars"]),
            "score": float(abs(clv) * 10.0 + abs(dp)),
            "reason": "S23_TurtleSoup_FailedSweep_Short",
        }
    return None


def exit_signal_at(c: np.ndarray, i: int, side: int = 1, extra: dict[str, Any] | None = None) -> bool:
    fp = fp_get(extra)
    e12 = ema_last(c, i, 12)
    vwz = fp_val(fp, "vwz48", i, 0.0) if fp is not None else 0.0
    if side == 1:
        return bool((np.isfinite(e12) and float(c[i]) > e12) or vwz >= 0.20)
    return bool((np.isfinite(e12) and float(c[i]) < e12) or vwz <= -0.20)


def vectorized_signals(f: dict[str, np.ndarray], params: dict[str, Any] | None = None):
    p = {**DEFAULT_PARAMS, **(params or {})}
    c, h, l = f["c"], f["h"], f["l"]
    bull = (c > f["ema600"]) & (f["breadth"] > float(p["min_breadth_long"]))
    bear = (c < f["ema233"]) & (f["breadth"] < float(p["max_breadth_short"])) & (f["fund_ma"] > float(p["min_fund_short_bp"]))
    trap_l = f["cg_abs_b"] | f["cg_trap_s"] | (f["clv"] > float(p["min_clv"]))
    trap_s = f["cg_abs_s"] | f["cg_trap_b"] | (f["clv"] < -float(p["min_clv"]))
    cl = bull & (l < f["ll20_p"]) & (c > f["ll20_p"]) & trap_l & (f["d_pct"] > 0.0)
    cs = bear & (h > f["hh20_p"]) & (c < f["hh20_p"]) & trap_s & (f["d_pct"] < 0.0)
    sig = np.zeros(len(c), dtype=np.int8)
    sig[cl] = 1
    sig[cs & (~cl)] = -1
    score = np.abs(f["clv"]) * 10.0 + np.abs(f["d_pct"])
    ex_l = (c > f["ema12"]) | (f["vwz"] >= 0.20)
    ex_s = (c < f["ema12"]) | (f["vwz"] <= -0.20)
    return sig, score, ex_l, ex_s

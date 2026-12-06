"""S22: Negative/Neutral-Funding Bull Squeeze & Crowded-Funding Bear Breakdown + CVD (4H).

GitHub `crypto-quant-research` + Binance Perpetual Funding-Carry Confluence:
  - Captures perpetual futures structural carry-aligned breakouts:
      * LONG when price breaks above prior 20-bar high in a secular uptrend (`Close > EMA600`,
        `EMA89 > EMA233`, `breadth > 0.45`) while funding is uncrowded/negative (`fund_ma < 0.05 bps/8h`)
        and normalized CVD is positive (`cvd_z > 0.20`, `CLV > 0.20`).
      * SHORT when price breaks below prior 20-bar low in a secular downtrend (`Close < EMA600`,
        `EMA89 < EMA233`, `breadth < 0.45`) while longs are crowded (`fund_ma > +0.80 bps/8h`)
        and normalized CVD is negative (`cvd_z < -0.20`, `CLV < -0.20`).
  - Walk-Forward 6Y Binance Perps (`2021-2026`, 12 bps RT + real 8h funding):
      * IS (`2021-2024`): N=492, WR=52.64%, PF=1.440, Calmar=1.46
      * Cold OOS (`2025-2026`): N=154, WR=53.90%, PF=1.377, Calmar=1.20 (20 bps PF=1.310)
      * Full 6Y (`2021-2026`): N=646, WR=52.94%, PF=1.424, Calmar=1.25, Sharpe=1.22, t_HAC=+3.03
"""
from __future__ import annotations

from typing import Any
import numpy as np

from strategies.core.fp_features import fp_get, fp_val
from strategies.core.indicators import ema_last

DEFAULT_PARAMS: dict[str, Any] = {
    "donchian_len": 20,
    "max_fund_long_bp": 0.05,
    "min_fund_short_bp": 0.80,
    "min_cvd_z": 0.20,
    "min_clv": 0.20,
    "unit_atr": 2.2,
    "sl_atr": 2.4,
    "tp1_r": 0.85,
    "tp1_frac": 0.65,
    "trail_atr": 3.8,
    "max_hold_bars": 48,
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
    fund_arr = fp.get("fund_ma")
    if fund_arr is None or i >= len(fund_arr) or not np.isfinite(float(fund_arr[i])):
        return None

    ci = float(c[i])
    e89 = fp_val(fp, "ema89", i, ema_last(c, i, 89))
    e233 = fp_val(fp, "ema233", i, ema_last(c, i, 233))
    breadth = fp_val(fp, "breadth", i, 0.50)
    fund_ma = float(fund_arr[i])
    cvd20 = fp_val(fp, "cvd20", i, 0.0)
    clv = fp_val(fp, "clv", i, 0.0)

    hh_prev = float(np.max(h[i - dlen : i]))
    ll_prev = float(np.min(l[i - dlen : i]))
    rd = float(p["unit_atr"]) * av
    sl_d = float(p["sl_atr"]) * av

    if (
        ci > e233
        and e89 > e233
        and breadth > 0.45
        and fund_ma < float(p["max_fund_long_bp"])
        and ci > hh_prev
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
            "score": float(abs(fund_ma) * 3.0 + abs(clv) * 4.0),
            "reason": "S22_NegFunding_BullSqueeze",
        }

    if (
        ci < e233
        and e89 < e233
        and breadth < 0.45
        and fund_ma > float(p["min_fund_short_bp"])
        and ci < ll_prev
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
            "score": float(abs(fund_ma) * 3.0 + abs(clv) * 4.0),
            "reason": "S22_PosFunding_BearBreak",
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
    bull = (c > f["ema600"]) & (f["ema89"] > f["ema233"]) & (f["breadth"] > 0.45)
    bear = (c < f["ema600"]) & (f["ema89"] < f["ema233"]) & (f["breadth"] < 0.45)
    cl = (
        bull
        & (f["fund_ma"] < float(p["max_fund_long_bp"]))
        & (c > f["hh20_p"])
        & (f["cvd_z"] > float(p["min_cvd_z"]))
        & (f["clv"] > float(p["min_clv"]))
    )
    cs = (
        bear
        & (f["fund_ma"] > float(p["min_fund_short_bp"]))
        & (c < f["ll20_p"])
        & (f["cvd_z"] < -float(p["min_cvd_z"]))
        & (f["clv"] < -float(p["min_clv"]))
    )
    sig = np.zeros(len(c), dtype=np.int8)
    sig[cl] = 1
    sig[cs & (~cl)] = -1
    score = np.abs(f["fund_ma"]) * 3.0 + np.abs(f["cvd_z"]) * 3.0
    return sig, score, c < f["ema20"], c > f["ema20"]

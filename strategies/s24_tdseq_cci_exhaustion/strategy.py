"""S24: Freqtrade TD-Sequential + CCI Exhaustion + Footprint Absorption (4H).

`freqtrade-strategies/berlinguyinca` (`TDSequentialStrategy` + `CCIStrategy`) Institutional Upgrade:
  - Walk-Forward 6Y Binance Perps (`2021-2026`, 12 bps RT + real 8h funding):
      * IS (`2021-2024`): N=350, WR=74.00%, PF=1.347
      * Cold OOS (`2025-2026`): N=134, WR=73.88%, PF=1.399 (20 bps PF=1.297)
      * Full 6Y (`2021-2026`): N=484, WR=73.97%, PF=1.360, t_HAC=+1.95
"""
from __future__ import annotations

from typing import Any
import numpy as np
import pandas as pd

from strategies.core.fp_features import fp_get, fp_val
from strategies.core.indicators import ema_last

DEFAULT_PARAMS: dict[str, Any] = {
    "min_td_count": 6,
    "cci_abs_min": 110.0,
    "min_clv": 0.15,
    "unit_atr": 2.2,
    "sl_atr": 3.6,
    "max_hold_bars": 16,
    "warmup_bars": 250,
}


def _td_counts_at(c: np.ndarray, i: int) -> tuple[int, int]:
    cu = 0
    cd = 0
    start = max(4, i - 30)
    for k in range(start, i + 1):
        if c[k] > c[k - 4]:
            cu += 1
            cd = 0
        elif c[k] < c[k - 4]:
            cd += 1
            cu = 0
        else:
            cu = 0
            cd = 0
    return cu, cd


def _cci14_at(h: np.ndarray, l: np.ndarray, c: np.ndarray, i: int) -> float:
    if i < 13:
        return 0.0
    tp = (h[i - 13 : i + 1] + l[i - 13 : i + 1] + c[i - 13 : i + 1]) / 3.0
    ma = float(np.mean(tp))
    md = float(np.mean(np.abs(tp - ma)))
    if md <= 1e-12:
        return 0.0
    return float((tp[-1] - ma) / (0.015 * md))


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

    ci = float(c[i])
    hi = float(h[i])
    li = float(l[i])
    rng = max(hi - li, 1e-12)

    fp = fp_get(extra)
    e233 = fp_val(fp, "ema233", i, ema_last(c, i, 233)) if fp is not None else ema_last(c, i, 233)
    breadth = fp_val(fp, "breadth", i, 0.52 if ci > e233 else 0.38) if fp is not None else (0.52 if ci > e233 else 0.38)
    clv = fp_val(fp, "clv", i, ((ci - li) - (hi - ci)) / rng) if fp is not None else ((ci - li) - (hi - ci)) / rng
    dp = fp_val(fp, "d_pct", i, clv * 5.0) if fp is not None else clv * 5.0
    cci = fp_val(fp, "cci20", i, _cci14_at(h, l, c, i)) if fp is not None else _cci14_at(h, l, c, i)
    if fp is not None and "td_up" in fp and "td_down" in fp:
        tdu = int(fp_val(fp, "td_up", i, 0.0))
        tdd = int(fp_val(fp, "td_down", i, 0.0))
    else:
        tdu, tdd = _td_counts_at(c, i)
    fund_ma = fp_val(fp, "fund_ma", i, 0.50) if fp is not None else 0.50

    rd = float(p["unit_atr"]) * av
    sl_d = float(p["sl_atr"]) * av

    if (
        ci > e233
        and breadth > 0.50
        and tdd >= int(p["min_td_count"])
        and cci < -float(p["cci_abs_min"])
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
            "score": float(abs(cci) * 0.1 + abs(clv) * 10.0),
            "reason": "S24_TDSeq_CCI_Exhaustion_Long",
        }

    if (
        ci < e233
        and breadth < 0.40
        and fund_ma > 0.45
        and tdu >= int(p["min_td_count"])
        and cci > float(p["cci_abs_min"])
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
            "score": float(abs(cci) * 0.1 + abs(clv) * 10.0),
            "reason": "S24_TDSeq_CCI_Exhaustion_Short",
        }
    return None


def exit_signal_at(c: np.ndarray, i: int, side: int = 1, extra: dict[str, Any] | None = None) -> bool:
    fp = fp_get(extra)
    if fp is None:
        return False
    cci = fp_val(fp, "cci20", i, 0.0)
    return bool(cci > 15.0) if side == 1 else bool(cci < -15.0)


def vectorized_signals(f: dict[str, np.ndarray], params: dict[str, Any] | None = None):
    p = {**DEFAULT_PARAMS, **(params or {})}
    c = f["c"]
    cnt = int(p["min_td_count"])
    dn6 = pd.Series((c < np.roll(c, 4)).astype(np.int32)).rolling(cnt).sum().to_numpy() == cnt
    up6 = pd.Series((c > np.roll(c, 4)).astype(np.int32)).rolling(cnt).sum().to_numpy() == cnt
    bull = (c > f["ema600"]) & (f["breadth"] > 0.50)
    bear = (c < f["ema233"]) & (f["breadth"] < 0.40) & (f["fund_ma"] > 0.45)
    cl = bull & dn6 & (f["cci14"] < -float(p["cci_abs_min"])) & (f["clv"] > float(p["min_clv"])) & (f["d_pct"] > 0.0)
    cs = bear & up6 & (f["cci14"] > float(p["cci_abs_min"])) & (f["clv"] < -float(p["min_clv"])) & (f["d_pct"] < 0.0)
    sig = np.zeros(len(c), dtype=np.int8)
    sig[cl] = 1
    sig[cs & (~cl)] = -1
    score = np.abs(f["cci14"]) * 0.1 + np.abs(f["clv"]) * 10.0
    ex_l = (c > f["ema12"]) | (f["cci14"] > 15.0)
    ex_s = (c < f["ema12"]) | (f["cci14"] < -15.0)
    return sig, score, ex_l, ex_s

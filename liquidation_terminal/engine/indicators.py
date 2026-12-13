"""Shared deterministic technical indicators for orderflow and liquidation DB."""
from __future__ import annotations

from numba import njit
import numpy as np


@njit(cache=True, nogil=True)
def _ema_nb(c: np.ndarray, period: int) -> np.ndarray:
    n = len(c)
    out = np.zeros(n, dtype=np.float64)
    if n < period or period <= 0:
        return out
    s = 0.0
    for k in range(period):
        s += c[k]
    out[period - 1] = s / period
    a = 2.0 / (period + 1.0)
    om = 1.0 - a
    for i in range(period, n):
        out[i] = a * c[i] + om * out[i - 1]
    return out


def ema_arr(c: np.ndarray, period: int) -> np.ndarray:
    return _ema_nb(np.asarray(c, dtype=np.float64), int(period))


@njit(cache=True, nogil=True)
def _rsi_wilder_nb(c: np.ndarray, period: int) -> np.ndarray:
    n = len(c)
    out = np.full(n, 50.0, dtype=np.float64)
    if n < 2 or period <= 0:
        return out
    alpha = 1.0 / period
    om = 1.0 - alpha
    au = 0.0
    ad = 0.0
    for i in range(1, n):
        d = c[i] - c[i - 1]
        u = d if d > 0.0 else 0.0
        dn = -d if d < 0.0 else 0.0
        au = alpha * u + om * au
        ad = alpha * dn + om * ad
        if ad <= 1e-12:
            out[i] = 100.0 if au > 1e-12 else 50.0
        else:
            out[i] = 100.0 - 100.0 / (1.0 + au / ad)
    return out


def rsi_wilder_arr(c: np.ndarray, period: int = 2) -> np.ndarray:
    return _rsi_wilder_nb(np.asarray(c, dtype=np.float64), int(period))

"""Source-local decision baseline shared by the warehouse, scanner and UI feed."""

from __future__ import annotations

import math
from statistics import median
from typing import Any

import numpy as np

Z2_SCORE_VERSION = "posmed288-source-v4"
Z2_POSMED_WINDOW = 288
Z2_WIN90_WINDOW = 96
Z2_WIN90_QUANTILE = 0.90
Z2_SOURCES = frozenset(("legend", "synth_mv", "synth_of", "synth_of_runtime", "synth_wt", "fx_swept_pools"))
Z2_VALUE_FIELDS = {"long": "synthLongLiqUsd", "short": "synthShortLiqUsd"}


def _nonnegative(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        num = float(value)
        if num >= 0 and math.isfinite(num):
            return num
    return None


def posmed_log1p_z(values: list[float], current: float, win: int = 288) -> float:
    if _nonnegative(current) is None:
        return 0.0
    hist = [v for v in values[-win:] if _nonnegative(v) is not None]
    if len(hist) < 5:
        return 0.0
    positives = [v for v in hist if v > 0]
    scale = max(1.0, median(positives)) if positives else 1.0
    logs = [math.log1p(v / scale) for v in hist]
    mean = sum(logs) / len(logs)
    sd = max(0.15, math.sqrt(sum((v - mean) ** 2 for v in logs) / len(logs)))
    return (math.log1p(current / scale) - mean) / sd


def posmed_modz_log1p(values: list[float], current: float, win: int = 288) -> float:
    """Causal Iglewicz-Hoaglin Modified Z-score on `log1p(v / pos_med)` (`0.6745 * (y - med) / max(0.15, MAD)`)."""
    if _nonnegative(current) is None:
        return 0.0
    hist = [v for v in values[-win:] if _nonnegative(v) is not None]
    if len(hist) < 5:
        return 0.0
    positives = [v for v in hist if v > 0]
    scale = max(1.0, median(positives)) if positives else 1.0
    logs = [math.log1p(v / scale) for v in hist]
    med_y = median(logs)
    mad_y = max(0.15, median(abs(v - med_y) for v in logs))
    return 0.6745 * (math.log1p(current / scale) - med_y) / mad_y


def win90_log1p_z(
    values: list[float],
    current: float,
    win: int = Z2_WIN90_WINDOW,
    win_q: float = Z2_WIN90_QUANTILE,
) -> float:
    """Causal p90-winsorized log1p Z-score matching frontend `robustLogLiqZ(..., 0.90)`."""
    clean_cur = _nonnegative(current)
    if clean_cur is None:
        return 0.0
    hist = [c for v in values[-win:] if (c := _nonnegative(v)) is not None]
    n = len(hist)
    if n < 5:
        return 0.0
    sh = sorted(hist)
    p50 = sh[n // 2]
    p75 = sh[int(0.75 * (n - 1))]
    scale = max(p50 if p50 > 0.0 else p75, 1000.0)
    y_cur = math.log1p(clean_cur / scale)
    y_hist = [math.log1p(v / scale) for v in sh]
    use_winsor = 0.0 < win_q < 1.0
    cap = y_hist[int(win_q * (n - 1))] if use_winsor else math.inf
    wy = [min(y, cap) for y in y_hist] if use_winsor else y_hist
    mu = sum(wy) / n
    sd = max(0.06, math.sqrt(sum((y - mu) ** 2 for y in wy) / n))
    return (y_cur - mu) / sd


def score_z2_bar(
    rows: list[dict[str, Any]],
    index: int,
    bar_sec: int = 1800,
    allow_forming: bool = False,
) -> dict[str, Any]:
    """Score finalized bars by default, using up to 288 preceding clock slots."""
    row = rows[index]
    ts = int(row["time"])
    source = row.get("liqSource")
    source_key = row.get("liqSourceKey") or source
    result: dict[str, Any] = {"version": Z2_SCORE_VERSION, "long": None, "short": None}
    if (not allow_forming and row.get("isClosed") is False) or source not in Z2_SOURCES or not _nonnegative(row.get("qvol")):
        return result
    recent = [
        prior for prior in rows[max(0, index - Z2_POSMED_WINDOW):index]
        if ts - Z2_POSMED_WINDOW * bar_sec <= int(prior["time"]) < ts
        and prior.get("liqSource") == source
        and (prior.get("liqSourceKey") or source) == source_key
        and prior.get("isClosed") is not False
        and _nonnegative(prior.get("qvol"))
    ]
    if len(recent) < 48:
        return result
    for side, field in Z2_VALUE_FIELDS.items():
        current = _nonnegative(row.get(field))
        weighted = [(prior, v) for prior in recent if (v := _nonnegative(prior.get(field))) is not None]
        if current is None or len(weighted) < 48 or sum(v > 0 for _, v in weighted) < 10:
            continue
        raw_q = 0.0025 * median(prior["qvol"] for prior, _ in weighted)
        pos_vals = [v for _, v in weighted if v > 0]
        pos_med = median(pos_vals) if pos_vals else 0.0
        min_notional = min(raw_q, max(5_000.0, 2.5 * pos_med)) if pos_med > 0 else raw_q
        vals = [v for _, v in weighted]
        z = posmed_log1p_z(vals, current, win=Z2_POSMED_WINDOW)
        mod_z = posmed_modz_log1p(vals, current, win=Z2_POSMED_WINDOW)
        result[side] = {"z": z, "modZ": mod_z, "eligible": current >= min_notional, "minNotionalUsd": min_notional}
    return result


def _fast_median(vals: np.ndarray) -> float:
    n = len(vals)
    s = np.sort(vals)
    mid = n // 2
    if n & 1:
        return float(s[mid])
    return 0.5 * (float(s[mid - 1]) + float(s[mid]))


def score_z2_batch(
    rows: list[dict[str, Any]],
    bar_sec: int = 1800,
    allow_forming: bool = False,
) -> list[dict[str, Any]]:
    """Exact batch equivalent of `[score_z2_bar(rows, i, bar_sec, allow_forming) for i in range(len(rows))]`."""
    n = len(rows)
    out: list[dict[str, Any]] = [{"version": Z2_SCORE_VERSION, "long": None, "short": None} for _ in range(n)]
    if n == 0:
        return out

    ts_arr = np.empty(n, dtype=np.int64)
    qvol_arr = np.full(n, np.nan, dtype=np.float64)
    hist_closed_ok = np.empty(n, dtype=bool)
    cur_closed_ok = np.empty(n, dtype=bool)
    srcs: list[Any] = [None] * n
    skeys: list[Any] = [None] * n
    src_ok = np.empty(n, dtype=bool)
    val_mats: dict[str, np.ndarray] = {side: np.full(n, np.nan, dtype=np.float64) for side in Z2_VALUE_FIELDS}

    for i, r in enumerate(rows):
        ts_arr[i] = int(r["time"])
        src = r.get("liqSource")
        srcs[i] = src
        skeys[i] = r.get("liqSourceKey") or src
        src_ok[i] = src in Z2_SOURCES
        is_c = r.get("isClosed") is not False
        hist_closed_ok[i] = is_c
        cur_closed_ok[i] = True if allow_forming else is_c
        qv = _nonnegative(r.get("qvol"))
        if qv is not None and qv > 0.0:
            qvol_arr[i] = qv
        for side, field in Z2_VALUE_FIELDS.items():
            v = _nonnegative(r.get(field))
            if v is not None:
                val_mats[side][i] = v

    if n > 1 and not bool(np.all(ts_arr[1:] >= ts_arr[:-1])):
        return [score_z2_bar(rows, i, bar_sec=bar_sec, allow_forming=allow_forming) for i in range(n)]

    hist_row_ok = hist_closed_ok & src_ok & np.isfinite(qvol_arr)
    cur_row_ok = cur_closed_ok & src_ok & np.isfinite(qvol_arr)
    same_source = len({(srcs[i], skeys[i]) for i in range(n)}) <= 1
    win_sec = Z2_POSMED_WINDOW * bar_sec

    lo_w = 0
    for i in range(n):
        if not cur_row_ok[i]:
            continue
        t_cur = int(ts_arr[i])
        min_w = max(0, i - Z2_POSMED_WINDOW)
        if lo_w < min_w:
            lo_w = min_w
        t_w = t_cur - win_sec
        while lo_w < i and int(ts_arr[lo_w]) < t_w:
            lo_w += 1
        hi = i
        while hi > lo_w and int(ts_arr[hi - 1]) >= t_cur:
            hi -= 1
        if hi <= lo_w:
            continue

        if same_source:
            m_w = hist_row_ok[lo_w:hi]
        else:
            sr = srcs[i]
            sk = skeys[i]
            same_arr = np.fromiter(
                (srcs[j] == sr and skeys[j] == sk for j in range(lo_w, hi)),
                dtype=bool,
                count=hi - lo_w,
            )
            m_w = hist_row_ok[lo_w:hi] & same_arr

        if int(m_w.sum()) < 48:
            continue

        q_slice = qvol_arr[lo_w:hi]
        entry = out[i]
        for side, arr in val_mats.items():
            cur = float(arr[i])
            if not math.isfinite(cur):
                continue
            a_w = arr[lo_w:hi]
            ok_w = m_w & np.isfinite(a_w)
            v_w = a_w[ok_w]
            m = len(v_w)
            if m < 48:
                continue
            pos_w = v_w[v_w > 0.0]
            if len(pos_w) < 10:
                continue
            raw_q = 0.0025 * _fast_median(q_slice[ok_w])
            pos_med = _fast_median(pos_w)
            min_notional = min(raw_q, max(5_000.0, 2.5 * pos_med)) if pos_med > 0.0 else raw_q

            scale = max(1.0, pos_med)
            y_cur = math.log1p(cur / scale)
            y_hist = np.log1p(v_w / scale)
            mu = float(y_hist.mean())
            sd = max(0.15, float(np.sqrt(((y_hist - mu) ** 2).mean())))
            z = float((y_cur - mu) / sd)
            med_y = _fast_median(y_hist)
            mad_y = max(0.15, _fast_median(np.abs(y_hist - med_y)))
            mod_z = float(0.6745 * (y_cur - med_y) / mad_y)
            entry[side] = {"z": z, "modZ": mod_z, "eligible": cur >= min_notional, "minNotionalUsd": min_notional}
    return out


def attach_bar_context(rows: list[dict[str, Any]], bar_sec: int, as_of: int, *, stale: bool = False) -> None:
    """Annotate event-time finality and the shared strategy baseline on 30m rows."""
    for row in rows:
        row["closeTs"] = int(row["time"]) + bar_sec
        row["isClosed"] = bool(row.get("isClosed", True)) and not stale and row["closeTs"] <= as_of
    if bar_sec == 1800:
        for row, score in zip(rows, score_z2_batch(rows, bar_sec)):
            row["strategyZ"] = score

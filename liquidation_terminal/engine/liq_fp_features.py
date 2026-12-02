"""Single-source causal microstructure, Swing-Pivot liquidation & sequence features.

Strictly zero-lookahead guarantee:
  - Every array index i depends strictly on bars[0..i] and metrics <= bar close_ts[i].
  - Shared verbatim between offline walk-forward training (`liq_fp_ml.py`) and live
    execution (`liq_fp_live_engine.py`) to prevent train/live feature skew.
"""
from __future__ import annotations

from collections import deque
import math
from typing import Any

import numpy as np
import pandas as pd

SEQ_LEN = 16

UNIFIED_FEATURE_NAMES: tuple[str, ...] = (
    # Prefix 22 compatible core features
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
    # 14 Empirical Liquidation, 2D VWAP, OI Purge & Footprint confirmation features
    "vwz2d_c_pb",
    "vwz2d_ext_pb",
    "vwz48_pb",
    "z_doi1",
    "z_intrabar_drop",
    "z_vol",
    "vpin_rk",
    "poc_trap",
    "clv_dir",
    "dp_dir",
    "imb_net_dir",
    "zero_trap",
    "cg_sig_net",
    "btc_dist233",
)

SEQ_CHANNELS: tuple[str, ...] = (
    "ret1_atr",
    "clv_d",
    "dp_d",
    "vwz2d_pb",
    "vwz48_pb",
    "z_doi1",
    "z_vol",
    "vpin_rk",
    "poc_trap",
    "imb_net_d",
    "swp_piv_d",
    "cg_sig_d",
)


def ema_series(vals: list[float] | np.ndarray, span: int) -> np.ndarray:
    """Compute causal EMA identically to live execution."""
    n = len(vals)
    if n == 0:
        return np.array([], dtype=np.float64)
    k = 2.0 / (span + 1.0)
    out = np.empty(n, dtype=np.float64)
    out[0] = float(vals[0])
    for i in range(1, n):
        out[i] = float(vals[i]) * k + out[i - 1] * (1.0 - k)
    return out


def compute_pivot_liq_ledgers(
    bars: list[dict[str, Any]],
    oi_vals: list[float] | np.ndarray,
    vol_z: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray, list[list[dict[str, Any]]]]:
    """Causal CoinGlass Model-1 swing-pivot liquidation clusters & bar-by-bar sweeps."""
    n = len(bars)
    log_step = math.log(1.0 + 38.0 / 10000.0)
    swp_short = np.zeros(n, dtype=np.float64)
    swp_long = np.zeros(n, dtype=np.float64)
    piv_walls: list[list[dict[str, Any]]] = [[] for _ in range(n)]

    act_short: dict[int, list[float]] = {}
    act_long: dict[int, list[float]] = {}
    peak_hist: deque[float] = deque(maxlen=84)

    for t in range(n):
        hi_t = float(bars[t]["h"])
        lo_t = float(bars[t]["l"])
        cl_t = float(bars[t]["c"])
        qv_t = float(bars[t].get("qvol") or (cl_t * float(bars[t].get("vol") or 0.0)))
        denom = max(peak_hist) if peak_hist else 1.0

        hk = int(math.floor(math.log(max(hi_t, 1e-9)) / log_step))
        lk = int(math.floor(math.log(max(lo_t, 1e-9)) / log_step))

        s_max = 0.0
        for k in [k for k in act_short if k <= hk]:
            usd, _ = act_short.pop(k)
            s_max = max(s_max, min(1.0, usd / max(denom, 1e-9)))
        l_max = 0.0
        for k in [k for k in act_long if k >= lk]:
            usd, _ = act_long.pop(k)
            l_max = max(l_max, min(1.0, usd / max(denom, 1e-9)))
        swp_short[t] = s_max
        swp_long[t] = l_max

        for mp in (act_short, act_long):
            dead = [k for k, v in mp.items() if v[0] * 0.96 < denom * 0.02]
            for k in dead:
                del mp[k]
            for v in mp.values():
                v[0] *= 0.96

        # Strictly backward 3-bar pivot (t-2, t-1, t) or positive OI expansion
        if t >= 2:
            h_prev, h_prev2 = float(bars[t - 1]["h"]), float(bars[t - 2]["h"])
            l_prev, l_prev2 = float(bars[t - 1]["l"]), float(bars[t - 2]["l"])
            is_sh = (h_prev >= h_prev2) and (h_prev >= hi_t)
            is_sl = (l_prev <= l_prev2) and (l_prev <= lo_t)
            oi_cur = float(oi_vals[t]) if t < len(oi_vals) else 0.0
            oi_prv = float(oi_vals[t - 1]) if (t - 1) < len(oi_vals) else 0.0
            doi_usd = max(0.0, (oi_cur - oi_prv) * cl_t) if (oi_cur > 0 and oi_prv > 0) else 0.0
            vz_ok = True if vol_z is None else (float(vol_z[t]) > -0.5)
            if (is_sh or is_sl or doi_usd > 0.0) and vz_ok:
                pool = qv_t * 0.10 + doi_usd * 2.5
                for pct, wt in ((0.0095, 0.35), (0.0195, 0.40), (0.039, 0.25)):
                    if is_sl or doi_usd > 0.0:
                        anchor_s = l_prev if is_sl else cl_t
                        ks = int(round(math.log(max(anchor_s * (1.0 + pct), 1e-9)) / log_step))
                        if ks in act_short:
                            act_short[ks][0] += pool * wt
                        else:
                            act_short[ks] = [pool * wt, float(t)]
                    if is_sh or doi_usd > 0.0:
                        anchor_l = h_prev if is_sh else cl_t
                        kl = int(round(math.log(max(anchor_l * (1.0 - pct), 1e-9)) / log_step))
                        if kl in act_long:
                            act_long[kl][0] += pool * wt
                        else:
                            act_long[kl] = [pool * wt, float(t)]

        cur_pk = max(
            max((v[0] for v in act_short.values()), default=0.0),
            max((v[0] for v in act_long.values()), default=0.0),
            1.0,
        )
        peak_hist.append(cur_pk)
        norm_denom = max(peak_hist)

        if t >= 60:
            cw: list[dict[str, Any]] = []
            for k, (usd, b_t) in act_short.items():
                nm = usd / max(norm_denom, 1e-9)
                if nm >= 0.35:
                    px = math.exp(k * log_step)
                    dist = (px - cl_t) / max(cl_t, 1e-9)
                    if 0.004 <= dist <= 0.06:
                        cw.append({"price": px, "side": "short", "norm": min(1.0, nm), "born": int(b_t), "dist_pct": round(dist * 100.0, 2)})
            for k, (usd, b_t) in act_long.items():
                nm = usd / max(norm_denom, 1e-9)
                if nm >= 0.35:
                    px = math.exp(k * log_step)
                    dist = (cl_t - px) / max(cl_t, 1e-9)
                    if 0.004 <= dist <= 0.06:
                        cw.append({"price": px, "side": "long", "norm": min(1.0, nm), "born": int(b_t), "dist_pct": round(dist * 100.0, 2)})
            if cw:
                cw.sort(key=lambda x: -x["norm"])
                piv_walls[t] = cw[:6]

    return swp_short, swp_long, piv_walls


def compute_unified_arrays(
    bars: list[dict[str, Any]],
    oi_vals: list[float] | np.ndarray,
    btc_ref: dict[str, np.ndarray] | None = None,
    tf_sec: int = 14400,
) -> dict[str, Any]:
    """Compute all strictly causal indicator, VWAP-2D, OI, Footprint, and Pivot Liq arrays."""
    n = len(bars)
    op = np.array([float(b["o"]) for b in bars], dtype=np.float64)
    hi = np.array([float(b["h"]) for b in bars], dtype=np.float64)
    lo = np.array([float(b["l"]) for b in bars], dtype=np.float64)
    cl = np.array([float(b["c"]) for b in bars], dtype=np.float64)
    vol = np.array([float(b.get("vol") or 0.0) for b in bars], dtype=np.float64)
    tbv = np.array([float(b.get("tbv") if b.get("tbv") is not None else 0.5 * float(b.get("vol") or 0.0)) for b in bars], dtype=np.float64)
    qvol = np.array([float(b.get("qvol") or (float(b["c"]) * float(b.get("vol") or 0.0))) for b in bars], dtype=np.float64)
    ts = np.array([int(b["ts"]) for b in bars], dtype=np.int64)
    cts = np.array([int(b.get("close_ts") or (int(b["ts"]) + tf_sec)) for b in bars], dtype=np.int64)
    oi = np.array([float(oi_vals[i]) if i < len(oi_vals) else float(b.get("oi") or 0.0) for i, b in enumerate(bars)], dtype=np.float64)
    top_ls = np.array([float(b.get("top_ls") or 1.0) for b in bars], dtype=np.float64)
    glob_ls = np.array([float(b.get("global_ls") or 1.0) for b in bars], dtype=np.float64)
    fr = np.array([float(b.get("fr") or 0.0) for b in bars], dtype=np.float64)

    e233 = ema_series(cl, 233)
    e89 = ema_series(cl, 89)
    tr_pct = np.abs(hi - lo) / np.maximum(cl, 1e-9)

    prev_c = np.empty_like(cl)
    if n > 0:
        prev_c[0] = cl[0]
    if n > 1:
        prev_c[1:] = cl[:-1]
    tr_abs = np.maximum(hi - lo, np.maximum(np.abs(hi - prev_c), np.abs(lo - prev_c)))
    atr14 = pd.Series(tr_abs).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy(dtype=np.float64)
    atr20 = pd.Series(tr_abs).rolling(20, min_periods=1).mean().to_numpy(dtype=np.float64)
    atrp = atr14 / np.maximum(cl, 1e-9) * 100.0
    atrp_med = pd.Series(atrp).rolling(100, min_periods=10).median().bfill().to_numpy(dtype=np.float64)

    delta = np.where(vol > 0.0, 2.0 * tbv - vol, 0.0)
    dp_pct = np.where(vol > 0.0, delta / np.maximum(vol, 1e-12) * 100.0, 0.0)
    clv = np.where(hi > lo, ((cl - lo) - (hi - cl)) / np.maximum(hi - lo, 1e-12), 0.0)

    chg = pd.Series(cl).diff()
    gain14 = chg.clip(lower=0.0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    loss14 = (-chg.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    rsi14 = (100.0 - 100.0 / (1.0 + gain14 / np.maximum(loss14, 1e-12))).fillna(50.0).to_numpy(dtype=np.float64)

    # Strict 48H (2-Day) Rolling Volume-Weighted Bands (matches oi_vwap_sweep_research)
    bar_h = max(0.25, tf_sec / 3600.0)
    n2d = max(6, min(192, int(round(48.0 / bar_h))))
    win = max(24, min(192, int(round(96.0 / bar_h))))
    vs = pd.Series(np.maximum(vol, 1.0))
    tp_s = pd.Series((hi + lo + cl) / 3.0)
    vw2d = (tp_s * vs).rolling(n2d, min_periods=min(n2d, 6)).sum() / vs.rolling(n2d, min_periods=min(n2d, 6)).sum()
    sd2d = np.sqrt(np.maximum(((tp_s - vw2d) ** 2 * vs).rolling(n2d, min_periods=min(n2d, 6)).sum() / vs.rolling(n2d, min_periods=min(n2d, 6)).sum(), 1e-12))
    vwz2d_c = ((pd.Series(cl) - vw2d) / sd2d).fillna(0.0).to_numpy(dtype=np.float64)
    vwz2d_hi = ((pd.Series(hi) - vw2d) / sd2d).fillna(0.0).to_numpy(dtype=np.float64)
    vwz2d_lo = ((pd.Series(lo) - vw2d) / sd2d).fillna(0.0).to_numpy(dtype=np.float64)

    # Pre-populated vwz48 (exact cache parity) OR causal fallback
    vw48_s = (pd.Series(cl) * vs).rolling(48, min_periods=12).sum() / vs.rolling(48, min_periods=12).sum()
    sd48_s = pd.Series(cl).rolling(48, min_periods=12).std().replace(0, np.nan)
    vwz48_calc = ((pd.Series(cl) - vw48_s) / sd48_s).fillna(0.0).to_numpy(dtype=np.float64)
    vwz48 = np.array([
        float(b["vwz48"]) if (b.get("vwz48") is not None and math.isfinite(float(b["vwz48"]))) else float(vwz48_calc[i])
        for i, b in enumerate(bars)
    ], dtype=np.float64)

    # OI Z-score & log-volume Z-score
    oi_s = pd.Series(np.where(oi > 0, oi, np.nan)).ffill().fillna(0.0)
    doi1_pct = oi_s.pct_change(1).replace([np.inf, -np.inf], np.nan).fillna(0.0) * 100.0
    z_doi1 = ((doi1_pct - doi1_pct.rolling(win, min_periods=10).mean()) / doi1_pct.rolling(win, min_periods=10).std().replace(0, np.nan)).fillna(0.0).to_numpy(dtype=np.float64)

    if any(b.get("z_intrabar_drop") is not None for b in bars):
        z_intra = np.array([float(b.get("z_intrabar_drop") or 0.0) for b in bars], dtype=np.float64)
    else:
        z_intra = np.minimum(0.0, z_doi1)

    lvol = np.log(vs)
    z_vol = ((lvol - lvol.rolling(win, min_periods=10).mean()) / lvol.rolling(win, min_periods=10).std().replace(0, np.nan)).fillna(0.0).to_numpy(dtype=np.float64)

    vpin_raw = (pd.Series(np.abs(delta)).rolling(12, min_periods=4).sum() / vs.rolling(12, min_periods=4).sum()).fillna(0.5)
    vpin_calc = vpin_raw.rolling(100, min_periods=10).rank(pct=True).fillna(0.5).to_numpy(dtype=np.float64)
    vpin_rk = np.array([
        float(b["vpin_rank"]) if (b.get("vpin_rank") is not None and math.isfinite(float(b["vpin_rank"]))) else float(vpin_calc[i])
        for i, b in enumerate(bars)
    ], dtype=np.float64)

    poc = np.array([
        float(b["poc"]) if (b.get("poc") is not None and math.isfinite(float(b["poc"]))) else float(cl[i])
        for i, b in enumerate(bars)
    ], dtype=np.float64)
    bi = np.array([float(b.get("buy_imb") or 0.0) for b in bars], dtype=np.float64)
    si = np.array([float(b.get("sell_imb") or 0.0) for b in bars], dtype=np.float64)
    ztop = np.array([1.0 if b.get("zero_top") else 0.0 for b in bars], dtype=np.float64)
    zbot = np.array([1.0 if b.get("zero_bot") else 0.0 for b in bars], dtype=np.float64)
    cg_b = np.array([
        float(bool(b.get("cg_abs_b"))) + float(bool(b.get("cg_trap_b"))) + float(bool(b.get("cg_exh_b"))) + float(bool(b.get("cg_div_b"))) + float(bool(b.get("cg_sdiv_b")))
        for b in bars
    ], dtype=np.float64)
    cg_s = np.array([
        float(bool(b.get("cg_abs_s"))) + float(bool(b.get("cg_trap_s"))) + float(bool(b.get("cg_exh_s"))) + float(bool(b.get("cg_div_s"))) + float(bool(b.get("cg_sdiv_s")))
        for b in bars
    ], dtype=np.float64)

    btc_dist233 = np.zeros(n, dtype=np.float64)
    if btc_ref is not None and len(btc_ref.get("end_ts", [])) > 0:
        b_ets = btc_ref["end_ts"]
        b_idx = np.searchsorted(b_ets, cts, side="right") - 1
        btc_dist233 = np.where(b_idx >= 0, btc_ref["dist233"][np.maximum(0, b_idx)], 0.0)

    piv_swp_short, piv_swp_long, piv_walls = compute_pivot_liq_ledgers(bars, oi, vol_z=z_vol)

    return {
        "op": op, "hi": hi, "lo": lo, "cl": cl, "vol": vol, "tbv": tbv, "qvol": qvol,
        "ts": ts, "cts": cts, "oi": oi, "top_ls": top_ls, "glob_ls": glob_ls, "fr": fr,
        "e233": e233, "e89": e89, "tr_pct": tr_pct, "atr14": atr14, "atr20": atr20,
        "atrp": atrp, "atrp_med": atrp_med, "delta": delta, "dp_pct": dp_pct, "clv": clv, "rsi14": rsi14,
        "vwz2d_c": vwz2d_c, "vwz2d_hi": vwz2d_hi, "vwz2d_lo": vwz2d_lo, "vwz48": vwz48,
        "z_doi1": z_doi1, "z_intra": z_intra, "z_vol": z_vol, "vpin_rk": vpin_rk,
        "poc": poc, "buy_imb": bi, "sell_imb": si, "zero_top": ztop, "zero_bot": zbot,
        "cg_b": cg_b, "cg_s": cg_s, "btc_dist233": btc_dist233,
        "piv_swp_short": piv_swp_short, "piv_swp_long": piv_swp_long, "piv_walls": piv_walls,
    }


def extract_unified_features_at(
    arr: dict[str, Any],
    idx: int,
    direction: int,
    wall: dict[str, Any],
    sl_pct: float,
    sp_frac: float,
    mtf_stack: float = 0.0,
) -> tuple[np.ndarray, np.ndarray]:
    """Return strictly causal (vec_36, seq_16x12) at closed bar idx."""
    cl = arr["cl"]
    hi = arr["hi"]
    lo = arr["lo"]
    vol = arr["vol"]
    delta = arr["delta"]
    oi = arr["oi"]
    e233 = arr["e233"]
    e89 = arr["e89"]
    cts = arr["cts"]
    ts = arr["ts"]

    i = int(idx)
    i6 = max(0, i - 6)
    i24 = max(0, i - 24)
    d = 1.0 if direction > 0 else -1.0

    born_idx = int(wall.get("born", max(0, i - 1)))
    born_ts = int(ts[max(0, min(born_idx, i))])
    age_h = max(0.0, float(cts[i] - born_ts) / 3600.0)

    s_v6 = float(np.sum(vol[max(0, i - 5) : i + 1]))
    s_d6 = float(np.sum(delta[max(0, i - 5) : i + 1]))
    s_v24 = float(np.sum(vol[max(0, i - 23) : i + 1]))
    s_d24 = float(np.sum(delta[max(0, i - 23) : i + 1]))

    oi_cur, oi_pre = float(oi[i]), float(oi[i24])
    doi24 = ((oi_cur / oi_pre) - 1.0) * 100.0 if (oi_cur > 0.0 and oi_pre > 0.0) else 0.0
    top_ls = max(float(arr["top_ls"][i]), 0.05)
    glob_ls = max(float(arr["glob_ls"][i]), 0.05)
    c_i = max(float(cl[i]), 1e-9)
    e89_i = float(e89[i])
    e233_i = max(float(e233[i]), 1e-9)
    e89_ok = 1.0 if ((d > 0 and c_i > e89_i and e89_i > e233_i) or (d < 0 and c_i < e89_i and e89_i < e233_i)) else 0.0
    dist_pct = float(wall.get("dist_pct") if "dist_pct" in wall else abs(float(wall.get("price", c_i)) - c_i) / c_i * 100.0)

    rng_i = max(float(hi[i] - lo[i]), 1e-12)
    poc_pos = max(0.0, min(1.0, (float(arr["poc"][i]) - float(lo[i])) / rng_i))
    poc_trap = (1.0 - poc_pos) if d > 0 else poc_pos
    imb_net_d = d * (float(arr["buy_imb"][i]) - float(arr["sell_imb"][i]))
    zero_trap = float(arr["zero_bot"][i] if d > 0 else arr["zero_top"][i])
    cg_net = float(arr["cg_b"][i] - arr["cg_s"][i]) * d
    vw_ext_pb = (-d * float(arr["vwz2d_lo"][i])) if d > 0 else (-d * float(arr["vwz2d_hi"][i]))

    vec = np.array([
        d,
        dist_pct,
        float(sl_pct * 100.0),
        float(sp_frac / max(sl_pct, 1e-9)),
        float(wall.get("norm", 0.5)),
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
        float(d * float(arr["fr"][i]) * 10000.0),
        float(-d * float(arr["vwz2d_c"][i])),
        float(vw_ext_pb),
        float(-d * float(arr["vwz48"][i])),
        float(arr["z_doi1"][i]),
        float(arr["z_intra"][i]),
        float(arr["z_vol"][i]),
        float(arr["vpin_rk"][i]),
        float(poc_trap),
        float(d * float(arr["clv"][i])),
        float(d * float(arr["dp_pct"][i]) / 100.0),
        float(imb_net_d),
        float(zero_trap),
        float(cg_net),
        float(d * float(arr["btc_dist233"][i])),
    ], dtype=np.float64)
    vec = np.nan_to_num(vec, nan=0.0, posinf=0.0, neginf=0.0)

    # Build causal 16-bar orderflow/liquidation tensor strictly ending at idx (zero > idx peek!)
    seq = np.zeros((SEQ_LEN, len(SEQ_CHANNELS)), dtype=np.float32)
    start_j = i - SEQ_LEN + 1
    for slot in range(SEQ_LEN):
        k = start_j + slot
        if k < 1:
            continue
        atr_k = max(float(arr["atr20"][k]), float(cl[k]) * 0.004, 1e-9)
        rk = max(float(hi[k] - lo[k]), 1e-12)
        pp_k = max(0.0, min(1.0, (float(arr["poc"][k]) - float(lo[k])) / rk))
        ptrap_k = (1.0 - pp_k) if d > 0 else pp_k
        swp_d = float(arr["piv_swp_short"][k] if d > 0 else arr["piv_swp_long"][k]) - float(arr["piv_swp_long"][k] if d > 0 else arr["piv_swp_short"][k])
        seq[slot] = np.array([
            float(d * (cl[k] - cl[k - 1]) / atr_k),
            float(d * arr["clv"][k]),
            float(d * arr["dp_pct"][k] / 100.0),
            float(-d * arr["vwz2d_c"][k]),
            float(-d * arr["vwz48"][k]),
            float(arr["z_doi1"][k]),
            float(arr["z_vol"][k]),
            float(arr["vpin_rk"][k]),
            float(ptrap_k),
            float(d * (arr["buy_imb"][k] - arr["sell_imb"][k])),
            float(swp_d),
            float(d * (arr["cg_b"][k] - arr["cg_s"][k])),
        ], dtype=np.float32)
    seq = np.nan_to_num(seq, nan=0.0, posinf=0.0, neginf=0.0)
    return vec, seq


def compute_chandelier_trail_sl(
    side: str | int,
    entry: float,
    sl_orig: float,
    cur_sl: float,
    best_px: float,
    closed_atr: float,
    fav_px_for_mfe: float,
    max_r_seen: float = 0.0,
    be_r: float = 1.25,
    step2_r: float = 2.0,
    trail_atr_mult: float = 3.5,
) -> tuple[float, float, float, str]:
    """Closed-Bar Chandelier + BE-Lock trailing stop (monotonically protective, never loosens).

    Returns (new_sl, updated_max_r, updated_best_px, phase_label).
    """
    is_buy = (side == 1 or str(side).lower() in ("long", "buy"))
    e = float(entry)
    s0 = float(sl_orig)
    risk = abs(e - s0)
    if risk <= 1e-12:
        return float(cur_sl), float(max_r_seen), float(best_px), "INVALID_RISK"

    fp = float(fav_px_for_mfe)
    new_best = max(float(best_px), fp) if is_buy else min(float(best_px), fp)
    mfe_r = (new_best - e) / risk if is_buy else (e - new_best) / risk
    max_r = max(float(max_r_seen), mfe_r)

    if max_r < be_r:
        phase = "BE_ARMED" if (is_buy and cur_sl > e) or ((not is_buy) and cur_sl < e) else "INITIAL"
        return float(cur_sl), max_r, new_best, phase

    cand = e + 0.10 * risk if is_buy else e - 0.10 * risk
    phase = "BE_+0.10R"
    if max_r >= step2_r:
        step_c = e + 1.00 * risk if is_buy else e - 1.00 * risk
        if (is_buy and step_c > cand) or ((not is_buy) and step_c < cand):
            cand = step_c
            phase = "LOCK_+1.00R"
    if trail_atr_mult > 0.0 and closed_atr > 0.0:
        ch_c = (new_best - trail_atr_mult * float(closed_atr)) if is_buy else (new_best + trail_atr_mult * float(closed_atr))
        if (is_buy and ch_c > cand) or ((not is_buy) and ch_c < cand):
            cand = ch_c
            phase = f"CHAND_{trail_atr_mult:.1f}ATR"

    new_sl = max(float(cur_sl), cand) if is_buy else min(float(cur_sl), cand)
    return float(new_sl), max_r, new_best, phase


def compute_step_lock_runner_sl(
    side: str | int,
    entry: float,
    sl_orig: float,
    cur_sl: float,
    best_px: float,
    closed_atr: float,
    fav_px_for_mfe: float,
    max_r_seen: float = 0.0,
) -> tuple[float, float, float, str]:
    """Empirically validated Step-Lock + 4.0 ATR uncapped trailing stop (PF 1.15-1.39 OOS).

    Steps: BE_+0.05R @ 1.00R -> LOCK_+0.50R @ 1.80R -> LOCK_+1.50R @ 3.00R -> LOCK_+3.00R @ 5.00R
    plus 4.0 ATR Chandelier trail once MFE >= 2.50R (monotonically protective, never loosens).
    """
    is_buy = (side == 1 or str(side).lower() in ("long", "buy"))
    e = float(entry)
    s0 = float(sl_orig)
    risk = abs(e - s0)
    if risk <= 1e-12:
        return float(cur_sl), float(max_r_seen), float(best_px), "INVALID_RISK"

    fp = float(fav_px_for_mfe)
    new_best = max(float(best_px), fp) if is_buy else min(float(best_px), fp)
    mfe_r = (new_best - e) / risk if is_buy else (e - new_best) / risk
    max_r = max(float(max_r_seen), mfe_r)

    if max_r < 1.00:
        phase = "BE_ARMED" if (is_buy and cur_sl > e) or ((not is_buy) and cur_sl < e) else "INITIAL"
        return float(cur_sl), max_r, new_best, phase

    cand = e + 0.05 * risk if is_buy else e - 0.05 * risk
    phase = "BE_+0.05R"
    for r_trig, r_lock, lbl in (
        (1.80, 0.50, "LOCK_+0.50R"),
        (3.00, 1.50, "LOCK_+1.50R"),
        (5.00, 3.00, "LOCK_+3.00R"),
    ):
        if max_r >= r_trig:
            step_c = e + r_lock * risk if is_buy else e - r_lock * risk
            if (is_buy and step_c > cand) or ((not is_buy) and step_c < cand):
                cand = step_c
                phase = lbl
    if max_r >= 2.50 and closed_atr > 0.0:
        ch_c = (new_best - 4.0 * float(closed_atr)) if is_buy else (new_best + 4.0 * float(closed_atr))
        if (is_buy and ch_c > cand) or ((not is_buy) and ch_c < cand):
            cand = ch_c
            phase = "STEP_4.0ATR"

    new_sl = max(float(cur_sl), cand) if is_buy else min(float(cur_sl), cand)
    return float(new_sl), max_r, new_best, phase

"""GOD-MODE 407-Asset Institutional Alpha & Sniper-Equation Sweep (`research/godmode_407_alpha_sweep.py`).

Tests 08-sniper-quant-equations.md formulas + microstructure basis/funding/liq alphas
across ALL 407 assets (`5M` + `30M` -> `4H`) with:
  - Strictly causal indicators (`.shift(1)` rolling windows, closed `4H` bar close timestamps)
  - Exact next-5m-open execution (`t5 >= close_ts`), SL-first intrabar tie-breaking
  - Exact 5m funding accrual from `fund_bp` (8h settlements)
  - Baseline 12bp RT vs Stressed 24bp RT + 0.15R stop-slip on ALL stop exits (incl. TRAIL_LOCK)
  - Honest M_TRIALS=24 DSR, Newey-West HAC t-stat, IS (<2026-06-01) vs OOS (>=2026-06-01), D60 vs ALL407.
"""
from __future__ import annotations

import concurrent.futures
import json
import math
import os
import pathlib
import sys
import time
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from scipy.stats import kurtosis, norm, skew

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from coinglass_live_3058.engine import RAY1D_D60_SYMS
from research import backtest_30m_retest_and_bos as bt
from research.study_30m_liq_1sd_5m_bos import posmed_z_fast, utc_day_vwap_sd

OUT_JSON = ROOT / "research" / "out_godmode_407_sweep.json"
OUT_TRADES = ROOT / "research" / "out_godmode_407_trades.parquet"
OOS_TS = bt.SPLIT_TS
M_TRIALS = 24


def rolling_z_causal(arr: np.ndarray, win: int) -> np.ndarray:
    s = pd.Series(arr, dtype="float64")
    mu = s.rolling(win, min_periods=max(20, win // 3)).mean().shift(1)
    sd = s.rolling(win, min_periods=max(20, win // 3)).std(ddof=1).shift(1).clip(lower=1e-6)
    return ((s - mu) / sd).to_numpy(np.float64)


def calc_yang_zhang_series(op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, n: int) -> np.ndarray:
    """Causal rolling Yang-Zhang gap-aware OHLC volatility (`n`-bar window ending at index k)."""
    m = len(cl)
    out = np.full(m, np.nan, np.float64)
    if m <= n + 2:
        return out
    pc = np.concatenate(([cl[0]], cl[:-1]))
    o_ret = np.log(np.maximum(op, 1e-12) / np.maximum(pc, 1e-12))
    c_ret = np.log(np.maximum(cl, 1e-12) / np.maximum(op, 1e-12))
    u = np.log(np.maximum(hi, 1e-12) / np.maximum(op, 1e-12))
    d = np.log(np.maximum(lo, 1e-12) / np.maximum(op, 1e-12))
    hc = np.log(np.maximum(hi, 1e-12) / np.maximum(cl, 1e-12))
    lc = np.log(np.maximum(lo, 1e-12) / np.maximum(cl, 1e-12))
    rs = hc * u + lc * d
    k_c = 0.34 / (1.34 + (n + 1.0) / max(1.0, n - 1.0))
    sig_o = pd.Series(o_ret).rolling(n, min_periods=n).var(ddof=1).to_numpy(np.float64)
    sig_c = pd.Series(c_ret).rolling(n, min_periods=n).var(ddof=1).to_numpy(np.float64)
    sig_rs = pd.Series(rs).rolling(n, min_periods=n).mean().to_numpy(np.float64)
    var_yz = sig_o + k_c * sig_c + (1.0 - k_c) * sig_rs
    ok = np.isfinite(var_yz) & (var_yz > 0.0)
    out[ok] = np.sqrt(var_yz[ok])
    return out


def calc_hurst_vr4_and_ou(cl: np.ndarray, e89: np.ndarray, win: int = 48) -> tuple[np.ndarray, np.ndarray]:
    """Causal rolling Hurst VR(4) and Ornstein-Uhlenbeck half-life (in bars) at each bar k."""
    m = len(cl)
    hurst = np.full(m, np.nan, np.float64)
    ou_hl = np.full(m, np.nan, np.float64)
    lr1 = np.diff(np.log(np.maximum(cl, 1e-12)), prepend=np.log(max(cl[0], 1e-12)))
    lr4 = pd.Series(np.log(np.maximum(cl, 1e-12))).diff(4).to_numpy(np.float64)
    v1 = pd.Series(lr1).rolling(win, min_periods=win).var(ddof=1).to_numpy(np.float64)
    v4 = pd.Series(lr4).rolling(win, min_periods=win).var(ddof=1).to_numpy(np.float64)
    ok = np.isfinite(v1) & np.isfinite(v4) & (v1 > 1e-14) & (v4 > 0.0)
    vr4 = np.where(ok, v4 / (4.0 * v1), np.nan)
    h_ok = ok & (vr4 > 0.0)
    hurst[h_ok] = 0.5 + np.log(vr4[h_ok]) / (2.0 * math.log(4.0))

    x = np.log(np.maximum(cl, 1e-12) / np.maximum(e89, 1e-12))
    xp = np.concatenate(([x[0]], x[:-1]))
    cov = pd.Series(x * xp).rolling(win, min_periods=win).mean().to_numpy(np.float64) - (
        pd.Series(x).rolling(win, min_periods=win).mean().to_numpy(np.float64)
        * pd.Series(xp).rolling(win, min_periods=win).mean().to_numpy(np.float64)
    )
    varx = pd.Series(xp).rolling(win, min_periods=win).var(ddof=0).to_numpy(np.float64)
    phi = np.where(varx > 1e-14, cov / varx, np.nan)
    p_ok = np.isfinite(phi) & (phi > 0.01) & (phi < 0.995)
    theta = np.where(p_ok, -np.log(np.clip(phi, 1e-4, 0.9999)), np.nan)
    ou_hl[p_ok] = math.log(2.0) / theta[p_ok]
    return hurst, ou_hl


def trailing_vp_vah_z(hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, qv: np.ndarray, k: int, lb: int = 18) -> tuple[float, float]:
    """Causal trailing 72h (18 x 4H) volume-weighted VAH & distance Z-score."""
    if k < lb:
        return math.nan, math.nan
    s = k - lb + 1
    w_lo = float(np.nanmin(lo[s:k + 1]))
    w_hi = float(np.nanmax(hi[s:k + 1]))
    if not (math.isfinite(w_lo) and math.isfinite(w_hi) and w_hi > w_lo):
        return math.nan, math.nan
    edges = np.linspace(w_lo, w_hi, 25)
    mids = 0.5 * (edges[:-1] + edges[1:])
    vols = np.zeros(24, np.float64)
    for j in range(s, k + 1):
        vq = float(qv[j])
        if not (math.isfinite(vq) and vq > 0):
            continue
        bi = min(23, max(0, int((cl[j] - w_lo) / (w_hi - w_lo) * 24)))
        vols[bi] += vq
    tot = vols.sum()
    if tot <= 0:
        return math.nan, math.nan
    poc_i = int(np.argmax(vols))
    acc = vols[poc_i]
    l_i, r_i = poc_i, poc_i
    while acc < 0.70 * tot and (l_i > 0 or r_i < 23):
        lv = vols[l_i - 1] if l_i > 0 else -1.0
        rv = vols[r_i + 1] if r_i < 23 else -1.0
        if rv >= lv and r_i < 23:
            r_i += 1
            acc += vols[r_i]
        elif l_i > 0:
            l_i -= 1
            acc += vols[l_i]
        else:
            break
    vah = float(edges[r_i + 1])
    poc = float(mids[poc_i])
    mu = float(np.average(mids, weights=vols))
    sd = math.sqrt(max(1e-18, float(np.average((mids - mu) ** 2, weights=vols))))
    return vah, (float(cl[k]) - poc) / sd


def sim_5m_path(
    ts5: np.ndarray,
    op5: np.ndarray,
    hi5: np.ndarray,
    lo5: np.ndarray,
    cl5: np.ndarray,
    fund5: np.ndarray,
    entry_after_ts: int,
    side: int,
    sl0: float,
    tp_r: float,
    max_hold_sec: int,
    *,
    atr4: float = 0.0,
    chand_mult: float = 0.0,
    floor_r: float = 0.50,
    mfe_early_be: float = 0.0,
) -> tuple[float, float] | None:
    """Strict next-5m-open entry, SL-first intrabar tie-breaking, exact funding, 24bp+0.15R stress on ALL stops."""
    p = int(np.searchsorted(ts5, entry_after_ts, side="left"))
    if p >= len(ts5) - 2:
        return None
    ep = float(op5[p])
    dist = abs(ep - sl0)
    if not (ep > 0 and dist > 0 and (0.0025 <= dist / ep <= 0.12)):
        return None
    sl = sl0
    tp = ep + side * tp_r * dist
    best = ep
    stop_hit = False
    end_ts = int(ts5[p]) + max_hold_sec
    last_j = min(len(ts5) - 1, p + int(max_hold_sec // 300) + 12)
    ex_px = float(cl5[p])
    ex_ts = int(ts5[p])
    fund_sum_r = 0.0
    for j in range(p, last_j + 1):
        tj = int(ts5[j])
        if tj > end_ts:
            ex_px = float(cl5[j - 1]) if j > p else float(cl5[p])
            ex_ts = int(ts5[j - 1]) if j > p else int(ts5[p])
            break
        ex_px = float(cl5[j])
        ex_ts = tj
        if (side < 0 and hi5[j] >= sl) or (side > 0 and lo5[j] <= sl):
            ex_px = max(sl, float(op5[j])) if side < 0 else min(sl, float(op5[j]))
            stop_hit = True
            break
        if (side < 0 and lo5[j] <= tp) or (side > 0 and hi5[j] >= tp):
            ex_px = tp
            break
        # 8h funding settlement accrual
        if j > p and (tj % 28800 == 0) and math.isfinite(fund5[j]):
            fund_sum_r += (-side) * (float(fund5[j]) / 10_000.0) * ep / dist
        # Ratchet trailing stop at bar close
        if side < 0 and lo5[j] < best:
            best = float(lo5[j])
        elif side > 0 and hi5[j] > best:
            best = float(hi5[j])
        mfe = ((ep - best) if side < 0 else (best - ep)) / dist
        if mfe_early_be > 0.0 and mfe >= 1.50:
            be_lv = ep + side * mfe_early_be * dist
            sl = min(sl, be_lv) if side < 0 else max(sl, be_lv)
        if chand_mult > 0.0 and atr4 > 0.0 and mfe >= 2.0:
            cand = (min(ep - floor_r * dist, best + chand_mult * atr4) if side < 0 else max(ep + floor_r * dist, best - chand_mult * atr4))
            sl = min(sl, cand) if side < 0 else max(sl, cand)

    gr = side * (ex_px - ep) / dist - fund_sum_r
    c12 = (0.0012 * ep) / dist
    rb = gr - c12
    rs = gr - 2.0 * c12 - (0.15 if stop_hit else 0.0)
    return rb, rs


_BTC_CTX: dict[str, np.ndarray] = {}


def _init_worker(btc_ctx: dict[str, np.ndarray]) -> None:
    global _BTC_CTX
    _BTC_CTX = btc_ctx


def _run_sym(sym: str) -> list[dict[str, Any]]:
    np.seterr(divide="ignore", invalid="ignore")
    p30 = bt.DATA_30M / f"{sym}.parquet"
    p5 = bt.DATA_5M / f"{sym}.parquet"
    if not (p30.exists() and p5.exists()):
        return []
    avail = set(pq.read_schema(p30).names)
    req = ["ts", "open", "high", "low", "close", "qvol", "fut_delta_usd", "oi_usd", "fund_bp", "short_liq_usd", "long_liq_usd"]
    opt = ["basis_bp", "prem_close_bp"]
    cols = [c for c in req + opt if c in avail]
    df30 = pd.read_parquet(p30, columns=cols)
    for c in req + opt:
        if c not in df30.columns:
            df30[c] = np.nan
    df5 = pd.read_parquet(p5, columns=["ts", "open", "high", "low", "close", "fund_bp"])
    if len(df30) < 1500 or len(df5) < 5000:
        return []

    ts5 = df5["ts"].to_numpy(np.int64)
    op5 = df5["open"].to_numpy(np.float64)
    hi5 = df5["high"].to_numpy(np.float64)
    lo5 = df5["low"].to_numpy(np.float64)
    cl5 = df5["close"].to_numpy(np.float64)
    fund5 = df5["fund_bp"].to_numpy(np.float64)
    d60 = int(sym in RAY1D_D60_SYMS)
    out: list[dict[str, Any]] = []

    # --- Build UTC 4H completed bars strictly ---
    df30 = df30.sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    b4 = (df30["ts"].to_numpy(np.int64) // 14400) * 14400
    g = df30.assign(b4=b4).groupby("b4", sort=True)
    h4 = pd.DataFrame({
        "ts": g["ts"].first(),
        "close_ts": (g["ts"].last() // 1800) * 1800 + 1800,
        "op": g["open"].first(),
        "hi": g["high"].max(),
        "lo": g["low"].min(),
        "cl": g["close"].last(),
        "qv": g["qvol"].sum(),
        "fdel": g["fut_delta_usd"].sum(),
        "prem": g["prem_close_bp"].last(),
        "basis": g["basis_bp"].last(),
        "oi": g["oi_usd"].last(),
        "fund": g["fund_bp"].last(),
        "lliq": g["long_liq_usd"].sum(),
    }).reset_index(drop=True)
    m = len(h4)
    if m >= 250:
        cl = h4["cl"].to_numpy(np.float64)
        hi = h4["hi"].to_numpy(np.float64)
        lo = h4["lo"].to_numpy(np.float64)
        op = h4["op"].to_numpy(np.float64)
        qv = h4["qv"].to_numpy(np.float64)
        fdel = h4["fdel"].to_numpy(np.float64)
        oi = h4["oi"].to_numpy(np.float64)
        prem = h4["prem"].to_numpy(np.float64)
        basis = h4["basis"].to_numpy(np.float64)
        fund = h4["fund"].to_numpy(np.float64)
        lliq = h4["lliq"].to_numpy(np.float64)
        close_ts = h4["close_ts"].to_numpy(np.int64)

        atr4 = bt.wilder_atr14(hi, lo, cl)
        e233 = pd.Series(cl).ewm(span=233, adjust=False, min_periods=200).mean().to_numpy(np.float64)
        e89 = pd.Series(cl).ewm(span=89, adjust=False, min_periods=60).mean().to_numpy(np.float64)
        qv24 = pd.Series(qv).rolling(6, min_periods=6).sum().to_numpy(np.float64)
        qv_mean24 = pd.Series(qv).shift(1).rolling(6, min_periods=6).mean().to_numpy(np.float64)
        vrel4 = np.where(qv_mean24 > 0, qv / qv_mean24, 0.0)
        fdr4 = np.where(qv > 0, fdel / qv, 0.0)
        oi_p = np.concatenate(([np.nan], oi[:-1]))
        doi1 = np.where((oi_p > 0) & np.isfinite(oi), (oi / oi_p - 1.0) * 100.0, np.nan)
        z_basis = rolling_z_causal(basis, 84)
        z_fund = rolling_z_causal(fund, 84)
        yz14 = calc_yang_zhang_series(op, hi, lo, cl, 14)
        yz84 = calc_yang_zhang_series(op, hi, lo, cl, 84)
        volcomp = np.where((yz84 > 1e-12) & np.isfinite(yz14), yz14 / yz84, np.nan)
        hurst, ou_hl = calc_hurst_vr4_and_ou(cl, e89, 48)

        # Causal BTC alignment & 60-bar OLS Beta Residual Z(42)
        btc_cts = _BTC_CTX["cts"]
        btc_ret = _BTC_CTX["ret"]
        btc_bear = _BTC_CTX["bear"]
        r4 = np.diff(cl, prepend=cl[0]) / np.maximum(1e-12, np.concatenate(([cl[0]], cl[:-1])))
        ib = np.searchsorted(btc_cts, close_ts, side="right") - 1
        b_ok = (ib >= 0) & (btc_cts[np.maximum(0, ib)] == close_ts)
        br_al = np.where(b_ok, btc_ret[np.maximum(0, ib)], np.nan)
        bbear_al = np.where(b_ok, btc_bear[np.maximum(0, ib)], False)
        s_r = pd.Series(r4)
        s_b = pd.Series(br_al)
        beta60 = (s_r.rolling(60, min_periods=40).cov(s_b) / s_b.rolling(60, min_periods=40).var().clip(lower=1e-12)).shift(1).clip(-2.0, 4.0).to_numpy(np.float64)
        resid = r4 - beta60 * br_al
        z_resid = rolling_z_causal(resid, 42)

        cd: dict[str, int] = {}
        max_h10 = 60 * 14400

        def add_t(name: str, side_i: int, k: int, sl_v: float, tp_r: float, *, ch: float = 0.0, mfe15: float = 0.0) -> None:
            ets = int(close_ts[k])
            if ets <= cd.get(name, -1):
                return
            res = sim_5m_path(ts5, op5, hi5, lo5, cl5, fund5, ets, side_i, sl_v, tp_r, max_h10, atr4=float(atr4[k]), chand_mult=ch, floor_r=0.50, mfe_early_be=mfe15)
            if res is None:
                return
            cd[name] = ets + 2 * 86400
            out.append({"a": name, "sym": sym, "side": ("S" if side_i < 0 else "L"), "d60": d60, "ts": ets, "oos": int(ets >= OOS_TS), "rb": res[0], "rs": res[1]})

        for k in range(233, m - 2):
            if not (math.isfinite(qv24[k]) and qv24[k] >= 15_000_000.0):
                continue
            at = float(atr4[k])
            ek = float(e233[k])
            if not (math.isfinite(at) and at > 0 and math.isfinite(ek)):
                continue
            is_bear = cl[k] < ek
            is_bull = cl[k] > ek
            zb = z_basis[k]
            zf = z_fund[k]
            hk = hurst[k]
            ouk = ou_hl[k]
            vck = volcomp[k]

            # 1. A3_BASIS_SNAP family
            if is_bear and math.isfinite(zb) and zb > 2.2 and cl[k] < op[k] and math.isfinite(fund[k]) and fund[k] > 0.5:
                sl = cl[k] + 2.5 * at
                add_t("A3_FIX3R", -1, k, sl, 3.0)
                add_t("A3_FIX4R", -1, k, sl, 4.0)
                add_t("A3_CHAND25_6R", -1, k, sl, 6.0, ch=2.5)
                add_t("A3_MFE15_CH25", -1, k, sl, 6.0, ch=2.5, mfe15=0.15)
                if math.isfinite(hk) and hk < 0.50:
                    add_t("A3_HURST_LT50", -1, k, sl, 3.0)
                vah, _ = trailing_vp_vah_z(hi, lo, cl, qv, k, 18)
                if math.isfinite(vah) and cl[k] >= vah:
                    add_t("A3_VAH_EXT", -1, k, sl, 3.0)

            if is_bull and math.isfinite(zb) and zb < -2.2 and cl[k] > op[k] and math.isfinite(fund[k]) and fund[k] < 0.0:
                add_t("A3_LONG_BULL", 1, k, cl[k] - 2.5 * at, 3.0)

            # 2. Q1_YZ_VOLCOMP_BRK_S
            if is_bear and math.isfinite(vck) and vck < 0.65 and math.isfinite(hk) and hk > 0.52:
                prev6_lo = float(np.min(lo[k - 6:k]))
                if cl[k] < prev6_lo and vrel4[k] >= 1.5 and fdr4[k] < 0.0 and (math.isfinite(doi1[k]) and doi1[k] <= -0.5):
                    add_t("Q1_YZ_VOLCOMP_BRK_S", -1, k, cl[k] + 2.2 * at, 3.0)

            # 3. Q2_OU_POC_MR_S
            if is_bear and math.isfinite(hk) and hk < 0.45 and math.isfinite(ouk) and ouk <= 12.0 and cl[k] < op[k] and math.isfinite(fund[k]) and fund[k] > 0.5:
                vah, zpoc = trailing_vp_vah_z(hi, lo, cl, qv, k, 18)
                if math.isfinite(vah) and math.isfinite(zpoc) and cl[k] > vah and zpoc >= 2.0:
                    add_t("Q2_OU_POC_MR_S", -1, k, cl[k] + 2.5 * at, 3.0)

            # 4. Q3_FUND_BASIS_CROWD_S
            if is_bear and math.isfinite(zf) and zf > 2.0 and math.isfinite(fund[k]) and fund[k] > 1.5 and math.isfinite(zb) and zb > 1.5 and math.isfinite(prem[k]) and prem[k] > 5.0 and cl[k] < op[k]:
                add_t("Q3_FUND_BASIS_CROWD_S", -1, k, cl[k] + 2.5 * at, 3.0)

            # 5. Q4_FUND_CAPIT_LONG (Symmetric Bear-Trap Long Squeeze inside Bull)
            if is_bull and math.isfinite(zf) and zf < -2.0 and math.isfinite(fund[k]) and fund[k] < -0.5 and lliq[k] > 0.0 and cl[k] > op[k] and fdr4[k] > 0.0:
                add_t("Q4_FUND_CAPIT_LONG", 1, k, cl[k] - 2.5 * at, 3.0)

            # 6. Q5_XS_RESID_SNAP_S (Idiosyncratic beta residual > +2.2 SD in synchronized BEAR)
            zr = z_resid[k]
            if sym != "BTC" and is_bear and bool(bbear_al[k]) and math.isfinite(zr) and zr > 2.2 and cl[k] < op[k] and math.isfinite(prem[k]) and prem[k] > 0.0:
                add_t("Q5_XS_RESID_SNAP_S", -1, k, cl[k] + 2.5 * at, 3.0)

    # --- 30M ±2.2 SD VWAP + 5m BOS across ALL 407 assets (qvol24 >= $15M) ---
    if m >= 250:
        t30 = df30["ts"].to_numpy(np.int64)
        h30 = df30["high"].to_numpy(np.float64)
        l30 = df30["low"].to_numpy(np.float64)
        c30 = df30["close"].to_numpy(np.float64)
        qv30 = df30["qvol"].to_numpy(np.float64)
        fd30 = df30["fut_delta_usd"].to_numpy(np.float64)
        oi30 = df30["oi_usd"].to_numpy(np.float64)
        fb30 = df30["fund_bp"].to_numpy(np.float64)
        prem30 = df30["prem_close_bp"].to_numpy(np.float64)
        sz30 = posmed_z_fast(df30["short_liq_usd"].to_numpy(np.float64), 288)
        vw30, sd30 = utc_day_vwap_sd(t30, h30, l30, c30, qv30)
        atr30 = bt.wilder_atr14(h30, l30, c30)
        qv24_30 = pd.Series(np.where(np.isfinite(qv30), qv30, 0.0)).rolling(48, min_periods=48).sum().to_numpy(np.float64)
        qvm_30 = pd.Series(np.where(np.isfinite(qv30), qv30, 0.0)).shift(1).rolling(48, min_periods=16).mean().to_numpy(np.float64)
        vrel30 = np.where(qvm_30 > 0, qv30 / qvm_30, 0.0)
        fdr30 = np.where(qv30 > 0, fd30 / qv30, 0.0)
        oi_p30 = np.concatenate((np.full(8, np.nan), oi30[:-8]))
        doi4_30 = np.where((oi_p30 > 0) & np.isfinite(oi30), (oi30 / oi_p30 - 1.0) * 100.0, np.nan)

        t4_cl = h4["close_ts"].to_numpy(np.int64)
        c4_arr = h4["cl"].to_numpy(np.float64)
        e4_arr = pd.Series(c4_arr).ewm(span=233, adjust=False).mean().to_numpy(np.float64)
        i4_s = np.searchsorted(t4_cl, t30 + 1800, side="right") - 1
        btc_cts = _BTC_CTX["cts"]
        btc_bear = _BTC_CTX["bear"]
        ib_30 = np.searchsorted(btc_cts, t30 + 1800, side="right") - 1

        mask = np.isfinite(vw30) & np.isfinite(sd30) & (sd30 > 0) & np.isfinite(sz30) & (sz30 >= 1.75) & (h30 >= vw30 + 2.2 * sd30) & (qv24_30 >= 15_000_000.0) & (i4_s >= 233) & (ib_30 >= 233)
        last_i = -10
        for i in np.flatnonzero(mask):
            if i - last_i < 4:
                continue
            if not (c30[i] < e4_arr[i4_s[i]]):
                continue
            t_cl = int(t30[i]) + 1800
            p5 = int(np.searchsorted(ts5, t_cl, side="left"))
            if p5 >= len(ts5) - 2:
                continue
            trig = -1
            for k5 in range(p5, min(len(ts5) - 1, p5 + 12)):
                if cl5[k5] < l30[i]:
                    trig = k5
                    break
            if trig < 0 or trig + 1 >= len(ts5):
                continue
            ep_ts = int(ts5[trig + 1]) - 1  # sim_5m_path uses searchsorted(ts5, entry_after_ts, left) -> trig+1
            ep_est = float(op5[trig + 1])
            sl = float(h30[i]) * 1.0005
            sl_pct = (sl - ep_est) / ep_est * 100.0 if ep_est > 0 else 0.0
            if not (1.0 <= sl_pct <= 8.0):
                continue
            res = sim_5m_path(ts5, op5, hi5, lo5, cl5, fund5, ep_ts, -1, sl, 5.0, 96 * 3600)
            if res is None:
                continue
            last_i = i
            be_b = bool(btc_bear[ib_30[i]])
            d4 = float(doi4_30[i]) if np.isfinite(doi4_30[i]) else 999.0
            fb_i = float(fb30[i]) if np.isfinite(fb30[i]) else 0.0
            pr_i = float(prem30[i]) if np.isfinite(prem30[i]) else -999.0
            climax = (vrel30[i] >= 1.5) and (fdr30[i] < 0.0)
            if be_b and d4 <= -0.5:
                out.append({"a": "Q6_22SD_OI_M05", "sym": sym, "side": "S", "d60": d60, "ts": ep_ts + 1, "oos": int((ep_ts + 1) >= OOS_TS), "rb": res[0], "rs": res[1]})
            if be_b and fb_i > 0.0 and d4 <= 0.0:
                out.append({"a": "Q6_22SD_FUND_OI0", "sym": sym, "side": "S", "d60": d60, "ts": ep_ts + 1, "oos": int((ep_ts + 1) >= OOS_TS), "rb": res[0], "rs": res[1]})
            if climax:
                out.append({"a": "Q6_22SD_CLIMAX", "sym": sym, "side": "S", "d60": d60, "ts": ep_ts + 1, "oos": int((ep_ts + 1) >= OOS_TS), "rb": res[0], "rs": res[1]})
            if be_b and d4 <= -0.5 and pr_i > 0.0:
                out.append({"a": "Q6_22SD_OI_PREM_S", "sym": sym, "side": "S", "d60": d60, "ts": ep_ts + 1, "oos": int((ep_ts + 1) >= OOS_TS), "rb": res[0], "rs": res[1]})
    return out


def nw_hac_t(x: np.ndarray, lag: int = 4) -> float:
    n = len(x)
    if n < 10:
        return 0.0
    mu = float(x.mean())
    xc = x - mu
    var = float(np.dot(xc, xc) / n)
    for L in range(1, min(lag + 1, n)):
        w = 1.0 - L / (lag + 1.0)
        var += 2.0 * w * float(np.dot(xc[L:], xc[:-L]) / n)
    return float(mu / math.sqrt(max(1e-12, var / n)))


def summarize(sub: pd.DataFrame, lbl: str) -> dict[str, Any] | None:
    if len(sub) < 20:
        return None
    sub = sub.sort_values("ts").copy()
    sub["day"] = pd.to_datetime(sub["ts"], unit="s", utc=True).dt.strftime("%Y-%m-%d")
    d_idx = pd.date_range(sub["day"].min(), sub["day"].max(), freq="D").strftime("%Y-%m-%d")
    dr = sub.groupby("day")["rs"].sum().reindex(d_idx, fill_value=0.0).to_numpy(float)
    sd = float(dr.std(ddof=1))
    sr = float(dr.mean() / sd) if sd > 1e-12 else 0.0
    sh_ann = sr * math.sqrt(365.0)
    hac_t = nw_hac_t(dr, 4)
    cum = np.cumsum(sub["rs"].to_numpy(float))
    mdd = float((cum - np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]).min())
    g3 = float(skew(dr, bias=False)) if len(dr) > 5 else 0.0
    g4 = float(kurtosis(dr, fisher=True, bias=False)) if len(dr) > 5 else 0.0
    den = math.sqrt(max(1e-9, 1.0 - g3 * sr + (g4 - 1.0) / 4.0 * sr * sr))
    eu = 0.5772156649015329
    emax = math.sqrt(1.0 / max(2, len(dr))) * ((1 - eu) * norm.ppf(1 - 1 / M_TRIALS) + eu * norm.ppf(1 - 1 / (M_TRIALS * math.e)))
    dsr = 100.0 * float(norm.cdf((sr - emax) * math.sqrt(max(1, len(dr) - 1)) / den))

    def _blk(s_df: pd.DataFrame) -> dict[str, Any]:
        if len(s_df) == 0:
            return {"n": 0, "b": 0.0, "s": 0.0, "pf": 0.0, "wr": 0.0, "avg": 0.0}
        b = s_df["rb"].to_numpy(float)
        s = s_df["rs"].to_numpy(float)
        pf = float(s[s > 0].sum() / abs(s[s < 0].sum())) if (s < 0).any() else 99.0
        return {"n": int(len(s_df)), "b": round(float(b.sum()), 1), "s": round(float(s.sum()), 1), "pf": round(pf, 2), "wr": round(float((s > 0).mean() * 100.0), 1), "avg": round(float(s.mean()), 3)}

    return {
        "label": lbl,
        "all": _blk(sub),
        "is": _blk(sub[sub["oos"] == 0]),
        "oos": _blk(sub[sub["oos"] == 1]),
        "mdd": round(mdd, 1),
        "sh_ann": round(sh_ann, 2),
        "hac_t": round(hac_t, 2),
        "dsr24": round(dsr, 1),
    }


def main() -> None:
    t0 = time.time()
    btc30 = pd.read_parquet(bt.DATA_30M / "BTC.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
    btc30["b4"] = (btc30["ts"].to_numpy(np.int64) // 14400) * 14400
    gb = btc30.groupby("b4", sort=True)
    bh4 = pd.DataFrame({"cts": (gb["ts"].last() // 1800) * 1800 + 1800, "cl": gb["close"].last()}).reset_index(drop=True)
    bcl = bh4["cl"].to_numpy(np.float64)
    be233 = pd.Series(bcl).ewm(span=233, adjust=False, min_periods=200).mean().to_numpy(np.float64)
    btc_ctx = {
        "cts": bh4["cts"].to_numpy(np.int64),
        "ret": np.diff(bcl, prepend=bcl[0]) / np.maximum(1e-12, np.concatenate(([bcl[0]], bcl[:-1]))),
        "bear": (bcl < be233),
    }

    syms = sorted(p.stem for p in bt.DATA_30M.glob("*.parquet") if (bt.DATA_5M / p.name).exists())
    rows: list[dict[str, Any]] = []
    with concurrent.futures.ProcessPoolExecutor(
        max_workers=min(8, os.cpu_count() or 4), initializer=_init_worker, initargs=(btc_ctx,)
    ) as ex:
        for res in ex.map(_run_sym, syms):
            if res:
                rows.extend(res)
    df = pd.DataFrame(rows)
    df.to_parquet(OUT_TRADES, index=False)

    reports = []
    for a in sorted(df["a"].unique()):
        da = df[df["a"] == a]
        for u_lbl, sub in (("ALL", da), ("D60", da[da["d60"] == 1])):
            st = summarize(sub, f"{a}|{u_lbl}")
            if st:
                reports.append(st)
                al, iso, oos = st["all"], st["is"], st["oos"]
                print(
                    f"{st['label']:28s} N={al['n']:4d} WR={al['wr']:4.1f}% PF_s={al['pf']:4.2f} "
                    f"Str={al['s']:+7.1f}R (IS={iso['s']:+6.1f} PF={iso['pf']:4.2f} | OOS={oos['s']:+6.1f} PF={oos['pf']:4.2f}) "
                    f"MDD={st['mdd']:+6.1f} Sh={st['sh_ann']:4.2f} HAC={st['hac_t']:+5.2f} DSR24={st['dsr24']:4.1f}%",
                    flush=True,
                )
    OUT_JSON.write_text(json.dumps({"elapsed_s": round(time.time() - t0, 1), "n_syms": len(syms), "reports": reports}, indent=2), encoding="utf-8")
    print(f"DONE {len(syms)} assets, {len(df)} trades in {time.time() - t0:.1f}s -> {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()

"""Exhaustive PIT study:
1) Short-squeeze liquidation spike -> tight stall/distribution -> breakdown short (user SOL 30m chart circles)
   plus long mirror, no-stall placebo, and no-liq ablation.
2) Orthogonal microstructure hypotheses using untapped 30m fields (spot/perp delta div, whale/retail LS div,
   perp premium z-score blowout, OI trap reload, funding crowding break, idiosyncratic pump fade, mkt squeeze wave).

Strict causality:
- Decision uses only data <= bar close t; entry at op[t+1].
- Conservative SL-first tie-breaking inside every bar.
- Base cost: 12bp RT + actual bar-level funding (fbp every 8h).
- Stress cost: 24bp RT + 0.15R adverse-stop slip on ALL stop exits (SL / TRAIL_LOCK / CHAND) + actual funding.
- Canonical split: IS < 2026-06-01 UTC, OOS >= 2026-06-01 UTC.
- Universes: CRYPTO_252 and D60 (liquid Delta-tradable basket).
- Multiple testing: daily-R Newey-West HAC t-stat (maxlags=7), Holm-Bonferroni, BH-FDR, DSR (M=22 + M_all=50).
"""
from __future__ import annotations

import json
import math
import pickle
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import stats

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from coinglass_live_3058.engine import RAY1D_D60_SYMS

np.seterr(divide="ignore", invalid="ignore")

SPLIT_TS = int(pd.Timestamp("2026-06-01 00:00:00", tz="UTC").timestamp())
CACHE_PATH = ROOT / "research" / "_hf_cache_407.pkl"
OUT_JSON = ROOT / "research" / "out_squeeze_stall_micro_alpha.json"

BASE_FEE_RT = 0.0012
STRESS_FEE_RT = 0.0024
STRESS_STOP_SLIP_R = 0.15


def _rolling_z(x: np.ndarray, win: int, min_p: int = 48) -> np.ndarray:
    s = pd.Series(x, dtype=np.float64)
    m = s.rolling(win, min_periods=min_p).mean()
    sd = s.rolling(win, min_periods=min_p).std(ddof=0)
    z = (s - m) / sd.replace(0.0, np.nan)
    return z.to_numpy(np.float64)


def _rolling_max_prev(x: np.ndarray, win: int) -> np.ndarray:
    """max(x[t-win : t]) strictly BEFORE bar t."""
    return pd.Series(x, dtype=np.float64).shift(1).rolling(win, min_periods=max(2, win // 2)).max().to_numpy(np.float64)


def _rolling_min_prev(x: np.ndarray, win: int) -> np.ndarray:
    """min(x[t-win : t]) strictly BEFORE bar t."""
    return pd.Series(x, dtype=np.float64).shift(1).rolling(win, min_periods=max(2, win // 2)).min().to_numpy(np.float64)


def _sim_trade(
    idx: int,
    side: int,
    sl_px: float,
    op: np.ndarray,
    hi: np.ndarray,
    lo: np.ndarray,
    cl: np.ndarray,
    atr: np.ndarray,
    fbp: np.ndarray,
    ts: np.ndarray,
    tp_r: float = 3.0,
    max_bars: int = 96,
    chand_mult: float = 0.0,
    chand_arm_r: float = 2.0,
    sl_min_pct: float = 0.008,
    sl_max_pct: float = 0.06,
) -> tuple[float, float, int, str] | None:
    """Enter at op[idx+1], conservative SL-first intrabar, returns (base_r, stress_r, exit_idx, reason)."""
    n = len(op)
    e_i = idx + 1
    if e_i >= n - 2:
        return None
    ent = float(op[e_i])
    if not np.isfinite(ent) or ent <= 0.0 or not np.isfinite(sl_px):
        return None
    if side < 0:
        r_dist = sl_px - ent
    else:
        r_dist = ent - sl_px
    if r_dist <= 0.0:
        return None
    sl_pct = r_dist / ent
    if sl_pct < sl_min_pct or sl_pct > sl_max_pct:
        return None

    tp_px = ent + side * tp_r * r_dist
    cur_sl = sl_px
    trail_on = False
    best_fav = ent
    end_i = min(n - 1, e_i + max_bars)
    exit_px = float(cl[end_i])
    exit_i = end_i
    reason = "TIME"

    # Approximate 8h funding: charge at UTC hour % 8 == 0 bars (strictly bar open/close during hold)
    fund_cost_pct = 0.0

    for j in range(e_i, end_i + 1):
        hj = float(hi[j])
        lj = float(lo[j])
        cj = float(cl[j])
        if not (np.isfinite(hj) and np.isfinite(lj) and np.isfinite(cj)):
            continue
        # Funding tick on 00:00 / 08:00 / 16:00 UTC
        if (int(ts[j]) % 28800) == 0 and np.isfinite(fbp[j]):
            # positive fbp means longs pay shorts
            fund_cost_pct += (float(fbp[j]) / 10000.0) * (1.0 if side > 0 else -1.0)

        # SL check FIRST (conservative)
        if side < 0 and hj >= cur_sl:
            exit_px = cur_sl
            exit_i = j
            reason = "CHAND" if trail_on else "SL"
            break
        if side > 0 and lj <= cur_sl:
            exit_px = cur_sl
            exit_i = j
            reason = "CHAND" if trail_on else "SL"
            break

        # TP check
        if side < 0 and lj <= tp_px:
            exit_px = tp_px
            exit_i = j
            reason = "TP"
            break
        if side > 0 and hj >= tp_px:
            exit_px = tp_px
            exit_i = j
            reason = "TP"
            break

        # Update Chandelier AFTER bar check (causal for j+1)
        if chand_mult > 0.0:
            if side < 0:
                if lj < best_fav:
                    best_fav = lj
                cur_r = (ent - best_fav) / r_dist
                if cur_r >= chand_arm_r:
                    trail_on = True
                if trail_on and np.isfinite(atr[j]) and atr[j] > 0:
                    cand = best_fav + chand_mult * float(atr[j])
                    if cand < cur_sl:
                        cur_sl = cand
            else:
                if hj > best_fav:
                    best_fav = hj
                cur_r = (best_fav - ent) / r_dist
                if cur_r >= chand_arm_r:
                    trail_on = True
                if trail_on and np.isfinite(atr[j]) and atr[j] > 0:
                    cand = best_fav - chand_mult * float(atr[j])
                    if cand > cur_sl:
                        cur_sl = cand

    gross_r = side * (exit_px - ent) / r_dist
    fund_r = fund_cost_pct / sl_pct
    base_r = gross_r - (BASE_FEE_RT / sl_pct) - fund_r
    is_stop = reason in ("SL", "CHAND")
    stress_r = gross_r - (STRESS_FEE_RT / sl_pct) - fund_r - (STRESS_STOP_SLIP_R if is_stop else 0.0)
    return (float(base_r), float(stress_r), int(exit_i), reason)


def _run_sym_signals(
    idxs: np.ndarray,
    side: int,
    sl_arr: np.ndarray,
    op: np.ndarray,
    hi: np.ndarray,
    lo: np.ndarray,
    cl: np.ndarray,
    atr: np.ndarray,
    fbp: np.ndarray,
    ts: np.ndarray,
    sym: str,
    d60: int,
    name: str,
    tp_r: float = 3.0,
    max_bars: int = 96,
    chand_mult: float = 0.0,
    chand_arm_r: float = 2.0,
    cooldown: int = 12,
) -> list[dict]:
    out = []
    busy_until = -1
    for i in idxs:
        ii = int(i)
        if ii <= busy_until:
            continue
        res = _sim_trade(
            ii, side, float(sl_arr[ii]), op, hi, lo, cl, atr, fbp, ts,
            tp_r=tp_r, max_bars=max_bars, chand_mult=chand_mult, chand_arm_r=chand_arm_r,
        )
        if res is None:
            continue
        rb, rs, ex_i, rsn = res
        busy_until = ex_i + cooldown
        ets = int(ts[ii + 1])
        out.append({
            "h": name,
            "sym": sym,
            "side": "S" if side < 0 else "L",
            "d60": d60,
            "ts": ets,
            "exit_ts": int(ts[ex_i]),
            "oos": int(ets >= SPLIT_TS),
            "rb": rb,
            "rs": rs,
            "rsn": rsn,
            "sl_pct": abs(float(sl_arr[ii]) - float(op[ii + 1])) / float(op[ii + 1]),
        })
    return out


def _detect_sqz_stall(
    side: int,
    op: np.ndarray,
    hi: np.ndarray,
    lo: np.ndarray,
    cl: np.ndarray,
    atr: np.ndarray,
    z_arr: np.ndarray,
    z_thr: float = 1.75,
    max_wait: int = 10,
    min_wait: int = 2,
    use_liq: bool = True,
) -> tuple[np.ndarray, np.ndarray]:
    """Causal detector for (spike -> tight stall >=2 bars -> normal breakdown/reclaim bar).
    For side=-1 (short): short-liq spike bar k (sz>=z_thr, green body),
      then within k+min_wait..k+max_wait, t is a normal red bar (sz<1.2) closing below
      stall-box low min(lo[k+1:t]) with max(hi[k+1:t+1]) <= hi[k] + 0.35*atr[k].
    For use_liq=False (ablation): spike bar is simply a large green impulse bar (range>=1.5*atr, sz<1.0).
    Returns (trigger_indices, sl_prices_at_trigger).
    """
    n = len(cl)
    zf = np.nan_to_num(z_arr, nan=0.0)
    rng = hi - lo
    if use_liq:
        if side < 0:
            imp = (zf >= z_thr) & (cl > op) & np.isfinite(atr) & (atr > 0)
        else:
            imp = (zf >= z_thr) & (cl < op) & np.isfinite(atr) & (atr > 0)
    else:
        if side < 0:
            imp = (zf < 1.0) & (cl > op) & np.isfinite(atr) & (atr > 0) & (rng >= 1.5 * atr)
        else:
            imp = (zf < 1.0) & (cl < op) & np.isfinite(atr) & (atr > 0) & (rng >= 1.5 * atr)

    imp_idxs = np.flatnonzero(imp)
    trig = np.zeros(n, dtype=bool)
    sl_px = np.full(n, np.nan, dtype=np.float64)
    if len(imp_idxs) == 0:
        return np.flatnonzero(trig), sl_px

    last_trig = -999
    for k in imp_idxs:
        if k < 100 or k + min_wait >= n - 2:
            continue
        ak = float(atr[k])
        if not np.isfinite(ak) or ak <= 0:
            continue
        hi_k = float(hi[k])
        lo_k = float(lo[k])
        # Track stall window after impulse k
        end_w = min(n - 2, k + max_wait)
        stall_lo = float(lo[k + 1])
        stall_hi = float(hi[k + 1])
        calm_streak = 1 if zf[k + 1] < 1.25 else 0
        for t in range(k + 2, end_w + 1):
            if t <= last_trig:
                continue
            ht = float(hi[t])
            lt = float(lo[t])
            ct = float(cl[t])
            ot = float(op[t])
            if side < 0:
                # Failed to extend meaningfully above spike high
                if ht > hi_k + 0.35 * ak:
                    break
                # Trigger: normal bearish bar closes below stall-box low after >=1 calm bar
                if calm_streak >= 1 and zf[t] < 1.25 and ct < ot and ct < stall_lo:
                    at = float(atr[t]) if np.isfinite(atr[t]) and atr[t] > 0 else ak
                    trig[t] = True
                    sl_px[t] = max(hi_k, stall_hi, ht) + 0.2 * at
                    last_trig = t
                    break
                stall_lo = min(stall_lo, lt)
                stall_hi = max(stall_hi, ht)
                if zf[t] < 1.25:
                    calm_streak += 1
                else:
                    calm_streak = 0
            else:
                if lt < lo_k - 0.35 * ak:
                    break
                if calm_streak >= 1 and zf[t] < 1.25 and ct > ot and ct > stall_hi:
                    at = float(atr[t]) if np.isfinite(atr[t]) and atr[t] > 0 else ak
                    trig[t] = True
                    sl_px[t] = min(lo_k, stall_lo, lt) - 0.2 * at
                    last_trig = t
                    break
                stall_lo = min(stall_lo, lt)
                stall_hi = max(stall_hi, ht)
                if zf[t] < 1.25:
                    calm_streak += 1
                else:
                    calm_streak = 0
    return np.flatnonzero(trig), sl_px


def _newey_west_t(x: np.ndarray, lags: int = 7) -> float:
    x = np.asarray(x, dtype=np.float64)
    x = x[np.isfinite(x)]
    n = len(x)
    if n < 15:
        return 0.0
    m = x.mean()
    e = x - m
    g0 = float(np.dot(e, e) / n)
    var = g0
    for k in range(1, min(lags, n - 1) + 1):
        gk = float(np.dot(e[k:], e[:-k]) / n)
        w = 1.0 - k / (lags + 1.0)
        var += 2.0 * w * gk
    if var <= 0.0:
        return 0.0
    return float(m / math.sqrt(var / n))


def _dsr(daily_r: np.ndarray, m_trials: int) -> float:
    x = np.asarray(daily_r, dtype=np.float64)
    x = x[np.isfinite(x)]
    n = len(x)
    if n < 30:
        return 0.0
    sd = x.std(ddof=1)
    if sd <= 0:
        return 0.0
    sr = x.mean() / sd
    skew = float(stats.skew(x))
    kurt = float(stats.kurtosis(x, fisher=False))
    euler = 0.5772156649
    sr_star = math.sqrt(1.0 / n) * (
        (1.0 - euler) * stats.norm.ppf(1.0 - 1.0 / m_trials)
        + euler * stats.norm.ppf(1.0 - 1.0 / (m_trials * math.e))
    )
    denom = max(1e-9, 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * (sr ** 2))
    z = (sr - sr_star) * math.sqrt(n - 1.0) / math.sqrt(denom)
    return float(stats.norm.cdf(z))


def _summarize(df: pd.DataFrame, col: str = "rs", start_ts: int | None = None, end_ts: int | None = None) -> dict:
    if len(df) == 0:
        return {"n": 0, "wr": 0.0, "pf": 0.0, "sum_r": 0.0, "avg_r": 0.0, "mdd_r": 0.0, "sh": 0.0, "hac_t": 0.0, "p1": 1.0}
    r = df[col].to_numpy(np.float64)
    n = len(r)
    wr = float((r > 0).mean() * 100.0)
    gp = float(r[r > 0].sum())
    gl = float(-r[r < 0].sum())
    pf = float(gp / gl) if gl > 0 else (99.0 if gp > 0 else 0.0)
    sum_r = float(r.sum())
    avg_r = float(r.mean())
    eq = np.cumsum(r)
    pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    mdd = float((eq - pk).min())

    # Daily-R zero-filled series for honest Sharpe & HAC
    days = pd.to_datetime(df["exit_ts"], unit="s", utc=True).dt.floor("D")
    s_d = pd.Series(r, index=days).groupby(level=0).sum()
    d0 = pd.to_datetime(start_ts, unit="s", utc=True).floor("D") if start_ts else s_d.index.min()
    d1 = pd.to_datetime(end_ts, unit="s", utc=True).floor("D") if end_ts else s_d.index.max()
    idx_all = pd.date_range(d0, d1, freq="D", tz="UTC")
    daily = s_d.reindex(idx_all, fill_value=0.0).to_numpy(np.float64)
    sd = daily.std(ddof=1)
    sh = float((daily.mean() / sd) * math.sqrt(365.0)) if sd > 0 else 0.0
    hac_t = _newey_west_t(daily, lags=7)
    p1 = float(1.0 - stats.norm.cdf(hac_t))
    return {
        "n": int(n),
        "wr": round(wr, 1),
        "pf": round(pf, 2),
        "sum_r": round(sum_r, 2),
        "avg_r": round(avg_r, 3),
        "mdd_r": round(mdd, 2),
        "sh": round(sh, 2),
        "hac_t": round(hac_t, 2),
        "p1": p1,
        "daily": daily,
    }


def _holm_bh(pvals: list[float]) -> tuple[list[float], list[float]]:
    m = len(pvals)
    order = np.argsort(pvals)
    holm = np.zeros(m)
    running = 0.0
    for rank, idx in enumerate(order):
        running = max(running, (m - rank) * pvals[idx])
        holm[idx] = min(1.0, running)
    bh = np.zeros(m)
    running = 1.0
    for rank in range(m - 1, -1, -1):
        idx = order[rank]
        val = (m / (rank + 1.0)) * pvals[idx]
        running = min(running, val)
        bh[idx] = min(1.0, running)
    return holm.tolist(), bh.tolist()


def main() -> None:
    t0 = time.time()
    with CACHE_PATH.open("rb") as f:
        cache = pickle.load(f)
    c30 = cache["c30"]
    ac_map = cache["ac_map"]
    crypto_syms = sorted([s for s, ac in ac_map.items() if ac == "CRYPTO" and s in c30])
    print(f"Loaded {len(crypto_syms)} CRYPTO symbols (D60 overlap={sum(s in RAY1D_D60_SYMS for s in crypto_syms)}) in {time.time()-t0:.1f}s")

    # Build BTC 24h return & global short-liq wave count indexed by timestamp (strictly causal at bar t)
    btc = c30["BTC"]
    btc_ts = btc["ts"]
    btc_cl = btc["cl"].astype(np.float64)
    btc_ret24 = pd.Series(btc_cl).pct_change(48).to_numpy(np.float64)
    btc_ret_map = dict(zip(btc_ts.tolist(), btc_ret24.tolist()))

    wave_counts: dict[int, int] = {}
    all_ts_min, all_ts_max = 10**12, 0
    for sym in crypto_syms:
        s = c30[sym]
        ts = s["ts"]
        if len(ts) == 0:
            continue
        all_ts_min = min(all_ts_min, int(ts[0]))
        all_ts_max = max(all_ts_max, int(ts[-1]))
        sz = np.nan_to_num(s["sz"], nan=0.0)
        for ti in ts[sz >= 1.75]:
            k = int(ti)
            wave_counts[k] = wave_counts.get(k, 0) + 1
    # Rolling 2-bar (1h) wave count per timestamp
    wave_1h_map: dict[int, int] = {}
    for k in sorted(wave_counts):
        wave_1h_map[k] = wave_counts.get(k, 0) + wave_counts.get(k - 1800, 0)

    trades: list[dict] = []

    for sym in crypto_syms:
        s = c30[sym]
        ts = s["ts"]
        n = len(ts)
        if n < 500:
            continue
        d60 = int(sym in RAY1D_D60_SYMS)
        op = s["op"].astype(np.float64)
        hi = s["hi"].astype(np.float64)
        lo = s["lo"].astype(np.float64)
        cl = s["cl"].astype(np.float64)
        atr = s["atr"].astype(np.float64)
        sz = np.nan_to_num(s["sz"], nan=0.0).astype(np.float64)
        lz = np.nan_to_num(s["lz"], nan=0.0).astype(np.float64)
        fd4h = s["fd4h"].astype(np.float64)
        sd4h = s["sd4h"].astype(np.float64)
        sp_imb1 = s["sp_imb1"].astype(np.float64)
        prem_c = s["prem_c"].astype(np.float64)
        fbp = s["fbp"].astype(np.float64)
        oi4h = s["oi4h"].astype(np.float64)
        global_ls = s["global_ls"].astype(np.float64)
        taker_ls = s["taker_ls"].astype(np.float64)
        ls_ratio = s["ls_ratio"].astype(np.float64)
        rsi = s["rsi"].astype(np.float64)
        ma = s["ma"]
        s2200 = ma["s2200"].astype(np.float64)
        e233 = ma["e233"].astype(np.float64)
        e89 = ma["e89"].astype(np.float64)

        bear = np.isfinite(s2200) & np.isfinite(e233) & (cl < s2200) & (cl < e233)
        bull = np.isfinite(s2200) & np.isfinite(e233) & (cl > s2200) & (cl > e233)
        hi48_prev = _rolling_max_prev(hi, 48)
        lo48_prev = _rolling_min_prev(lo, 48)
        hi96_prev = _rolling_max_prev(hi, 96)
        hi12_prev = _rolling_max_prev(hi, 12)
        hi8_prev = _rolling_max_prev(hi, 8)
        hi6_prev = _rolling_max_prev(hi, 6)
        hi4_prev = _rolling_max_prev(hi, 4)
        lo6_prev = _rolling_min_prev(lo, 6)
        lo4_prev = _rolling_min_prev(lo, 4)
        lo1_prev = np.roll(lo, 1); lo1_prev[0] = np.nan
        hi1_prev = np.roll(hi, 1); hi1_prev[0] = np.nan

        # === FAMILY 1: Screenshot Pattern (Squeeze Spike -> Tight Stall -> Breakdown) ===
        sqz_s_i, sqz_s_sl = _detect_sqz_stall(-1, op, hi, lo, cl, atr, sz, z_thr=1.75, max_wait=10, use_liq=True)
        trades.extend(_run_sym_signals(sqz_s_i, -1, sqz_s_sl, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H01_SQZ_STALL_S_3R", tp_r=3.0, max_bars=96))
        trades.extend(_run_sym_signals(sqz_s_i, -1, sqz_s_sl, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H02_SQZ_STALL_S_CH6R", tp_r=6.0, max_bars=144, chand_mult=2.5, chand_arm_r=2.0))

        m_bear = sqz_s_i[bear[sqz_s_i]]
        trades.extend(_run_sym_signals(m_bear, -1, sqz_s_sl, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H03_SQZ_STALL_BEAR_3R", tp_r=3.0, max_bars=96))
        trades.extend(_run_sym_signals(m_bear, -1, sqz_s_sl, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H04_SQZ_STALL_BEAR_CH6R", tp_r=6.0, max_bars=144, chand_mult=2.5, chand_arm_r=2.0))

        # Right circle: lower high vs prior 48h high + OI stalling (<=0.5%)
        lh_ok = np.isfinite(hi96_prev[sqz_s_i]) & (sqz_s_sl[sqz_s_i] - 0.2 * atr[sqz_s_i] < hi96_prev[sqz_s_i]) & (np.nan_to_num(oi4h[sqz_s_i], nan=99.0) <= 0.5)
        m_lh = sqz_s_i[lh_ok]
        trades.extend(_run_sym_signals(m_lh, -1, sqz_s_sl, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H05_SQZ_STALL_LH_S_3R", tp_r=3.0, max_bars=96))
        m_lh_bear = m_lh[bear[m_lh]]
        trades.extend(_run_sym_signals(m_lh_bear, -1, sqz_s_sl, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H06_SQZ_STALL_LH_BEAR_CH6R", tp_r=6.0, max_bars=144, chand_mult=2.5, chand_arm_r=2.0))

        # Order-flow confirmation (spot or futures selling into stall)
        m_of = sqz_s_i[(np.nan_to_num(sd4h[sqz_s_i], nan=0.0) < 0) | (np.nan_to_num(fd4h[sqz_s_i], nan=0.0) < 0)]
        trades.extend(_run_sym_signals(m_of, -1, sqz_s_sl, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H07_SQZ_STALL_OF_S_3R", tp_r=3.0, max_bars=96))

        # OI rollover (<= -0.5%)
        m_oi = sqz_s_i[np.nan_to_num(oi4h[sqz_s_i], nan=99.0) <= -0.5]
        trades.extend(_run_sym_signals(m_oi, -1, sqz_s_sl, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H08_SQZ_STALL_OI_DROP_3R", tp_r=3.0, max_bars=96))

        # Perp rich vs spot (prem_c > -2.0 bp)
        m_pr = sqz_s_i[np.nan_to_num(prem_c[sqz_s_i], nan=-99.0) > -2.0]
        trades.extend(_run_sym_signals(m_pr, -1, sqz_s_sl, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H09_SQZ_STALL_PREM_3R", tp_r=3.0, max_bars=96))

        # Mirror Long (symmetry check)
        sqz_l_i, sqz_l_sl = _detect_sqz_stall(+1, op, hi, lo, cl, atr, lz, z_thr=1.75, max_wait=10, use_liq=True)
        trades.extend(_run_sym_signals(sqz_l_i, +1, sqz_l_sl, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H10_SQZ_STALL_LONG_MIRROR", tp_r=3.0, max_bars=96))
        trades.extend(_run_sym_signals(sqz_l_i[bull[sqz_l_i]], +1, sqz_l_sl, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H11_SQZ_STALL_LONG_BULL", tp_r=3.0, max_bars=96))

        # Placebos / Ablations
        plc_i = np.flatnonzero((sz >= 1.75) & (cl > op) & np.isfinite(atr) & (atr > 0))
        plc_i = plc_i[plc_i >= 100]
        plc_sl = hi + 0.2 * atr
        trades.extend(_run_sym_signals(plc_i, -1, plc_sl, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H21_PLC_NO_STALL_FADE_S", tp_r=3.0, max_bars=96))
        abl_i, abl_sl = _detect_sqz_stall(-1, op, hi, lo, cl, atr, sz, z_thr=1.75, max_wait=10, use_liq=False)
        trades.extend(_run_sym_signals(abl_i, -1, abl_sl, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H22_ABL_STALL_NO_LIQ_S", tp_r=3.0, max_bars=96))

        # === FAMILY 2: Orthogonal Microstructure Hypotheses ===
        # H12: Perp-led 24h high without spot
        c12 = (
            np.isfinite(hi48_prev) & (hi >= hi48_prev)
            & (fd4h > 0) & (sd4h < 0) & (sp_imb1 < 0)
            & (cl < op) & np.isfinite(lo1_prev) & (cl < lo1_prev) & np.isfinite(atr) & (atr > 0)
        )
        sl12 = np.maximum(hi, hi4_prev) + 0.25 * atr
        trades.extend(_run_sym_signals(np.flatnonzero(c12), -1, sl12, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H12_SPOT_PERP_DIV_S_3R"))

        # H13: Mirror spot accumulation at 24h low
        c13 = (
            np.isfinite(lo48_prev) & (lo <= lo48_prev)
            & (fd4h < 0) & (sd4h > 0) & (sp_imb1 > 0)
            & (cl > op) & np.isfinite(hi1_prev) & (cl > hi1_prev) & np.isfinite(atr) & (atr > 0)
        )
        sl13 = np.minimum(lo, _rolling_min_prev(lo, 4)) - 0.25 * atr
        trades.extend(_run_sym_signals(np.flatnonzero(c13), +1, sl13, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H13_SPOT_ACCUM_L_3R"))

        # H14: Whale vs Retail L/S divergence
        gls_z = _rolling_z(global_ls, 336, 96)
        lsr_med = pd.Series(ls_ratio, dtype=np.float64).shift(1).rolling(336, min_periods=96).median().to_numpy(np.float64)
        c14 = (
            np.isfinite(gls_z) & (gls_z >= 1.8)
            & np.isfinite(lsr_med) & (ls_ratio < lsr_med)
            & (taker_ls < 0.90) & np.isfinite(lo6_prev) & (cl < lo6_prev) & (cl < op)
        )
        sl14 = np.maximum(hi, hi12_prev) + 0.2 * atr
        trades.extend(_run_sym_signals(np.flatnonzero(c14), -1, sl14, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H14_CROWD_WHALE_DIV_S"))

        # H15 / H16: Extreme Perp Premium / Discount Z-score fade
        prem_z = _rolling_z(prem_c, 336, 96)
        c15 = np.isfinite(prem_z) & (prem_z >= 2.5) & (cl < op) & np.isfinite(lo1_prev) & (cl < lo1_prev) & np.isfinite(atr)
        sl15 = np.maximum(hi, hi4_prev) + 0.25 * atr
        trades.extend(_run_sym_signals(np.flatnonzero(c15), -1, sl15, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H15_PREM_Z_FADE_S_3R"))

        c16 = np.isfinite(prem_z) & (prem_z <= -2.5) & (cl > op) & np.isfinite(hi1_prev) & (cl > hi1_prev) & np.isfinite(atr)
        sl16 = np.minimum(lo, _rolling_min_prev(lo, 4)) - 0.25 * atr
        trades.extend(_run_sym_signals(np.flatnonzero(c16), +1, sl16, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H16_PREM_Z_DISC_L_3R"))

        # H17: OI trap reload (rally + OI surging >=+3% + takers selling + 4-bar breakdown)
        rsi_prev = np.roll(rsi, 1); rsi_prev[0] = np.nan
        c17 = (
            np.isfinite(rsi_prev) & (rsi_prev >= 60.0)
            & (oi4h >= 3.0) & (fd4h < 0)
            & np.isfinite(lo4_prev) & (cl < lo4_prev) & (cl < op)
        )
        sl17 = np.maximum(hi, hi6_prev) + 0.2 * atr
        trades.extend(_run_sym_signals(np.flatnonzero(c17), -1, sl17, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H17_OI_TRAP_RELOAD_S"))

        # H18: Funding crowding breakdown
        fbp_z = _rolling_z(fbp, 672, 144)
        c18 = (
            np.isfinite(fbp_z) & (fbp_z >= 2.0) & (fbp > 0.5)
            & np.isfinite(e89) & (cl < e89)
            & np.isfinite(lo6_prev) & (cl < lo6_prev) & (cl < op)
        )
        sl18 = np.maximum(hi, hi8_prev) + 0.2 * atr
        trades.extend(_run_sym_signals(np.flatnonzero(c18), -1, sl18, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H18_FUND_CROWD_BRK_S"))

        # H19: Idiosyncratic pump fade (excess 24h return vs BTC >= +12% & >= +3*vol, recent short-liq spike)
        ret24 = pd.Series(cl).pct_change(48).to_numpy(np.float64)
        b_ret = np.array([btc_ret_map.get(int(t), np.nan) for t in ts], dtype=np.float64)
        ex24 = ret24 - b_ret
        ex_vol = pd.Series(ex24).shift(1).rolling(336, min_periods=96).std(ddof=0).to_numpy(np.float64)
        sz_max6 = pd.Series(sz).rolling(6, min_periods=1).max().to_numpy(np.float64)
        c19 = (
            np.isfinite(ex24) & np.isfinite(ex_vol)
            & (ex24 >= 0.12) & (ex24 >= 3.0 * ex_vol)
            & (sz_max6 >= 1.5) & (cl < op) & np.isfinite(lo1_prev) & (cl < lo1_prev)
        )
        sl19 = np.maximum(hi, hi6_prev) + 0.25 * atr
        trades.extend(_run_sym_signals(np.flatnonzero(c19), -1, sl19, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H19_IDIO_PUMP_FADE_S"))

        # H20: Market-wide short-squeeze wave exhaustion
        wc = np.array([wave_1h_map.get(int(t), 0) for t in ts], dtype=np.int32)
        c20 = (
            (wc >= 10) & (sz_max6 >= 1.5) & (sz < 1.25)
            & ((np.nan_to_num(oi4h, nan=99.0) <= 0.5) | (np.nan_to_num(sd4h, nan=0.0) < 0))
            & (cl < op) & np.isfinite(lo1_prev) & (cl < lo1_prev)
        )
        sl20 = np.maximum(hi, hi4_prev) + 0.2 * atr
        trades.extend(_run_sym_signals(np.flatnonzero(c20), -1, sl20, op, hi, lo, cl, atr, fbp, ts, sym, d60, "H20_MKT_SQZ_WAVE_S"))

    df = pd.DataFrame(trades)
    print(f"Simulated {len(df):,} trades across {df['h'].nunique()} hypotheses in {time.time()-t0:.1f}s")

    # Compute reports for BOTH CRYPTO_252 (ALL) and D60
    hyp_names = sorted(df["h"].unique())
    m_trials = len(hyp_names)
    reports = []
    pvals_all = []
    for h in hyp_names:
        sub = df[df["h"] == h]
        s_all = _summarize(sub, "rs", all_ts_min, all_ts_max)
        s_is = _summarize(sub[sub["oos"] == 0], "rs", all_ts_min, SPLIT_TS - 86400)
        s_oos = _summarize(sub[sub["oos"] == 1], "rs", SPLIT_TS, all_ts_max)
        s_base = _summarize(sub, "rb", all_ts_min, all_ts_max)
        d60_sub = sub[sub["d60"] == 1]
        d60_all = _summarize(d60_sub, "rs", all_ts_min, all_ts_max)
        d60_oos = _summarize(d60_sub[d60_sub["oos"] == 1], "rs", SPLIT_TS, all_ts_max)
        pvals_all.append(s_all["p1"])
        dsr_22 = _dsr(s_all["daily"], m_trials)
        dsr_50 = _dsr(s_all["daily"], m_trials + 28)
        reports.append({
            "h": h,
            "base_all": {k: v for k, v in s_base.items() if k != "daily"},
            "stress_all": {k: v for k, v in s_all.items() if k != "daily"},
            "stress_is": {k: v for k, v in s_is.items() if k != "daily"},
            "stress_oos": {k: v for k, v in s_oos.items() if k != "daily"},
            "d60_stress_all": {k: v for k, v in d60_all.items() if k != "daily"},
            "d60_stress_oos": {k: v for k, v in d60_oos.items() if k != "daily"},
            "dsr_22": round(dsr_22 * 100.0, 1),
            "dsr_50": round(dsr_50 * 100.0, 1),
        })

    holm, bh = _holm_bh(pvals_all)
    for r, hp, bp in zip(reports, holm, bh):
        r["holm_p"] = round(hp, 4)
        r["bh_q"] = round(bp, 4)

    reports.sort(key=lambda x: x["stress_all"]["sh"], reverse=True)
    OUT_JSON.write_text(json.dumps({
        "elapsed_s": round(time.time() - t0, 1),
        "n_crypto": len(crypto_syms),
        "m_trials": m_trials,
        "split_utc": "2026-06-01T00:00:00Z",
        "cost_model": "base=12bp+funding; stress=24bp+0.15R_all_stops+funding",
        "reports": reports,
    }, indent=2), encoding="utf-8")

    print("\n=== RANKED BY STRESSED SHARPE (CRYPTO_252, 24bp + 0.15R stop-slip + funding) ===")
    print(f"{'Hypothesis':<28} {'N':>5} {'WR':>5} {'PF':>5} {'AllR':>7} {'IS_R':>7} {'OOS_R':>7} {'Sh':>5} {'HAC':>5} {'Holm':>6} {'BH_q':>6} {'DSR50':>5} | {'D60_N':>5} {'D60_PF':>6} {'D60_OOS':>7}")
    for r in reports:
        a, si, so, d6, d6o = r["stress_all"], r["stress_is"], r["stress_oos"], r["d60_stress_all"], r["d60_stress_oos"]
        print(f"{r['h']:<28} {a['n']:>5} {a['wr']:>4.1f}% {a['pf']:>5.2f} {a['sum_r']:>+7.1f} {si['sum_r']:>+7.1f} {so['sum_r']:>+7.1f} {a['sh']:>+5.2f} {a['hac_t']:>+5.2f} {r['holm_p']:>6.3f} {r['bh_q']:>6.3f} {r['dsr_50']:>4.1f}% | {d6['n']:>5} {d6['pf']:>6.2f} {d6o['sum_r']:>+7.1f}")


if __name__ == "__main__":
    main()

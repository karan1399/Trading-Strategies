"""Fast Zero-Leakage Bidirectional Study: 5.2Y Multi-Cycle + 542d 48-Asset Continuation/Reversal/Pairs/Hurst.

Eliminates O(N^2) Python rolling medians on 5.2Y by using precomputed causal columns on TLD where present
and pure vectorized pandas/numpy elsewhere, completing 3M+ bars across 5.2Y & 542d in seconds.
"""
from __future__ import annotations

import glob
import math
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import norm

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.rea_bidirectional_48a_5y import (
    CTX_DIR, LIQ_DIR, SD_DIR, TLD_DIR, TRADFI_SYMS, TWINS,
    TS_542_SPLIT, TS_105_SPLIT, TS_5Y_VAL, TS_5Y_OOS, PURGE_SEC,
    compute_atr14, compute_ema, dsr_prob, eval_strategy_bos, print_row, bar_log_vol_z, sim_trade,
)

N_TRIALS = 50


def fast_rolling_hurst(close: np.ndarray, win: int = 96) -> np.ndarray:
    """Causal rolling Structure-Function q=2 Hurst proxy H ~ 0.5 + 0.25*log2(Var(r4)/(4*Var(r1)))."""
    log_c = np.log(np.maximum(1e-12, close))
    s_lc = pd.Series(log_c)
    v1 = s_lc.diff(1).shift(1).rolling(win, min_periods=48).var().to_numpy()
    v4 = s_lc.diff(4).shift(1).rolling(win, min_periods=48).var().to_numpy()
    vr = v4 / np.maximum(1e-12, 4.0 * v1)
    h = 0.5 + 0.25 * np.log2(np.clip(vr, 0.1, 4.0))
    return np.clip(h, 0.05, 0.95)


def fast_weekly_and_daily_vwap(ts: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, qv: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Vectorized daily VWAP, daily SD, and weekly VWAP (zero Python bar loops)."""
    tp = (hi + lo + cl) / 3.0
    w = np.where(np.isfinite(qv) & (qv > 0), qv, 0.0)
    pv = tp * w
    p2v = (tp * tp) * w
    day = ts // 86400
    wk = (ts - 345600) // 604800
    df = pd.DataFrame({"d": day, "w": wk, "pv": pv, "p2v": p2v, "v": w})
    gd = df.groupby("d")[["pv", "p2v", "v"]].cumsum()
    gw = df.groupby("w")[["pv", "v"]].cumsum()
    dv = np.where(gd["v"].to_numpy() > 0, gd["pv"].to_numpy() / gd["v"].to_numpy(), cl)
    vsd = np.sqrt(np.maximum(0.0, np.where(gd["v"].to_numpy() > 0, gd["p2v"].to_numpy() / gd["v"].to_numpy() - dv * dv, 0.0)))
    wv = np.where(gw["v"].to_numpy() > 0, gw["pv"].to_numpy() / gw["v"].to_numpy(), cl)
    return dv, vsd, wv


def fast_prep_5y(df: pd.DataFrame, *, sym: str, btc_map: dict[str, dict[int, float]]) -> dict[str, Any]:
    ts = df["ts"].to_numpy(np.int64)
    op = df["open"].to_numpy(float)
    hi = df["high"].to_numpy(float)
    lo = df["low"].to_numpy(float)
    cl = df["close"].to_numpy(float)
    qv = df["qvol"].to_numpy(float)
    slq = df["short_liq_usd"].to_numpy(float)
    llq = df["long_liq_usd"].to_numpy(float)
    fbp = df["fund_bp"].to_numpy(float) if "fund_bp" in df.columns else np.full(len(df), np.nan)
    n = len(df)
    atr = compute_atr14(hi, lo, cl)
    vz = bar_log_vol_z(qv, 48)
    hurst = fast_rolling_hurst(cl, 96)

    # Use native TLD short_z / long_z if available (causal), else fast vectorized log1p z over prior 288 bars
    if "short_z" in df.columns and "long_z" in df.columns:
        sz = df["short_z"].to_numpy(float)
        lz = df["long_z"].to_numpy(float)
    else:
        ls = pd.Series(np.log1p(np.maximum(0.0, slq)))
        sz = ((ls - ls.shift(1).rolling(288, min_periods=48).mean()) / ls.shift(1).rolling(288, min_periods=48).std().clip(lower=0.15)).to_numpy()
        ll = pd.Series(np.log1p(np.maximum(0.0, llq)))
        lz = ((ll - ll.shift(1).rolling(288, min_periods=48).mean()) / ll.shift(1).rolling(288, min_periods=48).std().clip(lower=0.15)).to_numpy()

    h4_idx = ts // 14400
    h4_df = pd.DataFrame({"hb": h4_idx, "cl": cl}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
    hbs = h4_df["hb"].to_numpy(np.int64); hcs = h4_df["cl"].to_numpy(float)
    d_e13 = dict(zip(hbs, compute_ema(hcs, 13)))
    d_e89 = dict(zip(hbs, compute_ema(hcs, 89)))
    d_e233 = dict(zip(hbs, compute_ema(hcs, 233)))
    prev_hb = h4_idx - 1
    e13 = pd.Series(prev_hb).map(d_e13).to_numpy(dtype=float)
    e89 = pd.Series(prev_hb).map(d_e89).to_numpy(dtype=float)
    e233 = pd.Series(prev_hb).map(d_e233).to_numpy(dtype=float)

    d_vw, d_vsd, w_vw = fast_weekly_and_daily_vwap(ts, hi, lo, cl, qv)
    w_pct = (cl / np.maximum(1e-9, w_vw) - 1.0) * 100.0
    rng = np.maximum(1e-9, hi - lo)
    clv = (cl - lo) / rng
    up_wick = (hi - np.maximum(op, cl)) / rng
    dn_wick = (np.minimum(op, cl) - lo) / rng
    sc = pd.Series(cl)
    ret48 = (sc / sc.shift(48) - 1.0).to_numpy() * 100.0

    s_slq = pd.Series(slq)
    prev6_hi = pd.Series(hi).shift(1).rolling(6).max().to_numpy()
    prev6_slq_max = s_slq.shift(1).rolling(6).max().to_numpy()
    sliq_p90 = s_slq.shift(1).rolling(48 * 14, min_periods=100).quantile(0.90).to_numpy()

    fd = df["fut_delta_usd"].to_numpy(float) if "fut_delta_usd" in df.columns else (df["delta"].to_numpy(float) * cl if "delta" in df.columns else np.full(n, np.nan))
    prem = df["prem_close_bp"].to_numpy(float) if "prem_close_bp" in df.columns else np.full(n, np.nan)
    sd_usd = df["spot_delta_usd"].to_numpy(float) if "spot_delta_usd" in df.columns else np.full(n, np.nan)
    fd_4h = pd.Series(fd).rolling(8).sum().to_numpy()
    sd_4h = pd.Series(sd_usd).rolling(8).sum().to_numpy()
    oi = df["oi_usd"].to_numpy(float) if "oi_usd" in df.columns else np.full(n, np.nan)
    d_oi_4h = (pd.Series(oi) / pd.Series(oi).shift(8).clip(lower=1e-9) - 1.0).to_numpy() * 100.0
    top_ls = df["top_ls"].to_numpy(float) if "top_ls" in df.columns else np.full(n, np.nan)
    d_top_4h = pd.Series(top_ls).diff(8).to_numpy()
    fp_abs_b = df["cg_abs_b"].to_numpy(bool) if "cg_abs_b" in df.columns else np.zeros(n, dtype=bool)
    fp_abs_s = df["cg_abs_s"].to_numpy(bool) if "cg_abs_s" in df.columns else np.zeros(n, dtype=bool)
    fp_div_s = df["cg_div_s"].to_numpy(bool) if "cg_div_s" in df.columns else np.zeros(n, dtype=bool)
    fp_div_b = df["cg_div_b"].to_numpy(bool) if "cg_div_b" in df.columns else np.zeros(n, dtype=bool)

    s_f = pd.Series(fbp)
    fz = ((s_f - s_f.shift(1).rolling(288, min_periods=48).mean()) / s_f.shift(1).rolling(288, min_periods=48).std(ddof=0).clip(lower=0.05)).to_numpy()

    return {
        "sym": sym, "is_tradfi": sym in TRADFI_SYMS, "twin": TWINS.get(sym, sym), "n": n,
        "ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "atr": atr, "qv": qv, "vz": vz,
        "slq": slq, "llq": llq, "sz": sz, "lz": lz, "fbp": fbp, "fz": fz, "hurst": hurst,
        "e13": e13, "e89": e89, "e233": e233, "d_vw": d_vw, "d_vsd": d_vsd, "w_vw": w_vw, "w_pct": w_pct,
        "clv": clv, "up_wick": up_wick, "dn_wick": dn_wick, "ret48": ret48,
        "prev6_hi": prev6_hi, "prev6_slq_max": prev6_slq_max, "sliq_p90": sliq_p90,
        "fd": fd, "prem": prem, "sd_usd": sd_usd, "fd_4h": fd_4h, "sd_4h": sd_4h,
        "d_oi_4h": d_oi_4h, "d_top_4h": d_top_4h,
        "fp_abs_b": fp_abs_b, "fp_abs_s": fp_abs_s, "fp_div_s": fp_div_s, "fp_div_b": fp_div_b,
        "btc_r30": np.array([btc_map["r30"].get(int(t), np.nan) for t in ts]),
        "btc_bear": np.array([btc_map["bear"].get(int(t), np.nan) for t in ts]),
        "mkt_imb_4h": np.array([btc_map["imb4"].get(int(t), np.nan) for t in ts]),
        "mkt_imb_24h": np.array([btc_map["imb24"].get(int(t), np.nan) for t in ts]),
        "btc_flush": np.array([btc_map["flush"].get(int(t), 0) for t in ts], dtype=int),
    }


def fast_btc_ctx(dfs: dict[str, pd.DataFrame]) -> dict[str, dict[int, float]]:
    # Vectorized merge sum via concat -> groupby('ts').sum()
    parts = [df[["ts", "short_liq_usd", "long_liq_usd"]] for df in dfs.values()]
    mkt = pd.concat(parts, ignore_index=True).groupby("ts", sort=True)[["short_liq_usd", "long_liq_usd"]].sum()
    s4 = mkt["short_liq_usd"].rolling(8).sum(); l4 = mkt["long_liq_usd"].rolling(8).sum()
    s24 = mkt["short_liq_usd"].rolling(48).sum(); l24 = mkt["long_liq_usd"].rolling(48).sum()
    imb4 = ((s4 - l4) / (s4 + l4 + 1.0)).to_dict()
    imb24 = ((s24 - l24) / (s24 + l24 + 1.0)).to_dict()

    bdf = dfs["BTC"].sort_values("ts").reset_index(drop=True)
    bts = bdf["ts"].to_numpy(np.int64); bc = bdf["close"].to_numpy(float)
    b_ll = bdf["long_liq_usd"].to_numpy(float)
    if "long_z" in bdf.columns:
        blz = bdf["long_z"].to_numpy(float)
    else:
        ll = pd.Series(np.log1p(np.maximum(0.0, b_ll)))
        blz = ((ll - ll.shift(1).rolling(288, min_periods=48).mean()) / ll.shift(1).rolling(288, min_periods=48).std().clip(lower=0.15)).to_numpy()
    h4_idx = bts // 14400
    h4_df = pd.DataFrame({"hb": h4_idx, "cl": bc}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
    ema_m = dict(zip(h4_df["hb"].to_numpy(np.int64), compute_ema(h4_df["cl"].to_numpy(float), 233)))
    r30 = {}; bear = {}; flush = {}
    for i in range(len(bc)):
        t = int(bts[i])
        r30[t] = (bc[i] / bc[i - 1] - 1.0) * 100.0 if (i > 0 and bc[i - 1] > 0) else 0.0
        eb = ema_m.get(int(h4_idx[i]) - 1, np.nan)
        bear[t] = 1.0 if (np.isfinite(eb) and bc[i] < eb) else (0.0 if np.isfinite(eb) else np.nan)
        flush[t] = 1 if any((i - k >= 0 and np.isfinite(blz[i - k]) and blz[i - k] >= 2.5) for k in range(3)) else 0
    return {"r30": r30, "bear": bear, "imb4": imb4, "imb24": imb24, "flush": flush}


def test_4h_trend_breakout(dfs: dict[str, pd.DataFrame], *, label: str, split_ts: int, split_val_ts: int | None = None, cap: int = 6) -> None:
    """Test Class B: Pure 4H Bidirectional Trend Following (Donchian Breakout & Pullback, Long + Short, zero narrative)."""
    print(f"\n=== CLASS B: 4H BIDIRECTIONAL TREND BREAKOUT ({label}, 10bp & 20bp COST, CAP={cap}) ===", flush=True)
    h4_bars: dict[str, dict[str, np.ndarray]] = {}
    raw_sigs: list[dict[str, Any]] = []
    for sym, df in sorted(dfs.items()):
        d = df.copy()
        d["hb"] = (d["ts"].to_numpy(np.int64) // 14400) * 14400
        g = d.groupby("hb", as_index=False).agg(
            op=("open", "first"), hi=("high", "max"), lo=("low", "min"), cl=("close", "last"),
            qv=("qvol", "sum"), slq=("short_liq_usd", "sum"), llq=("long_liq_usd", "sum"),
            fbp=("fund_bp", "last") if "fund_bp" in d.columns else ("close", lambda x: np.nan),
        ).sort_values("hb").reset_index(drop=True)
        if len(g) < 300:
            continue
        ts = g["hb"].to_numpy(np.int64); op = g["op"].to_numpy(float); hi = g["hi"].to_numpy(float)
        lo = g["lo"].to_numpy(float); cl = g["cl"].to_numpy(float); qv = g["qv"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        e20 = compute_ema(cl, 20); e50 = compute_ema(cl, 50); e200 = compute_ema(cl, 200)
        hi20 = pd.Series(hi).shift(1).rolling(20).max().to_numpy()
        lo20 = pd.Series(lo).shift(1).rolling(20).min().to_numpy()
        hi40 = pd.Series(hi).shift(1).rolling(40).max().to_numpy()
        lo40 = pd.Series(lo).shift(1).rolling(40).min().to_numpy()
        vz4 = bar_log_vol_z(qv, 48)
        h4_bars[sym] = {"ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "atr": atr}
        is_tf = sym in TRADFI_SYMS
        twin = TWINS.get(sym, sym)
        for strat, cond_l, cond_s in [
            ("4H_DON20_EMA200", (cl > hi20) & (cl > e200) & (e20 > e50), (cl < lo20) & (cl < e200) & (e20 < e50)),
            ("4H_DON40_BIDIR", (cl > hi40) & (e20 > e50), (cl < lo40) & (e20 < e50)),
            ("4H_DON20_VOL_BIDIR", (cl > hi20) & (cl > e200) & (vz4 >= 0.8), (cl < lo20) & (cl < e200) & (vz4 >= 0.8)),
        ]:
            for side, msk in [("long", cond_l), ("short", cond_s)]:
                for i in np.flatnonzero(msk):
                    if i < 210 or i >= len(ts) - 3 or not (atr[i] > 0):
                        continue
                    ep = float(op[i + 1]); risk = 2.5 * float(atr[i])
                    sl0 = (ep - risk) if side == "long" else (ep + risk)
                    raw_sigs.append({"strat": strat, "sym": sym, "is_tf": is_tf, "twin": twin, "side": side,
                                     "ts": int(ts[i + 1]), "idx": int(i + 1), "sl0": float(sl0)})

    # Evaluate each 4H strategy individually AND combined (Long+Short)
    rdf = pd.DataFrame(raw_sigs).sort_values("ts")
    for strat in sorted(rdf["strat"].unique()):
        for side_filter in ["long", "short", "BOTH"]:
            sub = rdf[rdf["strat"] == strat] if side_filter == "BOTH" else rdf[(rdf["strat"] == strat) & (rdf["side"] == side_filter)]
            open_p = []; kept = []
            for _, r in sub.iterrows():
                open_p = [p for p in open_p if p[0] > r["ts"]]
                if any(p[1] == r["sym"] or p[2] == r["twin"] for p in open_p) or len(open_p) >= cap:
                    continue
                b = h4_bars[r["sym"]]
                r10, xts, _ = sim_trade(b["op"], b["hi"], b["lo"], b["cl"], b["atr"], b["ts"], int(r["idx"]), r["side"], float(r["sl0"]), tp_r=8.0, use_chand=True, pre_rungs=((1.5, 0.05),), chand_mult=3.0, chand_floor_r=0.25, max_hold=180, rt_bp=10.0, slip_r=0.10)
                r20, _, _ = sim_trade(b["op"], b["hi"], b["lo"], b["cl"], b["atr"], b["ts"], int(r["idx"]), r["side"], float(r["sl0"]), tp_r=8.0, use_chand=True, pre_rungs=((1.5, 0.05),), chand_mult=3.0, chand_floor_r=0.25, max_hold=180, rt_bp=20.0, slip_r=0.10)
                if not np.isfinite(r10):
                    continue
                open_p.append((xts, r["sym"], r["twin"]))
                kept.append({**r.to_dict(), "r10": r10, "r20": r20, "xday": xts // 86400})
            if len(kept) < 10:
                continue
            kdf = pd.DataFrame(kept)
            dm = kdf.groupby("xday")["r10"].sum()
            da = np.array([float(dm.get(d, 0.0)) for d in range(int(dm.index.min()), int(dm.index.max()) + 1)])
            sh = float(da.mean() / max(1e-9, da.std(ddof=1)) * math.sqrt(365.0))
            dsr = dsr_prob(float(da.mean() / max(1e-9, da.std(ddof=1))), len(da), float(pd.Series(da).skew()), float(pd.Series(da).kurtosis() + 3.0), N_TRIALS)
            pf10 = kdf.loc[kdf["r10"] > 0, "r10"].sum() / max(1e-9, abs(kdf.loc[kdf["r10"] < 0, "r10"].sum()))
            pf20 = kdf.loc[kdf["r20"] > 0, "r20"].sum() / max(1e-9, abs(kdf.loc[kdf["r20"] < 0, "r20"].sum()))
            eq = np.cumsum(kdf["r10"].to_numpy()); mdd = float(np.max(np.maximum.accumulate(np.concatenate([[0.0], eq])) - np.concatenate([[0.0], eq])))
            exT = float(kdf["r10"].sum() - dm.max())
            is_r = kdf[kdf["ts"] < (split_val_ts if split_val_ts else split_ts)]["r10"].sum()
            va_s = f" VAL={kdf[(kdf['ts']>=split_val_ts+PURGE_SEC)&(kdf['ts']<split_ts)]['r10'].sum():+5.1f}" if split_val_ts else ""
            oo_sub = kdf[kdf["ts"] >= split_ts + PURGE_SEC]
            oo_dm = oo_sub.groupby("xday")["r10"].sum()
            oo_ex = float(oo_sub["r10"].sum() - (oo_dm.max() if len(oo_dm) else 0.0))
            print(f"  {strat:18s} [{side_filter:5s}] | n={len(kdf):4d} WR={100*(kdf['r10']>0).mean():4.1f}% tot={kdf['r10'].sum():+6.1f}R PF={pf10:.2f} MDD={mdd:4.1f} Sh={sh:+5.2f} DSR={dsr:.2f} exT={exT:+5.1f} | 20bp={kdf['r20'].sum():+6.1f}({pf20:.2f}) | IS={is_r:+5.1f}{va_s} OOS={oo_sub['r10'].sum():+5.1f}(exT={oo_ex:+5.1f})", flush=True)


def test_cross_sectional_pairs(dfs: dict[str, pd.DataFrame], *, label: str, split_ts: int, split_val_ts: int | None = None) -> None:
    """Test Class A: Cross-Sectional Beta-Neutral Crypto Pairs / L-S Quintile (Masterclass Chunk 21-24)."""
    print(f"\n=== CLASS A: CROSS-SECTIONAL MARKET-NEUTRAL PAIRS ({label}, 10bp COST, ZERO BTC BETA) ===", flush=True)
    # Build aligned 4H close, qvol, fund_bp, and net_liq panels across CRYPTO assets only (same trading clock 24/7)
    closes, funds, liqs, vols = {}, {}, {}, {}
    for sym, df in sorted(dfs.items()):
        if sym in TRADFI_SYMS:
            continue
        d = df.copy()
        d["hb"] = (d["ts"].to_numpy(np.int64) // 14400) * 14400
        g = d.groupby("hb").agg(
            cl=("close", "last"), qv=("qvol", "sum"),
            slq=("short_liq_usd", "sum"), llq=("long_liq_usd", "sum"),
            fbp=("fund_bp", "last") if "fund_bp" in d.columns else ("close", lambda x: np.nan),
        )
        closes[sym] = g["cl"]; vols[sym] = g["qv"]; funds[sym] = g["fbp"]
        liqs[sym] = (g["slq"] - g["llq"]) / (g["slq"] + g["llq"] + 1.0)
    P = pd.DataFrame(closes).sort_index()
    F = pd.DataFrame(funds).sort_index()
    L = pd.DataFrame(liqs).sort_index()
    # Causal 4H returns; signal at close of bar t, execute rebalance on NEXT 4H bar open~close (= t+1 return!) minus turnover*10bp!
    R1 = P.pct_change().clip(-0.35, 0.35)
    # Signal 1: 24h (6 bars) Short-Term Reversal (-ret_6): Long beaten-down oversold, Short overextended pumps (vol-adjusted!)
    ret6 = P.pct_change(6)
    ret24 = P.pct_change(24)   # 4d momentum
    vol24 = R1.rolling(24).std().clip(lower=1e-4)
    rev_sig = -ret6 / vol24
    mom_sig = ret24 / vol24
    # Signal 3: Funding Carry + Mom Spread (Long low/neg funding + strong 4d mom, Short high crowding funding + weak)
    fz_xs = -F.sub(F.mean(axis=1), axis=0).div(F.std(axis=1).clip(lower=0.05), axis=0)
    liq_xs = -L  # Long assets flushed by longs, Short assets squeezed

    def run_xs(sig_df: pd.DataFrame, nm: str, k_hold: int = 1) -> None:
        # Rank cross-sectionally at t, hold equal-vol weight top-N long vs bottom-N short on shifted R1 (causal t+1!)
        # Rebalance every k_hold 4h bars to keep turnover low!
        weights = pd.DataFrame(0.0, index=sig_df.index, columns=sig_df.columns)
        inv_vol = (1.0 / vol24).clip(upper=200.0)
        ts_arr = sig_df.index.to_numpy(np.int64)
        cur_w = np.zeros(len(sig_df.columns))
        cols = sig_df.columns
        for idx in range(30, len(ts_arr) - 1):
            if idx % k_hold == 0:
                row = sig_df.iloc[idx].dropna()
                if len(row) >= 12:
                    rk = row.sort_values()
                    n_side = max(3, len(rk) // 5)
                    shorts = rk.index[:n_side]; longs = rk.index[-n_side:]
                    w_new = pd.Series(0.0, index=cols)
                    iv_l = inv_vol.loc[ts_arr[idx], longs].fillna(1.0); iv_l /= iv_l.sum()
                    iv_s = inv_vol.loc[ts_arr[idx], shorts].fillna(1.0); iv_s /= iv_s.sum()
                    w_new[longs] = 0.5 * iv_l
                    w_new[shorts] = -0.5 * iv_s
                    cur_w = w_new.to_numpy()
            weights.iloc[idx + 1] = cur_w  # Strictly executed NEXT 4H bar!
        gross_ret = (weights * R1).sum(axis=1)
        turnover = weights.diff().abs().sum(axis=1)
        # 10bp two-way = 5bp one-way per notional traded
        net_10 = gross_ret - 0.0005 * turnover
        net_20 = gross_ret - 0.0010 * turnover
        df_r = pd.DataFrame({"ts": net_10.index, "r10": net_10.to_numpy(), "r20": net_20.to_numpy(), "day": net_10.index // 86400})
        df_r = df_r.iloc[32:]
        dm = df_r.groupby("day")["r10"].sum()
        dm20 = df_r.groupby("day")["r20"].sum()
        sh10 = dm.mean() / max(1e-9, dm.std(ddof=1)) * math.sqrt(365.0)
        sh20 = dm20.mean() / max(1e-9, dm20.std(ddof=1)) * math.sqrt(365.0)
        dsr = dsr_prob(dm.mean() / max(1e-9, dm.std(ddof=1)), len(dm), float(dm.skew()), float(dm.kurtosis() + 3.0), N_TRIALS)
        eq = (1.0 + dm).cumprod(); mdd = float((eq / eq.cummax() - 1.0).min() * 100.0)
        is_sh = df_r[df_r["ts"] < (split_val_ts if split_val_ts else split_ts)].groupby("day")["r10"].sum()
        oo_df = df_r[df_r["ts"] >= split_ts + PURGE_SEC].groupby("day")["r10"].sum()
        va_str = ""
        if split_val_ts:
            va_d = df_r[(df_r["ts"] >= split_val_ts + PURGE_SEC) & (df_r["ts"] < split_ts)].groupby("day")["r10"].sum()
            va_str = f" VAL_Sh={va_d.mean()/max(1e-9,va_d.std())*math.sqrt(365):+.2f}"
        print(f"  {nm:28s} (hold={k_hold*4:2d}h) | AnnRet={dm.mean()*365*100:+6.1f}% MDD={mdd:6.1f}% Sh10={sh10:+.2f} Sh20={sh20:+.2f} DSR={dsr:.2f} | IS_Sh={is_sh.mean()/max(1e-9,is_sh.std())*math.sqrt(365):+.2f}{va_str} OOS_Sh={oo_df.mean()/max(1e-9,oo_df.std())*math.sqrt(365):+.2f} OOS_Ret={oo_df.sum()*100:+.1f}%", flush=True)

    run_xs(rev_sig, "XS_SHORT_TERM_REV_24H", k_hold=3)   # 12h hold
    run_xs(rev_sig, "XS_SHORT_TERM_REV_24H", k_hold=6)   # 24h hold
    run_xs(mom_sig, "XS_MOMENTUM_4D", k_hold=6)          # 24h hold
    run_xs(mom_sig, "XS_MOMENTUM_4D", k_hold=12)         # 48h hold
    run_xs(fz_xs, "XS_FUNDING_SPREAD", k_hold=6)
    run_xs(fz_xs + 0.5 * mom_sig, "XS_FUND_PLUS_MOM", k_hold=6)
    run_xs(liq_xs, "XS_LIQ_IMB_CONTRARIAN", k_hold=3)


def main() -> None:
    print("=== LOADING 5.2Y MULTI-CYCLE ARCHIVE (33 ASSETS) ===", flush=True)
    raw_5y = {}
    for p in sorted(glob.glob(str(TLD_DIR / "*.parquet"))):
        d = pd.read_parquet(p)
        if "qvol" in d.columns and "ts" in d.columns and len(d) >= 5000:
            raw_5y[Path(p).stem] = d.sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    btc_5y = fast_btc_ctx(raw_5y)
    assets_5y = [fast_prep_5y(df, sym=s, btc_map=btc_5y) for s, df in sorted(raw_5y.items())]
    print(f"Loaded {len(assets_5y)} 5.2Y assets.", flush=True)

    def _c_r0b(a, wi, ci):
        if (a["cl"][ci] - a["lo"][ci]) / max(1e-12, a["hi"][ci] - a["lo"][ci]) <= 0.18:
            return False
        if a["sym"] != "BTC" and np.isfinite(a["btc_r30"][ci]) and a["btc_r30"][ci] > 0.8:
            return False
        return True

    print("\n=== ARCHIVE C (5.2Y): REVERSAL + CONTINUATION + HURST + TOP_LS + FOOTPRINT (IS<2025 / VAL=2025 / OOS=2026) ===", flush=True)
    specs_5y = [
        ("5Y_S_REV_C6_BASE", "short", lambda a: (a["sz"] > 1.75) & (a["cl"] < a["e233"]) & (a["vz"] >= 1.5) & ((~np.isfinite(a["fbp"])) | (a["fbp"] >= 0.0)) & (a["d_vsd"] > 0) & (a["cl"] > a["d_vw"]) & (a["hi"] >= a["d_vw"] + 1.1 * a["d_vsd"]) & ~((np.isfinite(a["mkt_imb_24h"])) & (a["mkt_imb_24h"] > 0.30)), "bos", _c_r0b, dict(tp_r=6.0, use_chand=True, max_hold=240)),
        ("5Y_S_REV_MKT_ROLL4H", "short", lambda a: (a["sz"] > 1.75) & (a["vz"] >= 1.5) & ((~np.isfinite(a["fbp"])) | (a["fbp"] >= 0.0)) & (a["cl"] < a["e233"]) & (a["d_vsd"] > 0) & (a["hi"] >= a["d_vw"] + 1.1 * a["d_vsd"]) & ((a["mkt_imb_24h"] <= 0.30) | ((a["mkt_imb_24h"] > 0.30) & (a["mkt_imb_4h"] <= 0.15))), "bos", _c_r0b, dict(tp_r=6.0, use_chand=True, max_hold=240)),
        ("5Y_S_REV_FUNDZ_BEAR", "short", lambda a: (a["fz"] >= 1.5) & (a["vz"] >= 1.5) & (a["cl"] < a["e233"]) & (a["d_vsd"] > 0) & (a["hi"] >= a["d_vw"] + 1.1 * a["d_vsd"]), "bos", _c_r0b, dict(tp_r=6.0, use_chand=True, max_hold=240)),
        ("5Y_S_REV_HURST_LO", "short", lambda a: (a["sz"] > 1.75) & (a["hurst"] < 0.50) & (a["vz"] >= 1.5) & ((~np.isfinite(a["fbp"])) | (a["fbp"] >= 0.0)) & (a["d_vsd"] > 0) & (a["hi"] >= a["d_vw"] + 1.1 * a["d_vsd"]), "bos", _c_r0b, dict(tp_r=6.0, use_chand=True, max_hold=240)),
        ("5Y_S_REV_TOPLS_TOP", "short", lambda a: (a["sz"] >= 1.75) & (a["w_pct"] >= 1.5) & (a["d_top_4h"] < 0) & (a["d_oi_4h"] > 0) & (a["d_vsd"] > 0) & (a["hi"] >= a["d_vw"] + 1.1 * a["d_vsd"]), "bos", None, dict(tp_r=4.0, use_chand=True, max_hold=144)),
        ("5Y_S_FP_DIV_TRAP_BR", "short", lambda a: (a["cl"] < a["e233"]) & (a["fp_div_s"] | a["fp_abs_s"]) & (a["vz"] >= 1.5) & (a["w_pct"] >= 1.0), "bos", None, dict(tp_r=6.0, use_chand=True, max_hold=240)),
        ("5Y_S_FP_ALLTREND_BEAR", "short", lambda a: (a["fp_div_s"] | a["fp_abs_s"]) & (a["vz"] >= 1.5) & (a["w_pct"] >= 2.0) & (a["hurst"] < 0.52), "bos", None, dict(tp_r=6.0, use_chand=True, max_hold=240)),
        ("5Y_L_REV_CT_BASE_12H", "long", lambda a: (a["btc_flush"] == 1) & (a["lz"] > 3.0) & (a["vz"] >= 1.0) & (a["cl"] < a["e233"]) & (a["d_vsd"] > 0) & (a["lo"] <= a["d_vw"] - 2.0 * a["d_vsd"]) & (a["cl"] < a["d_vw"]), "bos", None, dict(tp_r=2.0, use_chand=False, pre_rungs=((1.0, 0.05),), max_hold=24)),
        ("5Y_L_REV_TOPLS_DIP", "long", lambda a: (a["lz"] >= 2.0) & (a["w_pct"] <= -2.0) & (a["d_top_4h"] > 0) & (a["d_oi_4h"] > 0), "bos", None, dict(tp_r=4.0, use_chand=True, pre_rungs=((1.25, 0.05),), max_hold=96)),
        ("5Y_L_FP_DIV_ABS_WVW", "long", lambda a: (a["fp_div_b"] | a["fp_abs_b"]) & (a["vz"] >= 1.5) & (a["w_pct"] <= -2.0) & (a["d_vsd"] > 0) & (a["lo"] <= a["d_vw"] - 1.1 * a["d_vsd"]), "bos", None, dict(tp_r=4.0, use_chand=True, pre_rungs=((1.25, 0.05),), max_hold=96)),
        ("5Y_L_CONT_HURST_HI_PB", "long", lambda a: (a["cl"] > a["e233"]) & (a["hurst"] > 0.52) & (a["lz"] >= 1.5) & (a["vz"] >= 1.0) & (a["d_vsd"] > 0) & (a["lo"] <= a["d_vw"] - 1.1 * a["d_vsd"]), "bos", None, dict(tp_r=6.0, use_chand=True, max_hold=240)),
        ("5Y_S_CONT_BEAR_LLIQ", "short", lambda a: (a["cl"] < a["e233"]) & (a["lz"] >= 1.75) & (a["w_pct"] > -1.5) & (a["mkt_imb_4h"] <= -0.20), "bos", None, dict(tp_r=6.0, use_chand=True, max_hold=240)),
    ]
    for nm, sd, mf, cm, exf, kw in specs_5y:
        print_row(eval_strategy_bos(assets_5y, name=nm, side=sd, mask_fn=mf, confirm_mode=cm, confirm_extra_fn=exf, split_ts=TS_5Y_OOS, split_val_ts=TS_5Y_VAL, **kw))

    test_4h_trend_breakout(raw_5y, label="5.2Y 33 ASSETS", split_ts=TS_5Y_OOS, split_val_ts=TS_5Y_VAL, cap=6)
    test_cross_sectional_pairs(raw_5y, label="5.2Y 27 CRYPTO", split_ts=TS_5Y_OOS, split_val_ts=TS_5Y_VAL)

    print("\n=== LOADING 542D 48 LIVE :3058 ASSETS FOR ROUND 2 CLASS A+B+HURST ===", flush=True)
    raw_542 = {Path(p).name.replace("_m30.parquet", ""): pd.read_parquet(p).sort_values("ts").drop_duplicates("ts").reset_index(drop=True) for p in sorted(glob.glob(str(LIQ_DIR / "*_m30.parquet")))}
    test_4h_trend_breakout(raw_542, label="542D 48 ASSETS", split_ts=TS_542_SPLIT, cap=6)
    test_cross_sectional_pairs(raw_542, label="542D 35 CRYPTO", split_ts=TS_542_SPLIT)


if __name__ == "__main__":
    main()

"""Orthogonal Multi-Family Strategy Scanner (48 Assets, Real CoinGlass Data, Zero Fib).

Tests genuinely different, non-Fib alpha families on our already-downloaded CoinGlass panels:
  1. Market-Neutral Cross-Sectional Funding Carry (price + exact 8h funding vs price-only)
  2. Market-Neutral Cross-Sectional Momentum (3d/7d) & Short-Term Reversal (12h/24h/48h)
  3. Market-Neutral OI + Funding Crowding Divergence
  4. Spot vs Futures Taker Delta Imbalance (30 Crypto assets — market-neutral + directional)
  5. Market-Neutral Liquidation Exhaustion / Squeeze Ratio
  6. Two-Sided Volatility Squeeze Breakout (BB/ATR compression + Donchian + OI, L & S split)
  7. TradFi Overnight-to-NY-Session Reversal / Continuation (12 TradFi perps)

Strict anti-overfit controls:
  - Fully causal (signal computed at t, return measured t -> t+H; zero lookahead)
  - Reports BOTH 1x (8bp round-trip taker/maker blend) and 2x (16bp) cost-stressed net returns
  - Chronological split: IS = first 2/3, OOS = untouched final 1/3 (matching Fib360 T12 / T3)
  - Reports BTC beta, Long vs Short leg P&L, daily correlation vs live BASE(48), NW t-stat, DSR(M_total)
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import stats

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

DATA_DIR = REPO_ROOT / "historical_data" / "coinglass_real_90d"
OIFR_DIR = REPO_ROOT / "historical_data" / "coinglass_fib360"
SD_DIR = REPO_ROOT / "historical_data" / "coinglass_spot_delta"
OUT_JSON = OIFR_DIR / "new_alpha_hunt.json"

TRADFI_SYMS = {"XAU", "XAG", "PAXG", "QQQ", "TQQQ", "SPX", "SPCX", "NDX", "NVDA", "GOOGL", "INTC", "MSTR", "TSLA", "AAPL", "META", "MSFT", "AMZN", "AMD", "COIN", "NFLX", "AVGO", "TSM", "CRCL", "DRAM", "SNDK", "SOXL", "MU", "NBIS", "CL", "BZ", "WTI", "UKO"}


def load_panel():
    summ = json.loads((DATA_DIR / "backtest_summary.json").read_text(encoding="utf-8"))
    syms = list(summ["all48_syms"])
    cl_d, hi_d, lo_d, op_d, sl_d, ll_d, oi_d, fr_d, sd_d, fd_d, qv_d = ({} for _ in range(11))
    for s in syms:
        p30 = DATA_DIR / f"{s}_m30.parquet"
        if not p30.exists():
            continue
        df = pd.read_parquet(p30).sort_values("ts").drop_duplicates("ts").set_index("ts")
        cl_d[s] = df["close"].astype(float)
        hi_d[s] = df["high"].astype(float)
        lo_d[s] = df["low"].astype(float)
        op_d[s] = df["open"].astype(float)
        qv_d[s] = df["qvol"].astype(float)
        sl_d[s] = df["short_liq_usd"].astype(float)
        ll_d[s] = df["long_liq_usd"].astype(float)
        po = OIFR_DIR / f"{s}_oifr_m30.parquet"
        if po.exists():
            dfo = pd.read_parquet(po).sort_values("ts").drop_duplicates("ts").set_index("ts")
            oi_d[s] = dfo["oi_c"].astype(float)
            fr_d[s] = dfo["fr_c"].astype(float)
        ps = SD_DIR / f"{s}_m30.parquet"
        if ps.exists():
            dfs = pd.read_parquet(ps).sort_values("ts").drop_duplicates("ts").set_index("ts")
            sd_d[s] = dfs["spot_delta_usd"].astype(float)
            fd_d[s] = dfs["fut_delta_usd"].astype(float)

    cl = pd.DataFrame(cl_d).sort_index().ffill(limit=6)
    hi = pd.DataFrame(hi_d).reindex(cl.index).ffill(limit=6)
    lo = pd.DataFrame(lo_d).reindex(cl.index).ffill(limit=6)
    op = pd.DataFrame(op_d).reindex(cl.index).ffill(limit=6)
    qv = pd.DataFrame(qv_d).reindex(cl.index).fillna(0.0)
    sl = pd.DataFrame(sl_d).reindex(cl.index).fillna(0.0)
    ll = pd.DataFrame(ll_d).reindex(cl.index).fillna(0.0)
    oi = pd.DataFrame(oi_d).reindex(cl.index).ffill(limit=12)
    fr = pd.DataFrame(fr_d).reindex(cl.index).ffill(limit=16)
    sd = pd.DataFrame(sd_d).reindex(cl.index)
    fd = pd.DataFrame(fd_d).reindex(cl.index)
    # Keep common window where >= 40 assets have price
    good = cl.notna().sum(axis=1) >= 40
    return {
        "cl": cl[good], "hi": hi[good], "lo": lo[good], "op": op[good],
        "qv": qv[good], "sl": sl[good], "ll": ll[good],
        "oi": oi[good], "fr": fr[good], "sd": sd[good], "fd": fd[good],
    }


def _nw_tstat(x: np.ndarray, lag: int = 5) -> float:
    x = np.asarray(x, float)
    x = x[np.isfinite(x)]
    n = len(x)
    if n < 10:
        return 0.0
    m = x.mean()
    d = x - m
    g0 = np.dot(d, d) / n
    s = g0
    for l in range(1, min(lag, n - 1) + 1):
        gl = np.dot(d[l:], d[:-l]) / n
        s += 2.0 * (1.0 - l / (lag + 1.0)) * gl
    se = math.sqrt(max(1e-18, s / n))
    return float(m / se)


def eval_daily(name: str, dr: pd.Series, btc_dr: pd.Series, base_dr: pd.Series,
               t_q2_day: int, M: int, meta: dict | None = None,
               dr_long: pd.Series | None = None, dr_short: pd.Series | None = None,
               dr_2x: pd.Series | None = None):
    dr = dr.dropna()
    if len(dr) < 20 or dr.std(ddof=1) == 0:
        return None
    eq = (1.0 + dr).cumprod()
    pk = eq.cummax()
    dd = (eq / pk - 1.0)
    mdd_pct = float(-dd.min() * 100.0)
    tot_pct = float((eq.iloc[-1] - 1.0) * 100.0)
    sum_pct = float(dr.sum() * 100.0)
    sr_d = float(dr.mean() / dr.std(ddof=1))
    sh = sr_d * math.sqrt(365)
    t_nw = _nw_tstat(dr.to_numpy(float), lag=5)
    sk = float(stats.skew(dr)); ku = float(stats.kurtosis(dr, fisher=False)); emc = 0.5772156649
    sr0 = ((1 - emc) * stats.norm.ppf(1 - 1.0 / M) + emc * stats.norm.ppf(1 - 1.0 / (M * math.e))) / math.sqrt(len(dr))
    denom = math.sqrt(max(1e-9, 1 - sk * sr_d + ((ku - 1) / 4.0) * sr_d * sr_d))
    dsr = float(stats.norm.cdf((sr_d - sr0) * math.sqrt(len(dr) - 1) / denom))

    is_s = dr[dr.index <= t_q2_day]
    oos_s = dr[dr.index > t_q2_day]
    is_pct = float(is_s.sum() * 100.0)
    oos_pct = float(oos_s.sum() * 100.0)
    oos_sh = float(oos_s.mean() / oos_s.std(ddof=1) * math.sqrt(365)) if len(oos_s) > 5 and oos_s.std(ddof=1) > 0 else 0.0

    # BTC beta & correlation vs BASE(48)
    j = pd.concat([dr.rename("s"), btc_dr.rename("b"), base_dr.rename("base")], axis=1).dropna()
    beta = float(np.cov(j["s"], j["b"])[0, 1] / max(1e-12, np.var(j["b"]))) if len(j) > 10 else 0.0
    corr_base = float(j["s"].corr(j["base"])) if len(j) > 10 and j["base"].std() > 0 else 0.0

    tot_2x = float(dr_2x.dropna().sum() * 100.0) if dr_2x is not None else np.nan
    l_pct = float(dr_long.dropna().sum() * 100.0) if dr_long is not None else np.nan
    s_pct = float(dr_short.dropna().sum() * 100.0) if dr_short is not None else np.nan
    ret_dd = sum_pct / max(0.01, mdd_pct)
    rec = dict(
        name=name, days=len(dr), sum_pct=round(sum_pct, 2), cmp_pct=round(tot_pct, 2),
        mdd_pct=round(mdd_pct, 2), rdd=round(ret_dd, 2), sh=round(sh, 2), t_nw=round(t_nw, 2),
        dsr=round(dsr, 3), is_pct=round(is_pct, 2), oos_pct=round(oos_pct, 2), oos_sh=round(oos_sh, 2),
        cost2x_pct=round(tot_2x, 2) if np.isfinite(tot_2x) else None,
        long_pct=round(l_pct, 2) if np.isfinite(l_pct) else None,
        short_pct=round(s_pct, 2) if np.isfinite(s_pct) else None,
        btc_beta=round(beta, 2), corr_base=round(corr_base, 2),
        wr_d=round(float((dr > 0).mean() * 100), 1),
    )
    if meta:
        rec.update(meta)
    return rec


def run_cs_ls(score: pd.DataFrame, cl: pd.DataFrame, fr: pd.DataFrame | None, cols: list[str],
              rebal_bars: int, k: int, fee_rt_bps: float = 8.0, include_funding: bool = False,
              min_names: int = 12, fr_is_pct: bool = False, inv_vol: pd.DataFrame | None = None):
    """Strictly causal cross-sectional dollar-neutral L/S.
    Gross exposure = 1.0 (0.5 Long + 0.5 Short). Fee charged per turnover side.
    Returns (daily_tot, daily_long, daily_short, avg_turnover_per_day).
    """
    sc = score[cols]
    px = cl[cols]
    ret = px.pct_change().fillna(0.0).clip(-0.35, 0.35)
    ts_idx = px.index.to_numpy(np.int64)
    n = len(px)
    fr_m = (fr[cols].fillna(0.0) / (100.0 if fr_is_pct else 1.0)).to_numpy(float) if (include_funding and fr is not None) else None
    sc_m = sc.to_numpy(float)
    r_m = ret.to_numpy(float)
    iv_m = inv_vol[cols].to_numpy(float) if inv_vol is not None else None

    w_prev = np.zeros(len(cols), float)
    pnl_l = np.zeros(n, float)
    pnl_s = np.zeros(n, float)
    to_tot = 0.0
    rebal_cnt = 0

    for i in range(1, n):
        # Realize bar i return on weights decided at close of bar i-1 (STRICTLY CAUSAL!)
        long_mask = w_prev > 0
        short_mask = w_prev < 0
        pl = float(np.dot(w_prev[long_mask], r_m[i, long_mask]))
        ps = float(np.dot(w_prev[short_mask], r_m[i, short_mask]))
        # Funding cashflow at 8h boundaries (00:00, 08:00, 16:00 UTC)
        if fr_m is not None and (ts_idx[i] % 28800 == 0):
            # Positive funding => Long pays fr, Short receives fr => -w * fr
            pl += float(-np.dot(w_prev[long_mask], fr_m[i, long_mask]))
            ps += float(-np.dot(w_prev[short_mask], fr_m[i, short_mask]))
        pnl_l[i] = pl
        pnl_s[i] = ps

        if i % rebal_bars == 0:
            row = sc_m[i]
            ok = np.isfinite(row) & np.isfinite(px.iloc[i].to_numpy(float))
            if int(ok.sum()) >= max(min_names, 2 * k + 2):
                idx = np.where(ok)[0]
                order = idx[np.argsort(row[idx])]  # ascending
                lo_i = order[:k]       # lowest score -> SHORT
                hi_i = order[-k:]      # highest score -> LONG
                w_new = np.zeros(len(cols), float)
                if iv_m is not None:
                    iv_hi = np.clip(iv_m[i, hi_i], 1e-6, None); iv_hi = np.nan_to_num(iv_hi, nan=1.0)
                    iv_lo = np.clip(iv_m[i, lo_i], 1e-6, None); iv_lo = np.nan_to_num(iv_lo, nan=1.0)
                    w_new[hi_i] = 0.5 * iv_hi / iv_hi.sum()
                    w_new[lo_i] = -0.5 * iv_lo / iv_lo.sum()
                else:
                    w_new[hi_i] = 0.5 / k
                    w_new[lo_i] = -0.5 / k
                # Turnover = sum(|w_new - w_prev|); half-round-trip fee = fee_rt_bps / 2 per dollar traded
                turn = float(np.abs(w_new - w_prev).sum())
                fee = turn * (fee_rt_bps * 0.5 / 10000.0)
                pnl_l[i] -= fee * 0.5
                pnl_s[i] -= fee * 0.5
                to_tot += turn
                rebal_cnt += 1
                w_prev = w_new

    days = ts_idx // 86400
    dl = pd.Series(pnl_l, index=days).groupby(level=0).sum()
    ds = pd.Series(pnl_s, index=days).groupby(level=0).sum()
    dt = dl + ds
    avg_to = to_tot / max(1, len(dt))
    return dt, dl, ds, round(avg_to, 2)


def run_squeeze_two_sided(p: dict, cols: list[str], bb_win: int = 48, pct_win: int = 672,
                          pct_thr: float = 0.20, use_oi: bool = True, sl_atr: float = 2.0,
                          tp_r: float = 4.0, fee_bps: float = 4.0):
    """Symmetric TWO-SIDED volatility squeeze breakout (LONG + SHORT), zero Fib, zero 4H E233 bias."""
    from coinglass_live_3058.store import compute_chand_trail
    cl_df, hi_df, lo_df, oi_df = p["cl"], p["hi"], p["lo"], p["oi"]
    ts_all = cl_df.index.to_numpy(np.int64)
    days_all = sorted({int(t // 86400) for t in ts_all})
    di = {d: j for j, d in enumerate(days_all)}
    pnl_l = np.zeros(len(days_all), float)
    pnl_s = np.zeros(len(days_all), float)
    n_l = n_s = 0; w_l = w_s = 0

    for s in cols:
        c = cl_df[s].to_numpy(float); h = hi_df[s].to_numpy(float); l = lo_df[s].to_numpy(float)
        oi = oi_df[s].to_numpy(float) if s in oi_df.columns else np.full(len(c), np.nan)
        cs = pd.Series(c); hs = pd.Series(h); ls = pd.Series(l)
        tr = pd.concat([(hs - ls), (hs - cs.shift(1)).abs(), (ls - cs.shift(1)).abs()], axis=1).max(axis=1)
        atr = tr.rolling(14, min_periods=14).mean().to_numpy(float)
        bb_w = (4.0 * cs.rolling(bb_win, min_periods=bb_win).std() / cs.rolling(bb_win).mean().replace(0, np.nan))
        bb_p = bb_w.rolling(pct_win, min_periods=200).rank(pct=True).shift(1).to_numpy(float)
        don_hi = hs.rolling(bb_win, min_periods=bb_win).max().shift(1).to_numpy(float)
        don_lo = ls.rolling(bb_win, min_periods=bb_win).min().shift(1).to_numpy(float)
        oi_up = (pd.Series(oi).pct_change(4) > 0).to_numpy(bool)

        pos = None
        for i in range(max(pct_win // 3, 220), len(c)):
            px = c[i]; hh = h[i]; ll = l[i]; at = atr[i]
            if not (np.isfinite(px) and np.isfinite(at) and at > 0):
                continue
            if pos is not None:
                side, ent, slo, slc, tp, mxr, ei = pos
                risk = abs(ent - slo); is_s = side == "short"
                hit_sl = (hh >= slc) if is_s else (ll <= slc)
                hit_tp = (ll <= tp) if is_s else (hh >= tp)
                timed = (i - ei) >= 96
                if hit_sl or hit_tp or timed:
                    ex = slc if hit_sl else (tp if hit_tp else px)
                    rr = (((ent - ex) if is_s else (ex - ent)) / risk) - (fee_bps / 10000.0) * ent / risk
                    # Scale each trade at 0.25% equity risk for % series parity
                    ret_pct = rr * 0.0025
                    d_i = di[int(ts_all[ei]) // 86400]
                    if is_s:
                        pnl_s[d_i] += ret_pct; n_s += 1; w_s += int(rr > 0)
                    else:
                        pnl_l[d_i] += ret_pct; n_l += 1; w_l += int(rr > 0)
                    pos = None
                else:
                    slc, mxr, _, _ = compute_chand_trail(side=side, entry_px=ent, sl_orig=slo, sl_cur=slc, fav_px=(ll if is_s else hh), atr=at, max_r_seen=mxr, cur_px=px)
                    pos = (side, ent, slo, slc, tp, mxr, ei)
                continue

            if not (np.isfinite(bb_p[i]) and bb_p[i] <= pct_thr and np.isfinite(don_hi[i])):
                continue
            if use_oi and not oi_up[i]:
                continue
            sd = sl_atr * at
            if px > don_hi[i]:
                pos = ("long", px, px - sd, px - sd, px + tp_r * sd, 0.0, i)
            elif px < don_lo[i]:
                pos = ("short", px, px + sd, px + sd, px - tp_r * sd, 0.0, i)

    dl = pd.Series(pnl_l, index=days_all)
    ds = pd.Series(pnl_s, index=days_all)
    return dl + ds, dl, ds, {"nL": n_l, "wL": round(100 * w_l / max(1, n_l), 1), "nS": n_s, "wS": round(100 * w_s / max(1, n_s), 1)}


def run_tradfi_session(p: dict, cols: list[str], mode: str = "fade", fee_rt_bps: float = 8.0):
    """TradFi Overnight (00:00->13:30 UTC) vs NY Cash Session (13:30->20:30 UTC)."""
    cl = p["cl"][cols]
    dts = pd.to_datetime(cl.index.to_numpy(np.int64), unit="s", utc=True)
    hm = dts.hour * 60 + dts.minute
    day_arr = cl.index.to_numpy(np.int64) // 86400
    u_days = sorted(set(day_arr))
    pnl = {}
    for d in u_days:
        m = day_arr == d
        sub = cl.iloc[m]
        hm_s = hm[m]
        # 00:00, 13:30, 20:30
        i0 = np.where(hm_s == 0)[0]
        i1 = np.where(hm_s == 13 * 60 + 30)[0]
        i2 = np.where(hm_s == 20 * 60 + 30)[0]
        if not (len(i0) and len(i1) and len(i2)):
            continue
        p0 = sub.iloc[i0[0]]; p1 = sub.iloc[i1[0]]; p2 = sub.iloc[i2[0]]
        ov = (p1 / p0 - 1.0)
        ny = (p2 / p1 - 1.0)
        ok = ov.notna() & ny.notna() & ov.abs().gt(0.002)
        if ok.sum() < 4:
            continue
        sgn = -np.sign(ov[ok]) if mode == "fade" else np.sign(ov[ok])
        gross = float((sgn * ny[ok]).mean())
        pnl[int(d)] = gross - (fee_rt_bps / 10000.0)
    return pd.Series(pnl).sort_index()


def main() -> None:
    p = load_panel()
    cl, hi, lo, op, sl, ll, oi, fr, sd, fd = p["cl"], p["hi"], p["lo"], p["op"], p["sl"], p["ll"], p["oi"], p["fr"], p["sd"], p["fd"]
    all_cols = list(cl.columns)
    crypto_cols = [c for c in all_cols if c not in TRADFI_SYMS]
    tradfi_cols = [c for c in all_cols if c in TRADFI_SYMS]
    sd_cols = [c for c in all_cols if c in sd.columns and sd[c].notna().sum() > 500]
    days_idx = cl.index.to_numpy(np.int64) // 86400
    t_q2_day = int(np.percentile(days_idx, 66.7))
    print(f"PANEL: {len(cl)} bars ({pd.to_datetime(cl.index[0],unit='s',utc=True).strftime('%Y-%m-%d')}..{pd.to_datetime(cl.index[-1],unit='s',utc=True).strftime('%Y-%m-%d')}) | ALL={len(all_cols)} CRYPTO={len(crypto_cols)} TRADFI={len(tradfi_cols)} SD={len(sd_cols)}")

    # Verify exact funding rate units!
    fr_vals = fr.to_numpy(float)
    fr_fin = fr_vals[np.isfinite(fr_vals)]
    fr_med_abs = float(np.median(np.abs(fr_fin)))
    fr_p95_abs = float(np.percentile(np.abs(fr_fin), 95))
    # Typical BTC 8h funding is ~0.0001 (fraction) or ~0.01 (%). If median |fr| > 0.002 it's %!
    fr_is_pct = fr_med_abs > 0.0015
    print(f"FUNDING UNIT CHECK: median|fr|={fr_med_abs:.6f}, p95|fr|={fr_p95_abs:.6f}, p99|fr|={np.percentile(np.abs(fr_fin),99):.6f} => fr_is_pct={fr_is_pct}")

    # Load BASE(48) daily return proxy (at 0.25% risk per trade, matching Squeeze for fair Sharpe/corr comparison)
    from research.fib360_edge_study import load_all
    from research.fib360_final_pass import _add_extra_levels, collect_base
    assets = load_all(); _add_extra_levels(assets); base_full = collect_base(assets)
    base_dr_map: dict[int, float] = {}
    for et, _, _, r, _ in base_full:
        d = int(et // 86400)
        base_dr_map[d] = base_dr_map.get(d, 0.0) + r * 0.0025
    base_dr = pd.Series(base_dr_map).sort_index()
    btc_ret_d = cl["BTC"].pct_change().fillna(0.0).groupby(days_idx).sum()

    # Precompute causal rolling features
    vol_48 = cl.pct_change().rolling(96, min_periods=24).std()
    inv_vol = 1.0 / vol_48.replace(0, np.nan)
    fr_24 = fr.rolling(48, min_periods=12).mean()
    fr_72 = fr.rolling(144, min_periods=24).mean()
    ret_12h = cl.pct_change(24)
    ret_24h = cl.pct_change(48)
    ret_3d = cl.pct_change(144)
    ret_7d = cl.pct_change(336)
    mom_3d_va = ret_3d / vol_48.replace(0, np.nan)
    mom_7d_va = ret_7d / vol_48.replace(0, np.nan)
    oi_chg_24 = oi.pct_change(48).replace([np.inf, -np.inf], np.nan)
    # Cross-sectional z-scores
    def cs_z(df_):
        mu = df_.mean(axis=1); sd_ = df_.std(axis=1).replace(0, np.nan)
        return df_.sub(mu, axis=0).div(sd_, axis=0)

    crowd_sc = -(cs_z(fr_24) + 0.5 * cs_z(oi_chg_24))
    # Spot vs Futures taker delta (time-series z-score over 48h, averaged 12h/24h)
    def ts_z(df_, w=96):
        mu = df_.rolling(w, min_periods=24).mean()
        sg = df_.rolling(w, min_periods=24).std().replace(0, np.nan)
        return (df_ - mu) / sg
    sp_z_24 = ts_z(sd, 96).rolling(24, min_periods=6).mean() if len(sd_cols) else pd.DataFrame()
    fu_z_24 = ts_z(fd, 96).rolling(24, min_periods=6).mean() if len(sd_cols) else pd.DataFrame()
    sf_div = (sp_z_24 - fu_z_24) if len(sd_cols) else pd.DataFrame()
    # Liquidation flush vs squeeze ratio (24h rolling long_liq - short_liq normalized by qvol)
    qv_24 = p["qv"].rolling(48, min_periods=12).sum().replace(0, np.nan)
    liq_imb = ((ll.rolling(48, min_periods=12).sum() - sl.rolling(48, min_periods=12).sum()) / qv_24)

    results = []
    # List of CS L/S specs: (name, score_df, cols, rebal_bars, k, inc_fund, use_iv)
    cs_specs = [
        # 1. Funding Carry (Market-Neutral) — price+funding AND price-only!
        ("F1_FUND_CARRY_ALL_8h",     -fr_24,     all_cols,    16, 5, True,  False),
        ("F2_FUND_CARRY_ALL_24h",    -fr_24,     all_cols,    48, 5, True,  False),
        ("F3_FUND_CARRY_ALL_72h",    -fr_72,     all_cols,   144, 5, True,  False),
        ("F4_FUND_PRICEONLY_24h",    -fr_24,     all_cols,    48, 5, False, False),
        ("F5_FUND_CARRY_CR_24h",     -fr_24,     crypto_cols, 48, 5, True,  False),
        ("F6_FUND_CARRY_CR_72h_IV",  -fr_72,     crypto_cols,144, 5, True,  True),
        # 2. Cross-Sectional Momentum & Reversal (Market-Neutral)
        ("M1_CS_MOM_3d_ALL_24h",     mom_3d_va,  all_cols,    48, 5, True,  False),
        ("M2_CS_MOM_7d_ALL_72h",     mom_7d_va,  all_cols,   144, 5, True,  False),
        ("M3_CS_MOM_7d_CR_72h",      mom_7d_va,  crypto_cols,144, 5, True,  False),
        ("R1_CS_REV_12h_ALL_12h",    -ret_12h,   all_cols,    24, 5, True,  False),
        ("R2_CS_REV_24h_ALL_24h",    -ret_24h,   all_cols,    48, 5, True,  False),
        ("R3_CS_REV_24h_CR_24h",     -ret_24h,   crypto_cols, 48, 5, True,  False),
        # 3. OI + Funding Crowding Divergence (Market-Neutral)
        ("O1_CROWD_FR_OI_ALL_24h",   crowd_sc,   all_cols,    48, 5, True,  False),
        ("O2_CROWD_FR_OI_CR_72h",    crowd_sc,   crypto_cols,144, 5, True,  False),
        # 4. Spot vs Futures Taker Delta (30 Crypto — Market-Neutral)
        ("D1_SPOT_GT_FUT_24h",       sf_div,     sd_cols,     48, 4, True,  False),
        ("D2_SPOT_GT_FUT_72h",       sf_div,     sd_cols,    144, 4, True,  False),
        ("D3_SPOT_LEAD_24h",         sp_z_24,    sd_cols,     48, 4, True,  False),
        ("D4_FUT_FADE_24h",          -fu_z_24,   sd_cols,     48, 4, True,  False),
        # 5. Liquidation Imbalance Mean-Reversion (buy washed-out long-liq, short squeezed short-liq) & Momentum
        ("L1_LIQ_MR_ALL_24h",        liq_imb,    all_cols,    48, 5, True,  False),
        ("L2_LIQ_MOM_ALL_24h",       -liq_imb,   all_cols,    48, 5, True,  False),
        ("L3_LIQ_MOM_CR_72h",        -liq_imb,   crypto_cols,144, 5, True,  False),
        # Combo: Funding Carry + Cross-Sectional Momentum (classic quant dual factor!)
        ("C1_DUAL_FUND+MOM_ALL_72h", -cs_z(fr_72) + cs_z(mom_7d_va), all_cols, 144, 5, True, False),
        ("C2_DUAL_FUND+REV_CR_24h",  -cs_z(fr_24) - cs_z(ret_24h), crypto_cols, 48, 5, True, False),
        ("C3_DUAL_FUND+MOM_CR_72h",  -cs_z(fr_72) + cs_z(mom_7d_va), crypto_cols, 144, 5, True, True),
    ]
    M_TOT = len(cs_specs) + 4  # + squeeze variants + tradfi session
    for nm, sc, cols, rb, k, inf, uiv in cs_specs:
        dt, dl, ds, to = run_cs_ls(sc, cl, fr, cols, rb, k, fee_rt_bps=8.0, include_funding=inf, fr_is_pct=fr_is_pct, inv_vol=(inv_vol if uiv else None))
        dt2, _, _, _ = run_cs_ls(sc, cl, fr, cols, rb, k, fee_rt_bps=16.0, include_funding=inf, fr_is_pct=fr_is_pct, inv_vol=(inv_vol if uiv else None))
        rec = eval_daily(nm, dt, btc_ret_d, base_dr, t_q2_day, M_TOT, meta={"turn_d": to}, dr_long=dl, dr_short=ds, dr_2x=dt2)
        if rec:
            results.append(rec)

    # 6. Two-Sided Volatility Squeeze Breakout (L + S symmetric)
    for nm, uoi in [("S1_SQUEEZE_2S_OI_ALL", True), ("S2_SQUEEZE_2S_NOOI_ALL", False)]:
        dt, dl, ds, meta = run_squeeze_two_sided(p, all_cols, use_oi=uoi, fee_bps=4.0)
        dt2, _, _, _ = run_squeeze_two_sided(p, all_cols, use_oi=uoi, fee_bps=8.0)
        rec = eval_daily(nm, dt, btc_ret_d, base_dr, t_q2_day, M_TOT, meta=meta, dr_long=dl, dr_short=ds, dr_2x=dt2)
        if rec:
            results.append(rec)

    # 7. TradFi Overnight -> NY Cash Session (12 TradFi perps)
    for nm, md in [("T1_TRADFI_OV_FADE_NY", "fade"), ("T2_TRADFI_OV_CONT_NY", "cont")]:
        dt = run_tradfi_session(p, tradfi_cols, mode=md, fee_rt_bps=8.0)
        dt2 = run_tradfi_session(p, tradfi_cols, mode=md, fee_rt_bps=16.0)
        rec = eval_daily(nm, dt, btc_ret_d, base_dr, t_q2_day, M_TOT, dr_2x=dt2)
        if rec:
            results.append(rec)

    # Reference BASE(48) row
    b_rec = eval_daily("REF_BASE48_LIVE", base_dr, btc_ret_d, base_dr, t_q2_day, M_TOT)

    print(f"\nREF BASE(48) (0.25% risk/tr): sum={b_rec['sum_pct']:+.2f}% MDD={b_rec['mdd_pct']:.2f}% R/DD={b_rec['rdd']:.2f} Sh={b_rec['sh']:+.2f} tNW={b_rec['t_nw']:+.2f} DSR={b_rec['dsr']:.3f} IS={b_rec['is_pct']:+.2f}% OOS={b_rec['oos_pct']:+.2f}% beta={b_rec['btc_beta']:+.2f}")
    print(f"\n{'NAME':26s} | {'Sum%':6s} {'MDD%':5s} {'R/DD':5s} {'Sh':5s} {'tNW':5s} {'DSR':5s} | {'IS%':6s} {'OOS%':6s} {'oSh':5s} | {'16bp%':6s} {'L%':6s} {'S%':6s} | {'beta':5s} {'cBASE':5s}")
    print("-" * 138)
    for r in sorted(results, key=lambda x: x["sh"], reverse=True):
        lp = f"{r['long_pct']:+6.1f}" if r["long_pct"] is not None else "   n/a"
        sp = f"{r['short_pct']:+6.1f}" if r["short_pct"] is not None else "   n/a"
        c2 = f"{r['cost2x_pct']:+6.1f}" if r["cost2x_pct"] is not None else "   n/a"
        print(f"{r['name']:26s} | {r['sum_pct']:+6.1f} {r['mdd_pct']:5.1f} {r['rdd']:5.2f} {r['sh']:+5.2f} {r['t_nw']:+5.2f} {r['dsr']:5.3f} | {r['is_pct']:+6.1f} {r['oos_pct']:+6.1f} {r['oos_sh']:+5.2f} | {c2} {lp} {sp} | {r['btc_beta']:+5.2f} {r['corr_base']:+5.2f}")

    # Strict winners: OOS > 0, cost2x > 0, Sh >= 1.5, DSR >= 0.50, |corr_base| <= 0.45 (genuinely uncorrelated!)
    winners = [r for r in results if r["oos_pct"] > 0 and (r["cost2x_pct"] or -1) > 0 and r["sh"] >= 1.5 and r["dsr"] >= 0.50 and abs(r["corr_base"]) <= 0.45]
    print(f"\n=== GENUINE UNCORRELATED WINNERS (OOS>0, 16bp>0, Sh>=1.5, DSR>=0.50, |corrBASE|<=0.45): {len(winners)}/{len(results)} ===")
    for w in winners:
        print(" ", w)

    OUT_JSON.write_text(json.dumps({"M_total": M_TOT, "fr_is_pct": fr_is_pct, "base_ref": b_rec, "results": results, "winners": winners}, indent=2), encoding="utf-8")
    print(f"SAVED {OUT_JSON}")


if __name__ == "__main__":
    main()

"""360-Degree Reverse-Engineering & BH-FDR Feature Discovery on Standalone Yellow/Blue Liq Breakouts (ALL33, 542d).

Strictly separate research (ZERO changes to live :3058 SP_SMA2200_30M_BOS_OI).
Pool: Yellow (short_liq_z>1.75 dom) close>H -> LONG | Blue (long_liq_z>1.75 dom) close<L -> SHORT,
      rng <= 2.0%, TTL <= 3 bars, no opposite break first.
Tests BOTH:
  1. Artifact-free BINARY-WIN (gross r > 0) Spearman + BH-FDR (q<=0.10) + same IS/OO sign scan across ~45 real features
     (geometry, liq intensity, vol_z, ATR compression, Donchian pos, OI changes, Spot/Fut CVD, Prem, Funding, L/S ratios,
      BTC flow/EMA/SMA, session UTC).
  2. Strict IS-only rule discovery -> evaluated on VA, OO, and Dec05-25 + quarterly check + 10bp & 20bp+0.15R stress
     for BOTH exact spike SL (<=2%), MIN_SL>=2% floor, and 3xATR30 SL (FIXED_2R & CHAND_3.25_TP8)!
"""
from __future__ import annotations

import math
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.ab_ema1597_vs_ema233 import TS_DEC05, TS_OOS, TS_VAL, PURGE
from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA14, EXTRA_OI_DIR, OV19
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.redteam_edge_proof_all33 import nw_hac_tstat
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, ema_dist_pct, fetch_pre_30m, sma_dist_pct
from research.test_30m_ema233_2r_trail_all33 import sim_mode

EXTRA6 = ("ARB", "ETC", "INJ", "OP", "SEI", "SUI")
OV25 = set(OV19) | set(EXTRA6)
ALL33 = list(OV19) + list(EXTRA14)


def bh_fdr(pvals: np.ndarray) -> np.ndarray:
    m = len(pvals)
    order = np.argsort(pvals)
    q = np.empty(m, dtype=float)
    prev = 1.0
    for i in range(m - 1, -1, -1):
        val = min(prev, pvals[order[i]] * m / (i + 1))
        q[order[i]] = val
        prev = val
    return q


def pack(sub: pd.DataFrame, all_days: np.ndarray, rc: str, rc4: str, rc20: str, xc: str, max_open: int = 8) -> dict[str, Any]:
    if len(sub) < 15:
        return {"n": len(sub), "wr": 0.0, "pf": 0.0, "t4": 0.0, "t10": 0.0, "t20": 0.0, "dd": 0.0, "sh": 0.0, "t": 0.0, "dsr": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0, "ex_q": 0}
    x = run_c6_portfolio(sub.dropna(subset=[rc]), rc, xc, max_open=max_open).sort_values(xc).reset_index(drop=True)
    r = x[rc].to_numpy(float); r4 = x[rc4].to_numpy(float); r20 = x[rc20].to_numpy(float)
    te = x["ts_entry"].to_numpy(np.int64); xd = x[xc].to_numpy(np.int64) // 86400
    cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
    pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())))
    dser = pd.Series(r).groupby(xd).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    sd = float(np.std(dser, ddof=1))
    sh = float(np.mean(dser) / sd * math.sqrt(365.0)) if sd > 0 else 0.0
    tnw, _ = nw_hac_tstat(dser, lags=7)
    _, dsr = deflated_sharpe(dser, m_trials=500)
    pq = pd.to_datetime(x[xc], unit="s", utc=True).dt.to_period("Q")
    q_pos = int((pd.Series(r).groupby(pq).sum() > 0).sum())
    return {
        "n": len(r), "wr": round(100.0 * (r > 0).mean(), 1), "pf": round(pf, 2),
        "t4": round(float(r4.sum()), 1), "t10": round(float(r.sum()), 1), "t20": round(float(r20.sum()), 1),
        "dd": round(dd, 1), "sh": round(sh, 2), "t": round(tnw, 2), "dsr": round(100.0 * dsr, 1),
        "is": round(float(r[te < TS_VAL].sum()), 1),
        "va": round(float(r[(te >= TS_VAL + PURGE) & (te < TS_OOS)].sum()), 1),
        "oo": round(float(r[(te >= TS_OOS + PURGE) & (te < TS_DEC05)].sum()), 1),
        "dc": round(float(r[te >= TS_DEC05].sum()), 1),
        "qp": f"{q_pos}/{pq.nunique()}",
    }


def main() -> None:
    print("Pre-seeding ALL33 & BTC context...", flush=True)
    pre_cl = {s: (build_pre_ov19(s)[1] if s in OV19 else fetch_pre_30m(s, max_bars=4000)[1]) for s in ALL33}
    btc_df = pd.read_parquet(CG_DIR / "BTC_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    bts = btc_df["ts"].to_numpy(np.int64); bcl = btc_df["close"].to_numpy(float)
    b_idx = {int(bts[i]): i for i in range(len(bts))}
    b_e233 = ema_dist_pct(pre_cl["BTC"], bcl, 233)
    b_s2200 = sma_dist_pct(pre_cl["BTC"], bcl, 2200)
    b_qv = pd.Series(btc_df["qvol"].to_numpy(float)); b_sqv = pd.Series(btc_df["spot_qvol"].to_numpy(float))
    b_fd = pd.Series(btc_df["fut_delta_usd"].to_numpy(float)); b_sd = pd.Series(btc_df["spot_delta_usd"].to_numpy(float))
    b_fcvd4h = (b_fd.rolling(8, min_periods=4).sum() / b_qv.rolling(8, min_periods=4).sum().replace(0, np.nan)).to_numpy() * 100
    b_scvd4h = (b_sd.rolling(8, min_periods=4).sum() / b_sqv.rolling(8, min_periods=4).sum().replace(0, np.nan)).to_numpy() * 100
    b_fcvd7d = (b_fd.rolling(336, min_periods=84).sum() / b_qv.rolling(336, min_periods=84).sum().replace(0, np.nan)).to_numpy() * 100
    b_scvd7d = (b_sd.rolling(336, min_periods=84).sum() / b_sqv.rolling(336, min_periods=84).sum().replace(0, np.nan)).to_numpy() * 100
    b_fcvd30d = (b_fd.rolling(1440, min_periods=360).sum() / b_qv.rolling(1440, min_periods=360).sum().replace(0, np.nan)).to_numpy() * 100
    b_scvd30d = (b_sd.rolling(1440, min_periods=360).sum() / b_sqv.rolling(1440, min_periods=360).sum().replace(0, np.nan)).to_numpy() * 100
    b_ret1d = pd.Series(bcl).pct_change(48).to_numpy() * 100
    b_ret7d = pd.Series(bcl).pct_change(336).to_numpy() * 100

    print("Extracting ALL33 tight yellow/blue breakout events with 40+ causal features...", flush=True)
    rows: list[dict[str, Any]] = []
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        sqv = df["spot_qvol"].to_numpy(float); fd = df["fut_delta_usd"].to_numpy(float); sd_ = df["spot_delta_usd"].to_numpy(float)
        prem = df["prem_close_bp"].to_numpy(float)
        fbp = df["fund_bp"].to_numpy(float) if "fund_bp" in df.columns else np.zeros(len(ts))
        oi = df["oi_usd"].to_numpy(float)
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        tls = df["top_ls"].to_numpy(float) if "top_ls" in df.columns else np.full(len(ts), np.nan)
        gls = df["global_ls"].to_numpy(float) if "global_ls" in df.columns else np.full(len(ts), np.nan)
        tkls = df["taker_ls"].to_numpy(float) if "taker_ls" in df.columns else np.full(len(ts), np.nan)

        atr = compute_atr14(hi, lo, cl)
        atrp = (pd.Series(atr).rolling(60, min_periods=20).rank(pct=True)).to_numpy()
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        # Rolling volume Z (log1p, 288b)
        lqv = np.log1p(np.maximum(0.0, qv))
        vz = ((lqv - pd.Series(lqv).rolling(288, min_periods=60).mean().shift(1).to_numpy())
              / pd.Series(lqv).rolling(288, min_periods=60).std().shift(1).replace(0, np.nan).to_numpy())
        s_fd = pd.Series(fd); s_sd = pd.Series(sd_); s_qv = pd.Series(qv); s_sqv = pd.Series(sqv)
        fimb1 = np.where(qv > 0, fd / qv, np.nan) * 100
        simb1 = np.where(sqv > 0, sd_ / sqv, np.nan) * 100
        fcvd4h = (s_fd.rolling(8, min_periods=4).sum() / s_qv.rolling(8, min_periods=4).sum().replace(0, np.nan)).to_numpy() * 100
        scvd4h = (s_sd.rolling(8, min_periods=4).sum() / s_sqv.rolling(8, min_periods=4).sum().replace(0, np.nan)).to_numpy() * 100
        fcvd1d = (s_fd.rolling(48, min_periods=12).sum() / s_qv.rolling(48, min_periods=12).sum().replace(0, np.nan)).to_numpy() * 100
        scvd1d = (s_sd.rolling(48, min_periods=12).sum() / s_sqv.rolling(48, min_periods=12).sum().replace(0, np.nan)).to_numpy() * 100
        fcvd7d = (s_fd.rolling(336, min_periods=84).sum() / s_qv.rolling(336, min_periods=84).sum().replace(0, np.nan)).to_numpy() * 100
        scvd7d = (s_sd.rolling(336, min_periods=84).sum() / s_sqv.rolling(336, min_periods=84).sum().replace(0, np.nan)).to_numpy() * 100
        oi_c1 = pd.Series(oi).pct_change(1).to_numpy() * 100
        oi_c4 = pd.Series(oi).pct_change(4).to_numpy() * 100
        oi_c1d = pd.Series(oi).pct_change(48).to_numpy() * 100
        oi_c7d = pd.Series(oi).pct_change(336).to_numpy() * 100
        hh24 = pd.Series(hi).rolling(48, min_periods=24).max().shift(1).to_numpy()
        ll24 = pd.Series(lo).rolling(48, min_periods=24).min().shift(1).to_numpy()
        hh7 = pd.Series(hi).rolling(336, min_periods=84).max().shift(1).to_numpy()
        ll7 = pd.Series(lo).rolling(336, min_periods=84).min().shift(1).to_numpy()
        a_e233 = ema_dist_pct(pre_cl[sym], cl, 233)
        a_s2200 = sma_dist_pct(pre_cl[sym], cl, 2200)
        dc = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1/14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1/14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))
        # 4h/1d momentum aligned
        ret1d = pd.Series(cl).pct_change(48).to_numpy() * 100
        ret7d = pd.Series(cl).pct_change(336).to_numpy() * 100

        sk = {"long": -1, "short": -1}
        for i in range(300, len(ts) - 8):
            for side, zval, dom_liq, opp_liq in (
                ("long", float(sz[i]) if np.isfinite(sz[i]) else -9.0, slq[i], llq[i]),
                ("short", float(lz[i]) if np.isfinite(lz[i]) else -9.0, llq[i], slq[i]),
            ):
                if i < sk[side] or zval <= 1.75 or not (dom_liq > opp_liq):
                    continue
                rng = hi[i] - lo[i]
                if rng <= 1e-12:
                    continue
                rng_pct = rng / max(1e-12, lo[i] if side == "long" else hi[i]) * 100.0
                if rng_pct > 2.0:
                    continue
                conf = -1; broken_opp = False
                for j in range(i + 1, min(len(ts) - 5, i + 4)):
                    if side == "long":
                        if cl[j] < lo[i]: broken_opp = True; break
                        if cl[j] > hi[i]: conf = j; break
                    else:
                        if cl[j] > hi[i]: broken_opp = True; break
                        if cl[j] < lo[i]: conf = j; break
                if conf < 0 or broken_opp or atr[conf] <= 0:
                    continue
                sk[side] = conf + 2
                tc = int(ts[conf]); bi = b_idx.get(tc)
                if bi is None:
                    continue
                sgn = 1.0 if side == "long" else -1.0
                ep = float(op[conf + 1]); at = float(atr[conf])
                slp = float(lo[i]) if side == "long" else float(hi[i])
                risk = (ep - slp) * sgn
                if risk <= 1e-12 or risk / ep * 100.0 > 2.5:
                    continue
                # 1. Exact spike SL (2R)
                r0, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=0.0)
                r4, xt = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=4.0)
                r10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=10.0)
                r20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=20.0, slip_r=0.15)
                # 2. 3xATR30 SL + CHAND_3.25_TP8 (same exit engine as live SP_SMA2200!)
                sl_a = ep - sgn * max(risk, 3.0 * at)
                ra4, xta = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a, at, "CHAND_3.25_TP8", rt_bp=4.0)
                ra10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a, at, "CHAND_3.25_TP8", rt_bp=10.0)
                ra20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a, at, "CHAND_3.25_TP8", rt_bp=20.0, slip_r=0.15)
                # 3. 3xATR30 SL + FIXED_2R
                rb4, xtb = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a, at, "FIXED_2R", rt_bp=4.0)
                rb10, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a, at, "FIXED_2R", rt_bp=10.0)
                rb20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a, at, "FIXED_2R", rt_bp=20.0, slip_r=0.15)

                hr_utc = (tc % 86400) // 3600
                dow = pd.to_datetime(tc, unit="s", utc=True).dayofweek
                dp24 = (cl[conf] - ll24[conf]) / (hh24[conf] - ll24[conf]) if hh24[conf] > ll24[conf] else np.nan
                dp7 = (cl[conf] - ll7[conf]) / (hh7[conf] - ll7[conf]) if hh7[conf] > ll7[conf] else np.nan
                cl_loc = (cl[i] - lo[i]) / rng
                brk_cl_pct = ((cl[conf] - hi[i]) / ep * 100.0) if side == "long" else ((lo[i] - cl[conf]) / ep * 100.0)
                rows.append({
                    "sym": sym, "side": side, "ts_entry": tc + 1800,
                    "r0": r0, "r4": r4, "r10": r10, "r20": r20, "xt": xt,
                    "ra4": ra4, "ra10": ra10, "ra20": ra20, "xta": xta,
                    "rb4": rb4, "rb10": rb10, "rb20": rb20, "xtb": xtb,
                    "win_gross": float(r0 > 0),
                    # Direction-aligned features (+ = aligned with breakout direction!)
                    "z": zval,
                    "liq_dom": dom_liq / max(1e-9, dom_liq + opp_liq),
                    "liq_qvol_bp": dom_liq / max(1e-9, qv[i]) * 10000.0,
                    "rng_pct": rng_pct,
                    "rng_atr": rng / max(1e-12, atr[i]),
                    "atrp_60": float(atrp[conf]),
                    "atr_pct": at / ep * 100.0,
                    "sp_body_al": sgn * (cl[i] - op[i]) / rng,
                    "sp_cl_loc_al": cl_loc if side == "long" else (1.0 - cl_loc),
                    "brk_bars": float(conf - i),
                    "brk_cl_pct": brk_cl_pct,
                    "vz_sp": float(vz[i]),
                    "vz_cf": float(vz[conf]),
                    "rsi_al": sgn * (float(rsi[conf]) - 50.0),
                    "dp24_al": dp24 if side == "long" else (1.0 - dp24),
                    "dp7_al": dp7 if side == "long" else (1.0 - dp7),
                    "a_e233_al": sgn * float(a_e233[conf]),
                    "a_s2200_al": sgn * float(a_s2200[conf]),
                    "b_e233_al": sgn * float(b_e233[bi]),
                    "b_s2200_al": sgn * float(b_s2200[bi]),
                    "a_ret1d_al": sgn * float(ret1d[conf]),
                    "a_ret7d_al": sgn * float(ret7d[conf]),
                    "b_ret1d_al": sgn * float(b_ret1d[bi]),
                    "b_ret7d_al": sgn * float(b_ret7d[bi]),
                    "fimb1_al": sgn * float(fimb1[i]),
                    "simb1_al": sgn * float(simb1[i]),
                    "sp_m_fu1_al": sgn * float(simb1[i] - fimb1[i]),
                    "fcvd4h_al": sgn * float(fcvd4h[i]),
                    "scvd4h_al": sgn * float(scvd4h[i]),
                    "sp_m_fu4h_al": sgn * float(scvd4h[i] - fcvd4h[i]),
                    "fcvd1d_al": sgn * float(fcvd1d[conf]),
                    "scvd1d_al": sgn * float(scvd1d[conf]),
                    "fcvd7d_al": sgn * float(fcvd7d[conf]),
                    "scvd7d_al": sgn * float(scvd7d[conf]),
                    "b_fcvd4h_al": sgn * float(b_fcvd4h[bi]),
                    "b_scvd4h_al": sgn * float(b_scvd4h[bi]),
                    "b_fcvd7d_al": sgn * float(b_fcvd7d[bi]),
                    "b_scvd7d_al": sgn * float(b_scvd7d[bi]),
                    "b_fcvd30d_al": sgn * float(b_fcvd30d[bi]),
                    "b_scvd30d_al": sgn * float(b_scvd30d[bi]),
                    "prem_sp_al": sgn * float(prem[i]),
                    "prem_cf_al": sgn * float(prem[conf]),
                    "fund_al": sgn * float(fbp[conf]),
                    "oi_c1_sp": float(oi_c1[i]),
                    "oi_c4_sp": float(oi_c4[i]),
                    "oi_c4_cf": float(oi_c4[conf]),
                    "oi_c1d": float(oi_c1d[conf]),
                    "oi_c7d": float(oi_c7d[conf]),
                    "top_ls_al": sgn * (float(tls[conf]) - 1.0) if np.isfinite(tls[conf]) else np.nan,
                    "global_ls_al": sgn * (float(gls[conf]) - 1.0) if np.isfinite(gls[conf]) else np.nan,
                    "taker_ls_al": sgn * (float(tkls[conf]) - 1.0) if np.isfinite(tkls[conf]) else np.nan,
                    "is_ny": float(14 <= hr_utc < 21),
                    "is_wknd": float(dow >= 5),
                    "is_short": float(side == "short"),
                })

    D = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    all_days = np.arange(int(D["ts_entry"].min() // 86400), int(D["xta"].max() // 86400) + 1)
    # Focus pool: inside EMA233 direction (user's hypothesis!)
    E = D[D.a_e233_al > 0].copy()
    print(f"Base pool ALL33 (rng<=2%, TTL<=3, aligned EMA233): {len(E):,} (L={(E.side=='long').sum():,}, S={(E.side=='short').sum():,}), gross WR={100*E.win_gross.mean():.2f}%\n")

    # 1. Artifact-free BINARY-WIN (gross r0 > 0) Spearman + BH-FDR scan (same IS/OO sign!)
    feats = [c for c in E.columns if c not in ("sym", "side", "ts_entry", "r0", "r4", "r10", "r20", "xt", "ra4", "ra10", "ra20", "xta", "rb4", "rb10", "rb20", "xtb", "win_gross")]
    Ei = E[E.ts_entry < TS_OOS]; Eo = E[E.ts_entry >= TS_OOS + PURGE]
    res = []
    for f in feats:
        m = E[f].notna() & np.isfinite(E[f])
        if m.sum() < 500: continue
        ra, pa = spearmanr(E.loc[m, f], E.loc[m, "win_gross"])
        mi = Ei[f].notna() & np.isfinite(Ei[f]); mo = Eo[f].notna() & np.isfinite(Eo[f])
        ri, _ = spearmanr(Ei.loc[mi, f], Ei.loc[mi, "win_gross"])
        ro, _ = spearmanr(Eo.loc[mo, f], Eo.loc[mo, "win_gross"])
        res.append({"feat": f, "rho": ra, "p": pa, "rho_is": ri, "rho_oo": ro, "same": int(np.sign(ri) == np.sign(ro))})
    rdf = pd.DataFrame(res)
    rdf["q"] = bh_fdr(rdf["p"].to_numpy())
    top = rdf[(rdf["same"] == 1) & (rdf["q"] <= 0.05)].sort_values("p").head(22)
    print("=== 1. TOP ARTIFACT-FREE BINARY-WIN DRIVERS (gross r>0, same IS/OO sign, BH-FDR q<=0.05) ===")
    print(top.to_string(index=False, float_format=lambda v: f"{v:+.4f}" if 1e-4 <= abs(v) < 1 else f"{v:.2e}"))

    # 2. Check top drivers separately for LONG & SHORT (binary win, same IS/OO sign, q<=0.05)
    for sd_ in ("long", "short"):
        Xs = E[E.side == sd_]; Xi = Xs[Xs.ts_entry < TS_OOS]; Xo = Xs[Xs.ts_entry >= TS_OOS + PURGE]
        rr = []
        for f in feats:
            if f == "is_short": continue
            m = Xs[f].notna() & np.isfinite(Xs[f])
            if m.sum() < 300: continue
            ra, pa = spearmanr(Xs.loc[m, f], Xs.loc[m, "win_gross"])
            mi = Xi[f].notna() & np.isfinite(Xi[f]); mo = Xo[f].notna() & np.isfinite(Xo[f])
            ri, _ = spearmanr(Xi.loc[mi, f], Xi.loc[mi, "win_gross"])
            ro, _ = spearmanr(Xo.loc[mo, f], Xo.loc[mo, "win_gross"])
            rr.append({"feat": f, "rho": ra, "p": pa, "rho_is": ri, "rho_oo": ro, "same": int(np.sign(ri) == np.sign(ro))})
        df_r = pd.DataFrame(rr); df_r["q"] = bh_fdr(df_r["p"].to_numpy())
        tp = df_r[(df_r["same"] == 1) & (df_r["q"] <= 0.05)].sort_values("p").head(12)
        print(f"\n=== 2. {sd_.upper()} BINARY-WIN DRIVERS (same IS/OO sign, q<=0.05) ===")
        print(tp.to_string(index=False, float_format=lambda v: f"{v:+.4f}" if 1e-4 <= abs(v) < 1 else f"{v:.2e}"))

    # 3. Clean theory-grounded composite filters tested across ALL33 (exact SL vs 3xATR30 2R vs 3xATR30 CHAND8)
    print("\n=== 3. THEORY-GROUNDED FILTERS ON YELLOW/BLUE BREAKOUT (ALL33, C8, +8h FUND, 3xATR30 vs EXACT SL) ===")
    print(f"  {'Filter | Exit':46s} | {'n':>4} {'WR':>5} {'PF':>4} {'4bp':>6} {'10bp':>6} {'20bp':>7} {'DD':>6} {'Sh':>5} {'NWt':>5} {'DSR':>5} {'Q+':>4} | {'IS':>5} {'VA':>5} {'OO':>5} {'DC':>4}")
    print("  " + "-" * 136)
    combos = [
        ("BASE: E233 only",                               E),
        ("F1: + QVOL_Z>=1.5",                             E[E.vz_sp >= 1.5]),
        ("F2: + BRK_DON24H (>=0.80 aligned)",             E[E.dp24_al >= 0.80]),
        ("F3: + BRK_DON7D  (>=0.80 aligned)",             E[E.dp7_al >= 0.80]),
        ("F4: + ATRP_60 <= 0.35 (compression!)",          E[E.atrp_60 <= 0.35]),
        ("F5: + SPOT_FLOW_4H>0 & FUT_FLOW_4H>0",          E[(E.scvd4h_al > 0) & (E.fcvd4h_al > 0)]),
        ("F6: + OI_BUILD (oi_c4_sp>0 & oi_c4_cf>0)",      E[(E.oi_c4_sp > 0) & (E.oi_c4_cf > 0)]),
        ("F7: + OI_FLUSH (oi_c4_sp<0 & oi_c4_cf<0)",      E[(E.oi_c4_sp < 0) & (E.oi_c4_cf < 0)]),
        ("F8: + BTC_FCVD_7D>0 (aligned)",                 E[E.b_fcvd7d_al > 0]),
        ("F9: + BTC_FCVD_30D>0 (aligned)",                E[E.b_fcvd30d_al > 0]),
        ("F10: + BTC_SCVD_30D>0 (aligned)",               E[E.b_scvd30d_al > 0]),
        ("F11: + PREM_SP>0 & PREM_CF>0 (perp leads)",     E[(E.prem_sp_al > 0) & (E.prem_cf_al > 0)]),
        ("F12: + PREM_SP<0 & SCVD_1B>0 (spot absorbs)",   E[(E.prem_sp_al < 0) & (E.simb1_al > 0)]),
        ("F13: + SP_CLOSE_LOC>=0.65 (no rejection!)",     E[E.sp_cl_loc_al >= 0.65]),
        ("F14: + LIQ_DOM>=0.85 & VZ>=1.5",                E[(E.liq_dom >= 0.85) & (E.vz_sp >= 1.5)]),
        ("F15: + SMA2200 + BTC_FCVD30>0",                 E[(E.b_s2200_al > 0) & (E.a_s2200_al > 0) & (E.b_fcvd30d_al > 0)]),
        ("F16: + VZ>=1.5 + DON7D>=0.80 + BTC_FCVD30>0",   E[(E.vz_sp >= 1.5) & (E.dp7_al >= 0.80) & (E.b_fcvd30d_al > 0)]),
        ("F17: + ATRP<=0.40 + DON24>=0.75 + BTC_F30>0",   E[(E.atrp_60 <= 0.40) & (E.dp24_al >= 0.75) & (E.b_fcvd30d_al > 0)]),
        ("F18: + SCVD4H>0 + PREM>0 + BTC_FCVD30>0",       E[(E.scvd4h_al > 0) & (E.prem_sp_al > 0) & (E.b_fcvd30d_al > 0)]),
    ]
    for nm, sub in combos:
        for xl, rc, rc4, rc20, xc in [("EX2R", "r10", "r4", "r20", "xt"), ("3A_CH8", "ra10", "ra4", "ra20", "xta")]:
            p = pack(sub, all_days, rc, rc4, rc20, xc)
            lbl = f"{nm[:37]:37s} | {xl}"
            print(f"  {lbl:46s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['t4']:+6.1f} {p['t10']:+6.1f} {p['t20']:+7.1f} {p['dd']:6.1f} {p['sh']:+5.2f} {p['t']:+5.2f} {p['dsr']:4.1f}% {p['qp']:>4} | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+4.1f}")

    # 4. Also check PURE SHORT vs PURE LONG on top few (F15, F16, F18, F9, F11)
    print("\n=== 4. SIDE SPLIT ON BEST CANDIDATES (3A_CH8, 10bp + FUND) ===")
    for nm, sub in [combos[9], combos[10], combos[11], combos[15], combos[16], combos[18]]:
        for sd_ in ("long", "short"):
            p = pack(sub[sub.side == sd_], all_days, "ra10", "ra4", "ra20", "xta")
            print(f"  {nm[:30]:30s} {sd_:5s} | n={p['n']:4d} WR={p['wr']:4.1f}% PF={p['pf']:4.2f} 10bp={p['t10']:+6.1f} 20bp={p['t20']:+6.1f} DD={p['dd']:5.1f} Sh={p['sh']:+5.2f} DSR={p['dsr']:4.1f}% Q+={p['qp']}")


if __name__ == "__main__":
    main()

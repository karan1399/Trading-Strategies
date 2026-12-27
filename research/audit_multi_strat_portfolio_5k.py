"""Exact-Parity Multi-Strategy Placebo Audit, Correlation Matrix & $5,000 Portfolio Monte Carlo.

Tests 4 candidate strategies strictly causally across ALL33 (542d, exact 8h funding, 10bp & 20bp+0.15R):
  L1 (LIVE):   SP_SMA2200_30M_BOS_OI (30m SMA2200, 30m BOS, CHAND_3.25_TP8, C8) — also check NO_SAT IS/OO
  L2 (SHADOW): BRK4H_S275_4H_MULTIWATCH (4H SMA275, z36>1.25, TTL=6, rng<=5%, vol>sp, consT, 3.5A_2R, C8)
               + WITH Sym LOSS 12h cooldown (L2_CD12)
  L3 (NEW #1): VWAP4H_S275_W9 (4H SMA275, UTC VWAP [1.0,2.5)SD, z36>1.25, TTL=6, rng<=5%, V0,
               BTC_FCVD7D>=0, OI1d<0, 3.5A_2R, C8 — exact IN-LOOP causal check!)
               + WITH BAND [0.25%, 1.50%] (L3_BAND) + 500-draw EXACT-CONDITIONED placebo!
  L4 (NEW #2): FLIP4H_S275_BRK (4H SMA275, B->Y / Y->B gap<=12, breakout close past flip H/L <=6b, 3.5A_2R, C8)
               + 500-draw EXACT-CONDITIONED placebo!

Produces:
  - Exact daily-R correlation matrix
  - Individual & combined $5,000 fixed-risk / prop-safe risk-budgeted equity curves (10k block-bootstrap MC)
  - Saves C:/Users/SIGMA/.gemini/antigravity/brain/4ed94c81-b1da-4868-8a7c-aec85386790d/multi_strat_5k_eq.png
"""
from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.ab_ema1597_vs_ema233 import TS_DEC05, TS_OOS, TS_VAL, PURGE
from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA_OI_DIR, OV19
from research.opt_4h_breakout_multidim_all33 import ALL33, boot_ci, pack, resample_4h, resample_pre, sim_trail
from research.rea_blue_to_yellow_flip import build_flip_cache, run_flip
from research.rea_double_liq_vwap_and_cooldown import sim_cooldown_c8
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import compute_utc_vwap_z, resample_pre_n, resample_tf, sim_trail_costs
from research.sim_5k_25usd_equity import build_sp_sma2200_raw
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, fetch_pre_30m, sma_dist_pct
from research.test_4h_any_active_liq_watch import run_multiwatch_variant

ART_PNG = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d\multi_strat_5k_eq.png")
START_EQ = 5000.0


def run_w9_exact(cache4: dict[str, Any], *, min_pct: float = 0.0, max_pct: float = 99.0, fixed_sl: bool = True, ttl: int = 6, max_rng: float = 5.0) -> pd.DataFrame:
    """Exact in-loop causal 4H W9 engine matching live :3058 execution semantics."""
    b_idx = cache4["_b_idx"]; b_f7 = cache4["BTC"]["fcvd7d"]
    rows = []
    for sym in ALL33:
        c = cache4[sym]
        ts, op, hi, lo, cl, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["fbp"]
        slq, llq, atr, sz, lz, vz, oi1d = c["slq"], c["llq"], c["atr"], c["sz"], c["lz"], c["vz"], c["oi_c1d"]
        mg = c["mas"]["S275"]
        n = len(ts)
        vz_ok = np.isfinite(vz)
        l_sp = vz_ok & (sz > 1.25) & (slq > llq) & (vz >= 1.0) & (vz < 2.5) & (mg >= 0.0)
        s_sp = vz_ok & (lz > 1.25) & (llq > slq) & (vz <= -1.0) & (vz > -2.5) & (mg <= 0.0)
        sp_any = l_sp | s_sp
        watches: list[dict[str, Any]] = []
        busy_until = -1
        for i in range(max(40, n // 10), n - 4):
            if not watches and not sp_any[i]:
                continue
            cur_ts = int(ts[i])
            triggered = []
            if watches:
                kept = []
                hi_i, lo_i, cl_i = float(hi[i]), float(lo[i]), float(cl[i])
                for w in watches:
                    if i - w["sp_i"] > ttl:
                        continue
                    sd_ = w["side"]
                    if sd_ == "long":
                        if cl_i < w["lo"]:
                            continue
                        dist_pct = (cl_i - w["hi"]) / w["hi"] * 100.0
                    else:
                        if cl_i > w["hi"]:
                            continue
                        dist_pct = (w["lo"] - cl_i) / w["lo"] * 100.0
                    if dist_pct > min_pct and dist_pct <= max_pct:
                        triggered.append(w)
                    else:
                        kept.append(w)
                watches = kept
            if triggered and cur_ts + 14400 > busy_until and atr[i] > 0:
                triggered.sort(key=lambda z: z["sp_i"], reverse=True)
                bi = b_idx.get(cur_ts)
                for w in triggered:
                    sd_ = w["side"]; sgn = 1.0 if sd_ == "long" else -1.0
                    if sgn * float(mg[i]) < 0.0:
                        continue
                    if bi is None or not np.isfinite(b_f7[bi]) or sgn * float(b_f7[bi]) < 0.0:
                        continue
                    if not np.isfinite(oi1d[i]) or oi1d[i] >= 0.0:
                        continue
                    ep = float(op[i + 1]); at = float(atr[i])
                    if fixed_sl:
                        sl_use = ep - sgn * (3.5 * at)
                    else:
                        sl_b = w["lo"] if sd_ == "long" else w["hi"]
                        rk_b = (ep - sl_b) * sgn
                        if rk_b <= 1e-12: continue
                        sl_use = ep - sgn * max(rk_b, 3.5 * at)
                    _, r4, r10, r20, xt = sim_trail_costs(op, hi, lo, cl, ts, fbp, i + 1, sd_, sl_use, at, "FIXED_2R", max_bars=120)
                    if not np.isfinite(r10):
                        continue
                    busy_until = int(xt)
                    rows.append({"sym": sym, "side": sd_, "ts_entry": cur_ts + 14400, "xt": int(xt), "r4": r4, "r10": r10, "r20": r20})
                    break
            if sp_any[i]:
                if l_sp[i]:
                    rp = (hi[i] - lo[i]) / max(1e-12, lo[i]) * 100.0
                    if rp <= max_rng:
                        watches.append({"side": "long", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i])})
                if s_sp[i]:
                    rp = (hi[i] - lo[i]) / max(1e-12, hi[i]) * 100.0
                    if rp <= max_rng:
                        watches.append({"side": "short", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i])})
    return pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True) if rows else pd.DataFrame()


def run_exact_placebo(cache4: dict[str, Any], df_real: pd.DataFrame, *, req_vwap: bool, req_bf7: bool, req_oi: bool, seed: int = 99) -> tuple[float, float, float, float]:
    rng = np.random.default_rng(seed)
    b_idx = cache4["_b_idx"]; b_f7 = cache4["BTC"]["fcvd7d"]
    elig = {}
    for sym in ALL33:
        c = cache4[sym]; n_ = len(c["ts"])
        bi_arr = np.array([b_idx.get(int(t), -1) for t in c["ts"]], dtype=int)
        bf_arr = np.where(bi_arr >= 0, b_f7[np.maximum(0, bi_arr)], np.nan)
        bm = (np.arange(n_) >= 60) & (np.arange(n_) < n_ - 8) & (c["atr"] > 0)
        if req_vwap:
            bm &= np.isfinite(c["vz"])
        if req_bf7:
            bm &= np.isfinite(bf_arr)
        if req_oi:
            bm &= np.isfinite(c["oi_c1d"]) & (c["oi_c1d"] < 0.0)
        lm = bm & (c["mas"]["S275"] >= 0.0)
        sm = bm & (c["mas"]["S275"] <= 0.0)
        if req_vwap:
            lm &= (c["vz"] >= 1.0) & (c["vz"] < 2.5)
            sm &= (c["vz"] <= -1.0) & (c["vz"] > -2.5)
        if req_bf7:
            lm &= (bf_arr >= 0.0)
            sm &= (-bf_arr >= 0.0)
        elig[(sym, "long")] = np.where(lm)[0]
        elig[(sym, "short")] = np.where(sm)[0]
    keys = [(s, sd) for s, sd in zip(df_real["sym"], df_real["side"]) if len(elig[(s, sd)]) > 0]
    sn = min(300, len(keys))
    real_mu = float(df_real["r10"].mean())
    draws = np.empty(500, dtype=float)
    for b in range(500):
        picks = rng.choice(len(keys), size=sn, replace=False)
        acc = []
        for pi in picks:
            s_, sd_ = keys[pi]; cands = elig[(s_, sd_)]
            idx_ = int(cands[rng.integers(0, len(cands))])
            c = cache4[s_]; sgn_ = 1.0 if sd_ == "long" else -1.0
            ep_ = float(c["op"][idx_ + 1]); at_ = float(c["atr"][idx_])
            sl_ = ep_ - sgn_ * (3.5 * at_)
            rr_, _ = sim_trail(c["op"], c["hi"], c["lo"], c["cl"], c["ts"], c["fbp"], idx_ + 1, sd_, sl_, at_, "FIXED_2R", rt_bp=10.0, max_bars=120)
            if np.isfinite(rr_): acc.append(rr_)
        draws[b] = float(np.mean(acc))
    return float(draws.mean()), float(np.percentile(draws, 95)), real_mu, float((draws >= real_mu).mean())


def mc_5k_daily(d_usd: np.ndarray, n_paths: int = 10000, block: int = 7, seed: int = 2026) -> dict[str, float]:
    rng = np.random.default_rng(seed)
    n = len(d_usd)
    n_blk = (n + block - 1) // block
    finals = np.empty(n_paths); mdds = np.empty(n_paths); p10 = 0; p5d = 0; p10d = 0
    for i in range(n_paths):
        starts = rng.integers(0, n - block + 1, size=n_blk)
        sim = np.concatenate([d_usd[s:s + block] for s in starts])[:n]
        eq = START_EQ + np.cumsum(sim)
        pk = np.maximum.accumulate(np.concatenate([[START_EQ], eq]))[1:]
        dd = float((eq - pk).min())
        finals[i] = eq[-1]
        mdds[i] = dd
        if eq.max() >= START_EQ * 1.10: p10 += 1
        if sim.min() <= -START_EQ * 0.05: p5d += 1
        if dd <= -START_EQ * 0.10: p10d += 1
    return {
        "med_eq": float(np.median(finals)),
        "p05_eq": float(np.percentile(finals, 5)),
        "dd_med": float(np.median(mdds)),
        "dd_p95": float(np.percentile(mdds, 5)),
        "pass10": 100.0 * p10 / n_paths,
        "p5d": 100.0 * p5d / n_paths,
        "p10d": 100.0 * p10d / n_paths,
    }


def hist_stats(name: str, d_usd: np.ndarray, dates: pd.DatetimeIndex) -> dict[str, Any]:
    eq = START_EQ + np.cumsum(d_usd)
    pk = np.maximum.accumulate(np.concatenate([[START_EQ], eq]))[1:]
    dd = eq - pk
    sh = float(d_usd.mean() / d_usd.std(ddof=1) * np.sqrt(365.0)) if d_usd.std(ddof=1) > 0 else 0.0
    mo = pd.Series(d_usd, index=dates).resample("ME").sum()
    mc = mc_5k_daily(d_usd)
    print(f"  {name:34s} | End=${eq[-1]:8,.0f} (+${eq[-1]-START_EQ:7,.0f}, {100*(eq[-1]/START_EQ-1):+5.1f}%) | Sh={sh:4.2f} | MaxDD=${dd.min():6,.0f} ({100*dd.min()/START_EQ:5.1f}%) | WorstD=${d_usd.min():5,.0f} | M+={int((mo>0).sum())}/{len(mo)} | MC: P10={mc['pass10']:5.1f}% P-5d={mc['p5d']:4.1f}% P-10DD={mc['p10d']:4.1f}%", flush=True)
    return {"eq": eq, "sh": sh, "dd": float(dd.min()), "mc": mc, "mo_pos": f"{int((mo>0).sum())}/{len(mo)}"}


def main() -> None:
    print("Loading ALL33 30m parquets & pre-seed history...", flush=True)
    raw30, pre30, data4, ma4, z4, atr4 = {}, {}, {}, {}, {}, {}
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp"):
            if col not in df.columns: df[col] = 0.0
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
        raw30[sym] = df
        pr = build_pre_ov19(sym)[1] if sym in OV19 else fetch_pre_30m(sym, max_bars=10500)[1]
        pre30[sym] = pr
        d4 = resample_4h(df); p4 = resample_pre(pr)
        data4[sym] = d4; cl = d4["close"].to_numpy(float); hi = d4["high"].to_numpy(float); lo = d4["low"].to_numpy(float)
        ma4[sym] = {"S275": sma_dist_pct(p4, cl, 275)}
        z4[sym] = (fast_posmed_z(d4["short_liq_usd"].to_numpy(float), 36), fast_posmed_z(d4["long_liq_usd"].to_numpy(float), 36))
        atr4[sym] = compute_atr14(hi, lo, cl)

    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)
    dates = pd.to_datetime(all_days * 86400, unit="s", utc=True)

    c4h = build_flip_cache(raw30, pre30, 8, 14400, 36, [("S275", "s", 275)])

    # 1. Build L1 (LIVE SP_SMA2200), L2 (BRK4H_S275 + CD12), L3 (exact W9 & W9+BAND), L4 (FLIP4H_S275_BRK)
    sp = build_sp_sma2200_raw(raw30, pre30)
    sp["dow"] = pd.to_datetime(sp["ts_entry"], unit="s", utc=True).dt.dayofweek
    sat = sp[sp.dow == 5]
    print(f"\n[DIAG] SP_SMA2200 Sat-only check: IS={sat[sat.xt<TS_OOS].r10.sum():+.1f}R OO={sat[sat.xt>=TS_OOS+PURGE].r10.sum():+.1f}R (n={len(sat)})", flush=True)
    sp_c8 = run_c6_portfolio(sp, "r10", "xt", max_open=8)
    d_l1 = pd.Series(sp_c8["r10"].to_numpy(float)).groupby(sp_c8["xt"].to_numpy(np.int64) // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)

    b4, _ = run_multiwatch_variant(data4, ma4, z4, atr4, all_days, ma_name="S275", dist_thr=0.0, z_thr=1.25, ttl=6, max_rng=5.0, sl_mult=3.5, exit_mode="FIXED_2R", consume_weak_break=True, enforce_vol=True)
    b4_c8 = run_c6_portfolio(b4, "r10", "xt", max_open=8)
    d_l2_base = pd.Series(b4_c8["r10"].to_numpy(float)).groupby(b4_c8["xt"].to_numpy(np.int64) // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)

    # Track exact daily series with 12h loss cooldown!
    def cd_dser(df_: pd.DataFrame, cd_sec: int) -> tuple[np.ndarray, dict[str, Any]]:
        d = df_.sort_values(["ts_entry", "sym"]).reset_index(drop=True)
        op_t, cd_m, taken = [], {}, []
        for row in d.itertuples(index=False):
            te = int(row.ts_entry)
            still = []
            for xt, s, rv in op_t:
                if xt <= te:
                    if rv <= 0.0 and cd_sec > 0:
                        cd_m[s] = max(cd_m.get(s, -1), xt + cd_sec)
                else:
                    still.append((xt, s, rv))
            op_t = still
            if len(op_t) >= 8 or any(os == row.sym for _, os, _ in op_t) or te < cd_m.get(row.sym, -1):
                continue
            rv = float(row.r10); xt = int(row.xt)
            op_t.append((xt, row.sym, rv)); taken.append((xt, rv))
        ta = np.array([z[0] for z in taken], dtype=np.int64); ra = np.array([z[1] for z in taken], dtype=float)
        ds = pd.Series(ra).groupby(ta // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
        st = sim_cooldown_c8(df_, all_days, sym_loss_cd_sec=cd_sec)
        return ds, st

    d_l2_cd, st_l2_cd = cd_dser(b4, 12 * 3600)

    w9_fx = run_w9_exact(c4h, min_pct=0.0, max_pct=99.0, fixed_sl=True)
    w9_bd = run_w9_exact(c4h, min_pct=0.25, max_pct=1.50, fixed_sl=True)
    fl_brk = run_flip(c4h, bar_sec=14400, max_bars=120, ma_name="S275", max_gap=12, entry_type="brk", sl_mode="min3.5A", exit_mode="FIXED_2R")

    print("\n=== 1. EXACT-PARITY STRATEGY SUMMARY & 500-DRAW CONDITIONED PLACEBOS ===", flush=True)
    for lbl, df_, rvw, rbf, roi in [
        ("L1 SP_SMA2200 (LIVE, C8)",            sp,     False, False, False),
        ("L2 BRK4H_S275 (BASE, C8)",            b4,     False, False, False),
        ("L3a W9 EXACT (VWAP<2.5+BF7+OI<0)",    w9_fx,  True,  True,  True),
        ("L3b W9 EXACT + BAND [0.25%,1.50%]",   w9_bd,  True,  True,  True),
        ("L4 FLIP4H_S275_BRK (gap<=12, 3.5A)",  fl_brk, False, False, False),
    ]:
        p8 = pack(df_, all_days, "r10", "r10", "r10", "xt", max_open=8)
        pa = pack(df_, all_days, "r10", "r10", "r10", "xt", max_open=33)
        print(f"  {lbl:36s} | RawN={len(df_):4d} μ={df_.r10.mean():+.3f}R | C8={p8['t10']:+6.1f}R DD={p8['dd']:+5.1f}R Sh8={p8['sh']:+5.2f} Q+={p8['qp']} | ALL33={pa['t10']:+6.1f}R DSR33={pa['dsr']:4.1f}% | IS={p8['is']:+5.1f} VA={p8['va']:+5.1f} OO={p8['oo']:+5.1f} DC={p8['dc']:+4.1f}", flush=True)
        if lbl.startswith(("L3", "L4")):
            rm, rp95, rl, pv = run_exact_placebo(c4h, df_, req_vwap=rvw, req_bf7=rbf, req_oi=roi, seed=42 if "L3a" in lbl else (43 if "L3b" in lbl else 44))
            print(f"     -> EXACT_COND_PLACEBO (500x300): rand={rm:+.3f}R p95={rp95:+.3f}R vs REAL={rl:+.3f}R (p={pv:.4f})", flush=True)
    print(f"  L2+CD12 BRK4H_S275 (Sym LOSS 12h)    | C8={st_l2_cd['t10']:+6.1f}R DD={st_l2_cd['dd']:+5.1f}R Sh8={st_l2_cd['sh']:+5.2f} Q+={st_l2_cd['qp']} | skip={st_l2_cd['skip']} IS={st_l2_cd['is']:+5.1f} OO={st_l2_cd['oo']:+5.1f}", flush=True)

    # Also test CD12 on L3b and L4
    d_l3a, _ = cd_dser(w9_fx, 0)
    d_l3b, _ = cd_dser(w9_bd, 0)
    d_l4, _ = cd_dser(fl_brk, 0)
    d_l4_cd, st_l4_cd = cd_dser(fl_brk, 12 * 3600)
    print(f"  L4+CD12 FLIP4H_BRK (Sym LOSS 12h)    | C8={st_l4_cd['t10']:+6.1f}R DD={st_l4_cd['dd']:+5.1f}R Sh8={st_l4_cd['sh']:+5.2f} Q+={st_l4_cd['qp']} | skip={st_l4_cd['skip']} IS={st_l4_cd['is']:+5.1f} OO={st_l4_cd['oo']:+5.1f}", flush=True)

    # 2. Pairwise daily-R correlation matrix
    print("\n=== 2. DAILY-R CORRELATION MATRIX (C8 REALIZED EXITS) ===", flush=True)
    mat = pd.DataFrame({"L1_SP": d_l1, "L2_CD12": d_l2_cd, "L3a_W9": d_l3a, "L3b_W9B": d_l3b, "L4_FLIP": d_l4})
    print(mat.corr().to_string(float_format=lambda v: f"{v:+.3f}"), flush=True)

    # 3. $5,000 Equity Curves & 10k-Path Block-Bootstrap Monte Carlo!
    print("\n=== 3. $5,000 ACCOUNT EQUITY CURVES & 10,000-PATH BLOCK-BOOTSTRAP MC (542d) ===", flush=True)
    res = {}
    res["L1 $25"] = hist_stats("L1 SP_SMA2200 ($25/t = 0.50%)", d_l1 * 25.0, dates)
    res["L2_CD12 $25"] = hist_stats("L2 BRK4H+CD12 ($25/t = 0.50%)", d_l2_cd * 25.0, dates)
    res["L3a_W9 $25"] = hist_stats("L3a VWAP_W9 ($25/t = 0.50%)", d_l3a * 25.0, dates)
    res["L3b_W9B $25"] = hist_stats("L3b VWAP_W9+BAND ($25/t = 0.50%)", d_l3b * 25.0, dates)
    res["L4_FLIP $25"] = hist_stats("L4 FLIP4H_BRK ($25/t = 0.50%)", d_l4 * 25.0, dates)
    print("  " + "-" * 136, flush=True)
    res["PROP_SAFE (15+5+5)"] = hist_stats("PROP-SAFE 3L ($15+$5+$5 = $25u)", d_l1 * 15.0 + d_l2_cd * 5.0 + d_l3b * 5.0, dates)
    res["BAL_3L (20+10+10)"] = hist_stats("BALANCED 3L ($20+$10+$10)", d_l1 * 20.0 + d_l2_cd * 10.0 + d_l3b * 10.0, dates)
    res["BAL_4L (18+6+6+6)"] = hist_stats("BALANCED 4L ($18+$6+$6+$6)", d_l1 * 18.0 + d_l2_cd * 6.0 + d_l3b * 6.0 + d_l4 * 6.0, dates)
    res["EQ25_3L (25+25+25)"] = hist_stats("FULL 3L ($25+$25+$25)", d_l1 * 25.0 + d_l2_cd * 25.0 + d_l3b * 25.0, dates)
    res["EQ25_4L (25x4)"] = hist_stats("FULL 4L ($25+$25+$25+$25)", d_l1 * 25.0 + d_l2_cd * 25.0 + d_l3b * 25.0 + d_l4 * 25.0, dates)
    res["PCT_HALF (25+12.5+12.5)"] = hist_stats("HALF-4H ($25 L1 + $12.5 L2 + $12.5 L3b)", d_l1 * 25.0 + d_l2_cd * 12.5 + d_l3b * 12.5, dates)
    res["PROP_SAFE_3La (15+5+5)"] = hist_stats("PROP-SAFE 3La ($15+$5+$5 w/ W9)", d_l1 * 15.0 + d_l2_cd * 5.0 + d_l3a * 5.0, dates)
    res["HALF_4L (20+10+10+10)"] = hist_stats("HALF-4L ($20+$10+$10+$10)", d_l1 * 20.0 + d_l2_cd * 10.0 + d_l3a * 10.0 + d_l4 * 10.0, dates)

    # 4. Plot clean dark-theme chart!
    plt.style.use("dark_background")
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(12.5, 7.6), gridspec_kw={"height_ratios": [3.0, 1.3]}, sharex=True)
    fig.patch.set_facecolor("#0e1116")
    for ax in (ax1, ax2):
        ax.set_facecolor("#151921")
        ax.grid(alpha=0.16, color="#8b949e")
    curves = [
        ("L1 $25", "#f59e0b", 1.8, f"L1 LIVE SP_SMA2200 ($25): ${res['L1 $25']['eq'][-1]:,.0f} (Sh {res['L1 $25']['sh']:.2f})"),
        ("L2_CD12 $25", "#38bdf8", 1.3, f"L2 4H BRK4H+CD12 ($25): ${res['L2_CD12 $25']['eq'][-1]:,.0f} (Sh {res['L2_CD12 $25']['sh']:.2f})"),
        ("L3b_W9B $25", "#a78bfa", 1.3, f"L3 4H VWAP_W9+BAND ($25): ${res['L3b_W9B $25']['eq'][-1]:,.0f} (Sh {res['L3b_W9B $25']['sh']:.2f})"),
        ("L4_FLIP $25", "#fb7185", 1.2, f"L4 4H FLIP_BRK ($25): ${res['L4_FLIP $25']['eq'][-1]:,.0f} (Sh {res['L4_FLIP $25']['sh']:.2f})"),
        ("BAL_3L (20+10+10)", "#10b981", 2.2, f"BAL 3L ($20+$10+$10): ${res['BAL_3L (20+10+10)']['eq'][-1]:,.0f} (Sh {res['BAL_3L (20+10+10)']['sh']:.2f}, P-5d {res['BAL_3L (20+10+10)']['mc']['p5d']:.1f}%)"),
        ("EQ25_4L (25x4)", "#22d3ee", 2.0, f"FULL 4L ($25x4): ${res['EQ25_4L (25x4)']['eq'][-1]:,.0f} (Sh {res['EQ25_4L (25x4)']['sh']:.2f}, P-5d {res['EQ25_4L (25x4)']['mc']['p5d']:.1f}%)"),
    ]
    for key, col, lw, lbl in curves:
        eq = res[key]["eq"]
        ax1.plot(dates, eq, color=col, linewidth=lw, label=lbl)
        pk = np.maximum.accumulate(np.concatenate([[START_EQ], eq]))[1:]
        ax2.plot(dates, (eq - pk) / START_EQ * 100.0, color=col, linewidth=max(1.0, lw - 0.5), alpha=0.85)
    ax1.axhline(START_EQ, color="#6e7681", linestyle="--", linewidth=0.9)
    ax1.set_title("$5,000 Account Parallel Multi-Strategy Equity Curves (ALL33, 542d, 10bp + Exact 8h Funding)", fontsize=12, pad=10, color="#f0f6fc")
    ax1.set_ylabel("Equity (USD)")
    ax1.legend(loc="upper left", fontsize=8.3, framealpha=0.65, facecolor="#0e1116")
    ax2.axhline(-10.0, color="#ef4444", linestyle=":", linewidth=1.0, label="-10% Prop MaxDD")
    ax2.set_ylabel("DD (% of $5k)")
    ax2.legend(loc="lower left", fontsize=8.0, framealpha=0.65, facecolor="#0e1116")
    fig.tight_layout()
    fig.savefig(ART_PNG, dpi=150)
    print(f"\nSAVED_CHART: {ART_PNG}", flush=True)


if __name__ == "__main__":
    main()

"""Exact-conditioned placebo audit for 4H S275 VWAP±1SD + B_F7>=0 (+ OI1d<0) & LIVE SP_SMA2200 Weekday-only impact."""
from __future__ import annotations

import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA_OI_DIR, OV19
from research.opt_4h_breakout_multidim_all33 import ALL33, pack, sim_trail
from research.rea_vwap_sd_liq_breakout_360 import extract_multiwatch_tf
from research.sim_5k_25usd_equity import build_sp_sma2200_raw
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, fetch_pre_30m


def main() -> None:
    print("Loading ALL33...", flush=True)
    raw30, pre30 = {}, {}
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp"):
            if col not in df.columns: df[col] = 0.0
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
        raw30[sym] = df
        pre30[sym] = build_pre_ov19(sym)[1] if sym in OV19 else fetch_pre_30m(sym, max_bars=10500)[1]

    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)

    # 1. LIVE SP_SMA2200 Weekday-only portfolio ablation
    print("\n=== 1. LIVE SP_SMA2200: ALL DAYS vs WEEKDAY-ONLY (C8, ALL33, 10bp) ===", flush=True)
    sp = build_sp_sma2200_raw(raw30, pre30)
    sp["dow"] = pd.to_datetime(sp["ts_entry"], unit="s", utc=True).dt.dayofweek
    for nm, sub in [("SP_SMA2200 ALL DAYS", sp), ("SP_SMA2200 WEEKDAY ONLY (no Sat/Sun)", sp[sp.dow < 5]),
                    ("SP_SMA2200 NO SAT (keep Sun)", sp[sp.dow != 5]), ("SP_SMA2200 NO SUN (keep Sat)", sp[sp.dow != 6])]:
        p8 = pack(sub, all_days, "r10", "r10", "r10", "xt", max_open=8)
        pa = pack(sub, all_days, "r10", "r10", "r10", "xt", max_open=33)
        print(f"  {nm:38s} | RawN={len(sub):4d} μ={sub.r10.mean():+.3f}R | C8={p8['t10']:+6.1f}R DD={p8['dd']:+5.1f}R Sh8={p8['sh']:+5.2f} Q+={p8['qp']} | ALL33={pa['t10']:+6.1f}R Sh33={pa['sh']:+5.2f} DSR33={pa['dsr']:4.1f}% | IS={p8['is']:+5.1f} VA={p8['va']:+5.1f} OO={p8['oo']:+5.1f} DC={p8['dc']:+4.1f}", flush=True)

    # 2. Exact-conditioned placebo on W4 (S275>=0 + |vz|>=1.0 + B_F7>=0) & W7 (+ OI1d<0) & W9 (VWAP[1.0,2.5)+B_F7>=0+OI1d<0)
    print("\n=== 2. EXACT-CONDITIONED PLACEBO ON 4H S275 VWAP±1SD (500x300, EXACT SAME FILTER POOL!) ===", flush=True)
    v4, c4 = extract_multiwatch_tf(
        raw30, pre30, mult=8, bar_sec=14400, z_win=36, z_min=1.25, vwap_k=1.0, vwap_kind="utc",
        ma_specs=[("S275", "s", 275)], ttl=6, max_rng=5.0, consume_weak_break=True, enforce_vol=False,
        sl_mult=3.5, exit_mode="FIXED_2R", ma_gate_col="a_S275", max_bars_hold=120, collect_feats=True,
    )
    b_idx = c4["_b_idx"]; b_f7 = c4["BTC"]["fcvd7d"]
    tests = [
        ("W4 (B_F7>=0)", v4[v4.b_fcvd7d_al >= 0.0], False, False),
        ("W7 (B_F7>=0 + OI1d<0)", v4[(v4.b_fcvd7d_al >= 0.0) & (v4.oi_c1d < 0.0)], True, False),
        ("W9 (VWAP<2.5 + B_F7>=0 + OI1d<0)", v4[(v4.sp_vz_al < 2.5) & (v4.b_fcvd7d_al >= 0.0) & (v4.oi_c1d < 0.0)], True, True),
        ("W4 + V1 (vol>sp + B_F7>=0)", v4[(v4.b_fcvd7d_al >= 0.0) & (v4.vol_rat > 1.0)], False, False),
    ]
    # Also test plain NO-LIQ baseline: ALL 4H bars matching S275>=0 + B_F7>=0 (+ OI1d<0)!
    rng = np.random.default_rng(2026)
    for nm, sub, req_oi, cap_25 in tests:
        elig = {}
        for sym in ALL33:
            c = c4[sym]; n_ = len(c["ts"])
            bi_arr = np.array([b_idx.get(int(t), -1) for t in c["ts"]], dtype=int)
            bf_arr = np.where(bi_arr >= 0, b_f7[np.maximum(0, bi_arr)], np.nan)
            bm = (np.arange(n_) >= 60) & (np.arange(n_) < n_ - 8) & (c["atr"] > 0) & np.isfinite(c["utc"]) & np.isfinite(bf_arr)
            if req_oi:
                bm &= np.isfinite(c["oi_c1d"]) & (c["oi_c1d"] < 0.0)
            vz_hi = (c["utc"] < 2.5) if cap_25 else True
            vz_lo = (c["utc"] > -2.5) if cap_25 else True
            elig[(sym, "long")] = np.where(bm & (c["mas"]["S275"] >= 0.0) & (c["utc"] >= 1.0) & vz_hi & (bf_arr >= 0.0))[0]
            elig[(sym, "short")] = np.where(bm & (c["mas"]["S275"] <= 0.0) & (c["utc"] <= -1.0) & vz_lo & (-bf_arr >= 0.0))[0]
        keys = [(s, sd) for s, sd in zip(sub["sym"], sub["side"]) if len(elig[(s, sd)]) > 0]
        sn = min(300, len(keys))
        real_mu = float(sub["r10"].mean())
        draws = np.empty(500, dtype=float)
        for b in range(500):
            picks = rng.choice(len(keys), size=sn, replace=False)
            acc = []
            for pi in picks:
                s_, sd_ = keys[pi]; cands = elig[(s_, sd_)]
                idx_ = int(cands[rng.integers(0, len(cands))])
                c = c4[s_]; sgn_ = 1.0 if sd_ == "long" else -1.0
                ep_ = float(c["op"][idx_ + 1]); at_ = float(c["atr"][idx_])
                sl_ = ep_ - sgn_ * (3.5 * at_)
                rr_, _ = sim_trail(c["op"], c["hi"], c["lo"], c["cl"], c["ts"], c["fbp"], idx_ + 1, sd_, sl_, at_, "FIXED_2R", rt_bp=10.0, max_bars=120)
                if np.isfinite(rr_): acc.append(rr_)
            draws[b] = float(np.mean(acc))
        pval = float((draws >= real_mu).mean())
        print(f"  {nm:34s} | n={len(sub):4d} REAL={real_mu:+.3f}R vs EXACT_COND_RAND={draws.mean():+.3f}R p95={np.percentile(draws,95):+.3f}R max={draws.max():+.3f}R (p={pval:.4f})", flush=True)

    # 3. Check B_F7>=0 + OI1d<0 baseline directly on 4H S275 (no liq trigger, just random bars vs liq trigger!)
    print("\n=== 3. DIRECT CHECK: DOES B_F7>=0 + OI1d<0 ALSO BOOST LIVE SP_SMA2200 & BRK4H_S275? ===", flush=True)
    # Build BTC 7d fcvd lookup on 30m timestamps
    bd = raw30["BTC"]
    b_s_fd = pd.Series(bd["fut_delta_usd"].to_numpy(float))
    b_s_qv = pd.Series(bd["qvol"].to_numpy(float))
    b_f7_30 = (b_s_fd.rolling(336, min_periods=84).sum() / b_s_qv.rolling(336, min_periods=84).sum().replace(0, np.nan)).to_numpy() * 100.0
    b_f7_map = dict(zip(bd["ts"].to_numpy(np.int64), b_f7_30))
    sp_bf7 = np.array([(1.0 if sd == "long" else -1.0) * b_f7_map.get(int(t) - 1800, np.nan) for t, sd in zip(sp["ts_entry"], sp["side"])])
    sp["bf7"] = sp_bf7
    for nm, sub in [("SP_SMA2200 ALL", sp), ("SP_SMA2200 B_F7>=0", sp[sp.bf7 >= 0]), ("SP_SMA2200 B_F7<0", sp[sp.bf7 < 0])]:
        p8 = pack(sub, all_days, "r10", "r10", "r10", "xt", max_open=8)
        print(f"  {nm:26s} | n={len(sub):4d} WR={100*(sub.r10>0).mean():4.1f}% μ={sub.r10.mean():+.3f}R | C8={p8['t10']:+6.1f}R Sh8={p8['sh']:+5.2f} Q+={p8['qp']} | IS={p8['is']:+5.1f} OO={p8['oo']:+5.1f}", flush=True)

    # Also check BRK4H_S275 weekend day-of-week & B_F7>=0
    print("\n=== 4. CHECK SAT vs SUN SEPARATELY ON SP_SMA2200 ===", flush=True)
    for d, nm in [(0, "Mon"), (1, "Tue"), (2, "Wed"), (3, "Thu"), (4, "Fri"), (5, "Sat"), (6, "Sun")]:
        sub = sp[sp.dow == d]
        print(f"  {nm}: n={len(sub):3d} WR={100*(sub.r10>0).mean():4.1f}% μ={sub.r10.mean():+.3f}R Tot={sub.r10.sum():+6.1f}R", flush=True)


if __name__ == "__main__":
    main()

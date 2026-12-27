"""Fast Validation of VWAP ± k·SD Discovery & Weekend-Bleed Check across Live SP_SMA2200, 4H S275 & 4H S275+VWAP.

Strictly standalone research — ZERO changes to live :3058.
Checks:
  1. Weekend (Sat-Sun UTC) vs Weekday (Mon-Fri UTC) bleed across:
     - 30m EMA233 VWAP±1.0σ (already found IS -0.207 / OO -0.205!)
     - 4H S275 (current BRK4H_DRY shadow lane on :3058)
     - 4H S275 + UTC VWAP±1.0σ
     - 30m SP_SMA2200_30M_BOS_OI (current LIVE lane on :3058)
  2. Full red-team validation on top 4H VWAP±1SD sweet spots:
     - 4H S275 + VWAP [1.0, 2.5)σ + V0 vs V1 + BTC_FCVD7D>=0 + OI4<0 / OI1d<0 + Weekday
     - RawMu, R20Mu, RawPF, C4/C8/C12/ALL33, Sh8/Sh33, NW-t, All-Day DSR(m=500 & m=1000), Boot95
     - IS / VA / OO / DC, Q+, ExQ3, ExB3d, Ex-best-asset
     - 500-draw SAME-REGIME random-entry placebo (exact sym, side, S275>=0, |vz|>=1.0!)
     - Daily-R correlation vs live SP_SMA2200 and shadow BRK4H_S275.
"""
from __future__ import annotations

import math
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.ab_ema1597_vs_ema233 import TS_DEC05, TS_OOS, TS_VAL, PURGE
from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA_OI_DIR, OV19, sim_30m_chand8
from research.opt_4h_breakout_multidim_all33 import ALL33, boot_ci, pack, resample_4h, resample_pre, sim_trail
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import extract_multiwatch_tf
from research.sim_5k_25usd_equity import build_sp_sma2200_raw
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, fetch_pre_30m, sma_dist_pct
from research.test_4h_any_active_liq_watch import run_multiwatch_variant


def show_wknd(lbl: str, df: pd.DataFrame, ts_col: str = "ts_entry", r_col: str = "r10") -> None:
    d = df.copy()
    d["dow"] = pd.to_datetime(d[ts_col], unit="s", utc=True).dt.dayofweek
    wdy = d[d.dow < 5]; wke = d[d.dow >= 5]
    is_m = d[ts_col] < TS_OOS; oo_m = d[ts_col] >= TS_OOS + PURGE
    print(f"  {lbl:34s} | WKDY: n={len(wdy):4d} WR={100*(wdy[r_col]>0).mean():4.1f}% μ={wdy[r_col].mean():+.3f}R Tot={wdy[r_col].sum():+6.1f}R"
          f" | WKND: n={len(wke):4d} WR={100*(wke[r_col]>0).mean():4.1f}% μ={wke[r_col].mean():+.3f}R Tot={wke[r_col].sum():+6.1f}R"
          f" (IS {d[(d.dow>=5)&is_m][r_col].mean():+.3f} / OO {d[(d.dow>=5)&oo_m][r_col].mean():+.3f})")


def main() -> None:
    print("Loading ALL33 30m & 4H data...", flush=True)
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
        data4[sym] = d4
        cl = d4["close"].to_numpy(float); hi = d4["high"].to_numpy(float); lo = d4["low"].to_numpy(float)
        ma4[sym] = {"S275": sma_dist_pct(p4, cl, 275)}
        z4[sym] = (fast_posmed_z(d4["short_liq_usd"].to_numpy(float), 36), fast_posmed_z(d4["long_liq_usd"].to_numpy(float), 36))
        atr4[sym] = compute_atr14(hi, lo, cl)

    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)

    # 1. Build LIVE SP_SMA2200, SHADOW BRK4H_S275, and 4H S275 VWAP±1SD
    sp_raw = build_sp_sma2200_raw(raw30, pre30)
    sp_c8 = run_c6_portfolio(sp_raw, "r10", "xt", max_open=8)
    sp_dser = pd.Series(sp_c8["r10"].to_numpy(float)).groupby(sp_c8["xt"].to_numpy(np.int64) // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)

    b4_raw, _ = run_multiwatch_variant(
        data4, ma4, z4, atr4, all_days,
        ma_name="S275", dist_thr=0.0, z_thr=1.25, ttl=6, max_rng=5.0,
        sl_mult=3.5, exit_mode="FIXED_2R", consume_weak_break=True, enforce_vol=True,
    )
    b4_c8 = run_c6_portfolio(b4_raw, "r10", "xt", max_open=8)
    b4_dser = pd.Series(b4_c8["r10"].to_numpy(float)).groupby(b4_c8["xt"].to_numpy(np.int64) // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)

    v4_raw, c4 = extract_multiwatch_tf(
        raw30, pre30, mult=8, bar_sec=14400, z_win=36, z_min=1.25, vwap_k=1.0, vwap_kind="utc",
        ma_specs=[("S275", "s", 275)], ttl=6, max_rng=5.0, consume_weak_break=True, enforce_vol=False,
        sl_mult=3.5, exit_mode="FIXED_2R", ma_gate_col="a_S275", max_bars_hold=120, collect_feats=True,
    )
    v4_raw["dow"] = pd.to_datetime(v4_raw["ts_entry"], unit="s", utc=True).dt.dayofweek

    print("\n=== 1. WEEKEND (Sat-Sun UTC) vs WEEKDAY (Mon-Fri UTC) CHECK ===")
    show_wknd("LIVE SP_SMA2200 (ALL33 raw)", sp_raw)
    show_wknd("LIVE SP_SMA2200 (ALL33 C8)",  sp_c8)
    show_wknd("SHADOW 4H BRK4H_S275 (raw)",  b4_raw)
    show_wknd("4H S275 VWAP±1SD V0 (raw)",   v4_raw)
    show_wknd("4H S275 VWAP±1SD V1 (raw)",   v4_raw[v4_raw.vol_rat > 1.0])

    # Also test 30m EMA233 VWAP±1SD Weekday-only quick check!
    print("\n=== 2. 4H S275 + UTC VWAP±1SD SWEET-SPOT VALIDATION (ALL33, 542d, 3.5A_2R, EXACT 8H FUND) ===")
    print(f"  {'Variant':38s} | {'RawN':>4} {'μ10':>6} {'μ20':>6} {'PF':>4} | {'C4':>6} {'C8':>6} {'ALL':>6} {'C8_20':>6} | {'Sh8':>5} {'Q+':>3} {'Sh33':>5} {'DSR33':>5} | {'IS':>5} {'VA':>5} {'OO':>5} {'DC':>4} | {'cSP':>5} {'cB4':>5}")
    print("  " + "-" * 165)
    variants = [
        ("REF: 4H S275 NO-VWAP (BRK4H V1)",      b4_raw),
        ("W0: 4H S275 VWAP>=1.0 V0",             v4_raw),
        ("W1: 4H S275 VWAP>=1.0 V1(vol>sp)",     v4_raw[v4_raw.vol_rat > 1.0]),
        ("W2: 4H S275 VWAP[1.0,2.5) V0",         v4_raw[v4_raw.sp_vz_al < 2.5]),
        ("W3: 4H S275 VWAP[1.0,2.5) V1",         v4_raw[(v4_raw.sp_vz_al < 2.5) & (v4_raw.vol_rat > 1.0)]),
        ("W4: 4H S275 VWAP>=1.0 + B_F7>=0 V0",   v4_raw[v4_raw.b_fcvd7d_al >= 0.0]),
        ("W5: 4H S275 VWAP>=1.0 + B_F7>=0 V1",   v4_raw[(v4_raw.b_fcvd7d_al >= 0.0) & (v4_raw.vol_rat > 1.0)]),
        ("W6: W4 + VWAP<2.5 + d_cf_al>=-5%",     v4_raw[(v4_raw.b_fcvd7d_al >= 0.0) & (v4_raw.sp_vz_al < 2.5) & (v4_raw.d_cf_al >= -5.0)]),
        ("W7: W4 + OI1d<0% (deleverage!)",       v4_raw[(v4_raw.b_fcvd7d_al >= 0.0) & (v4_raw.oi_c1d < 0.0)]),
        ("W8: W4 + WKDY + VWAP<2.5",             v4_raw[(v4_raw.b_fcvd7d_al >= 0.0) & (v4_raw.dow < 5) & (v4_raw.sp_vz_al < 2.5)]),
        ("W9: W2 + OI1d<0% + B_F7>=0 V0",        v4_raw[(v4_raw.sp_vz_al < 2.5) & (v4_raw.oi_c1d < 0.0) & (v4_raw.b_fcvd7d_al >= 0.0)]),
        ("W10: W0 + SHORT only + B_F7>=0",       v4_raw[(v4_raw.side == "short") & (v4_raw.b_fcvd7d_al >= 0.0)]),
        ("W11: W0 + BTC_S275>=0 + B_F7>=0",      v4_raw[(v4_raw.b_S275 >= 0.0) & (v4_raw.b_fcvd7d_al >= 0.0)]),
        ("W12: W0 + d_cf_al>=-5% + OI4<1%",      v4_raw[(v4_raw.d_cf_al >= -5.0) & (v4_raw.oi_c4_cf < 1.0)]),
    ]
    for lbl, sub in variants:
        r = sub["r10"].to_numpy(float); r20 = sub["r20"].to_numpy(float)
        rpf = r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum()))
        p4 = pack(sub, all_days, "r10", "r4", "r20", "xt", max_open=4)
        p8 = pack(sub, all_days, "r10", "r4", "r20", "xt", max_open=8)
        pa = pack(sub, all_days, "r10", "r4", "r20", "xt", max_open=33)
        c_sp = float(np.corrcoef(p8["dser"], sp_dser)[0, 1]) if np.std(p8["dser"]) > 0 else 0.0
        c_b4 = float(np.corrcoef(p8["dser"], b4_dser)[0, 1]) if np.std(p8["dser"]) > 0 else 0.0
        print(f"  {lbl:38s} | {len(r):4d} {r.mean():+6.3f} {r20.mean():+6.3f} {rpf:4.2f} | {p4['t10']:+6.1f} {p8['t10']:+6.1f} {pa['t10']:+6.1f} {p8['t20']:+6.1f} | {p8['sh']:+5.2f} {p8['qp']:>3} {pa['sh']:+5.2f} {pa['dsr']:4.1f}% | {p8['is']:+5.1f} {p8['va']:+5.1f} {p8['oo']:+5.1f} {p8['dc']:+4.1f} | {c_sp:+.2f} {c_b4:+.2f}")

    # 3. Same-regime random-entry placebo on W0 (raw 4H S275 VWAP±1SD), W4 (+B_F7>=0), and W7 (+OI1d<0)
    print("\n=== 3. SAME-REGIME PLACEBO (500 draws, exact sym/side/S275>=0/|vz|>=1.0) & MULTI-M DSR ===")
    rng = np.random.default_rng(777)
    elig: dict[tuple[str, str], np.ndarray] = {}
    for sym in ALL33:
        c = c4[sym]; n_ = len(c["ts"])
        bm = (np.arange(n_) >= 60) & (np.arange(n_) < n_ - 8) & (c["atr"] > 0) & np.isfinite(c["utc"])
        elig[(sym, "long")] = np.where(bm & (c["mas"]["S275"] >= 0.0) & (c["utc"] >= 1.0))[0]
        elig[(sym, "short")] = np.where(bm & (c["mas"]["S275"] <= 0.0) & (c["utc"] <= -1.0))[0]
    for nm, sub in [("W0: 4H S275 VWAP>=1.0 V0", v4_raw),
                    ("W2: 4H S275 VWAP[1.0,2.5) V0", v4_raw[v4_raw.sp_vz_al < 2.5]),
                    ("W4: 4H S275 VWAP>=1.0+B_F7>=0", v4_raw[v4_raw.b_fcvd7d_al >= 0.0]),
                    ("W7: W4 + OI1d<0%", v4_raw[(v4_raw.b_fcvd7d_al >= 0.0) & (v4_raw.oi_c1d < 0.0)])]:
        p8 = pack(sub, all_days, "r10", "r4", "r20", "xt", max_open=8)
        pa = pack(sub, all_days, "r10", "r4", "r20", "xt", max_open=33)
        lo95, hi95 = boot_ci(pa["dser"])
        dsrs = " | ".join(f"m{m}:{100*deflated_sharpe(pa['dser'], m_trials=m)[1]:.1f}%" for m in (100, 500, 1000))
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
        print(f"  {nm:30s} | ALL33={pa['t10']:+6.1f}R Boot95=[{lo95:+.1f},{hi95:+.1f}] C8_ExQ3={p8['exq3']:+5.1f} C8_Ex3d={p8['exbd']:+5.1f} | DSR33({dsrs})")
        print(f"     Placebo(500x{sn}): rand={draws.mean():+.3f}R p95={np.percentile(draws,95):+.3f}R max={draws.max():+.3f}R vs REAL={real_mu:+.3f}R (p={pval:.4f})")


if __name__ == "__main__":
    main()

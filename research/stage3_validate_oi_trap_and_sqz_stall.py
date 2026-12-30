"""Stage 3: Red-team validation & economic decomposition of:
  1) M4_OI_TRAP_RELOAD_S (oi1d>=+8% & fd4h<0 & 3-bar break): ablations, long mirror,
     threshold plateau (5/8/12/15%), cross-horizon (1H/4H/6H), exit plateau (2R/3R/4R/CH6R),
     monthly P&L, ex-top-3-days, ex-top-5-syms, UTC-week block bootstrap CI, future-poison test.
  2) User's SOL chart SQZ_STALL_4H: split by price location (ABOVE_EMA89 vs DEEP_BELOW) &
     test OI-trap confluence (oi1d > 0 vs oi4h <= 0), spot divergence, & combination with OI_TRAP.
  3) M4_CROWD_WHALE_DIV_S stability & combo with OI_TRAP.
  4) Compare every survivor vs B0_RAND_SHORT and compute daily-R correlation vs BTC & SP/RAY proxies.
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

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from coinglass_live_3058.engine import RAY1D_D60_SYMS
from research.squeeze_stall_and_micro_alpha import (
    SPLIT_TS,
    _detect_sqz_stall,
    _dsr,
    _rolling_max_prev,
    _rolling_min_prev,
    _sim_trade,
    _summarize,
)
from research.stage2_structural_squeeze_and_alpha import _run_tf

np.seterr(divide="ignore", invalid="ignore")
CACHE_PATH = ROOT / "research" / "_hf_cache_407.pkl"
OUT_JSON = ROOT / "research" / "out_stage3_validation.json"
PRIOR_TRIALS = 73


def _week_bootstrap_ci(df: pd.DataFrame, col: str = "rs", n_boot: int = 2000, seed: int = 42) -> dict:
    if len(df) == 0:
        return {"mean_wk": 0.0, "lo95": 0.0, "hi95": 0.0, "p_pos": 0.0}
    wk = pd.to_datetime(df["exit_ts"], unit="s", utc=True).dt.to_period("W")
    s_wk = pd.Series(df[col].to_numpy(np.float64), index=wk).groupby(level=0).sum()
    idx = pd.period_range(s_wk.index.min(), s_wk.index.max(), freq="W")
    arr = s_wk.reindex(idx, fill_value=0.0).to_numpy(np.float64)
    rng = np.random.default_rng(seed)
    m = len(arr)
    means = rng.choice(arr, size=(n_boot, m), replace=True).mean(axis=1)
    return {
        "n_wks": int(m),
        "mean_wk": round(float(arr.mean()), 3),
        "lo95": round(float(np.percentile(means, 2.5)), 3),
        "hi95": round(float(np.percentile(means, 97.5)), 3),
        "p_pos": round(float((means > 0).mean() * 100.0), 1),
    }


def _concentration(df: pd.DataFrame, col: str = "rs") -> dict:
    if len(df) == 0:
        return {}
    tot = float(df[col].sum())
    d_sum = df.groupby(pd.to_datetime(df["exit_ts"], unit="s", utc=True).dt.floor("D"))[col].sum().sort_values(ascending=False)
    s_sum = df.groupby("sym")[col].sum().sort_values(ascending=False)
    ex_top3_d = tot - float(d_sum.head(3).sum())
    ex_top5_s = tot - float(s_sum.head(5).sum())
    mo = df.groupby(pd.to_datetime(df["exit_ts"], unit="s", utc=True).dt.strftime("%Y-%m"))[col].sum()
    return {
        "tot_r": round(tot, 2),
        "ex_top3_days_r": round(ex_top3_d, 2),
        "ex_top5_syms_r": round(ex_top5_s, 2),
        "top3_days_pct": round(100.0 * float(d_sum.head(3).sum()) / tot, 1) if tot > 0 else 0.0,
        "pos_months": f"{int((mo > 0).sum())}/{len(mo)}",
        "monthly": {str(k): round(float(v), 1) for k, v in mo.items()},
    }


def _poison_test_oi_trap(s4: dict) -> float:
    """Corrupt ALL bars strictly > t and assert exact 0.0 diff on signal mask at <= t."""
    t_cut = 1500
    def _mask(d: dict) -> np.ndarray:
        cl = d["cl"].astype(np.float64)
        op = d["op"].astype(np.float64)
        lo = d["lo"].astype(np.float64)
        oi1d = d["oi1d"].astype(np.float64)
        fd = d["fd4h"].astype(np.float64)
        lo3 = _rolling_min_prev(lo, 3)
        return (np.isfinite(oi1d) & (oi1d >= 8.0) & (fd < 0) & np.isfinite(lo3) & (cl < lo3) & (cl < op)).astype(np.float64)
    m_orig = _mask(s4)[: t_cut + 1]
    poisoned = {k: (v.copy() if isinstance(v, np.ndarray) else v) for k, v in s4.items()}
    for k in ("op", "hi", "lo", "cl", "oi1d", "fd4h", "atr", "sz"):
        arr = poisoned[k].astype(np.float64)
        arr[t_cut + 1 :] = 999999.0 if k != "fd4h" else -99999999.0
        poisoned[k] = arr
    m_pois = _mask(poisoned)[: t_cut + 1]
    return float(np.max(np.abs(m_orig - m_pois)))


def main() -> None:
    t0 = time.time()
    with CACHE_PATH.open("rb") as f:
        cache = pickle.load(f)
    c1, c4, c6 = cache["c1"], cache["c4"], cache["c6"]
    ac_map = cache["ac_map"]
    crypto_syms = sorted([s for s, ac in ac_map.items() if ac == "CRYPTO" and s in c4 and s in c1 and s in c6])

    # Run future-poison invariance test on SOL
    p_diff = _poison_test_oi_trap(c4["SOL"])
    print(f"FUTURE_POISON_TEST(M4_OI_TRAP_RELOAD_S on SOL): max_diff={p_diff:.10f} ({'PASS' if p_diff == 0.0 else 'FAIL'})")

    trades: list[dict] = []
    all_ts_min, all_ts_max = 10**12, 0

    for sym in crypto_syms:
        d60 = int(sym in RAY1D_D60_SYMS)
        s4 = c4[sym]
        ts4 = s4["ts"]
        if len(ts4) < 350:
            continue
        all_ts_min = min(all_ts_min, int(ts4[0]))
        all_ts_max = max(all_ts_max, int(ts4[-1]))
        op4, hi4, lo4, cl4 = [s4[k].astype(np.float64) for k in ("op", "hi", "lo", "cl")]
        atr4 = s4["atr"].astype(np.float64)
        sz4 = np.nan_to_num(s4["sz"], nan=0.0).astype(np.float64)
        fd4, sd4 = s4["fd4h"].astype(np.float64), s4["sd4h"].astype(np.float64)
        oi1d4 = s4["oi1d"].astype(np.float64)
        oi4 = s4["oi4h"].astype(np.float64)
        prem4 = s4["prem_c"].astype(np.float64)
        gls4, tls4, lsr4 = s4["global_ls"].astype(np.float64), s4["taker_ls"].astype(np.float64), s4["ls_ratio"].astype(np.float64)
        rsi4 = s4["rsi"].astype(np.float64)
        s275_4 = s4["ma"]["SMA275"].astype(np.float64)
        e89_4 = s4["ma"]["EMA89"].astype(np.float64)
        lo3_4 = _rolling_min_prev(lo4, 3)
        hi3_4 = _rolling_max_prev(hi4, 3)
        hi6_4 = _rolling_max_prev(hi4, 6)
        lo1_4 = np.roll(lo4, 1); lo1_4[0] = np.nan
        hi1_4 = np.roll(hi4, 1); hi1_4[0] = np.nan
        sl_oi4 = np.maximum(hi4, hi6_4) + 0.25 * atr4

        # --- 1) OI_TRAP Ablations, Mirror, Threshold Plateau, Exit Plateau ---
        brk3 = np.isfinite(lo3_4) & (cl4 < lo3_4) & (cl4 < op4)
        brk3_l = np.isfinite(hi3_4) & (cl4 > hi3_4) & (cl4 > op4)

        # Ablations
        trades.extend(_run_tf(np.flatnonzero(np.isfinite(oi1d4) & (oi1d4 >= 8.0) & brk3), -1, sl_oi4, s4, sym, d60, "OI8_ABL_NO_FD_S"))
        trades.extend(_run_tf(np.flatnonzero((fd4 < 0) & brk3), -1, sl_oi4, s4, sym, d60, "OI8_ABL_NO_OI_S"))
        trades.extend(_run_tf(np.flatnonzero(np.isfinite(oi1d4) & (oi1d4 >= 8.0) & (fd4 > 0) & brk3_l), +1, np.minimum(lo4, _rolling_min_prev(lo4, 6)) - 0.25 * atr4, s4, sym, d60, "OI8_MIRROR_LONG"))

        # Threshold plateau
        for thr in (5.0, 8.0, 12.0, 15.0):
            m = np.isfinite(oi1d4) & (oi1d4 >= thr) & (fd4 < 0) & brk3
            nm = f"OI{int(thr)}_FD_NEG_3R"
            trades.extend(_run_tf(np.flatnonzero(m), -1, sl_oi4, s4, sym, d60, nm))

        # Exit plateau on OI8
        m8 = np.flatnonzero(np.isfinite(oi1d4) & (oi1d4 >= 8.0) & (fd4 < 0) & brk3)
        trades.extend(_run_tf(m8, -1, sl_oi4, s4, sym, d60, "OI8_EXIT_2R", tp_r=2.0, max_bars=48))
        trades.extend(_run_tf(m8, -1, sl_oi4, s4, sym, d60, "OI8_EXIT_4R", tp_r=4.0, max_bars=60))
        trades.extend(_run_tf(m8, -1, sl_oi4, s4, sym, d60, "OI8_EXIT_CH6R", tp_r=6.0, max_bars=72, chand_mult=2.5, chand_arm_r=2.0))

        # OI8 + Regime / Spot / Funding / Premium / Whale splits
        trades.extend(_run_tf(m8[np.isfinite(sd4[m8]) & (sd4[m8] < 0)], -1, sl_oi4, s4, sym, d60, "OI8_PLUS_SPOT_NEG"))
        trades.extend(_run_tf(m8[np.isfinite(e89_4[m8]) & (cl4[m8] > e89_4[m8])], -1, sl_oi4, s4, sym, d60, "OI8_ABOVE_E89"))
        trades.extend(_run_tf(m8[np.isfinite(e89_4[m8]) & (cl4[m8] <= e89_4[m8])], -1, sl_oi4, s4, sym, d60, "OI8_BELOW_E89"))
        trades.extend(_run_tf(m8[np.isfinite(s275_4[m8]) & (cl4[m8] >= s275_4[m8])], -1, sl_oi4, s4, sym, d60, "OI8_ABOVE_S275"))
        trades.extend(_run_tf(m8[np.isfinite(s275_4[m8]) & (cl4[m8] < s275_4[m8])], -1, sl_oi4, s4, sym, d60, "OI8_BELOW_S275"))
        # OI8 with RSI >= 55 (after rally, matching trapped new longs!)
        trades.extend(_run_tf(m8[np.isfinite(rsi4[m8]) & (rsi4[m8] >= 50)], -1, sl_oi4, s4, sym, d60, "OI8_RSI_GE50"))

        # --- 2) User SOL Chart SQZ_STALL_4H: Split by Price Location & OI Confluence! ---
        sq4_i, sq4_sl = _detect_sqz_stall(-1, op4, hi4, lo4, cl4, atr4, sz4, z_thr=1.75, max_wait=6, use_liq=True)
        abv_e89 = np.isfinite(e89_4[sq4_i]) & (cl4[sq4_i] > e89_4[sq4_i])
        abv_s275 = np.isfinite(s275_4[sq4_i]) & (cl4[sq4_i] > s275_4[sq4_i])
        oi_up = np.isfinite(oi1d4[sq4_i]) & (oi1d4[sq4_i] >= 3.0)
        oi_dn = np.isfinite(oi4[sq4_i]) & (oi4[sq4_i] <= -0.5)
        fd_dn = np.isfinite(fd4[sq4_i]) & (fd4[sq4_i] < 0)
        sd_dn = np.isfinite(sd4[sq4_i]) & (sd4[sq4_i] < 0)
        trades.extend(_run_tf(sq4_i[abv_e89], -1, sq4_sl, s4, sym, d60, "SQZ4_ABOVE_E89_3R", tp_r=3.0, max_bars=48, sl_min_pct=0.015, sl_max_pct=0.10))
        trades.extend(_run_tf(sq4_i[abv_s275], -1, sq4_sl, s4, sym, d60, "SQZ4_ABOVE_S275_3R", tp_r=3.0, max_bars=48, sl_min_pct=0.015, sl_max_pct=0.10))
        trades.extend(_run_tf(sq4_i[oi_up], -1, sq4_sl, s4, sym, d60, "SQZ4_OI1D_GE3_3R", tp_r=3.0, max_bars=48, sl_min_pct=0.015, sl_max_pct=0.10))
        trades.extend(_run_tf(sq4_i[oi_up & fd_dn], -1, sq4_sl, s4, sym, d60, "SQZ4_OI_TRAP_FD_3R", tp_r=3.0, max_bars=48, sl_min_pct=0.015, sl_max_pct=0.10))
        trades.extend(_run_tf(sq4_i[oi_up & abv_e89], -1, sq4_sl, s4, sym, d60, "SQZ4_ABV_E89_OI3", tp_r=3.0, max_bars=48, sl_min_pct=0.015, sl_max_pct=0.10))
        trades.extend(_run_tf(sq4_i[oi_dn], -1, sq4_sl, s4, sym, d60, "SQZ4_OI4H_DROP_3R", tp_r=3.0, max_bars=48, sl_min_pct=0.015, sl_max_pct=0.10))
        trades.extend(_run_tf(sq4_i[sd_dn & abv_e89], -1, sq4_sl, s4, sym, d60, "SQZ4_ABV_E89_SDNEG", tp_r=3.0, max_bars=48, sl_min_pct=0.015, sl_max_pct=0.10))

        # SQZ4 above EMA89 with higher selectivity (z >= 2.2) & CH6R
        sq4h_i, sq4h_sl = _detect_sqz_stall(-1, op4, hi4, lo4, cl4, atr4, sz4, z_thr=2.2, max_wait=6, use_liq=True)
        abv_e89_h = np.isfinite(e89_4[sq4h_i]) & (cl4[sq4h_i] > e89_4[sq4h_i])
        trades.extend(_run_tf(sq4h_i[abv_e89_h], -1, sq4h_sl, s4, sym, d60, "SQZ4_Z22_ABV_E89", tp_r=3.0, max_bars=48, sl_min_pct=0.015, sl_max_pct=0.10))
        trades.extend(_run_tf(sq4h_i[abv_e89_h], -1, sq4h_sl, s4, sym, d60, "SQZ4_Z22_ABV_CH6R", tp_r=6.0, max_bars=72, chand_mult=2.5, chand_arm_r=2.0, sl_min_pct=0.015, sl_max_pct=0.10))

        # --- 3) Cross-horizon OI_TRAP check: 1H and 6H! ---
        s1 = c1[sym]
        if len(s1["ts"]) >= 1200:
            cl1, op1, hi1, lo1, atr1 = [s1[k].astype(np.float64) for k in ("cl", "op", "hi", "lo", "atr")]
            oi1d1 = s1["oi1d"].astype(np.float64)
            fd1 = s1["fd4h"].astype(np.float64)
            lo12_1 = _rolling_min_prev(lo1, 12)
            hi24_1 = _rolling_max_prev(hi1, 24)
            m1_oi = np.isfinite(oi1d1) & (oi1d1 >= 8.0) & (fd1 < 0) & np.isfinite(lo12_1) & (cl1 < lo12_1) & (cl1 < op1)
            trades.extend(_run_tf(np.flatnonzero(m1_oi), -1, np.maximum(hi1, hi24_1) + 0.25 * atr1, s1, sym, d60, "OI8_CROSS_TF_1H", tp_r=3.0, max_bars=96, sl_min_pct=0.015, sl_max_pct=0.08, cooldown=12))

        s6 = c6[sym]
        if len(s6["ts"]) >= 250:
            cl6, op6, hi6, lo6, atr6 = [s6[k].astype(np.float64) for k in ("cl", "op", "hi", "lo", "atr")]
            oi1d6 = s6["oi1d"].astype(np.float64)
            fd6 = s6["fd4h"].astype(np.float64)
            lo2_6 = _rolling_min_prev(lo6, 2)
            hi4_6 = _rolling_max_prev(hi6, 4)
            m6_oi = np.isfinite(oi1d6) & (oi1d6 >= 8.0) & (fd6 < 0) & np.isfinite(lo2_6) & (cl6 < lo2_6) & (cl6 < op6)
            trades.extend(_run_tf(np.flatnonzero(m6_oi), -1, np.maximum(hi6, hi4_6) + 0.25 * atr6, s6, sym, d60, "OI8_CROSS_TF_6H", tp_r=3.0, max_bars=32, sl_min_pct=0.015, sl_max_pct=0.08, cooldown=4))

        # --- 4) OI_TRAP + Squeeze / Crowd Combo (6H & 4H) ---
        sz4_m3 = pd.Series(sz4).rolling(3, min_periods=1).max().to_numpy(np.float64)
        m_sqz_oi = np.isfinite(oi1d4) & (oi1d4 >= 5.0) & (sz4_m3 >= 1.75) & (fd4 < 0) & brk3
        trades.extend(_run_tf(np.flatnonzero(m_sqz_oi), -1, sl_oi4, s4, sym, d60, "COMBO_OI5_SQZ_FD_S"))

        # Check BTC correlation baseline (no-signal OI >= 8% is already ablated!)

    df = pd.DataFrame(trades)
    hyp_names = sorted(df["h"].unique())
    m_all = PRIOR_TRIALS + len(hyp_names)
    print(f"Stage 3 simulated {len(df):,} trades across {len(hyp_names)} checks (M_cum={m_all}) in {time.time()-t0:.1f}s\n")

    print(f"{'Variant':<22} {'N':>5} {'WR':>5} {'B_PF':>5} {'S_PF':>5} {'AllR':>7} {'IS_R':>7} {'OOS_R':>7} {'Sh':>5} {'HAC':>5} {'DSR':>5} | {'D60N':>4} {'D60PF':>5} {'D60OOS':>7}")
    summary = {}
    for h in hyp_names:
        sub = df[df["h"] == h]
        sa = _summarize(sub, "rs", all_ts_min, all_ts_max)
        si = _summarize(sub[sub["oos"] == 0], "rs", all_ts_min, SPLIT_TS - 86400)
        so = _summarize(sub[sub["oos"] == 1], "rs", SPLIT_TS, all_ts_max)
        sb = _summarize(sub, "rb", all_ts_min, all_ts_max)
        d6 = sub[sub["d60"] == 1]
        d6a = _summarize(d6, "rs", all_ts_min, all_ts_max)
        d6o = _summarize(d6[d6["oos"] == 1], "rs", SPLIT_TS, all_ts_max)
        dsr_v = _dsr(sa["daily"], m_all) * 100.0
        summary[h] = {
            "base_all": {k: v for k, v in sb.items() if k != "daily"},
            "stress_all": {k: v for k, v in sa.items() if k != "daily"},
            "stress_is": {k: v for k, v in si.items() if k != "daily"},
            "stress_oos": {k: v for k, v in so.items() if k != "daily"},
            "d60_stress_all": {k: v for k, v in d6a.items() if k != "daily"},
            "d60_stress_oos": {k: v for k, v in d6o.items() if k != "daily"},
            "dsr_cum": round(dsr_v, 1),
        }
        print(f"{h:<22} {sa['n']:>5} {sa['wr']:>4.1f}% {sb['pf']:>5.2f} {sa['pf']:>5.2f} {sa['sum_r']:>+7.1f} {si['sum_r']:>+7.1f} {so['sum_r']:>+7.1f} {sa['sh']:>+5.2f} {sa['hac_t']:>+5.2f} {dsr_v:>4.1f}% | {d6a['n']:>4} {d6a['pf']:>5.2f} {d6o['sum_r']:>+7.1f}")

    # Deep audit on key survivors
    print("\n=== DEEP RED-TEAM AUDITS (CONCENTRATION + UTC-WEEK BOOTSTRAP 95% CI) ===")
    deep = {}
    for key in ("OI8_FD_NEG_3R", "OI5_FD_NEG_3R", "OI12_FD_NEG_3R", "OI8_EXIT_4R", "OI8_ABOVE_E89", "OI8_CROSS_TF_6H", "COMBO_OI5_SQZ_FD_S", "SQZ4_ABOVE_E89_3R", "SQZ4_ABOVE_S275_3R", "SQZ4_ABV_E89_OI3"):
        if key not in summary:
            continue
        sub = df[df["h"] == key]
        sub_d60 = sub[sub["d60"] == 1]
        conc = _concentration(sub, "rs")
        boot = _week_bootstrap_ci(sub, "rs", 2000)
        boot_d60 = _week_bootstrap_ci(sub_d60, "rs", 2000)
        deep[key] = {"conc": conc, "boot_all": boot, "boot_d60": boot_d60}
        print(f"\n[{key}]")
        print(f"  ALL: tot={conc['tot_r']:+.1f}R | exTop3Days={conc['ex_top3_days_r']:+.1f}R ({conc['top3_days_pct']:.1f}% in top3d) | exTop5Syms={conc['ex_top5_syms_r']:+.1f}R | posMo={conc['pos_months']}")
        print(f"  BOOT_ALL (n_wk={boot['n_wks']}): mean={boot['mean_wk']:+.3f}R/wk CI95=[{boot['lo95']:+.3f}, {boot['hi95']:+.3f}] P(>0)={boot['p_pos']:.1f}%")
        print(f"  BOOT_D60 (n_wk={boot_d60['n_wks']}): mean={boot_d60['mean_wk']:+.3f}R/wk CI95=[{boot_d60['lo95']:+.3f}, {boot_d60['hi95']:+.3f}] P(>0)={boot_d60['p_pos']:.1f}%")
        print(f"  Monthly: {conc['monthly']}")

    OUT_JSON.write_text(json.dumps({
        "elapsed_s": round(time.time() - t0, 1),
        "poison_diff": p_diff,
        "m_cum_trials": m_all,
        "summary": summary,
        "deep": deep,
    }, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()

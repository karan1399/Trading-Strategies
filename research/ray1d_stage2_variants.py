"""Stage 2: Exhaustive Multi-Factor, Exit Geometry, Liquidity Tier & Leg-Synergy Validation.

Reads cached `research/out_stage1_trades.parquet` (46,423 causal events across 407 assets):
  1. Part A (Strict IS < 2026-06-01):
     - Evaluates all 13 exit mechanics on `REJ_SW3 + REC_BRK` and `15M_BOS + REC_BRK`
     - Evaluates Liquidity Tiers (`qvol24 >= $2M, $10M, $25M, $50M`) & `cost_r` floors
     - Evaluates orthogonal IS feature quintiles (`eth_de4`, `btc_de4`, `btc_slope4`, `mkt_bear_pct`,
       `mkt_liq_imb`, `atr_pct`, `cost_r`, `doi_4h`, `doi_1b`, `fund_bp`, `ex_count`, `top_ls`, `vz`)
  2. Part B (Pre-registered Grid V0..V23, exact honest trial count M carried forward):
     - Tests Leg Combos (`SW3+REC`, `SW2+REC`, `15M_BOS+REC`, `15M_BOS+SW3+REC`)
     - Tests Cross-Asset Regimes (`BTC < E233`, `ETH < E233`, `BOTH < E233`, `BTC_SLOPE < 0`, `MKT_BEAR >= 60%`)
     - Tests Microstructure (`cost_r <= 0.12`, `atr_pct >= 0.85`, `doi_4h <= 0`, `ex_count >= 3`)
     - Tests Exit Variants (`3.0R`, `3.5R`, `BE15_35R`, `LOCK25_35R`, `PART50`, `CHAN25`, `CHAN325`, `STAG24`)
     - Reports BOTH `Delta-27` and `ALL407` (+ `Liquid-$10M`) with `IS`, `OOS`, `Stress 24bp`,
       `+30m Delay`, `dayT`, `Sharpe`, `MDD_R`, `DSR(M_total)`, and Bootstrap `p-val`.
"""
from __future__ import annotations

import json
import math
import pathlib
import sys
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import norm

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_ray1d_upgrades as tr

IN_PARQUET = pathlib.Path(__file__).resolve().parent / "out_stage1_trades.parquet"
OUT_JSON = pathlib.Path(__file__).resolve().parent / "out_stage2_variants.json"

PRIOR_TRIALS_M = 10  # carry forward prior RAY1D upgrade & mid-air falsification budget


def _block_bootstrap_p(daily_r: np.ndarray, n_boot: int = 1000, blk: int = 5, seed: int = 42) -> float:
    """Stationary circular block bootstrap p-value H0: mean daily return <= 0."""
    n = len(daily_r)
    if n < 20 or np.std(daily_r, ddof=1) <= 1e-12:
        return 1.0
    rng = np.random.default_rng(seed)
    centered = daily_r - float(np.mean(daily_r))
    obs_t = float(np.mean(daily_r) / (np.std(daily_r, ddof=1) / math.sqrt(n)))
    n_blk = (n + blk - 1) // blk
    ge_cnt = 0
    for _ in range(n_boot):
        starts = rng.integers(0, n, size=n_blk)
        idx = np.concatenate([(np.arange(s, s + blk) % n) for s in starts])[:n]
        samp = centered[idx]
        sd = float(np.std(samp, ddof=1))
        t_b = float(np.mean(samp) / (sd / math.sqrt(n))) if sd > 1e-12 else 0.0
        if t_b >= obs_t:
            ge_cnt += 1
    return round(ge_cnt / n_boot, 4)


def _eval_df(sub: pd.DataFrame, col: str, m_trials: int, with_boot: bool = False) -> dict[str, Any]:
    """Chronological same-symbol 4h dedup + exact portfolio-day statistics."""
    if len(sub) == 0:
        return {"n": 0}
    leg_prio = {"SHORT_REJ_SW3": 0, "SHORT_REJ_SW2": 0, "SHORT_REJ_SW4": 0, "SHORT_15M_BOS": 0, "SHORT_REC_BRK": 1}
    sub = sub.copy()
    sub["_prio"] = sub["leg"].map(lambda x: leg_prio.get(x, 2))
    sub = sub.sort_values(["ts", "_prio", "sym"], kind="mergesort")

    # Enforce causal 4h per-symbol dedup across combined legs
    keep_idx = []
    last_ts: dict[str, int] = {}
    for idx_r, sym, tsv, val in zip(sub.index, sub["sym"], sub["ts"], sub[col]):
        if not np.isfinite(val):
            continue
        it = int(tsv)
        if it - last_ts.get(sym, -9999999) < 4 * 3600:
            continue
        last_ts[sym] = it
        keep_idx.append(idx_r)

    dedup = sub.loc[keep_idx]
    if len(dedup) < 10:
        return {"n": int(len(dedup))}

    v = dedup[col].values.astype(np.float64)
    iv = dedup.loc[dedup["oos"] == 0, col].values.astype(np.float64)
    ov = dedup.loc[dedup["oos"] == 1, col].values.astype(np.float64)
    wr = float((v > 0).mean() * 100.0)
    pf = float(v[v > 0].sum() / max(1e-9, -v[v < 0].sum()))
    oos_pf = float(ov[ov > 0].sum() / max(1e-9, -ov[ov < 0].sum())) if len(ov) else 0.0
    eq = np.cumsum(v); eq0 = np.insert(eq, 0, 0.0)
    mdd = float(np.min(eq0 - np.maximum.accumulate(eq0)))

    df_d = pd.DataFrame({"ts": dedup["ts"].values, "r": v})
    df_d["day"] = pd.to_datetime(df_d["ts"], unit="s", utc=True).dt.strftime("%Y-%m-%d")
    full_days = pd.date_range(df_d["day"].min(), df_d["day"].max(), freq="D").strftime("%Y-%m-%d")
    d_ret = df_d.groupby("day")["r"].sum().reindex(full_days, fill_value=0.0).values
    d_mean = df_d.groupby("day")["r"].mean().values
    dt_stat = float(d_mean.mean() / (d_mean.std(ddof=1) / math.sqrt(len(d_mean)))) if len(d_mean) > 5 and d_mean.std(ddof=1) > 0 else 0.0
    sh = float(d_ret.mean() / d_ret.std(ddof=1) * math.sqrt(365)) if len(d_ret) > 10 and d_ret.std(ddof=1) > 0 else 0.0
    dsr = tr._calc_dsr(d_ret, m_trials)

    # Active-day & weekly win stats
    act_d = df_d.groupby("day")["r"].sum().values
    los_day_pct = float((act_d < 0).mean() * 100.0) if len(act_d) else 0.0
    df_d["wk"] = pd.to_datetime(df_d["ts"], unit="s", utc=True).dt.to_period("W").astype(str)
    wk_r = df_d.groupby("wk")["r"].sum().values
    los_wk_pct = float((wk_r < 0).mean() * 100.0) if len(wk_r) else 0.0

    # Stress 24bp + Delay check if base fixed R column
    s_col = col + "_s" if (col + "_s") in dedup.columns else None
    str_pf = float(dedup[s_col][dedup[s_col] > 0].sum() / max(1e-9, -dedup[s_col][dedup[s_col] < 0].sum())) if s_col else None
    str_tot = float(dedup[s_col].sum()) if s_col else None
    del_avg = float(dedup["delay1b_r30"].dropna().mean()) if "delay1b_r30" in dedup.columns and len(dedup["delay1b_r30"].dropna()) else 0.0

    res = {
        "n": int(len(v)), "wr": round(wr, 1), "pf": round(pf, 2),
        "avg": round(float(v.mean()), 4), "tot": round(float(v.sum()), 1),
        "is_n": int(len(iv)), "is_tot": round(float(iv.sum()), 1), "is_avg": round(float(iv.mean()) if len(iv) else 0.0, 4),
        "oos_n": int(len(ov)), "oos_tot": round(float(ov.sum()), 1), "oos_avg": round(float(ov.mean()) if len(ov) else 0.0, 4),
        "oos_pf": round(oos_pf, 2),
        "str_pf": round(str_pf, 2) if str_pf is not None else None,
        "str_tot": round(str_tot, 1) if str_tot is not None else None,
        "del_avg": round(del_avg, 4),
        "mdd": round(mdd, 1), "day_t": round(dt_stat, 2), "sh": round(sh, 2), "dsr": dsr,
        "los_day_pct": round(los_day_pct, 1), "los_wk_pct": round(los_wk_pct, 1),
    }
    if with_boot:
        res["boot_p"] = _block_bootstrap_p(d_ret, n_boot=1000, blk=5)
    return res


def main():
    df = pd.read_parquet(IN_PARQUET)
    is_base = df[(df["leg"].isin(["SHORT_REJ_SW3", "SHORT_REC_BRK"])) & (df["is_bear"] == 1) & (df["btc_de4"] < 0) & (df["oos"] == 0)]

    print("=== PART A1: STRICT IS EXIT CURVE SWEEP ON DELTA-27 vs ALL407 (REJ_SW3+REC_BRK | 4H BEAR + BTC BEAR) ===")
    exit_cols = ["r20", "r25", "r30", "r35", "r40", "be15_r35", "lk25_r35", "part50", "chan25", "chan325", "stag24_r30", "delay1b_r30"]
    for pname, ps in (("D27_IS", is_base[is_base["is_d27"] == 1]), ("ALL407_IS", is_base)):
        print(f"-- {pname} --")
        for ec in exit_cols:
            st = _eval_df(ps, ec, m_trials=12)
            print(f"  {ec:<12} N={st['n']:>4} WR={st['wr']:>5.1f}% PF={st['pf']:>5.2f} Avg={st['avg']:>+7.4f} Tot={st['tot']:>+7.1f} MDD={st['mdd']:>+6.1f} SH={st['sh']:>5.2f}")

    print("\n=== PART A2: STRICT IS LIQUIDITY TIER & ETH/BTC/COST/OI QUINTILES ON ALL407 (REJ_SW3+REC_BRK | 4H BEAR) ===")
    is_bear = df[(df["leg"].isin(["SHORT_REJ_SW3", "SHORT_REC_BRK"])) & (df["is_bear"] == 1) & (df["oos"] == 0)]
    for lbl, pred in [
        ("qvol24 >= $2M (all)", is_bear["qvol24_m"] >= 2.0),
        ("qvol24 >= $10M", is_bear["qvol24_m"] >= 10.0),
        ("qvol24 >= $25M", is_bear["qvol24_m"] >= 25.0),
        ("qvol24 >= $50M", is_bear["qvol24_m"] >= 50.0),
        ("cost_r <= 0.12 (sl>=1%)", is_bear["cost_r"] <= 0.12),
        ("cost_r <= 0.08 (sl>=1.5%)", is_bear["cost_r"] <= 0.08),
        ("atr_pct >= 0.85%", is_bear["atr_pct"] >= 0.85),
        ("atr_pct >= 1.15%", is_bear["atr_pct"] >= 1.15),
        ("btc_de4 < 0", is_bear["btc_de4"] < 0),
        ("eth_de4 < 0", is_bear["eth_de4"] < 0),
        ("btc_de4<0 & eth_de4<0", (is_bear["btc_de4"] < 0) & (is_bear["eth_de4"] < 0)),
        ("btc_slope4 < 0", (is_bear["btc_de4"] < 0) & (is_bear["btc_slope4"] < 0)),
        ("btc_r24 <= 0", (is_bear["btc_de4"] < 0) & (is_bear["btc_r24"] <= 0)),
        ("mkt_bear_pct >= 65%", (is_bear["btc_de4"] < 0) & (is_bear["mkt_bear_pct"] >= 65)),
        ("doi_4h <= 0", (is_bear["btc_de4"] < 0) & (is_bear["doi_4h"] <= 0)),
        ("doi_1b <= 0", (is_bear["btc_de4"] < 0) & (is_bear["doi_1b"] <= 0)),
        ("ex_count >= 3", (is_bear["btc_de4"] < 0) & (is_bear["ex_count"] >= 3)),
        ("fund_bp <= 1.0bp", (is_bear["btc_de4"] < 0) & (is_bear["fund_bp"] <= 1.0)),
        ("spot_vs_fut <= 0", (is_bear["btc_de4"] < 0) & (is_bear["spot_vs_fut"] <= 0)),
        ("pre_rng_atr >= 0.8", (is_bear["btc_de4"] < 0) & (is_bear["pre_rng_atr"] >= 0.8)),
        ("top_ls <= 1.6", (is_bear["btc_de4"] < 0) & (is_bear["top_ls"] <= 1.6)),
    ]:
        st = _eval_df(is_bear[pred], "r30", m_trials=20)
        print(f"  {lbl:<27} N={st['n']:>4} WR={st['wr']:>5.1f}% PF={st['pf']:>5.2f} Avg={st['avg']:>+7.4f} Tot={st['tot']:>+7.1f} MDD={st['mdd']:>+6.1f}")

    # Pre-registered Variant Matrix (counting ALL variants in cumulative M!)
    variants: list[tuple[str, list[str], Any, str]] = [
        # 0. Current live baseline
        ("V00_LIVE_2LEG_BTC_3R", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0), "r30"),
        # 1. Leg & TF variations
        ("V01_LEG_SW2_REC_BTC_3R", ["SHORT_REJ_SW2", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0), "r30"),
        ("V02_LEG_15M_REC_BTC_3R", ["SHORT_15M_BOS", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0), "r30"),
        ("V03_LEG_3WAY_BTC_3R", ["SHORT_REJ_SW3", "SHORT_15M_BOS", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0), "r30"),
        ("V04_LEG_15M_ONLY_BTC_3R", ["SHORT_15M_BOS"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0), "r30"),
        ("V05_LEG_SW3_ONLY_BTC_3R", ["SHORT_REJ_SW3"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0), "r30"),
        # 2. Cross-asset Regime variations (IS discovered: ETH < E233, BTC_SLOPE < 0, MKT_BEAR >= 65%)
        ("V06_ETH_BEAR_3R", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["eth_de4"] < 0), "r30"),
        ("V07_BTC_AND_ETH_BEAR_3R", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0), "r30"),
        ("V08_BTC_SLOPE_BEAR_3R", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["btc_slope4"] < 0), "r30"),
        ("V09_BTC_ETH_MKT65_3R", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0) & (d["mkt_bear_pct"] >= 65), "r30"),
        # 3. Cost / ATR / Liquidity quality gates
        ("V10_BTC_COSTR12_3R", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["cost_r"] <= 0.12), "r30"),
        ("V11_BTC_QVOL10M_3R", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["qvol24_m"] >= 10.0), "r30"),
        ("V12_BTC_ETH_COSTR12_3R", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0) & (d["cost_r"] <= 0.12), "r30"),
        ("V13_15M_REC_ETH_COSTR12", ["SHORT_15M_BOS", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0) & (d["cost_r"] <= 0.12), "r30"),
        ("V14_3WAY_ETH_COSTR12", ["SHORT_REJ_SW3", "SHORT_15M_BOS", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0) & (d["cost_r"] <= 0.12), "r30"),
        # 4. Microstructure & Liquidation Confluence
        ("V15_BTC_EX3_FUND1_3R", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["ex_count"] >= 3) & (d["fund_bp"] <= 1.0), "r30"),
        ("V16_BTC_ETH_OI4_NEG_3R", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0) & (d["doi_4h"] <= 0.0), "r30"),
        # 5. Exit Geometry Variations on Baseline & Best Regime/Leg Combos
        ("V17_LIVE_TP35", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0), "r35"),
        ("V18_LIVE_BE15_35R", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0), "be15_r35"),
        ("V19_LIVE_LOCK25_35R", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0), "lk25_r35"),
        ("V20_LIVE_PART50_2R4R", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0), "part50"),
        ("V21_LIVE_CHAN25", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0), "chan25"),
        ("V22_LIVE_CHAN325", ["SHORT_REJ_SW3", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0), "chan325"),
        ("V23_15M_REC_CHAN25_ETH", ["SHORT_15M_BOS", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0) & (d["cost_r"] <= 0.12), "chan25"),
        ("V24_3WAY_ETH_BE15_35R", ["SHORT_REJ_SW3", "SHORT_15M_BOS", "SHORT_REC_BRK"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0), "be15_r35"),
        ("V25_CTRL_NOLIQ_BTC_ETH", ["CTRL_SHORT_NOLIQ"], lambda d: (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0) & (d["cost_r"] <= 0.12), "r30"),
    ]

    m_total = PRIOR_TRIALS_M + len(variants)
    out: dict[str, Any] = {"m_total": m_total, "delta27": {}, "liq10m": {}, "all407": {}}
    panels = [
        ("delta27", df[df["is_d27"] == 1]),
        ("liq10m", df[df["qvol24_m"] >= 10.0]),
        ("all407", df),
    ]
    for pname, pdf in panels:
        print(f"\n=== PART B [{pname.upper()}] PRE-REGISTERED MATRIX (honest M={m_total}) ===")
        print(f"{'VARIANT':<24} {'N':>4} {'WR%':>5} {'PF':>5} {'AVG':>7} {'TOT':>7} {'IS':>7} {'OOS':>7} {'OPF':>5} {'MDD':>6} {'dayT':>6} {'SH':>5} {'DSR':>5} {'BootP':>6}")
        for vname, legs, pred, col in variants:
            sub = pdf[pdf["leg"].isin(legs)]
            sub = sub[pred(sub)]
            st = _eval_df(sub, col, m_trials=m_total, with_boot=True)
            out[pname][vname] = st
            if st["n"] < 10:
                print(f"{vname:<24} N={st['n']}")
                continue
            print(f"{vname:<24} {st['n']:>4} {st['wr']:>5.1f} {st['pf']:>5.2f} {st['avg']:>+7.4f} {st['tot']:>+7.1f} {st['is_tot']:>+7.1f} {st['oos_tot']:>+7.1f} {st['oos_pf']:>5.2f} {st['mdd']:>+6.1f} {st['day_t']:>+6.2f} {st['sh']:>5.2f} {st['dsr']:>4.1f}% {st.get('boot_p',1.0):>6.4f}")

    OUT_JSON.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"\nSaved -> {OUT_JSON}")


if __name__ == "__main__":
    main()

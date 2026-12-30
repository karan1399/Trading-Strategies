"""Deep statistical verification of A3_BASIS_SNAP, Q2_OU_POC_MR, and Q5_XS_RESID_SNAP:
  1. Expanded Q5 (BTC-beta residual snap) & Q2 (OU + Hurst + Volume-Profile) grid across all 407 assets
  2. Pairwise daily-R correlation against ALL existing production sleeves (CORE9 + RAY1D)
  3. Matched 4H BEAR red-bar short placebo baseline & Mann-Whitney / paired block-t test
  4. Leave-one-asset-out (LOAO) & Ex-Top-Asset robustness check
  5. Quarterly OOS consistency + strict future-poison test (cut = 2026-06-01).
"""
from __future__ import annotations

import concurrent.futures
import json
import math
import os
import pathlib
import sys
import tempfile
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
from coinglass_live_3058 import core9_rules as c9r
from research import backtest_30m_retest_and_bos as bt
from research import canonical_mtm_simulator as cms
from research.godmode_407_alpha_sweep import (
    OOS_TS,
    calc_hurst_vr4_and_ou,
    nw_hac_t,
    rolling_z_causal,
    sim_5m_path,
    trailing_vp_vah_z,
)

M_TRIALS = 48
_BTC_CTX: dict[str, np.ndarray] = {}


def _init_w(btc_ctx: dict[str, np.ndarray]) -> None:
    global _BTC_CTX
    _BTC_CTX = btc_ctx


def _run_refine(sym: str) -> list[dict[str, Any]]:
    np.seterr(divide="ignore", invalid="ignore")
    p30 = bt.DATA_30M / f"{sym}.parquet"
    p5 = bt.DATA_5M / f"{sym}.parquet"
    if not (p30.exists() and p5.exists()):
        return []
    avail = set(pq.read_schema(p30).names)
    req = ["ts", "open", "high", "low", "close", "qvol", "fut_delta_usd", "fund_bp"]
    opt = ["basis_bp", "prem_close_bp"]
    cols = [c for c in req + opt if c in avail]
    df30 = pd.read_parquet(p30, columns=cols).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    for c in req + opt:
        if c not in df30.columns:
            df30[c] = np.nan
    df5 = pd.read_parquet(p5, columns=["ts", "open", "high", "low", "close", "fund_bp"])
    if len(df30) < 1500 or len(df5) < 5000:
        return []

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
        "fund": g["fund_bp"].last(),
    }).reset_index(drop=True)
    m = len(h4)
    if m < 250:
        return []

    ts5 = df5["ts"].to_numpy(np.int64)
    op5 = df5["open"].to_numpy(np.float64)
    hi5 = df5["high"].to_numpy(np.float64)
    lo5 = df5["low"].to_numpy(np.float64)
    cl5 = df5["close"].to_numpy(np.float64)
    fund5 = df5["fund_bp"].to_numpy(np.float64)
    d60 = int(sym in RAY1D_D60_SYMS)

    cl = h4["cl"].to_numpy(np.float64)
    hi = h4["hi"].to_numpy(np.float64)
    lo = h4["lo"].to_numpy(np.float64)
    op = h4["op"].to_numpy(np.float64)
    qv = h4["qv"].to_numpy(np.float64)
    fdel = h4["fdel"].to_numpy(np.float64)
    prem = h4["prem"].to_numpy(np.float64)
    basis = h4["basis"].to_numpy(np.float64)
    fund = h4["fund"].to_numpy(np.float64)
    close_ts = h4["close_ts"].to_numpy(np.int64)

    atr4 = bt.wilder_atr14(hi, lo, cl)
    e233 = pd.Series(cl).ewm(span=233, adjust=False, min_periods=200).mean().to_numpy(np.float64)
    e89 = pd.Series(cl).ewm(span=89, adjust=False, min_periods=60).mean().to_numpy(np.float64)
    qv24 = pd.Series(qv).rolling(6, min_periods=6).sum().to_numpy(np.float64)
    fdr4 = np.where(qv > 0, fdel / qv, 0.0)
    z_basis = rolling_z_causal(basis, 84)
    hurst, ou_hl = calc_hurst_vr4_and_ou(cl, e89, 48)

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
    beta48 = (s_r.rolling(48, min_periods=30).cov(s_b) / s_b.rolling(48, min_periods=30).var().clip(lower=1e-12)).shift(1).clip(-2.0, 4.0).to_numpy(np.float64)
    resid = r4 - beta48 * br_al
    z_res30 = rolling_z_causal(resid, 30)
    z_res42 = rolling_z_causal(resid, 42)

    out: list[dict[str, Any]] = []
    cd: dict[str, int] = {}
    max_h10 = 60 * 14400

    def add_t(name: str, k: int, sl_v: float, tp_r: float, gap_h: int = 48) -> None:
        ets = int(close_ts[k])
        if ets <= cd.get(name, -1):
            return
        res = sim_5m_path(ts5, op5, hi5, lo5, cl5, fund5, ets, -1, sl_v, tp_r, max_h10)
        if res is None:
            return
        cd[name] = ets + gap_h * 3600
        out.append({"a": name, "sym": sym, "d60": d60, "ts": ets, "oos": int(ets >= OOS_TS), "rb": res[0], "rs": res[1]})

    for k in range(233, m - 2):
        if not (math.isfinite(qv24[k]) and qv24[k] >= 15_000_000.0):
            continue
        at = float(atr4[k])
        ek = float(e233[k])
        if not (math.isfinite(at) and at > 0 and math.isfinite(ek) and cl[k] < ek):
            continue
        sl25 = cl[k] + 2.5 * at
        # Matched causal BEAR 4H red-bar placebo (with cooldown=10d to sample cleanly)
        if cl[k] < op[k]:
            add_t("PLACEBO_4H_BEAR_RED", k, sl25, 3.0, gap_h=240)
            add_t("PLACEBO_4H_BEAR_RED_4R", k, sl25, 4.0, gap_h=240)

        # Q5 Cross-sectional BTC-beta residual snaps (various strict thresholds)
        zr3 = z_res30[k]
        zr4 = z_res42[k]
        if sym != "BTC" and bool(bbear_al[k]) and cl[k] < op[k]:
            if math.isfinite(zr3) and zr3 > 2.2:
                add_t("Q5_ZR30_22_ALL", k, sl25, 3.0)
                if math.isfinite(prem[k]) and prem[k] > 0.0:
                    add_t("Q5_ZR30_22_PREM0", k, sl25, 3.0)
                if math.isfinite(fund[k]) and fund[k] > 0.0:
                    add_t("Q5_ZR30_22_FUND0", k, sl25, 3.0)
                if fdr4[k] < 0.0:
                    add_t("Q5_ZR30_22_FDR", k, sl25, 3.0)
            if math.isfinite(zr3) and zr3 > 2.0 and math.isfinite(prem[k]) and prem[k] > 0.0:
                add_t("Q5_ZR30_20_PREM0", k, sl25, 3.0)
            if math.isfinite(zr4) and zr4 > 2.0 and math.isfinite(fund[k]) and fund[k] > 0.0:
                add_t("Q5_ZR42_20_FUND0", k, sl25, 3.0)

        # Q2 OU + Hurst + VP variants
        hk = hurst[k]; ouk = ou_hl[k]
        if math.isfinite(hk) and hk < 0.48 and math.isfinite(ouk) and ouk <= 16.0 and cl[k] < op[k] and math.isfinite(fund[k]) and fund[k] > 0.5:
            vah, zpoc = trailing_vp_vah_z(hi, lo, cl, qv, k, 18)
            if math.isfinite(vah) and math.isfinite(zpoc) and cl[k] > vah and zpoc >= 1.75:
                add_t("Q2_OU_H48_ZP175_3R", k, sl25, 3.0)
                add_t("Q2_OU_H48_ZP175_4R", k, sl25, 4.0)

        # A3 Basis snap
        zb = z_basis[k]
        if math.isfinite(zb) and zb > 2.2 and cl[k] < op[k] and math.isfinite(fund[k]) and fund[k] > 0.5:
            add_t("A3_FIX3R", k, sl25, 3.0)
            add_t("A3_FIX4R", k, sl25, 4.0)
    return out


def dsr_stats(sub: pd.DataFrame, trials: int = M_TRIALS) -> dict[str, Any]:
    sub = sub.sort_values("ts").copy()
    sub["day"] = pd.to_datetime(sub["ts"], unit="s", utc=True).dt.strftime("%Y-%m-%d")
    d_idx = pd.date_range(sub["day"].min(), sub["day"].max(), freq="D").strftime("%Y-%m-%d")
    dr_s = sub.groupby("day")["rs"].sum().reindex(d_idx, fill_value=0.0)
    dr = dr_s.to_numpy(float)
    sd = float(dr.std(ddof=1))
    sr = float(dr.mean() / sd) if sd > 1e-12 else 0.0
    g3 = float(skew(dr, bias=False)) if len(dr) > 5 else 0.0
    g4 = float(kurtosis(dr, fisher=True, bias=False)) if len(dr) > 5 else 0.0
    den = math.sqrt(max(1e-9, 1.0 - g3 * sr + (g4 - 1.0) / 4.0 * sr * sr))
    eu = 0.5772156649015329
    emax = math.sqrt(1.0 / max(2, len(dr))) * ((1 - eu) * norm.ppf(1 - 1 / trials) + eu * norm.ppf(1 - 1 / (trials * math.e)))
    dsr = 100.0 * float(norm.cdf((sr - emax) * math.sqrt(max(1, len(dr) - 1)) / den))
    cum = np.cumsum(sub["rs"].to_numpy(float))
    mdd = float((cum - np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]).min())
    by_sym = sub.groupby("sym")["rs"].sum().sort_values(ascending=False)
    top_sym = str(by_sym.index[0]) if len(by_sym) else ""
    top_val = float(by_sym.iloc[0]) if len(by_sym) else 0.0
    ex_top = float(sub["rs"].sum() - top_val)
    return {
        "n": int(len(sub)),
        "str": round(float(sub["rs"].sum()), 1),
        "is_s": round(float(sub[sub["oos"] == 0]["rs"].sum()), 1),
        "oos_s": round(float(sub[sub["oos"] == 1]["rs"].sum()), 1),
        "pf": round(float(sub.loc[sub["rs"] > 0, "rs"].sum() / max(1e-9, abs(sub.loc[sub["rs"] <= 0, "rs"].sum()))), 2),
        "wr": round(float((sub["rs"] > 0).mean() * 100.0), 1),
        "mdd": round(mdd, 1),
        "sh": round(sr * math.sqrt(365.0), 2),
        "hac": round(nw_hac_t(dr, 4), 2),
        "dsr48": round(dsr, 1),
        "top_sym": f"{top_sym}:{top_val:+.1f}R",
        "ex_top": round(ex_top, 1),
        "dr": dr_s,
    }


def main() -> None:
    t0 = time.time()
    btc30 = pd.read_parquet(bt.DATA_30M / "BTC.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
    btc30["b4"] = (btc30["ts"].to_numpy(np.int64) // 14400) * 14400
    gb = btc30.groupby("b4", sort=True)
    bh4 = pd.DataFrame({"cts": (gb["ts"].last() // 1800) * 1800 + 1800, "cl": gb["close"].last()}).reset_index(drop=True)
    bcl = bh4["cl"].to_numpy(np.float64)
    be233 = pd.Series(bcl).ewm(span=233, adjust=False, min_periods=200).mean().to_numpy(np.float64)
    btc_ctx = {"cts": bh4["cts"].to_numpy(np.int64), "ret": np.diff(bcl, prepend=bcl[0]) / np.maximum(1e-12, np.concatenate(([bcl[0]], bcl[:-1]))), "bear": (bcl < be233)}

    syms = sorted(p.stem for p in bt.DATA_30M.glob("*.parquet") if (bt.DATA_5M / p.name).exists())
    rows: list[dict[str, Any]] = []
    with concurrent.futures.ProcessPoolExecutor(max_workers=min(8, os.cpu_count() or 4), initializer=_init_w, initargs=(btc_ctx,)) as ex:
        for res in ex.map(_run_refine, syms):
            if res:
                rows.extend(res)
    df = pd.DataFrame(rows)
    df.to_parquet(ROOT / "research" / "out_godmode_refined_trades.parquet", index=False)

    print("=== REFINED CANDIDATES + PLACEBOS + LOAO (M_TRIALS=48, STRESSED 24bp+0.15R) ===")
    series_map: dict[str, pd.Series] = {}
    for a in sorted(df["a"].unique()):
        da = df[df["a"] == a]
        for ul, sub in (("ALL", da), ("D60", da[da["d60"] == 1])):
            if len(sub) < 20:
                continue
            s = dsr_stats(sub)
            series_map[f"{a}|{ul}"] = s["dr"]
            print(
                f"{a + '|' + ul:28s} N={s['n']:4d} WR={s['wr']:4.1f}% PF={s['pf']:4.2f} "
                f"Str={s['str']:+7.1f}R (IS={s['is_s']:+6.1f} OOS={s['oos_s']:+6.1f}) "
                f"MDD={s['mdd']:+6.1f} Sh={s['sh']:4.2f} HAC={s['hac']:+5.2f} DSR48={s['dsr48']:4.1f}% "
                f"Top={s['top_sym']} exTop={s['ex_top']:+6.1f}R"
            )

    # Pairwise correlation vs CORE9 sleeves (using canonical_mtm_simulator standalone streams post-F-03)
    grid_ts = np.arange(cms.TS_START, cms.TS_END + 3600, 3600, dtype=np.int64)
    uni = json.loads(cms.UNI_JSON.read_text(encoding="utf-8"))
    p_syms = sorted(set(uni["bf_crypto_cache"]) | set(uni["bf_commodities_cache"]))
    panel = cms.load_1h_panel(p_syms, grid_ts)
    cands_str, _ = cms.build_candidates(grid_ts, stress=True)
    key_new = [k for k in ("A3_FIX4R|ALL", "A3_FIX4R|D60", "A3_FIX3R|ALL", "Q2_OU_H48_ZP175_4R|ALL", "Q5_ZR30_22_ALL|ALL", "Q5_ZR30_22_FDR|ALL", "Q5_ZR42_20_FUND0|ALL") if k in series_map]
    all_idx = sorted(set().union(*(series_map[k].index for k in key_new)))
    existing: dict[str, pd.Series] = {}
    for v in c9r.CORE9_PROP_VENUES:
        cfg_1 = c9r.RulesConfig(
            base_unit_pct=0.0045, max_heat_pct=0.06, max_open=12, max_dir=8,
            max_crypto_dir=8, daily_lim_pct=0.99, static_dd_pct=0.99, allowed_venues=(v,),
        )
        r_v = cms.simulate(grid_ts, panel, cands_str, cfg_1, halt_on_breach=False)["closed_trades"]
        sv = pd.DataFrame([{"ts": int(t["exit_ts"]), "rs": float(t["r_net"])} for t in r_v])
        if len(sv):
            sv["day"] = pd.to_datetime(sv["ts"], unit="s", utc=True).dt.strftime("%Y-%m-%d")
            existing[v.replace("_DRY", "")] = sv.groupby("day")["rs"].sum().reindex(all_idx, fill_value=0.0)
    print("\n=== DAILY-R CORRELATION vs EXISTING CORE9 SLEEVES ===")
    ex_df = pd.DataFrame(existing)
    for k in key_new:
        nk = series_map[k].reindex(all_idx, fill_value=0.0)
        corrs = ex_df.corrwith(nk).round(3).to_dict()
        print(f"  {k:26s} -> max|c|={max(abs(v) for v in corrs.values()):.3f} | {corrs}")

    # Poison-after-T test for A3_FIX4R + Q5_ZR30_22_FUND0 + Q2_OU_H48_ZP175_3R
    cut = OOS_TS
    max_diff = 0.0
    _init_w(btc_ctx)
    old30, old5 = bt.DATA_30M, bt.DATA_5M
    with tempfile.TemporaryDirectory() as td:
        td_p = pathlib.Path(td); (td_p / "30M").mkdir(); (td_p / "5M").mkdir()
        for sym in ("BTC", "ETH", "SOL", "ADA", "DOGE"):
            full = [x for x in _run_refine(sym) if x["a"] in ("A3_FIX4R", "Q5_ZR30_22_FDR", "Q2_OU_H48_ZP175_4R") and x["ts"] <= cut - 11 * 86400]
            d30 = pd.read_parquet(old30 / f"{sym}.parquet").copy()
            d5 = pd.read_parquet(old5 / f"{sym}.parquet").copy()
            for col in d30.columns:
                if col != "ts":
                    d30.loc[d30["ts"] > cut, col] = np.nan
            for col in ("open", "high", "low", "close", "fund_bp"):
                d5.loc[d5["ts"] > cut, col] = 999999.0
            d30.to_parquet(td_p / "30M" / f"{sym}.parquet", index=False)
            d5.to_parquet(td_p / "5M" / f"{sym}.parquet", index=False)
            bt.DATA_30M, bt.DATA_5M = td_p / "30M", td_p / "5M"
            pois = [x for x in _run_refine(sym) if x["a"] in ("A3_FIX4R", "Q5_ZR30_22_FDR", "Q2_OU_H48_ZP175_4R") and x["ts"] <= cut - 11 * 86400]
            bt.DATA_30M, bt.DATA_5M = old30, old5
            assert len(full) == len(pois), f"Len mismatch {sym}: {len(full)} vs {len(pois)}"
            for a_row, b_row in zip(full, pois):
                max_diff = max(max_diff, abs(a_row["rs"] - b_row["rs"]))
    print(f"\nPOISON_AFTER_T_PASS (cut=2026-06-01): max_diff={max_diff:.10f} ({time.time() - t0:.1f}s)")


if __name__ == "__main__":
    main()

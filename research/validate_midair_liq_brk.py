"""Strict IS->OOS validation of 04:30-style Mid-Air Long-Liq Breakdown (< spike_lo in 4H BEAR).

Tests whether open runway above unbreached 1D Support (`room_pct >= 1.5%`) combined with
:3058 causal microstructure/regime features (`VWAP Z`, `OI 4H%`, `4H EMA233`, `BTC BEAR`,
`basis_bp`, `vol_rel`, `bearish close/wick`) achieves a deployable statistical edge across
both Delta-27 and full 407-asset universes (`12bp` base, `24bp` stress, DSR, and overlap vs RAY1D).
"""
from __future__ import annotations

import concurrent.futures
import json
import math
import pathlib
import sys
import time
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from scipy import stats

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import analyze_ray1d_anatomy as an
import backtest_30m_retest_and_bos as bt
import test_ray1d_upgrades as tr

OUT_JSON = pathlib.Path(__file__).resolve().parent / "out_midair_validation.json"
COLS = [
    "ts", "open", "high", "low", "close", "qvol",
    "fut_delta_usd", "basis_bp", "oi_usd", "fund_bp",
    "short_liq_usd", "long_liq_usd",
]


def _run_sym(sym: str) -> list[dict[str, Any]]:
    p30, p5 = bt.DATA_30M / f"{sym}.parquet", bt.DATA_5M / f"{sym}.parquet"
    if not (p30.exists() and p5.exists()):
        return []
    avail = set(pq.read_schema(p30).names)
    df30 = pd.read_parquet(p30, columns=[c for c in COLS if c in avail])
    df5 = pd.read_parquet(p5, columns=["ts", "open", "high", "low", "close", "fund_bp"])
    ts = df30["ts"].values.astype(np.int64)
    n = len(ts)
    if n < bt.WIN_30M + 500:
        return []

    def _col(k: str, dflt: float = 0.0) -> np.ndarray:
        return np.nan_to_num(df30[k].values.astype(np.float64), nan=dflt) if k in df30.columns else np.full(n, dflt)

    op, hi, lo, cl = df30["open"].values, df30["high"].values, df30["low"].values, df30["close"].values
    qv = _col("qvol")
    vol = np.where(cl > 0, qv / np.maximum(cl, 1e-12), 0.0)
    oi = _col("oi_usd")
    fb = _col("fund_bp")
    basis = _col("basis_bp", np.nan)
    llq = _col("long_liq_usd")
    slq = _col("short_liq_usd")

    qv_cs = np.concatenate(([0.0], np.cumsum(qv)))
    qvol24 = np.zeros(n); qvol24[48:] = qv_cs[48:-1] - qv_cs[:-49]
    atr = bt.wilder_atr14(hi, lo, cl)
    ema4h = bt.causal_4h_ema233(ts, cl)
    ds = bt.build_daily_state_map(ts, hi, lo, cl, llq, slq)
    if not ds:
        return []

    # Causal daily UTC VWAP Z
    vz_arr = np.full(n, np.nan)
    cur_d = -1; sv = spv = sp2v = 0.0
    for i in range(n):
        dk = int((ts[i] // 86400) * 86400)
        if dk != cur_d:
            cur_d = dk; sv = spv = sp2v = 0.0
        tp = (hi[i] + lo[i] + cl[i]) / 3.0
        vi = max(float(vol[i]), 0.0)
        sv += vi; spv += tp * vi; sp2v += tp * tp * vi
        if sv > 0:
            vw = spv / sv
            vsd = math.sqrt(max(0.0, sp2v / sv - vw * vw))
            if vsd > 1e-9:
                vz_arr[i] = (cl[i] - vw) / vsd

    ts5, op5, hi5, lo5, cl5 = df5["ts"].values.astype(np.int64), df5["open"].values, df5["high"].values, df5["low"].values, df5["close"].values
    fund5 = df5["fund_bp"].values if "fund_bp" in df5.columns else np.zeros(len(ts5))
    max_hold = bt.MAX_HOLD_30M * 1800

    zl_c: dict[int, float] = {}
    watches: list[dict[str, Any]] = []
    cd_ts = -1
    out: list[dict[str, Any]] = []

    for i in range(bt.WIN_30M + 2, n - 2):
        if qvol24[i] < bt.MIN_QVOL24:
            continue
        st = ds.get(int((ts[i] // 86400) * 86400))
        if not st:
            continue
        _, sup_rays, _ = st
        oi_px, hi_i, lo_i, ci = float(op[i]), float(hi[i]), float(lo[i]), float(cl[i])
        e4 = ema4h[i]
        is_bear = math.isfinite(e4) and ci < e4
        atr_i = float(atr[i]) if math.isfinite(atr[i]) and atr[i] > 0 else max(hi_i - lo_i, 1e-12)

        nw = []
        for w in watches:
            if i > w["exp"]:
                continue
            if ci > w["hi"]:
                continue
            if ci < w["lo"]:
                ets = int(ts[i + 1])
                if is_bear and ets > cd_ts:
                    # Also check remaining room from ENTRY to nearest 1D Sup at trigger time!
                    sups_b = [float(r["lvl"]) for r in sup_rays if float(r["lvl"]) <= ci]
                    room_entry = ((ci - max(sups_b)) / ci * 100.0) if sups_b else 99.0
                    if room_entry >= 1.0:
                        rep = an._replay_extended(ts5, op5, hi5, lo5, cl5, fund5, ets, w["hi"] + bt.SL_PAD_ATR * w["atr0"], max_hold)
                        if rep:
                            cd_ts = ets + 4 * 3600
                            bj = int(np.searchsorted(an.BTC_TS, ts[i], side="right")) - 1
                            btc_de4 = float(an.BTC_DE4[bj]) if 0 <= bj < len(an.BTC_DE4) and math.isfinite(an.BTC_DE4[bj]) else 0.0
                            oi_p8 = oi[max(0, w["sw_i"] - 8)]
                            doi_4h = ((oi[w["sw_i"]] / oi_p8 - 1.0) * 100.0) if oi_p8 > 0 else 0.0
                            de4 = (ci / e4 - 1.0) * 100.0
                            out.append({
                                "sym": sym, "ts": ets, "oos": int(ets >= bt.SPLIT_TS),
                                "z": w["z"], "room_entry": round(room_entry, 2),
                                "btc_de4": round(btc_de4, 3), "de4": round(de4, 3),
                                "vz": round(float(vz_arr[i]), 3) if math.isfinite(vz_arr[i]) else np.nan,
                                "doi_4h": round(doi_4h, 3), "fund_bp": round(float(fb[i]), 3),
                                "basis_bp": round(float(basis[i]), 3) if math.isfinite(basis[i]) else np.nan,
                                "atr_pct": round(float(atr_i / ci * 100.0), 3),
                                "vol_rel": round(float(qv[w["sw_i"]] / max(qvol24[w["sw_i"]] / 48.0, 1.0)), 3),
                                "sw_red": w["red"], "sw_upw": w["upw"], "age": i - w["sw_i"],
                                **rep,
                            })
                continue
            nw.append(w)
        watches = nw

        if is_bear and not watches:
            zl = zl_c.get(i)
            if zl is None:
                zl = bt.posmed_z_at(llq, i, bt.WIN_30M, bt.MIN_HIST_30M); zl_c[i] = zl
            if zl > 1.75:
                touch_sup = any(lo_i <= float(r["lvl"]) * 1.005 for r in sup_rays)
                sups_b = [float(r["lvl"]) for r in sup_rays if float(r["lvl"]) <= lo_i]
                room = ((lo_i - max(sups_b)) / lo_i * 100.0) if sups_b else 99.0
                if (not touch_sup) and room >= 1.5:
                    rng = max(hi_i - lo_i, 1e-12)
                    watches.append({
                        "sw_i": i, "lo": lo_i, "hi": hi_i, "atr0": atr_i, "exp": i + 12,
                        "z": round(zl, 2), "red": int(ci <= oi_px), "upw": round((hi_i - max(oi_px, ci)) / rng, 3),
                    })
    return out


def _summ(sub: list[dict[str, Any]], col: str, m_trials: int = 8) -> dict[str, Any]:
    if not sub:
        return {"n": 0}
    ordered = sorted(sub, key=lambda r: (r["ts"], r["sym"]))
    v = np.array([r[col] for r in ordered], dtype=np.float64)
    iv = np.array([r[col] for r in ordered if r["oos"] == 0], dtype=np.float64)
    ov = np.array([r[col] for r in ordered if r["oos"] == 1], dtype=np.float64)
    wr = float((v > 0).mean() * 100.0)
    pf = float(v[v > 0].sum() / max(1e-9, -v[v < 0].sum()))
    eq = np.cumsum(v); eq0 = np.insert(eq, 0, 0.0)
    mdd = float(np.min(eq0 - np.maximum.accumulate(eq0)))
    df = pd.DataFrame({"ts": [r["ts"] for r in ordered], "r": v})
    df["day"] = pd.to_datetime(df["ts"], unit="s", utc=True).dt.strftime("%Y-%m-%d")
    full_days = pd.date_range(df["day"].min(), df["day"].max(), freq="D").strftime("%Y-%m-%d")
    d_ret = df.groupby("day")["r"].sum().reindex(full_days, fill_value=0.0).values
    d_mean = df.groupby("day")["r"].mean().values
    dt = float(d_mean.mean() / (d_mean.std(ddof=1) / math.sqrt(len(d_mean)))) if len(d_mean) > 5 and d_mean.std(ddof=1) > 0 else 0.0
    sh = float(d_ret.mean() / d_ret.std(ddof=1) * math.sqrt(365)) if len(d_ret) > 10 and d_ret.std(ddof=1) > 0 else 0.0
    dsr = tr._calc_dsr(d_ret, m_trials)
    return {
        "n": int(len(v)), "wr": round(wr, 1), "pf": round(pf, 2),
        "avg": round(float(v.mean()), 4), "tot": round(float(v.sum()), 1),
        "is_tot": round(float(iv.sum()), 1), "oos_tot": round(float(ov.sum()), 1),
        "mdd": round(mdd, 1), "day_t": round(dt, 2), "sh": round(sh, 2), "dsr": dsr,
    }


def main():
    t0 = time.time()
    syms = sorted(p.stem for p in bt.DATA_30M.glob("*.parquet") if (bt.DATA_5M / p.name).exists())
    rows: list[dict[str, Any]] = []
    with concurrent.futures.ProcessPoolExecutor(max_workers=6) as ex:
        for res in ex.map(_run_sym, syms):
            if res:
                rows.extend(res)
    df = pd.DataFrame(rows)
    d27 = df[df["sym"].isin(tr.DELTA_27)]
    is27 = d27[d27["oos"] == 0]
    print(f"Loaded {len(df)} total rows ({len(d27)} on Delta-27, IS27={len(is27)}) in {time.time()-t0:.1f}s")

    print("\n=== 1. DELTA-27 IS FEATURE CORRELATIONS vs r20 (strictly fitted on IS!) ===")
    for f in ("btc_de4", "de4", "vz", "doi_4h", "fund_bp", "basis_bp", "atr_pct", "vol_rel", "z", "sw_upw", "sw_red", "age", "room_entry", "cost_r"):
        s = is27[[f, "r20"]].dropna()
        if len(s) < 30: continue
        rho, p = stats.spearmanr(s[f], s["r20"])
        med = float(s[f].median())
        lo_m = s.loc[s[f] <= med, "r20"].mean(); hi_m = s.loc[s[f] > med, "r20"].mean()
        print(f"  {f:<11} IS_rho={rho:>+7.4f} (p={p:.4f}) | med={med:>7.3f} | <=med={lo_m:>+7.4f} vs >med={hi_m:>+7.4f}")

    tests = [
        ("M0_BASE_2R", lambda r: True, "r20"),
        ("M0_BASE_3R", lambda r: True, "r30"),
        ("M1_BTC_BEAR_2R", lambda r: r["btc_de4"] < 0, "r20"),
        ("M2_VZ_BAND_2R", lambda r: r["btc_de4"] < 0 and math.isfinite(r["vz"]) and -2.0 <= r["vz"] <= 0.0, "r20"),
        ("M3_VZ_SHALLOW_2R", lambda r: r["btc_de4"] < 0 and math.isfinite(r["vz"]) and -1.5 <= r["vz"] <= 0.0, "r20"),
        ("M4_OI_NEG_2R", lambda r: r["btc_de4"] < 0 and r["doi_4h"] <= 0.0, "r20"),
        ("M5_ATR10_2R", lambda r: r["btc_de4"] < 0 and r["atr_pct"] >= 1.0, "r20"),
        ("M6_FUND_NEG_2R", lambda r: r["btc_de4"] < 0 and r["fund_bp"] <= 0.0, "r20"),
        ("M7_RED_SPK_2R", lambda r: r["btc_de4"] < 0 and r["sw_red"] == 1, "r20"),
        ("M8_ATR10_3R", lambda r: r["btc_de4"] < 0 and r["atr_pct"] >= 1.0, "r30"),
        ("M9_BTC_VZ15_ATR10_2R", lambda r: r["btc_de4"] < 0 and math.isfinite(r["vz"]) and -1.5 <= r["vz"] <= 0.0 and r["atr_pct"] >= 1.0, "r20"),
        ("M9_BTC_VZ15_ATR10_3R", lambda r: r["btc_de4"] < 0 and math.isfinite(r["vz"]) and -1.5 <= r["vz"] <= 0.0 and r["atr_pct"] >= 1.0, "r30"),
        ("M10_BTC_VZ15_ATR10_S24_2R", lambda r: r["btc_de4"] < 0 and math.isfinite(r["vz"]) and -1.5 <= r["vz"] <= 0.0 and r["atr_pct"] >= 1.0, "r20_s"),
    ]
    d27_list = d27.to_dict(orient="records")
    all_list = df.to_dict(orient="records")
    out = {"delta27": {}, "all407": {}}
    for pname, rlist in (("delta27", d27_list), ("all407", all_list)):
        print(f"\n=== 2. {pname.upper()} PRE-REGISTERED MID-AIR GRID (m={len(tests)}) ===")
        print(f"{'VARIANT':<19} {'N':>5} {'WR%':>5} {'PF':>5} {'AVG':>8} {'TOT':>7} {'IS':>7} {'OOS':>7} {'MDD':>7} {'dayT':>6} {'SH':>5} {'DSR':>5}")
        for tname, pred, col in tests:
            s = _summ([x for x in rlist if pred(x)], col, m_trials=len(tests))
            out[pname][tname] = s
            print(f"{tname:<19} {s['n']:>5} {s['wr']:>5.1f} {s['pf']:>5.2f} {s['avg']:>+8.4f} {s['tot']:>+7.1f} {s['is_tot']:>+7.1f} {s['oos_tot']:>+7.1f} {s['mdd']:>+7.1f} {s['day_t']:>+6.2f} {s['sh']:>5.2f} {s['dsr']:>4.1f}%")

    OUT_JSON.write_text(json.dumps(out, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()

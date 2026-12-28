"""Statistical Anatomy & Microstructure Feature Discovery on 1D-Ray 2-Leg Basket (407 assets).

Computes exact entry-time features (zero lookahead) for every `REJ_30M_SW3 | S|BEAR` and
`REC_30M_BRK | S|BEAR` trade across 407 assets, merges causal BTC 4H EMA233 distance, and
analyzes IS (< 2026-06-01) Spearman/t-stat correlations, quintiles, exit/BE curves, and MFE/MAE.
"""
from __future__ import annotations

import concurrent.futures
import json
import math
import os
import pathlib
import sys
import time
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from scipy import stats

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import backtest_30m_retest_and_bos as bt

OUT_JSON = pathlib.Path(__file__).resolve().parent / "out_ray1d_anatomy.json"
COLS_30 = [
    "ts", "open", "high", "low", "close", "qvol",
    "fut_delta_usd", "spot_delta_usd", "prem_close_bp", "basis_bp",
    "oi_usd", "top_ls", "global_ls", "taker_ls", "fund_bp",
    "short_liq_usd", "long_liq_usd",
]


def _load_btc_map() -> tuple[np.ndarray, np.ndarray]:
    df = pd.read_parquet(bt.DATA_30M / "BTC.parquet", columns=["ts", "close"])
    ts = df["ts"].values.astype(np.int64)
    cl = df["close"].values.astype(np.float64)
    e4 = bt.causal_4h_ema233(ts, cl)
    de4 = np.where(np.isfinite(e4) & (e4 > 0), (cl / e4 - 1.0) * 100.0, np.nan)
    return ts, de4


BTC_TS, BTC_DE4 = _load_btc_map()


def _replay_extended(
    ts5, op5, hi5, lo5, cl5, fund5, entry_ts: int, sl_px: float, max_hold_sec: int
) -> dict[str, float] | None:
    """Short-only causal 5m replay returning R across 2.0R, 2.5R, 3.0R, 3.5R, BE@1.5R, MFE/MAE."""
    j0 = int(np.searchsorted(ts5, entry_ts, side="left"))
    n5 = len(ts5)
    if j0 >= n5 - 1 or abs(int(ts5[j0]) - entry_ts) > 600:
        return None
    ent = float(op5[j0])
    risk = sl_px - ent
    if risk <= 1e-12 or risk / max(ent, 1e-12) > 0.15:
        return None

    cost_r = 0.0012 / (risk / ent)  # canonical 12bp base + 12bp stress separately
    stress_cost_r = 0.0024 / (risk / ent)

    # Track milestones: fixed TP at 2.0, 2.5, 3.0, 3.5, plus BE15 (SL -> entry after MFE >= 1.5R, TP 3.0)
    end_ts = entry_ts + max_hold_sec
    mfe_r = 0.0
    mae_r = 0.0
    last_close = ent
    last_ts = entry_ts

    res_map: dict[str, tuple[float, int]] = {}
    targets = [("r20", 2.0), ("r25", 2.5), ("r30", 3.0), ("r35", 3.5)]
    be15_sl = sl_px
    be15_done: tuple[float, int] | None = None
    h24_done: tuple[float, int] | None = None
    end_24h = entry_ts + 24 * 3600
    fund_cum = 0.0

    for j in range(j0, n5):
        tj = int(ts5[j])
        if tj >= end_ts:
            break
        oj, hj, lj, cj = float(op5[j]), float(hi5[j]), float(lo5[j]), float(cl5[j])
        last_close, last_ts = cj, tj
        if j > j0 and (tj % 28800) == 0:
            # short pays negative funding / receives positive funding
            fb = float(fund5[j]) if math.isfinite(fund5[j]) else 0.0
            fund_cum += (fb / 10000.0) / (risk / ent)

        # BE15 update uses running mfe strictly after prior/current SL check (conservative SL-first!)
        if be15_done is None:
            if oj >= be15_sl:
                be15_done = ((ent - oj) / risk + fund_cum, tj)
            elif hj >= be15_sl:
                be15_done = ((ent - be15_sl) / risk + fund_cum, tj)
            else:
                tp3 = ent - 3.0 * risk
                if oj <= tp3:
                    be15_done = ((ent - oj) / risk + fund_cum, tj)
                elif lj <= tp3:
                    be15_done = (3.0 + fund_cum, tj)
            if (ent - lj) / risk >= 1.5 and be15_sl > ent:
                be15_sl = ent

        # Fixed TP tracks
        for kname, tpr in targets:
            if kname in res_map:
                continue
            tp_px = ent - tpr * risk
            if oj >= sl_px:
                res_map[kname] = ((ent - oj) / risk + fund_cum, tj)
            elif hj >= sl_px:
                res_map[kname] = (-1.0 + fund_cum, tj)
            elif oj <= tp_px:
                res_map[kname] = ((ent - oj) / risk + fund_cum, tj)
            elif lj <= tp_px:
                res_map[kname] = (tpr + fund_cum, tj)

        if h24_done is None and tj >= end_24h:
            if "r30" in res_map:
                h24_done = res_map["r30"]
            else:
                h24_done = ((ent - oj) / risk + fund_cum, tj)

        mfe_r = max(mfe_r, (ent - lj) / risk)
        mae_r = min(mae_r, (ent - hj) / risk)
        if len(res_map) == len(targets) and be15_done is not None and h24_done is not None:
            break

    tout_raw = (ent - last_close) / risk + fund_cum
    out: dict[str, float] = {"mfe_r": round(mfe_r, 3), "mae_r": round(mae_r, 3), "cost_r": round(cost_r, 4)}
    for kname, _ in targets:
        raw_r, _ = res_map.get(kname, (tout_raw, last_ts))
        out[kname] = round(raw_r - cost_r, 5)
        out[kname + "_s"] = round(raw_r - stress_cost_r, 5)
    b_raw, _ = be15_done if be15_done is not None else (tout_raw, last_ts)
    h_raw, _ = h24_done if h24_done is not None else (tout_raw, last_ts)
    out["be15"] = round(b_raw - cost_r, 5)
    out["h24"] = round(h_raw - cost_r, 5)
    return out


def _run_sym(sym: str) -> list[dict[str, Any]]:
    p30, p5 = bt.DATA_30M / f"{sym}.parquet", bt.DATA_5M / f"{sym}.parquet"
    if not (p30.exists() and p5.exists()):
        return []
    avail = set(pq.read_schema(p30).names)
    use_cols = [c for c in COLS_30 if c in avail]
    df30 = pd.read_parquet(p30, columns=use_cols)
    df5 = pd.read_parquet(p5, columns=["ts", "open", "high", "low", "close", "fund_bp"])
    ts = df30["ts"].values.astype(np.int64)
    n = len(ts)
    if n < bt.WIN_30M + 500:
        return []

    def _col(name: str, default: float = 0.0) -> np.ndarray:
        if name in df30.columns:
            return np.nan_to_num(df30[name].values.astype(np.float64), nan=default)
        return np.full(n, default, dtype=np.float64)

    hi, lo, cl = df30["high"].values, df30["low"].values, df30["close"].values
    qv = _col("qvol")
    fd = _col("fut_delta_usd")
    sd = _col("spot_delta_usd", np.nan)
    prem = _col("prem_close_bp", np.nan)
    basis = _col("basis_bp", np.nan)
    oi = _col("oi_usd")
    top_ls = _col("top_ls", np.nan)
    glb_ls = _col("global_ls", np.nan)
    fb = _col("fund_bp")
    llq = _col("long_liq_usd")
    slq = _col("short_liq_usd")

    qv_cs = np.concatenate(([0.0], np.cumsum(qv)))
    qvol24 = np.zeros(n); qvol24[48:] = qv_cs[48:-1] - qv_cs[:-49]
    atr = bt.wilder_atr14(hi, lo, cl)
    ema4h = bt.causal_4h_ema233(ts, cl)
    daily_states = bt.build_daily_state_map(ts, hi, lo, cl, llq, slq)
    if not daily_states:
        return []

    ts5, op5, hi5, lo5, cl5 = df5["ts"].values.astype(np.int64), df5["open"].values, df5["high"].values, df5["low"].values, df5["close"].values
    fund5 = df5["fund_bp"].values if "fund_bp" in df5.columns else np.zeros(len(ts5))
    max_hold = bt.MAX_HOLD_30M * 1800
    day_keys = (ts // 86400) * 86400

    rej_w, rec_w = [], []
    seen_rej, seen_rec = set(), set()
    zs_c: dict[int, float] = {}
    cd_ts = -1
    out: list[dict[str, Any]] = []

    def record(leg: str, i_bar: int, sw_bar: int, sl_px: float, z0: float, ray_tested: int, ray_z: float):
        nonlocal cd_ts
        ets = int(ts[i_bar + 1])
        if ets <= cd_ts:
            return
        rep = _replay_extended(ts5, op5, hi5, lo5, cl5, fund5, ets, sl_px, max_hold)
        if not rep:
            return
        cd_ts = ets + 4 * 3600
        e4 = float(ema4h[i_bar])
        de4 = (cl[i_bar] / e4 - 1.0) * 100.0
        bj = int(np.searchsorted(BTC_TS, ts[i_bar], side="right")) - 1
        btc_de4 = float(BTC_DE4[bj]) if 0 <= bj < len(BTC_DE4) and math.isfinite(BTC_DE4[bj]) else 0.0
        oi_prev8 = oi[max(0, i_bar - 8)]
        doi_4h = ((oi[i_bar] / oi_prev8 - 1.0) * 100.0) if oi_prev8 > 0 else 0.0
        oi_prev1 = oi[max(0, i_bar - 1)]
        doi_1b = ((oi[i_bar] / oi_prev1 - 1.0) * 100.0) if oi_prev1 > 0 else 0.0
        qv_mean48 = max(qvol24[i_bar] / 48.0, 1.0)
        vol_rel = qv[i_bar] / qv_mean48
        sd_v = float(sd[i_bar])
        pr_v = float(prem[i_bar])
        bs_v = float(basis[i_bar])
        tls_v = float(top_ls[i_bar])
        gls_v = float(glb_ls[i_bar])
        sd_ratio = (sd_v / max(abs(sd_v) + abs(fd[i_bar]), 1.0)) if math.isfinite(sd_v) else np.nan
        out.append({
            "sym": sym, "leg": leg, "ts": ets, "oos": int(ets >= bt.SPLIT_TS),
            "de4": round(de4, 3), "btc_de4": round(btc_de4, 3),
            "fund_bp": round(float(fb[i_bar]), 3),
            "prem_bp": round(pr_v, 3) if math.isfinite(pr_v) else np.nan,
            "basis_bp": round(bs_v, 3) if math.isfinite(bs_v) else np.nan,
            "doi_4h": round(doi_4h, 3), "doi_1b": round(doi_1b, 3),
            "top_ls": round(tls_v, 3) if math.isfinite(tls_v) else np.nan,
            "glb_ls": round(gls_v, 3) if math.isfinite(gls_v) else np.nan,
            "vol_rel": round(vol_rel, 3),
            "sd_ratio": round(sd_ratio, 3) if math.isfinite(sd_ratio) else np.nan,
            "fut_d_neg": int(fd[i_bar] < 0),
            "spot_d_pos": (int(sd_v > 0) if math.isfinite(sd_v) else -1),
            "atr_pct": round(float(atr[i_bar] / cl[i_bar] * 100.0), 4),
            "age_bars": int(i_bar - sw_bar), "z0": round(z0, 2),
            "ray_tested": ray_tested, "ray_z": round(ray_z, 2),
            **rep,
        })

    for i in range(bt.WIN_30M + 2, n - 2):
        if qvol24[i] < bt.MIN_QVOL24:
            continue
        st = daily_states.get(int(day_keys[i]))
        if not st:
            continue
        res_rays, _, _ = st
        hi_i, lo_i, ci = float(hi[i]), float(lo[i]), float(cl[i])
        e4 = ema4h[i]
        is_bear = math.isfinite(e4) and ci < e4
        atr_i = float(atr[i]) if math.isfinite(atr[i]) and atr[i] > 0 else max(hi_i - lo_i, 1e-12)

        nrj = []
        for w in rej_w:
            if i > w["exp"]:
                continue
            if ci < w["bos"]:
                if is_bear:
                    record("REJ_30M_SW3", i, w["sw_i"], w["inv"] + bt.SL_PAD_ATR * atr_i, w["z"], w["tested"], w["rz"])
                continue
            nrj.append(w)
        rej_w = nrj

        nrc = []
        for w in rec_w:
            if i > w["exp"]:
                continue
            if ci < w["lvl"]:
                w["recl"] = True
            if w["recl"] and ci < w["lo"]:
                if is_bear:
                    record("REC_30M_BRK", i, w["sw_i"], w["hi"] + bt.SL_PAD_ATR * w["atr0"], w["z"], w["tested"], w["rz"])
                continue
            nrc.append(w)
        rec_w = nrc

        dk = int(day_keys[i])
        pc = float(cl[i - 1])
        bos_sw3 = float(min(lo[i - 3], lo[i - 2], lo[i - 1]))
        for r in res_rays:
            lvl, rdk = float(r["lvl"]), int(r["dk"])
            if hi_i >= lvl * (1.0 - bt.TOL_PCT) and ci < lvl and bos_sw3 < ci and (dk, rdk) not in seen_rej:
                zs = zs_c.get(i)
                if zs is None:
                    zs = bt.posmed_z_at(slq, i, bt.WIN_30M, bt.MIN_HIST_30M); zs_c[i] = zs
                if zs > 1.75:
                    seen_rej.add((dk, rdk))
                    rej_w.append({"sw_i": i, "bos": bos_sw3, "inv": hi_i, "exp": i + 12, "z": zs, "tested": int(r.get("tested", 0)), "rz": float(r.get("z") or 0)})
            if pc <= lvl < ci and (dk, rdk) not in seen_rec:
                zs = zs_c.get(i)
                if zs is None:
                    zs = bt.posmed_z_at(slq, i, bt.WIN_30M, bt.MIN_HIST_30M); zs_c[i] = zs
                if zs > 1.75:
                    seen_rec.add((dk, rdk))
                    rec_w.append({"sw_i": i, "lvl": lvl, "lo": lo_i, "hi": hi_i, "atr0": atr_i, "recl": False, "exp": i + 32, "z": zs, "tested": int(r.get("tested", 0)), "rz": float(r.get("z") or 0)})

    return out


def main():
    t0 = time.time()
    syms = sorted(p.stem for p in bt.DATA_30M.glob("*.parquet") if (bt.DATA_5M / p.name).exists())
    rows: list[dict[str, Any]] = []
    with concurrent.futures.ProcessPoolExecutor(max_workers=6) as ex:
        for res in ex.map(_run_sym, syms):
            if res:
                rows.extend(res)
    df = pd.DataFrame(rows)
    print(f"Loaded {len(df)} trades ({len(syms)} assets) in {time.time()-t0:.1f}s | IS={int((df['oos']==0).sum())} OOS={int((df['oos']==1).sum())}")

    is_df = df[df["oos"] == 0].copy()
    oos_df = df[df["oos"] == 1].copy()

    print("\n=== 1. EXIT CURVE COMPARISON (IS vs OOS, 407 assets) ===")
    for col in ("r20", "r25", "r30", "r35", "be15", "h24", "r30_s"):
        for lbl, sub in (("IS", is_df), ("OOS", oos_df), ("ALL", df)):
            v = sub[col].values
            wr = float((v > 0).mean() * 100)
            pf = float(v[v > 0].sum() / max(1e-9, -v[v < 0].sum()))
            eq = np.cumsum(v); eq0 = np.insert(eq, 0, 0.0)
            mdd = float(np.min(eq0 - np.maximum.accumulate(eq0)))
            if lbl == "ALL":
                print(f"  {col:<6} | ALL N={len(v):>4} WR={wr:>4.1f}% PF={pf:>4.2f} Avg={v.mean():>+7.4f} Tot={v.sum():>+7.1f} MDD={mdd:>+7.1f}R | IS_avg={is_df[col].mean():>+7.4f} OOS_avg={oos_df[col].mean():>+7.4f}")

    print("\n=== 2. IS FEATURE SPEARMAN CORRELATIONS vs r30 (strictly fitted on IS!) ===")
    feats = ["de4", "btc_de4", "fund_bp", "basis_bp", "prem_bp", "doi_4h", "doi_1b", "top_ls", "glb_ls", "vol_rel", "sd_ratio", "atr_pct", "age_bars", "z0", "ray_tested", "ray_z", "cost_r"]
    f_res = []
    for f in feats:
        s = is_df[[f, "r30"]].dropna()
        if len(s) < 30:
            continue
        r_sp, p_sp = stats.spearmanr(s[f], s["r30"])
        f_res.append((abs(r_sp), f, float(r_sp), float(p_sp), float(s[f].median())))
    for _, f, rsp, psp, med in sorted(f_res, reverse=True):
        # Also print Q1 (low half) vs Q2 (high half) mean on IS AND OOS check label separately
        lo_m = is_df.loc[is_df[f] <= med, "r30"].mean()
        hi_m = is_df.loc[is_df[f] > med, "r30"].mean()
        print(f"  {f:<11} IS_rho={rsp:>+7.4f} (p={psp:.4f}) | med={med:>7.3f} | IS<=med={lo_m:>+7.4f} vs IS>med={hi_m:>+7.4f}")

    print("\n=== 3. DISCRETE CATEGORICAL CHECKS ON IS ===")
    for lbl, pred in [
        ("Leg REJ_30M_SW3", is_df["leg"] == "REJ_30M_SW3"),
        ("Leg REC_30M_BRK", is_df["leg"] == "REC_30M_BRK"),
        ("BTC BEAR (btc_de4 < 0)", is_df["btc_de4"] < 0),
        ("BTC BULL (btc_de4 >= 0)", is_df["btc_de4"] >= 0),
        ("fund_bp > -1.0bp", is_df["fund_bp"] > -1.0),
        ("fund_bp <= -1.0bp (crowded short)", is_df["fund_bp"] <= -1.0),
        ("Spot selling (spot_d_pos == 0)", is_df["spot_d_pos"] == 0),
        ("Fresh Ray (ray_tested == 0)", is_df["ray_tested"] == 0),
        ("Tested Ray (ray_tested == 1)", is_df["ray_tested"] == 1),
        ("Low ATR% (<= med)", is_df["atr_pct"] <= is_df["atr_pct"].median()),
        ("Fast confirm (age_bars <= 4)", is_df["age_bars"] <= 4),
    ]:
        v = is_df.loc[pred, "r30"].values
        wr = float((v > 0).mean() * 100) if len(v) else 0
        pf = float(v[v > 0].sum() / max(1e-9, -v[v < 0].sum())) if len(v) else 0
        print(f"  {lbl:<36} IS N={len(v):>4} WR={wr:>4.1f}% PF={pf:>4.2f} Avg={v.mean():>+7.4f} Tot={v.sum():>+7.1f}")

    OUT_JSON.write_text(json.dumps({"total": len(df), "is": len(is_df), "oos": len(oos_df)}, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()

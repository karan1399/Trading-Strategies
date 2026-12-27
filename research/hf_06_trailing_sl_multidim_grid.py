#!/usr/bin/env python3
"""Strict IS->OOS Multi-Dimensional Trailing-SL & Exit Grid across all 5 SP2_CAP2_5L lanes (TIER_REAL, ex-Oct-10)."""
from __future__ import annotations

import json
import math
import pickle
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.hf_02_micro_opt_l1_l6 import sim_exit_micro
from research.hf_04_ml_sizing_portfolio_bf import TS_IS_END, TS_OOS_START
from research.hf_05_redteam_and_superportfolio import OCT10_START, OCT10_END

CACHE_PKL = REPO / "research" / "_hf_cache_407.pkl"
P2_PKL = REPO / "research" / "_hf_02_trades_pool.pkl"
P3_PKL = REPO / "research" / "_hf_03_trades_pool.pkl"
OUT_JSON = REPO / "research" / "hf_06_trailing_sl_grid_report.json"


def build_grid() -> list[tuple[str, dict[str, Any]]]:
    g: list[tuple[str, dict[str, Any]]] = []
    # 1. Fixed TP sweep
    for tp in (2.0, 2.5, 3.0, 3.5, 4.0, 5.0, 6.0):
        g.append((f"FIXED_{tp}R", dict(tp_r=tp)))
    # 2. Pure Chandelier sweep (tr_atr x tr_at x floor_r, tp=8)
    for tr in (2.0, 2.75, 3.25, 4.0):
        for ta in (1.5, 2.0, 2.5):
            for fl in (0.0, 0.5, 1.0):
                g.append((f"CH_{tr}_at{ta}_fl{fl}", dict(tp_r=8.0, tr_atr=tr, tr_at=ta, floor_r=fl)))
    # 3. BE lock + Fixed TP
    for be in (1.0, 1.25, 1.5, 2.0):
        for tp in (3.0, 4.0, 6.0):
            g.append((f"BE{be}_TP{tp}", dict(tp_r=tp, be_at=be)))
    # 4. Partial 50%@2R + Chandelier runner
    for tr in (2.5, 3.25, 4.0):
        g.append((f"PART2R_CH{tr}", dict(tp_r=8.0, tr_atr=tr, tr_at=2.0, floor_r=0.0, partial_2r=True)))
    # 5. Early dead-trade cut on Fixed 3.5R
    for h_cut, mfe_c in ((24, 0.25), (48, 0.30), (72, 0.35), (96, 0.40)):
        g.append((f"CUT{h_cut}h_m{mfe_c}_F3.5", dict(tp_r=3.5, early_cut_bars=h_cut, early_cut_mfe=mfe_c)))
    return g


def eval_lane_grid(
    nm: str, df_trades: pd.DataFrame, cache: dict[str, Any], bar_sec: int, max_bars: int,
    base_tag: str, grid: list[tuple[str, dict[str, Any]]],
) -> dict[str, Any]:
    # Pre-resolve bar indices once per entry signal (super fast!)
    recs = []
    for r in df_trades.itertuples(index=False):
        c = cache.get(r.sym)
        if not c:
            continue
        ts = c["ts"]
        ei = int(np.searchsorted(ts, int(r.ts_entry), side="left"))
        if ei >= len(ts) - 2:
            continue
        qv = float(r.qvol24) if np.isfinite(r.qvol24) else 0.0
        fee_bp = 12.0 if qv >= 50e6 else (20.0 if qv >= 15e6 else (35.0 if qv >= 5e6 else 60.0))
        sl_slip = 0.08 if qv >= 50e6 else (0.12 if qv >= 15e6 else (0.18 if qv >= 5e6 else 0.25))
        recs.append((
            c["op"].astype(float), c["hi"].astype(float), c["lo"].astype(float), c["cl"].astype(float),
            ts, c["fbp"].astype(float), ei, str(r.side), float(r.sl_px), float(r.atr),
            fee_bp, sl_slip, int(r.ts_entry),
        ))

    if nm != "L1_4h_mkt":
        # Convert hour-based early_cut_bars to native bar count
        pass

    rows = []
    for tag, kw in grid:
        kw_use = dict(kw)
        if "early_cut_bars" in kw_use:
            kw_use["early_cut_bars"] = max(2, int(round(kw_use["early_cut_bars"] * 3600 / bar_sec)))
        is_rs, oo_rs, ex_rs, all_rs = [], [], [], []
        for op, hi, lo, cl, ts, fbp, ei, sd, slp, at, fbp_fee, sl_slip, te in recs:
            rn, xt, _, _ = sim_exit_micro(op, hi, lo, cl, ts, fbp, ei, sd, slp, at, bar_sec=bar_sec, max_bars=max_bars, fee_bp=fbp_fee, **kw_use)
            if not math.isfinite(rn):
                continue
            r_real = rn - (sl_slip if rn <= 0.0 else 0.0)
            all_rs.append(r_real)
            if not (OCT10_START <= xt < OCT10_END):
                ex_rs.append(r_real)
            if xt < TS_IS_END:
                is_rs.append(r_real)
            elif te >= TS_OOS_START:
                oo_rs.append(r_real)
        if not all_rs:
            continue
        aa = np.asarray(all_rs); ia = np.asarray(is_rs); oa = np.asarray(oo_rs); ea = np.asarray(ex_rs)
        pf_all = float(aa[aa > 0].sum() / max(1e-9, abs(aa[aa < 0].sum())))
        pf_is = float(ia[ia > 0].sum() / max(1e-9, abs(ia[ia < 0].sum()))) if len(ia) else 0.0
        pf_oo = float(oa[oa > 0].sum() / max(1e-9, abs(oa[oa < 0].sum()))) if len(oa) else 0.0
        rows.append({
            "tag": tag, "n": len(aa), "tot_r": round(float(aa.sum()), 1), "pf": round(pf_all, 2),
            "ex_oct10_r": round(float(ea.sum()), 1),
            "is_r": round(float(ia.sum()), 1), "is_pf": round(pf_is, 2),
            "oos_r": round(float(oa.sum()), 1), "oos_pf": round(pf_oo, 2),
            "wr": round(100.0 * float((aa > 0).mean()), 1),
        })

    # Pick strict IS winner (NO peeking at OOS!) and also report overall top 3
    by_is = sorted(rows, key=lambda x: x["is_r"], reverse=True)
    by_ex = sorted(rows, key=lambda x: x["ex_oct10_r"], reverse=True)
    base_row = next((x for x in rows if x["tag"] == base_tag), rows[0])
    is_win = by_is[0]
    improved_oos = bool(is_win["oos_r"] > base_row["oos_r"])
    return {
        "n_signals": len(recs),
        "n_grid": len(rows),
        "baseline": base_row,
        "is_winner": is_win,
        "is_winner_beats_base_oos": improved_oos,
        "top5_by_is": by_is[:5],
        "top5_by_ex_oct10": by_ex[:5],
    }


def main() -> None:
    t0 = time.time()
    P = pickle.load(CACHE_PKL.open("rb"))
    P2 = pickle.load(P2_PKL.open("rb"))
    P3 = pickle.load(P3_PKL.open("rb"))
    grid = build_grid()
    print(f"Running {len(grid)}-cell multi-dim exit grid across all 5 SP2_CAP2_5L lanes...", flush=True)

    def cap2(df: pd.DataFrame) -> pd.DataFrame:
        d = df[df["qvol24"].fillna(0) >= 15e6].sort_values(["ts_entry", "qvol24", "sym"], ascending=[True, False, True]).copy()
        d["_rk"] = d.groupby("ts_entry").cumcount()
        return d[d["_rk"] < 2].drop(columns=["_rk"]).reset_index(drop=True)

    specs = [
        ("V10_cap2",  cap2(P3["V10_4H_both_csc"]),                                         P["c4"], 14400, 120, "FIXED_3.0R"),
        ("L6_BF7",    P2["L6_UPG_6x_BF7_e4"][P2["L6_UPG_6x_BF7_e4"]["qvol24"] >= 15e6],   P["c1"],  3600, 240, "FIXED_3.0R"),
        ("L4_A33",    P2["L4_A33_S183_base"][P2["L4_A33_S183_base"]["qvol24"] >= 15e6],   P["c6"], 21600,  80, "FIXED_2.0R"),
        ("L1_4h_mkt", P2["L1_live_4h_mkt030"],                                            P["c30"], 1800, 192, "CH_3.25_at2.0_fl0.5"),
        ("L5_6H",     P2["L5_CRY_6H_e4_p2"][P2["L5_CRY_6H_e4_p2"]["qvol24"] >= 15e6],     P["c6"], 21600,  80, "FIXED_2.5R"),
    ]
    rep = {}
    for nm, df_, cc, bs, mb, bt in specs:
        r = eval_lane_grid(nm, df_, cc, bs, mb, bt, grid)
        rep[nm] = r
        b = r["baseline"]; w = r["is_winner"]; ex1 = r["top5_by_ex_oct10"][0]
        print(f"\n[{nm}] signals={r['n_signals']} cells={r['n_grid']}")
        print(f"  BASE   ({b['tag']:20s}): tot={b['tot_r']:+6.1f} exO10={b['ex_oct10_r']:+6.1f} | IS={b['is_r']:+5.1f}({b['is_pf']:.2f}) OOS={b['oos_r']:+5.1f}({b['oos_pf']:.2f}) WR={b['wr']:.1f}%")
        print(f"  IS_WIN ({w['tag']:20s}): tot={w['tot_r']:+6.1f} exO10={w['ex_oct10_r']:+6.1f} | IS={w['is_r']:+5.1f}({w['is_pf']:.2f}) OOS={w['oos_r']:+5.1f}({w['oos_pf']:.2f}) WR={w['wr']:.1f}% | BeatsOOS={r['is_winner_beats_base_oos']}")
        print(f"  EX_TOP ({ex1['tag']:20s}): tot={ex1['tot_r']:+6.1f} exO10={ex1['ex_oct10_r']:+6.1f} | IS={ex1['is_r']:+5.1f}({ex1['is_pf']:.2f}) OOS={ex1['oos_r']:+5.1f}({ex1['oos_pf']:.2f}) WR={ex1['wr']:.1f}%")

    OUT_JSON.write_text(json.dumps({"elapsed_sec": round(time.time() - t0, 1), "grid_size": len(grid), "lanes": rep}, indent=2), encoding="utf-8")
    print(f"\nDONE in {time.time()-t0:.1f}s -> {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()

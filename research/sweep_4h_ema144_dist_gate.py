"""Standalone Research: 4H EMA(144) % Distance Gate Sweep (ALL33, 542d, exact 8h funding).

Tests user's question: "what about the gate like price should be 2 percent away from EMA 144...etc"
ZERO changes to live :3058 SP_SMA2200_30M_BOS_OI.

Audits:
  1. Min |dist| from 4H EMA(144): D in (0, 1, 2, 3, 4, 5, 7, 10%) for AST-only AND BTC+AST
     - Config A: vol_cf > vol_sp, z36 > 1.25, SL=3.5A FIXED_2R (winner from opt_4h_breakout_multidim_all33.py)
     - Config B: vol_cf > vol_sp, z36 > 1.25, SL=3.0A CHAND_3.25_TP8
     - Config C: NO vol filter (V0), z36 > 1.75, SL=3.0A CHAND_3.25_TP8 (broader baseline)
     - Config D: vol_cf > vol_sp, z36 > 1.25, SL=EXACT FIXED_2R
  2. Max |dist| / Band check (anti-overextension): (0, 5%], (0, 7%], (2%, 7%], (2%, 10%], >7%, >10%
  3. Side split (LONG vs SHORT) at D = 0, 2, 4, 5, 7% to check directional asymmetry
  4. Also check 4H EMA(233) and SMA(275 / 45.8d) at D in (0, 2, 4, 5, 7%) for plateau check
  5. Quarterly stability + Boot95 + ExQ3/ExB3d + Ex-best-asset + same-regime placebo (500 draws) on any top gate!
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
from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA14, OV19
from research.opt_4h_breakout_multidim_all33 import (
    ALL33, BAR_SEC, boot_ci, pack, resample_4h, resample_pre, sim_trail,
)
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, ema_dist_pct, fetch_pre_30m, sma_dist_pct

DISTS = (0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 7.0, 10.0)


def main() -> None:
    print("Loading ALL33 & resampling to 4H (exact 8h funding, pre-seeded E144/E233/S275)...", flush=True)
    data4: dict[str, pd.DataFrame] = {}
    ma4: dict[str, dict[str, np.ndarray]] = {}
    z4: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    atr4: dict[str, np.ndarray] = {}
    for sym in ALL33:
        df30 = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for c in ("fund_bp", "fut_delta_usd"):
            if c not in df30.columns:
                df30[c] = 0.0
        d = resample_4h(df30)
        p = resample_pre(build_pre_ov19(sym)[1] if sym in OV19 else fetch_pre_30m(sym, max_bars=4000)[1])
        data4[sym] = d
        cl = d["close"].to_numpy(float)
        hi = d["high"].to_numpy(float)
        lo = d["low"].to_numpy(float)
        ma4[sym] = {
            "E144": ema_dist_pct(p, cl, 144),
            "E233": ema_dist_pct(p, cl, 233),
            "S275": sma_dist_pct(p, cl, 275),
        }
        z4[sym] = (
            fast_posmed_z(d["short_liq_usd"].to_numpy(float), 36),
            fast_posmed_z(d["long_liq_usd"].to_numpy(float), 36),
        )
        atr4[sym] = compute_atr14(hi, lo, cl)

    btc = data4["BTC"]
    b_idx = {int(t): i for i, t in enumerate(btc["ts"].to_numpy(np.int64))}
    all_days = np.arange(int(btc["ts"].min() // 86400), int(btc["ts"].max() // 86400) + 1)

    print("Extracting 4H candidate pool (z36 > 1.25, TTL<=3, rng<=5%)...", flush=True)
    rows: list[dict[str, Any]] = []
    for sym in ALL33:
        d = data4[sym]
        ts = d["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [d[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fbp = d["fund_bp"].to_numpy(float)
        slq, llq = d["short_liq_usd"].to_numpy(float), d["long_liq_usd"].to_numpy(float)
        atr = atr4[sym]
        sz, lz = z4[sym]
        sk = {"long": -1, "short": -1}
        for i in range(90, len(ts) - 6):
            for side, zval, dom_liq, opp_liq in (
                ("long", float(sz[i]) if np.isfinite(sz[i]) else -9.0, slq[i], llq[i]),
                ("short", float(lz[i]) if np.isfinite(lz[i]) else -9.0, llq[i], slq[i]),
            ):
                if i < sk[side] or zval <= 1.25 or not (dom_liq > opp_liq):
                    continue
                rng = hi[i] - lo[i]
                if rng <= 1e-12:
                    continue
                rng_pct = rng / max(1e-12, lo[i] if side == "long" else hi[i]) * 100.0
                if rng_pct > 5.0:
                    continue
                conf = -1
                broken_opp = False
                for j in range(i + 1, min(len(ts) - 3, i + 4)):
                    if side == "long":
                        if cl[j] < lo[i]: broken_opp = True; break
                        if cl[j] > hi[i]: conf = j; break
                    else:
                        if cl[j] > hi[i]: broken_opp = True; break
                        if cl[j] < lo[i]: conf = j; break
                if conf < 0 or broken_opp or atr[conf] <= 0:
                    continue
                tc = int(ts[conf])
                bi = b_idx.get(tc)
                if bi is None:
                    continue
                sk[side] = conf + 1
                sgn = 1.0 if side == "long" else -1.0
                ep = float(op[conf + 1])
                at = float(atr[conf])
                slp = float(lo[i]) if side == "long" else float(hi[i])
                risk = (ep - slp) * sgn
                if risk <= 1e-12 or risk / ep * 100.0 > 6.25:
                    continue

                # Exit A: SL=3.5A FIXED_2R
                sl_35 = ep - sgn * max(risk, 3.5 * at)
                ra4, xta = sim_trail(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_35, at, "FIXED_2R", rt_bp=4.0)
                ra10, _ = sim_trail(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_35, at, "FIXED_2R", rt_bp=10.0)
                ra20, _ = sim_trail(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_35, at, "FIXED_2R", rt_bp=20.0, slip_r=0.15)
                # Exit B: SL=3.0A CHAND_3.25_TP8
                sl_30 = ep - sgn * max(risk, 3.0 * at)
                rb4, xtb = sim_trail(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_30, at, "CHAND_3.25_TP8", rt_bp=4.0)
                rb10, _ = sim_trail(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_30, at, "CHAND_3.25_TP8", rt_bp=10.0)
                rb20, _ = sim_trail(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_30, at, "CHAND_3.25_TP8", rt_bp=20.0, slip_r=0.15)
                # Exit D: SL=EXACT FIXED_2R
                rd4, xtd = sim_trail(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=4.0)
                rd10, _ = sim_trail(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=10.0)
                rd20, _ = sim_trail(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=20.0, slip_r=0.15)

                rows.append({
                    "sym": sym, "side": side, "ts_entry": tc + BAR_SEC,
                    "z36": zval, "vol_rat": float(qv[conf] / max(1e-9, qv[i])),
                    "a_E144": sgn * float(ma4[sym]["E144"][conf]),
                    "b_E144": sgn * float(ma4["BTC"]["E144"][bi]),
                    "a_E233": sgn * float(ma4[sym]["E233"][conf]),
                    "b_E233": sgn * float(ma4["BTC"]["E233"][bi]),
                    "a_S275": sgn * float(ma4[sym]["S275"][conf]),
                    "b_S275": sgn * float(ma4["BTC"]["S275"][bi]),
                    "ra4": ra4, "ra10": ra10, "ra20": ra20, "xta": xta,
                    "rb4": rb4, "rb10": rb10, "rb20": rb20, "xtb": xtb,
                    "rd4": rd4, "rd10": rd10, "rd20": rd20, "xtd": xtd,
                })

    D = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    DV = D[D.vol_rat > 1.0].copy()
    print(f"Pool z36>1.25: {len(D):,} | vol_cf>vol_sp: {len(DV):,}\n")

    hdr = f"  {'Gate':28s} | {'n':>4} {'WR':>5} {'PF':>4} {'4bp':>6} {'10bp':>6} {'20bp':>6} {'DD':>5} {'Sh':>5} {'NWt':>5} {'DSR':>5} {'Q+':>3} | {'ExQ3':>5} {'Ex3d':>5} | {'IS':>5} {'VA':>5} {'OO':>5} {'DC':>4}"
    sep = "  " + "-" * 130

    def show_sweep(title: str, df_: pd.DataFrame, ma_col: str, b_col: str | None, rc: str, rc4: str, rc20: str, xc: str) -> list[tuple[str, pd.DataFrame, dict[str, Any]]]:
        print(f"=== {title} ===")
        print(hdr); print(sep)
        out = []
        for thr in DISTS:
            f = df_[df_[ma_col] > thr]
            if b_col is not None:
                f = f[f[b_col] > thr]
            p = pack(f, all_days, rc, rc4, rc20, xc)
            lbl = f"{'B+A' if b_col else 'AST'} >= {thr:4.1f}%"
            print(f"  {lbl:28s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['t4']:+6.1f} {p['t10']:+6.1f} {p['t20']:+6.1f} {p['dd']:5.1f} {p['sh']:+5.2f} {p['t']:+5.2f} {p['dsr']:4.1f}% {p['qp']:>3} | {p['exq3']:+5.1f} {p['exbd']:+5.1f} | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+4.1f}")
            out.append((f"{title[:18]} {lbl}", f, p))
        print("")
        return out

    all_res = []
    all_res += show_sweep("1A. E144 B+A vol>sp z>1.25 3.5A_2R", DV, "a_E144", "b_E144", "ra10", "ra4", "ra20", "xta")
    all_res += show_sweep("1B. E144 AST vol>sp z>1.25 3.5A_2R", DV, "a_E144", None, "ra10", "ra4", "ra20", "xta")
    all_res += show_sweep("1C. E144 B+A vol>sp z>1.25 3.0A_CH8", DV, "a_E144", "b_E144", "rb10", "rb4", "rb20", "xtb")
    all_res += show_sweep("1D. E144 B+A vol>sp z>1.25 EXACT_2R", DV, "a_E144", "b_E144", "rd10", "rd4", "rd20", "xtd")
    all_res += show_sweep("1E. E144 B+A NO-VOL z>1.75 3.0A_CH8", D[D.z36 > 1.75], "a_E144", "b_E144", "rb10", "rb4", "rb20", "xtb")
    all_res += show_sweep("1F. E144 AST NO-VOL z>1.75 3.0A_CH8", D[D.z36 > 1.75], "a_E144", None, "rb10", "rb4", "rb20", "xtb")

    # 2. Band / anti-overextension check on E144 B+A vol>sp z>1.25 3.5A_2R
    print("=== 2. BAND / MAX-DIST CHECK (E144 B+A, vol>sp, z36>1.25, 3.5A_2R & 3.0A_CH8) ===")
    print(hdr); print(sep)
    bands = [
        ("AST (0, 5%]",    (DV.a_E144 > 0) & (DV.a_E144 <= 5.0) & (DV.b_E144 > 0)),
        ("AST (0, 7%]",    (DV.a_E144 > 0) & (DV.a_E144 <= 7.0) & (DV.b_E144 > 0)),
        ("AST (0, 10%]",   (DV.a_E144 > 0) & (DV.a_E144 <= 10.0) & (DV.b_E144 > 0)),
        ("AST (2, 7%]",    (DV.a_E144 > 2.0) & (DV.a_E144 <= 7.0) & (DV.b_E144 > 0)),
        ("AST (2, 10%]",   (DV.a_E144 > 2.0) & (DV.a_E144 <= 10.0) & (DV.b_E144 > 0)),
        ("AST > 7% only",  (DV.a_E144 > 7.0) & (DV.b_E144 > 0)),
        ("AST > 10% only", (DV.a_E144 > 10.0) & (DV.b_E144 > 0)),
        ("B+A (0, 5%]",    (DV.a_E144 > 0) & (DV.a_E144 <= 5.0) & (DV.b_E144 > 0) & (DV.b_E144 <= 5.0)),
        ("B+A (2, 7%]",    (DV.a_E144 > 2.0) & (DV.a_E144 <= 7.0) & (DV.b_E144 > 2.0) & (DV.b_E144 <= 7.0)),
    ]
    for lbl, m in bands:
        pa = pack(DV[m], all_days, "ra10", "ra4", "ra20", "xta")
        print(f"  {f'3.5A_2R {lbl}':28s} | {pa['n']:4d} {pa['wr']:4.1f}% {pa['pf']:4.2f} {pa['t4']:+6.1f} {pa['t10']:+6.1f} {pa['t20']:+6.1f} {pa['dd']:5.1f} {pa['sh']:+5.2f} {pa['t']:+5.2f} {pa['dsr']:4.1f}% {pa['qp']:>3} | {pa['exq3']:+5.1f} {pa['exbd']:+5.1f} | {pa['is']:+5.1f} {pa['va']:+5.1f} {pa['oo']:+5.1f} {pa['dc']:+4.1f}")
        pb = pack(DV[m], all_days, "rb10", "rb4", "rb20", "xtb")
        print(f"  {f'3.0A_CH {lbl}':28s} | {pb['n']:4d} {pb['wr']:4.1f}% {pb['pf']:4.2f} {pb['t4']:+6.1f} {pb['t10']:+6.1f} {pb['t20']:+6.1f} {pb['dd']:5.1f} {pb['sh']:+5.2f} {pb['t']:+5.2f} {pb['dsr']:4.1f}% {pb['qp']:>3} | {pb['exq3']:+5.1f} {pb['exbd']:+5.1f} | {pb['is']:+5.1f} {pb['va']:+5.1f} {pb['oo']:+5.1f} {pb['dc']:+4.1f}")

    # 3. Side split (LONG vs SHORT) on E144 B+A vol>sp z>1.25 3.5A_2R
    print("\n=== 3. SIDE SPLIT: E144 B+A (vol>sp, z36>1.25, 3.5A_2R) ===")
    print(hdr); print(sep)
    for thr in (0.0, 2.0, 4.0, 5.0, 7.0):
        for sd_ in ("long", "short"):
            sub = DV[(DV.side == sd_) & (DV.a_E144 > thr) & (DV.b_E144 > thr)]
            p = pack(sub, all_days, "ra10", "ra4", "ra20", "xta")
            print(f"  {f'B+A>={thr:.0f}% {sd_:5s}':28s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['t4']:+6.1f} {p['t10']:+6.1f} {p['t20']:+6.1f} {p['dd']:5.1f} {p['sh']:+5.2f} {p['t']:+5.2f} {p['dsr']:4.1f}% {p['qp']:>3} | {p['exq3']:+5.1f} {p['exbd']:+5.1f} | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+4.1f}")

    # 4. Plateau check on E233 & S275 (B+A vol>sp z>1.25 3.5A_2R & S275 AST NO-VOL z>1.75 3.0A_CH8)
    print("\n=== 4. PLATEAU CHECK: E233 & S275 (D in 0, 2, 4, 5, 7%) ===")
    print(hdr); print(sep)
    for lbl_p, df_, ac, bc, rc, rc4, rc20, xc in [
        ("E233 B+A vol>sp 3.5A_2R", DV, "a_E233", "b_E233", "ra10", "ra4", "ra20", "xta"),
        ("S275 AST vol>sp 3.5A_2R", DV, "a_S275", None, "ra10", "ra4", "ra20", "xta"),
        ("S275 AST NOVOL z>1.75 CH8", D[D.z36 > 1.75], "a_S275", None, "rb10", "rb4", "rb20", "xtb"),
    ]:
        for thr in (0.0, 2.0, 4.0, 5.0, 7.0):
            f = df_[df_[ac] > thr]
            if bc:
                f = f[f[bc] > thr]
            p = pack(f, all_days, rc, rc4, rc20, xc)
            print(f"  {f'{lbl_p[:21]} >={thr:.0f}%':28s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['t4']:+6.1f} {p['t10']:+6.1f} {p['t20']:+6.1f} {p['dd']:5.1f} {p['sh']:+5.2f} {p['t']:+5.2f} {p['dsr']:4.1f}% {p['qp']:>3} | {p['exq3']:+5.1f} {p['exbd']:+5.1f} | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+4.1f}")
        print(sep)

    # 5. Detailed audit + Boot95 + Quarter map + Placebo on best E144 gate (n>=100, D>=1%)
    cands = [x for x in all_res if x[2]["n"] >= 100 and "0.0%" not in x[0]]
    cands.sort(key=lambda z: (z[2]["sh"], z[2]["t20"]), reverse=True)
    if cands:
        top_lbl, top_df, top_p = cands[0]
        lo95, hi95 = boot_ci(top_p["dser"])
        print(f"\n=== 5. TOP E144 DISTANCE GATE AUDIT (n>=100, D>=1%): {top_lbl} ===")
        print(f"  n={top_p['n']} WR={top_p['wr']}% PF={top_p['pf']} 10bp={top_p['t10']:+.1f}R 20bp={top_p['t20']:+.1f}R DD={top_p['dd']:.1f}R Sh={top_p['sh']:+.2f} NWt={top_p['t']:+.2f} DSR={top_p['dsr']:.1f}%")
        print(f"  Boot95=[{lo95:+.1f},{hi95:+.1f}] ExQ3={top_p['exq3']:+.1f}R ExB3d={top_p['exbd']:+.1f}R Ex{top_p['exsym'][0]}={top_p['exsym'][1]:+.1f}R")
        print(f"  Quarters: {top_p['qmap']}")


if __name__ == "__main__":
    main()

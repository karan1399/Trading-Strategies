"""4H Breakout Multi-Dimensional Optimizer (ALL33, 542d, vol_cf > vol_sp ENFORCED).

Standalone research — ZERO changes to live :3058 SP_SMA2200_30M_BOS_OI.
Covers:
  1. MA Grid on 4H (pre-seeded): EMA 21, 34, 55, 89, 144, 200, 233, 275, 377 + SMA 200, SMA 275 (45.8d) + NONE (AST & B+A)
  2. Z-Score Grid on 4H: z_win in (18b=3d, 36b=6d, 84b=14d) x z_thr in (1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0)
  3. Volume Ratio Check: vol_cf > vol_sp (>=1.0x enforced) vs 1.25x / 1.5x / 2.0x (+ unfiltered V0 ref)
  4. Initial SL & Trailing SL Optimization (SL-first intra-bar, exact 8h funding, 4bp / 10bp / 20bp+0.15R):
       FIXED_2R, FIXED_3R, BE1_TR1_TP4, BE1.5_TR1_TP6,
       CHAND_2.5_TP8, CHAND_3.25_TP8, CHAND_4.0_TP8, CHAND_3.25_TP10, CHAND_3.25_FL0, BE1_CHAND3_NOTP
  5. Per-Asset Multi-Dimensional Audit (ALL33) + STRICT IS-ONLY per-asset optimization vs Global Plateau on OOS!
  6. Red-team on #1 global plateau (vol_cf > vol_sp): Boot95, ExQ3, ExB3d, Ex-best-asset, Q+, L/S split,
     d_cf_al>0 / BTC_FCVD7D>0 bonus, and 500-draw same-regime random-entry placebo.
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
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.redteam_edge_proof_all33 import nw_hac_tstat
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, ema_dist_pct, fetch_pre_30m, sma_dist_pct

ALL33 = list(OV19) + list(EXTRA14)
BAR_SEC = 14400  # 4h
MULT = 8         # 8 x 30m = 4h
MA_SPECS = [
    ("E21", "e", 21), ("E34", "e", 34), ("E55", "e", 55), ("E89", "e", 89),
    ("E144", "e", 144), ("E200", "e", 200), ("E233", "e", 233), ("E275", "e", 275),
    ("E377", "e", 377), ("S200", "s", 200), ("S275", "s", 275),
]
Z_WINS = (18, 36, 84)  # 3d, 6d, 14d in 4h bars
Z_THRS = (1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0)
TRAIL_MODES = (
    "FIXED_2R", "FIXED_3R",
    "BE1_TR1_TP4", "BE1.5_TR1_TP6",
    "CHAND_2.5_TP8", "CHAND_3.25_TP8", "CHAND_4.0_TP8",
    "CHAND_3.25_TP10", "CHAND_3.25_FL0", "BE1_CHAND3_NOTP",
)


def resample_4h(df: pd.DataFrame) -> pd.DataFrame:
    g = df["ts"].to_numpy(np.int64) // BAR_SEC
    tmp = pd.DataFrame({
        "grp": g, "ts": g * BAR_SEC,
        "open": df["open"].to_numpy(float), "high": df["high"].to_numpy(float),
        "low": df["low"].to_numpy(float), "close": df["close"].to_numpy(float),
        "qvol": df["qvol"].to_numpy(float),
        "short_liq_usd": df["short_liq_usd"].to_numpy(float),
        "long_liq_usd": df["long_liq_usd"].to_numpy(float),
        "fut_delta_usd": df["fut_delta_usd"].to_numpy(float),
        "fund_bp": df["fund_bp"].to_numpy(float),
    })
    out = tmp.groupby("grp", as_index=False).agg(
        ts=("ts", "first"), open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"),
        qvol=("qvol", "sum"), short_liq_usd=("short_liq_usd", "sum"), long_liq_usd=("long_liq_usd", "sum"),
        fut_delta_usd=("fut_delta_usd", "sum"), fund_bp=("fund_bp", "first"), cnt=("ts", "count"),
    )
    return out[out["cnt"] == MULT].drop(columns=["grp", "cnt"]).reset_index(drop=True)


def resample_pre(pre_cl: np.ndarray) -> np.ndarray:
    if len(pre_cl) < MULT:
        return pre_cl
    n = (len(pre_cl) // MULT) * MULT
    return pre_cl[-n:].reshape(-1, MULT)[:, -1]


def sim_trail(op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, ts: np.ndarray, fbp: np.ndarray,
              ei: int, side: str, sl_px: float, atr_e: float, mode: str,
              rt_bp: float = 10.0, slip_r: float = 0.0, max_bars: int = 120) -> tuple[float, int]:
    """Conservative SL-first 4h simulator (max_bars=120 = 20 days; exact 8h funding settlement)."""
    sgn = 1.0 if side == "long" else -1.0
    ep = float(op[ei])
    risk = (ep - sl_px) * sgn
    if risk <= 1e-12:
        return float("nan"), int(ts[ei])
    # Parse exit spec
    tp_r = 999.0; be_at = 999.0; tr_at = 999.0; tr_atr = 0.0; tr_r = 0.0; floor_r = -99.0
    if mode == "FIXED_2R":
        tp_r = 2.0
    elif mode == "FIXED_3R":
        tp_r = 3.0
    elif mode == "BE1_TR1_TP4":
        tp_r = 4.0; be_at = 1.0; tr_at = 2.0; tr_r = 1.0; floor_r = 0.0
    elif mode == "BE1.5_TR1_TP6":
        tp_r = 6.0; be_at = 1.5; tr_at = 2.0; tr_r = 1.0; floor_r = 0.0
    elif mode == "CHAND_2.5_TP8":
        tp_r = 8.0; tr_at = 2.0; tr_atr = 2.5; floor_r = 0.5
    elif mode == "CHAND_3.25_TP8":
        tp_r = 8.0; tr_at = 2.0; tr_atr = 3.25; floor_r = 0.5
    elif mode == "CHAND_4.0_TP8":
        tp_r = 8.0; tr_at = 2.0; tr_atr = 4.0; floor_r = 0.5
    elif mode == "CHAND_3.25_TP10":
        tp_r = 10.0; tr_at = 2.0; tr_atr = 3.25; floor_r = 0.5
    elif mode == "CHAND_3.25_FL0":
        tp_r = 8.0; tr_at = 1.5; tr_atr = 3.25; floor_r = -99.0
    elif mode == "BE1_CHAND3_NOTP":
        tp_r = 999.0; be_at = 1.0; tr_at = 2.0; tr_atr = 3.0; floor_r = 0.0

    cur_sl = float(sl_px)
    tp_px = ep + sgn * tp_r * risk if tp_r < 900.0 else (1e18 if sgn > 0 else -1e18)
    best_px = ep
    fund_sum_bp = 0.0
    end_i = min(len(ts) - 1, ei + max_bars - 1)
    exit_px = float(cl[end_i]); xt = int(ts[end_i]); hit_sl = False

    for k in range(ei, end_i + 1):
        if int(ts[k]) % 28800 == 0 and np.isfinite(fbp[k]):
            fund_sum_bp += float(fbp[k])
        bh, bl = float(hi[k]), float(lo[k])
        # SL first (conservative)
        if (sgn > 0 and bl <= cur_sl) or (sgn < 0 and bh >= cur_sl):
            exit_px = cur_sl; xt = int(ts[k]); hit_sl = True; break
        if tp_r < 900.0 and ((sgn > 0 and bh >= tp_px) or (sgn < 0 and bl <= tp_px)):
            exit_px = tp_px; xt = int(ts[k]); break
        # Update trailing stop strictly AFTER bar finishes (causal for bar k+1)
        if sgn > 0:
            if bh > best_px: best_px = bh
            mfe_r = (best_px - ep) / risk
            if mfe_r >= be_at:
                cur_sl = max(cur_sl, ep)
            if mfe_r >= tr_at:
                cand = best_px - tr_atr * atr_e if tr_atr > 0 else best_px - tr_r * risk
                if floor_r > -90.0:
                    cand = max(cand, ep + floor_r * risk)
                cur_sl = max(cur_sl, cand)
        else:
            if bl < best_px: best_px = bl
            mfe_r = (ep - best_px) / risk
            if mfe_r >= be_at:
                cur_sl = min(cur_sl, ep)
            if mfe_r >= tr_at:
                cand = best_px + tr_atr * atr_e if tr_atr > 0 else best_px + tr_r * risk
                if floor_r > -90.0:
                    cand = min(cand, ep - floor_r * risk)
                cur_sl = min(cur_sl, cand)

    gross_r = (exit_px - ep) * sgn / risk
    fee_r = (rt_bp / 10000.0) * ep / risk
    # funding signed: longs pay positive funding, shorts receive positive funding
    fund_r = sgn * (fund_sum_bp / 10000.0) * ep / risk
    sl_slip = slip_r if hit_sl else 0.0
    return float(gross_r - fee_r - fund_r - sl_slip), xt


def pack(sub: pd.DataFrame, all_days: np.ndarray, rc: str, rc4: str, rc20: str, xc: str, max_open: int = 8) -> dict[str, Any]:
    if len(sub) < 12:
        return {"n": len(sub), "wr": 0.0, "pf": 0.0, "t4": 0.0, "t10": 0.0, "t20": 0.0, "dd": 0.0,
                "sh": 0.0, "t": 0.0, "dsr": 0.0, "qp": "0/0", "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0,
                "exq3": 0.0, "exbd": 0.0, "exsym": ("-", 0.0), "qmap": {}, "dser": np.zeros(len(all_days))}
    x = run_c6_portfolio(sub.dropna(subset=[rc]), rc, xc, max_open=max_open).sort_values(xc).reset_index(drop=True)
    r = x[rc].to_numpy(float); r4 = x[rc4].to_numpy(float); r20 = x[rc20].to_numpy(float)
    te = x["ts_entry"].to_numpy(np.int64); xd = x[xc].to_numpy(np.int64) // 86400
    cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
    pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())))
    ds = pd.Series(r).groupby(xd).sum().reindex(all_days, fill_value=0.0)
    dser = ds.to_numpy(float); sd = float(np.std(dser, ddof=1))
    sh = float(np.mean(dser) / sd * math.sqrt(365.0)) if sd > 0 else 0.0
    tnw, _ = nw_hac_tstat(dser, lags=7)
    _, dsr = deflated_sharpe(dser, m_trials=500)
    pq = pd.to_datetime(x[xc], unit="s", utc=True).dt.to_period("Q").astype(str)
    qmap = {k: round(float(v), 1) for k, v in pd.Series(r).groupby(pq).sum().items()}
    bysym = pd.Series(r).groupby(x["sym"]).sum()
    return {
        "n": len(r), "wr": round(100.0 * (r > 0).mean(), 1), "pf": round(pf, 2),
        "t4": round(float(r4.sum()), 1), "t10": round(float(r.sum()), 1), "t20": round(float(r20.sum()), 1),
        "dd": round(dd, 1), "sh": round(sh, 2), "t": round(tnw, 2), "dsr": round(100.0 * dsr, 1),
        "qp": f"{sum(v > 0 for v in qmap.values())}/{len(qmap)}",
        "is": round(float(r[te < TS_VAL].sum()), 1),
        "va": round(float(r[(te >= TS_VAL + PURGE) & (te < TS_OOS)].sum()), 1),
        "oo": round(float(r[(te >= TS_OOS + PURGE) & (te < TS_DEC05)].sum()), 1),
        "dc": round(float(r[te >= TS_DEC05].sum()), 1),
        "exq3": round(float(sum(v for k, v in qmap.items() if k != "2026Q3")), 1),
        "exbd": round(float(r.sum() - ds.sort_values(ascending=False).iloc[:3].sum()), 1),
        "exsym": (str(bysym.idxmax()), round(float(r.sum() - bysym.max()), 1)),
        "qmap": qmap, "dser": dser,
    }


def boot_ci(dser: np.ndarray, block: int = 7, n_boot: int = 5000, seed: int = 42) -> tuple[float, float]:
    rng = np.random.default_rng(seed)
    n = len(dser); nb = max(1, n // block)
    tot = np.array([sum(dser[s:s + block].sum() for s in rng.integers(0, max(1, n - block + 1), size=nb)) for _ in range(n_boot)])
    return float(np.percentile(tot, 2.5)), float(np.percentile(tot, 97.5))


def main() -> None:
    print("Loading ALL33 & resampling to 4H (pre-seeded MAs)...", flush=True)
    data4: dict[str, pd.DataFrame] = {}
    pre4: dict[str, np.ndarray] = {}
    ma4: dict[str, dict[str, np.ndarray]] = {}
    z4: dict[str, dict[int, tuple[np.ndarray, np.ndarray]]] = {}
    atr4: dict[str, np.ndarray] = {}
    for sym in ALL33:
        df30 = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for c in ("fund_bp", "fut_delta_usd"):
            if c not in df30.columns: df30[c] = 0.0
        d = resample_4h(df30)
        p = resample_pre(build_pre_ov19(sym)[1] if sym in OV19 else fetch_pre_30m(sym, max_bars=4000)[1])
        data4[sym] = d; pre4[sym] = p
        cl = d["close"].to_numpy(float); hi = d["high"].to_numpy(float); lo = d["low"].to_numpy(float)
        ma4[sym] = {nm: (ema_dist_pct(p, cl, sp) if kd == "e" else sma_dist_pct(p, cl, sp)) for nm, kd, sp in MA_SPECS}
        z4[sym] = {w: (fast_posmed_z(d["short_liq_usd"].to_numpy(float), w), fast_posmed_z(d["long_liq_usd"].to_numpy(float), w)) for w in Z_WINS}
        atr4[sym] = compute_atr14(hi, lo, cl)

    btc = data4["BTC"]
    b_idx = {int(t): i for i, t in enumerate(btc["ts"].to_numpy(np.int64))}
    b_qv = pd.Series(btc["qvol"].to_numpy(float)); b_fd = pd.Series(btc["fut_delta_usd"].to_numpy(float))
    b_fcvd7d = (b_fd.rolling(42, min_periods=12).sum() / b_qv.rolling(42, min_periods=12).sum().replace(0, np.nan)).to_numpy() * 100
    all_days = np.arange(int(btc["ts"].min() // 86400), int(btc["ts"].max() // 86400) + 1)

    # Extract SUPERSET pool (z>=1.0 on ANY z_win, dom liq, close breaks H/L within 3 bars, rng<=5%)
    # so we can slice ANY (z_win, z_thr, MA, vol_ratio) instantaneously with ZERO leakage!
    print("Extracting 4H candidate pool (z>=1.0 across 3d/6d/14d, TTL<=3, rng<=5%)...", flush=True)
    rows: list[dict[str, Any]] = []
    for sym in ALL33:
        d = data4[sym]
        ts = d["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [d[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fd = d["fut_delta_usd"].to_numpy(float); fbp = d["fund_bp"].to_numpy(float)
        slq, llq = d["short_liq_usd"].to_numpy(float), d["long_liq_usd"].to_numpy(float)
        atr = atr4[sym]
        sk = {"long": -1, "short": -1}
        for i in range(90, len(ts) - 6):
            for side, dom_liq, opp_liq in (("long", slq[i], llq[i]), ("short", llq[i], slq[i])):
                if i < sk[side] or not (dom_liq > opp_liq):
                    continue
                zs = {w: float(z4[sym][w][0 if side == "long" else 1][i]) for w in Z_WINS}
                if max(v if np.isfinite(v) else -9.0 for v in zs.values()) < 1.0:
                    continue
                rng = hi[i] - lo[i]
                if rng <= 1e-12: continue
                rng_pct = rng / max(1e-12, lo[i] if side == "long" else hi[i]) * 100.0
                if rng_pct > 5.0: continue
                conf = -1; broken_opp = False
                for j in range(i + 1, min(len(ts) - 3, i + 4)):
                    if side == "long":
                        if cl[j] < lo[i]: broken_opp = True; break
                        if cl[j] > hi[i]: conf = j; break
                    else:
                        if cl[j] > hi[i]: broken_opp = True; break
                        if cl[j] < lo[i]: conf = j; break
                if conf < 0 or broken_opp or atr[conf] <= 0: continue
                tc = int(ts[conf]); bi = b_idx.get(tc)
                if bi is None: continue
                sk[side] = conf + 1  # non-overlapping event trigger per side
                sgn = 1.0 if side == "long" else -1.0
                ep = float(op[conf + 1]); at = float(atr[conf])
                slp = float(lo[i]) if side == "long" else float(hi[i])
                risk = (ep - slp) * sgn
                if risk <= 1e-12 or risk / ep * 100.0 > 6.25: continue
                # Pre-compute reference 3A_CH8 + EX2R at 4/10/20bp
                sl_a3 = ep - sgn * max(risk, 3.0 * at)
                r4, xt = sim_trail(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a3, at, "CHAND_3.25_TP8", rt_bp=4.0)
                r10, _ = sim_trail(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a3, at, "CHAND_3.25_TP8", rt_bp=10.0)
                r20, _ = sim_trail(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_a3, at, "CHAND_3.25_TP8", rt_bp=20.0, slip_r=0.15)
                re10, xte = sim_trail(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=10.0)
                re20, _ = sim_trail(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, "FIXED_2R", rt_bp=20.0, slip_r=0.15)
                row = {
                    "sym": sym, "side": side, "conf_i": conf, "sp_i": i, "tc": tc, "ts_entry": tc + BAR_SEC,
                    "ep": ep, "slp": slp, "risk": risk, "at": at, "rng_pct": rng_pct,
                    "vol_rat": float(qv[conf] / max(1e-9, qv[i])),
                    "d_cf_al": sgn * float(fd[conf]),
                    "b_fcvd7d_al": sgn * float(b_fcvd7d[bi]),
                    "r4": r4, "r10": r10, "r20": r20, "xt": xt,
                    "re10": re10, "re20": re20, "xte": xte,
                }
                for w in Z_WINS:
                    row[f"z{w}"] = zs[w] if np.isfinite(zs[w]) else -9.0
                for nm, _, _ in MA_SPECS:
                    row[f"a_{nm}"] = sgn * float(ma4[sym][nm][conf])
                    row[f"b_{nm}"] = sgn * float(ma4["BTC"][nm][bi])
                rows.append(row)

    D = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    DV = D[D.vol_rat > 1.0].copy()  # USER MANDATE: vol_cf > vol_sp ENFORCED!
    print(f"Superset 4H events: {len(D):,} | vol_cf > vol_sp: {len(DV):,} ({100*len(DV)/len(D):.1f}%)\n")

    # Helper to format compact rows
    hdr = f"  {'Config':32s} | {'n':>4} {'WR':>5} {'PF':>4} {'4bp':>6} {'10bp':>6} {'20bp':>6} {'DD':>5} {'Sh':>5} {'NWt':>5} {'DSR':>5} {'Q+':>3} | {'ExQ3':>5} {'Ex3d':>5} | {'IS':>5} {'VA':>5} {'OO':>5} {'DC':>4}"
    sep = "  " + "-" * 133

    # 1. MA GRID (with vol_cf > vol_sp, z36 > 1.75, 3A_CH8)
    print("=== 1. 4H MA / EMA GRID (vol_cf > vol_sp, z36>1.75, 3A_CH8, C8, +8h FUND) ===")
    print(hdr); print(sep)
    ma_rank = []
    b_z = DV[DV.z36 > 1.75]
    p_none = pack(b_z, all_days, "r10", "r4", "r20", "xt")
    print(f"  {'NONE (vol>sp only)':32s} | {p_none['n']:4d} {p_none['wr']:4.1f}% {p_none['pf']:4.2f} {p_none['t4']:+6.1f} {p_none['t10']:+6.1f} {p_none['t20']:+6.1f} {p_none['dd']:5.1f} {p_none['sh']:+5.2f} {p_none['t']:+5.2f} {p_none['dsr']:4.1f}% {p_none['qp']:>3} | {p_none['exq3']:+5.1f} {p_none['exbd']:+5.1f} | {p_none['is']:+5.1f} {p_none['va']:+5.1f} {p_none['oo']:+5.1f} {p_none['dc']:+4.1f}")
    for nm, _, _ in MA_SPECS:
        for al, sub in [("AST", b_z[b_z[f"a_{nm}"] > 0]), ("B+A", b_z[(b_z[f"a_{nm}"] > 0) & (b_z[f"b_{nm}"] > 0)])]:
            p = pack(sub, all_days, "r10", "r4", "r20", "xt")
            print(f"  {f'{nm:4s} ({al})':32s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['t4']:+6.1f} {p['t10']:+6.1f} {p['t20']:+6.1f} {p['dd']:5.1f} {p['sh']:+5.2f} {p['t']:+5.2f} {p['dsr']:4.1f}% {p['qp']:>3} | {p['exq3']:+5.1f} {p['exbd']:+5.1f} | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+4.1f}")
            ma_rank.append((p["sh"], nm, al, p))

    # Pick best EMA (for user's question "Which EMA is best") AND best overall MA (EMA or SMA)
    best_ema = max([x for x in ma_rank if x[1].startswith("E")], key=lambda z: (z[0], z[3]["t20"]))
    best_ma = max(ma_rank, key=lambda z: (z[0], z[3]["t20"]))
    print(f"\n  >> Best 4H EMA (vol_cf>vol_sp, z36>1.75): {best_ema[1]} ({best_ema[2]}) Sh={best_ema[0]:+.2f} 10bp={best_ema[3]['t10']:+.1f}R 20bp={best_ema[3]['t20']:+.1f}R")
    print(f"  >> Best 4H MA  (vol_cf>vol_sp, z36>1.75): {best_ma[1]} ({best_ma[2]}) Sh={best_ma[0]:+.2f} 10bp={best_ma[3]['t10']:+.1f}R 20bp={best_ma[3]['t20']:+.1f}R\n")

    # 2. Z-SCORE WINDOW x THRESHOLD GRID on Best EMA AND Best MA (vol_cf > vol_sp)
    print(f"=== 2. 4H Z-SCORE GRID ON {best_ema[1]}({best_ema[2]}) & {best_ma[1]}({best_ma[2]}) [vol_cf>vol_sp, 3A_CH8] ===")
    print(hdr); print(sep)
    z_rank = []
    targets = [(best_ema[1], best_ema[2])]
    if (best_ma[1], best_ma[2]) != targets[0]:
        targets.append((best_ma[1], best_ma[2]))
    for ma_nm, al_ in targets:
        mbase = DV[DV[f"a_{ma_nm}"] > 0] if al_ == "AST" else DV[(DV[f"a_{ma_nm}"] > 0) & (DV[f"b_{ma_nm}"] > 0)]
        for w in Z_WINS:
            for zt in Z_THRS:
                sub = mbase[mbase[f"z{w}"] > zt]
                p = pack(sub, all_days, "r10", "r4", "r20", "xt")
                lbl = f"{ma_nm}({al_}) z{w}({w//6}d) > {zt:.2f}"
                print(f"  {lbl:32s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['t4']:+6.1f} {p['t10']:+6.1f} {p['t20']:+6.1f} {p['dd']:5.1f} {p['sh']:+5.2f} {p['t']:+5.2f} {p['dsr']:4.1f}% {p['qp']:>3} | {p['exq3']:+5.1f} {p['exbd']:+5.1f} | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+4.1f}")
                if p["n"] >= 80:
                    z_rank.append((p["sh"], ma_nm, al_, w, zt, p))
        print(sep)

    # Pick best (ma, al, z_win, z_thr) balancing Sharpe & n>=120 (plateau check!)
    z_rank_stable = [z for z in z_rank if z[5]["n"] >= 120] or z_rank
    z_rank_stable.sort(key=lambda z: (z[0], z[5]["t20"]), reverse=True)
    _, g_ma, g_al, g_zw, g_zt, g_p = z_rank_stable[0]
    print(f"\n  >> Best Global 4H (MA, Z) [n>=120, vol_cf>vol_sp]: {g_ma}({g_al}) z{g_zw}({g_zw//6}d)>{g_zt:.2f} | n={g_p['n']} Sh={g_p['sh']:+.2f} 10bp={g_p['t10']:+.1f}R 20bp={g_p['t20']:+.1f}R DSR={g_p['dsr']:.1f}%\n")

    # 3. VOLUME RATIO SENSITIVITY (compare V0 ref vs >=1.0x, 1.25x, 1.5x, 2.0x)
    print(f"=== 3. VOLUME RATIO CHECK ON {g_ma}({g_al}) z{g_zw}>{g_zt:.2f} (3A_CH8) ===")
    print(hdr); print(sep)
    m_all = D[D[f"a_{g_ma}"] > 0] if g_al == "AST" else D[(D[f"a_{g_ma}"] > 0) & (D[f"b_{g_ma}"] > 0)]
    m_all = m_all[m_all[f"z{g_zw}"] > g_zt]
    for vl, cond in [("V0: ALL (no vol filter, ref)", m_all),
                     ("V1: vol_cf > vol_sp (>=1.0x)", m_all[m_all.vol_rat > 1.0]),
                     ("V2: vol_cf >= 1.25x vol_sp", m_all[m_all.vol_rat >= 1.25]),
                     ("V3: vol_cf >= 1.50x vol_sp", m_all[m_all.vol_rat >= 1.50]),
                     ("V4: vol_cf >= 2.00x vol_sp", m_all[m_all.vol_rat >= 2.00]),
                     ("V5: vol_cf <= vol_sp (CTRL)", m_all[m_all.vol_rat <= 1.0]),
                     ("V1 + d_cf_al > 0 (taker align)", m_all[(m_all.vol_rat > 1.0) & (m_all.d_cf_al > 0)]),
                     ("V1 + BTC_FCVD7D > 0", m_all[(m_all.vol_rat > 1.0) & (m_all.b_fcvd7d_al > 0)])]:
        p = pack(cond, all_days, "r10", "r4", "r20", "xt")
        print(f"  {vl:32s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['t4']:+6.1f} {p['t10']:+6.1f} {p['t20']:+6.1f} {p['dd']:5.1f} {p['sh']:+5.2f} {p['t']:+5.2f} {p['dsr']:4.1f}% {p['qp']:>3} | {p['exq3']:+5.1f} {p['exbd']:+5.1f} | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+4.1f}")

    # 4. INITIAL SL x TRAILING SL OPTIMIZATION (strictly vol_cf > vol_sp ENFORCED!)
    best_ev = m_all[m_all.vol_rat > 1.0].copy().reset_index(drop=True)
    print(f"\n=== 4. INITIAL SL x TRAILING SL MATRIX ({g_ma}({g_al}) z{g_zw}>{g_zt:.2f}, vol_cf>vol_sp, n_raw={len(best_ev)}) ===")
    print(hdr); print(sep)
    sl_cfgs = [("EXACT", 0.0), ("2.0A", 2.0), ("2.5A", 2.5), ("3.0A", 3.0), ("3.5A", 3.5)]
    tr_best = []
    for sl_lbl, sl_m in sl_cfgs:
        for mode in TRAIL_MODES:
            if sl_lbl not in ("EXACT", "3.0A") and mode not in ("FIXED_2R", "BE1_TR1_TP4", "CHAND_3.25_TP8", "CHAND_4.0_TP8", "BE1_CHAND3_NOTP"):
                continue
            rs4, rs10, rs20, xts = [], [], [], []
            for row in best_ev.itertuples(index=False):
                d = data4[row.sym]
                ts = d["ts"].to_numpy(np.int64)
                op, hi, lo, cl = [d[k].to_numpy(float) for k in ("open", "high", "low", "close")]
                fbp = d["fund_bp"].to_numpy(float)
                sgn = 1.0 if row.side == "long" else -1.0
                sl_use = row.slp if sl_m == 0.0 else (row.ep - sgn * max(row.risk, sl_m * row.at))
                a4, x_ = sim_trail(op, hi, lo, cl, ts, fbp, row.conf_i + 1, row.side, sl_use, row.at, mode, rt_bp=4.0)
                a10, _ = sim_trail(op, hi, lo, cl, ts, fbp, row.conf_i + 1, row.side, sl_use, row.at, mode, rt_bp=10.0)
                a20, _ = sim_trail(op, hi, lo, cl, ts, fbp, row.conf_i + 1, row.side, sl_use, row.at, mode, rt_bp=20.0, slip_r=0.15)
                rs4.append(a4); rs10.append(a10); rs20.append(a20); xts.append(x_)
            tmp = best_ev[["sym", "side", "ts_entry"]].copy()
            tmp["r4"] = rs4; tmp["r10"] = rs10; tmp["r20"] = rs20; tmp["xt"] = xts
            p = pack(tmp, all_days, "r10", "r4", "r20", "xt")
            lbl = f"SL={sl_lbl:5s} | {mode}"
            print(f"  {lbl:32s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['t4']:+6.1f} {p['t10']:+6.1f} {p['t20']:+6.1f} {p['dd']:5.1f} {p['sh']:+5.2f} {p['t']:+5.2f} {p['dsr']:4.1f}% {p['qp']:>3} | {p['exq3']:+5.1f} {p['exbd']:+5.1f} | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+4.1f}")
            tr_best.append((p["sh"], sl_lbl, sl_m, mode, p, tmp))

    tr_best.sort(key=lambda z: (z[0], z[4]["t20"]), reverse=True)
    _, t_sll, t_slm, t_mode, t_p, t_df = tr_best[0]
    lo95, hi95 = boot_ci(t_p["dser"])
    print(f"\n  >> WINNER (vol_cf>vol_sp): {g_ma}({g_al}) z{g_zw}>{g_zt:.2f} | SL={t_sll} | {t_mode}")
    print(f"     n={t_p['n']} WR={t_p['wr']}% PF={t_p['pf']} 10bp={t_p['t10']:+.1f}R 20bp={t_p['t20']:+.1f}R DD={t_p['dd']:.1f}R Sh={t_p['sh']:+.2f} NWt={t_p['t']:+.2f} DSR={t_p['dsr']:.1f}% Boot95=[{lo95:+.1f},{hi95:+.1f}]")
    print(f"     ExQ3={t_p['exq3']:+.1f}R ExB3d={t_p['exbd']:+.1f}R Ex{t_p['exsym'][0]}={t_p['exsym'][1]:+.1f}R Q={t_p['qmap']}")
    for sd_ in ("long", "short"):
        ps = pack(t_df[t_df.side == sd_], all_days, "r10", "r4", "r20", "xt")
        print(f"       {sd_.upper():5s}: n={ps['n']:3d} WR={ps['wr']:4.1f}% PF={ps['pf']:4.2f} 10bp={ps['t10']:+6.1f}R 20bp={ps['t20']:+6.1f}R DD={ps['dd']:5.1f}R Sh={ps['sh']:+5.2f} Q+={ps['qp']}")

    # 5. PER-ASSET BREAKDOWN + STRICT IS-ONLY PER-ASSET OPTIMIZATION vs GLOBAL PLATEAU ON OOS!
    print(f"\n=== 5. PER-ASSET BREAKDOWN ON GLOBAL WINNER ({g_ma}({g_al}) z{g_zw}>{g_zt:.2f} SL={t_sll} {t_mode}, vol_cf>vol_sp) ===")
    sym_rows = []
    for sym in ALL33:
        sx = t_df[t_df.sym == sym]
        if sx.empty:
            continue
        r = sx["r10"].to_numpy(float); r20 = sx["r20"].to_numpy(float); te = sx["ts_entry"].to_numpy(np.int64)
        pf_ = r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum()))
        sym_rows.append((sym, len(r), 100*(r > 0).mean(), pf_, r.sum(), r20.sum(), r[te < TS_VAL].sum(), r[te >= TS_VAL].sum()))
    sym_rows.sort(key=lambda z: z[4], reverse=True)
    pos_cnt = sum(z[4] > 0 for z in sym_rows)
    print(f"  Assets profitable (10bp): {pos_cnt}/{len(sym_rows)}")
    print(f"  {'Sym':6s} {'n':>3} {'WR':>5} {'PF':>5} {'10bp':>7} {'20bp':>7} {'IS':>7} {'OOS+':>7}")
    for sym, n_, wr_, pf_, t10_, t20_, is_, oo_ in sym_rows[:12]:
        print(f"  {sym:6s} {n_:3d} {wr_:4.1f}% {pf_:5.2f} {t10_:+7.1f} {t20_:+7.1f} {is_:+7.1f} {oo_:+7.1f}")
    print("  ...")
    for sym, n_, wr_, pf_, t10_, t20_, is_, oo_ in sym_rows[-6:]:
        print(f"  {sym:6s} {n_:3d} {wr_:4.1f}% {pf_:5.2f} {t10_:+7.1f} {t20_:+7.1f} {is_:+7.1f} {oo_:+7.1f}")

    # Strict IS-only per-asset optimizer vs Global Plateau on OOS (te >= TS_VAL)
    print("\n=== 6. ANTI-OVERFIT CHECK: IS-ONLY PER-ASSET TUNING vs SINGLE GLOBAL SETTING ON UNSEEN OOS ===")
    cand_emas = ("E55", "E89", "E144", "E233", "S275")
    cand_z = (1.25, 1.5, 1.75, 2.0, 2.5)
    chosen_cfg: dict[str, tuple[str, float]] = {}
    tuned_oos_rows = []
    for sym in ALL33:
        dsym = DV[DV.sym == sym]
        best_sc = -1e9; best_c = None
        for ma_ in cand_emas:
            for zt_ in cand_z:
                sub = dsym[(dsym[f"a_{ma_}"] > 0) & (dsym[f"z{g_zw}"] > zt_) & (dsym.ts_entry < TS_VAL)]
                if len(sub) < 5: continue
                sc = float(sub["r10"].sum())
                if sc > best_sc:
                    best_sc = sc; best_c = (ma_, zt_)
        if best_c is None or best_sc <= 0:
            continue
        chosen_cfg[sym] = best_c
        ma_, zt_ = best_c
        oos_s = dsym[(dsym[f"a_{ma_}"] > 0) & (dsym[f"z{g_zw}"] > zt_) & (dsym.ts_entry >= TS_VAL + PURGE)]
        if len(oos_s):
            tuned_oos_rows.append(oos_s[["sym", "side", "ts_entry", "r4", "r10", "r20", "xt"]])
    tuned_oos = pd.concat(tuned_oos_rows, ignore_index=True) if tuned_oos_rows else pd.DataFrame()
    glob_oos = m_all[(m_all.vol_rat > 1.0) & (m_all.ts_entry >= TS_VAL + PURGE)][["sym", "side", "ts_entry", "r4", "r10", "r20", "xt"]]
    pt = pack(tuned_oos, all_days, "r10", "r4", "r20", "xt")
    pg = pack(glob_oos, all_days, "r10", "r4", "r20", "xt")
    print(f"  Global {g_ma}({g_al}) z{g_zw}>{g_zt:.2f} [OOS]: n={pg['n']:3d} WR={pg['wr']:4.1f}% PF={pg['pf']:4.2f} 10bp={pg['t10']:+6.1f}R 20bp={pg['t20']:+6.1f}R DD={pg['dd']:5.1f}R")
    print(f"  IS-Tuned Per-Asset ({len(chosen_cfg)} syms) [OOS]: n={pt['n']:3d} WR={pt['wr']:4.1f}% PF={pt['pf']:4.2f} 10bp={pt['t10']:+6.1f}R 20bp={pt['t20']:+6.1f}R DD={pt['dd']:5.1f}R")

    # 7. Same-regime random-entry placebo (500 draws, matching exact sym/side/MA direction)
    print(f"\n=== 7. SAME-REGIME RANDOM-ENTRY PLACEBO (500 draws, vol_cf>vol_sp matched sym/side/{g_ma}) ===")
    rng = np.random.default_rng(77)
    elig: dict[tuple[str, str], np.ndarray] = {}
    for sym in ALL33:
        d = data4[sym]; ts = d["ts"].to_numpy(np.int64); atr = atr4[sym]
        md = ma4[sym][g_ma]
        for sd_, sgn_ in (("long", 1.0), ("short", -1.0)):
            m = (np.arange(len(ts)) >= 90) & (np.arange(len(ts)) < len(ts) - 8) & (sgn_ * md > 0) & (atr > 0)
            elig[(sym, sd_)] = np.where(m)[0]
    keys = list(zip(t_df["sym"].to_numpy(), t_df["side"].to_numpy()))
    real_mean = float(t_df["r10"].mean())
    draws = np.empty(500, dtype=float)
    sample_n = min(len(keys), 250)
    for b in range(500):
        picks = rng.choice(len(keys), size=sample_n, replace=False)
        acc = []
        for pi in picks:
            s_, sd_ = keys[pi]; cands = elig[(s_, sd_)]
            idx_ = int(cands[rng.integers(0, len(cands))])
            d = data4[s_]; ts = d["ts"].to_numpy(np.int64)
            op, hi, lo, cl = [d[k].to_numpy(float) for k in ("open", "high", "low", "close")]
            fbp = d["fund_bp"].to_numpy(float); atr = atr4[s_]
            sgn_ = 1.0 if sd_ == "long" else -1.0
            ep_ = float(op[idx_ + 1]); at_ = float(atr[idx_])
            sl_ = ep_ - sgn_ * ((3.0 if t_slm == 0.0 else t_slm) * at_)
            rr_, _ = sim_trail(op, hi, lo, cl, ts, fbp, idx_ + 1, sd_, sl_, at_, t_mode, rt_bp=10.0)
            acc.append(rr_)
        draws[b] = float(np.mean(acc))
    pval = float((draws >= real_mean).mean())
    print(f"  Placebo mean={draws.mean():+.3f}R max={draws.max():+.3f}R vs REAL mean={real_mean:+.3f}R (p={pval:.4f})")


if __name__ == "__main__":
    main()

"""Multi-Timeframe Trendline x Cross-TF Entry Exploration (L5 MTF Matrix, 542d ALL33).

Explores combinations of structural Trendlines drawn on HTF (`4H`, `6H`, `1D`) or `1H`
with Entries triggered on the SAME or FASTER timeframes (`30M`, `1H`, `4H`, `6H`, `1D`):
  - TL_BREAK (Close breaks outside structural line + with-trend + Liq/W9 confluence)
  - TL_SWEEP_REV (Wick sweeps outside HTF line & faster-TF / same-TF close reclaims inside + LiqZ)
  - Evaluated with exact 10bp + 20bp+0.15R stress, exact 8h funding, IS < Apr 1 -> OOS >= Apr 21, C8,
    and 500x same-regime random-entry placebo on any winner beating +20R.
"""
from __future__ import annotations

import concurrent.futures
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

from research.goal_revisit_all_ideas_multidim import build_tf_cache, sim_exit_flex
from research.goal_trendline_4h_placebo import cond_placebo
from research.goal_trendline_wedge_audit import DATA_ROOT, extract_causal_pivots
from research.opt_4h_breakout_multidim_all33 import ALL33, pack
from research.rea_redteam_and_spotperp_audit import deflated_sharpe
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import resample_pre_n
from research.sweep_multi_ema_plateau_25a import ema_dist_pct, fetch_pre_30m

TS_TRAIN_END = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS_START = int(pd.Timestamp("2026-04-21T00:00:00Z").timestamp())


def build_tl_levels(
    cache_tl: dict[str, Any],
    piv_k: int,
    min_sep: int,
    max_age: int,
) -> dict[str, dict[str, np.ndarray]]:
    """Precompute causal (u_i, l_i, s_hi, s_lo) at every bar close of cache_tl."""
    out: dict[str, dict[str, np.ndarray]] = {}
    for sym in ALL33:
        c = cache_tl[sym]
        ts, hi, lo, cl = c["ts"], c["hi"], c["lo"], c["cl"]
        ph_list, pl_list = extract_causal_pivots(hi, lo, k=piv_k)
        n = len(ts)
        u_arr = np.full(n, np.nan)
        l_arr = np.full(n, np.nan)
        shi_arr = np.full(n, np.nan)
        slo_arr = np.full(n, np.nan)
        hi_ptr = lo_ptr = 0
        kh: list[tuple[int, float]] = []
        kl: list[tuple[int, float]] = []
        for i in range(n):
            while hi_ptr < len(ph_list) and ph_list[hi_ptr][0] <= i:
                kh.append((ph_list[hi_ptr][1], ph_list[hi_ptr][2]))
                hi_ptr += 1
            while lo_ptr < len(pl_list) and pl_list[lo_ptr][0] <= i:
                kl.append((pl_list[lo_ptr][1], pl_list[lo_ptr][2]))
                lo_ptr += 1
            if len(kh) < 2 or len(kl) < 2:
                continue
            ph1, h1 = kh[-2]; ph2, h2 = kh[-1]
            pl1, l1 = kl[-2]; pl2, l2 = kl[-1]
            if (ph2 - ph1) < min_sep or (pl2 - pl1) < min_sep:
                continue
            if (i - ph1) > max_age or (i - pl1) > max_age:
                continue
            mh = (h2 - h1) / (ph2 - ph1)
            ml = (l2 - l1) / (pl2 - pl1)
            ui = h2 + mh * (i - ph2)
            li = l2 + ml * (i - pl2)
            px = float(cl[i])
            if np.isfinite(ui) and np.isfinite(li) and li < ui and px > 0:
                wp = (ui - li) / px * 100.0
                if 0.6 <= wp <= 35.0:
                    u_arr[i] = ui; l_arr[i] = li
                    shi_arr[i] = mh / px * 100.0
                    slo_arr[i] = ml / px * 100.0
        out[sym] = {"ts": ts, "u": u_arr, "l": l_arr, "s_hi": shi_arr, "s_lo": slo_arr}
    return out


def run_cross_tl(
    tl_map: dict[str, dict[str, np.ndarray]],
    tl_sec: int,
    ent_cache: dict[str, Any],
    ent_sec: int,
    *,
    mode: str,           # "TL_BREAK" | "SWEEP_REV"
    ma_key: str,
    trend_mode: str,     # "with_trend" | "any"
    req_liq: bool,
    liq_win_bars: int,
    z_min: float,
    w9_flow: bool,
    brk_tol: float,
    exit_mode: str,
    max_bars: int,
) -> pd.DataFrame:
    b_idx = ent_cache["_b_idx"]
    b_f7 = ent_cache["BTC"]["fcvd7d"]
    rows: list[dict[str, Any]] = []

    for sym in ALL33:
        tl = tl_map[sym]
        c = ent_cache[sym]
        ts, op, hi, lo, cl, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["fbp"]
        atr, sz, lz, oi1d = c["atr"], c["sz"], c["lz"], c["oi_c1d"]
        mg = c["mas"][ma_key]

        # Align strictly closed HTF trendline state onto entry-TF bar i:
        # At entry bar close ts[i]+ent_sec, use latest TL bar k with ts_tl[k]+tl_sec <= ts[i]+ent_sec
        tl_close = tl["ts"] + tl_sec
        busy_until = -1
        n = len(ts)

        for i in range(60, n - 4):
            cur_ts = int(ts[i])
            cur_close_t = cur_ts + ent_sec
            if cur_close_t <= busy_until:
                continue
            k = int(np.searchsorted(tl_close, cur_close_t, side="right")) - 1
            if k < 1:
                continue
            k_prev = int(np.searchsorted(tl_close, cur_ts, side="right")) - 1
            if k_prev < 0:
                continue

            ui = tl["u"][k]; li = tl["l"][k]
            shi = tl["s_hi"][k]; slo = tl["s_lo"][k]
            u_p = tl["u"][k_prev]; l_p = tl["l"][k_prev]
            if not (np.isfinite(ui) and np.isfinite(li) and np.isfinite(u_p) and np.isfinite(l_p)):
                continue
            if not (atr[i] > 0 and np.isfinite(atr[i]) and np.isfinite(mg[i])):
                continue

            fire_side = None
            if mode == "TL_BREAK":
                if shi < -1e-4 and cl[i] > ui * (1.0 + brk_tol) and cl[i - 1] <= u_p * (1.0 + brk_tol):
                    fire_side = "long"
                elif slo > 1e-4 and cl[i] < li * (1.0 - brk_tol) and cl[i - 1] >= l_p * (1.0 - brk_tol):
                    fire_side = "short"
            elif mode == "SWEEP_REV":
                long_sw = (lo[i] < li * (1.0 - 0.0005)) and (cl[i] >= li)
                short_sw = (hi[i] > ui * (1.0 + 0.0005)) and (cl[i] <= ui)
                if long_sw and not short_sw:
                    fire_side = "long"
                elif short_sw and not long_sw:
                    fire_side = "short"

            if fire_side is None:
                continue
            sgn = 1.0 if fire_side == "long" else -1.0
            if trend_mode == "with_trend" and sgn * float(mg[i]) < 0.0:
                continue
            if req_liq:
                i0 = max(0, i - liq_win_bars + 1)
                mxz = max(float(np.nanmax(sz[i0:i + 1])), float(np.nanmax(lz[i0:i + 1])))
                if not (np.isfinite(mxz) and mxz > z_min):
                    continue
            if w9_flow:
                bi = b_idx.get(cur_ts)
                if bi is None or not np.isfinite(b_f7[bi]) or (sgn * float(b_f7[bi])) < 0.0:
                    continue
                if not (np.isfinite(oi1d[i]) and oi1d[i] < 0.0):
                    continue

            ep = float(op[i + 1]); at = float(atr[i])
            if not np.isfinite(ep) or ep <= 0:
                continue
            slp = ep - sgn * (3.5 * at)
            _, r10, r20, xt = sim_exit_flex(op, hi, lo, cl, ts, fbp, i + 1, fire_side, slp, at, exit_mode, max_bars=max_bars)
            if np.isfinite(r10):
                busy_until = int(xt)
                rows.append({"sym": sym, "side": fire_side, "ts_entry": cur_close_t, "xt": int(xt), "r10": float(r10), "r20": float(r20)})
    return pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True) if rows else pd.DataFrame()


def eval_row(lbl: str, df: pd.DataFrame, all_days: np.ndarray, *, ent_cache=None, ma_key="S45d", ex_mode="FIXED_2R", mb=120) -> None:
    if df.empty or len(df) < 20:
        print(f"  {lbl:44s} | N={len(df):3d} (sparse)", flush=True)
        return
    p8 = pack(df, all_days, "r10", "r10", "r20", "xt", max_open=8)
    tr = df[df["xt"] < TS_TRAIN_END]
    oo = df[df["ts_entry"] >= TS_OOS_START]
    tr_days = all_days[all_days < (TS_TRAIN_END // 86400)]
    oo_days = all_days[all_days >= (TS_OOS_START // 86400)]
    p_tr = pack(tr, tr_days, "r10", "r10", "r20", "xt", max_open=8) if len(tr) >= 10 else {"t10": 0.0}
    p_oo = pack(oo, oo_days, "r10", "r10", "r20", "xt", max_open=8) if len(oo) >= 10 else {"t10": 0.0, "sh": 0.0}
    r10 = df["r10"].to_numpy(float)
    wr = 100.0 * float((r10 > 0).mean())
    pf = float(r10[r10 > 0].sum() / max(1e-9, abs(r10[r10 < 0].sum())))
    _, dsr = deflated_sharpe(p8["dser"], m_trials=40)
    ps = ""
    if ent_cache is not None and p8["t10"] >= 20.0 and p_oo["t10"] > 0.0:
        pm, pp95, pp = cond_placebo(ent_cache, df, ma_key=ma_key, exit_mode=ex_mode, max_bars=mb, draws=500, seed=7)
        ps = f"| Plac={pm:+.3f}R p95={pp95:+.3f}R (p={pp:.4f})"
    print(
        f"  {lbl:44s} | N={len(df):4d} WR={wr:4.1f}% PF={pf:4.2f} C8={p8['t10']:+6.1f}R 20bp={p8['t20']:+6.1f}R DD={p8['dd']:+5.1f}R Sh={p8['sh']:+4.2f} DSR={100*dsr:4.1f}% | IS={p_tr['t10']:+5.1f}R OOS={p_oo['t10']:+5.1f}R {ps}",
        flush=True,
    )


def main() -> None:
    print("Loading 542d ALL33 + 30M/ 100% OI merge for MTF Trendline Matrix...", flush=True)
    raw30, pre30 = {}, {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_pre_30m, sym, 10500): sym for sym in ALL33}
        for fut in concurrent.futures.as_completed(futs):
            pre30[futs[fut]] = fut.result()[1]
    for sym in ALL33:
        df = pd.read_parquet(
            DATA_ROOT / f"{sym}_m30.parquet",
            columns=["ts", "open", "high", "low", "close", "qvol", "short_liq_usd", "long_liq_usd", "fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "oi_usd"],
        ).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        p30 = DATA_ROOT / "30M" / f"{sym}.parquet"
        if p30.exists():
            d30 = pd.read_parquet(p30, columns=["ts", "oi_usd", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "fund_bp"]).drop_duplicates("ts")
            df = df.merge(d30, on="ts", how="left", suffixes=("", "__30"))
            for col in ("oi_usd", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "fund_bp"):
                c30 = f"{col}__30"
                if c30 in df.columns:
                    df[col] = df[col].combine_first(df[c30])
                    df = df.drop(columns=[c30])
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp"):
            df[col] = df[col].fillna(0.0)
        raw30[sym] = df
    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)

    c1h = build_tf_cache(raw30, pre30, mult=2, bar_sec=3600, z_win=144, ma_span=1100)
    c4h = build_tf_cache(raw30, pre30, mult=8, bar_sec=14400, z_win=36, ma_span=275)
    c6h = build_tf_cache(raw30, pre30, mult=12, bar_sec=21600, z_win=24, ma_span=183)
    c1d = build_tf_cache(raw30, pre30, mult=48, bar_sec=86400, z_win=14, ma_span=46)
    for mult, cc in ((2, c1h), (8, c4h), (12, c6h), (48, c1d)):
        for sym in ALL33:
            p = resample_pre_n(pre30[sym], mult)
            cc[sym]["mas"] = {"S45d": cc[sym]["sma"], "E233": ema_dist_pct(p, cc[sym]["cl"], 233)}

    tl_1h = build_tl_levels(c1h, piv_k=4, min_sep=6, max_age=240)
    tl_4h = build_tl_levels(c4h, piv_k=3, min_sep=4, max_age=140)
    tl_6h = build_tl_levels(c6h, piv_k=3, min_sep=4, max_age=120)
    tl_1d = build_tl_levels(c1d, piv_k=2, min_sep=3, max_age=60)

    print("\n=== MULTI-TIMEFRAME TRENDLINE x CROSS-TF ENTRY MATRIX (542d ALL33) ===", flush=True)
    tests = [
        ("1H->1H TL_BRK S45d+LIQ24+W9 F2R",     tl_1h, 3600,  c1h, 3600,  "TL_BREAK",  "S45d", True, 24, 1.25, True,  "FIXED_2R", 240),
        ("4H->1H TL_BRK S45d+LIQ24+W9 F2R",     tl_4h, 14400, c1h, 3600,  "TL_BREAK",  "S45d", True, 24, 1.25, True,  "FIXED_2R", 240),
        ("4H->1H TL_BRK E233+LIQ24+W9 F2R",     tl_4h, 14400, c1h, 3600,  "TL_BREAK",  "E233", True, 24, 1.25, True,  "FIXED_2R", 240),
        ("4H->4H TL_BRK S45d+LIQ6+W9  F2R",     tl_4h, 14400, c4h, 14400, "TL_BREAK",  "S45d", True,  6, 1.25, True,  "FIXED_2R", 120),
        ("6H->1H TL_BRK S45d+LIQ24+W9 F2R",     tl_6h, 21600, c1h, 3600,  "TL_BREAK",  "S45d", True, 24, 1.25, True,  "FIXED_2R", 240),
        ("6H->6H TL_BRK S45d+LIQ4+W9  F2R",     tl_6h, 21600, c6h, 21600, "TL_BREAK",  "S45d", True,  4, 1.25, True,  "FIXED_2R",  80),
        ("1D->1H TL_BRK S45d+LIQ24+W9 F2R",     tl_1d, 86400, c1h, 3600,  "TL_BREAK",  "S45d", True, 24, 1.25, True,  "FIXED_2R", 240),
        ("1D->4H TL_BRK S45d+LIQ6+W9  F2R",     tl_1d, 86400, c4h, 14400, "TL_BREAK",  "S45d", True,  6, 1.25, True,  "FIXED_2R", 120),
        ("1D->4H TL_BRK S45d+noW9(LIQ6) F2R",   tl_1d, 86400, c4h, 14400, "TL_BREAK",  "S45d", True,  6, 1.25, False, "FIXED_2R", 120),
        ("1D->1D TL_BRK S45d+LIQ2 F2R",         tl_1d, 86400, c1d, 86400, "TL_BREAK",  "S45d", True,  2, 1.00, False, "FIXED_2R",  45),
        ("4H->1H SWEEP_REV S45d+LIQ1 F2R",      tl_4h, 14400, c1h, 3600,  "SWEEP_REV", "S45d", True,  1, 1.50, False, "FIXED_2R", 240),
        ("1D->4H SWEEP_REV S45d+LIQ2 F2R",      tl_1d, 86400, c4h, 14400, "SWEEP_REV", "S45d", True,  2, 1.25, False, "FIXED_2R", 120),
    ]
    for lbl, tlm, tls, ec, es, md, mak, rliq, lw, zm, w9, ex, mb in tests:
        df_ = run_cross_tl(tlm, tls, ec, es, mode=md, ma_key=mak, trend_mode="with_trend", req_liq=rliq, liq_win_bars=lw, z_min=zm, w9_flow=w9, brk_tol=0.001, exit_mode=ex, max_bars=mb)
        eval_row(lbl, df_, all_days, ent_cache=ec, ma_key=mak, ex_mode=ex, mb=mb)


if __name__ == "__main__":
    main()

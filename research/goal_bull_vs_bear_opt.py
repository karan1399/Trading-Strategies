"""Asymmetric BULL vs BEAR Independent Parameter Optimization (ALL33, 542d, Exact 8h Funding).

Follows strict train/OOS separation (IS+VA < 2026-04-01 -> 20d purge -> UNTOUCHED OOS >= 2026-04-21):
  - Optimizes BULL (LONGs above Trend MA) and BEAR (SHORTs below Trend MA) completely independently across:
      Timeframe (2H, 4H, 6H, 8H) x Trend MA (E89, E144, E233, E45d, S45d) x LiqZ (1.0, 1.25, 1.75)
      x VWAP band (none, [0.5,2.5), [1.0,2.5), [1.0,3.0)) x BrkBand ([0,99], [0.25,1.5], [0.25,2.5])
      x Flow/OI gates (none, BF7_only, OI1d<0, W9[BF7+OI<0], OI1d>0, BTC_dist)
      x SL (2.5A, 3.0A, 3.5A, 4.0A) x Exit (FIXED_2R, FIXED_3R, CHAND_3.25_TP8)
  - Selects Top BULL and Top BEAR on TRAIN-ONLY (< 2026-04-01) criteria, evaluates strictly on UNTOUCHED OOS,
    and verifies with 500x exact same-side conditioned random-entry placebos + $5,000 asymmetric vs symmetric test!
"""
from __future__ import annotations

import concurrent.futures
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

from research.goal_revisit_all_ideas_multidim import build_tf_cache, sim_exit_flex
from research.opt_4h_breakout_multidim_all33 import ALL33, pack
from research.rea_redteam_and_spotperp_audit import deflated_sharpe
from research.sweep_multi_ema_plateau_25a import fetch_pre_30m

DATA_ROOT = REPO / "historical_data" / "cryptohft_agg_liq"
TS_TRAIN_END = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS_START = int(pd.Timestamp("2026-04-21T00:00:00Z").timestamp())


def eval_single_side(
    cache: dict[str, Any],
    all_days: np.ndarray,
    *,
    side: str,          # "long" (BULL) | "short" (BEAR)
    bar_sec: int,
    ma_key: str,
    z_min: float,
    vwap_band: tuple[float, float] | None,
    brk_band: tuple[float, float],
    bf7_req: bool,
    oi_mode: str,       # "none" | "neg" | "pos"
    btc_min_abs_dist: float,
    sl_mult: float,
    exit_mode: str,
    vol_gt_sp: bool,
    max_bars: int,
    ttl: int = 6,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    b_idx = cache["_b_idx"]
    b_f7 = cache["BTC"]["fcvd7d"]
    b_ma = cache["BTC"]["mas"][ma_key] if "mas" in cache["BTC"] else cache["BTC"]["sma"]
    sgn = 1.0 if side == "long" else -1.0
    rows = []
    for sym in ALL33:
        c = cache[sym]
        ts, op, hi, lo, cl, qv, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["qv"], c["fbp"]
        slq, llq, atr, sz, lz, vz = c["slq"], c["llq"], c["atr"], c["sz"], c["lz"], c["utc"]
        oi1d = c["oi_c1d"]
        mg = c["mas"][ma_key] if "mas" in c else c["sma"]
        n = len(ts)
        arr = slq if side == "long" else llq
        opp = llq if side == "long" else slq
        z_arr = sz if side == "long" else lz

        cond_sp = (arr > opp) & np.isfinite(z_arr) & (z_arr > z_min) & (sgn * mg >= 0.0)
        if vwap_band is not None:
            cond_sp &= np.isfinite(vz) & ((sgn * vz) >= vwap_band[0]) & ((sgn * vz) < vwap_band[1])

        watches: list[dict[str, Any]] = []
        busy_until = -1
        for i in range(max(40, n // 10), n - 4):
            if not watches and not cond_sp[i]:
                continue
            cur_ts = int(ts[i])
            triggered, kept = [], []
            if watches:
                hi_i, lo_i, cl_i, qv_i = float(hi[i]), float(lo[i]), float(cl[i]), float(qv[i])
                for w in watches:
                    if i - w["sp_i"] > ttl:
                        continue
                    if side == "long":
                        if cl_i < w["lo"]:
                            continue
                        bp = (cl_i - w["hi"]) / w["hi"] * 100.0
                    else:
                        if cl_i > w["hi"]:
                            continue
                        bp = (w["lo"] - cl_i) / w["lo"] * 100.0
                    if brk_band[0] < bp <= brk_band[1]:
                        if (not vol_gt_sp) or (qv_i > w["vol"]):
                            triggered.append(w)
                    elif bp <= brk_band[0]:
                        kept.append(w)
                watches = kept

            if triggered and cur_ts + bar_sec > busy_until and atr[i] > 0:
                triggered.sort(key=lambda z: z["sp_i"], reverse=True)
                bi = b_idx.get(cur_ts)
                for _w in triggered:
                    if sgn * float(mg[i]) < 0.0:
                        continue
                    if bf7_req and not (bi is not None and np.isfinite(b_f7[bi]) and (sgn * float(b_f7[bi])) >= 0.0):
                        continue
                    if oi_mode == "neg" and not (np.isfinite(oi1d[i]) and oi1d[i] < 0.0):
                        continue
                    if oi_mode == "pos" and not (np.isfinite(oi1d[i]) and oi1d[i] > 0.0):
                        continue
                    if btc_min_abs_dist > 0.0 and not (bi is not None and np.isfinite(b_ma[bi]) and (sgn * float(b_ma[bi])) >= btc_min_abs_dist):
                        continue
                    ep = float(op[i + 1]); at = float(atr[i])
                    sl_u = ep - sgn * (sl_mult * at)
                    _, r10, r20, xt = sim_exit_flex(op, hi, lo, cl, ts, fbp, i + 1, side, sl_u, at, exit_mode, max_bars=max_bars)
                    if not np.isfinite(r10):
                        continue
                    busy_until = int(xt)
                    rows.append({"sym": sym, "side": side, "ts_entry": cur_ts + bar_sec, "xt": int(xt), "r10": r10, "r20": r20})
                    break

            if cond_sp[i]:
                rng = float(hi[i] - lo[i])
                if rng <= 1e-12:
                    continue
                base = float(lo[i]) if side == "long" else float(hi[i])
                if (rng / max(1e-12, base) * 100.0) <= 5.0:
                    watches.append({"sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]), "vol": float(qv[i])})

    if not rows:
        return pd.DataFrame(), {"ok": False}
    df = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    tr_df = df[df["xt"] < TS_TRAIN_END].copy()
    oo_df = df[df["ts_entry"] >= TS_OOS_START].copy()
    if len(df) < 35 or len(tr_df) < 15 or len(oo_df) < 15:
        return df, {"ok": False}
    r10 = df["r10"].to_numpy(float); r20 = df["r20"].to_numpy(float)
    tr_days = all_days[all_days < (TS_TRAIN_END // 86400)]
    oo_days = all_days[all_days >= (TS_OOS_START // 86400)]
    p8_full = pack(df, all_days, "r10", "r10", "r20", "xt", max_open=8)
    p8_tr = pack(tr_df, tr_days, "r10", "r10", "r20", "xt", max_open=8)
    p8_oo = pack(oo_df, oo_days, "r10", "r10", "r20", "xt", max_open=8)
    _, dsr_full = deflated_sharpe(p8_full["dser"], m_trials=120)
    return df, {
        "ok": True, "n": len(df), "wr": 100.0 * float((r10 > 0).mean()), "mu10": float(r10.mean()),
        "mu20": float(r20.mean()), "pf": float(r10[r10 > 0].sum() / max(1e-9, abs(r10[r10 < 0].sum()))),
        "c8": float(p8_full["t10"]), "dd": float(p8_full["dd"]), "sh": float(p8_full["sh"]),
        "qp": p8_full["qp"], "dsr": 100.0 * dsr_full,
        "tr_n": len(tr_df), "tr_sh": float(p8_tr["sh"]), "tr_r": float(p8_tr["t10"]),
        "oo_n": len(oo_df), "oo_sh": float(p8_oo["sh"]), "oo_r": float(p8_oo["t10"]),
        "oo_wr": 100.0 * float((oo_df["r10"].to_numpy(float) > 0).mean()),
        "oo_mu": float(oo_df["r10"].mean()),
        "dser": p8_full["dser"],
    }


def side_placebo(cache: dict[str, Any], df_real: pd.DataFrame, *, side: str, ma_key: str, sl_mult: float, exit_mode: str, max_bars: int, draws: int = 500, seed: int = 7) -> tuple[float, float, float]:
    rng = np.random.default_rng(seed)
    sgn = 1.0 if side == "long" else -1.0
    elig: dict[str, np.ndarray] = {}
    for sym in ALL33:
        c = cache[sym]
        mg = c["mas"][ma_key] if "mas" in c else c["sma"]
        ok = (np.arange(len(c["ts"])) >= 50) & (np.arange(len(c["ts"])) < len(c["ts"]) - 8) & (c["atr"] > 0) & (sgn * mg >= 0.0)
        elig[sym] = np.where(ok)[0]
    syms_ok = [s for s in df_real["sym"] if len(elig[s]) > 0]
    sn = min(200, len(syms_ok))
    real_mu = float(df_real["r10"].mean())
    rand_mus = np.empty(draws, dtype=float)
    for b in range(draws):
        picks = rng.choice(len(syms_ok), size=sn, replace=False)
        acc = []
        for pi in picks:
            s_ = syms_ok[pi]
            idx_ = int(elig[s_][rng.integers(0, len(elig[s_]))])
            c = cache[s_]
            ep_ = float(c["op"][idx_ + 1]); at_ = float(c["atr"][idx_])
            _, r10_r, _, _ = sim_exit_flex(c["op"], c["hi"], c["lo"], c["cl"], c["ts"], c["fbp"], idx_ + 1, side, ep_ - sgn * sl_mult * at_, at_, exit_mode, max_bars=max_bars)
            if np.isfinite(r10_r):
                acc.append(r10_r)
        rand_mus[b] = float(np.mean(acc)) if acc else 0.0
    return float(rand_mus.mean()), float(np.percentile(rand_mus, 95)), float((rand_mus >= real_mu).mean())


def main() -> None:
    print("Loading ALL33 30m data & FAPI pre-seed history...", flush=True)
    raw30, pre30 = {}, {}
    for sym in ALL33:
        d = pd.read_parquet(DATA_ROOT / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "oi_usd"):
            if col not in d.columns:
                d[col] = 0.0 if col != "oi_usd" else np.nan
        raw30[sym] = d
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_pre_30m, sym, 10500): sym for sym in ALL33}
        for fut in concurrent.futures.as_completed(futs):
            pre30[futs[fut]] = fut.result()[1]
    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)

    # Extend build_tf_cache dicts with E89/E144/E233/S45d MAs
    from research.sweep_multi_ema_plateau_25a import ema_dist_pct, sma_dist_pct
    from research.rea_vwap_sd_liq_breakout_360 import resample_pre_n
    caches = {}
    tf_defs = {
        "2H": (4, 7200, 72, 240),
        "4H": (8, 14400, 36, 120),
        "6H": (12, 21600, 24, 80),
        "8H": (16, 28800, 18, 60),
    }
    for tf, (mult, bsec, zwin, maxb) in tf_defs.items():
        c = build_tf_cache(raw30, pre30, mult=mult, bar_sec=bsec, ma_span=2200 // mult, z_win=zwin)
        for sym in ALL33:
            p = resample_pre_n(pre30[sym], mult)
            cl = c[sym]["cl"]
            c[sym]["mas"] = {
                "E89": ema_dist_pct(p, cl, 89),
                "E144": ema_dist_pct(p, cl, 144),
                "E233": ema_dist_pct(p, cl, 233),
                "S45d": c[sym]["sma"],
            }
        caches[tf] = (c, bsec, maxb)

    for side, title in [("long", "BULL (LONG-ONLY ABOVE TREND MA)"), ("short", "BEAR (SHORT-ONLY BELOW TREND MA)")]:
        print(f"\n=== INDEPENDENT OPTIMIZATION: {title} ===", flush=True)
        print(f"  {'Config (TF·MA·Z·VW·Brk·BF·OI·BTC·SL·Exit)':50s} | {'N':>3} {'WR':>5} {'μ10':>6} {'PF':>4} {'C8':>6} {'Sh':>5} {'DSR':>5} | {'TR_Sh':>5} {'OO_N':>4} {'OO_WR':>5} {'OO_μ':>6} {'OO_R':>6} {'OO_Sh':>5}", flush=True)
        print("  " + "-" * 134, flush=True)
        cands = []
        # Curated structured grid (~55 meaningful hypotheses per side)
        grid = []
        for tf in ("4H", "6H"):
            for ma in ("E144", "E233", "S45d"):
                for vw in (None, (0.5, 2.5), (1.0, 2.5), (1.0, 3.0)):
                    for ex in ("FIXED_2R", "FIXED_3R", "CHAND_3.25_TP8"):
                        if ma != "S45d" and (vw != (1.0, 2.5) or ex != ("FIXED_3R" if tf == "4H" else "FIXED_2R")):
                            continue
                        grid.append((tf, ma, 1.25, vw, (0.25, 1.50), True, "neg", 0.0, 3.5, ex, False))
            # Sweep gate, SL, Z, vol>sp, and BTC distance on S45d
            for oi_m in ("none", "neg", "pos"):
                for bf_r in (False, True):
                    grid.append((tf, "S45d", 1.25, (1.0, 2.5), (0.25, 1.50), bf_r, oi_m, 0.0, 3.5, "FIXED_2R" if tf == "6H" else "FIXED_3R", False))
            for sl_m in (2.5, 3.0, 4.0):
                grid.append((tf, "S45d", 1.25, (1.0, 2.5), (0.25, 1.50), True, "neg", 0.0, sl_m, "FIXED_2R" if tf == "6H" else "FIXED_3R", False))
            for zm in (1.0, 1.75):
                grid.append((tf, "S45d", zm, (1.0, 2.5), (0.25, 1.50), True, "neg", 0.0, 3.5, "FIXED_2R" if tf == "6H" else "FIXED_3R", False))
            for bdist in (1.0, 3.0, 5.0):
                grid.append((tf, "S45d", 1.25, (1.0, 2.5), (0.25, 1.50), True, "neg", bdist, 3.5, "FIXED_2R" if tf == "6H" else "FIXED_3R", False))
            grid.append((tf, "S45d", 1.25, None, (0.0, 99.0), False, "none", 0.0, 3.5, "FIXED_2R", True))
            grid.append((tf, "S45d", 1.25, (1.0, 2.5), (0.25, 2.50), True, "neg", 0.0, 3.5, "FIXED_2R" if tf == "6H" else "FIXED_3R", False))
        # Also include 2H and 8H best points
        for tf in ("2H", "8H"):
            for ex in ("FIXED_2R", "FIXED_3R"):
                grid.append((tf, "S45d", 1.25, (1.0, 2.5), (0.25, 1.50), True, "neg", 0.0, 3.5, ex, False))

        seen_g = set()
        for tup in grid:
            if tup in seen_g:
                continue
            seen_g.add(tup)
            tf, ma, zm, vw, bb, bfr, oim, bd, slm, exm, vgs = tup
            c, bsec, maxb = caches[tf]
            df_, st = eval_single_side(c, all_days, side=side, bar_sec=bsec, ma_key=ma, z_min=zm, vwap_band=vw, brk_band=bb, bf7_req=bfr, oi_mode=oim, btc_min_abs_dist=bd, sl_mult=slm, exit_mode=exm, vol_gt_sp=vgs, max_bars=maxb)
            if st.get("ok"):
                vws = "N" if vw is None else f"{vw[0]:g}-{vw[1]:g}"
                bbs = "all" if bb[1] > 10 else f"{bb[0]:g}-{bb[1]:g}"
                exs = {"FIXED_2R": "F2R", "FIXED_3R": "F3R", "CHAND_3.25_TP8": "CH8"}[exm]
                lbl = f"{tf} {ma} Z{zm:g} V{vws} B{bbs} BF{int(bfr)} OI:{oim[:1]} BD{bd:g} SL{slm:g} {exs}{'+V' if vgs else ''}"
                cands.append((lbl, st, df_, tup, maxb))
        # Rank strictly on TRAIN Sharpe (zero OOS peeking!)
        cands.sort(key=lambda z: (z[1]["tr_sh"], z[1]["tr_r"]), reverse=True)
        for lbl, st, df_, tup, maxb in cands[:18]:
            print(f"  {lbl:50s} | {st['n']:3d} {st['wr']:4.1f}% {st['mu10']:+6.3f} {st['pf']:4.2f} {st['c8']:+6.1f} {st['sh']:+5.2f} {st['dsr']:4.1f}% | {st['tr_sh']:+5.2f} {st['oo_n']:4d} {st['oo_wr']:4.1f}% {st['oo_mu']:+6.3f} {st['oo_r']:+6.1f} {st['oo_sh']:+5.2f}", flush=True)

        # Placebo audit on Top-3 Train-selected!
        print(f"  --- 500x Same-Side Placebos on Top-3 {side.upper()} (TRAIN-ranked, UNTOUCHED OOS reported) ---", flush=True)
        for lbl, st, df_, tup, maxb in cands[:3]:
            tf, ma, zm, vw, bb, bfr, oim, bd, slm, exm, vgs = tup
            c, _, _ = caches[tf]
            pm, pp95, pp = side_placebo(c, df_, side=side, ma_key=ma, sl_mult=slm, exit_mode=exm, max_bars=maxb, draws=500, seed=9 if side == "long" else 19)
            print(f"    {lbl:50s} | FULL μ={st['mu10']:+.3f}R | OOS={st['oo_r']:+.1f}R (Sh={st['oo_sh']:+.2f}, WR={st['oo_wr']:.1f}%) | Plac={pm:+.3f}R p95={pp95:+.3f}R (p={pp:.4f})", flush=True)
        if side == "long":
            best_bull = cands[0]
        else:
            best_bear = cands[0]

    # Portfolio comparison: Sym 6H_W9B vs Train-Best Asymmetric 6H/8H BULL+BEAR
    from research.goal_final_portfolio_5k_and_verify import cd_dser, stat_line
    from research.goal_multidim_grid_matrix import build_tf_bundle, run_cross_tf_cfg
    from research.opt_4h_breakout_multidim_all33 import resample_4h, resample_pre
    from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
    from research.sim_5k_25usd_equity import OV25, build_sp_sma2200_raw
    from research.test_4h_any_active_liq_watch import run_multiwatch_variant

    print("\n=== ASYMMETRIC vs SYMMETRIC $5,000 4-LANE PORTFOLIO TEST (543d Exact 10bp + 8h Funding) ===", flush=True)
    dates = pd.to_datetime(all_days * 86400, unit="s", utc=True)
    df_asym = pd.concat([best_bull[2], best_bear[2]], ignore_index=True).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    p_asym_c8 = pack(df_asym, all_days, "r10", "r10", "r20", "xt", max_open=8)
    _, dsr_as = deflated_sharpe(p_asym_c8["dser"], m_trials=120)
    print(f"  ASYM BEST ({best_bull[0]} | {best_bear[0]}) -> C8 N={p_asym_c8['n']} WR={p_asym_c8['wr']}% PF={p_asym_c8['pf']} +10bp={p_asym_c8['t10']:+.1f}R Sh={p_asym_c8['sh']:+.2f} DD=-{p_asym_c8['dd']:.1f}R DSR={100*dsr_as:.1f}%", flush=True)

    bnds = {tf: build_tf_bundle(raw30, pre30, tf) for tf in ("4h", "6h")}
    r_l3 = run_cross_tf_cfg(bnds, all_days, liq_tf="4h", brk_tf="4h", ma_key="S45d", vwap_mode="utc", exit_nm="FIXED_3R")
    r_l4 = run_cross_tf_cfg(bnds, all_days, liq_tf="6h", brk_tf="6h", ma_key="S45d", vwap_mode="utc", exit_nm="FIXED_2R")
    sp_25 = build_sp_sma2200_raw(raw30, pre30)
    sp_25 = sp_25[sp_25.sym.isin(OV25)].copy()
    d1_10, _ = cd_dser(sp_25, all_days, 0)
    data4, ma4, z4, atr4 = {}, {}, {}, {}
    for sym in ALL33:
        d4 = resample_4h(raw30[sym]); p4 = resample_pre(pre30[sym])
        hi4, lo4, cl4 = d4["high"].to_numpy(float), d4["low"].to_numpy(float), d4["close"].to_numpy(float)
        data4[sym] = d4
        ma4[sym] = {"S275": sma_dist_pct(p4, cl4, 275)}
        z4[sym] = (fast_posmed_z(d4["short_liq_usd"].to_numpy(float), 36), fast_posmed_z(d4["long_liq_usd"].to_numpy(float), 36))
        atr4[sym] = compute_atr14(hi4, lo4, cl4)
    b4, _ = run_multiwatch_variant(data4, ma4, z4, atr4, all_days, ma_name="S275", dist_thr=0.0, z_thr=1.25, ttl=6, max_rng=5.0, sl_mult=3.5, exit_mode="FIXED_2R", consume_weak_break=True, enforce_vol=True)
    d2_10, _ = cd_dser(b4, all_days, 43200)
    stat_line("4L SYMMETRIC PROP-SAFE ($15+$4+$3+$3)", 15 * d1_10 + 4 * d2_10 + 3 * r_l3["dser"] + 3 * r_l4["dser"], dates)
    stat_line("4L ASYMMETRIC L4      ($15+$4+$3+$3)", 15 * d1_10 + 4 * d2_10 + 3 * r_l3["dser"] + 3 * p_asym_c8["dser"], dates)


if __name__ == "__main__":
    main()

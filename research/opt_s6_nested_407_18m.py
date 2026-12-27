"""Exhaustive 18M (546d) 407-Asset Optimization for Strategy 6 (NEST-4H1H) + 6-Lane Prop MC."""
from __future__ import annotations

import concurrent.futures
import json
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

from research.exhaustive_all5_407_opt import (
    DATA_ROOT,
    TS_OOS_START,
    TS_TRAIN_END,
    UNI_PATH,
    _apply_c8_rows,
    _placebo_same_regime,
    load_full_407_universe,
    run_l5_tl_and_sweep,
    sim_prop_rules,
)
from research.goal_opt_all4_multiclass import run_brk, run_s1
from research.goal_revisit_all_ideas_multidim import sim_exit_flex
from research.opt_4h_breakout_multidim_all33 import ALL33
from research.sim_5k_25usd_equity import OV25
from research.test_l5_all404_mtf import _prep_tl

OUT_JSON = REPO / "research" / "opt_s6_nested_results.json"


def build_tl_1h(syms: list[str], c1: dict[str, Any]) -> dict[str, dict[str, np.ndarray]]:
    def _one(sym: str) -> tuple[str, dict[str, np.ndarray]]:
        c = c1[sym]
        df = pd.DataFrame({"ts": c["ts"], "high": c["hi"], "low": c["lo"], "close": c["cl"]})
        return sym, _prep_tl(df, 3, 4, 140)

    out: dict[str, dict[str, np.ndarray]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        for sym, res in ex.map(_one, syms):
            out[sym] = res
    return out


def run_s6_nested(
    tls_all: dict[str, Any], tl_1h: dict[str, dict[str, np.ndarray]],
    out_key: str, out_sec: int, inn_key: str, inn_sec: int,
    ent_cache: dict[str, Any], ent_sec: int, syms: list[str], *,
    sides: tuple[str, ...], ma_key: str, trend_mode: str, steep_mult: float,
    req_liq: bool, liq_win: int, z_min: float, w9_flow: bool, oi_neg: bool,
    vol_mult: float, sl_mult: float, exit_mode: str, max_bars: int,
    norm_slope_4x: bool = False, e4_cache: dict[str, Any] | None = None,
    require_e4_slope: bool = False, long_prem24_min: float | None = None,
) -> pd.DataFrame:
    b_idx = ent_cache["_b_idx"]
    b_f7 = ent_cache["BTC"]["f7"]
    slope_div = (float(out_sec) / float(inn_sec)) if norm_slope_4x else 1.0
    rows = []
    for sym in syms:
        tout = tls_all[sym][out_key]
        tinn = tl_1h[sym] if inn_key == "tl_1h" else tls_all[sym][inn_key]
        c = ent_cache[sym]
        ts, op, hi, lo, cl, qv, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["qv"], c["fbp"]
        n = len(ts)
        if n < 65:
            continue
        atr, sz, lz, oi1d, medv = c["atr"], c["sz"], c["lz"], c["oi1d"], c["medv20"]
        qv24_a = c.get("qvol24")
        prem24_a = c.get("prem24")
        e4_c = e4_cache.get(sym) if (require_e4_slope and e4_cache is not None) else None
        e4_cl = (e4_c["ts"] + 14400) if e4_c is not None else None
        e4_val = (e4_c["cl"] / (1.0 + e4_c["ma"]["EMA233"] / 100.0)) if e4_c is not None else None
        mg = c["ma"][ma_key] if ma_key else None
        out_cl = tout["ts"] + out_sec
        inn_cl = tinn["ts"] + inn_sec

        ko_a = np.searchsorted(out_cl, ts + ent_sec, side="right") - 1
        ki_a = np.searchsorted(inn_cl, ts + ent_sec, side="right") - 1
        kip_a = np.searchsorted(inn_cl, ts, side="right") - 1
        valid = (np.arange(n) >= 60) & (np.arange(n) < n - 4) & (ko_a >= 1) & (ki_a >= 1) & (kip_a >= 0) & (atr > 0) & np.isfinite(atr)
        if mg is not None:
            valid &= np.isfinite(mg)

        ko_s = np.maximum(0, ko_a); ki_s = np.maximum(0, ki_a); kip_s = np.maximum(0, kip_a)
        uo, lo_, so_h, so_l = tout["u"][ko_s], tout["l"][ko_s], tout["s_hi"][ko_s], tout["s_lo"][ko_s]
        ui, li, si_h, si_l = tinn["u"][ki_s], tinn["l"][ki_s], tinn["s_hi"][ki_s], tinn["s_lo"][ki_s]
        uip, lip = tinn["u"][kip_s], tinn["l"][kip_s]
        valid &= np.isfinite(uo) & np.isfinite(lo_) & np.isfinite(ui) & np.isfinite(li) & np.isfinite(uip) & np.isfinite(lip)
        valid &= (li > lo_ * 0.995) & (ui < uo * 1.005)

        cl_prev = np.roll(cl, 1); cl_prev[0] = cl[0]
        short_m = (
            valid & ("short" in sides) & (si_l > 0) & (si_l >= steep_mult * np.maximum(0.01 / slope_div, np.abs(so_l) / slope_div))
            & (cl < li * 0.999) & (cl_prev >= lip * 0.999) & (cl < uo)
        )
        long_m = (
            valid & ("long" in sides) & (si_h < 0) & (np.abs(si_h) >= steep_mult * np.maximum(0.01 / slope_div, np.abs(so_h) / slope_div))
            & (cl > ui * 1.001) & (cl_prev <= uip * 1.001) & (cl > lo_)
        )
        if short_m.any():
            long_m &= ~short_m
        cand_idx = np.flatnonzero(short_m | long_m)
        for i in cand_idx:
            cur_ts = int(ts[i])
            cur_cl = cur_ts + ent_sec
            fire = "short" if short_m[i] else "long"
            sgn = 1.0 if fire == "long" else -1.0
            if trend_mode == "with_trend" and mg is not None and sgn * float(mg[i]) < 0.0:
                continue
            if require_e4_slope and e4_cl is not None and e4_val is not None:
                k4 = int(np.searchsorted(e4_cl, cur_cl, side="right")) - 1
                if k4 < 3 or not (np.isfinite(e4_val[k4]) and np.isfinite(e4_val[k4 - 3])):
                    continue
                if sgn * (float(e4_val[k4]) - float(e4_val[k4 - 3])) <= 0.0:
                    continue
            if fire == "long" and long_prem24_min is not None:
                if prem24_a is None or not np.isfinite(prem24_a[i]) or float(prem24_a[i]) < long_prem24_min:
                    continue
            if vol_mult > 0 and not (np.isfinite(medv[i]) and medv[i] > 0 and qv[i] > vol_mult * medv[i]):
                continue
            if oi_neg and (not np.isfinite(oi1d[i]) or oi1d[i] >= 0.0):
                continue
            if w9_flow:
                bi = b_idx.get(cur_ts)
                if bi is None or not np.isfinite(b_f7[bi]) or sgn * float(b_f7[bi]) < 0.0:
                    continue
                if not (np.isfinite(oi1d[i]) and oi1d[i] < 0.0):
                    continue
            if req_liq:
                j0 = max(0, i - liq_win + 1)
                mxz = max(float(np.nanmax(sz[j0:i + 1])), float(np.nanmax(lz[j0:i + 1])))
                if not (np.isfinite(mxz) and mxz > z_min):
                    continue

            ep = float(op[i + 1])
            at = float(atr[i])
            if not np.isfinite(ep) or ep <= 0:
                continue
            _, r10, r20, xt = sim_exit_flex(op, hi, lo, cl, ts, fbp, i + 1, fire, ep - sgn * sl_mult * at, at, exit_mode, max_bars=max_bars)
            if np.isfinite(r10):
                qv24 = float(qv24_a[i]) if qv24_a is not None and np.isfinite(qv24_a[i]) else 0.0
                rows.append({"sym": sym, "asset_class": c["ac"], "side": fire, "ts_entry": cur_cl, "xt": int(xt), "r10": float(r10), "r20": float(r20), "qvol24": qv24, "entry_px": ep, "sl_px": ep - sgn * sl_mult * at, "atr": at, "exit_mode": exit_mode})
    return pd.DataFrame(rows)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    uni = json.loads(UNI_PATH.read_text(encoding="utf-8"))["assets"]
    c30, c1, c4, c6, tls = load_full_407_universe(uni)
    all_syms = sorted(k for k in c4 if k != "_b_idx")
    crypto_syms = [s for s in all_syms if c4[s]["ac"] == "CRYPTO"]
    tradfi_syms = [s for s in all_syms if c4[s]["ac"] in ("COMMODITY", "INDEX_EQUITY", "FOREX")]
    all33 = [s for s in ALL33 if s in c4]
    ov25 = [s for s in sorted(OV25) if s in c30]
    tl_1h = build_tl_1h(all_syms, c1)
    all_days = np.arange(int(c4["BTC"]["ts"].min() // 86400), int(c4["BTC"]["ts"].max() // 86400) + 1)

    print("=== STRATEGY 6 (NEST-4H1H) EXHAUSTIVE 18M (546d) 407-ASSET OPTIMIZATION ===", flush=True)
    specs = [
        ("L6 ALL33  4H->1H S1100 LIQ24+W9 F3R [LIVE]",    "tl_4h", 14400, "tl_1h", 3600, c1, 3600, all33,       ("long", "short"), "SMA1100", "with_trend", 1.5, True,  24, 1.25, True,  True,  0.00, 3.5, "FIXED_3R", 240),
        ("L6 CRY252 4H->1H S1100 LIQ24+W9 F3R",           "tl_4h", 14400, "tl_1h", 3600, c1, 3600, crypto_syms, ("long", "short"), "SMA1100", "with_trend", 1.5, True,  24, 1.25, True,  True,  0.00, 3.5, "FIXED_3R", 240),
        ("L6 CRY252 4H->1H S1100 LIQ24+W9 F2R",           "tl_4h", 14400, "tl_1h", 3600, c1, 3600, crypto_syms, ("long", "short"), "SMA1100", "with_trend", 1.5, True,  24, 1.25, True,  True,  0.00, 3.5, "FIXED_2R", 240),
        ("L6 CRY252 4H->1H S1100 LIQ24+W9 CH8",           "tl_4h", 14400, "tl_1h", 3600, c1, 3600, crypto_syms, ("long", "short"), "SMA1100", "with_trend", 1.5, True,  24, 1.25, True,  True,  0.00, 3.5, "CHAND8",   240),
        ("L6 CRY252 4H->1H E233  LIQ24+W9 F3R",           "tl_4h", 14400, "tl_1h", 3600, c1, 3600, crypto_syms, ("long", "short"), "EMA233",  "with_trend", 1.5, True,  24, 1.25, True,  True,  0.00, 3.5, "FIXED_3R", 240),
        ("L6 CRY252 4H->1H BEAR S1100 LIQ24+W9 F3R",      "tl_4h", 14400, "tl_1h", 3600, c1, 3600, crypto_syms, ("short",),        "SMA1100", "with_trend", 1.5, True,  24, 1.25, True,  True,  0.00, 3.5, "FIXED_3R", 240),
        ("L6 CRY252 4H->1H BULL S1100 LIQ24+W9 F3R",      "tl_4h", 14400, "tl_1h", 3600, c1, 3600, crypto_syms, ("long",),         "SMA1100", "with_trend", 1.5, True,  24, 1.25, True,  True,  0.00, 3.5, "FIXED_3R", 240),
        ("L6 CRY252 4H->1H S1100 LIQ12+W9 F3R",           "tl_4h", 14400, "tl_1h", 3600, c1, 3600, crypto_syms, ("long", "short"), "SMA1100", "with_trend", 1.5, True,  12, 1.25, True,  True,  0.00, 3.5, "FIXED_3R", 240),
        ("L6 CRY252 4H->1H S1100 LIQ24 OI<0 F3R",         "tl_4h", 14400, "tl_1h", 3600, c1, 3600, crypto_syms, ("long", "short"), "SMA1100", "with_trend", 1.5, True,  24, 1.25, False, True,  0.00, 3.5, "FIXED_3R", 240),
        ("L6 CRY252 4H->1H S1100 LIQ24 Z1.5+W9 F3R",      "tl_4h", 14400, "tl_1h", 3600, c1, 3600, crypto_syms, ("long", "short"), "SMA1100", "with_trend", 1.5, True,  24, 1.50, True,  True,  0.00, 3.5, "FIXED_3R", 240),
        ("L6 CRY252 1D->4H S275  LIQ6+W9  F3R",           "tl_1d", 86400, "tl_4h", 14400, c4, 14400, crypto_syms, ("long", "short"), "SMA275",  "with_trend", 1.5, True,   6, 1.25, True,  True,  0.00, 3.5, "FIXED_3R", 120),
        ("L6 CRY252 1D->1H S1100 LIQ24+W9 F3R",           "tl_1d", 86400, "tl_1h", 3600, c1, 3600, crypto_syms, ("long", "short"), "SMA1100", "with_trend", 1.5, True,  24, 1.25, True,  True,  0.00, 3.5, "FIXED_3R", 240),
        ("L6 TRD155 4H->1H S1100 Vol1.25+OI<0 F2R",       "tl_4h", 14400, "tl_1h", 3600, c1, 3600, tradfi_syms, ("long", "short"), "SMA1100", "with_trend", 1.5, False,  0, 0.00, False, True,  1.25, 3.5, "FIXED_2R", 240),
        ("L6 TRD155 4H->1H E233  Vol1.25 F2R",            "tl_4h", 14400, "tl_1h", 3600, c1, 3600, tradfi_syms, ("long", "short"), "EMA233",  "with_trend", 1.5, False,  0, 0.00, False, False, 1.25, 3.5, "FIXED_2R", 240),
        ("L6 ALL407 4H->1H S1100 Vol1.25+OI<0 F2R",       "tl_4h", 14400, "tl_1h", 3600, c1, 3600, all_syms,    ("long", "short"), "SMA1100", "with_trend", 1.5, False,  0, 0.00, False, True,  1.25, 3.5, "FIXED_2R", 240),
    ]

    results = []
    best_l6 = None
    placebo_cands = []
    for lbl, ok, os_, ik, is_, ec, es_, syms, sds, mak, trm, sm, rl, lw, zm, w9, oi, vm, slm, ex, mb in specs:
        df = run_s6_nested(
            tls, tl_1h, ok, os_, ik, is_, ec, es_, syms,
            sides=sds, ma_key=mak, trend_mode=trm, steep_mult=sm, req_liq=rl, liq_win=lw,
            z_min=zm, w9_flow=w9, oi_neg=oi, vol_mult=vm, sl_mult=slm, exit_mode=ex, max_bars=mb,
        )
        real, d10, d20, st = _apply_c8_rows(df, all_days, cd_sec=0, cap=8)
        if st.get("ok"):
            print(f"  {lbl:44s} | N={st['n']:4d} WR={st['wr']:4.1f}% PF={st['pf']:4.2f} C8={st['c8_10']:+6.1f}R 20bp={st['c8_20']:+6.1f}R DD={st['dd']:+5.1f}R Sh={st['sh']:+4.2f} | IS={st['is_r']:+5.1f}R OOS={st['oo_r']:+5.1f}R(Sh={st['oo_sh']:+.2f})", flush=True)
            row = {**st, "lbl": lbl}
            results.append(row)
            if ("[LIVE]" in lbl) or ("1D->" in lbl and st["oo_r"] > 0) or ("TRD155" in lbl and st["c8_20"] > 0):
                placebo_cands.append((lbl, ec, df, mak, ex, mb))
            if best_l6 is None or st["c8_20"] > best_l6[3]["c8_20"]:
                best_l6 = (real, d10, d20, {**st, "lbl": lbl})
                best_l6_meta = (lbl, ec, df, mak, ex, mb)

    placebos = {}
    if best_l6 is not None and all(x[0] != best_l6_meta[0] for x in placebo_cands):
        placebo_cands.append(best_l6_meta)
    print("\n=== 500x SAME-REGIME PLACEBO TESTS (KEY L6 CONFIGS) ===", flush=True)
    for lbl, ec, df, mak, ex, mb in placebo_cands:
        pm, pp95, pp = _placebo_same_regime(ec, df, ma_key=mak, exit_mode=ex, max_bars=mb, draws=500)
        placebos[lbl] = {"pm": round(pm, 3), "pp95": round(pp95, 3), "p": round(pp, 4)}
        print(f"  {lbl:44s} -> rand={pm:+.3f}R p95={pp95:+.3f}R (p={pp:.4f})", flush=True)

    # Recompute exact L1..L5 winners on same 407 universe for 6x6 correlation + BF 6L MC
    l1_df = pd.concat([
        run_s1(c30, ov25, side="short", ma_key="s2200", b_thr=0.0, a_thr=0.0, z_min=1.75, oi_gate="default", spot_req=True, cd_sec=43200, exit_mode="CHAND8"),
        run_s1(c30, ov25, side="long",  ma_key="s2200", b_thr=0.0, a_thr=0.0, z_min=1.75, oi_gate="default", spot_req=True, cd_sec=43200, exit_mode="CHAND8"),
    ], ignore_index=True)
    _, d_l1, _, _ = _apply_c8_rows(l1_df, all_days, cd_sec=43200, cap=8)
    _, d_l2, _, _ = _apply_c8_rows(run_brk(c4, crypto_syms, 14400, sides=("short",), ma_name="SMA275", dist_thr=0.0, z_min=1.50, ttl=6, vwap_kind=None, vz_min=1.0, vz_max=2.5, brk_min=0.0, brk_max=99.0, enforce_vol=True, oi_neg=False, bf7_ok=False, sl_mult=3.5, sl_wick=True, cd_sec=43200, exit_mode="FIXED_3R"), all_days, cd_sec=43200, cap=8)
    _, d_l3, _, _ = _apply_c8_rows(run_brk(c4, crypto_syms, 14400, sides=("long", "short"), ma_name="EMA233", dist_thr=0.0, z_min=1.25, ttl=6, vwap_kind="v_utc", vz_min=1.0, vz_max=2.5, brk_min=0.25, brk_max=1.5, enforce_vol=False, oi_neg=True, bf7_ok=True, sl_mult=3.5, sl_wick=False, cd_sec=0, exit_mode="FIXED_3R"), all_days, cd_sec=0, cap=8)
    _, d_l4, _, _ = _apply_c8_rows(run_brk(c6, all33, 21600, sides=("long", "short"), ma_name="SMA183", dist_thr=0.0, z_min=1.25, ttl=6, vwap_kind="v_utc", vz_min=1.0, vz_max=2.5, brk_min=0.25, brk_max=1.5, enforce_vol=False, oi_neg=True, bf7_ok=True, sl_mult=3.5, sl_wick=False, cd_sec=0, exit_mode="FIXED_2R"), all_days, cd_sec=0, cap=8)
    _, d_l5, _, _ = _apply_c8_rows(run_l5_tl_and_sweep(tls, "tl_4h", 14400, c4, 14400, all33, mode="TL_BREAK", sides=("long", "short"), ma_key="SMA275", req_liq=True, liq_win=6, z_min=1.25, w9_flow=True, oi_neg=True, vol_mult=0.0, sl_mode="atr35", exit_mode="FIXED_3R", max_bars=120), all_days, cd_sec=0, cap=8)

    corr_dict = {}
    prop_cmp = {}
    if best_l6 is not None:
        d_l6 = best_l6[1]
        corr = pd.DataFrame({"L1": d_l1, "L2": d_l2, "L3": d_l3, "L4": d_l4, "L5": d_l5, "L6": d_l6}).corr().round(3)
        corr_dict = corr.to_dict()
        print("\n=== 6x6 DAILY-R CORRELATION ===\n" + corr.to_string(), flush=True)
        r5 = np.column_stack([d_l1, d_l2, d_l3, d_l4, d_l5])
        r6 = np.column_stack([d_l1, d_l2, d_l3, d_l4, d_l5, d_l6])
        print("\n=== 5-LANE vs 6-LANE BRIGHTFUNDED 2-STEP (4%/8%) 90d MC ($5,000) ===", flush=True)
        for lbl, mat, w, up, dc, dth in [
            ("BF 2-Step 5L 0.70% Soft-2.5%", r5, (0.40, 0.20, 0.13, 0.13, 0.14), 0.0070, -0.025, -0.04),
            ("BF 2-Step 6L 0.70% Soft-2.5%", r6, (0.36, 0.18, 0.12, 0.11, 0.12, 0.11), 0.0070, -0.025, -0.04),
            ("BF 2-Step 6L 0.85% Soft-3.0%", r6, (0.36, 0.18, 0.12, 0.11, 0.12, 0.11), 0.0085, -0.030, -0.04),
        ]:
            rs = sim_prop_rules(mat, w, unit_pct=up, daily_cap_pct=dc, dd_throttle_pct=dth, max_daily_limit=-0.04, max_total_limit=-0.08)
            prop_cmp[lbl] = rs
            print(f"  {lbl:34s} | RollMed=${rs['roll_med']:6,.0f} ({rs['roll_min']/1e3:.1f}k-{rs['roll_max']/1e3:.1f}k) | MC_Med=${rs['mc_med']:6,.0f} P90=${rs['mc_p90']:6,.0f} | Pass+8%={rs['pass8']:4.1f}% | BrD={rs['br_day']:4.1f}% BrS={rs['br_stat']:4.1f}% BrT={rs['br_trail']:4.1f}%", flush=True)

    OUT_JSON.write_text(json.dumps({"l6_results": results, "placebos": placebos, "corr_6x6": corr_dict, "prop_cmp": prop_cmp}, indent=2), encoding="utf-8")
    print(f"SAVED: {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()

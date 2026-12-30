"""20,000-Path MC Portfolio Overlay for GOD-MODE Alphas (A3_FIX4R, Q5_ZR30_22_FDR, Q2_OU_H48_ZP175_4R).

Tests strictly causal, 1H MTM Prop ($5K CFT & BrightFunded) AND Delta $33 shared-slot combinations:
  - Injects candidate streams for A3_FIX4R, Q5_ZR30_22_FDR, Q2_OU_H48_ZP175_4R into `canonical_mtm_simulator`
    (`F-03` post-fix mechanics, 12bp base / 24bp+0.15R stop-slip stress, first-breach terminal latch)
  - Runs exact shared-slot Delta $33 replay (`RAY1D + SP_EMA1597 + VWAP6H + TL4H + NEST4H1H + PB_SHORT` +/- new alphas)
  - Evaluates 20,000-path block-bootstrap MC (B=7d) + DSR + White Reality Check & Holm-Bonferroni across all combos.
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

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from coinglass_live_3058 import core9_rules as c9r
from coinglass_live_3058.engine import RAY1D_D60_SYMS
from research import backtest_30m_retest_and_bos as bt
from research import canonical_mtm_simulator as cms
from research import mc_20k_combo_post_f03 as mc03
from research.godmode_407_alpha_sweep import (
    calc_hurst_vr4_and_ou,
    rolling_z_causal,
    trailing_vp_vah_z,
)

OUT_JSON = ROOT / "research" / "out_mc_20k_godmode_overlay.json"
PATHS = mc03.PATHS
SEED = 20261231
_BTC_CTX: dict[str, np.ndarray] = {}


def _init_w(btc_ctx: dict[str, np.ndarray]) -> None:
    global _BTC_CTX
    _BTC_CTX = btc_ctx


def _sim_5m_full(
    ts5: np.ndarray,
    op5: np.ndarray,
    hi5: np.ndarray,
    lo5: np.ndarray,
    cl5: np.ndarray,
    fund5: np.ndarray,
    entry_after_ts: int,
    sl0: float,
    tp_r: float,
    max_hold_sec: int,
) -> tuple[int, int, float, float, float] | None:
    p = int(np.searchsorted(ts5, entry_after_ts, side="left"))
    if p >= len(ts5) - 2:
        return None
    ep = float(op5[p])
    dist = abs(ep - sl0)
    if not (ep > 0 and dist > 0 and (0.0025 <= dist / ep <= 0.12)):
        return None
    tp = ep - tp_r * dist
    end_ts = int(ts5[p]) + max_hold_sec
    last_j = min(len(ts5) - 1, p + int(max_hold_sec // 300) + 12)
    ex_px = float(cl5[p])
    ex_ts = int(ts5[p])
    stop_hit = False
    fund_sum_r = 0.0
    for j in range(p, last_j + 1):
        tj = int(ts5[j])
        if tj > end_ts:
            ex_px = float(cl5[j - 1]) if j > p else float(cl5[p])
            ex_ts = int(ts5[j - 1]) if j > p else int(ts5[p])
            break
        ex_px = float(cl5[j])
        ex_ts = tj
        if hi5[j] >= sl0:
            ex_px = max(sl0, float(op5[j]))
            stop_hit = True
            break
        if lo5[j] <= tp:
            ex_px = tp
            break
        if j > p and (tj % 28800 == 0) and math.isfinite(fund5[j]):
            fund_sum_r += (float(fund5[j]) / 10_000.0) * ep / dist
    gr = (ep - ex_px) / dist - fund_sum_r
    c12 = (0.0012 * ep) / dist
    return int(ts5[p]), ex_ts, ep, gr - c12, gr - 2.0 * c12 - (0.15 if stop_hit else 0.0)


def _extract_sym_events(sym: str) -> list[dict[str, Any]]:
    np.seterr(divide="ignore", invalid="ignore")
    p30 = bt.DATA_30M / f"{sym}.parquet"
    p5 = bt.DATA_5M / f"{sym}.parquet"
    if not (p30.exists() and p5.exists()):
        return []
    avail = set(pq.read_schema(p30).names)
    req = ["ts", "open", "high", "low", "close", "qvol", "fut_delta_usd", "fund_bp"]
    opt = ["basis_bp"]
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
        "close_ts": (g["ts"].last() // 1800) * 1800 + 1800,
        "op": g["open"].first(),
        "hi": g["high"].max(),
        "lo": g["low"].min(),
        "cl": g["close"].last(),
        "qv": g["qvol"].sum(),
        "fdel": g["fut_delta_usd"].sum(),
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

    cl = h4["cl"].to_numpy(np.float64)
    hi = h4["hi"].to_numpy(np.float64)
    lo = h4["lo"].to_numpy(np.float64)
    op = h4["op"].to_numpy(np.float64)
    qv = h4["qv"].to_numpy(np.float64)
    fdel = h4["fdel"].to_numpy(np.float64)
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
    z_res30 = rolling_z_causal(r4 - beta48 * br_al, 30)

    out: list[dict[str, Any]] = []
    cd: dict[str, int] = {}
    max_h10 = 60 * 14400

    def emit(venue: str, k: int, sl_v: float, tp_r: float) -> None:
        ets = int(close_ts[k])
        if ets <= cd.get(venue, -1) or ets < cms.TS_START or ets > cms.TS_END:
            return
        res = _sim_5m_full(ts5, op5, hi5, lo5, cl5, fund5, ets, sl_v, tp_r, max_h10)
        if res is None:
            return
        cd[venue] = ets + 48 * 3600
        e_ts, x_ts, ep, rb, rs = res
        out.append({
            "venue": venue,
            "sym": sym,
            "side": "short",
            "is_crypto": True,
            "entry_ts": e_ts,
            "exit_ts": x_ts,
            "entry_px": ep,
            "sl_px": sl_v,
            "tp_r": tp_r,
            "atr": float(atr4[k]),
            "qvol24": float(qv24[k]),
            "r_base": rb,
            "r_stress": rs,
            "oos": int(e_ts >= cms.TS_OOS_START),
        })

    for k in range(233, m - 2):
        if not (math.isfinite(qv24[k]) and qv24[k] >= 15_000_000.0):
            continue
        at = float(atr4[k])
        ek = float(e233[k])
        if not (math.isfinite(at) and at > 0 and math.isfinite(ek) and cl[k] < ek):
            continue
        sl25 = cl[k] + 2.5 * at
        zb = z_basis[k]
        if math.isfinite(zb) and zb > 2.2 and cl[k] < op[k] and math.isfinite(fund[k]) and fund[k] > 0.5:
            emit("A3_BASIS_DRY", k, sl25, 4.0)
        zr3 = z_res30[k]
        if sym != "BTC" and bool(bbear_al[k]) and cl[k] < op[k] and math.isfinite(zr3) and zr3 > 2.2 and fdr4[k] < 0.0:
            emit("Q5_RESID_DRY", k, sl25, 3.0)
        hk = hurst[k]
        ouk = ou_hl[k]
        if math.isfinite(hk) and hk < 0.48 and math.isfinite(ouk) and ouk <= 16.0 and cl[k] < op[k] and math.isfinite(fund[k]) and fund[k] > 0.5:
            vah, zpoc = trailing_vp_vah_z(hi, lo, cl, qv, k, 18)
            if math.isfinite(vah) and math.isfinite(zpoc) and cl[k] > vah and zpoc >= 1.75:
                emit("Q2_OUPOC_DRY", k, sl25, 4.0)
    return out


def to_prop_candidates(events: list[dict[str, Any]], panel_syms: set[str], grid_ts: np.ndarray, *, stress: bool) -> list[cms.Candidate]:
    """Convert extracted D60/BF32 events on loaded Prop panel into canonical `Candidate` records."""
    cands: list[cms.Candidate] = []
    rank_map = {"A3_BASIS_DRY": 5, "Q2_OUPOC_DRY": 6, "Q5_RESID_DRY": 7}
    for e in events:
        if e["sym"] not in panel_syms:
            continue
        bar_idx = int(np.searchsorted(grid_ts, int(e["entry_ts"]), side="left"))
        if bar_idx >= len(grid_ts) - 1:
            continue
        cands.append(cms.Candidate(
            venue=e["venue"],
            sym=e["sym"],
            side="short",
            is_crypto=True,
            ts_entry=int(e["entry_ts"]),
            entry_bar=bar_idx,
            sl_orig=float(e["sl_px"]),
            tp_r=float(e["tp_r"]),
            tr_atr=0.0,
            tr_at=0.0,
            floor_r=0.0,
            atr_e=float(e["atr"]),
            early_cut_bars=0,
            early_cut_mfe=0.0,
            max_bars=240,  # 10d on 1H bars
            qvol24=float(e["qvol24"]),
            fee_bp_rt=24.0 if stress else 12.0,
            sl_slip_r=0.15 if stress else 0.0,
            swap_bp_8h=0.0,
            lane_rank=rank_map[e["venue"]],
            raw_entry_px=float(e["entry_px"]),
        ))
    return cands


def main() -> None:
    t0 = time.time()
    btc30 = pd.read_parquet(bt.DATA_30M / "BTC.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
    btc30["b4"] = (btc30["ts"].to_numpy(np.int64) // 14400) * 14400
    gb = btc30.groupby("b4", sort=True)
    bh4 = pd.DataFrame({"cts": (gb["ts"].last() // 1800) * 1800 + 1800, "cl": gb["close"].last()}).reset_index(drop=True)
    bcl = bh4["cl"].to_numpy(np.float64)
    be233 = pd.Series(bcl).ewm(span=233, adjust=False, min_periods=200).mean().to_numpy(np.float64)
    btc_ctx = {"cts": bh4["cts"].to_numpy(np.int64), "ret": np.diff(bcl, prepend=bcl[0]) / np.maximum(1e-12, np.concatenate(([bcl[0]], bcl[:-1]))), "bear": (bcl < be233)}

    d60_syms = sorted(s for s in RAY1D_D60_SYMS if (bt.DATA_30M / f"{s}.parquet").exists() and (bt.DATA_5M / f"{s}.parquet").exists())
    new_events: list[dict[str, Any]] = []
    with concurrent.futures.ProcessPoolExecutor(max_workers=min(8, os.cpu_count() or 4), initializer=_init_w, initargs=(btc_ctx,)) as ex:
        for res in ex.map(_extract_sym_events, d60_syms):
            if res:
                new_events.extend(res)

    uni = json.loads(cms.UNI_JSON.read_text(encoding="utf-8"))
    p_syms = set(uni["bf_crypto_cache"]) | set(uni["bf_commodities_cache"])
    grid_ts = np.arange(cms.TS_START, cms.TS_END + 3600, 3600, dtype=np.int64)
    panel = cms.load_1h_panel(sorted(p_syms), grid_ts)
    cands_base, _ = cms.build_candidates(grid_ts, stress=False)
    cands_str, _ = cms.build_candidates(grid_ts, stress=True)
    all_base = sorted(cands_base + to_prop_candidates(new_events, p_syms, grid_ts, stress=False), key=lambda c: (c.entry_bar, c.lane_rank, -c.qvol24, c.sym))
    all_str = sorted(cands_str + to_prop_candidates(new_events, p_syms, grid_ts, stress=True), key=lambda c: (c.entry_bar, c.lane_rank, -c.qvol24, c.sym))
    oos_idx = int(np.searchsorted(grid_ts, cms.TS_OOS_START, side="left"))

    all9 = c9r.CORE9_PROP_VENUES
    ext_mults = {**c9r.CORE9_PROP_MULTS, "A3_BASIS_DRY": 1.0, "Q5_RESID_DRY": 0.85, "Q2_OUPOC_DRY": 0.85}

    prop_specs: list[tuple[str, tuple[str, ...], str]] = [
        ("CFT_CORE9_BASE", all9, "BALANCE"),
        ("CFT_CORE9+A3_BASIS", (*all9, "A3_BASIS_DRY"), "BALANCE"),
        ("CFT_CORE9+Q5_RESID", (*all9, "Q5_RESID_DRY"), "BALANCE"),
        ("CFT_CORE9+Q2_OUPOC", (*all9, "Q2_OUPOC_DRY"), "BALANCE"),
        ("CFT_CORE9+A3+Q5", (*all9, "A3_BASIS_DRY", "Q5_RESID_DRY"), "BALANCE"),
        ("CFT_CORE8_NOVOL+A3", tuple(v for v in all9 if v != "VOLEXP_DRY") + ("A3_BASIS_DRY",), "BALANCE"),
        ("CFT_CORE8_NOVOL+A3+Q5", tuple(v for v in all9 if v != "VOLEXP_DRY") + ("A3_BASIS_DRY", "Q5_RESID_DRY"), "BALANCE"),
        ("BF_CORE9_BASE", all9, "MAX_BAL_EQ"),
        ("BF_CORE9+A3_BASIS", (*all9, "A3_BASIS_DRY"), "MAX_BAL_EQ"),
        ("BF_CORE9+Q5_RESID", (*all9, "Q5_RESID_DRY"), "MAX_BAL_EQ"),
        ("BF_CORE9+A3+Q5", (*all9, "A3_BASIS_DRY", "Q5_RESID_DRY"), "MAX_BAL_EQ"),
    ]

    print(f"=== PROP $5K 20,000-PATH MC OVERLAY (panel={len(p_syms)}, new_ev_d60={len(new_events)}) ===", flush=True)
    prop_res: list[dict[str, Any]] = []
    cft_mats: list[np.ndarray] = []
    cft_lbls: list[str] = []
    for name, venues, dmode in prop_specs:
        dlim, slim = (0.04, 0.08) if dmode == "MAX_BAL_EQ" else (0.05, 0.10)
        cfg = c9r.RulesConfig(
            base_unit_pct=0.0045, max_heat_pct=0.035, max_open=12, max_dir=4,
            max_crypto_dir=3, daily_lim_pct=dlim, static_dd_pct=slim,
            daily_ref_mode=dmode, lane_mults=ext_mults, allowed_venues=venues,
        )
        rf = cms.simulate(grid_ts, panel, all_base, cfg)
        rs = cms.simulate(grid_ts, panel, all_str, cfg)
        ros = cms.simulate(grid_ts, panel, all_str, cfg, t_start_idx=oos_idx)
        st_oo = mc03.psr_dsr_stats(ros["daily_rets"])
        mc_s = mc03.mc_prop_joint_ib(ros["daily_rets"], ros["daily_adv_ib"], daily_lim=dlim, static_lim=slim, horizon=250, paths=PATHS, block=7, seed=SEED)
        rec = {
            "name": name, "base_full": rf["ret_pct"], "str_full": rs["ret_pct"], "str_oos": ros["ret_pct"],
            "oos_sh": st_oo["ann_sh"], "oos_dsr": st_oo["dsr"], "mc_br": mc_s["p_any_breach_pct"],
            "mc_dd95": mc_s["p95_dd_pct"], "mc_med": mc_s["med_end_usd"], "mc_cagr": mc_s["med_cagr_pct"],
        }
        prop_res.append(rec)
        if dmode == "BALANCE":
            cft_mats.append(ros["daily_rets"])
            cft_lbls.append(name)
        print(f"  {name:24s} | Base {rf['ret_pct']:+5.1f}% | StrFull {rs['ret_pct']:+5.1f}% OOS {ros['ret_pct']:+5.1f}% Sh={st_oo['ann_sh']:.2f} DSR={st_oo['dsr']:4.1f}% | 20KStr Br={mc_s['p_any_breach_pct']:5.2f}% DD95={mc_s['p95_dd_pct']:5.2f}% Med=${mc_s['med_end_usd']:,.0f} CAGR={mc_s['med_cagr_pct']:+4.1f}%", flush=True)
    rc_prop = mc03.stationary_rc_holm(np.column_stack(cft_mats), B=3000, seed=SEED)
    print(f"  PROP OVERLAY White RC p={rc_prop['white_rc_p']}", flush=True)

    # ── PART B: DELTA $33 SMALL WALLET SHARED-SLOT OVERLAY ──
    print("\n=== DELTA $33 20,000-PATH MC OVERLAY (D60 shared 8/5/1 slots, Rs60/trade) ===", flush=True)
    delta_ev = list(mc03.load_ray1d_f6_events())
    rank_d = {"SP_EMA1597_DRY": 1, "NEST4H1H_DRY": 2, "VWAP6H_DRY": 3, "TL4H_DRY": 4, "PB_SHORT_DRY": 5}
    for v, rnk in rank_d.items():
        cfg_1 = c9r.RulesConfig(base_unit_pct=0.0045, max_heat_pct=0.06, max_open=12, max_dir=8, max_crypto_dir=8, daily_lim_pct=0.99, static_dd_pct=0.99, allowed_venues=(v,))
        rb = cms.simulate(grid_ts, panel, cands_base, cfg_1, halt_on_breach=False)
        rs_1 = cms.simulate(grid_ts, panel, cands_str, cfg_1, halt_on_breach=False)
        kb = {(t["sym"], t["entry_ts"]): t["r_net"] for t in rb["closed_trades"]}
        for t in rs_1["closed_trades"]:
            delta_ev.append({
                "venue": v, "sym": t["sym"], "side": t["side"], "is_crypto": True,
                "entry_ts": int(t["entry_ts"]), "exit_ts": int(t["exit_ts"]),
                "r_base": float(kb.get((t["sym"], t["entry_ts"]), t["r_net"])),
                "r_stress": float(t["r_net"]), "lane_rank": rnk,
                "oos": int(t["entry_ts"] >= cms.TS_OOS_START),
            })
    rank_new = {"A3_BASIS_DRY": 2, "Q5_RESID_DRY": 6, "Q2_OUPOC_DRY": 6}
    for e in new_events:
        delta_ev.append({**e, "lane_rank": rank_new[e["venue"]]})

    base6 = {"RAY1D", "SP_EMA1597_DRY", "VWAP6H_DRY", "TL4H_DRY", "NEST4H1H_DRY", "PB_SHORT_DRY"}
    d_combos = [
        ("D_LIVE6_BASE", base6),
        ("D_LIVE6+A3_BASIS", base6 | {"A3_BASIS_DRY"}),
        ("D_LIVE6+Q5_RESID", base6 | {"Q5_RESID_DRY"}),
        ("D_LIVE6+Q2_OUPOC", base6 | {"Q2_OUPOC_DRY"}),
        ("D_LIVE6+A3+Q5", base6 | {"A3_BASIS_DRY", "Q5_RESID_DRY"}),
        ("D_LIVE6+A3+Q2+Q5", base6 | {"A3_BASIS_DRY", "Q2_OUPOC_DRY", "Q5_RESID_DRY"}),
    ]
    d_res: list[dict[str, Any]] = []
    d_mat: list[np.ndarray] = []
    for name, aset in d_combos:
        rs = mc03.sim_delta_shared_slots(delta_ev, aset, stress=True)
        rb = mc03.sim_delta_shared_slots(delta_ev, aset, stress=False)
        d_mat.append(rs.pop("daily_r_oos"))
        rs.pop("daily_r_full", None)
        rb.pop("daily_r_oos", None); rb.pop("daily_r_full", None)
        d_res.append({"name": name, "base_oos_r": rb["oos_r"], "base_tot_r": rb["tot_r"], **rs})
        print(
            f"  {name:20s} | N={rs['n_all']:3d}(OOS={rs['n_oos']:3d}) IS={rs['is_r']:+5.1f}R OOS={rs['oos_r']:+5.1f}R Tot={rs['tot_r']:+5.1f}R PF={rs['pf_oos']:.2f} Sh={rs['oos_sh']:.2f} DSR={rs['oos_dsr_pct']:4.1f}% | "
            f"20K180d Ruin={rs['mc_ruin_lt10_pct']:4.2f}% P05=${rs['mc_p05_usd']:5.1f} P50=${rs['mc_p50_usd']:6.1f} P95=${rs['mc_p95_usd']:6.1f} DD95={rs['mc_dd95_pct']:4.1f}%",
            flush=True,
        )
    rc_d = mc03.stationary_rc_holm(np.column_stack(d_mat), B=3000, seed=SEED + 3)
    print(f"  DELTA OVERLAY White RC p={rc_d['white_rc_p']}", flush=True)

    OUT_JSON.write_text(json.dumps({
        "elapsed_s": round(time.time() - t0, 1),
        "prop_overlay": prop_res, "prop_rc": rc_prop,
        "delta_overlay": d_res, "delta_rc": rc_d,
    }, indent=2), encoding="utf-8")
    print(f"SAVED -> {OUT_JSON} ({time.time()-t0:.1f}s)", flush=True)


if __name__ == "__main__":
    main()

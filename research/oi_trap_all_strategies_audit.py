"""Cross-strategy OI-Trap & Price-vs-SMA275 audit across ALL existing :3058 strategies
+ exact 20,000-path MC portfolio overlay (Prop $5K CFT & BrightFunded + Delta $33).

Strictly causal:
- Joins `oi1d`, `cl/SMA275`, and `fd4h` at the LAST 30m bar strictly <= candidate `entry_ts` (no lookahead!).
- Uses exact canonical `cms.build_candidates` + `cms.simulate` (`24bp + 0.15R` stress, first-breach latch).
- Reports exact per-strategy split (`oi1d<0`, `0<=oi1d<3`, `oi1d>=3`, `oi1d>=8`, `abv_s275` vs `blw_s275`)
  for ALL strategies (IS vs OOS) so we only promote upgrades that pass BOTH IS & OOS consistency.
- Computes pairwise daily-R correlation matrix across OI_TRAP_3R / OI_TRAP_4R vs all live/Core-9/OU_POC lanes.
"""
from __future__ import annotations

import json
import math
import pathlib
import pickle
import sys
import time
from typing import Any

import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from coinglass_live_3058 import core9_rules as c9r
from coinglass_live_3058.engine import RAY1D_D60_SYMS
from research import canonical_mtm_simulator as cms
from research import mc_20k_combo_post_f03 as mc03
from research.squeeze_stall_and_micro_alpha import _rolling_max_prev, _rolling_min_prev

np.seterr(divide="ignore", invalid="ignore")
CACHE_PATH = ROOT / "research" / "_hf_cache_407.pkl"
OUT_JSON = ROOT / "research" / "out_oi_trap_all_strategies.json"
PATHS = mc03.PATHS
SEED = 20261231


def _oi_lookup(c4: dict, sym: str, ts_entry: int) -> tuple[float, float, float]:
    """Causal lookup of (oi1d_pct, dist_s275_pct, fd4h) at last closed 4H bar <= ts_entry."""
    s = c4.get(sym)
    if s is None:
        return (np.nan, np.nan, np.nan)
    ts = s["ts"]
    # 4H bar starting at ts[j] closes at ts[j] + 14400
    j = int(np.searchsorted(ts + 14400, ts_entry, side="right")) - 1
    if j < 0:
        return (np.nan, np.nan, np.nan)
    oi1d = float(s["oi1d"][j])
    s275 = float(s["ma"]["SMA275"][j])
    cl = float(s["cl"][j])
    dist = ((cl / s275) - 1.0) * 100.0 if (math.isfinite(s275) and s275 > 0) else np.nan
    fd = float(s["fd4h"][j])
    return (oi1d, dist, fd)


def _extract_oi_trap_events(c4: dict, syms: list[str], variant: str = "NOFD_3R") -> list[dict[str, Any]]:
    """Causal 4H OI-Trap Breakdown Above SMA275 -> next 4H bar entry, SL-first 4H replay?
    Wait: use 30m/5m parity inside `cms.simulate` (1H panel) for exact apples-to-apples Prop overlay,
    AND keep 4H exact `r_base`/`r_stress` for Delta overlay (from cached c4 -> exact SL-first 4H bars + funding).
    """
    out: list[dict[str, Any]] = []
    for sym in syms:
        s = c4.get(sym)
        if s is None or len(s["ts"]) < 300:
            continue
        ts = s["ts"]
        op = s["op"].astype(np.float64)
        hi = s["hi"].astype(np.float64)
        lo = s["lo"].astype(np.float64)
        cl = s["cl"].astype(np.float64)
        atr = s["atr"].astype(np.float64)
        oi1d = s["oi1d"].astype(np.float64)
        fd = s["fd4h"].astype(np.float64)
        fbp = s["fbp"].astype(np.float64)
        qv = s["qv"].astype(np.float64)
        qv24 = pd.Series(qv).rolling(6, min_periods=6).sum().to_numpy(np.float64)
        s275 = s["ma"]["SMA275"].astype(np.float64)
        lo3 = _rolling_min_prev(lo, 3)
        hi6 = _rolling_max_prev(hi, 6)
        sl_arr = np.maximum(hi, hi6) + 0.25 * atr
        cond = (
            np.isfinite(oi1d) & (oi1d >= 8.0)
            & np.isfinite(s275) & (cl >= s275)
            & np.isfinite(lo3) & (cl < lo3) & (cl < op)
            & np.isfinite(atr) & (atr > 0)
        )
        if variant == "FD_4R":
            cond = cond & np.isfinite(fd) & (fd < 0)
        tp_r = 4.0 if variant == "FD_4R" else 3.0
        max_b = 60 if variant == "FD_4R" else 48
        busy = -1
        for k in np.flatnonzero(cond):
            ki = int(k)
            if ki <= busy or ki + 1 >= len(ts) - 2:
                continue
            ets = int(ts[ki + 1])
            if ets < cms.TS_START or ets > cms.TS_END:
                continue
            ep = float(op[ki + 1])
            sl_px = float(sl_arr[ki])
            if not (ep > 0 and math.isfinite(sl_px) and sl_px > ep):
                continue
            r_dist = sl_px - ep
            sl_pct = r_dist / ep
            if not (0.015 <= sl_pct <= 0.08):
                continue
            tp_px = ep - tp_r * r_dist
            end_i = min(len(ts) - 1, ki + 1 + max_b)
            ex_px = float(cl[end_i])
            ex_i = end_i
            stop_hit = False
            fund_r = 0.0
            for j in range(ki + 1, end_i + 1):
                if (int(ts[j]) % 28800) == 0 and math.isfinite(fbp[j]):
                    fund_r += (float(fbp[j]) / 10000.0) * (-1.0) / sl_pct
                if hi[j] >= sl_px:
                    ex_px = max(sl_px, float(op[j]))
                    ex_i = j
                    stop_hit = True
                    break
                if lo[j] <= tp_px:
                    ex_px = tp_px
                    ex_i = j
                    break
            gr = (ep - ex_px) / r_dist - fund_r
            c12 = 0.0012 / sl_pct
            rb = gr - c12
            rs = gr - 2.0 * c12 - (0.15 if stop_hit else 0.0)
            busy = ex_i + 6
            out.append({
                "venue": f"OI_TRAP_{variant}_DRY",
                "sym": sym,
                "side": "short",
                "is_crypto": True,
                "entry_ts": ets,
                "exit_ts": int(ts[ex_i]),
                "entry_px": ep,
                "sl_px": sl_px,
                "tp_r": tp_r,
                "atr": float(atr[ki]),
                "qvol24": float(qv24[ki]) if math.isfinite(qv24[ki]) else 0.0,
                "r_base": float(rb),
                "r_stress": float(rs),
                "max_bars_1h": max_b * 4,
                "oos": int(ets >= cms.TS_OOS_START),
            })
    return out


def _to_prop_cands(events: list[dict[str, Any]], panel_syms: set[str], grid_ts: np.ndarray, *, stress: bool, rank: int = 6) -> list[cms.Candidate]:
    out = []
    for e in events:
        if e["sym"] not in panel_syms:
            continue
        b_i = int(np.searchsorted(grid_ts, int(e["entry_ts"]), side="left"))
        if b_i >= len(grid_ts) - 1:
            continue
        out.append(cms.Candidate(
            venue=e["venue"], sym=e["sym"], side="short", is_crypto=True,
            ts_entry=int(e["entry_ts"]), entry_bar=b_i, sl_orig=float(e["sl_px"]),
            tp_r=float(e["tp_r"]), tr_atr=0.0, tr_at=0.0, floor_r=0.0,
            atr_e=float(e["atr"]), early_cut_bars=0, early_cut_mfe=0.0,
            max_bars=int(e["max_bars_1h"]), qvol24=float(e["qvol24"]),
            fee_bp_rt=24.0 if stress else 12.0, sl_slip_r=0.15 if stress else 0.0,
            swap_bp_8h=0.0, lane_rank=rank, raw_entry_px=float(e["entry_px"]),
        ))
    return out


def _stats_line(df: pd.DataFrame) -> dict[str, Any]:
    if len(df) == 0:
        return {"n": 0, "avg_r": 0.0, "sum_r": 0.0, "pf": 0.0, "is_r": 0.0, "oos_r": 0.0}
    r = df["r_net"].to_numpy(float)
    gp = float(r[r > 0].sum())
    gl = float(-r[r < 0].sum())
    pf = round(gp / gl, 2) if gl > 0 else (99.0 if gp > 0 else 0.0)
    is_r = float(df[df["oos"] == 0]["r_net"].sum())
    oos_r = float(df[df["oos"] == 1]["r_net"].sum())
    return {"n": len(r), "avg_r": round(float(r.mean()), 3), "sum_r": round(float(r.sum()), 1), "pf": pf, "is_r": round(is_r, 1), "oos_r": round(oos_r, 1)}


def main() -> None:
    t0 = time.time()
    with CACHE_PATH.open("rb") as f:
        cache = pickle.load(f)
    c4 = cache["c4"]
    ac_map = cache["ac_map"]

    # Check non-crypto OI coverage quickly
    for ac_nm in ("COMMODITY", "INDEX_EQUITY", "FOREX"):
        syms = [s for s, a in ac_map.items() if a == ac_nm and s in c4]
        cov = sum(1 for s in syms if np.isfinite(c4[s]["oi1d"]).sum() > 50)
        print(f"OI1D coverage {ac_nm}: {cov}/{len(syms)}")

    # Load canonical 1H panel & ALL existing strategy candidates (stressed)
    uni = json.loads(cms.UNI_JSON.read_text(encoding="utf-8"))
    p_syms = set(uni["bf_crypto_cache"]) | set(uni["bf_commodities_cache"])
    grid_ts = np.arange(cms.TS_START, cms.TS_END + 3600, 3600, dtype=np.int64)
    panel = cms.load_1h_panel(sorted(p_syms), grid_ts)
    cands_base, _ = cms.build_candidates(grid_ts, stress=False)
    cands_str, _ = cms.build_candidates(grid_ts, stress=True)
    oos_idx = int(np.searchsorted(grid_ts, cms.TS_OOS_START, side="left"))

    # Part 1: Standalone stressed replay per venue -> join causal oi1d & dist_s275!
    venues_all = sorted({c.venue for c in cands_str})
    print(f"\n=== PART 1: CROSS-STRATEGY OI1D & SMA275 AUDIT (venues={venues_all}) ===")
    per_strat_audit: dict[str, Any] = {}
    daily_series_map: dict[str, pd.Series] = {}
    delta_ev_base: list[dict[str, Any]] = list(mc03.load_ray1d_f6_events())

    idx_days = pd.date_range(
        pd.to_datetime(cms.TS_START, unit="s", utc=True).floor("D"),
        pd.to_datetime(cms.TS_END, unit="s", utc=True).floor("D"),
        freq="D", tz="UTC",
    )

    for v in venues_all:
        cfg_1 = c9r.RulesConfig(
            base_unit_pct=0.0045, max_heat_pct=0.06, max_open=12, max_dir=8, max_crypto_dir=8,
            daily_lim_pct=0.99, static_dd_pct=0.99, allowed_venues=(v,),
        )
        rb = cms.simulate(grid_ts, panel, cands_base, cfg_1, halt_on_breach=False)
        rs = cms.simulate(grid_ts, panel, cands_str, cfg_1, halt_on_breach=False)
        rows = []
        kb = {(t["sym"], t["entry_ts"]): t["r_net"] for t in rb["closed_trades"]}
        for t in rs["closed_trades"]:
            oi1d, dist_s, fd = _oi_lookup(c4, t["sym"], int(t["entry_ts"]))
            rows.append({
                "sym": t["sym"], "side": t["side"], "entry_ts": int(t["entry_ts"]),
                "exit_ts": int(t["exit_ts"]), "oos": int(t["entry_ts"] >= cms.TS_OOS_START),
                "r_net": float(t["r_net"]), "oi1d": oi1d, "dist_s275": dist_s, "fd4h": fd,
            })
            if v in ("SP_EMA1597_DRY", "NEST4H1H_DRY", "VWAP6H_DRY", "TL4H_DRY", "PB_SHORT_DRY"):
                rnk_map = {"SP_EMA1597_DRY": 1, "NEST4H1H_DRY": 2, "VWAP6H_DRY": 3, "TL4H_DRY": 4, "PB_SHORT_DRY": 5}
                delta_ev_base.append({
                    "venue": v, "sym": t["sym"], "side": t["side"], "is_crypto": True,
                    "entry_ts": int(t["entry_ts"]), "exit_ts": int(t["exit_ts"]),
                    "r_base": float(kb.get((t["sym"], t["entry_ts"]), t["r_net"])),
                    "r_stress": float(t["r_net"]), "lane_rank": rnk_map[v],
                    "oos": int(t["entry_ts"] >= cms.TS_OOS_START),
                })
        if not rows:
            continue
        dfv = pd.DataFrame(rows)
        # Daily-R series for correlation matrix
        d_idx = pd.to_datetime(dfv["exit_ts"], unit="s", utc=True).dt.floor("D")
        daily_series_map[v] = pd.Series(dfv["r_net"].to_numpy(float), index=d_idx).groupby(level=0).sum().reindex(idx_days, fill_value=0.0)

        # Split checks (only for rows with valid oi1d)
        ok = dfv[dfv["oi1d"].notna()]
        s_all = _stats_line(dfv)
        s_oi_neg = _stats_line(ok[ok["oi1d"] < 0])
        s_oi_pos = _stats_line(ok[ok["oi1d"] >= 0])
        s_oi_ge3 = _stats_line(ok[ok["oi1d"] >= 3.0])
        s_abv = _stats_line(ok[ok["dist_s275"] >= 0])
        s_blw = _stats_line(ok[ok["dist_s275"] < 0])
        per_strat_audit[v] = {
            "all": s_all, "oi_neg": s_oi_neg, "oi_pos": s_oi_pos, "oi_ge3": s_oi_ge3,
            "abv_s275": s_abv, "blw_s275": s_blw,
        }
        print(
            f"  {v:<16} ALL(N={s_all['n']:3d},PF={s_all['pf']:.2f},R={s_all['sum_r']:+5.1f}) | "
            f"OI<0(N={s_oi_neg['n']:3d},PF={s_oi_neg['pf']:.2f},IS={s_oi_neg['is_r']:+4.1f}/OO={s_oi_neg['oos_r']:+4.1f}) | "
            f"OI>=0(N={s_oi_pos['n']:3d},PF={s_oi_pos['pf']:.2f},IS={s_oi_pos['is_r']:+4.1f}/OO={s_oi_pos['oos_r']:+4.1f}) | "
            f"OI>=3(N={s_oi_ge3['n']:3d},PF={s_oi_ge3['pf']:.2f},R={s_oi_ge3['sum_r']:+5.1f}) | "
            f"AbvS(N={s_abv['n']:3d},PF={s_abv['pf']:.2f}) BlwS(N={s_blw['n']:3d},PF={s_blw['pf']:.2f})"
        )

    # Also audit RAY1D_F6 events directly!
    ray_ev = list(mc03.load_ray1d_f6_events())
    ray_rows = []
    for e in ray_ev:
        oi1d, dist_s, fd = _oi_lookup(c4, e["sym"], int(e["entry_ts"]))
        ray_rows.append({
            "sym": e["sym"], "entry_ts": int(e["entry_ts"]), "exit_ts": int(e["exit_ts"]),
            "oos": int(e["oos"]), "r_net": float(e["r_stress"]), "oi1d": oi1d, "dist_s275": dist_s,
        })
    dfr = pd.DataFrame(ray_rows)
    daily_series_map["RAY1D"] = pd.Series(
        dfr["r_net"].to_numpy(float), index=pd.to_datetime(dfr["exit_ts"], unit="s", utc=True).dt.floor("D")
    ).groupby(level=0).sum().reindex(idx_days, fill_value=0.0)
    okr = dfr[dfr["oi1d"].notna()]
    print(
        f"  {'RAY1D':<16} ALL(N={len(dfr):3d},PF={_stats_line(dfr)['pf']:.2f},R={_stats_line(dfr)['sum_r']:+5.1f}) | "
        f"OI<0(N={_stats_line(okr[okr['oi1d']<0])['n']:3d},PF={_stats_line(okr[okr['oi1d']<0])['pf']:.2f},IS={_stats_line(okr[okr['oi1d']<0])['is_r']:+4.1f}/OO={_stats_line(okr[okr['oi1d']<0])['oos_r']:+4.1f}) | "
        f"OI>=0(N={_stats_line(okr[okr['oi1d']>=0])['n']:3d},PF={_stats_line(okr[okr['oi1d']>=0])['pf']:.2f},IS={_stats_line(okr[okr['oi1d']>=0])['is_r']:+4.1f}/OO={_stats_line(okr[okr['oi1d']>=0])['oos_r']:+4.1f}) | "
        f"OI>=3(N={_stats_line(okr[okr['oi1d']>=3])['n']:3d},PF={_stats_line(okr[okr['oi1d']>=3])['pf']:.2f},R={_stats_line(okr[okr['oi1d']>=3])['sum_r']:+5.1f}) | "
        f"AbvS(N={_stats_line(okr[okr['dist_s275']>=0])['n']:3d},PF={_stats_line(okr[okr['dist_s275']>=0])['pf']:.2f}) BlwS(N={_stats_line(okr[okr['dist_s275']<0])['n']:3d},PF={_stats_line(okr[okr['dist_s275']<0])['pf']:.2f})"
    )
    per_strat_audit["RAY1D"] = {
        "all": _stats_line(dfr),
        "oi_neg": _stats_line(okr[okr["oi1d"] < 0]),
        "oi_pos": _stats_line(okr[okr["oi1d"] >= 0]),
        "oi_ge3": _stats_line(okr[okr["oi1d"] >= 3.0]),
        "abv_s275": _stats_line(okr[okr["dist_s275"] >= 0]),
        "blw_s275": _stats_line(okr[okr["dist_s275"] < 0]),
    }

    # Part 2: Extract OI_TRAP_NOFD_3R and OI_TRAP_FD_4R events on D60 -> Correlate vs ALL strategies!
    d60_syms = sorted([s for s in RAY1D_D60_SYMS if s in c4])
    oi_ev_3r = _extract_oi_trap_events(c4, d60_syms, "NOFD_3R")
    oi_ev_4r = _extract_oi_trap_events(c4, d60_syms, "FD_4R")
    print(f"\nExtracted D60 events: OI_TRAP_NOFD_3R={len(oi_ev_3r)}, OI_TRAP_FD_4R={len(oi_ev_4r)}")
    for nm, evs in (("OI_TRAP_NOFD_3R", oi_ev_3r), ("OI_TRAP_FD_4R", oi_ev_4r)):
        dfe = pd.DataFrame(evs)
        daily_series_map[nm] = pd.Series(
            dfe["r_stress"].to_numpy(float), index=pd.to_datetime(dfe["exit_ts"], unit="s", utc=True).dt.floor("D")
        ).groupby(level=0).sum().reindex(idx_days, fill_value=0.0)

    corr_df = pd.DataFrame(daily_series_map).corr()
    print("\n=== PAIRWISE DAILY-R CORRELATION vs OI_TRAP_NOFD_3R & OI_TRAP_FD_4R ===")
    corrs_out = {}
    for k in sorted(daily_series_map):
        if k.startswith("OI_TRAP"):
            continue
        c3 = float(corr_df.loc[k, "OI_TRAP_NOFD_3R"])
        c4_v = float(corr_df.loc[k, "OI_TRAP_FD_4R"])
        corrs_out[k] = {"vs_3r": round(c3, 3), "vs_4r": round(c4_v, 3)}
        print(f"  {k:<18} vs_OI3R={c3:+.3f}   vs_OI4R={c4_v:+.3f}")

    # Part 3: Prop $5K (CFT + BrightFunded) 20,000-path MC Overlay
    all9 = c9r.CORE9_PROP_VENUES
    ext_mults = {**c9r.CORE9_PROP_MULTS, "OI_TRAP_NOFD_3R_DRY": 0.85, "OI_TRAP_FD_4R_DRY": 0.85}
    ab_base = sorted(
        cands_base + _to_prop_cands(oi_ev_3r, p_syms, grid_ts, stress=False, rank=6) + _to_prop_cands(oi_ev_4r, p_syms, grid_ts, stress=False, rank=6),
        key=lambda c: (c.entry_bar, c.lane_rank, -c.qvol24, c.sym),
    )
    ab_str = sorted(
        cands_str + _to_prop_cands(oi_ev_3r, p_syms, grid_ts, stress=True, rank=6) + _to_prop_cands(oi_ev_4r, p_syms, grid_ts, stress=True, rank=6),
        key=lambda c: (c.entry_bar, c.lane_rank, -c.qvol24, c.sym),
    )

    print("\n=== PART 3: PROP $5K 20,000-PATH MC OVERLAY ===")
    prop_specs = [
        ("CFT_CORE9_BASE", all9, "BALANCE"),
        ("CFT_CORE9+OI_3R", (*all9, "OI_TRAP_NOFD_3R_DRY"), "BALANCE"),
        ("CFT_CORE9+OI_4R", (*all9, "OI_TRAP_FD_4R_DRY"), "BALANCE"),
        ("BF_CORE9_BASE", all9, "MAX_BAL_EQ"),
        ("BF_CORE9+OI_3R", (*all9, "OI_TRAP_NOFD_3R_DRY"), "MAX_BAL_EQ"),
        ("BF_CORE9+OI_4R", (*all9, "OI_TRAP_FD_4R_DRY"), "MAX_BAL_EQ"),
    ]
    prop_res = []
    for name, venues, dmode in prop_specs:
        dlim, slim = (0.04, 0.08) if dmode == "MAX_BAL_EQ" else (0.05, 0.10)
        cfg = c9r.RulesConfig(
            base_unit_pct=0.0045, max_heat_pct=0.035, max_open=12, max_dir=4,
            max_crypto_dir=3, daily_lim_pct=dlim, static_dd_pct=slim,
            daily_ref_mode=dmode, lane_mults=ext_mults, allowed_venues=venues,
        )
        rf = cms.simulate(grid_ts, panel, ab_base, cfg)
        rs = cms.simulate(grid_ts, panel, ab_str, cfg)
        ros = cms.simulate(grid_ts, panel, ab_str, cfg, t_start_idx=oos_idx)
        st_oo = mc03.psr_dsr_stats(ros["daily_rets"])
        mc_s = mc03.mc_prop_joint_ib(ros["daily_rets"], ros["daily_adv_ib"], daily_lim=dlim, static_lim=slim, horizon=250, paths=PATHS, block=7, seed=SEED)
        rec = {
            "name": name, "base_full": rf["ret_pct"], "str_full": rs["ret_pct"], "str_oos": ros["ret_pct"],
            "oos_sh": st_oo["ann_sh"], "oos_dsr": st_oo["dsr"], "mc_br": mc_s["p_any_breach_pct"],
            "mc_dd95": mc_s["p95_dd_pct"], "mc_med": mc_s["med_end_usd"], "mc_cagr": mc_s["med_cagr_pct"],
        }
        prop_res.append(rec)
        print(f"  {name:20s} | Base {rf['ret_pct']:+5.1f}% | StrFull {rs['ret_pct']:+5.1f}% OOS {ros['ret_pct']:+5.1f}% Sh={st_oo['ann_sh']:.2f} DSR={st_oo['dsr']:4.1f}% | 20KStr Br={mc_s['p_any_breach_pct']:5.2f}% DD95={mc_s['p95_dd_pct']:5.2f}% Med=${mc_s['med_end_usd']:,.0f}")

    # Part 4: Delta $33 20,000-path MC Overlay
    print("\n=== PART 4: DELTA $33 20,000-PATH MC OVERLAY (8/5/1 slots, Rs60/trade) ===")
    delta_ev_all = list(delta_ev_base)
    for e in oi_ev_3r:
        delta_ev_all.append({**e, "lane_rank": 6})
    for e in oi_ev_4r:
        delta_ev_all.append({**e, "lane_rank": 6})
    base6 = {"RAY1D", "SP_EMA1597_DRY", "VWAP6H_DRY", "TL4H_DRY", "NEST4H1H_DRY", "PB_SHORT_DRY"}
    d_res = []
    for name, aset in [
        ("D_LIVE6_BASE", base6),
        ("D_LIVE6+OI_3R", base6 | {"OI_TRAP_NOFD_3R_DRY"}),
        ("D_LIVE6+OI_4R", base6 | {"OI_TRAP_FD_4R_DRY"}),
    ]:
        rs = mc03.sim_delta_shared_slots(delta_ev_all, aset, stress=True)
        rs.pop("daily_r_oos", None); rs.pop("daily_r_full", None)
        d_res.append({"name": name, **rs})
        print(
            f"  {name:18s} | N={rs['n_all']:3d}(OOS={rs['n_oos']:3d}) IS={rs['is_r']:+5.1f}R OOS={rs['oos_r']:+5.1f}R Tot={rs['tot_r']:+5.1f}R PF={rs['pf_oos']:.2f} Sh={rs['oos_sh']:.2f} | "
            f"20K180d Ruin={rs['mc_ruin_lt10_pct']:4.2f}% P50=${rs['mc_p50_usd']:6.1f} DD95={rs['mc_dd95_pct']:4.1f}%"
        )

    OUT_JSON.write_text(json.dumps({
        "elapsed_s": round(time.time() - t0, 1),
        "per_strategy_audit": per_strat_audit,
        "correlations": corrs_out,
        "prop_overlay": prop_res,
        "delta_overlay": d_res,
    }, indent=2), encoding="utf-8")
    print(f"\nSAVED -> {OUT_JSON} ({time.time()-t0:.1f}s)")


if __name__ == "__main__":
    main()

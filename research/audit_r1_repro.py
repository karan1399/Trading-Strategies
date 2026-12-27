#!/usr/bin/env python3
"""R1 — Independent reconstruction & adversarial audit of CORE9_CAP3_045_5K.

Why this file exists
--------------------
The published audit (`coinglass_live_3058/data/runtime/canonical_mtm_audit.json`) cannot be
re-run from the repo alone: `research/canonical_mtm_simulator.py:build_candidates()` needs
`research/_hf_cache_407.pkl` and `research/_hf_02_trades_pool.pkl`, which are *not* committed
(gitignored build artefacts), and `hf_01_build_cache.py` needs 30M+1H+4H parquet for all 407
assets.  This driver rebuilds everything that CAN be rebuilt from the 39 BrightFunded symbols
in the Drive 1H/4H panels, using the repo's own signal generators and the repo's own
`simulate()` (imported unmodified), so the reconstruction cannot drift from the engine.

Lanes rebuilt (5 of 9, bit-identical signal code paths):
    COMM7_DRY   <- verify_core6_5k_end_to_end.build_s8_comm7
    FIB_GP_DRY  <- verify_core6_5k_end_to_end.build_s7_causal_nextbar
    PB_SHORT_DRY, BTC_LAG_DRY, VOLEXP_DRY <- canonical_mtm_simulator._generate_extra_4h_signals

Lanes NOT rebuildable without the missing 407-asset cache / 30M panel:
    SP_EMA1597_DRY (30M SMA2200), NEST4H1H_DRY, VWAP6H_DRY, TL4H_DRY  (all P2 pickles)

Usage:
    python3 research/audit_r1_repro.py [--tag base]
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "research") not in sys.path:
    sys.path.insert(0, str(REPO / "research"))

from coinglass_live_3058 import core9_rules as c9r
from research import canonical_mtm_simulator as cm
from research.verify_core6_5k_end_to_end import build_s7_causal_nextbar, build_s8_comm7

OUT_DIR = REPO / "research" / "r1_out"
UNI_JSON = REPO / "research" / "brightfunded_delta_universe.json"

# ---- the 5 rebuildable lanes, identical exit specs to canonical build_candidates ----
SPECS = {
    "COMM7_DRY":    dict(tp_r=3.0, tr_atr=0.0, tr_at=99.0, floor_r=0.0, ec_h=0, ec_m=0.0, mb=240),
    "FIB_GP_DRY":   dict(tp_r=8.0, tr_atr=2.0, tr_at=2.5, floor_r=0.0, ec_h=0, ec_m=0.0, mb=168),
    "PB_SHORT_DRY": dict(tp_r=2.5, tr_atr=0.0, tr_at=99.0, floor_r=0.0, ec_h=0, ec_m=0.0, mb=192),
    "BTC_LAG_DRY":  dict(tp_r=3.0, tr_atr=0.0, tr_at=99.0, floor_r=0.0, ec_h=0, ec_m=0.0, mb=144),
    "VOLEXP_DRY":   dict(tp_r=3.0, tr_atr=0.0, tr_at=99.0, floor_r=0.0, ec_h=0, ec_m=0.0, mb=192),
}
LANE_ORDER = ("COMM7_DRY", "FIB_GP_DRY", "PB_SHORT_DRY", "BTC_LAG_DRY", "VOLEXP_DRY")


def build_lane_frames() -> dict[str, pd.DataFrame]:
    uni = json.loads(UNI_JSON.read_text(encoding="utf-8"))
    bf32 = sorted(uni["bf_crypto_cache"])
    comm7 = sorted(uni["bf_commodities_cache"])
    t0 = time.time()
    extra = cm._generate_extra_4h_signals(bf32)
    s7 = build_s7_causal_nextbar(set(bf32))
    s8 = build_s8_comm7(comm7)
    print(f"[lanes] built in {time.time()-t0:.1f}s  "
          f"COMM7={len(s8)} FIB={len(s7)} PB={len(extra['PB_SHORT_DRY'])} "
          f"LAG={len(extra['BTC_LAG_DRY'])} VOL={len(extra['VOLEXP_DRY'])}", flush=True)
    return {"COMM7_DRY": s8, "FIB_GP_DRY": s7,
            "PB_SHORT_DRY": extra["PB_SHORT_DRY"], "BTC_LAG_DRY": extra["BTC_LAG_DRY"],
            "VOLEXP_DRY": extra["VOLEXP_DRY"]}


def build_candidates_5(grid_ts: np.ndarray, frames: dict[str, pd.DataFrame], *, stress: bool,
                       extra_filter=None) -> tuple[list, dict]:
    """Faithful copy of cm.build_candidates(), restricted to the 5 rebuildable lanes."""
    t0 = int(grid_ts[0])
    t1 = int(grid_ts[-1])
    cands: list = []
    meta = {"s1_halfhour_shifted": 0, "total_raw": 0, "pre_shifted": 0}
    for rank, venue in enumerate(LANE_ORDER):
        df = frames[venue]
        if df is None or df.empty:
            continue
        sp = SPECS[venue]
        is_cry = (venue != "COMM7_DRY")
        for r in df.itertuples(index=False):
            te = int(r.ts_entry)
            if te < t0 or te > t1:
                continue
            qv = float(getattr(r, "qvol24", 0.0) or 0.0)
            if venue not in ("SP_EMA1597_DRY", "COMM7_DRY") and qv < 15e6:
                continue
            # ---- AUDIT PROBE: searchsorted(side="left") can pick a bar that OPENS BEFORE te ----
            bar_idx_left = int(np.searchsorted(grid_ts, te, side="left"))
            bar_idx_right = int(np.searchsorted(grid_ts, te, side="right"))
            if bar_idx_left >= len(grid_ts) - 1:
                continue
            if int(grid_ts[bar_idx_left]) < te:
                meta["pre_shifted"] += 1
            bar_idx = bar_idx_left
            if extra_filter is not None:
                ok, bar_idx = extra_filter(venue, r, te, bar_idx, grid_ts)
                if not ok:
                    continue
            fee_bp, sl_slip, swap_8h = cm._fee_and_slip(venue, qv, stress=stress)
            ep_ref = float(r.entry_px)
            sl_orig = float(r.sl_px)
            at = float(getattr(r, "atr", 0.0) or abs(ep_ref - sl_orig) / 2.5)
            if ep_ref <= 0 or sl_orig <= 0 or abs(ep_ref - sl_orig) <= 1e-12:
                continue
            cands.append(cm.Candidate(
                venue=venue, sym=str(r.sym).upper(), side=str(r.side).lower(), is_crypto=is_cry,
                ts_entry=te, entry_bar=bar_idx, sl_orig=sl_orig, tp_r=sp["tp_r"],
                tr_atr=sp["tr_atr"], tr_at=sp["tr_at"], floor_r=sp["floor_r"], atr_e=at,
                early_cut_bars=sp["ec_h"], early_cut_mfe=sp["ec_m"], max_bars=sp["mb"],
                qvol24=qv, fee_bp_rt=fee_bp, sl_slip_r=sl_slip, swap_bp_8h=swap_8h,
                lane_rank=rank, raw_entry_px=ep_ref,
            ))
    meta["total_raw"] = len(cands)
    cands.sort(key=lambda c: (c.entry_bar, c.lane_rank, -c.qvol24, c.sym))
    return cands, meta


def lane_skew_report(res: dict) -> dict:
    """Long vs short contribution per lane — the 'short skew' diagnosis."""
    rows: dict[str, dict] = {}
    for t in res["closed_trades"]:
        k = t["venue"]
        d = rows.setdefault(k, {"long_n": 0, "long_R": 0.0, "short_n": 0, "short_R": 0.0,
                                "long_usd": 0.0, "short_usd": 0.0})
        if t["side"] == "long":
            d["long_n"] += 1
            d["long_R"] += t["r_net"]
            d["long_usd"] += t["pnl_usd"]
        else:
            d["short_n"] += 1
            d["short_R"] += t["r_net"]
            d["short_usd"] += t["pnl_usd"]
    for d in rows.values():
        d["long_R"] = round(d["long_R"], 2)
        d["short_R"] = round(d["short_R"], 2)
        d["long_usd"] = round(d["long_usd"], 2)
        d["short_usd"] = round(d["short_usd"], 2)
    return rows


def summarize(label: str, res: dict) -> dict:
    return {
        "label": label,
        "end_eq": res["end_eq"], "ret_pct": res["ret_pct"], "sh": res["sh"],
        "mdd_close_pct": res["mdd_close_pct"], "mdd_ib_pct": res["mdd_worst_pct"],
        "wd_close_pct": res["worst_day_close_pct"], "wd_ib_pct": res["worst_day_ib_pct"],
        "brd_close": res["br_day_close_cnt"], "brd_ib": res["br_day_ib_cnt"],
        "ub95_ib_pct": res["br_day_ib_ub95_pct"],
        "static_breached_ib": res["static_breached_ib"],
        "n_closed": res["n_closed"], "n_days": res["n_days"],
        "lane_share_pct": res["lane_share_pct"], "veto_counts": res["veto_counts"],
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="base")
    args = ap.parse_args()
    t_start = time.time()

    uni = json.loads(UNI_JSON.read_text(encoding="utf-8"))
    syms = sorted(set(uni["bf_crypto_cache"]) | set(uni["bf_commodities_cache"]))
    grid_ts = np.arange(cm.TS_START, cm.TS_END + 3600, 3600, dtype=np.int64)
    print(f"[panel] {len(syms)} syms x {len(grid_ts)} 1H bars ...", flush=True)
    panel = cm.load_1h_panel(syms, grid_ts)
    miss = [s for s in syms if not np.isfinite(panel[s]["cl"]).any()]
    cover = {s: int(np.isfinite(panel[s]["cl"]).sum()) for s in syms}
    print(f"[panel] symbols with zero 1H bars in window: {miss}", flush=True)

    frames = build_lane_frames()
    cands, cmeta = build_candidates_5(grid_ts, frames, stress=False)
    cands_st, _ = build_candidates_5(grid_ts, frames, stress=True)
    print(f"[cands] n={len(cands)} pre_shifted(entry bar opens BEFORE signal ts)={cmeta['pre_shifted']}",
          flush=True)

    base_cfg = c9r.RulesConfig()
    inv = cm.run_invariance_suite(grid_ts, panel, cands, base_cfg)
    print("[invariance]", json.dumps(inv), flush=True)

    is_end_idx = int(np.searchsorted(grid_ts, cm.TS_IS_END, side="left"))
    oos_start_idx = int(np.searchsorted(grid_ts, cm.TS_OOS_START, side="left"))

    r_full = cm.simulate(grid_ts, panel, cands, base_cfg)
    r_is = cm.simulate(grid_ts, panel, cands, base_cfg, t_end_idx=is_end_idx)
    r_oos = cm.simulate(grid_ts, panel, cands, base_cfg, t_start_idx=oos_start_idx)
    r_st = cm.simulate(grid_ts, panel, cands_st, base_cfg)

    print("\n=== 5-LANE RECONSTRUCTION (CORE9_CAP3_045_5K rules, lanes limited to 5/9) ===")
    print(f"FULL  ${r_full['end_eq']:,.2f} ({r_full['ret_pct']:+.2f}%) Sh={r_full['sh']:.2f} "
          f"MDD={r_full['mdd_close_pct']:+.2f}/{r_full['mdd_worst_pct']:+.2f}% "
          f"WD={r_full['worst_day_close_pct']:+.2f}/{r_full['worst_day_ib_pct']:+.2f}% "
          f"BrD={r_full['br_day_close_cnt']}/{r_full['br_day_ib_cnt']} "
          f"UB95={r_full['br_day_ib_ub95_pct']:.2f}% n={r_full['n_closed']}")
    print(f"IS    ${r_is['end_eq']:,.2f} ({r_is['ret_pct']:+.2f}%) Sh={r_is['sh']:.2f}")
    print(f"OOS   ${r_oos['end_eq']:,.2f} ({r_oos['ret_pct']:+.2f}%) Sh={r_oos['sh']:.2f}")
    print(f"STRESS ${r_st['end_eq']:,.2f} ({r_st['ret_pct']:+.2f}%) Sh={r_st['sh']:.2f} "
          f"MDD={r_st['mdd_close_pct']:+.2f}%")
    print("\nlane share %:", json.dumps(r_full["lane_share_pct"]))
    print("vetoes:", json.dumps(r_full["veto_counts"]))
    skew = lane_skew_report(r_full)
    print("\nlong/short R by lane:", json.dumps(skew, indent=2))

    # monthly P&L decomposition (for the payout-drought diagnosis)
    tr = pd.DataFrame(r_full["closed_trades"])
    tr["month"] = pd.to_datetime(tr["exit_ts"], unit="s", utc=True).dt.strftime("%Y-%m")
    mon = tr.groupby("month").agg(pnl=("pnl_usd", "sum"), n=("pnl_usd", "size"),
                                  r=("r_net", "sum")).round(2)
    print("\nmonthly closed pnl:\n", mon.to_string())
    lane_mon = tr.pivot_table(index="month", columns="venue", values="pnl_usd",
                              aggfunc="sum").round(0).fillna(0)
    print("\nmonthly pnl by lane:\n", lane_mon.to_string())

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_utc": pd.Timestamp.now(tz="UTC").isoformat(),
        "tag": args.tag,
        "note": "5/9 lanes rebuilt from Drive parquet; SP_EMA1597/NEST/VWAP6H/TL4H need missing P2 pickles",
        "data_coverage_1h_bars": cover,
        "cands_meta": cmeta,
        "invariance": inv,
        "full": summarize("full", r_full),
        "is": summarize("is", r_is),
        "oos": summarize("oos", r_oos),
        "stress": summarize("stress", r_st),
        "lane_skew": skew,
        "monthly_pnl": {k: v for k, v in mon.T.to_dict().items()},
        "monthly_lane_pnl": {c: lane_mon[c].to_dict() for c in lane_mon.columns},
        "daily_days": list(r_full["daily_days"]),
        "daily_rets": list(map(float, r_full["daily_rets"])),
        "daily_adv_ib": list(map(float, r_full["daily_adv_ib"])),
        "eq_close": list(map(float, r_full["eq_close"])),
        "closed_trades": r_full["closed_trades"],
        "elapsed_sec": round(time.time() - t_start, 1),
    }
    out = OUT_DIR / f"r1_repro_{args.tag}.json"
    out.write_text(json.dumps(payload), encoding="utf-8")
    print(f"\nSAVED -> {out} ({time.time()-t_start:.1f}s)")


if __name__ == "__main__":
    main()

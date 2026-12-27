#!/usr/bin/env python3
"""R5 — floor-buffer ladder: how much inverse-vol risk does the CFT 10% wall allow?"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
for p in (str(REPO), str(REPO / "research")):
    if p not in sys.path:
        sys.path.insert(0, p)

from coinglass_live_3058 import core9_rules as c9r
from research import canonical_mtm_simulator as cm
from research import r3_portfolio as r3
from research.audit_r1_repro import build_candidates_5, build_lane_frames
from research.rea_redteam_and_spotperp_audit import deflated_sharpe
from research.r3_run import carry_candidates

UNI = REPO / "research" / "brightfunded_delta_universe.json"
OUT = REPO / "research" / "r3_out"
MONTHS = [f"{y}-{m:02d}" for y, m in [(2025, 6 + i) for i in range(7)] + [(2026, 1 + i) for i in range(12)]]
PRIOR_M, NEW_TRIALS = 614, 12


def zero_stats(mp: dict) -> tuple[int, int]:
    vals = [mp.get(m, 0.0) for m in MONTHS]
    z, cur, best = 0, 0, 0
    for v in vals:
        if v == 0.0:
            z += 1
            cur += 1
            best = max(best, cur)
        else:
            cur = 0
    return z, best


def main() -> None:
    uni = json.loads(UNI.read_text(encoding="utf-8"))
    syms = sorted(set(uni["bf_crypto_cache"]) | set(uni["bf_commodities_cache"]))
    grid_ts = np.arange(cm.TS_START, cm.TS_END + 3600, 3600, dtype=np.int64)
    panel = cm.load_1h_panel(syms, grid_ts)
    r3.add_risk_features(panel, grid_ts)
    med = np.nanmedian(np.vstack([panel[s]["atr_pct"] for s in syms]), axis=0)
    for s in syms:
        panel[s]["_med_atr"] = med

    frames = build_lane_frames()
    c5, _ = build_candidates_5(grid_ts, frames, stress=False)
    c5s, _ = build_candidates_5(grid_ts, frames, stress=True)
    cfg = c9r.RulesConfig()
    oos = int(np.searchsorted(grid_ts, cm.TS_OOS_START, side="left"))

    rows = []
    def go(label, *, rs=1.0, clip=(0.4, 1.8), sm="invvol", cands=c5, pay=dict(policy="monthly"), **kw):
        r = r3.sim_v2(grid_ts, panel, cands, cfg, size_mode=sm, risk_scale=rs, invvol_clip=clip,
                      payout=pay, **kw)
        p = r.get("payout", {})
        z, st = zero_stats(p.get("month_paid", {}))
        ro = r3.sim_v2(grid_ts, panel, cands, cfg, size_mode=sm, risk_scale=rs, invvol_clip=clip,
                       t_start_idx=oos)
        rows.append({
            "label": label, "end_eq": r["end_eq"], "ret_pct": r["ret_pct"], "sh": r["sh"],
            "mdd_ib": r["mdd_ib_pct"], "wd_ib": r["worst_day_ib_pct"],
            "min_acct": r["min_eq_account"], "floor_buf": round(r["min_eq_account"] - r3.CFT["floor"], 2),
            "fail": r["fail_cft_4500"], "oos_sh": ro["sh"],
            "dsr_pct": round(100 * float(deflated_sharpe(pd.Series(r["daily_rets"]), m_trials=PRIOR_M + NEW_TRIALS)[1]), 1),
            "p1": p.get("p1_day"), "p2": p.get("p2_day"), "payouts": p.get("payouts", 0),
            "net_cash": p.get("net_cash_usd", 0.0), "cash": p.get("cash_banked_usd", 0.0),
            "resets": p.get("resets", 0),
            "zero_m": z, "streak": st, "n": r["n_closed"],
        })
        print(f"  {label:28s} end={r['end_eq']:8.2f} sh={r['sh']:5.2f} min={r['min_eq_account']:8.2f} "
              f"fail={r['fail_cft_4500']!s:5s} cash={p.get('net_cash_usd', 0.0):8.2f} n={r['n_closed']}", flush=True)

    print("[floor ladder]", flush=True)
    go("L0_base_heuristic", sm="heuristic")
    go("L1_invvol_rs1.00")
    go("L2_invvol_rs0.85", rs=0.85)
    go("L3_invvol_rs0.78", rs=0.78)
    go("L4_invvol_rs0.70", rs=0.70)
    go("L5_invvol_rs0.78_clip1.3", rs=0.78, clip=(0.5, 1.3))
    go("L6_invvol_rs1.00_stress", cands=c5s)
    go("L7_invvol_rs0.78_stress", rs=0.78, cands=c5s)
    go("L8_invvol_rs0.70_stress", rs=0.70, cands=c5s)
    go("L9_invvol_rs0.78_cftfee", rs=0.78, cost_tier="cft")
    go("L10_invvol_rs0.78_delay1", rs=0.78, delay_bars=1)
    go("L11_invvol_rs0.78_partial250", rs=0.78,
       pay=dict(policy="partial", threshold_usd=250, leave_buffer_pct=0.02))
    go("L12_invvol_rs0.78_thr250", rs=0.78, pay=dict(policy="threshold", threshold_usd=250))
    go("L13_invvol_rs0.78_biweekly", rs=0.78, pay=dict(policy="biweekly"))
    go("L14_invvol_rs0.78_nopayout", rs=0.78, pay=None)
    go("L15_invvol_rs0.78_phase_k1", rs=0.78, phase_sizing=dict(k=1.0, lo=0.5, hi=1.6))

    df = pd.DataFrame(rows)
    print("\n=== R5 FLOOR LADDER ===")
    print(df[["label", "end_eq", "ret_pct", "sh", "oos_sh", "mdd_ib", "min_acct", "floor_buf", "fail",
              "payouts", "net_cash", "zero_m", "streak", "n"]].to_string(index=False))
    (OUT / "r5_floor.json").write_text(json.dumps({"rows": rows}, default=str), encoding="utf-8")
    print("\nSAVED", OUT / "r5_floor.json")


if __name__ == "__main__":
    main()

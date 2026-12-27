#!/usr/bin/env python3
"""R7 — honest trial accounting + final statistics for the recommended configuration."""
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
from research.hf_04_ml_sizing_portfolio_bf import hansen_spa_p
from research.r3_run import block_bootstrap_ci, cp_ub95

OUT = REPO / "research" / "r3_out"
UNI = REPO / "research" / "brightfunded_delta_universe.json"
PRIOR = 614
NEW = {"r2_lanes_mirrors": 4, "r2_alpha_mechanisms": 3, "r2_carry_variants": 6,
       "r3_matrix": 23, "r4_winner": 19, "r5_floor": 16, "r6_policies": 6}
M = PRIOR + sum(NEW.values())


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
    is_end = int(np.searchsorted(grid_ts, cm.TS_IS_END, side="left"))
    cfg = c9r.RulesConfig()
    oos = int(np.searchsorted(grid_ts, cm.TS_OOS_START, side="left"))

    cfgs = {
        "L0_base": dict(size_mode="heuristic"),
        "L5_winner": dict(size_mode="invvol", risk_scale=0.78, invvol_clip=(0.5, 1.3)),
        "L15_winner_phase": dict(size_mode="invvol", risk_scale=0.78, invvol_clip=(0.5, 1.3),
                                 phase_sizing=dict(k=1.0, lo=0.5, hi=1.6)),
    }
    res = {}
    for name, kw in cfgs.items():
        full = r3.sim_v2(grid_ts, panel, c5, cfg, **kw)
        oo = r3.sim_v2(grid_ts, panel, c5, cfg, t_start_idx=oos, **kw)
        iss = r3.sim_v2(grid_ts, panel, c5, cfg, t_end_idx=is_end, **kw)
        st = r3.sim_v2(grid_ts, panel, c5s, cfg, **kw)
        dr, dr_o = full["daily_rets"], oo["daily_rets"]
        res[name] = {
            "full_sh": full["sh"], "is_sh": iss["sh"], "oos_sh": oo["sh"],
            "is_ret_pct": iss["ret_pct"], "full_ret_pct": full["ret_pct"],
            "stress_sh": st["sh"], "stress_mdd": st["mdd_ib_pct"], "stress_min_acct": st["min_eq_account"],
            "stress_fail": st["fail_cft_4500"], "stress_ret_pct": st["ret_pct"],
            "full_dsr_pct_at_m614": round(100 * float(deflated_sharpe(pd.Series(dr), m_trials=614)[1]), 1),
            "full_dsr_pct_at_m{}".format(M): round(100 * float(deflated_sharpe(pd.Series(dr), m_trials=M)[1]), 1),
            "oos_dsr_pct_at_m{}".format(M): round(100 * float(deflated_sharpe(pd.Series(dr_o), m_trials=M)[1]), 1),
            "spa_oos_p": hansen_spa_p(dr_o, n_boot=1000, blk=7, seed=42),
            "boot_full": block_bootstrap_ci(dr), "boot_oos": block_bootstrap_ci(dr_o),
            "ub95_ib_pct": round(100 * cp_ub95(full["br_day_ib_cnt"], full["n_days"]), 2),
            "max_day_pct": round(float(np.max(dr)) * 100, 2),
            "best_5_days_pct": round(float(np.sum(np.sort(dr)[-5:])) * 100, 2),
            "share_of_return_from_best5_pct": round(float(np.sum(np.sort(dr)[-5:]) / np.sum(dr)) * 100, 1),
            "min_acct": full["min_eq_account"], "fail": full["fail_cft_4500"],
            "mdd_ib": full["mdd_ib_pct"], "n": full["n_closed"],
        }
        print(name, json.dumps({k: v for k, v in res[name].items() if "boot" not in k}, default=str), flush=True)

    pub = json.loads((REPO / "coinglass_live_3058/data/runtime/equity_curve_5k.json").read_text())
    peq = np.array([p["safe"] for p in pub["points"]], dtype=float)
    pr = np.diff(peq) / peq[:-1]
    res["published_safe_curve"] = {
        "n_days": len(peq), "max_day_pct": round(float(pr.max()) * 100, 2),
        "min_day_pct": round(float(pr.min()) * 100, 2),
        "best_5_days_pct": round(float(np.sum(np.sort(pr)[-5:])) * 100, 2),
        "share_of_return_from_best5_pct": round(float(np.sum(np.sort(pr)[-5:]) / np.sum(pr)) * 100, 1),
        "sh_daily_ann": round(float(np.mean(pr) / np.std(pr, ddof=1) * np.sqrt(365)), 2),
    }
    print("published", json.dumps(res["published_safe_curve"]), flush=True)
    res["trial_accounting"] = {"prior": PRIOR, "new": NEW, "m_total": M}
    (OUT / "r7_stats.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    print("\nSAVED", OUT / "r7_stats.json", "| m_total =", M)


if __name__ == "__main__":
    main()

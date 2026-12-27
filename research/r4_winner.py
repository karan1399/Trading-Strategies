#!/usr/bin/env python3
"""R4 — winner validation: inverse-vol sizing, carry bottleneck breach, cost/delay stress, stats."""
from __future__ import annotations

import json
import math
import sys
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
from research import r3_portfolio as r3
from research.audit_r1_repro import build_candidates_5, build_lane_frames
from research.hf_04_ml_sizing_portfolio_bf import hansen_spa_p
from research.rea_redteam_and_spotperp_audit import deflated_sharpe
from research.r3_run import block_bootstrap_ci, carry_candidates, cp_ub95

UNI = REPO / "research" / "brightfunded_delta_universe.json"
OUT = REPO / "research" / "r3_out"
PRIOR_M = 614
NEW_TRIALS = 12      # H1..H3 mirrors + M1..M3 alphas + invvol/rp/voltgt/beta-budget + payout variants (see report)


def summarize(label, r, m_total):
    dr = r["daily_rets"]
    d = {
        "label": label, "end_eq": r["end_eq"], "ret_pct": r["ret_pct"], "sh": r["sh"],
        "mdd_ib": r["mdd_ib_pct"], "wd_ib": r["worst_day_ib_pct"], "brd_ib": r["br_day_ib_cnt"],
        "ub95_ib": round(100 * cp_ub95(r["br_day_ib_cnt"], r["n_days"]), 2), "n": r["n_closed"],
        "dsr_pct": round(100 * float(deflated_sharpe(pd.Series(dr), m_trials=m_total)[1]), 1),
    }
    if "payout" in r:
        p = r["payout"]
        mp = p["month_paid"]
        d["cft"] = {"p1": p["p1_day"], "p2": p["p2_day"], "payouts": p["payouts"],
                    "resets": p["resets"], "cash": p["cash_banked_usd"], "net_cash": p["net_cash_usd"],
                    "zero_m": sum(1 for v in mp.values() if v == 0.0),
                    "streak": p["zero_month_streak_max"], "months": mp}
    return d


def main() -> None:
    uni = json.loads(UNI.read_text(encoding="utf-8"))
    syms = sorted(set(uni["bf_crypto_cache"]) | set(uni["bf_commodities_cache"]))
    grid_ts = np.arange(cm.TS_START, cm.TS_END + 3600, 3600, dtype=np.int64)
    panel = cm.load_1h_panel(syms, grid_ts)
    r3.add_risk_features(panel, grid_ts)
    ap = np.vstack([panel[s]["atr_pct"] for s in syms])
    med = np.nanmedian(ap, axis=0)
    for s in syms:
        panel[s]["_med_atr"] = med

    frames = build_lane_frames()
    cands5, _ = build_candidates_5(grid_ts, frames, stress=False)
    cands_st, _ = build_candidates_5(grid_ts, frames, stress=True)
    carry = carry_candidates(grid_ts, rank=9)
    carry_front = carry_candidates(grid_ts, rank=-1)
    AV = tuple(c9r.CORE9_PROP_VENUES) + ("CARRY_XS_DRY",)
    LM = dict(c9r.CORE9_PROP_MULTS); LM["CARRY_XS_DRY"] = 0.60
    cfg = c9r.RulesConfig()
    cfg_nocap = c9r.RulesConfig(max_crypto_dir=None, max_dir=6)
    cfg_carry = c9r.RulesConfig(allowed_venues=AV, lane_mults=LM)
    cfg_carry_nocap = c9r.RulesConfig(allowed_venues=AV, lane_mults=LM, max_crypto_dir=None, max_dir=6)
    is_end = int(np.searchsorted(grid_ts, cm.TS_IS_END, side="left"))
    oos = int(np.searchsorted(grid_ts, cm.TS_OOS_START, side="left"))

    rows, raw = [], {}

    def run(label, *, cands=cands5, cfgx=cfg, **kw):
        r = r3.sim_v2(grid_ts, panel, cands, cfgx, **kw)
        rows.append(summarize(label, r, PRIOR_M + NEW_TRIALS))
        raw[label] = {k: v for k, v in r.items() if not isinstance(v, np.ndarray) and k != "closed_trades"}
        return r

    PAY = dict(policy="monthly")
    base = run("A_base_monthly", payout=PAY)
    # ── carry bottleneck: does the CAP3 crypto cap block the orthogonal lane? ──
    r_c = run("B_carry_prio9_CAP3", cands=cands5 + carry, cfgx=cfg_carry, payout=PAY)
    r_cf = run("C_carry_prio0_CAP3", cands=cands5 + carry_front, cfgx=cfg_carry, payout=PAY)
    r_cn = run("D_carry_prio0_noCAP3", cands=cands5 + carry_front, cfgx=cfg_carry_nocap, payout=PAY)
    print("[carry] veto counts base:", base["veto_counts"], flush=True)
    print("[carry] veto counts prio0:", r_cf["veto_counts"], flush=True)
    print("[carry] lane pnl prio0:", r_cf["lane_pnl"], flush=True)

    # ── inverse-vol validation ladder ──
    run("E_invvol_monthly", size_mode="invvol", payout=PAY)
    run("F_invvol_cftfee", size_mode="invvol", cost_tier="cft", payout=PAY)
    run("G_invvol_stress18", size_mode="invvol", cands=cands_st, payout=PAY)
    run("H_invvol_delay1", size_mode="invvol", delay_bars=1, payout=PAY)
    run("I_invvol_biweekly", size_mode="invvol", payout=dict(policy="biweekly"))
    run("J_invvol_thr250", size_mode="invvol", payout=dict(policy="threshold", threshold_usd=250))
    run("K_invvol_thr400", size_mode="invvol", payout=dict(policy="threshold", threshold_usd=400))
    run("L_invvol_phase_k1", size_mode="invvol", payout=PAY, phase_sizing=dict(k=1.0, lo=0.5, hi=1.6))
    run("M_invvol_partial250", size_mode="invvol",
        payout=dict(policy="partial", threshold_usd=250, leave_buffer_pct=0.02))
    run("N_invvol_carry", size_mode="invvol", cands=cands5 + carry_front, cfgx=cfg_carry, payout=PAY)
    run("O_invvol_carry_repl_VOL", size_mode="invvol", cfgx=cfg_carry,
        cands=[c for c in cands5 if c.venue != "VOLEXP_DRY"] + carry_front, payout=PAY)

    # ── IS / OOS split of the winner ──
    for tag, kw in (("IS", dict(t_end_idx=is_end)), ("OOS", dict(t_start_idx=oos))):
        for lbl, sm in (("base", "heuristic"), ("invvol", "invvol")):
            rr = r3.sim_v2(grid_ts, panel, cands5, cfg, size_mode=sm, **kw)
            rows.append({"label": f"SPLIT_{tag}_{lbl}", "end_eq": rr["end_eq"], "ret_pct": rr["ret_pct"],
                         "sh": rr["sh"], "mdd_ib": rr["mdd_ib_pct"], "wd_ib": rr["worst_day_ib_pct"],
                         "brd_ib": rr["br_day_ib_cnt"], "ub95_ib": round(100 * cp_ub95(rr["br_day_ib_cnt"], rr["n_days"]), 2),
                         "n": rr["n_closed"],
                         "dsr_pct": round(100 * float(deflated_sharpe(pd.Series(rr["daily_rets"]),
                                                                     m_trials=PRIOR_M + NEW_TRIALS)[1]), 1)})

    # ── statistics of the winner ──
    win_full = r3.sim_v2(grid_ts, panel, cands5, cfg, size_mode="invvol")
    win_oos = r3.sim_v2(grid_ts, panel, cands5, cfg, size_mode="invvol", t_start_idx=oos)
    base_oos = r3.sim_v2(grid_ts, panel, cands5, cfg, t_start_idx=oos)
    stats = {
        "m_trials_total": PRIOR_M + NEW_TRIALS,
        "invvol": {
            "full_sh": win_full["sh"],
            "full_dsr_pct": round(100 * deflated_sharpe(pd.Series(win_full["daily_rets"]), m_trials=PRIOR_M + NEW_TRIALS)[1], 1),
            "oos_sh": win_oos["sh"],
            "oos_dsr_pct": round(100 * deflated_sharpe(pd.Series(win_oos["daily_rets"]), m_trials=PRIOR_M + NEW_TRIALS)[1], 1),
            "spa_oos_p": hansen_spa_p(win_oos["daily_rets"], n_boot=1000, blk=7, seed=42),
            "boot_full": block_bootstrap_ci(win_full["daily_rets"]),
            "boot_oos": block_bootstrap_ci(win_oos["daily_rets"]),
        },
        "base": {
            "full_sh": base["sh"],
            "full_dsr_pct": round(100 * deflated_sharpe(pd.Series(base["daily_rets"]), m_trials=PRIOR_M + NEW_TRIALS)[1], 1),
            "oos_sh": base_oos["sh"],
            "oos_dsr_pct": round(100 * deflated_sharpe(pd.Series(base_oos["daily_rets"]), m_trials=PRIOR_M + NEW_TRIALS)[1], 1),
            "spa_oos_p": hansen_spa_p(base_oos["daily_rets"], n_boot=1000, blk=7, seed=42),
        },
        "delta_oos_sh": round(win_oos["sh"] - base_oos["sh"], 2),
        "daily_corr_base_invvol": None,
    }
    n = min(len(base["daily_rets"]), len(win_full["daily_rets"]))
    stats["daily_corr_base_invvol"] = round(float(np.corrcoef(base["daily_rets"][:n], win_full["daily_rets"][:n])[0, 1]), 3)
    print("\n[stats]", json.dumps(stats, indent=1), flush=True)

    df = pd.DataFrame(rows)
    print("\n=== R4 TABLE ===")
    print(df[["label", "end_eq", "ret_pct", "sh", "mdd_ib", "wd_ib", "brd_ib", "ub95_ib", "n", "dsr_pct"]]
          .to_string(index=False))
    if "cft" in df:
        cf = df[["label", "cft"]].dropna()
        cf = cf.assign(payouts=cf.cft.map(lambda x: x["payouts"]), net=cf.cft.map(lambda x: x["net_cash"]),
                       zero=cf.cft.map(lambda x: x["zero_m"]), streak=cf.cft.map(lambda x: x["streak"]),
                       p1=cf.cft.map(lambda x: x["p1"]), p2=cf.cft.map(lambda x: x["p2"]))
        print("\n=== CFT LAYER ===")
        print(cf[["label", "p1", "p2", "payouts", "net", "zero", "streak"]].to_string(index=False))

    (OUT / "r4_winner.json").write_text(json.dumps({"rows": rows, "stats": stats, "raw": raw}, default=str),
                                        encoding="utf-8")
    print("\nSAVED", OUT / "r4_winner.json")


if __name__ == "__main__":
    main()

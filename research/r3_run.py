#!/usr/bin/env python3
"""R3b — full experiment matrix: sizing, caps, costs, delay, exits, payout/barrier control.

Every row is produced by `r3_portfolio.sim_v2`, which is parity-verified against the canonical
`cm.simulate` (research/r3_validate.py).  Trials are counted explicitly in the output.
"""
from __future__ import annotations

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
from research import r3_portfolio as r3
from research.audit_r1_repro import build_candidates_5, build_lane_frames
from research.hf_04_ml_sizing_portfolio_bf import hansen_spa_p
from research.rea_redteam_and_spotperp_audit import deflated_sharpe

UNI = REPO / "research" / "brightfunded_delta_universe.json"
OUT = REPO / "research" / "r3_out"
PRIOR_M = 614


def carry_candidates(grid_ts: np.ndarray, *, hold_bars_1h: int = 72, per_side: int = 1,
                     lane="CARRY_XS_DRY", rank: int = 9) -> list:
    """Turn the validated funding-dispersion mechanism into canonical Candidate objects."""
    from research.r2b_alpha import prep
    from research.r2c_carry import carry_xs
    bf32 = sorted(json.loads(UNI.read_text())["bf_crypto_cache"])
    P = {s: prep(s) for s in bf32}
    for s, d in P.items():
        d["idx"] = {int(t): i for i, t in enumerate(d["ts"])}
    df = carry_xs(P, 6.5, weekly=True, top_n=3, hold=42)
    if df.empty:
        return []
    df["day"] = pd.to_datetime(df.ts_entry, unit="s", utc=True).dt.strftime("%Y-%m-%d")
    out = []
    # keep at most `per_side` newest entries per symbol-day-side to respect prop slot capacity
    for (side, day), grp in df.groupby(["side", "day"]):
        for _, r in grp.head(per_side).iterrows():
            bi = int(np.searchsorted(grid_ts, int(r.ts_entry), side="left"))
            if bi >= len(grid_ts) - 1:
                continue
            out.append(cm.Candidate(
                venue=lane, sym=str(r.sym).upper(), side=str(r.side), is_crypto=True,
                ts_entry=int(r.ts_entry), entry_bar=bi, sl_orig=float(r.sl_px),
                tp_r=99.0, tr_atr=0.0, tr_at=99.0, floor_r=0.0, atr_e=float(r.atr),
                early_cut_bars=0, early_cut_mfe=0.0, max_bars=hold_bars_1h, qvol24=float(r.qvol24),
                fee_bp_rt=6.5, sl_slip_r=0.10, swap_bp_8h=0.0, lane_rank=rank,
                raw_entry_px=float(r.entry_px)))
    out.sort(key=lambda c: (c.entry_bar, c.lane_rank, -c.qvol24, c.sym))
    return out


def cp_ub95(k: int, n: int) -> float:
    return cm.clopper_pearson_ub95(k, n)


def block_bootstrap_ci(dr: np.ndarray, blk: int = 7, n_boot: int = 2000, seed: int = 7) -> dict:
    rng = np.random.default_rng(seed)
    n = len(dr)
    if n < 30:
        return {}
    sh = []
    nb = n // blk
    for _ in range(n_boot):
        starts = rng.integers(0, n - blk, nb)
        s = np.concatenate([dr[st:st + blk] for st in starts])
        sd = s.std(ddof=1)
        sh.append(s.mean() / sd * math.sqrt(365) if sd > 1e-12 else 0.0)
    sh = np.array(sh)
    return {"sh_lo95": round(float(np.percentile(sh, 2.5)), 2),
            "sh_hi95": round(float(np.percentile(sh, 97.5)), 2),
            "sh_med": round(float(np.median(sh)), 2)}


def row(label, r, *, extra=None) -> dict:
    dr = r["daily_rets"]
    m = len(dr)
    with np.errstate(invalid="ignore"):
        dsr_oo = deflated_sharpe(pd.Series(dr), m_trials=PRIOR_M)[1] if m > 30 else float("nan")
    d = {
        "label": label,
        "end_eq": r["end_eq"], "ret_pct": r["ret_pct"], "sh": r["sh"],
        "mdd_ib": r["mdd_ib_pct"], "wd_ib": r["worst_day_ib_pct"],
        "brd_ib": r["br_day_ib_cnt"], "ub95_ib": round(100 * cp_ub95(r["br_day_ib_cnt"], m), 2),
        "n_closed": r["n_closed"],
        "dsr_pct": round(100 * float(dsr_oo), 1) if math.isfinite(dsr_oo) else None,
        "lane_share": r["lane_share_pct"],
        "lane_pnl": r["lane_pnl"],
    }
    if "payout" in r:
        p = r["payout"]
        mp = p["month_paid"]
        d["cft"] = {
            "p1": p["p1_day"], "p2": p["p2_day"], "payouts": p["payouts"], "resets": p["resets"],
            "cash_banked": p["cash_banked_usd"], "net_cash": p["net_cash_usd"],
            "zero_months": sum(1 for v in mp.values() if v == 0.0),
            "zero_streak_max": p["zero_month_streak_max"],
            "months": mp,
        }
    if extra:
        d.update(extra)
    return d


def main() -> None:
    t0 = time.time()
    OUT.mkdir(parents=True, exist_ok=True)
    uni = json.loads(UNI.read_text(encoding="utf-8"))
    syms = sorted(set(uni["bf_crypto_cache"]) | set(uni["bf_commodities_cache"]))
    grid_ts = np.arange(cm.TS_START, cm.TS_END + 3600, 3600, dtype=np.int64)
    panel = cm.load_1h_panel(syms, grid_ts)
    r3.add_risk_features(panel, grid_ts)

    # cross-sectional median ATR% per bar (causal, used by inverse-vol sizing)
    ap = np.vstack([panel[s]["atr_pct"] for s in syms])
    med_atr = np.nanmedian(ap, axis=0)
    for s in syms:
        panel[s]["_med_atr"] = med_atr

    frames = build_lane_frames()
    cands5, _ = build_candidates_5(grid_ts, frames, stress=False)
    cands_st, _ = build_candidates_5(grid_ts, frames, stress=True)
    carry = carry_candidates(grid_ts)
    print(f"[setup] 5-lane cands={len(cands5)} carry_cands={len(carry)} ({time.time()-t0:.1f}s)", flush=True)

    is_end_idx = int(np.searchsorted(grid_ts, cm.TS_IS_END, side="left"))
    oos_idx = int(np.searchsorted(grid_ts, cm.TS_OOS_START, side="left"))
    cfg = c9r.RulesConfig()
    rows = []
    raw = {}

    def run(label, *, cands=None, cfgx=None, extra=None, **kw):
        c = cands if cands is not None else cands5
        cf = cfgx or cfg
        r = r3.sim_v2(grid_ts, panel, c, cf, **kw)
        rows.append(row(label, r, extra=extra))
        raw[label] = {k: v for k, v in r.items() if not isinstance(v, np.ndarray) and k != "closed_trades"}
        return r

    # ── 0. baseline & lane-set ablations ───────────────────────────────────────────
    base = run("BASE5_045_CAP3 (verified reconstruction)", payout=dict(policy="monthly"))
    run("BASE5_045_CAP3_nopayout")
    run("BASE5+carry", cands=cands5 + carry, payout=dict(policy="monthly"))
    run("BASE5_stress18bp", cands=cands_st, payout=dict(policy="monthly"))
    run("BASE5_cft6.5bp", cost_tier="cft", payout=dict(policy="monthly"))
    run("BASE5_delay1bar", delay_bars=1, payout=dict(policy="monthly"))

    # ── 1. portfolio construction ──────────────────────────────────────────────────
    run("SIZE_invvol", size_mode="invvol", payout=dict(policy="monthly"))
    run("SIZE_rp", size_mode="rp", payout=dict(policy="monthly"))
    run("SIZE_voltgt", size_mode="voltgt", payout=dict(policy="monthly"))
    cfg_bb = c9r.RulesConfig(max_crypto_dir=None, max_dir=6)
    run("SIZE_beta_budget", size_mode="beta_budget", cfgx=cfg_bb, payout=dict(policy="monthly"))
    run("CAPS_no_crypto_cap", cfgx=cfg_bb, payout=dict(policy="monthly"))

    # ── 2. payout policies + phase-aware sizing ───────────────────────────────────
    run("PAY_biweekly", payout=dict(policy="biweekly"))
    run("PAY_thr250", payout=dict(policy="threshold", threshold_usd=250))
    run("PAY_thr400", payout=dict(policy="threshold", threshold_usd=400))
    run("PAY_partial250_2pct", payout=dict(policy="partial", threshold_usd=250, leave_buffer_pct=0.02))
    run("PHASE_cushion_k1", payout=dict(policy="monthly"), phase_sizing=dict(k=1.0, lo=0.5, hi=1.6))
    run("PHASE_cushion_k15", payout=dict(policy="monthly"), phase_sizing=dict(k=1.5, lo=0.5, hi=1.8))
    run("PHASE_flat_near_target", payout=dict(policy="monthly"), phase_sizing=dict(kind="flat_near_target"))

    # ── 3. pruning (this is the *IS-blind* view; IS-only selection done below) ─────
    def drop(*vs):
        return [c for c in cands5 if c.venue not in vs]

    run("PRUNE_no_VOLEXP", cands=drop("VOLEXP_DRY"), payout=dict(policy="monthly"))
    run("PRUNE_no_VOLEXP_LAG", cands=drop("VOLEXP_DRY", "BTC_LAG_DRY"), payout=dict(policy="monthly"))
    run("PRUNE_no_COMM7", cands=drop("COMM7_DRY"), payout=dict(policy="monthly"))
    run("PRUNE_only_COMM7_FIB", cands=[c for c in cands5 if c.venue in ("COMM7_DRY", "FIB_GP_DRY")])

    # ── 4. IS-only lane selection -> single OOS test ───────────────────────────────
    lane_is = {}
    for v in sorted({c.venue for c in cands5}):
        rr = r3.sim_v2(grid_ts, panel, [c for c in cands5 if c.venue == v], cfg, t_end_idx=is_end_idx)
        lane_is[v] = {"is_ret": rr["ret_pct"], "is_sh": rr["sh"], "is_mdd": rr["mdd_ib_pct"],
                      "is_n": rr["n_closed"]}
    keep = [v for v, d in lane_is.items() if d["is_sh"] > 0.35 and d["is_n"] >= 20]
    print("[IS lane screen]", json.dumps(lane_is), "\n  keep =", keep, flush=True)
    run("IS_SELECT_kEEP", cands=[c for c in cands5 if c.venue in keep],
        extra={"is_selected": keep})

    # ── 5. statistics on the baseline ─────────────────────────────────────────────
    dr_full = base["daily_rets"]
    dr_oos = r3.sim_v2(grid_ts, panel, cands5, cfg, t_start_idx=oos_idx)["daily_rets"]
    stats = {
        "full_sh": base["sh"], "full_dsr_pct": round(100 * deflated_sharpe(pd.Series(dr_full), m_trials=PRIOR_M)[1], 1),
        "oos_sh": round(float(np.mean(dr_oos) / np.std(dr_oos, ddof=1) * math.sqrt(365)), 2),
        "oos_dsr_pct": round(100 * deflated_sharpe(pd.Series(dr_oos), m_trials=PRIOR_M)[1], 1),
        "spa_oos_p": hansen_spa_p(dr_oos, n_boot=1000, blk=7, seed=42),
        "bootstrap_full": block_bootstrap_ci(dr_full),
        "bootstrap_oos": block_bootstrap_ci(dr_oos),
    }
    print("[stats]", json.dumps(stats), flush=True)

    df = pd.DataFrame(rows)
    cols = ["label", "end_eq", "ret_pct", "sh", "mdd_ib", "wd_ib", "brd_ib", "ub95_ib",
            "n_closed", "dsr_pct"]
    print("\n=== RANKED TABLE (verified 5-lane reconstruction base) ===")
    print(df[cols].sort_values("ret_pct", ascending=False).to_string(index=False))
    if "cft" in df.columns:
        cft = df[["label", "cft"]].copy()
        cft["payouts"] = cft["cft"].map(lambda x: x.get("payouts") if isinstance(x, dict) else None)
        cft["net_cash"] = cft["cft"].map(lambda x: x.get("net_cash") if isinstance(x, dict) else None)
        cft["zero_m"] = cft["cft"].map(lambda x: x.get("zero_months") if isinstance(x, dict) else None)
        cft["streak"] = cft["cft"].map(lambda x: x.get("zero_streak_max") if isinstance(x, dict) else None)
        print("\n=== CFT PAYOUT LAYER ===")
        print(cft[["label", "payouts", "net_cash", "zero_m", "streak"]].to_string(index=False))

    payload = {"generated_utc": pd.Timestamp.now(tz="UTC").isoformat(), "rows": rows,
               "stats": stats, "lane_is": lane_is, "raw": raw,
               "daily": {"days": base["daily_days"], "rets": list(map(float, base["daily_rets"])),
                         "adv_ib": list(map(float, base["daily_adv_ib"]))},
               "elapsed_sec": round(time.time() - t0, 1)}
    (OUT / "r3_run.json").write_text(json.dumps(payload, default=str), encoding="utf-8")
    print(f"\nSAVED {OUT/'r3_run.json'} ({time.time()-t0:.1f}s)")


if __name__ == "__main__":
    main()

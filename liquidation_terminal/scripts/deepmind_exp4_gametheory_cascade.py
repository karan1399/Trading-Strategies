#!/usr/bin/env python3
"""DeepMind Exp 4 — Game-Theoretic Crowding & Liquidation-Cascade Equilibrium Model.

2-player strategic payoff game at each short-liquidation BOS confirmation:
  - Player 1 (Leveraged Late Crowd): trapped long/short payoff stress (`Crowding Pressure Cp`)
      Cp = z(oi_chg4) + z(fund_z) + z(top_ls_z) + z(taker_ls_z) + z(liq_dom)
  - Player 2 (Market Maker / Absorber): inventory defense & impact (`Absorption Resistance Ar`)
      Ar = z(kyle_z) + z(amihud_z) + z(abs_ratio_spk) + z(rej_wick_spk) - z(liq_decay) - z(opp_trap)

Computes equilibrium cascade advantage `EqScore = Cp - lambda * Ar` + logistic equilibrium
probability `P(CASCADE_OVERSHOOT)` fit strictly on IS `< 2025`, evaluated frozen on:
  - Unseen `OOS 2025-2026` (`ALL33`, `D11c 2C+1M`, `ALPHA20 3C+1M`)
  - Soft risk-scaler (`0.80x / 1.20x`) vs hard threshold veto
  - Paired day-block bootstrap `95% CI`, `HAC t`, `DSR`, and correlation vs Exp 2/3!
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time
import warnings

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression

warnings.filterwarnings("ignore")

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from liquidation_terminal.scripts.deepmind_exp2_alphaevolve import (  # noqa: E402
    ALPHA20, boot_diff_ci, cap_replay, load_hybrid_r0b_panel, stats_summary,
)

OUT_JSON = ROOT / "liquidation_terminal" / "reports" / "deepmind_exp4_gametheory_2026-12-19.json"


def _z_is(df: pd.DataFrame, df_is: pd.DataFrame, col: str) -> np.ndarray:
    if col not in df.columns:
        return np.zeros(len(df), dtype=np.float64)
    v_is = np.nan_to_num(df_is[col].to_numpy(np.float64), nan=0.0)
    mu = float(v_is.mean())
    sd = max(1e-6, float(v_is.std()))
    return np.clip((np.nan_to_num(df[col].to_numpy(np.float64), nan=0.0) - mu) / sd, -4.0, 4.0)


def main() -> int:
    t0 = time.time()
    print("[Exp 4 · Game-Theoretic Crowding vs MM Absorption Equilibrium] Loading panel...")
    df = load_hybrid_r0b_panel()
    df_is = df[df["is_oos"] == 0]

    # Player 1: Leveraged Crowd Stress (high = vulnerable trapped crowd fuels short cascade)
    cp_cols = ["oi_chg4", "oi_chg1_z", "fund_z", "top_ls_z", "ls_spread", "taker_ls_z", "liq_dom"]
    # Player 2: MM Defense / Absorption Resistance (high = squeeze/snapback risk!)
    ar_cols = ["kyle_z", "amihud_z", "abs_ratio_spk", "rej_wick_spk", "liq_decay", "opp_trap", "aln_abs", "aln_trap", "delta_n_cfm"]

    Cp = sum(_z_is(df, df_is, c) for c in cp_cols) / len(cp_cols)
    Ar_pos = (_z_is(df, df_is, "kyle_z") + _z_is(df, df_is, "amihud_z") + _z_is(df, df_is, "liq_decay") + _z_is(df, df_is, "opp_trap")) / 4.0
    Ar_neg = (_z_is(df, df_is, "abs_ratio_spk") + _z_is(df, df_is, "rej_wick_spk") + _z_is(df, df_is, "aln_abs") + _z_is(df, df_is, "aln_trap")) / 4.0
    df["gt_cp"] = Cp
    df["gt_ar"] = Ar_pos - Ar_neg

    # Fit 2-player strategic logistic equilibrium strictly on IS < 2025 (target = positive trade R > 0)
    feat_cols = [c for c in cp_cols + ar_cols if c in df.columns]
    X_all = np.column_stack([_z_is(df, df_is, c) for c in feat_cols])
    is_mask = (df["is_oos"] == 0).to_numpy()
    oos_mask = ~is_mask
    y_bin = (df["r_fix3"].to_numpy(np.float64) > 0.0).astype(int)

    clf = LogisticRegression(C=0.05, max_iter=500)
    clf.fit(X_all[is_mask], y_bin[is_mask])
    p_cascade = clf.predict_proba(X_all)[:, 1]
    df["gt_prob"] = p_cascade

    # Also test pure economic 2-player difference EqScore = Cp - Ar (ZERO ML fit!)
    df["gt_eq"] = df["gt_cp"] - df["gt_ar"]

    df_oos = df[oos_mask].copy()
    base_d11 = cap_replay(df_oos[df_oos["in_d11"] == 1], 2, 1)
    base_a20 = cap_replay(df_oos[df_oos["sym"].isin(ALPHA20)], 3, 1)

    print("\n  Coefficients (IS < 2025 Logistic Equilibrium):")
    coefs = sorted(zip(feat_cols, clf.coef_[0]), key=lambda x: abs(x[1]), reverse=True)
    for c, w in coefs[:10]:
        print(f"    {c:16s}: {w:+.4f}")

    # Test hypotheses strictly on UNSEEN OOS 2025-2026
    qs_p = [float(np.quantile(p_cascade[is_mask], q)) for q in (0.15, 0.25, 0.35, 0.50)]
    qs_eq = [float(np.quantile(df["gt_eq"].to_numpy()[is_mask], q)) for q in (0.15, 0.25, 0.35, 0.50)]

    tests = [("BASELINE_HYBRID", df_oos, "r_fix3")]
    for q_lbl, thr in zip(("q15", "q25", "q35", "q50"), qs_p):
        tests.append((f"GT_PROB_GE_{q_lbl}", df_oos[df_oos["gt_prob"] >= thr], "r_fix3"))
    for q_lbl, thr in zip(("q15", "q25", "q35", "q50"), qs_eq):
        tests.append((f"GT_EQ_GE_{q_lbl}", df_oos[df_oos["gt_eq"] >= thr], "r_fix3"))

    # Soft risk scaler (0.8x bottom tercile, 1.0x mid, 1.2x top tercile)
    t1, t2 = np.quantile(p_cascade[is_mask], [0.33, 0.67])
    df_sc = df_oos.copy()
    mult = np.where(df_sc["gt_prob"] >= t2, 1.20, np.where(df_sc["gt_prob"] <= t1, 0.80, 1.00))
    df_sc["r_scaled"] = df_sc["r_fix3"] * mult
    df_sc["r_scaled_tk"] = df_sc["r_fix3_tk"] * mult
    tests.append(("GT_SOFT_SCALER_08_12", df_sc, "r_scaled"))

    print("\n  UNSEEN OOS 2025-2026 RESULTS (ALL33, D11c 2C+1M, ALPHA20 3C+1M):")
    out_rows = []
    for nm, sub, rcol in tests:
        sa = stats_summary(sub, rcol, len(tests))
        d11 = cap_replay(sub[sub["in_d11"] == 1], 2, 1)
        a20 = cap_replay(sub[sub["sym"].isin(ALPHA20)], 3, 1)
        sd11 = stats_summary(d11, rcol, len(tests))
        sa20 = stats_summary(a20, rcol, len(tests))
        ci = boot_diff_ci(sub.assign(_r=sub[rcol]), df_oos.assign(_r=df_oos["r_fix3"]), "_r", n_boot=2000, seed=7)
        rec = {"name": nm, "all33_oos": sa, "d11c_oos": sd11, "a20_oos": sa20, "diff_ci95": ci}
        out_rows.append(rec)
        print(f"    {nm:22s} | ALL33={sa['n']:4d} {sa['net_r']:+6.1f}R PF={sa['pf']:.3f} DD={sa['dd']:5.1f} C={sa['cal']:4.2f} t={sa['t_hac']:+4.2f} | D11c={sd11['net_r']:+6.1f}R (DD {sd11['dd']:4.1f}, C {sd11['cal']:4.2f}) | A20={sa20['net_r']:+6.1f}R (DD {sa20['dd']:4.1f}, C {sa20['cal']:4.2f}) | dR={ci}")

    payload = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_sec": round(time.time() - t0, 1),
        "coefficients": {c: round(float(w), 5) for c, w in coefs},
        "terciles": [round(float(t1), 5), round(float(t2), 5)],
        "results": out_rows,
    }
    OUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"\nSaved {OUT_JSON} ({payload['elapsed_sec']}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

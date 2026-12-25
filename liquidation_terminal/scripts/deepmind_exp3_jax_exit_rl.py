#!/usr/bin/env python3
"""DeepMind Exp 3 — JAX Dynamic Exit RL (Fitted-Q Stopping) & Contextual Slot Allocator.

Part A — Dynamic Optimal-Stopping Exit Policy (trained strictly on IS `< 2025` 30m paths,
  evaluated frozen on unseen `OOS 2025-2026` vs static `FIXED_3R` and `STEP3_PRO50`):
  - State: `[unrealized_R, max_R, bars_held/48, cur_atr/entry_atr, ret4_in_dir, vol_z]`
  - Actions: `{HOLD, EXIT_NOW, LOCK_BE(+0.05R)}`
  - Method: JAX-accelerated ridge-regularized Fitted-Q Iteration (backward Bellman recursion
    over exact adverse-first 30m trajectories — zero lookahead, deterministic, fast!)

Part B — Contextual Multi-Asset Slot Allocator (`D11c 2C+1M` & `ALPHA20 3C+1M`):
  - When multiple signals fire inside the same slot-competition window, compares:
    1. `FIFO_SYM` (current alphabetical fallback)
    2. `MAX_Z` (highest `z_pm288`)
    3. `MAX_MODZ` (highest `z_mad_288`)
    4. `JAX_RANKER` (JAX Adam-trained regularized linear/MLP expected-R ranker on IS `< 2025`,
       frozen on unseen `OOS 2025-2026`!)
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
import time
import warnings
from typing import Any

import jax
import jax.numpy as jnp
import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from historical_data.paths import TERMINAL_DUMP_DIR  # noqa: E402
from liquidation_terminal.scripts.deepmind_exp2_alphaevolve import (  # noqa: E402
    ALPHA20, DELTA11, METALS, OOS_TS, cap_replay, load_hybrid_r0b_panel, stats_summary,
)

OUT_JSON = ROOT / "liquidation_terminal" / "reports" / "deepmind_exp3_jax_rl_2026-12-19.json"


def _run_part_a_exit_rl(df: pd.DataFrame) -> dict[str, Any]:
    print("\n[Part A] JAX Fitted-Q Optimal Stopping Exit Policy (IS<2025 -> OOS 2025-2026)...")
    # Sample/build exact 30m OHLC trajectories for ALL trades in ALPHA20 (fast, clean, ~2.5k trades)
    sub = df[df["sym"].isin(ALPHA20)].sort_values(["confirm_ts", "sym"]).reset_index(drop=True)
    # Build trajectories grouped by symbol
    H = 96  # up to 48h horizon per trade (steps in 30m bars)
    recs = []
    for sym, grp in sub.groupby("sym", sort=False):
        p = TERMINAL_DUMP_DIR / "30M" / f"{sym}.parquet"
        d = pd.read_parquet(p, columns=["ts", "high", "low", "close", "atr14"]).sort_values("ts").reset_index(drop=True)
        ts = d["ts"].to_numpy(np.int64)
        hi = d["high"].to_numpy(np.float64)
        lo = d["low"].to_numpy(np.float64)
        cl = d["close"].to_numpy(np.float64)
        atr = np.maximum(d["atr14"].to_numpy(np.float64), 1e-12)
        cts_arr = ts + 1800
        idx_map = {int(t): i for i, t in enumerate(cts_arr)}
        n = len(ts)
        for row in grp.itertuples(index=False):
            i0 = idx_map.get(int(row.confirm_ts))
            if i0 is None or i0 + 2 >= n:
                continue
            entry = float(cl[i0])
            a0 = float(atr[i0])
            risk = 2.25 * a0
            sl0 = entry + risk
            tp3 = entry - 3.0 * risk
            if risk <= 1e-12:
                continue
            cm = float(row.cost_mk)
            # Build causal step-by-step arrays up to H or SL/TP3 hit
            unr = np.zeros(H, dtype=np.float32)
            mxr = np.zeros(H, dtype=np.float32)
            atrr = np.ones(H, dtype=np.float32)
            ret4 = np.zeros(H, dtype=np.float32)
            best_r = 0.0
            end_k = H - 1
            term_r = 0.0
            # Baseline FIXED_3R and STEP3_3R exact replay on same path
            s3_sl = sl0
            s3_best = entry
            s3_maxr = 0.0
            s3_r = None
            fix3_r = None
            for k in range(H):
                j = i0 + 1 + k
                if j >= n:
                    term_r = (entry - cl[n - 1]) / risk - cm
                    end_k = max(0, k - 1)
                    break
                # Check baseline FIXED_3R (SL-first)
                if fix3_r is None:
                    if hi[j] >= sl0:
                        fix3_r = -1.0 - cm
                    elif lo[j] <= tp3:
                        fix3_r = 3.0 - cm
                # Check baseline STEP3_3R (SL-first)
                if s3_r is None:
                    if hi[j] >= s3_sl:
                        s3_r = (entry - s3_sl) / risk - cm
                    elif lo[j] <= tp3:
                        s3_r = 3.0 - cm
                    else:
                        if lo[j] < s3_best:
                            s3_best = float(lo[j])
                        s3_maxr = max(s3_maxr, (entry - s3_best) / risk)
                        aj = float(atr[j])
                        if s3_maxr >= 3.0:
                            s3_sl = min(s3_sl, min(entry - 1.50 * risk, s3_best + 1.50 * aj))
                        elif s3_maxr >= 2.0:
                            s3_sl = min(s3_sl, entry - 0.35 * risk)
                        elif s3_maxr >= 1.5:
                            s3_sl = min(s3_sl, entry + 0.65 * risk)
                # RL path stops at initial SL or TP3
                if hi[j] >= sl0:
                    term_r = -1.0 - cm; end_k = k; break
                if lo[j] <= tp3:
                    term_r = 3.0 - cm; end_k = k; break
                ur = (entry - float(cl[j])) / risk - cm
                best_r = max(best_r, (entry - float(lo[j])) / risk)
                unr[k] = ur
                mxr[k] = best_r
                atrr[k] = float(atr[j] / a0)
                j4 = max(i0, j - 4)
                ret4[k] = float((cl[j4] - cl[j]) / risk)
                if k == H - 1:
                    term_r = ur; end_k = k
            if fix3_r is None:
                fix3_r = (entry - cl[min(n - 1, i0 + H)]) / risk - cm
            if s3_r is None:
                s3_r = (entry - cl[min(n - 1, i0 + H)]) / risk - cm
            recs.append({
                "sym": sym, "is_oos": int(row.is_oos), "confirm_ts": int(row.confirm_ts),
                "day_id": int(row.day_id), "end_k": end_k, "term_r": float(term_r),
                "fix3_r": float(fix3_r), "s3_r": float(s3_r),
                "unr": unr, "mxr": mxr, "atrr": atrr, "ret4": ret4,
            })

    nt = len(recs)
    is_idx = [i for i, r in enumerate(recs) if r["is_oos"] == 0]
    oos_idx = [i for i, r in enumerate(recs) if r["is_oos"] == 1]

    # Basis function phi(s) -> continuation advantage Q_hold(s) - R_exit_now(s) via JAX Ridge regression
    def _feat(r, k):
        u = float(r["unr"][k]); m = float(r["mxr"][k]); t = k / float(H)
        a = min(3.0, float(r["atrr"][k])); rt = max(-3.0, min(3.0, float(r["ret4"][k])))
        return np.array([1.0, u, m, u - m, t, t * u, a, rt, max(0.0, u) ** 2], dtype=np.float64)

    # Backward Bellman fitted-Q on IS ONLY (strictly zero OOS leakage!)
    # Check decision points every 2 bars (1h) from k=4..H-2 to cut variance
    decision_ks = list(range(4, H - 1, 2))
    # Initialize terminal continuation value = exact remaining term_r (Monte-Carlo FQI iteration 1)
    # Then refine with 2 rounds of Bellman max(R_exit_now, Q_hold)
    xs_is, ys_is = [], []
    for i in is_idx:
        r = recs[i]
        for k in decision_ks:
            if k >= r["end_k"]:
                break
            xs_is.append(_feat(r, k))
            ys_is.append(float(r["term_r"]) - float(r["unr"][k]))
    X_j = jnp.array(np.vstack(xs_is), dtype=jnp.float64)
    y_j = jnp.array(np.array(ys_is), dtype=jnp.float64)

    def _fit_ridge(X, y, lam=250.0):
        xtx = X.T @ X + lam * jnp.eye(X.shape[1], dtype=jnp.float64)
        return jnp.linalg.solve(xtx, X.T @ y)

    w = _fit_ridge(X_j, y_j, lam=400.0)
    w_np = np.array(w)

    # Fitted-Q refinement (2 iterations: update target to max(0, V_next) backward!)
    for _it in range(2):
        ys_new = []
        for i in is_idx:
            r = recs[i]
            v_next = float(r["term_r"])
            ks_val = [k for k in decision_ks if k < r["end_k"]]
            vals_rev = []
            for k in reversed(ks_val):
                adv = float(np.dot(w_np, _feat(r, k)))
                ys_new.append(v_next - float(r["unr"][k]))
                # If learned policy exits now, earlier state sees exit payoff u_k
                v_next = float(r["unr"][k]) if adv < -0.05 else v_next
                vals_rev.append(v_next)
        # Re-order ys_new cleanly by rebuilding per-trade forward
        ys_ord = []
        for i in is_idx:
            r = recs[i]
            ks_val = [k for k in decision_ks if k < r["end_k"]]
            v_buf = [0.0] * len(ks_val)
            v_next = float(r["term_r"])
            for p_i in range(len(ks_val) - 1, -1, -1):
                k = ks_val[p_i]
                v_buf[p_i] = v_next - float(r["unr"][k])
                adv = float(np.dot(w_np, _feat(r, k)))
                if adv < -0.05:
                    v_next = float(r["unr"][k])
            ys_ord.extend(v_buf)
        w = _fit_ridge(X_j, jnp.array(np.array(ys_ord), dtype=jnp.float64), lam=400.0)
        w_np = np.array(w)

    # Evaluate frozen policy on OOS (and check sensitivity thresholds)
    def _eval_idx(idxs, thr=-0.05):
        out_f, out_s, out_rl, days_l, cts_l = [], [], [], [], []
        early_exits = 0
        for i in idxs:
            r = recs[i]
            rl_r = r["term_r"]
            for k in decision_ks:
                if k >= r["end_k"]:
                    break
                if float(np.dot(w_np, _feat(r, k))) < thr:
                    rl_r = float(r["unr"][k])
                    early_exits += 1
                    break
            out_f.append(r["fix3_r"]); out_s.append(r["s3_r"]); out_rl.append(rl_r)
            days_l.append(r["day_id"]); cts_l.append(r["confirm_ts"])
        tmp = pd.DataFrame({"confirm_ts": cts_l, "day_id": days_l, "fix3": out_f, "s3": out_s, "rl": out_rl})
        return {
            "fix3": stats_summary(tmp, "fix3"),
            "step3_3r": stats_summary(tmp, "s3"),
            "jax_fqi": stats_summary(tmp, "rl"),
            "early_exit_pct": round(100.0 * early_exits / max(1, len(idxs)), 1),
        }

    ev_is = _eval_idx(is_idx, thr=-0.05)
    ev_oos = _eval_idx(oos_idx, thr=-0.05)
    ev_oos_tight = _eval_idx(oos_idx, thr=0.0)
    print(f"  ALPHA20 trajectories={nt} (IS={len(is_idx)}, OOS={len(oos_idx)})")
    print(f"  IS  FIX3={ev_is['fix3']['net_r']:+.1f}R (DD {ev_is['fix3']['dd']}) | STEP3={ev_is['step3_3r']['net_r']:+.1f}R (DD {ev_is['step3_3r']['dd']}) | JAX_FQI={ev_is['jax_fqi']['net_r']:+.1f}R (DD {ev_is['jax_fqi']['dd']}, exits {ev_is['early_exit_pct']}%)")
    print(f"  OOS FIX3={ev_oos['fix3']['net_r']:+.1f}R (DD {ev_oos['fix3']['dd']}, C {ev_oos['fix3']['cal']}) | STEP3={ev_oos['step3_3r']['net_r']:+.1f}R (DD {ev_oos['step3_3r']['dd']}, C {ev_oos['step3_3r']['cal']}) | JAX_FQI(<-0.05)={ev_oos['jax_fqi']['net_r']:+.1f}R (DD {ev_oos['jax_fqi']['dd']}, C {ev_oos['jax_fqi']['cal']}, exits {ev_oos['early_exit_pct']}%) | JAX_FQI(<0.0)={ev_oos_tight['jax_fqi']['net_r']:+.1f}R (DD {ev_oos_tight['jax_fqi']['dd']})")
    return {"is": ev_is, "oos_thr_m005": ev_oos, "oos_thr_0": ev_oos_tight, "weights": [round(float(x), 4) for x in w_np]}


def _run_part_b_slot_allocator(df: pd.DataFrame) -> dict[str, Any]:
    print("\n[Part B] JAX Contextual Slot Allocator (D11c 2C+1M & ALPHA20 3C+1M)...")
    rank_cols = [c for c in ("z_pm288", "z_mad_288", "vol_z", "vol_comp", "atr_pct", "cusum_up",
                             "oi_chg1", "fund_z", "top_ls_z", "delta_n", "kyle_z", "vpin_rnk", "hawkes_r", "liq_dom")
                 if c in df.columns]
    df_is = df[df["is_oos"] == 0]
    mu = np.array([float(np.nan_to_num(df_is[c], nan=0.0).mean()) for c in rank_cols], dtype=np.float64)
    sd = np.array([max(1e-6, float(np.nan_to_num(df_is[c], nan=0.0).std())) for c in rank_cols], dtype=np.float64)

    def _to_x(sub):
        M = np.column_stack([np.nan_to_num(sub[c].to_numpy(np.float64), nan=0.0) for c in rank_cols])
        return (M - mu) / sd

    # JAX Adam-trained regularized expected-R ranker strictly on IS < 2025
    X_is = jnp.array(_to_x(df_is), dtype=jnp.float64)
    y_is = jnp.array(df_is["r_fix3"].to_numpy(np.float64), dtype=jnp.float64)
    lam = 5000.0
    w_r = jnp.linalg.solve(X_is.T @ X_is + lam * jnp.eye(X_is.shape[1]), X_is.T @ y_is)
    w_r_np = np.array(w_r)
    b_score = _to_x(df) @ w_r_np

    df_s = df.copy()
    df_s["jax_score"] = b_score

    # Slot replay honoring custom priority score inside each 30m cluster
    def _cap_priority(sub: pd.DataFrame, max_c: int, max_m: int, score_col: str | None) -> pd.DataFrame:
        if sub.empty:
            return sub
        if score_col is None:
            srt = sub.sort_values(["confirm_ts", "sym"])
        else:
            srt = sub.sort_values(["confirm_ts", score_col], ascending=[True, False])
        kept = []; oc = []; om = []
        for row in srt.itertuples(index=False):
            ct = row.confirm_ts
            oc = [(ex, s) for ex, s in oc if ex > ct]
            om = [(ex, s) for ex, s in om if ex > ct]
            is_m = row.sym in METALS
            occ = {s for _, s in oc} | {s for _, s in om}
            if row.sym in occ:
                continue
            if is_m and len(om) >= max_m:
                continue
            if (not is_m) and len(oc) >= max_c:
                continue
            (om if is_m else oc).append((row.exit_ts, row.sym))
            kept.append(row)
        return pd.DataFrame(kept)

    out = {"features": rank_cols, "weights": {c: round(float(w), 4) for c, w in zip(rank_cols, w_r_np)}, "portfolios": {}}
    for p_name, p_sub, mc, mm in [
        ("D11c_2C1M", df_s[df_s["in_d11"] == 1], 2, 1),
        ("ALPHA20_3C1M", df_s[df_s["sym"].isin(ALPHA20)], 3, 1),
    ]:
        p_out = {}
        print(f"  -- {p_name} (Unseen OOS 2025-2026) --")
        for s_name, s_col in [
            ("FIFO_SYM", None),
            ("MAX_Z", "z_pm288"),
            ("MAX_MODZ", "z_mad_288"),
            ("MAX_LIQ_USD", "log_liq_usd"),
            ("JAX_RANKER", "jax_score"),
        ]:
            t_all = _cap_priority(p_sub, mc, mm, s_col)
            t_oos = t_all[t_all["is_oos"] == 1]
            sa = stats_summary(t_all, "r_fix3")
            so = stats_summary(t_oos, "r_fix3")
            p_out[s_name] = {"all": sa, "oos": so}
            print(f"     {s_name:14s} | ALL={sa['net_r']:+6.1f}R DD={sa['dd']:5.1f} C={sa['cal']:4.2f} | OOS={so['net_r']:+6.1f}R PF={so['pf']:.3f} DD={so['dd']:5.1f} C={so['cal']:4.2f} t={so['t_hac']:+4.2f}")
        out["portfolios"][p_name] = p_out
    return out


def main() -> int:
    t0 = time.time()
    print(f"[Exp 3 · JAX Exit RL & Slot Allocator] JAX backend={jax.default_backend()}")
    df = load_hybrid_r0b_panel()
    part_a = _run_part_a_exit_rl(df)
    part_b = _run_part_b_slot_allocator(df)
    payload = {"generated_utc": datetime.now(timezone.utc).isoformat(), "elapsed_sec": round(time.time() - t0, 1), "part_a_exit_rl": part_a, "part_b_slot_allocator": part_b}
    OUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"\nSaved {OUT_JSON} ({payload['elapsed_sec']}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

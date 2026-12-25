#!/usr/bin/env python3
"""DeepMind Exp 1 — Google Research TimesFM 2.5 (200M, Cached Weights) Quantile Benchmark.

Strictly causal zero-shot inference (`ctx=256` closed 30m log-prices <= confirm_ts,
`horizon=24` = 12h forward, 10 continuous quantiles `P10..P90`).
Uses stratified sample of `DELTA11` exact-1m `HYBRID_S13_M20 + R0b` trades (`IS + OOS`)
so CPU inference finishes in ~2–3 minutes with zero download (`local_files_only` / offline).

Tests 4 orthogonal hypotheses vs baseline `HYBRID_S13_M20` (`FIXED_3R` & `STEP3_3R`):
  - H1: Upside-tail skew veto `(P90 - P50) / (P50 - P10) > 1.2` (blocks squeeze traps)
  - H2: Predicted downside drift `P50_12h < 0` filter & `0.8x / 1.2x` soft scaler
  - H3: Forecast uncertainty `sigma_hat = (P90 - P10) / 2.563` vs realized `SL_pct`
  - H4: Continuous `Spearman Rank IC` of `TimesFM` predictions vs realized `1m` trade `R`!
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time
import warnings

os.environ.setdefault("HF_HUB_OFFLINE", "1")
warnings.filterwarnings("ignore")

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from historical_data.paths import TERMINAL_DUMP_DIR  # noqa: E402
from liquidation_terminal.scripts.deepmind_exp2_alphaevolve import (  # noqa: E402
    DELTA11, load_hybrid_r0b_panel, stats_summary,
)

OUT_JSON = ROOT / "liquidation_terminal" / "reports" / "deepmind_exp1_timesfm_2026-12-19.json"


def main() -> int:
    t0 = time.time()
    print("[Exp 1 · TimesFM 2.5 200M Cached] Building stratified causal sample (DELTA11)...")
    df = load_hybrid_r0b_panel()
    sub = df[df["sym"].isin(DELTA11)].copy()
    # Deterministic stratified sample: 256 unseen OOS (2025-2026) + 128 IS (<2025) = 384 trades (~2 min CPU)
    rng = np.random.default_rng(42)
    oos_pool = sub[sub["is_oos"] == 1]
    is_pool = sub[sub["is_oos"] == 0]
    pick_oos = oos_pool.sample(n=min(256, len(oos_pool)), random_state=42)
    pick_is = is_pool.sample(n=min(128, len(is_pool)), random_state=42)
    samp = pd.concat([pick_is, pick_oos], ignore_index=True).sort_values(["confirm_ts", "sym"]).reset_index(drop=True)
    print(f"  Sample={len(samp)} (IS={len(pick_is)}, OOS={len(pick_oos)}) across {samp['sym'].nunique()} DELTA11 syms")

    # Build strictly causal ctx=256 close series (in % return space / normalized price!)
    ctx_len = 256
    series_list = []
    keep_rows = []
    cache_px = {}
    for sym in samp["sym"].unique():
        d = pd.read_parquet(TERMINAL_DUMP_DIR / "30M" / f"{sym}.parquet", columns=["ts", "close"]).sort_values("ts").reset_index(drop=True)
        cts = d["ts"].to_numpy(np.int64) + 1800
        cl = d["close"].to_numpy(np.float64)
        cache_px[sym] = (cl, {int(t): i for i, t in enumerate(cts)})

    for row in samp.itertuples(index=False):
        cl, imap = cache_px[row.sym]
        i0 = imap.get(int(row.confirm_ts))
        if i0 is None or i0 < ctx_len:
            continue
        win = cl[i0 - ctx_len + 1: i0 + 1]
        if not np.all(np.isfinite(win)) or win[-1] <= 0.0:
            continue
        # Scale by entry price = 100.0 so all assets share identical unit geometry
        series_list.append(((win / win[-1]) * 100.0).astype(np.float32))
        keep_rows.append(row._asdict())

    ev = pd.DataFrame(keep_rows).reset_index(drop=True)
    print(f"  Valid causal sequences={len(series_list)} | loading TimesFM 2.5...")

    import timesfm
    tfm = timesfm.TimesFM_2p5_200M_torch.from_pretrained("google/timesfm-2.5-200m-pytorch", torch_compile=False)
    tfm.compile(timesfm.ForecastConfig(
        max_context=ctx_len, max_horizon=24, normalize_inputs=True,
        use_continuous_quantile_head=True, force_flip_invariance=True,
    ))

    pts, qts = [], []
    bs = 16
    ti = time.time()
    for a in range(0, len(series_list), bs):
        p_b, q_b = tfm.forecast(horizon=24, inputs=series_list[a:a + bs])
        pts.append(p_b)
        qts.append(q_b)
    point = np.vstack(pts)   # (N, 24)
    quant = np.vstack(qts)   # (N, 24, 10) -> idx 0=mean/q0? verify index ordering below!
    print(f"  Inference done: {len(series_list)} seqs in {time.time()-ti:.1f}s | point={point.shape} quant={quant.shape}")

    # quant[:, -1, :] holds horizons' quantiles; in TimesFM 2.5 (10 cols): col 0=mean, cols 1..9=q10..q90
    q10 = quant[:, -1, 1]
    q50 = quant[:, -1, 5]
    q90 = quant[:, -1, 9]
    cur = 100.0
    ev["tfm_p50_12h"] = (q50 - cur) / cur               # predicted 12h return (<0 = bearish!)
    ev["tfm_up_tail"] = (q90 - q50) / cur
    ev["tfm_dn_tail"] = (q50 - q10) / cur
    ev["tfm_skew"] = np.where(ev["tfm_dn_tail"] > 1e-6, ev["tfm_up_tail"] / ev["tfm_dn_tail"], 1.0)
    ev["tfm_sigma"] = ((q90 - q10) / (2.563 * cur))     # implied 12h std / price
    ev["tfm_vol_ratio"] = ev["tfm_sigma"] / np.maximum(ev["sl_pct"].to_numpy(np.float64), 1e-4)

    # Check quantile ordering & Spearman Rank IC vs realized 1m R!
    print("  Sample last-step quant[0]:", np.round(quant[0, -1, :], 3))
    print("\n  Spearman Rank IC vs realized 1m `r_fix3` (ALL / OOS):")
    ics = {}
    for col in ("tfm_p50_12h", "tfm_skew", "tfm_up_tail", "tfm_dn_tail", "tfm_sigma", "tfm_vol_ratio"):
        r_a, p_a = spearmanr(ev[col], ev["r_fix3"])
        eo = ev[ev["is_oos"] == 1]
        r_o, p_o = spearmanr(eo[col], eo["r_fix3"])
        ics[col] = {"ic_all": round(float(r_a), 4), "p_all": round(float(p_a), 4), "ic_oos": round(float(r_o), 4), "p_oos": round(float(p_o), 4)}
        print(f"    {col:16s}: ALL IC={r_a:+.4f} (p={p_a:.4f}) | OOS IC={r_o:+.4f} (p={p_o:.4f})")

    # Evaluate H1..H3 strictly on OOS sample!
    eo = ev[ev["is_oos"] == 1].copy()
    print(f"\n  OOS Hypothesis Tests (n={len(eo)} DELTA11 exact 1m trades, FIXED_3R):")
    hyps = [
        ("BASE_OOS", eo, "r_fix3"),
        ("H1_SKEW_LE_1.0", eo[eo["tfm_skew"] <= 1.0], "r_fix3"),
        ("H1_SKEW_LE_1.1", eo[eo["tfm_skew"] <= 1.1], "r_fix3"),
        ("H2_P50_LT_0", eo[eo["tfm_p50_12h"] < 0.0], "r_fix3"),
        ("H3_VOLRATIO_LE_P75", eo[eo["tfm_vol_ratio"] <= float(ev[ev["is_oos"] == 0]["tfm_vol_ratio"].quantile(0.75))], "r_fix3"),
    ]
    es = eo.copy()
    mult = np.where(es["tfm_p50_12h"] < 0.0, 1.20, 0.80)
    es["r_sc"] = es["r_fix3"] * mult
    hyps.append(("H2_SOFT_SCALER_08_12", es, "r_sc"))

    res_rows = []
    for nm, s_df, col in hyps:
        st = stats_summary(s_df, col, len(hyps))
        res_rows.append({"name": nm, **st})
        print(f"    {nm:22s}: N={st['n']:3d} NetR={st['net_r']:+6.1f} PF={st['pf']:.3f} DD={st['dd']:5.1f} Cal={st['cal']:4.2f} t={st['t_hac']:+4.2f}")

    payload = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_sec": round(time.time() - t0, 1),
        "sample_n": len(ev), "is_n": int((ev["is_oos"] == 0).sum()), "oos_n": int(len(eo)),
        "spearman_ic": ics, "hypotheses_oos": res_rows,
    }
    OUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"Saved {OUT_JSON} ({payload['elapsed_sec']}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

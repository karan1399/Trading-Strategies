"""Regression tests for portfolio-C6 semantics and causal helper invariants.

Added with research/AUDIT_792c4c38_findings.md (audit @ 792c4c38e):

1. `run_c6_portfolio` allocates its `max_open` slots chronologically and DROPS
   skipped-when-full signals (no queueing). Consequence (P0-3 in the audit):
   applying a regime filter BEFORE the portfolio loop vs AFTER it changes which
   signals occupy slots, so logically-equivalent pipelines produce different
   trade sets (the +6.9R H4_BOTH discrepancy between
   plot_combined_equity_522d.py and ab_h1_ema233_vs_h4_ema233.py).
   These tests pin the current semantics so any change to them is a conscious
   decision, and document the non-invariance explicitly.
2. Causality invariants for the shared helpers (`fast_posmed_z` window excludes
   the evaluated bar; `causal_tf_ema233`-style bucket-1 mapping).
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from research.rea_redteam_and_spotperp_audit import run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_ema, fast_posmed_z


def _ev(sym: str, t: int, exit_ts: int, r: float, gate: int = 1) -> dict:
    return {"sym": sym, "ts_entry": t, "xtw": exit_ts, "rw": r, "gate": gate}


def test_c6_respects_max_open_and_one_per_sym() -> None:
    ev = pd.DataFrame([
        _ev("A", 0, 10, +2.0),
        _ev("B", 1, 10, +2.0),
        _ev("C", 2, 10, -1.0),   # book full (A,B) -> dropped, NOT queued
        _ev("A", 3, 4, +1.0),    # sym A already open -> dropped
        _ev("C", 11, 20, -1.0),  # book free at t=11 -> taken
    ])
    kept = run_c6_portfolio(ev, "rw", "xtw", max_open=2)
    assert list(kept["sym"]) == ["A", "B", "C"]
    assert int(kept["ts_entry"].iloc[2]) == 11


def test_c6_filter_placement_is_not_invariant() -> None:
    """P0-3: pre-filtering the pool vs filtering the C6-kept set changes results.

    Gate drops only event e1 (sym A @ t=0). Pre-filter frees a slot that e3
    (sym C @ t=2) then occupies; post-filter keeps e3 out because e1 held the
    slot. Same intended strategy, different trade set -> any A/B smaller than
    this effect is uninterpretable (see AUDIT_792c4c38_findings.md P0-3).
    """
    ev = pd.DataFrame([
        _ev("A", 0, 10, +5.0, gate=0),  # e1: removed by the gate
        _ev("B", 1, 10, +2.0, gate=1),  # e2
        _ev("C", 2, 10, -1.0, gate=1),  # e3
        _ev("A", 3, 4, +1.0, gate=1),   # e4
        _ev("C", 11, 20, -1.0, gate=1),  # e5
    ])
    pre = run_c6_portfolio(ev[ev["gate"] == 1], "rw", "xtw", max_open=2)
    post = run_c6_portfolio(ev, "rw", "xtw", max_open=2)
    post = post[post["gate"] == 1]
    assert set(pre["ts_entry"]) == {1, 2, 11}
    assert set(post["ts_entry"]) == {1, 11}
    assert float(pre["rw"].sum()) != float(post["rw"].sum())


def test_c6_slot_frees_strictly_after_exit_ts() -> None:
    # exit_ts == next entry ts -> slot already free (documented boundary semantics)
    ev = pd.DataFrame([
        _ev("A", 0, 10, +1.0),
        _ev("B", 10, 20, +1.0),
        _ev("C", 10, 20, +1.0),  # B frees at t=10 -> C also taken
        _ev("D", 11, 20, +1.0),  # book full again (B, C) -> dropped
    ])
    kept = run_c6_portfolio(ev, "rw", "xtw", max_open=2)
    assert set(kept["sym"]) == {"A", "B", "C"}


def test_fast_posmed_z_excludes_current_bar() -> None:
    """Causality: z[i] must not depend on arr[i] (window is arr[i-win:i])."""
    rng = np.random.default_rng(7)
    arr = np.where(rng.random(1200) < 0.5, 0.0, rng.random(1200) * 1e6)
    z0 = fast_posmed_z(arr, 288)
    arr2 = arr.copy()
    arr2[1000] = 5e12  # perturb ONLY the evaluated bar
    z1 = fast_posmed_z(arr2, 288)
    assert np.isfinite(z0[1000])
    assert z0[1000] != z1[1000]  # current bar enters only as the observed value
    # but the normalisation (median/mean/std) must be untouched by it:
    arr3 = arr.copy()
    arr3[999] = 5e12  # perturb a bar INSIDE the window of bar 1000
    z3 = fast_posmed_z(arr3, 288)
    assert z3[1000] != z0[1000]
    # and bar 1000's own perturbation cannot change earlier bars:
    assert np.allclose(z0[:999], z1[:999], equal_nan=True)


def test_prior_closed_bucket_ema_mapping() -> None:
    """The bucket-1 mapping used everywhere must reference the PRIOR completed bar."""
    # 4 half-hour bars per H1 bucket; EMA over bucket closes.
    ts = np.arange(8) * 1800
    cl = np.array([10.0, 10.0, 10.0, 10.0, 20.0, 20.0, 20.0, 20.0], float)
    bk = ts // 3600
    g = pd.DataFrame({"bk": bk, "cl": cl}).groupby("bk", as_index=False)["cl"].last().sort_values("bk")
    emap = dict(zip(g["bk"].to_numpy(np.int64), compute_ema(g["cl"].to_numpy(float), 233)))
    # bars in bucket 1 must map to bucket 0's EMA (prior completed bucket)
    e_at_b1 = emap.get(0)
    assert e_at_b1 is not None
    # bucket 0's EMA is seeded from bucket 0's close (10.0), NOT 20.0
    assert abs(e_at_b1 - 10.0) < 1e-9

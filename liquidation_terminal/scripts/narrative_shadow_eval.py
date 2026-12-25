#!/usr/bin/env python3
"""Shadow A/B evaluator comparing `4H EMA233` vs `Narrative v2` PIT history.

Reads `data/narrative_history.jsonl` + optional trade outcome CSV (`sym,entry_ts,side,realized_r`)
and reports `N, WR%, PF, Net R, MaxDD R`, and Spearman IC between entry narrative score and `realized_r`.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from liquidation_terminal.engine.narrative_v2 import NARRATIVE_HISTORY_PATH  # noqa: E402


def _metrics(vals: np.ndarray) -> dict[str, Any]:
    n = int(len(vals))
    if n == 0:
        return {"n": 0, "wr_pct": 0.0, "pf": 0.0, "net_r": 0.0, "mdd_r": 0.0}
    wins = float(vals[vals > 0].sum())
    losses = float(abs(vals[vals < 0].sum()))
    eq = np.cumsum(vals)
    pk = np.maximum.accumulate(np.insert(eq, 0, 0.0))[1:]
    return {
        "n": n,
        "wr_pct": round(float((vals > 0).mean() * 100.0), 1),
        "pf": round(wins / losses, 3) if losses > 1e-12 else (99.0 if wins > 0 else 0.0),
        "net_r": round(float(vals.sum()), 2),
        "mdd_r": round(float(np.max(pk - eq)), 2),
    }


def evaluate_shadow(history_df: pd.DataFrame, trades_df: pd.DataFrame) -> dict[str, Any]:
    if history_df.empty or trades_df.empty:
        return {"ok": False, "reason": "insufficient_data", "history_rows": len(history_df), "trades_rows": len(trades_df)}
    h = history_df.sort_values("evaluated_ts").copy()
    t = trades_df.sort_values("entry_ts").copy()
    merged_parts = []
    for sym, grp in t.groupby("sym"):
        hs = h[h["sym"] == sym]
        if hs.empty:
            continue
        m = pd.merge_asof(
            grp.sort_values("entry_ts"),
            hs[["evaluated_ts", "score", "narrative", "flash_reversal", "event_blackout"]].sort_values("evaluated_ts"),
            left_on="entry_ts", right_on="evaluated_ts",
            direction="backward", tolerance=8 * 3600.0,
        )
        merged_parts.append(m)
    if not merged_parts:
        return {"ok": False, "reason": "no_symbol_overlap"}
    df = pd.concat(merged_parts, ignore_index=True).dropna(subset=["score"])
    if df.empty:
        return {"ok": False, "reason": "no_pit_matches"}

    signed_score = np.where(df["side"].str.lower() == "short", -df["score"], df["score"])
    ic_val, ic_p = (0.0, 1.0)
    if len(df) >= 5 and np.std(signed_score) > 1e-9 and np.std(df["realized_r"]) > 1e-9:
        rho, pv = spearmanr(signed_score, df["realized_r"])
        ic_val, ic_p = round(float(rho), 4), round(float(pv), 4)

    aligned = df[signed_score >= 0.30]["realized_r"].to_numpy(dtype=np.float64)
    no_blk = df[~df["event_blackout"].fillna(False).astype(bool)]["realized_r"].to_numpy(dtype=np.float64)
    flash = df[df["flash_reversal"].fillna(False).astype(bool)]["realized_r"].to_numpy(dtype=np.float64)
    return {
        "ok": True,
        "matched_trades": int(len(df)),
        "spearman_ic": ic_val,
        "spearman_p": ic_p,
        "baseline_ema233": _metrics(df["realized_r"].to_numpy(dtype=np.float64)),
        "narrative_aligned_030": _metrics(aligned),
        "excluding_event_blackout": _metrics(no_blk),
        "flash_reversal_subset": _metrics(flash),
    }


def _load_jsonl(path: Path) -> pd.DataFrame:
    if not path.is_file():
        return pd.DataFrame()
    rows = []
    for ln in path.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            rows.append(json.loads(ln))
    return pd.DataFrame(rows)


def main() -> int:
    ap = argparse.ArgumentParser(description="Shadow A/B evaluation of Narrative v2 vs 4H EMA233.")
    ap.add_argument("--history", default=str(NARRATIVE_HISTORY_PATH))
    ap.add_argument("--trades-csv", default="")
    ap.add_argument("--dry-run", action="store_true", help="Run synthetic fixture self-test.")
    args = ap.parse_args()

    if args.dry_run:
        hdf = pd.DataFrame([
            {"sym": "BTC", "evaluated_ts": 1000.0 + i * 1800, "score": (-0.6 if i % 2 == 0 else 0.5),
             "narrative": ("SHORT" if i % 2 == 0 else "LONG"), "flash_reversal": (i % 4 == 0), "event_blackout": (i == 5)}
            for i in range(10)
        ])
        tdf = pd.DataFrame([
            {"sym": "BTC", "entry_ts": 1100.0 + i * 1800, "side": "short", "realized_r": (1.8 if i % 2 == 0 else -1.0)}
            for i in range(10)
        ])
        print(json.dumps({"fixture": True, **evaluate_shadow(hdf, tdf)}, indent=2))
        return 0

    hdf = _load_jsonl(Path(args.history))
    tdf = pd.read_csv(args.trades_csv) if args.trades_csv and Path(args.trades_csv).is_file() else pd.DataFrame()
    print(json.dumps(evaluate_shadow(hdf, tdf), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

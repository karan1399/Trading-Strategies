#!/usr/bin/env python3
"""R3a — parity validation: sim_v2(default hooks) must equal canonical cm.simulate exactly."""
from __future__ import annotations

import json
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

UNI = REPO / "research" / "brightfunded_delta_universe.json"


def main() -> None:
    uni = json.loads(UNI.read_text(encoding="utf-8"))
    syms = sorted(set(uni["bf_crypto_cache"]) | set(uni["bf_commodities_cache"]))
    grid_ts = np.arange(cm.TS_START, cm.TS_END + 3600, 3600, dtype=np.int64)
    panel = cm.load_1h_panel(syms, grid_ts)
    cands, _ = build_candidates_5(grid_ts, build_lane_frames(), stress=False)
    cfg = c9r.RulesConfig()

    a = cm.simulate(grid_ts, panel, cands, cfg)
    b = r3.sim_v2(grid_ts, panel, cands, cfg)
    deq = float(np.max(np.abs(a["eq_close"] - b["eq_close"])))
    dw = float(np.max(np.abs(a["eq_worst"] - b["eq_worst"])))
    same_trades = len(a["closed_trades"]) == len(b["closed_trades"]) and all(
        abs(x["pnl_usd"] - y["pnl_usd"]) < 1e-6
        for x, y in zip(sorted(a["closed_trades"], key=lambda t: (t["exit_ts"], t["sym"], t["entry_ts"])),
                        sorted(b["closed_trades"], key=lambda t: (t["exit_ts"], t["sym"], t["entry_ts"]))))
    print(f"parity: max|dEq|={deq:.10f} max|dWorst|={dw:.10f} trades_identical={same_trades}")
    print(f"  canonical end_eq={a['end_eq']} sim_v2 end_eq={b['end_eq']}")
    # 1e-9 tolerance: the two engines accumulate the same terms in a different loop order, so the
    # last bit differs (~1e-10 on a 7e3 equity). Anything structural shows up at 1e-2 or worse.
    assert deq < 1e-9 and dw < 1e-9 and same_trades, "PARITY FAIL"
    print("PARITY OK")


if __name__ == "__main__":
    main()

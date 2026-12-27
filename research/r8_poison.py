#!/usr/bin/env python3
"""R8 — poison-after-T invariance: NaN out every bar strictly after T, re-run, and require a
bit-identical equity prefix up to T. Any future-data leak (direct or via sizing features) shows up here."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[1]
for p in (str(REPO), str(REPO / "research")):
    if p not in sys.path:
        sys.path.insert(0, p)

from coinglass_live_3058 import core9_rules as c9r
from research import canonical_mtm_simulator as cm
from research import r3_portfolio as r3
from research.audit_r1_repro import build_candidates_5, build_lane_frames

UNI = REPO / "research" / "brightfunded_delta_universe.json"
OUT = REPO / "research" / "r3_out"
PRICE = ("op", "hi", "lo", "cl", "qvol24", "fund")
CASES = {
    "T_2025-12-01": "2025-12-01",
    "T_2026-05-01": "2026-05-01",
    "T_2026-09-01": "2026-09-01",
}


def main() -> None:
    uni = json.loads(UNI.read_text(encoding="utf-8"))
    syms = sorted(set(uni["bf_crypto_cache"]) | set(uni["bf_commodities_cache"]))
    grid_ts = np.arange(cm.TS_START, cm.TS_END + 3600, 3600, dtype=np.int64)
    panel = cm.load_1h_panel(syms, grid_ts)
    r3.add_risk_features(panel, grid_ts)
    med = np.nanmedian(np.vstack([panel[s]["atr_pct"] for s in syms]), axis=0)
    for s in syms:
        panel[s]["_med_atr"] = med
    cands, _ = build_candidates_5(grid_ts, build_lane_frames(), stress=False)
    cfg = c9r.RulesConfig()
    kw = dict(size_mode="invvol", risk_scale=0.78, invvol_clip=(0.5, 1.3))

    full = r3.sim_v2(grid_ts, panel, cands, cfg, **kw)
    full_eq = np.asarray(full["eq_close"], dtype=float)
    out = {}
    for name, iso in CASES.items():
        ti = int(np.searchsorted(grid_ts, np.datetime64(iso, "s").astype("datetime64[s]").astype("int64"),
                                side="left"))
        pois = {}
        for s in syms:
            d = {}
            for k, v in panel[s].items():
                vv = np.array(v, dtype=float, copy=True) if isinstance(v, np.ndarray) else v
                if isinstance(vv, np.ndarray) and k in PRICE + ("atr_pct", "beta", "_med_atr"):
                    vv[ti + 1:] = np.nan
                d[k] = vv
            pois[s] = d
        pt = r3.sim_v2(grid_ts, pois, [c for c in cands if c.entry_bar <= ti], cfg, t_end_idx=ti + 1, **kw)
        pe = np.asarray(pt["eq_close"], dtype=float)
        n = min(len(pe), ti + 1, len(full_eq))
        dmax = float(np.max(np.abs(pe[:n] - full_eq[:n])))
        out[name] = {"T_idx": ti, "bars_compared": int(n), "max_abs_diff_eq": dmax,
                     "identical": bool(dmax < 1e-9), "poisoned_end_eq": pt["end_eq"],
                     "full_eq_at_T": round(float(full_eq[min(n - 1, len(full_eq) - 1)]), 2),
                     "poisoned_n_closed": pt["n_closed"], "full_n_closed_at_T": None}
        print(f"{name}: bars={n} max|dEq|={dmax:.3e} identical={out[name]['identical']} "
              f"eq_at_T={out[name]['full_eq_at_T']}", flush=True)
    ok = all(v["identical"] for v in out.values())
    print("\nPOISON-AFTER-T INVARIANCE:", "PASS" if ok else "FAIL")
    (OUT / "r8_poison.json").write_text(json.dumps({"cases": out, "pass": ok}, indent=1), encoding="utf-8")
    print("SAVED", OUT / "r8_poison.json")


if __name__ == "__main__":
    main()

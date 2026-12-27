#!/usr/bin/env python3
"""R2c — adversarial validation of the only surviving orthogonal mechanism (CARRY_XS).

Checks (all pre-declared):
  1. Weekly-rebalance variant (1 position per symbol per week) — kills duplicate-count inflation.
  2. Leg decomposition (long-cheap vs short-rich) and funding-only P&L attribution.
  3. Per-quarter stability + per-symbol concentration (HHI, top-3 share).
  4. Random-selection placebo: replace cross-sectional ranking with a random 3+3 pick, same
     holding period and stops, 200 draws -> is the ranking doing the work?
  5. Cost ladder: CFT 6.5bp / BF 2.4bp / stress 14.5bp / +2bp-slip-only.
"""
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

from research import r2_lib as L
from research.r2b_alpha import prep

OUT = REPO / "research" / "r2_out"


def carry_xs(P, fee, *, weekly: bool, top_n=3, hold=42, rng=None) -> pd.DataFrame:
    btc_ts = P["BTC"]["ts"]
    rows = []
    busy: dict[str, int] = {}
    for k, t in enumerate(btc_ts):
        if t % 86400 != 0 or k < 6:
            continue
        cand = []
        for s, d in P.items():
            i = d["idx"].get(int(t))
            if i is None or i < 30 or i >= len(d["ts"]) - 2:
                continue
            if weekly and busy.get(s, -1) >= i:
                continue
            if not math.isfinite(d["atr"][i]) or d["atr"][i] <= 0:
                continue
            if not math.isfinite(d["qvol24"][i]) or d["qvol24"][i] < 15e6:
                continue
            if not math.isfinite(d["fund24"][i]):
                continue
            cand.append((s, i, float(d["fund24"][i])))
        if len(cand) < 8:
            continue
        if rng is not None:                      # placebo: random selection, same mechanics
            idx = rng.permutation(len(cand))
            lo3 = [cand[j] for j in idx[:top_n]]
            hi3 = [cand[j] for j in idx[-top_n:]]
        else:
            cand.sort(key=lambda z: z[2])
            lo3, hi3 = cand[:top_n], cand[-top_n:]
        for grp, side in ((lo3, "long"), (hi3, "short")):
            for s, i, f24 in grp:
                d = P[s]
                sgn = 1.0 if side == "long" else -1.0
                ep = float(d["op"][i + 1]); at = float(d["atr"][i])
                if ep <= 0 or at <= 0:
                    continue
                sl = ep - sgn * 3.0 * at
                r, fr, xt, hb, xp, rs, mfe = L.sim_trade_4h(
                    d["op"], d["hi"], d["lo"], d["cl"], d["ts"], d["fund"], i + 1, side, sl, at,
                    tp_r=99.0, max_bars=hold, fee_bp=fee, charge_funding=True)
                if math.isfinite(r):
                    busy[s] = i + 1 + hold
                    rows.append(dict(sym=s, side=side, ts_entry=int(d["ts"][i + 1]), ts_exit=xt,
                                     r_net=r, fund_r=fr, reason=rs, hb=hb, f24=f24,
                                     entry_px=ep, sl_px=sl, atr=at,
                                     qvol24=float(d["qvol24"][i]) if math.isfinite(d["qvol24"][i]) else 50e6))
    return pd.DataFrame(rows)


def diag(df: pd.DataFrame) -> dict:
    if df.empty:
        return {}
    d = df.copy()
    d["q"] = pd.to_datetime(d["ts_entry"], unit="s", utc=True).dt.to_period("Q").astype(str)
    out = {
        "n": int(len(d)), "R": round(float(d.r_net.sum()), 1), "PF": round(
            float(d.r_net[d.r_net > 0].sum() / max(1e-9, abs(d.r_net[d.r_net < 0].sum()))), 2),
        "long": {k: round(float(v), 1) for k, v in d[d.side == "long"].groupby("side").r_net.sum().items()},
        "short": {k: round(float(v), 1) for k, v in d[d.side == "short"].groupby("side").r_net.sum().items()},
        "fund_R": round(float(d.fund_r.sum()), 2),
        "price_R": round(float((d.r_net - d.fund_r).sum()), 1),
        "by_quarter": {k: round(float(v), 1) for k, v in d.groupby("q").r_net.sum().items()},
        "by_quarter_n": {k: int(v) for k, v in d.groupby("q").size().items()},
    }
    sh = d.groupby("sym").r_net.sum().sort_values()
    tot = max(1e-9, sh.abs().sum())
    out["worst_syms"] = {k: round(float(v), 1) for k, v in sh.head(4).items()}
    out["best_syms"] = {k: round(float(v), 1) for k, v in sh.tail(4).items()}
    out["top3_share_of_abs"] = round(float(sh.abs().nlargest(3).sum() / tot), 3)
    out["hhi"] = round(float(((sh / tot) ** 2).sum()), 4)
    out["pos_quarters"] = f"{sum(1 for v in out['by_quarter'].values() if v > 0)}/{len(out['by_quarter'])}"
    return out


def main() -> None:
    bf32, _ = L.universe()
    P = {s: prep(s) for s in bf32}
    for s, d in P.items():
        d["idx"] = {int(t): i for i, t in enumerate(d["ts"])}
    res = {}

    for tag, weekly in (("daily_rebal", False), ("weekly_rebal", True)):
        for cost in ("bf", "cft", "stress"):
            df = carry_xs(P, L.COST[cost], weekly=weekly)
            res[f"{tag}|{cost}"] = diag(df)
            print(f"{tag:14s} {cost:7s}", json.dumps({k: res[f'{tag}|{cost}'][k] for k in
                                                      ('n', 'R', 'PF', 'fund_R', 'price_R', 'long', 'short',
                                                       'pos_quarters')}), flush=True)
        if tag == "weekly_rebal":
            df_w = df.copy()
            df_w.to_json(OUT / "carry_weekly.json", orient="records")

    # placebo: 200 random-pick runs of the weekly variant
    rng = np.random.default_rng(42)
    plac = []
    for _ in range(200):
        dfp = carry_xs(P, L.COST["cft"], weekly=True, rng=rng)
        plac.append(float(dfp.r_net.sum()) if len(dfp) else 0.0)
    plac = np.array(plac)
    real = res["weekly_rebal|cft"]["R"]
    res["placebo"] = {
        "real_R": real, "placebo_mean": round(float(plac.mean()), 1),
        "placebo_p95": round(float(np.percentile(plac, 95)), 1),
        "p_value": round(float((plac >= real).mean()), 4), "n_draws": 200,
    }
    print("\nPLACEBO:", json.dumps(res["placebo"]), flush=True)
    print("weekly diag:", json.dumps(res["weekly_rebal|cft"], indent=1), flush=True)
    (OUT / "r2_carry.json").write_text(json.dumps(res, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()

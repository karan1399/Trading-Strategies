"""Test the user's exact UNFILTERED liquidation-candle reversal rule (matching Dec 21-25 ETH marks):
- NO EMA1597 filter, NO OI filter, NO Spot/Perp/Prem filter
- Trigger: ANY 30m bar with 6D PosMed LiqZ > 1.75 (or > 2.5)
- Entry: 3m or 30m candle closes above spike_high (LONG after long liq) / below spike_low (SHORT after short liq) within 6h
- SL: beyond liquidation candle extreme (SPIKE_PAD10 / SPIKE_EXACT / EXT_PAD25)
- Exit: TP 2.0R (no trail) | BE@1R + trail 1R + TP 2R | BE@1R + trail 1R + TP 8R | CHAND_3.25_TP8
Evaluated on ALL 19 crypto assets + ETH standalone (522d 2025-07-01..2026-12-05, exact 3m SL-first sim).
"""
from __future__ import annotations

import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.ab_user_3m_sl_trail_19a import (
    CG_DIR, SYMS_19, TS_START, TS_DEC05, TTL_SEC,
    load_3m_5m_from_1m, sim_3m_exit, sl_from_rule, summarize,
)
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z


def main() -> None:
    rows = []
    for sym in SYMS_19:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        ts = df["ts"].to_numpy(np.int64)
        hi, lo, cl = [df[k].to_numpy(float) for k in ("high", "low", "close")]
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288)
        lz = fast_posmed_z(llq, 288)
        (ts3, op3, hi3, lo3, cl3), _ = load_3m_5m_from_1m(sym, TS_START - 3 * 86400)
        ts30_to_i = {int(ts[k]): k for k in range(len(ts))}

        for zthr in (1.75, 2.50):
            skip = {"short": 0, "long": 0}
            for i in range(300, len(ts) - 5):
                if ts[i] < TS_START or ts[i] + 1800 >= TS_DEC05:
                    continue
                for side, zv in (("short", sz[i]), ("long", lz[i])):
                    if not (np.isfinite(zv) and zv > zthr):
                        continue
                    sp_ts = int(ts[i])
                    if sp_ts < skip[side]:
                        continue
                    is_l = side == "long"
                    sp_close = sp_ts + 1800
                    trig = float(hi[i]) if is_l else float(lo[i])
                    sp_ext = float(lo[i]) if is_l else float(hi[i])
                    run_ext = sp_ext
                    ks = int(np.searchsorted(ts3, sp_close, side="left"))
                    ke = int(np.searchsorted(ts3, sp_close + TTL_SEC - 180, side="right"))
                    ck = -1
                    for k in range(ks, min(len(ts3) - 2, ke)):
                        if is_l:
                            run_ext = min(run_ext, float(lo3[k]))
                            if float(cl3[k]) > trig:
                                ck = k
                                break
                        else:
                            run_ext = max(run_ext, float(hi3[k]))
                            if float(cl3[k]) < trig:
                                ck = k
                                break
                    if ck < 0:
                        continue
                    k0 = ck + 1
                    entry_ts = int(ts3[k0])
                    if entry_ts >= TS_DEC05:
                        continue
                    ref30 = ((entry_ts - 1800) // 1800) * 1800
                    ri = ts30_to_i.get(ref30)
                    if ri is None or atr[ri] <= 0:
                        continue
                    skip[side] = entry_ts + 1800
                    ep = float(op3[k0])
                    at = float(atr[ri])
                    for sr in ("SPIKE_PAD10", "EXT_PAD25"):
                        slp = sl_from_rule(sr, side, ep, sp_ext, run_ext, at)
                        if not np.isfinite(slp):
                            continue
                        for em in ("USER_BE1_TRAIL1_TP2", "USER_BE1_TRAIL1_TP8", "CHAND_3.25_TP8"):
                            r10, xt = sim_3m_exit(ts3, op3, hi3, lo3, cl3, k0, side, slp, at, em, rt_bp=10.0)
                            r20, _ = sim_3m_exit(ts3, op3, hi3, lo3, cl3, k0, side, slp, at, em, rt_bp=20.0, slip_r=0.15)
                            rows.append({"sym": sym, "z": zthr, "side": side, "sr": sr, "em": em, "ts_entry": entry_ts, "xt": xt, "r": r10, "r20": r20})

    D = pd.DataFrame(rows)
    print(f"Unfiltered 3m BOS rows: {len(D):,}")
    for scope, d_use in (("ETH_ONLY (standalone)", D[D.sym == "ETH"]), ("ALL_19 (C6)", D)):
        print(f"\n=== {scope} ===")
        for zthr in (1.75, 2.50):
            for sr in ("SPIKE_PAD10", "EXT_PAD25"):
                for em in ("USER_BE1_TRAIL1_TP2", "USER_BE1_TRAIL1_TP8", "CHAND_3.25_TP8"):
                    sub = d_use[(d_use.z == zthr) & (d_use.sr == sr) & (d_use.em == em)]
                    if scope.startswith("ETH"):
                        r = sub["r"].dropna().to_numpy(float)
                        r20 = sub["r20"].dropna().to_numpy(float)
                        gw = r[r > 0].sum(); gl = abs(r[r < 0].sum())
                        pf = gw / gl if gl > 1e-9 else 99.0
                        print(f"  Z>{zthr:.2f} | {sr:11s} | {em:19s} | n={len(r):4d} WR={100*(r>0).mean():4.1f}% PF={pf:4.2f} Avg={r.mean():+.3f}R Tot={r.sum():+7.1f}R (20bp:{r20.sum():+7.1f})")
                    else:
                        pk = summarize(sub, "r", "xt", col_r20="r20")
                        print(f"  Z>{zthr:.2f} | {sr:11s} | {em:19s} | n={pk['n']:4d} WR={pk['wr']:4.1f}% PF={pk['pf']:4.2f} Avg={pk['avg']:+.3f}R Tot={pk['tot']:+7.1f}R (20bp:{pk['tot20']:+7.1f}) DD={pk['dd']:6.1f} DSR={pk['dsr']:4.1f}%")


if __name__ == "__main__":
    main()

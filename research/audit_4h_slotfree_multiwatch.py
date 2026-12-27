"""Slot-luck-free uncapped + C4/C8/C12/ALL33 comparison for 4H EMA144/E233/S275 multi-watch & distance gates."""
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

from research.backtest_expanded_crypto_33 import CG_DIR, OV19
from research.opt_4h_breakout_multidim_all33 import ALL33, pack, resample_4h, resample_pre
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, ema_dist_pct, fetch_pre_30m, sma_dist_pct
from research.test_4h_any_active_liq_watch import run_multiwatch_variant


def main() -> None:
    data4, ma4, z4, atr4 = {}, {}, {}, {}
    for sym in ALL33:
        df30 = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for c in ("fund_bp", "fut_delta_usd"):
            if c not in df30.columns:
                df30[c] = 0.0
        d = resample_4h(df30)
        p = resample_pre(build_pre_ov19(sym)[1] if sym in OV19 else fetch_pre_30m(sym, max_bars=4000)[1])
        data4[sym] = d
        cl = d["close"].to_numpy(float); hi = d["high"].to_numpy(float); lo = d["low"].to_numpy(float)
        ma4[sym] = {"E144": ema_dist_pct(p, cl, 144), "E233": ema_dist_pct(p, cl, 233), "S275": sma_dist_pct(p, cl, 275)}
        z4[sym] = (fast_posmed_z(d["short_liq_usd"].to_numpy(float), 36), fast_posmed_z(d["long_liq_usd"].to_numpy(float), 36))
        atr4[sym] = compute_atr14(hi, lo, cl)
    all_days = np.arange(int(data4["BTC"]["ts"].min() // 86400), int(data4["BTC"]["ts"].max() // 86400) + 1)

    tests = [
        ("E144>=0% TTL3  rng5 V1 consT", "E144", 0.0, 1.25, 3,  5.0, 3.5, "FIXED_2R", True,  True),
        ("E144>=0% TTL3  rng5 V0 NOVOL", "E144", 0.0, 1.25, 3,  5.0, 3.5, "FIXED_2R", True,  False),
        ("E144>=2% TTL3  rng5 V1 consT", "E144", 2.0, 1.25, 3,  5.0, 3.5, "FIXED_2R", True,  True),
        ("E144>=3% TTL3  rng5 V1 consT", "E144", 3.0, 1.25, 3,  5.0, 3.5, "FIXED_2R", True,  True),
        ("E144>=3% TTL3  rng5 V0 NOVOL", "E144", 3.0, 1.25, 3,  5.0, 3.5, "FIXED_2R", True,  False),
        ("E144>=3% TTL3  rng5 V1 consF", "E144", 3.0, 1.25, 3,  5.0, 3.5, "FIXED_2R", False, True),
        ("E144>=3% TTL6  rng5 V1 consT", "E144", 3.0, 1.25, 6,  5.0, 3.5, "FIXED_2R", True,  True),
        ("E144>=3% TTL12 rng5 V1 consT", "E144", 3.0, 1.25, 12, 5.0, 3.5, "FIXED_2R", True,  True),
        ("E144>=3% TTL12 NO_R V1 consT", "E144", 3.0, 1.25, 12, 99., 3.5, "FIXED_2R", True,  True),
        ("E144>=5% TTL3  rng5 V1 consT", "E144", 5.0, 1.25, 3,  5.0, 3.5, "FIXED_2R", True,  True),
        ("E144>=5% TTL12 rng5 V1 consT", "E144", 5.0, 1.25, 12, 5.0, 3.5, "FIXED_2R", True,  True),
        ("S275>=0% TTL3  rng5 V1 consT", "S275", 0.0, 1.25, 3,  5.0, 3.5, "FIXED_2R", True,  True),
        ("S275>=0% TTL6  rng5 V1 consT", "S275", 0.0, 1.25, 6,  5.0, 3.5, "FIXED_2R", True,  True),
        ("S275>=3% TTL6  rng5 V1 consT", "S275", 3.0, 1.25, 6,  5.0, 3.5, "FIXED_2R", True,  True),
        ("S275>=5% TTL3  rng5 V1 consT", "S275", 5.0, 1.25, 3,  5.0, 3.5, "FIXED_2R", True,  True),
        ("S275>=5% TTL6  rng5 V1 consT", "S275", 5.0, 1.25, 6,  5.0, 3.5, "FIXED_2R", True,  True),
        ("S275>=5% TTL6  rng5 V0 NOVOL", "S275", 5.0, 1.25, 6,  5.0, 3.5, "FIXED_2R", True,  False),
        ("S275>=5% TTL12 NO_R V1 consT", "S275", 5.0, 1.25, 12, 99., 3.5, "FIXED_2R", True,  True),
        ("S275>=5% TTL12 NO_R V0 NOVOL", "S275", 5.0, 1.25, 12, 99., 3.5, "FIXED_2R", True,  False),
        ("E233>=5% TTL6  rng5 V1 consT", "E233", 5.0, 1.25, 6,  5.0, 3.5, "FIXED_2R", True,  True),
        ("E233>=7% TTL6  rng5 V1 consT", "E233", 7.0, 1.25, 6,  5.0, 3.5, "FIXED_2R", True,  True),
    ]
    print(f"  {'Variant':28s} | {'RawN':>4} {'RawMu':>6} {'R20Mu':>6} {'RawPF':>5} {'RawTot':>6} | {'C4':>6} {'C8':>6} {'C12':>6} {'ALL33':>6} | {'Sh8':>5} {'Q+8':>3} {'Sh33':>5} {'DSR33':>5}")
    print("  " + "-" * 124)
    for lbl, mn, dt, zt, ttl, mr, slm, em, cw, ev in tests:
        df_, p8 = run_multiwatch_variant(
            data4, ma4, z4, atr4, all_days,
            ma_name=mn, dist_thr=dt, z_thr=zt, ttl=ttl, max_rng=mr,
            sl_mult=slm, exit_mode=em, consume_weak_break=cw, enforce_vol=ev,
        )
        r = df_["r10"].to_numpy(float); r20 = df_["r20"].to_numpy(float)
        pf = r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum()))
        p4 = pack(df_, all_days, "r10", "r4", "r20", "xt", max_open=4)
        p12 = pack(df_, all_days, "r10", "r4", "r20", "xt", max_open=12)
        pa = pack(df_, all_days, "r10", "r4", "r20", "xt", max_open=33)
        print(f"  {lbl:28s} | {len(r):4d} {r.mean():+6.3f} {r20.mean():+6.3f} {pf:5.2f} {r.sum():+6.1f} | {p4['t10']:+6.1f} {p8['t10']:+6.1f} {p12['t10']:+6.1f} {pa['t10']:+6.1f} | {p8['sh']:+5.2f} {p8['qp']:>3} {pa['sh']:+5.2f} {pa['dsr']:4.1f}%")


if __name__ == "__main__":
    main()

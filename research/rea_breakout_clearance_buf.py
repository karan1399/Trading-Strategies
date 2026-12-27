"""Breakout Clearance Buffer Audit ('Not Just Touch-and-Back!') — ALL33, 542d, Exact 8h Funding.

Exact user insight (ETHUSDT 30m 2026-12-22 03:30Z -> 04:00Z):
  - Green bar closed right at 1,507.44 (touch-and-back fakeout), next orange bar reversed sharply.
Tests across:
  1. 30m EMA233 UTC VWAP±1SD (3.0A_2R, V0 & V1)
  2. 30m SMA2200 UTC VWAP±1SD (3.0A_2R, V1)
  3. SHADOW 4H BRK4H_S275 (3.5A_2R, V1 vol>sp — live shadow candidate!)
  4. 4H S275 W9 (VWAP[1.0,2.5) + B_F7>=0 + OI1d<0, 3.5A_2R)

Sweeps:
  - Fixed % clearance beyond spike H/L: 0.00%, 0.05%, 0.10%, 0.15%, 0.25%, 0.50%, 0.75%, 1.00%
  - ATR-normalized clearance: 0.10, 0.20, 0.35, 0.50, 0.75 x ATR14
  - Upper cap (anti-exhaustion chase!): [0.10%, 1.00%] / [0.15%, 1.50%]
  - Breakout bar close-location strength (ClLoc >= 0.65 / 0.75)
  - kill_fake=True (cancel watch on shallow touch-and-back) vs kill_fake=False (keep waiting!)

Standalone research ONLY — ZERO mutations to live :3058.
"""
from __future__ import annotations

import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA_OI_DIR, OV19
from research.opt_4h_breakout_multidim_all33 import ALL33, pack
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import compute_utc_vwap_z, resample_pre_n, resample_tf, sim_trail_costs
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, ema_dist_pct, fetch_pre_30m, sma_dist_pct


def build_cache(raw30: dict[str, pd.DataFrame], pre30: dict[str, np.ndarray], mult: int, bar_sec: int, z_win: int, ma_specs: list[tuple[str, str, int]]) -> dict[str, Any]:
    cache: dict[str, Any] = {}
    b1d = max(1, 86400 // bar_sec)
    b7d = max(6, 7 * 86400 // bar_sec)
    for sym in ALL33:
        d = resample_tf(raw30[sym], mult, bar_sec)
        p = resample_pre_n(pre30[sym], mult)
        ts = d["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [d[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fbp = d["fund_bp"].to_numpy(float)
        slq, llq = d["short_liq_usd"].to_numpy(float), d["long_liq_usd"].to_numpy(float)
        fd = d["fut_delta_usd"].to_numpy(float); oi = d["oi_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, z_win); lz = fast_posmed_z(llq, z_win)
        _, _, vz = compute_utc_vwap_z(ts, hi, lo, cl, qv)
        fcvd7d = (pd.Series(fd).rolling(b7d, min_periods=max(2, b7d // 4)).sum()
                  / pd.Series(qv).rolling(b7d, min_periods=max(2, b7d // 4)).sum().replace(0, np.nan)).to_numpy() * 100.0
        oi_c1d = pd.Series(oi).pct_change(b1d).to_numpy() * 100.0
        mas = {nm: (ema_dist_pct(p, cl, sp) if kd == "e" else sma_dist_pct(p, cl, sp)) for nm, kd, sp in ma_specs}
        cache[sym] = {
            "ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "qv": qv, "fbp": fbp,
            "slq": slq, "llq": llq, "atr": atr, "sz": sz, "lz": lz,
            "vz": vz, "fcvd7d": fcvd7d, "oi_c1d": oi_c1d, "mas": mas,
        }
    bts = cache["BTC"]["ts"]
    cache["_b_idx"] = {int(bts[i]): i for i in range(len(bts))}
    return cache


def run_buf(
    cache: dict[str, Any],
    *,
    bar_sec: int,
    ma_name: str,
    z_min: float = 1.25,
    vwap_k: float = 0.0,
    vwap_max: float = 99.0,
    enforce_vol: bool = True,
    sl_mult: float = 3.5,
    max_bars: int = 120,
    min_pct: float = 0.0,       # min clearance % beyond spike H/L
    max_pct: float = 99.0,      # optional max clearance % (anti-chase!)
    min_atr: float = 0.0,       # min clearance in ATR14 units
    min_clloc: float = 0.0,     # min breakout candle aligned close location
    kill_fake: bool = False,    # cancel watch on shallow touch/wick past H/L without clearing buffer!
    req_bf7: bool = False,
    req_oi_delev: bool = False,
    ttl: int = 6,
    max_rng: float = 5.0,
) -> pd.DataFrame:
    b_idx = cache["_b_idx"]; b_f7 = cache["BTC"]["fcvd7d"]
    rows = []
    for sym in ALL33:
        c = cache[sym]
        ts, op, hi, lo, cl, qv, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["qv"], c["fbp"]
        slq, llq, atr, sz, lz, vz, oi1d = c["slq"], c["llq"], c["atr"], c["sz"], c["lz"], c["vz"], c["oi_c1d"]
        mg = c["mas"][ma_name]
        n = len(ts)
        vz_ok = np.isfinite(vz) if vwap_k > 0 else np.ones(n, dtype=bool)
        if vwap_k > 0:
            l_sp = vz_ok & (sz > z_min) & (slq > llq) & (vz >= vwap_k) & (vz < vwap_max) & (mg >= 0.0)
            s_sp = vz_ok & (lz > z_min) & (llq > slq) & (vz <= -vwap_k) & (vz > -vwap_max) & (mg <= 0.0)
        else:
            l_sp = (sz > z_min) & (slq > llq) & (mg >= 0.0)
            s_sp = (lz > z_min) & (llq > slq) & (mg <= 0.0)
        sp_any = l_sp | s_sp
        watches: list[dict[str, Any]] = []
        busy_until = -1
        start_i = max(40, n // 10)
        for i in range(start_i, n - 4):
            if not watches and not sp_any[i]:
                continue
            cur_ts = int(ts[i])
            triggered = []
            if watches:
                kept = []
                hi_i, lo_i, cl_i, qv_i, at_i = float(hi[i]), float(lo[i]), float(cl[i]), float(qv[i]), float(atr[i])
                rng_i = max(1e-12, hi_i - lo_i)
                for w in watches:
                    if i - w["sp_i"] > ttl:
                        continue
                    sd_ = w["side"]
                    if sd_ == "long":
                        if cl_i < w["lo"]:
                            continue
                        touched = hi_i > w["hi"]
                        dist_pct = (cl_i - w["hi"]) / w["hi"] * 100.0
                        clloc = (cl_i - lo_i) / rng_i
                    else:
                        if cl_i > w["hi"]:
                            continue
                        touched = lo_i < w["lo"]
                        dist_pct = (w["lo"] - cl_i) / w["lo"] * 100.0
                        clloc = (hi_i - cl_i) / rng_i
                    dist_atr = (dist_pct / 100.0 * (w["hi"] if sd_ == "long" else w["lo"])) / max(1e-12, at_i)
                    cleared = (dist_pct > min_pct) and (dist_pct <= max_pct) and (dist_atr >= min_atr) and (clloc >= min_clloc)
                    if cleared:
                        vol_ok = (not enforce_vol) or (qv_i > w["vol"])
                        if vol_ok:
                            triggered.append(w)
                        # else consume weak vol break (consT)
                    elif kill_fake and touched:
                        # Shallow touch-and-back fakeout -> drop watch!
                        continue
                    else:
                        kept.append(w)
                watches = kept

            if triggered and cur_ts + bar_sec > busy_until and atr[i] > 0:
                triggered.sort(key=lambda z: z["sp_i"], reverse=True)
                bi = b_idx.get(cur_ts)
                for w in triggered:
                    sd_ = w["side"]; sgn = 1.0 if sd_ == "long" else -1.0
                    if sgn * float(mg[i]) < 0.0:
                        continue
                    if req_bf7 and (bi is None or not np.isfinite(b_f7[bi]) or sgn * float(b_f7[bi]) < 0.0):
                        continue
                    if req_oi_delev and (not np.isfinite(oi1d[i]) or oi1d[i] >= 0.0):
                        continue
                    ep = float(op[i + 1]); at = float(atr[i])
                    sl_b = w["lo"] if sd_ == "long" else w["hi"]
                    rk_b = (ep - sl_b) * sgn
                    if rk_b <= 1e-12:
                        continue
                    sl_use = ep - sgn * max(rk_b, sl_mult * at)
                    _, r4, r10, r20, xt = sim_trail_costs(op, hi, lo, cl, ts, fbp, i + 1, sd_, sl_use, at, "FIXED_2R", max_bars=max_bars)
                    if not np.isfinite(r10):
                        continue
                    busy_until = int(xt)
                    rows.append({"sym": sym, "side": sd_, "ts_entry": cur_ts + bar_sec, "xt": int(xt), "r4": r4, "r10": r10, "r20": r20})
                    break
            if sp_any[i]:
                if l_sp[i]:
                    rp = (hi[i] - lo[i]) / max(1e-12, lo[i]) * 100.0
                    if rp <= max_rng:
                        watches.append({"side": "long", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]), "vol": float(qv[i])})
                if s_sp[i]:
                    rp = (hi[i] - lo[i]) / max(1e-12, hi[i]) * 100.0
                    if rp <= max_rng:
                        watches.append({"side": "short", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]), "vol": float(qv[i])})
    return pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True) if rows else pd.DataFrame()


def run_suite(title: str, cache: dict[str, Any], all_days: np.ndarray, bar_sec: int, max_bars: int, base_kw: dict[str, Any]) -> None:
    print(f"\n=== {title} ===", flush=True)
    print(f"  {'Clearance Rule':34s} | {'RawN':>4} {'WR':>5} {'μ10':>6} {'μ20':>6} {'PF':>4} | {'C4':>6} {'C8':>6} {'ALL':>6} {'C8_20':>6} | {'Sh8':>5} {'Q+':>3} {'DSR':>5} | {'IS':>5} {'OO':>5}", flush=True)
    print("  " + "-" * 136, flush=True)
    rules = [
        ("BASE: >0.00% (close past H/L)",   dict(min_pct=0.00)),
        ("PCT >= 0.05% (keep fake)",        dict(min_pct=0.05)),
        ("PCT >= 0.10% (keep fake)",        dict(min_pct=0.10)),
        ("PCT >= 0.15% (keep fake)",        dict(min_pct=0.15)),
        ("PCT >= 0.25% (keep fake)",        dict(min_pct=0.25)),
        ("PCT >= 0.50% (keep fake)",        dict(min_pct=0.50)),
        ("PCT >= 0.75% (keep fake)",        dict(min_pct=0.75)),
        ("PCT >= 1.00% (keep fake)",        dict(min_pct=1.00)),
        ("PCT >= 0.15% KILL_FAKE",          dict(min_pct=0.15, kill_fake=True)),
        ("PCT >= 0.25% KILL_FAKE",          dict(min_pct=0.25, kill_fake=True)),
        ("PCT >= 0.50% KILL_FAKE",          dict(min_pct=0.50, kill_fake=True)),
        ("BAND [0.10%, 1.00%]",             dict(min_pct=0.10, max_pct=1.00)),
        ("BAND [0.25%, 1.50%]",             dict(min_pct=0.25, max_pct=1.50)),
        ("ATR >= 0.10x",                    dict(min_atr=0.10)),
        ("ATR >= 0.20x",                    dict(min_atr=0.20)),
        ("ATR >= 0.35x",                    dict(min_atr=0.35)),
        ("ATR >= 0.50x",                    dict(min_atr=0.50)),
        ("ATR >= 0.75x",                    dict(min_atr=0.75)),
        ("ClLoc >= 0.65 (strong close)",    dict(min_clloc=0.65)),
        ("PCT>=0.15% + ClLoc>=0.65",        dict(min_pct=0.15, min_clloc=0.65)),
        ("ATR>=0.20x + ClLoc>=0.65",        dict(min_atr=0.20, min_clloc=0.65)),
    ]
    for nm, kw in rules:
        kk = dict(base_kw); kk.update(kw)
        df_ = run_buf(cache, bar_sec=bar_sec, max_bars=max_bars, **kk)
        if len(df_) < 15:
            print(f"  {nm:34s} | {len(df_):4d} (too few)", flush=True)
            continue
        r = df_["r10"].to_numpy(float); r20 = df_["r20"].to_numpy(float)
        pf = r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum()))
        p4 = pack(df_, all_days, "r10", "r4", "r20", "xt", max_open=4)
        p8 = pack(df_, all_days, "r10", "r4", "r20", "xt", max_open=8)
        pa = pack(df_, all_days, "r10", "r4", "r20", "xt", max_open=33)
        print(f"  {nm:34s} | {len(r):4d} {100*(r>0).mean():4.1f}% {r.mean():+6.3f} {r20.mean():+6.3f} {pf:4.2f} | {p4['t10']:+6.1f} {p8['t10']:+6.1f} {pa['t10']:+6.1f} {p8['t20']:+6.1f} | {p8['sh']:+5.2f} {p8['qp']:>3} {pa['dsr']:4.1f}% | {p8['is']:+5.1f} {p8['oo']:+5.1f}", flush=True)


def main() -> None:
    print("Loading ALL33 30m parquets & pre-seed history...", flush=True)
    raw30, pre30 = {}, {}
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp"):
            if col not in df.columns: df[col] = 0.0
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
        raw30[sym] = df
        pre30[sym] = build_pre_ov19(sym)[1] if sym in OV19 else fetch_pre_30m(sym, max_bars=10500)[1]
    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)

    c30 = build_cache(raw30, pre30, 1, 1800, 288, [("E233", "e", 233), ("S2200", "s", 2200)])
    c4h = build_cache(raw30, pre30, 8, 14400, 36, [("S275", "s", 275)])

    run_suite("1. 30m EMA233 VWAP±1SD (3.0A_2R, V1 vol>sp)", c30, all_days, 1800, 240,
              dict(ma_name="E233", z_min=1.25, vwap_k=1.0, enforce_vol=True, sl_mult=3.0))
    run_suite("2. 30m SMA2200 VWAP±1SD (3.0A_2R, V1 vol>sp)", c30, all_days, 1800, 240,
              dict(ma_name="S2200", z_min=1.25, vwap_k=1.0, enforce_vol=True, sl_mult=3.0))
    run_suite("3. SHADOW 4H BRK4H_S275 (3.5A_2R, V1 vol>sp)", c4h, all_days, 14400, 120,
              dict(ma_name="S275", z_min=1.25, vwap_k=0.0, enforce_vol=True, sl_mult=3.5))
    run_suite("4. 4H S275 W9 (VWAP[1.0,2.5)+BF7>=0+OI1d<0, V0)", c4h, all_days, 14400, 120,
              dict(ma_name="S275", z_min=1.25, vwap_k=1.0, vwap_max=2.5, enforce_vol=False, sl_mult=3.5, req_bf7=True, req_oi_delev=True))


if __name__ == "__main__":
    main()

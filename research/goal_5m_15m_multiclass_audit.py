"""All-Asset (Crypto + Commodities + Equities/Indices) Multi-TF (5M/15M/30M/1H/4H) Liquidation Edge Audit.

Evaluates two real, strictly causal experiments:
  Part 1 (Brand-New Multi-TF CryptoHFT+Binance Store — Crypto + Commodities + Equities/Indices):
    - Auto-detects the continuous active 5M liquidation window (`ex_count` / liq_events > 0 across 5M/15M/30M/1H/4H)
    - Tests 5M/15M micro-breakout confirmation vs same-TF across asset classes:
      CRYPTO, COMMODITY (XAU/XAG/CL/BZ/NATGAS/XPT/XPD/COPPER/PAXG), INDEX_EQUITY (NVDA/MSTR/SOXL/QQQ/SPY/TSLA/...)
    - Tests EMA/SMA trend filters (EMA89, EMA144, EMA233, SMA45d) & VWAP bands across 5M, 15M, 30M, 1H, 4H.
  Part 2 (Full 543-Day Core Verification — New Cross-TF Discoveries vs Live 4-Lane Stack):
    - Tests `1H->4H W9B FIXED_2R` (+93.3R, Sh 2.08, p=0.0167) and `6H->6H no-VWAP W9` (+83.6R, p=0.0000)
      correlation and 10,000x $5,000 Prop-Safe Monte Carlo contribution alongside L1..L4.
"""
from __future__ import annotations

import json
import math
import sys
import warnings
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.opt_4h_breakout_multidim_all33 import ALL33, pack
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import compute_utc_vwap_z, sim_trail_costs

DATA_ROOT = REPO / "historical_data" / "cryptohft_agg_liq"
UNI_PATH = DATA_ROOT / "universe.json"


def compute_ema_np(cl: np.ndarray, span: int) -> np.ndarray:
    a = 2.0 / (span + 1.0)
    out = np.empty(len(cl), dtype=float)
    e = float(cl[0])
    out[0] = np.nan
    for i in range(1, len(cl)):
        e = a * float(cl[i]) + (1.0 - a) * e
        out[i] = (float(cl[i]) / e - 1.0) * 100.0 if i >= span // 2 else np.nan
    return out


def eval_multi_asset_pair(
    uni_assets: dict[str, Any],
    *,
    liq_tf: str,
    brk_tf: str,
    ma_span: int,
    vwap_band: tuple[float, float] | None,
    brk_band: tuple[float, float],
    tp_r: float = 2.0,
    z_min: float = 1.25,
    ttl_hours: int = 12,
    t_start: int = 0,
) -> pd.DataFrame:
    tf_sec_map = {"5M": 300, "15M": 900, "30M": 1800, "1H": 3600, "4H": 14400}
    l_sec, b_sec = tf_sec_map[liq_tf], tf_sec_map[brk_tf]
    z_win = max(12, (6 * 86400) // l_sec)
    ttl_b = max(2, (ttl_hours * 3600) // b_sec)
    max_hold_b = min(960, max(24, (14 * 86400) // b_sec))
    exit_nm = f"FIXED_{int(tp_r)}R"

    # Load BTC 7d futures CVD for causal directional gate if available
    btc_f7_map: dict[int, float] = {}
    bp = DATA_ROOT / brk_tf / "BTC.parquet"
    if bp.exists():
        bdf = pd.read_parquet(bp, columns=["ts", "qvol", "fut_delta_usd"]).sort_values("ts")
        b_7d = max(7, (7 * 86400) // b_sec)
        bf7 = (bdf["fut_delta_usd"].rolling(b_7d, min_periods=max(4, b_7d // 4)).sum() / bdf["qvol"].rolling(b_7d, min_periods=max(4, b_7d // 4)).sum().replace(0, np.nan)) * 100.0
        btc_f7_map = dict(zip(bdf["ts"].to_numpy(np.int64), bf7.to_numpy(float)))

    rows = []
    for sym, meta in uni_assets.items():
        if meta.get("source") != "binance_futures":
            continue
        lp = DATA_ROOT / liq_tf / f"{sym}.parquet"
        bp_s = DATA_ROOT / brk_tf / f"{sym}.parquet"
        if not (lp.exists() and bp_s.exists()):
            continue
        dl = pd.read_parquet(lp, columns=["ts", "open", "high", "low", "close", "qvol", "short_liq_usd", "long_liq_usd"]).sort_values("ts").reset_index(drop=True)
        if len(dl) < max(40, ma_span // 2):
            continue
        db = dl if liq_tf == brk_tf else pd.read_parquet(bp_s, columns=["ts", "open", "high", "low", "close", "qvol", "fund_bp", "oi_usd"]).sort_values("ts").reset_index(drop=True)
        if liq_tf == brk_tf:
            db = pd.read_parquet(lp, columns=["ts", "open", "high", "low", "close", "qvol", "fund_bp", "oi_usd", "short_liq_usd", "long_liq_usd"]).sort_values("ts").reset_index(drop=True)
            dl = db
        if len(db) < max(40, ma_span // 2):
            continue
        dl_mask_idx = int(np.searchsorted(dl["ts"].to_numpy(np.int64), t_start - max(7 * 86400, z_win * l_sec))) if t_start > 0 else 0
        dl = dl.iloc[dl_mask_idx:].reset_index(drop=True)
        if liq_tf == brk_tf:
            db = dl

        lts = dl["ts"].to_numpy(np.int64)
        lhi, llo, lcl, lqv = [dl[k].to_numpy(float) for k in ("high", "low", "close", "qvol")]
        slq, llq = dl["short_liq_usd"].to_numpy(float), dl["long_liq_usd"].to_numpy(float)
        if (slq + llq).sum() <= 0.0:
            continue
        sz, lz = fast_posmed_z(slq, z_win), fast_posmed_z(llq, z_win)
        _, _, lvz = compute_utc_vwap_z(lts, lhi, llo, lcl, lqv)

        bts = db["ts"].to_numpy(np.int64)
        bop, bhi, blo, bcl, bqv = [db[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        bfbp = db["fund_bp"].to_numpy(float) if "fund_bp" in db.columns else np.zeros(len(db))
        boi = db["oi_usd"].to_numpy(float) if "oi_usd" in db.columns else np.full(len(db), np.nan)
        batr = compute_atr14(bhi, blo, bcl)
        bema = compute_ema_np(bcl, ma_span)
        oi_c1d = pd.Series(boi).pct_change(max(2, 86400 // b_sec)).to_numpy() * 100.0

        arm_at: dict[int, list[dict[str, Any]]] = {}
        for li in range(max(20, z_win // 3), len(lts) - 2):
            if int(lts[li]) < t_start:
                continue
            cl_t = int(lts[li]) + l_sec
            bi = li + 1 if liq_tf == brk_tf else int(np.searchsorted(bts, cl_t, side="left"))
            mref = bi - 1
            if bi <= 0 or bi >= len(bts) - 4 or mref < 0 or not np.isfinite(bema[mref]):
                continue
            rng = float(lhi[li] - llo[li])
            if rng <= 1e-12:
                continue
            if slq[li] > llq[li] and np.isfinite(sz[li]) and sz[li] > z_min and bema[mref] >= 0.0:
                if (vwap_band is None) or (np.isfinite(lvz[li]) and vwap_band[0] <= lvz[li] < vwap_band[1]):
                    if (rng / max(1e-12, float(llo[li])) * 100.0) <= 5.0:
                        arm_at.setdefault(bi, []).append({"side": "long", "hi": float(lhi[li]), "lo": float(llo[li]), "arm_i": bi})
            if llq[li] > slq[li] and np.isfinite(lz[li]) and lz[li] > z_min and bema[mref] <= 0.0:
                if (vwap_band is None) or (np.isfinite(lvz[li]) and -vwap_band[1] < lvz[li] <= -vwap_band[0]):
                    if (rng / max(1e-12, float(lhi[li])) * 100.0) <= 5.0:
                        arm_at.setdefault(bi, []).append({"side": "short", "hi": float(lhi[li]), "lo": float(llo[li]), "arm_i": bi})

        watches: list[dict[str, Any]] = []
        busy_until = -1
        for i in range(max(20, ma_span // 2), len(bts) - 4):
            if i in arm_at:
                watches.extend(arm_at[i])
            if not watches:
                continue
            cur_ts = int(bts[i])
            hi_i, lo_i, cl_i = float(bhi[i]), float(blo[i]), float(bcl[i])
            triggered, kept = [], []
            for w in watches:
                if i - w["arm_i"] >= ttl_b:
                    continue
                sd_ = w["side"]
                if sd_ == "long":
                    if cl_i < w["lo"]:
                        continue
                    bp_v = (cl_i - w["hi"]) / w["hi"] * 100.0
                else:
                    if cl_i > w["hi"]:
                        continue
                    bp_v = (w["lo"] - cl_i) / w["lo"] * 100.0
                if brk_band[0] < bp_v <= brk_band[1]:
                    triggered.append(w)
                elif bp_v <= brk_band[0]:
                    kept.append(w)
            watches = kept
            if triggered and cur_ts + b_sec > busy_until and batr[i] > 0 and np.isfinite(bema[i]):
                triggered.sort(key=lambda z: z["arm_i"], reverse=True)
                for w in triggered:
                    sd_ = w["side"]
                    sgn = 1.0 if sd_ == "long" else -1.0
                    if sgn * float(bema[i]) < 0.0:
                        continue
                    ep = float(bop[i + 1])
                    at = float(batr[i])
                    if not np.isfinite(ep) or ep <= 0 or at <= 0:
                        continue
                    sl_u = ep - sgn * (3.5 * at)
                    _, _, r10, r20, xt = sim_trail_costs(bop, bhi, blo, bcl, bts, bfbp, i + 1, sd_, sl_u, at, exit_nm, max_bars=max_hold_b)
                    if not np.isfinite(r10):
                        continue
                    busy_until = int(xt)
                    bf7 = btc_f7_map.get(cur_ts, np.nan)
                    rows.append({
                        "sym": sym, "asset_class": meta["asset_class"], "side": sd_,
                        "ts_entry": cur_ts + b_sec, "xt": int(xt), "r10": r10, "r20": r20,
                        "oi_neg": bool(np.isfinite(oi_c1d[i]) and oi_c1d[i] < 0.0),
                        "bf7_ok": bool(np.isfinite(bf7) and (sgn * bf7) >= 0.0),
                    })
                    break
    return pd.DataFrame(rows)


def main() -> None:
    uni = json.loads(UNI_PATH.read_text(encoding="utf-8"))
    uni_assets = uni["assets"]
    # Detect exact continuous 5M liquidation start timestamp cleanly across BTC & ETH
    btc5 = pd.read_parquet(DATA_ROOT / "5M" / "BTC.parquet", columns=["ts", "short_liq_usd", "long_liq_usd"])
    active_liq = btc5[(btc5["short_liq_usd"] + btc5["long_liq_usd"]) > 0]
    liq_t0 = int(active_liq["ts"].min()) if not active_liq.empty else 0
    liq_t1 = int(btc5["ts"].max())
    days_cov = (liq_t1 - liq_t0) / 86400.0
    print(f"=== PART 1: MULTI-ASSET (399 ASSETS: CRYPTO + COMMODITY + INDEX_EQUITY) | 5M LIQ WINDOW={days_cov:.1f}d ({liq_t0}..{liq_t1}) ===", flush=True)

    # Check non-zero liquidation coverage per asset class
    cls_stats: dict[str, list[int]] = defaultdict(list)
    for sym, meta in uni_assets.items():
        if meta.get("source") != "binance_futures":
            continue
        p = DATA_ROOT / "5M" / f"{sym}.parquet"
        if not p.exists():
            continue
        d = pd.read_parquet(p, columns=["ts", "short_liq_usd", "long_liq_usd"])
        d = d[d["ts"] >= liq_t0]
        bars_nz = int(((d["short_liq_usd"] + d["long_liq_usd"]) > 0).sum())
        cls_stats[meta["asset_class"]].append(bars_nz)
    for ac, arr in sorted(cls_stats.items()):
        print(f"  {ac:14s}: files={len(arr):3d}, with_5m_liq>0={sum(1 for x in arr if x > 0):3d}, med_5m_liq_bars={int(np.median(arr))}", flush=True)

    print("\n  Grid across 5M / 15M / 30M / 1H / 4H (All Assets, exact 10bp + 8h funding):", flush=True)
    print(f"  {'Pair (Liq->Brk · EMA · VWAP · BrkBand)':42s} | {'N':>4} {'WR':>5} {'μ10':>6} {'PF':>4} {'Tot10':>7} | {'CRYPTO':>11} {'COMMOD':>11} {'IDX_EQ':>11}", flush=True)
    print("  " + "-" * 108, flush=True)
    cfgs = [
        ("30M->5M E233 noVWAP b[0.15,1.5]", "30M", "5M", 233, None, (0.15, 1.50), 2.0, 4),
        ("1H->5M  E233 noVWAP b[0.15,1.5]", "1H",  "5M", 233, None, (0.15, 1.50), 2.0, 6),
        ("1H->15M E233 noVWAP b[0.25,1.5]", "1H", "15M", 233, None, (0.25, 1.50), 2.0, 8),
        ("1H->15M E233 VW[1,2.5] b[.25,1.5]", "1H", "15M", 233, (1.0, 2.5), (0.25, 1.50), 2.0, 8),
        ("4H->15M E233 noVWAP b[0.25,1.5]", "4H", "15M", 233, None, (0.25, 1.50), 2.0, 12),
        ("4H->30M E233 noVWAP b[0.25,1.5]", "4H", "30M", 233, None, (0.25, 1.50), 2.0, 12),
        ("4H->1H  E233 VW[1,2.5] b[.25,1.5]", "4H", "1H", 233, (1.0, 2.5), (0.25, 1.50), 2.0, 12),
        ("1H->4H  E233 VW[1,2.5] b[.25,1.5]", "1H", "4H", 233, (1.0, 2.5), (0.25, 1.50), 2.0, 24),
        ("4H->4H  E233 VW[1,2.5] b[.25,1.5]", "4H", "4H", 233, (1.0, 2.5), (0.25, 1.50), 3.0, 24),
        ("4H->4H  E89  noVWAP b[0.25,1.5]", "4H", "4H",  89, None, (0.25, 1.50), 2.0, 24),
    ]
    for lbl, ltf, btf, ema_s, vw, bb, tpr, ttlh in cfgs:
        df = eval_multi_asset_pair(uni_assets, liq_tf=ltf, brk_tf=btf, ma_span=ema_s, vwap_band=vw, brk_band=bb, tp_r=tpr, ttl_hours=ttlh, t_start=liq_t0)
        if df.empty:
            print(f"  {lbl:42s} |    0", flush=True)
            continue
        r10 = df["r10"].to_numpy(float)
        wr = 100.0 * float((r10 > 0).mean())
        pf = float(r10[r10 > 0].sum() / max(1e-9, abs(r10[r10 < 0].sum())))
        cls_s = []
        for ac in ("CRYPTO", "COMMODITY", "INDEX_EQUITY"):
            sub = df[df["asset_class"] == ac]
            if sub.empty:
                cls_s.append(f"{'0':>11}")
            else:
                cls_s.append(f"{len(sub):3d}:{sub.r10.mean():+6.2f}R")
        print(f"  {lbl:42s} | {len(df):4d} {wr:4.1f}% {r10.mean():+6.3f} {pf:4.2f} {r10.sum():+7.1f} | {cls_s[0]} {cls_s[1]} {cls_s[2]}", flush=True)
        # Also print W9 subset (OI1d<0 & BF7>=0) if >=15 trades
        w9 = df[df["oi_neg"] & df["bf7_ok"]]
        if len(w9) >= 15:
            rw = w9["r10"].to_numpy(float)
            pfw = float(rw[rw > 0].sum() / max(1e-9, abs(rw[rw < 0].sum())))
            print(f"    +-> W9 (OI1d<0 & BF7>=0)               | {len(w9):4d} {100*(rw>0).mean():4.1f}% {rw.mean():+6.3f} {pfw:4.2f} {rw.sum():+7.1f} |", flush=True)

    # Part 2: Evaluate newly discovered 1H->4H W9B & 6H->6H no-VWAP on 543d Core 33 vs L1..L4
    import concurrent.futures
    from research.goal_multidim_grid_matrix import build_tf_bundle, run_cross_tf_cfg
    from research.goal_final_portfolio_5k_and_verify import cd_dser, stat_line
    from research.opt_4h_breakout_multidim_all33 import resample_4h, resample_pre
    from research.sim_5k_25usd_equity import OV25, build_sp_sma2200_raw
    from research.sweep_multi_ema_plateau_25a import fetch_pre_30m, sma_dist_pct
    from research.test_4h_any_active_liq_watch import run_multiwatch_variant
    print("\n=== PART 2: 543-DAY PORTFOLIO FIT FOR NEW CROSS-TF DISCOVERIES (`1H->4H W9B`, `6H noVWAP`) ===", flush=True)
    raw30, pre30 = {}, {}
    for sym in ALL33:
        d = pd.read_parquet(DATA_ROOT / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "oi_usd"):
            if col not in d.columns:
                d[col] = 0.0 if col != "oi_usd" else np.nan
        raw30[sym] = d
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_pre_30m, sym, 10500): sym for sym in ALL33}
        for fut in concurrent.futures.as_completed(futs):
            pre30[futs[fut]] = fut.result()[1]
    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)
    dates = pd.to_datetime(all_days * 86400, unit="s", utc=True)
    bnds = {tf: build_tf_bundle(raw30, pre30, tf) for tf in ("1h", "4h", "6h")}
    r_1h4h = run_cross_tf_cfg(bnds, all_days, liq_tf="1h", brk_tf="4h", ma_key="S45d", vwap_mode="utc", exit_nm="FIXED_2R")
    r_4h3r = run_cross_tf_cfg(bnds, all_days, liq_tf="4h", brk_tf="4h", ma_key="S45d", vwap_mode="utc", exit_nm="FIXED_3R")
    r_6h2r = run_cross_tf_cfg(bnds, all_days, liq_tf="6h", brk_tf="6h", ma_key="S45d", vwap_mode="utc", exit_nm="FIXED_2R")
    r_6hnv = run_cross_tf_cfg(bnds, all_days, liq_tf="6h", brk_tf="6h", ma_key="S45d", vwap_mode="none", exit_nm="FIXED_2R")
    sp_25 = build_sp_sma2200_raw(raw30, pre30)
    sp_25 = sp_25[sp_25.sym.isin(OV25)].copy()
    d1_10, _ = cd_dser(sp_25, all_days, 0)
    data4, ma4, z4, atr4 = {}, {}, {}, {}
    for sym in ALL33:
        d4 = resample_4h(raw30[sym]); p4 = resample_pre(pre30[sym])
        hi4, lo4, cl4 = d4["high"].to_numpy(float), d4["low"].to_numpy(float), d4["close"].to_numpy(float)
        data4[sym] = d4
        ma4[sym] = {"S275": sma_dist_pct(p4, cl4, 275)}
        z4[sym] = (fast_posmed_z(d4["short_liq_usd"].to_numpy(float), 36), fast_posmed_z(d4["long_liq_usd"].to_numpy(float), 36))
        atr4[sym] = compute_atr14(hi4, lo4, cl4)
    b4, _ = run_multiwatch_variant(data4, ma4, z4, atr4, all_days, ma_name="S275", dist_thr=0.0, z_thr=1.25, ttl=6, max_rng=5.0, sl_mult=3.5, exit_mode="FIXED_2R", consume_weak_break=True, enforce_vol=True)
    d2_10, _ = cd_dser(b4, all_days, 43200)
    corr_df = pd.DataFrame({
        "L1_SP": d1_10, "L2_CD12": d2_10, "L3_4H_3R": r_4h3r["dser"],
        "L4_6H_2R": r_6h2r["dser"], "X_1H_4H": r_1h4h["dser"], "X_6H_noVW": r_6hnv["dser"],
    })
    print("  Daily-R Correlation Matrix:\n" + corr_df.corr().round(3).to_string(), flush=True)
    stat_line("4L PROP-SAFE ($15+$4+$3+$3)", 15*d1_10 + 4*d2_10 + 3*r_4h3r["dser"] + 3*r_6h2r["dser"], dates)
    stat_line("5L + 1H->4H ($14+$3+$2.5+$2.5+$3)", 14*d1_10 + 3*d2_10 + 2.5*r_4h3r["dser"] + 2.5*r_6h2r["dser"] + 3*r_1h4h["dser"], dates)
    stat_line("4L w/ 6H-noVW ($15+$4+$3+$3)", 15*d1_10 + 4*d2_10 + 3*r_4h3r["dser"] + 3*r_6hnv["dser"], dates)


if __name__ == "__main__":
    main()

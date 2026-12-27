"""Test User's Multi-Watch 4H Rule: ANY Active Blue/Yellow Liq Candle Breaking Out with vol_cf > vol_sp Enters.

Matches user's BTC 4H screenshot (80.5k -> 66k cascade with many consecutive blue long-liq candles).
Key difference from earlier single-watch `rng<=5%, TTL<=3` script:
  - Maintains a LIST of ALL active blue (short-side) / yellow (long-side) z-score liq candles simultaneously!
  - Drops a watch ONLY if:
      (a) price closes beyond its OPPOSITE extreme (invalidated), OR
      (b) TTL bars expire (tests TTL = 3, 6, 12, 24 bars), OR
      (c) it fires a breakout (close < L with vol_cf > vol_sp for SHORT; close > H with vol_cf > vol_sp for LONG).
  - Crucial subtle test:
      * mode=VOL_ONLY_BREAK: if a bar breaks L/H with vol_cf <= vol_sp, keep watching (ignore weak break) vs consume/expire it!
      * mode=NO_RNG_CAP: allow big blue candles (>5% like the 80.3k->76k bar!) vs rng<=5%.
  - Strictly enforces MAX 1 OPEN POSITION PER ASSET (no overlapping trades on same symbol), C8 global cap,
    exact 8h funding (`fund_bp='first'` + `% 28800 == 0`), 4bp / 10bp / 20bp+0.15R stress.
  - Compares AST >= 0%, 2%, 3%, 5% on EMA 144, EMA 233, SMA 275 (45.8d) + 3.5A FIXED_2R vs 3.0A CHAND_3.25_TP8 vs EXACT_2R.
  - Runs 500-draw same-regime placebo on the top multi-watch variant!
"""
from __future__ import annotations

import math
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

from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA14, OV19
from research.opt_4h_breakout_multidim_all33 import (
    ALL33, BAR_SEC, boot_ci, pack, resample_4h, resample_pre, sim_trail,
)
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, ema_dist_pct, fetch_pre_30m, sma_dist_pct


def run_multiwatch_variant(
    data4: dict[str, pd.DataFrame],
    ma4: dict[str, dict[str, np.ndarray]],
    z4: dict[str, tuple[np.ndarray, np.ndarray]],
    atr4: dict[str, np.ndarray],
    all_days: np.ndarray,
    *,
    ma_name: str,
    dist_thr: float,
    z_thr: float,
    ttl: int,
    max_rng: float,
    sl_mult: float,
    exit_mode: str,
    consume_weak_break: bool,
    enforce_vol: bool,
    pick_policy: str = "newest",  # newest | oldest | highest_z
) -> tuple[pd.DataFrame, dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for sym in ALL33:
        d = data4[sym]
        ts = d["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [d[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fbp = d["fund_bp"].to_numpy(float)
        slq, llq = d["short_liq_usd"].to_numpy(float), d["long_liq_usd"].to_numpy(float)
        atr = atr4[sym]
        sz, lz = z4[sym]
        md = ma4[sym][ma_name]
        # active watches: list of dicts (side, sp_i, hi, lo, vol, z)
        watches: list[dict[str, Any]] = []
        busy_until_ts = -1

        for i in range(90, len(ts) - 4):
            cur_ts = int(ts[i])
            # 1. Check all existing watches against bar i close
            triggered: list[dict[str, Any]] = []
            kept: list[dict[str, Any]] = []
            for w in watches:
                if i - w["sp_i"] > ttl:
                    continue
                sd_ = w["side"]
                if sd_ == "long":
                    if cl[i] < w["lo"]:
                        continue  # invalidated opposite close
                    broke = cl[i] > w["hi"]
                else:
                    if cl[i] > w["hi"]:
                        continue
                    broke = cl[i] < w["lo"]
                if broke:
                    vol_ok = (not enforce_vol) or (qv[i] > w["vol"])
                    if vol_ok:
                        triggered.append(w)
                    elif not consume_weak_break:
                        kept.append(w)
                    # if consume_weak_break, drop w without entering
                else:
                    kept.append(w)
            watches = kept

            # 2. If not already in an open trade on this asset, check MA gate & fire one watch
            if cur_ts + BAR_SEC > busy_until_ts and triggered and atr[i] > 0:
                if pick_policy == "newest":
                    triggered.sort(key=lambda z: z["sp_i"], reverse=True)
                elif pick_policy == "oldest":
                    triggered.sort(key=lambda z: z["sp_i"])
                else:
                    triggered.sort(key=lambda z: z["z"], reverse=True)
                for w in triggered:
                    sd_ = w["side"]
                    sgn = 1.0 if sd_ == "long" else -1.0
                    dist_al = sgn * float(md[i])
                    if dist_al < dist_thr:
                        continue
                    ep = float(op[i + 1])
                    at = float(atr[i])
                    slp = float(w["lo"]) if sd_ == "long" else float(w["hi"])
                    risk = (ep - slp) * sgn
                    if risk <= 1e-12:
                        continue
                    if max_rng < 50.0 and risk / ep * 100.0 > max_rng * 1.25:
                        continue
                    sl_use = slp if sl_mult == 0.0 else (ep - sgn * max(risk, sl_mult * at))
                    r4, xt = sim_trail(op, hi, lo, cl, ts, fbp, i + 1, sd_, sl_use, at, exit_mode, rt_bp=4.0)
                    r10, _ = sim_trail(op, hi, lo, cl, ts, fbp, i + 1, sd_, sl_use, at, exit_mode, rt_bp=10.0)
                    r20, _ = sim_trail(op, hi, lo, cl, ts, fbp, i + 1, sd_, sl_use, at, exit_mode, rt_bp=20.0, slip_r=0.15)
                    if np.isfinite(r10):
                        busy_until_ts = int(xt)
                        rows.append({
                            "sym": sym, "side": sd_, "ts_entry": cur_ts + BAR_SEC,
                            "sp_ts": int(ts[w["sp_i"]]), "age": i - w["sp_i"],
                            "r4": r4, "r10": r10, "r20": r20, "xt": int(xt),
                        })
                        break  # max 1 open per asset

            # 3. Register bar i itself if it is a new yellow/blue Z-score liquidation candle
            for sd_, zval, dom_ok in (
                ("long", float(sz[i]) if np.isfinite(sz[i]) else -9.0, slq[i] > llq[i]),
                ("short", float(lz[i]) if np.isfinite(lz[i]) else -9.0, llq[i] > slq[i]),
            ):
                if zval > z_thr and dom_ok:
                    rng = hi[i] - lo[i]
                    if rng <= 1e-12:
                        continue
                    rng_pct = rng / max(1e-12, lo[i] if sd_ == "long" else hi[i]) * 100.0
                    if rng_pct <= max_rng:
                        watches.append({"side": sd_, "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]), "vol": float(qv[i]), "z": zval})

    if not rows:
        return pd.DataFrame(), pack(pd.DataFrame(), all_days, "r10", "r4", "r20", "xt")
    df_out = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    return df_out, pack(df_out, all_days, "r10", "r4", "r20", "xt")


def main() -> None:
    print("Loading ALL33 4H data (exact 8h funding, pre-seeded E144/E233/S275)...", flush=True)
    data4: dict[str, pd.DataFrame] = {}
    ma4: dict[str, dict[str, np.ndarray]] = {}
    z4: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    atr4: dict[str, np.ndarray] = {}
    for sym in ALL33:
        df30 = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for c in ("fund_bp", "fut_delta_usd"):
            if c not in df30.columns: df30[c] = 0.0
        d = resample_4h(df30)
        p = resample_pre(build_pre_ov19(sym)[1] if sym in OV19 else fetch_pre_30m(sym, max_bars=4000)[1])
        data4[sym] = d
        cl = d["close"].to_numpy(float); hi = d["high"].to_numpy(float); lo = d["low"].to_numpy(float)
        ma4[sym] = {"E144": ema_dist_pct(p, cl, 144), "E233": ema_dist_pct(p, cl, 233), "S275": sma_dist_pct(p, cl, 275)}
        z4[sym] = (fast_posmed_z(d["short_liq_usd"].to_numpy(float), 36), fast_posmed_z(d["long_liq_usd"].to_numpy(float), 36))
        atr4[sym] = compute_atr14(hi, lo, cl)

    btc = data4["BTC"]
    all_days = np.arange(int(btc["ts"].min() // 86400), int(btc["ts"].max() // 86400) + 1)

    hdr = f"  {'Variant':42s} | {'n':>4} {'WR':>5} {'PF':>4} {'10bp':>6} {'20bp':>6} {'DD':>5} {'Sh':>5} {'NWt':>5} {'DSR':>5} {'Q+':>3} | {'ExQ3':>5} {'Ex3d':>5} | {'IS':>5} {'VA':>5} {'OO':>5} {'DC':>4}"
    sep = "  " + "-" * 138

    specs = [
        # Baseline comparison: TTL, rng cap, weak-break consume vs keep-watching, vol filter on/off
        ("E144>=0% z>1.25 TTL=3  rng<=5%  V1 cons=F", "E144", 0.0, 1.25, 3,  5.0, 3.5, "FIXED_2R", False, True, "newest"),
        ("E144>=0% z>1.25 TTL=3  rng<=5%  V1 cons=T", "E144", 0.0, 1.25, 3,  5.0, 3.5, "FIXED_2R", True,  True, "newest"),
        ("E144>=0% z>1.25 TTL=6  rng<=5%  V1 cons=F", "E144", 0.0, 1.25, 6,  5.0, 3.5, "FIXED_2R", False, True, "newest"),
        ("E144>=0% z>1.25 TTL=12 rng<=5%  V1 cons=F", "E144", 0.0, 1.25, 12, 5.0, 3.5, "FIXED_2R", False, True, "newest"),
        ("E144>=0% z>1.25 TTL=24 rng<=5%  V1 cons=F", "E144", 0.0, 1.25, 24, 5.0, 3.5, "FIXED_2R", False, True, "newest"),
        ("E144>=0% z>1.25 TTL=12 NO_RNG   V1 cons=F", "E144", 0.0, 1.25, 12, 99., 3.5, "FIXED_2R", False, True, "newest"),
        ("E144>=0% z>1.25 TTL=12 NO_RNG   V0 NOVOL ", "E144", 0.0, 1.25, 12, 99., 3.5, "FIXED_2R", False, False, "newest"),
        # User's 2%/3% dist gates + multi-watch!
        ("E144>=2% z>1.25 TTL=3  rng<=5%  V1 cons=F", "E144", 2.0, 1.25, 3,  5.0, 3.5, "FIXED_2R", False, True, "newest"),
        ("E144>=2% z>1.25 TTL=6  NO_RNG   V1 cons=F", "E144", 2.0, 1.25, 6,  99., 3.5, "FIXED_2R", False, True, "newest"),
        ("E144>=2% z>1.25 TTL=12 NO_RNG   V1 cons=F", "E144", 2.0, 1.25, 12, 99., 3.5, "FIXED_2R", False, True, "newest"),
        ("E144>=3% z>1.25 TTL=3  rng<=5%  V1 cons=F", "E144", 3.0, 1.25, 3,  5.0, 3.5, "FIXED_2R", False, True, "newest"),
        ("E144>=3% z>1.25 TTL=6  rng<=5%  V1 cons=F", "E144", 3.0, 1.25, 6,  5.0, 3.5, "FIXED_2R", False, True, "newest"),
        ("E144>=3% z>1.25 TTL=12 rng<=5%  V1 cons=F", "E144", 3.0, 1.25, 12, 5.0, 3.5, "FIXED_2R", False, True, "newest"),
        ("E144>=3% z>1.25 TTL=12 NO_RNG   V1 cons=F", "E144", 3.0, 1.25, 12, 99., 3.5, "FIXED_2R", False, True, "newest"),
        ("E144>=3% z>1.25 TTL=12 NO_RNG   V0 NOVOL ", "E144", 3.0, 1.25, 12, 99., 3.5, "FIXED_2R", False, False, "newest"),
        ("E144>=3% z>1.25 TTL=12 NO_RNG   V1 EXACT2", "E144", 3.0, 1.25, 12, 99., 0.0, "FIXED_2R", False, True, "newest"),
        ("E144>=3% z>1.25 TTL=12 NO_RNG   V1 CHAND8", "E144", 3.0, 1.25, 12, 99., 3.0, "CHAND_3.25_TP8", False, True, "newest"),
        ("E144>=3% z>1.75 TTL=12 NO_RNG   V1 cons=F", "E144", 3.0, 1.75, 12, 99., 3.5, "FIXED_2R", False, True, "newest"),
        # S275 (45.8d) comparison
        ("S275>=0% z>1.25 TTL=6  NO_RNG   V1 cons=F", "S275", 0.0, 1.25, 6,  99., 3.5, "FIXED_2R", False, True, "newest"),
        ("S275>=3% z>1.25 TTL=6  NO_RNG   V1 cons=F", "S275", 3.0, 1.25, 6,  99., 3.5, "FIXED_2R", False, True, "newest"),
        ("S275>=5% z>1.25 TTL=3  rng<=5%  V1 cons=F", "S275", 5.0, 1.25, 3,  5.0, 3.5, "FIXED_2R", False, True, "newest"),
        ("S275>=5% z>1.25 TTL=12 NO_RNG   V1 cons=F", "S275", 5.0, 1.25, 12, 99., 3.5, "FIXED_2R", False, True, "newest"),
        ("S275>=5% z>1.25 TTL=12 NO_RNG   V0 NOVOL ", "S275", 5.0, 1.25, 12, 99., 3.5, "FIXED_2R", False, False, "newest"),
        ("S275>=5% z>1.75 TTL=12 NO_RNG   V1 CHAND8", "S275", 5.0, 1.75, 12, 99., 3.0, "CHAND_3.25_TP8", False, True, "newest"),
        # Tie-breaker sensitivity (oldest vs highest_z vs newest on E144>=3% TTL=12 NO_RNG V1)
        ("E144>=3% z>1.25 TTL=12 NO_RNG   V1 OLDEST", "E144", 3.0, 1.25, 12, 99., 3.5, "FIXED_2R", False, True, "oldest"),
        ("E144>=3% z>1.25 TTL=12 NO_RNG   V1 MAX_Z ", "E144", 3.0, 1.25, 12, 99., 3.5, "FIXED_2R", False, True, "highest_z"),
    ]

    print("=== MULTI-WATCH 4H BREAKOUT MATRIX (ALL33, C8, max 1 open/asset, exact 8h funding) ===")
    print(hdr); print(sep)
    best_row = None
    for s in specs:
        lbl, ma_n, dt_, zt_, ttl_, mr_, slm_, em_, cw_, ev_, pp_ = s
        df_, p = run_multiwatch_variant(
            data4, ma4, z4, atr4, all_days,
            ma_name=ma_n, dist_thr=dt_, z_thr=zt_, ttl=ttl_, max_rng=mr_,
            sl_mult=slm_, exit_mode=em_, consume_weak_break=cw_, enforce_vol=ev_, pick_policy=pp_,
        )
        print(f"  {lbl:42s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['t10']:+6.1f} {p['t20']:+6.1f} {p['dd']:5.1f} {p['sh']:+5.2f} {p['t']:+5.2f} {p['dsr']:4.1f}% {p['qp']:>3} | {p['exq3']:+5.1f} {p['exbd']:+5.1f} | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+4.1f}")
        if ev_ and (best_row is None or p["sh"] > best_row[2]["sh"]):
            best_row = (s, df_, p)

    if best_row is not None:
        s, df_, p = best_row
        lbl, ma_n, dt_, zt_, ttl_, mr_, slm_, em_, cw_, ev_, pp_ = s
        lo95, hi95 = boot_ci(p["dser"])
        print(f"\n>> BEST MULTI-WATCH (V1 vol_cf>vol_sp): {lbl}")
        print(f"   n={p['n']} WR={p['wr']}% PF={p['pf']} 10bp={p['t10']:+.1f}R 20bp={p['t20']:+.1f}R DD={p['dd']:.1f}R Sh={p['sh']:+.2f} NWt={p['t']:+.2f} DSR={p['dsr']:.1f}% Boot95=[{lo95:+.1f},{hi95:+.1f}]")
        print(f"   Q={p['qmap']} ExQ3={p['exq3']:+.1f}R ExB3d={p['exbd']:+.1f}R Ex{p['exsym'][0]}={p['exsym'][1]:+.1f}R")
        for sd_ in ("long", "short"):
            ps = pack(df_[df_.side == sd_], all_days, "r10", "r4", "r20", "xt")
            print(f"     {sd_.upper():5s}: n={ps['n']:3d} WR={ps['wr']:4.1f}% PF={ps['pf']:4.2f} 10bp={ps['t10']:+6.1f}R 20bp={ps['t20']:+6.1f}R DD={ps['dd']:5.1f}R Sh={ps['sh']:+5.2f} Q+={ps['qp']}")
        # Same-regime random-entry placebo (500 draws matching exact sym/side/dist>=dt_)
        rng = np.random.default_rng(99)
        xp = run_c6_portfolio(df_.dropna(subset=["r10"]), "r10", "xt", max_open=8)
        elig: dict[tuple[str, str], np.ndarray] = {}
        for sym in ALL33:
            d = data4[sym]; ts_ = d["ts"].to_numpy(np.int64); atr_ = atr4[sym]; md_ = ma4[sym][ma_n]
            bm = (np.arange(len(ts_)) >= 90) & (np.arange(len(ts_)) < len(ts_) - 8) & (atr_ > 0)
            elig[(sym, "long")] = np.where(bm & (md_ >= dt_))[0]
            elig[(sym, "short")] = np.where(bm & (-md_ >= dt_))[0]
        keys = [(rw.sym, rw.side) for rw in xp.itertuples(index=False) if len(elig[(rw.sym, rw.side)]) > 0]
        real_mean = float(xp["r10"].mean())
        draws = np.empty(500, dtype=float)
        for b in range(500):
            acc = []
            for s_, sd_ in keys:
                cands = elig[(s_, sd_)]
                idx_ = int(cands[rng.integers(0, len(cands))])
                d = data4[s_]; ts_ = d["ts"].to_numpy(np.int64)
                op_, hi_, lo_, cl_ = [d[k].to_numpy(float) for k in ("open", "high", "low", "close")]
                fbp_ = d["fund_bp"].to_numpy(float); atr_ = atr4[s_]
                sgn_ = 1.0 if sd_ == "long" else -1.0
                ep_ = float(op_[idx_ + 1]); at_ = float(atr_[idx_])
                sl_ = ep_ - sgn_ * ((3.5 if slm_ == 0.0 else slm_) * at_)
                rr_, _ = sim_trail(op_, hi_, lo_, cl_, ts_, fbp_, idx_ + 1, sd_, sl_, at_, em_, rt_bp=10.0)
                if np.isfinite(rr_): acc.append(rr_)
            draws[b] = float(np.mean(acc))
        pval = float((draws >= real_mean).mean())
        print(f"   PLACEBO (500x{len(keys)} exact sym/side/{ma_n}>={dt_:.0f}%): rand_mean={draws.mean():+.3f}R p95={np.percentile(draws,95):+.3f}R max={draws.max():+.3f}R vs REAL={real_mean:+.3f}R (p={pval:.4f})")


if __name__ == "__main__":
    main()

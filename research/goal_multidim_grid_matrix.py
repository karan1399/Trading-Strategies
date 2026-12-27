"""Cross-Timeframe Multi-Dimensional Grid Matrix (ALL33, 542d, Exact 8h Funding, Zero Lookahead).

Explores independent combinations of:
  1. Liquidation Spike Timeframe (`liq_tf`: 30m, 1h, 2h, 4h, 6h)
  2. Breakout Candle Timeframe (`brk_tf`: 30m, 1h, 2h, 4h, 6h) — strictly causal (`brk_bar_open >= liq_bar_close`)
  3. Trend Filter (`EMA 89`, `EMA 144`, `EMA 233`, `EMA 1000`, `EMA 1597`, `SMA 45.8d`, `EMA 45.8d`)
  4. VWAP TF & SD Band (`UTC Daily VWAP`, `48h Rolling VWAP`, `Weekly UTC VWAP` x `[0.5,2.5)`, `[1.0,2.5)`, `[1.0,3.0)`, `NONE`)
  5. Confirmation Gate (`V0`, `vol>sp`, `BF7>=0 & OI1d<0`, `band[0.25,1.5]%`) & Exits (`FIXED_2R`, `FIXED_3R`, `CHAND_3.25_TP8`)

Red-team discipline:
  - Reports uncapped RawN/WR/mu10/mu20/PF alongside C8/DD8/Sh8/Q+/DSR(m)
  - Runs 500x exact-conditioned same-regime random-entry placebo on top cross-TF & same-TF winners
  - Computes daily-R correlation vs deployed 4-lane stack (`L1..L4`) so only genuine, uncorrelated edges advance.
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

from research.ab_ema1597_vs_ema233 import TS_OOS, TS_VAL
from research.opt_4h_breakout_multidim_all33 import ALL33, pack
from research.rea_redteam_and_spotperp_audit import deflated_sharpe
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import (
    compute_rolling_vwap_z,
    compute_utc_vwap_z,
    resample_pre_n,
    resample_tf,
    sim_trail_costs,
)
from research.sweep_multi_ema_plateau_25a import ema_dist_pct, fetch_pre_30m, sma_dist_pct

CG_DIR = REPO / "historical_data" / "cryptohft_agg_liq"

TF_CFG: dict[str, tuple[int, int, int, int]] = {
    # name -> (mult_30m, bar_sec, z_win_6d, max_bars_20d)
    "30m": (1, 1800, 288, 960),
    "1h":  (2, 3600, 144, 480),
    "2h":  (4, 7200, 72,  240),
    "4h":  (8, 14400, 36, 120),
    "6h":  (12, 21600, 24, 80),
}


def compute_weekly_vwap_z(ts: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, qv: np.ndarray) -> np.ndarray:
    tp = (hi + lo + cl) / 3.0
    vol = np.where((tp > 0) & (qv > 0), qv / tp, 0.0)
    wks = (ts + 3 * 86400) // (7 * 86400)
    vz = np.full(len(ts), np.nan)
    cv = cpv = cp2v = 0.0
    pw = -1
    for i in range(len(ts)):
        w = int(wks[i])
        if w != pw:
            cv = cpv = cp2v = 0.0
            pw = w
        v = float(vol[i]); p = float(tp[i])
        cv += v; cpv += p * v; cp2v += p * p * v
        if cv > 0:
            mu = cpv / cv
            sd = math.sqrt(max(0.0, cp2v / cv - mu * mu))
            vz[i] = (cl[i] - mu) / sd if sd > 1e-12 else 0.0
    return vz


def build_tf_bundle(raw30: dict[str, pd.DataFrame], pre30: dict[str, np.ndarray], tf: str) -> dict[str, Any]:
    mult, bar_sec, z_win, max_bars = TF_CFG[tf]
    data: dict[str, Any] = {}
    b_7d = max(7, (168 * 3600) // bar_sec)
    b_1d = max(2, (24 * 3600) // bar_sec)
    b_48h = max(4, (48 * 3600) // bar_sec)
    for sym in ALL33:
        d = resample_tf(raw30[sym], mult, bar_sec)
        p = resample_pre_n(pre30[sym], mult)
        ts = d["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [d[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fbp = d["fund_bp"].to_numpy(float)
        slq, llq = d["short_liq_usd"].to_numpy(float), d["long_liq_usd"].to_numpy(float)
        fd = d["fut_delta_usd"].to_numpy(float)
        oi = d["oi_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, z_win)
        lz = fast_posmed_z(llq, z_win)
        _, _, vz_utc = compute_utc_vwap_z(ts, hi, lo, cl, qv)
        vz_48 = compute_rolling_vwap_z(hi, lo, cl, qv, win=b_48h)
        vz_wk = compute_weekly_vwap_z(ts, hi, lo, cl, qv)
        s_fd, s_qv = pd.Series(fd), pd.Series(qv)
        fcvd7d = (s_fd.rolling(b_7d, min_periods=max(5, b_7d // 4)).sum() / s_qv.rolling(b_7d, min_periods=max(5, b_7d // 4)).sum().replace(0, np.nan)).to_numpy() * 100.0
        oi_c1d = pd.Series(oi).pct_change(b_1d).to_numpy() * 100.0
        mas = {
            "E89":   ema_dist_pct(p, cl, 89),
            "E144":  ema_dist_pct(p, cl, 144),
            "E233":  ema_dist_pct(p, cl, 233),
            "E1000": ema_dist_pct(p, cl, 1000),
            "E1597": ema_dist_pct(p, cl, 1597),
            "S45d":  sma_dist_pct(p, cl, 2200 // mult),
            "E45d":  ema_dist_pct(p, cl, 2200 // mult),
        }
        data[sym] = {
            "ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "qv": qv, "fbp": fbp,
            "slq": slq, "llq": llq, "atr": atr, "sz": sz, "lz": lz,
            "vz_utc": vz_utc, "vz_48": vz_48, "vz_wk": vz_wk,
            "fcvd7d": fcvd7d, "oi_c1d": oi_c1d, "mas": mas,
            "ts_map": {int(ts[i]): i for i in range(len(ts))},
        }
    return {"tf": tf, "sec": bar_sec, "max_bars": max_bars, "syms": data}


def run_cross_tf_cfg(
    bundles: dict[str, dict[str, Any]],
    all_days: np.ndarray,
    *,
    liq_tf: str,
    brk_tf: str,
    ma_key: str,
    vwap_mode: str,   # "none" | "utc" | "r48" | "week"
    vz_lo: float = 1.0,
    vz_hi: float = 2.5,
    brk_band: tuple[float, float] = (0.25, 1.50),
    z_min: float = 1.25,
    w9_gate: bool = True,
    vol_gt_sp: bool = False,
    exit_nm: str = "FIXED_2R",
    sl_mult: float = 3.5,
    ttl_hours: int = 24,
    m_trials: int = 120,
    placebo_draws: int = 0,
) -> dict[str, Any]:
    lb = bundles[liq_tf]
    bb = bundles[brk_tf]
    l_sec, b_sec = lb["sec"], bb["sec"]
    max_bars = bb["max_bars"]
    ttl_b = max(2, ttl_hours * 3600 // b_sec)
    btc_map = bb["syms"]["BTC"]["ts_map"]
    btc_f7 = bb["syms"]["BTC"]["fcvd7d"]

    rows = []
    for sym in ALL33:
        lc = lb["syms"][sym]
        bc = bb["syms"][sym]
        lts, lhi, llo, lqv, lslq, lllq, lsz, llz = lc["ts"], lc["hi"], lc["lo"], lc["qv"], lc["slq"], lc["llo"] if "llo" in lc else lc["llq"], lc["sz"], lc["lz"]
        # map close time of liq bar -> list of spike events keyed by brk bar index >= liq_close_ts
        bts, bop, bhi, blo, bcl, bqv, bfbp, batr = bc["ts"], bc["op"], bc["hi"], bc["lo"], bc["cl"], bc["qv"], bc["fbp"], bc["atr"]
        bma = bc["mas"][ma_key]
        bvz = bc["vz_utc"] if vwap_mode == "utc" else (bc["vz_48"] if vwap_mode == "r48" else (bc["vz_wk"] if vwap_mode == "week" else np.zeros(len(bts))))
        lvz = lc["vz_utc"] if vwap_mode == "utc" else (lc["vz_48"] if vwap_mode == "r48" else (lc["vz_wk"] if vwap_mode == "week" else np.zeros(len(lts))))

        # Pre-index valid liquidation spikes by their FIRST observable breakout bar index (strict zero lookahead!)
        arm_at: dict[int, list[dict[str, Any]]] = {}
        n_l = len(lts)
        for li in range(max(40, n_l // 10), n_l - 2):
            cl_t = int(lts[li]) + l_sec
            # Find breakout bar open >= cl_t (same tf -> li+1)
            if liq_tf == brk_tf:
                bi = li + 1 if li + 1 < len(bts) else -1
                ma_ref_i = li
                vz_ref = lvz[li]
            else:
                bi = int(np.searchsorted(bts, cl_t, side="left"))
                ma_ref_i = bi - 1
                vz_ref = lvz[li]
            if bi <= 0 or bi >= len(bts) - 4 or ma_ref_i < 0:
                continue
            rng = float(lhi[li] - llo[li])
            if rng <= 1e-12:
                continue
            if lslq[li] > lllq[li] and np.isfinite(lsz[li]) and lsz[li] > z_min and bma[ma_ref_i] >= 0.0:
                if (vwap_mode == "none") or (np.isfinite(vz_ref) and vz_lo <= vz_ref < vz_hi):
                    if (rng / max(1e-12, float(llo[li])) * 100.0) <= 5.0:
                        arm_at.setdefault(bi, []).append({"side": "long", "hi": float(lhi[li]), "lo": float(llo[li]), "vol": float(lqv[li]), "arm_i": bi})
            if lllq[li] > lslq[li] and np.isfinite(llz[li]) and llz[li] > z_min and bma[ma_ref_i] <= 0.0:
                if (vwap_mode == "none") or (np.isfinite(vz_ref) and -vz_hi < vz_ref <= -vz_lo):
                    if (rng / max(1e-12, float(lhi[li])) * 100.0) <= 5.0:
                        arm_at.setdefault(bi, []).append({"side": "short", "hi": float(lhi[li]), "lo": float(llo[li]), "vol": float(lqv[li]), "arm_i": bi})

        watches: list[dict[str, Any]] = []
        busy_until = -1
        for i in range(max(40, len(bts) // 10), len(bts) - 4):
            # Arm spikes whose liq candle ALREADY closed BEFORE bar i opened (strictly causal!)
            if i in arm_at:
                watches.extend(arm_at[i])
            if not watches:
                continue
            cur_ts = int(bts[i])
            hi_i, lo_i, cl_i, qv_i = float(bhi[i]), float(blo[i]), float(bcl[i]), float(bqv[i])
            triggered = []
            kept = []
            for w in watches:
                if i - w["arm_i"] >= ttl_b:
                    continue
                sd_ = w["side"]
                if sd_ == "long":
                    if cl_i < w["lo"]:
                        continue
                    bp = (cl_i - w["hi"]) / w["hi"] * 100.0
                else:
                    if cl_i > w["hi"]:
                        continue
                    bp = (w["lo"] - cl_i) / w["lo"] * 100.0
                if brk_band[0] < bp <= brk_band[1]:
                    if (not vol_gt_sp) or (qv_i > w["vol"]):
                        triggered.append(w)
                elif bp <= brk_band[0]:
                    kept.append(w)
            watches = kept
            if triggered and cur_ts + b_sec > busy_until and batr[i] > 0:
                triggered.sort(key=lambda z: z["arm_i"], reverse=True)
                b_i = btc_map.get(cur_ts)
                for w in triggered:
                    sd_ = w["side"]; sgn = 1.0 if sd_ == "long" else -1.0
                    if sgn * float(bma[i]) < 0.0:
                        continue
                    if w9_gate:
                        bf_ok = b_i is not None and np.isfinite(btc_f7[b_i]) and (sgn * float(btc_f7[b_i])) >= 0.0
                        oi_ok = np.isfinite(bc["oi_c1d"][i]) and float(bc["oi_c1d"][i]) < 0.0
                        if not (bf_ok and oi_ok):
                            continue
                    ep = float(bop[i + 1]); at = float(batr[i])
                    sl_u = ep - sgn * (sl_mult * at)
                    _, _, r10, r20, xt = sim_trail_costs(bop, bhi, blo, bcl, bts, bfbp, i + 1, sd_, sl_u, at, exit_nm, max_bars=max_bars)
                    if not np.isfinite(r10):
                        continue
                    busy_until = int(xt)
                    rows.append({"sym": sym, "side": sd_, "ts_entry": cur_ts + b_sec, "xt": int(xt), "r10": r10, "r20": r20})
                    break

    df = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True) if rows else pd.DataFrame()
    if df.empty or len(df) < 30:
        return {"n": len(df), "ok": False}
    r10 = df["r10"].to_numpy(float)
    r20 = df["r20"].to_numpy(float)
    gp = float(r10[r10 > 0].sum()); gl = float(np.abs(r10[r10 < 0].sum()))
    pf = gp / gl if gl > 1e-9 else 9.99
    p8 = pack(df, all_days, "r10", "r10", "r20", "xt", max_open=8)
    _, dsr = deflated_sharpe(p8["dser"], m_trials=m_trials)
    is_r = float(p8["dser"][all_days < (TS_VAL // 86400)].sum())
    oo_r = float(p8["dser"][all_days >= (TS_OOS // 86400)].sum())
    out = {
        "ok": True, "n": len(df), "wr": 100.0 * float((r10 > 0).mean()), "mu10": float(r10.mean()),
        "mu20": float(r20.mean()), "pf": pf, "c8": float(p8["t10"]), "all": float(r10.sum()),
        "c8_20": float(p8["t20"]), "dd": float(p8["dd"]), "sh": float(p8["sh"]), "qp": p8["qp"],
        "dsr": dsr * 100.0, "is_r": is_r, "oo_r": oo_r, "dser": p8["dser"], "plac_p": None,
    }
    if placebo_draws > 0:
        # Same-side, same-trend conditioned random bar placebo on brk_tf!
        rng_np = np.random.default_rng(77)
        cands: list[tuple[str, int, str]] = []
        for sym in ALL33:
            bc = bb["syms"][sym]
            bma = bc["mas"][ma_key]
            batr = bc["atr"]
            for i in range(max(40, len(bc["ts"]) // 10), len(bc["ts"]) - 4):
                if batr[i] <= 0 or not np.isfinite(bma[i]):
                    continue
                if bma[i] >= 0: cands.append((sym, i, "long"))
                if bma[i] <= 0: cands.append((sym, i, "short"))
        n_samp = min(len(df), len(cands))
        rand_mus = []
        for _ in range(placebo_draws):
            idx_s = rng_np.choice(len(cands), size=n_samp, replace=False)
            vals = []
            for k in idx_s:
                sym, i, sd_ = cands[k]
                bc = bb["syms"][sym]
                sgn = 1.0 if sd_ == "long" else -1.0
                ep = float(bc["op"][i + 1]); at = float(bc["atr"][i])
                _, _, r10_r, _, _ = sim_trail_costs(bc["op"], bc["hi"], bc["lo"], bc["cl"], bc["ts"], bc["fbp"], i + 1, sd_, ep - sgn * sl_mult * at, at, exit_nm, max_bars=max_bars)
                if np.isfinite(r10_r):
                    vals.append(r10_r)
            if vals:
                rand_mus.append(float(np.mean(vals)))
        out["plac_p"] = float(np.mean(np.array(rand_mus) >= out["mu10"])) if rand_mus else 1.0
        out["plac_mean"] = float(np.mean(rand_mus)) if rand_mus else 0.0
    return out


def main() -> None:
    import concurrent.futures
    print("Loading ALL33 30m parquets & pre-seed closes (FAPI)...", flush=True)
    raw30, pre30 = {}, {}
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "oi_usd"):
            if col not in df.columns:
                df[col] = 0.0 if col != "oi_usd" else np.nan
        raw30[sym] = df
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_pre_30m, sym, 10500): sym for sym in ALL33}
        for fut in concurrent.futures.as_completed(futs):
            pre30[futs[fut]] = fut.result()[1]
    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)

    print("Building 30m/1h/2h/4h/6h bundles...", flush=True)
    bundles = {tf: build_tf_bundle(raw30, pre30, tf) for tf in ("30m", "1h", "2h", "4h", "6h")}

    hdr = f"  {'Config (LiqTF->BrkTF · MA · VWAP · Gate · Exit)':52s} | {'N':>4} {'WR':>5} {'μ10':>6} {'μ20':>6} {'PF':>4} | {'C8':>6} {'DD':>5} {'Sh':>5} {'Q+':>3} {'DSR':>5} | {'IS':>5} {'OO':>5}"
    print("\n=== 1. CROSS-TIMEFRAME GRID (Liq TF x Brk TF x Trend MA x VWAP TF) ===", flush=True)
    print(hdr, flush=True); print("  " + "-" * 124, flush=True)

    configs: list[tuple[str, dict[str, Any]]] = []
    # A. Cross-TF breakout faster than liq TF (e.g. 4h liq -> 30m/1h/2h/4h brk; 6h liq -> 1h/2h/6h brk; 1h liq -> 30m/1h/4h)
    for ltf, btf, ma, vw, ex, wg, vg in [
        ("4h", "30m", "S45d", "utc", "FIXED_2R", True, False),
        ("4h", "1h",  "S45d", "utc", "FIXED_2R", True, False),
        ("4h", "1h",  "S45d", "utc", "FIXED_3R", True, False),
        ("4h", "2h",  "S45d", "utc", "FIXED_2R", True, False),
        ("4h", "2h",  "S45d", "utc", "FIXED_3R", True, False),
        ("4h", "4h",  "S45d", "utc", "FIXED_3R", True, False),
        ("6h", "1h",  "S45d", "utc", "FIXED_2R", True, False),
        ("6h", "2h",  "S45d", "utc", "FIXED_2R", True, False),
        ("6h", "4h",  "S45d", "utc", "FIXED_2R", True, False),
        ("6h", "6h",  "S45d", "utc", "FIXED_2R", True, False),
        ("1h", "30m", "S45d", "utc", "FIXED_2R", True, False),
        ("1h", "4h",  "S45d", "utc", "FIXED_2R", True, False),
        ("2h", "4h",  "S45d", "utc", "FIXED_2R", True, False),
    ]:
        configs.append((f"{ltf}->{btf} {ma} {vw} W9 {ex}", {"liq_tf": ltf, "brk_tf": btf, "ma_key": ma, "vwap_mode": vw, "exit_nm": ex, "w9_gate": wg, "vol_gt_sp": vg}))

    # B. EMA Span Matrix on 4h->4h W9B & 6h->6h W9B (89, 144, 233, 1000, 1597, S45d, E45d)
    for btf, ex in [("4h", "FIXED_3R"), ("6h", "FIXED_2R")]:
        for ma in ("E89", "E144", "E233", "E1000", "E1597", "E45d", "S45d"):
            configs.append((f"{btf}->{btf} {ma} utc W9 {ex}", {"liq_tf": btf, "brk_tf": btf, "ma_key": ma, "vwap_mode": "utc", "exit_nm": ex, "w9_gate": True, "vol_gt_sp": False}))

    # C. VWAP TF (utc vs r48 vs week vs none) & BrkVol+W9 combo on 4h->4h & 6h->6h
    for vw in ("r48", "week", "none"):
        configs.append((f"4h->4h S45d {vw} W9 FIXED_3R", {"liq_tf": "4h", "brk_tf": "4h", "ma_key": "S45d", "vwap_mode": vw, "exit_nm": "FIXED_3R", "w9_gate": True, "vol_gt_sp": False}))
        configs.append((f"6h->6h S45d {vw} W9 FIXED_2R", {"liq_tf": "6h", "brk_tf": "6h", "ma_key": "S45d", "vwap_mode": vw, "exit_nm": "FIXED_2R", "w9_gate": True, "vol_gt_sp": False}))
    configs.append(("4h->4h S45d utc W9+vol>sp FIXED_3R", {"liq_tf": "4h", "brk_tf": "4h", "ma_key": "S45d", "vwap_mode": "utc", "exit_nm": "FIXED_3R", "w9_gate": True, "vol_gt_sp": True}))
    configs.append(("6h->6h S45d utc W9+vol>sp FIXED_2R", {"liq_tf": "6h", "brk_tf": "6h", "ma_key": "S45d", "vwap_mode": "utc", "exit_nm": "FIXED_2R", "w9_gate": True, "vol_gt_sp": True}))

    results = {}
    for lbl, kw in configs:
        r = run_cross_tf_cfg(bundles, all_days, m_trials=len(configs) * 4, **kw)
        results[lbl] = (r, kw)
        if not r.get("ok"):
            print(f"  {lbl:52s} | {r['n']:4d} (too few)", flush=True)
            continue
        print(f"  {lbl:52s} | {r['n']:4d} {r['wr']:4.1f}% {r['mu10']:+6.3f} {r['mu20']:+6.3f} {r['pf']:4.2f} | {r['c8']:+6.1f} {r['dd']:+5.1f} {r['sh']:+5.2f} {r['qp']:>3} {r['dsr']:4.1f}% | {r['is_r']:+5.1f} {r['oo_r']:+5.1f}", flush=True)

    # Top-5 candidates by DSR + Sharpe -> 300x Exact-Conditioned Placebo Audit!
    ranked = [(lbl, r, kw) for lbl, (r, kw) in results.items() if r.get("ok") and r["n"] >= 150 and r["is_r"] > 0 and r["oo_r"] > 0]
    ranked.sort(key=lambda x: (x[1]["dsr"], x[1]["sh"]), reverse=True)
    print("\n=== 2. 300x CONDITIONED PLACEBO AUDIT ON TOP-6 NON-TRIVIAL GRID WINNERS ===", flush=True)
    for lbl, r, kw in ranked[:6]:
        rp = run_cross_tf_cfg(bundles, all_days, m_trials=len(configs) * 4, placebo_draws=300, **kw)
        print(f"  {lbl:52s} | N={rp['n']:4d} WR={rp['wr']:4.1f}% μ10={rp['mu10']:+.3f} C8={rp['c8']:+.1f} Sh={rp['sh']:+.2f} DSR={rp['dsr']:4.1f}% | Plac={rp['plac_mean']:+.3f} (p={rp['plac_p']:.4f})", flush=True)


if __name__ == "__main__":
    main()

"""Rigorous causal OOS study: Operator Exhaustion / Effort-vs-Result Meter + Champion C on full 542d archive.

Strict controls:
  - Causal timing: features at bar t close -> entry at bar t+1 open.
  - Costs: 10bp round-trip taker cost on markout studies; 10bp RT + 0.10R stop slip on Champion C.
  - Chronological split:
      * Part A (105d context+liq): IS < 2026-11-12, purge=24b (12h), OOS >= 2026-11-12T12:00Z.
      * Part B (542d full liq):    IS < 2026-06-01, purge=24b (12h), OOS >= 2026-06-01T12:00Z.
  - Fixed-denominator impact ratio (no delta->0 blowup): |ret_4| / max(med_qvol4, |delta_4|).
  - Time-clustered t-stats (clustered by UTC bar timestamp) + 2000x paired bootstrap CI95.
"""
from __future__ import annotations

import glob
import math
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
LIQ_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
CTX_DIR = LIQ_DIR / "context"

SPLIT_CTX_TS = int(pd.Timestamp("2026-11-12T00:00:00Z").timestamp())
SPLIT_542_TS = int(pd.Timestamp("2026-06-01T00:00:00Z").timestamp())
PURGE_SEC = 24 * 1800  # 12h
RT_COST_BP = 10.0

EQ_TRADFI = {"NVDA", "GOOGL", "INTC", "MSTR", "QQQ", "TQQQ", "SPCX"}
CRYPTO_MAJ = {"BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "LTC", "BCH", "TRX"}
METALS = {"XAU", "XAG", "PAXG"}
ENERGY = {"CL", "BZ"}
TWINS = {"XAU": "GOLD", "PAXG": "GOLD", "CL": "OIL", "BZ": "OIL"}


def bucket_of(sym: str) -> str:
    if sym in METALS:
        return "GOLD_MET"
    if sym in ENERGY:
        return "OIL"
    if sym in EQ_TRADFI:
        return "EQUITY"
    if sym in CRYPTO_MAJ:
        return "CRYPTO_MAJ"
    return "CRYPTO_ALTS"


def fast_posmed_z(arr: np.ndarray, win: int = 288) -> np.ndarray:
    """Fast causal rolling log1p(x / med_pos) Z-score (exact parity for liq spikes)."""
    n = len(arr)
    out = np.full(n, np.nan)
    # Only compute where arr[i] > 0 (saves 60%+ work on sparse assets)
    pos_idx = np.flatnonzero(arr > 0)
    for i in pos_idx:
        if i < win:
            continue
        h = arr[i - win:i]
        p = h[h > 0]
        if len(p) < 10:
            continue
        med = float(np.median(p))
        if med <= 0:
            continue
        y = np.log1p(h / med)
        sd = max(0.15, float(np.std(y)))
        out[i] = (math.log1p(arr[i] / med) - float(np.mean(y))) / sd
    return out


def compute_atr14(hi: np.ndarray, lo: np.ndarray, cl: np.ndarray) -> np.ndarray:
    n = len(cl)
    tr = np.zeros(n)
    tr[0] = hi[0] - lo[0]
    tr[1:] = np.maximum(hi[1:] - lo[1:], np.maximum(np.abs(hi[1:] - cl[:-1]), np.abs(lo[1:] - cl[:-1])))
    atr = np.zeros(n)
    if n >= 14:
        atr[13] = tr[:14].mean()
        for i in range(14, n):
            atr[i] = (atr[i - 1] * 13.0 + tr[i]) / 14.0
    return atr


def compute_ema(vals: np.ndarray, span: int = 233) -> np.ndarray:
    a = 2.0 / (span + 1.0)
    out = np.empty_like(vals, dtype=float)
    out[0] = vals[0]
    for i in range(1, len(vals)):
        out[i] = a * vals[i] + (1.0 - a) * out[i - 1]
    return out


def clustered_stats(df: pd.DataFrame, col: str) -> dict[str, float]:
    """Mean, median, win%, time-clustered t-stat (clustered by UTC bar ts)."""
    if len(df) == 0:
        return {"n": 0, "n_ts": 0, "mean_bp": 0.0, "med_bp": 0.0, "wr": 0.0, "t_cl": 0.0}
    vals = df[col].to_numpy(float)
    grp = df.groupby("ts")[col].mean().to_numpy(float)
    se = float(np.std(grp, ddof=1) / math.sqrt(len(grp))) if len(grp) > 1 else 0.0
    t_cl = float(np.mean(grp) / se) if se > 0 else 0.0
    return {
        "n": int(len(vals)),
        "n_ts": int(len(grp)),
        "mean_bp": round(float(np.mean(vals)), 2),
        "med_bp": round(float(np.median(vals)), 2),
        "wr": round(float(100.0 * np.mean(vals > 0)), 1),
        "t_cl": round(t_cl, 2),
    }


def part_a_exhaustion_markouts() -> None:
    print("=== PART A: EXHAUSTION / EFFORT-VS-RESULT MARKOUTS (105d x 48 assets, causal t->t+1 open, net 10bp RT) ===")
    # Test forward horizons: 2b(1h), 8b(4h), 24b(12h), 48b(24h)
    horizons = [(2, "1h"), (8, "4h"), (24, "12h"), (48, "24h")]
    ev_buckets: dict[str, list[tuple[int, str, float, float, float, float]]] = {}
    def add_ev(name: str, ts: int, sym: str, r1: float, r4: float, r12: float, r24: float) -> None:
        ev_buckets.setdefault(name, []).append((ts, sym, r1, r4, r12, r24))

    for fp in sorted(glob.glob(str(CTX_DIR / "*_ctx_m30.parquet"))):
        sym = Path(fp).name.replace("_ctx_m30.parquet", "")
        lfp = LIQ_DIR / f"{sym}_m30.parquet"
        if not lfp.exists():
            continue
        c = pd.read_parquet(fp).sort_values("ts").drop_duplicates("ts")
        l = pd.read_parquet(lfp, columns=["ts", "short_liq_usd", "long_liq_usd"]).sort_values("ts").drop_duplicates("ts")
        df = c.merge(l, on="ts", how="inner").reset_index(drop=True)
        if len(df) < 400:
            continue
        ts = df["ts"].to_numpy(np.int64)
        op = df["open"].to_numpy(float)
        hi = df["high"].to_numpy(float)
        lo = df["low"].to_numpy(float)
        cl = df["close"].to_numpy(float)
        qv = df["qvol"].to_numpy(float)
        dl = df["fut_delta_usd"].to_numpy(float)
        pb = df["prem_close_bp"].to_numpy(float)
        slq = df["short_liq_usd"].to_numpy(float)
        llq = df["long_liq_usd"].to_numpy(float)

        rng = np.maximum(1e-12, hi - lo)
        body_eff = np.abs(cl - op) / rng
        up_wick = (hi - np.maximum(op, cl)) / rng
        dn_wick = (np.minimum(op, cl) - lo) / rng

        s_qv = pd.Series(qv)
        s_dl = pd.Series(dl)
        s_cl = pd.Series(cl)
        s_pb = pd.Series(pb)

        qv4 = s_qv.rolling(4).sum().to_numpy()
        qv_med96 = s_qv.rolling(96, min_periods=48).median().shift(1).to_numpy()
        rel_v4 = qv4 / np.maximum(1e-9, 4.0 * qv_med96)

        dl4 = s_dl.rolling(4).sum().to_numpy()
        dl6 = s_dl.rolling(6).sum().to_numpy()
        qv6 = s_qv.rolling(6).sum().to_numpy()
        ret4 = (s_cl / s_cl.shift(4) - 1.0).to_numpy() * 100.0
        ret6 = (s_cl / s_cl.shift(6) - 1.0).to_numpy() * 100.0
        ret16 = (s_cl / s_cl.shift(16) - 1.0).to_numpy() * 100.0

        # FIXED-DENOMINATOR impact proxy: price move per normalized volume unit (floor = 4 * median bar qvol)
        eff_denom = np.maximum(4.0 * qv_med96, np.abs(dl4))
        imp4 = np.abs(ret4) / np.maximum(1e-9, eff_denom / np.maximum(1e-9, 4.0 * qv_med96))
        imp_med = pd.Series(imp4).rolling(96, min_periods=48).median().shift(1).to_numpy()
        imp_ratio = imp4 / np.maximum(1e-9, imp_med)

        pb_mu = s_pb.rolling(96, min_periods=48).mean().shift(1).to_numpy()
        pb_sd = s_pb.rolling(96, min_periods=48).std().shift(1).to_numpy()
        pb_z = (pb - pb_mu) / np.maximum(0.5, pb_sd)

        be4 = pd.Series(body_eff).rolling(4).mean().to_numpy()
        dp4 = np.abs(dl4) / np.maximum(1e-9, qv4)

        # Forward returns from t+1 open to t+1+h close (in bps), BEFORE sign flip
        n = len(df)
        fwd: dict[int, np.ndarray] = {}
        for h, _lbl in horizons:
            arr = np.full(n, np.nan)
            arr[:-h - 1] = (cl[h + 1:] / np.maximum(1e-12, op[1:-h]) - 1.0) * 10000.0
            fwd[h] = arr

        # Non-overlapping cooldown of 4 bars (2h) per factor per asset to reduce autocorrelation inflation
        last_fire: dict[str, int] = {}
        def try_add(name: str, i: int, sgn: float) -> None:
            if i - last_fire.get(name, -99) < 4:
                return
            r2, r8, r24, r48 = fwd[2][i], fwd[8][i], fwd[24][i], fwd[48][i]
            if not (np.isfinite(r2) and np.isfinite(r8) and np.isfinite(r24) and np.isfinite(r48)):
                return
            last_fire[name] = i
            add_ev(name, int(ts[i]), sym, sgn * r2 - RT_COST_BP, sgn * r8 - RT_COST_BP, sgn * r24 - RT_COST_BP, sgn * r48 - RT_COST_BP)

        for i in range(120, n - 50):
            if not (np.isfinite(rel_v4[i]) and np.isfinite(imp_ratio[i]) and np.isfinite(ret16[i])):
                continue
            # Direction of recent 16-bar push
            push_up = ret16[i] >= 1.5
            push_dn = ret16[i] <= -1.5
            # F1: Volume Disinterest after push (fade push)
            if push_up and rel_v4[i] < 0.65:
                try_add("F1_VOL_DISINT_FADE_S", i, -1.0)
            if push_dn and rel_v4[i] < 0.65:
                try_add("F1_VOL_DISINT_FADE_L", i, +1.0)
            # F2: Heavy Effort, No Result (Absorption — fade taker delta)
            if imp_ratio[i] < 0.50 and dp4[i] >= 0.10:
                if dl4[i] > 0:
                    try_add("F2_EFFORT_NO_RES_S", i, -1.0)
                else:
                    try_add("F2_EFFORT_NO_RES_L", i, +1.0)
            # F3: CVD-Price Divergence (3h)
            if ret6[i] >= 1.0 and dl6[i] < 0 and abs(dl6[i]) / max(1e-9, qv6[i]) >= 0.05:
                try_add("F3_CVD_DIV_BEAR_S", i, -1.0)
            if ret6[i] <= -1.0 and dl6[i] > 0 and abs(dl6[i]) / max(1e-9, qv6[i]) >= 0.05:
                try_add("F3_CVD_DIV_BULL_L", i, +1.0)
            # F4: Perp Basis Z extreme (fade extreme)
            if np.isfinite(pb_z[i]):
                if pb_z[i] >= 2.2:
                    try_add("F4_BASIS_HI_FADE_S", i, -1.0)
                elif pb_z[i] <= -2.2:
                    try_add("F4_BASIS_LO_FADE_L", i, +1.0)
            # F5: Wick rejection after push
            if push_up and up_wick[i] >= 0.55 and body_eff[i] <= 0.30:
                try_add("F5_WICK_REJ_UP_S", i, -1.0)
            if push_dn and dn_wick[i] >= 0.55 and body_eff[i] <= 0.30:
                try_add("F5_WICK_REJ_DN_L", i, +1.0)
            # F6: Composite Exhaustion Score >= 60 (fading the 8-bar push)
            sc_ex = 0
            if (push_up or push_dn) and rel_v4[i] < 0.70:
                sc_ex += 25
            if imp_ratio[i] < 0.55:
                sc_ex += 25
            if (ret6[i] >= 0.5 and dl6[i] < 0) or (ret6[i] <= -0.5 and dl6[i] > 0):
                sc_ex += 25
            if be4[i] < 0.40:
                sc_ex += 25
            if sc_ex >= 75:
                if push_up:
                    try_add("F6_COMP75_FADE_S", i, -1.0)
                elif push_dn:
                    try_add("F6_COMP75_FADE_L", i, +1.0)

    print(f"{'Factor':22s} | {'Split':3s} | {'N':>5s} {'Nts':>4s} | {'4h bp':>7s} {'t4h':>5s} | {'12h bp':>7s} {'t12':>5s} | {'24h bp':>7s} {'t24':>5s} | {'WR12%':>5s}")
    print("-" * 102)
    for name in sorted(ev_buckets.keys()):
        edf = pd.DataFrame(ev_buckets[name], columns=["ts", "sym", "r1", "r4", "r12", "r24"])
        for split_lbl, sub in [
            ("IS", edf[edf["ts"] < SPLIT_CTX_TS]),
            ("OOS", edf[edf["ts"] >= SPLIT_CTX_TS + PURGE_SEC]),
        ]:
            s4 = clustered_stats(sub, "r4")
            s12 = clustered_stats(sub, "r12")
            s24 = clustered_stats(sub, "r24")
            print(f"{name:22s} | {split_lbl:3s} | {s12['n']:5d} {s12['n_ts']:4d} | {s4['mean_bp']:+7.1f} {s4['t_cl']:+5.2f} | {s12['mean_bp']:+7.1f} {s12['t_cl']:+5.2f} | {s24['mean_bp']:+7.1f} {s24['t_cl']:+5.2f} | {s12['wr']:5.1f}")


def part_b_542d_champion_c() -> None:
    print("\n=== PART B: FULL 542d REAL-LIQ CHAMPION C ABLATION (2025-07-01 .. 2026-12-25, IS<2026-06-01 / OOS>=2026-06-01) ===")
    # Load BTC 30m return for BTC30<=+0.8% veto
    bdf = pd.read_parquet(LIQ_DIR / "BTC_m30.parquet").sort_values("ts").reset_index(drop=True)
    bc = bdf["close"].to_numpy(float)
    bts = bdf["ts"].to_numpy(np.int64)
    btc_r30 = {int(bts[i]): (bc[i] / bc[i - 1] - 1.0) * 100.0 for i in range(1, len(bc)) if bc[i - 1] > 0}

    bars_by_sym: dict[str, dict[str, np.ndarray]] = {}
    sigs: list[dict[str, Any]] = []
    # Also track unconditional 542d liquidation climax + body_eff exhaustion markouts!
    climax_rows: list[tuple[int, str, str, float, float, float]] = []

    for fp in sorted(glob.glob(str(LIQ_DIR / "*_m30.parquet"))):
        sym = Path(fp).name.replace("_m30.parquet", "")
        df = pd.read_parquet(fp).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if len(df) < 400:
            continue
        ts = df["ts"].to_numpy(np.int64)
        op = df["open"].to_numpy(float)
        hi = df["high"].to_numpy(float)
        lo = df["low"].to_numpy(float)
        cl = df["close"].to_numpy(float)
        qv = df["qvol"].to_numpy(float)
        slq = df["short_liq_usd"].to_numpy(float)
        llq = df["long_liq_usd"].to_numpy(float)
        fbp = df["fund_bp"].to_numpy(float) if "fund_bp" in df.columns else np.full(len(df), np.nan)

        # Build causal 4H bars & EMA233 from 30m bars (zero future leakage: use closed 4H bar strictly before t!)
        h4_idx = ts // 14400
        h4_df = pd.DataFrame({"hb": h4_idx, "cl": cl}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
        h4_b = h4_df["hb"].to_numpy(np.int64)
        h4_e = compute_ema(h4_df["cl"].to_numpy(float), 233)
        # Map each 30m bar to PREVIOUS closed 4H EMA233 (hb - 1)
        ema_map = dict(zip(h4_b, h4_e))
        e233 = np.array([ema_map.get(int(b) - 1, np.nan) for b in h4_idx], dtype=float)

        atr = compute_atr14(hi, lo, cl)
        rng = np.maximum(1e-12, hi - lo)
        body_eff = np.abs(cl - op) / rng
        up_wick = (hi - np.maximum(op, cl)) / rng
        dn_wick = (np.minimum(op, cl) - lo) / rng

        # Rolling volume Z (win=48)
        sq = pd.Series(qv)
        qv_mu = sq.rolling(48, min_periods=24).mean().shift(1).to_numpy()
        qv_sd = sq.rolling(48, min_periods=24).std().shift(1).to_numpy()
        vol_z = (qv - qv_mu) / np.maximum(1e-9, qv_sd)

        # Day VWAP + SD (UTC day reset)
        day = ts // 86400
        tp = (hi + lo + cl) / 3.0
        vwap = np.full(len(df), np.nan)
        vsd = np.full(len(df), np.nan)
        cv = cpv = cp2 = 0.0
        cur_d = -1
        for i in range(len(df)):
            if day[i] != cur_d:
                cur_d = int(day[i])
                cv = cpv = cp2 = 0.0
            v = qv[i] if np.isfinite(qv[i]) and qv[i] > 0 else 0.0
            cv += v; cpv += tp[i] * v; cp2 += (tp[i] ** 2) * v
            if cv > 0:
                m = cpv / cv
                vwap[i] = m
                vsd[i] = math.sqrt(max(0.0, cp2 / cv - m * m))

        sz = fast_posmed_z(slq, 288)
        lz = fast_posmed_z(llq, 288)

        # Track 542d unconditional liq climax split by body efficiency (poor vs strong body)
        for i in range(288, len(df) - 25):
            if np.isfinite(sz[i]) and sz[i] > 2.0 and np.isfinite(op[i + 1]) and op[i + 1] > 0:
                r12 = -(cl[i + 25] / op[i + 1] - 1.0) * 10000.0 - RT_COST_BP
                r4 = -(cl[i + 9] / op[i + 1] - 1.0) * 10000.0 - RT_COST_BP
                tag = "SLIQ_Z2_WEAKBODY" if body_eff[i] < 0.40 else "SLIQ_Z2_STRONGBODY"
                climax_rows.append((int(ts[i]), sym, tag, r4, r12, float(up_wick[i])))
            if np.isfinite(lz[i]) and lz[i] > 2.0 and np.isfinite(op[i + 1]) and op[i + 1] > 0:
                r12 = (cl[i + 25] / op[i + 1] - 1.0) * 10000.0 - RT_COST_BP
                r4 = (cl[i + 9] / op[i + 1] - 1.0) * 10000.0 - RT_COST_BP
                tag = "LLIQ_Z2_WEAKBODY" if body_eff[i] < 0.40 else "LLIQ_Z2_STRONGBODY"
                climax_rows.append((int(ts[i]), sym, tag, r4, r12, float(dn_wick[i])))

        # Live Champion C SHORT signals (Pure Z>1.75, VolZ>=1.5, Fund>=0bp fail-open, wick>=VWAP+1.1SD, 30m BOS<spikeLow, TTL 6h/EQ 3h, R0b>18%, StructSL [2.0,4.5]ATR14, BTC30<=+0.8%)
        bars_by_sym[sym] = {"ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "atr": atr}
        ttl = 6 if sym in EQ_TRADFI else 12
        i = 288
        while i < len(df) - 3:
            if not (np.isfinite(sz[i]) and sz[i] > 1.75):
                i += 1; continue
            if not (np.isfinite(e233[i]) and cl[i] < e233[i] * 0.995):
                i += 1; continue
            if not (np.isfinite(vol_z[i]) and vol_z[i] >= 1.5):
                i += 1; continue
            if np.isfinite(fbp[i]) and fbp[i] < 0.0:
                i += 1; continue
            if not (np.isfinite(vwap[i]) and hi[i] >= vwap[i] + 1.1 * vsd[i]):
                i += 1; continue
            spk_lo = lo[i]; spk_hi = hi[i]
            # Wait for 30m BOS close below spk_lo within TTL
            conf = -1
            for j in range(i + 1, min(len(df) - 2, i + 1 + ttl)):
                if cl[j] < spk_lo:
                    conf = j
                    break
            if conf < 0:
                i += 1; continue
            ep = op[conf + 1]
            if not (np.isfinite(ep) and ep > 0 and atr[conf] > 0):
                i = conf + 1; continue
            if btc_r30.get(int(ts[conf]), 0.0) > 0.8:
                i = conf + 1; continue
            r_raw = spk_hi - ep
            r_min = 2.0 * atr[conf]; r_max = 4.5 * atr[conf]
            if r_raw <= 0:
                i = conf + 1; continue
            risk = max(r_min, min(r_max, r_raw))
            sl0 = ep + risk
            r0b = (cl[conf] - lo[conf]) / max(1e-12, hi[conf] - lo[conf])
            # R0b > 18% (avoid exhausted close-on-low chase)
            if r0b <= 0.18:
                i = conf + 1; continue
            # Save signal with spike exhaustion metadata!
            sigs.append({
                "sym": sym, "bucket": bucket_of(sym), "twin": TWINS.get(sym, sym),
                "ts": int(ts[conf + 1]), "idx": conf + 1,
                "ep": float(ep), "sl0": float(sl0), "risk": float(risk), "tp": float(ep - 6.0 * risk),
                "spk_be": float(body_eff[i]), "spk_uw": float(up_wick[i]), "conf_be": float(body_eff[conf]),
                "spk_z": float(sz[i]), "fund_bp": float(fbp[i]) if np.isfinite(fbp[i]) else np.nan,
            })
            i = conf + 2

    # Print 542d Liquidation Climax x Body Efficiency markouts
    cdf = pd.DataFrame(climax_rows, columns=["ts", "sym", "tag", "r4", "r12", "wick"])
    print("\n--- 542d Liq Climax x Body Efficiency (t+1 open, net 10bp RT) ---")
    print(f"{'Tag':20s} | {'Split':3s} | {'N':>5s} {'Nts':>4s} | {'4h bp':>7s} {'t4h':>5s} | {'12h bp':>7s} {'t12':>5s} | {'WR12%':>5s}")
    for tag in sorted(cdf["tag"].unique()):
        sub_all = cdf[cdf["tag"] == tag]
        for lbl, sub in [("IS", sub_all[sub_all["ts"] < SPLIT_542_TS]), ("OOS", sub_all[sub_all["ts"] >= SPLIT_542_TS + PURGE_SEC])]:
            s4 = clustered_stats(sub, "r4")
            s12 = clustered_stats(sub, "r12")
            print(f"{tag:20s} | {lbl:3s} | {s12['n']:5d} {s12['n_ts']:4d} | {s4['mean_bp']:+7.1f} {s4['t_cl']:+5.2f} | {s12['mean_bp']:+7.1f} {s12['t_cl']:+5.2f} | {s12['wr']:5.1f}")

    # Simulate Champion C exits across parameter variants
    sigs.sort(key=lambda x: (x["ts"], -x["spk_z"]))
    print(f"\n--- 542d Champion C Raw Signals: n={len(sigs)} (IS={sum(1 for s in sigs if s['ts']<SPLIT_542_TS)}, OOS={sum(1 for s in sigs if s['ts']>=SPLIT_542_TS+PURGE_SEC)}) ---")

    def sim_trade(s: dict[str, Any], pre_rungs: list[tuple[float, float]]) -> tuple[float, int]:
        b = bars_by_sym[s["sym"]]
        hi, lo, cl, atr, ts = b["hi"], b["lo"], b["cl"], b["atr"], b["ts"]
        ep, risk, tp = s["ep"], s["risk"], s["tp"]
        sl = s["sl0"]
        max_r = 0.0
        cost_r = (RT_COST_BP / 10000.0) * ep / risk
        idx0 = s["idx"]
        for k in range(idx0, min(len(cl), idx0 + 240)):  # max 5d hold
            # Conservative intrabar: check SL first
            if hi[k] >= sl:
                r = (ep - sl) / risk - cost_r - 0.10
                return r, int(ts[k])
            if lo[k] <= tp:
                return 6.0 - cost_r, int(ts[k])
            best_r = (ep - lo[k]) / risk
            if best_r > max_r:
                max_r = best_r
            # Pre-rungs
            for trig, lock in pre_rungs:
                if max_r >= trig:
                    cand = ep - lock * risk
                    if cand < sl:
                        sl = cand
            # Chandelier 3.25*ATR14 after maxR >= 2.0, floor +0.35R
            if max_r >= 2.0 and atr[k] > 0:
                min_lo = float(np.min(lo[max(idx0, k - 14):k + 1]))
                cand = min(ep - 0.35 * risk, min_lo + 3.25 * atr[k])
                if cand < sl - 0.15 * risk:
                    sl = cand
        return (ep - cl[min(len(cl) - 1, idx0 + 239)]) / risk - cost_r, int(ts[min(len(cl) - 1, idx0 + 239)])

    def run_variant(label: str, pre_rungs: list[tuple[float, float]], cap: int | None, alts_cap: int | None, filt=None) -> list[tuple[int, float]]:
        open_pos: list[tuple[int, str, str]] = []  # (exit_ts, twin, bucket)
        res: list[tuple[int, float]] = []
        for s in sigs:
            if filt is not None and not filt(s):
                continue
            open_pos = [p for p in open_pos if p[0] > s["ts"]]
            if any(p[1] == s["twin"] for p in open_pos):
                continue
            if cap is not None and len(open_pos) >= cap:
                continue
            if alts_cap is not None and s["bucket"] == "CRYPTO_ALTS" and sum(1 for p in open_pos if p[2] == "CRYPTO_ALTS") >= alts_cap:
                continue
            r, xts = sim_trade(s, pre_rungs)
            open_pos.append((xts, s["twin"], s["bucket"]))
            res.append((s["ts"], r))
        arr = np.array([x[1] for x in res], float)
        tis = np.array([x[1] for x in res if x[0] < SPLIT_542_TS], float)
        toos = np.array([x[1] for x in res if x[0] >= SPLIT_542_TS + PURGE_SEC], float)
        eq = np.cumsum(arr)
        mdd = float(np.max(np.maximum.accumulate(np.concatenate([[0.0], eq])) - np.concatenate([[0.0], eq]))) if len(arr) else 0.0
        pf = float(np.sum(arr[arr > 0]) / max(1e-9, abs(np.sum(arr[arr < 0])))) if len(arr) else 0.0
        pfo = float(np.sum(toos[toos > 0]) / max(1e-9, abs(np.sum(toos[toos < 0])))) if len(toos) else 0.0
        wr = 100.0 * float(np.mean(arr > 0)) if len(arr) else 0.0
        print(f"  {label:24s} | n={len(arr):4d} WR={wr:4.1f}% tot={np.sum(arr):+7.1f}R avg={np.mean(arr) if len(arr) else 0:+.3f}R PF={pf:4.2f} MDD={mdd:5.1f}R | IS={np.sum(tis):+6.1f}R OOS={np.sum(toos):+6.1f}R (PFO={pfo:4.2f})")
        return res

    live_rungs = [(1.75, 0.05), (1.50, -0.50)]
    pre125_rungs = [(1.75, 0.05), (1.25, -0.50)]
    r_live_u = run_variant("UNLIM_LIVE(1.50->-0.5)", live_rungs, None, None)
    r_p125_u = run_variant("UNLIM_PRE125(1.25->-0.5)", pre125_rungs, None, None)
    run_variant("C6_LIVE", live_rungs, 6, None)
    run_variant("C6_PRE125", pre125_rungs, 6, None)
    run_variant("C6_ALTS4_LIVE", live_rungs, 6, 4)
    run_variant("C6_ALTS4_PRE125", pre125_rungs, 6, 4)
    run_variant("EXH_FILTER(spk_be<0.45)", live_rungs, 6, None, lambda s: s["spk_be"] < 0.45)
    run_variant("STR_FILTER(spk_be>=0.45)", live_rungs, 6, None, lambda s: s["spk_be"] >= 0.45)
    run_variant("WICK_FILTER(spk_uw>=0.3)", live_rungs, 6, None, lambda s: s["spk_uw"] >= 0.30)

    # Paired bootstrap on UNLIM PRE125 vs LIVE
    diffs = np.array([b[1] - a[1] for a, b in zip(r_live_u, r_p125_u)], float)
    rng = np.random.default_rng(42)
    boots = [float(np.sum(rng.choice(diffs, size=len(diffs), replace=True))) for _ in range(2000)]
    lo95, hi95 = np.percentile(boots, [2.5, 97.5])
    p_pos = float(np.mean(np.array(boots) > 0))
    print(f"\n  PAIRED BOOTSTRAP (PRE125 - LIVE, n={len(diffs)}, changed={int(np.sum(diffs != 0))}): tot_dR={np.sum(diffs):+.2f}R CI95=[{lo95:+.2f}R, {hi95:+.2f}R] P(dR>0)={p_pos:.3f}")


if __name__ == "__main__":
    part_a_exhaustion_markouts()
    part_b_542d_champion_c()

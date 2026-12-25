"""Stage 2: Full 542-Day Real-Data Enriched Backtest & Zero-Head-Start Reversal Root-Cause Audit.

Reads the newly enriched `historical_data/cryptohft_agg_liq/{SYM}_m30.parquet` files
(69 cols on 22 BF5-overlap assets, 49 cols on extra Binance Spot+Fut crypto assets, 2025-07-01..2026-12-25):
  1. PART 1 — FULL 542D ZERO-HEAD-START ROOT-CAUSE FACTOR RANKING (Y_sym from next open[i+1] +-1.5 ATR, 8h):
       Tests 28 physical microstructure factors across ALL Spot+Fut crypto assets (~30 assets x 542d)
       with Cohen's d, Mann-Whitney p, BH-FDR q, AUC, and IS / VAL / FINAL_OOS sign consistency!
  2. PART 2 — FULL 542D LONG-HORIZON BACKTEST OF `SPOTPERP + PREM<0 + WICK35` (and Ablations + Macro Gate):
       Runs EXACT 5m SL-first execution on the 19 BF5-overlap Spot+Fut assets (2025-07-01..2026-12-04)
       + separate 30m SL-first forward extension (2026-12-05..2026-12-25) AND full 30-asset 30m SL-first check!
       Includes IS / VAL / FINAL_OOS / DEC05-25 / FULL_542D, 18-month P&L table, per-asset table, C6, 20bp+0.15R, CI95, exTopD, DSR.
  3. PART 3 — NEW LONG-HORIZON BIDIRECTIONAL REVERSAL CANDIDATE TESTING (Top Root-Cause Factors -> Trade Rules).
"""
from __future__ import annotations

import glob
import math
import sys
import time
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import mannwhitneyu
from sklearn.metrics import roc_auc_score

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.rea_redteam_and_spotperp_audit import day_bootstrap_ci, deflated_sharpe, report_redteam_block, run_c6_portfolio
from research.rea_reversal_70wr_lab import build_btc_regime, compute_atr14, compute_ema, fast_posmed_z, sim_5m_exit

CG_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
BF5_DIR = REPO / "historical_data" / "binance_footprint" / "raw" / "klines" / "5M"

TS_VAL = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS = int(pd.Timestamp("2026-08-01T00:00:00Z").timestamp())
TS_DEC05 = int(pd.Timestamp("2026-12-05T00:00:00Z").timestamp())
PURGE = 12 * 3600


def sim_30m_slfirst(op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, ts: np.ndarray, k0: int, side: str, sl0: float, *, mode: str = "USER_TRAIL", rt_bp: float = 10.0, slip_r: float = 0.10) -> tuple[float, int]:
    if k0 >= len(op) - 2:
        return float("nan"), 0
    ep = float(op[k0]); risk = abs(ep - sl0)
    if ep <= 0 or risk <= 1e-12:
        return float("nan"), 0
    is_s = side == "short"; sgn = -1.0 if is_s else 1.0
    cost_r = ((rt_bp / 10000.0) * ep) / risk
    sl = float(sl0); mx_r = 0.0
    tp_r = 2.0 if mode == "STRICT_2R" else 8.0
    tp_px = ep + sgn * tp_r * risk
    end_k = min(len(ts), k0 + 240)
    for k in range(k0, end_k):
        bh, bl = float(hi[k]), float(lo[k])
        if (bh >= sl) if is_s else (bl <= sl):
            return ((sl - ep) * sgn) / risk - slip_r - cost_r, int(ts[k])
        if (bl <= tp_px) if is_s else (bh >= tp_px):
            return tp_r - cost_r, int(ts[k])
        fav = bl if is_s else bh
        br = ((fav - ep) * sgn) / risk
        if br > mx_r: mx_r = br
        if mode == "USER_TRAIL":
            if mx_r >= 2.0:
                cand = ep + sgn * max(0.5, mx_r - 0.5) * risk
                sl = min(sl, cand) if is_s else max(sl, cand)
            elif mx_r >= 1.5:
                cand = ep + sgn * 0.5 * risk
                sl = min(sl, cand) if is_s else max(sl, cand)
    lk = end_k - 1
    return ((float(cl[lk]) - ep) * sgn) / risk - cost_r, int(ts[lk])


def load_spot_crypto_syms() -> list[str]:
    import pyarrow.parquet as pq
    out = []
    for p in sorted(glob.glob(str(CG_DIR / "*_m30.parquet"))):
        sym = Path(p).name.replace("_m30.parquet", "")
        if "spot_delta_usd" not in pq.ParquetFile(p).schema.names:
            continue
        col = pd.read_parquet(p, columns=["spot_delta_usd"])["spot_delta_usd"]
        if len(col) >= 1000 and col.notna().mean() >= 0.85:
            out.append(sym)
    return sorted(out)


def main() -> None:
    t0 = time.time()
    spot_syms = load_spot_crypto_syms()
    bf5_syms = {Path(p).stem.replace("USDT", "") for p in glob.glob(str(BF5_DIR / "*.parquet"))}
    ov19 = sorted(set(spot_syms) & bf5_syms)
    print(f"Loaded {len(spot_syms)} 542D Spot+Futures crypto assets ({len(ov19)} with 5m BF5 overlap): {spot_syms}", flush=True)
    _, _, btc_de233, mkt_imb24 = build_btc_regime(CG_DIR)

    # Preload 5m cache for ov19 (fast numpy lookup)
    cache5: dict[str, dict[str, Any]] = {}
    for sym in ov19:
        b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet", columns=["ts", "open", "high", "low", "close"]).sort_values("ts").drop_duplicates("ts")
        ts5 = b5["ts"].to_numpy(np.int64)
        cache5[sym] = {
            "ts5": ts5,
            "op5": b5["open"].to_numpy(float),
            "hi5": b5["high"].to_numpy(float),
            "lo5": b5["low"].to_numpy(float),
            "cl5": b5["close"].to_numpy(float),
            "idx5": {int(ts5[k]): k for k in range(len(ts5))},
        }

    rc_rows: list[dict[str, Any]] = []   # Part 1: zero-head-start root-cause sweep candles
    bt_rows_5m: list[dict[str, Any]] = []  # Part 2: 5m-exact backtest on ov19 (2025-07 .. 2026-12-04)
    bt_rows_30m_all: list[dict[str, Any]] = []  # Part 2b: 30m SL-first across ALL spot_syms (incl. Dec 05..25!)
    fwd_rows_dec: list[dict[str, Any]] = []

    for sym in spot_syms:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if len(df) < 1000 or "spot_delta_usd" not in df.columns or "prem_close_bp" not in df.columns:
            continue

        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        ex_cnt = df["ex_count"].to_numpy(float)
        fd, fbv, fsv = df["fut_delta_usd"].to_numpy(float), df["fut_bv_usd"].to_numpy(float), df["fut_sv_usd"].to_numpy(float)
        sd, sbv, ssv = df["spot_delta_usd"].to_numpy(float), df["spot_bv_usd"].to_numpy(float), df["spot_sv_usd"].to_numpy(float)
        sqv = df["spot_qvol"].to_numpy(float)
        ftr = df["fut_trades"].to_numpy(float) if "fut_trades" in df.columns else np.full(len(df), np.nan)
        str_ = df["spot_trades"].to_numpy(float) if "spot_trades" in df.columns else np.full(len(df), np.nan)
        prem_c = df["prem_close_bp"].to_numpy(float)
        prem_h = df["prem_high_bp"].to_numpy(float)
        prem_l = df["prem_low_bp"].to_numpy(float)
        basis_c = df["basis_bp"].to_numpy(float) if "basis_bp" in df.columns else np.full(len(df), np.nan)
        fund_bp = df["fund_bp"].to_numpy(float) if "fund_bp" in df.columns else np.full(len(df), np.nan)
        oi = df["oi_usd"].to_numpy(float) if "oi_usd" in df.columns else np.full(len(df), np.nan)
        top_ls = df["top_ls"].to_numpy(float) if "top_ls" in df.columns else np.full(len(df), np.nan)
        glob_ls = df["global_ls"].to_numpy(float) if "global_ls" in df.columns else np.full(len(df), np.nan)
        tkr_ls = df["taker_ls"].to_numpy(float) if "taker_ls" in df.columns else np.full(len(df), np.nan)
        dvol_chg4 = df["btc_dvol_chg4"].to_numpy(float) if "btc_dvol_chg4" in df.columns else np.full(len(df), np.nan)
        dvol_z = df["btc_dvol_z7d"].to_numpy(float) if "btc_dvol_z7d" in df.columns else np.full(len(df), np.nan)
        poc_pos = df["fp_poc_pos"].to_numpy(float) if "fp_poc_pos" in df.columns else np.full(len(df), np.nan)
        imb_net = df["fp_imb_net"].to_numpy(float) if "fp_imb_net" in df.columns else np.full(len(df), np.nan)
        z_top = df["fp_zero_top"].fillna(0).to_numpy(float) if "fp_zero_top" in df.columns else np.full(len(df), np.nan)
        z_bot = df["fp_zero_bot"].fillna(0).to_numpy(float) if "fp_zero_bot" in df.columns else np.full(len(df), np.nan)
        vpin_rk = df["fp_vpin_rk"].to_numpy(float) if "fp_vpin_rk" in df.columns else np.full(len(df), np.nan)
        fp_div_s = (df["fp_div_s"].fillna(False).to_numpy(bool) | df["fp_sdiv_s"].fillna(False).to_numpy(bool)) if "fp_div_s" in df.columns else np.zeros(len(df), bool)
        fp_div_b = (df["fp_div_b"].fillna(False).to_numpy(bool) | df["fp_sdiv_b"].fillna(False).to_numpy(bool)) if "fp_div_b" in df.columns else np.zeros(len(df), bool)
        fp_abs_s = df["fp_abs_s"].fillna(False).to_numpy(bool) if "fp_abs_s" in df.columns else np.zeros(len(df), bool)
        fp_abs_b = df["fp_abs_b"].fillna(False).to_numpy(bool) if "fp_abs_b" in df.columns else np.zeros(len(df), bool)

        # Venue concentration
        ex_cols_s = [f"{p}_short_usd" for p in ("bn", "byb", "okx", "bg", "ast") if f"{p}_short_usd" in df.columns]
        ex_cols_l = [f"{p}_long_usd" for p in ("bn", "byb", "okx", "bg", "ast") if f"{p}_long_usd" in df.columns]
        max_ex_s = df[ex_cols_s].max(axis=1).to_numpy(float) if ex_cols_s else slq
        max_ex_l = df[ex_cols_l].max(axis=1).to_numpy(float) if ex_cols_l else llq

        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        rng = np.maximum(1e-12, hi - lo)
        upw = (hi - np.maximum(op, cl)) / rng
        dnw = (np.minimum(op, cl) - lo) / rng
        h4_b = ts // 14400
        hg = pd.DataFrame({"hb": h4_b, "cl": cl}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
        emap = dict(zip(hg["hb"].to_numpy(np.int64), compute_ema(hg["cl"].to_numpy(float), 233)))
        e233 = np.array([emap.get(int(b) - 1, np.nan) for b in h4_b], float)
        d_e233 = (cl / np.maximum(1e-9, e233) - 1.0) * 100.0

        # Derived rolling series (strictly causal <= i!)
        fut_imb = np.where((fbv + fsv) > 0, fd / (fbv + fsv), np.nan)
        spot_imb = np.where((sbv + ssv) > 0, sd / (sbv + ssv), np.nan)
        fd4h = pd.Series(fd).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(sd).rolling(8, min_periods=4).sum().to_numpy()
        fq4h = pd.Series(qv).rolling(8, min_periods=4).sum().to_numpy()
        sq4h = pd.Series(sqv).rolling(8, min_periods=4).sum().to_numpy()
        fut_imb4h = np.where(fq4h > 0, fd4h / fq4h, np.nan)
        spot_imb4h = np.where(sq4h > 0, sd4h / sq4h, np.nan)
        sp_vol_sh = np.where((sqv + qv) > 0, sqv / (sqv + qv), np.nan)
        f_tsz = np.where(ftr > 0, qv / ftr, np.nan)
        s_tsz = np.where(str_ > 0, sqv / str_, np.nan)
        f_tsz_rk = pd.Series(f_tsz).rolling(96, min_periods=24).rank(pct=True).to_numpy()
        s_tsz_rk = pd.Series(s_tsz).rolling(96, min_periods=24).rank(pct=True).to_numpy()
        oi_chg1 = pd.Series(oi).pct_change(1).to_numpy() * 100.0
        oi_chg4 = pd.Series(oi).pct_change(4).to_numpy() * 100.0
        s_qv = pd.Series(np.log1p(np.maximum(0.0, qv)))
        vz = ((s_qv - s_qv.rolling(48, min_periods=24).mean().shift(1)) / s_qv.rolling(48, min_periods=24).std().shift(1).clip(lower=0.15)).to_numpy(float)
        prev24_hi = pd.Series(hi).shift(1).rolling(24).max().to_numpy()
        prev24_lo = pd.Series(lo).shift(1).rolling(24).min().to_numpy()
        c_vol_rk = pd.Series(qv + sqv).rolling(96, min_periods=24).rank(pct=True).to_numpy()
        # RSI14 minimal
        d_cl = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(d_cl > 0, d_cl, 0.0)).ewm(alpha=1/14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(d_cl < 0, -d_cl, 0.0)).ewm(alpha=1/14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))

        # PART 1: ZERO-HEAD-START SWEEP CANDLE SAMPLE (every 30m sweep candle, 8-bar cooldown per side)
        skip_ru = -1; skip_rd = -1
        for i in range(300, len(df) - 20):
            if not (atr[i] > 0) or rng[i] < 1.0 * atr[i]:
                continue
            for sd_lbl, trig, rev_sgn, zval, max_ex in [
                ("UP_SWEEP", (np.isfinite(prev24_hi[i]) and hi[i] > prev24_hi[i]) or (np.isfinite(sz[i]) and sz[i] > 1.5), -1.0, sz[i], max_ex_s[i]),
                ("DOWN_SWEEP", (np.isfinite(prev24_lo[i]) and lo[i] < prev24_lo[i]) or (np.isfinite(lz[i]) and lz[i] > 1.5), 1.0, lz[i], max_ex_l[i]),
            ]:
                if not trig: continue
                if sd_lbl == "UP_SWEEP" and i < skip_ru: continue
                if sd_lbl == "DOWN_SWEEP" and i < skip_rd: continue
                ep = op[i + 1]; at = atr[i]
                t_rev = ep + rev_sgn * 1.5 * at; t_cnt = ep - rev_sgn * 1.5 * at
                lab = -1
                for j in range(i + 1, i + 17):
                    hc = (lo[j] <= t_cnt) if rev_sgn > 0 else (hi[j] >= t_cnt)
                    hr = (hi[j] >= t_rev) if rev_sgn > 0 else (lo[j] <= t_rev)
                    if hc: lab = 0; break
                    if hr: lab = 1; break
                if lab in (0, 1):
                    sw_sgn = -rev_sgn
                    sp_val = "IS" if ts[i] < TS_VAL else ("VAL" if ts[i] < TS_OOS else "OOS")
                    sw_liq = slq[i] if sw_sgn > 0 else llq[i]
                    tot_liq = max(1e-9, slq[i] + llq[i])
                    pr_snap = (prem_h[i] - prem_c[i]) if sw_sgn > 0 else (prem_c[i] - prem_l[i])
                    rc_rows.append({
                        "sym": sym, "side": sd_lbl, "ts": int(ts[i]), "split": sp_val, "y_sym": lab,
                        "spot_imb_rev": float(spot_imb[i] * rev_sgn) if np.isfinite(spot_imb[i]) else np.nan,
                        "fut_imb_rev": float(fut_imb[i] * rev_sgn) if np.isfinite(fut_imb[i]) else np.nan,
                        "sp_minus_fu_1b": float((spot_imb[i] - fut_imb[i]) * rev_sgn) if (np.isfinite(spot_imb[i]) and np.isfinite(fut_imb[i])) else np.nan,
                        "sp_minus_fu_4h": float((spot_imb4h[i] - fut_imb4h[i]) * rev_sgn) if (np.isfinite(spot_imb4h[i]) and np.isfinite(fut_imb4h[i])) else np.nan,
                        "spot_imb4h_rev": float(spot_imb4h[i] * rev_sgn) if np.isfinite(spot_imb4h[i]) else np.nan,
                        "fut_imb4h_rev": float(fut_imb4h[i] * rev_sgn) if np.isfinite(fut_imb4h[i]) else np.nan,
                        "sp_vol_share": float(sp_vol_sh[i]) if np.isfinite(sp_vol_sh[i]) else np.nan,
                        "prem_end_rev_bp": float(prem_c[i] * rev_sgn) if np.isfinite(prem_c[i]) else np.nan,
                        "basis_end_rev_bp": float(basis_c[i] * rev_sgn) if np.isfinite(basis_c[i]) else np.nan,
                        "prem_snapback_bp": float(pr_snap) if np.isfinite(pr_snap) else np.nan,
                        "prem_peak_sw_bp": float((prem_h[i] if sw_sgn > 0 else -prem_l[i])) if np.isfinite(prem_h[i]) else np.nan,
                        "fund_rev_bp": float(fund_bp[i] * rev_sgn) if np.isfinite(fund_bp[i]) else np.nan,
                        "f_tsz_rk": float(f_tsz_rk[i]) if np.isfinite(f_tsz_rk[i]) else np.nan,
                        "s_tsz_rk": float(s_tsz_rk[i]) if np.isfinite(s_tsz_rk[i]) else np.nan,
                        "abs_vol_per_rng": float(c_vol_rk[i] / max(0.2, rng[i] / at)),
                        "rng_atr": float(rng[i] / at),
                        "wick_rev": float(upw[i] if sw_sgn > 0 else dnw[i]),
                        "liq_sw_dom": float(sw_liq / tot_liq) if (slq[i] + llq[i]) > 0 else np.nan,
                        "ex_conc": float(max_ex / max(1e-9, sw_liq)) if sw_liq > 0 else np.nan,
                        "ex_cnt": float(ex_cnt[i]),
                        "oi_chg1": float(oi_chg1[i]) if np.isfinite(oi_chg1[i]) else np.nan,
                        "oi_chg4": float(oi_chg4[i]) if np.isfinite(oi_chg4[i]) else np.nan,
                        "smart_ls_rev": float((top_ls[i] - glob_ls[i]) * rev_sgn) if (np.isfinite(top_ls[i]) and np.isfinite(glob_ls[i])) else np.nan,
                        "tkr_ls_rev": float((tkr_ls[i] - 1.0) * rev_sgn) if np.isfinite(tkr_ls[i]) else np.nan,
                        "fp_poc_trap": float((poc_pos[i] if sw_sgn > 0 else (1.0 - poc_pos[i]))) if np.isfinite(poc_pos[i]) else np.nan,
                        "fp_imb_rev": float(imb_net[i] * rev_sgn) if np.isfinite(imb_net[i]) else np.nan,
                        "fp_zero_ext": float(z_top[i] if sw_sgn > 0 else z_bot[i]) if np.isfinite(z_top[i]) else np.nan,
                        "fp_div_rev": float((fp_div_s[i] or fp_abs_s[i]) if sw_sgn > 0 else (fp_div_b[i] or fp_abs_b[i])),
                        "vpin_rk": float(vpin_rk[i]) if np.isfinite(vpin_rk[i]) else np.nan,
                        "btc_dvol_chg4": float(dvol_chg4[i]) if np.isfinite(dvol_chg4[i]) else np.nan,
                        "btc_dvol_z7d": float(dvol_z[i]) if np.isfinite(dvol_z[i]) else np.nan,
                        "btc_de233_rev": float(btc_de233.get(int(ts[i]), np.nan) * rev_sgn),
                        "asset_de233_rev": float(d_e233[i] * rev_sgn) if np.isfinite(d_e233[i]) else np.nan,
                    })
                    if sd_lbl == "UP_SWEEP": skip_ru = i + 8
                    else: skip_rd = i + 8

        # PART 2: LONG-HORIZON 542D BACKTEST OF SPOTPERP + PREM<0 + WICK35 (AND MACRO-GATED VARIANTS!)
        c5 = cache5.get(sym)
        skip_s = -1; skip_l = -1
        for i in range(300, len(df) - 16):
            # SHORT: sz > 1.75 + 30m BOS
            if i >= skip_s and np.isfinite(sz[i]) and sz[i] > 1.75:
                conf = -1; hi_e = hi[i]
                for j in range(i + 1, min(len(df) - 4, i + 13)):
                    hi_e = max(hi_e, hi[j])
                    if cl[j] < lo[i]:
                        conf = j; break
                if conf >= 0 and atr[conf] > 0:
                    ts_ent = int(ts[conf]) + 1800
                    at = float(atr[conf])
                    # Record 30m SL-first for ALL spot_syms (covers ALL 30 crypto assets including Dec 05..25!)
                    ep30 = float(op[conf + 1])
                    d2_30 = max(2.0 * at, min(4.5 * at, (hi_e + 0.25 * at) - ep30))
                    d3_30 = max(3.0 * at, (hi_e + 0.25 * at) - ep30)
                    ru30, xt30 = sim_30m_slfirst(op, hi, lo, cl, ts, conf + 1, "short", ep30 + d2_30, mode="USER_TRAIL")
                    rs30, _ = sim_30m_slfirst(op, hi, lo, cl, ts, conf + 1, "short", ep30 + d2_30, mode="STRICT_2R")
                    ru30_20, _ = sim_30m_slfirst(op, hi, lo, cl, ts, conf + 1, "short", ep30 + d2_30, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                    rw30, _ = sim_30m_slfirst(op, hi, lo, cl, ts, conf + 1, "short", ep30 + d3_30, mode="USER_TRAIL")
                    flags = {
                        "sym": sym, "side": "short", "ts_entry": ts_ent,
                        "month": pd.to_datetime(ts_ent, unit="s", utc=True).strftime("%Y-%m"),
                        "trend": int(np.isfinite(e233[conf]) and ep30 < e233[conf]),
                        "btc_bear5": int(btc_de233.get(int(ts[conf]), 0.0) <= -5.0),
                        "btc_de233": float(btc_de233.get(int(ts[conf]), np.nan)),
                        "fd_pos": int(np.isfinite(fd4h[i]) and fd4h[i] > 0),
                        "sd_neg": int(np.isfinite(sd4h[i]) and sd4h[i] < 0),
                        "prem_neg": int(np.isfinite(prem_c[i]) and prem_c[i] < 0),
                        "basis_neg": int(np.isfinite(basis_c[i]) and basis_c[i] < 0),
                        "wick35": int(upw[i] >= 0.35),
                        "sp_gt_fu_1b": int(np.isfinite(spot_imb[i]) and np.isfinite(fut_imb[i]) and spot_imb[i] < fut_imb[i]),
                        "prem_snap_hi": int(np.isfinite(prem_h[i]) and np.isfinite(prem_c[i]) and (prem_h[i] - prem_c[i]) >= 2.0),
                        "has_sd": int(np.isfinite(sd4h[i])),
                    }
                    bt_rows_30m_all.append({**flags, "ru": ru30, "rs": rs30, "ru20": ru30_20, "rw": rw30, "xt": xt30})
                    if ts_ent >= TS_DEC05:
                        fwd_rows_dec.append({**flags, "ru": ru30, "rs": rs30, "ru20": ru30_20, "rw": rw30, "xt": xt30})
                    # Record 5m-exact SL-first on ov19 up to 2026-12-04!
                    if c5 is not None and ts_ent < TS_DEC05:
                        k0 = c5["idx5"].get(ts_ent)
                        if k0 is not None and k0 < len(c5["ts5"]) - 10:
                            ep = float(c5["op5"][k0])
                            d2 = max(2.0 * at, min(4.5 * at, (hi_e + 0.25 * at) - ep))
                            d3 = max(3.0 * at, (hi_e + 0.25 * at) - ep)
                            ru, xt, _, _ = sim_5m_exit(c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], at, k0, "short", ep + d2, mode="USER_TRAIL")
                            rs, _, _, _ = sim_5m_exit(c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], at, k0, "short", ep + d2, mode="STRICT_2R")
                            ru20, _, _, _ = sim_5m_exit(c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], at, k0, "short", ep + d2, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                            rw, xtw, _, _ = sim_5m_exit(c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], at, k0, "short", ep + d3, mode="USER_TRAIL")
                            bt_rows_5m.append({**flags, "ru": ru, "rs": rs, "ru20": ru20, "rw": rw, "xt": xt, "xtw": xtw})
                    skip_s = conf + 2

            # LONG: lz > 1.75 + 30m BOS (check symmetric SpotBuy+PerpSell AND L_UPTREND_PULLBACK!)
            if i >= skip_l and np.isfinite(lz[i]) and lz[i] > 1.75 and np.isfinite(e233[i]) and cl[i] > e233[i]:
                conf = -1; lo_e = lo[i]
                for j in range(i + 1, min(len(df) - 4, i + 13)):
                    lo_e = min(lo_e, lo[j])
                    if cl[j] > hi[i]:
                        conf = j; break
                if conf >= 0 and atr[conf] > 0:
                    ts_ent = int(ts[conf]) + 1800
                    at = float(atr[conf])
                    if c5 is not None and ts_ent < TS_DEC05:
                        k0 = c5["idx5"].get(ts_ent)
                        if k0 is not None and k0 < len(c5["ts5"]) - 10:
                            ep = float(c5["op5"][k0])
                            d3 = max(3.0 * at, ep - (lo_e - 0.25 * at))
                            rw, xtw, _, _ = sim_5m_exit(c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], at, k0, "long", ep - d3, mode="USER_TRAIL")
                            rs, _, _, _ = sim_5m_exit(c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], at, k0, "long", ep - d3, mode="STRICT_2R")
                            rw20, _, _, _ = sim_5m_exit(c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], at, k0, "long", ep - d3, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                            bt_rows_5m.append({
                                "sym": sym, "side": "long", "ts_entry": ts_ent,
                                "month": pd.to_datetime(ts_ent, unit="s", utc=True).strftime("%Y-%m"),
                                "trend": int(np.isfinite(e233[conf]) and ep > e233[conf] * 1.005),
                                "btc_bull": int(btc_de233.get(int(ts[conf]), 0.0) > 0.5),
                                "rsi52": int(rsi[i] > 52.0),
                                "oi_pos": int(np.isfinite(oi_chg4[i]) and oi_chg4[i] > 0.0),
                                "sp_gt_fu_1b": int(np.isfinite(spot_imb[i]) and np.isfinite(fut_imb[i]) and spot_imb[i] > fut_imb[i]),
                                "sp_gt_fu_4h": int(np.isfinite(spot_imb4h[i]) and np.isfinite(fut_imb4h[i]) and spot_imb4h[i] > fut_imb4h[i]),
                                "fd_neg_sd_pos": int(np.isfinite(fd4h[i]) and np.isfinite(sd4h[i]) and fd4h[i] < 0 and sd4h[i] > 0),
                                "prem_pos": int(np.isfinite(prem_c[i]) and prem_c[i] > 0),
                                "ru": rw, "rs": rs, "ru20": rw20, "rw": rw, "xt": xtw, "xtw": xtw,
                            })
                    skip_l = conf + 2

    # --- PRINT PART 1: ZERO-HEAD-START ROOT-CAUSE RANKING ACROSS FULL 542D x ALL SPOT CRYPTO ASSETS ---
    rdf = pd.DataFrame(rc_rows)
    print(f"\n=== PART 1: 542D ZERO-HEAD-START ROOT-CAUSE FACTORS ({len(rdf)} SWEEP CANDLES, {rdf.sym.nunique()} ASSETS, open[i+1] +-1.5 ATR, 8h) ===", flush=True)
    meta_c = {"sym", "side", "ts", "split", "y_sym"}
    stats = []
    for col in [c for c in rdf.columns if c not in meta_c]:
        sub = rdf[[col, "y_sym", "split"]].dropna()
        a = sub.loc[sub["y_sym"] == 1, col].to_numpy(float)
        b = sub.loc[sub["y_sym"] == 0, col].to_numpy(float)
        if len(a) < 200 or len(b) < 200: continue
        d = (a.mean() - b.mean()) / math.sqrt(0.5 * (a.var(ddof=1) + b.var(ddof=1)) + 1e-12)
        _, pv = mannwhitneyu(a, b, alternative="two-sided")
        auc = float(roc_auc_score(sub["y_sym"], sub[col]))
        ds = {}
        for sp in ("IS", "VAL", "OOS"):
            ss = sub[sub["split"] == sp]
            if len(ss) > 100:
                ds[sp] = (ss.loc[ss.y_sym==1, col].mean() - ss.loc[ss.y_sym==0, col].mean()) / max(1e-9, ss[col].std())
            else:
                ds[sp] = 0.0
        same3 = (ds["IS"] * ds["VAL"] > 0) and (ds["IS"] * ds["OOS"] > 0)
        stats.append((abs(d), col, a.mean(), b.mean(), d, ds["IS"], ds["VAL"], ds["OOS"], same3, auc, pv, len(sub)))

    m_tests = len(stats)
    qmap = {it[1]: min(1.0, it[10] * m_tests / rank) for rank, it in enumerate(sorted(stats, key=lambda x: x[10]), 1)}
    for _, col, ma, mb, d, di, dv, do, same3, auc, pv, nn in sorted(stats, reverse=True):
        print(f"  {col:18s} n={nn:5d} | REV={ma:+7.3f} CONT={mb:+7.3f} | d={d:+.4f} (IS:{di:+.3f} VAL:{dv:+.3f} OOS:{do:+.3f} {'ALL3' if same3 else 'MIX '}) | AUC={auc:.3f} | p={pv:.2e} q={qmap[col]:.2e}")

    # --- PRINT PART 2: LONG-HORIZON 542D BACKTEST OF SPOTPERP + PREM<0 + WICK35 (5M-EXACT ov19!) ---
    b5 = pd.DataFrame(bt_rows_5m)
    sh = b5[b5["side"] == "short"].copy()
    lg = b5[b5["side"] == "long"].copy()
    print(f"\n=== PART 2A: LONG-HORIZON 542D 5M-EXACT BACKTEST ({sh.sym.nunique()} OVERLAP ASSETS, 2025-07-01..2026-12-04, n_base={len(sh)}) ===", flush=True)
    sh_rules = [
        ("0. BASE_SHORT (sz>1.75+BOS)", np.ones(len(sh), bool)),
        ("1. SPOTPERP_DIV ONLY (fd>0,sd<0)", (sh["fd_pos"] == 1) & (sh["sd_neg"] == 1)),
        ("2. SPOTPERP + PREM<0", (sh["fd_pos"] == 1) & (sh["sd_neg"] == 1) & (sh["prem_neg"] == 1)),
        ("3. SPOTPERP + PREM<0 + WICK35", (sh["fd_pos"] == 1) & (sh["sd_neg"] == 1) & (sh["prem_neg"] == 1) & (sh["wick35"] == 1)),
        ("4. SPOTPERP + PREM<0 + WICK35 + TREND", (sh["fd_pos"] == 1) & (sh["sd_neg"] == 1) & (sh["prem_neg"] == 1) & (sh["wick35"] == 1) & (sh["trend"] == 1)),
        ("5. SPOTPERP+PREM+WICK+BTC_BEAR5", (sh["fd_pos"] == 1) & (sh["sd_neg"] == 1) & (sh["prem_neg"] == 1) & (sh["wick35"] == 1) & (sh["btc_bear5"] == 1)),
        ("6. SP_IMB < FU_IMB (1-bar real spot)", sh["sp_gt_fu_1b"] == 1),
        ("7. SP<FU_1B + PREM<0 + TREND", (sh["sp_gt_fu_1b"] == 1) & (sh["prem_neg"] == 1) & (sh["trend"] == 1)),
        ("8. SP<FU_1B + BTC_BEAR5 + TREND", (sh["sp_gt_fu_1b"] == 1) & (sh["btc_bear5"] == 1) & (sh["trend"] == 1)),
    ]
    for nm, msk in sh_rules:
        s = sh[msk].copy()
        print(f"\n--- {nm} ---")
        for sp_n, sp_m in [
            ("IS (2025-07..2026-03)", s["ts_entry"] < TS_VAL),
            ("VAL (2026-04..2026-07)", (s["ts_entry"] >= TS_VAL + PURGE) & (s["ts_entry"] < TS_OOS)),
            ("FINAL_OOS (2026-08..12-04)", s["ts_entry"] >= TS_OOS + PURGE),
            ("FULL_522D", np.ones(len(s), bool)),
        ]:
            report_redteam_block(sp_n, s[sp_m].copy(), r_col="ru", r2_col="rs", r20_col="ru20", exit_ts_col="xt", m_trials=40)

    # 18-MONTH TABLE FOR SPOTPERP+PREM<0+WICK35 vs BASE_SHORT (30m ALL 30 SPOT ASSETS!)
    a30 = pd.DataFrame(bt_rows_30m_all)
    print(f"\n=== PART 2B: ALL {a30.sym.nunique()} SPOT CRYPTO ASSETS — 18-MONTH SPOTPERP+PREM<0+WICK35 AUDIT (30m SL-first, 2025-07..2026-12-25) ===")
    m_sp = (a30["fd_pos"] == 1) & (a30["sd_neg"] == 1) & (a30["prem_neg"] == 1) & (a30["wick35"] == 1)
    sp30 = a30[m_sp].copy()
    for mo in sorted(a30["month"].unique()):
        sb = a30[a30["month"] == mo]; ss = sp30[sp30["month"] == mo]
        btc_d = float(sb["btc_de233"].median()) if len(sb) else 0.0
        print(
            f"  {mo} (BTC={btc_d:+5.1f}%) | BASE:n={len(sb):4d},WR={100*(sb['ru']>0).mean():4.1f}%,tot={sb['ru'].sum():+7.1f}R "
            f"| SP+PREM+W35:n={len(ss):3d},WR={100*(ss['ru']>0).mean() if len(ss) else 0:4.1f}%,tot={ss['ru'].sum():+6.1f}R"
        )
    print("  --- 30-ASSET 542D TOTALS ---")
    report_redteam_block("30A FULL_542D BASE_SHORT", a30.copy(), m_trials=40)
    report_redteam_block("30A FULL_542D SP+PREM+WICK35", sp30.copy(), m_trials=40)
    fdf = pd.DataFrame(fwd_rows_dec)
    if len(fdf):
        print("  --- DEC 05-25 UNTOUCHED EXTENSION (30A, 30m SL-first) ---")
        report_redteam_block("30A DEC05-25 BASE_SHORT", fdf.copy(), m_trials=40)
        report_redteam_block("30A DEC05-25 SP+PREM+WICK35", fdf[(fdf["fd_pos"]==1)&(fdf["sd_neg"]==1)&(fdf["prem_neg"]==1)&(fdf["wick35"]==1)].copy(), m_trials=40)

    # PART 3: LONG SPOT-PERP + UPTREND PULLBACK (5m-exact ov19!)
    print(f"\n=== PART 3: LONG SIDE WITH REAL 542D SPOT-PERP FLOW (ov19, WIDE_3A, 5m-EXACT) ===")
    for nm, msk in [
        ("L0. BASE_LONG (>E233)", np.ones(len(lg), bool)),
        ("L1. L_UPTREND_PB (BTC>0.5,RSI52,OI>0)", (lg["trend"]==1)&(lg["btc_bull"]==1)&(lg["rsi52"]==1)&(lg["oi_pos"]==1)),
        ("L2. L_UPTREND_PB + SP_IMB>FU_IMB(1b)", (lg["trend"]==1)&(lg["btc_bull"]==1)&(lg["rsi52"]==1)&(lg["oi_pos"]==1)&(lg["sp_gt_fu_1b"]==1)),
        ("L3. L_UPTREND_PB + SP>FU(4h)", (lg["trend"]==1)&(lg["btc_bull"]==1)&(lg["rsi52"]==1)&(lg["oi_pos"]==1)&(lg["sp_gt_fu_4h"]==1)),
    ]:
        s = lg[msk].copy()
        print(f"--- {nm} ---")
        for sp_n, sp_m in [("IS", s["ts_entry"]<TS_VAL), ("VAL", (s["ts_entry"]>=TS_VAL+PURGE)&(s["ts_entry"]<TS_OOS)), ("OOS", s["ts_entry"]>=TS_OOS+PURGE), ("FULL", np.ones(len(s), bool))]:
            report_redteam_block(sp_n, s[sp_m].copy(), r_col="rw", r2_col="rs", r20_col="ru20", exit_ts_col="xtw", m_trials=40)

    print(f"\n[DONE] Elapsed {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()

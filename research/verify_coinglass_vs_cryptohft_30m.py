"""Task 1: Exhaustive 30-minute CoinGlass vs CryptoHFTData S3 Liquidation Parity Audit (48 assets).

Checks:
  - Exact ts alignment & lag scan (-2..+2 bars, i.e. -60m..+60m) to rule out open/close bar offset.
  - Spearman rho, Pearson r (raw & log1p) for short_liq_usd, long_liq_usd, total_liq_usd.
  - Dollar scale ratio (sum_S3 / sum_CG and median nonzero ratio S3/CG).
  - Pure Z-score (win=288) agreement & spike recall/precision at Z > 1.75 and Z > 2.0.
  - Exact worst-mismatch assets + exchange attribution (which venues drive gap vs CoinGlass).
  - Live recent window parity (Dec 19..25 via :3058 / Coinglass terminal dump if available).
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

REPO = Path(__file__).resolve().parents[1]
CG_DIR = REPO / "historical_data" / "coinglass_real_90d"
S3_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
TD_DIR = REPO / "historical_data" / "terminal_liq_dump" / "30M"


def fast_posmed_z(arr: np.ndarray, win: int = 288) -> np.ndarray:
    n = len(arr)
    out = np.full(n, np.nan)
    for i in np.flatnonzero(arr > 0):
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
        out[i] = (math.log1p(arr[i] / med) - float(np.mean(y))) / max(0.15, float(np.std(y)))
    return out


def safe_spearman(a: np.ndarray, b: np.ndarray) -> float:
    if len(a) < 20 or np.std(a) == 0 or np.std(b) == 0:
        return float("nan")
    return float(spearmanr(a, b).statistic)


def safe_pearson(a: np.ndarray, b: np.ndarray) -> float:
    if len(a) < 20 or np.std(a) == 0 or np.std(b) == 0:
        return float("nan")
    return float(np.corrcoef(a, b)[0, 1])


def main() -> None:
    s3_files = sorted(S3_DIR.glob("*_m30.parquet"))
    rows = []
    lag_totals = {-2: [], -1: [], 0: [], 1: [], 2: []}
    cg_missing = []

    for fp in s3_files:
        sym = fp.stem.replace("_m30", "")
        cg_fp = CG_DIR / f"{sym}_m30.parquet"
        if not cg_fp.exists():
            cg_missing.append(sym)
            continue
        s3 = pd.read_parquet(fp).sort_values("ts").drop_duplicates("ts")
        cg = pd.read_parquet(cg_fp).sort_values("ts").drop_duplicates("ts")
        s3["ts"] = s3["ts"].astype(np.int64)
        cg["ts"] = cg["ts"].astype(np.int64)
        m = cg.merge(
            s3[["ts", "short_liq_usd", "long_liq_usd", "ex_count",
                "bn_short_usd", "byb_short_usd", "okx_short_usd", "bg_short_usd", "ast_short_usd",
                "bn_long_usd", "byb_long_usd", "okx_long_usd", "bg_long_usd", "ast_long_usd", "close"]],
            on="ts", how="inner", suffixes=("_cg", "_s3"),
        ).sort_values("ts").reset_index(drop=True)
        if len(m) < 200:
            continue

        cs = m["short_liq_usd_cg"].to_numpy(float)
        cl = m["long_liq_usd_cg"].to_numpy(float)
        ss = m["short_liq_usd_s3"].to_numpy(float)
        sl = m["long_liq_usd_s3"].to_numpy(float)
        ct = cs + cl
        st = ss + sl

        # Lag scan on total_liq_usd (shift S3 by k bars relative to CG)
        for lag in (-2, -1, 0, 1, 2):
            if lag == 0:
                a, b = ct, st
            elif lag > 0:
                a, b = ct[:-lag], st[lag:]
            else:
                a, b = ct[-lag:], st[:lag]
            lag_totals[lag].append(safe_spearman(a, b))

        best_lag = max((-2, -1, 0, 1, 2), key=lambda k: lag_totals[k][-1] if np.isfinite(lag_totals[k][-1]) else -9)

        # Correlations
        rho_s = safe_spearman(cs, ss)
        rho_l = safe_spearman(cl, sl)
        rho_t = safe_spearman(ct, st)
        pr_log_s = safe_pearson(np.log1p(cs), np.log1p(ss))
        pr_log_l = safe_pearson(np.log1p(cl), np.log1p(sl))
        pr_raw_t = safe_pearson(ct, st)

        # Ratio (S3 / CG) — sum ratio + median nonzero ratio
        sum_r_s = float(np.sum(ss) / max(1.0, np.sum(cs)))
        sum_r_l = float(np.sum(sl) / max(1.0, np.sum(cl)))
        sum_r_t = float(np.sum(st) / max(1.0, np.sum(ct)))
        nz = (ct > 100.0) & (st > 100.0)
        med_r_t = float(np.median(st[nz] / ct[nz])) if nz.sum() >= 10 else float("nan")
        p10_r_t = float(np.percentile(st[nz] / ct[nz], 10)) if nz.sum() >= 10 else float("nan")
        p90_r_t = float(np.percentile(st[nz] / ct[nz], 90)) if nz.sum() >= 10 else float("nan")

        # Price parity sanity check (verify exact same bar timestamp & close!)
        px_diff_bp = float(np.median(np.abs(m["close_s3"] - m["close_cg"]) / np.maximum(1e-12, m["close_cg"])) * 10000.0)

        # Z-score spike agreement (Z > 1.75 & Z > 2.0 on SHORT liq!)
        z_cg = fast_posmed_z(cs, 288)
        z_s3 = fast_posmed_z(ss, 288)
        ok_z = np.isfinite(z_cg) & np.isfinite(z_s3)
        z_rho_s = safe_spearman(z_cg[ok_z], z_s3[ok_z]) if ok_z.sum() > 30 else float("nan")
        z_r_s = safe_pearson(z_cg[ok_z], z_s3[ok_z]) if ok_z.sum() > 30 else float("nan")
        sp_cg = ok_z & (z_cg > 1.75)
        sp_s3 = ok_z & (z_s3 > 1.75)
        tp = int((sp_cg & sp_s3).sum())
        prec_175 = tp / max(1, int(sp_s3.sum()))
        rec_175 = tp / max(1, int(sp_cg.sum()))
        f1_175 = 2 * prec_175 * rec_175 / max(1e-9, prec_175 + rec_175)

        sp_cg2 = ok_z & (z_cg > 2.0)
        sp_s32 = ok_z & (z_s3 > 2.0)
        tp2 = int((sp_cg2 & sp_s32).sum())
        rec_200 = tp2 / max(1, int(sp_cg2.sum()))
        prec_200 = tp2 / max(1, int(sp_s32.sum()))

        # Exchange shares in S3 (total)
        tot_s3 = max(1.0, float(np.sum(st)))
        bn_sh = float(np.sum(m["bn_short_usd"]) + np.sum(m["bn_long_usd"])) / tot_s3
        byb_sh = float(np.sum(m["byb_short_usd"]) + np.sum(m["byb_long_usd"])) / tot_s3
        okx_sh = float(np.sum(m["okx_short_usd"]) + np.sum(m["okx_long_usd"])) / tot_s3

        # Binance-only vs CG ratio (in case CG counts other venues!)
        rows.append({
            "sym": sym, "n_bars": len(m), "best_lag": best_lag,
            "px_med_bp": px_diff_bp,
            "rho_t": rho_t, "rho_s": rho_s, "rho_l": rho_l,
            "pr_raw_t": pr_raw_t, "pr_log_s": pr_log_s, "pr_log_l": pr_log_l,
            "sum_r_t": sum_r_t, "sum_r_s": sum_r_s, "sum_r_l": sum_r_l,
            "med_r_t": med_r_t, "p10_r": p10_r_t, "p90_r": p90_r_t,
            "z_rho_s": z_rho_s, "z_r_s": z_r_s,
            "cg_n175": int(sp_cg.sum()), "s3_n175": int(sp_s3.sum()),
            "prec175": prec_175, "rec175": rec_175, "f1_175": f1_175,
            "prec200": prec_200, "rec200": rec_200,
            "bn_sh": bn_sh, "byb_sh": byb_sh, "okx_sh": okx_sh,
            "cg_tot_M": float(np.sum(ct) / 1e6), "s3_tot_M": float(np.sum(st) / 1e6),
        })

    df = pd.DataFrame(rows).sort_values("rho_t", ascending=False)
    print(f"=== TASK 1: 30m COINGLASS (90d) vs CRYPTOHFT S3 LIQUIDATION PARITY ({len(df)}/48 assets) ===")
    if cg_missing:
        print("Missing in coinglass_real_90d:", cg_missing)
    print("\n--- LAG ALIGNMENT CHECK (median Spearman rho_total across 48 assets; lag=0 must win!) ---")
    for lag in (-2, -1, 0, 1, 2):
        print(f"  lag={lag:+d} ({lag*30:+3d}m): median_rho={np.nanmedian(lag_totals[lag]):.4f}  mean_rho={np.nanmean(lag_totals[lag]):.4f}")
    print(f"  assets with best_lag==0: {int((df['best_lag']==0).sum())}/{len(df)}")

    print("\n--- SUMMARY ACROSS ALL MATCHED ASSETS ---")
    for col, lbl in [
        ("px_med_bp", "Close price diff (med bp)"),
        ("rho_t", "Spearman rho TOTAL"),
        ("rho_s", "Spearman rho SHORT"),
        ("rho_l", "Spearman rho LONG"),
        ("pr_raw_t", "Pearson r raw TOTAL"),
        ("pr_log_s", "Pearson r log1p SHORT"),
        ("pr_log_l", "Pearson r log1p LONG"),
        ("sum_r_t", "Sum ratio S3/CG TOTAL"),
        ("sum_r_s", "Sum ratio S3/CG SHORT"),
        ("sum_r_l", "Sum ratio S3/CG LONG"),
        ("med_r_t", "Median bar ratio S3/CG"),
        ("z_rho_s", "Short Z-score Spearman rho"),
        ("z_r_s", "Short Z-score Pearson r"),
        ("prec175", "Z>1.75 spike Precision"),
        ("rec175", "Z>1.75 spike Recall"),
        ("f1_175", "Z>1.75 spike F1"),
        ("prec200", "Z>2.00 spike Precision"),
        ("rec200", "Z>2.00 spike Recall"),
    ]:
        v = df[col].dropna()
        print(f"  {lbl:28s}: med={v.median():.4f} | p10={v.quantile(0.10):.4f} | p90={v.quantile(0.90):.4f} | min={v.min():.4f} | max={v.max():.4f}")

    print("\n--- TOP 10 BEST MATCH ---")
    print(df.head(10)[["sym", "n_bars", "best_lag", "rho_t", "pr_raw_t", "sum_r_t", "med_r_t", "z_r_s", "f1_175", "cg_tot_M", "s3_tot_M"]].to_string(index=False))

    print("\n--- BOTTOM 12 WORST MATCH (diagnose why!) ---")
    print(df.tail(12)[["sym", "n_bars", "best_lag", "rho_t", "pr_raw_t", "sum_r_t", "med_r_t", "z_r_s", "f1_175", "bn_sh", "byb_sh", "okx_sh", "cg_tot_M", "s3_tot_M"]].to_string(index=False))

    # Check exact timestamp check on BTC sample spikes
    print("\n--- BTC 5 LARGEST SHORT-LIQ BARS (CG vs S3 exact dollar match) ---")
    b_cg = pd.read_parquet(CG_DIR / "BTC_m30.parquet")
    b_s3 = pd.read_parquet(S3_DIR / "BTC_m30.parquet")
    bm = b_cg.merge(b_s3, on="ts", suffixes=("_cg", "_s3")).sort_values("short_liq_usd_cg", ascending=False).head(8)
    for _, r in bm.iterrows():
        dt = pd.to_datetime(int(r["ts"]), unit="s", utc=True).strftime("%Y-%m-%d %H:%M")
        ratio = r["short_liq_usd_s3"] / max(1.0, r["short_liq_usd_cg"])
        print(f"  {dt}Z | CG=${r['short_liq_usd_cg']/1e6:6.2f}M | S3=${r['short_liq_usd_s3']/1e6:6.2f}M (r={ratio:.2f}) | BN=${r['bn_short_usd']/1e6:5.2f} BYB=${r['byb_short_usd']/1e6:5.2f} OKX=${r['okx_short_usd']/1e6:5.2f} BG=${r['bg_short_usd']/1e6:5.2f} AST=${r['ast_short_usd']/1e6:5.2f}")

    # Also check terminal_liq_dump/30M if it has cg_short_liq_usd populated!
    if (TD_DIR / "BTC.parquet").exists():
        td = pd.read_parquet(TD_DIR / "BTC.parquet", columns=["ts", "short_liq_usd", "cg_short_liq_usd", "liq_source"])
        print("\n--- terminal_liq_dump/30M/BTC.parquet ---")
        print("  rows=", len(td), "liq_source counts=", td["liq_source"].value_counts().to_dict())
        nn = td["cg_short_liq_usd"].notna().sum()
        print("  cg_short_liq_usd non-null=", nn)

    out_csv = REPO / "research" / "cg_vs_s3_30m_parity_48.csv"
    df.to_csv(out_csv, index=False)
    print(f"\nSaved full table -> {out_csv}")


if __name__ == "__main__":
    main()

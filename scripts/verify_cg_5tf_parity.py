"""Bar-by-bar 5-Timeframe (5M, 15M, 30M, 1H, 4H) Parity Audit: Materialized Multi-TF Parquets vs Live CoinGlass API."""
from __future__ import annotations

import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.rea_reversal_70wr_lab import fast_posmed_z
from scripts.cg_legend_cdp_pull import (
    fetch_coinglass_series,
    parse_aggregated_liq_rows,
    parse_legend_kline_rows,
    parse_ohlc_metric_rows,
)

OUT_ROOT = REPO_ROOT / "historical_data" / "cryptohft_agg_liq"
TFS = [
    ("5M",  "m5",  288),
    ("15M", "m15", 288),
    ("30M", "m30", 288),
    ("1H",  "h1",  144),
    ("4H",  "h4",  36),
]


def main() -> None:
    syms = sys.argv[1:] if len(sys.argv) > 1 else ["BTC", "ETH", "SOL", "XRP", "XAU"]
    print("=== 5-TIMEFRAME PARITY AUDIT: COINGLASS (#kline, #aggregated_liq_kline, Binance #usd#oi_kline) vs CRYPTOHFT PARQUETS ===", flush=True)
    for sym in syms:
        pair = f"Binance_{sym}USDT"
        print(f"\n--- {sym} ({pair}) [30d S3-backed overlap window] ---", flush=True)
        print(f"  {'TF':3s} | {'N_ov':>4} {'Window (UTC)':33s} | {'max|dCl|':>10} {'OI_diff%':>8} | {'S_r':>6} {'L_r':>6} {'S_sumRatio':>10} {'L_sumRatio':>10} | {'Z>1.5 Agr':>9}", flush=True)
        print("  " + "-" * 114, flush=True)
        min_liq_ts = int(pd.Timestamp("2026-11-26T00:00:00Z").timestamp())
        for tf_dir, cg_itv, z_win in TFS:
            pq_path = OUT_ROOT / tf_dir / f"{sym}.parquet"
            if not pq_path.exists():
                print(f"  {tf_dir:3s} | MISSING {pq_path}", flush=True)
                continue
            df = pd.read_parquet(pq_path, columns=["ts", "close", "qvol", "short_liq_usd", "long_liq_usd", "oi_usd"])
            kl = parse_legend_kline_rows(fetch_coinglass_series(f"{pair}#kline", cg_itv, pages=2, sleep_sec=0.15))
            lq = parse_aggregated_liq_rows(fetch_coinglass_series(f"{pair}#aggregated_liq_kline", cg_itv, pages=2, sleep_sec=0.15))
            oi = parse_ohlc_metric_rows(fetch_coinglass_series(f"{pair}#usd#oi_kline", cg_itv, pages=1, sleep_sec=0.15), "oi")
            if kl.empty or lq.empty:
                print(f"  {tf_dir:3s} | CoinGlass returned empty kl={len(kl)} lq={len(lq)}", flush=True)
                continue
            cg = kl[["ts", "c"]].rename(columns={"c": "cg_cl"}).merge(
                lq.rename(columns={"short_liq_usd": "cg_s", "long_liq_usd": "cg_l"}), on="ts", how="inner"
            )
            if not oi.empty:
                cg = cg.merge(oi[["ts", "oi_c"]].rename(columns={"oi_c": "cg_oi"}), on="ts", how="left")
            if cg["ts"].max() > 1e12:
                cg["ts"] = (cg["ts"] // 1000).astype("int64")

            df["chd_sz"] = fast_posmed_z(df["short_liq_usd"].to_numpy(float), z_win)
            df["chd_lz"] = fast_posmed_z(df["long_liq_usd"].to_numpy(float), z_win)
            cg["cg_sz"] = fast_posmed_z(cg["cg_s"].to_numpy(float), min(z_win, max(12, len(cg) // 3)))
            cg["cg_lz"] = fast_posmed_z(cg["cg_l"].to_numpy(float), min(z_win, max(12, len(cg) // 3)))

            m = df.merge(cg, on="ts", how="inner")
            if len(m) > 5:
                m = m[(m["ts"] >= min_liq_ts) & (m["ts"] <= int(df["ts"].max()) - 3600) & ((m["short_liq_usd"] + m["long_liq_usd"] > 0) | (m["cg_s"] + m["cg_l"] > 0))].copy()
            if len(m) < 5:
                print(f"  {tf_dir:3s} | overlap<{5} ({len(m)} rows)", flush=True)
                continue

            t0 = pd.Timestamp(int(m["ts"].min()), unit="s", tz="UTC").strftime("%m-%d %H:%M")
            t1 = pd.Timestamp(int(m["ts"].max()), unit="s", tz="UTC").strftime("%m-%d %H:%M")
            dcl = float(np.nanmax(np.abs(m["close"] - m["cg_cl"])))
            oi_m = m.dropna(subset=["oi_usd", "cg_oi"])
            oi_diff = float(np.median(np.abs(oi_m["oi_usd"] - oi_m["cg_oi"]) / np.maximum(1.0, oi_m["cg_oi"])) * 100.0) if len(oi_m) else float("nan")
            sr = float(m["short_liq_usd"].corr(m["cg_s"]))
            lr = float(m["long_liq_usd"].corr(m["cg_l"]))
            s_rat = float(m["short_liq_usd"].sum() / max(1.0, m["cg_s"].sum()))
            l_rat = float(m["long_liq_usd"].sum() / max(1.0, m["cg_l"].sum()))
            spk_cg = (m["cg_sz"] > 1.5) | (m["cg_lz"] > 1.5)
            spk_chd = (m["chd_sz"] > 1.5) | (m["chd_lz"] > 1.5)
            agr = 100.0 * float((spk_cg & spk_chd).sum() / max(1, int(spk_cg.sum()))) if int(spk_cg.sum()) else float("nan")
            oi_s = f"{oi_diff:7.3f}%" if np.isfinite(oi_diff) else "     N/A"
            agr_s = f"{agr:8.1f}%" if np.isfinite(agr) else "      N/A"
            print(f"  {tf_dir:3s} | {len(m):4d} {t0}..{t1:>11s} | {dcl:10.4f} {oi_s:>8s} | {sr:6.3f} {lr:6.3f} {s_rat:9.2f}x {l_rat:9.2f}x | {agr_s:>9s}", flush=True)


if __name__ == "__main__":
    main()

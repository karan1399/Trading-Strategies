"""Non-Destructive, Atomic, 542-Day Real-Data Enricher for `historical_data/cryptohft_agg_liq/{SYM}_m30.parquet`.

Preserves all existing 20 columns (OHLCV, 5-exchange liquidations, ex_count, fund_bp) and joins real 30m columns:
  1. Binance Futures REST (full range, all 48 symbols where listed):
       fut_bv_usd, fut_sv_usd, fut_delta_usd, fut_trades, mark_close,
       prem_open_bp, prem_high_bp, prem_low_bp, prem_close_bp
  2. Binance Spot REST (full range, all crypto symbols with USDT Spot pair):
       spot_open, spot_high, spot_low, spot_close, spot_qvol,
       spot_bv_usd, spot_sv_usd, spot_delta_usd, spot_trades, basis_bp
  3. Local BF_M5 (2021-12 .. 2026-12-05, 22 overlap assets; filled post-Dec-05 from context/):
       oi_coin, oi_usd, top_ls, global_ls, taker_ls
  4. Local BF_15M Footprint (2021-01 .. 2026-12-04, 22 overlap assets, rolled onto 30m bar):
       fp_poc, fp_val, fp_vah, fp_poc_pos, fp_imb_net, fp_zero_top, fp_zero_bot,
       fp_div_s, fp_sdiv_s, fp_abs_s, fp_trap_s, fp_exh_s,
       fp_div_b, fp_sdiv_b, fp_abs_b, fp_trap_b, fp_exh_b,
       fp_vpin_rk, fp_avg_sz_rk, fp_cvd_z24
  5. Local Deribit DVOL (1h causal backward asof onto closed 30m bar):
       btc_dvol_c, btc_dvol_chg4, btc_dvol_z7d, eth_dvol_c
  6. Local CoinGlass Multi-Exchange Spot/Futures Delta (30 assets, 2026-09-22..2026-12-21, parity check):
       cg_spot_delta_usd, cg_fut_delta_usd

Idempotent & atomic (`.parquet.tmp` -> `.replace`). Missing upstream markets stay NaN (zero synthetic values).
"""
from __future__ import annotations

import argparse
import concurrent.futures
import glob
import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

REPO = Path(__file__).resolve().parents[1]
CG_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
CTX_DIR = CG_DIR / "context"
SD_DIR = REPO / "historical_data" / "coinglass_spot_delta"
BFM5_DIR = REPO / "historical_data" / "binance_footprint" / "raw" / "metrics_5m" / "full"
BF15_DIR = REPO / "historical_data" / "binance_footprint" / "15M"
OPTS_DIR = REPO / "historical_data" / "options"
MANIFEST_OUT = CG_DIR / "_enriched_manifest.json"

FAPI = "https://fapi.binance.com"
SAPI = "https://api.binance.com"
BAR_SEC = 1800

_RATE_LOCK = threading.Lock()
_LAST_FAPI = 0.0
_LAST_SAPI = 0.0
_BAN_UNTIL = 0.0


def _paced_get(sess: requests.Session, base: str, path: str, params: dict[str, Any], min_gap: float = 0.0) -> Any:
    global _LAST_FAPI, _LAST_SAPI, _BAN_UNTIL
    is_fapi = base == FAPI
    gap = min_gap if min_gap > 0 else (0.28 if is_fapi else 0.12)
    for att in range(6):
        now = time.monotonic()
        if now < _BAN_UNTIL:
            time.sleep(max(1.0, _BAN_UNTIL - now))
        with _RATE_LOCK:
            last = _LAST_FAPI if is_fapi else _LAST_SAPI
            wait = gap - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
            if is_fapi:
                _LAST_FAPI = time.monotonic()
            else:
                _LAST_SAPI = time.monotonic()
        try:
            r = sess.get(f"{base}{path}", params=params, timeout=18)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (400, 404):
                return None  # symbol not listed or bad pair
            if r.status_code in (429, 418, 502, 503, 504):
                ra = r.headers.get("Retry-After")
                slp = float(ra) if (ra and ra.isdigit()) else min(60.0, 3.0 * (att + 1))
                if r.status_code in (429, 418):
                    with _RATE_LOCK:
                        _BAN_UNTIL = max(_BAN_UNTIL, time.monotonic() + slp)
                time.sleep(slp)
                continue
            return None
        except Exception:
            if att == 5:
                return None
            time.sleep(1.5 * (att + 1))
    return None


def _page_klines(sess: requests.Session, base: str, path: str, symbol: str, start_ms: int, end_ms: int, kind: str) -> pd.DataFrame:
    rows = []
    cur = start_ms
    limit = 1500 if base == FAPI else 1000
    while cur < end_ms:
        arr = _paced_get(sess, base, path, {"symbol": symbol, "interval": "30m", "startTime": cur, "endTime": end_ms, "limit": limit})
        if not isinstance(arr, list) or not arr:
            break
        for k in arr:
            ts = int(k[0]) // 1000
            if kind == "fut":
                qv = float(k[7]); bv = float(k[10]); sv = max(0.0, qv - bv)
                rows.append((ts, bv, sv, bv - sv, int(k[8])))
            elif kind == "spot":
                qv = float(k[7]); bv = float(k[10]); sv = max(0.0, qv - bv)
                rows.append((ts, float(k[1]), float(k[2]), float(k[3]), float(k[4]), qv, bv, sv, bv - sv, int(k[8])))
            elif kind == "mark":
                rows.append((ts, float(k[4])))
            elif kind == "prem":
                rows.append((ts, float(k[1]) * 10000.0, float(k[2]) * 10000.0, float(k[3]) * 10000.0, float(k[4]) * 10000.0))
        lt = int(arr[-1][0])
        if lt <= cur:
            break
        cur = lt + BAR_SEC * 1000
    cols_map = {
        "fut": ["ts", "fut_bv_usd", "fut_sv_usd", "fut_delta_usd", "fut_trades"],
        "spot": ["ts", "spot_open", "spot_high", "spot_low", "spot_close", "spot_qvol", "spot_bv_usd", "spot_sv_usd", "spot_delta_usd", "spot_trades"],
        "mark": ["ts", "mark_close"],
        "prem": ["ts", "prem_open_bp", "prem_high_bp", "prem_low_bp", "prem_close_bp"],
    }
    cols = cols_map[kind]
    return pd.DataFrame(rows, columns=cols).drop_duplicates("ts", keep="last") if rows else pd.DataFrame(columns=cols)


def _load_dvol_table() -> pd.DataFrame:
    out = None
    for fname, pfx in [("btc_dvol_1h_dense.parquet", "btc_dvol"), ("eth_dvol_1h_dense.parquet", "eth_dvol")]:
        fp = OPTS_DIR / fname
        if not fp.exists():
            fp = OPTS_DIR / fname.replace("_dense", "")
        if not fp.exists():
            continue
        d = pd.read_parquet(fp).copy()
        ts_col = "close_ts" if "close_ts" in d.columns else "ts"
        tvals = pd.to_numeric(d[ts_col], errors="coerce")
        if tvals.max() > 1e12:
            tvals = tvals // 1000
        d["_dts"] = tvals.astype("int64")
        cols = {"_dts": "_dts"}
        if "dvol_c" in d.columns:
            cols["dvol_c"] = f"{pfx}_c"
        if pfx == "btc_dvol":
            for k in ("dvol_chg4", "dvol_z7d"):
                if k in d.columns:
                    cols[k] = f"btc_{k}"
        sub = d[list(cols.keys())].rename(columns=cols).dropna(subset=["_dts"]).drop_duplicates("_dts", keep="last").sort_values("_dts")
        out = sub if out is None else pd.merge_asof(out, sub, on="_dts", direction="backward")
    return out if out is not None else pd.DataFrame(columns=["_dts"])


def _fetch_binance_spot_symbols() -> set[str]:
    try:
        r = requests.get(f"{SAPI}/api/v3/exchangeInfo", timeout=15)
        if r.status_code == 200:
            data = r.json().get("symbols") or []
            return {str(s["symbol"]).upper() for s in data if s.get("quoteAsset") == "USDT"}
    except Exception:
        pass
    return set()


def _enrich_one(
    sym: str,
    spot_pairs: set[str],
    dvol_df: pd.DataFrame,
    *,
    force: bool = False,
) -> dict[str, Any]:
    fp = CG_DIR / f"{sym}_m30.parquet"
    if not fp.exists():
        return {"sym": sym, "ok": False, "err": "missing"}
    df = pd.read_parquet(fp).sort_values("ts").drop_duplicates("ts", keep="last").reset_index(drop=True)
    if len(df) == 0:
        return {"sym": sym, "ok": False, "err": "empty"}

    t_min = int(df["ts"].min())
    t_max = int(df["ts"].max())
    # Skip expensive REST pull if already enriched >= 98% on fut_delta_usd & spot_delta_usd (if spot listed)
    pair = f"{sym}USDT"
    has_spot_market = pair in spot_pairs
    need_fut = force or ("fut_delta_usd" not in df.columns) or (df["fut_delta_usd"].notna().mean() < 0.98)
    need_prem = force or ("prem_close_bp" not in df.columns) or (df["prem_close_bp"].notna().mean() < 0.98)
    need_spot = has_spot_market and (force or ("spot_delta_usd" not in df.columns) or (df["spot_delta_usd"].notna().mean() < 0.95))

    sess = requests.Session()
    start_ms = t_min * 1000
    end_ms = (t_max + BAR_SEC) * 1000

    # Helper to left-update columns cleanly without duplicate _x/_y suffixes
    def _merge_update(base: pd.DataFrame, add: pd.DataFrame) -> pd.DataFrame:
        if add is None or len(add) == 0:
            return base
        add = add.drop_duplicates("ts", keep="last")
        add_cols = [c for c in add.columns if c != "ts"]
        tmp = base.merge(add, on="ts", how="left", suffixes=("", "__new"))
        for c in add_cols:
            nc = f"{c}__new"
            if nc in tmp.columns:
                tmp[c] = tmp[nc].combine_first(tmp[c]) if not force else tmp[nc].combine_first(tmp[c])
                tmp = tmp.drop(columns=[nc])
        return tmp

    if need_fut:
        fut = _page_klines(sess, FAPI, "/fapi/v1/klines", pair, start_ms, end_ms, "fut")
        df = _merge_update(df, fut)
    if need_prem:
        mk = _page_klines(sess, FAPI, "/fapi/v1/markPriceKlines", pair, start_ms, end_ms, "mark")
        pr = _page_klines(sess, FAPI, "/fapi/v1/premiumIndexKlines", pair, start_ms, end_ms, "prem")
        df = _merge_update(df, mk)
        df = _merge_update(df, pr)
    if need_spot:
        sp = _page_klines(sess, SAPI, "/api/v3/klines", pair, start_ms, end_ms, "spot")
        df = _merge_update(df, sp)

    # Basis bp strictly where both futures close and spot close exist
    if "spot_close" in df.columns:
        df["basis_bp"] = np.where((df["spot_close"] > 0) & (df["close"] > 0), (df["close"] / df["spot_close"] - 1.0) * 10000.0, np.nan)
    elif "basis_bp" not in df.columns:
        df["basis_bp"] = np.nan

    # Join Local BF_M5 (2021-12 .. 2026-12-05: 522d real OI + top_ls + global_ls + taker_ls!)
    bm5_p = BFM5_DIR / f"{sym}USDT_metrics_5m_full.parquet"
    if bm5_p.exists():
        bm = pd.read_parquet(bm5_p).sort_values("ts").drop_duplicates("ts", keep="last")
        bm = bm[(bm["ts"] >= t_min) & (bm["ts"] <= t_max + BAR_SEC)]
        if len(bm):
            bm["ts"] = (bm["ts"].to_numpy(np.int64) // BAR_SEC) * BAR_SEC
            gm = bm.groupby("ts", as_index=False).agg(
                oi_coin=("oi_coin", "last"),
                oi_usd=("oi_usd", "last"),
                top_ls=("top_ls", "last"),
                global_ls=("global_ls", "last"),
                taker_ls=("taker_ls", "last"),
            )
            df = _merge_update(df, gm)

    # Fill any post-Dec-05 recent rows from context/{SYM}_ctx_m30.parquet (non-overlapping fill only)
    ctx_p = CTX_DIR / f"{sym}_ctx_m30.parquet"
    if ctx_p.exists():
        cx = pd.read_parquet(ctx_p).sort_values("ts").drop_duplicates("ts", keep="last")
        use_c = [c for c in ("ts", "oi_coin", "oi_usd", "top_ls", "global_ls", "taker_ls", "mark_close", "prem_close_bp", "fut_bv_usd", "fut_sv_usd", "fut_delta_usd", "fund_bp") if c in cx.columns]
        if len(use_c) > 1:
            cxs = cx[use_c].copy()
            tmp = df.merge(cxs, on="ts", how="left", suffixes=("", "__cx"))
            for c in use_c:
                if c == "ts":
                    continue
                nc = f"{c}__cx"
                if nc in tmp.columns:
                    tmp[c] = tmp[c].combine_first(tmp[nc])
                    tmp = tmp.drop(columns=[nc])
                elif c not in df.columns:
                    tmp[c] = tmp[c]
            df = tmp

    # Join Local BF_15M Footprint (rolled strictly onto its 30m bucket)
    b15_p = BF15_DIR / f"{sym}USDT.parquet"
    if b15_p.exists():
        b15 = pd.read_parquet(b15_p).sort_values("ts").drop_duplicates("ts", keep="last")
        b15 = b15[(b15["ts"] >= t_min) & (b15["ts"] <= t_max + BAR_SEC)].copy()
        if len(b15):
            b15["ts"] = (b15["ts"].to_numpy(np.int64) // BAR_SEC) * BAR_SEC
            b15["fp_poc_pos"] = (b15["poc"] - b15["l"]) / np.maximum(1e-9, b15["h"] - b15["l"])
            b15["fp_imb_net"] = b15["buy_imb"].astype(float) - b15["sell_imb"].astype(float)
            agg_kw: dict[str, tuple[str, str]] = {
                "fp_poc": ("poc", "last"),
                "fp_val": ("val", "last"),
                "fp_vah": ("vah", "last"),
                "fp_poc_pos": ("fp_poc_pos", "last"),
                "fp_imb_net": ("fp_imb_net", "sum"),
                "fp_zero_top": ("zero_top", "max"),
                "fp_zero_bot": ("zero_bot", "max"),
                "fp_div_s": ("cg_div_s", "max"),
                "fp_sdiv_s": ("cg_sdiv_s", "max"),
                "fp_abs_s": ("cg_abs_s", "max"),
                "fp_trap_s": ("cg_trap_s", "max"),
                "fp_exh_s": ("cg_exh_s", "max"),
                "fp_div_b": ("cg_div_b", "max"),
                "fp_sdiv_b": ("cg_sdiv_b", "max"),
                "fp_abs_b": ("cg_abs_b", "max"),
                "fp_trap_b": ("cg_trap_b", "max"),
                "fp_exh_b": ("cg_exh_b", "max"),
                "fp_vpin_rk": ("vpin_rank", "last"),
                "fp_avg_sz_rk": ("avg_sz_rk", "last"),
                "fp_cvd_z24": ("cvd_z24", "last"),
            }
            valid_kw = {k: v for k, v in agg_kw.items() if v[0] in b15.columns}
            if valid_kw:
                g15 = b15.groupby("ts", as_index=False).agg(**valid_kw)
                df = _merge_update(df, g15)

    # Join Local CoinGlass Multi-Exchange Spot/Futures Delta (for parity verification!)
    sd_p = SD_DIR / f"{sym}_m30.parquet"
    if sd_p.exists():
        sd = pd.read_parquet(sd_p)
        scols = [c for c in ("ts", "spot_delta_usd", "fut_delta_usd") if c in sd.columns]
        if len(scols) > 1:
            sd = sd[scols].rename(columns={"spot_delta_usd": "cg_spot_delta_usd", "fut_delta_usd": "cg_fut_delta_usd"})
            df = _merge_update(df, sd)

    # Join Causal Deribit DVOL (backward asof onto bar open ts)
    if len(dvol_df):
        for dc in [c for c in dvol_df.columns if c != "_dts" and c in df.columns]:
            df = df.drop(columns=[dc])
        df = pd.merge_asof(df.sort_values("ts"), dvol_df, left_on="ts", right_on="_dts", direction="backward").drop(columns=["_dts"])

    df = df.sort_values("ts").drop_duplicates("ts", keep="last").reset_index(drop=True)
    tmp_out = fp.with_suffix(".parquet.tmp")
    df.to_parquet(tmp_out, index=False)
    tmp_out.replace(fp)

    def _cov(col: str) -> float:
        return round(100.0 * float(df[col].notna().mean()), 1) if col in df.columns and len(df) else 0.0

    # Check parity vs CoinGlass multi-ex spot delta where both exist
    sp_corr = None
    if "spot_delta_usd" in df.columns and "cg_spot_delta_usd" in df.columns:
        ov = df[["spot_delta_usd", "cg_spot_delta_usd"]].dropna()
        if len(ov) >= 50:
            sp_corr = round(float(ov["spot_delta_usd"].corr(ov["cg_spot_delta_usd"], method="spearman")), 3)

    return {
        "sym": sym,
        "ok": True,
        "rows": int(len(df)),
        "cols": int(len(df.columns)),
        "has_spot": has_spot_market,
        "cov_fut_d": _cov("fut_delta_usd"),
        "cov_prem": _cov("prem_close_bp"),
        "cov_spot_d": _cov("spot_delta_usd"),
        "cov_oi": _cov("oi_usd"),
        "cov_fp": _cov("fp_poc_pos"),
        "cov_dvol": _cov("btc_dvol_c"),
        "sp_cg_rho": sp_corr,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--syms", default="", help="Optional comma-separated subset")
    args = ap.parse_args()

    t0 = time.monotonic()
    all_syms = sorted(Path(p).name.replace("_m30.parquet", "") for p in glob.glob(str(CG_DIR / "*_m30.parquet")))
    syms = [s.strip().upper() for s in args.syms.split(",") if s.strip()] if args.syms else all_syms
    spot_pairs = _fetch_binance_spot_symbols()
    dvol_df = _load_dvol_table()
    print(f"[ENRICH] target={len(syms)} assets | binance_spot_usdt_pairs={len(spot_pairs)} | dvol_rows={len(dvol_df)} | workers={args.workers}", flush=True)

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(_enrich_one, s, spot_pairs, dvol_df, force=args.force): s for s in syms}
        for done, fut in enumerate(concurrent.futures.as_completed(futs), 1):
            res = fut.result()
            results.append(res)
            print(
                f"  [{done:2d}/{len(syms)}] {res['sym']:6s} ok={res['ok']} rows={res.get('rows',0):5d} cols={res.get('cols',0):2d} "
                f"futD={res.get('cov_fut_d',0):5.1f}% prem={res.get('cov_prem',0):5.1f}% spotD={res.get('cov_spot_d',0):5.1f}% "
                f"OI={res.get('cov_oi',0):5.1f}% FP={res.get('cov_fp',0):5.1f}% cgRho={res.get('sp_cg_rho')}",
                flush=True,
            )

    manifest = {
        "updated_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_sec": round(time.monotonic() - t0, 1),
        "total": len(results),
        "ok": sum(1 for r in results if r["ok"]),
        "spot_enriched": sum(1 for r in results if r.get("cov_spot_d", 0) > 80.0),
        "oi_fp_enriched": sum(1 for r in results if r.get("cov_oi", 0) > 80.0),
        "assets": sorted(results, key=lambda x: x["sym"]),
    }
    MANIFEST_OUT.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"[ENRICH_DONE] {manifest['ok']}/{manifest['total']} ok | spot>80%={manifest['spot_enriched']} | oi>80%={manifest['oi_fp_enriched']} in {manifest['elapsed_sec']}s -> {MANIFEST_OUT}", flush=True)


if __name__ == "__main__":
    main()

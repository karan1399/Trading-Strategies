#!/usr/bin/env python3
"""Build fast cached 407-asset microstructure & multi-TF matrix for overnight HF research."""
from __future__ import annotations

import concurrent.futures
import json
import pickle
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.goal_opt_all4_multiclass import _dist_ema, _dist_sma, _resample_from_1h
from research.goal_revisit_all_ideas_multidim import compute_weekly_vwap_z
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import compute_utc_vwap_z
from research.test_l5_all404_mtf import _prep_tl, _resample_1d

DATA_ROOT = REPO / "historical_data" / "cryptohft_agg_liq"
UNI_PATH = DATA_ROOT / "universe.json"
OUT_PKL = REPO / "research" / "_hf_cache_407.pkl"

EXTRA_COLS = (
    "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "basis_bp",
    "fund_bp", "short_liq_usd", "long_liq_usd", "bn_short_usd", "bn_long_usd",
    "top_ls", "global_ls", "taker_ls", "ex_count", "oi_usd",
)


def _bb_width_pct(cl: np.ndarray, win: int = 20, rank_win: int = 120) -> np.ndarray:
    s = pd.Series(cl)
    ma = s.rolling(win, min_periods=win // 2).mean()
    sd = s.rolling(win, min_periods=win // 2).std()
    bbw = (4.0 * sd / ma.replace(0, np.nan)).to_numpy(float)
    pct = pd.Series(bbw).rolling(rank_win, min_periods=max(20, rank_win // 3)).rank(pct=True).to_numpy(float)
    return pct * 100.0


def _atr_pct(atr: np.ndarray, cl: np.ndarray, rank_win: int = 120) -> np.ndarray:
    natr = atr / np.maximum(1e-12, cl)
    pct = pd.Series(natr).rolling(rank_win, min_periods=max(20, rank_win // 3)).rank(pct=True).to_numpy(float)
    return pct * 100.0


def _ema_slope_pct(cl: np.ndarray, span: int = 233, look: int = 6) -> np.ndarray:
    e = pd.Series(cl).ewm(span=span, adjust=False).mean().to_numpy(float)
    ep = np.roll(e, look)
    ep[:look] = np.nan
    return (e / np.maximum(1e-12, ep) - 1.0) * 100.0


def _prep_frame(df: pd.DataFrame, sec: int, ma_specs: dict[str, tuple[str, int]], ac: str, src: str) -> dict[str, Any]:
    for col in EXTRA_COLS:
        if col not in df.columns:
            df[col] = np.nan if col in ("oi_usd", "top_ls", "global_ls", "taker_ls", "basis_bp", "prem_close_bp") else 0.0
    ts = df["ts"].to_numpy(np.int64)
    op = df["open"].to_numpy(float)
    hi = df["high"].to_numpy(float)
    lo = df["low"].to_numpy(float)
    cl = df["close"].to_numpy(float)
    qv = np.nan_to_num(df["qvol"].to_numpy(float), nan=0.0)
    slq = np.nan_to_num(df["short_liq_usd"].to_numpy(float), nan=0.0)
    llq = np.nan_to_num(df["long_liq_usd"].to_numpy(float), nan=0.0)
    bns = np.nan_to_num(df["bn_short_usd"].to_numpy(float), nan=0.0)
    bnl = np.nan_to_num(df["bn_long_usd"].to_numpy(float), nan=0.0)
    exc = np.nan_to_num(df["ex_count"].to_numpy(float), nan=0.0)
    fd = np.nan_to_num(df["fut_delta_usd"].to_numpy(float), nan=0.0)
    sd = np.nan_to_num(df["spot_delta_usd"].to_numpy(float), nan=0.0)
    sqv = np.nan_to_num(df["spot_qvol"].to_numpy(float), nan=0.0)
    fbp = np.nan_to_num(df["fund_bp"].to_numpy(float), nan=0.0)
    prem = df["prem_close_bp"].to_numpy(float)
    basis = df["basis_bp"].to_numpy(float)
    oi = df["oi_usd"].to_numpy(float)
    top_ls = df["top_ls"].to_numpy(float)
    glob_ls = df["global_ls"].to_numpy(float)
    tak_ls = df["taker_ls"].to_numpy(float)

    n_24h = max(1, 86400 // sec)
    n_4h = max(1, 14400 // sec)
    n_7d = max(4, (7 * 86400) // sec)
    z6 = max(12, (6 * 86400) // sec)

    atr = compute_atr14(hi, lo, cl)
    s_qv = pd.Series(qv)
    qv24 = s_qv.rolling(n_24h, min_periods=max(1, n_24h // 2)).sum().to_numpy(float)
    f7 = (pd.Series(fd).rolling(n_7d, min_periods=max(2, n_7d // 4)).sum()
          / s_qv.rolling(n_7d, min_periods=max(2, n_7d // 4)).sum().replace(0, np.nan)).to_numpy(float) * 100.0
    fd4h = pd.Series(fd).rolling(n_4h, min_periods=max(1, n_4h // 2)).sum().to_numpy(float)
    sd4h = pd.Series(sd).rolling(n_4h, min_periods=max(1, n_4h // 2)).sum().to_numpy(float)
    s_oi = pd.Series(oi)
    oi1d = s_oi.pct_change(n_24h, fill_method=None).to_numpy(float) * 100.0
    oi4h = s_oi.pct_change(n_4h, fill_method=None).to_numpy(float) * 100.0
    oi2h = s_oi.pct_change(max(1, 7200 // sec), fill_method=None).to_numpy(float) * 100.0
    tot_liq = slq + llq
    bn_share = np.where(tot_liq > 0, (bns + bnl) / tot_liq, np.nan)
    prem24 = pd.Series(prem).rolling(n_24h, min_periods=max(1, n_24h // 2)).mean().to_numpy(float)
    fbp24 = pd.Series(fbp).rolling(n_24h, min_periods=max(1, n_24h // 2)).mean().to_numpy(float)
    ls_ratio = np.where((np.isfinite(top_ls)) & (np.isfinite(glob_ls)) & (glob_ls > 0), top_ls / glob_ls, np.nan)

    # RSI14
    dc = np.diff(cl, prepend=cl[0])
    ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
    al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
    rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))

    out = {
        "ac": ac, "src": src, "ts": ts, "op": op.astype(np.float32), "hi": hi.astype(np.float32),
        "lo": lo.astype(np.float32), "cl": cl.astype(np.float32), "qv": qv.astype(np.float32),
        "qvol24": qv24.astype(np.float32), "slq": slq.astype(np.float32), "llq": llq.astype(np.float32),
        "bn_share": bn_share.astype(np.float32), "ex_count": exc.astype(np.float32),
        "fd4h": fd4h.astype(np.float32), "sd4h": sd4h.astype(np.float32),
        "sp_imb1": np.where(sqv > 0, sd / sqv, np.nan).astype(np.float32),
        "fu_imb1": np.where(qv > 0, fd / qv, np.nan).astype(np.float32),
        "prem_c": prem.astype(np.float32), "prem24": prem24.astype(np.float32), "basis_bp": basis.astype(np.float32),
        "fbp": fbp.astype(np.float32), "fbp24": fbp24.astype(np.float32),
        "oi1d": oi1d.astype(np.float32), "oi4h": oi4h.astype(np.float32), "oi2h": oi2h.astype(np.float32),
        "top_ls": top_ls.astype(np.float32), "global_ls": glob_ls.astype(np.float32),
        "taker_ls": tak_ls.astype(np.float32), "ls_ratio": ls_ratio.astype(np.float32),
        "atr": atr.astype(np.float32), "atr_pct": _atr_pct(atr, cl, 120 if sec >= 14400 else 240).astype(np.float32),
        "bbw_pct": _bb_width_pct(cl, 20, 120 if sec >= 14400 else 240).astype(np.float32),
        "sz": fast_posmed_z(slq, z6).astype(np.float32),
        "lz": fast_posmed_z(llq, z6).astype(np.float32),
        "rsi": rsi.astype(np.float32),
        "upw": ((hi - np.maximum(op, cl)) / np.maximum(1e-12, hi - lo)).astype(np.float32),
        "dnw": ((np.minimum(op, cl) - lo) / np.maximum(1e-12, hi - lo)).astype(np.float32),
        "medv20": s_qv.rolling(20, min_periods=8).median().to_numpy(np.float32),
        "f7": f7.astype(np.float32),
        "e233_slp": _ema_slope_pct(cl, 233, 6).astype(np.float32),
        "ma": {nm: (_dist_sma(cl, sp) if kd == "sma" else _dist_ema(cl, sp)).astype(np.float32) for nm, (kd, sp) in ma_specs.items()},
    }
    if sec >= 14400:
        out["v_utc"] = compute_utc_vwap_z(ts, hi, lo, cl, qv)[2].astype(np.float32)
        out["v_wk"] = compute_weekly_vwap_z(ts, hi, lo, cl, qv).astype(np.float32)
    return out


def _resample_extra_from_1h(df1: pd.DataFrame, sec: int) -> pd.DataFrame:
    d = _resample_from_1h(df1, sec)
    # Also carry mean prem_close_bp, mean top_ls/global_ls/taker_ls, max ex_count, sum bn_*
    g = df1["ts"].to_numpy(np.int64) // sec * sec
    tmp = df1.assign(_b=g)
    agg_spec = {}
    for col, fn in (
        ("prem_close_bp", "mean"), ("basis_bp", "mean"), ("top_ls", "last"),
        ("global_ls", "last"), ("taker_ls", "last"), ("bn_short_usd", "sum"),
        ("bn_long_usd", "sum"), ("ex_count", "max"),
    ):
        if col in tmp.columns:
            agg_spec[col] = fn
    if agg_spec:
        ex_df = tmp.groupby("_b", as_index=False).agg(agg_spec).rename(columns={"_b": "ts"})
        d = d.merge(ex_df, on="ts", how="left")
    return d


def _load_one(args: tuple[str, dict[str, Any]]) -> tuple[str, dict[str, Any] | None]:
    sym, meta = args
    ac = str(meta["asset_class"])
    src = str(meta["source"])
    p30 = DATA_ROOT / "30M" / f"{sym}.parquet"
    p1 = DATA_ROOT / "1H" / f"{sym}.parquet"
    p4 = DATA_ROOT / "4H" / f"{sym}.parquet"
    if not (p30.exists() and p1.exists() and p4.exists()):
        return sym, None
    d30 = pd.read_parquet(p30).sort_values("ts").reset_index(drop=True)
    d1 = pd.read_parquet(p1).sort_values("ts").reset_index(drop=True)
    d4 = pd.read_parquet(p4).sort_values("ts").reset_index(drop=True)
    if len(d30) < 120 or len(d4) < 60:
        return sym, None
    d6 = _resample_extra_from_1h(d1, 21600)
    dd = _resample_1d(d4)

    # Trim 30M to needed arrays (save RAM / disk size)
    c30 = _prep_frame(d30, 1800, {"s2200": ("sma", 2200), "e233": ("ema", 233), "e144": ("ema", 144), "e89": ("ema", 89)}, ac, src)
    c1 = _prep_frame(d1, 3600, {"EMA233": ("ema", 233), "EMA144": ("ema", 144), "EMA89": ("ema", 89), "SMA1100": ("sma", 1100)}, ac, src)
    c4 = _prep_frame(d4, 14400, {"SMA275": ("sma", 275), "EMA233": ("ema", 233), "EMA144": ("ema", 144), "EMA89": ("ema", 89)}, ac, src)
    c6 = _prep_frame(d6, 21600, {"SMA183": ("sma", 183), "EMA233": ("ema", 233), "EMA144": ("ema", 144), "EMA89": ("ema", 89)}, ac, src)
    tls = {
        "tl_1h": _prep_tl(d1[["ts", "open", "high", "low", "close"]], 3, 4, 140),
        "tl_4h": _prep_tl(d4[["ts", "open", "high", "low", "close"]], 3, 4, 140),
        "tl_6h": _prep_tl(d6[["ts", "open", "high", "low", "close"]], 3, 4, 120),
        "tl_1d": _prep_tl(dd[["ts", "open", "high", "low", "close"]], 2, 3, 60),
    }
    return sym, {"c30": c30, "c1": c1, "c4": c4, "c6": c6, "tls": tls, "ac": ac}


def main() -> None:
    t0 = time.time()
    uni = json.loads(UNI_PATH.read_text(encoding="utf-8"))["assets"]
    # Load all CRYPTO (252) + COMMODITY/FOREX/major liquid INDEX_EQUITY (all 407)
    targets = sorted(uni.items())
    c30_all, c1_all, c4_all, c6_all, tls_all, ac_map = {}, {}, {}, {}, {}, {}
    print(f"Building cache for {len(targets)} symbols (12 workers)...", flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        for idx, (sym, res) in enumerate(ex.map(_load_one, targets), 1):
            if res is not None:
                c30_all[sym] = res["c30"]
                c1_all[sym] = res["c1"]
                c4_all[sym] = res["c4"]
                c6_all[sym] = res["c6"]
                tls_all[sym] = res["tls"]
                ac_map[sym] = res["ac"]
            if idx % 100 == 0:
                print(f"  {idx}/{len(targets)} done ({time.time()-t0:.1f}s)", flush=True)

    # Cross-sectional 24h market liquidation dominance on 4H grid across top-48 liquid crypto
    btc_ts4 = c4_all["BTC"]["ts"]
    b_idx4 = {int(t): i for i, t in enumerate(btc_ts4)}
    liq_sum_s = np.zeros(len(btc_ts4), dtype=float)
    liq_sum_l = np.zeros(len(btc_ts4), dtype=float)
    cry_liq48 = sorted(
        [s for s in ac_map if ac_map[s] == "CRYPTO"],
        key=lambda s: -float(np.nanmedian(c4_all[s]["qvol24"])),
    )[:48]
    for s in cry_liq48:
        c = c4_all[s]
        sl6 = pd.Series(c["slq"].astype(float)).rolling(6, min_periods=1).sum().to_numpy()
        ll6 = pd.Series(c["llq"].astype(float)).rolling(6, min_periods=1).sum().to_numpy()
        ks = np.searchsorted(btc_ts4, c["ts"], side="left")
        m = (ks < len(btc_ts4)) & (btc_ts4[np.minimum(ks, len(btc_ts4) - 1)] == c["ts"])
        liq_sum_s[ks[m]] += sl6[m]
        liq_sum_l[ks[m]] += ll6[m]
    mkt_imb_4h = np.where((liq_sum_s + liq_sum_l) > 0, (liq_sum_s - liq_sum_l) / (liq_sum_s + liq_sum_l), 0.0).astype(np.float32)

    # Attach BTC indexes
    for cc in (c30_all, c1_all, c4_all, c6_all):
        bts = cc["BTC"]["ts"]
        cc["_b_idx"] = {int(bts[i]): i for i in range(len(bts))}

    payload = {
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "ac_map": ac_map,
        "c30": c30_all,
        "c1": c1_all,
        "c4": c4_all,
        "c6": c6_all,
        "tls": tls_all,
        "mkt_imb_4h": mkt_imb_4h,
        "mkt_imb_4h_ts": btc_ts4,
    }
    with OUT_PKL.open("wb") as f:
        pickle.dump(payload, f, protocol=pickle.HIGHEST_PROTOCOL)
    sz_mb = OUT_PKL.stat().st_size / (1024 * 1024)
    print(f"SAVED {OUT_PKL} ({sz_mb:.1f} MB) in {time.time()-t0:.1f}s | loaded={len(ac_map)}", flush=True)


if __name__ == "__main__":
    main()

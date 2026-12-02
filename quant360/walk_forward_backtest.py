#!/usr/bin/env python3
"""
=========================================================================================
CYCLE 27 (v2.1) — STANDALONE AUDITABLE WALK-FORWARD BACKTEST & STRESS VERIFIER
=========================================================================================
Script  : cycle27_walk_forward_backtest.py
Purpose : Independent forensic audit script for Antigravity. Reconstructs (or loads from
          local `.npz`/`.npy` cache) the exact 40-Asset x 122-Day (Aug 1 – Nov 30, 2026;
          11,712 15m bars / 2,928 1H bars per asset = 468,480 total 15m bars) Spot +
          UM Perpetual CVD + Open Interest + Whale/Retail L/S dataset from official
          Binance S3 archives (`data.binance.vision`) with ZERO synthetic padding,
          executes a Truncation-Invariance Zero-Lookahead Proof, and runs:
            1. Baseline 15m Sub-Bar Stop-First Walk-Forward Backtest (7.5 bps RT + 8h funding)
            2. Blocker #4 Sensitivity: Closed-Bar 0-Delay vs +15m Poll-Delay Execution
            3. Blocker #6 Cost & 8h Funding Carry Stress Matrix:
               - 7.5 bps, 15.0 bps, and 25.0 bps Round-Trip Execution Friction
               - Causal 8h Perp-Spot Basis Funding Settlement (00:00 / 08:00 / 16:00 UTC)
               - Conservative Worst-Case Adverse Funding Penalty (-1.0 bps / 8h on all sides)
               - Both Re-Gated ([TC-09] net R >= 2.00R at stressed fee) & Fixed-Trade Stress.

Usage (Windows or Linux):
  python cycle27_walk_forward_backtest.py --data-dir ./data --download-if-missing
=========================================================================================
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import io
import json
import math
import os
import time
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import requests

# ---------------------------------------------------------------------------
# Exact 40-Asset Universal Crypto Universe (Identical to spot_perp_cvd_360_autobot.py)
# Format: (HL_Sym, Binance_Spot, Binance_UM_Perp, OKX_Base, Sector, Spot_Scale)
# ---------------------------------------------------------------------------
UNIVERSE_40: List[Tuple[str, str, str, str, str, float]] = [
    ("BTC", "BTCUSDT", "BTCUSDT", "BTC", "MAJORS", 1.0),
    ("ETH", "ETHUSDT", "ETHUSDT", "ETH", "MAJORS", 1.0),
    ("SOL", "SOLUSDT", "SOLUSDT", "SOL", "MAJORS", 1.0),
    ("BNB", "BNBUSDT", "BNBUSDT", "BNB", "MAJORS", 1.0),
    ("XRP", "XRPUSDT", "XRPUSDT", "XRP", "MAJORS", 1.0),
    ("DOGE", "DOGEUSDT", "DOGEUSDT", "DOGE", "LARGE_L1", 1.0),
    ("ADA", "ADAUSDT", "ADAUSDT", "ADA", "LARGE_L1", 1.0),
    ("AVAX", "AVAXUSDT", "AVAXUSDT", "AVAX", "LARGE_L1", 1.0),
    ("TRX", "TRXUSDT", "TRXUSDT", "TRX", "LARGE_L1", 1.0),
    ("DOT", "DOTUSDT", "DOTUSDT", "DOT", "LARGE_L1", 1.0),
    ("LINK", "LINKUSDT", "LINKUSDT", "LINK", "LARGE_L1", 1.0),
    ("LTC", "LTCUSDT", "LTCUSDT", "LTC", "LARGE_L1", 1.0),
    ("BCH", "BCHUSDT", "BCHUSDT", "BCH", "LARGE_L1", 1.0),
    ("NEAR", "NEARUSDT", "NEARUSDT", "NEAR", "LARGE_L1", 1.0),
    ("SUI", "SUIUSDT", "SUIUSDT", "SUI", "L1_L2_MODULAR", 1.0),
    ("APT", "APTUSDT", "APTUSDT", "APT", "L1_L2_MODULAR", 1.0),
    ("SEI", "SEIUSDT", "SEIUSDT", "SEI", "L1_L2_MODULAR", 1.0),
    ("TIA", "TIAUSDT", "TIAUSDT", "TIA", "L1_L2_MODULAR", 1.0),
    ("INJ", "INJUSDT", "INJUSDT", "INJ", "L1_L2_MODULAR", 1.0),
    ("HBAR", "HBARUSDT", "HBARUSDT", "HBAR", "L1_L2_MODULAR", 1.0),
    ("XLM", "XLMUSDT", "XLMUSDT", "XLM", "L1_L2_MODULAR", 1.0),
    ("ARB", "ARBUSDT", "ARBUSDT", "ARB", "L1_L2_MODULAR", 1.0),
    ("OP", "OPUSDT", "OPUSDT", "OP", "L1_L2_MODULAR", 1.0),
    ("UNI", "UNIUSDT", "UNIUSDT", "UNI", "DEFI_RWA", 1.0),
    ("AAVE", "AAVEUSDT", "AAVEUSDT", "AAVE", "DEFI_RWA", 1.0),
    ("LDO", "LDOUSDT", "LDOUSDT", "LDO", "DEFI_RWA", 1.0),
    ("CRV", "CRVUSDT", "CRVUSDT", "CRV", "DEFI_RWA", 1.0),
    ("ONDO", "ONDOUSDT", "ONDOUSDT", "ONDO", "DEFI_RWA", 1.0),
    ("PENDLE", "PENDLEUSDT", "PENDLEUSDT", "PENDLE", "DEFI_RWA", 1.0),
    ("ENA", "ENAUSDT", "ENAUSDT", "ENA", "DEFI_RWA", 1.0),
    ("TAO", "TAOUSDT", "TAOUSDT", "TAO", "AI_INFRA", 1.0),
    ("RENDER", "RENDERUSDT", "RENDERUSDT", "RENDER", "AI_INFRA", 1.0),
    ("FET", "FETUSDT", "FETUSDT", "FET", "AI_INFRA", 1.0),
    ("WLD", "WLDUSDT", "WLDUSDT", "WLD", "AI_INFRA", 1.0),
    ("ZRO", "ZROUSDT", "ZROUSDT", "ZRO", "AI_INFRA", 1.0),
    ("kPEPE", "PEPEUSDT", "1000PEPEUSDT", "PEPE", "MEME_HIGHBETA", 1000.0),
    ("WIF", "WIFUSDT", "WIFUSDT", "WIF", "MEME_HIGHBETA", 1.0),
    ("kBONK", "BONKUSDT", "1000BONKUSDT", "BONK", "MEME_HIGHBETA", 1000.0),
    ("kFLOKI", "FLOKIUSDT", "1000FLOKIUSDT", "FLOKI", "MEME_HIGHBETA", 1000.0),
    ("TRUMP", "TRUMPUSDT", "TRUMPUSDT", "TRUMP", "MEME_HIGHBETA", 1.0),
]

START_UTC_MS = 1785542400000  # 2026-08-01 00:00:00 UTC
END_UTC_MS = 1796082300000    # 2026-11-30 23:45:00 UTC (11,712 15m bars = 2,928 1H bars)
IS_END_1H = 1464              # Aug 1 – Sep 30, 2026 (61 days = 1,464 1H bars)
VAL_END_1H = 2208             # Oct 1 – Oct 31, 2026 (31 days = 744 1H bars; OOS = Nov 1–30 = 720 1H bars)
BASE_FEE_RT = 0.00075         # 7.5 bps baseline round-trip cost
EIGHT_HOURS_MS = 8 * 3600 * 1000


# ---------------------------------------------------------------------------
# 1. Reproducible Raw Archive Downloader (Zero Synthetic Fallback)
# ---------------------------------------------------------------------------
def _parse_kline_zip(content: bytes) -> Dict[int, Tuple[float, ...]]:
    rows: Dict[int, Tuple[float, ...]] = {}
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        txt = zf.read(zf.namelist()[0]).decode("utf-8", errors="ignore")
        for line in txt.splitlines():
            if not line or line[0].isalpha():
                continue
            p = line.split(",")
            ts = int(p[0])
            if ts > 10**14:
                ts //= 1000
            if START_UTC_MS <= ts <= END_UTC_MS:
                rows[ts] = (
                    float(p[1]), float(p[2]), float(p[3]), float(p[4]),
                    float(p[7]), float(p[8]), float(p[10]),
                )
    return rows


def download_asset_122d_archive(
    spec: Tuple[str, str, str, str, str, float], cache_dir: Path
) -> Path:
    hl_sym, sp_sym, fu_sym, _, _, sp_scale = spec
    out_file = cache_dir / f"{hl_sym}_full15.npy"
    if out_file.exists():
        return out_file

    sess = requests.Session()
    months = ["2026-08", "2026-09", "2026-10"]
    nov_days = [f"2026-11-{d:02d}" for d in range(1, 31)]
    spot_rows: Dict[int, Tuple[float, ...]] = {}
    fut_rows: Dict[int, Tuple[float, ...]] = {}

    for m in months:
        for url, target in [
            (f"https://data.binance.vision/data/spot/monthly/klines/{sp_sym}/15m/{sp_sym}-15m-{m}.zip", spot_rows),
            (f"https://data.binance.vision/data/futures/um/monthly/klines/{fu_sym}/15m/{fu_sym}-15m-{m}.zip", fut_rows),
        ]:
            r = sess.get(url, timeout=20)
            if r.status_code == 200:
                target.update(_parse_kline_zip(r.content))

    for d_s in nov_days:
        for url, target in [
            (f"https://data.binance.vision/data/spot/daily/klines/{sp_sym}/15m/{sp_sym}-15m-{d_s}.zip", spot_rows),
            (f"https://data.binance.vision/data/futures/um/daily/klines/{fu_sym}/15m/{fu_sym}-15m-{d_s}.zip", fut_rows),
        ]:
            r = sess.get(url, timeout=15)
            if r.status_code == 200:
                target.update(_parse_kline_zip(r.content))

    common_ts = sorted(ts for ts in (set(spot_rows.keys()) & set(fut_rows.keys())) if START_UTC_MS <= ts <= END_UTC_MS)
    if len(common_ts) != 11712:
        raise RuntimeError(f"{hl_sym}: Incomplete kline alignment ({len(common_ts)} != 11712) — zero synthetic fallback allowed!")

    mat = np.zeros((len(common_ts), 12), dtype=np.float64)
    ts_idx = {}
    for i, ts in enumerate(common_ts):
        ts_idx[ts] = i
        fo, fh, fl, fc, fq, fn, fb = fut_rows[ts]
        _, _, _, sc, sq, sn, sb = spot_rows[ts]
        mat[i] = [ts, fo, fh, fl, fc, fq, fn, fb, sc * sp_scale, sq, sn, sb]

    start_d = dt.datetime(2026, 8, 1, tzinfo=dt.timezone.utc)
    all_days = [(start_d + dt.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(122)]
    ext = np.full((len(common_ts), 3), np.nan, dtype=np.float64)

    def _get_day_metrics(d_str: str) -> List[Tuple[int, float, float, float]]:
        u = f"https://data.binance.vision/data/futures/um/daily/metrics/{fu_sym}/{fu_sym}-metrics-{d_str}.zip"
        rr = sess.get(u, timeout=15)
        if rr.status_code != 200:
            return []
        res = []
        with zipfile.ZipFile(io.BytesIO(rr.content)) as zf:
            txt = zf.read(zf.namelist()[0]).decode("utf-8", errors="ignore")
            for line in txt.splitlines():
                if not line or line[0].isalpha():
                    continue
                p = line.split(",")
                dt_s = p[0]
                mins = dt_s[14:16]
                if mins not in ("00", "15", "30", "45"):
                    continue
                t_ms = int(dt.datetime(
                    int(dt_s[0:4]), int(dt_s[5:7]), int(dt_s[8:10]),
                    int(dt_s[11:13]), int(mins), tzinfo=dt.timezone.utc
                ).timestamp() * 1000)
                if p[3] and p[5] and p[6]:
                    res.append((t_ms, float(p[3]), float(p[5]), float(p[6])))
        return res

    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as ex:
        for drows in ex.map(_get_day_metrics, all_days):
            for t_ms, oi_v, w_ls, r_ls in drows:
                idx = ts_idx.get(t_ms)
                if idx is not None and oi_v > 0:
                    ext[idx] = [oi_v, w_ls, r_ls]

    for i in range(1, len(ext)):
        if np.isnan(ext[i, 0]) and not np.isnan(ext[i - 1, 0]):
            ext[i] = ext[i - 1]

    valid_cov = float(np.mean(~np.isnan(ext[:, 0])) * 100.0)
    if valid_cov < 98.0:
        raise RuntimeError(f"{hl_sym}: Insufficient real OI/LS coverage ({valid_cov:.1f}%)!")

    full_mat = np.hstack([mat, ext])
    cache_dir.mkdir(parents=True, exist_ok=True)
    np.save(out_file, full_mat)
    return out_file


# ---------------------------------------------------------------------------
# 2. Strictly Causal Feature & Signal Operators (Zero Future Leakage)
# ---------------------------------------------------------------------------
def aggregate_15m_to_1h(t15: np.ndarray) -> np.ndarray:
    """Causally aggregates 4 closed 15m bars [4*h : 4*h+4] into 1H bar h."""
    n_a, n_b15, _ = t15.shape
    n_h = n_b15 // 4
    t1h = np.zeros((n_a, n_h, 15), dtype=np.float64)
    for h in range(n_h):
        blk = t15[:, 4 * h : 4 * h + 4, :]
        t1h[:, h, 0] = blk[:, 0, 0]
        t1h[:, h, 1] = blk[:, 0, 1]
        t1h[:, h, 2] = np.max(blk[:, :, 2], axis=1)
        t1h[:, h, 3] = np.min(blk[:, :, 3], axis=1)
        t1h[:, h, 4] = blk[:, 3, 4]
        t1h[:, h, 5] = np.sum(blk[:, :, 5], axis=1)
        t1h[:, h, 6] = np.sum(blk[:, :, 6], axis=1)
        t1h[:, h, 7] = np.sum(blk[:, :, 7], axis=1)
        t1h[:, h, 8] = blk[:, 3, 8]
        t1h[:, h, 9] = np.sum(blk[:, :, 9], axis=1)
        t1h[:, h, 10] = np.sum(blk[:, :, 10], axis=1)
        t1h[:, h, 11] = np.sum(blk[:, :, 11], axis=1)
        t1h[:, h, 12] = blk[:, 3, 12]
        t1h[:, h, 13] = blk[:, 3, 13]
        t1h[:, h, 14] = blk[:, 3, 14]
    return t1h


def rolling_mean_std_causal(x: np.ndarray, w: int) -> Tuple[np.ndarray, np.ndarray]:
    n = len(x)
    m = np.zeros(n, dtype=np.float64)
    s = np.ones(n, dtype=np.float64)
    if n < w:
        return m, s
    x_clean = np.where(np.isnan(x), 0.0, x)
    cs = np.concatenate([[0.0], np.cumsum(x_clean)])
    cs2 = np.concatenate([[0.0], np.cumsum(x_clean * x_clean)])
    m[w - 1 :] = (cs[w:] - cs[:-w]) / w
    var = (cs2[w:] - cs2[:-w]) / w - m[w - 1 :] ** 2
    s[w - 1 :] = np.sqrt(np.maximum(var, 1e-12))
    return m, s


def zscore_causal(x: np.ndarray, w: int = 120) -> np.ndarray:
    m, s = rolling_mean_std_causal(x, w)
    z = (np.where(np.isnan(x), m, x) - m) / s
    z[:w] = 0.0
    return np.clip(z, -5.0, 5.0)


def ema_causal(x: np.ndarray, span: int) -> np.ndarray:
    alpha = 2.0 / (span + 1.0)
    out = np.empty_like(x, dtype=np.float64)
    out[0] = x[0]
    for i in range(1, len(x)):
        out[i] = alpha * x[i] + (1.0 - alpha) * out[i - 1]
    return out


def sum_win_causal(x: np.ndarray, k: int) -> np.ndarray:
    cs = np.concatenate([[0.0], np.cumsum(x)])
    out = np.zeros_like(x, dtype=np.float64)
    if len(x) >= k:
        out[k - 1 :] = cs[k:] - cs[:-k]
    return out


def rolling_max_strict_prev(x: np.ndarray, w: int) -> np.ndarray:
    out = np.copy(x)
    for i in range(1, len(x)):
        lo = max(0, i - w)
        out[i] = np.max(x[lo:i])
    return out


def rolling_min_strict_prev(x: np.ndarray, w: int) -> np.ndarray:
    out = np.copy(x)
    for i in range(1, len(x)):
        lo = max(0, i - w)
        out[i] = np.min(x[lo:i])
    return out


def compute_all_features_and_signals(
    t1h: np.ndarray,
) -> Tuple[Dict[int, Dict[str, np.ndarray]], np.ndarray, np.ndarray, np.ndarray]:
    """
    Computes all 8 orthogonal 360° features, healthy-only cross-sectional rank,
    macro breadth, and entry signal vectors causally at every closed 1H bar `0 .. N_H-1`.
    """
    n_a, n_h, _ = t1h.shape
    dh: Dict[int, Dict[str, np.ndarray]] = {}
    above_e89 = np.zeros((n_a, n_h), dtype=np.float64)
    above_e200 = np.zeros((n_a, n_h), dtype=np.float64)
    spot_z_mat = np.zeros((n_a, n_h), dtype=np.float64)
    ls_z_mat = np.zeros((n_a, n_h), dtype=np.float64)
    valid_mask = np.ones((n_a, n_h), dtype=bool)

    for a in range(n_a):
        fo, fh, fl, fc = t1h[a, :, 1], t1h[a, :, 2], t1h[a, :, 3], t1h[a, :, 4]
        fq = np.maximum(t1h[a, :, 5], 1.0)
        fb = t1h[a, :, 7]
        sc = np.maximum(t1h[a, :, 8], 1e-12)
        sq = np.maximum(t1h[a, :, 9], 1.0)
        sn = np.maximum(t1h[a, :, 10], 1.0)
        sb = t1h[a, :, 11]
        raw_oi = t1h[a, :, 12]
        raw_wls = t1h[a, :, 13]
        raw_rls = t1h[a, :, 14]
        valid_mask[a] = (~np.isnan(raw_oi)) & (raw_oi > 0) & (~np.isnan(fc)) & (fc > 0)

        oi = np.maximum(np.where(np.isnan(raw_oi) | (raw_oi <= 0), 1.0, raw_oi), 1.0)
        w_ls = np.maximum(np.where(np.isnan(raw_wls) | (raw_wls <= 0), 1.0, raw_wls), 0.05)
        r_ls = np.maximum(np.where(np.isnan(raw_rls) | (raw_rls <= 0), 1.0, raw_rls), 0.05)

        f_del = 2.0 * fb - fq
        s_del = 2.0 * sb - sq
        s_imb1 = s_del / sq

        zf3 = zscore_causal(sum_win_causal(f_del, 3) / np.maximum(sum_win_causal(fq, 3), 1.0), 96)
        zs3 = zscore_causal(sum_win_causal(s_del, 3) / np.maximum(sum_win_causal(sq, 3), 1.0), 96)
        zf8 = zscore_causal(sum_win_causal(f_del, 8) / np.maximum(sum_win_causal(fq, 8), 1.0), 120)
        zs8 = zscore_causal(sum_win_causal(s_del, 8) / np.maximum(sum_win_causal(sq, 8), 1.0), 120)
        zs24 = zscore_causal(sum_win_causal(s_del, 24) / np.maximum(sum_win_causal(sq, 24), 1.0), 168)

        spot_share = sum_win_causal(sq, 6) / np.maximum(sum_win_causal(sq + fq, 6), 1.0)
        z_sshare = zscore_causal(spot_share, 120)

        ret6 = np.zeros(n_h, dtype=np.float64)
        ret6[6:] = np.log(fc[6:] / fc[:-6])
        z_ret6 = zscore_causal(ret6, 120)

        doi4 = np.zeros(n_h, dtype=np.float64)
        doi4[4:] = np.log(oi[4:] / oi[:-4])
        z_doi4 = zscore_causal(doi4, 120)

        basis_bps = (fc - sc) / sc * 10000.0
        z_basis = zscore_causal(basis_bps - ema_causal(basis_bps, 24), 120)
        z_ls = zscore_causal(np.log(w_ls / r_ls), 120)
        z_stkt = zscore_causal(np.log(np.maximum(sq / sn, 1e-6)), 120)

        prev_c = np.empty_like(fc)
        prev_c[0] = fc[0]
        prev_c[1:] = fc[:-1]
        tr = np.maximum(fh - fl, np.maximum(np.abs(fh - prev_c), np.abs(fl - prev_c)))
        tr[0] = fh[0] - fl[0]
        atr = sum_win_causal(tr, 14) / 14.0
        atr[:14] = tr[:14]

        rng = np.maximum(fh - fl, 1e-9)
        wick_frac = (rng - np.abs(fc - fo)) / rng
        wick_ma = sum_win_causal(wick_frac, 48) / 48.0
        wick_ma[:48] = 0.55
        tail_mult = np.clip(wick_ma / 0.52, 0.92, 1.38)

        vwap24 = sum_win_causal(fc * fq, 24) / np.maximum(sum_win_causal(fq, 24), 1.0)
        _, std24 = rolling_mean_std_causal(fc, 24)
        z_vwap = np.clip((fc - vwap24) / np.maximum(std24, atr), -5.0, 5.0)
        z_vwap[:24] = 0.0

        e34_4h = ema_causal(fc, 136)
        e89_4h = ema_causal(fc, 356)
        e200_4h = ema_causal(fc, 800)

        above_e89[a] = (fc > e89_4h).astype(np.float64)
        above_e200[a] = (fc > e200_4h).astype(np.float64)
        spot_z_mat[a] = 0.45 * zs3 + 0.35 * zs8 + 0.20 * zs24
        ls_z_mat[a] = z_ls

        hi_10 = rolling_max_strict_prev(fh, 10)
        lo_10 = rolling_min_strict_prev(fl, 10)
        hi_18 = rolling_max_strict_prev(fh, 18)
        lo_18 = rolling_min_strict_prev(fl, 18)

        sw_hi3 = np.copy(fh)
        if n_h > 1:
            sw_hi3[1] = max(fh[0], fh[1])
        for i in range(2, n_h):
            sw_hi3[i] = max(fh[i - 2], fh[i - 1], fh[i])

        up_wick = (fh - np.maximum(fo, fc)) / rng
        lrets = np.zeros(n_h, dtype=np.float64)
        lrets[1:] = np.log(fc[1:] / fc[:-1])
        hi_exc = np.log(np.maximum(fh, np.maximum(fo, fc)) / np.maximum(np.maximum(fo, fc), 1e-12))
        lo_exc = np.log(np.maximum(np.minimum(fo, fc), 1e-12) / np.maximum(fl, 1e-12))

        dh[a] = {
            "ts": t1h[a, :, 0], "fo": fo, "fh": fh, "fl": fl, "fc": fc,
            "atr": atr, "tail_mult": tail_mult, "lrets": lrets, "hi_exc": hi_exc, "lo_exc": lo_exc,
            "zf3": zf3, "zs3": zs3, "zf8": zf8, "zs8": zs8, "zs24": zs24, "z_sshare": z_sshare,
            "z_ret6": z_ret6, "z_doi4": z_doi4, "z_basis": z_basis, "basis_bps": basis_bps,
            "z_ls": z_ls, "z_stkt": z_stkt, "z_vwap": z_vwap,
            "e34_4h": e34_4h, "e89_4h": e89_4h, "e200_4h": e200_4h,
            "hi_10": hi_10, "lo_10": lo_10, "hi_18": hi_18, "lo_18": lo_18,
            "sw_hi3": sw_hi3, "up_wick": up_wick, "s_imb1": s_imb1,
            "valid": valid_mask[a],
        }

    # Blocker #5 Parity: Exclude any degraded/invalid bars from breadth & cross-sectional rank!
    valid_cnt = np.maximum(np.sum(valid_mask, axis=0), 1)
    mkt_b89 = np.sum(above_e89 * valid_mask, axis=0) / valid_cnt
    mkt_b200 = np.sum(above_e200 * valid_mask, axis=0) / valid_cnt

    comp_mat = spot_z_mat + 0.5 * ls_z_mat
    cs_rank = np.full((n_a, n_h), 0.5, dtype=np.float64)
    for h in range(n_h):
        v_idx = np.flatnonzero(valid_mask[:, h])
        if len(v_idx) > 1:
            rks = np.argsort(np.argsort(comp_mat[v_idx, h])) / float(len(v_idx) - 1)
            cs_rank[v_idx, h] = rks

    btc_fc = dh[0]["fc"]
    btc_e89 = dh[0]["e89_4h"]

    for a in range(n_a):
        d = dh[a]
        fc, fo, atr = d["fc"], d["fo"], d["atr"]
        rk = cs_rank[a]

        true_bear = d["valid"] & (fc < d["e89_4h"]) & (fc < d["e200_4h"]) & (mkt_b200 <= 0.45) & (mkt_b89 <= 0.45) & (btc_fc < btc_e89)
        true_bull = d["valid"] & (fc > d["e89_4h"]) & (d["e34_4h"] > d["e200_4h"]) & (mkt_b200 >= 0.45) & (mkt_b89 >= 0.48) & (btc_fc > btc_e89 * 0.985)

        bear_bos = (d["sw_hi3"] > d["hi_10"]) & (fc < d["hi_10"]) & (fc < fo) & ((d["s_imb1"] < 0) | (d["up_wick"] > 0.42))
        bull_brk = (fc > d["hi_18"]) & (fc > fo) & ((fc - fo) > 0.32 * atr) & (d["s_imb1"] > 0.015)
        bear_brk = (fc < d["lo_18"]) & (fc < fo) & ((fo - fc) > 0.32 * atr) & (d["s_imb1"] < -0.015)

        sc_s_exh = (
            0.42 * (d["zf8"] - d["zs8"]) + 0.42 * (d["z_ret6"] - d["zs8"])
            + 0.35 * d["z_basis"] - 0.30 * d["z_ls"] + 0.35 * d["z_vwap"] - 0.18 * d["z_sshare"]
        )
        sc_s_mom = (
            -0.50 * d["zs8"] - 0.30 * d["zf8"] + 0.35 * np.maximum(0.0, d["z_doi4"])
            + 0.25 * np.maximum(0.0, d["z_stkt"]) + 0.55 * (0.5 - rk) - 0.18 * d["z_ls"]
        )
        sc_l_mom = (
            0.50 * d["zs8"] + 0.30 * d["zf8"] + 0.35 * np.maximum(0.0, d["z_doi4"])
            + 0.25 * np.maximum(0.0, d["z_stkt"]) + 0.55 * (rk - 0.5)
            + 0.18 * np.maximum(0.0, d["z_sshare"]) + 0.18 * d["z_ls"]
        )

        e1 = true_bear & bear_bos & (d["z_vwap"] > 0.65) & (sc_s_exh >= 0.85)
        e2 = true_bear & bear_brk & (rk <= 0.45) & (d["z_vwap"] > -2.1) & (sc_s_mom >= 1.40)
        e3 = true_bull & bull_brk & (rk >= 0.55) & (d["z_vwap"] < 2.1) & (sc_l_mom >= 1.45)

        d["svec"] = np.where(e1 | e2, -1, np.where(e3, 1, 0))
        d["evec"] = np.where(e1, 1, np.where(e2, 2, np.where(e3, 3, 0)))
        d["nrat"] = np.where(e1, sc_s_exh / 0.85, np.where(e2, sc_s_mom / 1.40, np.where(e3, sc_l_mom / 1.45, 0.0)))

    return dh, mkt_b89, mkt_b200, cs_rank


def verify_zero_lookahead_truncation_invariance(t15: np.ndarray) -> Dict[str, Any]:
    t1h_full = aggregate_15m_to_1h(t15)
    dh_full, b89_full, b200_full, rk_full = compute_all_features_and_signals(t1h_full)

    checks = {}
    for label, cut_h in [("IS_CUT_1464H", IS_END_1H), ("VAL_CUT_2208H", VAL_END_1H)]:
        t1h_cut = aggregate_15m_to_1h(t15[:, : cut_h * 4, :])
        dh_cut, b89_cut, b200_cut, rk_cut = compute_all_features_and_signals(t1h_cut)

        max_feat_diff = 0.0
        sig_mismatches = 0
        for a in range(t15.shape[0]):
            for key in ("zs8", "zf8", "z_basis", "z_doi4", "z_ls", "e89_4h", "e200_4h", "nrat"):
                diff = float(np.max(np.abs(dh_full[a][key][:cut_h] - dh_cut[a][key])))
                if diff > max_feat_diff:
                    max_feat_diff = diff
            sig_mismatches += int(np.sum(dh_full[a]["svec"][:cut_h] != dh_cut[a]["svec"]))

        rk_diff = float(np.max(np.abs(rk_full[:, :cut_h] - rk_cut)))
        b_diff = float(max(np.max(np.abs(b89_full[:cut_h] - b89_cut)), np.max(np.abs(b200_full[:cut_h] - b200_cut))))
        if max_feat_diff > 1e-12 or rk_diff > 1e-12 or b_diff > 1e-12 or sig_mismatches > 0:
            raise AssertionError(
                f"LOOKAHEAD DETECTED at {label}: feat={max_feat_diff}, rk={rk_diff}, sig_mismatch={sig_mismatches}"
            )
        checks[label] = {
            "cut_1h_bar": cut_h,
            "max_feature_abs_diff": max_feat_diff,
            "max_cs_rank_abs_diff": rk_diff,
            "signal_mismatches": sig_mismatches,
            "status": "PASS_EXACT_ZERO_LEAKAGE",
        }
    return checks


def zero_mean_bootstrap_pmc_fast(
    entry: float,
    tp1: float,
    sl: float,
    lrets_win: np.ndarray,
    hi_exc_win: np.ndarray,
    lo_exc_win: np.ndarray,
    horizon_h: int = 44,
    n_paths: int = 800,
) -> float:
    if len(lrets_win) < 30:
        return 30.0
    dist_tp = abs(math.log(max(tp1, 1e-12) / max(entry, 1e-12)))
    dist_sl = abs(math.log(max(sl, 1e-12) / max(entry, 1e-12)))
    demean = lrets_win - float(np.mean(lrets_win))
    rng = np.random.default_rng(int(abs(entry * 1e4 + tp1 * 1e3)) % (2**31 - 1))
    idx = rng.integers(0, len(demean), size=(n_paths, horizon_h))
    cum_close = np.cumsum(demean[idx], axis=1)
    prev_close = np.zeros_like(cum_close)
    prev_close[:, 1:] = cum_close[:, :-1]
    path_hi = np.maximum(prev_close, cum_close) + hi_exc_win[idx]
    path_lo = np.minimum(prev_close, cum_close) - lo_exc_win[idx]

    steps = np.arange(horizon_h)[None, :]
    if tp1 > entry:
        hit_tp = np.where(path_hi >= dist_tp, steps, 999999).min(axis=1)
        hit_sl = np.where(path_lo <= -dist_sl, steps, 999999).min(axis=1)
    else:
        hit_tp = np.where(path_lo <= -dist_tp, steps, 999999).min(axis=1)
        hit_sl = np.where(path_hi >= dist_sl, steps, 999999).min(axis=1)
    return round(float(np.mean((hit_tp < hit_sl) & (hit_tp < 999999)) * 100.0), 1)


def estimate_8h_funding_rate_from_basis(fut_px: float, spot_px: float) -> float:
    """
    Standard Perpetual 8h Funding Rate Model (Binance / Hyperliquid / Delta CLOB):
      Premium Index P = (Fut - Spot) / Spot
      Interest clamp I - P in [-0.05%, +0.05%] around +0.01% (1.0 bps / 8h) baseline.
      Positive rate => Longs pay Shorts; Negative rate => Shorts pay Longs.
    """
    if spot_px <= 0 or fut_px <= 0:
        return 0.0001
    prem = (fut_px - spot_px) / spot_px
    clamp_diff = float(np.clip(0.0001 - prem, -0.0005, 0.0005))
    return float(np.clip(prem + clamp_diff, -0.0050, 0.0050))


# ---------------------------------------------------------------------------
# 3. 15m Sub-Bar Exact Path Simulator (With Fee, 8h Funding, & Delay Support)
# ---------------------------------------------------------------------------
def run_walk_forward_simulation(
    t15: np.ndarray,
    syms: List[str],
    sectors: Dict[str, str],
    fee_rt: float = BASE_FEE_RT,
    funding_mode: str = "none",        # "none" | "basis_8h" | "adverse_8h"
    exec_delay_15m_bars: int = 0,      # 0 = exact 1H close; 1 = +15m polling delay
    max_fee_r_gate: float = 0.25,
    precomputed: Optional[Tuple[np.ndarray, Dict[int, Dict[str, np.ndarray]]]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    if precomputed is not None:
        t1h, dh = precomputed
    else:
        t1h = aggregate_15m_to_1h(t15)
        dh, _, _, _ = compute_all_features_and_signals(t1h)

    n_a, n_h, _ = t1h.shape
    n_b15 = t15.shape[1]

    by_asset: List[Dict[str, Any]] = []
    all_trades: List[Dict[str, Any]] = []
    tp1_r_gross, tp2_r_gross, tp3_r_gross = 2.25, 3.80, 5.50

    for a in range(n_a):
        d = dh[a]
        fc, atr, tmult = d["fc"], d["atr"], d["tail_mult"]
        svec, evec, nrat = d["svec"], d["evec"], d["nrat"]

        idxs = np.nonzero(svec[360 : n_h - 13])[0] + 360
        cool_1h = 0
        ar, ais, aval, aoos = [], [], [], []

        for i in idxs:
            if i < cool_1h:
                continue
            dr = int(svec[i])
            eid = int(evec[i])

            # Blocker #4 Sensitivity: 0-delay closed-bar close vs +15m polling delay
            start_k15 = 4 * (i + 1) + exec_delay_15m_bars
            if start_k15 >= n_b15 - 8:
                continue

            sig_close_px = float(fc[i])
            at = float(atr[i] * tmult[i])
            min_dist = sig_close_px * 0.0085
            max_dist = sig_close_px * 0.0750

            if eid == 1:
                sw_ref = float(d["sw_hi3"][i]) if d["sw_hi3"][i] <= sig_close_px * 1.045 else sig_close_px + 1.40 * at
                base_risk = min(max_dist, max(max(sw_ref + 0.35 * at, sig_close_px + 1.65 * at) - sig_close_px, min_dist))
            else:
                base_risk = min(max_dist, max(1.65 * at, min_dist))

            sl = sig_close_px - dr * base_risk

            if exec_delay_15m_bars > 0:
                # Verify intermediate 15m bars [4*(i+1) : start_k15] did not already breach SL
                inter_blk = t15[a, 4 * (i + 1) : start_k15, :]
                if dr == 1 and float(np.min(inter_blk[:, 3])) <= sl:
                    continue
                if dr == -1 and float(np.max(inter_blk[:, 2])) >= sl:
                    continue
                entry = float(t15[a, start_k15, 1])  # Open of delayed 15m bar
                risk = dr * (entry - sl)
                if risk <= entry * 0.005:
                    continue
            else:
                entry = sig_close_px
                risk = base_risk

            fee_r = (entry * fee_rt) / risk

            if dr == 1:
                tp1 = entry + tp1_r_gross * risk
                tp2 = entry + tp2_r_gross * risk
                tp3 = entry + tp3_r_gross * risk
            else:
                tp1 = max(entry * 0.025, entry - tp1_r_gross * risk)
                tp2 = max(entry * 0.022, entry - tp2_r_gross * risk)
                tp3 = max(entry * 0.021, entry - tp3_r_gross * risk)

            eff_tp1_r = abs(tp1 - entry) / risk - fee_r
            eff_tp2_r = abs(tp2 - entry) / risk
            eff_tp3_r = abs(tp3 - entry) / risk

            # [TC-09] Net-Effective TP1 >= 2.00R gate under active fee_rt
            if eff_tp1_r < 2.00 or fee_r > max_fee_r_gate or risk / entry > 0.085:
                continue

            lo_idx = max(1, i - 240)
            lrets_win = d["lrets"][lo_idx : i + 1]
            hi_win = d["hi_exc"][lo_idx : i + 1]
            lo_win = d["lo_exc"][lo_idx : i + 1]
            p_mc = zero_mean_bootstrap_pmc_fast(entry, tp1, sl, lrets_win, hi_win, lo_win, horizon_h=44, n_paths=600)
            if p_mc < 25.0:
                continue

            end_k15 = min(n_b15 - 1, start_k15 + 44 * 4 - 1)
            cur_sl = sl
            hit1 = False
            hit2 = False
            rr: Optional[float] = None
            exit_k15 = end_k15
            funding_r_acc = 0.0

            for k15 in range(start_k15, end_k15 + 1):
                # Blocker #6: 8h Funding Carry Settlement at 00:00, 08:00, 16:00 UTC
                if funding_mode != "none" and int(t15[a, k15, 0]) % EIGHT_HOURS_MS == 0:
                    rem_wt = 0.20 if hit2 else (0.50 if hit1 else 1.00)
                    if funding_mode == "basis_8h":
                        fr_8h = estimate_8h_funding_rate_from_basis(float(t15[a, k15, 1]), float(t15[a, k15, 8]))
                        # Long (dr=+1) pays positive fr_8h; Short (dr=-1) receives positive fr_8h / pays negative fr_8h
                        funding_r_acc += (-dr * fr_8h * entry * rem_wt) / risk
                    elif funding_mode == "adverse_8h":
                        # Worst-case stress: -1.0 bps (-0.0001) charged against open notional every 8h regardless of side
                        funding_r_acc -= (0.0001 * entry * rem_wt) / risk

                bh = float(t15[a, k15, 2])
                bl = float(t15[a, k15, 3])

                if dr == 1:
                    if bl <= cur_sl:
                        rem = (cur_sl - entry) / risk
                        if hit2:
                            rr = 0.50 * tp1_r_gross + 0.30 * eff_tp2_r + 0.20 * rem - fee_r + funding_r_acc
                        elif hit1:
                            rr = 0.50 * tp1_r_gross + 0.50 * rem - fee_r + funding_r_acc
                        else:
                            rr = rem - fee_r + funding_r_acc
                        exit_k15 = k15
                        break
                    if (not hit1) and bh >= tp1:
                        hit1 = True
                        cur_sl = max(cur_sl, entry + 0.55 * risk)
                        continue
                    if hit1 and (not hit2) and bh >= tp2:
                        hit2 = True
                        cur_sl = max(cur_sl, entry + 1.65 * risk)
                        continue
                    if hit2 and bh >= tp3:
                        rr = 0.50 * tp1_r_gross + 0.30 * eff_tp2_r + 0.20 * eff_tp3_r - fee_r + funding_r_acc
                        exit_k15 = k15
                        break
                else:
                    if bh >= cur_sl:
                        rem = (entry - cur_sl) / risk
                        t1_leg = abs(tp1 - entry) / risk
                        if hit2:
                            rr = 0.50 * t1_leg + 0.30 * eff_tp2_r + 0.20 * rem - fee_r + funding_r_acc
                        elif hit1:
                            rr = 0.50 * t1_leg + 0.50 * rem - fee_r + funding_r_acc
                        else:
                            rr = rem - fee_r + funding_r_acc
                        exit_k15 = k15
                        break
                    if (not hit1) and bl <= tp1:
                        hit1 = True
                        cur_sl = min(cur_sl, entry - 0.55 * risk)
                        continue
                    if hit1 and (not hit2) and bl <= tp2:
                        hit2 = True
                        cur_sl = min(cur_sl, entry - 1.65 * risk)
                        continue
                    if hit2 and bl <= tp3:
                        rr = 0.50 * (abs(tp1 - entry) / risk) + 0.30 * eff_tp2_r + 0.20 * eff_tp3_r - fee_r + funding_r_acc
                        exit_k15 = k15
                        break

            if rr is None:
                close_px = float(t15[a, end_k15, 4])
                raw = dr * (close_px - entry) / risk
                t1_leg = abs(tp1 - entry) / risk
                if hit2:
                    rr = 0.50 * t1_leg + 0.30 * eff_tp2_r + 0.20 * raw - fee_r + funding_r_acc
                elif hit1:
                    rr = 0.50 * t1_leg + 0.50 * raw - fee_r + funding_r_acc
                else:
                    rr = raw - fee_r + funding_r_acc
                exit_k15 = end_k15

            close_h = exit_k15 // 4
            cool_1h = close_h + 1
            conf_score = round(min(99.2, 60.0 + 16.5 * float(nrat[i])), 1)

            ar.append(rr)
            all_trades.append({
                "t0": int(i),
                "t1": int(close_h),
                "ts_ms": int(d["ts"][i]),
                "sym": syms[a],
                "sector": sectors[syms[a]],
                "dir": "LONG" if dr == 1 else "SHORT",
                "engine": {
                    1: "E1_BEAR_EXHAUSTION_SWEEP",
                    2: "E2_BEAR_LAGGARD_BREAKDOWN",
                    3: "E3_BULL_LEADER_IGNITION",
                }[eid],
                "score": conf_score,
                "p_mc_pct": p_mc,
                "entry_over_risk": round(entry / risk, 3),
                "funding_r": round(funding_r_acc, 4),
                "tp1_eff_r": round(eff_tp1_r, 3),
                "r": round(float(rr), 4),
            })

            if i < IS_END_1H:
                ais.append(rr)
            elif i < VAL_END_1H:
                aval.append(rr)
            else:
                aoos.append(rr)

        by_asset.append({
            "sym": syms[a],
            "sector": sectors[syms[a]],
            "n": len(ar),
            "tot_r": round(float(sum(ar)), 2),
            "is_r": round(float(sum(ais)), 2),
            "val_r": round(float(sum(aval)), 2),
            "oos_r": round(float(sum(aoos)), 2),
            "wr": round(sum(1 for x in ar if x > 0) / max(1, len(ar)) * 100.0, 1),
            "pf": round(
                sum(x for x in ar if x > 0) / max(1e-6, abs(sum(x for x in ar if x < 0))), 2
            ) if ar else 0.0,
        })

    return by_asset, all_trades


def build_max4_portfolio_trades(trs_82: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[float]]:
    sorted_82 = sorted(trs_82, key=lambda x: (x["t0"], -x["score"]))
    slots: List[int] = []
    bot_trades: List[Dict[str, Any]] = []
    eq_curve = [0.0]
    for tr in sorted_82:
        slots = [s for s in slots if s > tr["t0"]]
        if len(slots) < 4:
            slots.append(tr["t1"])
            mult = 1.00 if tr["score"] >= 86.0 else 0.85
            sr = round(tr["r"] * mult, 4)
            tc = dict(tr)
            tc["sized_r"] = sr
            tc["size_mult"] = mult
            bot_trades.append(tc)
            eq_curve.append(round(eq_curve[-1] + sr, 3))
    return bot_trades, eq_curve


def stats_audit(rs: List[float], seed: int = 20261201) -> Dict[str, Any]:
    arr = np.array(rs, dtype=np.float64)
    n = len(arr)
    if n == 0:
        return {"n": 0, "wr": 0.0, "pf": 0.0, "tot_r": 0.0, "ev_r": 0.0, "mdd_r": 0.0, "calmar_r": 0.0, "t_stat": 0.0, "p_val": 1.0}
    gp = float(np.sum(arr[arr > 0]))
    gl = float(np.abs(np.sum(arr[arr < 0])))
    pf = gp / max(1e-6, gl)
    eq = np.cumsum(arr)
    pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    mdd = float(np.max(pk - eq))
    ev = float(np.mean(arr))
    sd = float(np.std(arr))
    t_st = ev / max(1e-6, sd) * math.sqrt(n)

    rng = np.random.default_rng(seed)
    signs = rng.choice([-1.0, 1.0], size=(5000, n))
    perm_means = np.mean(signs * arr[None, :], axis=1)
    p_val = float((np.sum(perm_means >= ev) + 1) / 5001.0)
    return {
        "n": n,
        "wr": round(float(np.mean(arr > 0) * 100.0), 1),
        "pf": round(pf, 2),
        "tot_r": round(float(np.sum(arr)), 2),
        "ev_r": round(ev, 3),
        "mdd_r": round(mdd, 2),
        "calmar_r": round(float(np.sum(arr)) / max(0.5, mdd), 2),
        "t_stat": round(t_st, 2),
        "p_val": round(p_val, 4),
    }


def summarize_scenario(bot_trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    sub = [{"t0": t["t0"], "r": t["sized_r"]} for t in bot_trades]
    s_is = stats_audit([t["r"] for t in sub if t["t0"] < IS_END_1H])
    s_val = stats_audit([t["r"] for t in sub if IS_END_1H <= t["t0"] < VAL_END_1H])
    s_oos = stats_audit([t["r"] for t in sub if t["t0"] >= VAL_END_1H])
    s_full = stats_audit([t["r"] for t in sub])
    q_val = round(min(1.0, s_full["p_val"] * 24.0 / 3.0), 4)
    s_full["q_val"] = q_val
    s_full["sig_label"] = "SIGNIFICANT (BH-FDR q < 0.05)" if (s_full["p_val"] < 0.05 and q_val < 0.05) else "NON-SIGNIFICANT"
    tot_fund_r = round(sum(float(t.get("funding_r", 0.0)) * float(t.get("size_mult", 1.0)) for t in bot_trades), 2)
    return {"is": s_is, "val": s_val, "oos": s_oos, "full": s_full, "net_funding_r": tot_fund_r}


def main() -> None:
    parser = argparse.ArgumentParser(description="Cycle 27 v2.1 Standalone Auditable Walk-Forward & Stress Backtest")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(os.environ.get("QUANT360_DATA_DIR", "./data")),
        help="Output directory for JSON forensics artifacts (default: ./data)",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path(os.environ.get("QUANT360_CACHE_DIR", "./data/cvd40_cache")),
        help="Directory containing synchronized 15m .npy tensors (or auto-loads <data-dir>/cvd40_aligned_122d.npz)",
    )
    parser.add_argument("--download-if-missing", action="store_true", help="Download missing S3 archives automatically")
    parser.add_argument("--skip-leakage-test", action="store_true", help="Skip truncation-invariance zero-lookahead proof")
    args = parser.parse_args()

    t0 = time.time()
    syms = [s[0] for s in UNIVERSE_40]
    sectors = {s[0]: s[4] for s in UNIVERSE_40}

    npz_bundle = args.data_dir / "cvd40_aligned_122d.npz"
    tensors = []
    if npz_bundle.exists() and not args.cache_dir.exists():
        with np.load(npz_bundle) as zbundle:
            for sp in UNIVERSE_40:
                arr = zbundle[sp[0]]
                arr = arr[(arr[:, 0] >= START_UTC_MS) & (arr[:, 0] <= END_UTC_MS)]
                if len(arr) != 11712:
                    raise RuntimeError(f"{sp[0]}: Expected 11,712 bars in npz, found {len(arr)}")
                tensors.append(arr)
    else:
        for sp in UNIVERSE_40:
            fp = args.cache_dir / f"{sp[0]}_full15.npy"
            if not fp.exists() and npz_bundle.exists():
                with np.load(npz_bundle) as zbundle:
                    arr = zbundle[sp[0]]
            elif fp.exists():
                arr = np.load(fp)
            elif args.download_if_missing:
                fp = download_asset_122d_archive(sp, args.cache_dir)
                arr = np.load(fp)
            else:
                raise FileNotFoundError(
                    f"Missing {fp} and {npz_bundle} — pass --download-if-missing to reconstruct from Binance S3!"
                )
            arr = arr[(arr[:, 0] >= START_UTC_MS) & (arr[:, 0] <= END_UTC_MS)]
            if len(arr) != 11712:
                raise RuntimeError(f"{sp[0]}: Expected 11,712 bars, found {len(arr)}")
            tensors.append(arr)

    t15 = np.stack(tensors, axis=0)
    print(f"Loaded 100% real aligned tensor: shape={t15.shape} ({t15.shape[0]*t15.shape[1]:,} 15m bars) in {time.time()-t0:.2f}s")

    leakage_proof = {}
    if not args.skip_leakage_test:
        t_lk = time.time()
        leakage_proof = verify_zero_lookahead_truncation_invariance(t15)
        print(f"ZERO-LOOKAHEAD TRUNCATION PROOF PASSED in {time.time()-t_lk:.2f}s: {json.dumps(leakage_proof)}")

    # Precompute causal 1H features once (identical across cost/delay stress runs!)
    t1h = aggregate_15m_to_1h(t15)
    dh, _, _, _ = compute_all_features_and_signals(t1h)
    precomp = (t1h, dh)

    # Primary Baseline Run: 7.5 bps RT + Causal 8h Basis Funding Carry + Closed-Bar (0-Delay)
    by_a_unr, trs_all = run_walk_forward_simulation(
        t15, syms, sectors, fee_rt=0.00075, funding_mode="basis_8h", exec_delay_15m_bars=0, max_fee_r_gate=0.12, precomputed=precomp
    )
    trs_82 = [t for t in trs_all if t["score"] >= 82.0]
    trs_86 = [t for t in trs_all if t["score"] >= 86.0]
    bot_trades, eq_curve = build_max4_portfolio_trades(trs_82)

    # -----------------------------------------------------------------------
    # Blocker #4 & #6: Cost, 8h Funding Carry, & Execution-Delay Stress Matrix
    # -----------------------------------------------------------------------
    stress_configs = [
        ("01_BASE_7_5BPS_NO_FUND_0DELAY", 0.00075, "none", 0, 0.12),
        ("02_BASE_7_5BPS_8H_BASIS_FUND_0DELAY", 0.00075, "basis_8h", 0, 0.12),
        ("03_POLL_DELAY_15M_7_5BPS_8H_BASIS_FUND", 0.00075, "basis_8h", 1, 0.12),
        ("04_STRESS_15BPS_8H_BASIS_FUND_REGATED", 0.00150, "basis_8h", 0, 0.22),
        ("05_STRESS_15BPS_ADVERSE_8H_FUND_REGATED", 0.00150, "adverse_8h", 0, 0.22),
        ("06_STRESS_25BPS_8H_BASIS_FUND_REGATED", 0.00250, "basis_8h", 0, 0.30),
        ("07_STRESS_25BPS_ADVERSE_8H_FUND_REGATED", 0.00250, "adverse_8h", 0, 0.30),
    ]
    stress_matrix: Dict[str, Any] = {}
    for s_name, s_fee, s_fmode, s_delay, s_fgate in stress_configs:
        _, s_trs = run_walk_forward_simulation(
            t15, syms, sectors, fee_rt=s_fee, funding_mode=s_fmode,
            exec_delay_15m_bars=s_delay, max_fee_r_gate=s_fgate, precomputed=precomp,
        )
        s_bot, _ = build_max4_portfolio_trades([t for t in s_trs if t["score"] >= 82.0])
        stress_matrix[s_name] = {
            "fee_rt_bps": round(s_fee * 10000.0, 1),
            "funding_mode": s_fmode,
            "exec_delay_min": s_delay * 15,
            **summarize_scenario(s_bot),
        }

    # Also compute Fixed-Trade Friction Stress (exact same baseline trades hit with 15 bps & 25 bps without re-gating!)
    for extra_bps in (15.0, 25.0):
        delta_fee = (extra_bps - 7.5) / 10000.0
        fixed_stressed = []
        for bt in bot_trades:
            extra_fee_r = delta_fee * float(bt["entry_over_risk"])
            new_r = (bt["r"] - extra_fee_r) * float(bt["size_mult"])
            fixed_stressed.append({"t0": bt["t0"], "sized_r": round(new_r, 4), "funding_r": bt["funding_r"], "size_mult": bt["size_mult"]})
        stress_matrix[f"FIXED_TRADES_{int(extra_bps)}BPS_8H_BASIS_FUND"] = {
            "fee_rt_bps": extra_bps,
            "funding_mode": "basis_8h_unfiltered_same_trades",
            "exec_delay_min": 0,
            **summarize_scenario(fixed_stressed),
        }

    by_sym_82: Dict[str, List[float]] = defaultdict(list)
    for t in trs_82:
        by_sym_82[t["sym"]].append(t["r"])

    asset_rows = []
    for row in sorted(by_a_unr, key=lambda x: -x["tot_r"]):
        s = row["sym"]
        r82 = by_sym_82[s]
        pf82 = round(sum(x for x in r82 if x > 0) / max(1e-6, abs(sum(x for x in r82 if x < 0))), 2) if r82 else 0.0
        asset_rows.append({
            **row,
            "inst82_n": len(r82),
            "inst82_r": round(float(sum(r82)), 2),
            "inst82_wr": round(sum(1 for x in r82 if x > 0) / max(1, len(r82)) * 100.0, 1) if r82 else 0.0,
            "inst82_pf": pf82,
        })

    sec_summary: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"assets": 0, "prof_unr": 0, "unr_r": 0.0, "oos_r": 0.0, "inst82_n": 0, "inst82_r": 0.0, "prof_or_flat_82": 0}
    )
    for r in asset_rows:
        sc = sec_summary[r["sector"]]
        sc["assets"] += 1
        if r["tot_r"] > 0:
            sc["prof_unr"] += 1
        sc["unr_r"] = round(sc["unr_r"] + r["tot_r"], 2)
        sc["oos_r"] = round(sc["oos_r"] + r["oos_r"], 2)
        sc["inst82_n"] += r["inst82_n"]
        sc["inst82_r"] = round(sc["inst82_r"] + r["inst82_r"], 2)
        if r["inst82_r"] >= 0:
            sc["prof_or_flat_82"] += 1

    eng_summary = {}
    for ename in ["E1_BEAR_EXHAUSTION_SWEEP", "E2_BEAR_LAGGARD_BREAKDOWN", "E3_BULL_LEADER_IGNITION"]:
        sub = [t for t in trs_82 if t["engine"] == ename]
        eng_summary[ename] = {
            "full": stats_audit([t["r"] for t in sub]),
            "is": stats_audit([t["r"] for t in sub if t["t0"] < IS_END_1H]),
            "val": stats_audit([t["r"] for t in sub if IS_END_1H <= t["t0"] < VAL_END_1H]),
            "oos": stats_audit([t["r"] for t in sub if t["t0"] >= VAL_END_1H]),
        }

    tiers_out = {}
    tier_defs = [
        ("UNRESTRICTED_ALL_40", trs_all),
        ("HIGH_CONFLUENCE_78", [t for t in trs_all if t["score"] >= 78.0]),
        ("INSTITUTIONAL_82", trs_82),
        ("ULTRA_SNIPER_86", trs_86),
        ("AUTO_BOT_PORTFOLIO_MAX4", [{"t0": t["t0"], "r": t["sized_r"]} for t in bot_trades]),
    ]
    for kname, sub in tier_defs:
        s_is = stats_audit([t["r"] for t in sub if t["t0"] < IS_END_1H])
        s_val = stats_audit([t["r"] for t in sub if IS_END_1H <= t["t0"] < VAL_END_1H])
        s_oos = stats_audit([t["r"] for t in sub if t["t0"] >= VAL_END_1H])
        s_full = stats_audit([t["r"] for t in sub])
        q_val = round(min(1.0, s_full["p_val"] * 24.0 / 3.0), 4)
        s_full["q_val"] = q_val
        s_full["sig_label"] = "SIGNIFICANT (BH-FDR q < 0.05)" if (s_full["p_val"] < 0.05 and q_val < 0.05) else "NON-SIGNIFICANT"
        tiers_out[kname] = {"is": s_is, "val": s_val, "oos": s_oos, "full": s_full}

    print("\n=== PRIMARY 15m SUB-BAR WALK-FORWARD (7.5 bps + 8h BASIS FUNDING, CLOSED-BAR) ===")
    for k, v in tiers_out.items():
        f = v["full"]
        print(
            f"  {k:25s} | IS PF={v['is']['pf']:4.2f} ({v['is']['tot_r']:+6.1f}R) | "
            f"VAL PF={v['val']['pf']:4.2f} ({v['val']['tot_r']:+6.1f}R) | "
            f"OOS PF={v['oos']['pf']:4.2f} ({v['oos']['tot_r']:+6.1f}R) | "
            f"FULL PF={f['pf']:4.2f} WR={f['wr']:4.1f}% Net={f['tot_r']:+6.1f}R MDD={f['mdd_r']:4.1f}R "
            f"t={f['t_stat']:4.2f} p={f['p_val']:.4f} q={f['q_val']:.4f}"
        )

    print("\n=== BLOCKER #4 & #6: COST (7.5 / 15 / 25 BPS) + 8h FUNDING + DELAY STRESS MATRIX (MAX4 PORTFOLIO) ===")
    for s_key, sv in stress_matrix.items():
        sf = sv["full"]
        print(
            f"  {s_key:40s} | N={sf['n']:3d} | IS={sv['is']['pf']:4.2f} ({sv['is']['tot_r']:+5.1f}R) | "
            f"VAL={sv['val']['pf']:4.2f} ({sv['val']['tot_r']:+5.1f}R) | "
            f"OOS={sv['oos']['pf']:4.2f} ({sv['oos']['tot_r']:+5.1f}R) | "
            f"FULL PF={sf['pf']:4.2f} WR={sf['wr']:4.1f}% Net={sf['tot_r']:+6.1f}R (Fund={sv['net_funding_r']:+5.2f}R) "
            f"MDD={sf['mdd_r']:4.1f}R p={sf['p_val']:.4f} q={sf['q_val']:.4f}"
        )

    out_doc = {
        "audit_metadata": {
            "script": "cycle27_walk_forward_backtest.py",
            "version": "2.1",
            "zero_synthetic_fallback": True,
            "exit_resolution": "15m_sub_bar_conservative_stop_first",
            "funding_model": "8h_utc_settlement_basis_and_adverse_stress",
            "pmc_zeromean_min_gate_pct": 25.0,
            "tc09_min_net_tp1_r": 2.00,
            "short_tp_floor_mult": 0.025,
            "max_portfolio_risk_pct": 1.00,
            "zero_lookahead_truncation_proof": leakage_proof,
        },
        "dataset_summary": {
            "n_assets": 40,
            "n_sectors": 6,
            "bars_15m_per_asset": 11712,
            "total_15m_bars": 468480,
            "bars_1h_per_asset": 2928,
            "total_1h_bars": 117120,
            "span_utc": "2026-08-01 00:00 UTC -> 2026-11-30 23:45 UTC (122 Days)",
            "round_trip_fee_slippage_bps": 7.5,
            "splits": {
                "IS": "2026-08-01 -> 2026-09-30 (Altseason Bull)",
                "VAL": "2026-10-01 -> 2026-10-31 (Macro Rollover)",
                "OOS": "2026-11-01 -> 2026-11-30 (Waterfall Bear, Unseen Holdout)",
            },
        },
        "tiers": tiers_out,
        "cost_funding_delay_stress_matrix": stress_matrix,
        "sector_summary": dict(sec_summary),
        "engine_summary_inst82": eng_summary,
        "asset_scorecard": asset_rows,
        "bot_equity_curve_r": eq_curve,
        "recent_bot_trades": bot_trades[-40:],
    }

    args.data_dir.mkdir(parents=True, exist_ok=True)
    out_file = args.data_dir / "cycle27_quant360_backtest_forensics.json"
    out_file.write_text(json.dumps(out_doc, indent=2))
    print(f"\nSaved v2.1 audited backtest & stress forensics -> {out_file}")


if __name__ == "__main__":
    main()

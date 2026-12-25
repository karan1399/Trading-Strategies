"""Reverse-Engineering Reversal Narrative, Candle Anatomy, CVD Divergence, 15m Footprint & 2R / >70% WR Discovery Lab.

Zero-leakage, 5m-exact intrabar execution across 22 deep-overlap assets (2025-07-01 .. 2026-12-04, 522 days):
  - CG_542 : 100% REAL CoinGlass 5-exchange aggregated liquidations (m30) + fund_bp
  - BF_5M  : 5m Binance Futures OHLCV + taker_buy_quote_vol (exact 5m CVD + exact 5m BOS + exact 5m exit simulation)
  - BF_15M : 15m Footprint (poc, val, vah, buy_imb, sell_imb, cg_div, cg_sdiv, cg_abs, cg_trap, cg_exh, vpin, avg_sz)
  - BF_M5  : 5m Open Interest & Top/Global/Taker L/S ratios

Chronological 3-way split (12h purge at each boundary; FINAL_OOS is untouched during discovery):
  - IS        : 2025-07-01 .. 2026-03-31
  - VAL       : 2026-04-01T12:00Z .. 2026-07-31
  - FINAL_OOS : 2026-08-01T12:00Z .. 2026-12-04

Conservative Intrabar 5m Execution:
  - Entry at next 5m open after confirmation close (or passive pullback retest limit verified 5m-by-5m with SL-first).
  - SL checked BEFORE trailing ratchet or TP on every 5m bar.
  - 10bp RT taker fee + 0.10R stop slippage (plus 20bp stress check).
"""
from __future__ import annotations

import glob
import math
import time
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
CG_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
BF5_DIR = REPO / "historical_data" / "binance_footprint" / "raw" / "klines" / "5M"
BF15_DIR = REPO / "historical_data" / "binance_footprint" / "15M"
BFM5_DIR = REPO / "historical_data" / "binance_footprint" / "raw" / "metrics_5m" / "full"

OUT_PARQUET = REPO / "research" / "reversal_events_22a_522d.parquet"

TS_VAL = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS = int(pd.Timestamp("2026-08-01T00:00:00Z").timestamp())
PURGE_SEC = 12 * 3600

MIN_TS = int(pd.Timestamp("2025-06-15T00:00:00Z").timestamp())
MAX_TS = int(pd.Timestamp("2026-12-05T00:00:00Z").timestamp())

TRADFI = {"CL", "XAU", "XAG"}
MAJORS = {"BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "LTC", "BCH", "TRX"}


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


def compute_ema(vals: np.ndarray, span: int) -> np.ndarray:
    a = 2.0 / (span + 1.0)
    out = np.empty_like(vals, dtype=float)
    out[0] = vals[0]
    for i in range(1, len(vals)):
        out[i] = a * vals[i] + (1.0 - a) * out[i - 1]
    return out


def compute_rsi(cl: np.ndarray, n_p: int = 14) -> np.ndarray:
    n = len(cl)
    out = np.full(n, 50.0)
    if n <= n_p:
        return out
    d = np.diff(cl)
    g = np.where(d > 0, d, 0.0)
    l = np.where(d < 0, -d, 0.0)
    ag = g[:n_p].mean()
    al = l[:n_p].mean()
    out[n_p] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    for i in range(n_p + 1, n):
        ag = (ag * (n_p - 1) + g[i - 1]) / n_p
        al = (al * (n_p - 1) + l[i - 1]) / n_p
        out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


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


def sim_5m_exit(
    op5: np.ndarray, hi5: np.ndarray, lo5: np.ndarray, cl5: np.ndarray, ts5: np.ndarray, atr30_val: float,
    k0: int, side: str, sl0: float, *,
    mode: str,
    rt_bp: float = 10.0,
    slip_r: float = 0.10,
    max_hold_5m: int = 1440,  # 5 days * 288 bars/d
) -> tuple[float, int, float, int]:
    """Conservative 5m-bar simulation of user & benchmark exit rules (SL checked FIRST on every bar).

    Modes:
      - USER_TRAIL    : at MFE>=1.5R -> SL=+0.5R; at MFE>=2.0R -> trail SL=MFE-0.5R (uncapped to 8R / 5d)
      - USER_TP2_L15  : at MFE>=1.5R -> SL=+0.5R; fixed TP=2.0R
      - USER_HALF2_T  : at MFE>=1.5R -> SL=+0.5R; close 50% at 2.0R, trail 50% at MFE-0.5R
      - STRICT_2R     : initial SL=-1.0R, fixed TP=2.0R (purest zero-lock benchmark)
      - STRICT_15R    : initial SL=-1.0R, fixed TP=1.5R
      - LIVE_CHAND    : pre(1.5->-0.5, 1.75->+0.05), >=2R CHAND 3.25*atr30 floor +0.35R, TP=6.0R
    Returns: (net_r, exit_ts, mfe_r, exit_bars_5m)
    """
    if k0 >= len(op5) - 2:
        return float("nan"), 0, 0.0, 0
    ep = float(op5[k0])
    if not (ep > 0):
        return float("nan"), 0, 0.0, 0
    risk = abs(ep - sl0)
    if risk <= 1e-12:
        return float("nan"), 0, 0.0, 0

    is_s = side == "short"
    sgn = -1.0 if is_s else 1.0
    cost_r = ((rt_bp / 10000.0) * ep) / risk
    sl = float(sl0)
    rem = 1.0
    realized = 0.0
    part_done = False
    max_r = 0.0
    end_k = min(len(ts5), k0 + max_hold_5m)

    tp_r = 2.0 if mode == "STRICT_2R" or mode == "USER_TP2_L15" else (1.5 if mode == "STRICT_15R" else (6.0 if mode == "LIVE_CHAND" else 8.0))
    tp_px = ep + sgn * tp_r * risk

    for k in range(k0, end_k):
        bh = float(hi5[k])
        bl = float(lo5[k])
        # 1. Conservative: SL check BEFORE favourable progression on the bar
        hit_sl = (bh >= sl) if is_s else (bl <= sl)
        if hit_sl:
            r_sl = ((sl - ep) * sgn) / risk
            realized += rem * (r_sl - slip_r - cost_r)
            return realized, int(ts5[k]), max_r, k - k0 + 1

        # 2. Check fixed TP before end of bar
        hit_tp = (bl <= tp_px) if is_s else (bh >= tp_px)
        if hit_tp and mode in ("STRICT_2R", "USER_TP2_L15", "STRICT_15R", "LIVE_CHAND", "USER_TRAIL"):
            realized += rem * (tp_r - cost_r)
            max_r = max(max_r, tp_r)
            return realized, int(ts5[k]), max_r, k - k0 + 1

        # 3. Update MFE & apply trailing SL AFTER bar favorable check (never intrabar lookahead!)
        fav = bl if is_s else bh
        bar_r = ((fav - ep) * sgn) / risk
        if bar_r > max_r:
            max_r = bar_r

        if mode == "USER_HALF2_T" and (not part_done) and max_r >= 2.0:
            realized += 0.5 * (2.0 - cost_r)
            rem = 0.5
            part_done = True

        if mode in ("USER_TRAIL", "USER_TP2_L15", "USER_HALF2_T"):
            if mode != "USER_TP2_L15" and max_r >= 2.0:
                lck_r = max(0.5, max_r - 0.5)
                cand = ep + sgn * lck_r * risk
                sl = min(sl, cand) if is_s else max(sl, cand)
            elif max_r >= 1.5:
                cand = ep + sgn * 0.5 * risk
                sl = min(sl, cand) if is_s else max(sl, cand)
        elif mode == "LIVE_CHAND":
            if max_r >= 2.0 and atr30_val > 0:
                mlo = float(np.min(lo5[max(k0, k - 72):k + 1])) if is_s else float(np.max(hi5[max(k0, k - 72):k + 1]))
                cand = (min(ep - 0.35 * risk, mlo + 3.25 * atr30_val) if is_s
                        else max(ep + 0.35 * risk, mlo - 3.25 * atr30_val))
                if (is_s and cand < sl - 0.15 * risk) or ((not is_s) and cand > sl + 0.15 * risk):
                    sl = cand
            elif max_r >= 1.75:
                cand = ep + sgn * 0.05 * risk
                sl = min(sl, cand) if is_s else max(sl, cand)
            elif max_r >= 1.50:
                cand = ep - sgn * 0.50 * risk
                sl = min(sl, cand) if is_s else max(sl, cand)

    last_k = end_k - 1
    r_tm = ((float(cl5[last_k]) - ep) * sgn) / risk
    realized += rem * (r_tm - cost_r)
    return realized, int(ts5[last_k]), max_r, last_k - k0 + 1


def build_btc_regime(cg_dir: Path) -> tuple[dict[int, float], dict[int, float], dict[int, float], dict[int, float]]:
    """Build market-wide causal 24h & 4h liq imbalance + BTC 30m return & EMA233 distance."""
    bdf = pd.read_parquet(cg_dir / "BTC_m30.parquet").sort_values("ts").reset_index(drop=True)
    bc = bdf["close"].to_numpy(float)
    bts = bdf["ts"].to_numpy(np.int64)
    btc_r30 = {int(bts[i]): (bc[i] / bc[i - 1] - 1.0) * 100.0 for i in range(1, len(bc)) if bc[i - 1] > 0}
    btc_r4h = {int(bts[i]): (bc[i] / bc[i - 8] - 1.0) * 100.0 for i in range(8, len(bc)) if bc[i - 8] > 0}

    h4_b = bts // 14400
    bg = pd.DataFrame({"hb": h4_b, "cl": bc}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
    bg["e233"] = compute_ema(bg["cl"].to_numpy(float), 233)
    bmap = dict(zip(bg["hb"].to_numpy(np.int64), bg["e233"].to_numpy(float)))
    btc_de233 = {}
    for i in range(len(bts)):
        eb = bmap.get(int(h4_b[i]) - 1, np.nan)
        if np.isfinite(eb) and eb > 0:
            btc_de233[int(bts[i])] = (bc[i] / eb - 1.0) * 100.0

    # Market-wide total liquidations across all 48 CG assets (strictly <= bar ts)
    parts = []
    for p in sorted(glob.glob(str(cg_dir / "*_m30.parquet"))):
        d = pd.read_parquet(p, columns=["ts", "short_liq_usd", "long_liq_usd"])
        parts.append(d)
    mkt = pd.concat(parts, ignore_index=True).groupby("ts")[["short_liq_usd", "long_liq_usd"]].sum().sort_index()
    s24 = mkt["short_liq_usd"].rolling(48).sum()
    l24 = mkt["long_liq_usd"].rolling(48).sum()
    mkt_imb24 = ((s24 - l24) / np.maximum(1.0, s24 + l24)).to_dict()
    return btc_r30, btc_r4h, btc_de233, mkt_imb24


def build_asset_events(sym: str, btc_r30: dict[int, float], btc_r4h: dict[int, float], btc_de233: dict[int, float], mkt_imb24: dict[int, float]) -> list[dict[str, Any]]:
    cg = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts")
    cg = cg[(cg["ts"] >= MIN_TS) & (cg["ts"] <= MAX_TS)].reset_index(drop=True)
    b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet").sort_values("ts").drop_duplicates("ts")
    b5 = b5[(b5["ts"] >= MIN_TS) & (b5["ts"] <= MAX_TS)].reset_index(drop=True)
    b15 = pd.read_parquet(BF15_DIR / f"{sym}USDT.parquet").sort_values("ts").drop_duplicates("ts")
    b15 = b15[(b15["ts"] >= MIN_TS) & (b15["ts"] <= MAX_TS)].reset_index(drop=True)
    bm5 = pd.read_parquet(BFM5_DIR / f"{sym}USDT_metrics_5m_full.parquet").sort_values("ts").drop_duplicates("ts")
    bm5 = bm5[(bm5["ts"] >= MIN_TS) & (bm5["ts"] <= MAX_TS)].reset_index(drop=True)

    # Align cg (30m) up to BF5 max ts
    max_t = min(int(cg["ts"].max()), int(b5["ts"].max()) - 1800)
    cg = cg[cg["ts"] <= max_t].reset_index(drop=True)
    if len(cg) < 500 or len(b5) < 3000:
        return []

    # 5m arrays & causal 5m features
    ts5 = b5["ts"].to_numpy(np.int64)
    op5 = b5["open"].to_numpy(float)
    hi5 = b5["high"].to_numpy(float)
    lo5 = b5["low"].to_numpy(float)
    cl5 = b5["close"].to_numpy(float)
    qv5 = b5["quote_volume"].to_numpy(float)
    tbq5 = b5["taker_buy_quote_vol"].to_numpy(float)
    d5_usd = 2.0 * tbq5 - qv5
    idx5_by_ts = {int(ts5[i]): i for i in range(len(ts5))}

    # Roll 5m onto 30m bucket cleanly (6 x 5m bars inside each 30m candle t -> [t, t+1500])
    b5["t30"] = (b5["ts"].to_numpy(np.int64) // 1800) * 1800
    b5["d5"] = d5_usd
    g5 = b5.groupby("t30", as_index=False).agg(
        bv5_sum=("taker_buy_quote_vol", "sum"),
        qv5_sum=("quote_volume", "sum"),
        d5_sum=("d5", "sum"),
        d5_first3=("d5", lambda x: float(x.iloc[:3].sum()) if len(x) >= 6 else np.nan),
        d5_last2=("d5", lambda x: float(x.iloc[-2:].sum()) if len(x) >= 6 else np.nan),
        hi5_tail=("high", lambda x: float(x.iloc[-2:].max()) if len(x) >= 6 else np.nan),
        hi5_head=("high", lambda x: float(x.iloc[:4].max()) if len(x) >= 6 else np.nan),
        lo5_tail=("low", lambda x: float(x.iloc[-2:].min()) if len(x) >= 6 else np.nan),
        lo5_head=("low", lambda x: float(x.iloc[:4].min()) if len(x) >= 6 else np.nan),
    ).rename(columns={"t30": "ts"})

    # Roll 15m Footprint onto 30m bucket (2 x 15m bars per 30m candle)
    b15["t30"] = (b15["ts"].to_numpy(np.int64) // 1800) * 1800
    b15["poc_pos"] = (b15["poc"] - b15["l"]) / np.maximum(1e-9, b15["h"] - b15["l"])
    b15["imb_net"] = b15["buy_imb"].astype(float) - b15["sell_imb"].astype(float)
    b15["fp_bear_any"] = b15["cg_div_s"] | b15["cg_sdiv_s"] | b15["cg_abs_s"] | b15["cg_trap_s"] | b15["cg_exh_s"]
    b15["fp_bull_any"] = b15["cg_div_b"] | b15["cg_sdiv_b"] | b15["cg_abs_b"] | b15["cg_trap_b"] | b15["cg_exh_b"]
    g15 = b15.sort_values("ts").groupby("t30", as_index=False).agg(
        poc_pos_last=("poc_pos", "last"),
        poc_last=("poc", "last"),
        vah_last=("vah", "last"),
        val_last=("val", "last"),
        imb_net_sum=("imb_net", "sum"),
        zero_top_any=("zero_top", "max"),
        zero_bot_any=("zero_bot", "max"),
        fp_bear_any=("fp_bear_any", "max"),
        fp_bull_any=("fp_bull_any", "max"),
        cg_div_s=("cg_div_s", "max"),
        cg_sdiv_s=("cg_sdiv_s", "max"),
        cg_abs_s=("cg_abs_s", "max"),
        cg_trap_s=("cg_trap_s", "max"),
        cg_exh_s=("cg_exh_s", "max"),
        cg_div_b=("cg_div_b", "max"),
        cg_sdiv_b=("cg_sdiv_b", "max"),
        cg_abs_b=("cg_abs_b", "max"),
        cg_trap_b=("cg_trap_b", "max"),
        cg_exh_b=("cg_exh_b", "max"),
        vpin_rk=("vpin_rank", "last"),
        avg_sz_rk=("avg_sz_rk", "last"),
        cvd_z24_15=("cvd_z24", "last"),
    ).rename(columns={"t30": "ts"})

    # Align 5m metrics onto 30m closed ts (at bar close t+1800, metrics ts = t+1800? No, metrics ts is open/snapshot -> strictly <= t+1500!)
    bm5["t30"] = ((bm5["ts"].to_numpy(np.int64) - 1) // 1800) * 1800
    # Wait: metrics_5m ts=1638316800 (00:00), 1638317100 (00:05)... 00:25 is strictly inside [t, t+1500]!
    bm5["t30"] = (bm5["ts"].to_numpy(np.int64) // 1800) * 1800
    gm5 = bm5.sort_values("ts").groupby("t30", as_index=False).agg(
        oi_usd=("oi_usd", "last"),
        top_ls=("top_ls", "last"),
        global_ls=("global_ls", "last"),
        taker_ls=("taker_ls", "last"),
    ).rename(columns={"t30": "ts"})

    df = cg.merge(g5, on="ts", how="left").merge(g15, on="ts", how="left").merge(gm5, on="ts", how="left").sort_values("ts").reset_index(drop=True)
    n = len(df)
    ts = df["ts"].to_numpy(np.int64)
    op = df["open"].to_numpy(float)
    hi = df["high"].to_numpy(float)
    lo = df["low"].to_numpy(float)
    cl = df["close"].to_numpy(float)
    qv = df["qvol"].to_numpy(float)
    slq = df["short_liq_usd"].to_numpy(float)
    llq = df["long_liq_usd"].to_numpy(float)
    fbp = df["fund_bp"].to_numpy(float) if "fund_bp" in df.columns else np.full(n, np.nan)
    ex_cnt = df["ex_count"].to_numpy(float) if "ex_count" in df.columns else np.ones(n)

    # Derived candle & structural series on 30m
    atr = compute_atr14(hi, lo, cl)
    rsi = compute_rsi(cl, 14)
    rng = np.maximum(1e-12, hi - lo)
    up_wick = (hi - np.maximum(op, cl)) / rng
    dn_wick = (np.minimum(op, cl) - lo) / rng
    body_eff = np.abs(cl - op) / rng
    clv = (cl - lo) / rng
    rng_atr = rng / np.maximum(1e-9, atr)

    sq = pd.Series(qv)
    log_qv = np.log1p(np.maximum(0.0, qv))
    slq_qv = pd.Series(log_qv)
    vol_z = (log_qv - slq_qv.rolling(48, min_periods=24).mean().shift(1).to_numpy()) / np.maximum(0.15, slq_qv.rolling(48, min_periods=24).std().shift(1).to_numpy())

    sz = fast_posmed_z(slq, 288)
    lz = fast_posmed_z(llq, 288)

    # H4 closed EMA233 (causal prior completed 4H bar)
    h4_idx = ts // 14400
    h4_df = pd.DataFrame({"hb": h4_idx, "cl": cl}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
    ema_map = dict(zip(h4_df["hb"].to_numpy(np.int64), compute_ema(h4_df["cl"].to_numpy(float), 233)))
    e233 = np.array([ema_map.get(int(b) - 1, np.nan) for b in h4_idx], dtype=float)
    d_e233 = (cl / np.maximum(1e-9, e233) - 1.0) * 100.0

    # Day VWAP + SD
    day = ts // 86400
    tp = (hi + lo + cl) / 3.0
    vwap = np.full(n, np.nan); vsd = np.full(n, np.nan)
    cv = cpv = cp2 = 0.0; cur_d = -1
    for i in range(n):
        if day[i] != cur_d:
            cur_d = int(day[i]); cv = cpv = cp2 = 0.0
        v = qv[i] if np.isfinite(qv[i]) and qv[i] > 0 else 0.0
        cv += v; cpv += tp[i] * v; cp2 += tp[i] * tp[i] * v
        if cv > 0:
            m = cpv / cv; vwap[i] = m; vsd[i] = math.sqrt(max(0.0, cp2 / cv - m * m))
    vwap_z = np.where(vsd > 0, (cl - vwap) / vsd, 0.0)
    hi_vwz = np.where(vsd > 0, (hi - vwap) / vsd, 0.0)
    lo_vwz = np.where(vsd > 0, (lo - vwap) / vsd, 0.0)

    # Futures Taker Delta & CVD Divergence arrays
    d5_sum = df["d5_sum"].to_numpy(float)
    qv5_sum = df["qv5_sum"].to_numpy(float)
    d_imb = np.where(qv5_sum > 0, d5_sum / qv5_sum, np.nan)
    s_d = pd.Series(np.nan_to_num(d5_sum, nan=0.0))
    # Cumulative 24h normalized CVD & causal swing divergences (vs 12b=6h, 24b=12h, 48b=24h lookbacks)
    cum_cvd = s_d.cumsum().to_numpy()
    s_qv5 = pd.Series(np.nan_to_num(qv5_sum, nan=1.0))
    med_qv48 = s_qv5.rolling(48, min_periods=12).median().shift(1).to_numpy()

    s_cl = pd.Series(cl); s_hi = pd.Series(hi); s_lo = pd.Series(lo)
    ret4 = (s_cl / s_cl.shift(4) - 1.0).to_numpy() * 100.0
    ret16 = (s_cl / s_cl.shift(16) - 1.0).to_numpy() * 100.0
    ret48 = (s_cl / s_cl.shift(48) - 1.0).to_numpy() * 100.0
    prev12_hi = s_hi.shift(1).rolling(12).max().to_numpy()
    prev24_hi = s_hi.shift(1).rolling(24).max().to_numpy()
    prev48_hi = s_hi.shift(1).rolling(48).max().to_numpy()
    prev12_lo = s_lo.shift(1).rolling(12).min().to_numpy()
    prev24_lo = s_lo.shift(1).rolling(24).min().to_numpy()
    prev48_lo = s_lo.shift(1).rolling(48).min().to_numpy()

    # OI & Positioning changes
    oi = df["oi_usd"].to_numpy(float)
    s_oi = pd.Series(oi)
    oi_chg1 = s_oi.pct_change(1).to_numpy() * 100.0
    oi_chg4 = s_oi.pct_change(4).to_numpy() * 100.0
    oi_chg8 = s_oi.pct_change(8).to_numpy() * 100.0
    top_ls = df["top_ls"].to_numpy(float)
    glob_ls = df["global_ls"].to_numpy(float)
    tkr_ls = df["taker_ls"].to_numpy(float)
    top_chg4 = pd.Series(top_ls).pct_change(4).to_numpy() * 100.0
    glob_chg4 = pd.Series(glob_ls).pct_change(4).to_numpy() * 100.0

    poc_pos = df["poc_pos_last"].to_numpy(float)
    imb_net = df["imb_net_sum"].to_numpy(float)
    vpin_rk = df["vpin_rk"].to_numpy(float)
    avg_sz_rk = df["avg_sz_rk"].to_numpy(float)
    cvd_z24_15 = df["cvd_z24_15"].to_numpy(float)
    fp_bear_any = df["fp_bear_any"].fillna(False).to_numpy(bool)
    fp_bull_any = df["fp_bull_any"].fillna(False).to_numpy(bool)
    cg_div_s = df["cg_div_s"].fillna(False).to_numpy(bool) | df["cg_sdiv_s"].fillna(False).to_numpy(bool)
    cg_abs_s = df["cg_abs_s"].fillna(False).to_numpy(bool)
    cg_trap_s = df["cg_trap_s"].fillna(False).to_numpy(bool)
    cg_div_b = df["cg_div_b"].fillna(False).to_numpy(bool) | df["cg_sdiv_b"].fillna(False).to_numpy(bool)
    cg_abs_b = df["cg_abs_b"].fillna(False).to_numpy(bool)
    cg_trap_b = df["cg_trap_b"].fillna(False).to_numpy(bool)
    d5_first3 = df["d5_first3"].to_numpy(float)
    d5_last2 = df["d5_last2"].to_numpy(float)
    hi5_tail = df["hi5_tail"].to_numpy(float)
    hi5_head = df["hi5_head"].to_numpy(float)
    lo5_tail = df["lo5_tail"].to_numpy(float)
    lo5_head = df["lo5_head"].to_numpy(float)

    events: list[dict[str, Any]] = []
    # Scan EVERY liquidation spike Z > 1.75 (BOTH short_z & long_z, NO EMA233 filter so both trend & counter-trend evaluated!)
    for side in ("short", "long"):
        z_arr = sz if side == "short" else lz
        is_s = side == "short"
        skip_until = -1
        for i in range(288, n - 18):
            if i < skip_until:
                continue
            zv = z_arr[i]
            if not (np.isfinite(zv) and zv > 1.75 and atr[i] > 0):
                continue

            # Find BOTH: (a) 30m BOS confirmation within 12 bars, AND (b) 5m BOS confirmation inside [ts[i]+1800, ts[i]+13*1800)
            conf30 = -1
            hi_run = float(hi[i]); lo_run = float(lo[i])
            for j in range(i + 1, min(n - 6, i + 13)):
                hi_run = max(hi_run, float(hi[j])); lo_run = min(lo_run, float(lo[j]))
                if (is_s and cl[j] < lo[i]) or ((not is_s) and cl[j] > hi[i]):
                    conf30 = j
                    break

            # Also find 5m BOS first bar strictly after spike close ts[i]+1800
            k_start = idx5_by_ts.get(int(ts[i]) + 1800)
            conf5_k = -1
            if k_start is not None:
                k_end = min(len(ts5) - 6, k_start + 12 * 6)
                hi5_run = float(hi[i]); lo5_run = float(lo[i])
                for kk in range(k_start, k_end):
                    hi5_run = max(hi5_run, float(hi5[kk])); lo5_run = min(lo5_run, float(lo5[kk]))
                    if (is_s and cl5[kk] < lo[i]) or ((not is_s) and cl5[kk] > hi[i]):
                        conf5_k = kk + 1  # entry at NEXT 5m open!
                        break

            if conf30 < 0 and conf5_k < 0:
                continue

            # Compute causal Price-vs-CVD divergence on spike bar i (vs prior 12b, 24b, 48b price extreme bar)
            div12 = div24 = div48 = 0.0
            for win_b, out_nm in [(12, 0), (24, 1), (48, 2)]:
                if is_s:
                    pk_rel = int(np.argmax(hi[i - win_b:i]))
                    pk_idx = i - win_b + pk_rel
                    # Bearish CVD div: price >= prior peak * 0.999 AND cumulative CVD lower than at prior peak
                    val = ((cum_cvd[pk_idx] - cum_cvd[i]) / max(1.0, med_qv48[i])) if np.isfinite(med_qv48[i]) else 0.0
                else:
                    pk_rel = int(np.argmin(lo[i - win_b:i]))
                    pk_idx = i - win_b + pk_rel
                    val = ((cum_cvd[i] - cum_cvd[pk_idx]) / max(1.0, med_qv48[i])) if np.isfinite(med_qv48[i]) else 0.0
                if out_nm == 0: div12 = float(val)
                elif out_nm == 1: div24 = float(val)
                else: div48 = float(val)

            # Intra-bar 5m exhaustion divergence inside 30m candle i:
            # Bears: price made higher/equal high in last 2 x 5m bars vs first 4 bars, OR negative last-2 delta after positive first-3 delta
            intra_div = 0.0
            if np.isfinite(d5_first3[i]) and np.isfinite(d5_last2[i]) and np.isfinite(med_qv48[i]) and med_qv48[i] > 0:
                if is_s:
                    intra_div = float((d5_first3[i] - d5_last2[i]) / med_qv48[i])
                else:
                    intra_div = float((d5_last2[i] - d5_first3[i]) / med_qv48[i])

            # 1. Primary 30m BOS evaluation (next 5m open at ts[conf30] + 1800!)
            k30 = idx5_by_ts.get(int(ts[conf30]) + 1800) if conf30 >= 0 else None
            # Build unified evaluation record per confirmed signal (choose 30m BOS entry as primary anchor, also test 5m BOS!)
            ev_base = {
                "sym": sym,
                "side": side,
                "is_maj": int(sym in MAJORS),
                "is_tradfi": int(sym in TRADFI),
                "ts_spk": int(ts[i]),
                "liq_z": float(zv),
                "opp_liq_z": float(lz[i] if is_s else sz[i]),
                "s_vs_l": float((slq[i] + 1.0) / (llq[i] + 1.0)) if is_s else float((llq[i] + 1.0) / (slq[i] + 1.0)),
                "ex_cnt": float(ex_cnt[i]),
                "vol_z": float(vol_z[i]) if np.isfinite(vol_z[i]) else np.nan,
                "d_e233": float(d_e233[i]) if np.isfinite(d_e233[i]) else np.nan,
                "rsi": float(rsi[i]),
                "vwap_z_spk": float(vwap_z[i]),
                "hi_vwz": float(hi_vwz[i]),
                "lo_vwz": float(lo_vwz[i]),
                "spk_wick": float(up_wick[i] if is_s else dn_wick[i]),
                "spk_body_eff": float(body_eff[i]),
                "spk_clv": float((1.0 - clv[i]) if is_s else clv[i]),  # aligned: higher = closes against spike!
                "spk_rev_color": int((cl[i] < op[i]) if is_s else (cl[i] > op[i])),
                "spk_rng_atr": float(rng_atr[i]),
                "sweep24": int((hi[i] >= prev24_hi[i] and cl[i] < prev24_hi[i]) if is_s else (lo[i] <= prev24_lo[i] and cl[i] > prev24_lo[i])) if np.isfinite(prev24_hi[i]) else 0,
                "sweep12": int((hi[i] >= prev12_hi[i] and cl[i] < prev12_hi[i]) if is_s else (lo[i] <= prev12_lo[i] and cl[i] > prev12_lo[i])) if np.isfinite(prev12_hi[i]) else 0,
                "new_ext24": int((hi[i] >= prev24_hi[i]) if is_s else (lo[i] <= prev24_lo[i])) if np.isfinite(prev24_hi[i]) else 0,
                "new_ext48": int((hi[i] >= prev48_hi[i]) if is_s else (lo[i] <= prev48_lo[i])) if np.isfinite(prev48_hi[i]) else 0,
                "ret4": float(ret4[i]) if np.isfinite(ret4[i]) else np.nan,
                "ret16": float(ret16[i]) if np.isfinite(ret16[i]) else np.nan,
                "ret48": float(ret48[i]) if np.isfinite(ret48[i]) else np.nan,
                "fund_bp": float(fbp[i]) if np.isfinite(fbp[i]) else np.nan,
                "d_imb_spk": float(d_imb[i]) if np.isfinite(d_imb[i]) else np.nan,
                "cvd_div12": div12,
                "cvd_div24": div24,
                "cvd_div48": div48,
                "intra_cvd_div": intra_div,
                "cvd_z24_15": float(cvd_z24_15[i]) if np.isfinite(cvd_z24_15[i]) else np.nan,
                "poc_trapped": float(poc_pos[i] if is_s else (1.0 - poc_pos[i])) if np.isfinite(poc_pos[i]) else np.nan,
                "fp_any": int(fp_bear_any[i] if is_s else fp_bull_any[i]),
                "fp_div": int(cg_div_s[i] if is_s else cg_div_b[i]),
                "fp_abs": int(cg_abs_s[i] if is_s else cg_abs_b[i]),
                "fp_trap": int(cg_trap_s[i] if is_s else cg_trap_b[i]),
                "fp_imb_rev": float((-imb_net[i]) if is_s else imb_net[i]) if np.isfinite(imb_net[i]) else np.nan,
                "vpin_rk": float(vpin_rk[i]) if np.isfinite(vpin_rk[i]) else np.nan,
                "avg_sz_rk": float(avg_sz_rk[i]) if np.isfinite(avg_sz_rk[i]) else np.nan,
                "oi_chg1": float(oi_chg1[i]) if np.isfinite(oi_chg1[i]) else np.nan,
                "oi_chg4": float(oi_chg4[i]) if np.isfinite(oi_chg4[i]) else np.nan,
                "oi_chg8": float(oi_chg8[i]) if np.isfinite(oi_chg8[i]) else np.nan,
                "top_ls": float(top_ls[i]) if np.isfinite(top_ls[i]) else np.nan,
                "glob_ls": float(glob_ls[i]) if np.isfinite(glob_ls[i]) else np.nan,
                "tkr_ls": float(tkr_ls[i]) if np.isfinite(tkr_ls[i]) else np.nan,
                "smart_div4": float(top_chg4[i] - glob_chg4[i]) if (np.isfinite(top_chg4[i]) and np.isfinite(glob_chg4[i])) else np.nan,
                "btc_r30": float(btc_r30.get(int(ts[i]), np.nan)),
                "btc_r4h": float(btc_r4h.get(int(ts[i]), np.nan)),
                "btc_de233": float(btc_de233.get(int(ts[i]), np.nan)),
                "mkt_imb24": float(mkt_imb24.get(int(ts[i]), np.nan)),
            }

            if k30 is not None and k30 < len(ts5) - 10:
                ep30 = float(op5[k30])
                at_c = float(atr[conf30]) if atr[conf30] > 0 else float(atr[i])
                if ep30 > 0 and at_c > 0:
                    # BOS confirmation bar reversal features
                    conf_d = float(d_imb[conf30]) if np.isfinite(d_imb[conf30]) else np.nan
                    conf_oi1 = float(oi_chg1[conf30]) if np.isfinite(oi_chg1[conf30]) else np.nan
                    conf_tkr = float(tkr_ls[conf30]) if np.isfinite(tkr_ls[conf30]) else np.nan
                    conf_r0b = ((hi_run + 0.25 * at_c) - ep30) if is_s else (ep30 - (lo_run - 0.25 * at_c))
                    sl_std = (ep30 + max(2.0 * at_c, min(4.5 * at_c, conf_r0b))) if is_s else (ep30 - max(2.0 * at_c, min(4.5 * at_c, conf_r0b)))
                    sl_tight = (ep30 + max(1.0 * at_c, min(3.0 * at_c, (hi[i] + 0.15 * at_c) - ep30))) if is_s else (ep30 - max(1.0 * at_c, min(3.0 * at_c, ep30 - (lo[i] - 0.15 * at_c))))
                    sl_wide = (ep30 + max(3.0 * at_c, conf_r0b)) if is_s else (ep30 - max(3.0 * at_c, conf_r0b))

                    u_tr, _, mfe_std, hb_u = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at_c, k30, side, sl_std, mode="USER_TRAIL")
                    u_tp2, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at_c, k30, side, sl_std, mode="USER_TP2_L15")
                    s_2r, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at_c, k30, side, sl_std, mode="STRICT_2R")
                    u_tr20, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at_c, k30, side, sl_std, mode="USER_TRAIL", rt_bp=20.0)
                    l_ch, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at_c, k30, side, sl_std, mode="LIVE_CHAND")
                    # Tight candle stop & wide stop with USER_TRAIL + STRICT_2R
                    t_utr, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at_c, k30, side, sl_tight, mode="USER_TRAIL")
                    t_s2r, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at_c, k30, side, sl_tight, mode="STRICT_2R")
                    w_utr, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at_c, k30, side, sl_wide, mode="USER_TRAIL")
                    w_s2r, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at_c, k30, side, sl_wide, mode="STRICT_2R")

                    # Pullback retest limit entry (50% retrace between ep30 and struct extreme over next 12 x 5m = 1h; strictly SL-first)
                    ret50_px = 0.5 * (ep30 + hi[i]) if is_s else 0.5 * (ep30 + lo[i])
                    ret50_sl = (hi[i] + 0.25 * at_c) if is_s else (lo[i] - 0.25 * at_c)
                    k_fill = -1
                    if (is_s and ret50_px > ep30 and ret50_sl > ret50_px + 0.5 * at_c) or ((not is_s) and ret50_px < ep30 and ret50_sl < ret50_px - 0.5 * at_c):
                        for kf in range(k30, min(len(ts5) - 6, k30 + 12)):
                            # First check if price touches limit
                            if (is_s and hi5[kf] >= ret50_px) or ((not is_s) and lo5[kf] <= ret50_px):
                                # Pessimistic: if same 5m bar ALSO blows past SL, count SL-first loss immediately!
                                if (is_s and hi5[kf] >= ret50_sl) or ((not is_s) and lo5[kf] <= ret50_sl):
                                    k_fill = -2
                                else:
                                    k_fill = kf + 1
                                break
                    pb_utr = pb_s2r = np.nan
                    if k_fill == -2:
                        pb_utr = pb_s2r = -1.10 - ((10.0 / 10000.0 * ret50_px) / abs(ret50_sl - ret50_px))
                    elif k_fill >= 0:
                        # Construct temporary synthetic entry at limit fill price via adjusted sl_pb around ep5[k_fill]=ret50_px
                        risk_pb = abs(ret50_sl - ret50_px)
                        # Simulate directly using exact limit price: shift via helper inline!
                        sl_p = float(ret50_sl); tp_p = ret50_px + ((-1.0 if is_s else 1.0) * 2.0 * risk_pb)
                        cost_pb = ((10.0 / 10000.0) * ret50_px) / risk_pb
                        mx_r = 0.0; done_s = False; done_u = False
                        for kk in range(k_fill - 1, min(len(ts5), k_fill + 1440)):
                            bh, bl = float(hi5[kk]), float(lo5[kk])
                            # strict bar: check SL first
                            if kk >= k_fill:
                                if (is_s and bh >= sl_p) or ((not is_s) and bl <= sl_p):
                                    pb_utr = ((sl_p - ret50_px) * (-1.0 if is_s else 1.0)) / risk_pb - 0.10 - cost_pb
                                    if not done_s:
                                        pb_s2r = -1.10 - cost_pb
                                    break
                            if (is_s and bl <= tp_p) or ((not is_s) and bh >= tp_p):
                                if not done_s:
                                    pb_s2r = 2.0 - cost_pb; done_s = True
                                if not done_u:
                                    pb_utr = 2.0 - cost_pb; done_u = True
                                break
                            fav = bl if is_s else bh
                            br = ((fav - ret50_px) * (-1.0 if is_s else 1.0)) / risk_pb
                            if br > mx_r: mx_r = br
                            if mx_r >= 1.5:
                                cand = ret50_px + ((-1.0 if is_s else 1.0) * 0.5 * risk_pb)
                                sl_p = min(sl_p, cand) if is_s else max(sl_p, cand)
                        if np.isnan(pb_utr):
                            lk = min(len(ts5) - 1, k_fill + 1439)
                            pb_utr = ((float(cl5[lk]) - ret50_px) * (-1.0 if is_s else 1.0)) / risk_pb - cost_pb
                            if not done_s: pb_s2r = pb_utr

                    events.append({
                        **ev_base,
                        "bos_tf": "30m",
                        "ts_entry": int(ts5[k30]),
                        "day": int(ts5[k30] // 86400),
                        "bos_bars": int(conf30 - i),
                        "ep": ep30,
                        "risk_pct": round(abs(ep30 - sl_std) / ep30 * 100.0, 4),
                        "cost_r": round((0.001 * ep30) / abs(ep30 - sl_std), 4),
                        "conf_d_imb": conf_d,
                        "conf_oi1": conf_oi1,
                        "conf_tkr": conf_tkr,
                        "conf_be": float(body_eff[conf30]),
                        "conf_r0b": float((abs(e233[conf30] - cl[conf30]) / e233[conf30]) * 100.0) if (np.isfinite(e233[conf30]) and e233[conf30] > 0) else np.nan,
                        "r_utr": u_tr,
                        "r_utp2": u_tp2,
                        "r_s2r": s_2r,
                        "r_utr20": u_tr20,
                        "r_live": l_ch,
                        "r_tight_utr": t_utr,
                        "r_tight_s2r": t_s2r,
                        "r_wide_utr": w_utr,
                        "r_wide_s2r": w_s2r,
                        "pb_filled": int(k_fill != -1),
                        "pb_utr": pb_utr,
                        "pb_s2r": pb_s2r,
                        "mfe_r": mfe_std,
                    })

            # 2. Also record pure 5m BOS entry (using causal 5m close < spike low!)
            if conf5_k >= 0 and conf5_k < len(ts5) - 10:
                ep5 = float(op5[conf5_k])
                at_i = float(atr[i])
                if ep5 > 0 and at_i > 0:
                    hi5_pre = float(np.max(hi5[k_start - 6:conf5_k]))
                    lo5_pre = float(np.min(lo5[k_start - 6:conf5_k]))
                    r0_5 = ((hi5_pre + 0.25 * at_i) - ep5) if is_s else (ep5 - (lo5_pre - 0.25 * at_i))
                    sl5_std = (ep5 + max(2.0 * at_i, min(4.5 * at_i, r0_5))) if is_s else (ep5 - max(2.0 * at_i, min(4.5 * at_i, r0_5)))
                    u_tr5, _, mfe5, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at_i, conf5_k, side, sl5_std, mode="USER_TRAIL")
                    u_tp2_5, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at_i, conf5_k, side, sl5_std, mode="USER_TP2_L15")
                    s_2r5, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at_i, conf5_k, side, sl5_std, mode="STRICT_2R")
                    u_tr5_20, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at_i, conf5_k, side, sl5_std, mode="USER_TRAIL", rt_bp=20.0)
                    l_ch5, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at_i, conf5_k, side, sl5_std, mode="LIVE_CHAND")
                    # 5m BOS confirmation bar delta & body
                    k_bos = conf5_k - 1
                    d_bos5 = float(d5_usd[k_bos] / max(1.0, qv5[k_bos])) if qv5[k_bos] > 0 else np.nan
                    events.append({
                        **ev_base,
                        "bos_tf": "5m",
                        "ts_entry": int(ts5[conf5_k]),
                        "day": int(ts5[conf5_k] // 86400),
                        "bos_bars": int((ts5[conf5_k] - int(ts[i])) // 1800) + 1,
                        "ep": ep5,
                        "risk_pct": round(abs(ep5 - sl5_std) / ep5 * 100.0, 4),
                        "cost_r": round((0.001 * ep5) / abs(ep5 - sl5_std), 4),
                        "conf_d_imb": d_bos5,
                        "conf_oi1": np.nan,
                        "conf_tkr": np.nan,
                        "conf_be": float(abs(cl5[k_bos] - op5[k_bos]) / max(1e-9, hi5[k_bos] - lo5[k_bos])),
                        "conf_r0b": np.nan,
                        "r_utr": u_tr5,
                        "r_utp2": u_tp2_5,
                        "r_s2r": s_2r5,
                        "r_utr20": u_tr5_20,
                        "r_live": l_ch5,
                        "r_tight_utr": np.nan,
                        "r_tight_s2r": np.nan,
                        "r_wide_utr": np.nan,
                        "r_wide_s2r": np.nan,
                        "pb_filled": 0,
                        "pb_utr": np.nan,
                        "pb_s2r": np.nan,
                        "mfe_r": mfe5,
                    })

            skip_until = (conf30 + 2) if conf30 >= 0 else (i + 2)
    return events


def report_table(df: pd.DataFrame, label: str, col: str = "r_utr") -> None:
    sub = df.dropna(subset=[col])
    if len(sub) < 10:
        print(f"  {label:38s} | n={len(sub):4d} (too sparse)")
        return
    r = sub[col].to_numpy(float)
    r_s2 = sub["r_s2r"].dropna().to_numpy(float)
    wr = 100.0 * float(np.mean(r > 0))
    wr2 = 100.0 * float(np.mean(r_s2 > 0)) if len(r_s2) else 0.0
    gw = float(r[r > 0].sum()); gl = abs(float(r[r < 0].sum()))
    pf = gw / gl if gl > 1e-9 else 99.0
    is_s = sub[sub["ts_entry"] < TS_VAL][col].to_numpy(float)
    va_s = sub[(sub["ts_entry"] >= TS_VAL + PURGE_SEC) & (sub["ts_entry"] < TS_OOS)][col].to_numpy(float)
    oo_s = sub[sub["ts_entry"] >= TS_OOS + PURGE_SEC][col].to_numpy(float)
    wr_va = 100.0 * float(np.mean(va_s > 0)) if len(va_s) else 0.0
    wr_oo = 100.0 * float(np.mean(oo_s > 0)) if len(oo_s) else 0.0
    print(f"  {label:38s} | n={len(r):5d} WR={wr:4.1f}% (2R:{wr2:4.1f}%) | avg={r.mean():+.3f}R PF={pf:4.2f} tot={r.sum():+7.1f}R | IS={is_s.sum():+6.1f} VAL={va_s.sum():+6.1f}({wr_va:4.1f}%) OOS={oo_s.sum():+6.1f}({wr_oo:4.1f}%,n={len(oo_s)})")


def main() -> None:
    t0 = time.time()
    print("=== BUILDING 22-ASSET x 522-DAY DEEP MICROSTRUCTURE REVERSAL DATABASE (IS<2026-04 | VAL=04..07 | OOS>=08-01) ===", flush=True)
    btc_r30, btc_r4h, btc_de233, mkt_imb24 = build_btc_regime(CG_DIR)
    cg_syms = sorted(Path(p).name.replace("_m30.parquet", "") for p in glob.glob(str(CG_DIR / "*_m30.parquet")))
    bf5_syms = {Path(p).stem.replace("USDT", "") for p in glob.glob(str(BF5_DIR / "*.parquet"))}
    bf15_syms = {Path(p).stem.replace("USDT", "") for p in glob.glob(str(BF15_DIR / "*.parquet"))}
    bfm5_syms = {Path(p).stem.replace("USDT_metrics_5m_full", "") for p in glob.glob(str(BFM5_DIR / "*.parquet"))}
    syms = sorted(set(cg_syms) & bf5_syms & bf15_syms & bfm5_syms)

    all_ev: list[dict[str, Any]] = []
    for sym in syms:
        evs = build_asset_events(sym, btc_r30, btc_r4h, btc_de233, mkt_imb24)
        all_ev.extend(evs)
    df = pd.DataFrame(all_ev)
    df.to_parquet(OUT_PARQUET, index=False)
    print(f"Saved {len(df)} events across {len(syms)} assets in {time.time()-t0:.1f}s -> {OUT_PARQUET.name}", flush=True)

    # 1. Baseline landscape across BOS TF & Side & Exit rules
    print("\n=== STAGE 1: BASELINE REVERSAL LANDSCAPE (NO FILTER, IS + VAL + OOS) ===", flush=True)
    for btf in ("30m", "5m"):
        for sd in ("short", "long"):
            sub = df[(df["bos_tf"] == btf) & (df["side"] == sd)]
            report_table(sub, f"{btf}_{sd}_ALL [USER_TRAIL]", "r_utr")
            report_table(sub, f"{btf}_{sd}_ALL [USER_TP2_L15]", "r_utp2")
            report_table(sub, f"{btf}_{sd}_ALL [STRICT_2R]", "r_s2r")
            report_table(sub, f"{btf}_{sd}_ALL [LIVE_CHAND]", "r_live")
            if btf == "30m":
                report_table(sub, f"{btf}_{sd}_ALL [TIGHT_SL_UTR]", "r_tight_utr")
                report_table(sub, f"{btf}_{sd}_ALL [WIDE_SL_UTR]", "r_wide_utr")
                pb = sub[sub["pb_filled"] == 1]
                report_table(pb, f"{btf}_{sd}_PB50_FILL [UTR]", "pb_utr")

    # 2. Pure IS Discovery Scan (ONLY ts_entry < TS_VAL — zero VAL/OOS peeking!)
    print("\n=== STAGE 2: PURE IN-SAMPLE UNIVARIATE SCAN (ts < 2026-04-01 ONLY!) ===", flush=True)
    is_df = df[df["ts_entry"] < TS_VAL].copy()
    feat_cols = [c for c in df.columns if c not in (
        "sym", "side", "bos_tf", "ts_spk", "ts_entry", "day", "ep",
        "r_utr", "r_utp2", "r_s2r", "r_utr20", "r_live", "r_tight_utr", "r_tight_s2r",
        "r_wide_utr", "r_wide_s2r", "pb_filled", "pb_utr", "pb_s2r", "mfe_r",
    )]
    for btf in ("30m", "5m"):
        for sd in ("short", "long"):
            sub = is_df[(is_df["bos_tf"] == btf) & (is_df["side"] == sd)].copy()
            print(f"\n--- Top IS features for {btf.upper()} {sd.upper()} (n={len(sub)}, base WR_utr={100*(sub['r_utr']>0).mean():.1f}%, WR_2R={100*(sub['r_s2r']>0).mean():.1f}%) ---")
            hits = []
            y_win = (sub["r_utr"] > 0).astype(float)
            y_2r = (sub["r_s2r"] > 0).astype(float)
            for fc in feat_cols:
                s = sub[[fc, "r_utr", "r_s2r"]].dropna()
                if len(s) < 80 or s[fc].std() == 0:
                    continue
                rw, pw = spearmanr(s[fc], (s["r_utr"] > 0).astype(float))
                r2, p2 = spearmanr(s[fc], (s["r_s2r"] > 0).astype(float))
                hits.append((max(abs(rw), abs(r2)), fc, rw, pw, r2, p2, len(s)))
            for _, fc, rw, pw, r2, p2, nn in sorted(hits, reverse=True)[:16]:
                print(f"  {fc:15s} n={nn:4d} | corr(WR_utr)={rw:+.4f} (p={pw:.4f}) | corr(WR_2R)={r2:+.4f} (p={p2:.4f})")


if __name__ == "__main__":
    main()

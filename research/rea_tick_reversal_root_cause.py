"""Stage 1: Real Millisecond Tick-Level Reversal Candle Root-Cause Forensics (CryptoHFT S3).

Matched Case-Control Study on BTC (2025-07-01 .. 2026-12-24, 542 days):
  - Identifies objective sweep candles (24b breakout sweep OR LiqZ > 1.5, range >= 1.0*ATR30).
  - Separates TRUE REVERSAL (Y=1: >=1.5 ATR snapback before +0.5 ATR continuation within 4h)
    vs BLOW-THROUGH / CONTINUATION (Y=0: >=0.75 ATR continuation before 1.5 ATR reversal within 4h).
  - Streams REAL CryptoHFT S3 tick files strictly inside [ts, ts+1800] (ZERO lookahead!):
      binance_futures: aggTrades, mark_price, open_interest, liquidations
      binance_spot:    aggTrades (+ orderbook L2 depth/wall audit on 20 paired events!)
  - Computes 26 sign-aligned physical microstructure drivers (+ = favors reversal) and evaluates:
      Mean(REV) vs Mean(CONT), Cohen's d, Mann-Whitney p-value, Single-Feature AUC, IS vs OOS sign stability!
"""
from __future__ import annotations

import concurrent.futures
import math
import sys
import time
import warnings
from datetime import datetime, timezone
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

from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from scripts.alt_liq_aggregator import _load_env_key
from scripts.dump_cryptohft_48_liq import S3Pool, _read_pq

CG_BTC = REPO / "historical_data" / "cryptohft_agg_liq" / "BTC_m30.parquet"
OUT_CSV = REPO / "research" / "tick_reversal_root_cause_btc.csv"
TS_SPLIT = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())


def select_btc_matched_events(n_per_cell: int = 38) -> pd.DataFrame:
    df = pd.read_parquet(CG_BTC).sort_values("ts").reset_index(drop=True)
    ts = df["ts"].to_numpy(np.int64)
    op, hi, lo, cl = [df[k].to_numpy(float) for k in ("open", "high", "low", "close")]
    slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
    atr = compute_atr14(hi, lo, cl)
    sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
    prev24_hi = pd.Series(hi).shift(1).rolling(24).max().to_numpy()
    prev24_lo = pd.Series(lo).shift(1).rolling(24).min().to_numpy()

    rows = []
    # Only pick events up to 2026-12-24 00:00 so S3 hours exist cleanly and 4h future label completes
    last_ts = int(pd.Timestamp("2026-12-24T00:00:00Z").timestamp())
    skip_u = -1; skip_d = -1
    for i in range(300, len(df) - 12):
        if ts[i] >= last_ts or atr[i] <= 0:
            continue
        rng = hi[i] - lo[i]
        if rng < 1.0 * atr[i]:
            continue
        # UP_SWEEP (candidate bearish top reversal)
        if i >= skip_u and ((np.isfinite(prev24_hi[i]) and hi[i] > prev24_hi[i]) or (np.isfinite(sz[i]) and sz[i] > 1.5)):
            ext = hi[i]; rev_lvl = ext - 1.5 * atr[i]; cont_lvl = ext + 0.5 * atr[i]
            cont_big = ext + 0.75 * atr[i]
            # Label purely over next 8 bars (4h) starting strictly at i+1
            y = -1
            for j in range(i + 1, i + 9):
                hit_c = hi[j] >= cont_lvl
                hit_c_big = hi[j] >= cont_big
                hit_r = lo[j] <= rev_lvl
                if hit_r and not hit_c:
                    y = 1; break
                if hit_c_big and not hit_r:
                    y = 0; break
            if y in (0, 1):
                rows.append({"ts": int(ts[i]), "side": "UP_SWEEP", "y": y, "hi": float(hi[i]), "lo": float(lo[i]), "op": float(op[i]), "cl": float(cl[i]), "atr": float(atr[i]), "liq_z": float(sz[i]) if np.isfinite(sz[i]) else 0.0, "is_oos": int(ts[i] >= TS_SPLIT)})
                skip_u = i + 8
        # DOWN_SWEEP (candidate bullish bottom reversal)
        if i >= skip_d and ((np.isfinite(prev24_lo[i]) and lo[i] < prev24_lo[i]) or (np.isfinite(lz[i]) and lz[i] > 1.5)):
            ext = lo[i]; rev_lvl = ext + 1.5 * atr[i]; cont_lvl = ext - 0.5 * atr[i]
            cont_big = ext - 0.75 * atr[i]
            y = -1
            for j in range(i + 1, i + 9):
                hit_c = lo[j] <= cont_lvl
                hit_c_big = lo[j] <= cont_big
                hit_r = hi[j] >= rev_lvl
                if hit_r and not hit_c:
                    y = 1; break
                if hit_c_big and not hit_r:
                    y = 0; break
            if y in (0, 1):
                rows.append({"ts": int(ts[i]), "side": "DOWN_SWEEP", "y": y, "hi": float(hi[i]), "lo": float(lo[i]), "op": float(op[i]), "cl": float(cl[i]), "atr": float(atr[i]), "liq_z": float(lz[i]) if np.isfinite(lz[i]) else 0.0, "is_oos": int(ts[i] >= TS_SPLIT)})
                skip_d = i + 8

    ev = pd.DataFrame(rows)
    # Stratified uniform sample across time in each (side, y) cell!
    picked = []
    for sd in ("UP_SWEEP", "DOWN_SWEEP"):
        for yy in (0, 1):
            sub = ev[(ev["side"] == sd) & (ev["y"] == yy)].sort_values("ts").reset_index(drop=True)
            k = min(n_per_cell, len(sub))
            idx = np.linspace(0, len(sub) - 1, k, dtype=int)
            picked.append(sub.iloc[idx])
    out = pd.concat(picked, ignore_index=True).sort_values("ts").reset_index(drop=True)
    print(f"[SELECT] Full pool={len(ev)} -> Stratified sample={len(out)} (IS={(out['is_oos']==0).sum()} | OOS={(out['is_oos']==1).sum()})", flush=True)
    print(out.groupby(["side", "y", "is_oos"]).size().to_string(), flush=True)
    return out


def _get_s3_df(pool: S3Pool, ex: str, hour_tag: str, fname_base: str) -> pd.DataFrame | None:
    for ext in (".parquet", ".parquet.zst"):
        key = f"{ex}/{hour_tag}/{fname_base}{ext}"
        try:
            obj = pool.client.get_object(Bucket=pool.bucket, Key=key)
            return _read_pq(obj["Body"].read())
        except Exception as e:
            msg = str(e)
            if "NoSuchKey" in msg or "404" in msg:
                continue
            if "ExpiredToken" in msg or "InvalidAccessKeyId" in msg:
                pool.refresh()
                try:
                    obj = pool.client.get_object(Bucket=pool.bucket, Key=key)
                    return _read_pq(obj["Body"].read())
                except Exception:
                    return None
            return None
    return None


def _norm_trade_df(df: pd.DataFrame | None, t0_ms: int, t1_ms: int) -> pd.DataFrame | None:
    if df is None or len(df) == 0:
        return None
    tcol = "trade_time" if "trade_time" in df.columns else "event_time"
    t = pd.to_numeric(df[tcol], errors="coerce").to_numpy(float)
    m = (t >= t0_ms) & (t < t1_ms)
    if m.sum() < 20:
        return None
    px = pd.to_numeric(df.loc[m, "price"], errors="coerce").to_numpy(float)
    qt = pd.to_numeric(df.loc[m, "quantity"], errors="coerce").to_numpy(float)
    ibm = df.loc[m, "is_buyer_maker"].astype(bool).to_numpy()
    # is_buyer_maker == False => aggressive BUY (+1); True => aggressive SELL (-1)
    sgn = np.where(ibm, -1.0, 1.0)
    usd = px * qt
    return pd.DataFrame({"t": t[m], "px": px, "usd": usd, "d_usd": sgn * usd, "sgn": sgn})


def analyze_one_event(pool: S3Pool, row: dict[str, Any]) -> dict[str, Any] | None:
    ts0 = int(row["ts"])
    t0_ms = ts0 * 1000
    t1_ms = (ts0 + 1800) * 1000
    dt = datetime.fromtimestamp(ts0, tz=timezone.utc)
    htag = dt.strftime("%Y-%m-%d/%H")
    # Pull current hour tick files (all 30m bars live completely inside 1 UTC hour!)
    ft_raw = _get_s3_df(pool, "binance_futures", htag, "BTCUSDT_aggTrades")
    sp_raw = _get_s3_df(pool, "binance_spot", htag, "BTCUSDT_aggTrades")
    mk_raw = _get_s3_df(pool, "binance_futures", htag, "BTCUSDT_mark_price")
    oi_raw = _get_s3_df(pool, "binance_futures", htag, "BTCUSDT_open_interest")
    lq_raw = _get_s3_df(pool, "binance_futures", htag, "BTCUSDT_liquidations")

    ft = _norm_trade_df(ft_raw, t0_ms, t1_ms)
    sp = _norm_trade_df(sp_raw, t0_ms, t1_ms)
    if ft is None or sp is None:
        return None

    # rev_sgn = +1 means bullish reversal (DOWN_SWEEP); -1 means bearish reversal (UP_SWEEP)!
    # So multiplying signed delta/returns by rev_sgn makes POSITIVE always mean "PRO-REVERSAL"!
    rev_sgn = 1.0 if row["side"] == "DOWN_SWEEP" else -1.0
    sw_sgn = -rev_sgn  # direction of the initial sweep
    op, hi, lo, cl, atr = row["op"], row["hi"], row["lo"], row["cl"], row["atr"]
    rng = max(1e-9, hi - lo)
    mid_px = 0.5 * (hi + lo)
    t_mid_ms = t0_ms + 900_000
    t_l10_ms = t0_ms + 1200_000
    t_l5_ms = t0_ms + 1500_000

    # --- 1. FUTURES TICK ORDER FLOW ---
    tot_fu = max(1.0, float(ft["usd"].sum()))
    fu_d_tot = float(ft["d_usd"].sum())
    fu_d_f15 = float(ft.loc[ft["t"] < t_mid_ms, "d_usd"].sum())
    fu_d_l10 = float(ft.loc[ft["t"] >= t_l10_ms, "d_usd"].sum())
    fu_d_l5 = float(ft.loc[ft["t"] >= t_l5_ms, "d_usd"].sum())
    fu_v_l5 = float(ft.loc[ft["t"] >= t_l5_ms, "usd"].sum())

    # Locate exact timestamp of the sweep extreme in futures & spot
    ext_idx_f = int(np.argmax(ft["px"].to_numpy())) if sw_sgn > 0 else int(np.argmin(ft["px"].to_numpy()))
    ext_t_f = float(ft["t"].iloc[ext_idx_f])
    ext_idx_s = int(np.argmax(sp["px"].to_numpy())) if sw_sgn > 0 else int(np.argmin(sp["px"].to_numpy()))
    ext_t_s = float(sp["t"].iloc[ext_idx_s])

    # Delta BEFORE extreme vs AFTER extreme (pro-reversal: negative delta flips positive on DOWN_SWEEP!)
    fu_d_pre = float(ft.loc[ft["t"] <= ext_t_f, "d_usd"].sum())
    fu_d_post = float(ft.loc[ft["t"] > ext_t_f, "d_usd"].sum())
    fu_v_pre = max(1.0, float(ft.loc[ft["t"] <= ext_t_f, "usd"].sum()))
    fu_v_post = max(1.0, float(ft.loc[ft["t"] > ext_t_f, "usd"].sum()))

    # Whale (>=$100k aggTrade) vs Retail (<$10k aggTrade) delta skew (signed pro-reversal!)
    fu_whale = ft[ft["usd"] >= 100_000]
    fu_retail = ft[ft["usd"] < 10_000]
    fu_wh_imb = float(fu_whale["d_usd"].sum() / max(1.0, fu_whale["usd"].sum())) * rev_sgn if len(fu_whale) else 0.0
    fu_rt_imb = float(fu_retail["d_usd"].sum() / max(1.0, fu_retail["usd"].sum())) * rev_sgn if len(fu_retail) else 0.0
    fu_wh_post_imb = float(ft[(ft["usd"] >= 50_000) & (ft["t"] > ext_t_f)]["d_usd"].sum() / max(1.0, ft[(ft["usd"] >= 50_000) & (ft["t"] > ext_t_f)]["usd"].sum())) * rev_sgn

    # Volume trapped on the WRONG side of candle midpoint (e.g., aggressive BUY vol in upper half of UP_SWEEP!)
    if sw_sgn > 0:  # UP_SWEEP: trapped buyers are above mid_px
        trap_v = float(ft[(ft["px"] >= mid_px) & (ft["sgn"] > 0)]["usd"].sum())
    else:  # DOWN_SWEEP: trapped sellers are below mid_px
        trap_v = float(ft[(ft["px"] <= mid_px) & (ft["sgn"] < 0)]["usd"].sum())
    trapped_agg_share = trap_v / tot_fu

    # Price impact resistance (aggressive $M pushed in sweep direction near extreme, divided by sweep range bps)
    sw_bp = (rng / max(1.0, op)) * 10000.0
    near_ext_f = ft[(ft["t"] >= ext_t_f - 180_000) & (ft["t"] <= ext_t_f + 60_000)]
    abs_delta_ext = float(near_ext_f["d_usd"].sum()) * sw_sgn / 1e6  # + = aggressors slammed INTO the extreme!
    impact_resist_ext = abs_delta_ext / max(1.0, sw_bp)  # high = huge aggression blocked by passive wall!

    # --- 2. SPOT TICK ORDER FLOW ---
    tot_sp = max(1.0, float(sp["usd"].sum()))
    sp_d_tot = float(sp["d_usd"].sum())
    sp_d_f15 = float(sp.loc[sp["t"] < t_mid_ms, "d_usd"].sum())
    sp_d_l10 = float(sp.loc[sp["t"] >= t_l10_ms, "d_usd"].sum())
    sp_d_post = float(sp.loc[sp["t"] > ext_t_s, "d_usd"].sum())
    sp_v_post = max(1.0, float(sp.loc[sp["t"] > ext_t_s, "usd"].sum()))
    sp_wh = sp[sp["usd"] >= 50_000]
    sp_rt = sp[sp["usd"] < 5_000]
    sp_wh_imb = float(sp_wh["d_usd"].sum() / max(1.0, sp_wh["usd"].sum())) * rev_sgn if len(sp_wh) else 0.0
    sp_rt_imb = float(sp_rt["d_usd"].sum() / max(1.0, sp_rt["usd"].sum())) * rev_sgn if len(sp_rt) else 0.0

    # Cross-venue Spot vs Futures lead-lag & divergence!
    spot_led_sec = (ext_t_f - ext_t_s) / 1000.0  # >0 => SPOT hit extreme BEFORE Futures (futures lagged/overshot!)
    sp_vs_fu_tot = (sp_d_tot / tot_sp - fu_d_tot / tot_fu) * rev_sgn  # + => Spot more pro-reversal than Perp!
    sp_vs_fu_l10 = (sp_d_l10 / max(1.0, float(sp.loc[sp["t"] >= t_l10_ms, "usd"].sum()))
                    - fu_d_l10 / max(1.0, float(ft.loc[ft["t"] >= t_l10_ms, "usd"].sum()))) * rev_sgn
    sp_vol_share = tot_sp / (tot_sp + tot_fu)

    # --- 3. MARK-VS-INDEX PREMIUM BASIS SNAPBACK ---
    prem_peak_sw = prem_snapback = prem_end_rev = np.nan
    if mk_raw is not None and len(mk_raw):
        mt = pd.to_numeric(mk_raw["event_time"], errors="coerce").to_numpy(float)
        mm = (mt >= t0_ms) & (mt < t1_ms)
        if mm.sum() >= 100:
            mp = pd.to_numeric(mk_raw.loc[mm, "mark_price"], errors="coerce").to_numpy(float)
            ip = pd.to_numeric(mk_raw.loc[mm, "index_price"], errors="coerce").to_numpy(float)
            bp = np.where((ip > 0) & (mp > 0), (mp / ip - 1.0) * 10000.0, np.nan)
            bp = bp[np.isfinite(bp)]
            if len(bp) >= 50:
                bp_sw = bp * sw_sgn
                prem_peak_sw = float(np.max(bp_sw))
                prem_end_sw = float(bp_sw[-1])
                prem_snapback = prem_peak_sw - prem_end_sw  # + = perp premium blew out AND collapsed back!
                prem_end_rev = float(bp[-1]) * rev_sgn  # + = perp trading at discount vs spot for UP_SWEEP!

    # --- 4. OPEN INTEREST DE-LEVERAGING VS NEW CHASE ---
    oi_chg_bp = np.nan
    if oi_raw is not None and len(oi_raw):
        ot = pd.to_numeric(oi_raw["timestamp"], errors="coerce").to_numpy(float)
        oi_c = pd.to_numeric(oi_raw["sum_open_interest"], errors="coerce").to_numpy(float)
        # Compare OI near start of 30m bar (t0_ms-300s..t0_ms+300s) vs end (t1_ms-300s..t1_ms)
        om = (ot >= t0_ms - 300_000) & (ot <= t1_ms)
        if om.sum() >= 2:
            o_sub = oi_c[om]
            oi_chg_bp = float((o_sub[-1] / max(1e-9, o_sub[0]) - 1.0) * 10000.0)

    # --- 5. LIQUIDATION CASCADE TIMING & EXHAUSTION ---
    liq_tot_usd = 0.0; liq_front_pct = 0.5; liq_last5_pct = 0.0; liq_max1m_pct = 0.0; liq_sw_dom = 0.0
    if lq_raw is not None and len(lq_raw):
        lt = pd.to_numeric(lq_raw["event_time"], errors="coerce").to_numpy(float)
        lm = (lt >= t0_ms) & (lt < t1_ms)
        if lm.sum() > 0:
            lq_s = lq_raw.loc[lm].copy()
            side_u = lq_s["side"].astype(str).str.upper().to_numpy()
            qty = pd.to_numeric(lq_s["quantity"], errors="coerce").fillna(0.0).to_numpy(float)
            px_l = pd.to_numeric(lq_s["average_price"], errors="coerce").fillna(0.0).to_numpy(float)
            usd_l = qty * px_l
            ts_l = lt[lm]
            liq_tot_usd = float(usd_l.sum())
            if liq_tot_usd > 0:
                sw_liq = usd_l[side_u == ("BUY" if sw_sgn > 0 else "SELL")].sum()
                liq_sw_dom = float(sw_liq / liq_tot_usd)
                liq_front_pct = float(usd_l[ts_l < t0_ms + 1200_000].sum() / liq_tot_usd)  # first 20m share
                liq_last5_pct = float(usd_l[ts_l >= t_l5_ms].sum() / liq_tot_usd)  # last 5m share (LOW = cascade stopped!)
                mins = ((ts_l - t0_ms) // 60_000).astype(int)
                liq_max1m_pct = float(pd.Series(usd_l).groupby(mins).sum().max() / liq_tot_usd)

    # --- 6. GEOMETRY & ARRIVAL INTENSITY DECAY ---
    retrace_pct = ((hi - cl) / rng) if sw_sgn > 0 else ((cl - lo) / rng)
    ext_time_frac = (ext_t_f - t0_ms) / 1800_000.0  # 0=start, 1=end (LOWER = reversed early inside bar!)
    rev_color = int(((cl < op) if sw_sgn > 0 else (cl > op)))
    # Tick intensity decay (last 5m vs average 5m)
    fu_l5_vol_ratio = (fu_v_l5 / (tot_fu / 6.0))
    # Delta acceleration flip (last 10m vs first 15m, aligned pro-reversal!)
    fu_flip = (fu_d_l10 / max(1.0, float(ft.loc[ft["t"] >= t_l10_ms, "usd"].sum())) - fu_d_f15 / max(1.0, float(ft.loc[ft["t"] < t_mid_ms, "usd"].sum()))) * rev_sgn
    sp_flip = (sp_d_l10 / max(1.0, float(sp.loc[sp["t"] >= t_l10_ms, "usd"].sum())) - sp_d_f15 / max(1.0, float(sp.loc[sp["t"] < t_mid_ms, "usd"].sum()))) * rev_sgn

    return {
        "ts": ts0, "side": row["side"], "y": int(row["y"]), "is_oos": int(row["is_oos"]), "liq_z": float(row["liq_z"]),
        "hi": float(hi), "lo": float(lo),
        # Candle / Geometry
        "retrace_pct": retrace_pct,
        "rev_color": float(rev_color),
        "early_extreme": 1.0 - ext_time_frac,
        "rng_atr": rng / atr,
        # Futures tick delta & flip
        "fu_d_tot_rev": (fu_d_tot / tot_fu) * rev_sgn,
        "fu_d_post_rev": (fu_d_post / fu_v_post) * rev_sgn,
        "fu_d_pre_sw": (fu_d_pre / fu_v_pre) * sw_sgn,
        "fu_d_flip": fu_flip,
        "fu_l5_vol_ratio": fu_l5_vol_ratio,
        # Absorption & Trapped volume
        "trapped_agg_share": trapped_agg_share,
        "impact_resist_ext": impact_resist_ext,
        # Whale vs Retail
        "fu_whale_imb_rev": fu_wh_imb,
        "fu_retail_imb_rev": fu_rt_imb,
        "fu_whale_minus_retail": fu_wh_imb - fu_rt_imb,
        "fu_whale_post_rev": fu_wh_post_imb if np.isfinite(fu_wh_post_imb) else 0.0,
        # Spot tick delta & cross-venue
        "sp_d_tot_rev": (sp_d_tot / tot_sp) * rev_sgn,
        "sp_d_post_rev": (sp_d_post / sp_v_post) * rev_sgn,
        "sp_d_flip": sp_flip,
        "sp_whale_minus_retail": sp_wh_imb - sp_rt_imb,
        "sp_vs_fu_tot_rev": sp_vs_fu_tot,
        "sp_vs_fu_l10_rev": sp_vs_fu_l10,
        "sp_vol_share": sp_vol_share,
        "spot_led_sec": spot_led_sec,
        # Mark-Index Basis
        "prem_peak_sw_bp": prem_peak_sw,
        "prem_snapback_bp": prem_snapback,
        "prem_end_rev_bp": prem_end_rev,
        # OI & Liq cascade timing
        "oi_chg_bar_bp": oi_chg_bp,
        "liq_front_20m_pct": liq_front_pct,
        "liq_exhaust_stopped": 1.0 - liq_last5_pct,
        "liq_burst_1m_pct": liq_max1m_pct,
        "liq_sw_dom": liq_sw_dom,
        "log_liq_usd": math.log1p(liq_tot_usd),
    }


def analyze_l2_orderbook_paired(pool: S3Pool, ev_df: pd.DataFrame, n_pairs: int = 12) -> None:
    """Real L2 binance_spot orderbook snapshot+delta audit on paired extreme Reversed vs Continued events."""
    print(f"\n=== STAGE 1B: REAL L2 BINANCE_SPOT ORDERBOOK DEPTH & WALL AUDIT ({n_pairs*2} EVENTS) ===", flush=True)
    # Pick cleanest extreme BTC events (largest liq_z / rng_atr) equally from y=1 and y=0
    rev_p = ev_df[ev_df["y"] == 1].sort_values("liq_z", ascending=False).head(n_pairs)
    cnt_p = ev_df[ev_df["y"] == 0].sort_values("liq_z", ascending=False).head(n_pairs)
    samp = pd.concat([rev_p, cnt_p], ignore_index=True)

    rows = []
    for _, r in samp.iterrows():
        ts0 = int(r["ts"]); t0_ms = ts0 * 1000; t1_ms = (ts0 + 1800) * 1000
        htag = datetime.fromtimestamp(ts0, tz=timezone.utc).strftime("%Y-%m-%d/%H")
        ob = _get_s3_df(pool, "binance_spot", htag, "BTCUSDT_orderbook")
        if ob is None or len(ob) < 1000:
            continue
        et = pd.to_numeric(ob["event_time"], errors="coerce").to_numpy(float)
        ev_t = ob["event_type"].astype(str).to_numpy()
        side = ob["side"].astype(str).str.lower().to_numpy()
        px = pd.to_numeric(ob["price"], errors="coerce").to_numpy(float)
        qt = pd.to_numeric(ob["quantity"], errors="coerce").to_numpy(float)

        # Build resting book at start of bar from initial snapshot + replay updates inside [0..t1_ms]
        # Track 3 snapshots: t0+1m, t0+15m, t0+29m (lightweight dict near +-1% of bar mid!)
        lo_bnd = float(r["lo"]) * 0.985; hi_bnd = float(r["hi"]) * 1.015
        in_bnd = (px >= lo_bnd) & (px <= hi_bnd)
        bids: dict[float, float] = {}
        asks: dict[float, float] = {}
        # Initialize from snapshot rows first
        sn_idx = np.flatnonzero((ev_t == "snapshot") & in_bnd)
        for k in sn_idx:
            d = bids if side[k] == "bid" else asks
            if qt[k] > 0: d[float(px[k])] = float(qt[k])

        def _depth_imb(mid: float, pct: float = 0.0020) -> tuple[float, float, float]:
            bd = sum(p * q for p, q in bids.items() if mid * (1 - pct) <= p <= mid)
            ak = sum(p * q for p, q in asks.items() if mid <= p <= mid * (1 + pct))
            return bd, ak, (bd - ak) / max(1.0, bd + ak)

        upd_idx = np.flatnonzero((ev_t != "snapshot") & in_bnd & (et <= t1_ms))
        snaps: dict[str, tuple[float, float, float]] = {}
        checkpoints = [("start", t0_ms + 60_000), ("mid", t0_ms + 900_000), ("end", t0_ms + 1740_000)]
        cp_i = 0
        bar_mid = 0.5 * (float(r["hi"]) + float(r["lo"]))
        for k in upd_idx:
            while cp_i < len(checkpoints) and et[k] >= checkpoints[cp_i][1]:
                bb = max(bids.keys()) if bids else bar_mid
                ba = min(asks.keys()) if asks else bar_mid
                m0 = 0.5 * (bb + ba) if (bids and asks) else bar_mid
                snaps[checkpoints[cp_i][0]] = _depth_imb(m0, 0.0025)
                cp_i += 1
            d = bids if side[k] == "bid" else asks
            p_k = float(px[k]); q_k = float(qt[k])
            if q_k <= 0:
                d.pop(p_k, None)
            else:
                d[p_k] = q_k
        if len(snaps) < 3:
            continue
        rev_sgn = 1.0 if r["side"] == "DOWN_SWEEP" else -1.0
        # Wall build/support on reversal side (for DOWN_SWEEP: bid wall thickens; for UP_SWEEP: ask wall thickens!)
        imb_start_rev = snaps["start"][2] * rev_sgn
        imb_mid_rev = snaps["mid"][2] * rev_sgn
        imb_end_rev = snaps["end"][2] * rev_sgn
        sup_start = snaps["start"][0] if rev_sgn > 0 else snaps["start"][1]
        sup_end = snaps["end"][0] if rev_sgn > 0 else snaps["end"][1]
        opp_start = snaps["start"][1] if rev_sgn > 0 else snaps["start"][0]
        opp_end = snaps["end"][1] if rev_sgn > 0 else snaps["end"][0]
        rows.append({
            "y": int(r["y"]), "side": str(r["side"]),
            "l2_imb_start_rev": imb_start_rev,
            "l2_imb_end_rev": imb_end_rev,
            "l2_imb_shift_rev": imb_end_rev - imb_start_rev,
            "sup_wall_chg_pct": (sup_end / max(1.0, sup_start) - 1.0) * 100.0,
            "opp_wall_chg_pct": (opp_end / max(1.0, opp_start) - 1.0) * 100.0,
            "sup_depth_end_musd": sup_end / 1e6,
            "opp_depth_end_musd": opp_end / 1e6,
        })
    if not rows:
        print("  No L2 snapshots reconstructed.")
        return
    ldf = pd.DataFrame(rows)
    print(f"  Reconstructed {len(ldf)} paired L2 spot books (REV={(ldf['y']==1).sum()} | CONT={(ldf['y']==0).sum()}):")
    for col in [c for c in ldf.columns if c not in ("y", "side")]:
        a = ldf.loc[ldf["y"] == 1, col].dropna().to_numpy(float)
        b = ldf.loc[ldf["y"] == 0, col].dropna().to_numpy(float)
        if len(a) < 3 or len(b) < 3: continue
        sp = math.sqrt(0.5 * (a.var(ddof=1) + b.var(ddof=1)) + 1e-12)
        d = (a.mean() - b.mean()) / sp
        _, pv = mannwhitneyu(a, b, alternative="two-sided")
        print(f"    {col:22s} | REV={a.mean():+7.3f} | CONT={b.mean():+7.3f} | d={d:+.3f} | p={pv:.4f}")


def main() -> None:
    t0 = time.time()
    ev = select_btc_matched_events(n_per_cell=38)  # 152 events (~360 MB streamed, 0 disk bloat!)
    pool = S3Pool(_load_env_key("CRYPTOHFTDATA_API_KEY"), max_pool=24)

    feats = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        futs = [ex.submit(analyze_one_event, pool, r.to_dict()) for _, r in ev.iterrows()]
        for done, fut in enumerate(concurrent.futures.as_completed(futs), 1):
            res = fut.result()
            if res is not None:
                feats.append(res)
            if done % 30 == 0 or done == len(futs):
                print(f"  [TICK_SCAN] {done:3d}/{len(futs)} processed (valid={len(feats)}) in {time.time()-t0:.1f}s", flush=True)

    fdf = pd.DataFrame(feats)
    fdf.to_csv(OUT_CSV, index=False)
    print(f"\nSaved {len(fdf)} real tick-forensic BTC events -> {OUT_CSV.name}", flush=True)

    # Rank EVERY physical root-cause factor by Cohen's d, Mann-Whitney p, AUC, and IS vs OOS sign agreement!
    num_cols = [c for c in fdf.columns if c not in ("ts", "side", "y", "is_oos", "liq_z", "hi", "lo")]
    print("\n=== STAGE 1A: REAL MILLISECOND ROOT-CAUSE RANKING (REV Y=1 vs CONT Y=0 | POSITIVE = FAVORS REVERSAL!) ===")
    stats = []
    for col in num_cols:
        sub = fdf[[col, "y", "is_oos"]].dropna()
        a = sub.loc[sub["y"] == 1, col].to_numpy(float)
        b = sub.loc[sub["y"] == 0, col].to_numpy(float)
        if len(a) < 15 or len(b) < 15: continue
        sp = math.sqrt(0.5 * (a.var(ddof=1) + b.var(ddof=1)) + 1e-12)
        d = (a.mean() - b.mean()) / sp
        _, pv = mannwhitneyu(a, b, alternative="two-sided")
        auc = float(roc_auc_score(sub["y"], sub[col]))
        # Check IS vs OOS Cohen's d sign stability!
        si = sub[sub["is_oos"] == 0]; so = sub[sub["is_oos"] == 1]
        di = (si.loc[si["y"]==1, col].mean() - si.loc[si["y"]==0, col].mean()) / max(1e-9, si[col].std())
        do = (so.loc[so["y"]==1, col].mean() - so.loc[so["y"]==0, col].mean()) / max(1e-9, so[col].std())
        stats.append((abs(d), col, a.mean(), b.mean(), d, pv, auc, di, do, len(sub)))

    # BH-FDR threshold (q-values)
    stats_p = sorted(stats, key=lambda x: x[5])
    m = len(stats_p)
    qmap = {}
    for rank, item in enumerate(stats_p, 1):
        qmap[item[1]] = min(1.0, item[5] * m / rank)

    for _, col, ma, mb, d, pv, auc, di, do, nn in sorted(stats, reverse=True):
        st = "SAME" if (di * do > 0) else "FLIP"
        print(f"  {col:24s} n={nn:3d} | REV={ma:+7.3f} CONT={mb:+7.3f} | d={d:+.3f} (IS:{di:+.2f} OOS:{do:+.2f} {st}) | AUC={auc:.3f} | p={pv:.4f} q={qmap[col]:.4f}")

    # Stage 1B: Real L2 orderbook snapshot + delta wall/depth audit!
    analyze_l2_orderbook_paired(pool, fdf, n_pairs=10)
    print(f"\n[DONE] Total elapsed {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()

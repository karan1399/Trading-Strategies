"""Exact Causal A/B Backtest: User's 3m BOS + Liq-Candle SL + BE@1R Trail 1R vs Live SP_EMA1597 (19A, 522d).

Uses real 1m Binance Futures klines (raw/klines/1M/*.parquet) resampled strictly causally to 3m and 5m
across ALL 19 validated SP_EMA1597 crypto assets (2025-07-01..2026-12-05).

Zero lookahead:
- Signal spike armed at 30m close (t+1800)
- Confirm bar (3m / 5m / 30m) must close strictly after spike close and within TTL=6h (21600s)
- Confirm-bar oi_c4_cf, btc_ema1597, asset_ema1597 use the LAST CLOSED 30m bar <= confirm_close - 1800 (strictly causal)
- Entry at NEXT bar open (3m / 5m / 30m)
- Intra-trade simulation runs on 3m bars, pessimistic SL-first inside every bar.
"""
from __future__ import annotations

import glob
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.ab_ema1597_vs_ema233 import TS_DEC05, TS_OOS, TS_VAL, PURGE, lookup_ema_for_ts30
from research.exhaustive_coinglass_scan_542d import build_m30_ema_ext
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z

CG_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
BF1_DIR = REPO / "historical_data" / "binance_footprint" / "raw" / "klines" / "1M"
BF5_DIR = REPO / "historical_data" / "binance_footprint" / "raw" / "klines" / "5M"

SYMS_19 = (
    "AAVE", "ADA", "AVAX", "BCH", "BNB", "BTC", "DOGE", "DOT", "ETH",
    "FIL", "LINK", "LTC", "NEAR", "SOL", "TRX", "UNI", "XLM", "XRP", "ZEC",
)
TS_START = 1751328000  # 2025-07-01T00:00:00Z
TTL_SEC = 12 * 1800    # 6h = 12 x 30m
MAX_HOLD_SEC = 5 * 86400  # 5 days


def load_3m_5m_from_1m(sym: str, min_ts: int) -> tuple[tuple[np.ndarray, ...], tuple[np.ndarray, ...]]:
    """Load 1m parquet once, filter >= min_ts in numpy/pandas, and resample cleanly to 3m and 5m."""
    df = pd.read_parquet(
        BF1_DIR / f"{sym}USDT.parquet",
        columns=["bar_1m", "open", "high", "low", "close"],
    )
    ts_all = df["bar_1m"].to_numpy(np.int64)
    df = df.loc[ts_all >= min_ts].copy()
    ts = df["bar_1m"].to_numpy(np.int64)
    out = []
    for sec in (180, 300):
        df["b"] = (ts // sec) * sec
        g = df.groupby("b", sort=True, as_index=False).agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
        )
        out.append((
            g["b"].to_numpy(np.int64),
            g["open"].to_numpy(float),
            g["high"].to_numpy(float),
            g["low"].to_numpy(float),
            g["close"].to_numpy(float),
        ))
    return out[0], out[1]


def sim_3m_exit(
    ts3: np.ndarray,
    op3: np.ndarray,
    hi3: np.ndarray,
    lo3: np.ndarray,
    cl3: np.ndarray,
    k0: int,
    side: str,
    sl_orig: float,
    atr30: float,
    mode: str,
    *,
    rt_bp: float = 10.0,
    slip_r: float = 0.0,
    max_hold_sec: int = MAX_HOLD_SEC,
) -> tuple[float, int]:
    """Exact 3m-bar SL-first exit simulator.

    Modes:
      - CHAND_3.25_TP8       : no 1.5R lock, >=2.0R trail 3.25*ATR30, floor +0.50R, TP 8.0R
      - CHAND_3.25_BE1_TP8   : BE@1.0R (0.0R), >=2.0R trail 3.25*ATR30, floor +0.50R, TP 8.0R
      - USER_BE1_TRAIL1_TP8  : >=1.0R lock (max_r - 1.0R), TP 8.0R
      - USER_BE1_TRAIL1_INF  : >=1.0R lock (max_r - 1.0R), no TP cap
      - USER_BE1_TRAIL1_TP2  : >=1.0R lock (max_r - 1.0R), TP 2.0R
      - USER_BE15_TRAIL1_TP8 : >=1.5R lock (max_r - 1.0R), TP 8.0R
      - USER_BE1_STEP05_TP8  : >=1.0R BE, >=1.5R +0.5R, >=2.0R +1.0R (0.5R step), TP 8.0R
    """
    ep = float(op3[k0])
    risk = abs(ep - sl_orig)
    if risk <= 1e-12 or ep <= 0:
        return np.nan, int(ts3[k0])
    fee_r = (rt_bp / 10000.0) * ep / risk
    is_l = side == "long"
    sgn = 1.0 if is_l else -1.0
    if mode.endswith("_TP8"):
        tp_px = ep + sgn * 8.0 * risk
    elif mode.endswith("_TP2"):
        tp_px = ep + sgn * 2.0 * risk
    else:
        tp_px = None
    if tp_px is not None and not is_l:
        tp_px = max(ep * 0.05, tp_px)

    t0 = int(ts3[k0])
    t_end = t0 + max_hold_sec
    sl_cur = float(sl_orig)
    max_r = 0.0
    fav_px = ep
    n3 = len(ts3)
    exit_r = None
    exit_ts = int(ts3[min(n3 - 1, k0)])
    # k0 is entry bar; check SL/TP on k0 too (pessimistic SL first)
    k_last = min(n3 - 1, k0 + max_hold_sec // 180 + 20)
    for k in range(k0, k_last + 1):
        tk = int(ts3[k])
        if tk > t_end:
            exit_r = (float(cl3[k - 1]) - ep) * sgn / risk
            exit_ts = int(ts3[k - 1])
            break
        hk, lk = float(hi3[k]), float(lo3[k])
        # 1. Check existing SL first (pessimistic intrabar ordering!)
        if (is_l and lk <= sl_cur) or ((not is_l) and hk >= sl_cur):
            raw_r = (sl_cur - ep) * sgn / risk
            exit_r = raw_r - slip_r
            exit_ts = tk
            break
        # 2. Check TP
        if tp_px is not None and ((is_l and hk >= tp_px) or ((not is_l) and lk <= tp_px)):
            exit_r = (tp_px - ep) * sgn / risk
            exit_ts = tk
            break
        # 3. Update peak excursion & ratchet stop for NEXT bar (zero lookahead intrabar!)
        bar_fav = hk if is_l else lk
        if (is_l and bar_fav > fav_px) or ((not is_l) and bar_fav < fav_px):
            fav_px = bar_fav
        bar_r = (fav_px - ep) * sgn / risk
        if bar_r > max_r:
            max_r = bar_r

        cand_sl = sl_cur
        if mode == "CHAND_3.25_TP8":
            if max_r >= 2.0:
                ch = fav_px - sgn * 3.25 * atr30
                fl = ep + sgn * 0.50 * risk
                cand_sl = max(ch, fl) if is_l else min(ch, fl)
        elif mode == "CHAND_3.25_BE1_TP8":
            if max_r >= 1.0:
                cand_sl = max(cand_sl, ep) if is_l else min(cand_sl, ep)
            if max_r >= 2.0:
                ch = fav_px - sgn * 3.25 * atr30
                fl = ep + sgn * 0.50 * risk
                t_sl = max(ch, fl) if is_l else min(ch, fl)
                cand_sl = max(cand_sl, t_sl) if is_l else min(cand_sl, t_sl)
        elif mode in ("USER_BE1_TRAIL1_TP8", "USER_BE1_TRAIL1_INF", "USER_BE1_TRAIL1_TP2"):
            if max_r >= 1.0:
                lock_r = max_r - 1.0
                cand_sl = ep + sgn * lock_r * risk
        elif mode == "USER_BE15_TRAIL1_TP8":
            if max_r >= 1.5:
                lock_r = max(0.0, max_r - 1.0)
                cand_sl = ep + sgn * lock_r * risk
        elif mode == "USER_BE1_STEP05_TP8":
            if max_r >= 1.0:
                step_r = np.floor((max_r - 1.0) / 0.5) * 0.5
                cand_sl = ep + sgn * step_r * risk

        if (is_l and cand_sl > sl_cur) or ((not is_l) and cand_sl < sl_cur):
            sl_cur = cand_sl
        exit_ts = tk

    if exit_r is None:
        last_k = min(n3 - 1, k_last)
        exit_r = (float(cl3[last_k]) - ep) * sgn / risk
        exit_ts = int(ts3[last_k])
    return float(exit_r - fee_r), int(exit_ts)


def sl_from_rule(rule: str, side: str, ep: float, sp_ext: float, run_ext: float, atr: float) -> float:
    is_l = side == "long"
    sgn = 1.0 if is_l else -1.0
    if rule == "BASE_EXT25_FL3":
        dist = max(3.0 * atr, (run_ext + 0.25 * atr) - ep if is_l is False else ep - (run_ext - 0.25 * atr))
    elif rule == "EXT25_FL15":
        dist = max(1.5 * atr, (run_ext + 0.25 * atr) - ep if is_l is False else ep - (run_ext - 0.25 * atr))
    elif rule == "SPIKE_EXACT":
        dist = (sp_ext - ep) if not is_l else (ep - sp_ext)
    elif rule == "SPIKE_PAD10":
        dist = ((sp_ext + 0.10 * atr) - ep) if not is_l else (ep - (sp_ext - 0.10 * atr))
    elif rule == "SPIKE_PAD25":
        dist = ((sp_ext + 0.25 * atr) - ep) if not is_l else (ep - (sp_ext - 0.25 * atr))
    elif rule == "EXT_PAD25":
        dist = ((run_ext + 0.25 * atr) - ep) if not is_l else (ep - (run_ext - 0.25 * atr))
    else:
        raise ValueError(rule)
    if dist <= ep * 0.0005:  # safety floor 5bp to prevent divide-by-zero on crazy close
        return np.nan
    return ep - sgn * dist


def summarize(df: pd.DataFrame, col_r: str, col_xt: str, *, col_r20: str | None = None, m_trials: int = 300) -> dict[str, Any]:
    if len(df) < 5:
        return {"n": len(df), "wr": 0.0, "pf": 0.0, "avg": 0.0, "tot": 0.0, "tot20": 0.0, "dd": 0.0, "ex_bd": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dsr": 0.0}
    x = run_c6_portfolio(df.dropna(subset=[col_r]), col_r, col_xt, max_open=6)
    x = x.dropna(subset=[col_r]).sort_values(col_xt).reset_index(drop=True)
    if len(x) < 5:
        return {"n": len(x), "wr": 0.0, "pf": 0.0, "avg": 0.0, "tot": 0.0, "tot20": 0.0, "dd": 0.0, "ex_bd": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dsr": 0.0}
    r = x[col_r].to_numpy(float)
    r20 = x[col_r20].to_numpy(float) if col_r20 else np.zeros_like(r)
    cum = np.cumsum(r)
    pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]
    dd = float((cum - pk).min())
    gw = float(r[r > 0].sum())
    gl = abs(float(r[r < 0].sum()))
    pf = gw / gl if gl > 1e-9 else 99.0
    ta = x[col_xt].to_numpy(np.int64)
    day_s = pd.Series(r).groupby(ta // 86400).sum()
    ex_bd = float(r.sum() - day_s.max()) if len(day_s) else 0.0
    _, dsr = deflated_sharpe(day_s.to_numpy(float), m_trials=m_trials)
    return {
        "n": int(len(r)),
        "wr": float(100.0 * (r > 0).mean()),
        "pf": float(pf),
        "avg": float(r.mean()),
        "tot": float(r.sum()),
        "tot20": float(r20.sum()),
        "dd": float(dd),
        "ex_bd": ex_bd,
        "is": float(x[x.ts_entry < TS_VAL][col_r].sum()),
        "va": float(x[(x.ts_entry >= TS_VAL + PURGE) & (x.ts_entry < TS_OOS)][col_r].sum()),
        "oo": float(x[(x.ts_entry >= TS_OOS + PURGE) & (x.ts_entry < TS_DEC05)][col_r].sum()),
        "dsr": float(100.0 * dsr),
    }


def paired_day_boot(d_base: pd.DataFrame, d_cand: pd.DataFrame, n_boot: int = 10000) -> float:
    """Paired day-block bootstrap P(sum(cand) > sum(base)) on C6 daily series."""
    xb = run_c6_portfolio(d_base.dropna(subset=["r"]), "r", "xt", max_open=6)
    xc = run_c6_portfolio(d_cand.dropna(subset=["r"]), "r", "xt", max_open=6)
    db = xb.groupby(xb["xt"].to_numpy(np.int64) // 86400)["r"].sum()
    dc = xc.groupby(xc["xt"].to_numpy(np.int64) // 86400)["r"].sum()
    all_days = sorted(set(db.index) | set(dc.index))
    vb = np.array([db.get(d, 0.0) for d in all_days], dtype=float)
    vc = np.array([dc.get(d, 0.0) for d in all_days], dtype=float)
    diff = vc - vb
    rng = np.random.default_rng(42)
    idx = rng.integers(0, len(diff), size=(n_boot, len(diff)))
    return float(100.0 * (diff[idx].sum(axis=1) > 0).mean())


def main() -> None:
    print("Loading BTC EMA1597...", flush=True)
    b5_btc = pd.read_parquet(BF5_DIR / "BTCUSDT.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
    bts5 = b5_btc["ts"].to_numpy(np.int64); bcl5 = b5_btc["close"].to_numpy(float)
    btc_cg = pd.read_parquet(CG_DIR / "BTC_m30.parquet", columns=["ts", "close"]).sort_values("ts").reset_index(drop=True)
    bts30 = btc_cg["ts"].to_numpy(np.int64); bcl30 = btc_cg["close"].to_numpy(float)
    b_e1597 = lookup_ema_for_ts30(bts30, build_m30_ema_ext(bts5, bcl5, bts30, bcl30, 1597), 1800)
    btc_ema_map = {int(bts30[i]): float((bcl30[i] / b_e1597[i] - 1.0) * 100.0) for i in range(len(bts30)) if np.isfinite(b_e1597[i])}

    # Extract causal 30m spike signals + confirm events for ALL 3 TFs (30m, 5m, 3m)
    sl_rules = ["BASE_EXT25_FL3", "EXT25_FL15", "EXT_PAD25", "SPIKE_PAD25", "SPIKE_PAD10", "SPIKE_EXACT"]
    exit_modes = [
        "CHAND_3.25_TP8",
        "CHAND_3.25_BE1_TP8",
        "USER_BE1_TRAIL1_TP8",
        "USER_BE1_TRAIL1_INF",
        "USER_BE1_TRAIL1_TP2",
        "USER_BE15_TRAIL1_TP8",
        "USER_BE1_STEP05_TP8",
    ]
    tfs = [("30m", 1800), ("5m", 300), ("3m", 180)]

    # Store per-(tf, sl_rule, exit_mode) event rows
    records: list[dict[str, Any]] = []
    sl_stats: list[dict[str, Any]] = []

    for sym in SYMS_19:
        print(f"Processing {sym}...", flush=True)
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        upw = (hi - np.maximum(op, cl)) / np.maximum(1e-12, hi - lo)
        fd = df["fut_delta_usd"].to_numpy(float)
        sd = df["spot_delta_usd"].to_numpy(float)
        sqv = df["spot_qvol"].to_numpy(float)
        prem_c = df["prem_close_bp"].to_numpy(float)
        oi = df["oi_usd"].to_numpy(float)
        fd4h = pd.Series(fd).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(sd).rolling(8, min_periods=4).sum().to_numpy()
        fu_imb1 = np.where(qv > 0, fd / qv, np.nan)
        sp_imb1 = np.where(sqv > 0, sd / sqv, np.nan)
        oi_c4 = pd.Series(oi).pct_change(4).to_numpy() * 100.0
        dc = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))

        b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
        a_e1597 = lookup_ema_for_ts30(ts, build_m30_ema_ext(b5["ts"].to_numpy(np.int64), b5["close"].to_numpy(float), ts, cl, 1597), 1800)
        ts30_to_i = {int(ts[k]): k for k in range(len(ts))}

        # Load real 1m once -> resample exact 3m & 5m (starting 3d before TS_START for safety)
        (ts3, op3, hi3, lo3, cl3), (ts5, op5, hi5, lo5, cl5) = load_3m_5m_from_1m(sym, TS_START - 3 * 86400)
        ts3_map = {int(ts3[k]): k for k in range(len(ts3))}
        tf_data = {
            "30m": (ts, op, hi, lo, cl, 1800),
            "5m": (ts5, op5, hi5, lo5, cl5, 300),
            "3m": (ts3, op3, hi3, lo3, cl3, 180),
        }

        # Collect raw 30m spike bars (same exact PURE_OI base spike rule!)
        spikes: list[tuple[int, str]] = []
        n = len(ts)
        for i in range(300, n - 5):
            if ts[i] < TS_START or ts[i] + 1800 >= TS_DEC05:
                continue
            if np.isfinite(sz[i]) and sz[i] > 1.75:
                if fd4h[i] > 0 and sd4h[i] < 0 and prem_c[i] < 0 and upw[i] >= 0.35:
                    spikes.append((i, "short"))
            if np.isfinite(lz[i]) and lz[i] > 1.75:
                if rsi[i] > 52.0 and np.isfinite(sp_imb1[i]) and np.isfinite(fu_imb1[i]) and sp_imb1[i] > fu_imb1[i] and np.isfinite(oi_c4[i]) and oi_c4[i] > 0.0:
                    spikes.append((i, "long"))

        # Evaluate each TF independently with identical cooldown (prevent duplicate firing on same wave)
        for tf_name, sec in tfs:
            tb, ob, hb, lb, cb, _ = tf_data[tf_name]
            skip_until = {"short": 0, "long": 0}
            for sp_i, side in spikes:
                sp_ts = int(ts[sp_i])
                sp_close = sp_ts + 1800
                if sp_ts < skip_until[side]:
                    continue
                is_l = side == "long"
                sp_hi = float(hi[sp_i]); sp_lo = float(lo[sp_i])
                trig = sp_hi if is_l else sp_lo
                sp_ext = sp_lo if is_l else sp_hi
                run_ext = sp_ext

                # Search sub-bars strictly opening >= sp_close and closing <= sp_close + TTL_SEC
                k_start = int(np.searchsorted(tb, sp_close, side="left"))
                k_end = int(np.searchsorted(tb, sp_close + TTL_SEC - sec, side="right"))
                conf_k = -1
                for k in range(k_start, min(len(tb) - 2, k_end)):
                    if is_l:
                        if lb[k] < run_ext:
                            run_ext = float(lb[k])
                        if cb[k] > trig:
                            conf_k = k
                            break
                    else:
                        if hb[k] > run_ext:
                            run_ext = float(hb[k])
                        if cb[k] < trig:
                            conf_k = k
                            break
                if conf_k < 0:
                    continue
                conf_close = int(tb[conf_k]) + sec
                # Strictly causal last CLOSED 30m bar (open <= conf_close - 1800)
                ref30_ts = ((conf_close - 1800) // 1800) * 1800
                ri = ts30_to_i.get(ref30_ts)
                if ri is None or atr[ri] <= 0 or not np.isfinite(a_e1597[ri]):
                    continue
                bd15 = btc_ema_map.get(ref30_ts)
                if bd15 is None:
                    continue
                ep_cf = float(cb[conf_k])
                ad15 = (ep_cf / float(a_e1597[ri]) - 1.0) * 100.0
                oi_cf = float(oi_c4[ri]) if np.isfinite(oi_c4[ri]) else np.nan
                if not np.isfinite(oi_cf):
                    continue
                if is_l:
                    if not (bd15 > 0.5 and ad15 > 0.5 and oi_cf >= 0.0):
                        continue
                else:
                    if not (bd15 <= -5.0 and ad15 < 0.0 and oi_cf <= -0.5):
                        continue

                # Cooldown matches live 30m engine (next wave only after confirm_close + 3600s)
                skip_until[side] = conf_close + 1800
                # Map entry bar open to exact 3m index for unified intra-trade simulation!
                # FIX: 5m closes (:05/:10/:20/:25) aren't always % 180 == 0 -> use searchsorted (next 3m open >= conf_close)
                entry_ts = conf_close
                if entry_ts >= TS_DEC05:
                    continue
                k3_0 = int(np.searchsorted(ts3, entry_ts, side="left"))
                if k3_0 >= len(ts3) - 10 or (int(ts3[k3_0]) - entry_ts) > 300:
                    continue
                # Entry price uses exact TF next-bar open when 5m doesn't land on 3m boundary
                ep_map = tf_data[tf_name]
                k_ep = conf_k + 1
                ep = float(ep_map[1][k_ep]) if k_ep < len(ep_map[1]) else float(op3[k3_0])
                at = float(atr[ri])
                if tf_name == "3m":
                    # record SL width stats across rules
                    for sr in sl_rules:
                        slp = sl_from_rule(sr, side, ep, sp_ext, run_ext, at)
                        if np.isfinite(slp):
                            risk_pct = abs(ep - slp) / ep * 100.0
                            fee10_r = (0.0010 * ep) / abs(ep - slp)
                            sl_stats.append({"tf": tf_name, "sl_rule": sr, "risk_pct": risk_pct, "risk_atr": abs(ep - slp) / at, "fee10_r": fee10_r})

                for sr in sl_rules:
                    slp = sl_from_rule(sr, side, ep, sp_ext, run_ext, at)
                    if not np.isfinite(slp):
                        continue
                    for em in exit_modes:
                        # Skip redundant crosses to keep runtime fast (~10-20s) while keeping full key matrix!
                        if sr not in ("BASE_EXT25_FL3", "EXT_PAD25", "SPIKE_PAD10", "SPIKE_EXACT", "EXT25_FL15", "SPIKE_PAD25"):
                            continue
                        if tf_name != "3m" and sr not in ("BASE_EXT25_FL3", "SPIKE_PAD10", "EXT_PAD25"):
                            continue
                        if tf_name != "3m" and em not in ("CHAND_3.25_TP8", "USER_BE1_TRAIL1_TP8", "USER_BE1_TRAIL1_TP2"):
                            continue
                        r10, xt = sim_3m_exit(ts3, op3, hi3, lo3, cl3, k3_0, side, slp, at, em, rt_bp=10.0, slip_r=0.0)
                        r20, _ = sim_3m_exit(ts3, op3, hi3, lo3, cl3, k3_0, side, slp, at, em, rt_bp=20.0, slip_r=0.15)
                        records.append({
                            "tf": tf_name, "sl_rule": sr, "exit": em, "sym": sym, "side": side,
                            "ts_entry": entry_ts, "xt": xt, "r": r10, "r20": r20,
                        })

    D = pd.DataFrame(records)
    S = pd.DataFrame(sl_stats)
    print(f"\nTotal simulated trade rows: {len(D):,}")

    print("\n=== 1. SL WIDTH & FEE-DRAG ANATOMY (3m BOS, OV19, 522d) ===")
    print(S.groupby("sl_rule")[["risk_pct", "risk_atr", "fee10_r"]].median().rename(
        columns={"risk_pct": "med_SL%", "risk_atr": "med_SL/ATR30", "fee10_r": "med_10bpFee_in_R"}
    ).to_string(float_format=lambda x: f"{x:.3f}"))

    print("\n=== 2. ENTRY TF COMPARISON (30m vs 5m vs 3m BOS) — EXACT 3M EXIT SIM, C6 ===")
    for sr in ("BASE_EXT25_FL3", "EXT_PAD25", "SPIKE_PAD10"):
        print(f"\n--- SL = {sr} ---")
        for em in ("CHAND_3.25_TP8", "USER_BE1_TRAIL1_TP8", "USER_BE1_TRAIL1_TP2"):
            for tf_name in ("30m", "5m", "3m"):
                sub = D[(D.tf == tf_name) & (D.sl_rule == sr) & (D.exit == em)]
                pk = summarize(sub, "r", "xt", col_r20="r20")
                print(f"  {tf_name:3s} | {em:20s} | n={pk['n']:3d} WR={pk['wr']:4.1f}% PF={pk['pf']:4.2f} Avg={pk['avg']:+.3f}R Tot={pk['tot']:+6.1f}R (20bp:{pk['tot20']:+6.1f}) exBD={pk['ex_bd']:+5.1f} DD={pk['dd']:5.1f} | IS={pk['is']:+5.1f} VA={pk['va']:+5.1f} OO={pk['oo']:+5.1f} | DSR={pk['dsr']:4.1f}%")

    print("\n=== 3. FULL 3m BOS MATRIX: ALL SL RULES x ALL EXIT MODES (OV19, 522d, C6) ===")
    d_base = D[(D.tf == "30m") & (D.sl_rule == "BASE_EXT25_FL3") & (D.exit == "CHAND_3.25_TP8")]
    pk_b = summarize(d_base, "r", "xt", col_r20="r20")
    print(f"  [LIVE BASELINE 30m | BASE_EXT25_FL3 | CHAND_3.25_TP8]: n={pk_b['n']:3d} WR={pk_b['wr']:4.1f}% PF={pk_b['pf']:4.2f} Tot={pk_b['tot']:+6.1f}R (20bp:{pk_b['tot20']:+6.1f}) DD={pk_b['dd']:5.1f} IS={pk_b['is']:+5.1f} VA={pk_b['va']:+5.1f} OO={pk_b['oo']:+5.1f} DSR={pk_b['dsr']:4.1f}%")
    for tf_chk in ("30m", "5m"):
        for sr_chk in ("BASE_EXT25_FL3", "EXT_PAD25", "SPIKE_PAD10"):
            for em_chk in ("CHAND_3.25_TP8", "USER_BE1_TRAIL1_TP8", "USER_BE1_TRAIL1_TP2"):
                if tf_chk == "30m" and sr_chk == "BASE_EXT25_FL3" and em_chk == "CHAND_3.25_TP8":
                    continue
                sc = D[(D.tf == tf_chk) & (D.sl_rule == sr_chk) & (D.exit == em_chk)]
                if len(sc) < 10:
                    continue
                pkc = summarize(sc, "r", "xt", col_r20="r20")
                pbc = paired_day_boot(d_base, sc, n_boot=5000)
                print(f"  [{tf_chk:3s} | {sr_chk:14s} | {em_chk:20s}]: n={pkc['n']:3d} WR={pkc['wr']:4.1f}% PF={pkc['pf']:4.2f} Tot={pkc['tot']:+6.1f}R (20bp:{pkc['tot20']:+6.1f}) DD={pkc['dd']:5.1f} DSR={pkc['dsr']:4.1f}% P>base={pbc:4.1f}%")
    print()
    rows_out = []
    for sr in sl_rules:
        for em in exit_modes:
            sub = D[(D.tf == "3m") & (D.sl_rule == sr) & (D.exit == em)]
            if len(sub) < 5:
                continue
            pk = summarize(sub, "r", "xt", col_r20="r20")
            pb = paired_day_boot(d_base, sub, n_boot=5000)
            rows_out.append({"sl_rule": sr, "exit": em, **pk, "p_gt_base": pb})
    rdf = pd.DataFrame(rows_out).sort_values("tot", ascending=False).reset_index(drop=True)
    for _, row in rdf.head(25).iterrows():
        print(f"  3m | {row['sl_rule']:14s} | {row['exit']:20s} | n={int(row['n']):3d} WR={row['wr']:4.1f}% PF={row['pf']:4.2f} Tot={row['tot']:+6.1f}R (20bp:{row['tot20']:+6.1f}) exBD={row['ex_bd']:+5.1f} DD={row['dd']:5.1f} | IS={row['is']:+5.1f} VA={row['va']:+5.1f} OO={row['oo']:+5.1f} | DSR={row['dsr']:4.1f}% P>base={row['p_gt_base']:4.1f}%")
    print("\n--- BOTTOM 5 (WORST) ---")
    for _, row in rdf.tail(5).iterrows():
        print(f"  3m | {row['sl_rule']:14s} | {row['exit']:20s} | n={int(row['n']):3d} WR={row['wr']:4.1f}% PF={row['pf']:4.2f} Tot={row['tot']:+6.1f}R (20bp:{row['tot20']:+6.1f}) DD={row['dd']:5.1f} | IS={row['is']:+5.1f} VA={row['va']:+5.1f} OO={row['oo']:+5.1f} | DSR={row['dsr']:4.1f}% P>base={row['p_gt_base']:4.1f}%")
    out_csv = REPO / "research" / "ab_user_3m_sl_trail_19a.csv"
    rdf.to_csv(out_csv, index=False)
    print(f"\nSaved -> {out_csv}")


if __name__ == "__main__":
    main()

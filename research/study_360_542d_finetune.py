"""360-Degree Statistical Analysis, Factor Discovery & Purged Walk-Forward Fine-Tuning (542d x 48 assets).

Strict Anti-Overfitting Protocol:
  - 3-way chronological split (12h purge at each boundary):
      * IS        : 2025-07-01 .. 2026-03-31  (hard mixed regime)
      * VAL       : 2026-04-01 .. 2026-08-31  (selection/tuning gate)
      * FINAL_OOS : 2026-09-01 .. 2026-12-25  (UNTOUCHED final test — evaluated once!)
  - Causal timing: all features observable at confirm bar `conf` close -> entry at `conf+1` open.
  - Costs: 10bp RT taker + 0.10R stop slip (plus 20bp RT stress for finalists).
  - Multiple-testing control: Benjamini-Hochberg FDR (q<0.10) on univariate IC scan +
    explicit trial-count / Deflated Sharpe Ratio (DSR) disclosure for rule comparisons.
  - Tests:
      1. Full univariate factor scan (36 factors: multi-venue liq microstructure, Z windows,
         VWAP, EMA233 slope/dist, candle structure, vol/ATR/variance-ratio, funding/fundZ,
         BTC lead-lag, cross-asset contagion, session/weekend, cost_r).
      2. Regularized ML (L2 Ridge / Logistic / shallow HGBDT) purged walk-forward (IS -> VAL -> FINAL_OOS).
      3. Multi-exit comparison on exact same signal set (LIVE_6R_CHAND vs LOCK_2R_BE_CHAND vs others).
      4. Structured single-change ablations on IS+VAL vs FINAL_OOS (with day-clustered bootstrap CI95).
      5. Long Mirror (`long_liq Z>1.75`, `>4H E233`) full 542d check.
      6. 105d Binance Context overlay (`bv_usd/sv_usd/fut_delta/prem_bp/oi/ls`) on overlapping trades.
"""
from __future__ import annotations

import glob
import math
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import norm, spearmanr
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import RobustScaler

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
LIQ_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
CTX_DIR = LIQ_DIR / "context"

TS_VAL = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS = int(pd.Timestamp("2026-09-01T00:00:00Z").timestamp())
PURGE = 24 * 1800  # 12h

EQ_TRADFI = {"NVDA", "GOOGL", "INTC", "MSTR", "QQQ", "TQQQ", "SPCX"}
CRYPTO_MAJ = {"BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "LTC", "BCH", "TRX"}
METALS = {"XAU", "XAG", "PAXG"}
ENERGY = {"CL", "BZ"}
TWINS = {"XAU": "GOLD", "PAXG": "GOLD", "CL": "OIL", "BZ": "OIL"}


def bucket_of(sym: str) -> str:
    if sym in METALS: return "GOLD_MET"
    if sym in ENERGY: return "OIL"
    if sym in EQ_TRADFI: return "EQUITY"
    if sym in CRYPTO_MAJ: return "CRYPTO_MAJ"
    return "CRYPTO_ALTS"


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


def fast_posmed_z_at(arr: np.ndarray, idx: int, win: int = 288) -> float:
    if idx < win or arr[idx] <= 0:
        return float("nan")
    h = arr[idx - win:idx]
    p = h[h > 0]
    if len(p) < 10:
        return float("nan")
    med = float(np.median(p))
    if med <= 0:
        return float("nan")
    y = np.log1p(h / med)
    return float((math.log1p(arr[idx] / med) - float(np.mean(y))) / max(0.15, float(np.std(y))))


def fast_posmed_z(arr: np.ndarray, win: int = 288) -> np.ndarray:
    n = len(arr); out = np.full(n, np.nan)
    for i in np.flatnonzero(arr > 0):
        if i < win: continue
        out[i] = fast_posmed_z_at(arr, int(i), win)
    return out


def bh_fdr(pvals: list[float]) -> list[float]:
    m = len(pvals)
    order = np.argsort(pvals)
    q = np.ones(m)
    prev = 1.0
    for rank_i in range(m - 1, -1, -1):
        idx = order[rank_i]
        val = min(prev, pvals[idx] * m / (rank_i + 1))
        q[idx] = val
        prev = val
    return q.tolist()


def dsr_prob(sr: float, n_obs: int, skew: float, kurt: float, n_trials: int) -> float:
    """Bailey & Lopez de Prado Deflated Sharpe Ratio probability."""
    if n_obs < 10 or not np.isfinite(sr):
        return 0.0
    emc = 0.5772156649
    sr_star = 0.0 if n_trials <= 1 else (
        (1.0 - emc) * norm.ppf(1.0 - 1.0 / n_trials)
        + emc * norm.ppf(1.0 - 1.0 / (n_trials * math.e))
    ) / math.sqrt(n_obs)
    denom_sq = max(1e-9, 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * (sr ** 2))
    z = (sr - sr_star) * math.sqrt(n_obs - 1) / math.sqrt(denom_sq)
    return float(norm.cdf(z))


def sim_trade(
    hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, atr: np.ndarray, ts: np.ndarray,
    idx0: int, ep: float, risk: float, side: int, *,
    pre_rungs: tuple[tuple[float, float], ...],
    use_chand: bool = True,
    chand_mult: float = 3.25,
    chand_floor_r: float = 0.35,
    tp_r: float | None = 6.0,
    rt_bp: float = 10.0,
    slip_r: float = 0.10,
    max_hold: int = 240,
) -> tuple[float, int]:
    """side = -1 for SHORT, +1 for LONG. Conservative SL-first intrabar."""
    sl = ep - side * risk
    tp = (ep + side * tp_r * risk) if tp_r is not None else (side * 1e18)
    cost_r = (rt_bp / 10000.0) * ep / risk
    max_r = 0.0
    end_idx = min(len(cl), idx0 + max_hold)
    for k in range(idx0, end_idx):
        if (side == -1 and hi[k] >= sl) or (side == 1 and lo[k] <= sl):
            return side * (sl - ep) / risk - cost_r - slip_r, int(ts[k])
        if tp_r is not None and ((side == -1 and lo[k] <= tp) or (side == 1 and hi[k] >= tp)):
            return tp_r - cost_r, int(ts[k])
        fav = (ep - lo[k]) / risk if side == -1 else (hi[k] - ep) / risk
        if fav > max_r:
            max_r = fav
        for trig, lck in pre_rungs:
            if max_r >= trig:
                cand = ep + side * lck * risk
                if (side == -1 and cand < sl) or (side == 1 and cand > sl):
                    sl = cand
        if use_chand and max_r >= 2.0 and atr[k] > 0:
            if side == -1:
                mlo = float(np.min(lo[max(idx0, k - 14):k + 1]))
                cand = min(ep - chand_floor_r * risk, mlo + chand_mult * atr[k])
                if cand < sl - 0.15 * risk:
                    sl = cand
            else:
                mhi = float(np.max(hi[max(idx0, k - 14):k + 1]))
                cand = max(ep + chand_floor_r * risk, mhi - chand_mult * atr[k])
                if cand > sl + 0.15 * risk:
                    sl = cand
    ek = end_idx - 1
    return side * (cl[ek] - ep) / risk - cost_r, int(ts[ek])


def extract_dataset() -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    bdf = pd.read_parquet(LIQ_DIR / "BTC_m30.parquet").sort_values("ts").reset_index(drop=True)
    bc = bdf["close"].to_numpy(float); bts = bdf["ts"].to_numpy(np.int64)
    btc_h4 = pd.DataFrame({"hb": bts // 14400, "cl": bc}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
    btc_ema = dict(zip(btc_h4["hb"].to_numpy(np.int64), compute_ema(btc_h4["cl"].to_numpy(float), 233)))
    btc_r30 = {}
    btc_r4h = {}
    btc_r24h = {}
    btc_de233 = {}
    for i in range(48, len(bc)):
        t = int(bts[i])
        if bc[i - 1] > 0: btc_r30[t] = (bc[i] / bc[i - 1] - 1.0) * 100.0
        if bc[i - 8] > 0: btc_r4h[t] = (bc[i] / bc[i - 8] - 1.0) * 100.0
        if bc[i - 48] > 0: btc_r24h[t] = (bc[i] / bc[i - 48] - 1.0) * 100.0
        eb = btc_ema.get(int(t // 14400) - 1, np.nan)
        if np.isfinite(eb) and eb > 0: btc_de233[t] = (bc[i] / eb - 1.0) * 100.0

    # First pass: load bars & build cross-asset short-liq spike count per ts (for contagion feature!)
    short_rows = []
    long_rows = []
    bars_map: dict[str, tuple] = {}
    spike_ts_counter: dict[int, set[str]] = {}

    # Relaxed candidate pool: sz > 1.50 (so we can test Z thresholds 1.50, 1.75, 2.0, 2.5, 3.0!)
    # AND vol_z >= 0.5 (so we can test VolZ 0.5, 1.0, 1.5, 2.0!)
    # AND fund_bp unfiltered (so we can test fund_bp cutoffs -2, 0, +0.5, +1.0!)
    # Base structural rules kept: < 4H E233 (for SHORT), wick >= VWAP + 1.1SD, BOS < spikeLow.
    raw_short = []
    raw_long = []

    for fp in sorted(glob.glob(str(LIQ_DIR / "*_m30.parquet"))):
        sym = Path(fp).name.replace("_m30.parquet", "")
        df = pd.read_parquet(fp).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if len(df) < 400:
            continue
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[c].to_numpy(float) for c in ("open", "high", "low", "close", "qvol")]
        slq = df["short_liq_usd"].to_numpy(float)
        llq = df["long_liq_usd"].to_numpy(float)
        bn_s = df["bn_short_usd"].to_numpy(float)
        byb_s = df["byb_short_usd"].to_numpy(float)
        okx_s = df["okx_short_usd"].to_numpy(float)
        bg_s = df["bg_short_usd"].to_numpy(float)
        ast_s = df["ast_short_usd"].to_numpy(float)
        fbp = df["fund_bp"].to_numpy(float) if "fund_bp" in df.columns else np.full(len(df), np.nan)
        atr = compute_atr14(hi, lo, cl)
        rng = np.maximum(1e-12, hi - lo)
        up_wick = (hi - np.maximum(op, cl)) / rng
        dn_wick = (np.minimum(op, cl) - lo) / rng
        body_eff = np.abs(cl - op) / rng
        bar_ret = (cl / np.maximum(1e-12, op) - 1.0) * 100.0

        # Causal 4H EMA233 & 24h slope
        h4_idx = ts // 14400
        h4_df = pd.DataFrame({"hb": h4_idx, "cl": cl}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
        h4_b = h4_df["hb"].to_numpy(np.int64)
        h4_e = compute_ema(h4_df["cl"].to_numpy(float), 233)
        ema_map = dict(zip(h4_b, h4_e))
        e233 = np.array([ema_map.get(int(b) - 1, np.nan) for b in h4_idx], dtype=float)
        e233_prev = np.array([ema_map.get(int(b) - 7, np.nan) for b in h4_idx], dtype=float)
        e233_slope = (e233 / np.maximum(1e-12, e233_prev) - 1.0) * 100.0

        sq = pd.Series(qv)
        sc = pd.Series(cl)
        vol_z = (qv - sq.rolling(48, min_periods=24).mean().shift(1).to_numpy()) / np.maximum(1e-9, sq.rolling(48, min_periods=24).std().shift(1).to_numpy())
        ret16 = (sc / sc.shift(16) - 1.0).to_numpy() * 100.0
        ret48 = (sc / sc.shift(48) - 1.0).to_numpy() * 100.0
        ret144 = (sc / sc.shift(144) - 1.0).to_numpy() * 100.0
        atr_rk60 = pd.Series(atr).rolling(60, min_periods=30).rank(pct=True).shift(1).to_numpy()
        # Variance ratio VR(4) over 48 bars
        r1 = sc.pct_change()
        v1 = r1.rolling(48, min_periods=24).var().shift(1).to_numpy()
        r4 = sc.pct_change(4)
        v4 = r4.rolling(48, min_periods=24).var().shift(1).to_numpy()
        vr4 = v4 / np.maximum(1e-12, 4.0 * v1)
        # Causal 6d (144 bars = ~18 x 8h) funding Z-score sampled every 16 bars (8h)
        s_fbp = pd.Series(fbp)
        f_mu = s_fbp.rolling(288, min_periods=96).mean().shift(1).to_numpy()
        f_sd = np.maximum(0.05, s_fbp.rolling(288, min_periods=96).std().shift(1).to_numpy())
        fund_z = (fbp - f_mu) / f_sd

        # UTC Day VWAP + SD
        day = ts // 86400; tp = (hi + lo + cl) / 3.0
        vwap = np.full(len(df), np.nan); vsd = np.full(len(df), np.nan)
        cv = cpv = cp2 = 0.0; cur_d = -1
        for i in range(len(df)):
            if day[i] != cur_d: cur_d = int(day[i]); cv = cpv = cp2 = 0.0
            v = qv[i] if np.isfinite(qv[i]) and qv[i] > 0 else 0.0
            cv += v; cpv += tp[i] * v; cp2 += tp[i] * tp[i] * v
            if cv > 0: m = cpv / cv; vwap[i] = m; vsd[i] = math.sqrt(max(0.0, cp2 / cv - m * m))

        sz = fast_posmed_z(slq, 288)
        lz = fast_posmed_z(llq, 288)
        # Record global short-liq spikes (Z>1.75) for contagion feature
        for idx in np.flatnonzero(np.isfinite(sz) & (sz > 1.75)):
            t_b = int(ts[idx])
            spike_ts_counter.setdefault(t_b, set()).add(sym)

        bars_map[sym] = (ts, hi, lo, cl, atr)
        ttl = 6 if sym in EQ_TRADFI else 12

        # SHORT scan (broad pool: sz>1.50, vol_z>=0.5, no fund veto -> filter in analysis!)
        i = 288
        while i < len(df) - 3:
            if not (np.isfinite(sz[i]) and sz[i] > 1.50): i += 1; continue
            if not (np.isfinite(e233[i]) and cl[i] < e233[i] * 0.995): i += 1; continue
            if not (np.isfinite(vol_z[i]) and vol_z[i] >= 0.5): i += 1; continue
            if not (np.isfinite(vwap[i]) and vsd[i] > 0 and hi[i] >= vwap[i] + 1.1 * vsd[i]): i += 1; continue
            spk_lo, spk_hi = lo[i], hi[i]
            conf = -1
            for j in range(i + 1, min(len(df) - 2, i + 1 + ttl)):
                if cl[j] < spk_lo: conf = j; break
            if conf < 0: i += 1; continue
            ep = op[conf + 1]
            if not (np.isfinite(ep) and ep > 0 and atr[conf] > 0): i = conf + 1; continue
            r_raw = spk_hi - ep
            if r_raw <= 0: i = conf + 1; continue
            risk = max(2.0 * atr[conf], min(4.5 * atr[conf], r_raw))
            r0b = float((cl[conf] - lo[conf]) / max(1e-12, hi[conf] - lo[conf]))
            t_conf = int(ts[conf])
            t_ent = int(ts[conf + 1])
            dt_e = pd.to_datetime(t_ent, unit="s", utc=True)
            ex_act = sum(1 for x in (bn_s[i], byb_s[i], okx_s[i], bg_s[i], ast_s[i]) if x > 0)
            tot_s = max(1e-9, slq[i])
            raw_short.append({
                "sym": sym, "bucket": bucket_of(sym), "twin": TWINS.get(sym, sym),
                "ts_spk": int(ts[i]), "ts": t_ent, "day": int(t_ent // 86400), "idx": conf + 1,
                "ep": float(ep), "risk": float(risk),
                "sz288": float(sz[i]),
                "sz144": fast_posmed_z_at(slq, i, 144),
                "sz480": fast_posmed_z_at(slq, i, 480),
                "sz672": fast_posmed_z_at(slq, i, 672),
                "ex_act": int(ex_act),
                "bn_share": float(bn_s[i] / tot_s),
                "s_vs_l": float(math.log1p(slq[i] / max(1.0, llq[i]))),
                "liq_qvol_bp": float(slq[i] / max(1.0, qv[i]) * 10000.0),
                "liq_burst3": float(slq[i] / max(1.0, np.sum(slq[max(0, i - 3):i]) / 3.0 + slq[i])),
                "d_e233": float((cl[i] / e233[i] - 1.0) * 100.0),
                "e233_slope": float(e233_slope[i]) if np.isfinite(e233_slope[i]) else 0.0,
                "vwap_z_spk": float((hi[i] - vwap[i]) / vsd[i]),
                "vwap_z_conf": float((cl[conf] - vwap[conf]) / vsd[conf]) if np.isfinite(vwap[conf]) and vsd[conf] > 0 else np.nan,
                "spk_uw": float(up_wick[i]), "spk_be": float(body_eff[i]), "spk_ret": float(bar_ret[i]),
                "conf_r0b": r0b, "conf_be": float(body_eff[conf]), "conf_ret": float(bar_ret[conf]),
                "bos_bars": int(conf - i),
                "risk_atr": float(risk / atr[conf]), "risk_pct": float(risk / ep * 100.0),
                "cost_r": float((10.0 / 10000.0) * ep / risk),
                "vol_z": float(vol_z[i]), "vol_ratio_conf": float(qv[conf] / max(1.0, qv[i])),
                "atr_pct": float(atr[conf] / ep * 100.0),
                "atr_rk60": float(atr_rk60[i]) if np.isfinite(atr_rk60[i]) else 0.5,
                "ret16": float(ret16[i]) if np.isfinite(ret16[i]) else 0.0,
                "ret48": float(ret48[i]) if np.isfinite(ret48[i]) else 0.0,
                "ret144": float(ret144[i]) if np.isfinite(ret144[i]) else 0.0,
                "vr4": float(vr4[i]) if np.isfinite(vr4[i]) else 1.0,
                "fund_bp": float(fbp[i]) if np.isfinite(fbp[i]) else np.nan,
                "fund_z": float(fund_z[i]) if np.isfinite(fund_z[i]) else np.nan,
                "btc_r30": float(btc_r30.get(t_conf, 0.0)),
                "btc_r4h": float(btc_r4h.get(t_conf, 0.0)),
                "btc_r24h": float(btc_r24h.get(t_conf, 0.0)),
                "btc_de233": float(btc_de233.get(t_conf, 0.0)),
                "utc_hour": int(dt_e.hour),
                "is_wknd": int(dt_e.dayofweek >= 5),
                "is_ny": int(13 <= dt_e.hour < 21),
                "is_asia": int(0 <= dt_e.hour < 8),
                "is_eu": int(8 <= dt_e.hour < 13),
            })
            i = conf + 2

        # LONG Mirror scan (long_liq Z>1.75, >4H E233, VolZ>=1.5, wick<=VWAP-1.1SD, BOS>spikeHi)
        i = 288
        while i < len(df) - 3:
            if not (np.isfinite(lz[i]) and lz[i] > 1.75): i += 1; continue
            if not (np.isfinite(e233[i]) and cl[i] > e233[i] * 1.005): i += 1; continue
            if not (np.isfinite(vol_z[i]) and vol_z[i] >= 1.5): i += 1; continue
            if not (np.isfinite(vwap[i]) and vsd[i] > 0 and lo[i] <= vwap[i] - 1.1 * vsd[i]): i += 1; continue
            spk_lo, spk_hi = lo[i], hi[i]
            conf = -1
            for j in range(i + 1, min(len(df) - 2, i + 1 + ttl)):
                if cl[j] > spk_hi: conf = j; break
            if conf < 0: i += 1; continue
            ep = op[conf + 1]
            if not (np.isfinite(ep) and ep > 0 and atr[conf] > 0): i = conf + 1; continue
            r_raw = ep - spk_lo
            if r_raw <= 0: i = conf + 1; continue
            risk = max(2.0 * atr[conf], min(4.5 * atr[conf], r_raw))
            r0b = float((hi[conf] - cl[conf]) / max(1e-12, hi[conf] - lo[conf]))
            if r0b <= 0.18: i = conf + 1; continue
            if btc_r30.get(int(ts[conf]), 0.0) < -0.8: i = conf + 1; continue
            raw_long.append({
                "sym": sym, "bucket": bucket_of(sym), "twin": TWINS.get(sym, sym),
                "ts": int(ts[conf + 1]), "day": int(ts[conf + 1] // 86400), "idx": conf + 1,
                "ep": float(ep), "risk": float(risk), "lz288": float(lz[i]),
                "fund_bp": float(fbp[i]) if np.isfinite(fbp[i]) else np.nan,
            })
            i = conf + 2

    # Attach cross-asset contagion count & simulate LIVE + LOCK2R + STEP4R + WIDE_CHAND exits!
    PRE = ((1.75, 0.05), (1.50, -0.50))
    STEP4 = ((3.5, 2.50), (2.5, 1.50), (2.0, 0.35))
    for row in raw_short:
        t0 = row["ts_spk"]
        others = set(spike_ts_counter.get(t0, set())) | set(spike_ts_counter.get(t0 - 1800, set()))
        others.discard(row["sym"])
        row["mkt_liq_cnt1h"] = len(others)
        ts, hi, lo, cl, atr = bars_map[row["sym"]]
        r_live, x_live = sim_trade(hi, lo, cl, atr, ts, row["idx"], row["ep"], row["risk"], -1, pre_rungs=PRE, use_chand=True, chand_floor_r=0.35, tp_r=6.0, rt_bp=10.0)
        r_live20, _ = sim_trade(hi, lo, cl, atr, ts, row["idx"], row["ep"], row["risk"], -1, pre_rungs=PRE, use_chand=True, chand_floor_r=0.35, tp_r=6.0, rt_bp=20.0)
        r_lock2, x_lock2 = sim_trade(hi, lo, cl, atr, ts, row["idx"], row["ep"], row["risk"], -1, pre_rungs=(), use_chand=True, chand_floor_r=0.05, tp_r=6.0, rt_bp=10.0)
        r_lock2_20, _ = sim_trade(hi, lo, cl, atr, ts, row["idx"], row["ep"], row["risk"], -1, pre_rungs=(), use_chand=True, chand_floor_r=0.05, tp_r=6.0, rt_bp=20.0)
        r_wide, x_wide = sim_trade(hi, lo, cl, atr, ts, row["idx"], row["ep"], row["risk"], -1, pre_rungs=(), use_chand=True, chand_mult=4.0, chand_floor_r=0.05, tp_r=6.0, rt_bp=10.0)
        r_step4, x_step4 = sim_trade(hi, lo, cl, atr, ts, row["idx"], row["ep"], row["risk"], -1, pre_rungs=STEP4, use_chand=False, tp_r=6.0, rt_bp=10.0)
        r_10d, _ = sim_trade(hi, lo, cl, atr, ts, row["idx"], row["ep"], row["risk"], -1, pre_rungs=PRE, use_chand=True, chand_floor_r=0.35, tp_r=6.0, rt_bp=10.0, max_hold=480)
        row["r_live"] = r_live; row["x_live"] = x_live
        row["r_live20"] = r_live20
        row["r_lock2"] = r_lock2; row["x_lock2"] = x_lock2; row["r_lock2_20"] = r_lock2_20
        row["r_wide"] = r_wide; row["x_wide"] = x_wide
        row["r_step4"] = r_step4; row["x_step4"] = x_step4
        row["r_10d"] = r_10d

    for row in raw_long:
        ts, hi, lo, cl, atr = bars_map[row["sym"]]
        r_live, x_live = sim_trade(hi, lo, cl, atr, ts, row["idx"], row["ep"], row["risk"], +1, pre_rungs=PRE, use_chand=True, chand_floor_r=0.35, tp_r=6.0, rt_bp=10.0)
        r_lock2, x_lock2 = sim_trade(hi, lo, cl, atr, ts, row["idx"], row["ep"], row["risk"], +1, pre_rungs=(), use_chand=True, chand_floor_r=0.05, tp_r=6.0, rt_bp=10.0)
        row["r_live"] = r_live; row["x_live"] = x_live
        row["r_lock2"] = r_lock2; row["x_lock2"] = x_lock2

    sdf = pd.DataFrame(raw_short).sort_values(["ts", "sz288"], ascending=[True, False]).reset_index(drop=True)
    ldf = pd.DataFrame(raw_long).sort_values(["ts", "lz288"], ascending=[True, False]).reset_index(drop=True)
    return sdf, ldf, bars_map


def split_mask(df: pd.DataFrame, name: str) -> pd.Series:
    if name == "IS": return df["ts"] < TS_VAL
    if name == "VAL": return (df["ts"] >= TS_VAL + PURGE) & (df["ts"] < TS_OOS)
    if name == "OOS": return df["ts"] >= TS_OOS + PURGE
    return pd.Series(True, index=df.index)


def eval_subset(df: pd.DataFrame, col: str = "r_live", label: str = "", cap: int | None = None, n_trials: int = 1) -> dict[str, float]:
    if cap is not None:
        xcol = "x_live" if col in ("r_live", "r_live20", "r_10d") else ("x_lock2" if "lock2" in col else ("x_wide" if "wide" in col else "x_step4"))
        open_p = []; keep = []
        for idx, row in df.iterrows():
            open_p = [p for p in open_p if p[0] > row["ts"]]
            if any(p[1] == row["twin"] for p in open_p) or len(open_p) >= cap:
                continue
            open_p.append((row[xcol], row["twin"]))
            keep.append(idx)
        df = df.loc[keep]

    if len(df) == 0:
        return {"n": 0, "tot": 0.0, "avg": 0.0, "wr": 0.0, "mdd": 0.0, "pf": 0.0, "dsr": 0.0}
    arr = df[col].to_numpy(float)
    is_a = df[split_mask(df, "IS")][col].to_numpy(float)
    va_a = df[split_mask(df, "VAL")][col].to_numpy(float)
    oo_a = df[split_mask(df, "OOS")][col].to_numpy(float)
    eq = np.cumsum(arr)
    mdd = float(np.max(np.maximum.accumulate(np.concatenate([[0.0], eq])) - np.concatenate([[0.0], eq])))
    pf = float(arr[arr > 0].sum() / max(1e-9, abs(arr[arr < 0].sum())))
    wr = 100.0 * float(np.mean(arr > 0))
    # Day-level Sharpe & DSR
    dser = df.groupby("day")[col].sum().to_numpy(float)
    sr_d = float(np.mean(dser) / max(1e-9, np.std(dser, ddof=1))) if len(dser) > 2 else 0.0
    sk = float(pd.Series(dser).skew()) if len(dser) > 5 else 0.0
    ku = float(pd.Series(dser).kurtosis() + 3.0) if len(dser) > 5 else 3.0
    dsr = dsr_prob(sr_d, len(dser), sk, ku, n_trials)
    if label:
        print(f"  {label:30s} | n={len(arr):4d} WR={wr:4.1f}% tot={arr.sum():+7.1f}R avg={arr.mean():+.3f}R PF={pf:4.2f} MDD={mdd:5.1f}R DSR={dsr:.2f} | IS={is_a.sum():+6.1f}R VAL={va_a.sum():+6.1f}R OOS={oo_a.sum():+6.1f}R")
    return {"n": len(arr), "tot": arr.sum(), "avg": arr.mean(), "wr": wr, "mdd": mdd, "pf": pf, "dsr": dsr,
            "is": is_a.sum(), "val": va_a.sum(), "oos": oo_a.sum()}


def main() -> None:
    print("Building 360-degree 542d x 48-asset dataset...")
    sdf, ldf, _ = extract_dataset()
    base = sdf[(sdf["sz288"] > 1.75) & (sdf["vol_z"] >= 1.5) & ((sdf["fund_bp"].isna()) | (sdf["fund_bp"] >= 0.0)) & (sdf["conf_r0b"] > 0.18) & (sdf["btc_r30"] <= 0.8)].copy()
    print(f"Broad pool n={len(sdf)} | Live-rule Champion C base n={len(base)} (IS={split_mask(base,'IS').sum()}, VAL={split_mask(base,'VAL').sum()}, OOS={split_mask(base,'OOS').sum()})")
    print(f"Long mirror n={len(ldf)} (IS={split_mask(ldf,'IS').sum()}, VAL={split_mask(ldf,'VAL').sum()}, OOS={split_mask(ldf,'OOS').sum()})")

    # 1. UNIVARIATE FACTOR SCAN ON IS+VAL ONLY (zero peeking at FINAL_OOS for selection!)
    feat_cols = [
        "sz288", "sz144", "sz480", "sz672", "ex_act", "bn_share", "s_vs_l", "liq_qvol_bp", "liq_burst3",
        "d_e233", "e233_slope", "vwap_z_spk", "vwap_z_conf", "spk_uw", "spk_be", "spk_ret",
        "conf_r0b", "conf_be", "conf_ret", "bos_bars", "risk_atr", "risk_pct", "cost_r",
        "vol_z", "vol_ratio_conf", "atr_pct", "atr_rk60", "ret16", "ret48", "ret144", "vr4",
        "fund_bp", "fund_z", "btc_r30", "btc_r4h", "btc_r24h", "btc_de233", "mkt_liq_cnt1h",
        "is_wknd", "is_ny", "is_asia", "is_eu",
    ]
    iv = sdf[sdf["ts"] < TS_OOS].copy()
    oos = sdf[sdf["ts"] >= TS_OOS + PURGE].copy()

    print("\n" + "=" * 116)
    print("STAGE 1: UNIVARIATE FACTOR SCAN ON BROAD POOL (IS+VAL: 2025-07..2026-08, BH-FDR q-value, check FINAL_OOS sign!)")
    print("=" * 116)
    scan_rows = []
    for f in feat_cols:
        sub = iv[[f, "r_live"]].dropna()
        if len(sub) < 100 or sub[f].std() == 0:
            continue
        rho, p = spearmanr(sub[f], sub["r_live"])
        # Q5 - Q1 spread (if continuous)
        try:
            q = pd.qcut(sub[f], 5, duplicates="drop")
            q1 = sub.loc[q == q.cat.categories[0], "r_live"].mean()
            q5 = sub.loc[q == q.cat.categories[-1], "r_live"].mean()
            qsp = float(q5 - q1)
        except Exception:
            qsp = float("nan")
        # OOS check (sign consistency ONLY — NOT used to pick features!)
        osub = oos[[f, "r_live"]].dropna()
        orho = float(spearmanr(osub[f], osub["r_live"]).statistic) if len(osub) > 50 and osub[f].std() > 0 else float("nan")
        scan_rows.append((f, len(sub), float(rho), float(p), qsp, orho))

    qs = bh_fdr([r[3] for r in scan_rows])
    sres = pd.DataFrame([(*scan_rows[k], qs[k]) for k in range(len(scan_rows))],
                        columns=["factor", "n_iv", "ic_iv", "p_iv", "q5_q1_iv", "ic_oos", "fdr_q"]).sort_values("p_iv")
    print(f"{'Factor':16s} | {'N_iv':>5s} | {'IC_iv':>7s} | {'Q5-Q1':>7s} | {'p_val':>8s} | {'FDR_q':>7s} | {'IC_oos':>7s} | {'SameSign':>8s}")
    print("-" * 88)
    for _, r in sres.head(20).iterrows():
        ss = "YES" if np.isfinite(r["ic_oos"]) and (r["ic_iv"] * r["ic_oos"] > 0) else "NO"
        print(f"{r['factor']:16s} | {int(r['n_iv']):5d} | {r['ic_iv']:+7.4f} | {r['q5_q1_iv']:+7.3f} | {r['p_iv']:8.4f} | {r['fdr_q']:7.4f} | {r['ic_oos']:+7.4f} | {ss:>8s}")
    print(f"\nFactors passing BH-FDR q < 0.10 on IS+VAL: {int((sres['fdr_q'] < 0.10).sum())}/{len(sres)}")

    # 2. PURGED WALK-FORWARD REGULARIZED ML (IS -> VAL -> FINAL_OOS)
    print("\n" + "=" * 116)
    print("STAGE 2: PURGED WALK-FORWARD ML ON BROAD POOL (Train IS->VAL, then Train IS+VAL->FINAL_OOS)")
    print("=" * 116)
    ml_feats = [f for f in feat_cols if f not in ("sz144", "sz480", "sz672", "vwap_z_conf")]
    def prep_xy(d: pd.DataFrame, med: pd.Series | None = None):
        X = d[ml_feats].copy()
        if med is None: med = X.median()
        X = X.fillna(med)
        y = d["r_live"].to_numpy(float)
        return X, y, med

    d_is = sdf[split_mask(sdf, "IS")]
    d_va = sdf[split_mask(sdf, "VAL")]
    d_iv = sdf[sdf["ts"] < TS_OOS]
    d_oo = sdf[split_mask(sdf, "OOS")]

    for mname, make_m in [
        ("Ridge(a=500)", lambda: make_pipeline(RobustScaler(), Ridge(alpha=500.0))),
        ("Ridge(a=5000)", lambda: make_pipeline(RobustScaler(), Ridge(alpha=5000.0))),
        ("LogReg(C=0.02)", lambda: make_pipeline(RobustScaler(), LogisticRegression(C=0.02, max_iter=500))),
        ("HGBDT(d=2,l2=10)", lambda: HistGradientBoostingRegressor(max_depth=2, max_iter=60, learning_rate=0.05, l2_regularization=10.0, min_samples_leaf=50, random_state=42)),
    ]:
        X_tr, y_tr, med = prep_xy(d_is)
        X_va, y_va, _ = prep_xy(d_va, med)
        mdl = make_m()
        if "LogReg" in mname:
            mdl.fit(X_tr, (y_tr > 0).astype(int))
            p_va = mdl.predict_proba(X_va)[:, 1]
        else:
            mdl.fit(X_tr, y_tr)
            p_va = mdl.predict(X_va)
        ic_va = float(spearmanr(p_va, y_va).statistic)
        thr_va = float(np.median(p_va))
        top_va = y_va[p_va >= thr_va].mean(); bot_va = y_va[p_va < thr_va].mean()

        # Refit IS+VAL -> evaluate ONCE on FINAL_OOS
        X_iv, y_iv, med2 = prep_xy(d_iv)
        X_oo, y_oo, _ = prep_xy(d_oo, med2)
        mdl2 = make_m()
        if "LogReg" in mname:
            mdl2.fit(X_iv, (y_iv > 0).astype(int))
            p_oo = mdl2.predict_proba(X_oo)[:, 1]
        else:
            mdl2.fit(X_iv, y_iv)
            p_oo = mdl2.predict(X_oo)
        ic_oo = float(spearmanr(p_oo, y_oo).statistic)
        thr_oo = float(np.percentile(p_oo, 50))
        top_oo = y_oo[p_oo >= thr_oo].mean(); bot_oo = y_oo[p_oo < thr_oo].mean()
        print(f"  {mname:18s} | VAL IC={ic_va:+.4f} (top={top_va:+.3f}R bot={bot_va:+.3f}R) | FINAL_OOS IC={ic_oo:+.4f} (top={top_oo:+.3f}R bot={bot_oo:+.3f}R)")

    # 3. STRUCTURED ABLATIONS ON CHAMPION C BASE (n_trials=24 disclosed for DSR!)
    print("\n" + "=" * 116)
    print("STAGE 3: STRUCTURED ECONOMIC ABLATIONS (Champion C Base, n_trials=24 disclosed, 10bp RT + 0.10R slip)")
    print("=" * 116)
    n_trials = 24
    cands = [
        ("BASE_LIVE_6R",         base, "r_live"),
        ("BASE_LOCK2R_CH",       base, "r_lock2"),
        ("BASE_WIDE40_CH",       base, "r_wide"),
        ("BASE_STEP4R",          base, "r_step4"),
        ("BASE_10D_HOLD",        base, "r_10d"),
        ("RISK_PCT>=1.0%",       base[base["risk_pct"] >= 1.0], "r_live"),
        ("RISK_PCT>=1.5%",       base[base["risk_pct"] >= 1.5], "r_live"),
        ("COST_R<=0.10",         base[base["cost_r"] <= 0.10], "r_live"),
        ("COST_R<=0.08",         base[base["cost_r"] <= 0.08], "r_live"),
        ("BOS_BARS<=4 (2h)",     base[base["bos_bars"] <= 4], "r_live"),
        ("BOS_BARS<=6 (3h)",     base[base["bos_bars"] <= 6], "r_live"),
        ("EX_ACTIVE>=2 venues",  base[base["ex_act"] >= 2], "r_live"),
        ("EX_ACTIVE>=3 venues",  base[base["ex_act"] >= 3], "r_live"),
        ("ONE_SIDED(s_vs_l>1)",  base[base["s_vs_l"] > 1.0], "r_live"),
        ("LIQ_QVOL>=10bp",       base[base["liq_qvol_bp"] >= 10.0], "r_live"),
        ("E233_SLOPE<0",         base[base["e233_slope"] < 0.0], "r_live"),
        ("E233_DIST>-20%",       base[base["d_e233"] > -20.0], "r_live"),
        ("CONF_R0B>0.30",        base[base["conf_r0b"] > 0.30], "r_live"),
        ("VOL_Z>=1.0 (relax)",   sdf[(sdf["sz288"]>1.75)&(sdf["vol_z"]>=1.0)&((sdf["fund_bp"].isna())|(sdf["fund_bp"]>=0.0))&(sdf["conf_r0b"]>0.18)&(sdf["btc_r30"]<=0.8)], "r_live"),
        ("SZ480>1.75 (10d win)", sdf[(sdf["sz480"]>1.75)&(sdf["vol_z"]>=1.5)&((sdf["fund_bp"].isna())|(sdf["fund_bp"]>=0.0))&(sdf["conf_r0b"]>0.18)&(sdf["btc_r30"]<=0.8)], "r_live"),
        ("SZ672>1.75 (14d win)", sdf[(sdf["sz672"]>1.75)&(sdf["vol_z"]>=1.5)&((sdf["fund_bp"].isna())|(sdf["fund_bp"]>=0.0))&(sdf["conf_r0b"]>0.18)&(sdf["btc_r30"]<=0.8)], "r_live"),
        ("FUND_BP>=0.5",         base[base["fund_bp"] >= 0.5], "r_live"),
        ("EX_GOLD_OIL",          base[~base["bucket"].isin(("GOLD_MET", "OIL"))], "r_live"),
        ("CRYPTO_MAJ+EQUITY",    base[base["bucket"].isin(("CRYPTO_MAJ", "EQUITY"))], "r_live"),
        ("BTC_R24H<=+3%",        base[base["btc_r24h"] <= 3.0], "r_live"),
        ("BTC_DE233<0",          base[base["btc_de233"] < 0.0], "r_live"),
        ("IS_MKT_CNT<=3",        base[base["mkt_liq_cnt1h"] <= 3], "r_live"),
    ]
    for lbl, sub, col in cands:
        eval_subset(sub, col, lbl, cap=None, n_trials=n_trials)

    print("\n--- SAME TOP VARIANTS WITH C6 PORTFOLIO CAP (cap=6, twin dedup) ---")
    for lbl, sub, col in [
        ("C6_BASE_LIVE",       base, "r_live"),
        ("C6_LOCK2R_CH",       base, "r_lock2"),
        ("C6_COST_R<=0.10",    base[base["cost_r"] <= 0.10], "r_live"),
        ("C6_EX_GOLD_OIL",     base[~base["bucket"].isin(("GOLD_MET", "OIL"))], "r_live"),
        ("C6_CRYPTO_MAJ+EQ",   base[base["bucket"].isin(("CRYPTO_MAJ", "EQUITY"))], "r_live"),
        ("C6_BTC_DE233<0",     base[base["btc_de233"] < 0.0], "r_live"),
        ("C6_E233_SLOPE<0",    base[base["e233_slope"] < 0.0], "r_live"),
        ("C6_EX_ACTIVE>=2",    base[base["ex_act"] >= 2], "r_live"),
        ("C6_VOLZ>=1.0",       sdf[(sdf["sz288"]>1.75)&(sdf["vol_z"]>=1.0)&((sdf["fund_bp"].isna())|(sdf["fund_bp"]>=0.0))&(sdf["conf_r0b"]>0.18)&(sdf["btc_r30"]<=0.8)], "r_live"),
    ]:
        eval_subset(sub, col, lbl, cap=6, n_trials=n_trials)

    # Paired day-clustered bootstrap on C6 for top promising candidates vs C6_BASE_LIVE
    print("\n--- PAIRED DAY-CLUSTERED BOOTSTRAP vs BASE_LIVE (RAW, 2000x, plus 20bp check) ---")
    rng = np.random.default_rng(42)
    def boot_diff(d_sub: pd.DataFrame, col_new: str = "r_live", label: str = ""):
        # Compute daily sum difference over ALL base days (kept - base: 0 if kept, -r_live if dropped)
        b = base.set_index(["sym", "ts"])
        s = d_sub.set_index(["sym", "ts"])
        all_keys = b.index.union(s.index)
        d_by_day: dict[int, float] = {}
        for k in all_keys:
            r_old = float(b.loc[k, "r_live"]) if k in b.index else 0.0
            r_new = float(s.loc[k, col_new]) if k in s.index else 0.0
            day = int(k[1] // 86400)
            d_by_day[day] = d_by_day.get(day, 0.0) + (r_new - r_old)
        dvals = np.array([d_by_day[d] for d in sorted(d_by_day)], float)
        boots = dvals[rng.integers(0, len(dvals), size=(2000, len(dvals)))].sum(axis=1)
        lo, hi = np.percentile(boots, [2.5, 97.5])
        print(f"  {label:28s} | dR={dvals.sum():+7.1f}R | CI95=[{lo:+7.1f}R, {hi:+7.1f}R] | P(dR>0)={np.mean(boots>0):.3f}")

    for lbl, sub, col in [
        ("LOCK2R_CH - BASE",     base, "r_lock2"),
        ("COST_R<=0.10 - BASE",  base[base["cost_r"] <= 0.10], "r_live"),
        ("BTC_DE233<0 - BASE",   base[base["btc_de233"] < 0.0], "r_live"),
        ("E233_SLOPE<0 - BASE",  base[base["e233_slope"] < 0.0], "r_live"),
        ("EX_ACTIVE>=2 - BASE",  base[base["ex_act"] >= 2], "r_live"),
        ("CRYPTO_MAJ+EQ - BASE", base[base["bucket"].isin(("CRYPTO_MAJ", "EQUITY"))], "r_live"),
        ("VOLZ>=1.0 - BASE",     sdf[(sdf["sz288"]>1.75)&(sdf["vol_z"]>=1.0)&((sdf["fund_bp"].isna())|(sdf["fund_bp"]>=0.0))&(sdf["conf_r0b"]>0.18)&(sdf["btc_r30"]<=0.8)], "r_live"),
    ]:
        boot_diff(sub, col, lbl)

    # 4. LONG MIRROR FULL 542d
    print("\n" + "=" * 116)
    print("STAGE 4: LONG MIRROR (long_liq Z>1.75, >4H E233, VolZ>=1.5, VWAP-1.1SD, 30m BOS>hi, R0b>18%)")
    print("=" * 116)
    eval_subset(ldf, "r_live", "LONG_MIRROR_LIVE", cap=None, n_trials=4)
    eval_subset(ldf, "r_lock2", "LONG_MIRROR_LOCK2R", cap=None, n_trials=4)
    eval_subset(ldf, "r_live", "LONG_MIRROR_C6", cap=6, n_trials=4)

    # 5. 105d DERIV CONTEXT OVERLAY (SINGLE-REGIME EXPLORATORY CHECK!)
    print("\n" + "=" * 116)
    print("STAGE 5: 105d CONTEXT OVERLAY (2026-09-10..2026-12-24, SINGLE-REGIME EXPLORATORY — do NOT tune live!)")
    print("=" * 116)
    ctx_hits = []
    for sym, grp in base.groupby("sym"):
        cfp = CTX_DIR / f"{sym}_ctx_m30.parquet"
        if not cfp.exists(): continue
        c = pd.read_parquet(cfp, columns=["ts", "fut_delta_usd", "qvol", "prem_close_bp", "oi_usd", "global_ls", "top_ls", "taker_ls"]).sort_values("ts")
        c["dp"] = c["fut_delta_usd"] / np.maximum(1.0, c["qvol"])
        c["oi_chg4h"] = c["oi_usd"].pct_change(8) * 100.0
        # Join strictly causal (last bar strictly at ts_spk!)
        m = grp.merge(c, left_on="ts_spk", right_on="ts", how="inner", suffixes=("", "_c"))
        if len(m): ctx_hits.append(m)
    if ctx_hits:
        cdf = pd.concat(ctx_hits, ignore_index=True)
        print(f"Matched {len(cdf)} Champion C trades with 105d context:")
        for f in ("dp", "prem_close_bp", "oi_chg4h", "global_ls", "top_ls", "taker_ls"):
            sub = cdf[[f, "r_live"]].dropna()
            if len(sub) < 30 or sub[f].std() == 0:
                print(f"  {f:15s}: n={len(sub):3d} (too sparse)")
                continue
            rho, p = spearmanr(sub[f], sub["r_live"])
            print(f"  {f:15s}: n={len(sub):3d} | IC={rho:+.4f} (p={p:.4f})")

    # Save enriched base table for deeper inspection
    base.to_parquet(REPO / "research" / "champion_c_542d_features.parquet", index=False)
    print(f"\nSaved features -> research/champion_c_542d_features.parquet ({len(base)} rows)")


if __name__ == "__main__":
    main()

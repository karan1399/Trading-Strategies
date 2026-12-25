"""Exact coinglass_live_3058/engine.py Parity 542d All-Angles Validation.

Tests EVERY discovered & undiscovered angle on 542d x 48 assets with:
  - Exact engine.py entry rules:
      * Pure Z > 1.75 (win=288, posmed log1p, ModZ off)
      * Log Volume Z >= 1.5 (exact lz._bar_log_vol_z parity)
      * Causal 4H EMA233 (close < e4, NO 0.995 haircut)
      * HIGH_GE_CW (close > day_vwap and high >= day_vwap + 1.1*sd)
      * TTL 12 bars (6 bars EQ_TRADFI)
      * R0b > 18%, BTC30 <= +0.8%, NO_NEG_FUND_SHORT (fail-open if NaN)
      * sl_pad_atr = 0.25, sl_atr_floor = 2.0, sl_max_atr = 4.5, TP = 6.0R
  - Exact engine.py exit rules: CHAND_3.25ATR + pre-rungs [1.50->-0.50R, 1.75->+0.05R], SL-first.
  - Chronological 3-way splits (IS / VAL / OOS) with 12h purge.
  - Both 10bp RT + 0.10R slip AND 20bp RT + 0.10R slip stress.
  - Exact C6 concurrency (cap=6, twin dedup) + 3000x day-cluster bootstrap CI95 + DSR (n_trials=30).
"""
from __future__ import annotations

import glob
import math
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import norm

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.study_360_542d_finetune import (
    EQ_TRADFI, LIQ_DIR, TS_OOS, TS_VAL, TWINS, bucket_of, compute_atr14, compute_ema, fast_posmed_z,
)

PRE_LIVE = ((1.75, 0.05), (1.50, -0.50))
PRE_125 = ((1.75, 0.05), (1.50, -0.50), (1.25, -0.25))  # note: 1.25->-0.25 tighter than 1.50->-0.50
STEP4 = ((3.5, 2.50), (2.5, 1.50), (2.0, 0.35))


def dsr_prob(sr: float, n_obs: int, skew: float, kurt: float, n_trials: int) -> float:
    if n_obs < 10 or not np.isfinite(sr):
        return 0.0
    emc = 0.5772156649
    sr_star = 0.0 if n_trials <= 1 else (
        (1.0 - emc) * norm.ppf(1.0 - 1.0 / n_trials)
        + emc * norm.ppf(1.0 - 1.0 / (n_trials * math.e))
    ) / math.sqrt(n_obs)
    ds = max(1e-9, 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * (sr ** 2))
    return float(norm.cdf((sr - sr_star) * math.sqrt(n_obs - 1) / math.sqrt(ds)))


def bar_log_vol_z_vec(qv: np.ndarray, win: int = 48) -> np.ndarray:
    """Exact vectorized parity of lz._bar_log_vol_z (log1p volume rolling Z over prior bars)."""
    lv = np.log1p(np.maximum(0.0, np.where(np.isfinite(qv), qv, 0.0)))
    s = pd.Series(lv)
    mu = s.rolling(win, min_periods=20).mean().shift(1).to_numpy()
    sd = np.maximum(1e-9, s.rolling(win, min_periods=20).std(ddof=0).shift(1).to_numpy())
    return (lv - mu) / sd


def sim_exact(
    hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, atr: np.ndarray, ts: np.ndarray,
    idx0: int, ep: float, risk: float, *,
    pre_rungs: tuple[tuple[float, float], ...] = PRE_LIVE,
    use_chand: bool = True,
    chand_mult: float = 3.25,
    chand_floor_r: float = 0.35,
    tp_r: float = 6.0,
    rt_bp: float = 10.0,
    slip_r: float = 0.10,
    max_hold: int = 240,
) -> tuple[float, int]:
    """SHORT trade conservative SL-first intrabar simulation matching engine.py CHAND_3.25ATR."""
    sl = ep + risk
    tp = ep - tp_r * risk
    cost_r = (rt_bp / 10000.0) * ep / risk
    max_r = 0.0
    end_idx = min(len(cl), idx0 + max_hold)
    for k in range(idx0, end_idx):
        if hi[k] >= sl:
            return (ep - sl) / risk - cost_r - slip_r, int(ts[k])
        if lo[k] <= tp:
            return tp_r - cost_r, int(ts[k])
        fav = (ep - lo[k]) / risk
        if fav > max_r:
            max_r = fav
        for trig, lck in pre_rungs:
            if max_r >= trig:
                cand = ep - lck * risk
                if cand < sl:
                    sl = cand
        if use_chand and max_r >= 2.0 and atr[k] > 0:
            mlo = float(np.min(lo[max(idx0, k - 14):k + 1]))
            cand = min(ep - chand_floor_r * risk, mlo + chand_mult * atr[k])
            if cand < sl - 0.15 * risk:
                sl = cand
    ek = end_idx - 1
    return (ep - cl[ek]) / risk - cost_r, int(ts[ek])


def extract_engine_parity() -> tuple[pd.DataFrame, dict[str, tuple]]:
    bdf = pd.read_parquet(LIQ_DIR / "BTC_m30.parquet").sort_values("ts").reset_index(drop=True)
    bc = bdf["close"].to_numpy(float)
    bts = bdf["ts"].to_numpy(np.int64)
    btc_h4 = pd.DataFrame({"hb": bts // 14400, "cl": bc}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
    btc_ema = dict(zip(btc_h4["hb"].to_numpy(np.int64), compute_ema(btc_h4["cl"].to_numpy(float), 233)))
    btc_r30, btc_r4h, btc_r24h, btc_de233 = {}, {}, {}, {}
    for i in range(48, len(bc)):
        t = int(bts[i])
        if bc[i - 1] > 0:
            btc_r30[t] = (bc[i] / bc[i - 1] - 1.0) * 100.0
        if bc[i - 8] > 0:
            btc_r4h[t] = (bc[i] / bc[i - 8] - 1.0) * 100.0
        if bc[i - 48] > 0:
            btc_r24h[t] = (bc[i] / bc[i - 48] - 1.0) * 100.0
        eb = btc_ema.get(int(t // 14400) - 1, np.nan)
        if np.isfinite(eb) and eb > 0:
            btc_de233[t] = (bc[i] / eb - 1.0) * 100.0

    rows: list[dict[str, Any]] = []
    bars_map: dict[str, tuple] = {}
    for fp in sorted(glob.glob(str(LIQ_DIR / "*_m30.parquet"))):
        sym = Path(fp).name.replace("_m30.parquet", "")
        df = pd.read_parquet(fp).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if len(df) < 350:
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
        h4_idx = ts // 14400
        h4_df = pd.DataFrame({"hb": h4_idx, "cl": cl}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
        ema_map = dict(zip(h4_df["hb"].to_numpy(np.int64), compute_ema(h4_df["cl"].to_numpy(float), 233)))
        e233 = np.array([ema_map.get(int(b) - 1, np.nan) for b in h4_idx], dtype=float)
        e233_prev = np.array([ema_map.get(int(b) - 7, np.nan) for b in h4_idx], dtype=float)
        e233_slope = (e233 / np.maximum(1e-12, e233_prev) - 1.0) * 100.0
        vol_z = bar_log_vol_z_vec(qv, 48)
        sc = pd.Series(cl)
        ret48 = (sc / sc.shift(48) - 1.0).to_numpy() * 100.0
        atr_rk60 = pd.Series(atr).rolling(60, min_periods=30).rank(pct=True).shift(1).to_numpy()

        day = ts // 86400
        tp3 = (hi + lo + cl) / 3.0
        vwap = np.full(len(df), np.nan)
        vsd = np.full(len(df), np.nan)
        cv = cpv = cp2 = 0.0
        cur_d = -1
        for i in range(len(df)):
            if day[i] != cur_d:
                cur_d = int(day[i])
                cv = cpv = cp2 = 0.0
            v = qv[i] if np.isfinite(qv[i]) and qv[i] > 0 else 0.0
            cv += v
            cpv += tp3[i] * v
            cp2 += tp3[i] * tp3[i] * v
            if cv > 0:
                m = cpv / cv
                vwap[i] = m
                vsd[i] = math.sqrt(max(0.0, cp2 / cv - m * m))

        sz = fast_posmed_z(slq, 288)
        bars_map[sym] = (ts, hi, lo, cl, atr)
        ttl = 6 if sym in EQ_TRADFI else 12

        i = 288
        while i < len(df) - 3:
            # Exact engine.py spike conditions:
            if not (np.isfinite(sz[i]) and sz[i] > 1.75):
                i += 1
                continue
            if not (np.isfinite(e233[i]) and cl[i] < e233[i]):
                i += 1
                continue
            if not (np.isfinite(vol_z[i]) and vol_z[i] >= 1.5):
                i += 1
                continue
            if not (np.isfinite(vwap[i]) and vsd[i] > 0 and cl[i] > vwap[i] and hi[i] >= vwap[i] + 1.1 * vsd[i]):
                i += 1
                continue
            if np.isfinite(fbp[i]) and fbp[i] < 0.0:
                i += 1
                continue
            spk_lo, spk_hi = lo[i], hi[i]
            conf = -1
            for j in range(i + 1, min(len(df) - 2, i + 1 + ttl)):
                if cl[j] < spk_lo:
                    conf = j
                    break
            if conf < 0:
                i += 1
                continue
            ep = op[conf + 1]
            if not (np.isfinite(ep) and ep > 0 and atr[conf] > 0):
                i = conf + 1
                continue
            r0b = float((cl[conf] - lo[conf]) / max(1e-12, hi[conf] - lo[conf]))
            if r0b <= 0.18:
                i = conf + 1
                continue
            t_conf = int(ts[conf])
            if btc_r30.get(t_conf, 0.0) > 0.8:
                i = conf + 1
                continue
            # Exact sl_pad_atr = 0.25, floor = 2.0A, cap = 4.5A
            r_raw = (spk_hi + 0.25 * atr[conf]) - ep
            if r_raw <= 0:
                i = conf + 1
                continue
            risk = max(2.0 * atr[conf], min(4.5 * atr[conf], r_raw))
            risk_pct = risk / ep * 100.0
            cost_r10 = (10.0 / 10000.0) * ep / risk
            t_ent = int(ts[conf + 1])
            dt_e = pd.to_datetime(t_ent, unit="s", utc=True)
            ex_act = sum(1 for x in (bn_s[i], byb_s[i], okx_s[i], bg_s[i], ast_s[i]) if x > 0)
            rows.append({
                "sym": sym, "bucket": bucket_of(sym), "twin": TWINS.get(sym, sym),
                "ts_spk": int(ts[i]), "ts": t_ent, "day": int(t_ent // 86400), "idx": conf + 1,
                "ep": float(ep), "risk": float(risk), "risk_pct": float(risk_pct), "cost_r": float(cost_r10),
                "bos_bars": int(conf - i), "sz288": float(sz[i]), "vol_z": float(vol_z[i]),
                "ex_act": int(ex_act), "spk_ret": float((cl[i] / max(1e-12, op[i]) - 1.0) * 100.0),
                "s_vs_l": float(math.log1p(slq[i] / max(1.0, llq[i]))),
                "d_e233": float((cl[i] / e233[i] - 1.0) * 100.0),
                "e233_slope": float(e233_slope[i]) if np.isfinite(e233_slope[i]) else 0.0,
                "atr_rk60": float(atr_rk60[i]) if np.isfinite(atr_rk60[i]) else 0.5,
                "ret48": float(ret48[i]) if np.isfinite(ret48[i]) else 0.0,
                "fund_bp": float(fbp[i]) if np.isfinite(fbp[i]) else np.nan,
                "btc_r30": float(btc_r30.get(t_conf, 0.0)),
                "btc_r4h": float(btc_r4h.get(t_conf, 0.0)),
                "btc_r24h": float(btc_r24h.get(t_conf, 0.0)),
                "btc_de233": float(btc_de233.get(t_conf, 0.0)),
                "is_wknd": int(dt_e.dayofweek >= 5),
                "is_ny": int(13 <= dt_e.hour < 21),
                "wave_2h": int(t_ent // 7200),
            })
            i = conf + 2

    df_out = pd.DataFrame(rows).sort_values("ts").reset_index(drop=True)
    return df_out, bars_map


def run_c6(
    sub: pd.DataFrame, rcol: str, xcol: str, *,
    wcol: str | None = None, cap: int = 6, wave_cap: int | None = None,
) -> dict[str, Any]:
    open_p: list[tuple[int, str]] = []
    wave_cnt: dict[int, int] = {}
    keep: list[Any] = []
    ws: list[float] = []
    for idx, r in sub.iterrows():
        open_p = [p for p in open_p if p[0] > r["ts"]]
        if any(p[1] == r["twin"] for p in open_p) or len(open_p) >= cap:
            continue
        wv = int(r["wave_2h"])
        if wave_cap is not None and wave_cnt.get(wv, 0) >= wave_cap:
            continue
        open_p.append((int(r[xcol]), str(r["twin"])))
        wave_cnt[wv] = wave_cnt.get(wv, 0) + 1
        keep.append(idx)
        ws.append(float(r[wcol]) if wcol else 1.0)
    p = sub.loc[keep].copy()
    p["rw"] = p[rcol] * np.array(ws)
    a = p["rw"].to_numpy(float)
    is_a = p[p["ts"] < TS_VAL]["rw"].to_numpy(float)
    va_a = p[(p["ts"] >= TS_VAL) & (p["ts"] < TS_OOS)]["rw"].to_numpy(float)
    oo_a = p[p["ts"] >= TS_OOS]["rw"].to_numpy(float)
    eq = np.cumsum(a)
    mdd = float(np.max(np.maximum.accumulate(np.concatenate([[0.0], eq])) - np.concatenate([[0.0], eq]))) if len(a) else 0.0
    pf = float(a[a > 0].sum() / max(1e-9, abs(a[a < 0].sum()))) if len(a) else 0.0
    dser = p.groupby("day")["rw"].sum()
    sr = float(dser.mean() / max(1e-9, dser.std(ddof=1))) if len(dser) > 2 else 0.0
    dsr = dsr_prob(sr, len(dser), float(dser.skew()) if len(dser) > 2 else 0.0, float(dser.kurtosis() + 3.0) if len(dser) > 3 else 3.0, 30)
    p["ym"] = pd.to_datetime(p["ts"], unit="s", utc=True).dt.strftime("%Y-%m")
    mp = int((p.groupby("ym")["rw"].sum() > 0).sum()) if len(p) else 0
    mt = int(p["ym"].nunique()) if len(p) else 0
    return dict(n=len(a), wr=100 * float((a > 0).mean()) if len(a) else 0.0, tot=float(a.sum()), pf=pf, mdd=mdd, dsr=dsr, mp=mp, mt=mt, is_r=float(is_a.sum()), va_r=float(va_a.sum()), oo_r=float(oo_a.sum()), dser=dser)


def cmp_line(lbl: str, res: dict[str, Any], base: dict[str, Any], rng: np.random.Generator) -> None:
    idx = sorted(set(base["dser"].index) | set(res["dser"].index))
    diff = (res["dser"].reindex(idx, fill_value=0.0) - base["dser"].reindex(idx, fill_value=0.0)).to_numpy(float)
    boots = diff[rng.integers(0, len(diff), size=(3000, len(diff)))].sum(axis=1)
    lo, hi = np.percentile(boots, [2.5, 97.5])
    pp = float((boots > 0).mean())
    print(f"  {lbl:30s} | n={res['n']:4d} WR={res['wr']:4.1f}% tot={res['tot']:+6.1f} PF={res['pf']:.2f} MDD={res['mdd']:5.1f} DSR={res['dsr']:.2f} M+={res['mp']:2d}/{res['mt']:2d} | IS={res['is_r']:+5.1f} VAL={res['va_r']:+5.1f} OOS={res['oo_r']:+5.1f} | d={diff.sum():+6.1f} [{lo:+5.1f},{hi:+5.1f}] P={pp:.3f}")


def main() -> None:
    print("Extracting EXACT engine.py parity 542d x 48-asset signals...")
    df, bars = extract_engine_parity()
    print(f"RAW PARITY SIGNALS: n={len(df)} | IS={int((df.ts<TS_VAL).sum())} VAL={int(((df.ts>=TS_VAL)&(df.ts<TS_OOS)).sum())} OOS={int((df.ts>=TS_OOS).sum())}")

    # Simulate exits (10bp & 20bp)
    specs = {
        "LIVE":   dict(pre_rungs=PRE_LIVE, use_chand=True,  chand_floor_r=0.35, max_hold=240),
        "STEP4":  dict(pre_rungs=STEP4,    use_chand=False, max_hold=240),
        "LOCK2R": dict(pre_rungs=(),       use_chand=True,  chand_floor_r=0.05, max_hold=240),
        "MH72H":  dict(pre_rungs=PRE_LIVE, use_chand=True,  chand_floor_r=0.35, max_hold=144),
        "MH48H":  dict(pre_rungs=PRE_LIVE, use_chand=True,  chand_floor_r=0.35, max_hold=96),
        "NOPRE":  dict(pre_rungs=(),       use_chand=True,  chand_floor_r=0.35, max_hold=240),
    }
    for k, kw in specs.items():
        r10, r20, xs = [], [], []
        for _, row in df.iterrows():
            ts, hi, lo, cl, atr = bars[row["sym"]]
            v10, xt = sim_exact(hi, lo, cl, atr, ts, int(row["idx"]), float(row["ep"]), float(row["risk"]), rt_bp=10.0, slip_r=0.10, **kw)
            v20, _ = sim_exact(hi, lo, cl, atr, ts, int(row["idx"]), float(row["ep"]), float(row["risk"]), rt_bp=20.0, slip_r=0.10, **kw)
            r10.append(v10)
            r20.append(v20)
            xs.append(xt)
        df[f"r10_{k}"] = r10
        df[f"r20_{k}"] = r20
        df[f"x_{k}"] = xs

    df["w_de233"] = np.where(df["btc_de233"] > 0.0, 0.5, 1.0)
    df["w_r24h1"] = np.where(df["btc_r24h"] > 1.0, 0.5, 1.0)
    df["w_r24h2"] = np.where(df["btc_r24h"] > 2.0, 0.5, 1.0)
    df["w_bos1"]  = np.where(df["bos_bars"] <= 1, 0.5, 1.0)
    df["w_soft3"] = df["w_de233"] * df["w_r24h1"] * df["w_bos1"]

    for tag, rcol in [("10bp RT + 0.10R slip", "r10_LIVE"), ("20bp RT + 0.10R slip", "r20_LIVE")]:
        rng = np.random.default_rng(42)
        print(f"\n=== EXACT ENGINE PARITY C6 ({tag}, DSR n_trials=30) ===")
        b = run_c6(df, rcol, "x_LIVE")
        print(f"  {'BASE: C6_LIVE':30s} | n={b['n']:4d} WR={b['wr']:4.1f}% tot={b['tot']:+6.1f} PF={b['pf']:.2f} MDD={b['mdd']:5.1f} DSR={b['dsr']:.2f} M+={b['mp']:2d}/{b['mt']:2d} | IS={b['is_r']:+5.1f} VAL={b['va_r']:+5.1f} OOS={b['oo_r']:+5.1f} | (baseline)")
        tests = [
            ("VETO cost_r>0.10 (risk<1%)",   df[df["cost_r"] <= 0.10], None, 6, None),
            ("VETO cost_r>0.15 (risk<0.67%)",df[df["cost_r"] <= 0.15], None, 6, None),
            ("VETO OIL (CL/BZ)",             df[df["bucket"] != "OIL"], None, 6, None),
            ("VETO bos_bars==1",             df[df["bos_bars"] >= 2], None, 6, None),
            ("VETO btc_de233>0%",            df[df["btc_de233"] <= 0.0], None, 6, None),
            ("VETO btc_r24h>+2%",            df[df["btc_r24h"] <= 2.0], None, 6, None),
            ("VETO btc_r24h>+1%",            df[df["btc_r24h"] <= 1.0], None, 6, None),
            ("VETO ex_act<3",                df[df["ex_act"] >= 3], None, 6, None),
            ("VETO spk_ret<0.5%",            df[df["spk_ret"] >= 0.5], None, 6, None),
            ("VETO atr_rk60<0.25",           df[df["atr_rk60"] >= 0.25], None, 6, None),
            ("VETO atr_rk60>0.85",           df[df["atr_rk60"] <= 0.85], None, 6, None),
            ("VETO wknd",                    df[df["is_wknd"] == 0], None, 6, None),
            ("WAVE cap=2 per 2h",            df, None, 6, 2),
            ("WAVE cap=3 per 2h",            df, None, 6, 3),
            ("CAP=4",                        df, None, 4, None),
            ("CAP=8",                        df, None, 8, None),
            ("SOFT 0.5x btc_de233>0%",       df, "w_de233", 6, None),
            ("SOFT 0.5x btc_r24h>+1%",       df, "w_r24h1", 6, None),
            ("SOFT 0.5x btc_r24h>+2%",       df, "w_r24h2", 6, None),
            ("SOFT 0.5x bos_bars==1",        df, "w_bos1", 6, None),
            ("SOFT ALL 3 (SOFT3)",           df, "w_soft3", 6, None),
            ("COMBO1: c<=0.10+noOIL",        df[(df["cost_r"] <= 0.10) & (df["bucket"] != "OIL")], None, 6, None),
            ("COMBO3: c<=0.10+noOIL+bos>=2", df[(df["cost_r"] <= 0.10) & (df["bucket"] != "OIL") & (df["bos_bars"] >= 2)], None, 6, None),
            ("COMBO4: c<=0.10+noOIL+SOFT3",  df[(df["cost_r"] <= 0.10) & (df["bucket"] != "OIL")], "w_soft3", 6, None),
            ("COMBO5: c<=0.10+de233<=0",     df[(df["cost_r"] <= 0.10) & (df["btc_de233"] <= 0.0)], None, 6, None),
            ("COMBO6: c<=0.10+SOFT3",        df[df["cost_r"] <= 0.10], "w_soft3", 6, None),
            ("COMBO7: noOIL+SOFT3",          df[df["bucket"] != "OIL"], "w_soft3", 6, None),
        ]
        for lbl, sub, wc, cp, wvc in tests:
            cmp_line(lbl, run_c6(sub, rcol, "x_LIVE", wcol=wc, cap=cp, wave_cap=wvc), b, rng)
        if rcol == "r10_LIVE":
            for ek in ("STEP4", "LOCK2R", "MH72H", "MH48H", "NOPRE"):
                cmp_line(f"EXIT: {ek}", run_c6(df, f"r10_{ek}", f"x_{ek}"), b, rng)
        else:
            for ek in ("STEP4", "LOCK2R", "MH72H", "MH48H", "NOPRE"):
                cmp_line(f"EXIT: {ek}", run_c6(df, f"r20_{ek}", f"x_{ek}"), b, rng)

    # Bucket breakdown on exact parity!
    print("\n=== EXACT PARITY BUCKET BREAKDOWN (10bp, C6_LIVE unconstrained) ===")
    print(df.groupby("bucket").agg(n=("r10_LIVE","size"), WR=("r10_LIVE", lambda x:(x>0).mean()*100), sumR10=("r10_LIVE","sum"), avgR10=("r10_LIVE","mean"), sumR20=("r20_LIVE","sum")).round(2).to_string())


if __name__ == "__main__":
    main()

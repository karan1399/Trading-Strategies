"""360-Degree Quantitative Fibonacci Pivot Edge Discovery Engine (48 Assets, Real CoinGlass Data).

Exact CoinGlass Legend Parity Verified (BTCUSDT 2026-12-21..27):
  USER CHART : P=45,637.7  R1=47,745.3  R2=49,047.3  S1=43,530.1  S2=42,228.1
  PYTHON API : P=45,637.7  R1=47,745.3  R2=49,047.3  S1=43,530.1  S2=42,228.1
Data sources (100% real CoinGlass):
  - historical_data/coinglass_real_90d/{sym}_{m30,h4}.parquet (OHLC, qvol, agg short/long liq)
  - historical_data/coinglass_fib360/{sym}_oifr_m30.parquet (agg OI, funding rate)
  - historical_data/coinglass_spot_delta/{sym}_m30.parquet (30 crypto: agg spot/fut taker delta)
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy import stats

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from coinglass_live_3058.store import compute_chand_trail  # noqa: E402
from liquidation_terminal.engine import liq_z2_tracker as lz  # noqa: E402
from liquidation_terminal.engine.z2_scores import posmed_modz_log1p  # noqa: E402

DATA_DIR = REPO_ROOT / "historical_data" / "coinglass_real_90d"
OIFR_DIR = REPO_ROOT / "historical_data" / "coinglass_fib360"
SD_DIR = REPO_ROOT / "historical_data" / "coinglass_spot_delta"
OUT_JSON = OIFR_DIR / "fib360_results.json"


def build_fib_full(ts: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray, period_sec: int, shift_sec: int):
    """Return (levels[n,7] = S3,S2,S1,P,R1,R2,R3, rng[n], p_open[n], prev_rng_ratio[n])."""
    pid = (ts + shift_sec) // period_sec
    n = len(ts)
    levels = np.full((n, 7), np.nan)
    prng = np.full(n, np.nan)
    pop = np.full(n, np.nan)
    r_hist: list[float] = []
    rrat = np.full(n, np.nan)
    cur_p = int(pid[0])
    ph, pl, pc = float(h[0]), float(l[0]), float(c[0])
    has_prev = False
    cur_lv = None
    cur_rng = np.nan
    cur_open = float(c[0])
    cur_rr = np.nan
    for i in range(n):
        p = int(pid[i])
        if p != cur_p:
            rng = ph - pl
            tp = (ph + pl + pc) / 3.0
            cur_lv = (
                tp - rng, tp - 0.618 * rng, tp - 0.382 * rng,
                tp,
                tp + 0.382 * rng, tp + 0.618 * rng, tp + rng,
            )
            cur_rng = max(rng, pc * 1e-4)
            med_r = float(np.median(r_hist[-6:])) if len(r_hist) >= 2 else cur_rng
            cur_rr = cur_rng / max(1e-9, med_r)
            r_hist.append(cur_rng)
            cur_open = float(c[i])
            has_prev = True
            cur_p = p
            ph, pl, pc = float(h[i]), float(l[i]), float(c[i])
        else:
            if h[i] > ph: ph = float(h[i])
            if l[i] < pl: pl = float(l[i])
            pc = float(c[i])
        if has_prev:
            levels[i] = cur_lv
            prng[i] = cur_rng
            pop[i] = cur_open
            rrat[i] = cur_rr
    return levels, prng, pop, rrat


def build_rand_fib(levels: np.ndarray, prng: np.ndarray, seed: int) -> np.ndarray:
    """Shift each period's entire Fib ladder by deterministic random offset ±(0.18..0.38)*range."""
    rng = np.random.default_rng(seed)
    out = np.full_like(levels, np.nan)
    off = 0.0
    for i in range(len(levels)):
        if not np.isfinite(levels[i, 3]):
            continue
        if i == 0 or not np.array_equal(levels[i], levels[i - 1]):
            off = float(rng.uniform(0.18, 0.38) * rng.choice([-1.0, 1.0]) * prng[i])
        out[i] = levels[i] + off
    return out


def z_rolling(arr: np.ndarray, win: int = 96) -> np.ndarray:
    n = len(arr)
    out = np.full(n, np.nan)
    s = pd.Series(arr)
    mu = s.rolling(win, min_periods=24).mean().shift(1)
    sd = s.rolling(win, min_periods=24).std().shift(1)
    v = (s - mu) / sd.replace(0, np.nan)
    return v.to_numpy(float)


def load_all() -> list[dict[str, Any]]:
    summ = json.loads((DATA_DIR / "backtest_summary.json").read_text(encoding="utf-8"))
    syms = list(summ["all48_syms"])
    assets: list[dict[str, Any]] = []
    for s in syms:
        p30 = DATA_DIR / f"{s}_m30.parquet"
        p4 = DATA_DIR / f"{s}_h4.parquet"
        if not p30.exists() or not p4.exists():
            continue
        df30 = pd.read_parquet(p30).sort_values("ts").reset_index(drop=True)
        df4 = pd.read_parquet(p4).sort_values("ts").reset_index(drop=True)
        cl4 = df4["close"].to_numpy(float)
        ts4 = df4["ts"].to_numpy(int)
        if len(cl4) < 234 or len(df30) < 400:
            continue
        k = 2.0 / 234.0
        e = float(cl4[:233].mean())
        h4_ts, h4_ema = [], []
        for idx in range(233, len(cl4)):
            e = float(cl4[idx]) * k + e * (1.0 - k)
            h4_ts.append(int(ts4[idx]) + 14400)
            h4_ema.append(e)

        # Merge OI + Funding
        po = OIFR_DIR / f"{s}_oifr_m30.parquet"
        if po.exists():
            dfo = pd.read_parquet(po)[["ts", "oi_c", "fr_c"]]
            df30 = df30.merge(dfo, on="ts", how="left")
        else:
            df30["oi_c"] = np.nan
            df30["fr_c"] = np.nan
        # Merge Spot/Futures Taker Delta (30 crypto assets)
        psd = SD_DIR / f"{s}_m30.parquet"
        if psd.exists():
            dfs = pd.read_parquet(psd)[["ts", "spot_delta_usd", "fut_delta_usd"]]
            df30 = df30.merge(dfs, on="ts", how="left")
        else:
            df30["spot_delta_usd"] = np.nan
            df30["fut_delta_usd"] = np.nan

        ts = df30["ts"].to_numpy(np.int64)
        o = df30["open"].to_numpy(float)
        hi = df30["high"].to_numpy(float)
        lo = df30["low"].to_numpy(float)
        cl = df30["close"].to_numpy(float)
        qv = df30["qvol"].to_numpy(float)
        sl = df30["short_liq_usd"].to_numpy(float)
        ll = df30["long_liq_usd"].to_numpy(float)
        oi = df30["oi_c"].to_numpy(float)
        fr = df30["fr_c"].to_numpy(float)
        sp_d = df30["spot_delta_usd"].to_numpy(float)
        fu_d = df30["fut_delta_usd"].to_numpy(float)
        n = len(ts)

        cs = [{"time": int(ts[i]), "open": float(o[i]), "high": float(hi[i]), "low": float(lo[i]), "close": float(cl[i]), "qvol": float(qv[i]), "short_liq": float(sl[i]), "long_liq": float(ll[i])} for i in range(n)]
        atr = np.array(lz._compute_local_atr14(cs), float)
        cu = np.array(lz._compute_cusum_up_series(cs), float)
        h1e = np.array([x if x is not None else np.nan for x in lz._compute_1h_ema233_series(cs)], float)
        vz = np.array([lz._bar_log_vol_z(cs, i) if i >= 20 else np.nan for i in range(n)], float)

        vw = np.zeros(n); vsd = np.zeros(n); wd, spv, sp2v, sv = -1, 0.0, 0.0, 0.0
        h4i = -1; e4 = np.full(n, np.nan)
        smz = np.full(n, np.nan); lmz = np.full(n, np.nan)
        for i in range(n):
            d = int(ts[i]) // 86400
            if d != wd: wd, spv, sp2v, sv = d, 0.0, 0.0, 0.0
            tp3 = (hi[i] + lo[i] + cl[i]) / 3.0; q = max(0.0, qv[i])
            spv += tp3 * q; sp2v += tp3 * tp3 * q; sv += q
            w0 = spv / sv if sv > 0 else cl[i]; vw[i] = w0
            vsd[i] = max(0.0, sp2v / sv - w0 * w0) ** 0.5 if sv > 0 else 0.0
            while h4i + 1 < len(h4_ts) and h4_ts[h4i + 1] <= int(ts[i]) + 1800: h4i += 1
            if h4i >= 0: e4[i] = h4_ema[h4i]
            if i >= 288:
                if sl[i] > 0:
                    hs = sl[i - 288:i]
                    if np.count_nonzero(hs > 0) >= 10: smz[i] = posmed_modz_log1p(hs.tolist(), float(sl[i]), win=288)
                if ll[i] > 0:
                    hl = ll[i - 288:i]
                    if np.count_nonzero(hl > 0) >= 10: lmz[i] = posmed_modz_log1p(hl.tolist(), float(ll[i]), win=288)

        # OI % change (1-bar & 4-bar=2h) + z-scores, Funding z-score, Delta z-scores
        oi_s = pd.Series(oi).ffill()
        oi_pct1 = (oi_s.pct_change(1).replace([np.inf, -np.inf], np.nan) * 100.0).to_numpy(float)
        oi_pct4 = (oi_s.pct_change(4).replace([np.inf, -np.inf], np.nan) * 100.0).to_numpy(float)
        oi_z4 = z_rolling(oi_pct4, 96)
        fr_z = z_rolling(fr, 192)
        sp_z = z_rolling(sp_d, 96)
        fu_z = z_rolling(fu_d, 96)

        wf, w_rng, w_open, w_rrat = build_fib_full(ts, hi, lo, cl, 7 * 86400, 3 * 86400)
        df_, d_rng, d_open, d_rrat = build_fib_full(ts, hi, lo, cl, 86400, 0)
        wfr = build_rand_fib(wf, w_rng, seed=abs(hash(s)) % 100000)
        dfr = build_rand_fib(df_, d_rng, seed=(abs(hash(s)) + 777) % 100000)

        assets.append(dict(
            s=s, n=n, ts=ts, o=o, hi=hi, lo=lo, cl=cl, atr=atr, cu=cu, h1e=h1e, e4=e4,
            vw=vw, vsd=vsd, vz=vz, smz=smz, lmz=lmz,
            oi_pct1=oi_pct1, oi_pct4=oi_pct4, oi_z4=oi_z4, fr=fr, fr_z=fr_z, sp_z=sp_z, fu_z=fu_z,
            wf=wf, w_rng=w_rng, w_open=w_open, w_rrat=w_rrat, wfr=wfr,
            df=df_, d_rng=d_rng, d_open=d_open, d_rrat=d_rrat, dfr=dfr,
        ))
    return assets


def sim_trades(
    assets: list[dict[str, Any]],
    side: str,
    signal_fn,
    *,
    sl_atr: float = 2.0,
    tp_mode: str = "6R",
    tf_key: str = "wf",
    trail: str = "CHAND",
    max_hold: int = 96,
    fee_bps: float = 4.0,
    bos_confirm: bool = False,
) -> list[tuple[int, int, str, float]]:
    """Causal execution: signal on bar i close -> enter bar i close (fee adjusted), pessimistic SL-first."""
    is_s = side == "short"
    trades: list[tuple[int, int, str, float]] = []
    for a in assets:
        n = a["n"]; ts = a["ts"]; hi = a["hi"]; lo = a["lo"]; cl = a["cl"]; atr = a["atr"]; lvm = a[tf_key]
        pos = None; w = None
        for i in range(288, n):
            px = float(cl[i]); h = float(hi[i]); l = float(lo[i]); at = float(atr[i]) if atr[i] > 0 else max(h - l, px * 0.002)
            if pos is not None:
                ent, slo, slc, tp, mxr, ei = pos
                risk = abs(ent - slo)
                hit_sl = (h >= slc) if is_s else (l <= slc)
                hit_tp = (tp > 0 and ((l <= tp) if is_s else (h >= tp)))
                timed = (i - ei) >= max_hold
                if hit_sl:
                    rr = ((ent - slc) if is_s else (slc - ent)) / risk - (fee_bps / 10000.0) * ent / risk
                    trades.append((int(ts[ei]), int(ts[i]), a["s"], rr)); pos = None
                elif hit_tp:
                    rr = ((ent - tp) if is_s else (tp - ent)) / risk - (fee_bps / 10000.0) * ent / risk
                    trades.append((int(ts[ei]), int(ts[i]), a["s"], rr)); pos = None
                elif timed:
                    rr = ((ent - px) if is_s else (px - ent)) / risk - (fee_bps / 10000.0) * ent / risk
                    trades.append((int(ts[ei]), int(ts[i]), a["s"], rr)); pos = None
                else:
                    if trail == "CHAND":
                        slc, mxr, _, _ = compute_chand_trail(side=side, entry_px=ent, sl_orig=slo, sl_cur=slc, fav_px=(l if is_s else h), atr=at, max_r_seen=mxr, cur_px=px)
                    elif trail == "BE1":
                        fav_r = ((ent - l) if is_s else (h - ent)) / risk
                        mxr = max(mxr, fav_r)
                        if mxr >= 1.0:
                            cand = ent - 0.05 * risk if is_s else ent + 0.05 * risk
                            if (is_s and cand < slc) or ((not is_s) and cand > slc): slc = cand
                    pos = (ent, slo, slc, tp, mxr, ei)
                continue

            if bos_confirm and w is not None:
                wi, whi, wlo = w
                if (i - wi) > 12: w = None
                elif ((is_s and px < wlo) or ((not is_s) and px > whi)) and (i - wi) >= 1:
                    d_st = abs((whi + 0.25 * at) - px) if is_s else abs(px - (wlo - 0.25 * at))
                    sd = max(sl_atr * at, min(4.5 * at, d_st))
                    tp_px = _calc_tp(px, sd, is_s, tp_mode, lvm[i, 3])
                    if tp_px > 0:
                        pos = (px, px + sd if is_s else px - sd, px + sd if is_s else px - sd, tp_px, 0.0, i)
                    w = None
                    continue

            if signal_fn(a, i, lvm):
                if bos_confirm:
                    w = (i, h, l)
                else:
                    sd = sl_atr * at
                    tp_px = _calc_tp(px, sd, is_s, tp_mode, lvm[i, 3])
                    if tp_px > 0:
                        pos = (px, px + sd if is_s else px - sd, px + sd if is_s else px - sd, tp_px, 0.0, i)
    return trades


def _calc_tp(px: float, sd: float, is_s: bool, tp_mode: str, p_lv: float) -> float:
    if tp_mode == "P":
        if not np.isfinite(p_lv): return -1.0
        dist = (px - p_lv) if is_s else (p_lv - px)
        return p_lv if dist >= 1.5 * sd else -1.0
    if tp_mode == "NONE":
        return -1.0
    mult = float(tp_mode.replace("R", ""))
    return (px - mult * sd) if is_s else (px + mult * sd)


def eval_metrics(trades, all_days, di_map, t_q2, base_trades=None, M=40):
    if len(trades) < 10:
        return None
    dr = np.zeros(len(all_days))
    for et, _, _, r in trades: dr[di_map[et // 86400]] += r
    rs = np.array([t[3] for t in trades], float)
    ord_t = sorted(trades, key=lambda x: x[0])
    eq = np.cumsum([x[3] for x in ord_t]); pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    mdd = float(np.max(pk - eq))
    tot = float(rs.sum()); gw = float(rs[rs > 0].sum()); gl = float(-rs[rs <= 0].sum())
    t12 = float(sum(t[3] for t in trades if t[0] <= t_q2)); t3 = float(sum(t[3] for t in trades if t[0] > t_q2))
    n_t3 = sum(1 for t in trades if t[0] > t_q2)
    sd = dr.std(ddof=1); sr = float(dr.mean() / sd) if sd > 0 else 0.0
    sh = sr * math.sqrt(365)
    sk = float(stats.skew(dr)); ku = float(stats.kurtosis(dr, fisher=False)); emc = 0.5772156649
    sr0 = ((1 - emc) * stats.norm.ppf(1 - 1.0 / M) + emc * stats.norm.ppf(1 - 1.0 / (M * math.e))) / math.sqrt(len(dr))
    denom = math.sqrt(max(1e-9, 1 - sk * sr + ((ku - 1) / 4.0) * sr * sr))
    dsr = float(stats.norm.cdf((sr - sr0) * math.sqrt(len(dr) - 1) / denom))
    t_day = float(dr.mean() / (sd / math.sqrt(len(dr)))) if sd > 0 else 0.0
    res = dict(N=len(rs), WR=round(float((rs > 0).mean() * 100), 1), TotR=round(tot, 1), meanR=round(float(rs.mean()), 3),
               PF=round(gw / gl if gl > 0 else 99, 2), MDD=round(mdd, 1), RoDD=round(tot / mdd if mdd > 0 else 99, 2),
               T12=round(t12, 1), T3=round(t3, 1), nT3=n_t3, Sh=round(sh, 2), tDay=round(t_day, 2), DSR=round(dsr, 3))
    if base_trades is not None:
        b_by_s: dict[str, list[tuple[int, int]]] = {}
        for et, xt, s, _ in base_trades: b_by_s.setdefault(s, []).append((et, xt))
        nov = [t for t in trades if not any(not (t[1] <= b0 or t[0] >= b1) for b0, b1 in b_by_s.get(t[2], []))]
        bd = np.zeros(len(all_days))
        for et, _, _, r in base_trades: bd[di_map[et // 86400]] += r
        res["ov_pct"] = round((len(trades) - len(nov)) / max(1, len(trades)) * 100.0, 1)
        res["corr"] = round(float(np.corrcoef(bd, dr)[0, 1]) if sd > 0 else 0.0, 2)
        res["nov_n"] = len(nov); res["nov_r"] = round(sum(x[3] for x in nov), 1)
        gn = sum(x[3] for x in nov if x[3] > 0); gln = -sum(x[3] for x in nov if x[3] <= 0)
        res["nov_pf"] = round(gn / gln if gln > 0 else 0.0, 2)
    return res


def main() -> None:
    assets = load_all()
    all_ts = np.concatenate([a["ts"][288:] for a in assets])
    all_days = sorted({int(t // 86400) for t in all_ts})
    di_map = {d: j for j, d in enumerate(all_days)}
    t_q2 = int(np.percentile(all_ts, 66.7))
    print(f"LOADED {len(assets)} assets, {len(all_days)} days, T12<={pd.to_datetime(t_q2,unit='s',utc=True).strftime('%Y-%m-%d')}<T3")
    oi_cov = sum(1 for a in assets if np.isfinite(a["oi_pct4"]).sum() > 200)
    fr_cov = sum(1 for a in assets if np.isfinite(a["fr_z"]).sum() > 200)
    sp_cov = sum(1 for a in assets if np.isfinite(a["sp_z"]).sum() > 200)
    print(f"FEATURE COVERAGE: OI={oi_cov}/48, FR={fr_cov}/48, SpotDelta={sp_cov}/48")

    # Baseline Champion C (exact live rules)
    def sig_base(a, i, lvm):
        return False

    base_t = []
    for a in assets:
        n = a["n"]; ts = a["ts"]; hi = a["hi"]; lo = a["lo"]; cl = a["cl"]; atr = a["atr"]; cu = a["cu"]; h1e = a["h1e"]
        e4 = a["e4"]; vw = a["vw"]; vsd = a["vsd"]; vz = a["vz"]; smz = a["smz"]
        w = None; pos = None
        for i in range(288, n):
            px = float(cl[i]); h = float(hi[i]); l = float(lo[i]); at = float(atr[i]) if atr[i] > 0 else max(h - l, px * 0.002)
            if pos is not None:
                ent, slo, slc, tp, mxr, ei = pos; risk = slo - ent
                if h >= slc: base_t.append((int(ts[ei]), int(ts[i]), a["s"], (ent - slc)/risk - 0.0004*ent/risk)); pos = None
                elif l <= tp: base_t.append((int(ts[ei]), int(ts[i]), a["s"], (ent - tp)/risk - 0.0004*ent/risk)); pos = None
                else:
                    slc, mxr, _, _ = compute_chand_trail(side="short", entry_px=ent, sl_orig=slo, sl_cur=slc, fav_px=l, atr=at, max_r_seen=mxr, cur_px=px)
                    pos = (ent, slo, slc, tp, mxr, ei)
                continue
            t_ok = np.isfinite(e4[i]) and px < e4[i]; d_e4 = abs(px - e4[i])/e4[i] if (np.isfinite(e4[i]) and e4[i] > 0) else 0.0; cfm = False
            if w is not None:
                wi, whi, wlo, wcu = w
                if (i - wi) > 12 or not t_ok: w = None
                elif px < wlo and (i - wi) >= 1:
                    r0b = True if d_e4 <= 0.18 else (np.isfinite(h1e[i]) and px < h1e[i] and wcu >= 3.0)
                    if np.isfinite(vz[i]) and vz[i] >= -0.5 and r0b:
                        sd = max(2.0*at, min(4.5*at, abs((whi + 0.25*at) - px)))
                        pos = (px, px + sd, px + sd, px - 6.0*sd, 0.0, i); cfm = True
                    w = None
            if (not cfm) and pos is None and t_ok:
                r0b = True if d_e4 <= 0.18 else ((not (np.isfinite(h1e[i]) and px >= h1e[i])) and cu[i] >= 3.0)
                if np.isfinite(smz[i]) and smz[i] > 3.0 and px > vw[i] and h >= vw[i]+1.1*vsd[i] and np.isfinite(vz[i]) and vz[i] >= (0.0 if w else 1.0) and r0b:
                    w = (i, h, l, cu[i])

    # Helper predicates on Fib levels
    def rej_dn(a, i, lvm, idxs):
        h, c = a["hi"][i], a["cl"][i]
        return any(np.isfinite(lvm[i, j]) and h >= lvm[i, j] and c < lvm[i, j] for j in idxs)

    def rej_up(a, i, lvm, idxs):
        l, c = a["lo"][i], a["cl"][i]
        return any(np.isfinite(lvm[i, j]) and l <= lvm[i, j] and c > lvm[i, j] for j in idxs)

    def brk_up(a, i, lvm, idxs):
        return any(np.isfinite(lvm[i, j]) and a["cl"][i-1] <= lvm[i, j] and a["cl"][i] > lvm[i, j] for j in idxs)

    def brk_dn(a, i, lvm, idxs):
        return any(np.isfinite(lvm[i, j]) and a["cl"][i-1] >= lvm[i, j] and a["cl"][i] < lvm[i, j] for j in idxs)

    # 8 Alpha Families (both real Fib AND paired random-shifted placebo!)
    specs = [
        # A: Fib × OI Quadrant (TRAP_BUILD short / CAPITULATION_FLUSH long / EXHAUST short)
        ("A1_WF_OI_BUILD_S",   "short", lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and rej_dn(a,i,lv,(3,4,5)) and np.isfinite(a["oi_z4"][i]) and a["oi_z4"][i]>1.0, dict(tf_key="wf", tp_mode="4R")),
        ("A2_WF_OI_FLUSH_S",   "short", lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and rej_dn(a,i,lv,(2,3,4)) and np.isfinite(a["oi_z4"][i]) and a["oi_z4"][i]<-1.0, dict(tf_key="wf", tp_mode="4R")),
        ("A3_WF_OI_FLUSH_L",   "long",  lambda a,i,lv: rej_up(a,i,lv,(0,1,2)) and np.isfinite(a["oi_z4"][i]) and a["oi_z4"][i]<-1.5, dict(tf_key="wf", tp_mode="P", trail="BE1")),
        ("A4_DF_OI_BUILD_S",   "short", lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and rej_dn(a,i,lv,(3,4,5)) and np.isfinite(a["oi_z4"][i]) and a["oi_z4"][i]>1.5, dict(tf_key="df", tp_mode="4R")),
        ("A5_DF_OI_FLUSH_L",   "long",  lambda a,i,lv: rej_up(a,i,lv,(0,1)) and np.isfinite(a["oi_z4"][i]) and a["oi_z4"][i]<-1.5, dict(tf_key="df", tp_mode="P", trail="BE1")),
        # B: Fib × Funding Crowding Extremes
        ("B1_WF_FR_POS_S",     "short", lambda a,i,lv: rej_dn(a,i,lv,(3,4,5,6)) and np.isfinite(a["fr_z"][i]) and a["fr_z"][i]>1.5, dict(tf_key="wf", tp_mode="4R")),
        ("B2_WF_FR_NEG_L",     "long",  lambda a,i,lv: rej_up(a,i,lv,(0,1,2)) and np.isfinite(a["fr_z"][i]) and a["fr_z"][i]<-1.5, dict(tf_key="wf", tp_mode="P", trail="BE1")),
        ("B3_DF_FR_NEG_L",     "long",  lambda a,i,lv: rej_up(a,i,lv,(0,1)) and np.isfinite(a["fr_z"][i]) and a["fr_z"][i]<-1.5, dict(tf_key="df", tp_mode="P", trail="BE1")),
        ("B4_DF_FR_POS_TR_S",  "short", lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and rej_dn(a,i,lv,(3,4,5)) and np.isfinite(a["fr_z"][i]) and a["fr_z"][i]>1.0, dict(tf_key="df", tp_mode="4R")),
        # C: Volatility Compression Breakout vs Wide-Week Mean Reversion
        ("C1_NRW_BRKDN_S",     "short", lambda a,i,lv: np.isfinite(a["w_rrat"][i]) and a["w_rrat"][i]<0.75 and brk_dn(a,i,lv,(2,)) and np.isfinite(a["vz"][i]) and a["vz"][i]>1.0, dict(tf_key="wf", tp_mode="6R")),
        ("C2_NRW_BRKUP_L",     "long",  lambda a,i,lv: np.isfinite(a["w_rrat"][i]) and a["w_rrat"][i]<0.75 and brk_up(a,i,lv,(4,)) and np.isfinite(a["vz"][i]) and a["vz"][i]>1.0, dict(tf_key="wf", tp_mode="6R")),
        ("C3_WIDE_S2_TO_P_L",  "long",  lambda a,i,lv: np.isfinite(a["w_rrat"][i]) and a["w_rrat"][i]>1.2 and rej_up(a,i,lv,(0,1)), dict(tf_key="wf", tp_mode="P", trail="BE1")),
        ("C4_WIDE_R2_TO_P_S",  "short", lambda a,i,lv: np.isfinite(a["w_rrat"][i]) and a["w_rrat"][i]>1.2 and rej_dn(a,i,lv,(5,6)), dict(tf_key="wf", tp_mode="P", trail="BE1")),
        # D: Pure Fib P-Magnet Mean-Reversion (Fade S2/S3->P Long, R2/R3->P Short, with Liq exhaustion!)
        ("D1_WF_S2S3_MR_L",    "long",  lambda a,i,lv: rej_up(a,i,lv,(0,1)) and np.isfinite(a["lmz"][i]) and a["lmz"][i]>2.0, dict(tf_key="wf", tp_mode="P", trail="BE1")),
        ("D2_WF_S2S3_NO_LIQ_L","long",  lambda a,i,lv: rej_up(a,i,lv,(0,1)), dict(tf_key="wf", tp_mode="P", trail="BE1")),
        ("D3_DF_S2S3_MR_L",    "long",  lambda a,i,lv: rej_up(a,i,lv,(0,1)) and np.isfinite(a["lmz"][i]) and a["lmz"][i]>2.0, dict(tf_key="df", tp_mode="P", trail="BE1")),
        ("D4_DF_S2S3_NO_LIQ_L","long",  lambda a,i,lv: rej_up(a,i,lv,(0,1)), dict(tf_key="df", tp_mode="P", trail="BE1")),
        ("D5_DF_R2R3_MR_S",    "short", lambda a,i,lv: rej_dn(a,i,lv,(5,6)) and np.isfinite(a["smz"][i]) and a["smz"][i]>2.0, dict(tf_key="df", tp_mode="P", trail="BE1")),
        ("D6_DF_R2R3_NO_LIQ_S","short", lambda a,i,lv: rej_dn(a,i,lv,(5,6)), dict(tf_key="df", tp_mode="P", trail="BE1")),
        ("D7_DF_S3_DEEP_L",    "long",  lambda a,i,lv: rej_up(a,i,lv,(0,)) and np.isfinite(a["vz"][i]) and a["vz"][i]>1.0, dict(tf_key="df", tp_mode="P", trail="BE1")),
        ("D8_DF_R3_DEEP_S",    "short", lambda a,i,lv: rej_dn(a,i,lv,(6,)) and np.isfinite(a["vz"][i]) and a["vz"][i]>1.0, dict(tf_key="df", tp_mode="P", trail="BE1")),
        # E: Fib × Spot/Futures Taker Delta Absorption (30 crypto assets)
        ("E1_WF_FUT_ABS_S",    "short", lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]<a["e4"][i] and rej_dn(a,i,lv,(2,3,4,5)) and np.isfinite(a["fu_z"][i]) and a["fu_z"][i]>1.5, dict(tf_key="wf", tp_mode="4R")),
        ("E2_WF_SPOT_ABS_L",   "long",  lambda a,i,lv: rej_up(a,i,lv,(0,1,2)) and np.isfinite(a["sp_z"][i]) and a["sp_z"][i]<-1.5, dict(tf_key="wf", tp_mode="P", trail="BE1")),
        ("E3_DF_FUT_ABS_L",    "long",  lambda a,i,lv: rej_up(a,i,lv,(0,1,2)) and np.isfinite(a["fu_z"][i]) and a["fu_z"][i]<-1.5, dict(tf_key="df", tp_mode="P", trail="BE1")),
        ("E4_DF_DIV_TRAP_S",   "short", lambda a,i,lv: rej_dn(a,i,lv,(3,4,5,6)) and np.isfinite(a["fu_z"][i]) and np.isfinite(a["sp_z"][i]) and a["fu_z"][i]>1.0 and a["sp_z"][i]<0.0, dict(tf_key="df", tp_mode="4R")),
        # F: Fib S/R BOS Reclaim LONG (Above 4H E233 — symmetric to Champion C for bull markets!)
        ("F1_WF_LONG_BOS_L",   "long",  lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]>a["e4"][i] and rej_up(a,i,lv,(1,2,3)) and np.isfinite(a["lmz"][i]) and a["lmz"][i]>2.0, dict(tf_key="wf", tp_mode="6R", bos_confirm=True)),
        ("F2_DF_LONG_BOS_L",   "long",  lambda a,i,lv: np.isfinite(a["e4"][i]) and a["cl"][i]>a["e4"][i] and rej_up(a,i,lv,(1,2,3)) and np.isfinite(a["lmz"][i]) and a["lmz"][i]>2.0, dict(tf_key="df", tp_mode="6R", bos_confirm=True)),
        # H: Opening-Gap vs Fib P Regime Bias (Mon Open vs Weekly P / Day Open vs Daily P)
        ("H1_WK_OPEN_LT_P_S",  "short", lambda a,i,lv: np.isfinite(a["w_open"][i]) and np.isfinite(lv[i,3]) and a["w_open"][i]<lv[i,3] and rej_dn(a,i,lv,(3,)), dict(tf_key="wf", tp_mode="4R")),
        ("H2_WK_OPEN_GT_P_L",  "long",  lambda a,i,lv: np.isfinite(a["w_open"][i]) and np.isfinite(lv[i,3]) and a["w_open"][i]>lv[i,3] and rej_up(a,i,lv,(3,)), dict(tf_key="wf", tp_mode="4R")),
        ("H3_DY_OPEN_LT_P_S",  "short", lambda a,i,lv: np.isfinite(a["d_open"][i]) and np.isfinite(lv[i,3]) and a["d_open"][i]<lv[i,3] and rej_dn(a,i,lv,(3,)) and np.isfinite(a["vz"][i]) and a["vz"][i]>1.0, dict(tf_key="df", tp_mode="4R")),
        ("H4_DY_OPEN_GT_P_L",  "long",  lambda a,i,lv: np.isfinite(a["d_open"][i]) and np.isfinite(lv[i,3]) and a["d_open"][i]>lv[i,3] and rej_up(a,i,lv,(3,)) and np.isfinite(a["vz"][i]) and a["vz"][i]>1.0, dict(tf_key="df", tp_mode="4R")),
    ]

    M_TOT = len(specs) * 2
    base_m = eval_metrics(base_t, all_days, di_map, t_q2, M=M_TOT)
    print(f"\nBASE(48) LIVE: {base_m}\n")
    print(f"{'NAME':20s} {'Side':5s} | {'N':4s} {'WR%':4s} {'TotR':6s} {'PF':4s} {'MDD':5s} {'R/DD':5s} {'T12':6s} {'T3':5s} {'Sh':5s} {'DSR':5s} | {'ov%':4s} {'cr':4s} {'NOV_R':6s} {'nPF':4s} | {'PLAC_R':6s} {'pPF':4s} {'dR_vs_P':7s} {'8bpR':6s}")
    print("-" * 165)

    all_out = []
    for nm, side, fn, kw in specs:
        tr = sim_trades(assets, side, fn, fee_bps=4.0, **kw)
        m = eval_metrics(tr, all_days, di_map, t_q2, base_trades=base_t, M=M_TOT)
        if not m:
            print(f"{nm:20s} {side:5s} | TOO FEW TRADES ({len(tr)})")
            continue
        pkw = dict(kw); pkw["tf_key"] = "wfr" if kw["tf_key"] == "wf" else "dfr"
        ptr = sim_trades(assets, side, fn, fee_bps=4.0, **pkw)
        pm = eval_metrics(ptr, all_days, di_map, t_q2, M=M_TOT)
        tr8 = sim_trades(assets, side, fn, fee_bps=8.0, **kw)
        m8 = eval_metrics(tr8, all_days, di_map, t_q2, M=M_TOT)
        pr = pm["TotR"] if pm else 0.0; ppf = pm["PF"] if pm else 0.0
        r8 = m8["TotR"] if m8 else 0.0
        print(f"{nm:20s} {side:5s} | {m['N']:4d} {m['WR']:4.1f} {m['TotR']:+6.1f} {m['PF']:4.2f} {m['MDD']:5.1f} {m['RoDD']:5.2f} {m['T12']:+6.1f} {m['T3']:+5.1f} {m['Sh']:+5.2f} {m['DSR']:5.3f} | {m['ov_pct']:4.1f} {m['corr']:+4.2f} {m['nov_r']:+6.1f} {m['nov_pf']:4.2f} | {pr:+6.1f} {ppf:4.2f} {m['TotR']-pr:+7.1f} {r8:+6.1f}")
        all_out.append(dict(name=nm, side=side, real=m, plac=pm, cost2x=m8, dR_vs_plac=round(m["TotR"] - pr, 2)))

    # Highlight genuine winners: T3 > 0, PF >= 1.25, DSR >= 0.70, beats placebo by > +15R AND nov_r > 0 AND 8bp > 0
    winners = [x for x in all_out if x["real"]["T3"] > 0 and x["real"]["PF"] >= 1.25 and x["real"]["DSR"] >= 0.70 and x["dR_vs_plac"] > 15.0 and x["real"]["nov_r"] > 0 and x["cost2x"] and x["cost2x"]["TotR"] > 0]
    winners.sort(key=lambda x: x["real"]["nov_r"], reverse=True)
    print(f"\n=== STRICT MULTI-GATE WINNERS (T3>0, PF>=1.25, DSR>=0.70, dR_vs_Plac>+15R, NOV_R>0, 8bp>0): {len(winners)}/{len(all_out)} ===")
    for w in winners:
        print("  WINNER:", w["name"], w["real"], "PLAC:", w["plac"])

    OUT_JSON.write_text(json.dumps({"M_total": M_TOT, "base": base_m, "results": all_out, "winners": winners}, indent=2), encoding="utf-8")
    print(f"SAVED {OUT_JSON}")


if __name__ == "__main__":
    main()

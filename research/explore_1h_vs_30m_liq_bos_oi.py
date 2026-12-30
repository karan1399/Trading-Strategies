"""Apples-to-apples exploration: 1H vs 30M Liquidation Candle + BOS Confirmation + OI Behavior & Correlation.

Strictly causal:
- Liq spike at closed bar k (sz/lz > z_thr); BOS trigger at closed bar t in [k+1 .. k+ttl] (close < spike_lo for SHORT, close > spike_hi for LONG).
- Entry at op[t+1]; SL-first intrabar tie-breaking; 8h funding; Base 12bp RT / Stress 24bp RT + 0.15R stop-slip (all stops).
- Canonical split: IS < 2026-06-01 UTC, OOS >= 2026-06-01 UTC.
- Universes: CRYPTO_252, D60, SP_19 (exact production basket).
"""
from __future__ import annotations

import json
import math
import pickle
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import stats

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from coinglass_live_3058.engine import RAY1D_D60_SYMS, SP_EMA1597_SYMS_19
from research.squeeze_stall_and_micro_alpha import (
    SPLIT_TS,
    _dsr,
    _sim_trade,
    _summarize,
)

np.seterr(divide="ignore", invalid="ignore")
CACHE_PATH = ROOT / "research" / "_hf_cache_407.pkl"
OUT_JSON = ROOT / "research" / "out_1h_vs_30m_liq_bos_oi.json"
PRIOR_TRIALS = 106


def _extract_bos_events(
    s: dict,
    sym: str,
    d60: int,
    sp19: int,
    btc_dist_map: dict[int, float],
    tf: str,  # "1h" or "30m"
    side: int,  # -1 short, +1 long
    z_thr: float = 1.75,
    ttl: int = 6,
    tp_r: float = 3.0,
    chand_mult: float = 0.0,
    chand_arm_r: float = 2.0,
    max_bars: int = 120,
    sl_min_pct: float = 0.005,
    sl_max_pct: float = 0.10,
) -> list[dict]:
    """Extract EVERY raw causal Liq-Spike -> BOS event (minimal pre-filter so we can run unbiased OI correlations!)."""
    ts = s["ts"]
    n = len(ts)
    if n < 300:
        return []
    op = s["op"].astype(np.float64)
    hi = s["hi"].astype(np.float64)
    lo = s["lo"].astype(np.float64)
    cl = s["cl"].astype(np.float64)
    atr = s["atr"].astype(np.float64)
    fbp = s["fbp"].astype(np.float64)
    z_arr = np.nan_to_num(s["sz"] if side < 0 else s["lz"], nan=0.0).astype(np.float64)
    wick_arr = s["upw" if side < 0 else "dnw"].astype(np.float64)
    oi2 = s["oi2h"].astype(np.float64)
    oi4 = s["oi4h"].astype(np.float64)
    oi1d = s["oi1d"].astype(np.float64)
    rsi = s["rsi"].astype(np.float64)
    fd4 = s["fd4h"].astype(np.float64)
    sd4 = s["sd4h"].astype(np.float64)
    prem = s["prem_c"].astype(np.float64)
    qv = s["qv"].astype(np.float64)
    sma_k = "SMA1100" if tf == "1h" else "s2200"
    sma = s["ma"][sma_k].astype(np.float64)
    e233 = s["ma"]["EMA233" if tf == "1h" else "e233"].astype(np.float64)
    fwd_bars_24h = 24 if tf == "1h" else 48

    imp = np.flatnonzero((z_arr > z_thr) & np.isfinite(atr) & (atr > 0))
    if len(imp) == 0:
        return []

    out = []
    busy_until = -1
    for k in imp:
        ki = int(k)
        if ki < 100 or ki <= busy_until or ki + 2 >= n:
            continue
        spk_lo = float(lo[ki])
        spk_hi = float(hi[ki])
        ext = spk_hi if side < 0 else spk_lo
        end_w = min(n - 3, ki + ttl)
        for t in range(ki + 1, end_w + 1):
            if side < 0:
                ext = max(ext, float(hi[t]))
                hit = float(cl[t]) < spk_lo
            else:
                ext = min(ext, float(lo[t]))
                hit = float(cl[t]) > spk_hi
            if not hit:
                continue
            at = float(atr[t])
            if not (np.isfinite(at) and at > 0):
                break
            sl_px = (ext + 0.5 * at) if side < 0 else (ext - 0.5 * at)
            res = _sim_trade(
                t, side, sl_px, op, hi, lo, cl, atr, fbp, ts,
                tp_r=tp_r, max_bars=max_bars, chand_mult=chand_mult, chand_arm_r=chand_arm_r,
                sl_min_pct=sl_min_pct, sl_max_pct=sl_max_pct,
            )
            if res is None:
                break
            rb, rs, ex_i, rsn = res
            busy_until = ex_i
            ets = int(ts[t + 1])
            bd = btc_dist_map.get(int(ts[t]), np.nan)
            ad = ((cl[t] / sma[t]) - 1.0) * 100.0 if (np.isfinite(sma[t]) and sma[t] > 0) else np.nan
            e_dist = ((cl[t] / e233[t]) - 1.0) * 100.0 if (np.isfinite(e233[t]) and e233[t] > 0) else np.nan
            # Causal 24h signed forward return (diagnostic only for Spearman corr)
            f_idx = min(n - 1, t + 1 + fwd_bars_24h)
            fwd24 = side * (cl[f_idx] / op[t + 1] - 1.0) * 100.0 if (op[t + 1] > 0 and f_idx > t + 1) else np.nan
            sl_pct = abs(sl_px - float(op[t + 1])) / float(op[t + 1]) * 100.0
            # Normalized order flow (4h delta / 4h qvol proxy)
            qv_4 = float(np.sum(qv[max(0, t - (3 if tf == "1h" else 7)) : t + 1]))
            fdr = float(fd4[t] / qv_4) if qv_4 > 0 else np.nan
            sdr = float(sd4[t] / qv_4) if qv_4 > 0 else np.nan
            out.append({
                "tf": tf, "sym": sym, "side": "S" if side < 0 else "L", "d60": d60, "sp19": sp19,
                "ts": ets, "exit_ts": int(ts[ex_i]), "oos": int(ets >= SPLIT_TS),
                "rb": rb, "rs": rs, "rsn": rsn, "fwd24": float(fwd24), "sl_pct": float(sl_pct),
                "wait_bars": int(t - ki),
                "z_spk": float(z_arr[ki]), "wick_spk": float(wick_arr[ki]),
                "oi2_spk": float(oi2[ki]), "oi4_spk": float(oi4[ki]), "oi1d_spk": float(oi1d[ki]),
                "oi2_cf": float(oi2[t]), "oi4_cf": float(oi4[t]), "oi1d_cf": float(oi1d[t]),
                "oi_d4": float(oi4[t] - oi4[ki]) if (np.isfinite(oi4[t]) and np.isfinite(oi4[ki])) else np.nan,
                "rsi_cf": float(rsi[t]), "btc_dist": float(bd), "a_dist": float(ad), "e233_dist": float(e_dist),
                "fdr_cf": fdr, "sdr_cf": sdr, "prem_cf": float(prem[t]), "fbp_cf": float(fbp[t]),
                "spk_green": int(cl[ki] > op[ki]), "cf_red": int(cl[t] < op[t]),
            })
            break
    return out


def _fmt_row(label: str, df: pd.DataFrame, ts_min: int, ts_max: int, m_cum: int) -> dict:
    if len(df) == 0:
        return {"label": label, "n": 0}
    sb = _summarize(df, "rb", ts_min, ts_max)
    sa = _summarize(df, "rs", ts_min, ts_max)
    si = _summarize(df[df["oos"] == 0], "rs", ts_min, SPLIT_TS - 86400)
    so = _summarize(df[df["oos"] == 1], "rs", SPLIT_TS, ts_max)
    d6 = df[df["d60"] == 1]
    d6a = _summarize(d6, "rs", ts_min, ts_max)
    d6o = _summarize(d6[d6["oos"] == 1], "rs", SPLIT_TS, ts_max)
    sp = df[df["sp19"] == 1]
    spa = _summarize(sp, "rs", ts_min, ts_max)
    spo = _summarize(sp[sp["oos"] == 1], "rs", SPLIT_TS, ts_max)
    # Ex-top-3-days & positive months
    ds = df.groupby(pd.to_datetime(df["exit_ts"], unit="s", utc=True).dt.floor("D"))["rs"].sum().sort_values(ascending=False)
    ex3 = float(sa["sum_r"] - ds.head(3).sum())
    mo = df.groupby(pd.to_datetime(df["exit_ts"], unit="s", utc=True).dt.strftime("%Y-%m"))["rs"].sum()
    dsr_v = _dsr(sa["daily"], m_cum) * 100.0
    print(
        f"{label:<28} N={sa['n']:>5} WR={sa['wr']:>4.1f}% BPF={sb['pf']:>4.2f} SPF={sa['pf']:>4.2f} "
        f"R={sa['sum_r']:>+7.1f} (IS{si['sum_r']:>+6.1f}/OO{so['sum_r']:>+6.1f}) Sh={sa['sh']:>+5.2f} "
        f"ex3={ex3:>+6.1f} mo={int((mo>0).sum()):>2}/{len(mo)} | D60={d6a['pf']:>4.2f}({d6o['sum_r']:>+5.1f}) SP19={spa['pf']:>4.2f}({spo['sum_r']:>+5.1f})"
    )
    return {
        "label": label, "n": sa["n"], "wr": sa["wr"], "b_pf": sb["pf"], "s_pf": sa["pf"],
        "sum_r": sa["sum_r"], "is_r": si["sum_r"], "oos_r": so["sum_r"],
        "sh": sa["sh"], "hac_t": sa["hac_t"], "dsr": round(dsr_v, 1),
        "ex_top3d": round(ex3, 1), "pos_mo": f"{int((mo>0).sum())}/{len(mo)}",
        "d60_n": d6a["n"], "d60_pf": d6a["pf"], "d60_oos": d6o["sum_r"],
        "sp19_n": spa["n"], "sp19_pf": spa["pf"], "sp19_oos": spo["sum_r"],
    }


def _spearman_table(df: pd.DataFrame, target: str, feats: list[str], title: str) -> dict:
    print(f"\n=== SPEARMAN CORRELATION: {title} (N={len(df):,}, target={target}) ===")
    res = {}
    for f in feats:
        sub = df[[f, target]].dropna()
        if len(sub) < 50:
            continue
        rho, p = stats.spearmanr(sub[f], sub[target])
        res[f] = {"rho": round(float(rho), 4), "p": float(p), "n": int(len(sub))}
    for f, v in sorted(res.items(), key=lambda kv: abs(kv[1]["rho"]), reverse=True):
        sig = "***" if v["p"] < 0.001 else ("**" if v["p"] < 0.01 else ("*" if v["p"] < 0.05 else ""))
        print(f"  {f:<14} rho={v['rho']:>+7.4f}  p={v['p']:.4g} {sig:<3} (n={v['n']:,})")
    return res


def _poison_check_1h(s1: dict, btc_map: dict[int, float]) -> float:
    t_cut = 5000
    orig = _extract_bos_events(s1, "SOL", 1, 1, btc_map, "1h", -1, ttl=6, tp_r=3.0)
    orig_pre = [(e["ts"], round(e["oi4_cf"], 6), round(e["oi1d_cf"], 6), round(e["a_dist"], 6)) for e in orig if e["ts"] <= int(s1["ts"][t_cut])]
    pois = {k: (v.copy() if isinstance(v, np.ndarray) else v) for k, v in s1.items()}
    for k in ("op", "hi", "lo", "cl", "sz", "oi2h", "oi4h", "oi1d", "atr", "rsi"):
        arr = pois[k].astype(np.float64)
        arr[t_cut + 1 :] = 123456.0
        pois[k] = arr
    pv = _extract_bos_events(pois, "SOL", 1, 1, btc_map, "1h", -1, ttl=6, tp_r=3.0)
    pv_pre = [(e["ts"], round(e["oi4_cf"], 6), round(e["oi1d_cf"], 6), round(e["a_dist"], 6)) for e in pv if e["ts"] <= int(s1["ts"][t_cut])]
    # Compare signal keys + features strictly before t_cut
    m = min(len(orig_pre), len(pv_pre))
    # Note: trades opened near t_cut could shift busy_until only after t_cut; check exact prefix match!
    diff = 0.0
    for a, b in zip(orig_pre, pv_pre):
        if a[0] != b[0]:
            diff = 1.0
            break
        diff = max(diff, abs(a[1] - b[1]), abs(a[2] - b[2]), abs(a[3] - b[3]))
    return diff if len(orig_pre) == len(pv_pre) else 1.0


def main() -> None:
    t0 = time.time()
    with CACHE_PATH.open("rb") as f:
        cache = pickle.load(f)
    c1, c30 = cache["c1"], cache["c30"]
    crypto_syms = sorted([s for s, ac in cache["ac_map"].items() if ac == "CRYPTO" and s in c1 and s in c30])

    # BTC macro dist maps (strictly causal — ma['SMA1100']/ma['s2200'] already store dist_pct in _hf_cache_407.pkl!)
    b1 = c1["BTC"]
    b1_dist = b1["ma"]["SMA1100"].astype(np.float64)
    b1_map = dict(zip(b1["ts"].tolist(), b1_dist.tolist()))

    b30 = c30["BTC"]
    b30_dist = b30["ma"]["s2200"].astype(np.float64)
    b30_map = dict(zip(b30["ts"].tolist(), b30_dist.tolist()))

    p_diff = _poison_check_1h(c1["SOL"], b1_map)
    print(f"FUTURE_POISON_TEST(1H Liq+BOS on SOL): diff={p_diff:.10f} ({'PASS' if p_diff == 0.0 else 'FAIL'})")

    ev_1h_s, ev_1h_l, ev_30_s, ev_1h_s_ch = [], [], [], []
    ts_min, ts_max = 10**12, 0
    for sym in crypto_syms:
        d60 = int(sym in RAY1D_D60_SYMS)
        sp19 = int(sym in SP_EMA1597_SYMS_19)
        s1 = c1[sym]
        if len(s1["ts"]) >= 300:
            ts_min = min(ts_min, int(s1["ts"][0]))
            ts_max = max(ts_max, int(s1["ts"][-1]))
        ev_1h_s.extend(_extract_bos_events(s1, sym, d60, sp19, b1_map, "1h", -1, z_thr=1.75, ttl=6, tp_r=3.0, max_bars=120))
        ev_1h_s_ch.extend(_extract_bos_events(s1, sym, d60, sp19, b1_map, "1h", -1, z_thr=1.75, ttl=6, tp_r=8.0, chand_mult=3.25, chand_arm_r=2.0, max_bars=120))
        ev_1h_l.extend(_extract_bos_events(s1, sym, d60, sp19, b1_map, "1h", +1, z_thr=1.75, ttl=6, tp_r=3.0, max_bars=120))
        ev_30_s.extend(_extract_bos_events(c30[sym], sym, d60, sp19, b30_map, "30m", -1, z_thr=1.75, ttl=12, tp_r=3.0, max_bars=240))

    d1s = pd.DataFrame(ev_1h_s)
    d1sc = pd.DataFrame(ev_1h_s_ch)
    d1l = pd.DataFrame(ev_1h_l)
    d3s = pd.DataFrame(ev_30_s)
    print(f"Extracted raw BOS events in {time.time()-t0:.1f}s: 1H_S={len(d1s):,} | 1H_S_CH={len(d1sc):,} | 1H_L={len(d1l):,} | 30M_S={len(d3s):,}")

    # PART A: Spearman OI & Feature Correlations on 1H SHORT & 1H LONG!
    feats = ["oi2_spk", "oi4_spk", "oi1d_spk", "oi2_cf", "oi4_cf", "oi1d_cf", "oi_d4", "z_spk", "wick_spk", "rsi_cf", "btc_dist", "a_dist", "e233_dist", "fdr_cf", "sdr_cf", "prem_cf", "fbp_cf", "wait_bars"]
    corr_s_r = _spearman_table(d1s, "rs", feats, "1H SHORT Liq+BOS -> Stressed R")
    corr_s_f = _spearman_table(d1s, "fwd24", feats, "1H SHORT Liq+BOS -> Forward 24h Signed Return%")
    corr_l_r = _spearman_table(d1l, "rs", feats, "1H LONG Liq+BOS -> Stressed R")

    # SOL-specific OI check
    sol_s = d1s[d1s["sym"] == "SOL"]
    corr_sol = {}
    if len(sol_s) >= 20:
        print(f"\n=== SOLUSDT SPECIFIC 1H SHORT Liq+BOS OI CHECK (N={len(sol_s)}) ===")
        for f in ("oi4_spk", "oi4_cf", "oi1d_cf", "oi_d4", "z_spk", "rsi_cf"):
            sub = sol_s[[f, "fwd24"]].dropna()
            if len(sub) >= 15:
                rho, p = stats.spearmanr(sub[f], sub["fwd24"])
                corr_sol[f] = round(float(rho), 3)
                print(f"  SOL {f:<10} vs fwd24: rho={rho:+.3f} (p={p:.3f}, n={len(sub)})")

    # PART B: 2x2 OI Quadrant Matrix + OI1D Buckets on 1H SHORT & LONG
    print("\n=== PART B: 2x2 OI MATRIX (1H SHORT Liq+BOS, ALL 252 Crypto, Stressed 24bp+0.15R) ===")
    quad_s = {}
    for lbl, m in [
        ("Q1: OI_spk>0 -> OI_cf<=0 (Unwind)", (d1s["oi4_spk"] > 0) & (d1s["oi4_cf"] <= 0)),
        ("Q2: OI_spk>0 -> OI_cf>0  (Build)",  (d1s["oi4_spk"] > 0) & (d1s["oi4_cf"] > 0)),
        ("Q3: OI_spk<=0-> OI_cf<=0 (Delev)",  (d1s["oi4_spk"] <= 0) & (d1s["oi4_cf"] <= 0)),
        ("Q4: OI_spk<=0-> OI_cf>0  (Reload)", (d1s["oi4_spk"] <= 0) & (d1s["oi4_cf"] > 0)),
    ]:
        quad_s[lbl] = _fmt_row(lbl, d1s[m], ts_min, ts_max, PRIOR_TRIALS + 20)

    print("\n=== PART B2: OI1D_CF BUCKETS (1H SHORT Liq+BOS, ALL 252 Crypto, Stressed) ===")
    oi1d_buckets = {}
    for lbl, lo_v, hi_v in [
        ("OI1d < -3%", -999, -3),
        ("OI1d [-3%, 0%)", -3, 0),
        ("OI1d [0%, +3%)", 0, 3),
        ("OI1d [+3%, +8%)", 3, 8),
        ("OI1d >= +8%", 8, 999),
    ]:
        m = (d1s["oi1d_cf"] >= lo_v) & (d1s["oi1d_cf"] < hi_v)
        oi1d_buckets[lbl] = _fmt_row(lbl, d1s[m], ts_min, ts_max, PRIOR_TRIALS + 20)

    print("\n=== PART B3: 2x2 OI MATRIX (1H LONG Liq+BOS, ALL 252 Crypto, Stressed) ===")
    quad_l = {}
    for lbl, m in [
        ("L_Q1: OI_spk>0 -> OI_cf<=0", (d1l["oi4_spk"] > 0) & (d1l["oi4_cf"] <= 0)),
        ("L_Q2: OI_spk>0 -> OI_cf>0",  (d1l["oi4_spk"] > 0) & (d1l["oi4_cf"] > 0)),
        ("L_Q3: OI_spk<=0-> OI_cf<=0", (d1l["oi4_spk"] <= 0) & (d1l["oi4_cf"] <= 0)),
        ("L_Q4: OI_spk<=0-> OI_cf>0",  (d1l["oi4_spk"] <= 0) & (d1l["oi4_cf"] > 0)),
    ]:
        quad_l[lbl] = _fmt_row(lbl, d1l[m], ts_min, ts_max, PRIOR_TRIALS + 20)

    # PART C: Direct Apples-to-Apples 30M vs 1H Strategy Leaderboard!
    print("\n=== PART C: APPLES-TO-APPLES 30M vs 1H LIQ+BOS STRATEGIES (Stressed 24bp+0.15R+funding) ===")
    def _sp_mask(df: pd.DataFrame) -> pd.Series:
        return (
            (df["oi4_spk"] > 0) & (df["wick_spk"] >= 0.35)
            & (df["btc_dist"] <= -5.0) & (df["rsi_cf"] < 48.0) & (df["oi4_cf"] <= -0.5)
        )

    rows_c = [
        _fmt_row("30M_ALL_RAW_S", d3s, ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("1H_ALL_RAW_S", d1s, ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("30M_SP_EXACT_S_3R", d3s[_sp_mask(d3s)], ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("1H_SP_EXACT_S_3R", d1s[_sp_mask(d1s)], ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("1H_SP_EXACT_S_CH8R", d1sc[_sp_mask(d1sc)], ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("30M_SP_EXACT+OI1D>=0", d3s[_sp_mask(d3s) & (d3s["oi1d_cf"] >= 0)], ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("1H_SP_EXACT+OI1D>=0", d1s[_sp_mask(d1s) & (d1s["oi1d_cf"] >= 0)], ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("1H_SP_OI1D>=0_NO_OICF", d1s[(d1s["oi4_spk"] > 0) & (d1s["wick_spk"] >= 0.35) & (d1s["btc_dist"] <= -5.0) & (d1s["rsi_cf"] < 48.0) & (d1s["oi1d_cf"] >= 0)], ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("1H_OI1D>=3_ALL_S_3R", d1s[(d1s["oi1d_cf"] >= 3.0) & (d1s["sl_pct"] >= 1.5)], ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("1H_OI1D>=5_ABV_SMA_S", d1s[(d1s["oi1d_cf"] >= 5.0) & (d1s["a_dist"] >= 0.0) & (d1s["sl_pct"] >= 1.5)], ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("1H_OI1D>=8_ABV_SMA_S", d1s[(d1s["oi1d_cf"] >= 8.0) & (d1s["a_dist"] >= 0.0) & (d1s["sl_pct"] >= 1.5)], ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("1H_OI1D>=8_ABV_E233_S", d1s[(d1s["oi1d_cf"] >= 8.0) & (d1s["e233_dist"] >= 0.0) & (d1s["sl_pct"] >= 1.5)], ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("1H_OISPK>0_OICF<=0_SL15", d1s[(d1s["oi4_spk"] > 0) & (d1s["oi4_cf"] <= 0.0) & (d1s["sl_pct"] >= 1.5)], ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("1H_OICF<-1_ABV_E233_S", d1s[(d1s["oi4_cf"] <= -1.0) & (d1s["e233_dist"] >= 0.0) & (d1s["sl_pct"] >= 1.5)], ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("1H_OI1D>=3_OICF<0_S", d1s[(d1s["oi1d_cf"] >= 3.0) & (d1s["oi4_cf"] < 0.0) & (d1s["sl_pct"] >= 1.5)], ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("1H_OI1D>=3_FDR<0_S", d1s[(d1s["oi1d_cf"] >= 3.0) & (d1s["fdr_cf"] < 0.0) & (d1s["sl_pct"] >= 1.5)], ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("1H_LONG_SP_EXACT", d1l[(d1l["oi4_spk"] > 0) & (d1l["btc_dist"] > 0.5) & (d1l["a_dist"] > 0.5) & (d1l["rsi_cf"] > 52.0) & (d1l["oi4_cf"] <= 0.0)], ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("1H_LONG_OI4_DROP_S2", d1l[(d1l["oi4_cf"] <= -1.0) & (d1l["a_dist"] > 0.0) & (d1l["sl_pct"] >= 1.5)], ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("1H_SP_EXACT_SL15_S_3R", d1s[_sp_mask(d1s) & (d1s["sl_pct"] >= 1.5)], ts_min, ts_max, PRIOR_TRIALS + 20),
        _fmt_row("1H_Z22_OI1D>=5_ABV_E233", d1s[(d1s["z_spk"] >= 2.2) & (d1s["oi1d_cf"] >= 5.0) & (d1s["e233_dist"] >= 0.0) & (d1s["sl_pct"] >= 1.5)], ts_min, ts_max, PRIOR_TRIALS + 20),
    ]

    OUT_JSON.write_text(json.dumps({
        "elapsed_s": round(time.time() - t0, 1),
        "poison_diff": p_diff,
        "corr_1h_s_rs": corr_s_r,
        "corr_1h_s_fwd24": corr_s_f,
        "corr_1h_l_rs": corr_l_r,
        "corr_sol_fwd24": corr_sol,
        "quad_s": quad_s,
        "oi1d_buckets_s": oi1d_buckets,
        "quad_l": quad_l,
        "leaderboard": rows_c,
    }, indent=2), encoding="utf-8")
    print(f"\nSAVED -> {OUT_JSON} ({time.time()-t0:.1f}s)")


if __name__ == "__main__":
    main()

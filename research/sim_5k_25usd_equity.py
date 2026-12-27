"""Exact $5,000 Account / $25 Fixed Risk (0.50%) Equity Curve & 10,000x MC Simulation.

Compares (all 542d, 2025-07-01..2026-12-25, chronological, exact 10bp RT fees + 8h perpetual funding):
  1. LIVE :3058  SP_SMA2200_30M_BOS_OI   (OV25, C8)   — exact live strategy & universe
  2. LIVE :3058  SP_SMA2200_30M_BOS_OI   (ALL33, C8)  — unselected 33-coin check
  3. 4H SHADOW   S275>=0% TTL6 rng5 V1   (ALL33, C8)  — standalone 4H breakout (shadow only, DSR 22.7%)
  4. 4H SHADOW   S275>=0% TTL6 rng5 V1   (ALL33, C12) — wider slot cap check
  5. COMBINED    SP_SMA2200(OV25) + 4H S275(ALL33)    — $25/trade each, showing diversification
Also checks:
  - Fixed $25/trade vs Compounded 0.50% equity/trade
  - 20bp + 0.15R adverse slippage stress ($5K / $25 fixed)
  - 10,000x 7d-block bootstrap Monte Carlo: P(pass +10%), P(hit -10% DD), P(hit -5% daily DD),
    DD p50/p95/p99, Final Equity p10/p50/p90
  - Monthly $ P&L table for LIVE SP_SMA2200(OV25), 4H S275(C8), and COMBINED
Saves chart to artifact dir: eq_5k_25usd.png
"""
from __future__ import annotations

import math
import sys
import warnings
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA14, EXTRA_OI_DIR, OV19, sim_30m_chand8
from research.opt_4h_breakout_multidim_all33 import ALL33, resample_4h, resample_pre
from research.rea_redteam_and_spotperp_audit import run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, fetch_pre_30m, sma_dist_pct
from research.test_4h_any_active_liq_watch import run_multiwatch_variant

EXTRA6 = ("ARB", "ETC", "INJ", "OP", "SEI", "SUI")
OV25 = set(OV19) | set(EXTRA6)
START_EQ = 5000.0
RISK_USD = 25.0
RISK_PCT = 0.005  # 0.50%
OUT_PNG = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d\eq_5k_25usd.png")


def build_sp_sma2200_raw(raw30: dict[str, pd.DataFrame], pre30: dict[str, np.ndarray]) -> pd.DataFrame:
    btc = raw30["BTC"]
    bts = btc["ts"].to_numpy(np.int64); bcl = btc["close"].to_numpy(float)
    b_idx = {int(bts[i]): i for i in range(len(bts))}
    b_s2200 = sma_dist_pct(pre30["BTC"], bcl, 2200)
    rows = []
    for sym in ALL33:
        df = raw30[sym]
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        upw = (hi - np.maximum(op, cl)) / np.maximum(1e-12, hi - lo)
        fd4h = pd.Series(df["fut_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(df["spot_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy()
        prem_c = df["prem_close_bp"].to_numpy(float)
        sqv = df["spot_qvol"].to_numpy(float); sd_ = df["spot_delta_usd"].to_numpy(float)
        fu_imb1 = np.where(qv > 0, df["fut_delta_usd"].to_numpy(float) / qv, np.nan)
        sp_imb1 = np.where(sqv > 0, sd_ / sqv, np.nan)
        oi_c4 = pd.Series(df["oi_usd"].to_numpy(float)).pct_change(4).to_numpy() * 100.0
        dc = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))
        a_s2200 = sma_dist_pct(pre30[sym], cl, 2200)
        sks = skl = -1
        for i in range(300, len(ts) - 5):
            for side in ("short", "long"):
                if side == "short":
                    if not (i >= sks and np.isfinite(sz[i]) and sz[i] > 1.75 and fd4h[i] > 0 and sd4h[i] < 0 and prem_c[i] < 0 and upw[i] >= 0.35):
                        continue
                    conf = -1; ext = hi[i]
                    for j in range(i + 1, min(len(ts) - 4, i + 13)):
                        ext = max(ext, hi[j])
                        if cl[j] < lo[i]: conf = j; break
                    sks = (conf if conf >= 0 else i) + 2
                    if conf < 0 or not (np.isfinite(oi_c4[conf]) and oi_c4[conf] <= -0.5):
                        continue
                else:
                    if not (i >= skl and np.isfinite(lz[i]) and lz[i] > 1.75 and rsi[i] > 52.0 and np.isfinite(sp_imb1[i]) and np.isfinite(fu_imb1[i]) and sp_imb1[i] > fu_imb1[i] and np.isfinite(oi_c4[i]) and oi_c4[i] > 0.0):
                        continue
                    conf = -1; ext = lo[i]
                    for j in range(i + 1, min(len(ts) - 4, i + 13)):
                        ext = min(ext, lo[j])
                        if cl[j] > hi[i]: conf = j; break
                    skl = (conf if conf >= 0 else i) + 2
                    if conf < 0 or not (np.isfinite(oi_c4[conf]) and oi_c4[conf] >= 0.0):
                        continue
                if atr[conf] <= 0: continue
                tc = int(ts[conf]); bi = b_idx.get(tc)
                if bi is None: continue
                if side == "short" and not (b_s2200[bi] <= -5.0 and a_s2200[conf] < 0.0): continue
                if side == "long" and not (b_s2200[bi] > 0.5 and a_s2200[conf] > 0.5): continue
                ep = float(op[conf + 1]); at = float(atr[conf])
                d_sl = max(3.0 * at, ((ext + 0.25 * at) - ep) if side == "short" else (ep - (ext - 0.25 * at)))
                slp = ep + d_sl if side == "short" else ep - d_sl
                r10, xt = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, side, slp, at, rt_bp=10.0)
                r20, _ = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, side, slp, at, rt_bp=20.0, slip_r=0.15)
                if np.isfinite(r10):
                    rows.append({"sym": sym, "side": side, "ts_entry": tc + 1800, "xt": int(xt), "r10": float(r10), "r20": float(r20)})
    return pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)


def daily_equity_stats(r_series: np.ndarray, xt_series: np.ndarray, all_days: np.ndarray, r20_series: np.ndarray) -> dict[str, Any]:
    order = np.argsort(xt_series)
    r = r_series[order]; xt = xt_series[order]; r20 = r20_series[order]
    # Fixed $25/trade
    eq_fix = START_EQ + np.cumsum(r * RISK_USD)
    pk_fix = np.maximum.accumulate(np.insert(eq_fix, 0, START_EQ))[1:]
    dd_usd = eq_fix - pk_fix
    max_dd_usd = float(dd_usd.min())
    max_dd_pct = float((dd_usd / pk_fix * 100.0).min())
    # Compounded 0.50%/trade
    eq_cmp = START_EQ * np.cumprod(1.0 + r * RISK_PCT)
    # 20bp+0.15R stress fixed $25
    eq_20 = START_EQ + np.cumsum(r20 * RISK_USD)
    pk_20 = np.maximum.accumulate(np.insert(eq_20, 0, START_EQ))[1:]
    mdd_20 = float((eq_20 - pk_20).min())
    # Daily R series (all calendar days including zeros)
    xd = xt // 86400
    dser = pd.Series(r).groupby(xd).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    d_eq = START_EQ + np.cumsum(dser * RISK_USD)
    worst_day = float(dser.min() * RISK_USD)
    best_day = float(dser.max() * RISK_USD)
    sd = float(np.std(dser, ddof=1))
    sh = float(np.mean(dser) / sd * math.sqrt(365.0)) if sd > 0 else 0.0
    # Losing streak
    max_ls = cur_ls = 0
    for v in r:
        if v <= 0:
            cur_ls += 1
            if cur_ls > max_ls: max_ls = cur_ls
        else:
            cur_ls = 0
    pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())))
    return {
        "n": len(r), "wr": 100.0 * (r > 0).mean(), "pf": pf, "tot_r": float(r.sum()),
        "net_fix": float(r.sum() * RISK_USD), "end_fix": float(eq_fix[-1]),
        "ret_fix_pct": float(r.sum() * RISK_USD / START_EQ * 100.0),
        "end_cmp": float(eq_cmp[-1]), "ret_cmp_pct": float((eq_cmp[-1] / START_EQ - 1.0) * 100.0),
        "max_dd_usd": max_dd_usd, "max_dd_pct": max_dd_pct,
        "net_20": float(r20.sum() * RISK_USD), "end_20": float(eq_20[-1]), "mdd_20": mdd_20,
        "worst_day": worst_day, "best_day": best_day, "max_ls": max_ls, "sh": sh,
        "dser": dser, "d_eq": d_eq,
        "xt_dt": pd.to_datetime(xt, unit="s", utc=True), "r": r,
    }


def mc_prop_sim(dser: np.ndarray, n_sim: int = 10000, block: int = 7, seed: int = 42) -> dict[str, float]:
    """10,000x 7-day block bootstrap on $5K account, $25 fixed risk/trade."""
    rng = np.random.default_rng(seed)
    n_days = len(dser)
    nb = (n_days + block - 1) // block
    finals = np.empty(n_sim)
    mdds = np.empty(n_sim)
    hit_daily5 = 0
    hit_dd10 = 0
    hit_tp10 = 0
    pass_before_fail = 0
    for s in range(n_sim):
        starts = rng.integers(0, max(1, n_days - block + 1), size=nb)
        path = np.concatenate([dser[st:st + block] for st in starts])[:n_days] * RISK_USD
        if path.min() <= -250.0:  # -5% of $5,000 daily loss
            hit_daily5 += 1
        eq = START_EQ + np.cumsum(path)
        pk = np.maximum.accumulate(np.insert(eq, 0, START_EQ))[1:]
        dd = eq - pk
        mdd = float(dd.min())
        mdds[s] = mdd
        finals[s] = float(eq[-1])
        if mdd <= -500.0: hit_dd10 += 1
        if eq.max() >= 5500.0: hit_tp10 += 1
        # First-passage: +$500 before -$500 (or -$250 daily)
        i_tp = np.where(eq >= 5500.0)[0]
        i_fl = np.where((eq <= 4500.0) | (path <= -250.0))[0]
        t_tp = int(i_tp[0]) if len(i_tp) else 999999
        t_fl = int(i_fl[0]) if len(i_fl) else 999999
        if t_tp < t_fl:
            pass_before_fail += 1
    return {
        "fin_p10": float(np.percentile(finals, 10)),
        "fin_p50": float(np.percentile(finals, 50)),
        "fin_p90": float(np.percentile(finals, 90)),
        "dd_p50": float(np.percentile(mdds, 50)),
        "dd_p95": float(np.percentile(mdds, 5)),
        "dd_p99": float(np.percentile(mdds, 1)),
        "p_pos": float((finals > START_EQ).mean() * 100.0),
        "p_tp10": hit_tp10 / n_sim * 100.0,
        "p_dd10": hit_dd10 / n_sim * 100.0,
        "p_d5": hit_daily5 / n_sim * 100.0,
        "p_pass": pass_before_fail / n_sim * 100.0,
    }


def main() -> None:
    print("Loading ALL33 30m & 4H data...", flush=True)
    raw30, pre30, data4, ma4, z4, atr4 = {}, {}, {}, {}, {}, {}
    for sym in ALL33:
        df30 = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for c in ("fund_bp", "fut_delta_usd"):
            if c not in df30.columns: df30[c] = 0.0
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df30["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df30["ts"].to_numpy(np.int64)]
        raw30[sym] = df30
        pr = build_pre_ov19(sym)[1] if sym in OV19 else fetch_pre_30m(sym, max_bars=10500)[1]
        pre30[sym] = pr
        d = resample_4h(df30)
        p4 = resample_pre(pr)
        data4[sym] = d
        cl = d["close"].to_numpy(float); hi = d["high"].to_numpy(float); lo = d["low"].to_numpy(float)
        ma4[sym] = {"S275": sma_dist_pct(p4, cl, 275)}
        z4[sym] = (fast_posmed_z(d["short_liq_usd"].to_numpy(float), 36), fast_posmed_z(d["long_liq_usd"].to_numpy(float), 36))
        atr4[sym] = compute_atr14(hi, lo, cl)

    t0_d = int(raw30["BTC"]["ts"].min() // 86400)
    t1_d = int(raw30["BTC"]["ts"].max() // 86400)
    all_days = np.arange(t0_d, t1_d + 1)
    day_dates = pd.to_datetime(all_days * 86400, unit="s", utc=True)

    print("Building LIVE SP_SMA2200 & 4H S275 shadow portfolios...", flush=True)
    sp_raw = build_sp_sma2200_raw(raw30, pre30)
    sp_ov25 = run_c6_portfolio(sp_raw[sp_raw.sym.isin(OV25)], "r10", "xt", max_open=8)
    sp_all33 = run_c6_portfolio(sp_raw, "r10", "xt", max_open=8)

    s275_raw, _ = run_multiwatch_variant(
        data4, ma4, z4, atr4, all_days,
        ma_name="S275", dist_thr=0.0, z_thr=1.25, ttl=6, max_rng=5.0,
        sl_mult=3.5, exit_mode="FIXED_2R", consume_weak_break=True, enforce_vol=True,
    )
    s275_c8 = run_c6_portfolio(s275_raw, "r10", "xt", max_open=8)
    s275_c12 = run_c6_portfolio(s275_raw, "r10", "xt", max_open=12)

    comb_df = pd.concat([
        sp_ov25[["sym", "side", "ts_entry", "xt", "r10", "r20"]].assign(eng="SP"),
        s275_c8[["sym", "side", "ts_entry", "xt", "r10", "r20"]].assign(eng="4H"),
    ], ignore_index=True).sort_values("xt").reset_index(drop=True)

    bundles = [
        ("LIVE SP_SMA2200 (OV25 C8)", sp_ov25),
        ("LIVE SP_SMA2200 (ALL33 C8)", sp_all33),
        ("4H S275 SHADOW (ALL33 C8)", s275_c8),
        ("4H S275 SHADOW (ALL33 C12)", s275_c12),
        ("COMBINED SP(OV25)+4H(C8)", comb_df),
    ]

    print(f"\n=== $5,000 ACCOUNT · $25 FIXED RISK (0.50%) · 542 DAYS (2025-07-01..2026-12-25) ===")
    print(f"  {'Strategy':28s} | {'n':>4} {'WR':>5} {'PF':>4} {'TotR':>6} {'Net$':>7} {'End$':>8} {'Ret%':>7} {'CmpEnd$':>8} {'MaxDD$':>7} {'DD%':>6} {'Sh':>4} {'WDay$':>6} {'LS':>2} | {'20bpEnd$':>8} {'20bpDD$':>7}")
    print("  " + "-" * 147)
    stats_map = {}
    for nm, df_ in bundles:
        st = daily_equity_stats(df_["r10"].to_numpy(float), df_["xt"].to_numpy(np.int64), all_days, df_["r20"].to_numpy(float))
        stats_map[nm] = st
        print(f"  {nm:28s} | {st['n']:4d} {st['wr']:4.1f}% {st['pf']:4.2f} {st['tot_r']:+6.1f} {st['net_fix']:+7.0f} ${st['end_fix']:7,.0f} {st['ret_fix_pct']:+6.1f}% ${st['end_cmp']:7,.0f} ${st['max_dd_usd']:6,.0f} {st['max_dd_pct']:+5.1f}% {st['sh']:4.2f} ${st['worst_day']:5,.0f} {st['max_ls']:2d} | ${st['end_20']:7,.0f} ${st['mdd_20']:6,.0f}")

    # Daily-R correlation
    c_sp_4h = float(np.corrcoef(stats_map["LIVE SP_SMA2200 (OV25 C8)"]["dser"], stats_map["4H S275 SHADOW (ALL33 C8)"]["dser"])[0, 1])
    print(f"\n  Daily-R correlation LIVE SP_SMA2200(OV25) vs 4H S275(C8): {c_sp_4h:+.3f}")

    # 10,000x MC Prop Firm Check (+10% = +$500 target, -10% = -$500 max DD, -5% = -$250 daily DD)
    print("\n=== 10,000x 7D-BLOCK BOOTSTRAP MONTE CARLO ($5,000 / $25 FIXED RISK, 542d) ===")
    print(f"  {'Strategy':28s} | {'p10$':>8} {'p50$':>8} {'p90$':>8} | {'DDp50':>6} {'DDp95':>6} {'DDp99':>6} | {'P>5K':>5} {'P+10%':>6} {'P-10%':>6} {'P-5%d':>6} {'Pass10':>6}")
    print("  " + "-" * 124)
    for nm, _ in bundles:
        if nm in ("LIVE SP_SMA2200 (ALL33 C8)", "4H S275 SHADOW (ALL33 C12)"):
            continue
        mc = mc_prop_sim(stats_map[nm]["dser"])
        print(f"  {nm:28s} | ${mc['fin_p10']:7,.0f} ${mc['fin_p50']:7,.0f} ${mc['fin_p90']:7,.0f} | ${mc['dd_p50']:5,.0f} ${mc['dd_p95']:5,.0f} ${mc['dd_p99']:5,.0f} | {mc['p_pos']:4.1f}% {mc['p_tp10']:5.1f}% {mc['p_dd10']:5.1f}% {mc['p_d5']:5.1f}% {mc['p_pass']:5.1f}%")

    # Monthly $ P&L table
    print("\n=== MONTHLY $ P&L ($25 FIXED RISK, 10bp + 8h FUNDING) ===")
    m_sp = pd.Series(stats_map["LIVE SP_SMA2200 (OV25 C8)"]["r"] * RISK_USD).groupby(stats_map["LIVE SP_SMA2200 (OV25 C8)"]["xt_dt"].to_period("M").astype(str)).sum()
    m_4h = pd.Series(stats_map["4H S275 SHADOW (ALL33 C8)"]["r"] * RISK_USD).groupby(stats_map["4H S275 SHADOW (ALL33 C8)"]["xt_dt"].to_period("M").astype(str)).sum()
    m_cb = m_sp.add(m_4h, fill_value=0.0)
    print(f"  {'Month':8s} | {'SP_OV25':>9} | {'4H_S275':>9} | {'COMBINED':>9}")
    print("  " + "-" * 44)
    for k in sorted(m_cb.index):
        print(f"  {k:8s} | {m_sp.get(k,0.0):+9.0f} | {m_4h.get(k,0.0):+9.0f} | {m_cb.get(k,0.0):+9.0f}")
    print(f"  {'M+':8s} | {(m_sp>0).sum()}/{len(m_sp):<6d} | {(m_4h>0).sum()}/{len(m_4h):<6d} | {(m_cb>0).sum()}/{len(m_cb):<6d}")

    # Plot clean dark institutional PNG
    plt.style.use("dark_background")
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(12, 7.5), sharex=True, gridspec_kw={"height_ratios": [2.2, 1.0]})
    fig.patch.set_facecolor("#0f1115")
    for ax in (ax1, ax2):
        ax.set_facecolor("#14171d")
        ax.grid(color="#2a2f3a", alpha=0.45, linewidth=0.6)
    colors = {
        "LIVE SP_SMA2200 (OV25 C8)": "#22c55e",
        "4H S275 SHADOW (ALL33 C8)": "#38bdf8",
        "COMBINED SP(OV25)+4H(C8)": "#f59e0b",
    }
    for nm, col in colors.items():
        eq = stats_map[nm]["d_eq"]
        pk = np.maximum.accumulate(np.insert(eq, 0, START_EQ))[1:]
        dd = eq - pk
        ax1.plot(day_dates, eq, label=f"{nm}: ${eq[-1]:,.0f} ({stats_map[nm]['ret_fix_pct']:+.1f}%, Sh {stats_map[nm]['sh']:.2f})", color=col, linewidth=2.0)
        ax2.plot(day_dates, dd, color=col, linewidth=1.3, alpha=0.9)
    ax1.axhline(START_EQ, color="#6b7280", linestyle="--", linewidth=0.9)
    ax1.axhline(5500, color="#10b981", linestyle=":", linewidth=0.9, label="Prop +10% ($5,500)")
    ax2.axhline(-500, color="#ef4444", linestyle=":", linewidth=0.9, label="-$500 (-10% Max DD)")
    ax1.set_title("$5,000 Account · $25 Fixed Risk (0.50%/trade) · 542d (10bp + 8h Funding)", fontsize=13, fontweight="bold")
    ax1.set_ylabel("Equity ($)")
    ax2.set_ylabel("Drawdown ($)")
    ax1.legend(loc="upper left", frameon=True, facecolor="#14171d", edgecolor="#2a2f3a", fontsize=9)
    ax2.legend(loc="lower left", frameon=True, facecolor="#14171d", edgecolor="#2a2f3a", fontsize=8)
    fig.tight_layout()
    fig.savefig(OUT_PNG, dpi=150, facecolor=fig.get_facecolor())
    print(f"\nSaved chart: {OUT_PNG}")


if __name__ == "__main__":
    main()

"""20,000-path Monte Carlo + Threshold Plateau + Live Parity Check for SMA(2200) (45.8d) on OV25 C8.

Produces exact backtest_headline metrics + verifies SMA(2200) beats EMA(1597) across IS/VA/OO,
20bp+0.15R stress, LOAO, best-day removal, and 20k MC paths before updating live :3058.
"""
from __future__ import annotations

import json
import sys
import urllib.request
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.ab_ema1597_vs_ema233 import TS_DEC05, TS_OOS, TS_VAL, PURGE
from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA14, EXTRA_OI_DIR, OV19, sim_30m_chand8
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, ema_dist_pct, fetch_pre_30m, paired_boot, sma_dist_pct

EXTRA6 = ("ARB", "ETC", "INJ", "OP", "SEI", "SUI")
OV25 = list(OV19) + list(EXTRA6)
SPAN = 2200
M_TRIALS = 400


def run_mc(r: np.ndarray, r20: np.ndarray, xd: np.ndarray, all_days: np.ndarray, n_paths: int = 20000, blk: int = 7, seed: int = 42) -> dict[str, Any]:
    rng = np.random.default_rng(seed)
    nt = len(r)
    dds = np.empty(n_paths); streaks = np.empty(n_paths, dtype=np.int32)
    for p in range(n_paths):
        s = r[rng.integers(0, nt, size=nt)]
        c = np.cumsum(s); pk = np.maximum.accumulate(np.insert(c, 0, 0.0))[1:]
        dds[p] = (c - pk).min()
        # max losing streak
        cur = mx = 0
        for v in s:
            if v <= 0:
                cur += 1
                if cur > mx: mx = cur
            else:
                cur = 0
        streaks[p] = mx
    dser = pd.Series(r).groupby(xd).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    dser20 = pd.Series(r20).groupby(xd).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    nd = len(dser); nb = (nd + blk - 1) // blk
    btot = np.empty(n_paths); bstr = np.empty(n_paths)
    for p in range(n_paths):
        st = rng.integers(0, nd - blk + 1, size=nb)
        ix = np.concatenate([np.arange(k, k + blk) for k in st])[:nd]
        btot[p] = dser[ix].sum(); bstr[p] = dser20[ix].sum()
    return {
        "mc_paths": n_paths,
        "mc_p_gt0": round(float(100.0 * (btot > 0).mean()), 2),
        "mc_dd_p50": round(float(np.percentile(dds, 50)), 1),
        "mc_dd_p95": round(float(np.percentile(dds, 5)), 1),
        "mc_dd_p99": round(float(np.percentile(dds, 1)), 1),
        "mc_blk_p5": round(float(np.percentile(btot, 5)), 1),
        "mc_blk_p50": round(float(np.percentile(btot, 50)), 1),
        "mc_blk_p95": round(float(np.percentile(btot, 95)), 1),
        "mc_stress_p5": round(float(np.percentile(bstr, 5)), 1),
        "mc_streak_p95": int(np.percentile(streaks, 95)),
    }


def main() -> None:
    pre_cl: dict[str, np.ndarray] = {}
    for sym in OV25:
        _, pc = build_pre_ov19(sym) if sym in OV19 else fetch_pre_30m(sym, max_bars=4000)
        pre_cl[sym] = pc

    btc_df = pd.read_parquet(CG_DIR / "BTC_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    bts = btc_df["ts"].to_numpy(np.int64); bcl = btc_df["close"].to_numpy(float)
    b_idx = {int(bts[i]): i for i in range(len(bts))}
    b_s22 = sma_dist_pct(pre_cl["BTC"], bcl, SPAN)
    b_s20 = sma_dist_pct(pre_cl["BTC"], bcl, 2000)
    b_e15 = ema_dist_pct(pre_cl["BTC"], bcl, 1597)

    # Live BTC SMA2200 & SMA2000 vs EMA1597
    raw = json.loads(urllib.request.urlopen("https://fapi.binance.com/fapi/v1/klines?symbol=BTCUSDT&interval=30m&limit=100", timeout=10).read().decode())
    live_rows = [(int(r[0]) // 1000, float(r[4])) for r in raw if int(r[0]) // 1000 > int(bts[-1])]
    all_b = np.concatenate([pre_cl["BTC"], bcl, np.array([r[1] for r in live_rows], dtype=float)])
    px = all_b[-1]
    print(f"Live BTC {px:.1f} (+{len(live_rows)} bars): SMA2200={np.mean(all_b[-2200:]):.1f} ({(px/np.mean(all_b[-2200:])-1)*100:+.2f}%) | SMA2000={np.mean(all_b[-2000:]):.1f} ({(px/np.mean(all_b[-2000:])-1)*100:+.2f}%)")

    rows: list[dict[str, Any]] = []
    for sym in OV25:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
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
        ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1/14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1/14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))
        a_s22 = sma_dist_pct(pre_cl[sym], cl, SPAN)
        a_s20 = sma_dist_pct(pre_cl[sym], cl, 2000)
        a_e15 = ema_dist_pct(pre_cl[sym], cl, 1597)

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
                if atr[conf] <= 0:
                    continue
                tc = int(ts[conf]); bi = b_idx.get(tc)
                if bi is None:
                    continue
                ep = float(op[conf + 1]); at = float(atr[conf])
                d_sl = max(3.0 * at, ((ext + 0.25 * at) - ep) if side == "short" else (ep - (ext - 0.25 * at)))
                slp = ep + d_sl if side == "short" else ep - d_sl
                r10, xt = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, side, slp, at, rt_bp=10.0)
                r20, _ = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, side, slp, at, rt_bp=20.0, slip_r=0.15)
                rows.append({
                    "sym": sym, "side": side, "ts_entry": tc + 1800, "xt": xt, "r": r10, "r20": r20,
                    "bs22": float(b_s22[bi]), "as22": float(a_s22[conf]),
                    "bs20": float(b_s20[bi]), "as20": float(a_s20[conf]),
                    "be15": float(b_e15[bi]), "ae15": float(a_e15[conf]),
                })

    D = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    D["day"] = D["xt"] // 86400
    all_days = np.arange(int(D["day"].min()), int(D["day"].max()) + 1)
    S, L = D[D.side == "short"], D[D.side == "long"]

    sub22 = pd.concat([S[(S.bs22 <= -5.0) & (S.as22 < 0.0)], L[(L.bs22 > 0.5) & (L.as22 > 0.5)]])
    sub15 = pd.concat([S[(S.be15 <= -5.0) & (S.ae15 < 0.0)], L[(L.be15 > 0.5) & (L.ae15 > 0.5)]])
    x22 = run_c6_portfolio(sub22.dropna(subset=["r"]), "r", "xt", max_open=8).sort_values("xt").reset_index(drop=True)
    x15 = run_c6_portfolio(sub15.dropna(subset=["r"]), "r", "xt", max_open=8).sort_values("xt").reset_index(drop=True)

    r = x22["r"].to_numpy(float); r20 = x22["r20"].to_numpy(float)
    te = x22["ts_entry"].to_numpy(np.int64); xt = x22["xt"].to_numpy(np.int64); xd = xt // 86400
    cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
    pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())))
    dser = pd.Series(r).groupby(xd).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    d15 = pd.Series(x15["r"].to_numpy(float)).groupby(x15["xt"].to_numpy(np.int64) // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    sd = float(np.std(dser, ddof=1)); sh = float(np.mean(dser) / sd * np.sqrt(365.0))
    _, dsr = deflated_sharpe(dser[dser != 0], m_trials=M_TRIALS)
    p_m = pd.to_datetime(xt, unit="s", utc=True).to_period("M")
    m_pos = int((pd.Series(r).groupby(p_m).sum() > 0).sum()); m_tot = int(p_m.nunique())
    # Best-day removal
    by_day = pd.Series(r).groupby(xd).sum()
    ex_bd = float(r.sum() - by_day.max())
    # LOAO
    loao_vals = []
    for s in OV25:
        loao_vals.append(float(x22[x22.sym != s]["r"].sum()))
    mc = run_mc(r, r20, xd, all_days, n_paths=20000)
    pt, ps, pd_ = paired_boot(dser, d15, n_boot=10000, blk=7, seed=42)

    out = {
        "window": "2025-07-01..2026-12-25",
        "span": SPAN,
        "days_eq": round(SPAN / 48.0, 1),
        "n": len(r),
        "wr": round(100.0 * (r > 0).mean(), 1),
        "pf": round(pf, 2),
        "tot_r": round(float(r.sum()), 1),
        "tot_r_20bp": round(float(r20.sum()), 1),
        "mdd": round(abs(dd), 1),
        "sharpe": round(sh, 2),
        "dsr": round(100.0 * dsr, 1),
        "m_trials_dsr": M_TRIALS,
        "ex_bd": round(ex_bd, 1),
        "loao_min": round(min(loao_vals), 1),
        "is_r": round(float(r[te < TS_VAL].sum()), 1),
        "val_r": round(float(r[(te >= TS_VAL + PURGE) & (te < TS_OOS)].sum()), 1),
        "oos_r": round(float(r[(te >= TS_OOS + PURGE) & (te < TS_DEC05)].sum()), 1),
        "dc_r": round(float(r[te >= TS_DEC05].sum()), 1),
        "m_pos": f"{m_pos}/{m_tot}",
        "p_gt_e1597_tot": round(pt, 1),
        "p_gt_e1597_sh": round(ps, 1),
        "p_gt_e1597_dd": round(pd_, 1),
        **mc,
    }
    print("\n=== SMA 2200 (45.8d) OV25 C8 20K MC REPORT ===")
    print(json.dumps(out, indent=2))

    print("\n=== SMA 2200 THRESHOLD PLATEAU ===")
    for sb, lb in ((-3.0, 0.0), (-4.0, 0.5), (-5.0, 0.5), (-6.0, 1.0)):
        f = pd.concat([S[(S.bs22 <= sb) & (S.as22 < 0.0)], L[(L.bs22 > lb) & (L.as22 > 0.5)]])
        xf = run_c6_portfolio(f.dropna(subset=["r"]), "r", "xt", max_open=8)
        rf = xf["r"].to_numpy(float); cf = np.cumsum(rf); pf_ = float(rf[rf > 0].sum() / max(1e-9, abs(rf[rf < 0].sum())))
        ddf = float((cf - np.maximum.accumulate(np.insert(cf, 0, 0.0))[1:]).min())
        print(f"  ({sb:+.0f}/{lb:+.1f}): n={len(rf):3d} WR={100*(rf>0).mean():4.1f}% PF={pf_:4.2f} Tot={rf.sum():+6.1f}R DD={ddf:5.1f}R")

    print("\n=== SMA 2200 SIDE SPLIT (C8 PORTFOLIO) ===")
    for sd_ in ("short", "long"):
        rf = x22[x22.side == sd_]["r"].to_numpy(float)
        pf_ = float(rf[rf > 0].sum() / max(1e-9, abs(rf[rf < 0].sum())))
        print(f"  {sd_:5s}: n={len(rf):3d} WR={100*(rf>0).mean():4.1f}% PF={pf_:4.2f} Tot={rf.sum():+6.1f}R")


if __name__ == "__main__":
    main()

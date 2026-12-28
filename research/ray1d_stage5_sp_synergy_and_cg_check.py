"""Stage 5 Verification:
1. Verify live CoinGlass `Binance_{sym}USDT` m30 kline + aggregated_liq_kline works on all 37 Top-60 Delta pairs.
2. Quantify `SP_SMA2200` (`MT5_3 = BTC/ETH/XLM`, `SP_21 = Delta`, and `LONG vs SHORT`) + `F5_D60` combined synergy.
"""
from __future__ import annotations

import concurrent.futures
import json
import math
import pathlib
import sys
import warnings

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = pathlib.Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts.cg_legend_cdp_pull import fetch_coinglass_series
from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA14, EXTRA_OI_DIR, sim_30m_chand8
from research.opt_4h_breakout_multidim_all33 import ALL33
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.sweep_multi_ema_plateau_25a import BF5_DIR, build_pre_ov19, fetch_pre_30m, sma_dist_pct
import research.ray1d_stage3_portfolio as s3
import research.test_ray1d_upgrades as tr

IN_PARQUET = REPO / "research" / "out_stage1_trades.parquet"
SP_21 = {
    "AAVE", "ADA", "ARB", "BNB", "BTC", "DOGE", "DOT", "ETH", "FIL", "INJ",
    "LINK", "LTC", "NEAR", "OP", "SEI", "SOL", "SUI", "TRX", "UNI", "XLM", "XRP",
}
MT5_3 = {"BTC", "ETH", "XLM"}


def check_cg_missing():
    d60 = json.loads((REPO / "research" / "out_stage4_delta130.json").read_text())["top60"]
    st = json.loads((REPO / "coinglass_live_3058" / "data" / "runtime" / "backtest_summary.json").read_text())
    cur = {str(s).upper() for s in (st.get("all48_syms") or [])}
    missing = [s for s in d60 if s not in cur]

    def _one(sym: str):
        pair = f"Binance_{sym}USDT"
        kl = fetch_coinglass_series(f"{pair}#kline", "m30", pages=1, sleep_sec=0.02)
        lq = fetch_coinglass_series(f"{pair}#aggregated_liq_kline", "m30", pages=1, sleep_sec=0.02)
        return sym, len(kl or []), len(lq or [])

    ok_syms, bad_syms = [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        for sym, nk, nl in ex.map(_one, missing):
            if nk >= 20 and nl >= 20:
                ok_syms.append(sym)
            else:
                bad_syms.append((sym, nk, nl))
    print(f"CG CHECK missing={len(missing)}: OK={len(ok_syms)} BAD={bad_syms}")
    return ok_syms, bad_syms


def eval_sp_and_combo():
    raw30: dict[str, pd.DataFrame] = {}
    pre30: dict[str, np.ndarray] = {}
    def _load_one(sym: str):
        fp = (CG_DIR / f"{sym}_m30.parquet") if (CG_DIR / f"{sym}_m30.parquet").exists() else (EXTRA_OI_DIR / f"{sym}_m30.parquet")
        if not fp.exists():
            fp = REPO / "historical_data" / "cryptohft_agg_liq" / "30M" / f"{sym}.parquet"
        df = pd.read_parquet(fp)
        p_cl = build_pre_ov19(sym)[1] if (BF5_DIR / f"{sym}USDT.parquet").exists() else fetch_pre_30m(sym)[1]
        return sym, df, p_cl

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        for sym, df, p_cl in ex.map(_load_one, sorted(ALL33)):
            raw30[sym] = df
            pre30[sym] = p_cl

    btc = raw30["BTC"]
    bts = btc["ts"].to_numpy(np.int64); bcl = btc["close"].to_numpy(float)
    b_idx = {int(bts[i]): i for i in range(len(bts))}
    b_s2200 = sma_dist_pct(pre30["BTC"], bcl, 2200)

    sp_rows = []
    for sym in sorted(ALL33):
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
                ets = int(ts[conf + 1])
                sp_rows.append({
                    "sym": sym, "side": side, "ts": ets, "exit_ts": int(xt),
                    "oos": int(ets >= 1780272000), "r10": float(r10), "r20": float(r20),
                })

    spdf = pd.DataFrame(sp_rows).sort_values(["ts", "sym"]).reset_index(drop=True)
    split_ts = 1780272000

    def _cap_sim(sub: pd.DataFrame, col: str, cap: int, label: str):
        open_tr = []; acc = []
        for _, r in sub.iterrows():
            ets, xts, sm = int(r["ts"]), int(r["exit_ts"]), str(r["sym"])
            open_tr = [(ex, s) for (ex, s) in open_tr if ex > ets]
            if any(s == sm for (_, s) in open_tr) or len(open_tr) >= cap:
                continue
            open_tr.append((xts, sm))
            acc.append({"ts": ets, "exit_ts": xts, "sym": sm, "side": r["side"], "oos": int(r["oos"]), "r": float(r[col])})
        adf = pd.DataFrame(acc)
        v = adf["r"].values; iv = adf.loc[adf["oos"] == 0, "r"].values; ov = adf.loc[adf["oos"] == 1, "r"].values
        pf = float(v[v > 0].sum() / max(1e-9, -v[v < 0].sum()))
        opf = float(ov[ov > 0].sum() / max(1e-9, -ov[ov < 0].sum())) if len(ov) else 0.0
        eq = np.cumsum(v); mdd = float(np.min(np.insert(eq, 0, 0.0) - np.maximum.accumulate(np.insert(eq, 0, 0.0))))
        adf["day"] = pd.to_datetime(adf["exit_ts"], unit="s", utc=True).dt.strftime("%Y-%m-%d")
        f_days = pd.date_range(adf["day"].min(), adf["day"].max(), freq="D").strftime("%Y-%m-%d")
        d_ser = adf.groupby("day")["r"].sum().reindex(f_days, fill_value=0.0)
        dr = d_ser.values
        sh = float(dr.mean() / dr.std(ddof=1) * math.sqrt(365)) if len(dr) > 10 and dr.std(ddof=1) > 0 else 0.0
        dsr = tr._calc_dsr(dr, 58)
        print(f"  {label:<24} N={len(v):>3} WR={(v>0).mean()*100:>4.1f}% PF={pf:>4.2f} Avg={v.mean():>+6.3f} Tot={v.sum():>+6.1f}R (IS={iv.sum():>+5.1f} / OOS={ov.sum():>+5.1f}, OPF={opf:.2f}) MDD={mdd:>+5.1f}R SH={sh:>4.2f} DSR={dsr:>4.1f}%")
        return d_ser

    print("\n=== SP_SMA2200 STANDALONE & LONG/SHORT BREAKDOWN (10bp / 20bp+slip) ===")
    d_sp21 = _cap_sim(spdf[spdf["sym"].isin(SP_21)], "r10", 8, "SP_21 (C8 10bp)")
    _cap_sim(spdf[spdf["sym"].isin(SP_21)], "r20", 8, "SP_21 (C8 20bp+slip)")
    _cap_sim(spdf[spdf["sym"].isin(SP_21) & (spdf["side"] == "long")], "r10", 8, "SP_21 LONG ONLY")
    _cap_sim(spdf[spdf["sym"].isin(SP_21) & (spdf["side"] == "short")], "r10", 8, "SP_21 SHORT ONLY")
    d_mt5 = _cap_sim(spdf[spdf["sym"].isin(MT5_3)], "r10", 4, "MT5_3 (BTC/ETH/XLM)")
    _cap_sim(spdf[spdf["sym"].isin(MT5_3) & (spdf["side"] == "long")], "r10", 4, "MT5_3 LONG ONLY")
    _cap_sim(spdf[spdf["sym"].isin(MT5_3) & (spdf["side"] == "short")], "r10", 4, "MT5_3 SHORT ONLY")

    # Compare daily correlation vs F5_D60
    df1 = pd.read_parquet(IN_PARQUET)
    d60 = json.loads((REPO / "research" / "out_stage4_delta130.json").read_text())["top60"]
    f5_sub = df1[(df1["sym"].isin(d60)) & (df1["leg"].isin(["SHORT_15M_BOS", "SHORT_REC_BRK"])) & (df1["is_bear"] == 1) & (df1["btc_de4"] < 0) & (df1["eth_de4"] < 0) & (df1["cost_r"] <= 0.12)]
    # quick daily series for D60_F5_C4
    f5_ord = f5_sub.sort_values(["ts", "sym"]).copy()
    op_tr = []; f_acc = []
    for _, r in f5_ord.iterrows():
        ets, xts, sm = int(r["ts"]), int(r["exit_chan25"]), str(r["sym"])
        op_tr = [(ex, s) for (ex, s) in op_tr if ex > ets]
        if any(s == sm for (_, s) in op_tr) or len(op_tr) >= 4: continue
        op_tr.append((xts, sm))
        f_acc.append({"ts": ets, "exit_ts": xts, "oos": int(r["oos"]), "r": float(r["chan25"])})
    fdf = pd.DataFrame(f_acc)
    fdf["day"] = pd.to_datetime(fdf["exit_ts"], unit="s", utc=True).dt.strftime("%Y-%m-%d")
    f_all_days = sorted(set(d_sp21.index) | set(fdf["day"]))
    s_f5 = fdf.groupby("day")["r"].sum().reindex(f_all_days, fill_value=0.0)
    s_sp = d_sp21.reindex(f_all_days, fill_value=0.0)
    rho = float(np.corrcoef(s_f5.values, s_sp.values)[0, 1])
    comb = s_f5 + s_sp
    eq = np.cumsum(comb.values); mdd_c = float(np.min(np.insert(eq, 0, 0.0) - np.maximum.accumulate(np.insert(eq, 0, 0.0))))
    sh_c = float(comb.mean() / comb.std(ddof=1) * math.sqrt(365))
    dsr_c = tr._calc_dsr(comb.values, 58)
    print(f"\n=== COMBO SYNERGY: F5_D60(C4) + SP_21(C8) ===")
    print(f"  Daily Corr rho(F5_D60, SP_21) = {rho:+.4f}")
    print(f"  Combined Tot={comb.sum():+.1f}R MDD={mdd_c:+.1f}R SH={sh_c:.2f} DSR(M=58)={dsr_c:.1f}% LosDays={(comb[comb!=0]<0).mean()*100:.1f}%")


if __name__ == "__main__":
    eval_sp_and_combo()

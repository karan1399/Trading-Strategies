"""Round 2 Breakthrough Discovery: Long-Side Survival Test, Cross-Sectional Mom/Liq Pairs, TradFi vs Crypto 4H Trend, and Multi-Sleeve Portfolio Synergy.

Tests honestly without data mining:
  1. Flipped Cross-Sectional Squeeze/Momentum Pairs (hold=12h..72h, 10bp & 20bp) across 5.2Y & 542d.
  2. Why did Long Reversals/Continuations bleed? Test Hammer Close (next-open, no BOS chase), Wide 4H ATR stops,
     and BTC-uptrend/Squeeze-only pullbacks across 5.2Y & 542d.
  3. Separate TradFi (XAU, XAG, PAXG, CL, BZ, NVDA, GOOGL, INTC, MSTR, QQQ, TQQQ, SPCX) vs Crypto on 4H Trend Long/Short.
  4. Test Perp-Discount Absorption + Spot-Perp Divergence + C6 + MKT_ROLLOVER4H + 4H Donchian Short portfolio synergy.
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

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.rea_bidirectional_48a_5y import (
    CTX_DIR, LIQ_DIR, SD_DIR, TLD_DIR, TRADFI_SYMS, TWINS,
    TS_542_SPLIT, TS_105_SPLIT, TS_5Y_VAL, TS_5Y_OOS, PURGE_SEC,
    compute_atr14, compute_ema, dsr_prob, bar_log_vol_z, sim_trade,
)
from research.rea_fast_5y_and_round2 import fast_btc_ctx, fast_prep_5y

N_TRIALS = 55


def test_xs_flipped_and_long_baskets(dfs: dict[str, pd.DataFrame], *, label: str, split_ts: int, split_val_ts: int | None = None) -> None:
    print(f"\n=== 1. CROSS-SECTIONAL MOMENTUM & LIQ-SQUEEZE PAIRS ({label}) ===", flush=True)
    closes, funds, liqs, vols = {}, {}, {}, {}
    for sym, df in sorted(dfs.items()):
        if sym in TRADFI_SYMS:
            continue
        d = df.copy()
        d["hb"] = (d["ts"].to_numpy(np.int64) // 14400) * 14400
        g = d.groupby("hb").agg(
            cl=("close", "last"), qv=("qvol", "sum"),
            slq=("short_liq_usd", "sum"), llq=("long_liq_usd", "sum"),
            fbp=("fund_bp", "last") if "fund_bp" in d.columns else ("close", lambda x: np.nan),
        )
        closes[sym] = g["cl"]; vols[sym] = g["qv"]; funds[sym] = g["fbp"]
        liqs[sym] = (g["slq"] - g["llq"]) / (g["slq"] + g["llq"] + 1.0)
    P = pd.DataFrame(closes).sort_index()
    F = pd.DataFrame(funds).sort_index()
    L = pd.DataFrame(liqs).sort_index()
    R1 = P.pct_change().clip(-0.35, 0.35)
    vol24 = R1.rolling(24).std().clip(lower=1e-4)

    # Flipped Momentum signals (buy winners / sell losers across 12h, 24h, 48h, 72h, 96h)
    mom_6  = P.pct_change(6) / vol24     # 24h momentum
    mom_12 = P.pct_change(12) / vol24    # 48h momentum
    mom_42 = P.pct_change(42) / vol24    # 7d momentum
    # Liq-Imbalance Momentum (Long assets squeezing shorts, Short assets flushing longs)
    liq_mom = L.rolling(3).mean()
    # Residual Momentum (24h mom minus beta*BTC_24h mom) -> pure idiosyncratic winner/loser
    if "BTC" in R1.columns:
        btc_m6 = mom_6["BTC"]
        res_m6 = mom_6.sub(btc_m6, axis=0)
    else:
        res_m6 = mom_6
    # Combined Fund + Mom
    fz_xs = -F.sub(F.mean(axis=1), axis=0).div(F.std(axis=1).clip(lower=0.05), axis=0)

    def run_ls(sig_df: pd.DataFrame, nm: str, k_hold: int, mode: str = "LS") -> None:
        # mode: LS (market-neutral), LONG_ONLY (beta-unhedged top quintile vs cash), SHORT_ONLY
        weights = pd.DataFrame(0.0, index=sig_df.index, columns=sig_df.columns)
        inv_vol = (1.0 / vol24).clip(upper=200.0)
        ts_arr = sig_df.index.to_numpy(np.int64)
        cur_w = np.zeros(len(sig_df.columns))
        cols = sig_df.columns
        for idx in range(45, len(ts_arr) - 1):
            if idx % k_hold == 0:
                row = sig_df.iloc[idx].dropna()
                if len(row) >= 12:
                    rk = row.sort_values()
                    n_side = max(3, len(rk) // 5)
                    shorts = rk.index[:n_side]; longs = rk.index[-n_side:]
                    w_new = pd.Series(0.0, index=cols)
                    iv_l = inv_vol.loc[ts_arr[idx], longs].fillna(1.0); iv_l /= iv_l.sum()
                    iv_s = inv_vol.loc[ts_arr[idx], shorts].fillna(1.0); iv_s /= iv_s.sum()
                    if mode in ("LS", "LONG_ONLY"):
                        w_new[longs] = (0.5 if mode == "LS" else 1.0) * iv_l
                    if mode in ("LS", "SHORT_ONLY"):
                        w_new[shorts] = (-0.5 if mode == "LS" else -1.0) * iv_s
                    cur_w = w_new.to_numpy()
            weights.iloc[idx + 1] = cur_w
        gross = (weights * R1).sum(axis=1)
        turn = weights.diff().abs().sum(axis=1)
        net10 = gross - 0.0005 * turn
        net20 = gross - 0.0010 * turn
        dfr = pd.DataFrame({"ts": net10.index, "r10": net10.to_numpy(), "r20": net20.to_numpy(), "day": net10.index // 86400}).iloc[46:]
        dm = dfr.groupby("day")["r10"].sum(); dm20 = dfr.groupby("day")["r20"].sum()
        sh10 = dm.mean() / max(1e-9, dm.std(ddof=1)) * math.sqrt(365.0)
        sh20 = dm20.mean() / max(1e-9, dm20.std(ddof=1)) * math.sqrt(365.0)
        dsr = dsr_prob(dm.mean() / max(1e-9, dm.std(ddof=1)), len(dm), float(dm.skew()), float(dm.kurtosis() + 3.0), N_TRIALS)
        eq = (1.0 + dm).cumprod(); mdd = float((eq / eq.cummax() - 1.0).min() * 100.0)
        is_d = dfr[dfr["ts"] < (split_val_ts if split_val_ts else split_ts)].groupby("day")["r10"].sum()
        oo_d = dfr[dfr["ts"] >= split_ts + PURGE_SEC].groupby("day")["r10"].sum()
        va_s = ""
        if split_val_ts:
            vd = dfr[(dfr["ts"] >= split_val_ts + PURGE_SEC) & (dfr["ts"] < split_ts)].groupby("day")["r10"].sum()
            va_s = f" VAL={vd.mean()/max(1e-9,vd.std())*math.sqrt(365):+.2f}"
        print(f"  {nm:26s} [{mode:9s} {k_hold*4:2d}h] | Ann={dm.mean()*365*100:+6.1f}% MDD={mdd:5.1f}% Sh10={sh10:+.2f} Sh20={sh20:+.2f} DSR={dsr:.2f} | IS={is_d.mean()/max(1e-9,is_d.std())*math.sqrt(365):+.2f}{va_s} OOS={oo_d.mean()/max(1e-9,oo_d.std())*math.sqrt(365):+.2f} ({oo_d.sum()*100:+.1f}%)", flush=True)

    run_ls(mom_6, "XS_MOM_24H_FLIP", 6, "LS")
    run_ls(mom_6, "XS_MOM_24H_FLIP", 12, "LS")
    run_ls(mom_12, "XS_MOM_48H", 12, "LS")
    run_ls(mom_42, "XS_MOM_7D", 18, "LS")
    run_ls(liq_mom, "XS_LIQ_MOM_FLIP", 6, "LS")
    run_ls(liq_mom, "XS_LIQ_MOM_FLIP", 12, "LS")
    run_ls(res_m6 + 0.5 * fz_xs, "XS_RES_MOM_FUND", 12, "LS")
    run_ls(mom_6, "XS_MOM_24H_SHORTONLY", 12, "SHORT_ONLY")
    run_ls(mom_6, "XS_MOM_24H_LONGONLY", 12, "LONG_ONLY")


def test_long_wide_and_tradfi(dfs: dict[str, pd.DataFrame], *, label: str, split_ts: int, split_val_ts: int | None = None) -> None:
    print(f"\n=== 2. STRUCTURAL LONG REVERSAL / CONTINUATION & TRADFI 4H SPLIT ({label}) ===", flush=True)
    h4_bars = {}; sigs = []
    # Build 48-asset 4h mkt liq imb + BTC 4H EMA200 state
    parts = [df[["ts", "short_liq_usd", "long_liq_usd"]] for df in dfs.values()]
    mkt = pd.concat(parts, ignore_index=True)
    mkt["hb"] = (mkt["ts"].to_numpy(np.int64) // 14400) * 14400
    mh = mkt.groupby("hb")[["short_liq_usd", "long_liq_usd"]].sum().sort_index()
    s24 = mh["short_liq_usd"].rolling(6).sum(); l24 = mh["long_liq_usd"].rolling(6).sum()
    imb24 = ((s24 - l24) / (s24 + l24 + 1.0)).to_dict()
    bdf = dfs["BTC"].copy(); bdf["hb"] = (bdf["ts"].to_numpy(np.int64) // 14400) * 14400
    bg = bdf.groupby("hb", as_index=False)["close"].last().sort_values("hb")
    bg["e200"] = compute_ema(bg["close"].to_numpy(float), 200)
    btc_bull = dict(zip(bg["hb"].to_numpy(np.int64), bg["close"].to_numpy(float) > bg["e200"].to_numpy(float)))

    for sym, df in sorted(dfs.items()):
        d = df.copy(); d["hb"] = (d["ts"].to_numpy(np.int64) // 14400) * 14400
        g = d.groupby("hb", as_index=False).agg(
            op=("open", "first"), hi=("high", "max"), lo=("low", "min"), cl=("close", "last"),
            qv=("qvol", "sum"), slq=("short_liq_usd", "sum"), llq=("long_liq_usd", "sum"),
            fbp=("fund_bp", "last") if "fund_bp" in d.columns else ("close", lambda x: np.nan),
        ).sort_values("hb").reset_index(drop=True)
        if len(g) < 250: continue
        ts = g["hb"].to_numpy(np.int64); op = g["op"].to_numpy(float); hi = g["hi"].to_numpy(float)
        lo = g["lo"].to_numpy(float); cl = g["cl"].to_numpy(float); qv = g["qv"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        e20 = compute_ema(cl, 20); e50 = compute_ema(cl, 50); e200 = compute_ema(cl, 200)
        hi20 = pd.Series(hi).shift(1).rolling(20).max().to_numpy()
        lo20 = pd.Series(lo).shift(1).rolling(20).min().to_numpy()
        hi40 = pd.Series(hi).shift(1).rolling(40).max().to_numpy()
        lo40 = pd.Series(lo).shift(1).rolling(40).min().to_numpy()
        rng = np.maximum(1e-9, hi - lo); clv = (cl - lo) / rng
        llq = g["llq"].to_numpy(float)
        l_z4 = (np.log1p(llq) - pd.Series(np.log1p(llq)).shift(1).rolling(120, min_periods=40).mean().to_numpy()) / np.maximum(0.15, pd.Series(np.log1p(llq)).shift(1).rolling(120, min_periods=40).std().to_numpy())
        # Pullback in uptrend (cl > e200, touches below e20 and closes back above e20 or hammer!)
        is_bull_m = np.array([btc_bull.get(int(t), False) for t in ts], dtype=bool)
        s_imb = np.array([imb24.get(int(t), 0.0) for t in ts], dtype=float)
        is_tf = sym in TRADFI_SYMS
        h4_bars[sym] = {"ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "atr": atr}

        tests = [
            # Test 4H Hammer flush with NO trailing BE-choke (4.0 ATR wide stop, fixed hold or wide Chand)
            ("4H_HAMMER_FLUSH_WIDE_L", "long", (l_z4 >= 2.0) & (clv >= 0.55) & (cl < e50), 3.0),
            # Test 4H Pullback inside confirmed BTC+Asset uptrend (e20 > e50 & cl > e200 & low <= e20 & cl > e20)
            ("4H_UPTREND_EMA20_PB_L", "long", is_bull_m & (cl > e200) & (e20 > e50) & (lo <= e20) & (cl > e20), 2.5),
            # Test 4H Breakout Long ONLY on TradFi (Equities/Metals) vs Crypto
            ("4H_DON20_TF_L", "long", is_tf & (cl > hi20) & (e20 > e50), 2.5),
            ("4H_DON20_CRYPTO_L", "long", (~is_tf) & is_bull_m & (cl > hi20) & (cl > e200) & (e20 > e50), 3.0),
            # Test 4H Breakdown Short split Crypto vs TradFi & WITH NO BE choke (start Chand at 2.5R)
            ("4H_DON40_CRYPTO_S", "short", (~is_tf) & (cl < lo40) & (e20 < e50), 2.5),
            ("4H_DON40_TF_S", "short", is_tf & (cl < lo40) & (e20 < e50), 2.5),
        ]
        for nm, side, msk, sl_m in tests:
            for i in np.flatnonzero(msk):
                if i < 210 or i >= len(ts) - 3 or not (atr[i] > 0): continue
                ep = float(op[i + 1]); risk = sl_m * float(atr[i])
                sl0 = (ep - risk) if side == "long" else (ep + risk)
                sigs.append({"strat": nm, "sym": sym, "twin": TWINS.get(sym, sym), "side": side, "ts": int(ts[i + 1]), "idx": int(i + 1), "sl0": sl0})

    sdf = pd.DataFrame(sigs).sort_values("ts")
    for nm in sorted(sdf["strat"].unique()):
        sub = sdf[sdf["strat"] == nm]
        open_p = []; kept = []
        for _, r in sub.iterrows():
            open_p = [p for p in open_p if p[0] > r["ts"]]
            if any(p[1] == r["sym"] or p[2] == r["twin"] for p in open_p) or len(open_p) >= 6: continue
            b = h4_bars[r["sym"]]
            # NO tight 1.5R BE choke! Let winners run (pre_rungs=(), Chand starts 2.0R->+0.25R)
            r10, xts, _ = sim_trade(b["op"], b["hi"], b["lo"], b["cl"], b["atr"], b["ts"], int(r["idx"]), r["side"], float(r["sl0"]), tp_r=8.0, use_chand=True, pre_rungs=(), chand_mult=3.25, chand_floor_r=0.25, max_hold=180, rt_bp=10.0, slip_r=0.10)
            r20, _, _ = sim_trade(b["op"], b["hi"], b["lo"], b["cl"], b["atr"], b["ts"], int(r["idx"]), r["side"], float(r["sl0"]), tp_r=8.0, use_chand=True, pre_rungs=(), chand_mult=3.25, chand_floor_r=0.25, max_hold=180, rt_bp=20.0, slip_r=0.10)
            if not np.isfinite(r10): continue
            open_p.append((xts, r["sym"], r["twin"]))
            kept.append({**r.to_dict(), "r10": r10, "r20": r20, "xday": xts // 86400})
        if len(kept) < 8:
            print(f"  {nm:26s} | n={len(kept)}", flush=True); continue
        kdf = pd.DataFrame(kept)
        dm = kdf.groupby("xday")["r10"].sum()
        da = np.array([float(dm.get(d, 0.0)) for d in range(int(dm.index.min()), int(dm.index.max()) + 1)])
        sh = float(da.mean() / max(1e-9, da.std(ddof=1)) * math.sqrt(365.0))
        pf10 = kdf.loc[kdf["r10"] > 0, "r10"].sum() / max(1e-9, abs(kdf.loc[kdf["r10"] < 0, "r10"].sum()))
        pf20 = kdf.loc[kdf["r20"] > 0, "r20"].sum() / max(1e-9, abs(kdf.loc[kdf["r20"] < 0, "r20"].sum()))
        eq = np.cumsum(kdf["r10"].to_numpy()); mdd = float(np.max(np.maximum.accumulate(np.concatenate([[0.0], eq])) - np.concatenate([[0.0], eq])))
        exT = float(kdf["r10"].sum() - dm.max())
        is_r = kdf[kdf["ts"] < (split_val_ts if split_val_ts else split_ts)]["r10"].sum()
        va_s = f" VAL={kdf[(kdf['ts']>=split_val_ts+PURGE_SEC)&(kdf['ts']<split_ts)]['r10'].sum():+5.1f}" if split_val_ts else ""
        oo = kdf[kdf["ts"] >= split_ts + PURGE_SEC]
        print(f"  {nm:26s} | n={len(kdf):4d} WR={100*(kdf['r10']>0).mean():4.1f}% tot={kdf['r10'].sum():+6.1f}R PF={pf10:.2f} MDD={mdd:4.1f} Sh={sh:+5.2f} exT={exT:+5.1f} | 20bp={kdf['r20'].sum():+5.1f}({pf20:.2f}) | IS={is_r:+5.1f}{va_s} OOS={oo['r10'].sum():+5.1f}({len(oo)})", flush=True)


def main() -> None:
    raw_5y = {Path(p).stem: pd.read_parquet(p).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
              for p in sorted(glob.glob(str(TLD_DIR / "*.parquet")))}
    raw_5y = {k: v for k, v in raw_5y.items() if "qvol" in v.columns and "ts" in v.columns and len(v) >= 5000}
    test_xs_flipped_and_long_baskets(raw_5y, label="5.2Y 27 CRYPTO", split_ts=TS_5Y_OOS, split_val_ts=TS_5Y_VAL)
    test_long_wide_and_tradfi(raw_5y, label="5.2Y 33 ASSETS", split_ts=TS_5Y_OOS, split_val_ts=TS_5Y_VAL)

    raw_542 = {Path(p).name.replace("_m30.parquet", ""): pd.read_parquet(p).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
               for p in sorted(glob.glob(str(LIQ_DIR / "*_m30.parquet")))}
    test_xs_flipped_and_long_baskets(raw_542, label="542D 35 CRYPTO", split_ts=TS_542_SPLIT)
    test_long_wide_and_tradfi(raw_542, label="542D 48 ASSETS", split_ts=TS_542_SPLIT)


if __name__ == "__main__":
    main()

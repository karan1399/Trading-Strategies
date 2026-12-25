"""Round 3 Final Candidate Audit: Combined Portfolio Synergy, Decorrelation, Bucket Attribution, Vol-Targeting, & DSR/Bootstrap.

Evaluates ONLY the clean surviving hypotheses from Rounds 1 & 2 across:
  - Archive C (5.2Y x 33 assets: IS<2025, VAL=2025, OOS=2026)
  - Archive A (542d x 48 assets: IS<2026-06-27, OOS>=2026-06-27+12h)
  - Archive B (105d x 48 ctx + 30 spot_delta: IS<2026-11-16, OOS>=2026-11-16+12h)
  - 2000x Day-Clustered Bootstrap CI95, Ex-Best-Day (exTopD), Bull/Bear split, Crypto vs Metals/Oil/Equity split,
    and Cross-Sleeve Daily Return Correlation Matrix against LIVE Champion C!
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
    compute_atr14, compute_ema, dsr_prob, eval_strategy_bos, sim_trade,
)
from research.rea_fast_5y_and_round2 import fast_btc_ctx, fast_prep_5y

EQ_SYMS = {"NVDA", "GOOGL", "INTC", "MSTR", "QQQ", "TQQQ", "SPCX"}
MET_SYMS = {"XAU", "XAG", "PAXG", "XPD", "XPT", "COPPER"}
OIL_SYMS = {"CL", "BZ"}
MAJ_SYMS = {"BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "LTC", "BCH", "TRX"}


def bucket(sym: str) -> str:
    if sym in MET_SYMS: return "METALS"
    if sym in OIL_SYMS: return "OIL"
    if sym in EQ_SYMS: return "EQUITY"
    if sym in MAJ_SYMS: return "CRYPTO_MAJ"
    return "CRYPTO_ALT"


def run_h4_sleeve(
    dfs: dict[str, pd.DataFrame], *,
    name: str,
    side: str,
    don_n: int,
    use_pre_rungs: tuple[tuple[float, float], ...],
    sl_mult: float,
    require_btc_regime: bool,
    crypto_only: bool,
    split_ts: int,
    split_val_ts: int | None = None,
    cap: int = 6,
    vol_target: bool = False,
) -> dict[str, Any]:
    h4_bars = {}; sigs = []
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
    btc_bear = dict(zip(bg["hb"].to_numpy(np.int64), bg["close"].to_numpy(float) < bg["e200"].to_numpy(float)))

    for sym, df in sorted(dfs.items()):
        if crypto_only and sym in TRADFI_SYMS:
            continue
        d = df.copy(); d["hb"] = (d["ts"].to_numpy(np.int64) // 14400) * 14400
        g = d.groupby("hb", as_index=False).agg(
            op=("open", "first"), hi=("high", "max"), lo=("low", "min"), cl=("close", "last"),
            qv=("qvol", "sum"),
        ).sort_values("hb").reset_index(drop=True)
        if len(g) < 250: continue
        ts = g["hb"].to_numpy(np.int64); op = g["op"].to_numpy(float); hi = g["hi"].to_numpy(float)
        lo = g["lo"].to_numpy(float); cl = g["cl"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        e20 = compute_ema(cl, 20); e50 = compute_ema(cl, 50); e200 = compute_ema(cl, 200)
        hi_n = pd.Series(hi).shift(1).rolling(don_n).max().to_numpy()
        lo_n = pd.Series(lo).shift(1).rolling(don_n).min().to_numpy()
        atr_pct = atr / np.maximum(1e-9, cl) * 100.0
        med_atr_pct = pd.Series(atr_pct).shift(1).rolling(120, min_periods=30).median().to_numpy()
        h4_bars[sym] = {"ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "atr": atr}
        if side == "long":
            reg = np.array([btc_bull.get(int(t), False) for t in ts], dtype=bool) if require_btc_regime else np.ones(len(ts), dtype=bool)
            msk = reg & (cl > hi_n) & (cl > e200) & (e20 > e50)
        else:
            reg = np.array([btc_bear.get(int(t), False) for t in ts], dtype=bool) if require_btc_regime else np.ones(len(ts), dtype=bool)
            msk = reg & (cl < lo_n) & (cl < e200) & (e20 < e50)
        for i in np.flatnonzero(msk):
            if i < 210 or i >= len(ts) - 3 or not (atr[i] > 0): continue
            ep = float(op[i + 1]); risk = sl_mult * float(atr[i])
            sl0 = (ep - risk) if side == "long" else (ep + risk)
            w = float(np.clip(med_atr_pct[i] / max(0.05, atr_pct[i]), 0.5, 1.5)) if (vol_target and np.isfinite(med_atr_pct[i])) else 1.0
            sigs.append({"sym": sym, "twin": TWINS.get(sym, sym), "bucket": bucket(sym), "ts": int(ts[i + 1]), "idx": int(i + 1), "sl0": sl0, "w": w})

    sigs.sort(key=lambda x: x["ts"])
    open_p = []; kept = []
    for r in sigs:
        open_p = [p for p in open_p if p[0] > r["ts"]]
        if any(p[1] == r["sym"] or p[2] == r["twin"] for p in open_p) or len(open_p) >= cap: continue
        b = h4_bars[r["sym"]]
        r10, xts, _ = sim_trade(b["op"], b["hi"], b["lo"], b["cl"], b["atr"], b["ts"], int(r["idx"]), side, float(r["sl0"]), tp_r=8.0, use_chand=True, pre_rungs=use_pre_rungs, chand_mult=3.25, chand_floor_r=0.25, max_hold=180, rt_bp=10.0, slip_r=0.10)
        r20, _, _ = sim_trade(b["op"], b["hi"], b["lo"], b["cl"], b["atr"], b["ts"], int(r["idx"]), side, float(r["sl0"]), tp_r=8.0, use_chand=True, pre_rungs=use_pre_rungs, chand_mult=3.25, chand_floor_r=0.25, max_hold=180, rt_bp=20.0, slip_r=0.10)
        if not np.isfinite(r10): continue
        open_p.append((xts, r["sym"], r["twin"]))
        kept.append({**r, "r10": r10 * r["w"], "r20": r20 * r["w"], "xts": xts, "xday": xts // 86400})

    return summarize_tdf(name, side, pd.DataFrame(kept), split_ts=split_ts, split_val_ts=split_val_ts)


def run_m30_sleeve(
    assets: list[dict[str, Any]], *,
    name: str,
    side: str,
    mask_fn: Any,
    confirm_extra_fn: Any,
    split_ts: int,
    split_val_ts: int | None = None,
    cap: int = 6,
    tp_r: float = 6.0,
    max_hold: int = 240,
    pre_rungs: tuple[tuple[float, float], ...] = ((1.75, 0.05), (1.50, -0.50)),
) -> dict[str, Any]:
    res = eval_strategy_bos(
        assets, name=name, side=side, mask_fn=mask_fn, confirm_mode="bos",
        confirm_extra_fn=confirm_extra_fn, ttl=12, tp_r=tp_r, use_chand=True,
        pre_rungs=pre_rungs, max_hold=max_hold, cap=cap, split_ts=split_ts, split_val_ts=split_val_ts,
    )
    # Wait: eval_strategy_bos didn't return trades_df in rea_fast version, so let's quickly recompute via clean collector
    # We'll keep daily series inside summarize_tdf below!
    return res


def summarize_tdf(name: str, side: str, tdf: pd.DataFrame, *, split_ts: int, split_val_ts: int | None = None) -> dict[str, Any]:
    if tdf.empty:
        print(f"  {name:30s} | n=0", flush=True)
        return {"name": name, "tdf": tdf, "dser": pd.Series(dtype=float)}
    dm = tdf.groupby("xday")["r10"].sum()
    days = range(int(dm.index.min()), int(dm.index.max()) + 1)
    dser = pd.Series([float(dm.get(d, 0.0)) for d in days], index=list(days))
    da = dser.to_numpy(float)
    sh = float(da.mean() / max(1e-9, da.std(ddof=1)) * math.sqrt(365.0))
    dsr = dsr_prob(float(da.mean() / max(1e-9, da.std(ddof=1))), len(da), float(dser.skew()), float(dser.kurtosis() + 3.0), 60)
    pf10 = tdf.loc[tdf["r10"] > 0, "r10"].sum() / max(1e-9, abs(tdf.loc[tdf["r10"] < 0, "r10"].sum()))
    pf20 = tdf.loc[tdf["r20"] > 0, "r20"].sum() / max(1e-9, abs(tdf.loc[tdf["r20"] < 0, "r20"].sum()))
    eq = np.cumsum(tdf["r10"].to_numpy()); mdd = float(np.max(np.maximum.accumulate(np.concatenate([[0.0], eq])) - np.concatenate([[0.0], eq])))
    exT = float(tdf["r10"].sum() - dm.max())
    rng = np.random.default_rng(42)
    boots = da[rng.integers(0, len(da), size=(2000, len(da)))].sum(axis=1)
    ci_lo, ci_hi = np.percentile(boots, [2.5, 97.5])
    is_r = tdf[tdf["ts"] < (split_val_ts if split_val_ts else split_ts)]["r10"].sum()
    va_s = f" VAL={tdf[(tdf['ts']>=split_val_ts+PURGE_SEC)&(tdf['ts']<split_ts)]['r10'].sum():+5.1f}" if split_val_ts else ""
    oo = tdf[tdf["ts"] >= split_ts + PURGE_SEC]
    oo_dm = oo.groupby("xday")["r10"].sum()
    oo_ex = float(oo["r10"].sum() - (oo_dm.max() if len(oo_dm) else 0.0))
    print(f"  {name:30s} [{side[0].upper()}] | n={len(tdf):4d} WR={100*(tdf['r10']>0).mean():4.1f}% tot={tdf['r10'].sum():+6.1f}R PF={pf10:.2f} MDD={mdd:4.1f} Sh={sh:+5.2f} DSR={dsr:.2f} CI95=[{ci_lo:+5.1f},{ci_hi:+5.1f}] exT={exT:+5.1f} | 20bp={tdf['r20'].sum():+6.1f}({pf20:.2f}) | IS={is_r:+5.1f}{va_s} OOS={oo['r10'].sum():+5.1f}(n={len(oo)},exT={oo_ex:+5.1f})", flush=True)
    if "bucket" in tdf.columns:
        bstr = " ".join(f"{bk}={g['r10'].sum():+5.1f}({len(g)})" for bk, g in tdf.groupby("bucket"))
        print(f"     Buckets: {bstr}", flush=True)
    return {"name": name, "tdf": tdf, "dser": dser}


def main() -> None:
    print("=== ARCHIVE C (5.2Y x 33 ASSETS): SURVIVING 4H LONG + 4H SHORT + VOL TARGETING ===", flush=True)
    raw_5y = {Path(p).stem: pd.read_parquet(p).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
              for p in sorted(glob.glob(str(TLD_DIR / "*.parquet")))}
    raw_5y = {k: v for k, v in raw_5y.items() if "qvol" in v.columns and "ts" in v.columns and len(v) >= 5000}

    s5y_l20  = run_h4_sleeve(raw_5y, name="5Y_4H_DON20_CR_L", side="long", don_n=20, use_pre_rungs=(), sl_mult=3.0, require_btc_regime=True, crypto_only=True, split_ts=TS_5Y_OOS, split_val_ts=TS_5Y_VAL, vol_target=False)
    s5y_l20v = run_h4_sleeve(raw_5y, name="5Y_4H_DON20_CR_L_VOLT", side="long", don_n=20, use_pre_rungs=(), sl_mult=3.0, require_btc_regime=True, crypto_only=True, split_ts=TS_5Y_OOS, split_val_ts=TS_5Y_VAL, vol_target=True)
    s5y_l40  = run_h4_sleeve(raw_5y, name="5Y_4H_DON40_CR_L", side="long", don_n=40, use_pre_rungs=(), sl_mult=3.0, require_btc_regime=True, crypto_only=True, split_ts=TS_5Y_OOS, split_val_ts=TS_5Y_VAL, vol_target=False)
    s5y_s40  = run_h4_sleeve(raw_5y, name="5Y_4H_DON40_ALL_S_BE", side="short", don_n=40, use_pre_rungs=((1.5, 0.05),), sl_mult=2.5, require_btc_regime=False, crypto_only=False, split_ts=TS_5Y_OOS, split_val_ts=TS_5Y_VAL, vol_target=False)
    s5y_s40r = run_h4_sleeve(raw_5y, name="5Y_4H_DON40_BEAR_S_BE", side="short", don_n=40, use_pre_rungs=((1.5, 0.05),), sl_mult=2.5, require_btc_regime=True, crypto_only=True, split_ts=TS_5Y_OOS, split_val_ts=TS_5Y_VAL, vol_target=False)
    s5y_s20r = run_h4_sleeve(raw_5y, name="5Y_4H_DON20_BEAR_S_BE", side="short", don_n=20, use_pre_rungs=((1.5, 0.05),), sl_mult=2.5, require_btc_regime=True, crypto_only=True, split_ts=TS_5Y_OOS, split_val_ts=TS_5Y_VAL, vol_target=False)

    # Combined 5.2Y Bidirectional H4 Portfolio (4H_DON20_CR_L + 4H_DON40_ALL_S_BE)
    print("\n--- 5.2Y BIDIRECTIONAL PORTFOLIO SYNERGY (4H LONG + 4H SHORT, ZERO NARRATIVE) ---")
    all_d = sorted(set(s5y_l20["dser"].index) | set(s5y_s40["dser"].index))
    dl = s5y_l20["dser"].reindex(all_d, fill_value=0.0)
    ds = s5y_s40["dser"].reindex(all_d, fill_value=0.0)
    corr = float(dl.corr(ds))
    comb = pd.concat([s5y_l20["tdf"], s5y_s40["tdf"]], ignore_index=True).sort_values("ts")
    summarize_tdf("5Y_BIDIR_H4_L20+S40", "both", comb, split_ts=TS_5Y_OOS, split_val_ts=TS_5Y_VAL)
    print(f"  Daily Correlation (4H_L20 vs 4H_S40): r = {corr:+.3f}", flush=True)

    print("\n=== ARCHIVE A (542D x 48 LIVE :3058 ASSETS): BUCKET & TRADFI BREAKDOWN ===", flush=True)
    raw_542 = {Path(p).name.replace("_m30.parquet", ""): pd.read_parquet(p).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
               for p in sorted(glob.glob(str(LIQ_DIR / "*_m30.parquet")))}
    s542_l20 = run_h4_sleeve(raw_542, name="542D_4H_DON20_CR_L", side="long", don_n=20, use_pre_rungs=(), sl_mult=3.0, require_btc_regime=True, crypto_only=True, split_ts=TS_542_SPLIT)
    s542_s40 = run_h4_sleeve(raw_542, name="542D_4H_DON40_CR_S_BE", side="short", don_n=40, use_pre_rungs=((1.5, 0.05),), sl_mult=2.5, require_btc_regime=False, crypto_only=True, split_ts=TS_542_SPLIT)
    s542_s40b = run_h4_sleeve(raw_542, name="542D_4H_DON40_BEAR_S_BE", side="short", don_n=40, use_pre_rungs=((1.5, 0.05),), sl_mult=2.5, require_btc_regime=True, crypto_only=True, split_ts=TS_542_SPLIT)
    s542_tf_s40 = run_h4_sleeve(raw_542, name="542D_4H_DON40_ALL_S_BE", side="short", don_n=40, use_pre_rungs=((1.5, 0.05),), sl_mult=2.5, require_btc_regime=False, crypto_only=False, split_ts=TS_542_SPLIT)
    comb542 = pd.concat([s542_l20["tdf"], s542_s40["tdf"]], ignore_index=True).sort_values("ts")
    summarize_tdf("542D_BIDIR_H4_L20+S40", "both", comb542, split_ts=TS_542_SPLIT)

    # Also test M30 Perp-Discount + Spot-Perp Divergence on 105D CTX (48 assets) bucket breakdown & correlation with C6!
    print("\n=== ARCHIVE B (105D CTX + 75D SPOT DELTA): REVERSAL SHORT BUCKET & SYNERGY ===", flush=True)
    raw_105 = {}
    for p in sorted(glob.glob(str(CTX_DIR / "*_ctx_m30.parquet"))):
        sym = Path(p).name.replace("_ctx_m30.parquet", "")
        c = pd.read_parquet(p).sort_values("ts").drop_duplicates("ts")
        l = pd.read_parquet(LIQ_DIR / f"{sym}_m30.parquet", columns=["ts", "short_liq_usd", "long_liq_usd"]).sort_values("ts").drop_duplicates("ts")
        m = c.merge(l, on="ts", how="inner")
        sf = SD_DIR / f"{sym}_m30.parquet"
        if sf.exists():
            m = m.merge(pd.read_parquet(sf, columns=["ts", "spot_delta_usd"]).sort_values("ts").drop_duplicates("ts"), on="ts", how="left")
        raw_105[sym] = m.reset_index(drop=True)
    btc_105 = fast_btc_ctx(raw_105)
    a105 = [fast_prep_5y(df, sym=s, btc_map=btc_105) for s, df in sorted(raw_105.items()) if len(df) >= 400]

    # Collect exact trades for PerpDisc_Decay + SpotPerp_Div4H + C6_BASE
    def collect_m30(assets, name, side, mf, tp_r=4.0, max_hold=144):
        bars = {}; raw = []
        for a in assets:
            bars[a["sym"]] = (a["ts"], a["op"], a["hi"], a["lo"], a["cl"], a["atr"])
            msk = np.asarray(mf(a), dtype=bool); msk[:300] = False; msk[-4:] = False
            skip = -1
            for i in np.flatnonzero(msk):
                if i < skip: continue
                conf = -1
                ttl = 6 if a["is_tradfi"] else 12
                for j in range(int(i) + 1, min(a["n"] - 2, int(i) + 1 + ttl)):
                    hit = (a["cl"][j] < a["lo"][i]) if side == "short" else (a["cl"][j] > a["hi"][i])
                    if hit and np.isfinite(a["vz"][j]) and a["vz"][j] >= -0.5:
                        conf = j; break
                if conf < 0: continue
                ep = float(a["op"][conf + 1]); at = float(a["atr"][conf])
                if not (ep > 0 and at > 0): skip = conf + 1; continue
                sd = max(2.0 * at, min(4.5 * at, ((a["hi"][i] + 0.25 * at) - ep) if side == "short" else (ep - (a["lo"][i] - 0.25 * at))))
                raw.append({"sym": a["sym"], "twin": a["twin"], "bucket": bucket(a["sym"]), "ts": int(a["ts"][conf + 1]), "idx": conf + 1, "sl0": ep + sd if side == "short" else ep - sd})
                skip = conf + 2
        raw.sort(key=lambda x: x["ts"])
        open_p = []; kept = []
        for r in raw:
            open_p = [p for p in open_p if p[0] > r["ts"]]
            if any(p[1] == r["sym"] or p[2] == r["twin"] for p in open_p) or len(open_p) >= 6: continue
            ts, op, hi, lo, cl, atr = bars[r["sym"]]
            r10, xts, _ = sim_trade(op, hi, lo, cl, atr, ts, r["idx"], side, r["sl0"], tp_r=tp_r, use_chand=True, pre_rungs=((1.75, 0.05), (1.50, -0.50)), max_hold=max_hold, rt_bp=10.0, slip_r=0.10)
            r20, _, _ = sim_trade(op, hi, lo, cl, atr, ts, r["idx"], side, r["sl0"], tp_r=tp_r, use_chand=True, pre_rungs=((1.75, 0.05), (1.50, -0.50)), max_hold=max_hold, rt_bp=20.0, slip_r=0.10)
            if not np.isfinite(r10): continue
            open_p.append((xts, r["sym"], r["twin"]))
            kept.append({**r, "r10": r10, "r20": r20, "xts": xts, "xday": xts // 86400})
        return summarize_tdf(name, side, pd.DataFrame(kept), split_ts=TS_105_SPLIT)

    r_c6 = collect_m30(a105, "105D_C6_BASE", "short", lambda a: (a["sz"] > 1.75) & (a["cl"] < a["e233"]) & (a["vz"] >= 1.5) & ((~np.isfinite(a["fbp"])) | (a["fbp"] >= 0.0)) & (a["d_vsd"] > 0) & (a["cl"] > a["d_vw"]) & (a["hi"] >= a["d_vw"] + 1.1 * a["d_vsd"]) & ~((np.isfinite(a["mkt_imb_24h"])) & (a["mkt_imb_24h"] > 0.30)), tp_r=6.0, max_hold=240)
    r_pd = collect_m30(a105, "105D_PERPDISC_DECAY", "short", lambda a: (a["ret48"] >= 2.0) & (a["hi"] >= a["prev6_hi"]) & (a["fd"] > 0) & (a["prem"] < -5.0) & (a["up_wick"] >= 0.45))
    r_sp = collect_m30([a for a in a105 if np.isfinite(a["sd_usd"]).sum() > 500], "105D_SPOTPERP_DIV4H", "short", lambda a: (a["ret48"] >= 2.0) & (a["hi"] >= a["prev6_hi"]) & (a["fd_4h"] > 0) & (a["sd_4h"] < 0) & (a["w_pct"] >= 1.0))
    # Combine daily returns correlation between C6_BASE, PERPDISC_DECAY, and SPOTPERP_DIV4H!
    idx_105 = sorted(set(r_c6["dser"].index) | set(r_pd["dser"].index) | set(r_sp["dser"].index))
    mat = pd.DataFrame({
        "C6_BASE": r_c6["dser"].reindex(idx_105, fill_value=0.0),
        "PERPDISC": r_pd["dser"].reindex(idx_105, fill_value=0.0),
        "SPOTPERP_DIV": r_sp["dser"].reindex(idx_105, fill_value=0.0),
    })
    print("\n--- 105D DAILY RETURN CORRELATION MATRIX ---\n" + mat.corr().round(3).to_string(), flush=True)


if __name__ == "__main__":
    main()

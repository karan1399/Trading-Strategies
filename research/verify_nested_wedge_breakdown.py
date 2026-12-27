"""Breakdown ChatGPT Nested Dual-Scale Wedge Edge: ALL33 Per-Coin (`542d`) + 404-Asset (`546d` / `31.2d`)."""
from __future__ import annotations

import concurrent.futures
import json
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

from research.goal_opt_all4_multiclass import _stats_line
from research.goal_revisit_all_ideas_multidim import build_tf_cache, sim_exit_flex
from research.opt_4h_breakout_multidim_all33 import ALL33, pack
from research.rea_vwap_sd_liq_breakout_360 import resample_pre_n
from research.sweep_multi_ema_plateau_25a import ema_dist_pct, fetch_pre_30m
from research.test_chatgpt_nested_wedge_edge import DATA_ROOT, run_nested_wedge
from research.test_l5_all404_mtf import _prep_tl, load_all_assets
from research.test_l5_mtf_trendlines import build_tl_levels

UNI_PATH = DATA_ROOT / "universe.json"


def eval_404_nested(
    assets: dict[str, dict[str, Any]], *,
    trend_mode: str, req_liq: bool, oi_neg: bool, bf7_ok: bool,
    vol_mult: float, exit_mode: str, t_start: int,
) -> pd.DataFrame:
    btc_1h = assets["BTC"]["e_1h"]
    b_idx = {int(t): idx for idx, t in enumerate(btc_1h["ts"])}
    b_f7 = btc_1h["f7"]
    rows = []
    for sym, a in assets.items():
        if "e_1h" not in a or "tl_4h" not in a:
            continue
        tout = a["tl_4h"]
        # Re-use 1H pivots fast inline via _prep_tl? Wait: load_all_assets built tl_4h & e_1h!
        # Build quick 1H TL directly on e_1h OHLC
        d1df = pd.DataFrame({"ts": a["e_1h"]["ts"], "high": a["e_1h"]["hi"], "low": a["e_1h"]["lo"], "close": a["e_1h"]["cl"]})
        tinn = _prep_tl(d1df, piv_k=3, min_sep=4, max_age=140)
        c = a["e_1h"]
        ts, op, hi, lo, cl, qv, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["qv"], c["fbp"]
        atr, sz, lz, oi1d, medv, ma = c["atr"], c["sz"], c["lz"], c["oi1d"], c["medv20"], c["ma"]
        out_cl = tout["ts"] + 14400
        inn_cl = tinn["ts"] + 3600
        busy = -1
        for i in range(60, len(ts) - 4):
            cur_ts = int(ts[i])
            if cur_ts < t_start:
                continue
            cur_cl = cur_ts + 3600
            if cur_cl <= busy:
                continue
            ko = int(np.searchsorted(out_cl, cur_cl, side="right")) - 1
            ki = int(np.searchsorted(inn_cl, cur_cl, side="right")) - 1
            kip = int(np.searchsorted(inn_cl, cur_ts, side="right")) - 1
            if ko < 1 or ki < 1 or kip < 0:
                continue
            uo, lo_, so_h, so_l = tout["u"][ko], tout["l"][ko], tout["s_hi"][ko], tout["s_lo"][ko]
            ui, li, si_h, si_l = tinn["u"][ki], tinn["l"][ki], tinn["s_hi"][ki], tinn["s_lo"][ki]
            uip, lip = tinn["u"][kip], tinn["l"][kip]
            if not (np.isfinite(uo) and np.isfinite(lo_) and np.isfinite(ui) and np.isfinite(li) and np.isfinite(uip) and np.isfinite(lip)):
                continue
            if not (atr[i] > 0 and np.isfinite(atr[i]) and np.isfinite(ma[i])):
                continue
            if not (li > lo_ * 0.995 and ui < uo * 1.005):
                continue
            sd_ = None
            if si_l > 0 and si_l >= 1.5 * max(0.01, abs(so_l)) and cl[i] < li * 0.999 and cl[i - 1] >= lip * 0.999 and cl[i] < uo:
                sd_ = "short"
            elif si_h < 0 and abs(si_h) >= 1.5 * max(0.01, abs(so_h)) and cl[i] > ui * 1.001 and cl[i - 1] <= uip * 1.001 and cl[i] > lo_:
                sd_ = "long"
            if sd_ is None:
                continue
            sgn = 1.0 if sd_ == "long" else -1.0
            if trend_mode == "with_trend" and sgn * float(ma[i]) < 0.0:
                continue
            if vol_mult > 0 and not (np.isfinite(medv[i]) and medv[i] > 0 and qv[i] > vol_mult * medv[i]):
                continue
            if oi_neg and (not np.isfinite(oi1d[i]) or oi1d[i] >= 0.0):
                continue
            if bf7_ok:
                bi = b_idx.get(cur_ts)
                if bi is None or not np.isfinite(b_f7[bi]) or sgn * float(b_f7[bi]) < 0.0:
                    continue
            if req_liq:
                j0 = max(0, i - 23)
                mxz = max(float(np.nanmax(sz[j0:i + 1])), float(np.nanmax(lz[j0:i + 1])))
                if not (np.isfinite(mxz) and mxz > 1.25):
                    continue
            ep = float(op[i + 1]); at = float(atr[i])
            if not np.isfinite(ep) or ep <= 0:
                continue
            _, r10, r20, xt = sim_exit_flex(op, hi, lo, cl, ts, fbp, i + 1, sd_, ep - sgn * 3.5 * at, at, exit_mode, max_bars=240)
            if np.isfinite(r10):
                busy = int(xt)
                rows.append({"sym": sym, "asset_class": a["ac"], "side": sd_, "ts_entry": cur_cl, "xt": int(xt), "r10": float(r10), "r20": float(r20)})
    return pd.DataFrame(rows)


def main() -> None:
    print("1) Checking ALL33 542d Per-Asset Breakdown for `NEST 4H_OUT / 1H_INN + LIQ24 + W9 F3R`...", flush=True)
    raw30, pre30 = {}, {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_pre_30m, sym, 10500): sym for sym in ALL33}
        for fut in concurrent.futures.as_completed(futs):
            pre30[futs[fut]] = fut.result()[1]
    for sym in ALL33:
        df = pd.read_parquet(
            DATA_ROOT / f"{sym}_m30.parquet",
            columns=["ts", "open", "high", "low", "close", "qvol", "short_liq_usd", "long_liq_usd", "fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "oi_usd"],
        ).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        p30 = DATA_ROOT / "30M" / f"{sym}.parquet"
        if p30.exists():
            d30 = pd.read_parquet(p30, columns=["ts", "oi_usd", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "fund_bp"]).drop_duplicates("ts")
            df = df.merge(d30, on="ts", how="left", suffixes=("", "__30"))
            for col in ("oi_usd", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "fund_bp"):
                c30 = f"{col}__30"
                if c30 in df.columns:
                    df[col] = df[col].combine_first(df[c30])
                    df = df.drop(columns=[c30])
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp"):
            df[col] = df[col].fillna(0.0)
        raw30[sym] = df

    c1h = build_tf_cache(raw30, pre30, mult=2, bar_sec=3600, z_win=144, ma_span=1100)
    c4h = build_tf_cache(raw30, pre30, mult=8, bar_sec=14400, z_win=36, ma_span=275)
    for mult, cc in ((2, c1h), (8, c4h)):
        for sym in ALL33:
            p = resample_pre_n(pre30[sym], mult)
            cc[sym]["mas"] = {"S45d": cc[sym]["sma"], "E233": ema_dist_pct(p, cc[sym]["cl"], 233)}
            cc[sym]["medv20"] = pd.Series(cc[sym]["qv"]).rolling(20, min_periods=10).median().to_numpy()
    tl_1h = build_tl_levels(c1h, piv_k=3, min_sep=4, max_age=140)
    tl_4h = build_tl_levels(c4h, piv_k=3, min_sep=4, max_age=160)

    df_all33 = run_nested_wedge(
        tl_4h, 14400, tl_1h, 3600, c1h, 3600,
        mode="APEX_REJ_BRK", ma_key="S45d", trend_mode="with_trend",
        steep_mult=1.5, near_cap_pct=999.0, req_liq=True, liq_win=24,
        w9_flow=True, vol_mult=0.0, exit_mode="FIXED_3R", max_bars=240,
    )
    print(f"  ALL33 Total Trades={len(df_all33)}, Unique Symbols={df_all33['sym'].nunique()}/33, Sum10={df_all33['r10'].sum():+.1f}R, Sum20={df_all33['r20'].sum():+.1f}R", flush=True)
    print("  By Side:\n" + df_all33.groupby("side").agg(n=("r10", "count"), wr=("r10", lambda s: round(100 * (s > 0).mean(), 1)), tot10=("r10", "sum"), tot20=("r20", "sum")).round(1).to_string(), flush=True)
    btc_sub = df_all33[df_all33["sym"] == "BTC"]
    ex_btc = df_all33[df_all33["sym"] != "BTC"]
    print(f"  BTC ONLY: N={len(btc_sub)}, Sum10={btc_sub['r10'].sum():+.1f}R | EXCLUDING BTC ({ex_btc['sym'].nunique()} coins): N={len(ex_btc)}, WR={100*(ex_btc['r10']>0).mean():.1f}%, Sum10={ex_btc['r10'].sum():+.1f}R, Sum20={ex_btc['r20'].sum():+.1f}R", flush=True)
    top_coins = df_all33.groupby("sym").agg(n=("r10", "count"), wr=("r10", lambda s: round(100 * (s > 0).mean(), 1)), tot10=("r10", "sum"), tot20=("r20", "sum")).sort_values("tot10", ascending=False)
    print(f"  Coins Profitable (>0R): {(top_coins['tot10']>0).sum()}/{len(top_coins)}\n  Top-10 & Bottom-5 Coins:\n" + pd.concat([top_coins.head(10), top_coins.tail(5)]).round(1).to_string(), flush=True)

    print("\n2) Checking 404-Asset Universe (`252 CRYPTO + 10 COMMOD + 137 IDX_EQ + 5 FX`):", flush=True)
    uni = json.loads(UNI_PATH.read_text(encoding="utf-8"))["assets"]
    all404 = load_all_assets(uni)
    b5 = pd.read_parquet(DATA_ROOT / "5M" / "BTC.parquet", columns=["ts", "short_liq_usd", "long_liq_usd"])
    act = b5[(b5["short_liq_usd"] + b5["long_liq_usd"]) > 0]
    liq_t0 = int(act["ts"].min()) if not act.empty else 0

    for lbl, trm, rl, oi, bf, vm, ex, t0 in [
        ("404 (546d noLiq) E233+Vol1.25+OI<0 F2R", "with_trend", False, True,  False, 1.25, "FIXED_2R", 0),
        ("404 (546d noLiq) E233+Vol1.25+OI<0 F3R", "with_trend", False, True,  False, 1.25, "FIXED_3R", 0),
        ("399 (31.2d S3Liq) +LIQ24+W9 F3R",        "with_trend", True,  True,  True,  0.00, "FIXED_3R", liq_t0),
        ("399 (31.2d S3Liq) +LIQ24+noBF7(OI<0) F3R","with_trend", True,  True,  False, 0.00, "FIXED_3R", liq_t0),
    ]:
        df_ = eval_404_nested(all404, trend_mode=trm, req_liq=rl, oi_neg=oi, bf7_ok=bf, vol_mult=vm, exit_mode=ex, t_start=t0)
        print(f"  {lbl:44s} | {_stats_line(df_)}", flush=True)


if __name__ == "__main__":
    main()

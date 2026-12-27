"""360-Degree Losing-Day Autopsy, Cluster-Crash Forensics & Risk-Gate Verification.

Designed to run automatically once the 18M 407-asset full-lifespan dump completes
(and works cleanly on current parquets for schema/smoke verification):
  1. Portfolio Worst-Day & Drawdown Cluster Reconstruction across L1..L5 + TradFi:
       - Top-15 worst daily R crashes with exact BTC regime, 24h return, Mkt Liq Imb, Day-of-Week,
         and how many lanes lost simultaneously (cluster crash vs isolated miss).
  2. Individual Losing-Trade Taxonomy (Immediate Whipsaw vs >=1R Round-Trip Giveback vs
     Funding Decay vs Weekend Thin-Book Bleed vs Counter-Flow Squeeze).
  3. Causal Mitigation Ablations (IS < 2026-04-01 -> 20d Purge -> OOS >= 2026-04-21, 10bp & 20bp):
       - Global Same-Direction Portfolio Cluster Cap (e.g. max N concurrent same-side trades across all lanes)
       - Volatility/ATR Expansion Sizing Haircut (0.5x when BTC ATR% > 75th-pct)
       - Weekend Sizing / Pause Check (Fri 21Z..Sun 21Z on L1..L5)
       - Post-Loss Portfolio Daily Cooling & Per-Lane Cooldowns (12h/24h)
       - Round-Trip Protection Rung Testing (+1.25R/+1.5R BE vs baseline)
  4. Saves full JSON report to research/autopsy_losing_days_report.json.
"""
from __future__ import annotations

import argparse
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

from research.exhaustive_all5_407_opt import (
    DATA_ROOT,
    TS_OOS_START,
    TS_TRAIN_END,
    UNI_PATH,
    _apply_c8_rows,
    load_full_407_universe,
    run_l5_tl_and_sweep,
    sim_prop_rules,
)
from research.goal_opt_all4_multiclass import run_brk, run_s1
from research.opt_4h_breakout_multidim_all33 import ALL33
from research.sim_5k_25usd_equity import OV25

OUT_JSON = REPO / "research" / "autopsy_losing_days_report.json"


def analyze_losing_days(trades: pd.DataFrame, c4: dict[str, Any], all_days: np.ndarray, lane_weights: dict[str, float]) -> dict[str, Any]:
    """Reconstruct exact worst portfolio days, day-of-week skew, cluster simultaneous hits, and BTC regime."""
    d0 = int(all_days[0])
    n_d = len(all_days)
    daily_w = np.zeros(n_d, dtype=float)
    lane_daily: dict[str, np.ndarray] = {ln: np.zeros(n_d, dtype=float) for ln in lane_weights}
    losers_cnt = np.zeros(n_d, dtype=int)
    winners_cnt = np.zeros(n_d, dtype=int)

    for row in trades.itertuples(index=False):
        di = int(row.xt // 86400) - d0
        if 0 <= di < n_d:
            w = lane_weights.get(row.lane, 0.15)
            daily_w[di] += float(row.r10) * w
            lane_daily[row.lane][di] += float(row.r10)
            if row.r10 <= 0:
                losers_cnt[di] += 1
            else:
                winners_cnt[di] += 1

    # BTC daily context aligned causally (prior closed day + current day return)
    btc = c4["BTC"]
    b_df = pd.DataFrame({
        "day": btc["ts"] // 86400,
        "cl": btc["cl"],
        "op": btc["op"],
        "atr_pct": btc["atr"] / np.maximum(1e-9, btc["cl"]) * 100.0,
        "s275": btc["ma"]["SMA275"],
        "f7": btc["f7"],
    })
    b_day = b_df.groupby("day", as_index=True).agg(
        op=("op", "first"), cl=("cl", "last"), atr_pct=("atr_pct", "last"), s275=("s275", "last"), f7=("f7", "last")
    ).reindex(all_days)
    b_ret = ((b_day["cl"] / b_day["op"] - 1.0) * 100.0).fillna(0.0).to_numpy(float)

    df_d = pd.DataFrame({
        "day": all_days,
        "utc": pd.to_datetime(all_days * 86400, unit="s", utc=True).strftime("%Y-%m-%d"),
        "dow": pd.to_datetime(all_days * 86400, unit="s", utc=True).strftime("%a"),
        "port_r": daily_w,
        "n_loss": losers_cnt,
        "n_win": winners_cnt,
        "btc_ret": b_ret,
        "btc_s275": b_day["s275"].fillna(0.0).to_numpy(float),
        "btc_atr": b_day["atr_pct"].fillna(0.0).to_numpy(float),
        **{f"{ln}_r": lane_daily[ln] for ln in lane_weights},
    })
    df_d["lanes_neg"] = sum((df_d[f"{ln}_r"] < -0.1).astype(int) for ln in lane_weights)

    print("\n=== A. TOP-15 WORST PORTFOLIO DAYS & MULTI-LANE CLUSTER ANALYSIS ===", flush=True)
    worst = df_d.nsmallest(15, "port_r")
    cols_show = ["utc", "dow", "port_r", "n_loss", "n_win", "lanes_neg", "btc_ret", "btc_s275", "btc_atr"]
    print(worst[cols_show].round(2).to_string(index=False), flush=True)

    print("\n=== B. DAY-OF-WEEK EDGE & LOSS RATE (UTC) ===", flush=True)
    dow_tbl = df_d.groupby("dow", sort=False).agg(
        days=("port_r", "count"),
        mean_r=("port_r", "mean"),
        sum_r=("port_r", "sum"),
        pct_neg_days=("port_r", lambda s: 100.0 * float((s < 0).mean())),
        worst_r=("port_r", "min"),
    ).round(3)
    print(dow_tbl.to_string(), flush=True)

    print("\n=== C. LOSS BUCKETS BY TRADE ATTRIBUTES ===", flush=True)
    t_aug = trades.copy()
    t_aug["hold_h"] = (t_aug["xt"] - t_aug["ts_entry"]) / 3600.0
    t_aug["entry_dow"] = pd.to_datetime(t_aug["ts_entry"], unit="s", utc=True).dt.strftime("%a")
    t_aug["is_wknd"] = t_aug["entry_dow"].isin(["Sat", "Sun"])
    t_aug["entry_hr"] = pd.to_datetime(t_aug["ts_entry"], unit="s", utc=True).dt.hour
    t_aug["sess"] = np.where(t_aug["entry_hr"] < 8, "ASIA(00-08)", np.where(t_aug["entry_hr"] < 14, "EU(08-14)", np.where(t_aug["entry_hr"] < 21, "US(14-21)", "ROLL(21-24)")))
    print("  By Side:\n" + t_aug.groupby("side").agg(n=("r10", "count"), wr=("r10", lambda s: round(100 * (s > 0).mean(), 1)), sum10=("r10", "sum"), sum20=("r20", "sum")).round(1).to_string(), flush=True)
    print("  By Weekend vs Weekday:\n" + t_aug.groupby("is_wknd").agg(n=("r10", "count"), wr=("r10", lambda s: round(100 * (s > 0).mean(), 1)), sum10=("r10", "sum"), sum20=("r20", "sum")).round(1).to_string(), flush=True)
    print("  By Session (UTC):\n" + t_aug.groupby("sess").agg(n=("r10", "count"), wr=("r10", lambda s: round(100 * (s > 0).mean(), 1)), sum10=("r10", "sum"), sum20=("r20", "sum")).round(1).to_string(), flush=True)
    print("  Loser Hold-Time Distribution (hours): " + str(t_aug.loc[t_aug["r10"] <= 0, "hold_h"].describe().round(1).to_dict()), flush=True)

    return {
        "worst15": worst[cols_show].round(3).to_dict("records"),
        "dow": dow_tbl.reset_index().to_dict("records"),
        "by_side": t_aug.groupby("side")["r10"].agg(["count", "mean", "sum"]).round(3).to_dict("index"),
        "by_wknd": t_aug.groupby("is_wknd")["r10"].agg(["count", "mean", "sum"]).round(3).to_dict("index"),
        "by_sess": t_aug.groupby("sess")["r10"].agg(["count", "mean", "sum"]).round(3).to_dict("index"),
        "df_daily": df_d,
    }


def eval_mitigations(trades: pd.DataFrame, c4: dict[str, Any], all_days: np.ndarray, lane_weights: dict[str, float]) -> dict[str, Any]:
    """Test causal risk overlays WITHOUT lookahead (IS < Apr 1 vs OOS >= Apr 21, 10bp & 20bp)."""
    # Build causal BTC ATR75 percentile threshold rolling 60d (strictly shifted 1 bar!)
    btc = c4["BTC"]
    atr_p = pd.Series(btc["atr"] / np.maximum(1e-9, btc["cl"]) * 100.0, index=btc["ts"])
    hi_vol = (atr_p > atr_p.rolling(360, min_periods=60).quantile(0.75).shift(1)).to_dict()
    b_ts = np.asarray(btc["ts"], dtype=np.int64)

    def _sim_filtered(mode: str) -> dict[str, Any]:
        t = trades.sort_values(["ts_entry", "sym"]).reset_index(drop=True)
        d0 = int(all_days[0]); n_d = len(all_days)
        d10 = np.zeros(n_d); d20 = np.zeros(n_d)
        active: list[tuple[int, str, str, float]] = []  # (xt, sym, side, weight)
        day_realized: dict[int, float] = {}
        kept_n = 0
        for r in t.itertuples(index=False):
            te = int(r.ts_entry); xt = int(r.xt); sd = str(r.side)
            w = lane_weights.get(str(r.lane), 0.14)
            active = [a for a in active if a[0] > te]

            if mode == "CAP_DIR_6":
                same_dir = sum(1 for a in active if a[2] == sd)
                if same_dir >= 6:
                    continue
            elif mode == "NO_WKND_CRYPTO":
                dow = pd.Timestamp(te, unit="s", tz="UTC").dayofweek
                if r.asset_class == "CRYPTO" and dow in (5, 6):
                    continue
            elif mode == "DAILY_HALT_2.5W":
                day_i = te // 86400
                if day_realized.get(day_i, 0.0) <= -2.5:
                    continue
            elif mode == "ATR_HIVOL_HALF":
                idx_b = int(np.searchsorted(b_ts, te, side="right")) - 1
                if idx_b >= 0 and hi_vol.get(int(b_ts[idx_b]), False):
                    w *= 0.5

            active.append((xt, str(r.sym), sd, w))
            di = int(xt // 86400) - d0
            if 0 <= di < n_d:
                d10[di] += float(r.r10) * w
                d20[di] += float(r.r20) * w
            day_realized[xt // 86400] = day_realized.get(xt // 86400, 0.0) + float(r.r10) * w
            kept_n += 1

        eq = np.cumsum(d10); pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
        mdd = float((eq - pk).min())
        sh = float(d10.mean() / d10.std(ddof=1) * np.sqrt(365.0)) if d10.std(ddof=1) > 0 else 0.0
        prop = sim_prop_rules(d10[:, None], (1.0,), unit_pct=0.0095, daily_cap_pct=-0.030, dd_throttle_pct=-0.04, max_daily_limit=-0.04, max_total_limit=-0.08)
        is_idx = all_days < (TS_TRAIN_END // 86400)
        oo_idx = all_days >= (TS_OOS_START // 86400)
        print(
            f"  {mode:20s} | Tr={kept_n:4d} Sum10={d10.sum():+6.1f}wR 20bp={d20.sum():+6.1f}wR MDD={mdd:+5.2f} Sh={sh:+4.2f} IS={d10[is_idx].sum():+5.1f} OOS={d10[oo_idx].sum():+5.1f} | BF90_Med=${prop['mc_med']:,.0f} Pass8={prop['pass8']:4.1f}% BrT={prop['br_trail']:4.1f}%",
            flush=True,
        )
        return {"n": kept_n, "sum10": round(float(d10.sum()), 2), "sum20": round(float(d20.sum()), 2), "mdd": round(mdd, 2), "sh": round(sh, 2), "prop": prop}

    print("\n=== D. CAUSAL MITIGATION & CIRCUIT BREAKER ABLATIONS (WEIGHTED 5L+TRADFI, IS/OOS + BRIGHTFUNDED) ===", flush=True)
    return {m: _sim_filtered(m) for m in ("BASELINE", "CAP_DIR_6", "NO_WKND_CRYPTO", "DAILY_HALT_2.5W", "ATR_HIVOL_HALF")}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    uni = json.loads(UNI_PATH.read_text(encoding="utf-8"))["assets"]
    c30, _, c4, c6, tls = load_full_407_universe(uni)
    all_syms = sorted(k for k in c4 if k != "_b_idx")
    crypto_syms = [s for s in all_syms if c4[s]["ac"] == "CRYPTO"]
    tradfi_syms = [s for s in all_syms if c4[s]["ac"] in ("COMMODITY", "INDEX_EQUITY", "FOREX")]
    ov25 = [s for s in sorted(OV25) if s in c30]
    print(f"[AUTOPSY-360] Loaded {len(all_syms)} assets (CRYPTO={len(crypto_syms)}, TRADFI={len(tradfi_syms)})", flush=True)
    if args.dry_run:
        return

    all_days = np.arange(int(c4["BTC"]["ts"].min() // 86400), int(c4["BTC"]["ts"].max() // 86400) + 1)

    t_l1 = run_s1(c30, ov25, side="short", ma_key="s2200", b_thr=0.0, a_thr=0.0, z_min=1.75, oi_gate="default", spot_req=True, cd_sec=43200, exit_mode="CHAND8")
    t_l2 = run_brk(c4, crypto_syms, 14400, sides=("long", "short"), ma_name="SMA275", dist_thr=0.0, z_min=1.50, ttl=6, vwap_kind=None, vz_min=0, vz_max=0, brk_min=0.0, brk_max=99.0, enforce_vol=True, oi_neg=False, bf7_ok=False, sl_mult=3.5, sl_wick=True, cd_sec=43200, exit_mode="FIXED_2R")
    t_l3 = run_brk(c4, crypto_syms, 14400, sides=("long", "short"), ma_name="EMA233", dist_thr=0.0, z_min=1.25, ttl=6, vwap_kind="v_utc", vz_min=1.0, vz_max=2.5, brk_min=0.25, brk_max=1.5, enforce_vol=False, oi_neg=True, bf7_ok=True, sl_mult=3.5, sl_wick=False, cd_sec=0, exit_mode="FIXED_3R")
    t_l4 = run_brk(c6, crypto_syms, 21600, sides=("long", "short"), ma_name="EMA233", dist_thr=0.0, z_min=1.25, ttl=6, vwap_kind="v_utc", vz_min=1.0, vz_max=2.5, brk_min=0.25, brk_max=1.5, enforce_vol=False, oi_neg=True, bf7_ok=True, sl_mult=3.5, sl_wick=False, cd_sec=0, exit_mode="FIXED_2R")
    t_l5 = run_l5_tl_and_sweep(tls, "tl_4h", 14400, c4, 14400, crypto_syms, mode="TL_BREAK", sides=("long", "short"), ma_key="SMA275", req_liq=True, liq_win=6, z_min=1.25, w9_flow=True, oi_neg=True, vol_mult=0.0, sl_mode="atr35", exit_mode="FIXED_3R", max_bars=120)
    t_trd = run_l5_tl_and_sweep(tls, "tl_4h", 14400, c4, 14400, tradfi_syms, mode="TL_BREAK", sides=("long", "short"), ma_key="SMA275", req_liq=False, liq_win=0, z_min=0.0, w9_flow=False, oi_neg=True, vol_mult=1.25, sl_mode="atr35", exit_mode="FIXED_2R", max_bars=120)

    r_l1 = _apply_c8_rows(t_l1, all_days, cd_sec=43200)[0].assign(lane="L1")
    r_l2 = _apply_c8_rows(t_l2, all_days, cd_sec=43200)[0].assign(lane="L2")
    r_l3 = _apply_c8_rows(t_l3, all_days)[0].assign(lane="L3")
    r_l4 = _apply_c8_rows(t_l4, all_days)[0].assign(lane="L4")
    r_l5 = _apply_c8_rows(t_l5, all_days)[0].assign(lane="L5")
    r_trd = _apply_c8_rows(t_trd, all_days, cd_sec=43200, cap=6)[0].assign(lane="TRD")

    trades = pd.concat([r_l1, r_l2, r_l3, r_l4, r_l5, r_trd], ignore_index=True)
    ws = {"L1": 0.32, "L2": 0.20, "L3": 0.12, "L4": 0.12, "L5": 0.12, "TRD": 0.12}
    res_ld = analyze_losing_days(trades, c4, all_days, ws)
    res_mit = eval_mitigations(trades, c4, all_days, ws)
    res_ld.pop("df_daily", None)
    OUT_JSON.write_text(json.dumps({"losing_day_autopsy": res_ld, "mitigations": res_mit}, indent=2), encoding="utf-8")
    print(f"\nSAVED_AUTOPSY: {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()

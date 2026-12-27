#!/usr/bin/env python3
"""Trend-Filtered Multi-Directional NY-Open Shifting-Liq ORB Optimizer (5m Exact).

Explores the operator's follow-up hypothesis:
  "Try along the Trend like EMA 89 or 233 etc for only long or short...
   Try multi directional things and optimize and find edge..."

Strictly causal:
  - 4H EMA89 / EMA233 / slope computed on CLOSED 4H bars strictly BEFORE the ORB candle closes.
  - 30M EMA89 / EMA233 computed on the ORB candle close.
  - BTC 4H EMA233 / slope strictly causal on closed BTC 4H bars.
  - Entry on exact 5m bar CLOSE breaking ORB high/low after ORB 30m bar closes.
  - Fail-closed SL-first exit simulation on exact 5m bars.
  - Evaluates Gross (0bp), Maker/CFT (5bp), Standard (10bp), and Stressed Taker (20bp + 0.05R stop slip).
  - Validates BOTH BF32 (IS/OOS) and untouched EXT40 (IS/OOS).
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from coinglass_live_3058.engine import BF_CRYPTO_32
from research.ny_open_shift_liq_orb_5m import (
    DATA_30M,
    DATA_5M,
    TS_IS_END,
    TS_OOS_START,
    load_sym,
    pick_ext40,
    sim_5m_trade,
)

DATA_4H = REPO / "historical_data" / "cryptohft_agg_liq" / "4H"
OUT_JSON = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d\scratch\ny_shift_orb_trend_results.json")


def load_4h_trend(sym: str) -> dict[str, np.ndarray] | None:
    p = DATA_4H / f"{sym}.parquet"
    if not p.exists():
        return None
    df = pd.read_parquet(p, columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    if len(df) < 260:
        return None
    c = df["close"].to_numpy(np.float64)
    ts_close = df["ts"].to_numpy(np.int64) + 14400  # closed 4H bar timestamp!
    s = pd.Series(c)
    e89 = s.ewm(span=89, adjust=False).mean().to_numpy(np.float64)
    e233 = s.ewm(span=233, adjust=False).mean().to_numpy(np.float64)
    slp233 = e233 - np.roll(e233, 6)  # 24h slope of 4H EMA233
    slp233[:6] = 0.0
    slp89 = e89 - np.roll(e89, 6)
    slp89[:6] = 0.0
    return dict(ts_close=ts_close, c=c, e89=e89, e233=e233, slp233=slp233, slp89=slp89)


def enrich_30m_emas(d30: dict[str, np.ndarray]) -> None:
    s = pd.Series(d30["c"])
    d30["e89_30"] = s.ewm(span=89, adjust=False).mean().to_numpy(np.float64)
    d30["e233_30"] = s.ewm(span=233, adjust=False).mean().to_numpy(np.float64)


def preextract_candidates(
    data_map: dict[str, tuple[dict[str, np.ndarray], dict[str, np.ndarray]]],
    h4_map: dict[str, dict[str, np.ndarray]],
    btc_h4: dict[str, np.ndarray],
    *,
    anchor: str = "ny930",
    metric: str = "z",
    thresh: float = 2.0,
    shift_same: bool = True,
    scan_bars: int = 8,
    wait_5m: int = 48,
    min_stop_pct: float = 0.020,
    sl_atr_mult: float = 3.0,
    exit_mode: str = "RR2_FIXED",
    max_hold: int = 576,
    dir_mode: str = "REV",  # REV or CONT
) -> pd.DataFrame:
    """Extract all base candidate trades once with causal trend flags attached -> ultra-fast slicing."""
    idx_key = "idx_ny930" if anchor == "ny930" else "idx_ist20"
    b_ts = btc_h4["ts_close"]
    b_c, b_e89, b_e233, b_slp = btc_h4["c"], btc_h4["e89"], btc_h4["e233"], btc_h4["slp233"]

    rows = []
    for sym, (d30, d5) in data_map.items():
        h4 = h4_map.get(sym)
        if h4 is None:
            continue
        ts30, h30, l30, c30, atr30a = d30["ts"], d30["h"], d30["l"], d30["c"], d30["atr"]
        e89_30, e233_30 = d30["e89_30"], d30["e233_30"]
        lz, sz = d30[f"long_{metric}"], d30[f"short_{metric}"]
        ts5, o5, h5, l5, c5 = d5["ts"], d5["o"], d5["h"], d5["l"], d5["c"]
        a_ts, a_c, a_e89, a_e233, a_slp = h4["ts_close"], h4["c"], h4["e89"], h4["e233"], h4["slp233"]
        n30, n5 = len(ts30), len(ts5)

        for a_idx in d30[idx_key]:
            if a_idx < 250 or a_idx + scan_bars >= n30:
                continue
            sw_idx, sw_type = -1, 0
            for k in range(a_idx, min(n30 - 1, a_idx + scan_bars)):
                lh, sh = lz[k] >= thresh, sz[k] >= thresh
                if lh or sh:
                    sw_idx = k
                    sw_type = (1 if lz[k] >= sz[k] else -1) if (lh and sh) else (1 if lh else -1)
                    break
            if sw_idx < 0:
                continue
            ended_by_quiet = False
            if shift_same:
                k = sw_idx + 1
                while k < n30 - 1 and (k - a_idx) < scan_bars + 4:
                    lh, sh = lz[k] >= thresh, sz[k] >= thresh
                    st2 = ((1 if lz[k] >= sz[k] else -1) if (lh and sh) else (1 if lh else -1)) if (lh or sh) else 0
                    if st2 != sw_type:
                        ended_by_quiet = True
                        break
                    sw_idx = k
                    k += 1

            orb_ts = int(ts30[sw_idx])
            # Strictly causal: ORB is final ONLY once the quiet bar ending the sweep closes!
            orb_known_at = (int(ts30[sw_idx + 1]) + 1800) if (ended_by_quiet and sw_idx + 1 < n30) else (orb_ts + 1800)
            orb_h, orb_l = float(h30[sw_idx]), float(l30[sw_idx])
            orb_w = orb_h - orb_l
            if orb_w <= 0 or orb_l <= 0:
                continue
            atr30 = float(atr30a[sw_idx]) if np.isfinite(atr30a[sw_idx]) else orb_w

            # Map strictly to last 4H bar closed STRICTLY BEFORE orb_known_at
            ai = int(np.searchsorted(a_ts, orb_known_at, side="left")) - 1
            bi = int(np.searchsorted(b_ts, orb_known_at, side="left")) - 1
            if ai < 10 or bi < 10:
                continue

            want = (1 if sw_type == 1 else -1) if dir_mode == "REV" else (-1 if sw_type == 1 else 1)
            j0 = int(np.searchsorted(ts5, orb_known_at, side="left"))
            if j0 >= n5 - 6:
                continue
            ie = -1
            for j in range(j0, min(n5 - 3, j0 + wait_5m)):
                if want == 1 and c5[j] > orb_h:
                    ie = j
                    break
                if want == -1 and c5[j] < orb_l:
                    ie = j
                    break
            if ie < 0 or ie + 1 >= n5:
                continue

            i_fill = ie + 1
            ep = float(o5[i_fill])
            if sl_atr_mult <= 0 and min_stop_pct <= 0:
                dist = (ep - orb_l) if want == 1 else (orb_h - ep)
                if dist <= 0:
                    continue
            else:
                # Guarantee stop clears BOTH opposite ORB edge AND minimum ATR/% distance
                opp_dist = (ep - orb_l) if want == 1 else (orb_h - ep)
                dist = max(opp_dist, orb_w, sl_atr_mult * atr30, min_stop_pct * ep)
            sl = ep - want * dist

            # Simulate once from NEXT executable 5m OPEN (i_fill), then derive exact net R at 0/5/10/20bp!
            gr, _, xts, _, _ = sim_5m_trade(
                ts5, o5, h5, l5, c5, i_fill, want, ep, sl, orb_w, atr30,
                exit_mode=exit_mode, max_hold_bars=max_hold, slip_r=0.0, fee_rt_bp=0.0,
            )
            gr_sl, _, _, _, rsn = sim_5m_trade(
                ts5, o5, h5, l5, c5, i_fill, want, ep, sl, orb_w, atr30,
                exit_mode=exit_mode, max_hold_bars=max_hold, slip_r=0.05, fee_rt_bp=0.0,
            )
            stop_pct = dist / ep
            net5 = gr - (0.0005 / stop_pct)
            net10 = gr - (0.0010 / stop_pct)
            net20 = gr_sl - (0.0020 / stop_pct)

            # Causal trend booleans (1=up, -1=down)
            c4_up = 1 if a_c[ai] > a_e89[ai] else -1
            c4_233 = 1 if a_c[ai] > a_e233[ai] else -1
            stk4 = 1 if (a_c[ai] > a_e89[ai] > a_e233[ai]) else (-1 if (a_c[ai] < a_e89[ai] < a_e233[ai]) else 0)
            slp4 = 1 if a_slp[ai] > 0 else -1
            btc233 = 1 if b_c[bi] > b_e233[bi] else -1
            btc89 = 1 if b_c[bi] > b_e89[bi] else -1
            btc_slp = 1 if b_slp[bi] > 0 else -1
            c30_89 = 1 if c30[sw_idx] > e89_30[sw_idx] else -1
            c30_233 = 1 if c30[sw_idx] > e233_30[sw_idx] else -1

            rows.append({
                "sym": sym,
                "ts_entry": int(ts5[i_fill]),
                "ts_exit": int(xts),
                "dir": want,
                "sw_type": sw_type,
                "stop_pct": stop_pct * 100.0,
                "gross": gr,
                "net5": net5,
                "net10": net10,
                "net20": net20,
                "c4_89": c4_up,
                "c4_233": c4_233,
                "stk4": stk4,
                "slp4": slp4,
                "btc233": btc233,
                "btc89": btc89,
                "btc_slp": btc_slp,
                "c30_89": c30_89,
                "c30_233": c30_233,
                "rsn": rsn,
            })
    return pd.DataFrame(rows)


def apply_filter(df: pd.DataFrame, trend: str, side: str) -> pd.DataFrame:
    if len(df) == 0:
        return df
    m = np.ones(len(df), dtype=bool)
    d = df["dir"].to_numpy()
    if side == "LONG_ONLY":
        m &= (d == 1)
    elif side == "SHORT_ONLY":
        m &= (d == -1)
    if trend == "EMA89_4H":
        m &= (df["c4_89"].to_numpy() == d)
    elif trend == "EMA233_4H":
        m &= (df["c4_233"].to_numpy() == d)
    elif trend == "STK_89_233_4H":
        m &= (df["stk4"].to_numpy() == d)
    elif trend == "SLOPE233_4H":
        m &= (df["slp4"].to_numpy() == d)
    elif trend == "BTC_EMA233_4H":
        m &= (df["btc233"].to_numpy() == d)
    elif trend == "BTC_EMA89_4H":
        m &= (df["btc89"].to_numpy() == d)
    elif trend == "BTC_SLOPE233_4H":
        m &= (df["btc_slp"].to_numpy() == d)
    elif trend == "E233_AND_BTC233":
        m &= (df["c4_233"].to_numpy() == d) & (df["btc233"].to_numpy() == d)
    elif trend == "STK_AND_BTC233":
        m &= (df["stk4"].to_numpy() == d) & (df["btc233"].to_numpy() == d)
    elif trend == "SLP233_AND_BTC233":
        m &= (df["slp4"].to_numpy() == d) & (df["btc233"].to_numpy() == d)
    elif trend == "EMA89_30M":
        m &= (df["c30_89"].to_numpy() == d)
    elif trend == "EMA233_30M":
        m &= (df["c30_233"].to_numpy() == d)
    elif trend == "COUNTER_E233_4H":
        m &= (df["c4_233"].to_numpy() == -d)
    return df.loc[m]


def stats_df(df: pd.DataFrame, col: str = "net20") -> dict[str, Any]:
    if len(df) == 0:
        return dict(n=0, wr=0.0, gr=0.0, n5=0.0, n10=0.0, n20=0.0, avg20=0.0, pf20=0.0, is20=0.0, oos20=0.0, sh20=0.0, q_pos="0/6")
    r = df[col].to_numpy(np.float64)
    ts = df["ts_entry"].to_numpy(np.int64)
    gp = r[r > 0].sum()
    gl = abs(r[r < 0].sum())
    pf = float(gp / gl) if gl > 0 else (9.99 if gp > 0 else 0.0)
    m_is = ts <= TS_IS_END
    m_oos = ts >= TS_OOS_START
    days = pd.to_datetime(df["ts_exit"], unit="s", utc=True).dt.floor("D")
    dr = pd.Series(r, index=days).groupby(level=0).sum()
    idx = pd.date_range("2025-07-01", "2026-12-26", freq="D", tz="UTC")
    dr = dr.reindex(idx, fill_value=0.0)
    sh = float(dr.mean() / (dr.std() + 1e-12) * math.sqrt(365))
    # Quarters
    q = pd.to_datetime(df["ts_exit"], unit="s", utc=True).dt.to_period("Q")
    qs = pd.Series(r, index=q).groupby(level=0).sum()
    q_pos = f"{int((qs > 0).sum())}/{len(qs)}" if len(qs) else "0/0"
    return dict(
        n=int(len(r)),
        wr=round(float((r > 0).mean() * 100), 1),
        gr=round(float(df["gross"].sum()), 1),
        n5=round(float(df["net5"].sum()), 1),
        n10=round(float(df["net10"].sum()), 1),
        n20=round(float(r.sum()), 1),
        avg20=round(float(r.mean()), 3),
        pf20=round(pf, 2),
        is20=round(float(r[m_is].sum()), 1),
        oos20=round(float(r[m_oos].sum()), 1),
        sh20=round(sh, 2),
        q_pos=q_pos,
    )


def main() -> None:
    print("Loading BF32 + EXT40 (5M, 30M, 4H)...")
    bf = {}
    bf_h4 = {}
    for s in BF_CRYPTO_32:
        x = load_sym(s)
        h = load_4h_trend(s)
        if x is not None and h is not None:
            enrich_30m_emas(x[0])
            bf[s] = x
            bf_h4[s] = h
    btc_h4 = bf_h4["BTC"]

    ex = {}
    ex_h4 = {}
    for s in pick_ext40():
        x = load_sym(s)
        h = load_4h_trend(s)
        if x is not None and h is not None:
            enrich_30m_emas(x[0])
            ex[s] = x
            ex_h4[s] = h
    print(f"Loaded BF={len(bf)} | EXT={len(ex)}")

    # Pre-extract 8 base candidate pools (both BF32 and EXT40) covering REV/CONT, NY930/IST20, raw/wide stops, fixed/trail exits
    pool_specs = [
        ("NY930_Z2_REV_W2ATR3_RR2",     dict(anchor="ny930", metric="z", thresh=2.0, min_stop_pct=0.020, sl_atr_mult=3.0, exit_mode="RR2_FIXED",   dir_mode="REV")),
        ("NY930_Z2_REV_W2ATR3_TRAIL",   dict(anchor="ny930", metric="z", thresh=2.0, min_stop_pct=0.020, sl_atr_mult=3.0, exit_mode="TRAIL_STEP1", dir_mode="REV")),
        ("IST20_Z2_REV_W2ATR3_RR2",     dict(anchor="ist20", metric="z", thresh=2.0, min_stop_pct=0.020, sl_atr_mult=3.0, exit_mode="RR2_FIXED",   dir_mode="REV")),
        ("IST20_Z25_REV_W2ATR3_RR2",    dict(anchor="ist20", metric="z", thresh=2.5, min_stop_pct=0.020, sl_atr_mult=3.0, exit_mode="RR2_FIXED",   dir_mode="REV")),
        ("IST20_Z25_REV_W2ATR3_TRAIL",  dict(anchor="ist20", metric="z", thresh=2.5, min_stop_pct=0.020, sl_atr_mult=3.0, exit_mode="TRAIL_STEP1", dir_mode="REV")),
        ("IST20_Z2_CONT_W2ATR3_RR2",    dict(anchor="ist20", metric="z", thresh=2.0, min_stop_pct=0.020, sl_atr_mult=3.0, exit_mode="RR2_FIXED",   dir_mode="CONT")),
        ("NY930_Z2_CONT_W2ATR3_RR2",    dict(anchor="ny930", metric="z", thresh=2.0, min_stop_pct=0.020, sl_atr_mult=3.0, exit_mode="RR2_FIXED",   dir_mode="CONT")),
        ("IST20_Z2_CONT_W2ATR3_TRAIL",  dict(anchor="ist20", metric="z", thresh=2.0, min_stop_pct=0.020, sl_atr_mult=3.0, exit_mode="TRAIL_STEP1", dir_mode="CONT")),
        ("IST20_Z25_REV_ORB_RR2",       dict(anchor="ist20", metric="z", thresh=2.5, min_stop_pct=0.000, sl_atr_mult=0.0, exit_mode="RR2_FIXED",   dir_mode="REV")),
        ("NY930_MODZ25_REV_W2ATR3_RR3", dict(anchor="ny930", metric="modz", thresh=2.5, min_stop_pct=0.020, sl_atr_mult=3.0, exit_mode="RR3_BE1",  dir_mode="REV")),
    ]

    trends = [
        "NONE", "EMA89_4H", "EMA233_4H", "STK_89_233_4H", "SLOPE233_4H",
        "BTC_EMA233_4H", "BTC_EMA89_4H", "BTC_SLOPE233_4H",
        "E233_AND_BTC233", "STK_AND_BTC233", "SLP233_AND_BTC233",
        "EMA89_30M", "EMA233_30M", "COUNTER_E233_4H",
    ]
    sides = ["BOTH", "LONG_ONLY", "SHORT_ONLY"]

    all_rows = []
    for pname, kw in pool_specs:
        print(f"Scanning {pname} ...")
        df_bf = preextract_candidates(bf, bf_h4, btc_h4, **kw)
        df_ex = preextract_candidates(ex, ex_h4, btc_h4, **kw)
        for tr in trends:
            for sd in sides:
                s_bf = stats_df(apply_filter(df_bf, tr, sd))
                if s_bf["n"] < 80:
                    continue
                s_ex = stats_df(apply_filter(df_ex, tr, sd))
                all_rows.append({
                    "pool": pname, "trend": tr, "side": sd,
                    "bf_n": s_bf["n"], "bf_wr": s_bf["wr"],
                    "bf_gr": s_bf["gr"], "bf_n5": s_bf["n5"], "bf_n10": s_bf["n10"], "bf_n20": s_bf["n20"],
                    "bf_avg20": s_bf["avg20"], "bf_pf20": s_bf["pf20"],
                    "bf_is20": s_bf["is20"], "bf_oos20": s_bf["oos20"], "bf_sh20": s_bf["sh20"], "bf_q": s_bf["q_pos"],
                    "ex_n": s_ex["n"], "ex_gr": s_ex["gr"], "ex_n5": s_ex["n5"], "ex_n10": s_ex["n10"],
                    "ex_n20": s_ex["n20"], "ex_avg20": s_ex["avg20"], "ex_pf20": s_ex["pf20"],
                    "ex_is20": s_ex["is20"], "ex_oos20": s_ex["oos20"], "ex_sh20": s_ex["sh20"], "ex_q": s_ex["q_pos"],
                })

    res = pd.DataFrame(all_rows)
    print(f"\nTotal combos tested (n>=80): {len(res)}")

    # 1) Strict Dual-Universe Winners (POSITIVE NET20 on BOTH BF32 AND EXT40 AND POSITIVE OOS on BOTH!)
    win20 = res[(res["bf_n20"] > 0) & (res["ex_n20"] > 0) & (res["bf_oos20"] > 0) & (res["ex_oos20"] > 0)].copy()
    win20["score"] = np.minimum(win20["bf_sh20"], win20["ex_sh20"])
    print(f"\n=== STRICT DUAL-UNIVERSE WINNERS @ 20bp+0.05R (BF>0, EXT>0, BOTH OOS>0): {len(win20)} ===")
    if len(win20):
        print(win20.sort_values("score", ascending=False).head(25)[
            ["pool","trend","side","bf_n","bf_wr","bf_n20","bf_is20","bf_oos20","bf_pf20","bf_sh20","bf_q","ex_n20","ex_oos20","ex_pf20","ex_sh20","ex_q"]
        ].to_string(index=False))

    # 2) Top 20 by BF32 NET20 R (to see what works even if borderline)
    print("\n=== TOP 20 OVERALL BY BF32 NET20 R ===")
    print(res.sort_values("bf_n20", ascending=False).head(20)[
        ["pool","trend","side","bf_n","bf_wr","bf_gr","bf_n5","bf_n10","bf_n20","bf_is20","bf_oos20","bf_pf20","bf_sh20","bf_q","ex_n20","ex_oos20","ex_pf20"]
    ].to_string(index=False))

    # 3) Top 15 at 10bp (low-fee CFT/Bybit benchmark)
    win10 = res[(res["bf_n10"] > 0) & (res["ex_n10"] > 0)].sort_values("bf_n10", ascending=False)
    print(f"\n=== DUAL-UNIVERSE POSITIVE @ 10bp (BF>0 & EXT>0): {len(win10)} (TOP 15) ===")
    if len(win10):
        print(win10.head(15)[
            ["pool","trend","side","bf_n","bf_gr","bf_n5","bf_n10","bf_n20","bf_is20","bf_oos20","ex_n10","ex_n20","ex_oos20","bf_q"]
        ].to_string(index=False))

    # 4) Direct Trend-Filter Head-to-Head (mean BF32 NET20 & avg20 across all REV pools)
    print("\n=== TREND FILTER HEAD-TO-HEAD (REV pools, mean avg20 & net20) ===")
    rev_sub = res[res["pool"].str.contains("_REV_") & (res["side"] == "BOTH")]
    print(rev_sub.groupby("trend")[["bf_n","bf_gr","bf_n10","bf_n20","bf_avg20","bf_oos20","ex_n20","ex_oos20"]].mean().round(3).sort_values("bf_avg20", ascending=False).to_string())

    print("\n=== DIRECTION HEAD-TO-HEAD (REV vs CONT × LONG vs SHORT, mean avg20) ===")
    res["dir_type"] = np.where(res["pool"].str.contains("_REV_"), "REV", "CONT")
    print(res.groupby(["dir_type","side"])[["bf_n","bf_gr","bf_n10","bf_n20","bf_avg20","bf_oos20","ex_n20","ex_oos20"]].mean().round(3).to_string())

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps({
        "total_combos": int(len(res)),
        "strict_win20_count": int(len(win20)),
        "strict_win20_top25": win20.sort_values("score", ascending=False).head(25).to_dict(orient="records") if len(win20) else [],
        "top20_bf_n20": res.sort_values("bf_n20", ascending=False).head(20).to_dict(orient="records"),
        "win10_count": int(len(win10)),
        "win10_top15": win10.head(15).to_dict(orient="records") if len(win10) else [],
    }, indent=2))
    print(f"\nSaved {OUT_JSON}")


if __name__ == "__main__":
    main()

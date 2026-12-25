"""Step 2-3: Strict Zero-Leakage Pareto Reversal Frontier, Causal Wave Narrative,
Weekly Fib / PDH-PDL / 2nd-Candle / 2x5m BOS, SL-to-TP Sweep & 105D 5m-Exact Cross-Audit.

Runs strictly chronologically:
  - 522D (22 deep overlap assets, 5m-exact intrabar SL-first):
      IS        : ts_entry < 2026-04-01T00:00Z
      VAL       : 2026-04-01T12:00Z .. 2026-07-31T23:59Z
      FINAL_OOS : ts_entry >= 2026-08-01T12:00Z (untouched during model/rule selection)
  - 105D/75D CTX+Spot overlap cross-audit against 5m-exact fills (2026-09-10 .. 2026-12-04).
"""
from __future__ import annotations

import glob
import math
import sys
import time
import warnings
from bisect import bisect_left, bisect_right
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import spearmanr
from sklearn.ensemble import ExtraTreesClassifier, HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import RobustScaler
from sklearn.tree import DecisionTreeClassifier

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.rea_deep_cvd_pivots_105d_522d import compute_weekly_fib_p
from research.rea_reversal_70wr_lab import (
    MAX_TS,
    MIN_TS,
    build_btc_regime,
    compute_atr14,
    compute_ema,
    fast_posmed_z,
    sim_5m_exit,
)

CG_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
CTX_DIR = CG_DIR / "context"
SD_DIR = REPO / "historical_data" / "coinglass_spot_delta"
BF5_DIR = REPO / "historical_data" / "binance_footprint" / "raw" / "klines" / "5M"
PARQUET = REPO / "research" / "reversal_events_22a_522d.parquet"

TS_VAL = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS = int(pd.Timestamp("2026-08-01T00:00:00Z").timestamp())
TS_105_SPLIT = int(pd.Timestamp("2026-11-16T00:00:00Z").timestamp())
PURGE = 12 * 3600


def stat_str(r: np.ndarray, r2: np.ndarray | None = None, *, label: str = "") -> str:
    r = r[np.isfinite(r)]
    n = len(r)
    if n == 0:
        return f"  {label:42s} | n=   0"
    wr = 100.0 * float(np.mean(r > 0))
    wr2 = 100.0 * float(np.mean(r2[np.isfinite(r2)] > 0)) if (r2 is not None and np.isfinite(r2).sum() > 0) else 0.0
    gw = float(r[r > 0].sum()); gl = abs(float(r[r < 0].sum()))
    pf = gw / gl if gl > 1e-9 else (99.0 if gw > 0 else 0.0)
    return f"  {label:42s} | n={n:5d} WR={wr:4.1f}%(2R:{wr2:4.1f}%) avg={r.mean():+.3f}R PF={pf:4.2f} tot={r.sum():+7.1f}R"


def compute_strict_causal_waves(df: pd.DataFrame) -> pd.DataFrame:
    """Replace leaky bucket wave_cnt with STRICTLY CAUSAL trailing [t-7200, t] counts."""
    df = df.sort_values("ts_entry").reset_index(drop=True)
    # Build sorted event lists per (bos_tf, side) using exact ts_spk and ts_entry
    wave_spk_same = np.zeros(len(df), dtype=int)
    wave_ent_same = np.zeros(len(df), dtype=int)
    wave_ent_opp = np.zeros(len(df), dtype=int)
    btc_same_2h = np.zeros(len(df), dtype=int)
    btc_opp_2h = np.zeros(len(df), dtype=int)

    for btf in ("30m", "5m"):
        m_btf = df["bos_tf"] == btf
        for sd, opp in [("short", "long"), ("long", "short")]:
            idx_sd = np.flatnonzero(m_btf & (df["side"] == sd))
            idx_op = np.flatnonzero(m_btf & (df["side"] == opp))
            # Track last seen ts per sym using simple scan in time order!
            last_spk: dict[str, int] = {}
            for k in idx_sd:
                t = int(df.at[k, "ts_spk"])
                sym = str(df.at[k, "sym"])
                # Remove stale >7200s or future
                cnt = sum(1 for s_k, ts_k in last_spk.items() if t - 7200 <= ts_k <= t)
                wave_spk_same[k] = cnt + (1 if sym not in last_spk or last_spk[sym] < t - 7200 else 0)
                last_spk[sym] = t

            last_ent: dict[str, int] = {}
            last_opp: dict[str, int] = {}
            # Merge timeline of both sides sorted by ts_entry
            comb = sorted(
                [(int(df.at[k, "ts_entry"]), 0, int(k), str(df.at[k, "sym"])) for k in idx_sd]
                + [(int(df.at[k, "ts_entry"]), 1, int(k), str(df.at[k, "sym"])) for k in idx_op],
                key=lambda x: x[0],
            )
            for t, is_opp, k, sym in comb:
                if is_opp == 0:
                    c_s = sum(1 for s_k, ts_k in last_ent.items() if t - 7200 <= ts_k <= t)
                    c_o = sum(1 for s_k, ts_k in last_opp.items() if t - 7200 <= ts_k <= t)
                    wave_ent_same[k] = c_s + (1 if sym not in last_ent or last_ent[sym] < t - 7200 else 0)
                    wave_ent_opp[k] = c_o
                    bt_s = last_ent.get("BTC", -10**12)
                    bt_o = last_opp.get("BTC", -10**12)
                    btc_same_2h[k] = int(t - 7200 <= bt_s <= t)
                    btc_opp_2h[k] = int(t - 7200 <= bt_o <= t)
                    last_ent[sym] = t
                else:
                    last_opp[sym] = t

    df["c_wave_spk2h"] = wave_spk_same
    df["c_wave_ent2h"] = wave_ent_same
    df["c_wave_net2h"] = wave_ent_same - wave_ent_opp
    df["btc_same_2h"] = btc_same_2h
    df["btc_opp_2h"] = btc_opp_2h
    return df


def enrich_522d_structural_features(df: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, dict[str, Any]]]:
    """Attach Weekly Fib P/R1/S1, PDH/PDL, causal ATRp/VarRatio8/Kurt48, 2C_ENGULF & 2x5m confirmation + cache 5m arrays."""
    syms = sorted(df["sym"].unique())
    cache5: dict[str, dict[str, Any]] = {}
    asset_lookup: dict[str, dict[str, Any]] = {}
    extra_events: list[dict[str, Any]] = []
    btc_r30, btc_r4h, btc_de233, mkt_imb24 = build_btc_regime(CG_DIR)

    for sym in syms:
        cg = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts")
        cg = cg[(cg["ts"] >= MIN_TS) & (cg["ts"] <= MAX_TS)].reset_index(drop=True)
        b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet").sort_values("ts").drop_duplicates("ts")
        b5 = b5[(b5["ts"] >= MIN_TS) & (b5["ts"] <= MAX_TS)].reset_index(drop=True)
        max_t = min(int(cg["ts"].max()), int(b5["ts"].max()) - 1800)
        cg = cg[cg["ts"] <= max_t].reset_index(drop=True)

        ts5 = b5["ts"].to_numpy(np.int64)
        op5, hi5, lo5, cl5, qv5, tbq5 = [b5[k].to_numpy(float) for k in ("open", "high", "low", "close", "quote_volume", "taker_buy_quote_vol")]
        d5 = 2.0 * tbq5 - qv5
        idx5_map = {int(ts5[k]): k for k in range(len(ts5))}
        cache5[sym] = {"ts5": ts5, "op5": op5, "hi5": hi5, "lo5": lo5, "cl5": cl5, "idx5": idx5_map}

        ts30 = cg["ts"].to_numpy(np.int64)
        op30, hi30, lo30, cl30 = [cg[k].to_numpy(float) for k in ("open", "high", "low", "close")]
        slq30, llq30 = cg["short_liq_usd"].to_numpy(float), cg["long_liq_usd"].to_numpy(float)
        atr30 = compute_atr14(hi30, lo30, cl30)
        sz30 = fast_posmed_z(slq30, 288); lz30 = fast_posmed_z(llq30, 288)
        w_r1, w_p, w_s1, w_op = compute_weekly_fib_p(ts30, hi30, lo30, cl30)

        # Previous completed UTC day PDH / PDL (causal)
        day_b = ts30 // 86400
        pdh = np.full(len(ts30), np.nan); pdl = np.full(len(ts30), np.nan)
        cd = int(day_b[0]); dh = hi30[0]; dl = lo30[0]; ph = pl = np.nan; has_d = False
        for i in range(len(ts30)):
            d = int(day_b[i])
            if d != cd:
                ph = dh; pl = dl; has_d = True; cd = d; dh = hi30[i]; dl = lo30[i]
            else:
                if hi30[i] > dh: dh = hi30[i]
                if lo30[i] < dl: dl = lo30[i]
            if has_d:
                pdh[i] = ph; pdl[i] = pl

        # ATRp60, VarRatio8 (Hurst proxy), Excess Kurtosis48, H4 EMA233, 30m delta
        atrp_norm = np.where(cl30 > 0, atr30 / cl30, np.nan)
        atrp60 = pd.Series(atrp_norm).rolling(60, min_periods=30).rank(pct=True).to_numpy()
        r1 = np.log(np.maximum(1e-9, cl30) / np.maximum(1e-9, np.roll(cl30, 1))); r1[0] = 0.0
        r8 = np.log(np.maximum(1e-9, cl30) / np.maximum(1e-9, np.roll(cl30, 8))); r8[:8] = 0.0
        v1 = pd.Series(r1).rolling(48, min_periods=24).var().to_numpy()
        v8 = pd.Series(r8).rolling(48, min_periods=24).var().to_numpy()
        vr8 = np.where(v1 > 1e-12, v8 / (8.0 * v1), 1.0)
        kurt48 = pd.Series(r1).rolling(48, min_periods=24).kurt().to_numpy()

        h4_b = ts30 // 14400
        hg = pd.DataFrame({"hb": h4_b, "cl": cl30}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
        emap = dict(zip(hg["hb"].to_numpy(np.int64), compute_ema(hg["cl"].to_numpy(float), 233)))
        e233 = np.array([emap.get(int(b) - 1, np.nan) for b in h4_b], float)

        b5["t30"] = (b5["ts"].to_numpy(np.int64) // 1800) * 1800
        b5["d5"] = d5
        d30_m = b5.groupby("t30")["d5"].sum().to_dict()
        d30 = np.array([d30_m.get(int(t), 0.0) for t in ts30], float)

        ts30_map = {int(ts30[k]): k for k in range(len(ts30))}
        asset_lookup[sym] = {
            "ts30": ts30, "ts30_map": ts30_map, "hi30": hi30, "lo30": lo30, "cl30": cl30, "atr30": atr30,
            "w_r1": w_r1, "w_p": w_p, "w_s1": w_s1, "pdh": pdh, "pdl": pdl,
            "atrp60": atrp60, "vr8": vr8, "kurt48": kurt48, "e233": e233,
        }

        # Evaluate 522D Weekly-Fib + LiqZ (5m exact), 2nd-Candle Engulfing (5m exact), and 2x5m BOS (5m exact)
        rng30 = np.maximum(1e-12, hi30 - lo30)
        be30 = np.abs(cl30 - op30) / rng30
        upw30 = (hi30 - np.maximum(op30, cl30)) / rng30
        dnw30 = (np.minimum(op30, cl30) - lo30) / rng30
        skip_2c = {"short": -1, "long": -1}
        skip_wf = {"short": -1, "long": -1}
        skip_b2 = {"short": -1, "long": -1}
        for i in range(300, len(ts30) - 18):
            if not (atr30[i] > 0):
                continue
            for side, zprev, zcur in [("short", sz30[i - 1], sz30[i]), ("long", lz30[i - 1], lz30[i])]:
                is_s = side == "short"
                # (1) 2nd-Candle Outside Engulfing after LiqZ>1.75 (BOTH ALL & TREND+DELTA)
                if i >= skip_2c[side] and np.isfinite(zprev) and zprev > 1.75:
                    eng_s = is_s and cl30[i] < op30[i - 1] and cl30[i] < lo30[i - 1] and be30[i] >= 0.55
                    eng_l = (not is_s) and cl30[i] > op30[i - 1] and cl30[i] > hi30[i - 1] and be30[i] >= 0.55
                    if eng_s or eng_l:
                        k0 = idx5_map.get(int(ts30[i]) + 1800)
                        if k0 is not None:
                            ep = op5[k0]; at = atr30[i]
                            hi_e = max(hi30[i - 1], hi30[i]); lo_e = min(lo30[i - 1], lo30[i])
                            d_s = ((hi_e + 0.25 * at) - ep) if is_s else (ep - (lo_e - 0.25 * at))
                            sl2 = ep + (max(2.0 * at, min(4.5 * at, d_s)) if is_s else -max(2.0 * at, min(4.5 * at, d_s)))
                            sl3 = ep + (max(3.0 * at, d_s) if is_s else -max(3.0 * at, d_s))
                            ru, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, side, sl2, mode="USER_TRAIL")
                            rs, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, side, sl2, mode="STRICT_2R")
                            rw, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, side, sl3, mode="USER_TRAIL")
                            tr_ok = bool(np.isfinite(e233[i]) and ((ep < e233[i]) if is_s else (ep > e233[i])))
                            dl_ok = bool((d30[i] < 0) if is_s else (d30[i] > 0))
                            extra_events.append({"fam": f"522D_2C_ENGULF_{side[0].upper()}", "sub": "ALL", "sym": sym, "ts": int(ts5[k0]), "ru": ru, "rs": rs, "rw": rw})
                            if tr_ok and dl_ok:
                                extra_events.append({"fam": f"522D_2C_ENGULF_{side[0].upper()}", "sub": "TREND+DELTA", "sym": sym, "ts": int(ts5[k0]), "ru": ru, "rs": rs, "rw": rw})
                            skip_2c[side] = i + 3

                # (2) 522D Weekly Fib R1/P or S1/P Sweep + LiqZ>1.5 + BOS (5m exact!)
                if i >= skip_wf[side] and np.isfinite(zcur) and zcur > 1.5:
                    sw_wf = False
                    if is_s:
                        sw_wf = (np.isfinite(w_p[i]) and hi30[i] >= w_p[i] and cl30[i] < w_p[i]) or (np.isfinite(w_r1[i]) and hi30[i] >= w_r1[i] and cl30[i] < w_r1[i])
                    else:
                        sw_wf = (np.isfinite(w_p[i]) and lo30[i] <= w_p[i] and cl30[i] > w_p[i]) or (np.isfinite(w_s1[i]) and lo30[i] <= w_s1[i] and cl30[i] > w_s1[i])
                    if sw_wf:
                        conf = -1; hi_e = hi30[i]; lo_e = lo30[i]
                        for j in range(i + 1, min(len(ts30) - 6, i + 13)):
                            hi_e = max(hi_e, hi30[j]); lo_e = min(lo_e, lo30[j])
                            if (is_s and cl30[j] < lo30[i]) or ((not is_s) and cl30[j] > hi30[i]):
                                conf = j; break
                        if conf >= 0:
                            k0 = idx5_map.get(int(ts30[conf]) + 1800)
                            if k0 is not None:
                                ep = op5[k0]; at = atr30[conf]
                                d_s = ((hi_e + 0.25 * at) - ep) if is_s else (ep - (lo_e - 0.25 * at))
                                sl2 = ep + (max(2.0 * at, min(4.5 * at, d_s)) if is_s else -max(2.0 * at, min(4.5 * at, d_s)))
                                sl3 = ep + (max(3.0 * at, d_s) if is_s else -max(3.0 * at, d_s))
                                ru, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, side, sl2, mode="USER_TRAIL")
                                rs, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, side, sl2, mode="STRICT_2R")
                                rw, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, side, sl3, mode="USER_TRAIL")
                                tr_ok = bool(np.isfinite(e233[conf]) and ((ep < e233[conf]) if is_s else (ep > e233[conf])))
                                extra_events.append({"fam": f"522D_WFIB_LIQ_{side[0].upper()}", "sub": "ALL", "sym": sym, "ts": int(ts5[k0]), "ru": ru, "rs": rs, "rw": rw})
                                if tr_ok:
                                    extra_events.append({"fam": f"522D_WFIB_LIQ_{side[0].upper()}", "sub": "TREND", "sym": sym, "ts": int(ts5[k0]), "ru": ru, "rs": rs, "rw": rw})
                                skip_wf[side] = conf + 2

                # (3) 2 x 5m consecutive BOS confirmation after LiqZ>2.0 + Wick>=0.40
                if i >= skip_b2[side] and np.isfinite(zcur) and zcur > 2.0 and ((upw30[i] >= 0.40) if is_s else (dnw30[i] >= 0.40)):
                    k_st = idx5_map.get(int(ts30[i]) + 1800)
                    if k_st is not None and k_st < len(ts5) - 60:
                        k_b2 = -1; hi_b = hi30[i]; lo_b = lo30[i]
                        for kk in range(k_st + 1, min(len(ts5) - 6, k_st + 48)):
                            hi_b = max(hi_b, hi5[kk]); lo_b = min(lo_b, lo5[kk])
                            if is_s and cl5[kk - 1] < lo30[i] and cl5[kk] < lo30[i]:
                                k_b2 = kk + 1; break
                            if (not is_s) and cl5[kk - 1] > hi30[i] and cl5[kk] > hi30[i]:
                                k_b2 = kk + 1; break
                        if k_b2 >= 0:
                            ep = op5[k_b2]; at = atr30[i]
                            d_s = ((hi_b + 0.25 * at) - ep) if is_s else (ep - (lo_b - 0.25 * at))
                            sl2 = ep + (max(2.0 * at, min(4.5 * at, d_s)) if is_s else -max(2.0 * at, min(4.5 * at, d_s)))
                            sl3 = ep + (max(3.0 * at, d_s) if is_s else -max(3.0 * at, d_s))
                            ru, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k_b2, side, sl2, mode="USER_TRAIL")
                            rs, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k_b2, side, sl2, mode="STRICT_2R")
                            rw, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k_b2, side, sl3, mode="USER_TRAIL")
                            tr_ok = bool(np.isfinite(e233[i]) and ((ep < e233[i]) if is_s else (ep > e233[i])))
                            extra_events.append({"fam": f"522D_2X5M_WICK40_{side[0].upper()}", "sub": "ALL", "sym": sym, "ts": int(ts5[k_b2]), "ru": ru, "rs": rs, "rw": rw})
                            if tr_ok:
                                extra_events.append({"fam": f"522D_2X5M_WICK40_{side[0].upper()}", "sub": "TREND", "sym": sym, "ts": int(ts5[k_b2]), "ru": ru, "rs": rs, "rw": rw})
                            skip_b2[side] = i + 4

    # Map structural features back onto reversal_events_22a_522d.parquet (strictly causal at ts_spk!)
    wf_p_dist = np.full(len(df), np.nan)
    wf_sw = np.zeros(len(df), dtype=int)
    pdh_sw = np.zeros(len(df), dtype=int)
    atrp_arr = np.full(len(df), np.nan)
    vr8_arr = np.full(len(df), np.nan)
    kurt_arr = np.full(len(df), np.nan)
    wf_r1_dist = np.full(len(df), np.nan)
    k0_5m_arr = np.full(len(df), -1, dtype=np.int64)
    atr30_arr = np.full(len(df), np.nan)
    hi_spk_arr = np.full(len(df), np.nan)
    lo_spk_arr = np.full(len(df), np.nan)

    for r_i, row in df.iterrows():
        sym = str(row["sym"])
        ak = asset_lookup[sym]
        ix = ak["ts30_map"].get(int(row["ts_spk"]))
        if ix is not None:
            at = ak["atr30"][ix]
            atr30_arr[r_i] = at
            hi_spk_arr[r_i] = ak["hi30"][ix]
            lo_spk_arr[r_i] = ak["lo30"][ix]
            atrp_arr[r_i] = ak["atrp60"][ix]
            vr8_arr[r_i] = ak["vr8"][ix]
            kurt_arr[r_i] = ak["kurt48"][ix]
            is_s = row["side"] == "short"
            if at > 0 and np.isfinite(ak["w_p"][ix]):
                wf_p_dist[r_i] = ((ak["cl30"][ix] - ak["w_p"][ix]) / at) * (1.0 if is_s else -1.0)
                lvl_hi = ak["w_r1"][ix] if is_s else ak["w_s1"][ix]
                wf_r1_dist[r_i] = ((ak["cl30"][ix] - lvl_hi) / at) * (1.0 if is_s else -1.0)
                if is_s:
                    wf_sw[r_i] = int((ak["hi30"][ix] >= ak["w_p"][ix] and ak["cl30"][ix] < ak["w_p"][ix]) or (ak["hi30"][ix] >= ak["w_r1"][ix] and ak["cl30"][ix] < ak["w_r1"][ix]))
                    pdh_sw[r_i] = int(np.isfinite(ak["pdh"][ix]) and ak["hi30"][ix] >= ak["pdh"][ix] and ak["cl30"][ix] < ak["pdh"][ix])
                else:
                    wf_sw[r_i] = int((ak["lo30"][ix] <= ak["w_p"][ix] and ak["cl30"][ix] > ak["w_p"][ix]) or (ak["lo30"][ix] <= ak["w_s1"][ix] and ak["cl30"][ix] > ak["w_s1"][ix]))
                    pdh_sw[r_i] = int(np.isfinite(ak["pdl"][ix]) and ak["lo30"][ix] <= ak["pdl"][ix] and ak["cl30"][ix] > ak["pdl"][ix])
        k5 = cache5[sym]["idx5"].get(int(row["ts_entry"]))
        if k5 is not None:
            k0_5m_arr[r_i] = k5

    df["wf_p_dist"] = wf_p_dist; df["wf_r1_dist"] = wf_r1_dist
    df["wf_sw"] = wf_sw; df["pdh_sw"] = pdh_sw
    df["atrp60"] = atrp_arr; df["vr8"] = vr8_arr; df["kurt48"] = kurt_arr
    df["k0_5m"] = k0_5m_arr; df["atr30_s"] = atr30_arr
    df["hi_spk"] = hi_spk_arr; df["lo_spk"] = lo_spk_arr

    return df, {"cache5": cache5, "extra_df": pd.DataFrame(extra_events)}


def stage_e_105d_5m_crossaudit(cache5: dict[str, dict[str, Any]]) -> None:
    """Re-test the 3 winning 105D rules (`WFIB_R1P_LIQ_PREM`, `SPOTPERP_LIQ_REV`, `2ND_CANDLE_ENGULF_S`) using STRICT 5m intrabar SL-first execution on overlapping BF_5M assets."""
    print("\n=== STAGE E: 5M-EXACT CROSS-AUDIT OF TOP 105D RULES (OVERLAP ASSETS x SL-FIRST 5M BARS) ===", flush=True)
    _, _, _, mkt_imb24 = build_btc_regime(CG_DIR)
    recs = []
    for sym, c5 in sorted(cache5.items()):
        cp = CTX_DIR / f"{sym}_ctx_m30.parquet"
        if not cp.exists():
            continue
        c = pd.read_parquet(cp).sort_values("ts").drop_duplicates("ts")
        l = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet", columns=["ts", "short_liq_usd", "long_liq_usd"]).sort_values("ts").drop_duplicates("ts")
        m = c.merge(l, on="ts", how="inner")
        sf = SD_DIR / f"{sym}_m30.parquet"
        has_sd = sf.exists()
        if has_sd:
            m = m.merge(pd.read_parquet(sf, columns=["ts", "spot_delta_usd"]).sort_values("ts").drop_duplicates("ts"), on="ts", how="left")
        else:
            m["spot_delta_usd"] = np.nan
        m = m.sort_values("ts").reset_index(drop=True)
        ts = m["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [m[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        slq, prem, fd, sd_usd = m["short_liq_usd"].to_numpy(float), m["prem_close_bp"].to_numpy(float), m["fut_delta_usd"].to_numpy(float), m["spot_delta_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288)
        h4_b = ts // 14400
        hg = pd.DataFrame({"hb": h4_b, "cl": cl}).groupby("hb", as_index=False)["cl"].last().sort_values("hb")
        emap = dict(zip(hg["hb"].to_numpy(np.int64), compute_ema(hg["cl"].to_numpy(float), 233)))
        e233 = np.array([emap.get(int(b) - 1, np.nan) for b in h4_b], float)
        w_r1, w_p, w_s1, _ = compute_weekly_fib_p(ts, hi, lo, cl)
        fd4h = pd.Series(fd).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(sd_usd).rolling(8, min_periods=4).sum().to_numpy() if has_sd else np.full(len(m), np.nan)
        rng = np.maximum(1e-12, hi - lo); be = np.abs(cl - op) / rng
        s_qv = pd.Series(np.log1p(np.maximum(0.0, qv)))
        vz = ((s_qv - s_qv.rolling(48, min_periods=24).mean().shift(1)) / s_qv.rolling(48, min_periods=24).std().shift(1).clip(lower=0.15)).to_numpy(float)

        cands = [
            ("5M_105D_WFIB_R1P_LIQ_PREM", lambda i: ((np.isfinite(w_p[i]) and hi[i] >= w_p[i] and cl[i] < w_p[i]) or (np.isfinite(w_r1[i]) and hi[i] >= w_r1[i] and cl[i] < w_r1[i])) and np.isfinite(sz[i]) and sz[i] > 1.5 and (prem[i] < -3.0 or cl[i] < e233[i])),
            ("5M_105D_SPOTPERP_LIQ_REV", lambda i: has_sd and np.isfinite(sz[i]) and sz[i] > 1.75 and fd4h[i] > 0 and sd4h[i] < 0 and prem[i] < 0.0),
            ("5M_105D_2ND_CANDLE_ENGULF_S", lambda i: i > 290 and np.isfinite(sz[i - 1]) and sz[i - 1] > 1.75 and cl[i] < op[i - 1] and cl[i] < lo[i - 1] and be[i] >= 0.55 and fd[i] < 0 and cl[i] < e233[i]),
        ]
        op5, hi5, lo5, cl5, ts5, idx5 = c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], c5["idx5"]
        for rname, pfn in cands:
            skip = -1
            for i in range(300, len(m) - 16):
                if i < skip or not pfn(i): continue
                if "2ND_CANDLE" in rname:
                    conf = i; hi_e = max(hi[i - 1], hi[i])
                else:
                    conf = -1; hi_e = hi[i]
                    for j in range(i + 1, min(len(m) - 4, i + 13)):
                        hi_e = max(hi_e, hi[j])
                        if cl[j] < lo[i] and (not np.isfinite(vz[j]) or vz[j] >= -0.5):
                            conf = j; break
                if conf < 0 or not (atr[conf] > 0): continue
                k0 = idx5.get(int(ts[conf]) + 1800)
                if k0 is None or k0 >= len(ts5) - 10: continue
                ep = float(op5[k0]); at = float(atr[conf])
                d_s = max(2.0 * at, min(4.5 * at, (hi_e + 0.25 * at) - ep))
                sl2 = ep + d_s
                sl3 = ep + max(3.0 * at, (hi_e + 0.25 * at) - ep)
                ru, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "short", sl2, mode="USER_TRAIL")
                rs, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "short", sl2, mode="STRICT_2R")
                ru20, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "short", sl2, mode="USER_TRAIL", rt_bp=20.0)
                rw, _, _, _ = sim_5m_exit(op5, hi5, lo5, cl5, ts5, at, k0, "short", sl3, mode="USER_TRAIL")
                recs.append({"rule": rname, "sym": sym, "ts": int(ts5[k0]), "ru": ru, "rs": rs, "ru20": ru20, "rw": rw})
                skip = conf + 2

    rdf = pd.DataFrame(recs)
    for rname, grp in rdf.groupby("rule"):
        for sp_lbl, sub in [("ALL", grp), ("IS", grp[grp["ts"] < TS_105_SPLIT]), ("OOS", grp[grp["ts"] >= TS_105_SPLIT + PURGE])]:
            if len(sub) < 5: continue
            print(stat_str(sub["ru"].to_numpy(float), sub["rs"].to_numpy(float), label=f"{rname} [{sp_lbl}]")
                  + f" | 20bp={sub['ru20'].mean():+.3f} W3={100*(sub['rw']>0).mean():4.1f}%")


def stage_d_sl_tp_pareto(df: pd.DataFrame, cache5: dict[str, dict[str, Any]], masks: list[tuple[str, pd.Series]]) -> None:
    """Exhaustive (SL_ATR_min x Exit_Mode) Pareto frontier on 5m-exact data across VAL & untouched FINAL_OOS."""
    print("\n=== STAGE D: 5M-EXACT (SL_ATR_WIDTH x EXIT_RULE) PARETO FRONTIER (VAL vs UNTOUCHED FINAL_OOS) ===", flush=True)
    sl_mults = [1.5, 2.0, 3.0, 4.0]
    exit_modes = ["USER_TRAIL", "USER_TP2_L15", "STRICT_2R", "STRICT_15R"]

    for lbl, cond in masks:
        sub_all = df[cond & (df["k0_5m"] >= 0) & (df["atr30_s"] > 0)].copy()
        for sp_name, sp_sub in [
            ("VAL", sub_all[(sub_all["ts_entry"] >= TS_VAL + PURGE) & (sub_all["ts_entry"] < TS_OOS)]),
            ("FINAL_OOS", sub_all[sub_all["ts_entry"] >= TS_OOS + PURGE]),
        ]:
            if len(sp_sub) < 15:
                continue
            print(f"\n--- {lbl} [{sp_name}: n={len(sp_sub)}] ---")
            for slm in sl_mults:
                row_strs = []
                for em in exit_modes:
                    vals = []
                    for _, ev in sp_sub.iterrows():
                        c5 = cache5[str(ev["sym"])]
                        k0 = int(ev["k0_5m"]); at = float(ev["atr30_s"])
                        ep = float(c5["op5"][k0]); side = str(ev["side"]); is_s = side == "short"
                        # Pure structural stop clamped to [slm*at, max(slm*at, 6.0*at)]
                        if slm <= 1.5:
                            dist = max(1.5 * at, min(2.5 * at, ((ev["hi_spk"] + 0.15 * at) - ep) if is_s else (ep - (ev["lo_spk"] - 0.15 * at))))
                        else:
                            raw_d = ((ev["hi_spk"] + 0.25 * at) - ep) if is_s else (ep - (ev["lo_spk"] - 0.25 * at))
                            dist = max(slm * at, min(max(slm + 1.5, 4.5) * at, raw_d))
                        sl0 = ep + dist if is_s else ep - dist
                        r_val, _, _, _ = sim_5m_exit(c5["op5"], c5["hi5"], c5["lo5"], c5["cl5"], c5["ts5"], at, k0, side, sl0, mode=em)
                        if np.isfinite(r_val):
                            vals.append(r_val)
                    a = np.array(vals, float)
                    gw = a[a > 0].sum(); gl = abs(a[a < 0].sum())
                    pf = gw / gl if gl > 1e-9 else (99.0 if gw > 0 else 0.0)
                    row_strs.append(f"{em[:7]:7s}:WR={100*(a>0).mean():4.1f}%,avg={a.mean():+.3f},PF={pf:4.2f}")
                print(f"  SL>={slm:.1f}A | " + " | ".join(row_strs))

            # Also check 1:1 (TP=1R, SL=-1R) vs Asymmetric High-WR Inverse 0.5R TP just to prove barrier frontier!
            vals_1r = []; vals_05r = []
            for _, ev in sp_sub.iterrows():
                c5 = cache5[str(ev["sym"])]
                k0 = int(ev["k0_5m"]); at = float(ev["atr30_s"]); ep = float(c5["op5"][k0]); side = str(ev["side"]); is_s = side == "short"
                dist = max(3.0 * at, ((ev["hi_spk"] + 0.25 * at) - ep) if is_s else (ep - (ev["lo_spk"] - 0.25 * at)))
                sl0 = ep + dist if is_s else ep - dist
                # Custom inline 1:1 and 0.5:1 checks on 5m exact SL-first
                sgn = -1.0 if is_s else 1.0
                cost_r = (0.001 * ep) / dist
                for target_r, store in [(1.0, vals_1r), (0.5, vals_05r)]:
                    tp_px = ep + sgn * target_r * dist
                    res = np.nan
                    for k in range(k0, min(len(c5["ts5"]), k0 + 1440)):
                        bh, bl = float(c5["hi5"][k]), float(c5["lo5"][k])
                        if (bh >= sl0) if is_s else (bl <= sl0):
                            res = -1.0 - 0.10 - cost_r; break
                        if (bl <= tp_px) if is_s else (bh >= tp_px):
                            res = target_r - cost_r; break
                    if np.isnan(res):
                        lk = min(len(c5["ts5"]) - 1, k0 + 1439)
                        res = ((float(c5["cl5"][lk]) - ep) * sgn) / dist - cost_r
                    store.append(res)
            a1 = np.array(vals_1r, float); a05 = np.array(vals_05r, float)
            pf1 = a1[a1 > 0].sum() / max(1e-9, abs(a1[a1 < 0].sum()))
            pf05 = a05[a05 > 0].sum() / max(1e-9, abs(a05[a05 < 0].sum()))
            print(f"  FIXED_TP (SL>=3.0A) | 1.0R: WR={100*(a1>0).mean():4.1f}% avg={a1.mean():+.3f}R PF={pf1:4.2f} | 0.5R: WR={100*(a05>0).mean():4.1f}% avg={a05.mean():+.3f}R PF={pf05:4.2f}")


def main() -> None:
    t0 = time.time()
    raw = pd.read_parquet(PARQUET)
    df = compute_strict_causal_waves(raw)
    df, aux = enrich_522d_structural_features(df)
    cache5 = aux["cache5"]; extra_df = aux["extra_df"]

    # Add causal interaction cols (ZERO leakage!)
    df["conf_flip_s"] = np.where(df["side"] == "short", -df["conf_d_imb"], df["conf_d_imb"])
    df["vwap_ext"] = np.where(df["side"] == "short", df["hi_vwz"], -df["lo_vwz"])
    df["smart_opp"] = -df["smart_div4"]
    df["is_pin"] = (df["spk_wick"] >= 0.45).astype(int)
    df["is_fullbody"] = ((df["spk_body_eff"] >= 0.60) & (df["spk_rev_color"] == 1)).astype(int)
    df["is_climax"] = ((df["spk_rng_atr"] >= 2.0) & (df["spk_rev_color"] == 1)).astype(int)
    df["is_absorb_doji"] = ((df["spk_body_eff"] <= 0.25) & (df["vol_z"] >= 1.5)).astype(int)

    is_df = df[df["ts_entry"] < TS_VAL]
    va_df = df[(df["ts_entry"] >= TS_VAL + PURGE) & (df["ts_entry"] < TS_OOS)]
    oo_df = df[df["ts_entry"] >= TS_OOS + PURGE]

    print(f"\nLoaded {len(df)} causal events ({len(is_df)} IS | {len(va_df)} VAL | {len(oo_df)} OOS) in {time.time()-t0:.1f}s", flush=True)

    # STAGE A: CAUSAL WAVE CONSENSUS & BTC CONFIRMATION
    print("\n=== STAGE A: STRICT CAUSAL WAVE CONSENSUS & BTC REVERSAL SYNC (NO FUTURE LEAKAGE!) ===", flush=True)
    for btf in ("30m", "5m"):
        for sd in ("short", "long"):
            for sp_n, sp in [("IS", is_df), ("VAL", va_df), ("FINAL_OOS", oo_df)]:
                sub = sp[(sp["bos_tf"] == btf) & (sp["side"] == sd)]
                w1 = sub[sub["c_wave_ent2h"] == 1]
                w3 = sub[sub["c_wave_ent2h"] >= 3]
                w6 = sub[sub["c_wave_ent2h"] >= 6]
                btc1 = sub[sub["btc_same_2h"] == 1]
                print(f"  {btf:3s} {sd:5s} [{sp_n:9s}] | Solo(w=1) n={len(w1):4d} WR={100*(w1['r_utr']>0).mean():4.1f}%(avg={w1['r_utr'].mean():+.3f})"
                      f" | Wave>=3 n={len(w3):4d} WR={100*(w3['r_utr']>0).mean():4.1f}%(avg={w3['r_utr'].mean():+.3f})"
                      f" | Wave>=6 n={len(w6):4d} WR={100*(w6['r_utr']>0).mean():4.1f}%(avg={w6['r_utr'].mean():+.3f})"
                      f" | BTC_2h n={len(btc1):4d} WR={100*(btc1['r_utr']>0).mean():4.1f}%(avg={btc1['r_utr'].mean():+.3f})")

    # STAGE B: NEW 522D FEATURES (2C ENGULF, WFIB, 2x5M BOS) + CANDLE TAXONOMY
    print("\n=== STAGE B1: 522D NEW STRUCTURAL ENTRIES (5M EXACT: 2C_ENGULF, WFIB_LIQ, 2x5M BOS) ===", flush=True)
    for (fam, sb), grp in extra_df.groupby(["fam", "sub"]):
        for sp_n, mask in [
            ("IS", grp["ts"] < TS_VAL),
            ("VAL", (grp["ts"] >= TS_VAL + PURGE) & (grp["ts"] < TS_OOS)),
            ("FINAL_OOS", grp["ts"] >= TS_OOS + PURGE),
        ]:
            s = grp[mask]
            if len(s) < 10: continue
            print(stat_str(s["ru"].to_numpy(float), s["rs"].to_numpy(float), label=f"{fam}({sb}) [{sp_n}]")
                  + f" | W3={100*(s['rw']>0).mean():4.1f}%")

    print("\n=== STAGE B2: REVERSAL CANDLE TAXONOMY & NEW STRUCTURAL PROXIES (30M SHORTS & LONGS: IS -> VAL -> FINAL_OOS) ===", flush=True)
    tax_rules = [
        ("WFIB_SWEEP (Weekly P/R1/S1)", lambda x: x["wf_sw"] == 1),
        ("PDH_PDL_SWEEP", lambda x: x["pdh_sw"] == 1),
        ("PIN_WICK>=0.50 + REV_COLOR", lambda x: (x["spk_wick"] >= 0.50) & (x["spk_rev_color"] == 1)),
        ("FULL_BODY_REV (BE>=0.60 + REV)", lambda x: x["is_fullbody"] == 1),
        ("CLIMAX_RANGE>=2ATR + REV", lambda x: x["is_climax"] == 1),
        ("ABSORB_DOJI (BE<=0.25 + VZ>=1.5)", lambda x: x["is_absorb_doji"] == 1),
        ("ANTI_PERSIST_MR (VR8<0.75 + WICK>=0.4)", lambda x: (x["vr8"] < 0.75) & (x["spk_wick"] >= 0.40)),
        ("COMPRESSED_EXP (ATRp<=0.25 + E233)", lambda x: (x["atrp60"] <= 0.25) & (((x["side"]=="short")&(x["d_e233"]<0))|((x["side"]=="long")&(x["d_e233"]>0)))),
        ("SHORT_TREND_WFIB_R1P", lambda x: (x["side"]=="short") & (x["d_e233"]<0) & (x["wf_sw"]==1)),
        ("SHORT_TREND_ALL_STACK (E233<0,VZ>=1.5,VW>=1.1,F>=0,MKT<=0.2,FLIP>=0.05)",
         lambda x: (x["side"]=="short")&(x["d_e233"]<0)&(x["vol_z"]>=1.5)&(x["vwap_ext"]>=1.1)&((x["fund_bp"].isna())|(x["fund_bp"]>=0))&(x["mkt_imb24"]<=0.2)&(x["conf_flip_s"]>=0.05)),
    ]
    for sd in ("short", "long"):
        for nm, fn in tax_rules:
            if nm.startswith("SHORT_") and sd == "long":
                continue
            for sp_n, sp in [("IS", is_df), ("VAL", va_df), ("FINAL_OOS", oo_df)]:
                sub = sp[(sp["bos_tf"] == "30m") & (sp["side"] == sd) & fn(sp)]
                if len(sub) < 10: continue
                print(stat_str(sub["r_utr"].to_numpy(float), sub["r_s2r"].to_numpy(float), label=f"{sd.upper()} {nm[:26]} [{sp_n}]"))

    # STAGE C: PURE CAUSAL ML REFIT (ZERO spk_2h LEAKAGE!)
    print("\n=== STAGE C: LEAKAGE-FREE CAUSAL ML CEILING (FIT IS -> RANK THRESHOLDS VAL -> AUDIT FINAL_OOS) ===", flush=True)
    feat_cols = [
        "liq_z", "opp_liq_z", "s_vs_l", "ex_cnt", "vol_z", "d_e233", "rsi",
        "vwap_z_spk", "hi_vwz", "lo_vwz", "spk_wick", "spk_body_eff", "spk_clv",
        "spk_rev_color", "spk_rng_atr", "sweep24", "sweep12", "new_ext24", "new_ext48",
        "ret4", "ret16", "ret48", "fund_bp", "d_imb_spk", "cvd_div12", "cvd_div24",
        "cvd_div48", "intra_cvd_div", "cvd_z24_15", "poc_trapped", "fp_any", "fp_div",
        "fp_abs", "fp_trap", "fp_imb_rev", "vpin_rk", "avg_sz_rk", "oi_chg1", "oi_chg4",
        "oi_chg8", "top_ls", "glob_ls", "tkr_ls", "smart_div4", "btc_r30", "btc_r4h",
        "btc_de233", "mkt_imb24", "bos_bars", "risk_pct", "cost_r", "conf_d_imb",
        "conf_oi1", "conf_tkr", "conf_be", "conf_r0b",
        # Strictly causal additions (ZERO spk_2h future bin!):
        "c_wave_spk2h", "c_wave_ent2h", "c_wave_net2h", "btc_same_2h",
        "wf_p_dist", "wf_r1_dist", "wf_sw", "pdh_sw", "atrp60", "vr8", "kurt48",
    ]
    df["ml_p_short30"] = np.nan
    for btf in ("30m", "5m"):
        for sd in ("short", "long"):
            tr = is_df[(is_df["bos_tf"] == btf) & (is_df["side"] == sd)].dropna(subset=["r_utr", "r_s2r"])
            va = va_df[(va_df["bos_tf"] == btf) & (va_df["side"] == sd)].dropna(subset=["r_utr", "r_s2r"])
            oo = oo_df[(oo_df["bos_tf"] == btf) & (oo_df["side"] == sd)].dropna(subset=["r_utr", "r_s2r"])
            y_tr = (tr["r_utr"].to_numpy(float) > 0).astype(int)
            X_tr, X_va, X_oo = tr[feat_cols].to_numpy(float), va[feat_cols].to_numpy(float), oo[feat_cols].to_numpy(float)

            for mname, mdl in [
                ("LogReg_L2", make_pipeline(SimpleImputer(strategy="median"), RobustScaler(), LogisticRegression(C=0.03, max_iter=500))),
                ("HGBDT_d3", HistGradientBoostingClassifier(max_depth=3, min_samples_leaf=100, max_iter=120, learning_rate=0.035, l2_regularization=8.0, random_state=42)),
                ("ExtraT_d4", make_pipeline(SimpleImputer(strategy="median"), ExtraTreesClassifier(n_estimators=250, max_depth=4, min_samples_leaf=80, random_state=42, n_jobs=-1))),
            ]:
                mdl.fit(X_tr, y_tr)
                p_va = mdl.predict_proba(X_va)[:, 1]
                p_oo = mdl.predict_proba(X_oo)[:, 1]
                ic_v = float(spearmanr(p_va, va["r_utr"].to_numpy(float)).statistic)
                ic_o = float(spearmanr(p_oo, oo["r_utr"].to_numpy(float)).statistic)
                print(f"  {btf:3s} {sd:5s} {mname:9s} | VAL IC={ic_v:+.4f} | OOS IC={ic_o:+.4f}")
                if mname == "ExtraT_d4":
                    for pct in (80, 90, 95, 98, 99):
                        thr = float(np.percentile(p_va, pct))
                        sv = va[p_va >= thr]; so = oo[p_oo >= thr]
                        uv = sv["r_utr"].to_numpy(float); uo = so["r_utr"].to_numpy(float)
                        s2o = so["r_s2r"].to_numpy(float); o20 = so["r_utr20"].to_numpy(float)
                        pf_o = uo[uo > 0].sum() / max(1e-9, abs(uo[uo < 0].sum())) if len(uo) else 0.0
                        print(f"    Top {100-pct:2d}% (thr={thr:.3f}) -> VAL n={len(uv):4d} WR={100*(uv>0).mean():4.1f}% avg={uv.mean():+.3f}"
                              f" | OOS n={len(uo):4d} WR={100*(uo>0).mean():4.1f}%(2R:{100*(s2o>0).mean():4.1f}%) avg={uo.mean():+.3f} PF={pf_o:4.2f} tot={uo.sum():+5.1f} 20bp={o20.mean():+.3f}")
                    if btf == "30m" and sd == "short":
                        df.loc[va.index, "ml_p_short30"] = p_va
                        df.loc[oo.index, "ml_p_short30"] = p_oo

    # STAGE D: FULL PARETO FRONTIER (SL WIDTH x EXIT MODE) ON TOP CANDIDATES
    thr80_va = float(np.nanpercentile(df.loc[va_df.index, "ml_p_short30"].dropna(), 80))
    thr90_va = float(np.nanpercentile(df.loc[va_df.index, "ml_p_short30"].dropna(), 90))
    masks = [
        ("30M SHORT BASELINE", (df["bos_tf"] == "30m") & (df["side"] == "short")),
        ("30M SHORT TREND_STACK", (df["bos_tf"] == "30m") & (df["side"] == "short") & (df["d_e233"] < 0) & (df["vol_z"] >= 1.5) & (df["vwap_ext"] >= 1.1) & ((df["fund_bp"].isna()) | (df["fund_bp"] >= 0))),
        ("30M SHORT CAUSAL ExtraT TOP-20%", df["ml_p_short30"] >= thr80_va),
        ("30M SHORT CAUSAL ExtraT TOP-10%", df["ml_p_short30"] >= thr90_va),
        ("30M LONG UPTREND_PULLBACK", (df["bos_tf"] == "30m") & (df["side"] == "long") & (df["d_e233"] > 0.5) & (df["btc_de233"] > 0) & (df["rsi"] > 52) & (df["oi_chg4"] > 0)),
    ]
    stage_d_sl_tp_pareto(df, cache5, masks)

    # STAGE E: 5M-EXACT CROSS-AUDIT OF 105D RULES
    stage_e_105d_5m_crossaudit(cache5)


if __name__ == "__main__":
    main()

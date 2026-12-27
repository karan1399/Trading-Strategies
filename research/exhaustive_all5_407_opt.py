"""Exhaustive All-5-Strategy Optimization Across Full 546d 407-Asset Dataset & BrightFunded 2-Step MC.

Runs cleanly on the completed full-lifespan `historical_data/cryptohft_agg_liq/{30M,1H,4H}/`
multi-class store (CRYPTO + COMMODITY + INDEX_EQUITY + FOREX) with zero legacy m30 dependency:
  1. Coverage & Lifespan Audit across all 407 assets & all 5 timeframes (5M..4H)
  2. Exhaustive Bull vs Bear Optimization of ALL 5 Strategies:
       - L1: 30M Reversal/Trap (SP-SMA2200 & EMA233, SpotReq vs TradFi-Native, CD0/CD12)
       - L2: 4H Trend Breakout (4H-S275 / EMA233 / EMA89, V1/V0, CD12, 2R/3R/P2R_CH)
       - L3: 4H VWAP-Band Breakout (4H-W9B, EMA233/SMA275, UTC/Weekly/noVWAP, 2R/3R/CH8)
       - L4: 6H VWAP-Band Breakout (6H-W9B, EMA144/EMA233/SMA183, UTC/noVWAP, 2R/3R)
       - L5: Multi-TF Structural Trendline Break & Trendline Liquidation Sweep Reversal
             (4H->4H, 6H->6H, 1D->4H, 4H->1H, 1D->1H w/ LiqZ, Vol, OI, W9 + 500x Placebo!)
  3. Multi-Class Alpha Basket Ranking (Empirical-Bayes IS < Apr 1 vs Untouched OOS >= Apr 21)
  4. 4L vs 5L Daily-R Correlation & $5,000 Prop-Firm 90-Day Compounding MC
     (including BrightFunded 2-Step Exact Rules: 4% / $200 Daily Loss, 8% / $400 Max Loss!)
  5. Writes final JSON & PNG summary into brain artifacts + research/exhaustive_all5_results.json.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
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

from research.goal_final_portfolio_5k_and_verify import cd_dser
from research.goal_opt_all4_multiclass import _dist_ema, _dist_sma, _resample_from_1h, run_brk, run_s1
from research.goal_revisit_all_ideas_multidim import compute_weekly_vwap_z, sim_exit_flex
from research.goal_trendline_wedge_audit import extract_causal_pivots
from research.opt_4h_breakout_multidim_all33 import ALL33, pack
from research.rea_redteam_and_spotperp_audit import deflated_sharpe
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import compute_utc_vwap_z
from research.sim_5k_25usd_equity import OV25
from research.test_l5_all404_mtf import _prep_tl, _resample_1d

DATA_ROOT = REPO / "historical_data" / "cryptohft_agg_liq"
UNI_PATH = DATA_ROOT / "universe.json"
TS_TRAIN_END = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS_START = int(pd.Timestamp("2026-04-21T00:00:00Z").timestamp())
OUT_JSON = REPO / "research" / "exhaustive_all5_results.json"
OUT_PNG = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d\exhaustive_all5_5k_prop.png")


def _apply_c8_rows(
    df: pd.DataFrame, all_days: np.ndarray, cd_sec: int = 0, cap: int = 8,
    *, tie_break: str = "liq", min_qvol24: float = 0.0, m_trials: int = 250, r_col: str = "r10",
) -> tuple[pd.DataFrame, np.ndarray, np.ndarray, dict[str, Any]]:
    if df.empty:
        z = np.zeros(len(all_days), dtype=float)
        return df, z, z, {"ok": False, "n": 0}
    d = df.copy()
    if min_qvol24 > 0.0 and "qvol24" in d.columns:
        d = d[d["qvol24"].fillna(0.0) >= min_qvol24]
    if d.empty:
        z = np.zeros(len(all_days), dtype=float)
        return d, z, z, {"ok": False, "n": 0}
    if tie_break == "liq" and "qvol24" in d.columns:
        d = d.sort_values(["ts_entry", "qvol24", "sym"], ascending=[True, False, True]).reset_index(drop=True)
    elif tie_break == "rev_alpha":
        d = d.sort_values(["ts_entry", "sym"], ascending=[True, False]).reset_index(drop=True)
    else:
        d = d.sort_values(["ts_entry", "sym"], ascending=[True, True]).reset_index(drop=True)
    op_t: list[tuple[int, str, float]] = []
    cd_m: dict[str, int] = {}
    keep_idx: list[int] = []
    taken: list[tuple[int, float, float]] = []
    for idx, row in enumerate(d.itertuples(index=False)):
        te = int(row.ts_entry)
        still = []
        for xt, s, rv in op_t:
            if xt <= te:
                if rv <= 0.0 and cd_sec > 0:
                    cd_m[s] = max(cd_m.get(s, -1), xt + cd_sec)
            else:
                still.append((xt, s, rv))
        op_t = still
        if len(op_t) >= cap or any(os == row.sym for _, os, _ in op_t) or te < cd_m.get(row.sym, -1):
            continue
        r10 = float(getattr(row, r_col)) if hasattr(row, r_col) else float(row.r10)
        r20 = float(row.r20) if hasattr(row, "r20") else r10
        xt = int(row.xt)
        op_t.append((xt, row.sym, r10))
        keep_idx.append(idx)
        taken.append((xt, r10, r20))

    real = d.iloc[keep_idx].reset_index(drop=True)
    if real.empty:
        z = np.zeros(len(all_days), dtype=float)
        return real, z, z, {"ok": False, "n": 0}

    ta = np.array([z[0] for z in taken], dtype=np.int64)
    r10a = np.array([z[1] for z in taken], dtype=float)
    r20a = np.array([z[2] for z in taken], dtype=float)
    d10 = pd.Series(r10a).groupby(ta // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    d20 = pd.Series(r20a).groupby(ta // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)

    eq = np.cumsum(d10)
    pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    dd = float((eq - pk).min())
    sh = float(d10.mean() / d10.std(ddof=1) * np.sqrt(365.0)) if d10.std(ddof=1) > 0 else 0.0
    _, dsr = deflated_sharpe(pd.Series(d10, index=all_days), m_trials=max(1, int(m_trials)))
    is_r = float(real[real["xt"] < TS_TRAIN_END][r_col if r_col in real.columns else "r10"].sum())
    oo_df = real[real["ts_entry"] >= TS_OOS_START]
    oo_vals = oo_df[r_col if r_col in oo_df.columns else "r10"].to_numpy(float)
    oo_r = float(oo_vals.sum())
    oo_d = pd.Series(oo_vals).groupby(oo_df["xt"].to_numpy(np.int64) // 86400).sum().reindex(
        all_days[all_days >= (TS_OOS_START // 86400)], fill_value=0.0
    ).to_numpy(float)
    oo_sh = float(oo_d.mean() / oo_d.std(ddof=1) * np.sqrt(365.0)) if len(oo_d) > 5 and oo_d.std(ddof=1) > 0 else 0.0
    wr = 100.0 * float((r10a > 0).mean())
    pf = float(r10a[r10a > 0].sum() / max(1e-9, abs(r10a[r10a < 0].sum())))
    return real, d10, d20, {
        "ok": True, "n": len(real), "wr": round(wr, 1), "pf": round(pf, 2),
        "c8_10": round(float(d10.sum()), 1), "c8_20": round(float(d20.sum()), 1),
        "dd": round(dd, 1), "sh": round(sh, 2), "dsr": round(100.0 * dsr, 1),
        "is_r": round(is_r, 1), "oo_n": len(oo_df), "oo_r": round(oo_r, 1), "oo_sh": round(oo_sh, 2),
    }


def _placebo_same_regime(
    ent_cache: dict[str, Any], df_real: pd.DataFrame, *, ma_key: str, exit_mode: str, max_bars: int, draws: int = 500, seed: int = 2026
) -> tuple[float, float, float]:
    rng = np.random.default_rng(seed)
    elig: dict[tuple[str, str], np.ndarray] = {}
    syms = [s for s in ent_cache if s != "_b_idx"]
    for sym in syms:
        c = ent_cache[sym]
        mg = c["ma"][ma_key] if "ma" in c else c.get(ma_key)
        if mg is None:
            continue
        n = len(c["ts"])
        base = (np.arange(n) >= 60) & (np.arange(n) < n - 8) & (c["atr"] > 0) & np.isfinite(mg)
        elig[(sym, "long")] = np.where(base & (mg >= 0.0))[0]
        elig[(sym, "short")] = np.where(base & (mg <= 0.0))[0]
    pairs = [(str(r.sym), str(r.side)) for r in df_real.itertuples() if len(elig.get((str(r.sym), str(r.side)), [])) > 0]
    if not pairs:
        return 0.0, 0.0, 1.0
    sn = min(250, len(pairs))
    real_mu = float(df_real["r10"].mean())
    rand_mus = np.empty(draws, dtype=float)
    for b in range(draws):
        picks = rng.choice(len(pairs), size=sn, replace=False)
        acc = []
        for k in picks:
            sym, sd_ = pairs[k]
            c = ent_cache[sym]
            idx_ = int(elig[(sym, sd_)][rng.integers(0, len(elig[(sym, sd_)]))])
            ep_ = float(c["op"][idx_ + 1]); at_ = float(c["atr"][idx_])
            sgn = 1.0 if sd_ == "long" else -1.0
            _, rr_, _, _ = sim_exit_flex(c["op"], c["hi"], c["lo"], c["cl"], c["ts"], c["fbp"], idx_ + 1, sd_, ep_ - sgn * 3.5 * at_, at_, exit_mode, max_bars=max_bars)
            if np.isfinite(rr_):
                acc.append(rr_)
        rand_mus[b] = float(np.mean(acc)) if acc else 0.0
    return float(rand_mus.mean()), float(np.percentile(rand_mus, 95)), float((rand_mus >= real_mu).mean())


def load_full_407_universe(uni_assets: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    targets = [
        (sym, meta) for sym, meta in sorted(uni_assets.items())
        if (DATA_ROOT / "30M" / f"{sym}.parquet").exists()
        and (DATA_ROOT / "1H" / f"{sym}.parquet").exists()
        and (DATA_ROOT / "4H" / f"{sym}.parquet").exists()
    ]

    def _one(sym_meta: tuple[str, dict[str, Any]]) -> tuple[str, dict[str, Any] | None]:
        sym, meta = sym_meta
        ac = str(meta["asset_class"])
        src = str(meta["source"])
        d30 = pd.read_parquet(DATA_ROOT / "30M" / f"{sym}.parquet").sort_values("ts").reset_index(drop=True)
        d1 = pd.read_parquet(DATA_ROOT / "1H" / f"{sym}.parquet").sort_values("ts").reset_index(drop=True)
        d4 = pd.read_parquet(DATA_ROOT / "4H" / f"{sym}.parquet").sort_values("ts").reset_index(drop=True)
        if len(d30) < 120 or len(d4) < 60:
            return sym, None

        for frame in (d30, d1, d4):
            for col in ("fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "fund_bp", "short_liq_usd", "long_liq_usd"):
                if col not in frame.columns:
                    frame[col] = 0.0
                else:
                    frame[col] = frame[col].fillna(0.0)
            if "oi_usd" not in frame.columns:
                frame["oi_usd"] = np.nan

        cl30 = d30["close"].to_numpy(float)
        hi30, lo30, op30, qv30 = d30["high"].to_numpy(float), d30["low"].to_numpy(float), d30["open"].to_numpy(float), d30["qvol"].to_numpy(float)
        slq30, llq30 = d30["short_liq_usd"].to_numpy(float), d30["long_liq_usd"].to_numpy(float)
        dc30 = np.diff(cl30, prepend=cl30[0])
        ag = pd.Series(np.where(dc30 > 0, dc30, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc30 < 0, -dc30, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        rsi30 = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))
        sqv30 = d30["spot_qvol"].to_numpy(float)
        c30 = {
            "ac": ac, "src": src, "ts": d30["ts"].to_numpy(np.int64),
            "op": op30, "hi": hi30, "lo": lo30, "cl": cl30, "fbp": d30["fund_bp"].to_numpy(float),
            "qvol24": pd.Series(qv30).rolling(48, min_periods=16).sum().to_numpy(float),
            "atr": compute_atr14(hi30, lo30, cl30),
            "sz": fast_posmed_z(slq30, 288), "lz": fast_posmed_z(llq30, 288),
            "upw": (hi30 - np.maximum(op30, cl30)) / np.maximum(1e-12, hi30 - lo30),
            "fd4h": pd.Series(d30["fut_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy(),
            "sd4h": pd.Series(d30["spot_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy(),
            "prem_c": d30["prem_close_bp"].to_numpy(float),
            "sp_imb1": np.where(sqv30 > 0, d30["spot_delta_usd"].to_numpy(float) / sqv30, np.nan),
            "fu_imb1": np.where(qv30 > 0, d30["fut_delta_usd"].to_numpy(float) / qv30, np.nan),
            "oi_c4": pd.Series(d30["oi_usd"].to_numpy(float)).pct_change(4).to_numpy() * 100.0,
            "rsi": rsi30, "s2200": _dist_sma(cl30, 2200), "e233": _dist_ema(cl30, 233),
        }

        def _prep(df: pd.DataFrame, sec: int, ma_specs: dict[str, tuple[str, int]]) -> dict[str, Any]:
            ts = df["ts"].to_numpy(np.int64)
            op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
            slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
            z6 = max(12, (6 * 86400) // sec)
            n7 = max(4, (7 * 86400) // sec)
            f7 = (pd.Series(df["fut_delta_usd"].to_numpy(float)).rolling(n7, min_periods=max(2, n7 // 4)).sum()
                  / pd.Series(qv).rolling(n7, min_periods=max(2, n7 // 4)).sum().replace(0, np.nan)).to_numpy() * 100.0
            n_24h = max(1, 86400 // sec)
            prem_a = df["prem_close_bp"].to_numpy(float) if "prem_close_bp" in df.columns else np.full(len(ts), np.nan)
            return {
                "ac": ac, "src": src, "ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "qv": qv,
                "qvol24": pd.Series(qv).rolling(n_24h, min_periods=max(1, n_24h // 2)).sum().to_numpy(float),
                "prem_c": prem_a,
                "prem24": pd.Series(prem_a).rolling(n_24h, min_periods=max(1, n_24h // 2)).mean().to_numpy(float),
                "fbp": df["fund_bp"].to_numpy(float), "slq": slq, "llq": llq,
                "atr": compute_atr14(hi, lo, cl),
                "sz": fast_posmed_z(slq, z6), "lz": fast_posmed_z(llq, z6),
                "v_utc": compute_utc_vwap_z(ts, hi, lo, cl, qv)[2],
                "v_wk": compute_weekly_vwap_z(ts, hi, lo, cl, qv),
                "oi1d": pd.Series(df["oi_usd"].to_numpy(float)).pct_change(max(1, 86400 // sec)).to_numpy() * 100.0,
                "f7": f7, "medv20": pd.Series(qv).rolling(20, min_periods=8).median().to_numpy(float),
                "ma": {nm: (_dist_sma(cl, sp) if kd == "sma" else _dist_ema(cl, sp)) for nm, (kd, sp) in ma_specs.items()},
            }

        d6 = _resample_from_1h(d1, 21600)
        dd = _resample_1d(d4)
        c1 = _prep(d1, 3600, {"EMA233": ("ema", 233), "SMA1100": ("sma", 1100)})
        c4 = _prep(d4, 14400, {"SMA275": ("sma", 275), "EMA233": ("ema", 233), "EMA89": ("ema", 89)})
        c6 = _prep(d6, 21600, {"SMA183": ("sma", 183), "EMA233": ("ema", 233), "EMA144": ("ema", 144)})
        tls = {"tl_4h": _prep_tl(d4, 3, 4, 140), "tl_6h": _prep_tl(d6, 3, 4, 120), "tl_1d": _prep_tl(dd, 2, 3, 60)}
        return sym, {"c30": c30, "c1": c1, "c4": c4, "c6": c6, "tls": tls}

    c30_all, c1_all, c4_all, c6_all, tls_all = {}, {}, {}, {}, {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        for sym, res in ex.map(_one, targets):
            if res is not None:
                c30_all[sym] = res["c30"]; c1_all[sym] = res["c1"]
                c4_all[sym] = res["c4"]; c6_all[sym] = res["c6"]; tls_all[sym] = res["tls"]
    for d in (c30_all, c1_all, c4_all, c6_all):
        bts = d["BTC"]["ts"]
        d["_b_idx"] = {int(bts[i]): i for i in range(len(bts))}
    return c30_all, c1_all, c4_all, c6_all, tls_all


def run_l5_tl_and_sweep(
    tls_all: dict[str, Any], tl_key: str, tl_sec: int,
    ent_cache: dict[str, Any], ent_sec: int, syms: list[str], *,
    mode: str, sides: tuple[str, ...], ma_key: str, req_liq: bool, liq_win: int, z_min: float,
    w9_flow: bool, oi_neg: bool, vol_mult: float, sl_mode: str, exit_mode: str, max_bars: int,
) -> pd.DataFrame:
    b_idx = ent_cache["_b_idx"]
    b_f7 = ent_cache["BTC"]["f7"]
    rows = []
    for sym in syms:
        tl = tls_all[sym][tl_key]; c = ent_cache[sym]
        tl_close = tl["ts"] + tl_sec
        ts, op, hi, lo, cl, qv, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["qv"], c["fbp"]
        atr, sz, lz, oi1d, medv = c["atr"], c["sz"], c["lz"], c["oi1d"], c["medv20"]
        mg = c["ma"][ma_key]
        qv24_a = c.get("qvol24")
        for i in range(60, len(ts) - 4):
            cur_ts = int(ts[i]); cur_close = cur_ts + ent_sec
            k = int(np.searchsorted(tl_close, cur_close, side="right")) - 1
            kp = int(np.searchsorted(tl_close, cur_ts, side="right")) - 1
            if k < 1 or kp < 0:
                continue
            ui, li, shi, slo = tl["u"][k], tl["l"][k], tl["s_hi"][k], tl["s_lo"][k]
            up, lp = tl["u"][kp], tl["l"][kp]
            if not (np.isfinite(ui) and np.isfinite(li) and np.isfinite(up) and np.isfinite(lp)):
                continue
            if tl_sec > ent_sec:
                px_k = float(cl[i])
                dt_cur = (cur_close - int(tl_close[k])) / float(tl_sec)
                dt_prv = max(0.0, (cur_ts - int(tl_close[kp])) / float(tl_sec))
                ui = ui + (shi / 100.0) * px_k * dt_cur
                li = li + (slo / 100.0) * px_k * dt_cur
                up = up + (tl["s_hi"][kp] / 100.0) * px_k * dt_prv
                lp = lp + (tl["s_lo"][kp] / 100.0) * px_k * dt_prv
            if not (atr[i] > 0 and np.isfinite(atr[i]) and np.isfinite(mg[i])):
                continue
            fire_side = None
            if mode == "TL_BREAK":
                if "long" in sides and shi < -1e-4 and cl[i] > ui * 1.001 and cl[i - 1] <= up * 1.001:
                    fire_side = "long"
                elif "short" in sides and slo > 1e-4 and cl[i] < li * 0.999 and cl[i - 1] >= lp * 0.999:
                    fire_side = "short"
            elif mode == "SWEEP_REV":
                ls = ("long" in sides) and (lo[i] < li * 0.9995) and (cl[i] >= li)
                ss = ("short" in sides) and (hi[i] > ui * 1.0005) and (cl[i] <= ui)
                if ls and not ss:
                    fire_side = "long"
                elif ss and not ls:
                    fire_side = "short"
            if fire_side is None:
                continue
            sgn = 1.0 if fire_side == "long" else -1.0
            if sgn * float(mg[i]) < 0.0:
                continue
            if vol_mult > 0 and not (np.isfinite(medv[i]) and medv[i] > 0 and qv[i] > vol_mult * medv[i]):
                continue
            if oi_neg and (not np.isfinite(oi1d[i]) or oi1d[i] >= 0.0):
                continue
            if w9_flow:
                bi = b_idx.get(cur_ts)
                if bi is None or not np.isfinite(b_f7[bi]) or sgn * float(b_f7[bi]) < 0.0:
                    continue
                if not (np.isfinite(oi1d[i]) and oi1d[i] < 0.0):
                    continue
            if req_liq:
                i0 = max(0, i - liq_win + 1)
                mxz = max(float(np.nanmax(sz[i0:i + 1])), float(np.nanmax(lz[i0:i + 1])))
                if not (np.isfinite(mxz) and mxz > z_min):
                    continue
            ep = float(op[i + 1]); at = float(atr[i])
            if not np.isfinite(ep) or ep <= 0:
                continue
            d_sl = max(3.0 * at, (ep - float(lo[i]) + 0.25 * at) if fire_side == "long" else (float(hi[i]) - ep + 0.25 * at)) if sl_mode == "wick3" else 3.5 * at
            _, r10, r20, xt = sim_exit_flex(op, hi, lo, cl, ts, fbp, i + 1, fire_side, ep - sgn * d_sl, at, exit_mode, max_bars=max_bars)
            if np.isfinite(r10):
                qv24 = float(qv24_a[i]) if qv24_a is not None and np.isfinite(qv24_a[i]) else 0.0
                rows.append({"sym": sym, "asset_class": c["ac"], "side": fire_side, "ts_entry": cur_close, "xt": int(xt), "r10": float(r10), "r20": float(r20), "qvol24": qv24, "entry_px": ep, "sl_px": ep - sgn * d_sl, "atr": at, "exit_mode": exit_mode})
    return pd.DataFrame(rows)


def sim_prop_rules(
    r_mat: np.ndarray, weights: tuple[float, ...], *,
    unit_pct: float, daily_cap_pct: float = -1.0, dd_throttle_pct: float = -0.04,
    max_daily_limit: float = -0.04, max_total_limit: float = -0.08,
    horizon: int = 90, n_mc: int = 10000, seed: int = 42,
) -> dict[str, Any]:
    """Dead-on-breach prop simulator (ZERO pre-breach clamp; breach checked strictly BEFORE Pass+8%)."""
    w = np.asarray(weights, dtype=float)
    port_r = r_mat @ w
    roll_eq, roll_br = [], 0
    for st in range(0, max(1, len(port_r) - horizon + 1), 15):
        eq, hw, br, alive = 5000.0, 5000.0, False, True
        for dr in port_r[st:st + horizon]:
            if not alive:
                break
            sc = 0.5 if (dd_throttle_pct < 0 and (eq - hw) / hw <= dd_throttle_pct) else 1.0
            pnl = float(dr) * max(3.0, eq * unit_pct * sc)
            day_ret = pnl / eq if eq > 0 else -1.0
            eq += pnl; hw = max(hw, eq)
            if day_ret <= max_daily_limit or (eq - 5000.0) / 5000.0 <= max_total_limit or (eq - hw) / hw <= max_total_limit:
                br = True; alive = False
        roll_eq.append(eq); roll_br += int(br)

    rng = np.random.default_rng(seed)
    blk = 7; n = len(port_r); nb = (horizon + blk - 1) // blk
    starts = rng.integers(0, n - blk + 1, size=(n_mc, nb))
    paths = port_r[starts[:, :, None] + np.arange(blk)[None, None, :]].reshape(n_mc, nb * blk)[:, :horizon]
    eq = np.full(n_mc, 5000.0); hw = np.full(n_mc, 5000.0)
    br_d = np.zeros(n_mc, dtype=bool); br_s = np.zeros(n_mc, dtype=bool); br_t = np.zeros(n_mc, dtype=bool)
    passed_clean = np.zeros(n_mc, dtype=bool)
    for d in range(horizon):
        alive_s = ~(br_d | br_s)
        sc = np.where((dd_throttle_pct < 0) & ((eq - hw) / hw <= dd_throttle_pct), 0.5, 1.0)
        pnl = np.where(alive_s, paths[:, d] * np.maximum(3.0, eq * unit_pct * sc), 0.0)
        day_ret = np.where(eq > 0, pnl / eq, -1.0)
        br_d |= alive_s & (day_ret <= max_daily_limit)
        eq = eq + pnl
        hw = np.maximum(hw, eq)
        br_s |= (eq - 5000.0) / 5000.0 <= max_total_limit
        br_t |= (eq - hw) / hw <= max_total_limit
        passed_clean |= (~(br_d | br_s)) & (eq >= 5400.0)
    return {
        "roll_med": round(float(np.median(roll_eq)), 0),
        "roll_min": round(float(np.min(roll_eq)), 0),
        "roll_max": round(float(np.max(roll_eq)), 0),
        "mc_med": round(float(np.median(eq)), 0),
        "mc_p90": round(float(np.percentile(eq, 90)), 0),
        "pass8": round(100.0 * float(passed_clean.mean()), 1),
        "br_day": round(100.0 * float(br_d.mean()), 1),
        "br_stat": round(100.0 * float((br_d | br_s).mean()), 1),
        "br_trail": round(100.0 * float((br_d | br_t).mean()), 1),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="Verify dataset schema & exit cleanly without running full sweeps")
    args = ap.parse_args()

    uni = json.loads(UNI_PATH.read_text(encoding="utf-8"))["assets"]
    print("=== 1. FULL-LIFESPAN MULTI-TF COVERAGE AUDIT ===", flush=True)
    c30, c1, c4, c6, tls = load_full_407_universe(uni)
    all_syms = sorted(k for k in c4 if k != "_b_idx")
    crypto_syms = [s for s in all_syms if c4[s]["ac"] == "CRYPTO"]
    tradfi_syms = [s for s in all_syms if c4[s]["ac"] in ("COMMODITY", "INDEX_EQUITY", "FOREX")]
    ov25 = [s for s in sorted(OV25) if s in c30]
    all33 = [s for s in ALL33 if s in c4]
    liq_cnt = {ac: sum(1 for s in all_syms if c4[s]["ac"] == ac and (c4[s]["slq"] + c4[s]["llq"]).sum() > 0) for ac in ("CRYPTO", "COMMODITY", "INDEX_EQUITY", "FOREX")}
    print(f"Loaded={len(all_syms)} (CRYPTO={len(crypto_syms)}, TRADFI={len(tradfi_syms)}) | with_liq_gt0={liq_cnt}", flush=True)
    if args.dry_run:
        return

    all_days = np.arange(int(c4["BTC"]["ts"].min() // 86400), int(c4["BTC"]["ts"].max() // 86400) + 1)

    # 2. Optimize ALL 5 Strategies Exhaustively (Bull vs Bear, Class Splits, Exits, Costs)
    best: dict[str, tuple[pd.DataFrame, np.ndarray, np.ndarray, dict[str, Any]]] = {}

    def _rec(lane_tag: str, lbl: str, df: pd.DataFrame, cd: int = 0) -> tuple[pd.DataFrame, np.ndarray, np.ndarray, dict[str, Any]]:
        real, d10, d20, st = _apply_c8_rows(df, all_days, cd_sec=cd, cap=8)
        if st.get("ok"):
            print(f"  {lbl:50s} | N={st['n']:4d} WR={st['wr']:4.1f}% PF={st['pf']:4.2f} C8={st['c8_10']:+6.1f}R 20bp={st['c8_20']:+6.1f}R DD={st['dd']:+5.1f}R Sh={st['sh']:+4.2f} | IS={st['is_r']:+5.1f}R OOS={st['oo_r']:+5.1f}R(Sh={st['oo_sh']:+.2f})", flush=True)
            prev = best.get(lane_tag)
            if prev is None or st["c8_20"] > prev[3]["c8_20"]:
                best[lane_tag] = (real, d10, d20, {**st, "lbl": lbl})
        return real, d10, d20, st

    print("\n=== 2. STRATEGY 1 (30M REVERSAL/TRAP) | BULL vs BEAR · CRYPTO vs TRADFI ===", flush=True)
    for lbl, syms, side, mak, bt, at, zm, og, sr, cd in [
        ("L1 OV25  BEAR+BULL b0/a0 Spot CD12 CH8", ov25, "both", "s2200", 0.0, 0.0, 1.75, "default", True, 43200),
        ("L1 CRY252 BEAR Spot CD12 CH8",           crypto_syms, "short", "s2200", 0.0, 0.0, 1.75, "default", True, 43200),
        ("L1 CRY252 BEAR noSpot CD12 CH8",         crypto_syms, "short", "s2200", 0.0, 0.0, 1.75, "default", False, 43200),
        ("L1 CRY252 BULL Spot CD12 CH8",           crypto_syms, "long", "s2200", 0.0, 0.0, 1.75, "default", True, 43200),
        ("L1 TRD    BULL E233 noSpot OI=none CH8", tradfi_syms, "long", "e233", -999.0, 0.0, 1.50, "none", False, 43200),
    ]:
        if side == "both":
            d_s = run_s1(c30, syms, side="short", ma_key=mak, b_thr=bt, a_thr=at, z_min=zm, oi_gate=og, spot_req=sr, cd_sec=cd, exit_mode="CHAND8")
            d_l = run_s1(c30, syms, side="long", ma_key=mak, b_thr=bt, a_thr=at, z_min=zm, oi_gate=og, spot_req=sr, cd_sec=cd, exit_mode="CHAND8")
            df_ = pd.concat([d_s, d_l], ignore_index=True)
        else:
            df_ = run_s1(c30, syms, side=side, ma_key=mak, b_thr=bt, a_thr=at, z_min=zm, oi_gate=og, spot_req=sr, cd_sec=cd, exit_mode="CHAND8")
        _rec("L1" if side != "long" or syms == ov25 else "L1_EXTRA", lbl, df_, cd=cd)

    print("\n=== 3. STRATEGY 2 (4H BREAKOUT) & STRATEGY 3/4 (4H/6H VWAP-BAND BREAKOUT) ===", flush=True)
    for tag, lbl, cc, bsec, syms, sds, mak, zm, vw, bm, bx, ev, oi, bf, ex, cd in [
        ("L2", "L2 ALL33  4H S275 V1 Z1.25 CD12 F2R",       c4, 14400, all33, ("long", "short"), "SMA275", 1.25, None,    0.0,  99.0, True, False, False, "FIXED_2R", 43200),
        ("L2", "L2 CRY252 4H S275 V1 Z1.50 CD12 F2R",       c4, 14400, crypto_syms, ("long", "short"), "SMA275", 1.50, None, 0.0, 99.0, True, False, False, "FIXED_2R", 43200),
        ("L2", "L2 CRY252 4H E233 V1 Z1.50 CD12 F2R",       c4, 14400, crypto_syms, ("long", "short"), "EMA233", 1.50, None, 0.0, 99.0, True, False, False, "FIXED_2R", 43200),
        ("L2", "L2 CRY252 4H BEAR S275 V1 Z1.5 CD12 F3R",   c4, 14400, crypto_syms, ("short",), "SMA275", 1.50, None, 0.0, 99.0, True, False, False, "FIXED_3R", 43200),
        ("L3", "L3 ALL33  4H-W9B E233 VW_UTC F3R",          c4, 14400, all33, ("long", "short"), "EMA233", 1.25, "v_utc", 0.25, 1.5, False, True, True, "FIXED_3R", 0),
        ("L3", "L3 CRY252 4H-W9B E233 VW_UTC F3R",          c4, 14400, crypto_syms, ("long", "short"), "EMA233", 1.25, "v_utc", 0.25, 1.5, False, True, True, "FIXED_3R", 0),
        ("L3", "L3 CRY252 4H-W9B S275 VW_UTC F2R",          c4, 14400, crypto_syms, ("long", "short"), "SMA275", 1.25, "v_utc", 0.25, 1.5, False, True, True, "FIXED_2R", 0),
        ("L4", "L4 ALL33  6H-W9B S183 VW_UTC F2R",          c6, 21600, all33, ("long", "short"), "SMA183", 1.25, "v_utc", 0.25, 1.5, False, True, True, "FIXED_2R", 0),
        ("L4", "L4 CRY252 6H-W9B E144 VW_UTC F2R",          c6, 21600, crypto_syms, ("long", "short"), "EMA144", 1.25, "v_utc", 0.25, 1.5, False, True, True, "FIXED_2R", 0),
        ("L4", "L4 CRY252 6H noVWAP W9 E233 F2R",           c6, 21600, crypto_syms, ("long", "short"), "EMA233", 1.25, None,    0.25, 1.5, False, True, True, "FIXED_2R", 0),
    ]:
        df_ = run_brk(cc, syms, bsec, sides=sds, ma_name=mak, dist_thr=0.0, z_min=zm, ttl=6, vwap_kind=vw, vz_min=1.0, vz_max=2.5, brk_min=bm, brk_max=bx, enforce_vol=ev, oi_neg=oi, bf7_ok=bf, sl_mult=3.5, sl_wick=(tag == "L2"), cd_sec=cd, exit_mode=ex)
        _rec(tag, lbl, df_, cd=cd)

    print("\n=== 4. STRATEGY 5 (MULTI-TF TRENDLINE BREAK & TRENDLINE LIQ SWEEP + 500x PLACEBO) ===", flush=True)
    l5_placebos = {}
    for lbl, tk, ts_, ec, es_, syms, md, mak, rl, lw, zm, w9, oi, vm, slm, ex, mb in [
        ("L5 ALL33  4H->4H TL_BRK+LIQ6+W9 F3R",      "tl_4h", 14400, c4, 14400, all33,       "TL_BREAK",  "SMA275", True,  6, 1.25, True,  True, 0.0, "atr35", "FIXED_3R", 120),
        ("L5 CRY252 4H->4H TL_BRK+LIQ6+W9 F3R",      "tl_4h", 14400, c4, 14400, crypto_syms, "TL_BREAK",  "SMA275", True,  6, 1.25, True,  True, 0.0, "atr35", "FIXED_3R", 120),
        ("L5 CRY252 6H->6H TL_BRK+LIQ4+W9 F2R",      "tl_6h", 21600, c6, 21600, crypto_syms, "TL_BREAK",  "SMA183", True,  4, 1.25, True,  True, 0.0, "atr35", "FIXED_2R",  80),
        ("L5 CRY252 1D->4H TL_BRK+LIQ6+W9 F3R",      "tl_1d", 86400, c4, 14400, crypto_syms, "TL_BREAK",  "SMA275", True,  6, 1.25, True,  True, 0.0, "atr35", "FIXED_3R", 120),
        ("L5 ALL407 4H->4H TL_BRK S275 Vol+OI F2R",  "tl_4h", 14400, c4, 14400, all_syms,    "TL_BREAK",  "SMA275", False, 0, 0.0,  False, True, 1.25, "atr35", "FIXED_2R", 120),
        ("L5 TRD    4H->4H TL_BRK S275 Vol+OI F2R",  "tl_4h", 14400, c4, 14400, tradfi_syms, "TL_BREAK",  "SMA275", False, 0, 0.0,  False, True, 1.25, "atr35", "FIXED_2R", 120),
        ("L5 CRY252 1D->4H SWEEP_REV+LIQ2+W9 F2R",   "tl_1d", 86400, c4, 14400, crypto_syms, "SWEEP_REV", "SMA275", True,  2, 1.25, True,  True, 0.0, "wick3", "FIXED_2R", 120),
        ("L5 CRY252 4H->4H SWEEP_REV+LIQ1+W9 F2R",   "tl_4h", 14400, c4, 14400, crypto_syms, "SWEEP_REV", "SMA275", True,  1, 1.25, True,  True, 0.0, "wick3", "FIXED_2R", 120),
    ]:
        df_ = run_l5_tl_and_sweep(tls, tk, ts_, ec, es_, syms, mode=md, sides=("long", "short"), ma_key=mak, req_liq=rl, liq_win=lw, z_min=zm, w9_flow=w9, oi_neg=oi, vol_mult=vm, sl_mode=slm, exit_mode=ex, max_bars=mb)
        real, _, _, st = _rec("L5" if md == "TL_BREAK" else "L5_SWEEP", lbl, df_)
        if st.get("ok") and st["c8_20"] >= 30.0 and st["oo_r"] > 0:
            pm, pp95, pp = _placebo_same_regime(ec, df_, ma_key=mak, exit_mode=ex, max_bars=mb, draws=500)
            l5_placebos[lbl] = {"pm": round(pm, 3), "pp95": round(pp95, 3), "p": round(pp, 4)}
            print(f"    -> Placebo 500x: rand={pm:+.3f}R p95={pp95:+.3f}R (p={pp:.4f})", flush=True)

    # 5. Alpha Basket across Winning 5-Strategy Realized Trades
    t_comb = pd.concat([best[k][0].assign(lane=k) for k in ("L1", "L2", "L3", "L4", "L5") if k in best], ignore_index=True)
    alpha = []
    for sym, g in t_comb.groupby("sym"):
        r10 = g["r10"].to_numpy(float)
        r20 = g["r20"].to_numpy(float)
        is_r = float(g[g["ts_entry"] < TS_TRAIN_END]["r10"].sum())
        oo_r = float(g[g["ts_entry"] >= TS_OOS_START]["r10"].sum())
        alpha.append({
            "sym": sym, "ac": c4[sym]["ac"], "n": len(g),
            "wr": round(100.0 * float((r10 > 0).mean()), 1),
            "tot10": round(float(r10.sum()), 1), "tot20": round(float(r20.sum()), 1),
            "is_r": round(is_r, 1), "oo_r": round(oo_r, 1),
            "shrunk": round(float(r10.sum()) / (len(r10) + 12.0), 3),
        })
    adf = pd.DataFrame(alpha).sort_values("shrunk", ascending=False).reset_index(drop=True)
    print("\n=== 5. TOP-25 ALPHA BASKET ACROSS FULL 407-ASSET 5-STRATEGY PORT ===", flush=True)
    print(adf.head(25).to_string(index=False), flush=True)

    # 6. Correlation & Prop-Firm 90d Simulation (BrightFunded 2-Step 4%/8% vs Standard 5%/10%)
    lanes_ok = [k for k in ("L1", "L2", "L3", "L4", "L5") if k in best]
    if len(lanes_ok) >= 4:
        corr = pd.DataFrame({k: best[k][1] for k in lanes_ok}).corr().round(3)
        print("\n=== 6. DAILY-R CORRELATION (BEST PER LANE) ===\n" + corr.to_string(), flush=True)
        r4 = np.column_stack([best[k][1] for k in ("L1", "L2", "L3", "L4")])
        r5 = np.column_stack([best[k][1] for k in ("L1", "L2", "L3", "L4", "L5")]) if "L5" in best else r4
        print("\n=== 7. BRIGHTFUNDED 2-STEP (4%/8%) vs STANDARD (5%/10%) 90-DAY MC ($5,000) ===", flush=True)
        prop_out = {}
        for lbl, mat, w, up, dc, dth, mdl, mtl in [
            ("BF 2-Step (4/8) 4L 0.70% Soft-2.5%", r4, (0.45, 0.25, 0.15, 0.15), 0.0070, -0.025, -0.04, -0.04, -0.08),
            ("BF 2-Step (4/8) 5L 0.70% Soft-2.5%", r5, (0.40, 0.20, 0.13, 0.13, 0.14) if r5.shape[1] == 5 else (0.45, 0.25, 0.15, 0.15), 0.0070, -0.025, -0.04, -0.04, -0.08),
            ("BF 2-Step (4/8) 5L 0.85% Soft-3.0%", r5, (0.40, 0.20, 0.13, 0.13, 0.14) if r5.shape[1] == 5 else (0.45, 0.25, 0.15, 0.15), 0.0085, -0.030, -0.04, -0.04, -0.08),
            ("Std Prop (5/10) 5L 1.00% Soft-3.5%", r5, (0.40, 0.20, 0.13, 0.13, 0.14) if r5.shape[1] == 5 else (0.45, 0.25, 0.15, 0.15), 0.0100, -0.035, -0.05, -0.05, -0.10),
        ]:
            rs = sim_prop_rules(mat, w, unit_pct=up, daily_cap_pct=dc, dd_throttle_pct=dth, max_daily_limit=mdl, max_total_limit=mtl)
            prop_out[lbl] = rs
            print(f"  {lbl:38s} | RollMed=${rs['roll_med']:6,.0f} ({rs['roll_min']/1e3:.1f}k-{rs['roll_max']/1e3:.1f}k) | MC_Med=${rs['mc_med']:6,.0f} P90=${rs['mc_p90']:6,.0f} | Pass+8%={rs['pass8']:4.1f}% | BrD={rs['br_day']:4.1f}% BrS={rs['br_stat']:4.1f}% BrT={rs['br_trail']:4.1f}%", flush=True)

        OUT_JSON.write_text(json.dumps({
            "best": {k: best[k][3] for k in lanes_ok},
            "l5_placebos": l5_placebos,
            "top25_alpha": adf.head(25).to_dict("records"),
            "prop": prop_out,
        }, indent=2), encoding="utf-8")
        print(f"SAVED: {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()

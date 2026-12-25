#!/usr/bin/env python3
"""Institutional FX Model Lab — PIT-Safe Multi-Hypothesis Research & Red-Team Audit.

Strictly point-in-time:
  - CFTC TFF COT (gpe5-46if): report_date is Tuesday; enforced +4 day publication lag
    (available Saturday/Monday UTC after Friday 15:30 ET release).
  - FRED/BIS monthly interest rates: enforced +32 day publication lag so no lookahead.
  - Trade fills at NEXT bar open; SL checked BEFORE TP on every bar (pessimistic).
  - Real MT5 bar spreads (floored at 0.5p majors / 1.2p crosses when raw spread==0)
    + $7/lot RT (0.7 pip) ECN commission + broker carry approximation on held days.
  - Tracks total trial count M and computes Newey-West HAC t-stat, DSR, IS/VAL/OOS,
    SHORT/LONG splits, and 2x cost stress.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import norm

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "historical_data" / "fx_research"
FALLBACK_DIR = ROOT / "historical_data" / "mt5_parquet"
OUT_JSON = DATA_DIR / "fx_model_lab_results.json"

G8 = ("USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD")
MAJORS = {"EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD"}
CANON_28 = sorted([
    "AUDCAD", "AUDCHF", "AUDJPY", "AUDNZD", "AUDUSD", "CADCHF", "CADJPY", "CHFJPY",
    "EURAUD", "EURCAD", "EURCHF", "EURGBP", "EURJPY", "EURNZD", "EURUSD",
    "GBPAUD", "GBPCAD", "GBPCHF", "GBPJPY", "GBPNZD", "GBPUSD",
    "NZDCAD", "NZDCHF", "NZDJPY", "NZDUSD", "USDCAD", "USDCHF", "USDJPY",
])


def point_for(sym: str) -> float:
    return 0.001 if sym.endswith("JPY") else 0.00001


def ema(arr: np.ndarray, n: int) -> np.ndarray:
    out = np.empty(len(arr), dtype=np.float64)
    a = 2.0 / (float(n) + 1.0)
    out[0] = arr[0]
    for i in range(1, len(arr)):
        out[i] = a * arr[i] + (1.0 - a) * out[i - 1]
    return out


def hac_tstat(daily_vals: np.ndarray, max_lag: int = 5) -> float:
    vals = np.asarray(daily_vals, dtype=np.float64)
    T = len(vals)
    if T < 10:
        return 0.0
    mu = float(np.mean(vals))
    x = vals - mu
    g0 = float(np.dot(x, x)) / T
    var = g0
    L_eff = min(max_lag, max(1, int(T ** (1.0 / 3.0))))
    for L in range(1, L_eff + 1):
        gl = float(np.dot(x[L:], x[:-L])) / T
        var += 2.0 * (1.0 - L / (L_eff + 1.0)) * gl
    se = math.sqrt(max(var / T, 1e-18))
    return mu / se


def deflated_sharpe(daily_vals: np.ndarray, n_trials: int, trial_sr_std: float) -> float:
    vals = np.asarray(daily_vals, dtype=np.float64)
    T = len(vals)
    if T < 20:
        return 0.0
    sd = float(np.std(vals, ddof=1))
    if sd <= 1e-12:
        return 0.0
    sr = float(np.mean(vals)) / sd
    s = pd.Series(vals)
    g3 = float(s.skew()) if math.isfinite(float(s.skew())) else 0.0
    g4 = float(s.kurt()) + 3.0 if math.isfinite(float(s.kurt())) else 3.0
    euler = 0.5772156649
    M = max(2, int(n_trials))
    sr0 = trial_sr_std * (
        (1.0 - euler) * norm.ppf(1.0 - 1.0 / M)
        + euler * norm.ppf(1.0 - 1.0 / (math.e * M))
    )
    denom = math.sqrt(max(1e-12, 1.0 - g3 * sr + 0.25 * (g4 - 1.0) * sr * sr))
    return float(norm.cdf(((sr - sr0) * math.sqrt(T - 1)) / denom))


def load_pit_cot() -> dict[str, pd.DataFrame]:
    p = DATA_DIR / "cftc_tff_fx.parquet"
    if not p.exists():
        return {}
    df = pd.read_parquet(p)
    df["pub_dt"] = pd.to_datetime(df["report_date"], utc=True) + pd.Timedelta(days=4)
    out: dict[str, pd.DataFrame] = {}
    for ccy, g in df.groupby("ccy"):
        g = g.sort_values("pub_dt").reset_index(drop=True)
        # Strict causal 156w (~3y) & 52w Z-scores + 4-week flow Z-score
        ser = g["lev_pct_oi"].astype(float)
        mu52 = ser.rolling(52, min_periods=20).mean()
        sd52 = ser.rolling(52, min_periods=20).std(ddof=1).replace(0, np.nan)
        g["lev_z52"] = ((ser - mu52) / sd52).fillna(0.0)
        mu156 = ser.rolling(156, min_periods=32).mean()
        sd156 = ser.rolling(156, min_periods=32).std(ddof=1).replace(0, np.nan)
        g["lev_z156"] = ((ser - mu156) / sd156).fillna(0.0)
        chg4 = ser.diff(4)
        g["lev_chg4"] = chg4.fillna(0.0)
        g["am_z52"] = (
            (g["am_pct_oi"] - g["am_pct_oi"].rolling(52, min_periods=20).mean())
            / g["am_pct_oi"].rolling(52, min_periods=20).std(ddof=1).replace(0, np.nan)
        ).fillna(0.0)
        g["pub_ts"] = np.array([int(t.timestamp()) for t in g["pub_dt"]], dtype=np.int64)
        if not (int(g["pub_ts"].min()) > 1_400_000_000 and int(g["pub_ts"].max()) < 2_000_000_000):
            raise ValueError(f"bad pub_ts unit in {ccy}: {g['pub_ts'].min()}..{g['pub_ts'].max()}")
        out[str(ccy)] = g
    return out


def load_pit_rates() -> dict[str, pd.DataFrame]:
    """Load FRED 3M or BIS policy rates with strict publication lag."""
    out: dict[str, pd.DataFrame] = {}
    fp = DATA_DIR / "fred_3m_rates.parquet"
    bp = DATA_DIR / "bis_policy_rates.parquet"
    if fp.exists():
        df = pd.read_parquet(fp)
        df["pub_dt"] = pd.to_datetime(df["date"], utc=True) + pd.Timedelta(days=32)
        for ccy, g in df.groupby("ccy"):
            g = g.sort_values("pub_dt").reset_index(drop=True)
            g["pub_ts"] = np.array([int(t.timestamp()) for t in g["pub_dt"]], dtype=np.int64)
            if not (int(g["pub_ts"].min()) > 1_400_000_000 and int(g["pub_ts"].max()) < 2_000_000_000):
                raise ValueError(f"bad pub_ts unit in {ccy}: {g['pub_ts'].min()}..{g['pub_ts'].max()}")
            out[str(ccy)] = g[["pub_ts", "rate_pct"]].copy()
    elif bp.exists():
        df = pd.read_parquet(bp)
        def _to_pub(s: str) -> pd.Timestamp:
            if len(s) == 7:
                return pd.to_datetime(s + "-01", utc=True) + pd.Timedelta(days=32)
            return pd.to_datetime(s, utc=True) + pd.Timedelta(days=2)
        df["pub_dt"] = df["period"].astype(str).map(_to_pub)
        for ccy, g in df.groupby("ccy"):
            g = g.sort_values("pub_dt").reset_index(drop=True)
            g["pub_ts"] = np.array([int(t.timestamp()) for t in g["pub_dt"]], dtype=np.int64)
            if not (int(g["pub_ts"].min()) > 1_400_000_000 and int(g["pub_ts"].max()) < 2_000_000_000):
                raise ValueError(f"bad pub_ts unit in {ccy}: {g['pub_ts'].min()}..{g['pub_ts'].max()}")
            out[str(ccy)] = g[["pub_ts", "rate_pct"]].copy()
    return out


def _lookup_series_pit(ts_arr: np.ndarray, df_pit: pd.DataFrame | None, col: str) -> np.ndarray:
    if df_pit is None or len(df_pit) == 0:
        return np.zeros(len(ts_arr), dtype=np.float64)
    pts = df_pit["pub_ts"].to_numpy(dtype=np.int64)
    vals = df_pit[col].to_numpy(dtype=np.float64)
    idx = np.searchsorted(pts, ts_arr, side="right") - 1
    out = np.where(idx >= 0, vals[np.clip(idx, 0, len(vals) - 1)], 0.0)
    return out


def load_pair_data(
    tf: str,
    cot: dict[str, pd.DataFrame],
    rates: dict[str, pd.DataFrame],
    comm_pips: float = 0.7,
) -> list[dict[str, Any]]:
    specs_p = DATA_DIR / "mt5_fx_specs.json"
    specs = json.loads(specs_p.read_text(encoding="utf-8")) if specs_p.exists() else {}
    out: list[dict[str, Any]] = []
    for sym in CANON_28:
        p = DATA_DIR / f"{sym}_{tf}.parquet"
        if not p.exists():
            continue
        df = pd.read_parquet(p)
        tcol = "time" if "time" in df.columns else "timestamp"
        df = df[df["close"] > 0].sort_values(tcol).drop_duplicates(subset=[tcol]).reset_index(drop=True)
        if len(df) < 300:
            continue
        ts = df[tcol].to_numpy(dtype=np.int64)
        o = df["open"].to_numpy(dtype=np.float64)
        h = df["high"].to_numpy(dtype=np.float64)
        l = df["low"].to_numpy(dtype=np.float64)
        c = df["close"].to_numpy(dtype=np.float64)
        point = point_for(sym)
        sp_floor = (5.0 if sym in MAJORS else 12.0) * point
        sp_raw = df["spread"].to_numpy(dtype=np.float64) * point if "spread" in df.columns else np.zeros(len(c))
        sp = np.maximum(sp_raw, sp_floor)

        tr = np.empty(len(c))
        tr[0] = h[0] - l[0]
        tr[1:] = np.maximum.reduce([h[1:] - l[1:], np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])])
        atr = ema(tr, 14)

        # Pair-oriented PIT COT Z-scores (base - quote; USD uses -DXY as USD proxy? No, USD=0 so base=EUR uses +EUR, quote=JPY uses -JPY)
        base, quote = sym[:3], sym[3:]
        cot_b_z52 = _lookup_series_pit(ts, cot.get(base), "lev_z52") if base != "USD" else np.zeros(len(c))
        cot_q_z52 = _lookup_series_pit(ts, cot.get(quote), "lev_z52") if quote != "USD" else np.zeros(len(c))
        cot_z52 = cot_b_z52 - cot_q_z52
        cot_z156 = (
            (_lookup_series_pit(ts, cot.get(base), "lev_z156") if base != "USD" else 0.0)
            - (_lookup_series_pit(ts, cot.get(quote), "lev_z156") if quote != "USD" else 0.0)
        )
        cot_am_z52 = (
            (_lookup_series_pit(ts, cot.get(base), "am_z52") if base != "USD" else 0.0)
            - (_lookup_series_pit(ts, cot.get(quote), "am_z52") if quote != "USD" else 0.0)
        )
        cot_chg4 = (
            (_lookup_series_pit(ts, cot.get(base), "lev_chg4") if base != "USD" else 0.0)
            - (_lookup_series_pit(ts, cot.get(quote), "lev_chg4") if quote != "USD" else 0.0)
        )
        # Rate diff (annualized % earned by going LONG base/quote)
        r_diff = _lookup_series_pit(ts, rates.get(base), "rate_pct") - _lookup_series_pit(ts, rates.get(quote), "rate_pct")

        # Prior week H/L & prior month H/L (strictly shifted closed period!)
        dt_s = pd.to_datetime(ts, unit="s", utc=True)
        wk_id = (dt_s.isocalendar().year * 100 + dt_s.isocalendar().week).to_numpy()
        mo_id = (dt_s.year * 100 + dt_s.month).to_numpy()
        wk_agg = pd.DataFrame({"wk": wk_id, "h": h, "l": l}).groupby("wk").agg(wh=("h", "max"), wl=("l", "min")).shift(1)
        pwh = pd.Series(wk_id).map(wk_agg["wh"]).to_numpy(dtype=np.float64)
        pwl = pd.Series(wk_id).map(wk_agg["wl"]).to_numpy(dtype=np.float64)
        mo_agg = pd.DataFrame({"mo": mo_id, "h": h, "l": l}).groupby("mo").agg(mh=("h", "max"), ml=("l", "min")).shift(1)
        pmh = pd.Series(mo_id).map(mo_agg["mh"]).to_numpy(dtype=np.float64)
        pml = pd.Series(mo_id).map(mo_agg["ml"]).to_numpy(dtype=np.float64)

        day_id = ts // 86400
        dd_agg = pd.DataFrame({"d": day_id, "h": h, "l": l}).groupby("d").agg(dh=("h", "max"), dl=("l", "min")).shift(1)
        pdh = pd.Series(day_id).map(dd_agg["dh"]).to_numpy(dtype=np.float64)
        pdl = pd.Series(day_id).map(dd_agg["dl"]).to_numpy(dtype=np.float64)

        bar_sec = 86400 if tf == "D1" else (14400 if tf == "H4" else 3600)
        bars_per_day = max(1, 86400 // bar_sec)
        ret_20d = pd.Series(c).pct_change(20 * bars_per_day).to_numpy(dtype=np.float64)
        ret_60d = pd.Series(c).pct_change(60 * bars_per_day).to_numpy(dtype=np.float64)
        ret_120d = pd.Series(c).pct_change(120 * bars_per_day).to_numpy(dtype=np.float64)
        ret_250d = pd.Series(c).pct_change(min(250 * bars_per_day, max(20, len(c) // 3))).to_numpy(dtype=np.float64)
        e50 = ema(c, 50)
        e200 = ema(c, 200)
        prh20 = pd.Series(h).rolling(20, min_periods=10).max().shift(1).to_numpy(dtype=np.float64)
        prl20 = pd.Series(l).rolling(20, min_periods=10).min().shift(1).to_numpy(dtype=np.float64)
        # Compression: ATR / median ATR(100)
        atr_med = pd.Series(atr).rolling(100, min_periods=30).median().shift(1).to_numpy(dtype=np.float64)
        atr_ratio = np.where(atr_med > 0, atr / atr_med, 1.0)

        out.append({
            "sym": sym, "base": base, "quote": quote, "tf": tf, "bar_sec": bar_sec,
            "ts": ts, "o": o, "h": h, "l": l, "c": c, "sp": sp, "pt": point,
            "comm_px": comm_pips * 10.0 * point, "atr": atr, "atr_ratio": atr_ratio,
            "cot_z52": cot_z52, "cot_z156": cot_z156, "cot_am_z52": cot_am_z52, "cot_chg4": cot_chg4,
            "r_diff": r_diff, "e50": e50, "e200": e200,
            "pwh": pwh, "pwl": pwl, "pmh": pmh, "pml": pml, "pdh": pdh, "pdl": pdl,
            "prh20": prh20, "prl20": prl20,
            "ret_20d": ret_20d, "ret_60d": ret_60d, "ret_120d": ret_120d, "ret_250d": ret_250d,
            "live_sp_pips": float(specs.get(sym, {}).get("spread_pips", 0.5)),
        })
    return out


def score_trades(
    trades: list[tuple],
    is_end_ts: int,
    val_end_ts: int,
    name: str,
) -> dict[str, Any]:
    if not trades:
        return {"name": name, "n": 0, "sr_daily": 0.0}
    df = pd.DataFrame(trades, columns=["ent_ts", "ext_ts", "sym", "side", "r"])
    df["day"] = df["ext_ts"] // 86400
    days_idx = pd.RangeIndex(int(df["day"].min()), int(df["day"].max()) + 1)
    dly = df.groupby("day")["r"].sum().reindex(days_idx, fill_value=0.0)
    vals = dly.to_numpy(dtype=np.float64)
    sd = float(np.std(vals, ddof=1)) if len(vals) > 1 else 0.0
    sr_daily = float(np.mean(vals) / sd) if sd > 1e-12 else 0.0
    sh = sr_daily * math.sqrt(252.0)
    eq = np.cumsum(vals)
    mdd = float(np.max(np.maximum.accumulate(eq) - eq)) if len(eq) else 0.0
    gp = float(df.loc[df["r"] > 0, "r"].sum())
    gl = float(abs(df.loc[df["r"] < 0, "r"].sum()))
    pf = gp / gl if gl > 0 else 99.0
    wr = 100.0 * float((df["r"] > 0).mean())
    t_hac = hac_tstat(vals)

    def _slice(mask: pd.Series) -> dict[str, float]:
        sub = df.loc[mask, "r"]
        if len(sub) == 0:
            return {"n": 0, "sumR": 0.0, "avgR": 0.0}
        return {"n": int(len(sub)), "sumR": round(float(sub.sum()), 2), "avgR": round(float(sub.mean()), 3)}

    return {
        "name": name,
        "n": int(len(df)),
        "wr": round(wr, 1),
        "sumR": round(float(df["r"].sum()), 2),
        "avgR": round(float(df["r"].mean()), 4),
        "pf": round(pf, 2),
        "sh": round(sh, 2),
        "sr_daily": sr_daily,
        "mdd": round(mdd, 1),
        "t_hac": round(t_hac, 2),
        "is": _slice(df["ent_ts"] < is_end_ts),
        "val": _slice((df["ent_ts"] >= is_end_ts) & (df["ent_ts"] < val_end_ts)),
        "oos": _slice(df["ent_ts"] >= val_end_ts),
        "short": _slice(df["side"] == -1),
        "long": _slice(df["side"] == 1),
        "_daily_vals": vals,
    }


def run_event_strategy(
    data: list[dict[str, Any]],
    cfg: dict[str, Any],
    cost_mult: float = 1.0,
    is_end_ts: int = 0,
    val_end_ts: int = 0,
) -> dict[str, Any]:
    """Generic causal bar-by-bar simulator for FX Sweep/Breakout + COT/Carry/TSMOM filters."""
    sig = cfg["sig"]
    flt = cfg.get("flt", "NONE")
    use_bos = bool(cfg.get("bos", True))
    tp_r = float(cfg.get("tp_r", 2.5))
    sl_atr = float(cfg.get("sl_atr", 1.5))
    chand = float(cfg.get("chand", 0.0))
    max_hold = int(cfg.get("max_hold", 60))
    wb = int(cfg.get("wb", 4))
    majors_only = bool(cfg.get("majors", False))
    carry_markup_pct = 0.50  # broker financing haircut per leg annualized %

    trades: list[tuple] = []
    for d in data:
        if majors_only and d["sym"] not in MAJORS:
            continue
        ts, o, h, l, c, sp, atr = d["ts"], d["o"], d["h"], d["l"], d["c"], d["sp"], d["atr"]
        comm_px = d["comm_px"]
        cot_z = d["cot_z52"] if cfg.get("cot_win", 52) == 52 else d["cot_z156"]
        cot_am = d["cot_am_z52"]
        cot_chg = d["cot_chg4"]
        rd = d["r_diff"]
        r20, r60, r120, r250 = d["ret_20d"], d["ret_60d"], d["ret_120d"], d["ret_250d"]
        pwh, pwl, pmh, pml, pdh, pdl = d["pwh"], d["pwl"], d["pmh"], d["pml"], d["pdh"], d["pdl"]
        prh, prl, e50, e200, arat = d["prh20"], d["prl20"], d["e50"], d["e200"], d["atr_ratio"]

        pos = ws = wl = None
        min_start_ts = int(pd.Timestamp("2016-06-01", tz="UTC").timestamp())
        start_i = max(260, int(np.searchsorted(ts, min_start_ts)))
        for i in range(start_i, len(c) - 1):
            if pos is not None:
                sd, ent, sl, tp, best, rk, ei = pos
                held_days = max(0.0, (ts[i] - ts[ei]) / 86400.0)
                carry_px = ((sd * rd[ei] - carry_markup_pct) / 100.0) * ent * (held_days / 365.0)
                if sd == -1:
                    if h[i] >= sl:
                        trades.append((ts[ei], ts[i], d["sym"], -1, (ent - sl + carry_px) / rk))
                        pos = None
                    elif tp is not None and l[i] <= tp:
                        trades.append((ts[ei], ts[i], d["sym"], -1, (ent - tp + carry_px) / rk))
                        pos = None
                    elif (i - ei) >= max_hold:
                        trades.append((ts[ei], ts[i], d["sym"], -1, (ent - c[i] + carry_px) / rk))
                        pos = None
                    elif chand > 0:
                        best = min(best, l[i])
                        nsl = best + chand * atr[i]
                        if nsl < sl:
                            sl = nsl
                        pos = (sd, ent, sl, tp, best, rk, ei)
                else:
                    if l[i] <= sl:
                        trades.append((ts[ei], ts[i], d["sym"], 1, (sl - ent + carry_px) / rk))
                        pos = None
                    elif tp is not None and h[i] >= tp:
                        trades.append((ts[ei], ts[i], d["sym"], 1, (tp - ent + carry_px) / rk))
                        pos = None
                    elif (i - ei) >= max_hold:
                        trades.append((ts[ei], ts[i], d["sym"], 1, (c[i] - ent + carry_px) / rk))
                        pos = None
                    elif chand > 0:
                        best = max(best, h[i])
                        nsl = best - chand * atr[i]
                        if nsl > sl:
                            sl = nsl
                        pos = (sd, ent, sl, tp, best, rk, ei)
            if pos is not None:
                continue

            def _enter(side: int, st_px: float | None):
                ent = o[i + 1]
                cost = cost_mult * (sp[i + 1] + comm_px)
                if side == -1:
                    rsl = ent + sl_atr * atr[i] if st_px is None else max(st_px + 0.15 * atr[i], ent + sl_atr * atr[i])
                    rk = rsl - ent
                    if rk >= 2.0 * cost and rk <= 6.0 * atr[i] and math.isfinite(rk):
                        en = ent - cost
                        rn = rsl - en
                        tp_px = (ent - tp_r * rk) if tp_r > 0 else None
                        return (-1, en, rsl, tp_px, l[i + 1], rn, i + 1)
                else:
                    rsl = ent - sl_atr * atr[i] if st_px is None else min(st_px - 0.15 * atr[i], ent - sl_atr * atr[i])
                    rk = ent - rsl
                    if rk >= 2.0 * cost and rk <= 6.0 * atr[i] and math.isfinite(rk):
                        en = ent + cost
                        rn = en - rsl
                        tp_px = (ent + tp_r * rk) if tp_r > 0 else None
                        return (1, en, rsl, tp_px, h[i + 1], rn, i + 1)
                return None

            entered = False
            if use_bos:
                if ws is not None:
                    ex, bos, sh = ws
                    if i > ex:
                        ws = None
                    else:
                        sh = max(sh, h[i])
                        if c[i] < bos:
                            pos = _enter(-1, sh)
                            ws = None
                            entered = pos is not None
                        else:
                            ws = (ex, bos, sh)
                if (not entered) and wl is not None:
                    ex, bos, sl_ = wl
                    if i > ex:
                        wl = None
                    else:
                        sl_ = min(sl_, l[i])
                        if c[i] > bos:
                            pos = _enter(1, sl_)
                            wl = None
                            entered = pos is not None
                        else:
                            wl = (ex, bos, sl_)
            if pos is not None or entered:
                continue

            # Raw trigger signals
            go_s = go_l = False
            st_mode = None
            if sig == "PW_REJ":
                go_s = math.isfinite(pwh[i]) and h[i] > pwh[i] and c[i] < pwh[i]
                go_l = math.isfinite(pwl[i]) and l[i] < pwl[i] and c[i] > pwl[i]
                st_mode = "EXTREME"
            elif sig == "PW_BRK":
                go_l = math.isfinite(pwh[i]) and c[i] > pwh[i] and c[i - 1] <= pwh[i]
                go_s = math.isfinite(pwl[i]) and c[i] < pwl[i] and c[i - 1] >= pwl[i]
            elif sig == "PM_BRK":
                go_l = math.isfinite(pmh[i]) and c[i] > pmh[i] and c[i - 1] <= pmh[i]
                go_s = math.isfinite(pml[i]) and c[i] < pml[i] and c[i - 1] >= pml[i]
            elif sig == "PM_REJ":
                go_s = math.isfinite(pmh[i]) and h[i] > pmh[i] and c[i] < pmh[i]
                go_l = math.isfinite(pml[i]) and l[i] < pml[i] and c[i] > pml[i]
                st_mode = "EXTREME"
            elif sig == "PD_REJ":
                go_s = math.isfinite(pdh[i]) and h[i] > pdh[i] and c[i] < pdh[i]
                go_l = math.isfinite(pdl[i]) and l[i] < pdl[i] and c[i] > pdl[i]
                st_mode = "EXTREME"
            elif sig == "BRK20":
                go_l = math.isfinite(prh[i]) and c[i] > prh[i] and c[i - 1] <= prh[i]
                go_s = math.isfinite(prl[i]) and c[i] < prl[i] and c[i - 1] >= prl[i]
            elif sig == "BRK20_SQZ":
                sqz = arat[i - 1] <= 0.85
                go_l = sqz and math.isfinite(prh[i]) and c[i] > prh[i]
                go_s = sqz and math.isfinite(prl[i]) and c[i] < prl[i]
            elif sig == "SWP20_REJ":
                go_s = math.isfinite(prh[i]) and h[i] > prh[i] and c[i] < prh[i]
                go_l = math.isfinite(prl[i]) and l[i] < prl[i] and c[i] > prl[i]
                st_mode = "EXTREME"
            elif sig == "EMA_CROSS":
                go_l = e50[i] > e200[i] and e50[i - 1] <= e200[i - 1]
                go_s = e50[i] < e200[i] and e50[i - 1] >= e200[i - 1]
            elif sig == "SHOCK_CONT":
                rng = h[i] - l[i]
                go_l = rng >= 2.2 * atr[i - 1] and (c[i] - o[i]) > 0.55 * rng
                go_s = rng >= 2.2 * atr[i - 1] and (o[i] - c[i]) > 0.55 * rng
            elif sig == "SHOCK_FADE":
                rng = h[i] - l[i]
                go_s = rng >= 2.2 * atr[i - 1] and (c[i] - o[i]) > 0.55 * rng
                go_l = rng >= 2.2 * atr[i - 1] and (o[i] - c[i]) > 0.55 * rng

            # Macro / Positioning Filter
            z_thr = float(cfg.get("z_thr", 1.25))
            c_thr = float(cfg.get("c_thr", 0.50))
            if flt == "COT_CONTRA":
                go_s = go_s and (cot_z[i] >= z_thr)
                go_l = go_l and (cot_z[i] <= -z_thr)
            elif flt == "COT_WITH":
                go_l = go_l and (cot_z[i] >= z_thr)
                go_s = go_s and (cot_z[i] <= -z_thr)
            elif flt == "COT_AM_WITH":
                go_l = go_l and (cot_am[i] >= z_thr)
                go_s = go_s and (cot_am[i] <= -z_thr)
            elif flt == "COT_AM_CONTRA":
                go_s = go_s and (cot_am[i] >= z_thr)
                go_l = go_l and (cot_am[i] <= -z_thr)
            elif flt == "COT_FLOW":
                go_l = go_l and (cot_chg[i] > 0.02)
                go_s = go_s and (cot_chg[i] < -0.02)
            elif flt == "CARRY":
                go_l = go_l and (rd[i] >= c_thr)
                go_s = go_s and (rd[i] <= -c_thr)
            elif flt == "CARRY_NEG":
                go_s = go_s and (rd[i] >= c_thr)
                go_l = go_l and (rd[i] <= -c_thr)
            elif flt == "CARRY_AND_COT_CONTRA":
                go_l = go_l and (rd[i] >= c_thr) and (cot_z[i] <= -z_thr)
                go_s = go_s and (rd[i] <= -c_thr) and (cot_z[i] >= z_thr)
            elif flt == "TSMOM_3M":
                go_l = go_l and math.isfinite(r60[i]) and (r60[i] > 0)
                go_s = go_s and math.isfinite(r60[i]) and (r60[i] < 0)
            elif flt == "TSMOM_6M":
                go_l = go_l and math.isfinite(r120[i]) and (r120[i] > 0)
                go_s = go_s and math.isfinite(r120[i]) and (r120[i] < 0)
            elif flt == "TSMOM_12M":
                go_l = go_l and math.isfinite(r250[i]) and (r250[i] > 0)
                go_s = go_s and math.isfinite(r250[i]) and (r250[i] < 0)
            elif flt == "TSMOM_COMBO":
                s_val = (np.sign(r20[i]) + np.sign(r60[i]) + np.sign(r120[i]) + np.sign(r250[i])) if (
                    math.isfinite(r20[i]) and math.isfinite(r60[i]) and math.isfinite(r120[i]) and math.isfinite(r250[i])
                ) else 0.0
                go_l = go_l and (s_val >= 2)
                go_s = go_s and (s_val <= -2)
            elif flt == "CARRY_TSMOM":
                go_l = go_l and (rd[i] >= c_thr) and math.isfinite(r120[i]) and (r120[i] > 0)
                go_s = go_s and (rd[i] <= -c_thr) and math.isfinite(r120[i]) and (r120[i] < 0)
            elif flt == "CARRY_AM_WITH":
                go_l = go_l and (rd[i] >= c_thr) and (cot_am[i] >= 0.5)
                go_s = go_s and (rd[i] <= -c_thr) and (cot_am[i] <= -0.5)
            elif flt == "REV_3M":
                go_l = go_l and math.isfinite(r60[i]) and (r60[i] < 0)
                go_s = go_s and math.isfinite(r60[i]) and (r60[i] > 0)

            if use_bos:
                if go_s and ws is None:
                    ws = (i + wb, l[i], h[i])
                if go_l and wl is None:
                    wl = (i + wb, h[i], l[i])
            else:
                if go_s:
                    pos = _enter(-1, h[i] if st_mode == "EXTREME" else None)
                elif go_l:
                    pos = _enter(1, l[i] if st_mode == "EXTREME" else None)

    return score_trades(trades, is_end_ts, val_end_ts, cfg["name"])


def run_cs_portfolio(
    data_d1: list[dict[str, Any]],
    factor: str,
    rebal_days: int = 5,
    top_k: int = 3,
    cost_mult: float = 1.0,
    is_end_ts: int = 0,
    val_end_ts: int = 0,
) -> dict[str, Any]:
    """Cross-sectional G8 FX portfolio (vol-targeted, causal weekly/monthly rebalance)."""
    # Build aligned D1 panel
    closes = {}
    spreads = {}
    r_diffs = {}
    cots_lev = {}
    cots_am = {}
    cots_chg = {}
    for d in data_d1:
        idx = pd.to_datetime(d["ts"], unit="s", utc=True).normalize()
        def _uniq(arr):
            s = pd.Series(arr, index=idx)
            return s[~s.index.duplicated(keep="last")]
        closes[d["sym"]] = _uniq(d["c"])
        spreads[d["sym"]] = _uniq((d["sp"] + d["comm_px"]) / d["c"])
        r_diffs[d["sym"]] = _uniq(d["r_diff"])
        cots_lev[d["sym"]] = _uniq(d["cot_z52"])
        cots_am[d["sym"]] = _uniq(d["cot_am_z52"])
        cots_chg[d["sym"]] = _uniq(d["cot_chg4"])

    px = pd.DataFrame(closes).sort_index().ffill()
    sp = pd.DataFrame(spreads).reindex(px.index).ffill().fillna(0.0002)
    rd = pd.DataFrame(r_diffs).reindex(px.index).ffill().fillna(0.0)
    clv = pd.DataFrame(cots_lev).reindex(px.index).ffill().fillna(0.0)
    cam = pd.DataFrame(cots_am).reindex(px.index).ffill().fillna(0.0)
    cch = pd.DataFrame(cots_chg).reindex(px.index).ffill().fillna(0.0)

    rets = px.pct_change().fillna(0.0)
    vol = rets.rolling(60, min_periods=20).std(ddof=1).replace(0, np.nan).ffill().fillna(0.006)
    mom20 = px.pct_change(20).fillna(0.0)
    mom60 = px.pct_change(60).fillna(0.0)
    mom120 = px.pct_change(120).fillna(0.0)
    mom250 = px.pct_change(250).fillna(0.0)

    # Strict next-day holding: weights computed at close t earn return on t+1
    dates = px.index
    w_prev = np.zeros(len(px.columns), dtype=np.float64)
    daily_pnl = np.zeros(len(dates), dtype=np.float64)
    cols = list(px.columns)

    carry_markup = 0.50
    min_start_dt = pd.Timestamp("2016-06-01", tz="UTC")
    start_idx = max(260, int(dates.searchsorted(min_start_dt)))
    for i in range(start_idx, len(dates) - 1):
        if (i - 260) % rebal_days == 0:
            v_i = vol.iloc[i].to_numpy(dtype=np.float64)
            if factor == "CARRY":
                sc = rd.iloc[i].to_numpy(dtype=np.float64)
            elif factor == "TSMOM":
                sc = (
                    np.sign(mom20.iloc[i].to_numpy())
                    + np.sign(mom60.iloc[i].to_numpy())
                    + np.sign(mom120.iloc[i].to_numpy())
                    + np.sign(mom250.iloc[i].to_numpy())
                )
            elif factor == "CS_MOM_6M":
                sc = mom120.iloc[i].to_numpy(dtype=np.float64) / np.maximum(v_i, 1e-4)
            elif factor == "CS_MOM_12M":
                sc = mom250.iloc[i].to_numpy(dtype=np.float64) / np.maximum(v_i, 1e-4)
            elif factor == "COT_AM_WITH":
                sc = cam.iloc[i].to_numpy(dtype=np.float64)
            elif factor == "COT_LEV_CONTRA":
                sc = -clv.iloc[i].to_numpy(dtype=np.float64)
            elif factor == "COT_LEV_FLOW":
                sc = cch.iloc[i].to_numpy(dtype=np.float64)
            elif factor == "CARRY_PLUS_MOM":
                r_s = rd.iloc[i].to_numpy(dtype=np.float64)
                m_s = mom120.iloc[i].to_numpy(dtype=np.float64) / np.maximum(v_i * math.sqrt(120), 1e-4)
                r_z = (r_s - r_s.mean()) / (r_s.std() + 1e-9)
                m_z = (m_s - m_s.mean()) / (m_s.std() + 1e-9)
                sc = 0.5 * r_z + 0.5 * m_z
            elif factor == "CARRY_MOM_COT_AM":
                r_s = rd.iloc[i].to_numpy(dtype=np.float64)
                m_s = mom120.iloc[i].to_numpy(dtype=np.float64) / np.maximum(v_i * math.sqrt(120), 1e-4)
                a_s = cam.iloc[i].to_numpy(dtype=np.float64)
                r_z = (r_s - r_s.mean()) / (r_s.std() + 1e-9)
                m_z = (m_s - m_s.mean()) / (m_s.std() + 1e-9)
                a_z = (a_s - a_s.mean()) / (a_s.std() + 1e-9)
                sc = 0.4 * r_z + 0.4 * m_z + 0.2 * a_z
            elif factor == "CARRY_MOM_COT_CONTRA":
                r_s = rd.iloc[i].to_numpy(dtype=np.float64)
                m_s = mom120.iloc[i].to_numpy(dtype=np.float64) / np.maximum(v_i * math.sqrt(120), 1e-4)
                l_s = -clv.iloc[i].to_numpy(dtype=np.float64)
                r_z = (r_s - r_s.mean()) / (r_s.std() + 1e-9)
                m_z = (m_s - m_s.mean()) / (m_s.std() + 1e-9)
                l_z = (l_s - l_s.mean()) / (l_s.std() + 1e-9)
                sc = 0.4 * r_z + 0.4 * m_z + 0.2 * l_z
            else:
                sc = np.zeros(len(cols))

            if factor == "TSMOM":
                # Time-series: go long/short every pair according to sign, inverse-vol weighted
                w_new = (sc / 4.0) / np.maximum(v_i, 1e-4)
            else:
                order = np.argsort(sc)
                w_new = np.zeros(len(cols), dtype=np.float64)
                for idx_l in order[-top_k:]:
                    w_new[idx_l] = 1.0 / max(v_i[idx_l], 1e-4)
                for idx_s in order[:top_k]:
                    w_new[idx_s] = -1.0 / max(v_i[idx_s], 1e-4)
            gross = np.sum(np.abs(w_new))
            if gross > 0:
                w_new = w_new / gross
            turn = np.abs(w_new - w_prev)
            tcost = float(np.sum(turn * sp.iloc[i + 1].to_numpy(dtype=np.float64))) * cost_mult
            w_prev = w_new
        else:
            tcost = 0.0

        r_next = rets.iloc[i + 1].to_numpy(dtype=np.float64)
        rd_i = rd.iloc[i].to_numpy(dtype=np.float64)
        carry_day = float(np.sum((w_prev * rd_i - np.abs(w_prev) * carry_markup) / 100.0 / 365.0))
        daily_pnl[i + 1] = float(np.sum(w_prev * r_next)) + carry_day - tcost

    pnl_s = pd.Series(daily_pnl[start_idx + 1:], index=dates[start_idx + 1:])
    idx_dt = pnl_s.index
    is_dt = pd.to_datetime(is_end_ts, unit="s", utc=True)
    val_dt = pd.to_datetime(val_end_ts, unit="s", utc=True)
    vals = pnl_s.to_numpy(dtype=np.float64)
    sd = float(np.std(vals, ddof=1)) if len(vals) > 1 else 0.0
    sr_daily = float(np.mean(vals) / sd) if sd > 1e-12 else 0.0
    sh = sr_daily * math.sqrt(252.0)
    # Normalize equity to 10% annualized vol for interpretable return/DD
    scale = 0.10 / (sd * math.sqrt(252.0)) if sd > 1e-12 else 1.0
    eq = np.cumsum(vals * scale) * 100.0
    mdd = float(np.max(np.maximum.accumulate(eq) - eq)) if len(eq) else 0.0

    def _sh_slice(mask: np.ndarray) -> dict[str, float]:
        sub = vals[mask]
        if len(sub) < 10:
            return {"sh": 0.0, "ret_pct": 0.0}
        sd_s = float(np.std(sub, ddof=1))
        return {
            "sh": round((float(np.mean(sub)) / sd_s) * math.sqrt(252.0), 2) if sd_s > 0 else 0.0,
            "ret_pct": round(float(np.sum(sub * scale) * 100.0), 1),
        }

    return {
        "name": f"CS_{factor}_reb{rebal_days}_k{top_k}",
        "sh": round(sh, 2),
        "sr_daily": sr_daily,
        "ret_pct_10v": round(float(eq[-1]), 1) if len(eq) else 0.0,
        "mdd_pct_10v": round(mdd, 1),
        "t_hac": round(hac_tstat(vals), 2),
        "is": _sh_slice(np.asarray(idx_dt < is_dt)),
        "val": _sh_slice(np.asarray((idx_dt >= is_dt) & (idx_dt < val_dt))),
        "oos": _sh_slice(np.asarray(idx_dt >= val_dt)),
        "_daily_vals": vals,
    }


def main() -> None:
    cot = load_pit_cot()
    rates = load_pit_rates()
    print(f"Loaded PIT COT ccys={sorted(cot.keys())} | PIT Rates ccys={sorted(rates.keys())}")
    d_d1 = load_pair_data("D1", cot, rates)
    d_h4 = load_pair_data("H4", cot, rates)
    print(f"D1 pairs={len(d_d1)} bars={len(d_d1[0]['ts']) if d_d1 else 0} | H4 pairs={len(d_h4)} bars={len(d_h4[0]['ts']) if d_h4 else 0}")

    if d_d1:
        t0, t1 = int(d_d1[0]["ts"][260]), int(d_d1[0]["ts"][-1])
        print("D1 span:", pd.to_datetime(t0, unit="s", utc=True).strftime("%Y-%m-%d"), "..",
              pd.to_datetime(t1, unit="s", utc=True).strftime("%Y-%m-%d"))
    if d_h4:
        h0, h1 = int(d_h4[0]["ts"][260]), int(d_h4[0]["ts"][-1])
        print("H4 span:", pd.to_datetime(h0, unit="s", utc=True).strftime("%Y-%m-%d"), "..",
              pd.to_datetime(h1, unit="s", utc=True).strftime("%Y-%m-%d"))

    # Strict chronological split over the real 2016-06..2026-12 COT+BIS window!
    d1_min_ts = int(pd.Timestamp("2016-06-01", tz="UTC").timestamp())
    all_ts = d_d1[0]["ts"][d_d1[0]["ts"] >= d1_min_ts]
    is_end_d1 = int(all_ts[int(len(all_ts) * 0.60)])
    val_end_d1 = int(all_ts[int(len(all_ts) * 0.80)])
    h_ts = d_h4[0]["ts"][260:]
    is_end_h4 = int(h_ts[int(len(h_ts) * 0.60)])
    val_end_h4 = int(h_ts[int(len(h_ts) * 0.80)])
    print(f"D1 splits: IS<{pd.to_datetime(is_end_d1,unit='s',utc=True).strftime('%Y-%m-%d')} | "
          f"VAL<{pd.to_datetime(val_end_d1,unit='s',utc=True).strftime('%Y-%m-%d')} | OOS>=that")
    print(f"H4 splits: IS<{pd.to_datetime(is_end_h4,unit='s',utc=True).strftime('%Y-%m-%d')} | "
          f"VAL<{pd.to_datetime(val_end_h4,unit='s',utc=True).strftime('%Y-%m-%d')} | OOS>=that")

    event_cfgs: list[tuple[str, dict[str, Any]]] = [
        # --- D1 MACRO + COT + CARRY + SWEEP/BOS ---
        ("D1", dict(name="D1_PW_REJ_BASE",          sig="PW_REJ", flt="NONE", bos=False, tp_r=2.5, max_hold=20)),
        ("D1", dict(name="D1_PW_REJ_COT_C10",       sig="PW_REJ", flt="COT_CONTRA", z_thr=1.0, bos=False, tp_r=2.5, max_hold=20)),
        ("D1", dict(name="D1_PW_REJ_COT_C15",       sig="PW_REJ", flt="COT_CONTRA", z_thr=1.5, bos=False, tp_r=2.5, max_hold=20)),
        ("D1", dict(name="D1_PW_REJ_COT_AM_W",      sig="PW_REJ", flt="COT_AM_WITH", z_thr=0.5, bos=False, tp_r=2.5, max_hold=20)),
        ("D1", dict(name="D1_PW_REJ_CARRY",         sig="PW_REJ", flt="CARRY", c_thr=0.75, bos=False, tp_r=2.5, max_hold=25)),
        ("D1", dict(name="D1_PW_REJ_CARRY_COTC",    sig="PW_REJ", flt="CARRY_AND_COT_CONTRA", c_thr=0.5, z_thr=0.8, bos=False, tp_r=2.5, max_hold=25)),
        ("D1", dict(name="D1_PW_REJ_TSMOM",         sig="PW_REJ", flt="TSMOM_COMBO", bos=False, tp_r=2.5, max_hold=25)),
        ("D1", dict(name="D1_PW_REJ_BOS_CARRY",     sig="PW_REJ", flt="CARRY", c_thr=0.75, bos=True, tp_r=2.5, max_hold=25)),
        ("D1", dict(name="D1_PW_REJ_BOS_COTC",      sig="PW_REJ", flt="COT_CONTRA", z_thr=1.0, bos=True, tp_r=2.5, max_hold=25)),
        ("D1", dict(name="D1_PW_REJ_BOS_TSMOM",     sig="PW_REJ", flt="TSMOM_COMBO", bos=True, tp_r=2.5, max_hold=25)),
        # --- D1 BREAKOUT / TREND + CHANDELIER ---
        ("D1", dict(name="D1_BRK20_CH3_BASE",       sig="BRK20", flt="NONE", bos=False, tp_r=0, chand=3.0, max_hold=60)),
        ("D1", dict(name="D1_BRK20_CH3_CARRY",      sig="BRK20", flt="CARRY", c_thr=0.5, bos=False, tp_r=0, chand=3.0, max_hold=60)),
        ("D1", dict(name="D1_BRK20_CH3_COT_AM",     sig="BRK20", flt="COT_AM_WITH", z_thr=0.5, bos=False, tp_r=0, chand=3.0, max_hold=60)),
        ("D1", dict(name="D1_BRK20_CH3_COT_FLOW",   sig="BRK20", flt="COT_FLOW", bos=False, tp_r=0, chand=3.0, max_hold=60)),
        ("D1", dict(name="D1_BRK20_CH3_CAR_TSM",    sig="BRK20", flt="CARRY_TSMOM", c_thr=0.5, bos=False, tp_r=0, chand=3.0, max_hold=60)),
        ("D1", dict(name="D1_BRK20_CH3_CAR_AM",     sig="BRK20", flt="CARRY_AM_WITH", c_thr=0.5, bos=False, tp_r=0, chand=3.0, max_hold=60)),
        ("D1", dict(name="D1_BRK20_SQZ_CH3",        sig="BRK20_SQZ", flt="NONE", bos=False, tp_r=0, chand=3.0, max_hold=60)),
        ("D1", dict(name="D1_PM_BRK_CH3_BASE",      sig="PM_BRK", flt="NONE", bos=False, tp_r=0, chand=3.0, max_hold=60)),
        ("D1", dict(name="D1_PM_BRK_CH3_CARRY",     sig="PM_BRK", flt="CARRY", c_thr=0.5, bos=False, tp_r=0, chand=3.0, max_hold=60)),
        ("D1", dict(name="D1_PM_BRK_CH3_TSM",       sig="PM_BRK", flt="TSMOM_6M", bos=False, tp_r=0, chand=3.0, max_hold=60)),
        ("D1", dict(name="D1_EMA_CROSS_CARRY",      sig="EMA_CROSS", flt="CARRY", c_thr=0.5, bos=False, tp_r=0, chand=3.5, max_hold=90)),
        ("D1", dict(name="D1_SHOCK_CONT_TSM",       sig="SHOCK_CONT", flt="TSMOM_COMBO", bos=False, tp_r=0, chand=3.0, max_hold=40)),
        ("D1", dict(name="D1_SHOCK_FADE_COTC",      sig="SHOCK_FADE", flt="COT_CONTRA", z_thr=1.0, bos=False, tp_r=2.5, max_hold=20)),
        ("D1", dict(name="D1_PD_REJ_BOS_CARRY",     sig="PD_REJ", flt="CARRY", c_thr=1.0, bos=True, tp_r=2.5, max_hold=20)),
        # --- H4 SWEEP + BOS WITH REAL COT/CARRY/TSMOM ---
        ("H4", dict(name="H4_PW_REJ_BOS_BASE",      sig="PW_REJ", flt="NONE", bos=True, tp_r=2.5, max_hold=42)),
        ("H4", dict(name="H4_PW_REJ_BOS_COTC10",    sig="PW_REJ", flt="COT_CONTRA", z_thr=1.0, bos=True, tp_r=2.5, max_hold=42)),
        ("H4", dict(name="H4_PW_REJ_BOS_COTC15",    sig="PW_REJ", flt="COT_CONTRA", z_thr=1.5, bos=True, tp_r=2.5, max_hold=42)),
        ("H4", dict(name="H4_PW_REJ_BOS_CARRY",     sig="PW_REJ", flt="CARRY", c_thr=0.75, bos=True, tp_r=2.5, max_hold=42)),
        ("H4", dict(name="H4_PW_REJ_BOS_CAR_COTC",  sig="PW_REJ", flt="CARRY_AND_COT_CONTRA", c_thr=0.5, z_thr=0.8, bos=True, tp_r=2.5, max_hold=42)),
        ("H4", dict(name="H4_PW_REJ_BOS_TSMOM",     sig="PW_REJ", flt="TSMOM_COMBO", bos=True, tp_r=2.5, max_hold=42)),
        ("H4", dict(name="H4_PW_REJ_BOS_AM_WITH",   sig="PW_REJ", flt="COT_AM_WITH", z_thr=0.75, bos=True, tp_r=2.5, max_hold=42)),
        ("H4", dict(name="H4_BRK20_CH3_BASE",       sig="BRK20", flt="NONE", bos=False, tp_r=0, chand=3.0, max_hold=120)),
        ("H4", dict(name="H4_BRK20_CH3_CARRY",      sig="BRK20", flt="CARRY", c_thr=0.75, bos=False, tp_r=0, chand=3.0, max_hold=120)),
        ("H4", dict(name="H4_BRK20_CH3_CAR_TSM",    sig="BRK20", flt="CARRY_TSMOM", c_thr=0.5, bos=False, tp_r=0, chand=3.0, max_hold=120)),
        ("H4", dict(name="H4_BRK20_CH3_CAR_AM",     sig="BRK20", flt="CARRY_AM_WITH", c_thr=0.5, bos=False, tp_r=0, chand=3.0, max_hold=120)),
        ("H4", dict(name="H4_PM_BRK_CH3_CARRY",     sig="PM_BRK", flt="CARRY", c_thr=0.75, bos=False, tp_r=0, chand=3.0, max_hold=120)),
        ("H4", dict(name="H4_SHOCK_CONT_CARRY",     sig="SHOCK_CONT", flt="CARRY", c_thr=0.75, bos=False, tp_r=0, chand=3.0, max_hold=80)),
        ("H4", dict(name="H4_SHOCK_FADE_COTC",      sig="SHOCK_FADE", flt="COT_CONTRA", z_thr=1.25, bos=False, tp_r=2.5, max_hold=40)),
        ("H4", dict(name="H4_PD_REJ_BOS_CARRY",     sig="PD_REJ", flt="CARRY", c_thr=1.0, bos=True, tp_r=2.5, max_hold=36)),
        ("H4", dict(name="H4_PD_REJ_BOS_CAR_COTC",  sig="PD_REJ", flt="CARRY_AND_COT_CONTRA", c_thr=0.75, z_thr=1.0, bos=True, tp_r=2.5, max_hold=36)),
        ("H4", dict(name="H4_SWP20_BOS_CAR_TSM",    sig="SWP20_REJ", flt="CARRY_TSMOM", c_thr=0.75, bos=True, tp_r=2.5, max_hold=42)),
    ]

    cs_cfgs = [
        ("CARRY", 5, 3), ("CARRY", 20, 4),
        ("TSMOM", 5, 3), ("TSMOM", 20, 3),
        ("CS_MOM_6M", 10, 4), ("CS_MOM_12M", 10, 4),
        ("COT_AM_WITH", 5, 4), ("COT_LEV_CONTRA", 5, 4), ("COT_LEV_FLOW", 5, 4),
        ("CARRY_PLUS_MOM", 5, 4), ("CARRY_MOM_COT_AM", 5, 4), ("CARRY_MOM_COT_CONTRA", 5, 4),
    ]

    ev_res = []
    for tf, cfg in event_cfgs:
        ds = d_d1 if tf == "D1" else d_h4
        ie, ve = (is_end_d1, val_end_d1) if tf == "D1" else (is_end_h4, val_end_h4)
        ev_res.append((tf, cfg, run_event_strategy(ds, cfg, cost_mult=1.0, is_end_ts=ie, val_end_ts=ve)))

    cs_res = []
    for fac, reb, k in cs_cfgs:
        cs_res.append(run_cs_portfolio(d_d1, fac, reb, k, cost_mult=1.0, is_end_ts=is_end_d1, val_end_ts=val_end_d1))

    all_srs = [r["sr_daily"] for _, _, r in ev_res if r.get("n", 0) > 20] + [r["sr_daily"] for r in cs_res]
    M = len(all_srs)
    sr_std = float(np.std(all_srs, ddof=1)) if len(all_srs) > 1 else 0.05

    print(f"\n=== EVENT STRATEGIES (M_total={M}, trial_sr_std={sr_std:.4f}) ===")
    print(f"{'Name':26s} {'N':>5s} {'WR%':>5s} {'SumR':>7s} {'PF':>5s} {'Sh':>6s} {'tHAC':>5s} {'DSR':>5s} {'IS/VAL/OOS R':>22s} {'SH/LG R':>14s}")
    ev_sorted = sorted(ev_res, key=lambda x: x[2].get("sh", -99), reverse=True)
    saved_ev = []
    for tf, cfg, r in ev_sorted:
        if r.get("n", 0) == 0:
            continue
        dsr = deflated_sharpe(r["_daily_vals"], M, sr_std)
        r["dsr"] = round(dsr, 3)
        print(
            f"{r['name']:26s} {r['n']:5d} {r['wr']:5.1f} {r['sumR']:+7.1f} {r['pf']:5.2f} "
            f"{r['sh']:+6.2f} {r['t_hac']:+5.2f} {dsr:5.3f} "
            f"{r['is']['sumR']:+6.1f}/{r['val']['sumR']:+6.1f}/{r['oos']['sumR']:+6.1f} "
            f"{r['short']['sumR']:+6.1f}/{r['long']['sumR']:+6.1f}"
        )
        rc = {k: v for k, v in r.items() if k != "_daily_vals"}
        rc["tf"] = tf
        rc["cfg"] = cfg
        saved_ev.append(rc)

    print(f"\n=== CROSS-SECTIONAL G8 FX PORTFOLIOS (10% vol-scaled, net cost+carry) ===")
    print(f"{'Name':32s} {'Ret%':>6s} {'MDD%':>5s} {'Sh':>6s} {'tHAC':>5s} {'DSR':>5s} {'IS/VAL/OOS Sh':>20s}")
    saved_cs = []
    for r in sorted(cs_res, key=lambda x: x["sh"], reverse=True):
        dsr = deflated_sharpe(r["_daily_vals"], M, sr_std)
        r["dsr"] = round(dsr, 3)
        print(
            f"{r['name']:32s} {r['ret_pct_10v']:+6.1f} {r['mdd_pct_10v']:5.1f} "
            f"{r['sh']:+6.2f} {r['t_hac']:+5.2f} {dsr:5.3f} "
            f"{r['is']['sh']:+5.2f}/{r['val']['sh']:+5.2f}/{r['oos']['sh']:+5.2f}"
        )
        saved_cs.append({k: v for k, v in r.items() if k != "_daily_vals"})

    # 2x cost stress on TOP 5 event & TOP 4 CS strategies
    print("\n=== 2x COST STRESS ON TOP 5 EVENT STRATEGIES ===")
    for tf, cfg, r in ev_sorted[:5]:
        ds = d_d1 if tf == "D1" else d_h4
        ie, ve = (is_end_d1, val_end_d1) if tf == "D1" else (is_end_h4, val_end_h4)
        r2 = run_event_strategy(ds, cfg, cost_mult=2.0, is_end_ts=ie, val_end_ts=ve)
        print(f"  {r2['name']:26s} 2x: N={r2['n']} SumR={r2['sumR']:+6.1f} PF={r2['pf']:.2f} Sh={r2['sh']:+.2f} tHAC={r2['t_hac']:+.2f} OOS={r2['oos']['sumR']:+.1f}R")

    print("\n=== 2x COST STRESS ON TOP 4 CS PORTFOLIOS ===")
    for fac, reb, k in sorted(cs_cfgs, key=lambda x: next(r["sh"] for r in cs_res if r["name"] == f"CS_{x[0]}_reb{x[1]}_k{x[2]}"), reverse=True)[:4]:
        r2 = run_cs_portfolio(d_d1, fac, reb, k, cost_mult=2.0, is_end_ts=is_end_d1, val_end_ts=val_end_d1)
        print(f"  {r2['name']:32s} 2x: Ret={r2['ret_pct_10v']:+.1f}% Sh={r2['sh']:+.2f} tHAC={r2['t_hac']:+.2f} OOS_Sh={r2['oos']['sh']:+.2f}")

    OUT_JSON.write_text(json.dumps({
        "n_trials_M": M,
        "trial_sr_std": sr_std,
        "event_results": saved_ev,
        "cs_results": saved_cs,
    }, indent=2), encoding="utf-8")
    print(f"\nSaved full results -> {OUT_JSON}")


if __name__ == "__main__":
    main()

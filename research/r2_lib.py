#!/usr/bin/env python3
"""R2 shared library: causal 4H event simulator + new-lane / orthogonal-alpha discovery.

Design notes
------------
* Everything is evaluated on CLOSED bars: a signal computed from bar i is filled at op[i+1].
* Exits are SL-first (adverse excursion takes precedence over favourable because the intrabar
  path is unknown on a 4H bar) -> conservative.
* Exact 8h funding is charged from the `fund_bp` column at 00/08/16 UTC boundaries inside the
  hold window, sign-aware for the position side.
* Costs are explicit per tier (CFT MT5 6.5bp RT crypto, 2.4bp BrightFunded, stress +8bp).
"""
from __future__ import annotations

import json
import math
import sys
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

D4 = REPO / "historical_data" / "cryptohft_agg_liq" / "4H"
D1 = REPO / "historical_data" / "cryptohft_agg_liq" / "1H"
UNI = REPO / "research" / "brightfunded_delta_universe.json"

TS_START = int(pd.Timestamp("2025-07-01T00:00:00Z").timestamp())
TS_IS_END = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS_START = int(pd.Timestamp("2026-04-21T00:00:00Z").timestamp())
TS_END = int(pd.Timestamp("2026-12-26T00:00:00Z").timestamp())

BAR4 = 14400
COST = {"cft": 6.5, "bf": 2.4, "stress": 14.5}   # crypto round-trip bps
SLIP_BP = 2.0


def universe() -> tuple[list[str], list[str]]:
    u = json.loads(UNI.read_text(encoding="utf-8"))
    return sorted(u["bf_crypto_cache"]), sorted(u["bf_commodities_cache"])


def load4(sym: str, cols: list[str] | None = None) -> pd.DataFrame:
    d = pd.read_parquet(D4 / f"{sym}.parquet", columns=cols)
    d = d.sort_values("ts").reset_index(drop=True)
    if d["ts"].max() > 1e12:
        d["ts"] = d["ts"] // 1000
    return d


def load4_all(syms: list[str], cols: list[str]) -> dict[str, pd.DataFrame]:
    out = {}
    for s in syms:
        p = D4 / f"{s}.parquet"
        if p.exists():
            out[s] = load4(s, cols)
    return out


def ema(a: np.ndarray, span: int) -> np.ndarray:
    return pd.Series(a).ewm(span=span, adjust=False).mean().to_numpy(float)


def atr_wilder(h, l, c, n=14) -> np.ndarray:
    tr = np.empty(len(c))
    tr[0] = h[0] - l[0]
    tr[1:] = np.maximum.reduce([h[1:] - l[1:], np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])])
    return pd.Series(tr).ewm(alpha=1.0 / n, adjust=False).mean().to_numpy(float)


def zc(a: np.ndarray, win: int, minp: int = 10) -> np.ndarray:
    """Causal z-score: stats use bars STRICTLY BEFORE i."""
    s = pd.Series(a)
    mu = s.rolling(win, min_periods=minp).mean().shift(1).to_numpy(float)
    sd = s.rolling(win, min_periods=minp).std(ddof=1).shift(1).to_numpy(float)
    return np.where(np.isfinite(sd) & (sd > 1e-9), (a - mu) / sd, 0.0)


@dataclass
class Trade:
    sym: str
    side: str
    lane: str
    ts_sig: int
    ts_entry: int
    entry_px: float
    sl_px: float
    atr: float
    ts_exit: int
    exit_px: float
    reason: str
    hb: int
    r_gross: float
    fund_r: float = 0.0
    fee_bp: float = 0.0
    r_net: float = 0.0
    mfe_r: float = 0.0
    extra: dict = field(default_factory=dict)


def sim_trade_4h(op, hi, lo, cl, ts, fbp, ei: int, side: str, sl_px: float, atr_e: float, *,
                 tp_r: float = 99.0, tr_atr: float = 0.0, tr_at: float = 99.0, floor_r: float = 0.0,
                 max_bars: int = 120, fee_bp: float = 6.5, slip_bp: float = 2.0,
                 be_at: float = 999.0, ec_bars: int = 0, ec_mfe: float = 0.0,
                 charge_funding: bool = True) -> tuple[float, float, int, int, float, str, float]:
    """Causal SL-first 4H exit engine with exact 8h funding.

    Returns (r_net, fund_r, exit_ts, hold_bars, exit_px, reason, mfe_r)
    """
    sgn = 1.0 if side == "long" else -1.0
    ep = float(op[ei])
    risk = (ep - sl_px) * sgn
    if not math.isfinite(risk) or risk <= 1e-12 or ep <= 0:
        return np.nan, 0.0, int(ts[ei]), 0, ep, "BAD", 0.0
    rf = risk / ep
    cur_sl = float(sl_px)
    tp_px = ep + sgn * tp_r * risk
    best = ep
    mfe = 0.0
    fsum = 0.0
    end_i = min(len(ts) - 1, ei + max_bars - 1)
    exit_px = float(cl[end_i])
    xt = int(ts[end_i])
    hb = end_i - ei + 1
    reason = "TIME"

    for k in range(ei, end_i + 1):
        tk = int(ts[k])
        if charge_funding:
            n_fev = ((tk + BAR4 - 1) // 28800) - ((tk - 1) // 28800)
            if n_fev > 0:
                fv = float(fbp[k])
                if math.isfinite(fv):
                    fsum += -sgn * fv * float(n_fev)        # long pays positive funding
        bh, bl = float(hi[k]), float(lo[k])
        if (sgn > 0 and bl <= cur_sl) or (sgn < 0 and bh >= cur_sl):
            exit_px = cur_sl
            xt = tk
            hb = k - ei + 1
            reason = "SL"
            break
        if (sgn > 0 and bh >= tp_px) or (sgn < 0 and bl <= tp_px):
            exit_px = tp_px
            xt = tk
            hb = k - ei + 1
            reason = "TP"
            break
        if sgn > 0:
            best = max(best, bh)
        else:
            best = min(best, bl)
        mfe = max(mfe, ((best - ep) * sgn) / risk)
        if mfe >= be_at:
            cur_sl = max(cur_sl, ep) if sgn > 0 else min(cur_sl, ep)
        if tr_atr > 0.0 and mfe >= tr_at:
            fl = ep + sgn * floor_r * risk
            cand = best - sgn * tr_atr * atr_e
            cur_sl = max(cur_sl, fl, cand) if sgn > 0 else min(cur_sl, fl, cand)
        if ec_bars > 0 and (k - ei + 1) >= ec_bars and mfe < ec_mfe:
            exit_px = float(cl[k])
            xt = tk
            hb = k - ei + 1
            reason = "EARLY_CUT"
            break

    gross_r = (sgn * (exit_px - ep)) / risk
    fund_r = (fsum / 10000.0) / rf
    fee_r = (fee_bp / 10000.0) / rf
    slip_r = (slip_bp / 10000.0) / rf
    r = gross_r + fund_r - fee_r - slip_r
    return r, fund_r, xt, hb, exit_px, reason, mfe


def stats_block(df: pd.DataFrame, r_col: str = "r_net", all_days: np.ndarray | None = None) -> dict:
    if df is None or len(df) == 0:
        return {"n": 0, "R": 0.0, "pf": 0.0, "wr": 0.0, "sh": 0.0, "mdd_r": 0.0, "avg_R": 0.0}
    r = df[r_col].to_numpy(float)
    gp = float(r[r > 0].sum())
    gl = float(abs(r[r < 0].sum()))
    pf = gp / gl if gl > 1e-12 else 9.99
    days = pd.to_datetime(df["ts_exit"], unit="s", utc=True).dt.floor("D")
    dr = df.groupby(days)[r_col].sum()
    if all_days is not None:
        dr = dr.reindex(pd.to_datetime(all_days, unit="s", utc=True), fill_value=0.0)
    sh = float(dr.mean() / dr.std(ddof=1) * math.sqrt(365)) if len(dr) > 5 and dr.std(ddof=1) > 1e-12 else 0.0
    eq = np.cumsum(r)
    pk = np.maximum.accumulate(np.insert(eq, 0, 0.0))[1:]
    return {
        "n": int(len(r)), "R": round(float(r.sum()), 1), "pf": round(pf, 2),
        "wr": round(100.0 * float((r > 0).mean()), 1), "sh": round(sh, 2),
        "mdd_r": round(float((eq - pk).min()), 1), "avg_R": round(float(r.mean()), 3),
    }


def split_stats(df: pd.DataFrame) -> dict:
    if df is None or len(df) == 0:
        return {"IS": {}, "OOS": {}, "ALL": {}}
    return {
        "IS": stats_block(df[df.ts_entry < TS_IS_END]),
        "OOS": stats_block(df[df.ts_entry >= TS_OOS_START]),
        "ALL": stats_block(df),
    }

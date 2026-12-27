#!/usr/bin/env python3
"""R2b — Pre-registered derivatives-native orthogonal alpha (3 mechanisms, +3 trials).

All three use ONLY non-price derivatives columns from the Drive 4H panel and are strictly
causal (stats computed on closed bars, fill at op[i+1]):

  M1 CARRY_XS   : cross-sectional funding dispersion.  f24 = mean(fund_bp[-5:]); short the 3
                  richest-funding alts, long the 3 cheapest (dollar-risk neutral); 7-day hold,
                  3*ATR stop.  Economics: crowded-long funding carry + positioning mean reversion.
  M2 LS_DIV     : smart-vs-retail positioning divergence.  s = top_ls/global_ls, d = log(s_i/s_{i-6}),
                  z-scored over 60 bars.  z>+1 long (top traders adding vs retail), z<-1 short.
                  3-day hold, 2.5*ATR stop.  Economics: informed-flow follow.
  M3 FLOW_DIV   : spot-vs-perp order-flow divergence.  spot_imb = spot_delta_usd/spot_qvol,
                  fut_imb = fut_delta_usd/qvol; div = spot_imb - fut_imb, z over 60 bars.
                  z>+1 long (spot absorbing / futures selling), z<-1 short. 3-day hold, 2.5*ATR.

Trial accounting: +3.  Nothing is re-tuned after seeing results.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "research") not in sys.path:
    sys.path.insert(0, str(REPO / "research"))

from research import r2_lib as L

OUT = REPO / "research" / "r2_out"
COLS = ["ts", "open", "high", "low", "close", "qvol", "fund_bp", "spot_qvol", "spot_delta_usd",
        "fut_delta_usd", "top_ls", "global_ls", "taker_ls", "oi_usd", "prem_close_bp", "basis_bp"]


def prep(sym: str) -> dict:
    d = L.load4(sym, COLS)
    ts = d["ts"].to_numpy(np.int64)
    cl = d["close"].to_numpy(float)
    atr = L.atr_wilder(d["high"].to_numpy(float), d["low"].to_numpy(float), cl)
    qv = np.nan_to_num(d["qvol"].to_numpy(float))
    return dict(
        sym=sym, ts=ts, op=d["open"].to_numpy(float), hi=d["high"].to_numpy(float),
        lo=d["low"].to_numpy(float), cl=cl, atr=atr,
        qvol24=pd.Series(qv).rolling(6, min_periods=3).sum().to_numpy(),
        fund=np.nan_to_num(d["fund_bp"].to_numpy(float)),
        fund24=pd.Series(np.nan_to_num(d["fund_bp"].to_numpy(float))).rolling(6, min_periods=4).mean().to_numpy(),
        spot_qvol=np.nan_to_num(d["spot_qvol"].to_numpy(float)),
        spot_d=np.nan_to_num(d["spot_delta_usd"].to_numpy(float)),
        fut_d=np.nan_to_num(d["fut_delta_usd"].to_numpy(float)),
        top_ls=d["top_ls"].to_numpy(float), global_ls=d["global_ls"].to_numpy(float),
        oi=np.nan_to_num(d["oi_usd"].to_numpy(float)),
    )


def _ret_ok(x) -> bool:
    return x is not None and math.isfinite(x)


def m1_carry_xs(P: dict[str, dict], fee: float, top_n: int = 3, hold: int = 42) -> pd.DataFrame:
    """Cross-sectional funding carry: short richest, long cheapest, equal risk per leg."""
    btc_ts = P["BTC"]["ts"]
    rows = []
    for k, t in enumerate(btc_ts):
        if t % 86400 != 0:
            continue
        if k < 6:
            continue
        cand = []
        for s, d in P.items():
            i = d["idx"].get(int(t))
            if i is None or i < 30 or i >= len(d["ts"]) - 2:
                continue
            if not math.isfinite(d["atr"][i]) or d["atr"][i] <= 0:
                continue
            if not math.isfinite(d["qvol24"][i]) or d["qvol24"][i] < 15e6:
                continue
            if not math.isfinite(d["fund24"][i]):
                continue
            cand.append((s, i, float(d["fund24"][i])))
        if len(cand) < 8:
            continue
        cand.sort(key=lambda z: z[2])
        lo3 = cand[:top_n]
        hi3 = cand[-top_n:]
        for grp, side in ((lo3, "long"), (hi3, "short")):
            for s, i, f24 in grp:
                d = P[s]
                sgn = 1.0 if side == "long" else -1.0
                ep = float(d["op"][i + 1])
                at = float(d["atr"][i])
                if ep <= 0 or at <= 0:
                    continue
                sl = ep - sgn * 3.0 * at
                r, fr, xt, hb, xp, rs, mfe = L.sim_trade_4h(
                    d["op"], d["hi"], d["lo"], d["cl"], d["ts"], d["fund"], i + 1, side, sl, at,
                    tp_r=99.0, max_bars=hold, fee_bp=fee, charge_funding=True)
                if _ret_ok(r):
                    rows.append(dict(lane="CARRY_XS", sym=s, side=side, ts_sig=int(t), ts_entry=int(d["ts"][i + 1]),
                                     ts_exit=xt, entry_px=ep, sl_px=sl, atr=at, reason=rs, hb=hb,
                                     r_net=r, fund_r=fr, f24=f24,
                                     qvol24=float(d["qvol24"][i])))
    return pd.DataFrame(rows)


def _zsig_mech(P, lane, sig_fn, fee, hold, sl_mult, z_thr=1.0, univ_qv=15e6, **kw) -> pd.DataFrame:
    rows = []
    for s, d in P.items():
        n = len(d["ts"])
        z = sig_fn(d, **kw)
        busy = -1
        for i in range(70, n - 2):
            if i + 1 <= busy or not math.isfinite(z[i]) or abs(z[i]) < z_thr:
                continue
            if not math.isfinite(d["qvol24"][i]) or d["qvol24"][i] < univ_qv:
                continue
            at = float(d["atr"][i])
            ep = float(d["op"][i + 1])
            if not math.isfinite(at) or at <= 0 or ep <= 0:
                continue
            side = "long" if z[i] > 0 else "short"
            sgn = 1.0 if side == "long" else -1.0
            sl = ep - sgn * sl_mult * at
            r, fr, xt, hb, xp, rs, mfe = L.sim_trade_4h(
                d["op"], d["hi"], d["lo"], d["cl"], d["ts"], d["fund"], i + 1, side, sl, at,
                tp_r=99.0, max_bars=hold, fee_bp=fee, charge_funding=True)
            if _ret_ok(r):
                rows.append(dict(lane=lane, sym=s, side=side, ts_sig=int(d["ts"][i]),
                                 ts_entry=int(d["ts"][i + 1]), ts_exit=xt, entry_px=ep, sl_px=sl,
                                 atr=at, reason=rs, hb=hb, r_net=r, fund_r=fr, z=float(z[i]),
                                 qvol24=float(d["qvol24"][i])))
                busy = i + 1 + hold
    return pd.DataFrame(rows)


def sig_ls_div(d) -> np.ndarray:
    s = np.where((d["top_ls"] > 0) & (d["global_ls"] > 0), d["top_ls"] / d["global_ls"], np.nan)
    lg = np.log(s)
    d6 = lg - np.roll(lg, 6)
    d6[:6] = np.nan
    return L.zc(np.nan_to_num(d6, nan=0.0), 60)


def sig_flow_div(d) -> np.ndarray:
    spot_imb = np.where(d["spot_qvol"] > 0, d["spot_d"] / d["spot_qvol"], np.nan)
    fut_imb = np.where(d["qvol"] if "qvol" in d else d["qvol24"] > 0, d["fut_d"] / d["qvol24"].clip(1), np.nan)
    div = spot_imb - fut_imb
    return L.zc(np.nan_to_num(div, nan=0.0), 60)


def btc_corr(df: pd.DataFrame) -> float:
    if df is None or len(df) < 20:
        return float("nan")
    btc = L.load4("BTC")
    b = pd.Series(btc["close"].pct_change().to_numpy(float),
                  index=pd.to_datetime(btc["ts"], unit="s", utc=True))
    r = df.copy()
    r["d"] = pd.to_datetime(r["ts_exit"], unit="s", utc=True).dt.floor("D")
    g = r.groupby("d")["r_net"].sum()
    j = pd.concat([g.rename("x"), b.rename("y")], axis=1).dropna()
    if len(j) < 20:
        return float("nan")
    return round(float(j["x"].corr(j["y"])), 3)


def main() -> None:
    bf32, comm7 = L.universe()
    OUT.mkdir(parents=True, exist_ok=True)
    res: dict = {}

    for cost in ("cft", "stress"):
        fee = L.COST[cost]
        P = {s: prep(s) for s in bf32}
        for s, d in P.items():
            d["idx"] = {int(t): i for i, t in enumerate(d["ts"])}
        out: dict = {}
        frames = {}
        frames["CARRY_XS"] = m1_carry_xs(P, fee)
        frames["LS_DIV"] = _zsig_mech(P, "LS_DIV", sig_ls_div, fee, hold=18, sl_mult=2.5)
        frames["FLOW_DIV"] = _zsig_mech(P, "FLOW_DIV", sig_flow_div, fee, hold=18, sl_mult=2.5)
        for k, v in frames.items():
            st = L.split_stats(v)
            long_r = float(v[v.side == "long"]["r_net"].sum()) if len(v) else 0.0
            short_r = float(v[v.side == "short"]["r_net"].sum()) if len(v) else 0.0
            fr = float(v["fund_r"].sum()) if len(v) else 0.0
            out[k] = dict(ALL=st["ALL"], IS=st["IS"], OOS=st["OOS"], long_R=round(long_r, 1),
                          short_R=round(short_r, 1), funding_R=round(fr, 2), btc_corr=btc_corr(v))
            print(f"[{cost}] {k:10s} n={st['ALL'].get('n',0):4d} R={st['ALL'].get('R',0):+7.1f} "
                  f"PF={st['ALL'].get('pf',0):.2f} IS={st['IS'].get('R',0):+7.1f} "
                  f"OOS={st['OOS'].get('R',0):+7.1f} fund={fr:+.1f} btcCorr={out[k]['btc_corr']}",
                  flush=True)
            if cost == "cft":
                v.to_json(OUT / f"alpha_{k}.json", orient="records")
        res[cost] = out

    (OUT / "r2_alpha.json").write_text(json.dumps(res, indent=1), encoding="utf-8")
    print("\nSAVED", OUT / "r2_alpha.json")


if __name__ == "__main__":
    main()

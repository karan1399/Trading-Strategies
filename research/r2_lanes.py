#!/usr/bin/env python3
"""R2a — Short-skew diagnosis + true long mirrors.

Pre-registered hypotheses (declared BEFORE any result was inspected):
  H1  PB_LONG      : exact sign mirror of PB_SHORT_DRY (ema89>ema200, touch, green close, BTC>ema200)
  H2  VOLEXP_LONG_M: volume expansion + green body + close>ema200 + OI_chg>+1%  (momentum mirror)
  H3  VOLEXP_LONG_S: volume expansion + green body + close>ema200 + OI_chg<-1%  (squeeze mirror)
Trial cost: +3 (m goes 614 -> 617).

Also: why did COMM7_DRY longs make -1.9R vs shorts +59.6R?  Decomposed by
  (a) per-symbol long/short R,
  (b) BTC 4H regime at entry (BTC>EMA200 vs <),
  (c) the lane's own trigger side vs the 4H EMA233 slope.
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
from research.canonical_mtm_simulator import _generate_extra_4h_signals
from research.x_round3_unbiased_gate import add_r3_features
from research.opt_pullback_short_and_portfolio import prep_extra
from research.verify_core6_5k_end_to_end import build_s8_comm7

OUT = REPO / "research" / "r2_out"


def gen_lanes(bf32: list[str], cost: str = "cft") -> dict[str, pd.DataFrame]:
    """Generate SHORT originals and TRUE LONG mirrors through one identical cost/exit engine.

    Short originals (repo semantics):
        PB_SHORT : ema89<ema200, high touches ema89, close<ema89, red close, BTC<ema200
        VOLEXP_S : qvol>2.2*ma20, body<-0.5, close<ema200, OI_chg<-1%
    Long mirrors (pre-registered H1/H2/H3):
        PB_LONG, VOLEXP_LONG_M (OI>+1%), VOLEXP_LONG_S (OI<-1%)
    """
    fee = L.COST[cost]
    btc = add_r3_features(L.load4("BTC"))
    btc_bull = pd.Series((btc["close"] > btc["ema200"]).values, index=btc["ts"].values)
    btc_bear = ~btc_bull
    buckets = {k: [] for k in ("PB_SHORT", "PB_LONG", "VOLEXP_S", "VOLEXP_LONG_M", "VOLEXP_LONG_S")}
    for sym in bf32:
        d = prep_extra(L.load4(sym), None)
        d["btc_bull"] = d["ts"].map(btc_bull).fillna(False).values
        d["btc_bear"] = d["ts"].map(btc_bear).fillna(False).values
        d["qvol_ma20"] = d["qvol"].rolling(20, min_periods=20).mean().values
        ts = d["ts"].to_numpy(np.int64)
        op = d["open"].to_numpy(float); hi = d["high"].to_numpy(float)
        lo = d["low"].to_numpy(float); cl = d["close"].to_numpy(float)
        fbp = np.nan_to_num(d["fund_bp"].to_numpy(float), nan=0.0)
        e89 = d["ema89"].to_numpy(float); e200 = d["ema200"].to_numpy(float)
        atr = d["atr14"].to_numpy(float)
        qv = np.nan_to_num(d["qvol"].to_numpy(float))
        qvm = d["qvol_ma20"].to_numpy(float)
        br = d["body_ratio"].to_numpy(float)
        oi1 = d["oi_chg_1"].to_numpy(float)
        bb = d["btc_bear"].to_numpy(bool); bu = d["btc_bull"].to_numpy(bool)

        def emit(lane, side, i, at, tp, mb):
            ep = float(op[i + 1])
            sgn = 1.0 if side == "long" else -1.0
            sl = ep - sgn * (2.0 if "PB" in lane else 2.5) * at
            r, fr, xt, hb, xp, rs, mfe = L.sim_trade_4h(op, hi, lo, cl, ts, fbp, i + 1, side, sl, at,
                                                        tp_r=tp, max_bars=mb, fee_bp=fee)
            if math.isfinite(r):
                buckets[lane].append(dict(sym=sym, side=side, lane=lane, ts_sig=int(ts[i]),
                                          ts_entry=int(ts[i + 1]), entry_px=ep, sl_px=sl, atr=at,
                                          ts_exit=xt, exit_px=xp, reason=rs, hb=hb, fund_r=fr,
                                          r_net=r, mfe_r=mfe,
                                          qvol24=float(np.nansum(qv[max(0, i - 23):i + 1]))))
                return True
            return False

        busy = {"PB_SHORT": -1, "PB_LONG": -1, "VOL": -1}
        for i in range(210, len(d) - 1):
            at = float(atr[i])
            ep = float(op[i + 1])
            if not math.isfinite(at) or at <= 0 or not math.isfinite(ep) or ep <= 0:
                continue
            if i + 1 > busy["PB_SHORT"] and (e89[i] < e200[i]) and (hi[i] >= e89[i]) and (cl[i] < e89[i]) and (cl[i] < op[i]) and bb[i]:
                if emit("PB_SHORT", "short", i, at, 2.5, 192):
                    busy["PB_SHORT"] = i + 1 + 48
            if i + 1 > busy["PB_LONG"] and (e89[i] > e200[i]) and (lo[i] <= e89[i]) and (cl[i] > e89[i]) and (cl[i] > op[i]) and bu[i]:
                if emit("PB_LONG", "long", i, at, 2.5, 192):
                    busy["PB_LONG"] = i + 1 + 48
            if i + 1 > busy["VOL"] and math.isfinite(qvm[i]) and (qv[i] > 2.2 * qvm[i]) and (cl[i] < e200[i]) and (oi1[i] < -1.0) and (br[i] < -0.5):
                if emit("VOLEXP_S", "short", i, at, 3.0, 192):
                    busy["VOL"] = i + 1 + 48
            if i + 1 > busy["VOL"] and math.isfinite(qvm[i]) and (qv[i] > 2.2 * qvm[i]) and (cl[i] > e200[i]) and (br[i] > 0.5):
                if oi1[i] > 1.0:
                    if emit("VOLEXP_LONG_M", "long", i, at, 3.0, 192):
                        busy["VOL"] = i + 1 + 48
                elif oi1[i] < -1.0:
                    if emit("VOLEXP_LONG_S", "long", i, at, 3.0, 192):
                        busy["VOL"] = i + 1 + 48
    return {k: pd.DataFrame(v) for k, v in buckets.items()}


def comm7_long_diagnosis(comm7: list[str], cost: str = "cft") -> dict:
    """Per-symbol + BTC-regime decomposition of the COMM7 long/short split."""
    btc = add_r3_features(L.load4("BTC"))
    btc_bull = pd.Series((btc["close"] > btc["ema200"]).values, index=btc["ts"].values)
    fee = L.COST[cost]
    rows = []
    for sym in comm7:
        p = L.D4 / f"{sym}.parquet"
        if not p.exists():
            continue
        d = L.load4(sym, ["ts", "open", "high", "low", "close", "fund_bp", "bn_short_usd", "bn_long_usd"])
        ts = d["ts"].to_numpy(np.int64)
        op = d["open"].to_numpy(float); hi = d["high"].to_numpy(float)
        lo = d["low"].to_numpy(float); cl = d["close"].to_numpy(float)
        fbp = np.zeros(len(ts))
        slq = np.nan_to_num(d["bn_short_usd"].to_numpy(float))
        llq = np.nan_to_num(d["bn_long_usd"].to_numpy(float))
        tr = np.empty(len(ts)); tr[0] = hi[0] - lo[0]
        tr[1:] = np.maximum.reduce([hi[1:] - lo[1:], np.abs(hi[1:] - cl[:-1]), np.abs(lo[1:] - cl[:-1])])
        atr = pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy(float)
        ema = pd.Series(cl).ewm(span=233, adjust=False).mean().to_numpy(float)
        d_ema = (cl - ema) / np.maximum(1e-12, ema)
        sz, lz = L.zc(slq, 36), L.zc(llq, 36)
        bull = pd.Series(ts).map(btc_bull).fillna(False).to_numpy(bool)
        watches, cool = [], -1
        for i in range(41, len(ts) - 4):
            fired, kept = None, []
            for exp_i, sd_w, tgt in watches:
                if i > exp_i:
                    continue
                if sd_w == "long" and cl[i] > tgt and d_ema[i] > 0:
                    fired = "long"; break
                if sd_w == "short" and cl[i] < tgt and d_ema[i] < 0:
                    fired = "short"; break
                kept.append((exp_i, sd_w, tgt))
            watches = kept if fired is None else []
            if fired is not None and i >= cool:
                sgn = 1.0 if fired == "long" else -1.0
                ep = float(op[i + 1]); at = float(atr[i])
                if ep > 0 and math.isfinite(at) and at > 0:
                    sl = ep - sgn * 3.0 * at
                    r, fr, xt, hb, xp, rs, mfe = L.sim_trade_4h(op, hi, lo, cl, ts, fbp, i + 1, fired, sl, at,
                                                                 tp_r=3.0, max_bars=60, fee_bp=fee, charge_funding=False)
                    if math.isfinite(r):
                        cool = i + min(hb, 8)
                        rf = max(1e-9, 3.0 * at / ep)
                        swap_r = (hb * 4.0 / 24.0) * 1.0 / 10000.0 / rf   # 1bp/8h comm swap
                        rows.append(dict(sym=sym, side=fired, ts_entry=int(ts[i + 1]),
                                         r_net=r - swap_r, hb=hb, btc_bull=bool(bull[i]), reason=rs,
                                         d_ema=float(d_ema[i]), atr_pct=float(at / ep * 100)))
            if math.isfinite(sz[i]) and sz[i] > 1.5 and slq[i] > llq[i] and slq[i] > 0:
                watches.append((i + 6, "long", hi[i]))
            if math.isfinite(lz[i]) and lz[i] > 1.5 and llq[i] > slq[i] and llq[i] > 0:
                watches.append((i + 6, "short", lo[i]))
    df = pd.DataFrame(rows)
    out = {"n": len(df)}
    if df.empty:
        return out
    out["by_side"] = df.groupby("side")["r_net"].agg(["size", "sum", "mean"]).round(3).to_dict("index")
    out["by_symbol_side"] = (df.pivot_table(index="sym", columns="side", values="r_net", aggfunc="sum")
                             .round(2).to_dict("index"))
    out["by_btc_regime_side"] = (df.pivot_table(index="btc_bull", columns="side", values="r_net", aggfunc="sum")
                                 .round(2).to_dict("index"))
    out["long_by_symbol"] = (df[df.side == "long"].groupby("sym")["r_net"]
                             .agg(["size", "sum"]).round(2).to_dict("index"))
    out["by_symbol_side"] = {k: {kk: float(vv) for kk, vv in v.items()} for k, v in out["by_symbol_side"].items()}
    out["exit_mix"] = {f"{a}|{b}": int(c) for (a, b), c in df.groupby(["side", "reason"]).size().items()}
    return out


def main() -> None:
    bf32, comm7 = L.universe()
    OUT.mkdir(parents=True, exist_ok=True)
    res: dict = {}

    lanes = gen_lanes(bf32, "cft")
    for k, v in lanes.items():
        res[k] = L.split_stats(v)
        print(f"{k:16s} n={res[k]['ALL'].get('n',0):4d} R={res[k]['ALL'].get('R',0):+7.1f} "
              f"PF={res[k]['ALL'].get('pf',0):.2f} WR={res[k]['ALL'].get('wr',0):.1f}% "
              f"IS={res[k]['IS'].get('R',0):+7.1f} OOS={res[k]['OOS'].get('R',0):+7.1f}", flush=True)

    res["COMM7_long_diag"] = comm7_long_diagnosis(comm7)
    print("\nCOMM7 diagnosis:", json.dumps(res["COMM7_long_diag"], indent=1)[:2500], flush=True)

    # 2026-03..2026-08 drought: which lane bled? (reuse r1 per-lane monthly table if present)
    p = REPO / "research" / "r1_out" / "r1_repro_base.json"
    if p.exists():
        d = json.loads(p.read_text())
        res["drought_lane_pnl"] = d["monthly_lane_pnl"]

    (OUT / "r2_lanes.json").write_text(json.dumps(res, indent=1), encoding="utf-8")
    for k, v in lanes.items():
        if len(v):
            v.to_json(OUT / f"{k}.json", orient="records")
    print("\nSAVED", OUT / "r2_lanes.json")


if __name__ == "__main__":
    main()
